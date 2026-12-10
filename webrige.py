"""Webrige's local HTTP and desktop transport supervisor."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
import json
from logging import Formatter, INFO, LogRecord
from logging.handlers import RotatingFileHandler
import platform
from pathlib import Path
import os
import secrets
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from acp_client import find_harness, harness_home, workspaces
from codex_client import find_codex
from conversation import ConversationService, Store, matches_token, settings_at
from desktop_client import APPS, installed_app
from engines import EngineRouter
from media_features import asr_runtime, sync_voice
from wechat_accounts import account_directory, discover
from diagnostics import LOG_LIMIT, export_logs, log_entries, run_uia, snapshot
from bridge_log import configure as configure_bridge_log, redact_secrets, scrub


def emit(event, **fields):
    print(json.dumps(dict(event=event, **fields), ensure_ascii=False), flush=True)


def start_http(service):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(4)

        def respond(self, status, body):
            payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self.handle_route('GET')

        def do_POST(self):
            self.handle_route('POST')

        def handle_route(self, method):
            path = urlsplit(self.path).path
            if method == 'GET' and path == '/healthz':
                self.respond(200, {'ok': True, 'up': True, 'service': 'whale-girl'})
                return
            token = service.token if path == '/api/webrige/tool' else service.bridge_binding[1]
            if not token or not matches_token(self.headers, token):
                self.respond(403, {'ok': False})
                return
            data = {}
            if method == 'POST':
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if not 0 < size <= 2_000_000:
                        raise ValueError('invalid size')
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise ValueError('invalid body')
                except (ValueError, OSError):
                    self.respond(400, {'ok': False})
                    return
            if path != '/api/webrige/tool' and token != service.bridge_binding[1]:
                self.respond(403, {'ok': False})
                return
            self.respond(*service.route(method, path, data))

    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    return http, worker


def config_for_bridge(settings, token):
    return {'gateway': {'wechat': {'enabled': True, 'inboundToken': token}},
            'persona': {'name': 'Webrige'},
            'wechat': {'dbDir': settings.get('wechatDirectory', ''), 'account': settings.get('wechatAccount', ''),
                       'accountGuard': True, 'backgroundSend': False, 'keyboardFallback': False,
                       'pipelineWorkers': 2, 'lowBatteryPercent': 0},
            'chat': {'messageSettleMs': 0}, 'care': {'enabled': False}, 'voice': {'enabled': False},
            'features': {'stickers': False}, 'privacy': {'enabled': True}}


def start_transport(service, root, settings, port, stop_file):
    data = root / 'transport' / 'data'
    data.mkdir(parents=True, exist_ok=True)
    config = data / 'config.json'
    config.write_text(json.dumps(config_for_bridge(settings, service.bridge_binding[1]), ensure_ascii=False), encoding='utf-8')
    sync_voice(root, settings)
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith(('WHALE_', 'DEEPSEEK_'))}
    env.update(WHALE_BOT_URL=f'http://127.0.0.1:{port}/webhook/wechat', WHALE_CONTROL_STDIN='1',
               WHALE_PARENT_PID=str(os.getpid()), WEBRIGE_BRIDGE_DATA=str(data),
               WEBRIGE_STOP_FILE=str(stop_file), WEBRIGE_SETTINGS=str(service.settings_path),
               WEBRIGE_STATE=str(root), WEBRIGE_VOICE_WORKER=str(ROOT / 'voice' / 'WebrigeVoice.exe'), PYTHONUTF8='1')
    child = subprocess.Popen([sys.executable, '-B', '-u', str(ROOT / 'bridge_entry.py')], cwd=ROOT,
                             env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding='utf-8', errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return child


class BridgeSupervisor:
    def __init__(self, service, root, port):
        self.service, self.root, self.port = service, root, port
        self.current = None
        self.lock = threading.Lock()
        self.last_auto_restart = float('-inf')
        self.output_log = root / 'transport' / 'data' / 'bridge.log'
        configure_bridge_log(log_file=str(self.output_log))

    def status(self, state, message):
        self.service.ready = state == 'running'
        self.service.emit('bridge', ready=self.service.ready, state=state, message=message)

    def _launch(self):
        if self.current:
            return
        settings = settings_at(self.service.settings_path)
        selected = account_directory(settings)
        if not selected:
            self.status('stopped', '请先在「微信桥接」选择要使用的微信账号。')
            return
        stop_file = self.root / ('bridge-stop-' + secrets.token_hex(10))
        self.service.bind_bridge(selected, secrets.token_hex(32))
        self.status('starting', '正在启动微信桥接，请保持微信客户端已登录。')
        try:
            child = start_transport(self.service, self.root, settings, self.port, stop_file)
        except OSError:
            self.service.bind_bridge()
            self.status('stopped', '启动微信桥接失败。')
            return
        self.current = child, stop_file
        threading.Thread(target=self._watch, args=(child, stop_file), daemon=True).start()

    def _watch(self, child, stop_file):
        output = RotatingFileHandler(self.output_log, maxBytes=LOG_LIMIT, backupCount=2, encoding='utf-8', delay=True)
        output.setFormatter(Formatter('%(asctime)s %(message)s'))
        try:
            for line in child.stdout:
                line = scrub(redact_secrets(line.rstrip('\r\n')))
                if line:
                    output.handle(LogRecord('bridge', INFO, '', 0, line, (), None))
                if line.startswith('WEBRIGE: '):
                    self.service.emit('log', stage='transport', message=line[9:].strip())
        finally:
            output.close()
        exit_code = child.wait()
        child.stdout.close()
        with self.lock:
            if self.current == (child, stop_file):
                account = self.service.bridge_binding[0]
                self.current = None
                self.service.bind_bridge()
                child.stdin.close()
                stop_file.unlink(missing_ok=True)
                if not self.service.stop.is_set():
                    # The transport explicitly requests relaunch with exit 7.
                    # Keep its existing delivery lease if Enter may have landed.
                    now = time.monotonic()
                    if (exit_code == 7 and now - self.last_auto_restart >= 300 and account
                            and account_directory(settings_at(self.service.settings_path)) == account):
                        self.last_auto_restart = now
                        self.service.emit('log', stage='transport', message='微信桥接请求恢复，正在重新连接所选账号。')
                        self._launch()
                        return
                    self.status('stopped', '微信桥接已退出，请检查微信登录状态及诊断。')

    def _stop(self):
        self.service.bind_bridge()
        if self.current:
            child, stop_file = self.current
            self.current = None
            stop_file.touch()
            try:
                child.wait(timeout=6)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            finally:
                child.stdin.close()
                stop_file.unlink(missing_ok=True)
        self.status('stopped', '微信桥接已停止。')

    def command(self, kind):
        with self.lock:
            if kind in ('detach', 'restart_bridge'):
                self._stop()
            if kind in ('attach', 'restart_bridge') and not self.service.stop.is_set():
                self._launch()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--catalog', action='store_true')
    args = parser.parse_args()
    root = args.state.resolve()
    root.mkdir(parents=True, exist_ok=True)
    settings_path = root / 'settings.json'

    def catalog():
        current = settings_at(settings_path)
        emit('catalog', harness=find_harness(current.get('harness', '')), codex=find_codex(current.get('codexPath', '')),
             workspaces=workspaces(harness_home()), **{key: installed_app(key) is not None for key in APPS})

    catalog()
    if args.catalog:
        return
    log_dir = root / 'diagnostics'
    log_dir.mkdir(exist_ok=True)
    log_lock = threading.Lock()

    def report(event, **fields):
        if event in ('log', 'bridge', 'engine', 'error', 'tool'):
            record = {'when': datetime.now().astimezone().isoformat(timespec='seconds'),
                      'event': event}
            for field in ('stage', 'status', 'turn', 'state'):
                if field in fields:
                    record[field] = fields[field]
            if event in ('log', 'bridge', 'error', 'tool') and 'message' in fields:
                record['message'] = fields['message']
            try:
                with log_lock, (log_dir / ('webrige-' + datetime.now().strftime('%Y-%m-%d') + '.jsonl')).open('a', encoding='utf-8') as log:
                    log.write(json.dumps(record, ensure_ascii=False) + '\n')
            except OSError:
                pass
        emit(event, **fields)

    store = Store(root / 'conversations.sqlite3')
    service = ConversationService(secrets.token_hex(32), settings_path, store, report)
    server, http_worker = start_http(service)
    service.harness = EngineRouter(root, service.stop, report, service.permission, {
        'WEBRIGE_TOOL_URL': f'http://127.0.0.1:{server.server_port}/api/webrige/tool',
        'WEBRIGE_TOOL_TOKEN': service.token,
    })
    worker = threading.Thread(target=service.work, daemon=True)
    worker.start()
    catalog_root = root / 'model-catalog'
    catalog_root.mkdir(exist_ok=True)
    catalog_router = EngineRouter(catalog_root, service.stop, emit, lambda _: None, None)
    catalog_worker = threading.Thread(target=service.work_catalog, args=(catalog_router,), daemon=True)
    catalog_worker.start()
    bridge = BridgeSupervisor(service, root, server.server_port)
    discovery_lock = threading.Lock()
    diagnostic_lock = threading.Lock()
    started = time.monotonic()

    def diagnostic(request):
        kind = request['type']
        if not diagnostic_lock.acquire(blocking=False):
            emit('diagnostics_feedback', message='诊断正在运行，请稍候。')
            return
        try:
            current = settings_at(settings_path)
            if kind == 'uia_check':
                result = run_uia(service.bridge_health, account_directory(current))
                emit('uia_check', **result)
                return
            if kind == 'diagnostic_logs':
                emit('diagnostic_logs', items=log_entries(root))
                return
            report_data = snapshot(ROOT, root, current, service.bridge_health, service.last_heartbeat,
                                   service.ready, int(time.monotonic() - started), server.server_port)
            if kind == 'diagnostic_export':
                target = export_logs(root, report_data, request.get('raw') is True)
                emit('diagnostics_feedback', message='诊断包已导出。', path=str(target))
            else:
                emit('diagnostic_report', **report_data)
                emit('diagnostic_logs', items=log_entries(root))
        except (OSError, ValueError, RuntimeError) as error:
            emit('diagnostics_feedback', message='诊断未完成（' + type(error).__name__ + '）。')
        finally:
            diagnostic_lock.release()

    def discover_accounts():
        if not discovery_lock.acquire(blocking=False):
            return
        try:
            rows = discover(settings_at(settings_path), root)
            emit('wechat_accounts', items=rows)
        except (ImportError, OSError, ValueError):
            emit('wechat_accounts', items=[], error='未能读取微信账号目录。')
        finally:
            discovery_lock.release()

    def commands():
        try:
            for line in sys.stdin:
                try:
                    request = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(request, dict):
                    continue
                kind = request.get('type')
                if kind == 'stop':
                    break
                if kind == 'catalog':
                    catalog()
                elif kind == 'wechat_accounts':
                    threading.Thread(target=discover_accounts, daemon=True).start()
                elif kind == 'media_changed':
                    sync_voice(root, settings_at(settings_path))
                elif kind in ('diagnostic_check', 'diagnostic_logs', 'diagnostic_export', 'uia_check'):
                    threading.Thread(target=diagnostic, args=(request,), daemon=True).start()
                elif kind == 'asr_test':
                    def check_audio(filename):
                        try:
                            path = Path(filename)
                            if path.suffix.lower() != '.wav' or not 0 < path.stat().st_size <= 8 * 1024 * 1024:
                                raise ValueError
                            config = asr_runtime(root, settings_at(settings_path))
                            if not (config['VOICE_API_KEY'] and config['VOICE_ENABLED']):
                                emit('asr_test', message='请先启用识别并配置可用的语音 Key。')
                                return
                            sys.path.insert(0, str(ROOT / 'bridge'))
                            from voice import asr_transcribe
                            text = asr_transcribe(path.read_bytes(), config['VOICE_API_KEY'], config['VOICE_MODEL'],
                                                  config['VOICE_BASE_URL'], config['VOICE_TIMEOUT'], config['VOICE_PROVIDER'])
                            emit('asr_test', message=text or '识别接口没有返回文字。')
                        except (ImportError, OSError, ValueError, RuntimeError):
                            emit('asr_test', message='识别测试失败，请核对 WAV 文件、接口地址和 Key。')
                    threading.Thread(target=check_audio, args=(request.get('path', ''),), daemon=True).start()
                elif kind == 'voice_catalog':
                    try:
                        result = subprocess.run([str(ROOT / 'voice' / 'WebrigeVoice.exe'), '--catalog'], capture_output=True,
                                                timeout=10, check=True, encoding='utf-8',
                                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                        emit('voice_catalog', **json.loads(result.stdout))
                    except (OSError, ValueError, subprocess.SubprocessError):
                        emit('voice_catalog', error='无法读取语音设备和音色，请检查语音组件。')
                elif kind == 'voice_preview':
                    def preview_voice():
                        output = root / ('voice-preview-' + secrets.token_hex(8) + '.wav')
                        try:
                            sync_voice(root, settings_at(settings_path))
                            worker_path = ROOT / 'voice' / 'WebrigeVoice.exe'
                            result = subprocess.run([str(worker_path), '--preview', str(root / 'transport'), str(output)],
                                                    timeout=35, capture_output=True,
                                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                            if result.returncode != 0 or not output.is_file():
                                emit('voice_preview', error='试听失败，请保存合成设置并检查 Key、模型和音色。')
                            else:
                                emit('voice_preview', path=str(output))
                        except (OSError, subprocess.SubprocessError):
                            emit('voice_preview', error='无法启动语音试听。')
                    threading.Thread(target=preview_voice, daemon=True).start()
                elif kind in ('attach', 'detach', 'restart_bridge'):
                    bridge.command(kind)
                else:
                    service.desktop(request)
        finally:
            service.stop.set()

    inbox = threading.Thread(target=commands, daemon=True)
    inbox.start()
    try:
        service.stop.wait()
    finally:
        service.stop.set()
        service.wake.set()
        bridge.command('detach')
        server.shutdown()
        server.server_close()
        http_worker.join()
        worker.join()
        catalog_worker.join()
        service.harness.close()
        store.close()


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        emit('error', message=str(error))
        raise SystemExit(1)
