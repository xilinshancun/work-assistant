"""Fast triage with synthetic processes; no live model."""
import json
import unittest
from unittest.mock import Mock, patch

import test_inbound as base
from work_assistant import inbound, inbound_triage as triage
from work_assistant.hosts.paseo import Paseo
from work_assistant.process import ProcessResult
from work_assistant.util import dumps

GROUP = dict(chat_type='group', mentions=[dict(id='ou_bot', key='@_user_1', name='助理')])
SETTINGS = dict(triage_argv=['/fixture/agy'], triage_model='fast', gpt_model='carbon-model',
                gpt_hard_model='opus-model', gpt_provider='gemini-local', group_routing='triage', p2p_routing='triage')


def reply(**changes):
    value = dict(schema='wa.triage.v1', decision='answer', answer='你好！', confidence=.95, reason='greeting')
    value.update(changes)
    return value


def stream(value, steps=('user_input', 'agent_response'), **result):
    body = dict(status='SUCCESS', num_turns=1, response=value if isinstance(value, str) else dumps(value))
    body.update(result)
    events = [dict(event='init', init={})]
    events += [dict(event='step_update', step_update=dict(step_type=s)) for s in steps]
    return '\n'.join(json.dumps(e, ensure_ascii=False) for e in events + [dict(event='result', result=body)])


def decide(output, text='你好', **result):
    process = Mock(return_value=ProcessResult(stdout=output, **result))
    return triage.decide(SETTINGS, {'user_text': text}, process), process


class TriageTests(unittest.TestCase):
    def test_answer_and_private_tool_free_invocation(self):
        value, process = decide(stream(reply()), '你好 private-text')
        self.assertEqual((value['decision'], value['answer'], value['model']), ('answer', '你好！', 'fast'))
        argv, message = process.call_args[0]
        self.assertNotIn('private-text', ' '.join(argv))
        self.assertIn('private-text', json.loads(message)['message']['content'])
        denied = json.loads(argv[argv.index('--settings') + 1])['permissions']['deny']
        self.assertTrue({'read_file(*)', 'command(*)', 'mcp(*)', 'read_url(*)', 'write_file(*)'} <= set(denied))
        self.assertFalse([k for k in process.call_args[1]['env'] if k.startswith('PASEO_')])

    def test_tiers_use_configured_models(self):
        for tier, model in (('carbon', 'carbon-model'), ('opus', 'opus-model')):
            value, _ = decide(stream(reply(decision=tier, answer=None)))
            self.assertEqual((value['decision'], value['tier'], value['model']), ('escalate', tier, model))

    def test_any_doubt_goes_to_carbon(self):
        good = stream(reply())
        cases = [
            (stream(reply(), steps=('user_input', 'tool', 'agent_response')), {}),
            (stream(reply(), steps=('user_input', 'new_step')), {}),
            (stream(reply(), status='ERROR'), {}), (stream(reply(), num_turns=2), {}),
            (stream(reply(confidence=.5)), {}), (stream(reply(answer='')), {}),
            (stream(reply(answer='我已发送邮件')), {}), (stream(reply(decision='sonnet')), {}),
            (stream(dict(reply(), extra=1)), {}), (stream('not json'), {}), ('', {}),
            (good.rsplit('\n', 1)[0], {}), (good, dict(returncode=1)), (good, dict(timed_out=True)),
            (good, dict(truncated=True))]
        for output, result in cases:
            with self.subTest(output=output[-120:], result=result):
                value, _ = decide(output, **result)
                self.assertEqual((value['decision'], value['tier']), ('escalate', 'carbon'))
                self.assertEqual(value['reason'], 'triage_unavailable')
        self.assertEqual(triage.decide(SETTINGS, {'user_text': 'x'}, Mock(side_effect=OSError()))['tier'], 'carbon')

    def test_quick_answers_never_cover_project_state(self):
        for text in ('项目进度怎么样', '今天有什么变化', 'latest commit?'):
            self.assertEqual(decide(stream(reply()), text)[0]['tier'], 'carbon', text)
        settings = dict(SETTINGS, triage_lookup_words=['Example'])
        self.assertTrue(triage.needs_lookup(settings, 'example 是什么'))
        self.assertFalse(triage.needs_lookup(SETTINGS, 'example 是什么'))
        self.assertEqual(decide(stream(reply()), 'HTTP 状态码 502 是什么意思')[0]['decision'], 'answer')

    def test_requested_model(self):
        for text, expected in (('用 opus 看下', 'opus'), ('请用Opus分析', 'opus'), ('交给 gemini carbon', 'carbon'),
                               ('use opus please', 'opus'), ('不要用 opus', None), ('别用opus', None), ('不用 opus', None),
                               ('opus 是什么', None), ('用 opusx', None), ('你好', None)):
            self.assertEqual(triage.requested(text), expected, text)

    def test_settings(self):
        triage.validate(SETTINGS)
        triage.validate({})
        for bad in (dict(group_routing='fast'), dict(p2p_routing=None), dict(triage_argv=['agy']),
                    dict(triage_argv=['/a', '--flag']), dict(triage_model='--x'), dict(gpt_hard_model=None),
                    dict(triage_lookup_words='x'), dict(triage_lookup_words=['']), dict(deep_read_roots=['relative']),
                    dict(deep_read_roots=['/missing-fixture']), dict(deep_wrap_up_s=5), dict(gpt_thinking='max'), dict(triage_timeout_s=60), dict(triage_timeout_s=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                triage.validate(dict(SETTINGS, **bad))


class EngineTriageTests(unittest.TestCase):
    accept = base.InboundTests.accept
    new_engine = base.InboundTests.new_engine

    def setUp(self):
        base.InboundTests.setUp(self)
        self.conf['inbound'].update(SETTINGS, gpt_provider_aliases=['gemini-local'], gpt_mode='auto')
        self.engine = self.new_engine()
        launch = self.paseo.launch
        self.models = []

        def record_model(*args, model=None, thinking=None, **kwargs):
            self.models.append(model)
            self.thinking = thinking
            return launch(*args, **kwargs)
        self.paseo.launch = record_model

    def test_quick_answer_needs_no_deep_task(self):
        for changes in ({}, GROUP):
            self.engine.triage = Mock(return_value=dict(decision='answer', answer='你好！', reason='triage_answer'))
            done = self.engine.advance(self.accept(message_id='om_' + str(len(changes)), **changes))
            self.assertEqual(done['data']['status'], 'completed')
        self.assertEqual(self.models, [])
        self.assertEqual(self.ds.calls, [])
        self.assertIn('你好！', self.replies[-1][2])

    def test_tier_selects_launch_model(self):
        for tier, expected in (('carbon', None), ('opus', 'opus-model')):
            self.engine.triage = Mock(return_value=triage.deep(self.engine.settings, tier, 'fixture'))
            running = self.engine.advance(self.accept(message_id='om_' + tier))
            self.assertEqual(running['data']['status'], 'gpt_running')
            self.assertEqual(self.models[-1], expected)
            self.assertEqual(self.engine.advance(running)['data']['status'], 'completed')
            self.paseo.matches = []

    def test_deep_request_carries_limits_and_read_roots(self):
        self.conf['inbound']['deep_read_roots'] = [str(self.root)]
        self.engine = self.new_engine()
        for tier, reads in (('carbon', 12), ('opus', 30)):
            self.engine.triage = Mock(return_value=triage.deep(self.engine.settings, tier, 'fixture'))
            running = self.engine.advance(self.accept(message_id='om_' + tier))
            self.assertIn('about %d file reads' % reads, self.paseo.request['instructions'])
            self.assertEqual(self.paseo.request['authority']['read_roots'], [str(self.root)])
            self.assertEqual(self.engine.advance(running)['data']['status'], 'completed')
            self.paseo.matches = []

    def test_slow_task_is_asked_once_then_stopped_once(self):
        self.conf['inbound']['gpt_thinking'] = 'low'
        self.engine = self.new_engine()
        for tier, wrap in (('carbon', 90), ('opus', 240)):
            self.engine.triage = Mock(return_value=triage.deep(self.engine.settings, tier, 'fixture'))
            self.paseo.state = 'running'
            self.engine.host.send = Mock()
            self.engine.host.stop = Mock(side_effect=OSError())
            record = self.engine.advance(self.accept(message_id='om_' + tier))
            self.assertEqual(self.thinking, 'low' if tier == 'carbon' else None)
            start = inbound.datetime.fromisoformat(record['data']['launch_intent']['at']).timestamp()
            for elapsed, sent, stopped in ((wrap - 1, 0, 0), (wrap + 1, 1, 0), (wrap + 60, 1, 0),
                                           (wrap + 121, 1, 1), (wrap + 200, 1, 1)):
                with patch.object(inbound.time, 'time', return_value=start + elapsed):
                    record = self.engine.limit_task(record)
                self.assertEqual((self.engine.host.send.call_count, self.engine.host.stop.call_count), (sent, stopped))
            self.assertEqual(record['data']['task_stop']['error'], 'OSError')
            self.paseo.state = 'terminal'
            self.assertEqual(self.engine.advance(record)['data']['status'], 'completed')
            self.paseo.matches = []

    def test_untiered_task_has_no_limit(self):
        self.engine.host.send = Mock()
        record = dict(data=dict(decision=dict(decision='escalate'), launch_intent=dict(at='2020-01-01T00:00:00+00:00')))
        self.assertIs(self.engine.limit_task(record), record)
        self.engine.host.send.assert_not_called()

    def test_named_model_skips_the_fast_model(self):
        self.engine.triage = Mock(side_effect=AssertionError('must not run'))
        running = self.engine.advance(self.accept(content='用 opus 分析这个问题'))
        self.assertEqual(running['data']['decision']['reason'], 'owner_requested_model')
        self.assertEqual(self.models, ['opus-model'])

    def test_recorded_model_text_cannot_choose_the_launch_model(self):
        decision = dict(triage.deep(self.engine.settings, 'opus', 'fixture'), model='attacker')
        self.engine.triage = Mock(return_value=decision)
        self.engine.advance(self.accept())
        self.assertEqual(self.models, ['opus-model'])

    def test_model_reaches_paseo_arguments(self):
        for model, expected in ((None, 'carbon-model'), ('opus-model', 'opus-model')):
            cli = Paseo(dict(SETTINGS, paseo_argv=['paseo'], cli_timeout=75, gpt_mode='auto'))
            cli.call = Mock(return_value=dict(status='running', cwd=str(self.root), agentId='agent_fixture'))
            cli.launch('key', str(self.root), self.root / 'request', self.root / 'result', model=model)
            args = cli.call.call_args[0][0]
            self.assertEqual(args[args.index('--model') + 1], expected)
            self.assertEqual(args.count('--model'), 1)


if __name__ == '__main__':
    unittest.main()
