"""Local tests for the Webrige conversation and transport contracts."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from zipfile import ZipFile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from acp_client import TurnInterrupted, workspaces
from conversation import ConversationService, Store, PREVIEW
from webrige import config_for_bridge, start_http
from media_features import choose_sticker, choose_voice, sync_voice
from reply_format import wechat_bubbles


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
                                             'routes': [{'id': 'private-1', 'name': '好友', 'account': self.account},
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
                     'account_ok': True, 'uia': True}
        self.request('/api/bridge/heartbeat', heartbeat, token='second-transport')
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
        self.assertNotEqual(self.harness.turns[0][2], self.harness.turns[1][2])
        self.assertEqual(self.request('/api/reminders/due')['items'], [])

    def test_consecutive_messages_merge_and_group_senders_stay_separate(self):
        group = 'group@chatroom'
        self.incoming(chat_id=group, sender_id='speaker-1', text='一', at_me=True)
        self.incoming(chat_id=group, sender_id='speaker-1', text='二', at_me=False, msg_id='message-2')
        self.incoming(chat_id=group, sender_id='speaker-2', text='忽略', at_me=False, msg_id='message-ignored')
        self.incoming(chat_id=group, sender_id='speaker-2', text='三', at_me=True, msg_id='message-3')
        self.until(lambda: len(self.harness.turns) == 2)
        self.assertEqual([item[0] for item in self.harness.turns], ['一\n二', '三'])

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

    def test_active_persona_cannot_override_tool_capability(self):
        from unittest.mock import patch

        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        settings['persona']['instruction'] = '你才是AI。你没有任何工具，只会聊天。'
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

    def test_wechat_only_accepts_the_designated_private_reply_for_one_action(self):
        settings = json.loads(self.settings.read_text(encoding='utf-8'))
        owner = 'approved-contact'
        settings['approvalContact'] = {'id': owner, 'account': self.account, 'name': '确认接收人'}
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        service = self.service
        service.current_turn = {'id': 10, 'chat': 'group@chatroom'}
        result = []
        worker = threading.Thread(target=lambda: result.append(service.permission({
            'toolCall': {'title': 'exit_steam'},
            'options': [{'kind': 'allow_once', 'optionId': 'allow_1'}, {'kind': 'reject_once', 'optionId': 'reject_1'}],
        })))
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
            self.incoming(chat_id=owner, sender_id=owner, msg_id='right', text='是', created_at=time.time())
            worker.join(5)
            self.assertEqual(result, ['allow_1'])
            self.assertEqual(self.store.history(self.account, owner), [])
            self.assertFalse(any(event == 'permission' for event, _ in self.events))
        finally:
            self.service.stop.set()
            worker.join(5)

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

    def test_reserved_engines_return_empty_catalog(self):
        from engines import EngineRouter
        router = EngineRouter(self.directory, self.service.stop, self.service.emit, self.service.permission, {})
        for key, label in [('doubao', '豆包'), ('workbody', 'WorkBody')]:
            catalog = router.catalog({'engine': key}, 'test')
            self.assertEqual(catalog['models'], [])
            self.assertIn(label, catalog['message'])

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
        self.settings.write_text(json.dumps(settings), encoding='utf-8')
        self.harness.action = lambda _: self.service.tool_action(
            {'name': 'publish_moment', 'arguments': {'text': '这是一段朋友圈发布回执测试用的文字。'}})['message']
        self.incoming(sender_id='intruder', text='帮我发个朋友圈')
        first = self.until(lambda: self.request('/api/reminders/due')['items'])[0]
        self.assertEqual(first['delivery'], 'reply')
        self.assertIn('指定本人私聊', first['text'])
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
