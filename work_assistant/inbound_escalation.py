"""Render guest decision items as data. Only trusted settings choose the recipient."""
from datetime import datetime
import re

from .inbound_guest import answer_text
from .util import dumps, outbound_guard


OPEN = '<<待确认>>'
CLOSE = '<</待确认>>'
LIST_MARK = re.compile(r'^(?:[-•*+·]+|[（(]\d+[）)]|[0-9一二三四五六七八九十]+[.．、)）])\s*')
# The shared message adapter limits the entire open ID, including ou_, to 200.
OWNER_ID = re.compile(r'ou_[A-Za-z0-9_-]{1,197}')
REASONS = {'disabled': '已关闭', 'capped': '已达每小时上限', 'invalid_owner': '负责人账号无效'}


def clean(value):
    """Keep plain text only, including in labels, the question and journal hints."""
    value = value.replace(OPEN, '').replace(CLOSE, '')
    value = ' '.join(answer_text(value).split())
    # Drop whole link/path tokens, including relative paths and Windows paths.
    value = ' '.join('[已隐藏]' if ('/' in part or '\\' in part or
                     re.search(r'(?i)https?:|www\.|\.[a-z]{2,}(?![a-z])', part))
                     else part for part in value.split())
    try:
        outbound_guard(value)
        value.encode('utf-8')
    except ValueError:
        return '[已隐藏]'
    return value


def parse(text):
    """Only a single, line-delimited terminal block can request forwarding."""
    if OPEN not in text and CLOSE not in text:
        return text, [], False
    lines = text.rstrip().splitlines()
    if (text.count(OPEN) != 1 or text.count(CLOSE) != 1 or OPEN not in lines
            or not lines or lines[-1] != CLOSE):
        body = '\n'.join(line for line in lines if line.strip() not in (OPEN, CLOSE))
        return body.replace(OPEN, '').replace(CLOSE, '').strip(), [], True
    start = lines.index(OPEN)
    items = []
    for line in lines[start+1:-1]:
        line = LIST_MARK.sub('', line.strip())
        if not line:
            continue
        item = clean(line)[:80].rstrip()
        if item and item not in items:
            items.append(item)
            if len(items) == 5:
                break
    return '\n'.join(lines[:start]).rstrip(), items, False


def owner_label(settings):
    return clean(settings.get('guest_owner_label', '')) or '负责人'


def decide(settings, items, records, at):
    owner = settings.get('owner_open_id')
    reason = None
    if not settings.get('owner_escalation', True):
        reason = 'disabled'
    elif not isinstance(owner, str) or not OWNER_ID.fullmatch(owner):
        reason = 'invalid_owner'
    else:
        cutoff = datetime.fromisoformat(at).timestamp() - 3600
        used = 0
        for record in records():
            data = record['data']
            if not data.get('escalation', {}).get('forwarded'):
                continue
            stamp = data.get('escalation_intent', {}).get('at')
            if stamp and datetime.fromisoformat(stamp).timestamp() > cutoff:
                used += 1
        if used >= settings.get('owner_escalation_max_per_hour', 6):
            reason = 'capped'
    return dict(items=items, owner_open_id=owner, forwarded=reason is None, reason=reason)


def numbered(items):
    return '\n'.join(f'{index}. {item}' for index, item in enumerate(items, 1))


def plain(text):
    return {'tag':'div', 'text':{'tag':'plain_text', 'content':text}}


def mention(owner):
    return {'tag':'div', 'text':{'tag':'lark_md', 'content':f'<at id={owner}></at>'}}


def group_tail(decision, label):
    tail = [{'tag':'hr'}]
    if decision['forwarded']:
        tail.append(mention(decision['owner_open_id']))
    verb = '已转给' if decision['forwarded'] else '需要'
    tail.append(plain(f'以下几项{verb}{label}确认：\n' + numbered(decision['items'])))
    return tail


def text_mention(target):
    return f'<at user_id="{target}"></at>'


def text_tail(decision, label):
    if decision['forwarded']:
        heading = '以下几项已转给 ' + text_mention(decision['owner_open_id']) + ' 确认：'
    else:
        heading = f'以下几项需要{label}确认：'
    return '\n\n' + heading + '\n' + numbered(decision['items'])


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
        prefix = ':'.join(parts.split(':', 2)[:2])
        if not re.fullmatch(r'[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+',prefix) or clean(prefix) != prefix:
            return None
        prefixes.add(prefix)
    return prefixes.pop() if len(prefixes) == 1 else None


def dm_card(event, note, question, items, prefix, unknown, bot_reply=False, mention_back=None):
    asker = '机器人' if event['sender_class'] == 'guest_bot' else '群成员'
    place = '原话题' if event.get('thread_id') else '群里'
    if unknown:
        status = '群里的回复发送结果未确认。'
    elif bot_reply:
        status = f'已在{place}回复' + ('并 ＠ 了对方。' if mention_back else '。')
    else:
        status = f'已在{place}回复并 ＠ 了你。'
    elements = [
        {'tag':'note', 'elements':[{'tag':'plain_text', 'content':note}]}, {'tag':'hr'},
        plain('提问方：' + asker), plain('原话：' + clean(question[:300])[:300]),
        plain('待你确认：\n' + numbered(items)), plain(status),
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
    return f'\n待{label}确认\n' + numbered(decision['items']) + '\n' + state + '\n'
