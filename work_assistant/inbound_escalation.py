"""Render guest decision items as data. Only trusted settings choose the recipient."""
from datetime import datetime
import re

from .inbound_guest import answer_text, join_label
from .util import dumps, outbound_guard


OPEN = '<<待确认>>'
CLOSE = '<</待确认>>'
LIST_MARK = re.compile(r'^(?:[-•*+·](?=\s)|[（(]\d+[）)]|\d+[.．、](?!\d)|\d+[)）]|[一二三四五六七八九十]+[.．、)）])\s*')
MARKER = re.compile(r'(?:[<＜《〈【「『\[«]\s*)+[/／]?\s*待\s*确\s*认(?:\s*[>＞》〉】」』\]»])+')
HIDDEN = '[已隐藏]'
# The shared message adapter limits the entire open ID, including ou_, to 200.
OWNER_ID = re.compile(r'ou_[A-Za-z0-9_-]{1,197}')
REASONS = {'disabled': '已关闭', 'capped': '已达每小时上限', 'invalid_owner': '负责人账号无效', 'sender_capped': '已达个人上限'}


# Match the path span, not the surrounding Chinese sentence or its punctuation.
# Slash-separated names need a file extension. Numeric suffixes are often versions.
PATH = re.compile(
    r'(?<![a-zA-Z0-9_./~\\-])'
    r'(?:/(?:Users|home)/[\w.<>-]+/[a-zA-Z0-9_.$+%~<>/\\=-]*'
    r'|(?:[a-zA-Z]:[\\/]|(?:~|\.\.?)?/|\\)[a-zA-Z0-9_.$+%~<>/\\=-]+'
    r'|[a-zA-Z0-9_.$+%~-]+(?:[\\/][a-zA-Z0-9_.$+%~-]+)+)')
PRIVATE_ID = re.compile(r'(?<![a-zA-Z0-9_])(?:inbound_[a-fA-F0-9]+|o[cum]_[a-zA-Z0-9_-]+)')
KEY_VALUE = re.compile(r"""(?i)(?<![a-z0-9_])(?:ak|sk)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s,，。；;、）)]+)""")
URL = re.compile(r'(?i)://|www\.|https?:|^(?:mailto|ftp|file|data|tel):')


def mask_path(match):
    raw = match.group()
    path = raw.rstrip('.')
    extension = re.search(r'\.[a-zA-Z][a-zA-Z0-9_-]*$',path.rsplit('/',1)[-1])
    # A single word after Chinese text can be a second label, as in 文档/API.
    if (path.startswith('/') and '/' not in path[1:] and not extension and match.start()
            and re.match(r'[\u3400-\u9fff\uf900-\ufaff]',match.string[match.start()-1])):
        return raw
    if ('\\' in path or path.startswith(('/', './', '../', '~/')) or re.match(r'^[a-zA-Z]:/',path)
            or extension):
        return HIDDEN + raw[len(path):]
    return raw


def clean(value):
    """Keep ordinary slashes and dotted names while hiding links, identifiers and paths."""
    value = value.replace(OPEN, '').replace(CLOSE, '')
    value = KEY_VALUE.sub(HIDDEN,value)
    value = ' '.join(HIDDEN if URL.search(part) else PATH.sub(mask_path,part) for part in value.split())
    value = answer_text(PRIVATE_ID.sub(HIDDEN,value))
    try:
        outbound_guard(value)
        value.encode('utf-8')
    except ValueError:
        return HIDDEN
    return value


def shorten(text, limit):
    return text if len(text) <= limit else text[:limit-1].rstrip() + '…'


def parse(text):
    """Return the bounded body, items and parsing reason."""
    return parse_with_count(text)[:3]


def parse_with_count(text):
    """Count distinct items beyond the display limit without storing their contents."""
    lines = text.splitlines()
    markers = []
    body_lines = []
    for i, line in enumerate(lines):
        stripped = line.strip()
        if MARKER.fullmatch(stripped):
            markers.append(i)
            continue
        # Allow a closing delimiter with a suffix only while awaiting the second marker.
        if len(markers) == 1 and stripped.startswith(CLOSE):
            markers.append(i)
            line = stripped[len(CLOSE):].lstrip()
        body_lines.append((i, line.replace(OPEN, '').replace(CLOSE, '')))
    if not markers:
        return text.replace(OPEN, '').replace(CLOSE, ''), [], False, 0
    if (len(markers) != 2 or lines[markers[0]].strip() != OPEN
            or not lines[markers[1]].strip().startswith(CLOSE)):
        return '\n'.join(line for _,line in body_lines).strip(), [], 'malformed_marker', 0
    start,end = markers
    body = '\n'.join(line for i,line in body_lines if i < start or i >= end).rstrip()
    items, seen = [], set()
    has_visible_text = False
    omitted = 0
    for line in lines[start+1:end]:
        raw = ' '.join(LIST_MARK.sub('',line.lstrip(),count=1).split())
        if not raw or raw in seen:
            continue
        seen.add(raw)
        if len(items) == 5:
            omitted += 1
            continue
        item = clean(raw)
        if item:
            has_visible_text |= any(word != HIDDEN for word in item.split())
            items.append(shorten(item,80))
    if items and not has_visible_text:
        if omitted:
            body = (body + f'\n前五项待确认内容已隐藏，另有 {omitted} 项未列出。').strip()
        return body, [], 'all_hidden', omitted
    return body, items, False, omitted


def owner_label(settings):
    return settings.get('guest_owner_label') or '负责人'


def decide(settings, items, records, at, sender):
    owner = settings.get('owner_open_id')
    reason = None
    if not settings.get('owner_escalation', True):
        reason = 'disabled'
    elif not isinstance(owner, str) or not OWNER_ID.fullmatch(owner):
        reason = 'invalid_owner'
    else:
        cutoff = datetime.fromisoformat(at).timestamp() - 3600
        used = own = 0
        for record in records():
            data = record['data']
            if not data.get('escalation', {}).get('forwarded'):
                continue
            stamp = data.get('escalation_intent', {}).get('at')
            if stamp and datetime.fromisoformat(stamp).timestamp() > cutoff:
                used += 1
                own += data['event']['sender_id'] == sender
        cap = settings.get('owner_escalation_max_per_hour', 6)
        if used >= cap:
            reason = 'capped'
        elif own >= max(1, cap // 2):
            reason = 'sender_capped'
    return dict(items=items, owner_open_id=owner, forwarded=reason is None, reason=reason)


def numbered(decision):
    lines = [f'{index}. {item}' for index, item in enumerate(decision['items'], 1)]
    if decision.get('omitted'):
        lines.append(f"另有 {decision['omitted']} 项未列出。")
    return '\n'.join(lines)


def plain(text):
    return {'tag':'div', 'text':{'tag':'plain_text', 'content':text}}


def mention(owner):
    return {'tag':'div', 'text':{'tag':'lark_md', 'content':f'<at id={owner}></at>'}}


def group_tail(decision, label):
    tail = [{'tag':'hr'}]
    if decision['forwarded']:
        tail.append(mention(decision['owner_open_id']))
    verb = '已转给' if decision['forwarded'] else '需要'
    tail.append(plain(join_label('以下几项'+verb,label,'确认：\n') + numbered(decision)))
    return tail


def text_mention(target):
    return f'<at user_id="{target}"></at>'


def text_tail(decision, label):
    if decision['forwarded']:
        heading = '以下几项已转给 ' + text_mention(decision['owner_open_id']) + ' 确认：'
    else:
        heading = join_label('以下几项需要',label,'确认：')
    return '\n\n' + heading + '\n' + numbered(decision)


def related(event, outgoing):
    """Only an unambiguous local message match may supply a session hint."""
    ids = {event[k] for k in ('reply_to','root_id') if event.get(k)}
    if not ids:
        return None
    prefixes = set()
    for row in outgoing:
        data = row['data']
        if data.get('message_id') not in ids:
            continue
        if data.get('chat_id',event['chat_id']) != event['chat_id']:
            return None
        parts = data.get('request_id')
        if not isinstance(parts, str):
            return None
        if parts.startswith('inbound:'):
            continue
        prefix = ':'.join(parts.split(':', 2)[:2])
        if not re.fullmatch(r'[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+',prefix) or clean(prefix) != prefix:
            return None
        prefixes.add(prefix)
    return prefixes.pop() if len(prefixes) == 1 else None


def dm_card(event, note, question, decision, prefix, variant, mention_back=None):
    asker = '机器人' if event['sender_class'] == 'guest_bot' else '群成员'
    place = '原话题' if event.get('thread_id') else '群里'
    if variant == 'failed':
        status = '群里的回复未发出，请直接回复对方。'
    elif variant == 'unknown':
        status = '群里的回复发送结果未确认。'
    else:
        who = '对方和你' if mention_back else '你'
        status = f'已在{place}回复并提到了{who}。'
    elements = [
        {'tag':'note', 'elements':[{'tag':'plain_text', 'content':note}]}, {'tag':'hr'},
        plain('提问方：' + asker), plain('原话：' + shorten(clean(question),300)),
        plain('待你确认：\n' + numbered(decision)), plain(status),
    ]
    if prefix:
        elements.append(plain('相关会话：' + prefix))
    elements.append({'tag':'action', 'actions':[{
        'tag':'button', 'type':'primary', 'text':{'tag':'plain_text', 'content':'打开群聊'},
        'url':'https://applink.feishu.cn/client/chat/open?openChatId=' + event['chat_id'],
    }]})
    return dumps({'config':{'wide_screen_mode':True},
                  'header':{'template':'blue','title':{'tag':'plain_text','content':'待你确认'}},
                  'elements':elements})


def history(data, label):
    decision = data['escalation']
    receipt = data.get('escalation_receipt', {})
    if not decision['forwarded']:
        state = '未转发（' + REASONS[decision['reason']] + '）'
    elif receipt.get('status') == 'completed' and receipt.get('verification_status') == 'verified':
        state = '已私信'
    elif receipt.get('status') == 'failed':
        state = '私信失败'
    else:
        state = '私信结果未确认'
    return join_label('\n待',label,'确认\n') + numbered(decision) + '\n' + state + '\n'
