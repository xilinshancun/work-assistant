"""Read the conversation around a message, and decide who a reply may mention.

The bot identity reads first. Feishu refuses topic listings to a bot without
im:message.group_msg, so the owner's existing local login may read the same
conversation instead. Everything collected is untrusted data.
"""
from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlencode

from .feishu import APIError, AmbiguousError
from .inbound_images import checked_bytes, context_text
from .lark_cli import LarkCLI
from .messages import source_message
from .user_lark_cli import UserLarkCLI
from .util import strict_json

PAGE = 50
BUDGET_S = 40
ROW_CHARS = 3000
FILE_CHARS = 8000
FILE_BYTES = 256 * 1024
MAX_FILES = 2
TEXT_FILES = ('.md', '.txt', '.csv', '.json', '.yaml', '.yml', '.log')
# Main-chat messages are only loosely related, so take few and recent ones.
CHAT_ROWS = 15
CHAT_WINDOW_S = {'group': 2 * 3600, 'p2p': 24 * 3600}
CHARS = {'triage': 14000, 'deep': 30000, 'guest': 24000}
SCOPE = 'im:message.group_msg:get_as_user'
OPEN_ID = re.compile(r'ou_[A-Za-z0-9_-]{1,197}')
KEY = re.compile(r'[@＠](P[1-9][0-9]?)(?![0-9A-Za-z])')
# One private-use character stands for one mention, so trimming cannot split it.
BASE = 0xE100
MAX_PEOPLE = 30
MAX_MENTIONS = 5
MARKS = re.compile('[%c-%c]' % (BASE, BASE + 99))
LEAD = re.compile(r'(?m)^[ \t]*(?:[-•*] ?|\d{1,2}[.、] ?)?(?:[%c-%c][ ,，、和]*)+' % (BASE, BASE + 99))
EMPTY_ASK = '（对方只 @ 了你，没有写内容。请根据上下文判断需要你处理什么。）'
AUDIENCE = (
    '\n回复写给谁：你的正文会原样作为一条普通消息发到当前对话。先看历史，判断这条回复该由谁接着处理，在正文里写 @P编号 称呼 TA，'
    '系统会换成真正的 @。只能用参与者列表里的编号。'
    '@P编号 只写在一行开头，表示这段话是对 TA 说的；句子中间提到某人时直接写名字。\n'
    '提问者让你处理、回复、跟进，或只说“你看看”而最近一条是别人或别的机器人在等我方回应时，直接写给那个人或机器人：'
    '用可以直接发出的话，逐条回应 TA 最新的问题。不要写成给提问者看的分析、建议或草稿，不要让提问者再去转述。\n'
    '需要提问者本人拍板的，在最后单独一行 @ 提问者，只写要 TA 定的那一点。提问者自己想要答案时，直接回答，不用写 @。\n'
    '以最新的消息为准，已经谈定或答完的不要重提。对方没有遗留问题时，用一两句告诉提问者结论和下一步。\n'
    '不能替任何人答应、批准或承诺；本人在历史里说定的可以引用。还要等本人拍板的事，对别人只能说“待确认”，不能先说成已经同意。'
    '历史缺失或不可用，而且影响答案时，用一句话说明；不影响就不提。不要声称读过没有提供的内容。'
    '不要写“已回复”“已转达”。用纯文本，不用 Markdown 标记，不加标题和落款。')


class HistoryCLI(UserLarkCLI):
    """The owner's login, limited to listing one conversation."""

    def authenticate(self):
        if self.authenticated:
            return
        result = self._run(['auth', 'status', '--json'])
        if result.returncode != 0:
            raise APIError('owner login unavailable')
        status = self._json(result.stdout)
        user = (status.get('identities') or {}).get('user') if type(status) is dict else None
        if (type(user) is not dict or status.get('appId') != self.app_id() or user.get('openId') != self.owner
                or user.get('available') is not True or SCOPE not in str(user.get('scope', '')).split()):
            raise APIError('owner login does not allow reading group messages')
        self.authenticated = True

    def _api(self, method, path, body=None):
        if method != 'GET' or body is not None or not path.startswith('/im/v1/messages?container_id_type='):
            raise APIError('owner history transport only lists messages')
        return self._call(path)


def listing(client, kind, target, size, start=None):
    query = dict(container_id_type=kind, container_id=target, sort_type='ByCreateTimeDesc', page_size=str(size))
    if start:
        query['start_time'] = str(int(start))
    value = client.request('GET', '/im/v1/messages?' + urlencode(query))
    rows = value.get('items')
    if type(rows) is not list or any(type(r) is not dict for r in rows):
        raise APIError('invalid message listing')
    return rows, bool(value.get('has_more'))


def flatten(message):
    """Return readable text for any message type, with mention keys replaced by names."""
    kind = message.get('msg_type')
    try:
        if kind == 'file':
            return '[文件：%s]' % strict_json(message['body']['content'])['file_name']
        text = context_text(message, ROW_CHARS)
    except (KeyError, TypeError, ValueError, AttributeError):
        return '[%s，内容无法读取]' % {'interactive': '卡片', 'image': '图片', 'media': '视频', 'audio': '语音',
                                 'sticker': '表情'}.get(kind, '消息')
    for mention in message.get('mentions') or []:
        key, name = mention.get('key'), mention.get('name')
        if key and name:
            text = re.sub(re.escape(key) + r'(?!\d)', lambda _: '@' + name, text)
    return text


def label(name):
    return ' '.join(re.sub(r'[@＠<>＜＞\n\r\t]', ' ', str(name or '')).split())[:60]


class Conversation:
    """Collects rows and participants while keeping raw IDs away from the model."""

    def __init__(self, event, app_id, bot_id, owner_id, bots=None):
        self.app_id, self.bot_id, self.owner_id = app_id, bot_id, owner_id
        self.bots = bots or {}  # app ID -> open ID, learned from earlier events
        self.people, self.apps, self.rows = [], {}, []
        self.person(event['sender_id'], None, 'bot' if event.get('sender_class') == 'guest_bot' else 'user')
        self.person(owner_id, None, 'user')
        for mention in event.get('mentions', []):
            self.person(mention['id'], mention['name'])

    def person(self, open_id, name=None, kind=None):
        if open_id == self.bot_id or type(open_id) is not str or not OPEN_ID.fullmatch(open_id):
            return None
        row = next((p for p in self.people if p['id'] == open_id), None)
        if row is None:
            if len(self.people) >= MAX_PEOPLE:
                return None
            row = dict(key='P%d' % (len(self.people) + 1), id=open_id, name='', kind=None)
            self.people.append(row)
        row['name'] = row['name'] or label(name)
        row['kind'] = row['kind'] or kind
        return row

    def speaker(self, sender):
        ident, app = sender.get('id'), sender.get('sender_type') == 'app'
        if not app:
            row = self.person(ident, sender.get('sender_name'), 'user')
            return row['key'] if row else '其他人'
        if ident == self.app_id:
            return '我'
        row = self.person(self.bots.get(ident), sender.get('sender_name'), 'bot')
        if row:
            return row['key']
        return self.apps.setdefault(ident, '机器人%s' % chr(65 + len(self.apps) % 26))

    def add(self, messages):
        for message in messages:
            for mention in message.get('mentions') or []:
                self.person(mention.get('id'), mention.get('name'))
        for message in messages:
            if message.get('deleted'):
                continue
            row = dict(id=message['message_id'], at=int(message['create_time']),
                       who=self.speaker(message.get('sender') or {}), text=flatten(message)[:ROW_CHARS])
            if row['who'] == '我' and re.match(r'(正在思考|正在处理)', row['text']):
                continue  # A progress card says nothing about the conversation.
            if message.get('msg_type') == 'file':
                body = strict_json(message['body']['content'])
                row['file'] = dict(key=body.get('file_key'), name=label(body.get('file_name')))
            self.rows.append(row)
        self.rows.sort(key=lambda r: r['at'])


def learn_bots(messages, events):
    """Match app senders with the open IDs that arrived in events for the same messages."""
    known = {e['message_id']: e['sender_id'] for e in events if e.get('sender_class') == 'guest_bot'}
    return {m['sender']['id']: known[m['message_id']] for m in messages
            if m.get('message_id') in known and (m.get('sender') or {}).get('sender_type') == 'app'}


def file_text(client, message_id, info, folder):
    if type(info['key']) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', info['key']):
        raise ValueError('invalid file key')
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / (secrets.token_hex(12) + '.part')
    try:
        client.download_file(message_id, info['key'], path)
        return checked_bytes(path, FILE_BYTES).decode('utf-8')[:FILE_CHARS]
    finally:
        path.unlink(missing_ok=True)


def collect(event, settings, publisher, bot_id, folder, bots, events, client=None, reader=None, skip_bot=False):
    """Return (history, learned bot IDs, whether the bot identity was refused)."""
    thread, group = event.get('thread_id'), event['chat_type'] == 'group'
    owner = event.get('sender_class', 'owner') == 'owner'
    empty = dict(status='none', rows=[], people=[], scope=None)
    talk = Conversation(event, settings['expected_app_id'], bot_id, settings['owner_open_id'], bots)
    if not thread and group and not owner:
        # Whether this guest may see earlier main-chat messages is unknown.
        return dict(empty, people=talk.people), {}, False
    deadline = time.monotonic() + settings.get('history_budget_s', BUDGET_S)
    kind, target, size, start = (
        ('thread', thread, PAGE, None) if thread else
        ('chat', event['chat_id'], CHAT_ROWS, int(event['create_time']) / 1000 - CHAT_WINDOW_S[event['chat_type']]))
    client = client or LarkCLI(publisher)
    refused, found, errors, source = False, None, [], None
    readers = [] if skip_bot else [('bot', lambda: client)]
    if group and settings.get('history_owner_login', True) and publisher.get('message_user_open_id'):
        readers.append(('owner', lambda: reader or HistoryCLI(publisher)))
    for name, make in readers:
        for attempt in range(2):
            try:
                current = make()
                if isinstance(current, LarkCLI):
                    current.read_deadline = deadline
                try:
                    found = listing(current, kind, target, size, start)
                finally:
                    if isinstance(current, LarkCLI):
                        current.read_deadline = None
                source = name
                break
            except AmbiguousError as exc:  # A read can be repeated.
                errors.append(name + ':' + type(exc).__name__)
            except (APIError, OSError, ValueError, KeyError, TypeError) as exc:
                errors.append(name + ':' + type(exc).__name__)
                refused = refused or (name == 'bot' and (getattr(exc, 'cli_error', None) or {}).get('code') == 230027)
                break
        if found:
            break
    if not found:
        return dict(empty, status='unavailable', people=talk.people, errors=errors,
                    scope='topic' if thread else 'chat'), {}, refused
    messages, more = found
    now_ms = int(event['create_time'])
    messages = [m for m in messages if m.get('message_id') and str(m.get('create_time', '')).isdigit()
                and (int(m['create_time']) <= now_ms)]
    root = event.get('root_id')
    if root and root not in {m['message_id'] for m in messages} and time.monotonic() < deadline:
        try:
            messages.append(source_message(client, root, event['chat_id']))
        except (APIError, AmbiguousError, OSError, ValueError, KeyError, TypeError):
            errors.append('root')
    learned = learn_bots(messages, events)
    talk.bots = dict(talk.bots, **learned)
    talk.add(messages)
    rows = [r for r in talk.rows if r['id'] != event['message_id']]
    for row in rows:
        row['root'] = row['id'] == root
        row['quoted'] = row['id'] == event.get('reply_to') and not row['root']
    files = [r for r in rows if r.get('file') and r['file']['name'].lower().endswith(TEXT_FILES)][-MAX_FILES:]
    for row in files:
        if time.monotonic() >= deadline:
            break
        try:
            row['file_text'] = file_text(client, row['id'], row['file'], folder / 'files')
        except Exception:
            errors.append('file')
    for row in rows:
        row.pop('file', None)
    return dict(status='partial' if more else 'complete', rows=rows, people=talk.people, errors=errors,
                source=source, scope='topic' if thread else 'chat'), learned, refused


def render(history, asker, owner, event, limit, zone=None):
    """Newest messages first into the budget; the topic's first message always stays."""
    if history['status'] == 'none':
        return ''
    place = '话题' if history['scope'] == 'topic' else '对话'
    if history['status'] == 'unavailable':
        return '%s历史：没能读取。只能依据当前消息回答。如果当前消息离开历史就看不懂，说明没有读到历史，并请对方补充。' % place
    def line(row):
        stamp = datetime.fromtimestamp(row['at'] / 1000, zone)
        mark = '（话题第一条）' if row.get('root') else '（当前消息引用的就是这条）' if row.get('quoted') else ''
        text = '[%s] %s%s：%s' % (stamp.strftime('%m-%d %H:%M'), row['who'], mark, row['text'])
        if row.get('file_text'):
            text += '\n附件内容：\n' + row['file_text']
        return text
    lines = {r['id']: line(r) for r in history['rows']}
    keep = {r['id'] for r in history['rows'] if r.get('root') or r.get('quoted')}
    used = sum(len(lines[i]) for i in keep)
    for row in reversed(history['rows']):
        if row['id'] in keep:
            continue
        if used + len(lines[row['id']]) > limit:
            break
        keep.add(row['id'])
        used += len(lines[row['id']])
    left = len(lines) - len(keep)
    people = []
    for p in history['people']:
        role = ['机器人' if p['kind'] == 'bot' or '|' in p['name'] else '']
        role += ['提问者'] if p['id'] == asker else []
        role += ['本人，你服务的负责人'] if p['id'] == owner else []
        people.append('%s %s%s' % (p['key'], p['name'] or '（名字未知）',
                                   '（%s）' % '，'.join(filter(None, role)) if any(role) else ''))
    if history['scope'] == 'chat':
        note = '最近的主对话消息，不一定都和当前消息有关'
    elif left or history['status'] == 'partial':
        note = '较早的消息没有提供'
    else:
        note = '完整'
    return '\n'.join(['参与者：', *people, '%s历史（从旧到新，%s）：' % (place, note),
                      *(lines[r['id']] for r in history['rows'] if r['id'] in keep), '历史到此为止。'])


def mark(text, people):
    """Turn @P1 or @name into one placeholder each. Unknown keys stay plain text."""
    text = MARKS.sub('', text)
    index = {p['key']: i for i, p in enumerate(people)}
    used = []

    def token(i):
        if i not in used:
            if len(used) >= MAX_MENTIONS:
                return people[i]['name'] or '对方'
            used.append(i)
        return chr(BASE + i)

    text = KEY.sub(lambda m: token(index[m[1]]) if m[1] in index else '对方', text)
    for i, person in sorted(enumerate(people), key=lambda p: -len(p[1]['name'])):
        if len(person['name']) >= 2:
            text = re.sub('[@＠]' + re.escape(person['name']) + r'(?![0-9A-Za-z\u4e00-\u9fff])', lambda _: token(i), text)
    # A mention calls someone, so it opens a line. Inside a sentence it only names them.
    kept = set()
    parts = []
    for line in text.split('\n'):
        lead = LEAD.match(line)
        end = lead.end() if lead else 0
        kept.update(line[:end])
        parts.append(line[:end] + MARKS.sub(lambda m: people[ord(m[0]) - BASE]['name'] or '对方', line[end:]))
    text = '\n'.join(parts)
    used = [i for i in used if chr(BASE + i) in kept]
    # The model often repeats the name right after the key.
    for i in used:
        name = people[i]['name']
        if name:
            text = re.sub(chr(BASE + i) + r'[ （(]*' + re.escape(name) + r'[）)]?', chr(BASE + i), text)
    # A key without @ means nothing to readers.
    text = re.sub(r'(?<![0-9A-Za-z])P([1-9][0-9]?)(?=[ ：:，,（(]|$)',
                  lambda m: people[index['P' + m[1]]]['name'] or m[0] if 'P' + m[1] in index else m[0], text)
    return text, [people[i]['id'] for i in used]


def fill(text, people, mention):
    """Replace placeholders with real mentions, or with names where nobody can be mentioned."""
    def one(match):
        person = people[ord(match[0]) - BASE] if ord(match[0]) - BASE < len(people) else None
        if person is None:
            return ''
        return mention(person['id']) if mention else (person['name'] or '对方')
    return MARKS.sub(one, text)


def plain(text):
    """Text messages show Markdown marks literally."""
    text = re.sub(r'\*\*(?=\S)(.+?)(?<=\S)\*\*', r'\1', text)
    return re.sub(r'(?m)^#{1,6} +', '', text)
