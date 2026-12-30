"""Read-only message context and image collection. Rendered event text never supplies resource keys."""
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time

from .feishu import APIError, AmbiguousError
from .lark_cli import LarkCLI, ValidationError

from .messages import source_message
from .util import digest, strict_json


def image_keys(source, message_type):
    if source.get('msg_type', message_type) != message_type:
        raise ValueError('source type changed')
    body = strict_json(source['body']['content'])
    if message_type == 'image':
        return [body['image_key']]
    rows = body['content']
    if not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
        raise ValueError('invalid post')
    return [item.get('image_key') for row in rows for item in row if item.get('tag') == 'img']


def image_type(data):
    for magic, ext, mime in [(b'\x89PNG\r\n\x1a\n', 'png', 'image/png'),
                             (b'\xff\xd8\xff', 'jpg', 'image/jpeg'),
                             (b'GIF87a', 'gif', 'image/gif'), (b'GIF89a', 'gif', 'image/gif')]:
        if data.startswith(magic):
            return ext, mime
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp', 'image/webp'
    raise ValueError('unsupported image')


def checked_bytes(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError('invalid image file')
        raw = f.read(limit + 1)
        if len(raw) != info.st_size:
            raise ValueError('image changed')
        return raw


def attachment_bytes(image):
    raw = checked_bytes(Path(image['path']), image['bytes'])
    if digest(raw) != image['sha256'] or image_type(raw)[1] != image['mime']:
        raise ValueError('image changed')
    return raw


def retry(read, deadline):
    for attempt in range(3):
        if time.monotonic() >= deadline:
            raise TimeoutError('image budget exhausted')
        try:
            return read()
        except ValidationError:
            raise
        except (OSError, subprocess.TimeoutExpired, APIError, AmbiguousError):
            if attempt == 2:
                raise


def collect(client, event, folder, settings, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + settings.get('image_budget_s', 60)
    if isinstance(client, LarkCLI):
        client.read_deadline = deadline
    try:
        return _collect(client, event, folder, settings, deadline)
    finally:
        if isinstance(client, LarkCLI):
            client.read_deadline = None


def _collect(client, event, folder, settings, deadline):
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.resolve() != folder or folder.stat().st_mode & 0o077:
        raise ValueError('image folder must be private')
    message = event['message_id']
    try:
        keys = retry(lambda: image_keys(source_message(client, message, event['chat_id']), event['message_type']), deadline)
    except Exception:
        return [], ['source_unavailable'], False

    def download(key, number):
        if type(key) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', key):
            raise ValueError('invalid image key')
        temp = folder / (secrets.token_hex(12) + '.part')
        try:
            client.download_image(message, key, temp)
            raw = checked_bytes(temp, settings.get('max_image_bytes', 10 * 1024 * 1024))
            ext, mime = image_type(raw)
            path = folder / (str(number) + '.' + ext)
            temp.chmod(0o600)
            temp.replace(path)
            return dict(path=str(path), sha256=digest(raw), mime=mime, bytes=len(raw))
        finally:
            temp.unlink(missing_ok=True)

    limit = settings.get('max_images', 4)
    images, errors = [], ['image_limit'] if len(keys) > limit else []
    has_images = any(isinstance(k, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', k) for k in keys)
    for number, key in enumerate(keys[:limit], 1):
        if time.monotonic() >= deadline:
            errors.append('budget_exhausted')
            break
        try:
            images.append(retry(lambda: download(key, number), deadline))
        except Exception:
            errors.append('image_unavailable_' + str(number))
    return images, errors, has_images

def context_text(source, limit=2000):
    """Flatten source text without following any link or image reference."""
    content = source['body']['content']
    body = strict_json(content)
    kind = source.get('msg_type', source.get('message_type'))
    if kind == 'text':
        text = body['text']
    elif kind == 'post':
        rows = [body.get('title', '')]
        for paragraph in body['content']:
            parts = []
            for item in paragraph:
                tag = item.get('tag')
                if tag == 'img':
                    parts.append('[图片]')
                elif tag == 'at':
                    parts.append('@' + item.get('user_name', item.get('name', '')))
                elif tag == 'a':
                    parts.append('[' + item.get('text', '') + '](' + item.get('href', '') + ')')
                elif isinstance(item.get('text'), str):
                    parts.append(item['text'])
            rows.append(''.join(parts))
        text = '\n'.join(rows)
    elif kind == 'interactive':
        rows = [body.get('title', '')]
        for row in body['elements']:
            if not isinstance(row, list) or any(r.get('tag') in ('hr', 'button') for r in row):
                continue
            parts = []
            for run in row:
                if run.get('tag') == 'at':
                    parts.append('@' + run.get('user_name', ''))
                elif run.get('tag') == 'text':
                    parts.append(run['text'])
                elif run.get('tag') == 'note':
                    parts.extend(e['text'] for e in run['elements'] if e.get('tag') == 'text')
            if parts:
                rows.append(''.join(parts))
        text = '\n'.join(rows)
    elif kind == 'image':
        text = '[图片]'
    else:
        raise ValueError('unsupported context')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('empty context')
    return text.strip()[:limit]


def context(client, event, message_id, deadline):
    if time.monotonic() >= deadline:
        raise TimeoutError('source budget exhausted')
    if isinstance(client, LarkCLI):
        client.read_deadline = deadline
    try:
        return context_text(source_message(client, message_id, event['chat_id']))
    finally:
        if isinstance(client, LarkCLI):
            client.read_deadline = None
