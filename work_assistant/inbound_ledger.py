"""Private, host-independent projections of accepted inbound exchanges."""
from datetime import date, datetime
import fcntl
import os
from pathlib import Path
import re

from . import inbound_escalation as escalation
from .hosts.base import ProtocolError, private_write
from .inbound_guest import FAILURES
from .inbound_transport import MAX_LINE
from .message_cards import parse_card
from .util import FEISHU_ID, digest, dumps, strict_json


# The engine sends these texts when a run produced nothing to deliver.
GROUP_FAILURE = '深度处理未完成，详情见本地记录。'
AGENT_STOPPED = '深度处理未正常结束，请查看 agent {}。'
RESULT_MISSING = '深度处理已结束，但没有可读且可核对的结果；请查看 agent {}。'
PROCESSING_FAILED = '处理遇到问题，请检查本地记录 {}；未重新派发或重发操作。'
LAUNCH_UNCONFIRMED = ('没有查到这次深度任务，已停止等待，也没有重新派发。原任务仍可能稍后启动，但答案不会发到这里。'
                      '重新提问前，请先在 Paseo 当天的工作区查看，否则可能同时跑两个。')
HOST_UNAVAILABLE = '暂时连不上 Paseo，这次深度任务没有启动。请确认 Paseo 正在运行后重新提问。'
WORKSPACE_AMBIGUOUS = '当天的群聊记录在 Paseo 里有多个工作区，这次深度任务没有启动。请只留一个，归档其余的，再重新提问。'
EMPTY_ANSWER = '未取得可显示的回答。'
UNSAFE_ANSWER = '回答包含无法展示的内容，已省略。'
# Older records keep the wording that was delivered at the time.
FAILURE_NOTICE = re.compile('|'.join(re.escape(text).replace(re.escape('{}'), r'\S+') for text in (
    GROUP_FAILURE, AGENT_STOPPED, RESULT_MISSING, PROCESSING_FAILED, LAUNCH_UNCONFIRMED,
    HOST_UNAVAILABLE, WORKSPACE_AMBIGUOUS, EMPTY_ANSWER, UNSAFE_ANSWER,
    '未取得可用的只读分析结果，请联系管理员检查。', '处理超时，请缩小问题范围后再试',
    *(text for _, text in FAILURES.values()))))
TERMINAL = {'completed', 'final_unknown', 'final_failed', 'needs_user', 'resolved_absent'}


def clean(text):
    text = re.sub(r'<at\b[^>]*>.*?</at>', '', text, flags=re.I | re.S)
    return FEISHU_ID.sub('[已隐藏]', text)


def short(text, limit=28):
    return ' '.join(re.sub(r'[^\w +？?!，。.-]', ' ', clean(text)).split())[:limit]


def unanswered(data, answer):
    """A diagnostic flag alone is not enough: a frozen real answer may still go out."""
    if answer is None:
        return bool(data.get('guest_failure') or data.get('diagnostic_final'))
    return bool(data.get('guest_failure') or FAILURE_NOTICE.fullmatch(answer.strip()))


def delivery(data, answer=None):
    """Map journal state, including unresolved and proven-unsent outcomes, in one place."""
    status = data.get('group_delivery_result') or data['status']
    if status == 'final_failed':
        return '未完成', '## 回复（回复未发出）'
    if status == 'final_unknown':
        return '结果待确认', '## 回复'
    receipt = data.get('final_receipt') or data.get('notice_receipt') or {}
    if receipt.get('status') == 'completed' and receipt.get('verification_status') == 'verified':
        return '未答出' if unanswered(data, answer) else '已回复', '## 回复'
    if status in TERMINAL or status == 'ignored':
        return '未完成', '## 回复'
    return '处理中', '## 回复'


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.resolve() != path or not path.is_dir() or path.stat().st_mode & 0o077:
        raise ProtocolError('ledger directory must be private and local')


def atomic(path, body):
    private_write(path, body.encode('utf-8'), replace=True)


class Ledger:
    def __init__(self, engine):
        self.engine = engine
        self.root = Path(engine.settings.get('group_history_dir', engine.store.root / 'inbound-history'))

    def accepts(self, data):
        if data.get('accepted_at') is not None:
            accepted = data['status'] != 'ignored'
        else:
            # Older records lack the timestamp. Only accepted messages stored
            # their source text or reached a terminal state.
            accepted = bool(data.get('source_artifact')) or data['status'] in TERMINAL
        return (accepted and data.get('app_id') == self.engine.settings['expected_app_id']
                and (data['event'].get('chat_type') == 'group' or data.get('sender_class', 'owner') == 'owner'))

    def describe(self, event):
        local = self.engine.event_time(event)
        dm = event.get('chat_type') == 'p2p'
        title = self.engine._group_title(event) if event.get('chat_id') and not dm else ''
        group = '私聊' if dm else short(title.partition(' · ')[2], 24) or '群聊'
        kind = '私聊' if dm else '话题' if event.get('thread_id') else '群聊'
        return dict(local=local.isoformat(), group=group, kind=kind)

    def info(self, record):
        data = record['data']
        try:
            question = self.engine._text(record)
        except (KeyError, OSError, ValueError):
            question = ''
        event = data['event']
        if not event.get('create_time'):
            stamp = datetime.fromisoformat(data.get('created') or record['created']).timestamp()
            event = dict(event, create_time=str(int(stamp * 1000)))
        return dict(data.get('ledger') or self.describe(event), title=short(question) or '消息')

    def folder(self, info):
        day = datetime.fromisoformat(info['local']).date().isoformat()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.resolve() != self.root:
            raise ProtocolError('ledger root moved')
        folder = self.root / day
        private_dir(folder)
        return folder

    def _answer(self, record):
        data = record['data']
        field = 'notice' if data.get('notice_text_hash') else 'final'
        expected = data.get(field + '_text_hash')
        if not expected:
            return ''
        kind = data.get('notice_msg_type', 'interactive') if field == 'notice' else data.get('final_msg_type')
        card = kind == 'interactive'
        path = self.engine.store.root / 'inbound' / record['id'] / (field + ('.json' if card else '.txt'))
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_LINE:
            raise ProtocolError('invalid final artifact')
        raw = path.read_bytes()
        if digest(raw) != expected:
            raise ProtocolError('changed final artifact')
        text = raw.decode()
        if card:
            return next(e['text']['content'] for e in parse_card(text)['elements']
                        if e['tag'] == 'div' and e['text']['tag'] == 'plain_text')
        if data.get('bot_body_range'):
            start, end = data['bot_body_range']
            text = text[start:end]
        names = {p['id']: p['name'] for p in data.get('participants', [])}
        return re.sub(r'<at user_id="(ou_[A-Za-z0-9_-]+)"></at>',
                      lambda m: '@' + names[m[1]] if names.get(m[1]) else '', text).strip()

    def render(self, record, info):
        data = record['data']
        event = data['event']
        local = datetime.fromisoformat(info['local'])
        group, kind, title = info['group'], info['kind'], info['title']
        place = group if kind == '私聊' else group + ' · ' + kind
        asker = {'owner':'本人', 'guest_user':'群成员', 'guest_bot':'机器人'}[data.get('sender_class', 'owner')]
        try:
            answer = self._answer(record)
        except (KeyError, ValueError, OSError, StopIteration):
            answer = None
        status, heading = delivery(data, answer)
        topic = event.get('thread_id') or event.get('root_id') or event.get('message_id') or record['id']
        filename = f"{local:%H-%M-%S} · {group} · {kind} · {title} · {record['id'][8:16]}.md"
        row = dict(id=record['id'], file=filename, time=local.strftime('%H:%M:%S'), place=place,
                   topic_key=digest(topic), asker_class=asker, status=status, title=title,
                   deep_task=None, escalation=None)
        header = f'# {local:%Y-%m-%d %H:%M:%S} · {place} · {asker} · {status}'
        if data.get('final_truncated'):
            header += ' · 已截断'
        body = [header]
        try:
            question = self.engine._text(record) if data.get('source_artifact') else '（没有可显示的原文）'
            context = self.engine.context_block(record)
            history = data.get('history', {})
            if answer is None:
                raise ProtocolError('invalid final artifact')
            body.extend(['## 提问', question or '（图片）'])
            if context:
                lines = context.splitlines()[1:-1]
                quote = '\n'.join(lines).replace('reply_to ', '引用：').replace('root_id ', '话题原文：')
                body.append('\n'.join('> ' + line for line in quote.splitlines()))
            if history.get('count'):
                body.append(f"> 已读取{'话题' if history['scope'] == 'topic' else '最近对话'}历史 {history['count']} 条")
            body.extend([heading, answer or '（暂无回复）'])
        except (KeyError, ValueError, OSError, StopIteration):
            body.append('原始文件缺失或校验失败，仅保留记录摘要。')
        if data.get('escalation'):
            section = clean(escalation.history(data, escalation.owner_label(self.engine.settings)).strip())
            row['escalation'] = section.splitlines()[-1]
            body.append('## ' + section)
        if data.get('agent_id'):
            task = dict(id=clean(data['agent_id']), title=clean(data.get('task_title', title)))
            row['deep_task'] = task
            body.extend(['## 深度任务', task['title'] + ' · ' + task['id']])
        return row, clean('\n\n'.join(body)) + '\n'

    def write(self, record):
        info = self.info(record)
        folder = self.folder(info)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Ingest and delivery use separate connections and may update the same day.
            fcntl.flock(fd, fcntl.LOCK_EX)
            index = folder / 'index.json'
            if index.is_symlink() or (index.exists() and not index.is_file()):
                raise ProtocolError('invalid ledger index')
            rows = strict_json(index.read_text(encoding='utf-8')) if index.exists() else []
            row, body = self.render(record, info)
            others = [r for r in rows if r['id'] != row['id']]
            if any(r['file'] == row['file'] for r in others):
                raise ProtocolError('ledger filename collision')
            atomic(folder / row['file'], body)
            self._index(folder, others + [row])
        finally:
            os.close(fd)

    @staticmethod
    def _index(folder, rows):
        rows.sort(key=lambda row: (row['time'], row['id']), reverse=True)
        atomic(folder / 'index.json', dumps(rows) + '\n')

    def _incomplete(self, record):
        """True when an old export holds text that the regenerated file cannot."""
        try:
            self.engine._text(record)
            self.engine.context_block(record)
            return not self._answer(record)
        except (KeyError, ValueError, OSError, StopIteration):
            return True

    def rebuild(self, day=None, apply=False):
        if day is not None and date.fromisoformat(day).isoformat() != day:
            raise ValueError('expected YYYY-MM-DD')
        groups = {}
        for record in self.engine.records():
            if not self.accepts(record['data']):
                continue
            info = self.info(record)
            key = info['local'][:10]
            if day is None or key == day:
                groups.setdefault(key, []).append((record, info))
        # Match only names produced by the old export, never arbitrary user notes.
        old = [p for p in self.root.glob('*.txt') if not p.is_symlink() and p.is_file()
               and re.fullmatch(r'\d{4}-\d\d-\d\d \d\d-\d\d-\d\d · .* · [a-f0-9]{8}\.txt', p.name)
               and (not day or p.name.startswith(day + ' '))]
        # An export without a regenerated record may be the only copy of its exchange.
        written = {record['id'][8:16]: record for records in groups.values() for record, _ in records}
        replaced = [p for p in old if p.stem[-8:] in written]
        missing = sum(self._incomplete(written[p.stem[-8:]]) for p in replaced)
        if apply:
            for records in groups.values():
                rows = []
                for record, info in records:
                    folder = self.folder(info)
                    row, body = self.render(record, info)
                    if any(r['file'] == row['file'] for r in rows):
                        raise ProtocolError('ledger filename collision')
                    atomic(folder / row['file'], body)
                    rows.append(row)
                self._index(folder, rows)
            for path in replaced:
                legacy = self.root / '_legacy'
                private_dir(legacy)
                dest = legacy / path.name
                # A same-name backup must never be replaced.
                if dest.exists() or dest.is_symlink():
                    raise ProtocolError('legacy backup exists')
                path.rename(dest)
        return dict(applied=apply, days={d:len(v) for d,v in groups.items()},
                    legacy=len(replaced) - missing, legacy_source_missing=missing, kept=len(old) - len(replaced))
