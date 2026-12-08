"""Drive the user's logged-in desktop app through Windows accessibility."""

from contextlib import ExitStack
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import threading
import time

from acp_client import AcpError, SessionResumeError, TurnInterrupted
from attachments import bounded_file, copy_attachment, make_directory
from wechat_tools import handle as wechat_tool

if os.name == 'nt':
    from _ctypes import COMError
else:
    COMError = OSError


APPS = {
    'doubao': ('豆包', 'doubao.exe'),
    'workbuddy': ('WorkBuddy', 'workbuddy.exe'),
}
NEW_CHAT = re.compile(r'^(?:新对话|新建对话|开启新对话|新聊天|New chat)(?:\s+Ctrl.*)?$', re.I)
NEW_TASK = re.compile(r'^(?:新工作任务|新建任务|新任务|New task)(?:\s+Ctrl.*)?$', re.I)
DOWNLOAD = re.compile(r'^(?:下载(?:文件)?|保存到本地|Download(?: file)?)$', re.I)
ARTIFACT_EXTENSIONS = frozenset({'.pdf', '.pptx', '.docx', '.xlsx', '.txt', '.png', '.jpg', '.zip'})
REQUEST_MARKER = re.compile(r'^WEBRIGE-REQUEST-([a-f0-9]{12})(?:\s|$)')
SESSION_TOKEN = re.compile(r'[a-f0-9]{12}')
DOUBAO_CHAT_ID = re.compile(r'conversation_[0-9]+')
WAIT_SECONDS = 150
DESKTOP_UI = threading.Lock()
_WRG_GUI_MUTEX_NAME = 'Local\\webrige_gui'


def _wrg_acquire_gui(timeout_ms=30000, slice_ms=3000):
    """跨进程 GUI 互斥：桌面引擎与微信 UIA 发送不能同时抢前台。

    微信那条回复的发送通常只有几秒，但偶发（UIA 恢复、窗口还原）会占住几十秒。
    按小片重试而不是一次等满，短争执就不会把整轮桌面任务判死。
    """
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        handle = kernel32.CreateMutexW(None, False, _WRG_GUI_MUTEX_NAME)
        if not handle:
            return None
        deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
        while True:
            remaining = deadline - time.monotonic()
            wait_ms = int(min(slice_ms, max(0.0, remaining)) * 1000)
            result = kernel32.WaitForSingleObject(handle, max(0, wait_ms))
            if result in (0, 0x80):
                return handle
            if remaining <= 0:
                kernel32.CloseHandle(handle)
                return None
    except Exception:
        return None


def _wrg_release_gui(handle):
    if not handle:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.ReleaseMutex(handle)
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


class _WrgGuiMutex:
    def __init__(self, timeout_ms=60000):
        self.timeout_ms = timeout_ms
        self.handle = None

    def __enter__(self):
        self.handle = _wrg_acquire_gui(self.timeout_ms)
        if not self.handle:
            raise AcpError('微信或桌面引擎正在操作窗口，等待后仍未轮到本轮，未提交。')
        return self

    def __exit__(self, *exc):
        _wrg_release_gui(self.handle)
        return False
DOUBAO_MODES = frozenset({'快速', '专家'})
DOUBAO_MODELS = ('自动', '豆包 2.1 Lite', '豆包 2.1 Pro', 'DeepSeek V4.1 Flash',
                 'GLM 5.4', 'Qwen 4 Max', 'Kimi K3.1 Pro', 'Kimi K3.1 Pro 高速',
                 'Kimi K3', 'GLM 5.3', 'GLM 5.3 Flash', 'DeepSeek V4 Pro')
WORKBUDDY_MODELS = ('快速', '均衡', '极致', 'Hy4', 'Hy4 flash', 'DeepSeek-V4.1-Flash',
                    'GLM-5.4', 'GLM-5.3', 'GLM-5.3-Flash', 'GLM-5.2')
EFFORT = re.compile(r'^(?:(?:推理|思考)强度|Reasoning effort|Thinking effort)\s*[:：]?\s*(.*)$', re.I)
EFFORT_LEVELS = frozenset({'关', '关闭', '无', '低', '中', '高', '极高', '最高', '超高',
                          'off', 'low', 'medium', 'high', 'max', 'xhigh', 'ultra'})


def installed_app(key):
    label, binary = APPS[key]
    if os.name != 'nt':
        return None
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$shell = New-Object -ComObject WScript.Shell
$roots = @([Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('CommonPrograms'))
foreach ($root in $roots) {
    Get-ChildItem -LiteralPath $root -Recurse -Filter '*.lnk' -File -ErrorAction SilentlyContinue |
      Where-Object { $_.BaseName -eq '%s' } |
      ForEach-Object { $shell.CreateShortcut($_.FullName).TargetPath }
}
""" % label
    # Windows PowerShell receives Unicode safely through EncodedCommand.
    from base64 import b64encode

    try:
        result = subprocess.run([str(shell), '-NoLogo', '-NoProfile', '-NonInteractive',
                                 '-EncodedCommand', b64encode(script.encode('utf-16-le')).decode('ascii')],
                                capture_output=True, encoding='utf-8-sig', errors='replace', timeout=8,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        for line in result.stdout.splitlines():
            path = Path(line.strip())
            if path.is_absolute() and path.name.casefold() == binary and path.is_file():
                return path.resolve(strict=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def result_text(lines, token):
    rendered = [line.strip() for item in lines for line in item.splitlines()]
    start = f'WEBRIGE-RESULT-{token}'
    end = f'WEBRIGE-DONE-{token}'
    # The app can fold or virtualize the sent prompt while showing the answer.
    # Only the answer may contain the random result markers as complete lines.
    markers = [line.strip('`').strip() for line in rendered]
    if markers.count(start) != 1 or markers.count(end) != 1:
        return ''
    first, last = markers.index(start), markers.index(end)
    return '\n'.join(rendered[first + 1:last]).strip()


def submitted_request(lines, token):
    marker = f'WEBRIGE-REQUEST-{token}'
    return any(line.strip().strip('`') == marker for item in lines for line in item.splitlines())


def saved_session(value):
    try:
        record = json.loads(value)
        if isinstance(record, dict) and SESSION_TOKEN.fullmatch(record.get('token', '')):
            return record
    except (TypeError, ValueError):
        pass
    return None


def draft_fingerprint(text):
    # WorkBuddy 新任务模式会把首行当标题，标记不一定在开头，按子串找。
    match = re.search(r'WEBRIGE-(?:REQUEST|RESULT)-([a-f0-9]{12})', text or '')
    if not match:
        return None
    normalized = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    return {'token': match[1], 'sha256': hashlib.sha256(normalized.encode('utf-8')).hexdigest()}


def draft_matches(draft, prompt, token, *, title_removed=False):
    def compact(text):
        return ''.join(text.replace('\ufeff', '').replace('\u200b', '').split())

    prefix = f'WEBRIGE-REQUEST-{token}'
    if not prompt.startswith(prefix):
        return False
    marker, _, body = prompt.partition('\n')
    candidate = compact(draft)
    return candidate == compact(prompt) or (title_removed and marker == prefix and bool(body)
                                            and candidate == compact(body))


class WindowsApp:
    def __init__(self, label, executable):
        import psutil
        import pythoncom
        import pywintypes
        import uiautomation
        import win32clipboard
        import win32gui
        import win32process

        self.psutil, self.ole, self.uia = psutil, pythoncom, uiautomation
        self.clipboard_errors = (COMError, OSError, pywintypes.com_error, pywintypes.error)
        self.clipboard, self.windows, self.processes = win32clipboard, win32gui, win32process
        self.label, self.executable = label, executable
        self.allowed = {executable, executable.parent / 'app' / executable.name}
        self.hwnd = 0
        self.pid = 0
        self.clipboard_restore_failed = False
        self._document_cache = None
        self._composer_cache = None

    def matches(self, hwnd, *, visible=True):
        g = self.windows
        try:
            if (not g.IsWindow(hwnd) or (visible and (not g.IsWindowVisible(hwnd) or g.IsIconic(hwnd)))
                    or g.GetAncestor(hwnd, 2) != hwnd
                    or g.GetClassName(hwnd) != 'Chrome_WidgetWin_1'):
                return False
            pid = self.processes.GetWindowThreadProcessId(hwnd)[1]
            if self.pid and pid != self.pid:
                return False
            return Path(self.psutil.Process(pid).exe()) in self.allowed
        except (OSError, self.psutil.Error):
            return False

    def connect(self):
        hits = []
        titled = []
        minimized = []
        g = self.windows

        def find(hwnd, _):
            if not self.matches(hwnd, visible=False):
                return
            if g.IsIconic(hwnd) and g.GetWindowText(hwnd) == self.label:
                minimized.append(hwnd)
            if not g.IsWindowVisible(hwnd) or g.IsIconic(hwnd):
                return
            if g.GetWindowText(hwnd) == self.label:
                titled.append(hwnd)
                return
            try:
                root = self.uia.ControlFromHandle(hwnd)
                document = root.DocumentControl(AutomationId='RootWebArea', searchDepth=18)
                if document.Exists(0.2, 0.05):
                    hits.append(hwnd)
            except (COMError, OSError, RuntimeError):
                pass

        g.EnumWindows(find, None)
        if not titled and not hits:
            if len(minimized) == 1:
                from bridge.window_activation import activate

                activate(minimized[0])
            elif not minimized:
                os.startfile(str(self.executable))
            deadline = time.monotonic() + 8
            while not titled and not hits and time.monotonic() < deadline:
                time.sleep(0.25)
                minimized.clear()
                g.EnumWindows(find, None)
        candidates = titled or hits
        if len(candidates) != 1:
            raise AcpError(f'请在本机打开并登录{self.label}，保留一个主窗口。')
        self.hwnd = candidates[0]
        self.pid = self.processes.GetWindowThreadProcessId(self.hwnd)[1]
        self._document_cache = None
        self._composer_cache = None

    def controls(self, root, depth=42, limit=1800, include_offscreen=False):
        nodes = [(root, 0)]
        found = []
        while nodes and len(found) < limit:
            control, level = nodes.pop()
            try:
                if include_offscreen or not control.IsOffscreen:
                    found.append(control)
                    if level < depth:
                        nodes.extend((child, level + 1) for child in reversed(control.GetChildren()))
            except COMError:
                continue
        return found

    def find(self, root, predicate, depth=42, include_offscreen=False):
        matches = []
        for control in self.controls(root, depth, include_offscreen=include_offscreen):
            try:
                if predicate(control):
                    matches.append(control)
            except COMError:
                continue
        return matches

    def document(self):
        # 只读轮询时窗口缩在后台/最小化也要能读到文字，所以这里不要求可见。
        if not self.matches(self.hwnd, visible=False):
            self._document_cache = None
            raise AcpError(f'{self.label}主窗口已经变化。')
        cached = getattr(self, '_document_cache', None)
        if cached is not None:
            try:
                if cached.Exists(0, 0):
                    return cached
            except (COMError, OSError):
                pass
            self._document_cache = None
        root = self.uia.ControlFromHandle(self.hwnd)
        docs = self.find(root, lambda control: control.ControlTypeName == 'DocumentControl'
                         and self.is_app_document(control))
        if len(docs) != 1:
            raise AcpError(f'{self.label}当前版本未暴露可验证的聊天控件，无法安全提交任务。')
        self._document_cache = docs[0]
        return docs[0]

    def is_app_document(self, control):
        return control.Name == self.label or control.AutomationId == 'RootWebArea'

    def composer(self, doc):
        try:
            doc_id = doc.GetRuntimeId()
        except (COMError, OSError):
            doc_id = None
        cached = getattr(self, '_composer_cache', None)
        if cached is not None:
            editor, container, cached_doc = cached
            try:
                if cached_doc == doc_id and editor.Exists(0, 0) and container.Exists(0, 0):
                    return editor, container
            except (COMError, OSError):
                pass
            self._composer_cache = None
        container = self.find(doc, lambda control: control.AutomationId == 'input-engine-container')
        root, depth = (container[0], 15) if len(container) == 1 else (doc, 42)
        editors = self.find(root, lambda control: control.IsKeyboardFocusable and (
            'ProseMirror' in control.ClassName.split()
            or (control.ControlTypeName == 'EditControl' and
                (control.AutomationId in {'chat-input', 'chatInput', 'chat_input', 'message-input'}
                 or re.match(r'^(?:输入消息|发送消息|Message|Type a message)', control.Name or '', re.I)))), depth)
        if len(editors) != 1:
            raise AcpError(f'无法核验{self.label}唯一的消息输入框。')
        scope = container[0] if len(container) == 1 else editors[0]
        self._composer_cache = (editors[0], scope, doc_id)
        return editors[0], scope

    def await_document(self, timeout=15.0):
        """等客户端把页面渲染出来（刚启动/刚更新后的第一次调用）。"""
        deadline = time.monotonic() + max(1.0, timeout)
        while True:
            try:
                return self.document()
            except AcpError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)

    def document_text(self, doc):
        """整页文字：一次 UIA TextPattern 取完，比逐控件遍历快两个数量级。"""
        try:
            pattern = doc.GetPattern(self.uia.PatternId.TextPattern)
            if pattern is not None:
                value = pattern.DocumentRange.GetText(-1)
                if isinstance(value, str) and value.strip():
                    return value
        except (COMError, OSError, AttributeError):
            pass
        return '\n'.join(self.texts(doc, include_offscreen=True))

    def texts(self, root, include_offscreen=False):
        texts = []
        for control in self.find(root, lambda control: control.ControlTypeName == 'TextControl' and control.Name,
                                 include_offscreen=include_offscreen):
            try:
                texts.append(control.Name)
            except COMError:
                continue
        return texts

    def editor_text(self, editor):
        value = editor.GetPattern(self.uia.PatternId.ValuePattern)
        if value and isinstance(value.Value, str) and value.Value.strip():
            return value.Value.strip()
        # Chromium can include Tiptap's placeholder in the UIA text range.
        if 'ProseMirror' in editor.ClassName.split() and any(
            {'is-empty', 'is-editor-empty'}.issubset(child.ClassName.split())
            for child in editor.GetChildren()
        ):
            return ''
        text = editor.GetPattern(self.uia.PatternId.TextPattern)
        if text:
            document = text.DocumentRange.GetText(-1)
            if document and document.strip():
                return document.strip()
        parts = [part for part in self.texts(editor, include_offscreen=True)
                 if part.strip() and not re.match(r'^(?:发消息|输入消息|有什么可以帮|豆包工作|Type a message)', part.strip(), re.I)]
        return '\n'.join(parts).strip()

    def invoke(self, control):
        if not self.matches(self.hwnd) or not control.IsEnabled or control.IsOffscreen:
            raise AcpError(f'{self.label}的目标控件已变化。')
        pattern = control.GetPattern(self.uia.PatternId.InvokePattern)
        if not pattern:
            raise AcpError(f'{self.label}的目标控件无法通过无障碍接口调用。')
        pattern.Invoke()

    def model_trigger(self, key, task):
        def is_trigger(control):
            if control.ControlTypeName != 'ButtonControl':
                return False
            if key == 'workbuddy':
                return control.Name.startswith('Select model: ')
            if not task:
                return control.Name in DOUBAO_MODES
            return any(control.Name.startswith(label + ' ') for label in DOUBAO_MODELS)

        candidates = self.find(self.document(), is_trigger)
        if len(candidates) != 1:
            raise AcpError(f'找不到{self.label}的模型入口。请在客户端打开空白任务。')
        return candidates[0]

    def verify_doubao_chat(self):
        self.model_trigger('doubao', task=False)
        if self.find(self.document(), lambda item: item.ControlTypeName == 'ButtonControl'
                     and item.Name in {'本地电脑', '虚拟桌面', '云电脑'}):
            raise AcpError('豆包当前处于工作任务模式，未提交受限会话。')

    def open_model_menu(self, key, task):
        trigger = self.model_trigger(key, task)
        label = trigger.Name
        trigger.SetFocus()
        self.invoke(trigger)
        for _ in range(9):
            menus = self.find(self.document(), lambda item: item.ControlTypeName == 'MenuControl'
                              and item.Name == label)
            if len(menus) == 1:
                return label, menus[0]
            time.sleep(0.15)
        raise AcpError(f'{self.label}的模型菜单未展开。请把客户端置于前台再刷新。')

    def model_rows(self, menu, key, task):
        kind = 'ListItemControl' if key == 'workbuddy' else 'MenuItemControl'
        rows = {}
        for item in self.find(menu, lambda control: control.ControlTypeName == kind and control.IsEnabled,
                              include_offscreen=True):
            if EFFORT.match(item.Name):
                continue
            labels = self.find(item, lambda control: control.ControlTypeName == 'TextControl' and control.Name,
                               include_offscreen=True) if task else []
            label = (labels[0].Name if labels else item.Name).strip()
            if label and label not in rows:
                rows[label] = item
        return rows

    def close_options(self, key, task):
        trigger = self.model_trigger(key, task)
        menus = self.find(self.document(), lambda item: item.ControlTypeName == 'MenuControl'
                          and item.Name == trigger.Name)
        if len(menus) == 1:
            self.invoke(trigger)

    def reasoning_rows(self, menu):
        entries = self.find(menu, lambda item: item.ControlTypeName in ('MenuItemControl', 'ButtonControl')
                            and EFFORT.match(item.Name))
        if len(entries) != 1:
            return '', {}
        entry = entries[0]
        current = EFFORT.match(entry.Name)[1]
        expand = entry.GetPattern(self.uia.PatternId.ExpandCollapsePattern)
        invoke = entry.GetPattern(self.uia.PatternId.InvokePattern)
        if expand and expand.ExpandCollapseState == self.uia.ExpandCollapseState.Collapsed:
            expand.Expand()
        elif invoke:
            self.invoke(entry)
        else:
            return current, {}
        for _ in range(6):
            controls = self.find(self.document(), lambda item: item.IsEnabled
                                 and item.ControlTypeName in ('MenuItemControl', 'RadioButtonControl')
                                 and item.Name.casefold() in EFFORT_LEVELS)
            if controls:
                return current, {item.Name: item for item in controls}
            time.sleep(0.15)
        return current, {}

    def configure(self, key, task, model, effort):
        if model:
            label, menu = self.open_model_menu(key, task)
            rows = self.model_rows(menu, key, task)
            if model not in rows:
                self.close_options(key, task)
                raise AcpError(f'{self.label}当前未提供所选模型「{model}」。')
            choice = rows[model]
            if choice.IsOffscreen:
                scroll = choice.GetPattern(self.uia.PatternId.ScrollItemPattern)
                if scroll:
                    scroll.ScrollIntoView()
            self.invoke(choice)
            for _ in range(8):
                value = self.model_trigger(key, task).Name
                if value in (model, 'Select model: ' + model) or (key == 'doubao' and task
                        and value.startswith(model + ' ') and value[len(model) + 1:].casefold() in EFFORT_LEVELS):
                    break
                time.sleep(0.15)
            else:
                raise AcpError(f'{self.label}未确认所选模型「{model}」。')
        if effort:
            _, menu = self.open_model_menu(key, task)
            current, levels = self.reasoning_rows(menu)
            if effort == current:
                self.close_options(key, task)
                return
            if effort not in levels:
                self.close_options(key, task)
                raise AcpError(f'{self.label}未提供所选推理档位「{effort}」。')
            self.invoke(levels[effort])
            _, menu = self.open_model_menu(key, task)
            verified, _ = self.reasoning_rows(menu)
            self.close_options(key, task)
            if verified != effort:
                raise AcpError(f'{self.label}未确认推理档位「{effort}」。')

    def check_empty_draft(self, editor, owns_draft):
        draft = self.editor_text(editor)
        if not draft:
            return ''

        if not owns_draft(draft):
            raise AcpError(f'{self.label}有未发送草稿，请先处理。')
        self.focus(editor)
        if not self.focused(editor) or self.editor_text(editor) != draft:
            raise AcpError(f'{self.label}的旧草稿状态已变化。')
        value = editor.GetPattern(self.uia.PatternId.ValuePattern)
        cleared = False
        if value and isinstance(getattr(value, 'Value', None), str):
            try:
                value.SetValue('')
                time.sleep(0.2)
                cleared = True
            except COMError:
                cleared = False
        if not cleared:
            self.uia.SendKeys('{Ctrl}a{Delete}', waitTime=0.15)
        if self.editor_text(editor):
            raise AcpError(f'{self.label}未能清除 Webrige 上轮的失败草稿。')
        return draft

    def open_new(self, doc, task, owns_draft=lambda _: False):
        editor, _ = self.composer(doc)
        old_identity = editor.GetRuntimeId()
        self.check_empty_draft(editor, owns_draft)
        pattern = NEW_TASK if task else NEW_CHAT
        buttons = self.find(doc, lambda control: control.ControlTypeName == 'ButtonControl' and control.IsEnabled
                            and pattern.match(control.Name or '')
                            and 'group/conversation-item' not in control.ClassName.split())
        if len(buttons) > 1:
            buttons = [control for control in buttons if self.is_new_entry(control)]
        if len(buttons) > 1:
            # 侧边栏会残留名为「新对话」的草稿条目；优先带快捷键注记的工具栏按钮。
            shortcut = [control for control in buttons if 'ctrl' in (control.Name or '').lower()]
            if len(shortcut) == 1:
                buttons = shortcut
        if len(buttons) != 1:
            raise AcpError(f'{self.label}没有可核验的' + ('新任务入口。' if task else '新对话入口。'))
        self.invoke(buttons[0])
        self._composer_cache = None
        for _ in range(5):
            time.sleep(0.2)
            try:
                doc = self.document()
                editor, _ = self.composer(doc)
                if not self.editor_text(editor) and (editor.GetRuntimeId() != old_identity or self.empty_home(doc)):
                    return doc
            except (AcpError, COMError):
                continue
        raise AcpError(f'{self.label}没有打开空白会话。')

    def is_new_entry(self, control):
        parent = control.GetParentControl()
        return (parent is not None and parent.AutomationId == 'flow_chat_sidebar'
                and 'group/sidebar_nav_item' in control.ClassName.split())

    def doubao_sidebar(self, doc, include_offscreen=False):
        sidebars = self.find(doc, lambda item: item.AutomationId == 'flow_chat_sidebar', depth=24,
                             include_offscreen=include_offscreen)
        return sidebars[0] if len(sidebars) == 1 else None

    def open_doubao_sidebar(self):
        doc = self.document()
        # 文档地址已经是主聊天界面时侧栏必然存在，不必遍历控件树确认。
        if self.document_value(doc).startswith('chrome://doubao-chat/'):
            return doc
        if self.doubao_sidebar(doc) is not None or self.doubao_links(doc):
            return doc
        buttons = self.find(doc, lambda item: item.ControlTypeName == 'ButtonControl'
                            and item.Name in ('展开侧栏', '收起侧栏'))
        if len(buttons) == 1:
            self.invoke(buttons[0])
            for _ in range(10):
                time.sleep(0.15)
                doc = self.document()
                if self.doubao_sidebar(doc) is not None or self.doubao_links(doc):
                    return doc
        # 窗口被遮挡/缩在后面时 Web 控件会整体标成 offscreen，拉一次前台再找。
        try:
            from bridge.window_activation import activate
            activate(self.hwnd)
        except (ImportError, OSError):
            pass
        for _ in range(6):
            time.sleep(0.2)
            doc = self.document()
            if (self.doubao_sidebar(doc, include_offscreen=True) is not None
                    or self.doubao_links(doc, include_offscreen=True)):
                return doc
        raise AcpError('豆包对话侧栏暂不可用。请展开侧栏再重试。')

    def doubao_links(self, doc, include_offscreen=False):
        sidebar = self.doubao_sidebar(doc, include_offscreen=include_offscreen)
        # 侧栏锚点在部分版本会换 aid，但会话行本身仍可核验；找不到锚点就整页找。
        root = sidebar if sidebar is not None else doc
        return self.find(root, lambda item: item.ControlTypeName == 'HyperlinkControl'
                         and 'group/conversation-item' in item.ClassName.split()
                         and DOUBAO_CHAT_ID.fullmatch(item.AutomationId),
                         include_offscreen=include_offscreen)

    def document_value(self, doc):
        try:
            value = doc.GetValuePattern().Value
            return value if isinstance(value, str) else ''
        except (COMError, AttributeError):
            return ''

    def session_target(self, doc):
        if self.label == APPS['doubao'][0]:
            # 文档地址里直接带当前对话 id（形如 …/chat/38459014661893378），
            # 比遍历侧栏快两个数量级。地址没有 id 时（首页）再回落。
            match = re.search(r'/chat/(?:conversation_)?([0-9]{6,})', self.document_value(doc))
            if match:
                return 'conversation_' + match[1]
            if str(self.document_value(doc)).startswith('chrome://doubao-chat/'):
                # 首页/刚新建的对话，地址里没有对话 id，本来就没有「当前对话」。
                return None
            current = [link.AutomationId for link in self.doubao_links(doc, include_offscreen=True)
                       if 'current=page' in link.AriaProperties.split(';')]
            if len(current) > 1:
                raise AcpError('无法核验豆包唯一的当前对话。')
            if current:
                return current[0]
            return None
        targets = []
        for item in self.find(doc, lambda control: control.ControlTypeName in ('TabItemControl', 'ListItemControl')
                              and control.Name and control.Name != '新建任务'):
            selection = item.GetPattern(self.uia.PatternId.SelectionItemPattern)
            if selection and selection.IsSelected:
                targets.append([item.ControlTypeName, item.AutomationId, item.Name])
        tabs = [target for target in targets if target[0] == 'TabItemControl']
        candidates = tabs or targets
        return candidates[0] if len(candidates) == 1 else None

    def session_is_current(self, doc, record):
        target = record.get('target')
        if self.label == APPS['doubao'][0] and isinstance(target, str):
            return bool(DOUBAO_CHAT_ID.fullmatch(target) and self.session_target(doc) == target)
        # 这里要求标记行严格成行，TextPattern 会把块并成一行，所以走控件遍历（调用很少）。
        lines = self.texts(doc)
        token = record['token']
        return bool(result_text(lines, token) or self.request_sent(doc, lines, token))

    def request_sent(self, doc, lines, token):
        if not submitted_request(lines, token):
            return False
        try:
            editor, _ = self.composer(doc)
            return not submitted_request([self.editor_text(editor)], token)
        except AcpError:
            return False

    def restore_session(self, record, owns_draft):
        if not record:
            return None
        doc = self.document()
        if not self.session_is_current(doc, record):
            target = record.get('target')
            doubao = self.label == APPS['doubao'][0]
            if doubao and isinstance(target, str) and DOUBAO_CHAT_ID.fullmatch(target):
                matches = [link for link in self.doubao_links(doc, include_offscreen=True)
                           if link.AutomationId == target]
            elif isinstance(target, list) and len(target) == 3:
                kind, automation_id, title = target
                matches = self.find(doc, lambda item: item.ControlTypeName == kind and item.AutomationId == automation_id
                                    and (automation_id or item.Name == title))
                if len(matches) > 1:
                    matches = [entry for entry in matches if entry.Name == title]
            else:
                return None
            if len(matches) != 1 or not matches[0].IsEnabled:
                return None
            editor, _ = self.composer(doc)
            self.check_empty_draft(editor, owns_draft)
            entry = matches[0]
            if doubao and isinstance(target, str):
                if entry.IsOffscreen:
                    scroll = entry.GetPattern(self.uia.PatternId.ScrollItemPattern)
                    if not scroll:
                        return None
                    scroll.ScrollIntoView()
                self.invoke(entry)
            else:
                selection = entry.GetPattern(self.uia.PatternId.SelectionItemPattern)
                if not selection:
                    return None
                selection.Select()
            self._composer_cache = None
            for _ in range(12):
                time.sleep(0.2)
                try:
                    doc = self.document()
                    if self.session_is_current(doc, record):
                        break
                except (AcpError, COMError):
                    continue
            else:
                return None
        editor, _ = self.composer(doc)
        self.check_empty_draft(editor, owns_draft)
        return dict(record, target=self.session_target(doc) or record.get('target'))

    def empty_home(self, doc):
        panes = self.find(doc, lambda item: item.AutomationId == 'flow-chat-guidance-page')
        if len(panes) == 1:
            return True
        return any(re.fullmatch(r'豆包工作，让 AI 帮你干活|有什么可以帮你(?:的)?[？?]?|有什么我能帮你的吗[？?]',
                                item) for item in self.texts(doc))

    def focused(self, editor):
        g = self.windows
        if not self.matches(self.hwnd) or g.GetForegroundWindow() != self.hwnd:
            return False
        focused = self.uia.GetFocusedControl()
        return bool(focused and focused.GetRuntimeId() == editor.GetRuntimeId())

    def focus(self, editor):
        from bridge.window_activation import await_attachment_foreground

        g = self.windows
        if not self.matches(self.hwnd):
            raise AcpError(f'{self.label}主窗口已经变化。')
        activated = False
        for _ in range(3):
            editor.SetFocus()
            if self.focused(editor):
                return
            if not activated:
                activated = await_attachment_foreground(self.hwnd, lambda hwnd: g.GetForegroundWindow() == hwnd,
                                                        lambda: self.matches(self.hwnd))
            else:
                from bridge.window_activation import activate
                activate(self.hwnd)
            if activated:
                editor.SetFocus()
                if self.focused(editor):
                    return
            time.sleep(0.15)
        if not activated:
            raise AcpError(f'无法激活{self.label}主窗口。')
        raise AcpError(f'{self.label}输入框焦点无法核验。')

    def paste_text(self, editor, text):
        """整段粘贴；超过客户端单次粘贴上限时切片粘贴。

        WorkBuddy 5.11 单次粘贴超过约 3 千字会把正文折叠成一个
        「WEBRIGE-RE...」摘要块，输入框里就读不到完整请求，草稿核验必然失败。
        分片粘贴实测 6 千多字仍然原样落在输入框里。
        """
        limit = int(getattr(self, 'paste_limit', 0) or 0)
        if not limit or len(text) <= limit:
            self.paste(editor, text)
            return
        for index in range(0, len(text), limit):
            self.paste(editor, text[index:index + limit])
            time.sleep(0.15)

    def paste(self, editor, value, files=False):
        clip = self.clipboard
        self.focus(editor)
        try:
            self.ole.OleInitialize()
        except self.clipboard_errors as error:
            raise AcpError('无法初始化 Windows 剪贴板，这次没有提交客户端任务。') from error
        try:
            for attempt in range(3):
                try:
                    previous = self.ole.OleGetClipboard()
                    clip.OpenClipboard()
                    break
                except self.clipboard_errors as error:
                    if attempt == 2:
                        raise AcpError('Windows 剪贴板正被占用，这次没有提交客户端任务。') from error
                    time.sleep(0.15)
            try:
                clip.EmptyClipboard()
                if files:
                    drop = struct.pack('<IiiII', 20, 0, 0, 0, 1)
                    clip.SetClipboardData(15, drop + ('\0'.join(value) + '\0\0').encode('utf-16-le'))
                else:
                    clip.SetClipboardText(value, 13)
            finally:
                clip.CloseClipboard()
            sequence = clip.GetClipboardSequenceNumber()
            try:
                # 焦点被抢（用户切窗口、客户端自己重绘）时先重新聚焦再粘，
                # 不要一次失焦就让整轮失败——这条以前会把内部报错直接发到微信。
                pasted = False
                for attempt in range(3):
                    try:
                        focused = self.focused(editor)
                    except (COMError, OSError):
                        focused = False
                    if not focused:
                        try:
                            self.focus(editor)
                        except AcpError:
                            if attempt == 2:
                                raise
                    if (self.focused(editor) and clip.GetClipboardSequenceNumber() == sequence):
                        self.uia.SendKeys('{Ctrl}v', waitTime=0.15)
                        time.sleep(0.2)
                        pasted = True
                        break
                    time.sleep(0.15)
                if not pasted and not self.focused(editor):
                    raise AcpError(f'{self.label}输入框焦点已变化。')
            finally:
                if clip.GetClipboardSequenceNumber() == sequence:
                    try:
                        self.ole.OleSetClipboard(previous)
                    except self.clipboard_errors:
                        # The App may already have the correct paste. A restore
                        # error must not strand it before verified submission.
                        self.clipboard_restore_failed = True
        except self.clipboard_errors as error:
            raise AcpError('Windows 剪贴板未能完成输入，这次没有提交客户端任务。') from error
        finally:
            ctypes.windll.ole32.OleUninitialize()

    def stage(self, prompt, token, attachments, active, can_submit, remember_draft, verify_destination=lambda: None):
        editor, container = self.composer(self.document())
        if not active():
            raise TurnInterrupted()
        if attachments:
            verify_destination()
            self.paste(editor, [item['path'] for item in attachments], files=True)
            editor, container = self.composer(self.document())
            for _ in range(12):
                if not active():
                    raise TurnInterrupted()
                editor, container = self.composer(self.document())
                labels = {item.Name for item in self.controls(container, depth=15)}
                if all(item['name'] in labels for item in attachments):
                    break
                time.sleep(0.2)
            else:
                raise AcpError(f'{self.label}未显示已加入的附件，这次没有提交任务。')
        for _ in range(3):
            if not active():
                raise TurnInterrupted()
            verify_destination()
            if self.editor_text(editor):
                raise AcpError(f'{self.label}输入框出现了已有草稿，这次没有提交任务。')
            if not attachments and not remember_draft(prompt):
                raise AcpError('无法记录 Webrige 草稿归属，本轮未输入。')
            self.paste_text(editor, prompt)
            editor, _ = self.composer(self.document())
            draft = self.editor_text(editor)
            if draft:
                break
            time.sleep(0.25)
        if not draft_matches(draft, prompt, token):
            raise AcpError(f'未核验{self.label}草稿，这次没有提交任务。')
        if not attachments and not remember_draft(draft):
            raise AcpError('无法更新 Webrige 草稿归属，本轮未提交。')
        if not self.focused(editor):
            self.focus(editor)
            verify_destination()
            if not draft_matches(self.editor_text(editor), prompt, token):
                raise AcpError(f'未核验{self.label}草稿，这次没有提交任务。')
        if not can_submit():
            raise TurnInterrupted()
        if not attachments and not remember_draft(draft, submitted=True):
            raise AcpError('无法记录桌面任务提交状态，这次没有发送。')
        for _attempt in range(3):
            if self.focused(editor):
                break
            self.focus(editor)
            verify_destination()
            if draft_matches(self.editor_text(editor), prompt, token) and self.focused(editor):
                break
            time.sleep(0.25)
        else:
            raise AcpError(f'{self.label}发送前的输入框焦点已变化。')
        self.uia.SendKeys('{Enter}', waitTime=0.15)

    def download(self, doc, prefix):
        matches = self.find(doc, lambda control: control.ControlTypeName == 'ButtonControl'
                            and DOWNLOAD.match(control.Name or '') and self.artifact_name(control, prefix))
        if len(matches) != 1:
            return ''
        name = self.artifact_name(matches[0], prefix)
        self.invoke(matches[0])
        return name

    def local_artifact(self, doc, prefix, root):
        def matching_file(control):
            if control.ControlTypeName != 'ButtonControl':
                return False
            path = Path(control.Name or '')
            if (not path.is_absolute() or not path.is_relative_to(root)
                    or path.stem != prefix or path.suffix.lower() not in ARTIFACT_EXTENSIONS):
                return False
            container = control.GetParentControl()
            # The native file card exposes a second button with its local path.
            container = container.GetParentControl() if container else None
            return bool(container and 'group/file-card' in container.ClassName.split())

        paths = set()
        for control in self.find(doc, matching_file):
            try:
                path, _ = bounded_file(Path(control.Name), root)
                paths.add(path)
            except (COMError, OSError, ValueError):
                continue
        return paths.pop() if len(paths) == 1 else None

    def artifact_name(self, control, prefix):
        name_pattern = re.compile(r'\b' + re.escape(prefix) + r'\.(?:pdf|pptx|docx|xlsx|txt|png|jpg|zip)\b', re.I)
        node = control
        for _ in range(4):
            values = set(name_pattern.findall((node.Name or '') + '\n' + '\n'.join(self.texts(node))))
            if len(values) == 1:
                return values.pop()
            node = node.GetParentControl()
            if node is None or node.ControlTypeName in ('DocumentControl', 'WindowControl'):
                break
        return ''


class WorkBuddyWindow(WindowsApp):
    # 超过约 3 千字的单次粘贴会被折叠成摘要块，按片粘。
    paste_limit = 2500

    def is_app_document(self, control):
        return super().is_app_document(control) or (control.Name or '').startswith(self.label + ' ')

    def editor_text(self, editor):
        text = super().editor_text(editor).lstrip('\ufeff').strip()
        if text == '今天帮你做些什么？@ 添加上下文，/调用技能与指令':
            return ''
        return text

    def send_button(self, root):
        buttons = self.find(root, lambda control: control.ControlTypeName == 'ButtonControl'
                            and control.Name == '发送', depth=8)
        return buttons[0] if len(buttons) == 1 else None

    def composer(self, doc):
        try:
            doc_id = doc.GetRuntimeId()
        except (COMError, OSError):
            doc_id = None
        cached = getattr(self, '_composer_cache', None)
        if cached is not None:
            editor, scope, cached_doc = cached
            try:
                if cached_doc == doc_id and editor.Exists(0, 0) and scope.Exists(0, 0):
                    return editor, scope
            except (COMError, OSError):
                pass
            self._composer_cache = None
        editors = self.find(doc, lambda control: control.ControlTypeName == 'EditControl'
                            and control.IsKeyboardFocusable and control.GetPattern(self.uia.PatternId.ValuePattern))
        matches = []
        for editor in editors:
            scope = editor
            for _ in range(6):
                scope = scope.GetParentControl()
                if scope is None or scope.ControlTypeName == 'DocumentControl':
                    break
                if self.send_button(scope) is not None:
                    matches.append((editor, scope))
                    break
        if len(matches) != 1:
            raise AcpError('无法核验 WorkBuddy 的任务输入框。')
        self._composer_cache = (matches[0][0], matches[0][1], doc_id)
        return matches[0]

    def open_new(self, doc, task, owns_draft=lambda _: False):
        try:
            editor, _ = self.composer(doc)
        except AcpError:
            editor = None
        if editor is not None:
            self.check_empty_draft(editor, owns_draft)
        tabs = self.find(doc, lambda control: control.ControlTypeName == 'TabItemControl'
                         and control.Name == '新建任务')
        if len(tabs) != 1 or not tabs[0].IsEnabled:
            raise AcpError('无法核验 WorkBuddy 的新建任务入口。')
        legacy = tabs[0].GetPattern(self.uia.PatternId.LegacyIAccessiblePattern)
        if legacy and legacy.DefaultAction.casefold() in ('点击', 'click', 'press'):
            legacy.DoDefaultAction()
        else:
            selection = tabs[0].GetPattern(self.uia.PatternId.SelectionItemPattern)
            if not selection:
                raise AcpError('WorkBuddy 新建任务控件不支持安全调用。')
            selection.Select()
        for _ in range(15):
            time.sleep(0.2)
            doc = self.document()
            fresh = self.find(doc, lambda control: control.ControlTypeName == 'TabItemControl'
                              and control.Name == '新建任务')
            if len(fresh) == 1:
                selection = fresh[0].GetPattern(self.uia.PatternId.SelectionItemPattern)
                if selection and selection.IsSelected:
                    self._composer_cache = None
                    editor, _ = self.composer(doc)
                    if not self.editor_text(editor):
                        return doc
        raise AcpError('WorkBuddy 未切换到可核验的空白任务。')

    def stage(self, prompt, token, attachments, active, can_submit, remember_draft, verify_destination=lambda: None):
        editor, scope = self.composer(self.document())
        if not active() or self.editor_text(editor):
            raise AcpError('WorkBuddy 的任务输入状态已变化。')
        verify_destination()
        # Setting the accessibility value alone updates the text but does not
        # activate the desktop application's input handler or Send button.
        self.paste_text(editor, prompt)
        editor, scope = self.composer(self.document())
        button = self.send_button(scope)
        draft = self.editor_text(editor)
        verified = draft_matches(draft, prompt, token, title_removed=True)
        if verified:
            remember_draft(draft)
        if not verified or not self.focused(editor) or button is None or not button.IsEnabled:
            raise AcpError('WorkBuddy 的任务草稿无法核验，这次没有提交。')
        if not can_submit():
            raise TurnInterrupted()
        if not remember_draft(draft, submitted=True):
            raise AcpError('无法记录 WorkBuddy 任务提交状态，这次没有发送。')
        self.invoke(button)


class DesktopApp:
    def prewarm(self, settings, system=''):
        # 桌面客户端没有常驻子进程可预热；预热也不能去碰用户的窗口。
        return None

    def __init__(self, state, stopping, on_event, permissions, tools=None, *, key):
        self.state, self.stopping, self.on_event, self.tools = Path(state), stopping, on_event, tools
        self.key = key
        self.label = APPS[key][0]
        self.drafts = self.state / 'desktop-app-tasks' / key / 'pending-draft.json'

    def workspace(self, settings):
        if settings.get('capability', 'owner') != 'owner':
            path = settings.get('workspace')
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise AcpError(f'当前会话没有可用的{self.label}隔离工作区。')
            return str(make_directory(Path(path)))
        custom = settings.get(self.key + 'Workspace')
        if custom:
            chosen = Path(custom)
            if not chosen.is_absolute() or not chosen.is_dir():
                raise AcpError(f'{self.label}的附件与成果工作区不存在。')
            return str(make_directory(chosen))
        return str(make_directory(self.state / 'desktop-app-tasks' / self.key))

    def catalog(self, settings, system, selected=''):
        path = installed_app(self.key)
        message = (f'已发现{self.label}客户端。使用 App 内的登录账号与工具。'
                   if path else f'未发现{self.label}，请安装并登录 Windows 客户端。')
        static_models = WORKBUDDY_MODELS if self.key == 'workbuddy' else DOUBAO_MODELS
        options = {'models': [{'id': name, 'name': name} for name in static_models] if path else [],
                   'reasoning': [], 'currentModel': '', 'currentReasoning': '', 'message': message}
        if not settings.get('refreshDesktopOptions') or not path:
            return options
        if not DESKTOP_UI.acquire(blocking=False):
            options['message'] = f'{self.label}菜单暂未刷新，桌面引擎正在处理会话。'
            return options
        cleanup = ExitStack()
        cleanup.callback(DESKTOP_UI.release)
        try:
            from uiautomation import UIAutomationInitializerInThread

            cleanup.enter_context(UIAutomationInitializerInThread())
            cleanup.enter_context(_WrgGuiMutex(1500))
            panel = WorkBuddyWindow(self.label, path) if self.key == 'workbuddy' else WindowsApp(self.label, path)
            panel.connect()
            if panel.windows.GetForegroundWindow() != panel.hwnd:
                raise AcpError(f'请把{self.label}置于前台后刷新模型与推理。')
            label, menu = panel.open_model_menu(self.key, True)
            try:
                models = panel.model_rows(menu, self.key, True)
                if models:
                    options['models'] = [{'id': name, 'name': name} for name in models]
                options['currentModel'] = (label.removeprefix('Select model: ') if self.key == 'workbuddy'
                                           else max((name for name in models if label.startswith(name + ' ')),
                                                    key=len, default=''))
                if not selected or selected == options['currentModel']:
                    current, levels = panel.reasoning_rows(menu)
                    options['currentReasoning'] = current
                    options['reasoning'] = [{'id': name, 'name': name} for name in levels]
                if not options['reasoning']:
                    options['message'] = f'已读取{self.label}模型。当前菜单未公开可调整的推理档位。'
            finally:
                panel.close_options(self.key, True)
        except (COMError, OSError, RuntimeError) as error:
            options['message'] = str(error) if isinstance(error, AcpError) else f'暂时无法读取{self.label}菜单。'
        finally:
            cleanup.close()
        return options

    def saved_draft(self, text):
        fingerprint = draft_fingerprint(text)
        if fingerprint is None:
            return {}
        records = self.draft_records()
        digests = {fingerprint['sha256'], hashlib.sha256(text.encode('utf-8')).hexdigest()}
        return next((record for record in records if record.get('token') == fingerprint['token']
                     and record.get('sha256') in digests), {})

    def draft_records(self):
        try:
            saved = json.loads(self.drafts.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return []
        if isinstance(saved, dict):
            saved = [saved]
        return [record for record in saved if isinstance(record, dict)] if isinstance(saved, list) else []

    def owns_draft(self, text):
        return bool(self.saved_draft(text))

    def remember_draft(self, text, *, submitted=False):
        record = draft_fingerprint(text)
        if record is None:
            return False
        record['submitted'] = submitted
        records = [record, *(previous for previous in self.draft_records()
                             if previous.get('token') != record['token'] or previous.get('sha256') != record['sha256'])]
        return self.write_draft_records(records[:16])

    def write_draft_records(self, records):
        try:
            make_directory(self.drafts.parent)
            temporary = self.drafts.with_suffix('.tmp')
            temporary.write_text(json.dumps(records), encoding='utf-8')
            temporary.replace(self.drafts)
            return True
        except (OSError, ValueError):
            return False

    def execute(self, settings, system, previous, remember, text, context, attachments=(), control=None):
        scope = settings.get('capability', 'owner')
        restricted = scope != 'owner'
        executable = installed_app(self.key)
        if executable is None:
            raise AcpError(f'未发现{self.label} Windows 客户端。')
        if restricted and self.key == 'workbuddy':
            raise AcpError('当前 WorkBuddy 接口无法核验本轮受限权限，未提交任务。')
        if scope == 'chat':
            attachments = [dict(item, name=Path(item['path']).name) for item in attachments
                           if item.get('inline_only') and item['mime'].startswith('image/')]
        token = secrets.token_hex(6)
        prefix = 'webrige-' + token
        output = settings.get('taskOutput') if scope != 'chat' else None
        wants_file = bool(output and re.search(r'发(?:回|给|过来)|回传|下载|另存|交付|send back', text, re.I)
                          and (attachments or re.search(r'文件|图片|照片|截图|文档|表格|PDF|PPT|file|image', text, re.I)))
        workbuddy = self.key == 'workbuddy'
        sources = ''
        if workbuddy and attachments:
            sources = '\n本轮经允许读取的本机附件，请用内置文件工具打开下列完整路径：\n'
            sources += '\n'.join(item['path'] for item in attachments) + '\n'
        artifact = ''
        if wants_file:
            artifact = (f'成果请使用文件工具保存到这个本机目录：{output}\n'
                        f'文件名使用 {prefix} 加所需扩展名。保存完成后再回复。\n' if workbuddy
                        else f'如生成成果文件，请令文件名为 {prefix}. 加原任务所需的扩展名，并提供下载。\n')
        # Ordinary Doubao chats upload the supplied files without opening a
        # native work surface that may have access to the user's projects.
        task = workbuddy or not restricted and (bool(attachments) or wants_file)
        profile = [str(executable), getattr(system, 'binding_text', system), settings.get('persona'), task,
                   settings.get(self.key + 'ModelChoice'), settings.get(self.key + 'Reasoning'),
                   settings.get(self.key + 'Workspace'), settings.get('doubaoChatMode')]

        def signature(values):
            return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

        stamp = signature(profile if workbuddy else [*profile[:3], scope, *profile[4:]])
        restored = None
        initial_target = None

        def active():
            return not self.stopping.is_set() and (not control or not control.cancelled.is_set() and control.authorized())

        def verify_destination():
            if restored:
                if not panel.session_is_current(panel.document(), restored):
                    raise AcpError(f'{self.label}的当前对话已变化，这次没有提交。')
            elif not workbuddy and panel.session_target(panel.document()) != initial_target:
                raise AcpError('豆包的当前对话已变化，这次没有提交。')

        def can_submit():
            if restricted:
                panel.verify_doubao_chat()
            verify_destination()
            return active() and (not control or control.protect())

        if not DESKTOP_UI.acquire(timeout=8):
            raise AcpError(f'{self.label}正在读取模型设置，请稍等后重试。')
        cleanup = ExitStack()
        cleanup.callback(DESKTOP_UI.release)
        try:
            if not active():
                raise TurnInterrupted()
            from uiautomation import UIAutomationInitializerInThread

            cleanup.enter_context(UIAutomationInitializerInThread())
            panel = WorkBuddyWindow(self.label, executable) if workbuddy else WindowsApp(self.label, executable)
            with _WrgGuiMutex():
                panel.connect()
                panel.await_document()
                previous_target = panel.session_target(panel.open_doubao_sidebar()) if not workbuddy else None
                saved = previous(stamp)
                if saved:
                    restored = panel.restore_session(saved_session(saved), self.owns_draft)
                    if not restored:
                        raise SessionResumeError(f'{self.label}暂时无法恢复原来的会话，本轮未提交。')
                elif not restricted and not workbuddy:
                    # Bring forward an older owner binding when its native
                    # conversation can still be verified.
                    for old_task in (task, not task):
                        legacy = saved_session(previous(signature([*profile[:3], old_task, *profile[4:]])))
                        if legacy:
                            restored = panel.restore_session(dict(legacy, task=old_task), self.owns_draft)
                            if restored:
                                break
                if restored and isinstance(restored.get('task'), bool):
                    task = restored['task']
                if restricted:
                    task = False
                if not restored:
                    opened = panel.open_new(panel.document(), task=task, owns_draft=self.owns_draft)
                    if not workbuddy:
                        initial_target = panel.session_target(opened)
                        if initial_target and initial_target == previous_target:
                            raise AcpError('豆包未切换到新的空白对话，本轮未提交。')
                    model = settings.get(self.key + 'ModelChoice') if task else settings.get('doubaoChatMode')
                    effort = settings.get(self.key + 'Reasoning') if task else ''
                    panel.configure(self.key, task, model, effort)
                if restricted:
                    panel.verify_doubao_chat()
                request = (f'WEBRIGE-REQUEST-{token}\n' + (system + '\n\n' if not restored else '')
                           + '仅使用当前 App 的授权工具和所提供的文件。禁止操作系统设置、磁盘或其他会话。\n'
                           + context(new=not restored) + '\n' + sources + artifact + '\n当前任务：\n' + text
                           + f'\n\n首行 WEBRIGE-RESULT-{token}，末行 WEBRIGE-DONE-{token}，正文写在两行之间。')
                panel.stage(request, token, () if workbuddy else attachments, active, can_submit, self.remember_draft,
                            verify_destination=verify_destination)
            record = {'token': token, 'task': task, 'target': restored.get('target') if restored else initial_target}
            remember(stamp, json.dumps(record, ensure_ascii=False))
            if panel.clipboard_restore_failed:
                self.on_event('log', stage='engine', status='clipboard_restore_failed',
                              message='任务已提交。Windows 未能恢复输入前的剪贴板。')
            deadline = time.monotonic() + (300 if workbuddy else WAIT_SECONDS)
            next_deep = 0.0
            while active() and time.monotonic() < deadline:
                time.sleep(0.2)
                try:
                    doc = panel.document()
                    fast = panel.document_text(doc)
                    lines = [fast]
                    answer = result_text(lines, token)
                    if not answer and time.monotonic() >= next_deep:
                        # TextPattern 会把块并成一行，标记行不一定成行；
                        # 每秒用控件遍历做一次权威解析，其余轮询走快照。
                        next_deep = time.monotonic() + 1.0
                        lines = panel.texts(doc)
                        answer = result_text(lines, token)
                    if not record['target'] and (answer or panel.request_sent(doc, lines, token)):
                        target = panel.session_target(doc)
                        if target and (restored or target != previous_target):
                            record['target'] = target
                            remember(stamp, json.dumps(record, ensure_ascii=False))
                except (COMError, AcpError):
                    # 客户端重绘/切走时控件会短暂读不到；只有窗口真的没了才放弃。
                    if not panel.matches(panel.hwnd, visible=False):
                        raise
                    continue
                if answer:
                    if not active():
                        raise TurnInterrupted()
                    records = self.draft_records()
                    if any(item.get('token') == token for item in records):
                        self.write_draft_records([item for item in records if item.get('token') != token])
                    if wants_file:
                        answer += '\n' + self.deliver_artifact(panel, doc, prefix, Path(output), active)
                    return answer
            if not active():
                raise TurnInterrupted()
            raise AcpError(f'未取得{self.label}本次任务的已完成回复，请查看客户端。')
        except (COMError, OSError, RuntimeError) as error:
            if isinstance(error, AcpError):
                raise
            raise AcpError(f'{self.label}桌面控件或附件暂不可用。') from error
        finally:
            cleanup.close()

    def deliver_artifact(self, panel, doc, prefix, output, active):
        if not active() or not self.tools:
            return '未提交微信附件。'
        if self.key == 'workbuddy':
            try:
                candidates = [path for path in output.glob(prefix + '.*')
                              if path.stem == prefix and path.suffix.lower() in ARTIFACT_EXTENSIONS]
                if len(candidates) == 1:
                    saved, _ = bounded_file(candidates[0], output)
                    return self.send_artifact(saved)
            except (OSError, ValueError):
                pass
            return 'WorkBuddy 未在本轮成果目录写入可核验的文件。'
        directory = Path.home() / 'Doubao' / 'chats'
        source = panel.local_artifact(doc, prefix, directory) if self.key == 'doubao' else None
        if source is None:
            directory = Path.home() / 'Downloads'
            if not directory.is_dir():
                return '请在客户端中查看成果。未找到可用的 Windows 下载目录。'
            before = set(directory.glob(prefix + '.*'))
            name = panel.download(doc, prefix)
            if not name:
                return '未找到可以核验的成果下载按钮。请在客户端查看结果。'
            source = directory / name
            if source in before:
                return '下载目录已存在同名文件，无法核验本次成果。'
        deadline = time.monotonic() + 12
        while active() and time.monotonic() < deadline:
            if source.is_file():
                try:
                    _, first = bounded_file(source, directory)
                    time.sleep(0.35)
                    _, second = bounded_file(source, directory)
                    if (first.st_size, first.st_mtime_ns) != (second.st_size, second.st_mtime_ns):
                        continue
                    saved = copy_attachment(source, directory, output)
                except (OSError, ValueError):
                    return '无法验证客户端导出的成果。'
                return self.send_artifact(saved)
            time.sleep(0.3)
        return '客户端没有完成文件下载，请查看客户端。'

    def send_artifact(self, saved):
        result = wechat_tool('tools/call', {'name': 'send_file', 'arguments': {'path': str(saved)}}, self.tools)
        return result['content'][0]['text']

    def close(self):
        pass
