"""DeepSeek Harness ACP adapter. Harness owns model login and tools."""

import base64
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time


def number(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return 0


def desktop_launcher(executable):
    executable = Path(executable).resolve(strict=True)
    resources = executable.parent / 'resources'
    if executable.name.casefold() != 'deepseek harness.exe' or not (resources / 'app.asar').is_file():
        raise ValueError('请选择 DeepSeek Harness.exe。')
    cli = resources / 'app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js'
    return [str(executable), '--expose-internals', str(cli)]


def find_harness(custom=''):
    local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
    candidates = [custom, local / 'Programs/DeepSeek Harness/DeepSeek Harness.exe',
                  Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'DeepSeek Harness/DeepSeek Harness.exe']
    for candidate in candidates:
        if not candidate:
            continue
        try:
            if Path(candidate).is_file():
                return str(candidate)
        except OSError:
            continue
    return ''


def harness_home():
    return Path(os.environ.get('DSH_HOME') or Path.home() / '.dsh')


def workspaces(home):
    try:
        data = json.loads((home / 'storages/workspace.json').read_text(encoding='utf-8-sig'))
        records = data['tables']['workspaces']
        default = data['global'].get('defaultWorkspaceId')
        order = data['global'].get('workspaceIds', [])
        if not isinstance(records, dict) or not isinstance(order, list):
            return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    result = []
    for key in dict.fromkeys([default] + order + list(records)):
        item = records.get(key)
        if not isinstance(item, dict):
            continue
        place = item.get('path')
        if not isinstance(place, str) or not Path(place).is_absolute() or not Path(place).is_dir():
            continue
        result.append({'path': place, 'title': item.get('title') or Path(place).name,
                       'default': key == default, 'lastUsed': number(item.get('updatedAt'))})
    return result


class AcpError(RuntimeError):
    pass


def config_option(options, *names):
    return next((option for option in options if option.get('id') in names or option.get('category') in names), {})


def choices(option):
    result = []
    for entry in option.get('options') or []:
        if isinstance(entry.get('options'), list):
            result.extend(choices(entry))
        elif isinstance(entry.get('value'), str):
            result.append({'id': entry['value'], 'name': entry.get('name') or entry['value'],
                           'description': entry.get('description') or ''})
    return result


class AcpClient:
    """One ACP process at a time. Commands, updates and permission replies share stdio."""

    def __init__(self, child, stopping, on_event, permissions):
        self.child = child
        self.stopping = stopping
        self.on_event = on_event
        self.permissions = permissions
        self.frames = queue.Queue()
        self.sequence = 0
        self.answers = []
        self.tool_calls = {}
        self.active_session = None
        self.inline_images = False
        self.policy_ready = threading.Event()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        self.diagnostics = threading.Thread(target=self.read_diagnostics, daemon=True)
        self.diagnostics.start()

    def read_diagnostics(self):
        if self.child.stderr is not None:
            for line in self.child.stderr:
                if line.strip() == 'WEBRIGE_PERMISSIONS_READY':
                    self.policy_ready.set()

    def read(self):
        try:
            for line in self.child.stdout:
                try:
                    frame = json.loads(line)
                    if isinstance(frame, dict):
                        self.frames.put(frame)
                except (UnicodeError, ValueError):
                    continue
        finally:
            self.frames.put(None)

    def write(self, **fields):
        try:
            self.child.stdin.write(json.dumps(dict(jsonrpc='2.0', **fields), ensure_ascii=False) + '\n')
            self.child.stdin.flush()
        except (ValueError, OSError) as exc:
            raise AcpError('与 DeepSeek Harness 的连接已关闭。') from exc

    def call(self, method, params, timeout=35):
        self.sequence += 1
        sequence = self.sequence
        self.write(id=sequence, method=method, params=params)
        deadline = time.monotonic() + timeout
        while not self.stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AcpError('DeepSeek Harness 等待超时。')
            try:
                frame = self.frames.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if frame is None:
                raise AcpError('DeepSeek Harness 已退出。请检查安装版本与登录状态。')
            if 'method' in frame:
                self.handle(frame)
            elif frame.get('id') == sequence:
                if error := frame.get('error'):
                    message = str(error.get('message', ''))
                    detail = str(error.get('data', ''))
                    searchable = (message + detail).lower()
                    if any(word in searchable for word in ('credential', 'sign-in', '401', 'unauth', 'account', 'model_unavailable')):
                        raise AcpError('请在 DeepSeek Harness 桌面端登录，确认账号可用后重试。')
                    if any(word in searchable for word in ('session', 'not found', 'invalid params')):
                        raise AcpError('该 Harness 会话暂时无法打开。')
                    raise AcpError('DeepSeek Harness 未完成请求，请检查其运行和网络状态。')
                return frame.get('result') or {}
        raise AcpError('已停止。')

    def handle(self, frame):
        method, params = frame.get('method'), frame.get('params') or {}
        if 'id' in frame:
            if method == 'session/request_permission':
                choice = None
                if params.get('sessionId') == self.active_session:
                    requested = params.get('toolCall') or {}
                    tool_call = dict(self.tool_calls.get(requested.get('toolCallId'), {}), **requested)
                    choice = self.permissions(dict(params, toolCall=tool_call))
                reply = {'outcome': 'selected', 'optionId': choice} if choice else {'outcome': 'cancelled'}
                self.write(id=frame['id'], result={'outcome': reply})
            else:
                self.write(id=frame['id'], error={'code': -32601, 'message': 'Method not supported'})
            return
        if method != 'session/update' or params.get('sessionId') != self.active_session:
            return
        update = params.get('update') or {}
        if update.get('sessionUpdate') == 'agent_message_chunk':
            content = update.get('content') or {}
            if content.get('type') == 'text' and isinstance(content.get('text'), str):
                self.answers.append(content['text'])
        elif update.get('sessionUpdate') == 'tool_call':
            if identifier := update.get('toolCallId'):
                self.tool_calls[identifier] = {key: update[key] for key in ('title', 'rawInput') if key in update}
            self.on_event('tool', message=str(update.get('title') or '正在调用工具')[:240])
        elif update.get('sessionUpdate') == 'tool_call_update':
            if record := self.tool_calls.get(update.get('toolCallId')):
                record.update({key: update[key] for key in ('title', 'rawInput') if key in update})

    def prompt(self, identifier, parts):
        self.active_session = identifier
        self.answers = []
        self.tool_calls.clear()
        try:
            done = self.call('session/prompt', {'sessionId': identifier, 'prompt': parts}, timeout=300)
            result = ''.join(self.answers).strip()
            if not result:
                raise AcpError('Harness 没有返回可发送的回复。')
            if done.get('stopReason') == 'cancelled':
                raise AcpError('Harness 已取消这轮回复。')
            return result
        finally:
            self.active_session = None
            self.answers = []
            self.tool_calls.clear()

    def close(self):
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait()
        self.reader.join(timeout=2)
        self.diagnostics.join(timeout=2)
        self.child.stdout.close()
        if self.child.stderr is not None:
            self.child.stderr.close()


class Harness:
    def __init__(self, state, stopping, on_event, permissions, home=None, provider='deepseek-account', tools=None):
        self.state = state
        self.stopping = stopping
        self.on_event = on_event
        self.permissions = permissions
        self.home = home or harness_home()
        self.provider = provider
        self.tools = tools
        self.client = None
        self.signature = ''
        self.loaded = set()

    def workspace(self, settings):
        workspace = settings.get('workspace', '')
        if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
            candidate = next(iter(workspaces(self.home)), None)
            workspace = candidate['path'] if candidate else ''
        if not workspace:
            raise AcpError('请先在 DeepSeek Harness 打开一个项目，或在「引擎」选择工作区。')
        return str(Path(workspace).resolve(strict=True))

    def ensure(self, settings, system):
        executable = find_harness(settings.get('harness', ''))
        if not executable:
            raise AcpError('未找到 DeepSeek Harness。可在「引擎」里选择安装位置。')
        workspace = self.workspace(settings)
        model = settings.get('model', '') or 'deepseek-v4-flash'
        try:
            selected = json.loads(settings.get('modelChoice') or 'null')
            if (isinstance(selected, list) and len(selected) == 2 and selected[0] == self.provider
                    and isinstance(selected[1], str) and selected[1]):
                model = selected[1]
        except (TypeError, ValueError):
            pass
        mode = 'read-only' if settings.get('permission') == 'read-only' else 'workspace-write'
        stamp = hashlib.sha256(json.dumps([executable, workspace, system, self.provider, model, mode],
                                         ensure_ascii=False).encode('utf-8')).hexdigest()
        if self.client and self.signature == stamp and self.client.child.poll() is None:
            return workspace, stamp
        self.close()
        patch = self.state / 'webrige-harness.json'
        guard = Path(__file__).with_name('harness_permissions.mjs').resolve(strict=True)
        rows = [{'id': 'acp', 'config': {'provider': self.provider, 'model': model}},
                {'id': 'system-prompt', 'config': {'personaPrefix': system}},
                {'id': 'sandbox-policy', 'config': {'mode': mode, 'workspaceRoot': workspace}},
                {'id': 'approval', 'config': {'policy': 'ask'}},
                {'insert': [{'id': 'webrige-tool-permissions', 'name': guard.as_uri(),
                             'config': {'workspace': workspace, 'trusted': mode == 'workspace-write'}}]}]
        patch.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith(
               ('DSH_', 'ELECTRON_', 'NODE_OPTIONS', 'NODE_PATH', 'WEBRIGE_DEEPSEEK'))}
        env.update(DSH_HOME=str(self.home), ELECTRON_RUN_AS_NODE='1', DSH_PERMISSION_MODE=mode)
        argv = desktop_launcher(executable) + ['--profile', 'webrige']
        if not (self.home / 'profiles/webrige/package.json').is_file():
            argv.extend(['--from-default-profile', 'acp'])
        argv.extend(['--patch', str(patch)])
        process = subprocess.Popen(argv, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, encoding='utf-8', errors='replace',
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.client = AcpClient(process, self.stopping, self.on_event, self.permissions)
        try:
            initialized = self.client.call('initialize', {'protocolVersion': 1, 'clientCapabilities': {},
                                                          'clientInfo': {'name': 'Webrige', 'version': '0.4.1'}})
            self.client.inline_images = (initialized.get('agentCapabilities', {}).get('promptCapabilities', {})
                                         .get('image') is True)
            if not self.client.policy_ready.wait(3):
                raise AcpError('Harness 未能加载 Webrige 的工具授权规则。请检查 Harness 版本。')
        except BaseException:
            self.close()
            raise
        self.signature = stamp
        self.on_event('engine', message='DeepSeek Harness 已连接', workspace=workspace)
        return workspace, stamp

    def select_config(self, session, options, model='', reasoning=''):
        for names, value in ((('model',), model), (('reasoning_effort', 'thought_level'), reasoning)):
            if not value:
                continue
            option = config_option(options, *names)
            if value == option.get('currentValue'):
                continue
            if value not in {item['id'] for item in choices(option)}:
                raise AcpError('当前 Harness 未提供所选的模型或推理程度，请刷新「模型与推理」。')
            updated = self.client.call('session/set_config_option', {'sessionId': session, 'configId': option['id'], 'value': value})
            options = updated.get('configOptions', options)
        return options

    def catalog(self, settings, system, selected=''):
        workspace, _ = self.ensure(settings, system)
        session = self.client.call('session/new', {'cwd': workspace, 'mcpServers': []})
        identifier = session['sessionId']
        try:
            options = session.get('configOptions', [])
            if selected:
                options = self.select_config(identifier, options, selected)
            model = config_option(options, 'model')
            reasoning = config_option(options, 'reasoning_effort', 'thought_level')
            return {'models': choices(model), 'reasoning': choices(reasoning),
                    'currentModel': model.get('currentValue', ''), 'currentReasoning': reasoning.get('currentValue', '')}
        finally:
            self.client.call('session/close', {'sessionId': identifier})

    def mcp_servers(self):
        if not self.tools:
            return []
        script = Path(__file__).with_name('wechat_tools.py').resolve(strict=True)
        return [{'name': 'webrige_wechat', 'command': sys.executable, 'args': ['-B', str(script)],
                 'env': [{'name': key, 'value': value} for key, value in self.tools.items()]}]

    def execute(self, settings, system, previous, remember, text, context, attachments=()):
        workspace, stamp = self.ensure(settings, system)
        model, reasoning = settings.get('modelChoice', ''), settings.get('reasoning', '')
        if model or reasoning:
            stamp += ':' + hashlib.sha256(json.dumps([model, reasoning]).encode('utf-8')).hexdigest()
        saved = previous(stamp)
        identifier = saved or ''
        try:
            if identifier and identifier not in self.loaded:
                try:
                    self.client.call('session/resume', {'sessionId': identifier, 'cwd': workspace,
                                                        'mcpServers': self.mcp_servers()})
                except AcpError:
                    if self.stopping.is_set() or self.client.child.poll() is not None:
                        raise
                    identifier = ''
            if not identifier:
                response = self.client.call('session/new', {'cwd': workspace, 'mcpServers': self.mcp_servers()})
                identifier = response['sessionId']
                self.select_config(identifier, response.get('configOptions', []), model, reasoning)
                remember(stamp, identifier)
            self.loaded.add(identifier)
            parts = [{'type': 'text', 'text': context(new=not saved or identifier != saved)},
                     {'type': 'text', 'text': text}]
            for item in attachments:
                location = Path(item['path'])
                mime = item['mime']
                parts.append({'type': 'resource_link', 'uri': location.as_uri(), 'name': item['name'], 'mimeType': mime})
                if self.client.inline_images and mime.startswith('image/') and location.stat().st_size <= 8 * 1024 * 1024:
                    parts.append({'type': 'image', 'data': base64.b64encode(location.read_bytes()).decode('ascii'),
                                  'mimeType': mime})
            return self.client.prompt(identifier, parts)
        except (AcpError, OSError):
            self.close()
            raise

    def close(self):
        if self.client:
            self.client.close()
            self.client = None
        self.loaded.clear()
