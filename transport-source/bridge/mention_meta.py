# -*- coding: utf-8 -*-
"""读取微信消息 source 里的 ``atuserlist``，按 wxid 判断有没有 @ 自己。

文本匹配昵称最大的问题是「显示名会变」：账号昵称、群昵称、备注、空格、emoji。
微信自己的 @ 元数据里存的是 wxid，不受这些影响。vendor 的 ``get_messages``
没有把 ``source`` 带出来，但查询本身已经 SELECT 了这一列；这里用只读的兼容层
按 ``(会话, local_id, shard)`` 回读一条，不改 vendor 源码。

读不到、没有 atuserlist、或字段格式变化时返回 None，调用方继续用显示名兜底。
"""
from __future__ import annotations

import io
import re

import zstandard

_ATUSERS_RE = re.compile(r"<atuserlist(?:\s[^>]*)?>(.*?)</atuserlist>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_SPLIT_RE = re.compile(r"[,;\s]+")
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_MAX_SOURCE = 4 * 1024 * 1024


def _decode(source) -> str:
    if source is None:
        return ""
    if isinstance(source, str):
        return source if len(source) <= _MAX_SOURCE else ""
    if isinstance(source, (bytes, bytearray, memoryview)):
        raw = bytes(source)
        if len(raw) > _MAX_SOURCE:
            return ""
        if raw.startswith(_ZSTD_MAGIC):
            try:
                with zstandard.ZstdDecompressor(max_window_size=_MAX_SOURCE).stream_reader(io.BytesIO(raw)) as stream:
                    raw = stream.read(_MAX_SOURCE + 1)
            except zstandard.ZstdError:
                return ""
            if len(raw) > _MAX_SOURCE:
                return ""
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            encodings = ("utf-16",)
        elif raw[:2] in (b"<\x00", b" \x00", b"\r\x00", b"\n\x00", b"\t\x00"):
            encodings = ("utf-16-le",)
        elif raw[:2] in (b"\x00<", b"\x00 ", b"\x00\r", b"\x00\n", b"\x00\t"):
            encodings = ("utf-16-be",)
        else:
            encodings = ("utf-8-sig", "gb18030")
        for encoding in encodings:
            try:
                return raw.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                continue
    return str(source)


def at_usernames(source) -> list | None:
    """从 source XML/文本里取出 atuserlist 的 wxid 列表。"""
    text = _decode(source)
    match = _ATUSERS_RE.search(text)
    if not match:
        return None
    body = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", match.group(1), flags=re.S)
    body = _TAG_RE.sub("", body)
    return [part.strip() for part in _SPLIT_RE.split(body) if part.strip()]


def self_mentioned(db, chat_username, msg, self_ids) -> bool | None:
    """返回 True/False；没有结构化证据时返回 None。

    ``self_ids`` 是可能的自己：真 wxid、账号目录推出来的 wxid、账号目录名。
    """
    ids = {str(x or "").strip() for x in (self_ids or []) if str(x or "").strip()}
    if not db or not chat_username or not msg or not ids:
        return None
    local_id = msg.get("local_id")
    if local_id is None:
        return None
    try:
        local_id = int(local_id)
    except (TypeError, ValueError):
        return None

    def build(tables):
        return db._shard_rows(tables, "WHERE local_id=?", (local_id,), per_shard_limit=2)

    try:
        rows = db._run_msg_query(chat_username, build) or []
    except Exception:
        return None

    shard = msg.get("shard")
    row = None
    for item in rows:
        if not shard or str(item["shard"]) == str(shard):
            row = item
            break
    if row is None:
        return None

    try:
        usernames = at_usernames(row["source"])
    except (KeyError, IndexError, TypeError):
        return None
    if usernames is None:
        return None
    return bool(ids & set(usernames))


def group_addressed(db, chat, msg, content, self_ids, names):
    """Keep the account IDs authoritative and only accept a leading plain-text @ as fallback."""
    from mention import addressed_at_start

    if '@' not in content and '＠' not in content:
        return False
    structured = self_mentioned(db, chat, msg, self_ids)
    if structured is not None:
        return structured
    return addressed_at_start(content, names())
