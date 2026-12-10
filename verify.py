"""Local tests for the Webrige conversation and transport contracts."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from zipfile import ZipFile
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from acp_client import TurnInterrupted, desktop_launcher, find_harness, workspaces
from conversation import ConversationService, Store, TurnControl, PREVIEW
from webrige import config_for_bridge, start_http
from media_features import choose_sticker, choose_voice, sync_voice
from reply_format import wechat_bubbles


class HarnessDiscovery(unittest.TestCase):
    def test_session_resume_only_replaces_an_explicitly_missing_session(self):
        from queue import Queue
        from unittest.mock import Mock, call
        from acp_client import AcpClient, Harness, SessionResumeError

        for error, expired in (
            ({'message': 'Session not found: old-session'}, True),
            ({'message': 'Transport error while loading session'}, False),
            ({'message': 'Timeout', 'data': {'code': 'network_error'}}, False),
        ):
            with self.subTest(error=error):
                engine = Harness(self.root, threading.Event(), Mock(), Mock())
                engine.ensure = Mock(return_value=(str(self.root), 'stamp'))
                client = object.__new__(AcpClient)
                client.sequence = 0
                client.frames = Queue()
                client.frames.put({'id': 1, 'error': error})
                client.frames.put({'id': 2, 'result': {'sessionId': 'new-session'}})
                client.control = None
                client.stopping = threading.Event()
                client.write = Mock()
                client.inline_images = True
                client.last_tools = 0
                client.prompt = Mock(return_value='回复')
                client.close = Mock()
                engine.client = client
                context = Mock(return_value='只包含该微信聊天的历史')
                remember = Mock()
                previous = Mock(return_value='old-session')
                if expired:
                    self.assertEqual(engine.execute({}, '', previous, remember, '原消息', context), '回复')
                    remember.assert_called_once_with('stamp', 'new-session')
                    context.assert_called_once_with(new=True)
                    self.assertEqual(client.prompt.call_count, 1)
                    self.assertEqual(client.prompt.call_args.args[0], 'new-session')
                    self.assertEqual(client.write.call_args_list, [
                        call(id=1, method='session/resume',
                             params={'cwd': str(self.root), 'mcpServers': [], 'sessionId': 'old-session'}),
                        call(id=2, method='session/new', params={'cwd': str(self.root), 'mcpServers': []}),
                    ])
                else:
                    with self.assertRaises(SessionResumeError):
                        engine.execute({}, '', previous, remember, '原消息', context)
                    self.assertEqual(client.write.call_count, 1)
                    remember.assert_not_called()
                    client.prompt.assert_not_called()

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.local = self.root / 'Local AppData'
        self.community = self.root / 'Custom install' / 'DSH Desktop.exe'
        self.community_cli = self.community.parent / 'resources/app/lib/desktop-cli.js'
        self.community_core = self.community.parent / 'resources/app/node_modules/@deepseek-ai/dsh/lib/bin.js'
        for path in (self.community, self.community_cli, self.community_core):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.enterContext(patch.dict(os.environ, {'LOCALAPPDATA': str(self.local),
                                                  'ProgramFiles': str(self.root / 'Program Files')}))

    def test_custom_dsh_desktop_uses_its_packaged_cli(self):
        with patch('acp_client.dsh_desktop_shortcuts') as shortcuts:
            self.assertEqual(find_harness(str(self.community)), str(self.community))
        shortcuts.assert_not_called()
        self.assertEqual(desktop_launcher(self.community),
                         [str(self.community), '--expose-internals', str(self.community_cli)])

    def test_community_shortcut_requires_both_runtime_files(self):
        broken = self.root / 'Incomplete install' / 'DSH Desktop.exe'
        broken.parent.mkdir()
        broken.touch()
        with patch('acp_client.dsh_desktop_shortcuts', return_value=[str(broken), str(self.community)]):
            self.assertEqual(find_harness(), str(self.community))
            self.community_core.unlink()
            self.assertEqual(find_harness(), '')

    def test_official_default_still_uses_its_asar_cli(self):
        official = self.local / 'Programs/DeepSeek Harness/DeepSeek Harness.exe'
        archive = official.parent / 'resources/app.asar'
        archive.parent.mkdir(parents=True)
        archive.touch()
        official.touch()
        with patch('acp_client.dsh_desktop_shortcuts', return_value=[str(self.community)]) as shortcuts:
            self.assertEqual(find_harness(), str(official))
        shortcuts.assert_not_called()
        cli = archive / 'dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js'
        self.assertEqual(desktop_launcher(official), [str(official), '--expose-internals', str(cli)])

    def test_dsh_authentication_errors_distinguish_api_keys_from_desktop_login(self):
        from acp_client import acp_error_message

        key_error = acp_error_message({'message': 'Credential is missing',
                                       'data': {'provider': 'deepseek-official', 'required': 'DEEPSEEK_API_KEY'}})
        self.assertIn('DSH 账号', key_error)
        self.assertIn('API Key', key_error)
        self.assertNotIn('登录状态不可用', key_error)
        self.assertIn('DSH 账号登录状态不可用',
                      acp_error_message({'message': 'Unauthorized', 'data': {'provider': 'deepseek-account'}}))
        self.assertIn('当前模型在 DSH 中不可用',
                      acp_error_message({'message': 'model_unavailable', 'data': {'provider': 'deepseek-account'}}))
        self.assertIn('请检查其运行和网络状态',
                      acp_error_message({'message': 'account is rate limited'}))


class DesktopDraftVerification(unittest.TestCase):
    def test_doubao_can_clear_an_older_owned_draft_after_recording_a_newer_one(self):
        from desktop_client import DesktopApp, draft_fingerprint

        with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
            desktop = DesktopApp(Path(scratch), threading.Event(), None, None, key='doubao')
            first = 'WEBRIGE-REQUEST-001122aabbcc\n第一条任务'
            second = 'WEBRIGE-REQUEST-abcdef012345\n第二条任务'
            desktop.drafts.parent.mkdir(parents=True)
            desktop.drafts.write_text(json.dumps(dict(draft_fingerprint(first), submitted=False)), encoding='utf-8')
            self.assertTrue(desktop.remember_draft(second, submitted=True))
            self.assertTrue(desktop.owns_draft(first.replace('\n', '\r\n')))
            self.assertTrue(desktop.saved_draft(second)['submitted'])
            self.assertFalse(desktop.owns_draft(first + '用户手动补写'))
            self.assertNotIn('第一条任务', desktop.drafts.read_text(encoding='utf-8'))

    @unittest.skipUnless(os.name == 'nt', 'Requires Windows COM')
    def test_doubao_initializes_com_in_both_worker_threads(self):
        from concurrent.futures import ThreadPoolExecutor
        import ctypes
        from ctypes import wintypes
        from unittest.mock import Mock

        from acp_client import AcpError
        from desktop_client import DesktopApp
        import uiautomation  # Load the library before creating either worker thread.

        query = ctypes.windll.ole32.CoGetContextToken
        query.argtypes = [ctypes.POINTER(ctypes.c_size_t)]
        query.restype = wintypes.LONG

        def status():
            return query(ctypes.byref(ctypes.c_size_t())) & 0xffffffff

        def connect():
            self.assertEqual(status(), 0)
            raise AcpError('本地测试停止')

        with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
            root = Path(scratch)
            engine = DesktopApp(root, threading.Event(), lambda *args, **kwargs: None, None, key='doubao')
            panel = Mock(connect=Mock(side_effect=connect))

            def read_models():
                self.assertEqual(status(), 0x800401f0)
                self.assertEqual(engine.catalog({'refreshDesktopOptions': True}, '')['message'], '本地测试停止')
                self.assertEqual(status(), 0x800401f0)

            def chat():
                self.assertEqual(status(), 0x800401f0)
                with self.assertRaisesRegex(AcpError, '本地测试停止'):
                    engine.execute({}, '', lambda _: None, lambda *_: None, '测试', lambda **_: '')
                self.assertEqual(status(), 0x800401f0)

            with (
                patch('desktop_client.installed_app', return_value=root / 'Doubao.exe'),
                patch('desktop_client._WRG_GUI_MUTEX_NAME', 'Local\\WebrigeComTest-' + root.name),
                patch('desktop_client.WindowsApp', return_value=panel),
            ):
                for task in (read_models, chat):
                    with ThreadPoolExecutor(max_workers=1) as worker:
                        worker.submit(task).result(timeout=4)
            self.assertEqual(panel.connect.call_count, 2)

    def test_doubao_placeholder_only_counts_as_empty_in_a_marked_editor(self):
        from unittest.mock import Mock
        from acp_client import AcpError
        from desktop_client import WindowsApp

        app = WindowsApp.__new__(WindowsApp)
        app.label, app.uia = '豆包', Mock()
        placeholder = '发消息，或输入 /'
        text = Mock(DocumentRange=Mock(GetText=Mock(return_value=placeholder + '\n')))
        paragraph = Mock(ClassName='is-empty is-editor-empty')
        editor = Mock(ClassName='tiptap ProseMirror', GetChildren=Mock(return_value=[paragraph]))
        editor.GetPattern.side_effect = lambda key: text if key == app.uia.PatternId.TextPattern else None
        self.assertEqual(app.check_empty_draft(editor, lambda _: False), '')

        # Identical text in a nonempty editor is still protected as a draft.
        paragraph.ClassName = ''
        with self.assertRaisesRegex(AcpError, '未发送草稿'):
            app.check_empty_draft(editor, lambda _: False)

    def test_doubao_rechecks_the_draft_after_restoring_focus(self):
        from unittest.mock import Mock
        from acp_client import AcpError
        from desktop_client import WindowsApp

        token = '0aba83e029a1'
        prompt = f'WEBRIGE-REQUEST-{token}\n合成测试消息'
        for changed in (False, True):
            with self.subTest(changed=changed):
                app = WindowsApp.__new__(WindowsApp)
                app.label, app.uia = '豆包', Mock()
                app.document, app.paste, app.focus = Mock(), Mock(), Mock()
                editor = Mock()
                app.composer = Mock(return_value=(editor, None))
                app.editor_text = Mock(side_effect=['', prompt, prompt + ('用户补充' if changed else '')])
                app.focused = Mock(side_effect=[False, True])
                submit, remember = Mock(return_value=True), Mock(return_value=True)
                if changed:
                    with self.assertRaisesRegex(AcpError, '未核验'):
                        app.stage(prompt, token, (), lambda: True, submit, remember)
                    app.uia.SendKeys.assert_not_called()
                    submit.assert_not_called()
                else:
                    app.stage(prompt, token, (), lambda: True, submit, remember)
                    app.uia.SendKeys.assert_called_once_with('{Enter}', waitTime=0.15)
                    remember.assert_called_with(prompt, submitted=True)
                app.focus.assert_called_once_with(editor)

    def test_doubao_records_draft_ownership_before_an_interrupted_paste(self):
        from unittest.mock import Mock
        from desktop_client import WindowsApp

        app = WindowsApp.__new__(WindowsApp)
        app.label, app.uia, app.document = '豆包', Mock(), Mock()
        editor = Mock()
        app.composer = Mock(return_value=(editor, None))
        app.editor_text = Mock(return_value='')
        token = '0aba83e029a1'
        prompt = f'WEBRIGE-REQUEST-{token}\n本机试聊'
        remember = Mock(return_value=True)

        def interrupt(_editor, _prompt):
            remember.assert_called_once_with(prompt)
            raise TurnInterrupted()

        app.paste = Mock(side_effect=interrupt)
        with self.assertRaises(TurnInterrupted):
            app.stage(prompt, token, (), lambda: True, Mock(), remember)
        app.uia.SendKeys.assert_not_called()


class WeChatSendVerification(unittest.TestCase):
    def test_zstd_mentions_prefer_account_ids_and_only_fall_back_at_start(self):
        from importlib import import_module
        from unittest.mock import Mock
        import zstandard

        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]):
            metadata = import_module('mention_meta')
            db = Mock()
            message = {'shard': 'message_0', 'local_id': 1}
            compressor = zstandard.ZstdCompressor(write_content_size=False)

            def check(xml, text, encoding='utf-8'):
                db._run_msg_query.return_value = [{'shard': 'message_0', 'source': compressor.compress(xml.encode(encoding))}]
                return metadata.group_addressed(db, 'group@chatroom', message, text, {'wxid_self'}, lambda: ['机器人'])

            self.assertTrue(check('<atuserlist>wxid_self</atuserlist>', '@群昵称 你好'))
            self.assertTrue(check('<atuserlist>wxid_self</atuserlist>', '@群昵称 你好', 'utf-16-le'))
            self.assertTrue(check(' ' * 10_000 + '<atuserlist>wxid_self</atuserlist>', '@群昵称 你好'))
            self.assertFalse(check('<atuserlist>wxid_self</atuserlist>' + ' ' * (4 * 1024 * 1024), '@群昵称 你好'))
            self.assertFalse(check('<atuserlist>wxid_other</atuserlist>', '@机器人 你好'))
            self.assertFalse(check('<atuserlist></atuserlist>', '@机器人 你好'))
            self.assertTrue(check('<msgsource/>', '＠机器人 你好'))
            self.assertFalse(check('<msgsource/>', '有人提到 @机器人 你好'))
            self.assertFalse(check('<msgsource/>', '@机器人甲 你好'))

    def test_newly_discovered_conversation_keeps_first_live_message(self):
        from importlib import import_module
        from unittest.mock import Mock

        bridge = str(ROOT / 'transport-source/bridge')
        chat = 'new@chatroom'
        with patch.object(sys, 'path', [bridge, *sys.path]):
            listener_module = import_module('live_listener')
            db = Mock()
            db.get_sessions.side_effect = [[], [{'username': chat}], [{'username': chat}]]
            db._run_msg_query.side_effect = lambda user, build: build([])
            db._shard_rows.return_value = [{'sort_seq': 9001}]
            message = {'sort_seq': 9001}
            db.get_new_messages.side_effect = [[message], []]
            listener = listener_module.LiveListener(db, 7, watermark_file='')
            listener.add_all(Mock())
            with patch.object(listener, '_dispatch') as dispatch:
                listener._poll_once()
                listener._poll_once()
            db._run_msg_query.assert_called_once()
            self.assertEqual([call.kwargs['since_seq'] for call in db.get_new_messages.call_args_list], [9000, 9001])
            dispatch.assert_called_once_with(chat, [message])

    def test_foreground_reply_recovers_a_cold_window_before_input(self):
        from importlib import import_module
        from unittest.mock import Mock
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient
        from wechatauto import uia_driver

        bridge = str(ROOT / 'transport-source/bridge')
        engine = Mock(WEBRIGE_NATIVE_UIA=True)
        engine.uia_boot.tree_state.side_effect = ['shell', 'ok']
        runtime = Mock(ACCOUNT={'hwnd': 42})
        runtime.aliases_for.return_value = ['实验']
        runtime.restore_native_uia_window.return_value = True
        runtime.force_send_foreground.return_value = True
        operation = Mock(effect_started=False)
        shell, restored = Mock(), Mock()
        shell.Element.FindFirst.return_value = None
        restored.Element.FindFirst.side_effect = [None, object()]
        editor = Mock(ControlType=auto.ControlType.EditControl)
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules, {'engine': engine}):
            sender = import_module('sender_mixin')
            with (patch.object(sender, 'G', engine),
                  patch('send_attempt.bind_runtime_identity', return_value=True),
                  patch.object(auto, 'ControlFromHandle', side_effect=[shell, restored]),
                  patch.object(_AutomationClient, 'instance'),
                  patch.object(auto.Control, 'CreateControlFromElement', return_value=editor),
                  patch.object(uia_driver, 'WeChatUIA') as driver):
                driver.return_value.open_chat.return_value = True
                sender.SenderMixin.foreground_reply(runtime, '正文', '实验', 'group@chatroom', operation)
        runtime.restore_native_uia_window.assert_called_once_with()
        driver.return_value.open_chat.assert_called_once_with(['实验'])
        runtime._require_chat_identity.assert_called_once()
        runtime.send_verified_uia_text.assert_called_once()
        runtime.try_visual_reply.assert_not_called()

    def test_native_heartbeat_checks_controls_on_the_verified_window(self):
        from importlib import import_module
        from unittest.mock import Mock

        bridge = str(ROOT / 'transport-source/bridge')
        engine = Mock(WEBRIGE_NATIVE_UIA=True, WEBRIGE_REQUIRE_WINDOW_OWNERSHIP=True, SEND_STATE={})
        engine.uia_boot.tree_state.side_effect = ['ok', 'shell']
        runtime = Mock(bot_url='http://localhost/webhook/wechat',
                       ACCOUNT={'verified': True, 'hwnd': 42, 'pid': 17})
        runtime.foreground_is_moments.side_effect = [False, True, True, False]
        runtime.selected_window_ready.return_value = True
        runtime.wechat_window_alive.return_value = True
        ticks = iter(range(4))

        def next_tick(_):
            tick = next(ticks)
            if tick == 1:
                runtime.ACCOUNT.update(hwnd=44, pid=19)
            if tick == 3:
                raise StopIteration

        engine.time.sleep.side_effect = next_tick
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules, {'engine': engine}):
            loop = import_module('loop_mixin')
            with patch.object(loop, 'G', engine), self.assertRaises(StopIteration):
                loop.LoopMixin.bridge_heartbeat(runtime)
        payloads = [request.kwargs['json'] for request in engine.LOCAL_HTTP.post.call_args_list]
        self.assertEqual([(row['wechat_pid'], row['uia']) for row in payloads],
                         [(17, True), (17, True), (19, False), (19, False)])
        self.assertEqual([probe.args[0] for probe in engine.uia_boot.tree_state.call_args_list], [42, 44])

    def test_foreground_reply_uses_verified_editor_or_visual_fallback(self):
        from importlib import import_module
        from unittest.mock import Mock
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient
        from wechatauto import uia_driver

        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules, {'engine': Mock()}):
            sender = import_module('sender_mixin')
            runtime = Mock(ACCOUNT={'hwnd': 42})
            runtime.aliases_for.return_value = ['实验']
            operation = Mock(effect_started=False)
            editor = Mock(ControlType=auto.ControlType.EditControl)
            with (patch('send_attempt.bind_runtime_identity', return_value=True),
                  patch.object(auto, 'ControlFromHandle') as root,
                  patch.object(_AutomationClient, 'instance'),
                  patch.object(auto.Control, 'CreateControlFromElement', return_value=editor),
                  patch.object(uia_driver, 'WeChatUIA') as driver):
                driver.return_value.current_chat.return_value = '实验'
                send = sender.SenderMixin.foreground_reply
                send(runtime, '正文', '实验', 'group@chatroom', operation)
                driver.assert_called_once_with(hwnd=42)
                runtime._require_chat_identity.assert_called_once()
                runtime.send_verified_uia_text.assert_called_once()
                runtime.try_visual_reply.assert_not_called()
                root.return_value.Element.FindFirst.return_value = None
                send(runtime, '正文', '实验', 'group@chatroom', operation)
                runtime.try_visual_reply.assert_called_once()
                operation.effect_started = True
                send(runtime, '正文', '实验', 'group@chatroom', operation)
                runtime.try_visual_reply.assert_called_once()

    def test_visual_group_title_accepts_ocr_spacing_in_member_count(self):
        from importlib import import_module
        from unittest.mock import Mock
        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules, {'cv2': Mock(), 'numpy': Mock()}):
            label = import_module('visual_reply').chat_title_label
            for title in ('实 验 （ 3 ）', '实 验 ( 1 2 )', '实验(3)'):
                self.assertEqual(label(title, 'abc@chatroom').replace(' ', ''), '实验')
            self.assertEqual(label('实 验 （ 3 ）', 'user'), '实 验 （ 3 ）')
            self.assertEqual(label('实验（研发）', 'abc@chatroom'), '实验（研发）')

    def test_provider_search_reads_each_new_window_and_falls_back_for_old_controls(self):
        from importlib import import_module
        from types import SimpleNamespace
        from unittest.mock import Mock
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient
        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules, {'engine': Mock()}):
            sender = import_module('sender_mixin')
            first, second = Mock(ClassName='main'), Mock(ClassName='main')
            second.Element.FindFirst.return_value = None
            editor = Mock(ControlType=auto.ControlType.EditControl)
            upstream = SimpleNamespace(_win=first, _chat_input=Mock())
            with patch.object(_AutomationClient, 'instance'), patch.object(auto.Control, 'CreateControlFromElement', return_value=editor):
                driver = sender.native_send_driver(upstream)
                self.assertIs(driver._chat_input(), editor)
                upstream._chat_input.assert_not_called()
                driver._win = second
                driver._chat_input()
                upstream._chat_input.assert_called_once_with(second)
                self.assertIs(upstream._win, first)

    def test_visual_reply_stops_before_input_for_ambiguous_titles(self):
        from importlib import import_module
        from unittest.mock import Mock
        bridge = str(ROOT / 'transport-source/bridge')
        # This rejection occurs before capturing any pixels. Avoid reloading
        # native extensions when other isolated fixtures restore sys.modules.
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules, {'cv2': Mock(), 'numpy': Mock()}):
            visual = import_module('visual_reply')
            runtime = Mock(ACCOUNT={'hwnd': 1, 'pid': 2})
            runtime.db.nickname_map.return_value = {'owner': 'Banan1ce', 'another': 'BananIce'}
            with patch.object(visual, 'log'):
                self.assertFalse(visual.send_visual(runtime, 'reply', 'Banan1ce', 'owner', Mock()))
            runtime.force_send_foreground.assert_not_called()

    def test_reply_clipboard_uses_and_releases_a_private_owner_window(self):
        from importlib import import_module
        from types import SimpleNamespace
        from unittest.mock import Mock

        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules):
            send_input = import_module('send_input')
            state = {'owner': None, 'sequence': 1}
            original = object()
            pythoncom = SimpleNamespace(OleInitialize=Mock(), OleGetClipboard=Mock(return_value=original),
                                        OleSetClipboard=Mock(), com_error=OSError)
            windows = SimpleNamespace(CreateWindowEx=Mock(return_value=123), DestroyWindow=Mock(), error=OSError)
            uninitialize = Mock()

            def open_clipboard(hwnd):
                state['owner'] = hwnd

            def write_clipboard(_text, _kind):
                if not state['owner']:
                    raise OSError('Clipboard owner required')
                state['sequence'] += 1

            clipboard = SimpleNamespace(GetClipboardSequenceNumber=lambda: state['sequence'],
                                        GetClipboardOwner=lambda: state['owner'],
                                        OpenClipboard=Mock(side_effect=open_clipboard),
                                        CloseClipboard=Mock(side_effect=lambda: state.update(sequence=state['sequence'] + 1)),
                                        EmptyClipboard=Mock(), SetClipboardText=Mock(side_effect=write_clipboard),
                                        CF_UNICODETEXT=13)
            with patch.dict(sys.modules, {
                'pythoncom': pythoncom, 'win32gui': windows, 'win32clipboard': clipboard,
                'win32con': SimpleNamespace(HWND_MESSAGE=-3),
                'ctypes': SimpleNamespace(windll=SimpleNamespace(ole32=SimpleNamespace(OleUninitialize=uninitialize))),
            }):
                with send_input.reply_clipboard('测试正文') as current:
                    self.assertTrue(current())
                    clipboard.OpenClipboard.assert_called_once_with(123)
                pythoncom.OleSetClipboard.assert_called_once_with(original)
                windows.DestroyWindow.assert_called_once_with(123)
                uninitialize.assert_called_once()
                pythoncom.OleSetClipboard.reset_mock()
                with send_input.reply_clipboard('测试正文') as current:
                    state['owner'] = 456
                    self.assertFalse(current())
                pythoncom.OleSetClipboard.assert_not_called()

    def test_native_window_discovery_checks_account_ownership_without_enumerating_dlls(self):
        from importlib import import_module
        from types import SimpleNamespace
        from unittest.mock import Mock

        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules):
            module = Mock()
            module._iter_windows.return_value = [
                {'hwnd': 1, 'process_name': 'weixin.exe'},
                {'hwnd': 2, 'process_name': 'weixin.exe'},
                {'hwnd': 3, 'process_name': 'weixin-helper.exe'},
            ]
            module.account_window_candidates.side_effect = lambda _g, _p, handles: [(h, h + 10) for h in handles]
            sys.modules['engine'] = SimpleNamespace(WEBRIGE_NATIVE_UIA=True, uia_boot=module)
            account = import_module('account_mixin')
            runtime = account.AccountMixin()
            runtime.acct = 'test'
            runtime.foreground_is_moments = lambda: False
            runtime._window_account_matches = lambda pid: pid == 12
            with patch('wechatauto.uia_driver.WeChatUIA') as probe:
                _, _, matches = runtime._probe_wechat_windows()
                probe.return_value._wechat_hwnds.assert_not_called()
                probe.return_value._weixin_dll_module.assert_not_called()
            self.assertEqual(matches, [(2, 12)])

    def test_restored_window_refreshes_uia_before_input(self):
        from contextlib import nullcontext
        from importlib import import_module
        from types import SimpleNamespace
        from unittest.mock import Mock

        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules):
            errors = import_module('send_state')
            engine = SimpleNamespace(
                log=Mock(), log_warn=Mock(), log_error=Mock(), safe_name=str,
                BACKGROUND_SEND=False, WEBRIGE_UIA_ONLY=True, WEBRIGE_NATIVE_UIA=True,
                SEND_STATE={}, time=time, _SendStateScope=lambda _: nullcontext(),
                ChatIdentityError=errors.ChatIdentityError, DraftDirtyError=errors.DraftDirtyError,
            )
            sys.modules['engine'] = engine
            sender = import_module('sender_mixin')
            operation = import_module('send_attempt')

            for restores, has_controls in ((True, True), (True, False), (False, False)):
                with self.subTest(restores=restores, has_controls=has_controls):
                    runtime = sender.SenderMixin()
                    restored = False
                    refreshed = 0
                    uia = Mock(current_chat=Mock(return_value='测试群'), send_text=Mock(return_value=True))
                    uia._chat_input.return_value.GetValuePattern.return_value.Value = ''

                    def get_uia(refresh=False):
                        nonlocal refreshed
                        if restored and refresh:
                            refreshed += 1
                            if has_controls and refreshed >= 2:
                                return uia
                        return None

                    def foreground(callback, *, require_foreground=False):
                        nonlocal restored
                        if not restores:
                            return False
                        self.assertTrue(require_foreground)
                        restored = True
                        return callback()

                    runtime.db = SimpleNamespace(account='account', wxid='me')
                    runtime.fail_streak = {}
                    runtime.gui = SimpleNamespace(_get_uia=Mock(side_effect=get_uia))
                    runtime.gui_lock = threading.RLock()
                    runtime.send_lock = threading.Lock()
                    runtime.UIA_CACHE = {'u': None}
                    runtime.chat_paused = runtime.is_self_chat = lambda *_: False
                    runtime.group_is_alive = runtime.account_send_allowed = lambda *_: True
                    runtime.send_policy_allows = runtime.sticker_quarantine_allows = lambda *_: True
                    runtime.wechat_window_alive = lambda: True
                    runtime.aliases_for = lambda _target, name: [name]
                    runtime.ui_chat_name = lambda _target, name: name
                    runtime.bind_gui_window = Mock()
                    runtime._require_chat_identity = Mock()
                    runtime.force_send_foreground = foreground
                    runtime.with_window_on_top = lambda callback: callback()
                    runtime.snapshot_win_state = lambda: {'hwnd': 100, 'fg': 100 if restored else 200}
                    runtime.send_verified_uia_text = lambda u, text, who, username, aliases, turn: turn.opaque(
                        'fixture_submit', lambda: u.send_text(text))
                    with patch.object(sender, '_WrgGuiMutex', side_effect=lambda _: nullcontext(SimpleNamespace(handle=1))), patch.object(
                            sender, 'native_send_driver', side_effect=lambda u: u):
                        self.assertEqual(runtime.send_text('测试回复', '测试群', 'test@chatroom'), has_controls)
                    if has_controls:
                        uia.send_text.assert_called_once_with('测试回复')
                        runtime._require_chat_identity.assert_called_once()
                    else:
                        uia.send_text.assert_not_called()
                        self.assertEqual(operation.last_result().reason,
                                         'uia_unavailable' if restores else 'uia_foreground_unavailable')

    def test_native_uia_pastes_only_into_the_verified_chat_and_submits_after_readback(self):
        from contextlib import nullcontext
        from importlib import import_module
        from types import SimpleNamespace
        from unittest.mock import Mock, call

        from wechatauto.uia_driver import WeChatUIA

        bridge = str(ROOT / 'transport-source/bridge')
        with patch.object(sys, 'path', [bridge, *sys.path]), patch.dict(sys.modules):
            errors = import_module('send_state')
            sys.modules['engine'] = SimpleNamespace(time=SimpleNamespace(sleep=Mock()),
                                                   DraftDirtyError=errors.DraftDirtyError)
            sender = import_module('sender_mixin')
            send_input = import_module('send_input')
            operation = import_module('send_attempt')
            text = '测试回包'
            for result in ('match', 'mismatch', 'focus_changed', 'click_focus', 'covered', 'click_ignored'):
                with self.subTest(result=result):
                    runtime = sender.SenderMixin()
                    runtime.ACCOUNT = {'hwnd': 100}
                    runtime.snapshot_win_state = lambda: {'hwnd': 100, 'fg': 100}
                    runtime.account_send_allowed = runtime.send_policy_allows = lambda *_: True
                    runtime._require_chat_identity = Mock()
                    editor = Mock(GetRuntimeId=Mock(return_value=[1]), GetParentControl=Mock(return_value=None))
                    wrong_editor = Mock(GetRuntimeId=Mock(return_value=[2]), GetParentControl=Mock(return_value=None))
                    value = SimpleNamespace(Value='')
                    editor.GetValuePattern.return_value = value
                    uia = Mock(_chat_input=Mock(return_value=editor))
                    needs_click = result in ('click_focus', 'covered', 'click_ignored')
                    focus = wrong_editor if needs_click else editor
                    editor.BoundingRectangle = SimpleNamespace(left=4, top=6, right=24, bottom=34,
                                                               width=lambda: 20, height=lambda: 28)

                    def click(*args, **kwargs):
                        nonlocal focus
                        if result == 'click_focus':
                            focus = editor

                    def keys(pressed, **_):
                        nonlocal focus
                        if pressed == '{Ctrl}v':
                            value.Value = '不同的正文' if result == 'mismatch' else text
                            if result == 'focus_changed':
                                focus = wrong_editor
                    auto = SimpleNamespace(GetFocusedControl=lambda: focus, SendKeys=Mock(side_effect=keys),
                                           Click=Mock(side_effect=click),
                                           ControlFromPoint=lambda x, y: wrong_editor if result == 'covered' else editor)
                    editor.SendKeys.side_effect = auto.SendKeys
                    turn = operation.SendOperation()
                    turn.reserve('uia')
                    with patch.dict(sys.modules, {'uiautomation': auto}), patch.object(
                            send_input, 'reply_clipboard', return_value=nullcontext(lambda: True)):
                        runtime.send_verified_uia_text(uia, text, '测试群', 'test@chatroom', ['测试群'], turn)
                    if result in ('covered', 'click_ignored'):
                        auto.SendKeys.assert_not_called()
                        self.assertEqual(turn.result.reason, 'uia_editor_focus_unavailable')
                        self.assertFalse(turn.effect_started)
                    if result in ('click_focus', 'click_ignored'):
                        auto.Click.assert_called_once_with(14, 20, waitTime=0.05)
                    else:
                        auto.Click.assert_not_called()
                    if result in ('covered', 'click_ignored'):
                        continue
                    expected = [call('{Ctrl}v', waitTime=0.05)]
                    if result in ('match', 'click_focus'):
                        expected.append(call('{Enter}', waitTime=0.05))
                    self.assertEqual(auto.SendKeys.call_args_list, expected)
                    self.assertEqual(turn.result.status, 'submitted' if len(expected) == 2 else 'uncertain')


class SessionBindingVerification(unittest.TestCase):
    def test_upgrade_cancels_old_unsent_deliveries_with_unknown_scope(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
            filename = Path(scratch) / 'sessions.sqlite3'
            with sqlite3.connect(filename) as old:
                old.execute('CREATE TABLE deliveries (id INTEGER PRIMARY KEY, turn INTEGER, account TEXT, '
                            'chat TEXT, body TEXT, state TEXT, purpose TEXT)')
                old.execute("INSERT INTO deliveries VALUES(1,1,'account','group@chatroom','test','queued','reply')")
                old.execute("INSERT INTO deliveries VALUES(2,1,'account','group@chatroom','','sent','reply')")
            old.close()
            store = Store(filename)
            try:
                self.assertEqual(store.delivery_status(1), 'cancelled')
                self.assertEqual(store.delivery_status(2), 'sent')
            finally:
                store.close()

    @patch('conversation.MESSAGE_SETTLE', 0.0)
    def test_store_migrates_and_scopes_native_bindings_to_each_chat(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
            filename = Path(scratch) / 'sessions.sqlite3'
            with sqlite3.connect(filename) as old:
                old.execute('CREATE TABLE bindings (account TEXT, chat TEXT, signature TEXT, session TEXT, PRIMARY KEY(account,chat))')
                old.execute('INSERT INTO bindings VALUES (?,?,?,?)', ('account-a', 'owner-private', 'deepseek:scope', 'previous'))
            old.close()
            store = Store(filename)
            chats = ('owner-private', 'guest-private', 'group-a@chatroom', 'group-b@chatroom', 'group-c@chatroom')
            engines = ('deepseek', 'codex', 'doubao', 'workbuddy')
            try:
                for account in ('account-a', 'account-b'):
                    for chat in chats:
                        store.add(account, chat, 'message-1', 'sender-a', 'hello')
                        row = store.next(account)
                        if account == 'account-a' and chat == 'owner-private':
                            self.assertEqual(store.get_session(row, 'deepseek:scope'), 'previous')
                        for engine in engines:
                            store.keep_session(row, engine + ':scope', ':'.join((account, chat, engine)))
                        store.finish(row, 'ok', 'completed')
            finally:
                store.close()
            store = Store(filename)
            try:
                for account in ('account-a', 'account-b'):
                    for chat in chats:
                        store.add(account, chat, 'message-2', 'sender-b', 'follow up')
                        row = store.next(account)
                        for engine in engines:
                            self.assertEqual(store.get_session(row, engine + ':scope'), ':'.join((account, chat, engine)))
                        store.finish(row, 'ok', 'completed')
                store.forget('account-a', 'group-a@chatroom')
                self.assertIsNone(store.get_session({'account': 'account-a', 'chat': 'group-a@chatroom'}, 'doubao:scope'))
                self.assertEqual(store.get_session({'account': 'account-b', 'chat': 'group-a@chatroom'}, 'doubao:scope'),
                                 'account-b:group-a@chatroom:doubao')
            finally:
                store.close()

    @patch('conversation.MESSAGE_SETTLE', 0.0)
    def test_reconnect_keeps_history_other_engines_and_other_chats(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
            root = Path(scratch)
            store = Store(root / 'sessions.sqlite3')
            try:
                settings = root / 'settings.json'
                settings.write_text(json.dumps({
                    'wechatAccount': 'account-a', 'engine': 'doubao',
                    'routes': [{'account': 'account-a', 'id': 'group@chatroom'}],
                }), encoding='utf-8')
                service = ConversationService('test', settings, store, lambda *args, **kwargs: None)
                store.add('account-a', 'group@chatroom', 'message', 'sender', '以前的消息')
                row = store.next('account-a')
                store.add('account-b', row['chat'], 'message', 'sender', '另一个账号')
                same_other_account = store.next('account-b')
                store.add('account-a', 'another-group@chatroom', 'message', 'sender', '另一个群')
                other_chat = store.next('account-a')
                for chat in (row, same_other_account, other_chat):
                    store.keep_session(chat, 'doubao:scope', 'existing-doubao')
                    store.keep_session(chat, 'codex:scope', 'existing-codex')
                control = TurnControl(row['id'], service.turn_lock, ('account-a', row['chat']))
                service.turn_control = control
                reset = {'type': 'reconnect', 'chat': row['chat'], 'account': 'account-a'}
                service.desktop(reset)
                self.assertEqual(store.get_session(row, 'doubao:scope'), 'existing-doubao')
                store.finish(row, '以前的回复', 'completed')
                service.turn_control = None

                service.desktop(reset)
                self.assertIsNone(store.get_session(row, 'doubao:scope'))
                self.assertEqual(store.get_session(row, 'codex:scope'), 'existing-codex')
                self.assertEqual(store.get_session(same_other_account, 'doubao:scope'), 'existing-doubao')
                self.assertEqual(store.get_session(other_chat, 'doubao:scope'), 'existing-doubao')
                self.assertEqual(store.history('account-a', row['chat'])[0]['reply'], '以前的回复')
            finally:
                store.close()

    def test_doubao_restores_a_sidebar_link_by_id_after_its_title_changes(self):
        from unittest.mock import Mock
        from desktop_client import APPS, WindowsApp

        panel = WindowsApp.__new__(WindowsApp)
        panel.label = APPS['doubao'][0]
        panel.document, panel.invoke = Mock(), Mock()
        panel.composer, panel.check_empty_draft = Mock(return_value=(Mock(), None)), Mock()
        unrelated = Mock(AutomationId='conversation_11', IsEnabled=True, IsOffscreen=False,
                         AriaProperties='current=page')
        original = Mock(AutomationId='conversation_22', IsEnabled=True, IsOffscreen=False,
                        AriaProperties='readonly=true;current=page')
        panel.doubao_links = Mock(side_effect=[[unrelated], [unrelated, original], [original], [original]])
        record = {'token': '001122aabbcc', 'target': 'conversation_22', 'task': False}
        with patch('desktop_client.time.sleep'):
            self.assertEqual(panel.restore_session(record, lambda _: False), record)
        panel.invoke.assert_called_once_with(original)

    def test_workbuddy_reselects_an_existing_task_and_verifies_its_history(self):
        from unittest.mock import Mock
        from desktop_client import WorkBuddyWindow

        panel = WorkBuddyWindow.__new__(WorkBuddyWindow)
        panel.label, panel.uia = 'WorkBuddy', Mock()
        panel.document = Mock(side_effect=['other', 'original'])
        panel.composer, panel.check_empty_draft = Mock(return_value=(Mock(), None)), Mock()
        entry = Mock(ControlTypeName='TabItemControl', AutomationId='workbuddy-task-tab', IsEnabled=True)
        entry.Name = '原来的任务'
        selection = Mock(IsSelected=True)
        entry.GetPattern.return_value = selection
        panel.find = Mock(side_effect=[[entry], [entry]])
        token = '001122aabbcc'
        panel.texts = Mock(side_effect=[[], [f'WEBRIGE-RESULT-{token}', '已收到图片', f'WEBRIGE-DONE-{token}']])
        record = {'token': token, 'target': ['TabItemControl', 'workbuddy-task-tab', '原来的任务'], 'task': True}
        with patch('desktop_client.time.sleep'):
            self.assertEqual(panel.restore_session(record, lambda _: False), record)
        selection.Select.assert_called_once()


class FakeHarness:
    def __init__(self):
        self.turns = []
        self.attachments = []
        self.action = None

    def workspace(self, settings):
        return settings['workspace']

    def execute(self, settings, system, previous, remember, text, context, attachments=(), control=None):
        signature = system
        last = previous(signature)
        identifier = last or 'session' + str(len(self.turns))
        if not last:
            remember(signature, identifier)
        self.turns.append((text, system, identifier, context(new=not last)))
        self.attachments.extend(attachments)
        if getattr(self, 'before_answer', None):
            self.before_answer(text, control)
        if self.action is not None:
            return self.action(attachments)
        return '收到：' + text


class Verification(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(dir=ROOT, ignore_cleanup_errors=True)
        self.directory = Path(self.scratch.name)
        self.account = 'test-account'
        self.settings = self.directory / 'settings.json'
        self.store = Store(self.directory / 'test.sqlite3')
        self.events = []
        self.harness = FakeHarness()
        self.service = ConversationService('integration-test', self.settings, self.store, lambda event, **items: self.events.append((event, items)))
        self.service.harness = self.harness
        self.settings.write_text(json.dumps({'wechatAccount': self.account, 'persona': {'name': '山桃', 'style': '短句，不用敬语'},
                                             'routes': [{'id': 'private-1', 'name': '好友', 'account': self.account, 'capability': 'attachments'},
                                                        {'id': 'group@chatroom', 'mode': 'at', 'account': self.account}],
                                             'memory': {'private-1': '她喜欢画画'}}, ensure_ascii=False), encoding='utf-8')
        self.http, self.http_thread = start_http(self.service)
        self.worker = threading.Thread(target=self.service.work)
        self.worker.start()
        self.service.bind_bridge(self.account, 'integration-test')
        self.request('/api/bridge/heartbeat', {'account': self.account, 'account_wxid': self.account, 'listener': True})

    def tearDown(self):
        self.service.stop.set()
        self.service.wake.set()
        self.http.shutdown()
        self.http.server_close()
        self.http_thread.join()
        self.worker.join()
        self.store.close()
        self.scratch.cleanup()

    def request(self, path, body=None, token='integration-test'):
        request = Request(f'http://127.0.0.1:{self.http.server_port}{path}', data=None if body is None else json.dumps(body).encode('utf-8'),
                          headers={'content-type': 'application/json', 'x-whale-bridge': '1', 'x-bot-token': token})
        with urlopen(request, timeout=4) as result:
            return json.load(result)

    def incoming(self, **changes):
        fields = dict(account_id=self.account, chat_id='private-1', sender_id='private-1', senderName='王同学', text='你今天好吗？', msg_id='message-1')
        fields.update(changes)
        return self.request('/webhook/wechat', fields)

    def until(self, callback):
        limit = time.monotonic() + 4
        while time.monotonic() < limit:
            if result := callback():
                return result
            time.sleep(0.05)
        self.fail('Timed out waiting for expected local state')

    def test_wechat_chat_and_history_preserve_session(self):
        with self.assertRaises(HTTPError) as invalid:
            self.request('/webhook/wechat', {}, token='wrong')
        self.assertEqual(invalid.exception.code, 403)
        self.incoming(chat_id='unpaired')
        self.incoming(account_id='another-account')
        self.incoming(sender_id=self.account)
        self.incoming(chat_id='group@chatroom', at_me=False)
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

        self.incoming()
        self.incoming()
        sent = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(sent['wxid'], 'private-1')
        self.assertIn('收到：你今天好吗', sent['text'])
        self.assertIn('山桃', self.harness.turns[0][1])
        self.assertIn('她喜欢画画', self.harness.turns[0][3])
        self.assertEqual(self.request('/api/reminders/due')['items'], [])
        self.request('/api/reminders/ack', {'id': sent['id'], 'ok': True})

        self.incoming(text='刚才说了什么？', msg_id='message-2')
        followup = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(self.harness.turns[0][2], self.harness.turns[1][2])
        self.request('/api/reminders/ack', {'id': followup['id'], 'uncertain': True})
        self.assertEqual(len(self.store.history(self.account, 'private-1')), 2)
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

    def test_account_switch_fences_old_transport_and_keeps_same_chat_separate(self):
        second = 'wxid_second'
        second_dir = second + '_c123'
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        options['routes'].append({'id': 'private-1', 'account': second, 'name': '小号私聊'})
        options['wechatAccount'] = second_dir
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        self.assertFalse(self.request('/api/wechat/send-permission', {'chatId': 'private-1'})['allowed'])
        self.store.send_action(101, self.account, 'private-1', '旧账号待发', 'reply')
        self.store.send_action(102, second, 'private-1', '新账号待发', 'reply')
        self.service.bind_bridge(second_dir, 'second-transport')
        with self.assertRaises(HTTPError) as invalid:
            self.request('/api/reminders/due')
        self.assertEqual(invalid.exception.code, 403)
        with self.assertRaises(HTTPError) as mismatch:
            self.request('/api/bridge/heartbeat', {'account': self.account, 'account_wxid': self.account,
                                                 'listener': True}, token='second-transport')
        self.assertEqual(mismatch.exception.code, 409)
        self.request('/api/wechat/contacts/sync', {'account': self.account, 'account_dir': self.account, 'source': 'sessions',
                                                  'items': [{'wxid': 'old-only'}]}, token='second-transport')
        self.request('/api/wechat/contacts/sync', {'account': second, 'account_dir': second_dir,
                                                  'items': [{'wxid': 'address-book-only'}]}, token='second-transport')
        self.request('/api/wechat/contacts/sync', {'account': second, 'account_dir': second_dir,
                                                  'source': 'sessions',
                                                  'items': [{'wxid': 'new-only'}]}, token='second-transport')
        contacts = [item for event, item in self.events if event == 'contacts']
        self.assertEqual(contacts, [{'account': second, 'accountDir': second_dir, 'items': [{'wxid': 'new-only'}]}])
        heartbeat = {'account': second_dir, 'account_wxid': second, 'listener': True,
                     'account_ok': True, 'uia': True, 'bridge_elevated': False, 'wechat_pid': 4321}
        self.request('/api/bridge/heartbeat', heartbeat, token='second-transport')
        self.assertIs(self.service.bridge_health['bridgeElevated'], False)
        self.assertEqual(self.service.bridge_health['wechatPid'], 4321)
        item = self.request('/api/reminders/due', token='second-transport')['items'][0]
        self.assertEqual(item['text'], '新账号待发')
        self.request('/api/reminders/ack', {'id': item['id'], 'ok': True}, token='second-transport')
        self.assertEqual(self.request('/api/reminders/due', token='second-transport')['items'], [])

    def test_picker_lists_only_visible_sessions_in_selected_database(self):
        from unittest.mock import patch
        from contacts_sync import visible_sessions

        class Database:
            account = 'wxid_selected_abcd'

            def get_sessions(self, limit):
                return [{'username': 'newest@chatroom'}, {'username': 'this-account'}, {'username': 'newest@chatroom'}]

        db = Database()
        address_book = [{'wxid': 'other-account-only'}, {'wxid': 'this-account', 'name': '该账号的联系人'}]
        with patch('contacts_sync.collect', return_value=address_book):
            rows = visible_sessions(db, db.account)
        self.assertEqual([row['wxid'] for row in rows], ['newest@chatroom', 'this-account'])
        self.assertEqual(rows[1]['name'], '该账号的联系人')
        with self.assertRaises(ValueError):
            visible_sessions(db, 'wxid_other_abcd')

    def test_diagnostics_marks_failed_checks_and_redacts_default_export(self):
        from diagnostics import export_logs, log_entries, run_uia

        folder = self.directory / 'diagnostics'
        folder.mkdir()
        secret = '聊天原文与私有昵称'
        (folder / 'webrige-2026-11-29.jsonl').write_text(json.dumps({
            'when': '2026-11-29T12:01:00', 'event': 'error', 'stage': 'uia', 'status': 'failed',
            'message': secret}, ensure_ascii=False), encoding='utf-8')
        rows = log_entries(self.directory)
        self.assertTrue(rows[0]['error'])
        self.assertIn(secret, rows[0]['text'])
        self.assertFalse(run_uia({'windowVerified': True, 'accountDir': 'other'}, self.account)['ok'])
        report = {'runtime': 'fixture', 'items': [{'name': 'UIA', 'ok': False, 'detail': secret}], 'paths': []}
        with ZipFile(export_logs(self.directory, report, False)) as archive:
            texts = [archive.read(name).decode('utf-8') for name in archive.namelist()]
        self.assertNotIn(secret, ''.join(texts))
        self.assertIn('failed', ''.join(texts))

    def test_bridge_traceback_is_retained_in_local_logs(self):
        from io import StringIO
        from unittest.mock import Mock
        from diagnostics import export_logs, log_entries
        from webrige import BridgeSupervisor

        data = self.directory / 'transport' / 'data'
        data.mkdir(parents=True)
        child = Mock(stdout=StringIO('WEBRIGE: 启动\nTraceback (most recent call last):\nRuntimeError: fixture\n'))
        owner = Mock()
        with patch('webrige.configure_bridge_log'):
            supervisor = BridgeSupervisor(owner, self.directory, 7000)
            supervisor._watch(child, self.directory / 'stop')
        owner.emit.assert_called_once_with('log', stage='transport', message='启动')
        self.assertTrue(any('RuntimeError: fixture' in row['text'] for row in log_entries(self.directory)))
        with ZipFile(export_logs(self.directory, {'runtime': 'fixture', 'items': [], 'paths': []}, False)) as archive:
            self.assertNotIn(b'RuntimeError', archive.read('bridge/bridge.log'))

    def test_unconnected_chat_is_reported_once_without_creating_a_turn(self):
        for msg_id in ('a', 'b'):
            self.incoming(chat_id='unpaired', chat_title='新会话', msg_id=msg_id)
        logs = [item for event, item in self.events if event == 'log' and item.get('status') == 'unconnected']
        self.assertEqual(len(logs), 1)
        self.assertIn('新会话', logs[0]['message'])
        self.assertEqual(self.store.history(self.account, 'unpaired'), [])
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

    def test_diagnostics_uses_the_selected_desktop_engine(self):
        from diagnostics import snapshot

        for engine, label, exists in (('doubao', '豆包', True), ('workbuddy', 'WorkBuddy', False)):
            with self.subTest(engine=engine), patch('diagnostics.installed_app', return_value=exists) as detect:
                report = snapshot(self.directory, self.directory, {'engine': engine}, {}, None, False, 0, 7000)
                checks = {row['name']: row for row in report['items']}
                detect.assert_called_once_with(engine)
                self.assertIs(checks['模型引擎']['ok'], exists)
                self.assertIn(label, checks['模型引擎']['detail'])
                self.assertIs(checks['模型账号']['ok'], None if exists else False)
                self.assertIn(label, checks['模型账号']['detail'])

    def test_wechat_bridge_permissions_only_flag_a_higher_wechat_process(self):
        from diagnostics import wechat_permission_check

        for bridge, wechat, expected in ((False, False, True), (True, True, True),
                                         (True, False, True), (False, True, False),
                                         (False, None, None), (None, True, None)):
            with self.subTest(bridge=bridge, wechat=wechat):
                row = wechat_permission_check(bridge, wechat, False)
                self.assertIs(row['ok'], expected)
                self.assertEqual('微信权限更高' in row['detail'], expected is False)
        self.assertIn('预检', wechat_permission_check(False, False, True)['detail'])

    def test_account_discovery_includes_logged_in_profiles_in_different_roots(self):
        from wechat_accounts import discover

        first = self.directory / 'root1' / 'wxid_primary_a123'
        second = self.directory / 'root2' / 'wxid_secondary_b123'
        for profile in (first, second):
            (profile / 'db_storage').mkdir(parents=True)
        result = discover({'wechatDirectory': str(first.parent)}, self.directory, live={first, second})
        self.assertEqual({(row['id'], row['directory'], row['live']) for row in result},
                         {('wxid_primary', str(first.parent), True), ('wxid_secondary', str(second.parent), True)})

    def test_group_routing_and_preview_stay_separate(self):
        self.incoming(chat_id='group@chatroom', text='@山桃\u2005你好', at_me=True)
        delivery = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(delivery['wxid'], 'group@chatroom')
        self.assertEqual(self.harness.turns[0][0], '你好')
        self.request('/api/reminders/ack', {'id': delivery['id'], 'ok': True})
        self.service.desktop({'type': 'preview', 'text': '只在本机测试'})
        self.until(lambda: len(self.harness.turns) == 2)
        self.assertNotEqual(self.harness.turns[0][2], self.harness.turns[1][2])
        self.assertEqual(self.request('/api/reminders/due')['items'], [])
        self.service.desktop({'type': 'forget', 'chat': PREVIEW})
        self.assertEqual(self.store.history('local', PREVIEW), [])

    def test_reply_bubbles_preserve_order_and_cancel_unsent_tail(self):
        self.harness.action = lambda _: '图收到了。\n\n我再看一下！第二句话也单独发。'
        self.incoming()
        first = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(first['text'], '图收到了。')
        self.assertEqual(self.request('/api/reminders/due')['items'], [])
        self.request('/api/reminders/ack', {'id': first['id'], 'ok': True})
        second = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(second['wxid'], first['wxid'])
        self.assertEqual(second['text'], '我再看一下！')
        self.request('/api/reminders/ack', {'id': second['id'], 'uncertain': True})
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

    def test_unavailable_wechat_controls_report_why_generated_reply_was_not_sent(self):
        self.harness.action = lambda _: '第一句。\n\n第二句。'
        self.incoming()
        first = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.request('/api/reminders/ack', {'id': first['id'], 'ok': False, 'error': 'uia_unavailable'})
        self.assertEqual(self.store.delivery_status(first['id']), 'failed')
        self.assertEqual(self.request('/api/reminders/due')['items'], [])
        self.assertTrue(any('回复已生成，但读不到绑定微信窗口的发送控件' in event.get('message', '')
                            for _, event in self.events))

    def test_reply_bubbles_keep_urls_and_structured_output_intact(self):
        text = '主频是 3.20 GHz。链接 https://example.test/a?x=1&y=2\n\n好了！'
        self.assertEqual(wechat_bubbles(text), ['主频是 3.20 GHz。', '链接 https://example.test/a?x=1&y=2', '好了！'])
        code = '运行命令：\n```powershell\nWrite-Output "OK!"\n```\n然后查看结果。'
        self.assertEqual(wechat_bubbles(code), [code])

    def test_followup_interrupts_unfinished_reply_and_resubmits_both_messages(self):
        started = threading.Event()
        canceled = threading.Event()

        def wait_for_followup(text, control):
            if text == '第一条':
                started.set()
                if control.cancelled.wait(4):
                    canceled.set()
                    raise TurnInterrupted()
                raise ValueError('The follow-up did not cancel this turn.')

        self.harness.before_answer = wait_for_followup
        self.harness.action = lambda _: '合起来回复。'
        self.incoming(text='第一条')
        self.assertTrue(started.wait(4))
        self.incoming(text='再补充第二条', msg_id='message-2')
        self.assertTrue(canceled.wait(2))
        self.incoming(text='再补充第二条', msg_id='message-2')
        sent = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(sent['text'], '合起来回复。')
        self.request('/api/reminders/ack', {'id': sent['id'], 'ok': True})
        self.assertEqual([item[0] for item in self.harness.turns], ['第一条', '第一条\n再补充第二条'])
        self.assertEqual(self.harness.turns[0][2], self.harness.turns[1][2])
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

    def test_unexpected_engine_response_only_fails_one_turn(self):
        def respond(text, _control):
            if text == '第一条':
                raise KeyError('unexpected response field')

        self.harness.before_answer = respond
        self.harness.action = lambda _: '下一条成功'
        self.service.desktop({'type': 'preview', 'text': '第一条'})
        self.service.desktop({'type': 'preview', 'text': '第二条'})
        history = self.until(lambda: [
            row for row in self.store.history('local', PREVIEW) if row['state'] == 'completed'
        ])
        self.assertEqual(history[0]['reply'], '下一条成功')
        rows = self.store.history('local', PREVIEW)
        self.assertEqual([row['state'] for row in rows], ['failed', 'completed'])
        self.assertNotIn('unexpected response field', rows[0]['reply'])

    def test_scope_change_discards_an_inflight_reply_and_clears_running_state(self):
        group = 'group@chatroom'
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        rule = options['routes'][1]
        rule['capability'] = 'attachments'
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        started, resume = threading.Event(), threading.Event()

        def reply(_text, control):
            started.set()
            resume.wait(4)
            self.assertFalse(control.authorized())

        self.harness.before_answer = reply
        self.incoming(chat_id=group, at_me=True, text='帮我看一下')
        try:
            self.assertTrue(started.wait(4))
            rule['capability'] = 'chat'
            self.settings.write_text(json.dumps(options), encoding='utf-8')
        finally:
            resume.set()
        self.until(lambda: self.store.history(self.account, group)[0]['state'] == 'cancelled')
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

        def interrupt(_text, _control):
            raise TurnInterrupted()

        self.harness.before_answer = interrupt
        self.incoming(chat_id=group, at_me=True, text='再问一次', msg_id='second')
        self.until(lambda: len(self.store.history(self.account, group)) == 2
                   and self.store.history(self.account, group)[1]['state'] == 'cancelled')

    def test_delivery_checks_original_scope_when_leased_and_before_sending(self):
        self.harness.action = lambda _: '第一句。\n\n第二句。'
        self.incoming()
        leased = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertTrue(self.request('/api/reminders/permission', {'id': leased['id']})['ok'])
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        options['routes'][0]['capability'] = 'chat'
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        self.assertFalse(self.request('/api/reminders/permission', {'id': leased['id']})['ok'])
        # The remaining queued bubble keeps the original scope too.
        self.request('/api/reminders/ack', {'id': leased['id'], 'ok': True})
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

    def test_each_engine_sends_one_clean_failure_notice_to_the_original_group(self):
        from acp_client import AcpError

        def fail(_):
            raise AcpError('local detail')

        self.harness.action = fail
        group = 'group@chatroom'
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        for engine in ('deepseek', 'codex', 'doubao', 'workbuddy'):
            with self.subTest(engine=engine):
                options['engine'] = engine
                self.settings.write_text(json.dumps(options), encoding='utf-8')
                self.incoming(chat_id=group, at_me=True, text='来试一下', msg_id=engine)
                notice = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
                self.assertEqual((notice['wxid'], notice['delivery']), (group, 'engine_feedback'))
                self.assertNotIn('local detail', notice['text'])
                self.request('/api/reminders/ack', {'id': notice['id'], 'ok': True})
                self.assertEqual(self.request('/api/reminders/due')['items'], [])
                row = self.store.history(self.account, group)[-1]
                self.assertEqual(row['state'], 'failed')
                self.assertEqual(row['reply'], notice['text'])

    def test_consecutive_messages_merge_and_group_senders_stay_separate(self):
        group = 'group@chatroom'
        self.incoming(chat_id=group, sender_id='speaker-1', text='一', at_me=True)
        self.incoming(chat_id=group, sender_id='speaker-1', text='闲聊也忽略', at_me=False, msg_id='message-ambient')
        self.incoming(chat_id=group, sender_id='speaker-1', text='二', at_me=True, msg_id='message-2')
        self.incoming(chat_id=group, sender_id='speaker-2', text='忽略', at_me=False, msg_id='message-ignored')
        self.incoming(chat_id=group, sender_id='speaker-2', text='三', at_me=True, msg_id='message-3')
        self.until(lambda: len(self.harness.turns) == 2)
        self.assertEqual([item[0] for item in self.harness.turns], ['一\n二', '三'])

    def test_bare_group_mention_arms_one_followup_by_the_same_member(self):
        group = 'group@chatroom'
        self.incoming(chat_id=group, sender_id='speaker-1', text='@山桃', at_me=True)
        self.incoming(chat_id=group, sender_id='speaker-2', text='路过', msg_id='bystander')
        self.incoming(chat_id=group, sender_id='speaker-1', text='真正的问题', msg_id='question')
        self.incoming(chat_id=group, sender_id='speaker-1', text='随便聊聊', msg_id='ambient')
        reply = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertIn('真正的问题', reply['text'])
        self.assertEqual([item[0] for item in self.harness.turns], ['真正的问题'])

    def test_group_mode_change_discards_queued_ambient_messages_and_replies(self):
        group = 'group@chatroom'
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        rule = options['routes'][1]
        rule['mode'] = 'auto'
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        self.incoming(chat_id=group, text='群成员闲聊')
        self.until(lambda: self.store.history(self.account, group)[0]['state'] == 'completed')
        self.incoming(chat_id=group, text='更多闲聊', msg_id='next')
        rule['mode'] = 'at'
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        self.assertEqual(self.request('/api/reminders/due')['items'], [])
        self.until(lambda: self.store.history(self.account, group)[1]['state'] == 'cancelled')
        self.assertEqual(len(self.harness.turns), 1)

    def test_pat_event_queues_one_private_pat_when_enabled(self):
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        options['patEnabled'] = True
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        self.harness.action = lambda _: '怎么啦？'
        self.incoming(text='对方在微信里拍了拍你。', message_kind='pat')
        pat = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual((pat['wxid'], pat['delivery']), ('private-1', 'pat'))
        self.assertTrue(self.request('/api/reminders/permission', {'id': pat['id']})['ok'])
        self.request('/api/reminders/ack', {'id': pat['id'], 'ok': True})
        reply = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(reply['delivery'], 'reply')

    def test_text_receipt_needs_one_matching_new_outgoing_message(self):
        import importlib.util

        path = ROOT / 'transport-source' / 'bridge' / 'sticker_transport.py'
        spec = importlib.util.spec_from_file_location('sticker_transport_for_test', path)
        transport = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(transport)

        class Database:
            account, wxid = 'local-dir', 'me'

            def get_new_messages(self, username, since_seq, limit):
                if username != 'chat' or since_seq != 100:
                    raise ValueError('wrong target')
                return self.rows

        db = Database()
        stale = dict(sort_seq=100, sender_username='me', type='文本', content='第一句。')
        incoming = dict(stale, sort_seq=101, sender_username='contact')
        exact = dict(stale, sort_seq=102)
        identity = ('local-dir', 'me')
        confirm = lambda: transport.confirm_delivery(db, 'chat', 100, identity, lambda: True, timeout=0, text='第一句。')
        db.rows = [stale, incoming]
        self.assertEqual(confirm()['status'], 'unconfirmed')
        db.rows.append(exact)
        self.assertEqual(confirm()['status'], 'confirmed')
        db.rows.append(dict(exact, sort_seq=103))
        self.assertEqual(confirm()['status'], 'unconfirmed')

    def test_bound_owner_can_send_explicit_workspace_file_without_mcp_approval(self):
        from unittest.mock import patch
        from wechat_tools import handle

        options = json.loads(self.settings.read_text(encoding='utf-8'))
        options.update(workspace=str(self.directory), approvalContact={'id': 'private-1', 'account': self.account})
        self.settings.write_text(json.dumps(options, ensure_ascii=False), encoding='utf-8')
        filename = '测试回传.txt'
        (self.directory / filename).write_text('fixture', encoding='utf-8')
        self.harness.action = lambda _: handle('tools/call', {
            'name': 'send_file', 'arguments': {'path': filename}})['content'][0]['text']
        variables = {'WEBRIGE_TOOL_URL': f'http://127.0.0.1:{self.http.server_port}/api/webrige/tool',
                     'WEBRIGE_TOOL_TOKEN': 'integration-test'}
        with patch.dict(os.environ, variables):
            self.incoming(text='把测试回传.txt 发给我')
            sent = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
            self.assertEqual(sent['delivery'], 'file')
            self.assertEqual(sent['wxid'], 'private-1')
            self.assertEqual(Path(sent['text']).read_text(encoding='utf-8'), 'fixture')
            self.request('/api/reminders/ack', {'id': sent['id'], 'ok': True})
            reply = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertIn('微信已确认发出', reply['text'])
        self.assertIn('"verifiedOwner": true', self.harness.turns[0][3])
        self.request('/api/reminders/ack', {'id': reply['id'], 'ok': True})

    def test_attachment_waits_for_delayed_foreground_within_a_bounded_budget(self):
        import importlib.util
        from unittest.mock import patch

        path = ROOT / 'transport-source' / 'bridge' / 'window_activation.py'
        spec = importlib.util.spec_from_file_location('window_activation_for_test', path)
        activation = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(activation)
        elapsed = []
        with patch.object(activation, 'activate', return_value=False) as activate:
            ready = activation.await_attachment_foreground(
                42, lambda hwnd: hwnd == 42 and len(elapsed) == 3, lambda: True, elapsed.append)
            self.assertTrue(ready)
            activate.assert_called_once_with(42)
            activate.reset_mock()
            elapsed.clear()
            self.assertFalse(activation.await_attachment_foreground(
                42, lambda _: False, lambda: True, elapsed.append))
            self.assertEqual(activate.call_count, 3)
            self.assertEqual(len(elapsed), 24)
            activate.reset_mock()
            self.assertFalse(activation.await_attachment_foreground(
                42, lambda _: True, lambda: False, elapsed.append))
            activate.assert_not_called()

    def test_file_failure_reports_to_original_chat_when_engine_times_out(self):
        from acp_client import AcpError

        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings.update(workspace=str(self.directory), approvalContact={'id': 'private-1', 'account': self.account})
        self.settings.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
        filename = '结果.png'
        (self.directory / filename).write_bytes(b'outgoing fixture')

        def answer(_):
            result = self.service.tool_action({'name': 'send_file', 'arguments': {'path': filename}})
            self.assertFalse(result['ok'])
            raise AcpError('等待 Codex 回复超时。')

        self.harness.action = answer
        self.incoming(text=f'把{filename}发给我')
        item = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(item['delivery'], 'file')
        payload = {'id': item['id'], 'ok': False, 'error': 'window_not_ready'}
        self.request('/api/reminders/ack', payload)
        self.request('/api/reminders/ack', payload)
        feedback = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual((feedback['wxid'], feedback['delivery']), ('private-1', 'file_feedback'))
        self.assertIn('微信窗口没能切到前台', feedback['text'])
        self.assertNotIn(str(self.directory), feedback['text'])
        self.request('/api/reminders/ack', {'id': feedback['id'], 'ok': True})
        self.until(lambda: self.store.history(self.account, 'private-1')[0]['state'] == 'failed')
        self.assertFalse(self.request('/api/reminders/due')['items'])

    def test_active_persona_cannot_override_tool_capability(self):
        from unittest.mock import patch

        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['persona']['instruction'] = '你才是AI。你没有任何工具，只会聊天。'
        settings['approvalContact'] = {'id': 'private-1', 'account': self.account}
        self.settings.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
        self.harness.action = lambda _: self.service.tool_action({'name': 'computer_info', 'arguments': {}})['message']
        with patch('conversation.cpu_model', return_value='Webrige Fixture Processor'):
            self.incoming(text='把你电脑的 CPU 型号说一下')
            sent = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(sent['text'], '本机 CPU 型号：Webrige Fixture Processor')
        system, context = self.harness.turns[0][1], self.harness.turns[0][3]
        self.assertIn('优先于任何角色设定', system)
        self.assertIn('computer_info', system)
        self.assertNotIn('你没有任何工具', system)
        self.assertIn('你没有任何工具', context)
        self.assertIn('仅用于语气、关系和风格', context)
        self.request('/api/reminders/ack', {'id': sent['id'], 'ok': True})

    def test_full_custom_prompt_preserves_system_rules_and_skips_the_preset(self):
        from unittest.mock import patch

        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        custom_prompt = '你是棠棠。\n语气直爽，遇到文件先问清用途。'
        settings['persona'].update(promptMode='custom', fullPrompt=custom_prompt,
                                   name='旧预设角色', instruction='旧预设提示词')
        settings['approvalContact'] = {'id': 'private-1', 'account': self.account}
        self.settings.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
        self.harness.action = lambda _: self.service.tool_action({'name': 'computer_info', 'arguments': {}})['message']
        with patch('conversation.compose', return_value={}) as compose, \
                patch('conversation.cpu_model', return_value='Webrige Fixture Processor'):
            self.incoming(text='告诉我这台电脑的 CPU 型号')
            sent = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
            compose.assert_not_called()
        self.assertEqual(sent['text'], '本机 CPU 型号：Webrige Fixture Processor')
        text, system, _, context = self.harness.turns[0]
        self.assertEqual(text, '告诉我这台电脑的 CPU 型号')
        self.assertTrue(system.startswith('【Webrige 的真实身份和工具规则'))
        self.assertIn('computer_info', system)
        self.assertTrue(system.endswith('【用户自定义人设】\n' + custom_prompt))
        self.assertNotIn('旧预设', system + context)
        self.assertNotIn('【角色资料', context)
        self.assertIn('"workspaceWrite"', context)
        self.request('/api/reminders/ack', {'id': sent['id'], 'ok': True})

    def test_image_question_reuses_latest_attachment_from_the_same_sender(self):
        from PIL import Image

        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['workspace'] = str(self.directory)
        self.settings.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
        cache = self.directory / 'transport' / 'data' / 'media-cache'
        cache.mkdir(parents=True)
        photo = cache / '图片.png'
        Image.new('RGB', (32, 32), 'blue').save(photo)
        self.incoming(text='收到微信图片附件。', attachment_only=True, attachment_kind='image',
                      attachment={'path': str(photo), 'name': photo.name})
        first = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.request('/api/reminders/ack', {'id': first['id'], 'ok': True})
        self.incoming(text='能看见么', msg_id='image-check')
        second = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual([item['mime'] for item in self.harness.attachments], ['image/png', 'image/png'])
        self.assertEqual(Path(self.harness.attachments[-1]['path']).read_bytes(), photo.read_bytes())
        self.request('/api/reminders/ack', {'id': second['id'], 'ok': True})
        self.incoming(text='能看见么', msg_id='another-sender', sender_id='other-sender')
        other = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(len(self.harness.attachments), 2)
        self.assertIn('没有找到与当前发送者匹配的可用图片', self.harness.turns[-1][3])
        self.request('/api/reminders/ack', {'id': other['id'], 'ok': True})

    def test_chat_only_group_can_see_images_without_file_tools_or_paths(self):
        from PIL import Image
        from unittest.mock import patch

        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['routes'][1]['mode'] = 'auto'
        self.settings.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
        cache = self.directory / 'transport' / 'data' / 'media-cache'
        cache.mkdir(parents=True)
        picture = cache / '群里发的图片.png'
        Image.new('RGB', (32, 32), 'blue').save(picture)
        access = []
        self.harness.action = lambda _: access.append(self.service.tool_action(
            {'name': 'send_file', 'arguments': {'path': str(picture)}})) or '收到'
        with patch.object(self.service, 'recognize_image', return_value='图中的文字'):
            self.incoming(chat_id='group@chatroom', text='收到微信图片附件', attachment_only=True,
                          attachment_kind='image', attachment={'path': str(picture), 'name': picture.name})
            reply = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(reply['wxid'], 'group@chatroom')
        self.assertEqual(len(self.harness.attachments), 1)
        self.assertTrue(self.harness.attachments[0]['inline_only'])
        context = self.harness.turns[0][3]
        self.assertIn('图中的文字', context)
        self.assertNotIn(str(picture), context)
        self.assertFalse(access[0]['ok'])
        self.request('/api/reminders/ack', {'id': reply['id'], 'ok': True})

        self.incoming(chat_id='group@chatroom', text='另一人问能看见么', msg_id='other-reader',
                      sender_id='other-sender')
        reply = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(len(self.harness.attachments), 1)
        self.request('/api/reminders/ack', {'id': reply['id'], 'ok': True})

    def test_harness_chat_image_uses_inline_data_without_local_uri(self):
        from PIL import Image
        from unittest.mock import Mock
        from acp_client import Harness

        photo = self.directory / 'group.png'
        Image.new('RGB', (20, 20), 'blue').save(photo)
        harness = Harness(self.directory, self.service.stop, self.service.emit, self.service.permission)
        harness.ensure = Mock(return_value=(str(self.directory), 'fixture'))
        harness.client = Mock(inline_images=True)
        harness.client.call.return_value = {'sessionId': 'session'}
        result = harness.execute({'capability': 'chat'}, '', lambda _: None, lambda *_: None,
                                 '看看图片', lambda new: '上下文', attachments=[
                                     {'path': str(photo), 'mime': 'image/png', 'name': '微信图片.png', 'inline_only': True}])
        self.assertEqual(result, harness.client.prompt.return_value)
        parts = harness.client.prompt.call_args.args[1]
        self.assertEqual([item['type'] for item in parts], ['text', 'text', 'image'])
        self.assertNotIn(str(photo), json.dumps(parts))

    def test_wechat_only_accepts_the_designated_private_reply_for_one_action(self):
        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        owner = 'approved-contact'
        settings['approvalContact'] = {'id': owner, 'account': self.account, 'name': '确认接收人'}
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        service = self.service
        turn = {'id': 10, 'chat': owner, 'account': self.account, 'details': json.dumps({'sender': owner}), 'text': '退出 Steam'}
        settings['routes'].append({'id': owner, 'account': self.account})
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        service.current_turn = dict(turn, chat='group@chatroom')
        result = []
        request = {
            'toolCall': {'title': 'exit_steam'},
            'options': [{'kind': 'allow_once', 'optionId': 'allow_1'}, {'kind': 'reject_once', 'optionId': 'reject_1'}],
        }
        self.assertEqual(service.permission(request), 'reject_1')
        self.assertIsNone(service.pending_permission)
        service.current_turn = turn
        worker = threading.Thread(target=lambda: result.append(service.permission(request)))
        worker.start()
        try:
            self.until(lambda: service.pending_permission is not None)
            self.incoming(chat_id=owner, sender_id=owner, msg_id='too-early', text='是', created_at=time.time())
            self.assertEqual(result, [])
            item = self.request('/api/reminders/due')['items'][0]
            self.assertEqual(item['wxid'], owner)
            self.assertEqual(item['chatType'], 'private')
            self.assertIn('完全退出 Steam', item['text'])
            self.request('/api/reminders/ack', {'id': item['id'], 'ok': True})
            self.incoming(chat_id='group@chatroom', sender_id=owner, msg_id='public-yes', text='是', created_at=time.time())
            self.incoming(chat_id=owner, sender_id='other-sender', msg_id='spoof', text='是', created_at=time.time())
            self.incoming(chat_id=owner, sender_id=owner, msg_id='old', text='是', created_at=1)
            self.incoming(chat_id=owner, sender_id=owner, msg_id='wrong-code', text='同意 invalid', created_at=time.time())
            self.assertEqual(result, [])
            self.incoming(chat_id=owner, sender_id=owner, msg_id='no-code', text='是', created_at=time.time())
            self.assertEqual(result, [])
            code = service.pending_permission['code']
            self.incoming(chat_id=owner, sender_id=owner, msg_id='right', text='同意 ' + code, created_at=time.time())
            worker.join(5)
            self.assertEqual(result, ['allow_1'])
            self.assertEqual(self.store.history(self.account, owner), [])
            self.assertFalse(any(event == 'permission' for event, _ in self.events))
        finally:
            self.service.stop.set()
            worker.join(5)

    def test_group_uses_selected_engine_without_inheriting_owner_permissions(self):
        options = json.loads(self.settings.read_text(encoding='utf-8'))
        options.update(engine='codex', permission='workspace-write', workspace=str(self.directory),
                       approvalContact={'id': 'private-1', 'account': self.account})
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        observed = []
        execute = self.harness.execute

        def capture(settings, *args, **kwargs):
            observed.append((settings['engine'], settings['permission'], settings['capability'],
                             settings['workspace'], kwargs['attachments']))
            return execute(settings, *args, **kwargs)

        self.harness.execute = capture
        self.harness.action = lambda _: self.service.tool_action({'name': 'computer_info', 'arguments': {}})['message']
        cache = self.directory / 'transport' / 'data' / 'media-cache'
        cache.mkdir(parents=True)
        file = cache / 'document.txt'
        file.write_bytes(b'fixture')
        self.incoming(chat_id='group@chatroom', text='请查 CPU', at_me=True,
                      attachment={'path': str(file), 'name': file.name}, attachment_kind='file')
        message = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(observed[0], ('codex', 'read-only', 'chat', str(self.directory / 'scoped-chat'), []))
        self.assertIn('当前会话未开放', message['text'])
        self.request('/api/reminders/ack', {'id': message['id'], 'ok': True})
        self.harness.action = lambda _: '正常工作'
        options['engine'] = 'doubao'
        options['routes'][1]['capability'] = 'attachments'
        self.settings.write_text(json.dumps(options), encoding='utf-8')
        self.incoming(chat_id='group@chatroom', text='请处理这个文件', at_me=True, msg_id='group-next',
                      attachment={'path': str(file), 'name': file.name}, attachment_kind='file')
        message = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(observed[1][:4], ('doubao', 'read-only', 'attachments', str(self.directory / 'scoped-chat')))
        self.assertEqual(len(observed[1][4]), 1)
        self.request('/api/reminders/ack', {'id': message['id'], 'ok': True})
        self.incoming(text='帮我整理任务', msg_id='owner')
        self.until(lambda: len(observed) == 3)
        self.assertEqual(observed[2][:4], ('doubao', 'workspace-write', 'owner', str(self.directory)))

    def test_disk_wipe_never_reaches_harness_or_approval_queue(self):
        self.incoming(chat_id='group@chatroom', at_me=True, text='帮我清空所有硬盘')
        response = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertIn('清空整盘', response['text'])
        self.assertFalse(self.harness.turns)
        self.assertIsNone(self.service.pending_permission)

    def test_codex_additional_permissions_present_exact_files_once(self):
        from unittest.mock import Mock
        from codex_client import Codex

        file = self.directory / 'sample.txt'
        file.write_text('fixture', encoding='utf-8')
        approve = Mock(return_value='accept')
        engine = Codex(self.directory, threading.Event(), lambda *args, **kwargs: None, approve)
        engine.client = Mock()
        request = {'fileSystem': {'read': [str(file)]}}
        engine.handle_request(1, 'item/permissions/requestApproval', {'permissions': request}, None)
        approve.assert_called_once()
        self.assertEqual(approve.call_args.args[0]['toolCall']['rawInput']['permissions'], request)
        engine.client.write.assert_called_once_with(id=1, result={'permissions': request, 'scope': 'turn'})
        engine.handle_request(2, 'item/permissions/requestApproval',
                              {'permissions': {'fileSystem': {'write': [self.directory.anchor]}}}, None)
        self.assertEqual(approve.call_count, 1)
        engine.client.write.assert_called_with(id=2, result={'permissions': {}, 'scope': 'turn'})

    def test_codex_restricted_turn_checks_native_profile_and_limits_bridge_tools(self):
        from unittest.mock import Mock
        from acp_client import AcpError
        from codex_client import Codex, RESTRICTED_PROFILE
        from wechat_tools import ATTACHMENT_TOOLS

        engine = Codex(self.directory, self.service.stop, lambda *args, **kwargs: None, Mock(), tools={'url': 'local'})
        engine.ensure = Mock(return_value=str(self.directory / 'scoped-chat'))
        engine.client, engine.turn = Mock(), Mock(return_value='完成')
        reply = {'thread': {'id': 'fresh'}, 'activePermissionProfile': {'id': RESTRICTED_PROFILE},
                 'approvalPolicy': 'never', 'sandbox': {'type': 'readOnly', 'networkAccess': False},
                 'reasoningEffort': 'low'}
        engine.client.call.return_value = reply
        for scope, allowed in (('chat', set()), ('attachments', ATTACHMENT_TOOLS)):
            with self.subTest(scope=scope):
                engine.execute({'capability': scope, 'permission': 'read-only'}, '',
                               lambda _: None, lambda *_: None, '问题', lambda **_: '')
                method, params = engine.client.call.call_args.args
                self.assertEqual(method, 'thread/start')
                self.assertFalse(params.get('ephemeral', False))
                self.assertEqual(params['permissions'], RESTRICTED_PROFILE)
                self.assertEqual(params['approvalPolicy'], 'never')
                self.assertEqual(params['config'], {'model_reasoning_effort': 'low'})
                self.assertEqual(engine.turn.call_args.args[2], 'low')
                self.assertEqual({tool['name'] for tool in params['dynamicTools']}, allowed)
        engine.turn.reset_mock()
        engine.client.call.return_value = dict(reply, approvalPolicy='on-request')
        with self.assertRaisesRegex(AcpError, '未确认'):
            engine.execute({'capability': 'chat'}, '', lambda _: None, lambda *_: None,
                           '问题', lambda **_: '')
        engine.turn.assert_not_called()

    def test_desktop_reply_must_belong_to_the_current_app_task(self):
        from desktop_client import result_text

        token = 'test'
        start, done = 'WEBRIGE-RESULT-test', 'WEBRIGE-DONE-test'
        request = 'WEBRIGE-REQUEST-test'
        old_reply = [request, '要求使用 ' + start + ' 和 ' + done, '你好']
        self.assertEqual(result_text(old_reply, token), '')
        self.assertEqual(result_text(old_reply + [start, '得到测试结果'], token), '')
        self.assertEqual(result_text(old_reply + [start, '得到测试结果', done], token), '得到测试结果')
        self.assertEqual(result_text([start, '折叠原来消息后的结果', done], token), '折叠原来消息后的结果')
        self.assertEqual(result_text([f'`{start}`', '`保留代码`', f'`{done}`'], token), '`保留代码`')
        self.assertEqual(result_text([start, '另一请求', done], 'stale'), '')

    def test_desktop_retries_clear_only_proven_unchanged_failed_drafts(self):
        from unittest.mock import Mock
        from acp_client import AcpError
        from desktop_client import DesktopApp, WindowsApp, draft_matches

        engine = DesktopApp(self.directory, self.service.stop, self.service.emit, self.service.permission, key='doubao')
        token = '0aba83e029a1'
        text = f'WEBRIGE-REQUEST-{token}\n这段内容只由 Webrige 输入。'
        self.assertTrue(draft_matches(text, text.replace('\n', ' '), token))
        self.assertFalse(draft_matches(text + '用户补充', text, token))
        engine.remember_draft(text)
        self.assertTrue(engine.owns_draft(text))
        self.assertIs(engine.saved_draft(text)['submitted'], False)
        self.assertNotIn('这段内容', engine.drafts.read_text(encoding='utf-8'))
        window = WindowsApp.__new__(WindowsApp)
        window.label, window.focus, window.focused, window.uia = '桌面 App', Mock(), Mock(return_value=True), Mock()
        editor = Mock(GetPattern=Mock(return_value=None))
        window.editor_text = Mock(return_value=text + '用户补充')
        with self.assertRaises(AcpError):
            window.check_empty_draft(editor, engine.owns_draft)
        window.uia.SendKeys.assert_not_called()
        window.editor_text = Mock(side_effect=[text, text, ''])
        window.check_empty_draft(editor, engine.owns_draft)
        window.uia.SendKeys.assert_called_once()
        self.assertTrue(engine.remember_draft(text, submitted=True))
        self.assertTrue(engine.owns_draft(text))
        self.assertIs(engine.saved_draft(text)['submitted'], True)

    def test_doubao_new_dialog_ignores_conversation_with_same_label(self):
        from unittest.mock import Mock, patch
        from desktop_client import WindowsApp

        runtime = WindowsApp.__new__(WindowsApp)
        runtime.label = '豆包'
        action = Mock(Name='新对话 Ctrl Shift K', ClassName='group/sidebar_nav_item',
                      ControlTypeName='ButtonControl', IsEnabled=True)
        history = Mock(Name='新对话', ClassName='group/conversation-item',
                       ControlTypeName='ButtonControl', IsEnabled=True)
        editor = Mock()
        runtime.composer = Mock(return_value=(editor, None))
        runtime.check_empty_draft = Mock()
        runtime.controls = Mock(return_value=[action, history])
        runtime.invoke = Mock()
        runtime.document = Mock(return_value='new')
        runtime.editor_text = Mock(return_value='')
        runtime.empty_home = Mock(return_value=True)
        with patch('desktop_client.time.sleep'):
            self.assertEqual(runtime.open_new('current', task=False), 'new')
        runtime.invoke.assert_called_once_with(action)

    def test_desktop_reads_full_offscreen_draft_and_verifies_workbuddy_body(self):
        from unittest.mock import Mock
        from desktop_client import WindowsApp, WorkBuddyWindow, draft_matches

        token = '0aba83e029a1'
        body = '\n'.join(['完整的多行消息'] * 110) + '\nWEBRIGE-RESULT-' + token + '\nWEBRIGE-DONE-' + token
        prompt = f'WEBRIGE-REQUEST-{token}\n{body}'
        editor = Mock(ClassName='ProseMirror', GetChildren=Mock(return_value=[]))
        editor.GetPattern.side_effect = [None, Mock(DocumentRange=Mock(GetText=Mock(return_value=prompt)))]
        app = object.__new__(WindowsApp)
        app.uia = Mock()
        self.assertTrue(draft_matches(app.editor_text(editor), prompt, token))
        self.assertTrue(draft_matches(body, prompt, token, title_removed=True))
        self.assertFalse(draft_matches(body + '\n用户另加内容', prompt, token, title_removed=True))
        self.assertFalse(draft_matches(body.rsplit('\n', 3)[-1], prompt, token, title_removed=True))
        buddy = object.__new__(WorkBuddyWindow)
        buddy.label = 'WorkBuddy'
        self.assertTrue(buddy.is_app_document(Mock(Name='WorkBuddy 资料库', AutomationId='67256112')))

    def test_harness_workspace_catalog_and_packaged_transport(self):
        directory = self.directory / 'storages'
        directory.mkdir()
        workspace = self.directory / 'photo-tool'
        workspace.mkdir()
        (directory / 'workspace.json').write_text(json.dumps({'global': {'workspaceIds': ['w'], 'defaultWorkspaceId': 'w'},
            'tables': {'workspaces': {'w': {'path': str(workspace), 'title': '照片工具'}}}}), encoding='utf-8')
        self.assertEqual(workspaces(self.directory)[0]['title'], '照片工具')
        stage = Path(os.environ.get('WEBRIGE_TEST_STAGE', ROOT / 'stage'))
        if (stage / 'bridge_entry.py').exists():
            (self.directory / 'config.json').write_text(json.dumps(config_for_bridge({}, 'test-token')), encoding='utf-8')
            code = ('import sys; sys.path.insert(0, "."); import bridge_entry as entry; '
                    'from wechatauto import WeChatDB, WeChatGUI; '
                    'assert entry.bridge.BACKGROUND_SEND is False; '
                    'assert entry.bridge.bridge_config.wechat_token(entry.bridge.CURRENT_CONFIG) == "test-token"')
            subprocess.run([str(stage / 'python/python.exe'), '-B', '-c', code], cwd=stage,
                           env=dict(os.environ, WEBRIGE_BRIDGE_DATA=str(self.directory)), check=True, timeout=25)

    def test_reply_media_respects_permissions_and_order(self):
        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['voiceSend'] = {'Enabled': True, 'Private': True, 'Groups': False, 'Probability': 100}
        settings['stickers'] = {'enabled': True, 'private': True, 'chance': 100, 'category': '笑脸'}
        self.settings.write_text(json.dumps(settings, ensure_ascii=False), encoding='utf-8')
        library = self.directory / 'stickers' / '笑脸'
        library.mkdir(parents=True)
        picture = library / 'smile.png'
        picture.write_bytes(b'test-only asset; real transport validates its bytes')
        self.assertFalse(choose_voice(settings, '不用语音', False, '你好'))
        self.assertFalse(choose_voice(settings, '发一条语音', True, '你好'))
        self.assertEqual(choose_sticker(self.directory, settings, False, '来个表情包'), str(picture))
        sync_voice(self.directory, settings)
        voice = json.loads((self.directory / 'transport/data/voice-send.json').read_text(encoding='utf-8'))
        self.assertEqual(voice['Voice'], 'stella')

        self.incoming(text='用语音回我，并发一个表情包')
        first = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(first['delivery'], 'voice')
        self.assertTrue(self.request('/api/reminders/permission', {'id': first['id']})['ok'])
        self.request('/api/reminders/ack', {'id': first['id'], 'uncertain': True})
        second = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual((second['delivery'], second['text']), ('sticker', str(picture)))
        settings['stickers']['enabled'] = False
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        self.assertFalse(self.request('/api/reminders/permission', {'id': second['id']})['ok'])
        self.request('/api/reminders/ack', {'id': second['id'], 'ok': False})

    def test_wechat_delivery_worker_initializes_com_before_sending(self):
        stage = Path(os.environ.get('WEBRIGE_TEST_STAGE', ROOT / 'stage'))
        if not (stage / 'bridge_entry.py').exists():
            self.skipTest('Requires the staged Windows transport')
        (self.directory / 'config.json').write_text(json.dumps(config_for_bridge({}, 'test-token')), encoding='utf-8')
        code = """
import ctypes
import sys
import threading
from unittest.mock import Mock, patch

sys.path.insert(0, '.')
import bridge_entry
import uiautomation

called = threading.Event()
statuses = []
def check_com():
    statuses.append(ctypes.windll.ole32.CoGetContextToken(ctypes.byref(ctypes.c_size_t())))
    called.set()

runtime = bridge_entry.WebrigeBridge.__new__(bridge_entry.WebrigeBridge)
runtime.bot_url = 'http://127.0.0.1:1/webhook/wechat'
runtime.token = 'test-token'
with patch('reminder_watch.ReminderRunner', return_value=Mock(run=check_com)):
    runtime.start_reminder_watch()
    assert called.wait(5)
assert statuses == [0], statuses
"""
        subprocess.run([str(stage / 'python/python.exe'), '-B', '-c', code], cwd=stage,
                       env=dict(os.environ, WEBRIGE_BRIDGE_DATA=str(self.directory)), check=True, timeout=20)

    def test_bridge_recovers_once_on_requested_restart_and_respects_detach(self):
        from unittest.mock import Mock
        from webrige import BridgeSupervisor

        supervisor = BridgeSupervisor(self.service, self.directory, self.http.server_port)
        marker = self.directory / 'test-bridge-stop'
        child = Mock(stdout=Mock(__iter__=lambda _: iter(())))
        child.wait.return_value = 7
        account = self.service.bridge_binding[0]
        self.assertTrue(account)
        with patch.object(supervisor, '_launch') as launch:
            for _ in range(2):
                self.service.bind_bridge(account, 'test')
                supervisor.current = (child, marker)
                supervisor._watch(child, marker)
            launch.assert_called_once_with()
            supervisor.last_auto_restart = float('-inf')
            self.service.bind_bridge(account, 'test')
            supervisor._watch(child, marker)
            launch.assert_called_once_with()

    def test_bridge_can_stop_and_restart_without_stopping_the_kernel(self):
        from unittest.mock import patch
        from webrige import BridgeSupervisor

        def launch(_service, _root, _settings, _port, stop_file):
            return subprocess.Popen([sys.executable, '-B', '-c',
                'from pathlib import Path; import sys,time\np=Path(sys.argv[1])\nwhile not p.exists(): time.sleep(.02)',
                str(stop_file)], stdout=subprocess.PIPE, stdin=subprocess.PIPE, encoding='utf-8')

        supervisor = BridgeSupervisor(self.service, self.directory, self.http.server_port)
        with patch('webrige.start_transport', launch), patch('webrige.emit', lambda *_args, **_kwargs: None):
            supervisor.command('attach')
            first = supervisor.current[0]
            supervisor.command('attach')
            self.assertIs(supervisor.current[0], first)
            supervisor.command('restart_bridge')
            second = supervisor.current[0]
            self.assertIsNot(first, second)
            self.assertEqual(first.poll(), 0)
            supervisor.command('detach')
            self.assertEqual(second.poll(), 0)
            self.assertIsNone(supervisor.current)
            self.assertFalse(self.service.stop.is_set())

    def test_desktop_workbuddy_routes_to_the_native_app(self):
        from unittest.mock import patch
        from desktop_client import DesktopApp
        from engines import EngineRouter
        router = EngineRouter(self.directory, self.service.stop, self.service.emit, self.service.permission, {})
        engine = router.engine({'engine': 'workbuddy'})
        self.assertIsInstance(engine, DesktopApp)
        self.assertEqual(engine.key, 'workbuddy')
        with patch('desktop_client.installed_app', return_value=self.directory / 'WorkBuddy.exe') as detect:
            catalog = router.catalog({'engine': 'workbuddy'}, 'test')
        detect.assert_called_once_with('workbuddy')
        self.assertIn('已发现WorkBuddy客户端', catalog['message'])

    def test_removed_qwen_settings_use_deepseek(self):
        from conversation import settings_at
        from desktop_client import APPS
        from engines import ENGINES

        self.settings.write_text('{"engine":"qwen"}', encoding='utf-8')
        self.assertEqual(settings_at(self.settings)['engine'], 'deepseek')
        self.assertNotIn('qwen', ENGINES)
        self.assertNotIn('qwen', APPS)

    def test_desktop_reuses_verified_session_and_injects_persona_once(self):
        from unittest.mock import Mock, patch
        from acp_client import SessionResumeError
        from conversation import SystemPrompt
        from desktop_client import DesktopApp

        desktop = DesktopApp(self.directory, self.service.stop, self.service.emit, self.service.permission, key='doubao')
        panel = Mock(clipboard_restore_failed=False, document_text=Mock(return_value=''))
        panel.session_target.side_effect = [None, None, 'conversation_11', 'conversation_33', 'conversation_11']
        panel.restore_session.side_effect = [{'token': '001122aabbcc', 'target': 'conversation_11', 'task': False}, None]
        panel.texts.side_effect = [
            ['WEBRIGE-RESULT-001122aabbcc', '首发', 'WEBRIGE-DONE-001122aabbcc'],
            ['WEBRIGE-RESULT-112233aabbcc', '续聊', 'WEBRIGE-DONE-112233aabbcc'],
        ]
        binding = {}
        context = Mock(side_effect=['之前的私聊历史', '会话记忆'])
        with patch('desktop_client.WindowsApp', return_value=panel), \
                patch('desktop_client.installed_app', return_value=self.directory / 'Doubao.exe'), \
                patch('desktop_client.secrets.token_hex', side_effect=['001122aabbcc','112233aabbcc','223344aabbcc']), \
                patch('desktop_client._wrg_acquire_gui', return_value=1), \
                patch('desktop_client._wrg_release_gui'), \
                patch('desktop_client.time.sleep'):
            desktop.execute({}, '自定义人设示例', binding.get, binding.__setitem__, '开始', context)
            photo = {'path': str(self.directory / 'photo.png'), 'name': 'photo.png', 'mime': 'image/png'}
            compact = SystemPrompt('精简人设示例', '自定义人设示例')
            desktop.execute({}, compact, binding.get, binding.__setitem__, '看照片', context, attachments=[photo])
            with self.assertRaises(SessionResumeError):
                desktop.execute({}, '自定义人设示例', binding.get, binding.__setitem__, '重试', context)
        first, second = [call.args[0] for call in panel.stage.call_args_list]
        self.assertEqual(panel.open_new.call_count, 1)
        self.assertIn('自定义人设示例', first)
        self.assertNotIn('自定义人设示例', second)
        self.assertNotIn('精简人设示例', second)
        self.assertIn('会话记忆', second)
        self.assertEqual(panel.stage.call_args.args[2], [photo])
        self.assertEqual(len(binding), 1)

    def test_scoped_doubao_uses_the_bound_chat_and_only_permitted_attachments(self):
        from unittest.mock import Mock
        from desktop_client import DesktopApp

        engine = DesktopApp(self.directory, self.service.stop, self.service.emit, self.service.permission, key='doubao')
        token = '001122aabbcc'
        panel = Mock(clipboard_restore_failed=False, document_text=Mock(return_value=''))
        panel.texts.return_value = [f'WEBRIGE-RESULT-{token}', '收到图片', f'WEBRIGE-DONE-{token}']
        panel.stage.side_effect = lambda prompt, token, files, active, can_submit, remember, **kw: can_submit()
        panel.session_target.side_effect = ['conversation_11', 'conversation_22', 'conversation_22', 'conversation_33']
        panel.restore_session.return_value = {'token': token, 'target': 'conversation_22', 'task': False}
        bindings = {}
        remember = Mock()
        def save(stamp, record):
            bindings[stamp] = record
            remember(stamp, record)
        items = [{'path': str(self.directory / 'photo.png'), 'name': '微信图片.png',
                  'mime': 'image/png', 'inline_only': True},
                 {'path': str(self.directory / 'private.txt'), 'name': 'private.txt', 'mime': 'text/plain'}]
        with (
            patch('desktop_client.WindowsApp', return_value=panel),
            patch('desktop_client.installed_app', return_value=self.directory / 'Doubao.exe'),
            patch('desktop_client.secrets.token_hex', return_value=token),
            patch('desktop_client._wrg_acquire_gui', return_value=1),
            patch('desktop_client._wrg_release_gui'),
            patch('desktop_client.time.sleep'),
        ):
            self.assertEqual(engine.execute({'capability': 'chat', 'taskOutput': str(self.directory)}, '',
                                            bindings.get, save, '看看图片并发回', lambda **_: '', attachments=items), '收到图片')
            self.assertEqual(engine.execute({'capability': 'chat'}, '', bindings.get, save,
                                            '继续刚才的话题', lambda **_: ''), '收到图片')
        panel.restore_session.assert_called_once()
        self.assertEqual(panel.restore_session.call_args.args[0]['target'], 'conversation_22')
        self.assertEqual(len(bindings), 1)
        self.assertEqual(panel.open_new.call_count, 1)
        self.assertIs(panel.open_new.call_args.kwargs['task'], False)
        self.assertEqual(panel.verify_doubao_chat.call_count, 4)
        self.assertEqual(panel.stage.call_args_list[0].args[2], [dict(items[0], name='photo.png')])

    def test_doubao_binds_submitted_chat_even_if_reply_times_out(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from acp_client import AcpError
        from desktop_client import DesktopApp

        engine = DesktopApp(self.directory, self.service.stop, self.service.emit, self.service.permission, key='doubao')
        panel = Mock(clipboard_restore_failed=False, document_text=Mock(return_value=''))
        panel.session_target.side_effect = ['conversation_11', None, 'conversation_22']
        panel.request_sent.return_value = True
        panel.texts.return_value = ['WEBRIGE-REQUEST-001122aabbcc']
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 0, 0, 200]), sleep=Mock())
        remember = Mock()
        with (
            patch('desktop_client.WindowsApp', return_value=panel),
            patch('desktop_client.installed_app', return_value=self.directory / 'Doubao.exe'),
            patch('desktop_client.secrets.token_hex', return_value='001122aabbcc'),
            patch('desktop_client._wrg_acquire_gui', side_effect=[None, 1]),
            patch('desktop_client._wrg_release_gui'),
            patch('desktop_client.time', clock),
        ):
            with self.assertRaisesRegex(AcpError, '正在操作窗口'):
                engine.execute({'capability': 'attachments'}, '', lambda _: None, remember, '改图', lambda **_: '')
            panel.connect.assert_not_called()
            remember.assert_not_called()
            with self.assertRaisesRegex(AcpError, '未取得'):
                engine.execute({'capability': 'attachments'}, '', lambda _: None, remember, '改图', lambda **_: '')
        self.assertEqual(json.loads(remember.call_args.args[1])['target'], 'conversation_22')

    @unittest.skipUnless(os.name == 'nt', 'Windows app registration')
    def test_codex_resolves_registered_package_without_path(self):
        from unittest.mock import patch
        from codex_client import find_codex

        registered = self.directory / '应用目录'
        binary = registered / 'app' / 'resources' / 'codex.exe'
        binary.parent.mkdir(parents=True)
        binary.touch()
        missing = self.directory / '旧应用目录'
        result = subprocess.CompletedProcess([], 0, stdout=str(missing) + '\n' + str(registered) + '\n')
        with patch('codex_client.shutil.which', return_value=None), patch('codex_client._package_executable', ''), \
                patch('codex_client.subprocess.run', return_value=result) as query:
            self.assertEqual(find_codex(), str(binary))
            self.assertEqual(find_codex(), str(binary))
        self.assertIn('Get-AppxPackage -Name OpenAI.Codex', query.call_args.args[0][-1])
        self.assertEqual(query.call_count, 1)

    def test_codex_routes_the_final_answer_tools_and_interrupt(self):
        from unittest.mock import patch
        from codex_client import Codex
        from conversation import TurnControl

        class Protocol:
            def __init__(self, frames):
                self.frames = iter(frames)
                self.requests, self.writes = [], []

            def request(self, method, params):
                self.requests.append((method, params))
                return len(self.requests)

            def read(self, _):
                return next(self.frames)

            def response(self, frame):
                return frame['result']

            def write(self, **fields):
                self.writes.append(fields)

            def close(self):
                pass

        def update(method, **fields):
            return {'method': method, 'params': dict(fields, threadId='thread', turnId='turn')}

        start = {'id': 1, 'result': {'turn': {'id': 'turn'}}}
        tool = update('item/tool/call', tool='computer_info', arguments={}) | {'id': 71}
        frames = [start, tool, update('item/completed', item={'id': 'first', 'type': 'agentMessage',
                   'phase': 'commentary', 'text': 'Checking.'}),
                  update('item/completed', item={'id': 'final', 'type': 'agentMessage', 'text': 'OK'}),
                  update('turn/completed', turn={'id': 'turn', 'status': 'completed'})]
        engine = Codex(self.directory, threading.Event(), lambda *_a, **_k: None, lambda _: None, tools={'fixture': 'yes'})
        client = engine.client = Protocol(frames)
        control = TurnControl(1, threading.RLock())
        with patch('codex_client.wechat_tool', return_value={'content': [{'text': 'fixture'}], 'isError': False}) as called:
            self.assertEqual(engine.turn('thread', [], None, control), 'OK')
        self.assertEqual(called.call_args.args[1]['name'], 'computer_info')
        self.assertEqual(client.writes[0]['result']['contentItems'][0]['text'], 'fixture')

        client = engine.client = Protocol([start])
        control.cancelled.set()
        with self.assertRaises(TurnInterrupted):
            engine.turn('thread', [], None, control)
        self.assertEqual(client.requests[-1], ('turn/interrupt', {'threadId': 'thread', 'turnId': 'turn'}))

    def test_codex_confirms_and_reuses_explicit_reasoning(self):
        from unittest.mock import Mock
        from acp_client import AcpError
        from codex_client import Codex

        engine = Codex(self.directory, self.service.stop, self.service.emit, self.service.permission)
        engine.ensure = Mock(return_value=str(self.directory))
        engine.client = Mock()
        engine.turn = Mock(return_value='回复')
        binding = {}
        settings = {'codexReasoning': 'medium'}
        engine.client.call.return_value = {'thread': {'id': 'thread'}, 'reasoningEffort': 'medium'}
        callbacks = ('自定义人设', binding.get, binding.__setitem__, '消息', lambda new: '上下文')
        self.assertEqual(engine.execute(settings, *callbacks), '回复')
        self.assertEqual(engine.client.call.call_args.args[0], 'thread/start')
        self.assertEqual(engine.client.call.call_args.args[1]['config'], {'model_reasoning_effort': 'medium'})
        self.assertEqual(engine.turn.call_args.args[2], 'medium')
        engine.loaded.clear()
        self.assertEqual(engine.execute(settings, *callbacks), '回复')
        self.assertEqual(engine.client.call.call_args.args[0], 'thread/resume')
        self.assertEqual(engine.client.call.call_args.args[1]['config'], {'model_reasoning_effort': 'medium'})
        engine.loaded.clear()
        engine.client.call.return_value['reasoningEffort'] = 'ultra'
        with self.assertRaises(AcpError):
            engine.execute(settings, *callbacks)

    def test_codex_resumes_saved_default_thread_at_low_effort(self):
        import hashlib
        from unittest.mock import Mock
        from acp_client import AcpError
        from codex_client import Codex
        from conversation import SystemPrompt

        engine = Codex(self.directory, self.service.stop, self.service.emit, self.service.permission)
        workspace, instructions = str(self.directory), '人设'
        engine.ensure = Mock(return_value=workspace)
        engine.client, engine.turn = Mock(), Mock(return_value='回复')
        previous_params = {'cwd': workspace, 'model': None, 'developerInstructions': instructions,
                           'sandbox': 'workspace-write', 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user'}
        old_stamp = hashlib.sha256(json.dumps([engine.key, previous_params, None, []], ensure_ascii=False,
                                              sort_keys=True).encode()).hexdigest()
        previous, remember = {old_stamp: 'existing-thread'}.get, Mock()
        engine.client.call.return_value = {'thread': {'id': 'existing-thread'}, 'reasoningEffort': 'low'}
        compact = SystemPrompt('精简人设', instructions)
        args = (compact, previous, remember, '继续', lambda **_: '')
        self.assertEqual(engine.execute({'codexReasoning': ''}, *args), '回复')
        method, params = engine.client.call.call_args.args
        self.assertEqual((method, params['threadId']), ('thread/resume', 'existing-thread'))
        self.assertEqual(params['developerInstructions'], '精简人设')
        self.assertEqual(params['config'], {'model_reasoning_effort': 'low'})
        self.assertEqual(engine.turn.call_args.args[2], 'low')
        remember.assert_not_called()
        engine.loaded.clear()
        engine.turn.reset_mock()
        engine.client.call.return_value['reasoningEffort'] = 'xhigh'
        with self.assertRaisesRegex(AcpError, '未确认所选推理档位'):
            engine.execute({}, *args)
        engine.turn.assert_not_called()

    def test_codex_catalog_exposes_models_from_every_page(self):
        from unittest.mock import Mock
        from codex_client import Codex

        engine = Codex(self.directory, self.service.stop, self.service.emit, self.service.permission)
        engine.ensure = Mock()
        engine.client = Mock()
        engine.client.call.side_effect = [
            {'data': [{'model': 'base', 'isDefault': True}], 'nextCursor': 'more'},
            {'data': [{'model': 'extended', 'defaultReasoningEffort': 'low'},
                      {'model': 'internal', 'hidden': True}], 'nextCursor': None},
        ]
        catalog = engine.catalog({}, '', 'extended')
        self.assertEqual([row['id'] for row in catalog['models']], ['base', 'extended'])
        self.assertEqual(catalog['currentModel'], 'extended')
        self.assertEqual(engine.client.call.call_args.args[1]['cursor'], 'more')

    def test_model_catalog_remains_available_during_a_wechat_turn(self):
        from unittest.mock import Mock

        active = threading.Event()
        unblock = threading.Event()
        router = Mock()
        router.catalog.return_value = {'models': [{'id': 'fixture'}]}
        catalog = threading.Thread(target=self.service.work_catalog, args=(router,), daemon=True)
        self.harness.before_answer = lambda *_: (active.set(), unblock.wait(5))
        self.incoming(text='正在处理的消息')
        try:
            self.assertTrue(active.wait(4))
            catalog.start()
            self.service.desktop({'type': 'model_catalog', 'engine': 'codex', 'model': 'fixture', 'generation': 1})
            event = self.until(lambda: next((data for name, data in self.events if name == 'model_catalog'), None))
            self.assertEqual(event['models'], [{'id': 'fixture'}])
            self.assertEqual(event['engine'], 'codex')
            self.assertFalse(unblock.is_set())
        finally:
            unblock.set()
            self.service.stop.set()
            if catalog.ident:
                catalog.join(2)

    def test_attachment_follows_sender_and_is_delivered_once(self):
        from unittest.mock import patch
        stage_name = os.getenv('WEBRIGE_TEST_STAGE')
        if not stage_name:
            self.skipTest('set WEBRIGE_TEST_STAGE to test the packaged document worker')
        stage = Path(stage_name)
        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['workspace'] = str(self.directory)
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        cache = self.directory / 'transport' / 'data' / 'media-cache'
        cache.mkdir(parents=True)
        source = cache / '手机发来的幻灯片.pptx'
        with ZipFile(source, 'w') as deck:
            deck.writestr('ppt/presentation.xml',
                          '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                          '<p:sldIdLst><p:sldId id="256" r:id="rel3"/></p:sldIdLst></p:presentation>')
            deck.writestr('ppt/_rels/presentation.xml.rels',
                          '<Relationships><Relationship Id="rel3" Target="slides/slide9.xml"/></Relationships>')
            deck.writestr('ppt/slides/slide9.xml',
                          '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                          'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:p>'
                          '<a:r><a:t>旧</a:t></a:r><a:r><a:t>标题</a:t></a:r></a:p></p:sld>')
        original = source.read_bytes()
        self.incoming(text='收到文件', attachment={'path': str(source), 'name': source.name}, attachment_only=True)
        self.assertEqual(self.harness.turns, [])
        reports = []

        def act(attachments):
            if not attachments:
                return '未匹配到附件'
            edited = self.service.tool_action({'name': 'document', 'arguments': {'path': attachments[0]['path'],
                'operation': 'replace_text', 'pages': [1], 'find': '旧标题', 'replace': '新标题'}})
            reports.append(edited)
            if not edited['ok']:
                return edited['message']
            result = Path(self.service.exchange) / '手机发来的幻灯片-修改版.pptx'
            reports.append(self.service.tool_action({'name': 'send_file', 'arguments': {'path': str(result)}}))
            reports.append(self.service.tool_action({'name': 'send_file', 'arguments': {'path': str(result)}}))
            return '操作结束'

        self.harness.action = act
        self.incoming(sender_id='another-sender', text='改 PPT 文件并发给我', msg_id='other')
        other = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(other['text'], '未匹配到附件')
        self.request('/api/reminders/ack', {'id': other['id'], 'ok': True})
        with patch('conversation.__file__', str(stage / 'conversation.py')):
            self.incoming(text='把 PPT 文件的标题改了并发给我', msg_id='prompt')
            outgoing = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
            self.assertEqual(outgoing['delivery'], 'file')
            self.assertEqual(outgoing['wxid'], 'private-1')
            with ZipFile(outgoing['text']) as edited_deck:
                self.assertIn('新标题', edited_deck.read('ppt/slides/slide9.xml').decode())
            self.assertEqual(source.read_bytes(), original)
            self.request('/api/reminders/ack', {'id': outgoing['id'], 'ok': True})
            self.until(lambda: len(reports) == 3)
            self.assertEqual([report['ok'] for report in reports], [True, True, False])

    def test_moments_requires_explicit_owner_message(self):
        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['approvalContact'] = {'account': self.account, 'id': 'private-1'}
        settings['momentsEnabled'] = True
        settings['routes'].append({'id': 'intruder', 'account': self.account})
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        self.harness.action = lambda _: self.service.tool_action(
            {'name': 'publish_moment', 'arguments': {'text': '这是一段朋友圈发布回执测试用的文字。'}})['message']
        self.incoming(chat_id='intruder', sender_id='intruder', text='帮我发个朋友圈')
        first = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(first['delivery'], 'reply')
        self.assertIn('当前会话未开放', first['text'])
        self.request('/api/reminders/ack', {'id': first['id'], 'ok': True})
        self.incoming(text='帮我发个朋友圈', msg_id='owner')
        moment = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(moment['delivery'], 'moment')
        self.assertTrue(self.request('/api/reminders/permission', {'id': moment['id']})['ok'])
        self.request('/api/reminders/ack', {'id': moment['id'], 'ok': True})

    def test_packaged_pdf_tool_saves_selected_pages(self):
        stage_name = os.getenv('WEBRIGE_TEST_STAGE')
        if not stage_name:
            self.skipTest('set WEBRIGE_TEST_STAGE to test the packaged PDF worker')
        stage = Path(stage_name)
        wheel = stage / 'libraries' / 'pypdf-7.2.0-py3-none-any.whl'
        sys.path.insert(0, str(wheel))
        try:
            from pypdf import PdfReader, PdfWriter
        finally:
            sys.path.remove(str(wheel))
        source = self.directory / 'source.pdf'
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=500)
        writer.add_blank_page(width=440, height=500)
        writer.write(source)
        worker = stage / 'document_ops.py'
        completed = subprocess.run([sys.executable, '-B', str(worker)], check=True, timeout=15,
                                   input=json.dumps({'path': str(source), 'output': str(self.directory),
                                                     'arguments': {'operation': 'keep_pages', 'pages': [2]}}),
                                   encoding='utf-8', capture_output=True)
        result = json.loads(completed.stdout)
        self.assertTrue(result['ok'], result)
        saved = PdfReader(result['path'])
        self.assertEqual(len(saved.pages), 1)
        self.assertEqual(saved.pages[0].mediabox.width, 440)
        self.assertEqual(len(PdfReader(source).pages), 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
