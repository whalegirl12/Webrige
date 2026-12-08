"""DeepSeek Harness ACP adapter. Harness owns model login and tools."""

import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time


IMAGE_FORMATS = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
INLINE_IMAGE_BYTES = 8 * 1024 * 1024

# 模型「说要去查」却没调用任何工具时，用户会一直等。只抓明确的承诺句，
# 闲聊里的「我在看月亮」这类不能误判（宁可漏，不可误触发一轮重跑）。
PROMISE = re.compile(
    r'(?:我|让我|等我|等会|等下)[^。！？\n]{0,6}(?:去|来)[^。！？\n]{0,3}(?:查|搜|看|确认|核实|找)'
    r'|(?:我这就|马上|立刻|现在就|稍后|待会|等会儿)[^。！？\n]{0,8}(?:查|搜|看|确认|核实|找|去|给你|告诉你)'
    r'|(?:查|搜)(?:一下|一查|一搜)?[^。！？\n]{0,4}(?:再|然后)[^。！？\n]{0,6}(?:给你|告诉你|回你|回复你)'
    r'|(?:查|搜)(?:一下|一查|一搜)?[^。！？\n]{0,4}(?:再|后|完)[^。！？\n]{0,4}(?:告诉|说|回)(?:你|您)'
    r'|请?稍等|稍等一下|等我一下|等我一会儿|马上回来'
)
PROMISE_NOTE = (
    '你上一条回复承诺要去查/让用户稍等，但本轮没有调用任何工具，用户不会再收到后续消息。'
    '现在立刻用本轮可用的工具完成（例如 web_search 查资料、computer_info 看本机），然后在同一条回复里给出结果；'
    '如果确实做不到，就直接说明做不到，不要再说「稍等」「我去查」「随后告诉你」。')


def selected_model(value):
    try:
        pair = json.loads(value or 'null')
    except (TypeError, ValueError):
        return '', ''
    if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(item, str) and item for item in pair):
        return '', ''
    return tuple(pair)


def inline_image(path, mime):
    if mime not in IMAGE_FORMATS:
        return None
    try:
        if path.stat().st_size <= INLINE_IMAGE_BYTES:
            data = path.read_bytes()
            if not data:
                return None
        else:
            from PIL import Image, ImageOps

            with Image.open(path) as original:
                photo = ImageOps.exif_transpose(original)
                photo.thumbnail((2048, 2048))
                with BytesIO() as buffer:
                    photo.convert('RGB').save(buffer, 'JPEG', quality=88)
                    data = buffer.getvalue()
            mime = 'image/jpeg'
    except (ImportError, OSError, ValueError):
        return None
    if len(data) > INLINE_IMAGE_BYTES:
        return None
    return {'type': 'image', 'data': base64.b64encode(data).decode('ascii'), 'mimeType': mime}


def number(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        return 0


def desktop_launcher(executable):
    executable = Path(executable).resolve(strict=True)
    if not executable.is_file():
        raise ValueError('请选择引擎程序文件。')
    resources = executable.parent / 'resources'
    name = executable.name.casefold()
    if name == 'deepseek harness.exe' and (resources / 'app.asar').is_file():
        cli = resources / 'app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js'
    elif name == 'dsh desktop.exe':
        cli = resources / 'app/lib/desktop-cli.js'
        if not cli.is_file() or not (resources / 'app/node_modules/@deepseek-ai/dsh/lib/bin.js').is_file():
            raise ValueError('DSH Desktop 缺少随附的 Harness 命令行组件。')
    else:
        raise ValueError('请选择受支持的 DeepSeek Harness.exe 或 DSH Desktop.exe。')
    return [str(executable), '--expose-internals', str(cli)]


def dsh_desktop_shortcuts():
    if os.name != 'nt':
        return []
    try:
        import pythoncom
        from win32com.shell import shell, shellcon
    except ImportError:
        return []
    targets = []
    pythoncom.CoInitialize()
    try:
        for folder in (shellcon.CSIDL_PROGRAMS, shellcon.CSIDL_COMMON_PROGRAMS):
            try:
                shortcut = Path(shell.SHGetFolderPath(0, folder, None, 0)) / 'DSH Desktop.lnk'
                if not shortcut.is_file():
                    continue
                link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                                  shell.IID_IShellLink)
                link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(shortcut))
                target, _ = link.GetPath(0)
                if target and Path(target).is_absolute() and Path(target).name.casefold() == 'dsh desktop.exe':
                    targets.append(target)
            except (OSError, pythoncom.com_error):
                continue
    finally:
        pythoncom.CoUninitialize()
    return targets


def find_harness(custom=''):
    local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
    program_files = Path(os.environ.get('ProgramFiles', 'C:/Program Files'))
    candidates = [custom, local / 'Programs/DeepSeek Harness/DeepSeek Harness.exe',
                  program_files / 'DeepSeek Harness/DeepSeek Harness.exe',
                  local / 'Programs/DSH Desktop/DSH Desktop.exe', program_files / 'DSH Desktop/DSH Desktop.exe']

    def first_usable(paths):
        for candidate in filter(None, paths):
            try:
                return desktop_launcher(candidate)[0]
            except (OSError, TypeError, ValueError):
                continue
        return ''

    return first_usable(candidates) or first_usable(dsh_desktop_shortcuts())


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


class SessionResumeError(AcpError):
    """A saved session could not be resumed."""


class MissingSessionError(SessionResumeError):
    """The engine explicitly reported that the saved session no longer exists."""


def session_missing(error):
    data = error.get('data')
    if isinstance(data, dict) and data.get('code') in ('session_not_found', 'session_expired'):
        return True
    message = str(error.get('message') or '').strip().casefold()
    return bool(re.fullmatch(
        r'(?:unknown session|no such session)(?::\s*\S+)?'
        r'|session(?:\s+[\w.-]+)?\s+(?:not found|does not exist|(?:has )?expired)(?::\s*\S+)?[.!]?',
        message))


class TurnInterrupted(Exception):
    """A newer message has replaced a reply that has not been sent."""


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


def acp_error_message(error):
    detail = (str(error.get('message', '')) + ' ' + str(error.get('data', ''))).casefold()
    credential_error = any(term in detail for term in (
        'credential', 'api key', 'api_key', 'sign-in', 'sign in', 'log in', 'logged in', 'unauth', '401'))
    if 'deepseek_api_key' in detail or (credential_error and 'deepseek-official' in detail):
        return ('所选模型使用 DeepSeek API Key。请在模型列表选带「DSH 账号」的版本，'
                '或在 DSH 配置此 API Key。')
    if 'model_unavailable' in detail or 'model unavailable' in detail:
        return '当前模型在 DSH 中不可用，请刷新「模型与推理」并选择可用的模型。'
    if 'transport' in detail or 'econn' in detail or 'network' in detail or 'socket' in detail:
        return 'DSH 账号服务连接失败（网络或服务端波动），这条没有发出去，请稍后重试。'
    if credential_error:
        if 'deepseek-account' in detail or any(term in detail for term in ('sign-in', 'sign in', 'log in', 'logged in')):
            return 'DSH 账号登录状态不可用，请在 DSH Desktop 确认登录后重试。'
        return '所选模型的认证失败，请检查 DSH 中这个模型对应的登录状态或 API Key。'
    if any(term in detail for term in ('session', 'not found', 'invalid params')):
        return '该 Harness 会话暂时无法打开。'
    return 'DeepSeek Harness 未完成请求，请检查其运行和网络状态。'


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
        self.turn_tools = 0
        self.last_tools = 0
        self.active_session = None
        self.control = None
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
            if self.control and self.control.cancelled.is_set():
                if self.active_session:
                    try:
                        self.write(method='session/cancel', params={'sessionId': self.active_session})
                    except AcpError:
                        pass
                raise TurnInterrupted()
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
                    if method == 'session/resume' and isinstance(error, dict) and session_missing(error):
                        raise MissingSessionError('DeepSeek Harness 的原会话已失效。')
                    raise AcpError(acp_error_message(error))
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
            self.turn_tools += 1
            title = str(update.get('title') or '').casefold()
            if self.control and update.get('kind') not in {'read', 'search', 'fetch', 'think'} and not any(
                    title == name or title.endswith('__' + name) for name in ('ocr', 'computer_info', 'read', 'glob', 'grep')):
                self.control.protect()
            if identifier := update.get('toolCallId'):
                self.tool_calls[identifier] = {key: update[key] for key in ('title', 'rawInput') if key in update}
            self.on_event('tool', message=str(update.get('title') or '正在调用工具')[:240])
        elif update.get('sessionUpdate') == 'tool_call_update':
            if record := self.tool_calls.get(update.get('toolCallId')):
                record.update({key: update[key] for key in ('title', 'rawInput') if key in update})

    def prompt(self, identifier, parts, control=None):
        self.active_session = identifier
        self.control = control
        self.answers = []
        self.tool_calls.clear()
        self.turn_tools = 0
        try:
            done = self.call('session/prompt', {'sessionId': identifier, 'prompt': parts}, timeout=300)
            self.last_tools = self.turn_tools
            result = ''.join(self.answers).strip()
            if not result:
                raise AcpError('Harness 没有返回可发送的回复。')
            if done.get('stopReason') == 'cancelled':
                raise AcpError('Harness 已取消这轮回复。')
            return result
        finally:
            self.active_session = None
            self.control = None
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
        self.loaded = {}
        self.ensure_lock = threading.Lock()

    def prewarm(self, settings, system=''):
        """空闲时先把 ACP 服务进程拉起来，第一条消息就不用再等冷启动。"""
        self.ensure(settings, system or '')

    def workspace(self, settings):
        workspace = settings.get('workspace', '')
        if not Path(workspace).is_absolute() or not Path(workspace).is_dir():
            candidate = next(iter(workspaces(self.home)), None)
            workspace = candidate['path'] if candidate else ''
        if not workspace:
            raise AcpError('请先在 DeepSeek Harness 打开一个项目，或在「引擎」选择工作区。')
        return str(Path(workspace).resolve(strict=True))

    def configured_model(self, settings):
        provider, selected = selected_model(settings.get('modelChoice'))
        return selected if provider == self.provider else (settings.get('model', '') or 'deepseek-v4-flash')

    def ensure(self, settings, system):
        with self.ensure_lock:
            return self._ensure_locked(settings, system)

    def _ensure_locked(self, settings, system):
        executable = find_harness(settings.get('harness', ''))
        if not executable:
            raise AcpError('未找到可用的 DeepSeek Harness 或 DSH Desktop。可在「模型与推理 → 高级设置」选择引擎程序。')
        workspace = self.workspace(settings)
        model = self.configured_model(settings)
        mode = 'read-only' if settings.get('permission') == 'read-only' else 'workspace-write'
        scope = settings.get('capability', 'owner')
        binding_text = getattr(system, 'binding_text', system)
        stamp = hashlib.sha256(json.dumps([executable, workspace, binding_text, settings.get('persona'), self.provider, model, mode, scope],
                                         ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
        signature = (stamp, system)
        if self.client and self.signature == signature and self.client.child.poll() is None:
            return workspace, stamp
        self.close()
        patch = self.state / 'webrige-harness.json'
        guard = Path(__file__).with_name('harness_permissions.mjs').resolve(strict=True)
        rows = [{'id': 'acp', 'config': {'provider': self.provider, 'model': model}},
                {'id': 'system-prompt', 'config': {'personaPrefix': system}},
                {'id': 'sandbox-policy', 'config': {'mode': mode, 'workspaceRoot': workspace}},
                {'id': 'approval', 'config': {'policy': 'ask'}},
                {'insert': [{'id': 'webrige-tool-permissions', 'name': guard.as_uri(),
                             'config': {'workspace': workspace, 'trusted': mode == 'workspace-write', 'scope': scope}}]}]
        patch.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith(
               ('DSH_', 'ELECTRON_', 'NODE_OPTIONS', 'NODE_PATH', 'WEBRIGE_DEEPSEEK'))}
        env.update(DSH_HOME=str(self.home), ELECTRON_RUN_AS_NODE='1', DSH_PERMISSION_MODE=mode)
        profile = 'webrige' if scope == 'owner' else 'webrige-restricted'
        argv = desktop_launcher(executable) + ['--profile', profile]
        if not (self.home / 'profiles' / profile / 'package.json').is_file():
            argv.extend(['--from-default-profile', 'acp'])
        argv.extend(['--patch', str(patch)])
        process = subprocess.Popen(argv, cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, encoding='utf-8', errors='replace',
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.client = AcpClient(process, self.stopping, self.on_event, self.permissions)
        try:
            initialized = self.client.call('initialize', {'protocolVersion': 1, 'clientCapabilities': {},
                                                          'clientInfo': {'name': 'Webrige', 'version': '1.0'}})
            self.client.inline_images = (initialized.get('agentCapabilities', {}).get('promptCapabilities', {})
                                         .get('image') is True)
            if not self.client.policy_ready.wait(3):
                raise AcpError('Harness 未能加载 Webrige 的工具授权规则。请检查 Harness 版本。')
        except BaseException:
            self.close()
            raise
        self.signature = signature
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
            if config_option(options, *names).get('currentValue') != value:
                raise AcpError('DeepSeek Harness 未确认所选的模型或推理档位。')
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
            models = choices(model)
            labels = {'deepseek-account': 'DSH 账号', 'deepseek-official': 'API Key'}
            for item in models:
                provider, _ = selected_model(item['id'])
                if provider in labels:
                    item['name'] += ' · ' + labels[provider]
            return {'models': models, 'reasoning': choices(reasoning),
                    'currentModel': model.get('currentValue', ''), 'currentReasoning': reasoning.get('currentValue', '')}
        finally:
            self.client.call('session/close', {'sessionId': identifier})

    def mcp_servers(self, scope='owner'):
        if not self.tools or scope == 'chat':
            return []
        script = Path(__file__).with_name('wechat_tools.py').resolve(strict=True)
        return [{'name': 'webrige_wechat', 'command': sys.executable, 'args': ['-B', str(script)],
                 'env': [{'name': key, 'value': value}
                         for key, value in dict(self.tools, WEBRIGE_TOOL_SCOPE=scope).items()]}]

    def vision_model(self, options, model_choice):
        selected_provider, _ = selected_model(model_choice)
        if selected_provider and selected_provider != self.provider:
            return ''
        available = {selected_model(option['id']): option['id'] for option in choices(config_option(options, 'model'))}
        for model in ('deepseek-flash', 'deepseek-v4-flash-vision-exp'):
            if choice := available.get((self.provider, model)):
                return choice
        return ''

    def open_session(self, identifier, workspace, mcp):
        params = {'cwd': workspace, 'mcpServers': mcp}
        if not identifier:
            response = self.client.call('session/new', params)
            identifier = response['sessionId']
            self.loaded[identifier] = response.get('configOptions', [])
        elif identifier not in self.loaded:
            try:
                response = self.client.call('session/resume', dict(params, sessionId=identifier))
            except MissingSessionError:
                raise
            except AcpError as error:
                raise SessionResumeError('DeepSeek Harness 暂时无法恢复原来的会话，本轮未提交。') from error
            self.loaded[identifier] = response.get('configOptions', [])
        return identifier, self.loaded[identifier]

    def execute(self, settings, system, previous, remember, text, context, attachments=(), control=None):
        workspace, stamp = self.ensure(settings, system)
        mcp = self.mcp_servers(settings.get('capability', 'owner'))
        model, reasoning = settings.get('modelChoice', ''), settings.get('reasoning', '')
        images = {item['path']: inline_image(Path(item['path']), item['mime'])
                  for item in attachments if item['mime'].startswith('image/')}
        if model or reasoning:
            stamp += ':' + hashlib.sha256(json.dumps([model, reasoning]).encode('utf-8')).hexdigest()
        saved = previous(stamp)
        try:
            try:
                identifier, options = self.open_session(saved, workspace, mcp)
            except MissingSessionError:
                if control and (control.cancelled.is_set() or not control.authorized()):
                    raise TurnInterrupted()
                identifier, options = self.open_session(None, workspace, mcp)
                self.on_event('log', stage='engine', status='session_reset',
                              message='DeepSeek Harness 的原会话已失效，本轮用此聊天的历史建立新会话。')
            if identifier != saved:
                remember(stamp, identifier)
            configured = self.provider, self.configured_model(settings)
            requested = model or next((option['id'] for option in choices(config_option(options, 'model'))
                                       if selected_model(option['id']) == configured), '')
            vision = self.vision_model(options, model) if any(images.values()) and not self.client.inline_images else ''
            if vision:
                self.client.call('session/close', {'sessionId': identifier})
                self.loaded.pop(identifier, None)
                try:
                    self.ensure(dict(settings, modelChoice=vision), system)
                    if self.client.inline_images:
                        requested = vision
                        self.on_event('log', stage='image', status='vision_route',
                                      message='在当前 Harness 会话使用视觉模型。')
                    else:
                        self.ensure(settings, system)
                except (AcpError, OSError):
                    self.ensure(settings, system)
                    self.on_event('log', stage='image', status='vision_unavailable',
                                  message='当前 Harness 账号暂时没有可用的图片输入。')
                _, options = self.open_session(identifier, workspace, mcp)
            verified = self.select_config(identifier, options, requested, reasoning)
            self.loaded[identifier] = verified
            effective = config_option(verified, 'reasoning_effort', 'thought_level').get('currentValue')
            if effective and (not saved or vision or verified != options):
                self.on_event('log', stage='reasoning', status='configured',
                              message='DeepSeek Harness 推理档位 ' + effective)
            extra = []
            image_status = []
            for item in attachments:
                location = Path(item['path'])
                mime = item['mime']
                if not item.get('inline_only'):
                    extra.append({'type': 'resource_link', 'uri': location.as_uri(), 'name': item['name'], 'mimeType': mime})
                if mime.startswith('image/'):
                    payload = images.get(item['path'])
                    if self.client.inline_images and payload:
                        extra.append(payload)
                        image_status.append('已附上原生图片内容，请看图后根据实际内容回复。')
                    elif payload:
                        image_status.append('桥接已经取得图像文件，但当前没有可用的模型图片输入。'
                                            '如果上下文提供了 OCR 结果，可以根据文字回答。'
                                            '如实说明无法直接看图，不能说图是空白或请用户重复发送。')
                    else:
                        image_status.append('桥接已经取得附件，但未能把此文件转换成模型可读的图像。')
            background = context(new=identifier != saved)
            if image_status:
                background += '\n\n【附件传递的真实状态】\n' + '\n'.join(image_status)
            parts = [{'type': 'text', 'text': background}, {'type': 'text', 'text': text}, *extra]
            if control and control.cancelled.is_set():
                raise TurnInterrupted()
            result = self.client.prompt(identifier, parts, control)
            if self.client.last_tools == 0 and PROMISE.search(result):
                # 只补一次：模型刚才答应去查却没有调用任何工具，用户会一直等。
                self.on_event('log', stage='engine', status='promise_retry',
                              message='引擎只说了「去查」而没有调用工具，正在让它立刻完成。')
                try:
                    retried = self.client.prompt(identifier, [{'type': 'text', 'text': PROMISE_NOTE}], control)
                except AcpError:
                    retried = ''
                if retried.strip():
                    result = retried
            return result
        except (AcpError, OSError, TurnInterrupted):
            self.close()
            raise

    def close(self):
        if self.client:
            self.client.close()
            self.client = None
        self.loaded.clear()
