"""Discover WeChat account directories before a bridge session is started."""

import json
import os
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parent
BRIDGE = ROOT / 'bridge'
if not BRIDGE.is_dir():
    BRIDGE = ROOT / 'transport-source' / 'bridge'
sys.path.insert(0, str(BRIDGE))
from wechat_db import account_wxid, find_account_dirs, looks_like_db_root, normalize_db_root, resolve_db_dir


def account_directory(settings):
    value = settings.get('wechatAccount')
    if isinstance(value, str) and re.fullmatch(r'[^\\/:*?"<>|\x00-\x1f]{1,160}', value):
        return value if value not in {'.', '..'} and value == value.strip() else ''
    return ''


def running_accounts():
    import psutil

    result = set()
    for process in psutil.process_iter(['name']):
        try:
            if (process.info.get('name') or '').lower() not in {'weixin.exe', 'wechat.exe'}:
                continue
            for file in process.open_files():
                for parent in Path(file.path).parents:
                    if parent.name.lower() == 'db_storage':
                        result.add(parent.parent)
                        break
        except (OSError, psutil.Error):
            continue
    return result


def discover(settings, state, live=None):
    live = running_accounts() if live is None else live
    cached = {}
    cache_file = state / 'transport' / 'data' / 'accounts.json'
    try:
        cache = json.loads(cache_file.read_text(encoding='utf-8-sig'))
        cached = {item['account']: item.get('nick', '') for item in cache.get('accounts', [])}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        cache = {}
    configured = settings.get('wechatDirectory', '') or cache.get('dbDir', '')
    roots = {Path(normalize_db_root(str(path.parent))) for path in live}
    if isinstance(configured, str) and looks_like_db_root(configured):
        roots.add(Path(normalize_db_root(configured)))
    if not roots and (automatic := resolve_db_dir()):
        roots.add(Path(automatic))
    found = []
    live_keys = {os.path.normcase(os.path.realpath(path)) for path in live}
    for root in sorted(roots):
        for name in find_account_dirs(str(root)):
            profile = root / name
            if not (profile / 'db_storage').is_dir():
                continue
            found.append({'directory': str(root), 'account': name, 'id': account_wxid(name),
                          'name': cached.get(name, ''),
                          'live': os.path.normcase(os.path.realpath(profile)) in live_keys})
    result = {}
    for row in sorted(found, key=lambda item: (not item['live'], item['account'])):
        result.setdefault(row['account'], row)
    return list(result.values())
