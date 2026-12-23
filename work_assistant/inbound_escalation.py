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


# A private-use character stands in for hidden spans until every pass has run,
# so one pass cannot consume the label written by another.
MASK = '\ue000'
CJK = r'[\u3400-\u9fff\uf900-\ufaff]'
ROOTS = ('Users', 'users', 'home', 'Volumes', 'volumes', 'opt', 'etc', 'private', 'tmp', 'var',
         'usr', 'data', 'mnt', 'srv', 'root')
ASCII_NAME = r'[a-zA-Z0-9_.$+%~<>=-]'
# These words usually resume the sentence after a Chinese directory name.
RESUME = r'(?:由哪|谁|由谁|是|可否|能否|能不能|要不要|需不需要|需要|怎么|如何|什么|哪|吗|请确认|请问|请核|请看)'
NAME = r'(?:(?!' + RESUME + r')[\w.$+%~<>=-])'
# After a known root, Chinese segments belong to the path. Limits: a path ends at
# whitespace, punctuation or a RESUME word, so the rest of a directory name that
# contains one stays visible. A last segment that starts in ASCII without a file
# extension ends at its first Chinese character (/data/x目录 leaves 目录). Any other
# Chinese text directly after the path is hidden with it.
ROOTED = (r'(?:/(?:' + '|'.join(ROOTS) + r')|~|\.\.?|[a-zA-Z]:(?=\\)|[c-zC-Z]:(?=/))(?=[\\/])'
          r'(?:[\\/](?:' + NAME + r'+(?=[\\/])|' + NAME + r'+\.[a-zA-Z][a-zA-Z0-9_-]*'
          r'|(?=' + CJK + r')' + NAME + r'+|' + ASCII_NAME + r'*))+')
# Slash-separated names need a file extension. Numeric suffixes are often versions.
PATH = re.compile(
    r'(?<![a-zA-Z0-9_./~\\-])(?:' + ROOTED +
    r'|(?:[a-zA-Z]:[\\/]|(?:~|\.\.?)?/|\\)[a-zA-Z0-9_.$+%~<>/\\=-]+'
    r'|[a-zA-Z0-9_.$+%~-]+(?:[\\/][a-zA-Z0-9_.$+%~-]+)+)')
# Product names whose suffix is not a file extension, as in React/Next.js.
PRODUCT = re.compile(r'(?:Node|Next|Vue|Nuxt|Nest|React|Express|Three|Angular|Electron|D3)\.js|(?:ASP)?\.NET')
PRIVATE_ID = re.compile(
    r'(?<![a-zA-Z0-9_])(?:inbound_(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8,}(?![a-zA-Z0-9_]))'
    r'|(?:o[cum]|omt|cli)_[a-zA-Z0-9_-]+)')
KEY_NAME = r'(?:secret_access_key|access_key_id|access_key|secret_key|ak|sk)'
NEXT_KEY = KEY_NAME + r'\s*[=:：]'
# An unquoted value is an ASCII run with a letter or digit. It ends before another
# key label, so AK=/SK= has no value and AK=x/SK=y has two.
KEY_VALUE = re.compile(
    r"""(?i)(?<![a-z0-9_])""" + KEY_NAME + r"""\s*[=:：]\s*(?:"[^"]*"|'[^']*'"""
    r"""|(?!/*""" + NEXT_KEY + r""")(?=[!-~]*[a-z0-9])(?:(?!/+""" + NEXT_KEY + r""")[!#-&*+\--:<-~])+)""")
URL_CHAR = r'[!#-;=?-_a-~]'
# A Chinese segment belongs to a URL only between two slashes.
URL = re.compile(
    r'(?i)(?:(?<![a-z0-9])[a-z][a-z0-9+.-]{0,20}://|://|(?<![a-z0-9])(?:www\.|https?:)'
    r'|(?<![a-z0-9_])(?:mailto|ftp|tel):(?=[!-~])|(?<!\S)(?:file|data):(?=[!-~]))'
    r'(?:' + URL_CHAR + r'|(?<=/)' + NAME + r'+(?=/))*')


def mask_url(match):
    raw = match.group()
    return MASK + raw[len(raw.rstrip('.,;:!?)]}\'')):]


def mask_path(match):
    raw = match.group()
    path = raw.rstrip('.')
    before = match.string[:match.start()][-1:]
    if not path.strip('~./') or re.fullmatch(r'[a-zA-Z]:[\\/]',path):
        return raw
    names = re.split(r'[\\/]',path)
    extension = re.search(r'\.[a-zA-Z][a-zA-Z0-9_-]*$',names[-1])
    if PRODUCT.fullmatch(names[-1]) and '\\' not in path:
        # src/Next.js can be a file. Capitalized labels before the name cannot.
        labels = names[:-1]
        if path.startswith('/') and re.match(CJK,before):
            labels = labels[1:]
        if all(re.match('[A-Z0-9.]',label) for label in labels):
            return raw
    if path.startswith('/') and '\\' not in path:
        # In AK=/SK=, the slash separates two empty labels.
        if before and before in '=:：' and re.fullmatch(r'(?i)/+' + KEY_NAME + '=?',path):
            return raw
        # Slashes after Chinese text usually separate labels, as in 文档/API/SDK.
        # Even a known root name is a label when nothing follows it.
        if (re.match(CJK,before) and not extension
                and ('/' not in path[1:] or path.lstrip('/').split('/')[0] not in ROOTS)):
            return raw
    if '\\' in path or path.startswith(('/', './', '../', '~/')) or re.match(r'^[a-zA-Z]:/',path) or extension:
        return MASK + raw[len(path):]
    return raw


def clean(value):
    """Keep ordinary slashes and dotted names while hiding links, identifiers and paths."""
    value = value.replace(MASK, '').replace(OPEN, '').replace(CLOSE, '')
    value = KEY_VALUE.sub(MASK, URL.sub(mask_url, value))
    value = ' '.join(PATH.sub(mask_path, part) for part in value.split())
    value = answer_text(PRIVATE_ID.sub(MASK, value).replace(MASK, HIDDEN))
    try:
        outbound_guard(value)
        value.encode('utf-8')
    except ValueError:
        return HIDDEN
    return value


def visible(item):
    """Hidden labels and leftover punctuation tell the owner nothing."""
    return re.search(r'\w', re.sub(r'\[(?:已隐藏|HOME|REDACTED|WEBHOOK)\]', '', item)) is not None


def shorten(text, limit):
    return text if len(text) <= limit else text[:limit-1].rstrip() + '…'


def parse(text):
    """Return the bounded body, items and parsing reason."""
    return parse_with_count(text)[:3]


def parse_with_count(text):
    """Also count items beyond the display limit, or every item when all are hidden."""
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
    for line in lines[start+1:end]:
        raw = ' '.join(LIST_MARK.sub('',line.lstrip(),count=1).split())
        if not raw or raw in seen:
            continue
        seen.add(raw)
        item = clean(raw)
        if item:
            items.append(item)
    if items and not any(map(visible, items)):
        return body, [], 'all_hidden', len(items)
    # Readable items take the display slots first. Shown items keep their order.
    chosen = sorted(sorted(range(len(items)), key=lambda i: not visible(items[i]))[:5])
    return body, [shorten(items[i],80) for i in chosen], False, len(items) - len(chosen)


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


def heading(decision):
    return '待确认事项' if decision.get('hidden') else '以下几项'


def numbered(decision):
    if decision.get('hidden'):
        return f"有 {decision['hidden']} 项内容已隐藏，请查看原消息核对。"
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
    tail.append(plain(join_label(heading(decision)+verb,label,'确认：\n') + numbered(decision)))
    return tail


def text_mention(target):
    return f'<at user_id="{target}"></at>'


def text_tail(decision, label):
    if decision['forwarded']:
        title = heading(decision) + '已转给 ' + text_mention(decision['owner_open_id']) + ' 确认：'
    else:
        title = join_label(heading(decision)+'需要',label,'确认：')
    return '\n\n' + title + '\n' + numbered(decision)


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
