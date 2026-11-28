"""Verified local copies of WeChat attachments and workspace results."""

import hashlib
import mimetypes
import os
from pathlib import Path
import secrets
import shutil
import stat

MAX_BYTES = 64 * 1024 * 1024
IMAGE_MIME = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
              '.webp': 'image/webp', '.gif': 'image/gif'}


def bounded_file(path, root):
    item = Path(path).absolute()
    base = Path(root).absolute()
    if not item.is_relative_to(base) or not item.resolve(strict=True).is_relative_to(base.resolve(strict=True)):
        raise ValueError('附件路径超出当前工作目录。')
    for parent in (item, *item.parents):
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('附件目录使用了链接。')
    info = item.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES or ':' in item.name:
        raise ValueError('附件必须是 64 MiB 以内的普通文件。')
    return item, info


def fingerprint(path, root):
    item, before = bounded_file(path, root)
    with item.open('rb') as stream:
        digest = hashlib.sha256(stream.read(MAX_BYTES + 1)).hexdigest()
    after = item.stat()
    first = (before.st_size, before.st_mtime_ns, before.st_ino)
    if first != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError('附件仍在写入。')
    return str(item), (*first, digest)


def make_directory(path):
    path = Path(path).absolute()
    for folder in reversed((path, *path.parents)):
        folder.mkdir(exist_ok=True)
        info = folder.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError('目标目录使用了链接。')
    return path


def copy_attachment(source, root, destination, name=None):
    path, identity = fingerprint(source, root)
    filename = name or Path(path).name
    if filename in ('', '.', '..') or Path(filename).name != filename or ':' in filename:
        raise ValueError('附件名称无效。')
    target = make_directory(destination) / filename
    tmp = target.with_name(secrets.token_hex(12) + '.tmp')
    try:
        with open(path, 'rb') as stream, tmp.open('xb') as output:
            shutil.copyfileobj(stream, output)
        if fingerprint(tmp, target.parent)[1][-1] != identity[-1]:
            raise ValueError('附件内容已改变。')
        os.replace(tmp, target)
        return target
    finally:
        tmp.unlink(missing_ok=True)


def media_item(path):
    item = Path(path)
    mime = IMAGE_MIME.get(item.suffix.lower()) or mimetypes.guess_type(item.name)[0] or 'application/octet-stream'
    return {'path': str(item), 'name': item.name, 'mime': mime}


def safe_name(path, name):
    clean = str(name or '').strip()
    if (clean in ('', '.', '..') or len(clean) > 140 or clean.endswith(('.', ' '))
            or any(char in clean for char in '/\\:*?"<>|') or any(ord(char) < 32 for char in clean)):
        return Path(path).name
    return clean if Path(clean).suffix.lower() == Path(path).suffix.lower() else Path(path).name
