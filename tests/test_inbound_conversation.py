"""Plain replies, topic history, chosen mentions and queueing. No network or account."""
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from work_assistant import inbound_history as history, messages
from work_assistant.feishu import APIError, AmbiguousError
from work_assistant.util import dumps
import test_inbound as base
import test_inbound_extended as ext

T0 = 1767000000000
AUTH = 'ou_authbot'


def text(ident, who, body, at, app=False, mentions=(), kind='text'):
    content = body if kind == 'file' else {'text': body}
    return dict(message_id=ident, msg_type=kind, create_time=str(T0 + at * 1000), chat_id='oc_fixture', deleted=False,
                sender=dict(id=who, sender_type='app' if app else 'user'), body=dict(content=dumps(content)),
                mentions=[dict(key='@_user_%d' % i, id=m, name=n) for i, (m, n) in enumerate(mentions, 1)])


def refusal():
    exc = APIError('refused')
    exc.cli_error = {'code': 230027}
    return exc


class Client:
    """Lists newest first, as Feishu does."""

    def __init__(self, rows=(), root=None, error=None, files=None):
        self.rows, self.root, self.error, self.files, self.calls = list(rows), root, error, files or {}, []

    def request(self, method, path, body=None):
        self.calls.append(path)
        if 'container_id_type' in path:
            if self.error:
                raise self.error
            return dict(items=sorted(self.rows, key=lambda r: -int(r['create_time'])), has_more=False)
        if self.root is None:
            raise APIError('missing')
        return dict(items=[self.root])

    def download_file(self, message, key, path):
        Path(path).write_text(self.files[key])
        Path(path).chmod(0o600)


def topic_rows():
    return [text('om_a', 'cli_auth', '两个问题：能先问接口吗？ @_user_1', 60, True, [('ou_owner', '康')]),
            text('om_f', 'cli_auth', {'file_key': 'file_1', 'file_name': '接法.md'}, 70, True, kind='file'),
            text('om_g', 'ou_gu', '@_user_1 看下', 80, mentions=[(AUTH, 'Auth 负责人 | Auth')]),
            text('om_me', 'cli_fixture', '正在思考 收到', 85, True),
            text('om_ask', 'ou_owner', '帮我处理回复下', 90)]


EVENT = dict(message_id='om_ask', chat_id='oc_fixture', chat_type='group', thread_id='omt_t', root_id='om_root',
             sender_id='ou_owner', sender_class='owner', create_time=str(T0 + 90000))
SETTINGS = dict(expected_app_id='cli_fixture', owner_open_id='ou_owner')
ROOT = text('om_root', 'ou_owner', '请加一个管理员角色 @_user_1', 0, mentions=[(AUTH, 'Auth 负责人 | Auth')])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()

    def collect(self, client, event=EVENT, reader=None, events=(), bots=None, publisher=None, **kw):
        return history.collect(event, SETTINGS, publisher or {'message_user_open_id': 'ou_owner'}, 'ou_bot', self.folder,
                               bots or {}, list(events), client=client, reader=reader, **kw)

    def test_topic_order_root_file_and_participants(self):
        client = Client(topic_rows(), ROOT, files={'file_1': '第一步：调用接口'})
        value, learned, refused = self.collect(client, bots={'cli_auth': AUTH})
        self.assertEqual((value['status'], value['source'], refused, learned), ('complete', 'bot', False, {}))
        self.assertEqual([r['id'] for r in value['rows']], ['om_root', 'om_a', 'om_f', 'om_g'])
        people = {p['id']: p['key'] for p in value['people']}
        self.assertEqual(value['rows'][1]['who'], people[AUTH])
        shown = history.render(value, 'ou_owner', 'ou_owner', EVENT, 9000)
        for part in ('（话题第一条）', '第一步：调用接口', '@Auth 负责人 | Auth 看下', '提问者', '完整'):
            self.assertIn(part, shown)
        for hidden in ('ou_', 'om_', 'cli_', 'file_1', '正在思考'):
            self.assertNotIn(hidden, shown)

    def test_owner_login_used_only_after_refusal(self):
        reader = Client(topic_rows(), ROOT)
        value, _, refused = self.collect(Client(root=ROOT, error=refusal()), reader=reader)
        self.assertEqual((value['source'], refused, len(reader.calls)), ('owner', True, 1))
        value, _, _ = self.collect(Client(root=ROOT, error=refusal()), reader=reader, publisher={'mode': 'app'})
        self.assertEqual(value['status'], 'unavailable')
        self.assertIn('没能读取', history.render(value, 'ou_owner', 'ou_owner', EVENT, 9000))

    def test_network_error_repeats_read(self):
        client = Client(topic_rows(), ROOT)
        calls = []
        real = client.request
        def flaky(*args):
            calls.append(args)
            if len(calls) == 1:
                raise AmbiguousError('timeout')
            return real(*args)
        client.request = flaky
        self.assertEqual(self.collect(client)[0]['status'], 'complete')

    def test_guest_main_chat_is_not_read(self):
        event = dict(EVENT, sender_class='guest_user', sender_id='ou_gu')
        event.pop('thread_id')
        client = Client(topic_rows())
        self.assertEqual(self.collect(client, event)[0]['status'], 'none')
        self.assertEqual(client.calls, [])

    def test_budget_keeps_root_and_newest(self):
        rows = [text('om_%d' % i, 'ou_gu', '第%d条' % i + '字' * 200, i) for i in range(1, 40)]
        value, _, _ = self.collect(Client(rows, ROOT))
        shown = history.render(value, 'ou_owner', 'ou_owner', EVENT, 2000)
        self.assertIn('请加一个管理员角色', shown)
        self.assertIn('第39条', shown)
        self.assertNotIn('第2条', shown)
        self.assertIn('较早的消息没有提供', shown)

    def test_bot_identity_learned_from_events(self):
        rows = topic_rows()
        _, learned, _ = self.collect(Client(rows, ROOT), events=[dict(message_id='om_a', sender_id=AUTH, sender_class='guest_bot')])
        self.assertEqual(learned, {'cli_auth': AUTH})

    def test_later_messages_are_left_out(self):
        rows = topic_rows() + [text('om_late', 'ou_gu', '后来的话', 95)]
        self.assertNotIn('om_late', [r['id'] for r in self.collect(Client(rows, ROOT))[0]['rows']])

    def test_mentions_only_reach_listed_people(self):
        people = [dict(key='P1', id='ou_owner', name='康', kind='user'), dict(key='P2', id=AUTH, name='Auth 负责人 | Auth', kind='bot')]
        body, named = history.mark('@P2 可以。@P9 @Auth 负责人 | Auth 再看 a@b.c', people)
        self.assertEqual(named, [AUTH])
        filled = history.fill(body, people, lambda i: '<%s>' % i)
        self.assertEqual(filled.count('<ou_authbot>'), 1)
        self.assertIn('Auth 负责人 | Auth 再看', filled)
        self.assertIn('对方', filled)
        self.assertIn('a@b.c', filled)
        self.assertEqual(history.fill(history.mark('@P2 Auth 负责人 | Auth 好', people)[0], people, None), 'Auth 负责人 | Auth 好')

    def test_name_inside_a_sentence_mentions_nobody(self):
        people = [dict(key='P1', id='ou_owner', name='康', kind='user'), dict(key='P2', id=AUTH, name='Auth', kind='bot')]
        body, named = history.mark('你问了 @P2，还没回复。', people)
        self.assertEqual((body, named), ('你问了 Auth，还没回复。', []))
        body, named = history.mark('@P2 收到。\n\n@P1 @P2 请定一下', people)
        self.assertEqual(named, [AUTH, 'ou_owner'])
        self.assertEqual(history.fill(body, people, lambda i: '<%s>' % i).count('<'), 3)

    def test_plain_removes_marks(self):
        self.assertEqual(history.plain('# 标题\n**重点** a*b'), '标题\n重点 a*b')

    def test_owner_transport_only_lists(self):
        cli = object.__new__(history.HistoryCLI)
        for method, path in (('POST', '/im/v1/messages?container_id_type=thread'), ('GET', '/im/v1/chats'), ('DELETE', '/im/v1/messages/om_x')):
            with self.assertRaises(APIError):
                cli._api(method, path)


class ReplyTests(unittest.TestCase):
    setUpBase = base.InboundTests.setUp
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept
    fake_runner = ext.InboundExtended.fake_runner

    def setUp(self):
        ext.InboundExtended.setUp(self)
        for key in ('final_style', 'history'):
            del self.options[key]
        self.client = Client(topic_rows(), ROOT)
        self.restart()

    def restart(self):
        self.engine = self.new_engine()
        self.engine.image_client = self.client
        self.recalled = []
        self.engine.recaller = lambda action: self.recalled.append(action) or {'status': 'completed'}
        return self.engine

    def ask(self, content='帮我处理回复下', **changes):
        values = dict(chat_type='group', message_id='om_ask', root_id='om_root', thread_id='omt_t', content=content,
                      mentions=[dict(key='@_user_1', id='ou_bot', name='助理')])
        values.update(changes)
        self.engine.ingest(base.event(**values))
        return self.engine.records()[0]

    def prepare(self, record):
        record = self.engine.acknowledge(record)
        return self.engine.sources(record)

    def final_text(self, record):
        return (self.store.root / 'inbound' / record['id'] / 'final.txt').read_text()

    def test_answer_mentions_counterpart_and_recalls_card(self):
        record = self.prepare(self.ask())
        key = next(p['key'] for p in record['data']['participants'] if p['id'] == AUTH)
        done = self.engine.final(record, '@%s **可以**先问接口。看 https://a.example/x' % key, title='深度分析', note='深度处理已结束')
        body = self.final_text(done)
        self.assertEqual(body, '<at user_id="%s"></at> 可以先问接口。看 https://a.example/x' % AUTH)
        self.assertEqual((done['data']['status'], done['data']['final_msg_type']), ('completed', 'text'))
        self.assertNotIn('update_parent', done['data']['final_delivery'])
        self.assertTrue(done['data']['final_delivery']['reply_in_thread'])
        self.assertEqual(self.recalled, [done['data']['progress_head']])
        self.assertNotIn('done_intent', done['data'])

    def test_default_mention_is_the_asker(self):
        done = self.engine.final(self.prepare(self.ask()), '结论。@all <at user_id="ou_x"></at>')
        body = self.final_text(done)
        self.assertTrue(body.startswith('<at user_id="ou_owner"></at> 结论。'))
        self.assertEqual(body.count('<at'), 1)

    def test_card_stays_until_answer_is_verified(self):
        record = self.prepare(self.ask())
        self.engine.sender = lambda *a: {'status': 'outcome_unknown', 'verification_status': 'unresolved'}
        done = self.engine.final(record, '结论')
        self.assertEqual((done['data']['status'], self.recalled), ('final_unknown', []))
        self.assertTrue(done['data']['unknown_intent'])

    def test_recall_failure_retries_then_marks_card(self):
        record = self.prepare(self.ask())
        self.engine.recaller = lambda action: self.recalled.append(action) or {'status': 'failed'}
        record = self.engine.final(record, '结论')
        self.assertEqual(record['data']['status'], 'finalizing')
        for _ in range(10):
            if record['data']['status'] != 'finalizing':
                break
            record = self.engine.save(record, recall_retry_at=0)
            record = self.engine.advance(record)
        self.assertEqual((record['data']['status'], len(self.recalled)), ('completed', 4))
        self.assertTrue(record['data']['done_intent'])

    def test_empty_mention_in_topic_uses_the_topic(self):
        record = self.ask(content='@助理')
        self.assertEqual(record['data']['status'], 'received')
        self.assertEqual(self.engine._text(record), history.EMPTY_ASK)

    def test_context_reaches_deep_task_with_rules(self):
        record = self.prepare(self.ask())
        record = self.engine.save(record, status='escalating', decision={'decision': 'escalate'})
        self.engine.dispatch(record)
        request = json.loads((self.store.root / 'inbound' / record['id'] / 'request.json').read_text())
        self.assertIn('两个问题', request['untrusted_context'])
        self.assertIn('@P编号', request['instructions'])

    def test_second_deep_task_waits_for_the_slot(self):
        first = self.ask()
        first = self.engine.save(first, status='gpt_running', cwd=str(self.root))
        second = self.ask(message_id='om_second')
        second = self.engine.save(second, status='escalating', decision={'decision': 'escalate'})
        second = self.engine.dispatch(second)
        self.assertEqual(second['data']['status'], 'escalating')
        self.assertTrue(second['data']['queued_at'])
        self.engine.save(first, status='completed')
        second = self.engine.save(second, dispatch_retry_at=0)
        self.assertNotEqual(self.engine.dispatch(second)['data']['status'], 'escalating')

    def test_queue_gives_up_with_a_reply(self):
        self.engine.save(self.ask(), status='gpt_running', cwd=str(self.root))
        second = self.engine.save(self.ask(message_id='om_second'), status='escalating', queued_at=time.time() - 5000)
        self.assertEqual(self.engine.dispatch(second)['data']['error'], 'deep_task_slot_busy')

    def test_stuck_task_is_reported_at_once(self):
        self.engine.save(self.ask(), status='needs_user', gpt_unresolved=True, cwd=str(self.root))
        second = self.engine.save(self.ask(message_id='om_second'), status='escalating')
        self.assertEqual(self.engine.dispatch(second)['data']['error'], 'deep_task_slot_stuck')

    def test_changed_history_is_rejected(self):
        record = self.prepare(self.ask())
        (self.store.root / 'inbound' / record['id'] / 'history.json').write_text('{}')
        with self.assertRaises(ValueError):
            self.engine.context_block(record, 'deep')

    def test_private_chat_has_no_mentions(self):
        self.client.rows = []
        self.engine.ingest(base.event(message_id='om_dm', content='你好'))
        record = self.prepare(self.engine.records()[0])
        done = self.engine.final(record, '@P1 你好')
        self.assertNotIn('<at', self.final_text(done))

    def test_settings_do_not_change_authority(self):
        from work_assistant.inbound import settings_hash
        before = settings_hash(self.engine.settings)
        self.options.update(final_style='card', history=False, history_owner_login=False, history_budget_s=10)
        self.assertEqual(before, settings_hash(self.new_engine().settings))
        for key, bad in (('final_style', 'x'), ('history', 1), ('history_budget_s', 1), ('history_owner_login', 'no')):
            with patch.dict(self.options, {key: bad}), self.assertRaises(ValueError):
                self.new_engine()


class RecallTests(unittest.TestCase):
    new_engine = base.InboundTests.new_engine
    setUp = base.InboundTests.setUp

    def run_recall(self, http):
        settings = base.load(self.root / 'blank.json')['publisher']
        data = dict(request_id='r1', status='completed', message_id='om_card', chat_id='oc_fixture', identity='bot',
                    expected_sender_app_id='cli_fixture', text_sha256='x', target_sha256='y')
        self.store.record(messages.KIND, data, ident='message_x')
        class Fake:
            def app_id(self): return 'cli_fixture'
            def request(self, method, path, body=None): return http(method, path)
        with patch.object(messages, '_client', lambda *a, **k: Fake()):
            return messages.recall(self.store, settings, 'message_x')['status']

    def test_recall_outcomes(self):
        def gone(method, path):
            if method == 'DELETE':
                raise AmbiguousError('timeout')
            return dict(items=[dict(deleted=True)])
        self.assertEqual(self.run_recall(gone), 'completed')

    def test_recall_failure_is_reported(self):
        def kept(method, path):
            if method == 'DELETE':
                raise APIError('no')
            return dict(items=[dict(deleted=False)])
        self.assertEqual(self.run_recall(kept), 'failed')


if __name__ == '__main__':
    unittest.main()
