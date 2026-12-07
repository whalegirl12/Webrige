# -*- coding: utf-8 -*-
"""Bridge runtime mixin: AccountMixin."""
import re

import engine as G

# 微信内部 id / 群 id：会话列表和搜索框都不认这种写法（搜索框只认昵称、备注、微信号），
# 拿它当关键词只会白跑十几秒再失败 —— 2026-11-08 21:35 的卡死就是这么来的。
_RAW_CHAT_ID_RE = re.compile(r'^(?:wxid_[A-Za-z0-9_-]+|[A-Za-z0-9_-]+@chatroom)$', re.I)
# 账号目录名比真 wxid 多一段 4 位哈希（wxid_xxx_c248），两者指同一个账号。
_ACCOUNT_HASH_RE = re.compile(r'_[0-9a-f]{4}$', re.I)


def is_raw_chat_id(text):
    """这串是不是微信内部 id（wxid_xxx / xxx@chatroom），而不是能搜索的昵称。"""
    return bool(_RAW_CHAT_ID_RE.match(str(text or '').strip()))


def same_account(a, b):
    """两种写法是不是同一个账号：账号目录名带哈希，真 wxid 不带。"""
    sa, sb = str(a or '').strip(), str(b or '').strip()
    if not sa or not sb:
        return False
    if sa.lower() == sb.lower():
        return True
    # 只剥账号目录那段 4 位十六进制哈希；wechat_db.account_wxid 用的是 \w{4}，
    # 会把以 _test / _abcd 结尾的真 wxid 也截掉，这里不能照抄。
    return _ACCOUNT_HASH_RE.sub('', sa).lower() == _ACCOUNT_HASH_RE.sub('', sb).lower()


class AccountMixin:

    def _open_db_with_timeout(self, timeout=90):
        box = {}

        def _work():
            try:
                box['db'] = self.WeChatDB(db_dir=self.db_dir, account=self.acct or None) if self.db_dir else self.WeChatDB(account=self.acct or None)
            except BaseException as exc:
                box['err'] = exc
        th = G.threading.Thread(target=_work, name='open-db', daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            box['timeout'] = True
        return box

    def _heal_accounts_cache(self):
        try:
            path = G.os.path.join(G.ROOT, 'data', 'accounts.json')
            stale = True
            if G.os.path.exists(path):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        old = G.json.load(f)
                    stale = not (str(old.get('dbDir') or '').strip() and old.get('accounts'))
                except Exception:
                    stale = True
            if stale:
                G.write_accounts_cache(self.db.db_dir or self.db_dir, self.db.account, self._self_nick)
        except Exception as e:
            G.log('账号缓存检查失败（不影响收发）：', repr(e))

    def is_self_chat(self, username):
        """这个会话是不是「机器人自己」。微信里没有「和自己聊天」这一项，
        搜自己的 wxid 永远搜不到，所以只能落到文件传输助手。"""
        me = str(getattr(self, 'me', '') or getattr(self, 'self_wxid', '') or '').strip()
        return bool(me) and same_account(username, me)

    def ui_chat_name(self, username, shown=''):
        """给 UI 用的会话名：昵称 / 备注优先，绝不把 wxid / 群 id 丢给会话列表和搜索框。

        `display_name` 读不到昵称时会退回 username（也就是 wxid），那条路只适合
        数据库查询，不能拿去 open_chat —— 微信不认，搜一次十几秒，连试几次
        整个发送锁就被占住，表现就是「桥接卡死」。这里读不到就返回空，
        让调用方放弃这次发送。
        """
        uname = str(username or '').strip()
        shown = str(shown or '').strip()
        if uname.lower() == 'filehelper' or shown.lower() == 'filehelper':
            return '文件传输助手'
        if shown and not is_raw_chat_id(shown):
            return shown
        if not uname:
            return ''
        try:
            nm = str(self.display_name(uname) or '').strip()
        except Exception:
            nm = ''
        if nm and nm != uname and not is_raw_chat_id(nm):
            return nm
        return ''

    def display_name(self, username):
        if username in self.name_cache:
            return self.name_cache[username]
        name = ''
        ok = False
        try:
            if username.endswith('@chatroom'):
                # 上游 group_id_to_name 只读群 nick_name，空值会退回内部 ID。
                # get_nickname 按精确 username 读取本地备注，群和联系人都适用。
                try:
                    name = str(self.db.get_nickname(username) or '').strip()
                except Exception:
                    pass
                if not name or is_raw_chat_id(name):
                    name = str(self.db.group_id_to_name(username) or '').strip()
                # last_sender 属于群成员，不能拿它打开群，否则可能发到私聊。
            else:
                name = self.db.get_nickname(username) or ''
            ok = True
        except Exception:
            name = ''
        name = name or username
        if ok and name != username:
            self.name_cache[username] = name
        return name

    def aliases_for(self, username, shown=''):
        """会话列表里那一行可能叫什么（微信里没命名的群，显示的是成员名）。

        实测：群 00000000000@chatroom 在数据库里 nick_name 是空的，会话列表里显示
        「成员甲、成员乙『示例群』」—— 按群名/open_chat 都匹配不上，所以这里把
        「成员名用、连起来」也当候选名。
        """
        key = (username or '', shown or '')
        if key in self.alias_cache:
            return self.alias_cache[key]
        out = []
        partial = False
        if shown and shown != username and (not str(shown).endswith('@chatroom')):
            out.append(shown)
        if username and str(username).endswith('@chatroom'):
            try:
                nm = str(self.db.group_id_to_name(username) or '').strip()
            except Exception:
                nm = ''
                partial = True
            if nm and nm != username:
                out.append(nm)
            try:
                nicks = []
                for m in self.db.get_group_members(username) or []:
                    if m.get('username') == self.me:
                        continue
                    n = (m.get('remark') or '').strip() or (m.get('nick_name') or '').strip()
                    if n:
                        nicks.append(n)
                if nicks:
                    out.append('、'.join(nicks))
            except Exception:
                partial = True
        if not out:
            out.append(shown or username)
        # wxid / 群 id 在微信里搜不到；装进候选里只会让 open_chat 白搜一轮。
        out = [x for x in dict.fromkeys(out) if x and not is_raw_chat_id(x)]
        if not partial and out:
            self.alias_cache[key] = out
        return out

    @staticmethod
    def _account_locked(fn):
        """把账号窗口绑定函数整体罩进 account_lock（见上面注释）。

        包装器必须从**调用现场**取实例（inst），不能闭包捕获 self：
        这里是在类体里调用的，那时根本没有实例；以前写成
        `_account_locked(None, ...)` + 闭包 self，结果每次调用都在
        `with self.account_lock` 抛 AttributeError('NoneType' object has no attribute 'account_lock')，
        择窗永远失败、桥接一直卡在「等待微信主窗可用」。
        """

        def _wrap(inst, *args, **kwargs):
            with inst.account_lock:
                return fn(inst, *args, **kwargs)
        _wrap.__name__ = fn.__name__
        return _wrap

    def _compat_mod(self):
        return G.sys.modules.get('uia_compat')

    def _account_recent_names(self, limit=12):
        """这个账号最近的会话名（用来和窗口里看得见的会话行做比对）。"""
        want = []
        try:
            rows = self.db.get_sessions(limit=limit) or []
        except Exception as e:
            G.log('账号窗口：读会话列表失败：', repr(e))
            return want
        for s in rows:
            u = s.get('username') or ''
            try:
                nm = self.display_name(u)
            except Exception:
                nm = ''
            if nm and nm != u:
                want.append(nm)
        return want

    def _window_account_matches(self, pid):
        """用进程打开的数据库文件识别账号，窗口隐藏或 UIA 未就绪也能查。"""
        import psutil
        from pathlib import Path
        account_dir = getattr(self.db, 'account_dir', '')
        if not account_dir:
            return None
        try:
            opened = psutil.Process(pid).open_files()
        except (psutil.Error, OSError):
            return None
        owners = set()
        for item in opened:
            parents = Path(item.path).parents
            for directory in parents:
                if directory.name.lower() == 'db_storage':
                    owners.add(G.os.path.normcase(G.os.path.normpath(directory.parent)))
                    break
        if not owners:
            return None
        return owners == {G.os.path.normcase(G.os.path.normpath(account_dir))}

    def _logged_in_account_dirs(self):
        """本机真的登录着的微信账号目录（按进程打开的 db_storage 反查）。

        为什么不看窗口：微信 4.x 是"多进程 + 一个登录页窗口"，没登录的号也会留一个
        标题叫「微信」的 Qt 窗口。只看窗口会把它当成主窗，然后一直报「读不到会话列表」。
        进程打开的文件骗不了人：登录了才会有 db_storage 句柄。
        """
        import psutil
        from pathlib import Path
        out = set()
        for proc in psutil.process_iter(['pid', 'name']):
            try:
                if (proc.info.get('name') or '').lower() not in ('weixin.exe', 'wechat.exe'):
                    continue
                for item in proc.open_files():
                    for directory in Path(item.path).parents:
                        if directory.name.lower() == 'db_storage':
                            out.add(directory.parent.name)
                            break
            except (psutil.Error, OSError):
                continue
        return out

    def _account_label(self, account):
        """账号目录 → 给人看的「昵称(wxid)」；读不到昵称就退回 wxid。"""
        account = str(account or '')
        if not account:
            return '（未指定）'
        nick = ''
        try:
            path = G.os.path.join(G.ROOT, 'data', 'accounts.json')
            with open(path, 'r', encoding='utf-8') as f:
                rows = (G.json.load(f) or {}).get('accounts') or []
            for row in rows:
                if str(row.get('account') or '') == account and row.get('nick'):
                    nick = str(row['nick']).strip()
                    break
        except Exception:
            nick = ''
        parts = account.split('_')
        wxid = '_'.join(parts[:2]) if len(parts) >= 2 else account
        return '%s(%s)' % (nick, wxid) if nick else wxid

    def _explain_unverified(self, fallback):
        """把「账号未确认」翻译成用户能照着做的一句话。

        原来无论哪种原因都只说「未确认 / 请打开已选账号的主窗口」，而最常见的其实是
        "配置里选的号没登录，微信现在登着另一个号"——点窗口、刷新都救不了，用户只能猜。
        """
        selected = str(getattr(self.db, 'account', '') or '')
        if not selected:
            return fallback
        try:
            logged = self._logged_in_account_dirs()
        except Exception:
            return fallback
        if selected in logged:
            return fallback
        others = [self._account_label(a) for a in sorted(logged)]
        if others:
            return ('已选账号 %s 没登录；当前微信登录的是 %s。请登录这个号，'
                    '或在「微信桥接 → 账号」里改用当前登录的号' % (
                        self._account_label(selected), '、'.join(others)))
        return '未能确认已选账号 %s 的登录窗口。请确认该账号已登录并打开主窗口（%s）' % (
            self._account_label(selected), fallback)


    def _probe_wechat_windows(self):
        """先识别进程账号归属，再按需读取会话行。"""
        import win32gui
        import win32process
        from wechatauto.uia_driver import WeChatUIA
        selected = bool(getattr(self, 'acct', ''))
        if not selected:
            self.ensure_uia_ready()
        probe = WeChatUIA()
        if self.foreground_is_moments():
            # 切换朋友圈不代表账号失效，不在此时物化隐藏主窗的控件树。
            return probe, [], []
        if getattr(G, 'WEBRIGE_NATIVE_UIA', False) and selected:
            candidates = [window['hwnd'] for window in G.uia_boot._iter_windows()
                          if window.get('process_name') == 'weixin.exe']
            matched = [(hwnd, pid) for hwnd, pid in G.uia_boot.account_window_candidates(win32gui, win32process, candidates)
                       if pid and self._window_account_matches(pid) is True]
            return probe, [], matched
        out = []
        try:
            hwnds = list(probe._wechat_hwnds() or ())
        except Exception:
            hwnds = []
        # 朋友圈页面可能把主窗藏起来（或只剩 mmui::SNSWindow），
        # _wechat_hwnds 只看可见主窗时会一个都扫不到。只有在一个候选都没有时
        # 才补隐藏主窗，避免把另一个号的隐藏窗混进来造成“多候选无法确认”。
        if not hwnds:
            fallback = self.find_weixin_hwnd()
            if fallback:
                hwnds.append(fallback)
                G.log('账号窗口：补入后台/隐藏主窗 hwnd=%s（朋友圈页面常见）' % fallback)
        pinned = int(self.ACCOUNT.get('hwnd') or 0) if self.ACCOUNT.get('verified') else 0
        if pinned:
            try:
                _ppid = int(win32process.GetWindowThreadProcessId(pinned)[1] or 0)
                if not (win32gui.IsWindow(pinned) and _ppid and probe._weixin_dll_module(_ppid)):
                    G.log('账号窗口：锁定的 hwnd=%s 已失效，重新认窗口' % pinned)
                    self.ACCOUNT.update(hwnd=0, verified=False)
                    pinned = 0
            except Exception:
                self.ACCOUNT.update(hwnd=0, verified=False)
                pinned = 0
        unknown = []
        matched = []
        ownership = {}
        for h, _cpid in G.uia_boot.account_window_candidates(win32gui, win32process, hwnds):
            if pinned and h != pinned:
                continue
            try:
                if not _cpid or not probe._weixin_dll_module(_cpid):
                    continue
            except Exception:
                continue
            if selected:
                if _cpid not in ownership:
                    ownership[_cpid] = self._window_account_matches(_cpid)
                if ownership[_cpid] is True:
                    matched.append((h, _cpid))
                if ownership[_cpid] is not None:
                    continue
            unknown.append(h)
        if matched:
            return probe, [], matched
        if getattr(G, 'WEBRIGE_REQUIRE_WINDOW_OWNERSHIP', False):
            return probe, [], []
        for h in unknown:
            # 文件句柄证据缺失时，先物化这个候选的控件树，再核对会话。
            # 等账号先确认才物化会让两条识别路径互相等待；已知错号已在上面排除。
            try:
                probe._hot_activate_accessibility(h)
            except Exception as exc:
                G.log('账号窗口：候选 UIA 物化失败 type=%s hwnd=%s' % (type(exc).__name__, h))
            c = None
            rows = []
            for _try in range(2):
                try:
                    c = probe._anchor(h)
                except Exception:
                    c = None
                rows = []
                if c is not None and hasattr(probe, '_session_rows_of'):
                    try:
                        rows = [nm for nm, _ctl in probe._session_rows_of(c)]
                    except Exception:
                        rows = []
                if rows:
                    break
                G.time.sleep(0.4)
            # 登录页不是主窗：它永远没有会话列表，也不属于任何已登录账号。
            # 以前把它算成「唯一主窗」，于是日志只说「读不到会话列表」，
            # 界面一直「账号未确认」，用户点窗口、刷新都没用。
            try:
                _lpid = int(win32process.GetWindowThreadProcessId(h)[1] or 0)
            except Exception:
                _lpid = 0
            owns = self._window_account_matches(_lpid) if (_lpid and selected) else None
            if (c is not None and not rows and owns is not True
                    and str(getattr(c, 'ClassName', '') or '').endswith('LoginWindow')):
                G.log('账号窗口：hwnd=%s 停在登录页（这个号没登录），跳过' % h)
                continue
            out.append((h, c, rows))
        return probe, out, matched

    def bind_gui_window(self, g):
        """把 WeChatGUI 的坐标/OCR 目标也对齐到锁定的账号窗口。"""
        if g is None:
            return g
        if self.ACCOUNT.get('hwnd'):
            try:
                g.use_window(self.ACCOUNT['hwnd'])
            except Exception:
                pass
        return g

    def new_window_driver(self):
        hwnd = int(self.ACCOUNT.get('hwnd') or 0) if self.ACCOUNT.get('verified') else 0
        if hwnd:
            return self.WeChatGUI(hwnd=hwnd)
        if getattr(self, 'acct', ''):
            raise RuntimeError('尚未确认已选微信账号的窗口')
        return self.WeChatGUI()

    def selected_window_ready(self):
        if not getattr(self, 'acct', ''):
            return True
        with self.account_lock:
            current = str(getattr(self.db, 'account', '') or '')
            if self.configured_account_dir() not in ('', current):
                return False
            return self.ensure_account_window()

    def rebind_uia(self, hwnd, engine=None):
        """把 UIA 引擎 + uia_compat 的钉窗 + GUI 目标全部对齐到 hwnd。"""
        hwnd = int(hwnd or 0)
        if not hwnd:
            return False
        m = self._compat_mod()
        if m is not None:
            try:
                m.pin_window(hwnd)
            except Exception:
                pass
        targets = []
        if engine is not None:
            targets.append(engine)
        try:
            if self.UIA_CACHE.get('u') is not None:
                targets.append(self.UIA_CACHE['u'])
        except Exception:
            pass
        for u in targets:
            try:
                u._pinned_hwnd = hwnd
                u._win = u._anchor(hwnd) or u._win
            except Exception:
                pass
        try:
            if self.gui is not None:
                self.gui.use_window(hwnd)
        except Exception:
            pass
        return True

    def pick_account_window(self, force=False, quiet=False):
        """确认哪个微信窗口是 config/启动器指定的账号，并钉死它。"""
        if self.foreground_is_moments():
            return bool(self.ACCOUNT.get('verified'))
        if self.ACCOUNT['verified'] and (not force):
            return True
        if G.WINDOW_HWND:
            try:
                import win32gui
                import win32process
                if win32gui.IsWindow(G.WINDOW_HWND):
                    pid = win32process.GetWindowThreadProcessId(G.WINDOW_HWND)[1]
                    # 自动选号时也要证明窗口确实持有当前账号的数据库；
                    # 否则库是 A 号、windowHwnd 指向 B 号会把发送串到 B。
                    if self._window_account_matches(pid) is True:
                        self.ACCOUNT.update(hwnd=G.WINDOW_HWND, pid=pid, verified=True, label='hwnd=%s（配置）' % G.WINDOW_HWND, why='config.wechat.windowHwnd')
                        self.rebind_uia(G.WINDOW_HWND)
                        if not quiet:
                            G.log('账号窗口：按 config 的 wechat.windowHwnd=%s 直接锁定' % G.WINDOW_HWND)
                        return True
            except Exception:
                pass
        probe, cands, matched = self._probe_wechat_windows()
        if matched:
            # 微信 4.2 会在同一个进程里再挂一个明显更小的隐藏 Qt 窗；先按面积
            # 去掉辅助窗，避免把「一大一小」误判成两个账号候选。跨进程不合并。
            try:
                prefer = getattr(G.uia_boot, 'prefer_main_windows', None)
                if callable(prefer):
                    narrowed = prefer(matched)
                    if narrowed and narrowed != matched:
                        G.log('账号窗口：同进程辅助窗已过滤 %d → %d' % (len(matched), len(narrowed)))
                        matched = narrowed
            except Exception as e:
                G.log('账号窗口：辅助窗过滤失败：', repr(e))
            h, pid = matched[0]
            if len(matched) > 1:
                resolved, evidence = G.uia_boot.resolve_account_windows(matched)
                G.log('账号窗口：同账号候选 %d，择窗=%r，证据=%r' % (len(matched), resolved, evidence))
                if resolved is not None:
                    h, pid = resolved
                else:
                    self.ACCOUNT.update(verified=False, hwnd=0, why='所选账号有多个候选窗口，未能确认聊天主窗')
                    return False
            self.ACCOUNT.update(hwnd=h, pid=pid, verified=True, label='hwnd=%s' % h, why='微信进程持有该账号数据库')
            self.rebind_uia(h)
            G.log('账号窗口：按数据库归属锁定 hwnd=%s' % h)
            return True
        if not cands:
            self.ACCOUNT.update(verified=False, hwnd=0, why=self._explain_unverified('没扫到微信主窗'))
            return False
        if len(cands) == 1 and not getattr(self, 'acct', ''):
            h, _c, _rows = cands[0]
            why = '已锁定窗口' if int(self.ACCOUNT.get('hwnd') or 0) == h else '本机只登了一个号'
            self.ACCOUNT.update(hwnd=h, verified=True, label='hwnd=%s' % h, why=why)
            m = self._compat_mod()
            if m is not None:
                try:
                    m.pin_window(h)
                except Exception:
                    pass
            if not quiet:
                G.log('账号窗口：只有一个微信主窗（hwnd=%s），直接用它' % h)
            return True
        want = self._account_recent_names()
        G.log('账号窗口：本机有 %d 个微信主窗，按账号 %s 的最近会话认窗口：%s' % (len(cands), G.safe_id(self.db.account), ' / '.join(G.safe_name(x) for x in want[:6]) or '（空）'))
        for h, _c, rows in cands:
            G.log('   hwnd=%s 可见 %d 行：%s' % (h, len(rows), ' | '.join(G.safe_name(x) for x in rows[:6]) or '（读不到会话列表）'))
        score_fn = getattr(probe, '_row_score', None)
        scored = []
        for h, c, rows in cands:
            if not rows:
                continue
            hits = []
            for i, nm in enumerate(want):
                for r in rows:
                    if score_fn is not None:
                        try:
                            if score_fn(r, [nm]) == 0:
                                hits.append(i)
                                break
                        except Exception:
                            continue
                    elif r.strip() == str(nm).strip():
                        hits.append(i)
                        break
            scored.append((bool(hits and hits[0] == 0), len(hits), h, c, rows))
        if not scored:
            self.ACCOUNT.update(verified=False, hwnd=0, why=self._explain_unverified('每个微信窗口都读不到会话列表'))
            return False
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        newest_ok, nhit, h, _c, rows = scored[0]
        if sum((1 for candidate in scored if candidate[:2] == scored[0][:2])) != 1:
            self.ACCOUNT.update(verified=False, hwnd=0, why='多个微信窗口的账号证据相同，不能唯一确认')
            return False
        if len(cands) == 1 and nhit < 2:
            self.ACCOUNT.update(verified=False, hwnd=0, why=self._explain_unverified('单个可见窗口缺少所选账号的会话证据'))
            return False
        if not newest_ok:
            best_hits = scored[0][1]
            tied = [x for x in scored if x[1] == best_hits]
            if best_hits < 2 or len(tied) > 1:
                self.ACCOUNT.update(verified=False, hwnd=0, why=self._explain_unverified('没有一个窗口对得上账号 %s 的最近会话' % G.safe_id(self.db.account)))
                return False
        self.ACCOUNT.update(hwnd=h, verified=True, label='hwnd=%s' % h, why='命中最近会话 %d 条' % nhit)
        m = self._compat_mod()
        if m is not None:
            try:
                m.pin_window(h)
            except Exception as e:
                G.log('账号窗口：pin_window 失败：', repr(e))
        G.log('账号窗口：锁定 hwnd=%s（%d 个窗口里对上 %d 条最近会话%s）' % (h, len(scored), nhit, '，最新一条也在' if newest_ok else ''))
        return True

    # 生产环境给择窗/rebind 全程加 account_lock；测试单函数抽取仍用原函数。
    pick_account_window = _account_locked(pick_account_window)

    def ensure_account_window(self, engine=None):
        """发送前确认「锁定的微信窗口」还活着；微信重启/换号后自动重认。

        不这么做的话：微信重开一次，hwnd 变了，而 ACCOUNT["verified"] 还是 True，
        于是每次发送都被「引擎窗口和锁定窗口不一致」拦下、连失败两次后会话被标死。
        """
        hw = int(self.ACCOUNT.get('hwnd') or 0)
        alive = False
        if hw:
            try:
                import win32gui
                import win32process
                alive = bool(win32gui.IsWindow(hw))
                bound_pid = self.ACCOUNT.get('pid')
                if alive and bound_pid:
                    alive = win32process.GetWindowThreadProcessId(hw)[1] == bound_pid
            except Exception:
                alive = False
        if self.ACCOUNT.get('verified') and alive:
            m = self._compat_mod()
            if m is not None:
                try:
                    if int(m.pinned_window() or 0) != hw:
                        self.rebind_uia(hw, engine)
                        G.log('账号窗口：UIA 钉窗和锁定窗口不一致，已钉回 hwnd=%s' % hw)
                except Exception:
                    pass
            return True
        if hw and (not alive):
            G.log('⚠️ 锁定的微信窗口 hwnd=%s 已经不在了（微信重启/换号），重新认账号…' % hw)
            self.ACCOUNT.update(hwnd=0, pid=0, verified=False, why='锁定窗口已失效')
        try:
            ok = self.pick_account_window(force=True, quiet=True)
        except Exception as e:
            G.log('重新认账号失败：', repr(e))
            return False
        if not ok:
            return False
        self.rebind_uia(self.ACCOUNT.get('hwnd'), engine)
        G.log('账号窗口已重新锁定 hwnd=%s（%s）' % (self.ACCOUNT.get('hwnd'), self.ACCOUNT.get('why') or ''))
        return True

    def configured_account_dir(self):
        """config.json 里现在钉的是哪个账号 → 真实账号目录（没钉返回空串）。"""
        try:
            mt = G.os.path.getmtime(G.CONFIG_PATH)
        except OSError:
            return ''
        c = self._pin_cache
        if mt != c['mtime']:
            c['mtime'] = mt
            c['wanted'] = str((G.read_config().get('wechat') or {}).get('account') or '').strip()
            c['dir'] = ''
        wanted = c['wanted']
        if not wanted:
            return ''
        current = str(getattr(self.db, 'account', '') or '')
        # 只认完全相同或「目录名去掉 4 位哈希 = 真 wxid」；不能用前缀，
        # 否则 wxid_ab 会把 wxid_abc 当成同一个号放行。
        if wanted == current or (wanted and current and G.account_wxid(wanted) == G.account_wxid(current)):
            return current
        if not c['dir']:
            try:
                c['dir'] = G.resolve_account_dir(self.db.db_dir or self.db_dir, wanted) or ''
            except Exception:
                c['dir'] = ''
        return c['dir']

    def account_send_allowed(self, where, engine=None):
        """统一的发送闸：认不出目标账号窗口、或窗口里的号不是配置指定的号，就不发。"""
        pinned = self.configured_account_dir()
        current = str(getattr(self.db, 'account', '') or '')
        if pinned and pinned != current:
            self.ACCOUNT['blockedAt'] = G.time.time()
            G.log_throttled('account-pin-mismatch', '⚠️ 不发送（%s）：config 里选的账号是 %s，但桥接现在连的是 %s。切号后桥接没重启成功，先从别的号发就露馅了 —— 重启桥接后再发。' % (where, G.safe_id(pinned), G.safe_id(current)), ttl=60)
            return False
        if self.ensure_account_window(engine):
            return True
        if G.ACCOUNT_GUARD or getattr(self, 'acct', ''):
            self.ACCOUNT['blockedAt'] = G.time.time()
            G.log('⚠️ 不发送（%s）：没能确认哪个微信窗口是账号 %s（%s）；现在可能同时登着别的号，乱发会从别人的号发出去。' % (where, G.safe_id(self.db.account), self.ACCOUNT['why'] or '未知'))
            return False
        return True

    def group_is_alive(self, chat_username):
        """被踢出群后，群会话还在，但发不出去；先查成员列表。"""
        if not str(chat_username).endswith('@chatroom'):
            return True
        try:
            members = self.db.get_group_members(chat_username) or []
            ids = {str(m.get('wxid') or m.get('username')) for m in members}
            return self.self_wxid in ids
        except Exception:
            return True

    def wechat_main_window_count(self):
        """当前登着几个微信账号 = 中文或英文主窗数量。

        现场问题：设置窗、独立聊天窗、群公告弹窗也都是 QWindowIcon，但标题
        分别是「设置」/ 联系人名 / 群公告。以前只按类名计数，把「设置」当成
        第二个账号，于是「本机只登了一个号」的机器被误判成多开，私聊表情包
        全被账号闸拒绝（日志：表情包跳过 / 账号信息不一致）。
        """
        try:
            import win32gui
            import win32process
            from wechatauto.uia_driver import WeChatUIA
            probe = WeChatUIA()
            hwnds = list(probe._wechat_hwnds() or ())
        except Exception:
            return None
        return len(G.uia_boot.account_window_candidates(win32gui, win32process, hwnds))

    def sticker_account_evidence_allowed(self):
        explicit_pin = bool(G.WINDOW_HWND and int(G.WINDOW_HWND) == int(self.ACCOUNT.get('hwnd') or 0))
        allowed = G.sticker_account_evidence_ok(configured_account=G.ACCOUNT_WANTED, db_account=getattr(self.db, 'account', ''), reason=self.ACCOUNT.get('why'), explicit_pin=explicit_pin, account_dirs=self.acct_dirs, visible_windows=self.wechat_main_window_count())
        if not allowed:
            G.log_throttled('sticker-account-ambiguous', '表情包跳过：当前微信窗口和账号信息不一致，或多个窗口无法区分。只登录一个号且数据库匹配时无需手选；多开时请在设置中选账号。', ttl=300)
        return allowed
