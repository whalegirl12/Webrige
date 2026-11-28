# -*- coding: utf-8 -*-
r"""微信 4.2.0.53 图片密钥种子适配（外部兼容层，不改 vendor/wechatauto）。

现象（2026-11-28 本机实测）
    4.2.0 之后收到图片一律「识别失败：本地图片解不开，界面兜底也没取到」。
    桥接日志：
        图片密钥：cfgDword 不可用（只能扫微信进程内存；密钥缓存没有）
        图片密钥扫描超过 8 秒还没结束，这张图先跳过
    原因不是权限：OpenProcess / ReadProcessMemory 全部成功（三份带 Weixin.dll
    的进程都可读，全量 3.6GB 扫完 0 次读失败，桥接也不是管理员）。真正原因是
    随包 wechatauto 1.2.10 仍用旧的 global_config 地标 + 0x138 指针链取
    cfgDword —— 微信 4.2.0.53 换掉了这条链，取出来的 cfg 指针是 0 /
    0x100000001，于是永远「cfgDword 不可用」；以前能识别，靠的是 %TEMP% 里
    遗留的 image_keys.json（某次成功扫描的缓存），TEMP 被清理之后就再没有一条
    路能拿到图片 AES 密钥（32 位 ASCII 内存穷举在本机 4.2.0.53 上也扫不到）。

做法
    照上游 wechatauto-replica 1.3.0 的 4.2.0.53 适配（extract_image_key_seed），
    在桥接侧实现同一条被动只读链：

        mgr      = *(weixin.dll + 0xBB6B788)
        account  = *(mgr + 0x68)
        cfgDword = *(account + 0x40)
        digest   = XOR(*(account + 0x2B8 掩码串), movabs 材料)   # 32 位十六进制

    图片 AES 密钥 = MD5(str(cfgDword) + wxid)[:16]，也可以用 digest 前 16 位。
    两条候选都拿真实 .dat 首块做 AES-ECB 反测，验证通过才采用；微信版本对不上
    时只会静默退回原来的扫描 / 界面兜底，不会用错密钥解出坏图。

    验证过的密钥另外存一份到 %LOCALAPPDATA%\WhaleGirl\image-keys\（可用环境
    变量 WHALEGIRL_IMAGE_KEYS_DIR 覆盖），不再只放 %TEMP% —— 否则一次磁盘清理
    就又回到「只能扫内存」。缓存用与 vendor keys.json 相同的 DPAPI（当前 Windows
    用户）加密，同样要过反测，换号或过期会自动重取。

用法
    from image_key_compat import install_image_key_seed
    install_image_key_seed(self.db, dl, log=G.log)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import time

# 4.2.0.53：管理器单例槽 RVA（版本敏感；取不到就走老链 / 原逻辑）
MGR_SINGLETON_RVA = 0xBB6B788
# account 对象里的字段偏移（与上游 1.3.0 一致）
ACCOUNT_CFG_DWORD_OFF = 0x40
ACCOUNT_DIGEST_OFF = 0x2B8
MGR_ACCOUNT_OFF = 0x68

PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
CACHE_VERSION = 1
CACHE_ENV = "WHALEGIRL_IMAGE_KEYS_DIR"
_HEX32 = re.compile(r"[0-9a-f]{32}")


def _say(log, *parts):
    if callable(log):
        try:
            log(''.join(str(p) for p in parts))
        except Exception:
            pass


def keys_dir():
    """密钥缓存目录：优先环境变量，否则 %LOCALAPPDATA%\\WhaleGirl\\image-keys。"""
    env = os.environ.get(CACHE_ENV)
    if env:
        return env
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    return os.path.join(base, 'WhaleGirl', 'image-keys')


def _cache_path(account):
    safe = re.sub(r'[^0-9A-Za-z_.-]', '_', str(account or 'unknown')) or 'unknown'
    return os.path.join(keys_dir(), safe + '.json')


def _protect(payload):
    """复用 vendor 的 DPAPI 封装（没有 pywin32 时退回明文，不新增失败模式）。"""
    try:
        from wechatauto.db import _protect_key_cache
        return _protect_key_cache(payload)
    except Exception:
        return payload


def _unprotect(raw):
    try:
        from wechatauto.db import _unprotect_key_cache
        return _unprotect_key_cache(raw)
    except Exception:
        return raw


def load_cached(account):
    try:
        with open(_cache_path(account), 'rb') as f:
            raw = f.read()
        data = json.loads(_unprotect(raw).decode('utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('version') != CACHE_VERSION:
        return None
    aes = str(data.get('aes') or '')
    if not re.fullmatch(r'[0-9a-f]{16}', aes):
        return None
    return data


def _save_cached(account, aes, cfg_dword, digest):
    data = {
        'version': CACHE_VERSION,
        'account': str(account or ''),
        'aes': aes,
        'cfg_dword': int(cfg_dword) if cfg_dword else None,
        'digest': digest,
        'saved_at': int(time.time()),
    }
    path = _cache_path(account)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        blob = _protect(json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8'))
        with open(tmp, 'wb') as f:
            f.write(blob)
        os.replace(tmp, path)
    except OSError:
        return None
    return path


def _probe_ct(db):
    """取一张 V2 图片的密文首块当反测试样（没有就返回空）。"""
    import glob
    base = os.path.join(str(getattr(db, 'account_dir', '') or ''), 'msg', 'attach')
    hits = glob.glob(os.path.join(base, '*', '*', 'Img', '*.dat'))
    for path in hits:
        try:
            with open(path, 'rb') as f:
                head = f.read(32)
        except OSError:
            continue
        if head[:6] == b'\x07\x08\x56\x32\x08\x07' and len(head) >= 31:
            return head[15:31]
    return b''


def _valid(aes_key, probe):
    """用密文首块反测：AES-ECB 解开后必须是图片魔数。"""
    if not aes_key or not probe:
        return False
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(str(aes_key).encode()), modes.ECB()).decryptor()
        out = dec.update(probe) + dec.finalize()
    except Exception:
        return False
    return (
        out[:3] == b'\xff\xd8\xff'
        or out[:4] in (b'\x89PNG', b'GIF8', b'RIFF', b'wxgf')
    )


def _derive(cfg_dword, wxid):
    return hashlib.md5(('%d' % cfg_dword + str(wxid or '')).encode('utf-8')).hexdigest()[:16]


def _seed_from_pid(wa_db, pid, xor_by_dll):
    """按 4.2.0.53 的新链读 (cfgDword, digestHex32|None)；读不到返回 None。"""
    import ctypes
    k32 = wa_db._k32
    mod = wa_db._find_weixin_module(pid)
    if not mod:
        return None
    base, _size, dll_path = mod
    if not base:
        return None
    h = k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, int(pid))
    if not h:
        return None
    try:
        def read(addr, n):
            buf = ctypes.create_string_buffer(n)
            br = ctypes.c_size_t(0)
            ok = k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(br))
            if ok and br.value == n:
                return buf.raw[:n]
            return None

        def read_q(addr):
            raw = read(addr, 8)
            return struct.unpack('<Q', raw)[0] if raw else None

        mgr = read_q(base + MGR_SINGLETON_RVA)
        if not mgr or not (0x10000 < mgr < 0x7FFFFFFFFFFF):
            return None
        account = read_q(mgr + MGR_ACCOUNT_OFF)
        if not account or not (0x10000 < account < 0x7FFFFFFFFFFF):
            return None
        n_val = read_q(account + ACCOUNT_CFG_DWORD_OFF)
        cfg_dword = n_val if (n_val is not None and 0 < n_val < 0xFFFFFFFF) else None

        digest = None
        sb = read(account + ACCOUNT_DIGEST_OFF, 48)
        if sb:
            sptr = struct.unpack_from('<Q', sb, 0)[0]
            slen = struct.unpack_from('<Q', sb, 16)[0]
            if sptr and 0 < slen <= 256:
                masked = read(sptr, min(slen, 64))
                if masked:
                    if dll_path not in xor_by_dll:
                        try:
                            xor_by_dll[dll_path] = wa_db._extract_movabs_xor_key(dll_path)
                        except Exception:
                            xor_by_dll[dll_path] = None
                    mat = xor_by_dll.get(dll_path)
                    if mat:
                        text = bytes(b ^ mat[i % 32] for i, b in enumerate(masked)).decode('ascii', 'replace')
                        if _HEX32.fullmatch(text):
                            digest = text
        if cfg_dword is None and not digest:
            return None
        return cfg_dword, digest
    except Exception:
        return None
    finally:
        try:
            k32.CloseHandle(h)
        except Exception:
            pass


def _discover(db, probe, log=None):
    """遍历微信进程找一组能反测通过的 (aes, cfgDword, digest)。"""
    try:
        import wechatauto.db as wa_db
    except Exception as e:
        _say(log, '图片密钥：拿不到 wechatauto.db（', repr(e), '）')
        return None
    wxid = str(getattr(db, 'wxid', '') or '')
    if not wxid:
        _say(log, '图片密钥：账号 wxid 为空，跳过种子适配')
        return None
    try:
        pids = db._find_weixin_pids() if callable(getattr(db, '_find_weixin_pids', None)) else []
    except Exception:
        pids = []
    if not pids:
        _say(log, '图片密钥：没找到 Weixin.exe 进程')
        return None
    xor_by_dll = {}
    seen = set()
    for pid in pids:
        seed = _seed_from_pid(wa_db, pid, xor_by_dll)
        if not seed:
            continue
        cfg_dword, digest = seed
        candidates = []
        if digest:
            candidates.append((digest[:16], 'digest'))
        if cfg_dword:
            candidates.append((_derive(cfg_dword, wxid), 'derive'))
        for aes, source in candidates:
            if aes in seen:
                continue
            seen.add(aes)
            if _valid(aes, probe):
                _say(log, '图片密钥：微信进程 pid=%s 种子命中（来源=%s，cfgDword=%s）'
                     % (pid, source, cfg_dword))
                return {'aes': aes, 'cfg_dword': cfg_dword, 'digest': digest,
                        'source': source, 'pid': int(pid)}
    return None


def _inject(db, downloader, aes, cfg_dword):
    """把密钥塞进 db / downloader（1.2.10 的 _derive_cfg_key 只认 cfg_dword）。"""
    if cfg_dword:
        try:
            db.cfg_dword = int(cfg_dword)
        except Exception:
            pass
    if downloader is not None:
        try:
            if cfg_dword:
                downloader._cfg_dword = int(cfg_dword)
        except Exception:
            pass
        try:
            downloader._image_key = aes
        except Exception:
            pass


def install_image_key_seed(db, downloader=None, log=None):
    """取到并注入图片密钥。返回 {ok, source, aes}（日志里不出现密钥内容）。"""
    result = {'ok': False, 'source': 'none', 'aes': ''}
    try:
        probe = _probe_ct(db)
        if not probe:
            _say(log, '图片密钥：账号目录里还没有可用的 V2 图片样本，暂时跳过种子适配')
            return result
        account = str(getattr(db, 'account', '') or '')
        wxid = str(getattr(db, 'wxid', '') or '')

        def usable_cfg(cfg):
            # cfgDword 只负责 XOR 尾部；它和 AES 密钥不同源时必须自己再验一次，
            # 否则会把错的 XOR 塞进去，解出来的图尾部是坏的。
            return cfg if (cfg and _valid(_derive(cfg, wxid), probe)) else None

        cached = load_cached(account)
        if cached and _valid(cached.get('aes'), probe):
            _inject(db, downloader, cached['aes'], usable_cfg(cached.get('cfg_dword')))
            result.update(ok=True, source='cache', aes=cached['aes'])
            _say(log, '图片密钥：用稳定缓存（%s）' % _cache_path(account))
            return result
        found = _discover(db, probe, log=log)
        if not found:
            _say(log, '图片密钥：4.2.0.53 种子链没取到可验证的密钥（会退回内存扫描 / 界面兜底）')
            return result
        cfg = usable_cfg(found.get('cfg_dword'))
        path = _save_cached(account, found['aes'], cfg, found.get('digest'))
        _inject(db, downloader, found['aes'], cfg)
        result.update(ok=True, source=found['source'], aes=found['aes'])
        _say(log, '图片密钥：已启用离线派生（来源=%s），缓存=%s'
             % (found['source'], path or '（写入失败，本次仍可用）'))
        return result
    except Exception as e:
        _say(log, '图片密钥：种子适配异常（不影响其它识别）：', repr(e))
        return result


def note(db, result=None):
    """一句人话，给 receiver_mixin 的日志用。"""
    if result and result.get('ok'):
        return 'cfgDword 可用（离线派生，来源=%s）' % result.get('source')
    return 'cfgDword 不可用（会退回内存扫描 / 界面兜底）'
