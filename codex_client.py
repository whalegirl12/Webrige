"""Connect Webrige to the locally installed Codex app server over stdio."""

import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time

from acp_client import AcpError, SessionResumeError, TurnInterrupted
from wechat_tools import ATTACHMENT_TOOLS, TOOLS, handle as wechat_tool


_package_executable = ''
DEFAULT_REASONING = 'low'
RESTRICTED_PROFILE = 'webrige_restricted'
RESTRICTED_FEATURES = (
    'apps', 'code_mode', 'code_mode_host', 'computer_use', 'hooks', 'memories', 'multi_agent',
    'multi_agent_v2', 'plugins', 'shell_tool', 'skill_mcp_dependency_install', 'unified_exec', 'view_image',
)
RESTRICTED_OVERRIDES = (
    f'default_permissions="{RESTRICTED_PROFILE}"',
    f'permissions.{RESTRICTED_PROFILE}.filesystem={{":root"="deny"}}',
    f'permissions.{RESTRICTED_PROFILE}.network={{enabled=false}}',
    'project_doc_max_bytes=0',
    'web_search="disabled"',
    *(f'features.{name}=false' for name in RESTRICTED_FEATURES),
)


def enabled_mcp_servers(config):
    servers = config.get('mcp_servers') or {}
    if not isinstance(servers, dict):
        raise AcpError('无法核验 Codex 的 MCP 配置。')
    return [name for name, server in servers.items()
            if not isinstance(server, dict) or server.get('enabled') is not False]


def packaged_codex():
    global _package_executable
    if _package_executable and Path(_package_executable).is_file():
        return _package_executable
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        scan = subprocess.run(
            [str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
             '[Console]::OutputEncoding = [Text.Encoding]::UTF8; '
             'Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | '
             'Select-Object -ExpandProperty InstallLocation'],
            capture_output=True, encoding='utf-8-sig', errors='replace', timeout=8,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return ''
    for location in scan.stdout.splitlines():
        if not Path(location.strip()).is_absolute():
            continue
        executable = Path(location.strip()) / 'app/resources/codex.exe'
        if executable.is_file():
            _package_executable = str(executable)
            return _package_executable
    return ''


def find_codex(custom=''):
    if isinstance(custom, str) and custom and Path(custom).is_file() and Path(custom).suffix.lower() == '.exe':
        return custom
    if path := shutil.which('codex.exe') or shutil.which('codex'):
        return path
    return packaged_codex() if os.name == 'nt' else ''


def scoped_file_permissions(profile):
    """Accept narrow existing Windows files from either app-server schema."""
    if not isinstance(profile, dict) or set(profile) - {'fileSystem', 'network'}:
        return {}
    network = profile.get('network')
    if network is not None and (not isinstance(network, dict) or network.get('enabled')):
        return {}
    fs = profile.get('fileSystem')
    if not isinstance(fs, dict) or set(fs) - {'read', 'write', 'entries', 'globScanMaxDepth'}:
        return {}
    if any(not isinstance(fs.get(key) or [], list) for key in ('read', 'write', 'entries')):
        return {}
    targets = [*(fs.get('read') or []), *(fs.get('write') or [])]
    for entry in fs.get('entries') or []:
        try:
            path = entry['path']
            if path['type'] != 'path' or entry['access'] not in ('read', 'write'):
                return {}
            targets.append(path['path'])
        except (KeyError, TypeError):
            return {}
    if not 1 <= len(targets) <= 8:
        return {}
    for value in targets:
        if not isinstance(value, str) or any(mark in value for mark in ('*', '?', '\0')):
            return {}
        path = Path(value)
        try:
            if (not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file()
                    or any(getattr(part.lstat(), 'st_file_attributes', 0) & 0x400
                           for part in (path, *path.parents))
                    or any(part.casefold() in {'windows', 'windowsapps', 'program files', 'appdata', '.codex', '.git'}
                           for part in path.parts)):
                return {}
        except OSError:
            return {}
    return {'fileSystem': fs}


class AppServer:
    def __init__(self, executable, workspace, stop, overrides=()):
        self.stop = stop
        self.sequence = 0
        self.frames = queue.Queue()
        command = [executable, 'app-server', '--listen', 'stdio://']
        for override in overrides:
            command.extend(['-c', override])
        self.proc = subprocess.Popen(command, cwd=workspace,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     encoding='utf-8', errors='replace',
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.proc.stdout:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        self.frames.put(value)
                except ValueError:
                    continue
        finally:
            self.frames.put(None)

    def write(self, **frame):
        try:
            self.proc.stdin.write(json.dumps(frame, ensure_ascii=False) + '\n')
            self.proc.stdin.flush()
        except (OSError, ValueError) as error:
            raise AcpError('本机 Codex 已断开。') from error

    def request(self, method, params):
        self.sequence += 1
        self.write(id=self.sequence, method=method, params=params)
        return self.sequence

    def read(self, deadline):
        while not self.stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {}
            try:
                frame = self.frames.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                return {}
            if frame is None:
                raise AcpError('本机 Codex 已退出。请检查安装与登录。')
            return frame
        raise AcpError('Codex 会话已停止。')

    def response(self, frame):
        if error := frame.get('error'):
            message = str(error.get('message') or '').casefold()
            if any(word in message for word in ('auth', 'login', 'credential', '401')):
                raise AcpError('请在 Codex 桌面端确认已登录，再重试。')
            raise AcpError('本机 Codex 未完成请求。请查看模型、工作区或登录状态。')
        return frame.get('result') or {}

    def call(self, method, params, timeout=25, events=None):
        ident = self.request(method, params)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame = self.read(deadline)
            if frame.get('id') == ident and 'method' not in frame:
                return self.response(frame)
            if frame and events:
                events(frame)
        raise AcpError('本机 Codex 等待响应超时。')

    def close(self):
        try:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        finally:
            self.reader.join(timeout=2)
            self.proc.stdout.close()


class Codex:
    def __init__(self, state, stopping, on_event, permissions, tools=None):
        self.state, self.stopping = state, stopping
        self.on_event, self.permissions, self.tools = on_event, permissions, tools
        self.client, self.key = None, None
        self.loaded = set()
        self.ensure_lock = threading.Lock()

    def prewarm(self, settings, system=''):
        """先把 Codex app-server 拉起来，第一条消息少等几秒进程启动。"""
        self.ensure(settings)

    def workspace(self, settings):
        restricted = settings.get('capability', 'owner') != 'owner'
        picked = settings.get('workspace' if restricted else 'codexWorkspace')
        if not isinstance(picked, str) or not picked:
            if restricted:
                raise AcpError('当前会话没有可用的 Codex 隔离工作区。')
            picked = self.state / 'codex-workspace'
            picked.mkdir(exist_ok=True)
        path = Path(picked)
        if not path.is_absolute() or not path.is_dir():
            raise AcpError('Codex 工作区不存在。请在「模型与推理」选择一个本机文件夹。')
        return str(path.resolve(strict=True))

    def ensure(self, settings):
        with self.ensure_lock:
            return self._ensure_locked(settings)

    def _ensure_locked(self, settings):
        executable = find_codex(settings.get('codexPath', ''))
        if not executable:
            raise AcpError('未发现 Codex。请先安装并登录 Codex，或在「模型与推理」选择 codex.exe。')
        workspace = self.workspace(settings)
        restricted = settings.get('capability', 'owner') != 'owner'
        key = executable, workspace, restricted
        if self.client and self.key == key and self.client.proc.poll() is None:
            return workspace
        self.close()
        try:
            self.connect(executable, workspace, RESTRICTED_OVERRIDES if restricted else ())
            if restricted:
                config = self.client.call('config/read', {'cwd': workspace})['config']
                if servers := enabled_mcp_servers(config):
                    if any(not re.fullmatch(r'[a-zA-Z0-9_-]+', name) for name in servers):
                        raise AcpError('无法在受限会话中隔离 Codex 的自定义 MCP 服务。')
                    self.close()
                    disabled = tuple(f'mcp_servers.{name}.enabled=false' for name in servers)
                    self.connect(executable, workspace, RESTRICTED_OVERRIDES + disabled)
                    config = self.client.call('config/read', {'cwd': workspace})['config']
                self.verify_restricted_config(config)
            account = self.client.call('account/read', {'refreshToken': False})
            if account.get('requiresOpenaiAuth') and not account.get('account'):
                raise AcpError('请先在本机 Codex 登录，再回 Webrige。')
        except (KeyError, TypeError) as error:
            self.close()
            raise AcpError('无法核验 Codex 的隔离配置。') from error
        except (AcpError, OSError):
            self.close()
            raise
        self.key = key
        self.on_event('engine', message='本机 Codex 已连接', engine='codex', workspace=workspace)
        return workspace

    def connect(self, executable, workspace, overrides):
        self.client = AppServer(executable, workspace, self.stopping, overrides)
        self.client.call('initialize', {'clientInfo': {'name': 'webrige', 'title': 'Webrige', 'version': '1.0'},
                                        'capabilities': {'experimentalApi': True}})
        self.client.write(method='initialized', params={})

    def verify_restricted_config(self, config):
        features = config.get('features') or {}
        profile = (config.get('permissions') or {}).get(RESTRICTED_PROFILE) or {}
        filesystem = {name: access for name, access in (profile.get('filesystem') or {}).items()
                      if access is not None}
        if (any(features.get(name) is not False for name in RESTRICTED_FEATURES)
                or enabled_mcp_servers(config) or config.get('web_search') != 'disabled'
                or config.get('project_doc_max_bytes') != 0 or profile.get('extends') is not None
                or filesystem != {':root': 'deny'} or (profile.get('network') or {}).get('enabled') is not False):
            raise AcpError('Codex 未确认会话的隔离配置，未提交任务。')

    def catalog(self, settings, system, selected=''):
        self.ensure(settings)
        rows = {}
        params = {'limit': 100}
        seen = set()
        while True:
            result = self.client.call('model/list', params)
            for row in result.get('data', []):
                if row.get('model') and not row.get('hidden'):
                    rows[row['model']] = row
            cursor = result.get('nextCursor')
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
            params = {'limit': 100, 'cursor': cursor}
        rows = list(rows.values())
        current = next((row for row in rows if row['model'] == selected), None)
        current = current or next((row for row in rows if row.get('isDefault')), rows[0] if rows else {})
        efforts = current.get('supportedReasoningEfforts', [])
        return {'models': [{'id': row['model'], 'name': row.get('displayName') or row['model'],
                            'description': row.get('description', '')} for row in rows],
                'reasoning': [{'id': row['reasoningEffort'], 'name': row['reasoningEffort'],
                               'description': row.get('description', '')} for row in efforts if row.get('reasoningEffort')],
                'currentModel': current.get('model', ''), 'currentReasoning': current.get('defaultReasoningEffort', '')}

    def execute(self, settings, system, previous, remember, text, context, attachments=(), control=None):
        workspace = self.ensure(settings)
        model = settings.get('codexModelChoice') or None
        effort = settings.get('codexReasoning') or None
        sandbox = 'read-only' if settings.get('permission') == 'read-only' else 'workspace-write'
        scope = settings.get('capability', 'owner')
        params = {'cwd': workspace, 'model': model, 'developerInstructions': system,
                  'sandbox': sandbox, 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user'}
        if scope != 'owner':
            params.pop('sandbox')
            params.update(permissions=RESTRICTED_PROFILE, approvalPolicy='never')
        if effort:
            # Persist the setting on the thread as well as overriding the
            # individual turn. The desktop thread header reads its own config.
            params['config'] = {'model_reasoning_effort': effort}
        dynamic = [dict(tool, type='function') for tool in TOOLS
                   if self.tools and (scope == 'owner' or scope == 'attachments' and tool['name'] in ATTACHMENT_TOOLS)]
        profile = [self.key, dict(params, developerInstructions=getattr(system, 'binding_text', system)), effort, dynamic]
        if scope != 'owner':
            profile.extend(['persistent', scope])
        stamp = hashlib.sha256(json.dumps(profile, ensure_ascii=False,
                                          sort_keys=True).encode()).hexdigest()
        # Keep the existing session signature when applying the default to an
        # unset preference so existing threads can resume at the new effort.
        effort = effort or DEFAULT_REASONING
        params.setdefault('config', {'model_reasoning_effort': effort})
        saved = previous(stamp)
        identifier = saved
        result = None
        if identifier and identifier not in self.loaded:
            try:
                result = self.client.call('thread/resume', dict(params, threadId=identifier, excludeTurns=True))
            except AcpError as error:
                self.close()
                raise SessionResumeError('Codex 暂时无法恢复原来的会话，本轮未提交。') from error
        if not identifier:
            result = self.client.call('thread/start', dict(params, dynamicTools=dynamic))
            identifier = result['thread']['id']
        if result is not None:
            if scope != 'owner' and (
                (result.get('activePermissionProfile') or {}).get('id') != RESTRICTED_PROFILE
                or result.get('approvalPolicy') != 'never'
                or result.get('sandbox') != {'type': 'readOnly', 'networkAccess': False}
            ):
                self.close()
                raise AcpError('Codex 未确认本轮会话的只读权限，未提交任务。')
            confirmed = result.get('reasoningEffort')
            if confirmed != effort:
                raise AcpError('Codex 未确认所选推理档位，请在「模型与推理」查看该模型支持的档位。')
            self.on_event('log', stage='reasoning', status='configured',
                          message='Codex 推理档位 ' + confirmed)
        if identifier != saved:
            remember(stamp, identifier)
        self.loaded.add(identifier)
        prompt = [{'type': 'text', 'text': context(new=identifier != saved), 'text_elements': []},
                  {'type': 'text', 'text': text, 'text_elements': []}]
        for item in attachments:
            if item['mime'].startswith('image/'):
                prompt.append({'type': 'localImage', 'path': item['path']})
        if control and control.cancelled.is_set():
            raise TurnInterrupted()
        return self.turn(identifier, prompt, effort, control)

    def turn(self, identifier, prompt, effort, control):
        turn_id = ''
        output = []
        deltas = {}
        terminal = None

        def on_event(frame):
            nonlocal turn_id, terminal
            method, data = frame.get('method'), frame.get('params') or {}
            if 'id' in frame and method:
                if data.get('threadId') != identifier or (turn_id and data.get('turnId') != turn_id):
                    self.client.write(id=frame['id'], error={'code': -32601, 'message': 'Unknown turn'})
                else:
                    self.handle_request(frame['id'], method, data, control)
                return
            if data.get('threadId') != identifier or (data.get('turnId') and turn_id and data['turnId'] != turn_id):
                return
            item = data.get('item') or {}
            kind = item.get('type')
            if method == 'turn/started':
                turn_id = data['turn']['id']
            elif method == 'item/agentMessage/delta':
                deltas.setdefault(data['itemId'], []).append(data.get('delta', ''))
            elif method == 'item/completed' and kind == 'agentMessage' and item.get('phase') != 'commentary':
                output.append(item.get('text') or ''.join(deltas.get(item['id'], ())))
            elif method == 'item/started' and kind in {'commandExecution', 'fileChange', 'mcpToolCall', 'dynamicToolCall'}:
                if control and kind in {'commandExecution', 'fileChange', 'mcpToolCall'}:
                    control.protect()
                self.on_event('tool', message='Codex · ' + kind)
            elif method == 'turn/completed' and (not turn_id or data['turn']['id'] == turn_id):
                terminal = data['turn']

        start = self.client.request('turn/start', {'threadId': identifier, 'input': prompt, 'effort': effort})
        deadline = time.monotonic() + 300
        try:
            while time.monotonic() < deadline:
                if control and control.cancelled.is_set() and turn_id:
                    self.client.request('turn/interrupt', {'threadId': identifier, 'turnId': turn_id})
                    raise TurnInterrupted()
                frame = self.client.read(deadline)
                if frame.get('id') == start and 'method' not in frame:
                    turn_id = self.client.response(frame)['turn']['id']
                elif frame:
                    on_event(frame)
                if terminal is not None:
                    if control and control.cancelled.is_set():
                        raise TurnInterrupted()
                    if terminal.get('status') != 'completed':
                        raise AcpError('Codex 未完成这轮任务，请检查登录状态或网络。')
                    if answer := '\n'.join(output).strip():
                        return answer
                    raise AcpError('Codex 未返回可发送的文字。')
            raise AcpError('等待 Codex 回复超时。')
        except (AcpError, OSError, TurnInterrupted):
            self.close()
            raise

    def handle_request(self, ident, method, data, control):
        options = [{'kind': 'allow_once', 'optionId': 'accept'}, {'kind': 'reject_once', 'optionId': 'decline'}]
        if method == 'item/tool/call':
            params = {'name': data.get('tool'), 'arguments': data.get('arguments')}
            result = wechat_tool('tools/call', params, self.tools) if self.tools else {
                'content': [{'text': '微信工具未接入。'}], 'isError': True}
            payload = {'success': not result['isError'],
                       'contentItems': [{'type': 'inputText', 'text': item['text']} for item in result['content']]}
        elif method in {'item/commandExecution/requestApproval', 'item/fileChange/requestApproval'}:
            title = 'Codex 执行命令' if method == 'item/commandExecution/requestApproval' else 'Codex 修改文件'
            raw = {'command': data.get('command'), 'workdir': data.get('cwd'), 'path': data.get('grantRoot'),
                   'description': data.get('reason')}
            if extra := data.get('additionalPermissions'):
                raw['permissions'] = scoped_file_permissions(extra)
                if not raw['permissions']:
                    self.client.write(id=ident, result={'decision': 'decline'})
                    return
            if network := data.get('networkApprovalContext'):
                raw['destination'] = network.get('host')
            if raw['path'] and not scoped_file_permissions({'fileSystem': {'write': [raw['path']]}}):
                self.client.write(id=ident, result={'decision': 'decline'})
                return
            # File approvals without an explicit scope cannot be presented
            # accurately to the owner from this event alone.
            specified = raw['command'] or raw['path'] or raw.get('destination')
            choice = self.permissions({'options': options, 'toolCall': {'title': title, 'rawInput': raw}}) if specified else None
            payload = {'decision': 'accept' if choice == 'accept' else 'decline'}
        elif method == 'item/permissions/requestApproval':
            grant = scoped_file_permissions(data.get('permissions'))
            raw = {'permissions': grant, 'workdir': data.get('cwd'), 'description': data.get('reason')}
            choice = self.permissions({'options': options, 'toolCall': {
                'title': 'Codex 访问指定文件', 'rawInput': raw}}) if grant else None
            payload = {'permissions': scoped_file_permissions(grant) if choice == 'accept' else {}, 'scope': 'turn'}
        else:
            self.client.write(id=ident, error={'code': -32601, 'message': 'Unsupported request'})
            return
        self.client.write(id=ident, result=payload)

    def close(self):
        if self.client:
            self.client.close()
        self.client, self.key = None, None
        self.loaded.clear()
