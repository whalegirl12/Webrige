"""Connect the packaged Windows transport to Webrige's local service."""

import os
import _thread
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
import sys
import threading
import time


ROOT = Path(__file__).resolve().parent
os.environ['WEBRIGE_NATIVE_UIA'] = '1'
DATA = Path(os.environ['WEBRIGE_BRIDGE_DATA'])
STATE = Path(os.environ.get('WEBRIGE_STATE') or DATA.parent.parent)
SETTINGS = Path(os.environ.get('WEBRIGE_SETTINGS') or STATE / 'settings.json')
DELIVERY_ID = ContextVar('delivery_id', default=None)
sys.path.insert(0, str(ROOT))
from attachments import fingerprint, make_directory
from conversation import group_mentions_only, routes, settings_at
from media_features import asr_runtime, section, sticker_enabled
from wechat_accounts import account_directory
sys.path[:0] = [str(ROOT / 'bridge'), str(ROOT / 'examples')]

import engine as bridge
from app import BridgeRuntime
import moments
from pat import looks_like_pat, parse_pat, targets_self

bridge.WEBRIGE_UIA_ONLY = True
bridge.WEBRIGE_FOREGROUND_REPLY = True
bridge.WEBRIGE_VISUAL_REPLY = True
bridge.WEBRIGE_NATIVE_UIA = True
bridge.WEBRIGE_REQUIRE_WINDOW_OWNERSHIP = True


# The original bridge paths derive from the installation root. Its mutable files
# belong to this user's Webrige directory instead.
bridge.CONFIG_PATH = str(DATA / 'config.json')
bridge.bridge_config.configure(ROOT, bridge.CONFIG_PATH)
bridge.bridge_log.configure(log_file=str(DATA / 'transport.log'), boot_log=str(DATA / 'transport-boot.log'), level='info')
bridge.ROOT = str(DATA.parent)
bridge.CONFIG_MTIME_AT_START = os.path.getmtime(bridge.CONFIG_PATH)
bridge.LOG_FILE = str(DATA / 'transport.log')
bridge.SKIP_OLDER_THAN = 0
bridge.voice_runtime = lambda cfg=None: asr_runtime(STATE, settings_at(SETTINGS))
if not bridge.reload_config():
    raise RuntimeError('Webrige 传输配置无法加载。')


class DisabledMoments:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        return self

    def stop(self):
        pass


moments.MomentsReader = DisabledMoments


class WebrigeBridge(BridgeRuntime):
    def make_listener(self, listener_type):
        from live_listener import LiveListener

        return LiveListener(self.db, bridge.START_TS, interval=0.4)

    def _pat_feature_on(self):
        return settings_at(SETTINGS).get('patEnabled') is True

    def account_send_allowed(self, where, engine=None):
        selected = account_directory(settings_at(SETTINGS))
        if not selected or selected != self.db.account or not super().account_send_allowed(where, engine):
            return False
        return self._window_account_matches(self.ACCOUNT.get('pid')) is True

    def send_policy_allows(self, chat_username, chat_display_name):
        identifier = DELIVERY_ID.get()
        return ((identifier is None or self.media_allowed(identifier))
                and super().send_policy_allows(chat_username, chat_display_name))

    def attachment_kind(self, msg):
        if msg.get('type') == '图片':
            return 'image'
        if msg.get('type') == '文件' or msg.get('local_type') == (6 << 32) | 49:
            return 'file'
        return ''

    def get_attachment(self, msg, kind):
        from receiver_mixin import run_media_with_timeout

        cache = DATA / 'media-cache'
        digest = sha256(repr((self.db.wxid, msg['username'], msg.get('shard'), msg['local_id'])).encode()).hexdigest()
        dest = make_directory(cache / digest)
        chat, lid, shard = msg['username'], int(msg['local_id']), msg.get('shard')

        def collect():
            media = self._get_media()
            if kind == 'image':
                for tier in ('full', 'best'):
                    image = media.download_image(chat, lid, save_dir=str(dest), shard=shard, tier=tier)
                    if image:
                        return image, ''
                raw = self.image_ui_fallback(msg)
                if raw and len(raw) <= 8 * 1024 * 1024:
                    target = dest / '微信图片.jpg'
                    target.write_bytes(raw)
                    return str(target), ''
            else:
                for delay in (0, 0.5, 1.5, 3):
                    time.sleep(delay)
                    path = media.download_file(chat, lid, save_dir=str(dest), shard=shard)
                    if path:
                        name = Path(path).name.removeprefix(f'{chat}_{lid}_')
                        return path, name
            return None

        outcome = run_media_with_timeout(collect, '图片' if kind == 'image' else '文件', msg, bridge.log, timeout=20)
        if outcome:
            path, name = outcome
            path, _ = fingerprint(path, cache)
            return {'path': path, 'name': name or Path(path).name}
        return None

    def on_message(self, msg, listener):
        chat = msg.get('username') or ''
        sender = msg.get('sender_username') or ''
        raw = msg.get('content') or ''
        mtype = msg.get('type')
        type_code = msg.get('local_type', msg.get('type_code'))
        structured_pat = mtype in {'系统消息', '文件/链接/卡片'} or type_code in {62, (62 << 32) | 49}
        event = parse_pat(raw) if structured_pat and looks_like_pat('系统消息', raw) else None
        if event and not sender and not chat.endswith('@chatroom'):
            sender = chat
        try:
            created = float(msg.get('create_time') or 0)
        except (TypeError, ValueError):
            return
        if (not chat or not sender or sender == self.me or not msg.get('local_id') or
                not created or created < int(bridge.START_TS) or time.time() - created > bridge.STALE_AFTER):
            return
        if (not event and mtype not in ('文本', '引用', '引用消息', '语音', '表情', '动画表情')
                and not self.attachment_kind(msg)):
            return
        self.pipeline.submit(chat, self.forward, dict(msg), chat, sender, event)

    def forward(self, msg, chat, sender, pat_event=None):
        from receiver_mixin import parse_quote_content, quote_content_text

        group = chat.endswith('@chatroom')
        settings = settings_at(SETTINGS)
        rule = routes(settings, self.db.wxid).get(chat)
        mention_required = group_mentions_only(chat, rule or {})
        content = bridge.fix_garbled((msg.get('content') or '').strip())
        if group:
            content = bridge._GROUP_SENDER_PREFIX_RE.sub('', content, count=1).strip()
        attachment = None
        route_probe = False
        kind = self.attachment_kind(msg)
        if pat_event:
            names = self._pat_self_names(chat)
            if (not self._pat_feature_on() or not targets_self(pat_event, names)
                    or targets_self({'target': pat_event.get('source')}, names)
                    or time.time() - float(getattr(self, 'PAT_SENT', {}).get(chat, 0) or 0) < 15):
                return
            content = '对方在微信里拍了拍你。'
        elif kind or msg.get('type') in ('语音', '表情', '动画表情'):
            if not rule or not rule.get('enabled', True) or (rule.get('sender') and rule['sender'] != sender):
                route_probe = True
                content = '收到未开放处理的微信媒体消息。'
            elif not kind and mention_required:
                return
            elif kind:
                try:
                    attachment = self.get_attachment(msg, kind)
                except (OSError, RuntimeError, ValueError):
                    attachment = None
                if attachment:
                    content = '收到微信' + ('图片' if kind == 'image' else '文件') + '附件。'
                else:
                    print('WEBRIGE: 附件读取未完成，请确认微信已下载对应消息。', flush=True)
                    if mention_required:
                        return
                    content = '微信发来了一条附件消息，但桥接未取得文件。请如实告知用户，等待重新发送。'
            elif msg.get('type') == '语音':
                content = self.transcribe_voice(msg)
            else:
                if section(settings, 'stickers').get('collect') is True:
                    from emoji_vision import load_preview, save_original
                    folder = STATE / 'stickers' / '收到的表情包'
                    load_preview(self.db.account_dir, msg.get('content'), allow_network=False,
                                 on_original=lambda raw, image_format: save_original(str(folder), raw, image_format))
                return
        elif msg.get('type') != '文本':
            quote = parse_quote_content(content)
            content = quote_content_text(quote) if quote else ''
        if not content:
            return
        display = self.db.get_nickname(sender) or '微信联系人'
        if not pat_event and bridge.is_system_notice(chat, display, content):
            return
        mention = bool(group and not pat_event and ('@' in content or '＠' in content) and bridge.mention_meta.group_addressed(
            self.db, chat, msg, content, self.self_identity_ids(), lambda: self._pat_self_names(chat)))
        payload = {'account_id': self.db.wxid, 'chat_id': chat, 'sender_id': sender, 'senderName': display,
                   'text': content, 'at_me': bool(mention),
                   'message_kind': 'pat' if pat_event else 'text' if msg.get('type') == '文本' else 'other',
                   'attachment': attachment, 'attachment_only': bool(kind), 'attachment_kind': kind,
                   'route_probe': route_probe,
                   'chat_title': self.display_name(chat),
                   'created_at': msg.get('create_time'),
                   'msg_id': '%s:%s:%s' % (chat, msg.get('shard') or '', msg['local_id'])}
        bridge.LOCAL_HTTP.post(self.bot_url, json=payload,
                               headers={'x-bot-token': self.token, 'x-whale-bridge': '1'}, timeout=5)

    def care_watch(self):
        pass

    def battery_watch(self):
        pass

    def contacts_sync_once(self):
        from contacts_sync import visible_sessions

        while True:
            try:
                selected = account_directory(settings_at(SETTINGS))
                items = visible_sessions(self.db, selected)
                if self.db.account == selected:
                    data = {'account': self.db.wxid, 'account_dir': selected, 'source': 'sessions', 'items': items}
                    base = self.bot_url.rsplit('/webhook', 1)[0]
                    bridge.LOCAL_HTTP.post(base + '/api/wechat/contacts/sync', json=data, timeout=15,
                                           headers={'x-bot-token': self.token, 'x-whale-bridge': '1'})
            except Exception as error:
                print('WEBRIGE: 会话列表读取失败（' + type(error).__name__ + '）', flush=True)
            time.sleep(15)

    def sticker_test_loop(self):
        pass

    def voice_test_loop(self):
        pass

    def sticker_config_now(self):
        settings = settings_at(SETTINGS)
        if not (sticker_enabled(settings, False) or sticker_enabled(settings, True)):
            return None
        return {'sticker': {'dir': str(STATE / 'stickers')}}

    def sticker_gate(self, generation, job_id=''):
        return bool(generation and self.sticker_config_now() and self.media_allowed(job_id or generation))

    def media_allowed(self, identifier):
        try:
            return self.delivery_api.post('/api/reminders/permission', json={'id': identifier}, timeout=3,
                                          require_ok=False).get('ok') is True
        except Exception:
            return False

    def publish_moment(self, identifier, text):
        from moments_worker import publish_isolated

        with self.send_lock, bridge._SendStateScope(budget=110):
            if not self.account_send_allowed('朋友圈发表') or not self.ACCOUNT.get('verified'):
                return 'failed'
            hwnd = self.ACCOUNT.get('hwnd')

            def allowed():
                return (hwnd and self.ACCOUNT.get('hwnd') == hwnd and self.ACCOUNT.get('verified')
                        and self.wechat_window_alive() and self.media_allowed(identifier))

            with self.gui_lock:
                if not allowed() or self.foreground_is_fullscreen():
                    return 'failed'
                status, reason = publish_isolated(self, {'text': text, 'manual': True}, allowed, bridge.log)
                if reason and reason.isascii() and reason.replace('_', '').isalnum():
                    print('WEBRIGE: 朋友圈回执 ' + status + ' / ' + reason, flush=True)
                return status

    def start_reminder_watch(self):
        from reminder_watch import ReminderRunner, _owned_reminder_send
        from runtime_kernel_api import KernelApi
        from send_attempt import SendResult, last_result
        from sticker_transport import confirm_delivery, db_identity, watermark

        api = self.delivery_api = KernelApi(bridge.LOCAL_HTTP, self.bot_url.rsplit('/webhook', 1)[0], self.token)

        def send_item(item, text):
            target = item['wxid']
            name = self.display_name(target)
            identifier = item['id']
            kind = item.get('delivery', 'reply')
            if kind == 'pat':
                return bool(self.media_allowed(identifier) and self.send_pat(name, target))
            if kind == 'voice' and self.media_allowed(identifier):
                outcome = {}
                if self.send_voice_reply(text, name, target, cancelled=lambda: not self.media_allowed(identifier), outcome=outcome):
                    return SendResult('uncertain', 'voice_may_have_sent', True)
            if kind == 'sticker':
                if not self.media_allowed(identifier):
                    return False
                result = self.send_sticker(text, name, target, generation=identifier, job_id=identifier)
                if result['status'] == 'unconfirmed':
                    return SendResult('uncertain', 'sticker_may_have_sent', True)
                return result['status'] == 'confirmed'
            if kind in ('file', 'moment'):
                if not self.media_allowed(identifier):
                    return False
                if kind == 'file':
                    result = self.send_sticker(text, name, target, job_id=identifier,
                                               attachment_root=str(STATE / 'outbox'), attachment_validate=fingerprint)
                    status = result['status']
                    print('WEBRIGE: 文件发送回执 ' + status, flush=True)
                    if status == 'unconfirmed':
                        return SendResult('uncertain', 'file_unconfirmed', True)
                    if status != 'confirmed':
                        return SendResult('not_sent', result.get('reason', 'file_not_sent'))
                    return True
                else:
                    status = self.publish_moment(identifier, text)
                if status == 'unconfirmed':
                    return SendResult('uncertain', 'wechat_action_unconfirmed', True)
                return status == 'confirmed'
            if not self.media_allowed(identifier):
                return False
            db = self.db
            baseline = None
            try:
                identity = db_identity(db)
                baseline = watermark(db, target)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                pass
            outcome = _owned_reminder_send(self.send_text, (text, name, target), target, text)
            if outcome is False:
                result = last_result()
                if result and result.reason in ('uia_unavailable', 'uia_foreground_unavailable', 'uia_clipboard_unavailable',
                                                'uia_editor_focus_unavailable', 'uia_editor_changed'):
                    return result
            if baseline is not None and isinstance(outcome, SendResult) and outcome.may_have_sent:
                with self.send_lock:
                    proof = confirm_delivery(db, target, baseline, identity,
                                             lambda: self.db is db and self.media_allowed(identifier),
                                             timeout=4.0, text=text)
                if proof['status'] == 'confirmed':
                    return True
            return outcome

        def dispatch(item, text):
            context = DELIVERY_ID.set(item['id'])
            try:
                return send_item(item, text)
            finally:
                DELIVERY_ID.reset(context)

        def ack(item, ok, error, *, uncertain=False):
            return api.post('/api/reminders/ack', json={'id': item['id'], 'ok': ok, 'uncertain': uncertain, 'error': error})

        runner = ReminderRunner(fetch=lambda: api.get('/api/reminders/due'), send=dispatch, ack=ack, log=bridge.log)

        def run_deliveries():
            from uiautomation import UIAutomationInitializerInThread

            with UIAutomationInitializerInThread():
                runner.run()

        threading.Thread(target=run_deliveries, daemon=True, name='webrige-delivery').start()
        return runner


if __name__ == '__main__':
    def watch_stop():
        flag = os.environ.get('WEBRIGE_STOP_FILE')
        if flag:
            while not Path(flag).exists():
                time.sleep(0.15)
            _thread.interrupt_main()

    threading.Thread(target=watch_stop, daemon=True).start()
    print('WEBRIGE: 正在检测微信桌面客户端。', flush=True)
    try:
        raise SystemExit(WebrigeBridge().start() or 0)
    except KeyboardInterrupt:
        pass
