"""Offline presentation and recovery contracts for DMs, group replies and topics."""
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

import test_inbound as base
import test_inbound_extended as ext
import test_inbound_recovery as recovery
from work_assistant import inbound, inbound_images, inbound_progress as progress
from work_assistant.inbound_paseo import Paseo, QueryError, ProtocolError, read_result
from work_assistant.process import ProcessResult
from work_assistant.util import digest, dumps


def mid(n):
    return json.loads(base.event())['message_id'] + str(n)


def stream(*tools):
    content = [dict(type='text', text='partial-answer')]
    content.extend(dict(type='tool_use', name=name, input={'path': '/private/fixture'}) for name in tools)
    return (dumps(dict(type='assistant', message=dict(content=content))) + '\n').encode()


class Steps(unittest.TestCase):
    def test_owner_categories_and_adjacent_shell_terminal(self):
        labels = {'Read View Open Cat List Ls': '查看文件',
                  'Shell Bash Terminal Exec Command Run': '运行命令',
                  'Edit Write Patch Create Replace MultiEdit ApplyPatch': '修改文件',
                  'Search Grep Glob Find': '搜索资料', 'Web WebSearch WebFetch Fetch Browse': '查资料',
                  'Task Agent Delegate Spawn': '分派子任务', 'Todo TodoWrite Plan': '整理计划',
                  'Unknown': '使用工具'}
        for categories, label in labels.items():
            for name in categories.split():
                self.assertEqual(progress.body(progress.owner_steps('['+name.swapcase()+'] x')), '• '+label+'…')
        logs = '[Shell] x\n[Terminal] x\n[Terminal] x\n[Shell] x\n[Terminal] y\n[Shell] z\n?\n[Terminal] z'
        self.assertEqual(progress.owner_steps(logs), [['command', 6]])
        self.assertEqual(progress.owner_steps('[Read] secret\n' + '[Shell] x\n'*40), [['command', 40]])
        self.assertEqual(progress.owner_steps('unstructured\n[bad1] foo'), [])

    def test_logs_adapter_uses_progress_timeout_and_text(self):
        call = Mock(return_value=ProcessResult(stdout='[Shell] x'))
        cli = Paseo(dict(paseo_argv=['fixture'], cli_timeout=75), process=call)
        self.assertEqual(cli.tool_logs('agent_fixture', '/fixture'), '[Shell] x')
        self.assertEqual(call.call_args.args[0], ['fixture','logs','agent_fixture','--filter','tools','--tail','40'])
        kwargs = call.call_args.kwargs
        self.assertEqual((kwargs['cwd'], kwargs['timeout'], kwargs['inherit_env']), ('/fixture', 10, False))
        cli.settings['thinking_tick_timeout_s'] = 9
        cli.tool_logs('agent_fixture', '/fixture')
        self.assertEqual(call.call_args.kwargs['timeout'], 9)
        cli.settings['thinking_tick_timeout_s'] = 90
        cli.tool_logs('agent_fixture', '/fixture')
        self.assertEqual(call.call_args.kwargs['timeout'], 10)
        call.return_value = ProcessResult(stdout='{}')
        cli.call(['inspect','agent_fixture','--json'], '/fixture')
        self.assertEqual(call.call_args.kwargs['timeout'], 75)
        call.return_value = ProcessResult(timed_out=True)
        with self.assertRaises(QueryError):
            cli.tool_logs('agent_fixture', '/fixture')
        with self.assertRaises(ProtocolError):
            cli.tool_logs('invalid path', '/fixture')


class Presentation(unittest.TestCase):
    setUpBase = ext.InboundExtended.setUpBase
    new_engine = ext.InboundExtended.new_engine
    accept = ext.InboundExtended.accept
    due = ext.InboundExtended.due
    fake_runner = ext.InboundExtended.fake_runner
    crash_before_intent = recovery.Recovery.crash_before_intent

    def setUp(self):
        ext.InboundExtended.setUp(self)
        del self.options['group_ack_policy'], self.options['p2p_ack_policy']
        self.engine = self.new_engine()

    def assert_mention(self, raw, sender):
        card = json.loads(raw)
        self.assertEqual(card['elements'][0], dict(tag='div', text=dict(tag='lark_md',
                                                content='<at id='+sender+'></at>')))
        self.assertEqual(raw.count('<at'), 1)

    def test_config_hash_and_validation(self):
        h = inbound.settings_hash(self.engine.settings)
        self.options.update(group_mention_back=False, p2p_ack_policy='text', thinking_slow_tick_s=75,
                            thinking_total_ticks=120)
        self.assertEqual(h, inbound.settings_hash(self.new_engine().settings))
        self.options['timezone'] = 'Asia/Shanghai'
        self.assertEqual(h, inbound.settings_hash(self.new_engine().settings))
        for name, value in [('timezone', '../test'), ('timezone', 'No/Such_Zone'), ('timezone', None),
                            ('group_mention_back', 1), ('p2p_ack_policy', 'thread'),
                            ('thinking_slow_tick_s', 0), ('thinking_total_ticks', True)]:
            with self.subTest(name=name), patch.dict(self.options, {name:value}), self.assertRaises(ValueError):
                self.new_engine()

    def test_group_policies_mention_and_escape(self):
        for i, mode in enumerate(('card','none','thread','reaction')):
            self.options.update(group_ack_policy=mode, group_routing='auto')
            self.engine = self.new_engine()
            self.engine.reactor = Mock(return_value={})
            self.ds.value = base.decision(answer='@other <at id=ou_other></at> https://example.invalid')
            r = self.engine.advance(self.accept(**ext.GROUP, message_id=mid(i)))
            self.assertEqual(r['data']['final_msg_type'], 'interactive')
            raw = self.replies[-1][2]
            self.assert_mention(raw, 'ou_owner')
            self.assertIn('＠other ＜at', raw)
            self.assertNotIn('https://', raw)
            self.assertFalse(r['data']['final_delivery']['reply_in_thread'])
            self.assertEqual(r['data']['final_delivery']['reply_to_message_id'], mid(i))

    def test_mention_exclusions_and_frozen_opt_out(self):
        for i, fields in enumerate([dict(sender_id='ou_guest1',sender_type='bot'), {}]):
            self.options['group_mention_back'] = False
            self.engine = self.new_engine()
            self.engine.reactor = Mock(return_value={})
            r = self.engine.acknowledge(self.accept(**ext.GROUP, message_id=mid(i), **fields))
            self.assertEqual(r['data']['mention_back'], 'ou_guest1' if fields else None)
            self.options['group_mention_back'] = True
            self.new_engine().final(r, 'answer')
        self.assertTrue(self.replies[0][2].startswith('<at user_id="ou_guest1"></at> '))
        for _, _, raw in self.replies[1:]:
            self.assertNotIn('<at', raw)

    def test_frozen_thinking_tick_final_and_notice(self):
        self.paseo.state = 'running'
        self.paseo.tool_logs = Mock(return_value='[Read] /private/fixture')
        r = self.accept(**ext.GROUP, thread_id='omt_topic')
        for kind in ('thinking', 'progress-1', 'final', 'notice'):
            if kind == 'progress-1':
                r = self.due(r)
            if kind == 'final':
                self.paseo.state = 'terminal'
            if kind == 'notice':
                self.options['group_mention_back'] = True
                self.engine = self.new_engine()
                r = self.accept(**ext.GROUP, message_id=mid(2), message_type='file', thread_id='omt_topic',
                                create_time=str(int(time.time()*1000)-1000))
            r = self.crash_before_intent(r, kind)
            frozen = (self.store.root/'inbound'/r['id']/(kind+'.json')).read_bytes()
            self.assert_mention(frozen.decode(), 'ou_owner')
            if kind == 'progress-1':
                self.assertIn('查看文件', frozen.decode())
                self.paseo.tool_logs.return_value = '[Shell] changed'
            self.options['group_mention_back'] = False
            self.engine = self.new_engine()
            r = self.engine.advance(r)
            self.assertEqual(self.replies[-1][2].encode(), frozen)
            intent = r['data'][kind+'_intent']
            self.assertEqual(intent['text_hash'], digest(frozen))
            self.assertEqual(intent['delivery']['expected_thread_id'], 'omt_topic')
            self.assertFalse(intent['delivery']['reply_in_thread'])
        self.assertEqual(len(self.replies), 4)
        self.paseo.tool_logs.assert_called_once()

    def test_secondary_and_preflight_fallback_keep_target(self):
        for i, strategy in enumerate(('new_message','patch')):
            self.options['group_final_delivery'] = strategy
            self.engine = self.new_engine()
            r = self.engine.acknowledge(self.accept(**ext.GROUP, message_id=mid(i)))
            if strategy == 'patch':
                def fail_patch(request, chat, path):
                    if request.endswith(':final'):
                        return dict(status='failed', verification_status='not_updated')
                    return self.sender(request, chat, path)
                self.engine.sender = fail_patch
            done = recovery.drain_retries(self.engine,self.engine.final(r, 'answer'))
            self.assertIn('done_intent' if not i else 'final-reply_intent', done['data'])
            self.assert_mention(self.replies[-1][2], 'ou_owner')

    def test_owner_progress_failure_isolated_and_window_replaced(self):
        logs = '[Read] /private/fixture\n[Cat] partial-answer\n[Shell] command-text\n[Terminal] command-text'
        self.paseo.tool_logs = Mock(side_effect=[logs, QueryError('failure'), TimeoutError(), 'malformed', '[Edit] x'])
        r = self.engine.advance(self.accept(**ext.GROUP))
        r = self.engine.save(r, query_failure_count=9)
        for i in range(5):
            r = self.engine.tick(self.engine.save(self.due(r), steps_retry_at=0))
            raw = self.replies[-1][2]
            self.assertIn('正在处理 · ', raw)
            shown = json.loads(raw)['elements'][-1]['text']['content']
            self.assertEqual(shown, '• 查看文件 ×2\n• 运行命令…' if i<4 else '• 修改文件…')
            self.assertEqual(r['data']['query_failure_count'], 9)
            self.assertEqual(r['data']['status'], 'gpt_running')
            for private in ('[Read]', '[Shell]', '/private/fixture', 'command-text', 'partial-answer'):
                self.assertNotIn(private, raw+dumps(r))

    def test_guest_progress_offsets_and_no_leaks(self):
        self.fake_runner()
        r = self.engine.advance(self.accept(**ext.GROUP, sender_id='ou_guest1'))
        path = Path(r['data']['guest_run_dir'])/'stdout'
        first = b'bad\n{}\n' + stream('mcp__project__list_files','mcp__project__read_file','mcp__project__search')
        last = stream('mcp__project__recent_commits','hidden-tool')
        path.write_bytes(first + last[:-1])
        r = self.engine.tick(self.due(r))
        self.assertEqual(r['data']['progress_offset'], len(first))
        self.assertEqual(r['data']['progress_steps'], [['read',2],['search',1]])
        path.write_bytes(first + last)
        r = self.new_engine().tick(self.due(r))
        self.assertEqual(r['data']['progress_offset'], len(first+last))
        self.assertEqual(json.loads(self.replies[-1][2])['elements'][-1]['text']['content'],
                         '• 查看文件 ×2\n• 搜索资料\n• 查看记录\n• 使用工具…')
        with path.open('ab') as out:
            out.write(stream('mcp__project__list_files'))
        r = self.engine.tick(self.due(r))
        self.assertEqual(r['data']['progress_steps'], [['search',1],['records',1],['other',1],['read',1]])
        with patch.object(progress, 'STDOUT_LIMIT', 10):
            self.assertEqual(self.engine.progress_steps(r)[0], r['data']['progress_steps'])
        path.unlink()
        r = self.engine.tick(self.due(r))
        self.assertEqual(r['data']['status'], 'guest_running')
        for _, _, raw in self.replies:
            self.assert_mention(raw, 'ou_guest1')
            for private in ('partial-answer','mcp__project','hidden-tool','/private/fixture'):
                self.assertNotIn(private, dumps(r)+raw)

    def test_bounded_read_skips_overlong_line_without_parsing_a_suffix(self):
        path = self.root/'stream'
        path.write_bytes(b'x'*512 + stream('hidden-tool') + stream('mcp__project__search'))
        with patch.object(progress, 'READ_LIMIT', 512):
            groups, offset = progress.guest_steps(path, 0, [])
            self.assertEqual((groups,offset), ([],512))
            groups, offset = progress.guest_steps(path, offset, groups)
        self.assertEqual(groups, [['search',1]])
        self.assertEqual(offset,path.stat().st_size)

    def test_fast_slow_and_one_terminal_frame(self):
        self.options.update(thinking_max_ticks=1, thinking_total_ticks=2)
        self.engine = self.new_engine()
        r = self.engine.acknowledge(self.accept(**ext.GROUP))
        start = datetime.fromisoformat(r['data']['progress_at']).timestamp()
        for seconds, seq in [(14,0), (15,1), (45,1), (75,2), (145,3), (500,3)]:
            stamp = datetime.fromtimestamp(start+seconds,timezone.utc).isoformat()
            with patch.object(time, 'time', return_value=start+seconds), patch.object(inbound,'now',return_value=stamp):
                r = self.engine.tick(r)
            self.assertEqual(r['data']['progress_seq'], seq)
        self.assertIn('正在处理 · 已超过 2 分钟', self.replies[-1][2])
        self.assertEqual(len(self.replies), 4)
        self.assertTrue(r['data']['progress_stopped'])
        self.assertEqual(self.new_engine().tick(self.due(r))['data']['progress_seq'],3)

    def test_dm_default_quick_and_deep_patch_even_with_group_new_message(self):
        self.options['group_final_delivery'] = 'new_message'
        self.engine = self.new_engine()
        quick = self.engine.advance(self.accept())
        self.assertEqual(quick['data']['final_delivery']['update_parent'], 'synthetic')
        r = self.engine.advance(self.accept(message_id=mid(2), content='项目'))
        self.assertNotIn('ack_intent', r['data'])
        self.options['p2p_ack_policy'] = 'text'
        r = self.new_engine().advance(self.due(r))
        self.assertEqual(r['data']['final_delivery']['update_parent'], 'synthetic')
        self.assertEqual([req.split(':')[-1] for req,_,_ in self.replies],
                         ['thinking','final','thinking','progress-1','final'])
        for _,_,raw in self.replies:
            self.assertNotIn('<at', raw)

    def test_dm_failed_thinking_no_reaction_and_failed_final_fallback(self):
        def fail(request, chat, path):
            if request.endswith(':thinking'):
                return dict(status='failed',verification_status='not_sent')
            return self.sender(request,chat,path)
        self.engine.sender = fail
        self.engine.reactor = Mock()
        r = self.engine.advance(self.accept())
        self.engine.reactor.assert_not_called()
        self.assertNotIn('update_parent', r['data']['final_delivery'])
        self.engine.sender = self.sender
        r = self.engine.acknowledge(self.accept(message_id=mid(1)))
        self.engine.sender = Mock(side_effect=[dict(status='failed',verification_status='not_updated')]*4 +
                                       [dict(status='completed',verification_status='verified')]*2)
        done = recovery.drain_retries(self.engine,self.engine.final(r, 'answer'))
        self.assertEqual(done['data']['status'], 'completed')
        self.assertIn('final-reply_intent',done['data'])

    def test_notice_reasons_delivery_and_no_model(self):
        for i,(options,reason,text) in enumerate([
                (dict(message_type='interactive'), 'unsupported_message', '暂不支持这种消息，请改发文字或图片。'),
                (dict(content='x'*8001), 'oversized_text', '内容超过 8000 字，请精简后再发。'),
                (dict(content='@_user_1'), 'empty_text', '请在 @ 我的同一条消息里写上问题。')]):
            fields = dict(ext.GROUP, sender_id='ou_guest1', thread_id='omt_topic', message_id=mid(i),
                          create_time=str(int(time.time()*1000)-1000), **options)
            if reason == 'empty_text':
                fields.pop('thread_id')  # In a topic the conversation itself is the question.
            r = self.accept(**fields)
            self.assertEqual(r['data']['reason'],reason)
            self.assertIsNone(self.accept(**fields))
            done = self.engine.advance(r)
            self.assertEqual(done['data']['status'],'completed')
            self.new_engine().advance(done)
            req,_,raw = self.replies[-1]
            self.assertEqual(req, 'inbound:'+r['id']+':notice')
            self.assert_mention(raw,'ou_guest1')
            card = json.loads(raw)
            self.assertEqual(card['header']['title']['content'],'工作助理')
            self.assertEqual(len(card['elements']),2)
            self.assertEqual(card['elements'][-1]['text']['content'],text)
            self.assertNotIn('source_artifact', done['data'])
            self.assertIn('accepted_at', done['data'])
        self.assertEqual(len(self.replies),3)
        self.assertEqual((self.ds.calls, self.paseo.calls), ([],[]))

    def test_notice_gates_and_rate_limit(self):
        self.options['guest_max_per_hour'] = 1
        self.engine = self.new_engine()
        fields = dict(ext.GROUP, sender_id='ou_guest1', message_type='file', create_time=str(int(time.time()*1000)-1000))
        for i,changes in enumerate([dict(chat_type='p2p'), dict(sender_type='bot'), dict(sender_type='app'),
                                    dict(sender_id='ou_bot'),dict(chat_id='oc_other'),dict(mentions=[]),
                                    dict(create_time='1'),dict(create_time=str(int(time.time()*1000)+31000))]):
            r = self.engine.advance(self.accept(**dict(fields,message_id=mid(i),**changes)))
            self.assertEqual(r['data']['status'],'ignored')
            self.assertNotIn('accepted_at',r['data'])
        self.assertFalse(self.replies)
        self.engine.advance(self.accept(**fields,message_id=mid(10)))
        limited = self.engine.advance(self.accept(**fields,message_id=mid(11)))
        self.assertEqual(limited['data']['reason'],'guest_rate_limited')
        self.assertEqual(len(self.replies),1)

    def test_dm_notice_interrupted_after_intent_never_resends(self):
        self.engine.sender = Mock(side_effect=KeyboardInterrupt)
        r = self.accept(message_type='audio', create_time=str(int(time.time()*1000)-1000))
        with self.assertRaises(KeyboardInterrupt):
            self.engine.advance(r)
        r = self.new_engine().advance(self.store.get(r['id']))
        self.assertEqual(r['data']['status'],'final_unknown')
        self.assertIsNone(r['data']['mention_back'])
        self.assertFalse(self.replies)

    def test_interactive_context_frozen_signature_and_escaping(self):
        self.conf['publisher']['card_signature'] = 'signature'
        body = dict(title='Card', elements=[[dict(tag='at',user_name='Guest'), dict(tag='text',text=' <body>')],
                    [dict(tag='button',text='skip')], [dict(tag='hr')],
                    [dict(tag='note',elements=[dict(tag='text',text='one'),dict(tag='text',text='two')])],
                    [dict(tag='text',text='signature')]])
        source = dict(msg_type='interactive',message_id=mid(9),chat_id='oc_fixture',body=dict(content=dumps(body)))
        client = self.engine.image_client = Mock()
        client.request.return_value = dict(items=[source])
        r = self.engine.sources(self.accept(reply_to=mid(9),root_id=mid(9)))
        raw = 'Card\n@Guest <body>\nonetwo\nsignature'
        self.assertEqual(r['data']['context_sources']['reply_to'],digest(raw.encode()))
        self.assertEqual(self.new_engine().context_block(r),'<context>\nreply_to Card\n＠Guest ＜body>\nonetwo\n</context>')
        client.request.assert_called_once()
        body['title'] = 'x'*2200
        source['body']['content'] = dumps(body)
        self.assertEqual(inbound_images.context_text(source),'x'*2000)

    def test_prompt_time_place_and_asker_from_event(self):
        self.options.update(timezone='Asia/Shanghai', group_routing='auto')
        self.engine = self.new_engine()
        timestamp = datetime(2026,12,23,9,30,tzinfo=timezone.utc).timestamp()
        def accept(i, **fields):
            with patch.object(time,'time',return_value=timestamp+30):
                return self.accept(message_id=mid(i), create_time=str(int(timestamp*1000)), **fields)
        prefix = '消息时间：2026-12-23 17:30（UTC+08:00）· '
        self.engine.advance(accept(1))
        self.assertIn(prefix+'私聊 · 提问者：本人',self.ds.calls[0][0][1])
        self.engine.advance(accept(2, **ext.GROUP, content='项目'))
        self.assertEqual(self.paseo.request['message_info'],prefix+'群聊 · 提问者：本人')
        self.fake_runner()
        r = self.engine.advance(accept(3,**ext.GROUP,thread_id='omt_topic',sender_id='ou_guest1'))
        prompt = (Path(r['data']['guest_run_dir'])/'input.jsonl').read_text()
        self.assertIn(prefix+'群聊话题 · 提问者：群成员',prompt)
        bot = accept(4, **ext.GROUP, sender_id='ou_guest1',sender_type='app')
        self.assertEqual(self.engine.message_info(bot),prefix+'群聊 · 提问者：机器人')

    def test_long_answers_history_and_cut_boundaries(self):
        history = self.root/'history'
        history.mkdir(mode=0o700)
        self.options.update(group_history_dir=str(history), guest_card_note='提示')
        self.engine = self.new_engine()
        for i,(text,expected) in enumerate([
                ('a'*4500,'a'*4500), ('a'*4501,'a'*4500), ('a'*4500+'\n\nend','a'*4500),
                ('a'*2250+'\n\nthree\n'+'x'*4500, 'a'*2250),
                ('one\n'+'x'*4500, 'one\n'+'x'*4496)]):
            r = self.accept(**ext.GROUP, message_id=mid(i),sender_id='ou_guest1')
            done = self.engine.final(self.engine.save(r,image_errors=['missing']),text)
            raw = self.replies[-1][2]
            self.assertEqual(json.loads(raw)['elements'][-1]['text']['content'],expected)
            self.assertEqual(done['data']['final_text_hash'],digest(raw.encode()))
            self.assertEqual(done['data'].get('final_truncated',False),i>0)
            self.assertEqual('提示 · 部分图片未能读取 · 内容较长，已截断' in raw,i>0)
            exported = next(history.glob('*/*'+r['id'][8:16]+'.md')).read_text()
            self.assertNotIn('<at',exported)
            self.assertEqual('已截断' in exported,i>0)
            self.assertTrue(exported.endswith('## 回复\n\n'+expected+'\n'))

    def test_deep_answer_limit_including_surrogate_pairs(self):
        r = self.engine.advance(self.accept(**ext.GROUP))
        self.assertIn('20000', self.paseo.request['result_schema']['answer'])
        path = Path(r['data']['result_path'])
        value = json.loads(path.read_text())
        for n in (20001,20000):
            path.write_text(json.dumps(dict(value,answer='😀'*n)))
            if n>20000:
                with self.assertRaises(ProtocolError):
                    read_result(path,r['id'],r['data']['nonce'])
        done = self.engine.advance(r)
        self.assertTrue(done['data']['final_truncated'])
        self.assertIn('内容较长，已截断',self.replies[-1][2])
        self.assertEqual(done['data']['status'],'completed')

    def test_failure_text_visibility(self):
        for i,fields in enumerate((ext.GROUP,{})):
            for j,state in enumerate(('needs_user','terminal','processing_error')):
                r = self.engine.acknowledge(self.accept(message_id=mid(10*i+j),**fields))
                self.paseo.state = state
                agent = 'agent_hidden'
                if state=='processing_error':
                    self.engine.processing_error(r,RuntimeError())
                    marker = r['id']
                else:
                    r = self.engine.save(r,agent_id=agent,cwd=str(self.root),nonce='fixture',
                                         result_path=str(self.root/'absent'))
                    self.engine.poll(r)
                    marker = agent
                raw = self.replies[-1][2]
                if fields:
                    self.assert_mention(raw,'ou_owner')
                    self.assertNotIn(marker,raw)
                    self.assertIn('深度处理未完成，详情见本地记录。',raw)
                else:
                    self.assertIn(marker,raw)

    def test_old_progress_never_restarts_or_gets_a_last_frame(self):
        for i, (age, seq) in enumerate([(259200,40), (259200,1), (900,40), (900,39)]):
            with self.subTest(age=age, seq=seq):
                r = self.engine.acknowledge(self.accept(**ext.GROUP, message_id=mid(i)))
                data = r['data']
                data.pop('mention_back',None)
                data.pop('progress_version',None)
                data.pop('progress_stopped',None)
                data.update(status='outcome_unknown',progress_seq=seq)
                self.store.update_record(r['id'],data)
                start = datetime.fromisoformat(data['thinking_intent']['at']).timestamp()
                before = len(self.replies)
                with patch.object(time,'time',return_value=start+age):
                    self.new_engine().advance(self.store.get(r['id']))
                self.assertEqual(len(self.replies)-before, int(age==900 and seq==39))

    def test_stale_new_progress_sends_only_one_terminal_frame(self):
        r = self.engine.acknowledge(self.accept())
        r = self.engine.save(r, status='gpt_dispatching', progress_seq=1)
        start = datetime.fromisoformat(r['data']['thinking_intent']['at']).timestamp()
        with patch.object(time,'time',return_value=start+259200):
            r = self.new_engine().advance(r)
            self.new_engine().advance(self.due(r))
        self.assertEqual(len(self.replies),2)
        self.assertIn('正在处理 · 已超过 4320 分钟',self.replies[-1][2])

    def test_either_zero_cap_disables_all_progress(self):
        for i, name in enumerate(('thinking_max_ticks','thinking_total_ticks')):
            with self.subTest(name=name), patch.dict(self.options,{name:0}):
                self.engine = self.new_engine()
                r = self.engine.acknowledge(self.accept(message_id=mid(i)))
                before = len(self.replies)
                r = self.engine.tick(self.due(r))
                self.assertEqual(len(self.replies),before)
                self.assertEqual(self.engine.final(r,'answer')['data']['final_delivery']['update_parent'],'synthetic')

    def test_terminal_frame_never_says_zero_minutes(self):
        self.options.update(thinking_total_ticks=1,thinking_max_ticks=1)
        self.engine = self.new_engine()
        r = self.engine.acknowledge(self.accept())
        r = self.engine.save(r,progress_seq=1)
        start = datetime.fromisoformat(r['data']['thinking_intent']['at']).timestamp()
        with patch.object(time,'time',return_value=start+30):
            self.engine.tick(self.due(r))
        self.assertNotIn('已超过 0 分钟',self.replies[-1][2])
        self.assertIn('已超过 1 分钟',self.replies[-1][2])

    def test_elapsed_and_budget_checked_after_tool_logs(self):
        self.options.update(thinking_max_ticks=1,thinking_total_ticks=2)
        self.engine = self.new_engine()
        for i, (after, title) in enumerate([(29,'正在处理 · 29 秒'), (76,'正在处理 · 已超过 1 分钟')]):
            with self.subTest(after=after):
                r = self.engine.acknowledge(self.accept(**ext.GROUP,message_id=mid(i)))
                r = self.engine.save(r,status='gpt_running',agent_id='agent_fixture',cwd=str(self.root))
                start = datetime.fromisoformat(r['data']['thinking_intent']['at']).timestamp()
                with patch.object(time,'time',return_value=start+20) as clock:
                    def logs(*args):
                        clock.return_value = start+after
                        return '[Read] x'
                    self.paseo.tool_logs = logs
                    r = self.engine.tick(r)
                self.assertIn(title,self.replies[-1][2])
                self.assertEqual(r['data']['progress_stopped'],after>75)

    def test_short_step_crossing_window_after_skipped_tail(self):
        path = self.root/'stream'
        a = b'x'*950+b'\n'
        b = stream('mcp__project__read_file')
        c = stream('mcp__project__search')
        path.write_bytes(a+b+c)
        offset, groups = 0, []
        with patch.object(progress,'READ_LIMIT',512):
            for _ in range(3):
                groups,offset = progress.guest_steps(path,offset,groups)
        self.assertEqual(groups,[['read',1],['search',1]])
        self.assertEqual(offset,len(a+b+c))

    def test_short_heading_does_not_discard_list(self):
        text = 'Title\n\n' + ('x'*21+'\n')*300
        shown,_,cut = self.engine.fit_answer('Title',None,text,True,None)
        self.assertTrue(cut)
        self.assertEqual(len(shown),4494)
        self.assertEqual(shown,text[:4494])

    def test_rejected_guest_answer_drops_cut_flag_and_note(self):
        self.options.update(guest_card_note='提示')
        self.engine = self.new_engine()
        r = self.accept(**ext.GROUP,sender_id='ou_guest1')
        r = self.engine.save(r,image_errors=['missing'])
        bad = 'ht'*12+'tps://'*12+'x'*5000
        done = self.engine.final(r,bad)
        raw = self.replies[-1][2]
        self.assertIn('回答包含无法展示的内容，已省略。',raw)
        self.assertIn('提示 · 部分图片未能读取',raw)
        self.assertNotIn('已截断',raw)
        self.assertIs(done['data']['final_truncated'],False)

    def test_failed_validation_cannot_mark_diagnostic_as_cut(self):
        r = self.accept(**ext.GROUP)
        with self.assertRaises(ValueError):
            self.engine.final(r,'ht'*12+'tps://'*12+'x'*5000)
        r = self.store.get(r['id'])
        self.assertNotIn('final_truncated',r['data'])
        done = self.engine.processing_error(r,ValueError())
        self.assertIs(done['data']['final_truncated'],False)

    def test_cut_flag_frozen_with_hash_and_preserved_on_recovery(self):
        r = self.accept(**ext.GROUP)
        with patch.object(self.engine,'save',wraps=self.engine.save) as save, \
                patch.object(self.engine,'reply',side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,'x'*5000)
        changes = [c.kwargs for c in save.call_args_list if 'final_truncated' in c.kwargs]
        self.assertEqual(len(changes),1)
        self.assertIn('final_text_hash',changes[0])
        done = self.new_engine().advance(self.store.get(r['id']))
        self.assertIs(done['data']['final_truncated'],True)

    def test_notice_respects_configured_future_skew(self):
        self.options.update(future_skew_s=12)
        self.engine = self.new_engine()
        with patch.object(time,'time',return_value=1700000000):
            for i, delta in enumerate((1,12,13)):
                with self.subTest(delta=delta):
                    r = self.accept(**ext.GROUP,message_id=mid(i),message_type='file',
                                    create_time=str((1700000000+delta)*1000))
                    self.assertEqual(r['data']['reason'],'unsupported_message' if delta<=12 else 'future_timestamp')
                    self.engine.advance(r)
        self.assertEqual(len(self.replies),2)

    def test_timezone_change_keeps_pending_event_and_aligns_local_names(self):
        history = self.root/'history'
        history.mkdir(mode=0o700)
        self.options.update(group_history_dir=str(history),paseo_project_id='prj_fixture')
        self.engine = self.new_engine()
        stamp = datetime(2026,12,23,17,30,45,tzinfo=timezone.utc).timestamp()
        with patch.object(time,'time',return_value=stamp):
            r = self.accept(**ext.GROUP,create_time=str(int(stamp*1000)))
        for zone, expected in [('UTC','2026-12-23 17-30-45'),('Asia/Shanghai','2026-12-24 01-30-45')]:
            self.options['timezone'] = zone
            self.engine = self.new_engine()
            with self.subTest(zone=zone):
                self.assertTrue(self.engine._group_title(r['data']['event']).startswith(expected))
        r = self.engine.advance(r)
        self.assertIn('2026-12-24 01:30',self.paseo.request['message_info'])
        self.assertEqual(Path(r['data']['cwd']).name,r['data']['ledger']['local'][:10])
        self.engine.advance(r)
        path = next(history.glob('*/*.md'))
        self.assertEqual(path.parent,Path(r['data']['cwd']))
        self.assertIn(r['data']['ledger']['local'][11:19],path.read_text())

    def test_overdue_unsent_render_is_not_posted_on_restart(self):
        for i, legacy in enumerate((True,False)):
            with self.subTest(legacy=legacy):
                r = self.engine.acknowledge(self.accept(message_id=mid(i)))
                r = self.engine.save(r,status='gpt_dispatching')
                if legacy:
                    r['data'].pop('mention_back')
                    self.store.update_record(r['id'],r['data'])
                r = self.crash_before_intent(self.due(r),'progress-1')
                frozen = self.store.root/'inbound'/r['id']/'progress-1.json'
                original = frozen.read_bytes()
                before = len(self.replies)
                start = datetime.fromisoformat(r['data']['thinking_intent']['at']).timestamp()
                with patch.object(time,'time',return_value=start+259200):
                    r = self.new_engine().advance(r)
                    self.new_engine().advance(self.due(r))
                self.assertEqual(frozen.read_bytes(),original)
                self.assertNotIn('progress-1_intent',r['data'])
                self.assertEqual(len(self.replies)-before, int(not legacy))
                if not legacy:
                    self.assertIn('已超过 4320 分钟',self.replies[-1][2])
