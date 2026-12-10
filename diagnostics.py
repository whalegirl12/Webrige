"""Local Webrige self-checks, diagnostic logs and support archives."""

import ctypes
from datetime import datetime
import importlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
from zipfile import ZipFile, ZIP_DEFLATED

# The embedded Python's ._pth excludes the script directory in --uia mode.
if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from acp_client import find_harness, harness_home
from codex_client import find_codex
from desktop_client import APPS, installed_app
from wechat_accounts import account_directory


REQUIRED_MODULES = ('sqlite3', 'ssl', 'PIL', 'psutil', 'uiautomation', 'win32gui', 'winsdk.windows.media.ocr', 'wechatauto')
RUNTIME_FILES = ('python/python.exe', 'python/python312.dll', 'python/python312.zip',
                 'persona-runtime/node.exe', 'persona-runtime/persona.cjs', 'bridge_entry.py',
                 'harness_permissions.mjs', 'libraries/pypdf-7.2.0-py3-none-any.whl', 'voice/WebrigeVoice.exe')
LOG_LIMIT = 4 * 1024 * 1024


def _hidden(command, timeout):
    return subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace',
                          timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def uia_probe(handle, selected):
    """Inspect the exact Bridge HWND without focusing it or sending input."""
    import psutil
    import win32gui
    import win32process
    from wechatauto.uia_driver import WeChatUIA

    hwnd = int(handle)
    if not hwnd or not win32gui.IsWindow(hwnd):
        return {'ok': False, 'detail': '锁定窗口已经关闭，请打开所选账号的微信主窗口。'}
    if ctypes.windll.user32.IsHungAppWindow(ctypes.c_void_p(hwnd)):
        return {'ok': False, 'detail': '微信主窗口无响应。微信恢复后可重新检查原生 UIA。'}
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    try:
        process = psutil.Process(pid)
        executable = process.name().lower()
        owners = {parent.parent for file in process.open_files() for parent in Path(file.path).parents
                  if parent.name.lower() == 'db_storage'}
    except psutil.AccessDenied:
        return {'ok': False, 'detail': 'Windows 拒绝读取微信主进程的账号归属，发送尚不可用。请检查微信和 Webrige 是否由同一 Windows 用户以相同权限运行。'}
    if executable not in {'weixin.exe', 'wechat.exe'} or len(owners) != 1 or next(iter(owners)).name != selected:
        return {'ok': False, 'detail': '无法证明这个微信窗口属于所选账号。'}
    layout = WeChatUIA(hwnd=hwnd).describe_layout()
    anchors = layout.get('anchors', {})
    if not anchors.get('main_window') or not any(anchors.get(name) for name in ('session_list', 'search_box', 'chat_input')):
        return {'ok': False, 'detail': '窗口已核验，但读不到 UIA 会话控件。请展开所选账号的微信主窗口。'}
    controls = [title for key, title in (('session_list', '会话列表'), ('search_box', '搜索框'), ('chat_input', '聊天输入框'))
                if anchors.get(key)]
    return {'ok': True, 'detail': '所选账号的微信控件树可读。已检测到：' + '、'.join(controls) + '。'}


def run_uia(health, selected):
    if health.get('accountDir') != selected or not health.get('windowVerified'):
        return {'ok': False, 'detail': '尚未核验所选账号的窗口，请打开该账号的微信主窗口并启动桥接。'}
    try:
        probe = _hidden([sys.executable, '-B', __file__, '--uia',
                         str(health.get('windowHandle') or 0), selected], 12)
        return json.loads(probe.stdout.splitlines()[-1])
    except (IndexError, OSError, ValueError, subprocess.SubprocessError):
        return {'ok': False, 'detail': 'UIA 检查失败或超时，请展开微信主窗口再试。'}


def read_wechat_elevation(bound_pid):
    """Read the bound process token, or preflight a single visible WeChat process."""
    if os.name != 'nt':
        return None
    import psutil
    import pywintypes
    import win32api
    import win32con
    import win32gui
    import win32process
    import win32security

    def session(pid):
        value = ctypes.c_ulong()
        return value.value if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(value)) else None

    current = session(os.getpid())
    if current is None:
        return None

    def wechat_process(pid):
        try:
            return session(pid) == current and psutil.Process(pid).name().casefold() in {'weixin.exe', 'wechat.exe'}
        except (OSError, psutil.Error):
            return False

    def candidate(hwnd, pids):
        if win32gui.IsWindowVisible(hwnd) and not win32gui.GetWindow(hwnd, win32con.GW_OWNER):
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if pid not in pids and wechat_process(pid):
                pids.add(pid)

    try:
        if bound_pid:
            if not wechat_process(bound_pid):
                return None
            pid = bound_pid
        else:
            candidates = set()
            win32gui.EnumWindows(candidate, candidates)
            if len(candidates) != 1:
                return None
            pid = candidates.pop()
        process = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
            try:
                return bool(win32security.GetTokenInformation(token, win32security.TokenElevation))
            finally:
                token.Close()
        finally:
            process.Close()
    except (OSError, pywintypes.error):
        return None


def wechat_permission_check(bridge_elevated, wechat_elevated, preflight):
    labels = {True: '管理员权限', False: '普通权限', None: '未确认'}
    compatible = None if bridge_elevated is None or wechat_elevated is None else bridge_elevated or not wechat_elevated
    detail = f'微信：{labels[wechat_elevated]} · 桥接：{labels[bridge_elevated]}'
    if compatible is False:
        detail += '。微信权限更高，Windows 可能拦截界面操作。请用普通权限重新打开微信。'
    if preflight:
        detail += '（按 Webrige 启动权限预检）'
    return {'name': '微信桥接权限', 'ok': compatible, 'detail': detail}


def path_info(install, state):
    result = []
    for label, path in (('安装目录', install), ('数据目录', state), ('程序设置', state / 'settings.json'),
                        ('内核日志', state / 'diagnostics'), ('桥接日志', state / 'transport/data/transport.log'),
                        ('聊天记录库', state / 'conversations.sqlite3'), ('备份目录', state.with_name(state.name + '-backups'))):
        total = 0
        try:
            exists = path.exists()
            if path.is_file():
                total = path.stat().st_size
            elif exists:
                for directory, folders, files in os.walk(path):
                    folders[:] = [name for name in folders if not (Path(directory) / name).is_symlink()]
                    for name in files:
                        try:
                            total += (Path(directory) / name).stat().st_size
                        except OSError:
                            continue
        except OSError:
            exists = False
        result.append({'name': label, 'path': str(path), 'bytes': total if exists else None})
    return result


def snapshot(install, state, settings, health, last_seen, ready, uptime, port):
    rows = []
    def add(name, ok, detail):
        rows.append({'name': name, 'ok': bool(ok), 'detail': detail})

    online = last_seen is not None and time.monotonic() - last_seen < 60
    selected = account_directory(settings)
    matching = bool(online and selected and health.get('accountDir') == selected)
    add('本地内核', True, f'端口 {port} · 已运行 {uptime} 秒')
    add('桥接在线', online, f'最后心跳 {int(time.monotonic() - last_seen)} 秒前' if online else '没有近期心跳。请到「微信桥接」查看。')
    add('接收监听', online and ready, '微信消息监听正在运行。' if online and ready else '尚未收到消息监听就绪状态。')
    missing = []
    for module in REQUIRED_MODULES:
        try:
            importlib.import_module(module)
        except Exception:
            missing.append(module)
    add('Python 依赖', not missing, '可以加载 ' + str(len(REQUIRED_MODULES)) + ' 个核心依赖。' if not missing else '加载失败：' + '、'.join(missing))
    verified = matching and health.get('windowVerified')
    bound_pid = health.get('wechatPid', 0) if verified else 0
    bridge_elevated = health.get('bridgeElevated') if online else bool(
        os.name == 'nt' and ctypes.windll.shell32.IsUserAnAdmin())
    rows.append(wechat_permission_check(bridge_elevated, read_wechat_elevation(bound_pid), not online))
    window = health.get('windowState') if matching else ''
    add('微信窗口', window in {'可见', '已最小化'}, window or '尚未收到所选账号的窗口状态。')
    reason = health.get('accountReason') if matching else ''
    account = health.get('accountName') or selected
    add('微信账号', verified, (account + ' · ' + (reason or '窗口归属已核验')) if verified else
        (reason or ('等待核验所选账号。' if selected else '请先选择收发消息的微信账号。')))
    uia = verified and health.get('uiaReady')
    add('UIA 可用', uia, '桥接能读取所选账号的窗口控件。' if uia else '控件树未就绪。请用「UIA 自检」读取所选账号的控件树。')
    ffmpeg = (matching and health.get('ffmpeg')) or bool(shutil.which('ffmpeg') or
        (install / 'ffmpeg.exe').is_file() or list((install / 'python/Lib/site-packages/imageio_ffmpeg/binaries').glob('ffmpeg*.exe')))
    add('FFmpeg', ffmpeg, '转换微信媒体的组件可用。' if ffmpeg else '当前未检测到 FFmpeg，部分微信媒体转换可能受影响。')
    engine = settings.get('engine', 'deepseek')
    if isinstance(engine, str) and engine in APPS:
        label = APPS[engine][0]
        installed = bool(installed_app(engine))
        add('模型引擎', installed, '已找到 ' + label + ' Windows 客户端。' if installed else
            '未找到 ' + label + ' Windows 客户端。')
        if installed:
            rows.append({'name': '模型账号', 'ok': None,
                         'detail': '请在 ' + label + ' 确认登录，再用本机试聊验证。'})
        else:
            add('模型账号', False, '请先安装并登录 ' + label + '。')
    elif engine in ('codex', 'deepseek'):
        if engine == 'codex':
            label = 'Codex'
            installed = bool(find_codex(settings.get('codexPath', '')))
            account_path = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'auth.json'
        else:
            label = 'DeepSeek Harness'
            installed = bool(find_harness(settings.get('harness', '')))
            account_path = harness_home() / '.credentials.yaml'
        add('模型引擎', installed, '已找到 ' + label + '。' if installed else '未找到 ' + label + '。')
        signed_in = installed and account_path.is_file()
        add('模型账号', signed_in, '检测到 ' + label + ' 登录记录，有效性以实际请求为准。' if signed_in else
            '请在 ' + label + ' 桌面端登录。')
    else:
        add('模型引擎', False, '请在「模型与推理」选择可用引擎。')
    absent = [name for name in RUNTIME_FILES if not (install / name).is_file()]
    add('运行时清单', not absent, 'Python、Node.js、文档和语音组件齐备。' if not absent else '缺少：' + '、'.join(absent))
    wheelhouse = any((install / name).is_dir() for name in ('wheelhouse', 'runtime/wheelhouse', 'python/wheelhouse'))
    add('打包完整性', not absent and not wheelhouse, '运行组件齐备，安装目录无额外 wheelhouse。' if not absent and not wheelhouse else
        '安装包内含额外 wheelhouse。' if wheelhouse else '安装目录缺少运行组件。')
    try:
        bridge_version = version('wechatauto-replica')
    except PackageNotFoundError:
        bridge_version = '未找到'
    node = '未找到'
    try:
        node = _hidden([str(install / 'persona-runtime/node.exe'), '--version'], 3).stdout.strip() or node
    except (OSError, subprocess.SubprocessError):
        pass
    runtime = f"Python {platform.python_version()} · Node.js {node}\nWeChat Auto {bridge_version} · 端口 {port}"
    return {'items': rows, 'paths': path_info(install, state), 'runtime': runtime}


def log_files(state):
    core = sorted((state / 'diagnostics').glob('webrige-*.jsonl'))[-3:]
    data = state / 'transport/data'
    bridge = sorted(data.glob('transport.log*'), key=lambda p: (p.name != 'transport.log', p.name))[:3]
    bridge += sorted(data.glob('bridge.log*'))[:3]
    bridge = bridge + [data / name for name in ('transport-boot.log', 'bridge-crash.log',
                                                   'bridge-hang.log', 'uia-fault.log', 'uia-selftest.log')]
    return [(path, source) for files, source in ((core, '内核'), (bridge, '桥接')) for path in files if path.is_file()]


def lines(path):
    try:
        with path.open('rb') as stream:
            offset = max(0, stream.seek(0, os.SEEK_END) - LOG_LIMIT)
            stream.seek(offset)
            if offset:
                stream.readline()
            return stream.read(LOG_LIMIT).decode('utf-8', errors='replace').splitlines()
    except OSError:
        return []


def log_entries(state):
    entries = []
    for path, source in log_files(state):
        for line in lines(path)[-2000:]:
            if source == '内核':
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    text = row.get('message') or ' · '.join(row.get(key, '') for key in ('event', 'stage', 'status')).strip(' ·')
                    entries.append({'time': row.get('when', '')[:19], 'source': source, 'text': text[:500],
                                    'error': row.get('event') == 'error' or row.get('status') in {'failed', 'error', 'uncertain'}})
            elif line.strip():
                entries.append({'time': line[:19] if line[:4].isdigit() else '', 'source': source, 'text': line[:500],
                                'error': any(word in line.lower() for word in ('error', 'warn', '失败', '异常', '不确定', '超时', '✗'))})
    entries.sort(key=lambda row: row['time'])
    return entries[-5000:]


def export_logs(state, report, raw):
    folder = state / 'diagnostics'
    folder.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime('Webrige-诊断-%Y%m%d-%H%M%S-%f.zip')
    target = folder / name
    with ZipFile(target, 'x', compression=ZIP_DEFLATED) as archive:
        safe = {'runtime': report['runtime'], 'checks': [{'name': row['name'], 'ok': row['ok']} for row in report['items']],
                'sizes': [{'name': row['name'], 'bytes': row['bytes']} for row in report['paths']]}
        archive.writestr('diagnostics.json', json.dumps(safe, ensure_ascii=False, indent=2))
        for path, source in log_files(state):
            entries = lines(path)
            if not raw:
                if source == '桥接':
                    entries = [match.group(0) for line in entries if (match := re.search(
                        r'\[(?:delivery|sticker)\] stage=[a-z_]+ result=[a-z_]+(?: reason=[a-z0-9_:-]+)?', line))]
                else:
                    safe_entries = []
                    for line in entries:
                        try:
                            entry = json.loads(line)
                            safe_entries.append(json.dumps({key: entry[key] for key in ('when', 'event', 'stage', 'status', 'state')
                                                            if key in entry}, ensure_ascii=False))
                        except (ValueError, TypeError):
                            continue
                    entries = safe_entries
            archive.writestr(('core/' if source == '内核' else 'bridge/') + path.name, '\n'.join(entries))
    return target


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        print(json.dumps(uia_probe(sys.argv[2], sys.argv[3]), ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'ok': False, 'detail': '无法读取所选窗口的 UIA 控件（' + type(error).__name__ + '）。'},
                         ensure_ascii=False))
