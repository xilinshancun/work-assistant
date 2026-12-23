"""Offline day ledger and host contracts. All records and CLI rows are synthetic."""
import contextlib
import io
import json
from pathlib import Path
import stat
import time
import unittest
from unittest.mock import patch

import test_inbound as base
import test_inbound_extended as ext
from work_assistant import inbound, inbound_guest, inbound_ledger
from work_assistant.hosts.base import TaskRef, Unknown, ProtocolError, NotStarted, QueryError, Ambiguous
from work_assistant.hosts import paseo as host_module
from work_assistant.hosts.paseo import Paseo, PaseoHost, Worktrees
from work_assistant.process import ProcessResult
from work_assistant.util import digest, dumps


class LedgerTests(unittest.TestCase):
    setUp = ext.InboundExtended.setUp
    setUpBase = base.InboundTests.setUp
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept
    deep = base.InboundTests.deep
    advance_due = base.InboundTests.advance_due

    def row(self, record):
        folder = self.engine.ledger.root / record['data']['ledger']['local'][:10]
        index = folder / 'index.json'
        rows = json.loads(index.read_text())
        row, = [r for r in rows if r['id'] == record['id']]
        path = folder / row['file']
        for item, mode in [(folder, 0o700), (path, 0o600), (index, 0o600)]:
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), mode)
        return row, path

    def test_all_askers_context_status_and_private_identifiers(self):
        self.options.update(group_names={'oc_fixture':'示例组'})
        self.engine = self.new_engine()
        for i, (role, args) in enumerate([
                ('本人', {}), ('本人', ext.GROUP),
                ('群成员', dict(ext.GROUP, sender_id='ou_guest')),
                ('机器人', dict(ext.GROUP, sender_id='ou_robot', sender_type='bot'))]):
            r = self.accept(message_id='om_item'+str(i), content='说明 / 计划 ou_'+'0a1b'*8+' ou_id',
                            thread_id='omt_topic', root_id='om_root', **args)
            row, path = self.row(r)
            self.assertEqual(row['asker_class'], role)
            self.assertEqual(row['status'], '处理中')
            self.assertEqual(row['topic_key'], digest('omt_topic'))
            self.assertIn('示例组 · 话题' if i else '私聊 · 私聊', path.name)
            raw = ('引文 om_x100b'+'0a1b'*7).encode()
            (self.store.root/'inbound'/r['id']/'root_id.txt').write_bytes(raw)
            r = self.engine.save(r, context_sources={'root_id':digest(raw)})
            self.reply_status = 'outcome_unknown' if i == 3 else 'completed'
            self.engine.final(r, '说明 oc_'+'0a1b'*8+'，on_message 和 on_call_end 读取 om_id、oc_name')
            row, path = self.row(r)
            self.assertEqual(row['status'], '结果待确认' if i == 3 else '已回复')
            content = path.read_text()
            self.assertIn('引文', content)
            self.assertIn('## 回复\n\n说明', content)
            self.assertIn('on_message 和 on_call_end 读取 om_id、oc_name', content)
            self.assertIn('ou_id', content)
            self.assertNotIn('0a1b', content + dumps(row))
            self.assertNotIn(r['data']['event']['message_id'], content + dumps(row))
        self.assertEqual(len(list(path.parent.glob('*.md'))), 4)

    def test_atomic_failure_never_blocks_delivery(self):
        r = self.accept()
        _, path = self.row(r)
        previous = path.read_bytes()
        # Draft replies also use atomic replacement before the final freeze.
        replace = inbound_ledger.os.replace
        def fail_markdown(source, target):
            if Path(target) == path:
                raise OSError('synthetic ledger failure')
            return replace(source, target)
        with patch.object(inbound_ledger.os, 'replace', side_effect=fail_markdown):
            done = self.engine.final(r, '完成')
        self.assertEqual(done['data']['history_error'], 'OSError')
        self.assertEqual(done['data']['status'], 'completed')
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual({p.name for p in path.parent.iterdir()}, {path.name, 'index.json'})
        self.assertEqual(len(self.replies), 1)

    def test_rebuild_cli_dry_apply_and_missing_artifacts(self):
        r = self.engine.final(self.accept(), '完整回复')
        row, path = self.row(r)
        day = path.parent.name
        old = path.parent.parent / (day+' 10-00-00 · 群聊 · 问题 · '+r['id'][8:16]+'.txt')
        old.write_text('legacy')
        other = old.parent / 'notes.txt'
        other.write_text('untouched')
        path.unlink()
        (path.parent/'index.json').write_text('corrupt')
        config = self.root/'test.json'
        config.write_text(dumps(dict(self.conf, state_dir=str(self.store.root))))
        args = ['ledger','rebuild','--day',day,'--config',str(config)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(inbound.main(args), 0)
            self.assertEqual(json.loads(output.getvalue())['days'], {day:1})
            self.assertFalse(path.exists())
            self.assertTrue(old.exists())
            self.assertEqual(inbound.main(args+['--apply']), 0)
        self.assertIn('完整回复', path.read_text())
        self.assertFalse(old.exists())
        self.assertEqual((old.parent/'_legacy'/old.name).read_text(), 'legacy')
        self.assertEqual(other.read_text(), 'untouched')
        (self.store.root/'inbound'/r['id']/'final.txt').unlink()
        self.engine.ledger.rebuild(apply=True)
        self.assertIn('原始文件缺失', path.read_text())
        self.assertIn('已回复', path.read_text())
        self.assertEqual(len(self.replies), 1)
        self.assertFalse(self.paseo.workspaces)

    def legacy(self, i, status, event=(), answer=None, source=True, **extra):
        """A record as written before accepted_at, sender_class and frozen ledger names."""
        key = inbound.ident(self.options['expected_app_id'], 'om_old'+str(i))
        folder = self.store.root/'inbound'/key
        folder.mkdir(mode=0o700, parents=True)
        fields = dict(dict(message_id='om_old'+str(i), create_time='1780315200000', chat_id='oc_fixture', chat_type='group',
                      sender_id='ou_owner', sender_type='user', message_type='text'), **dict(event))
        data = dict(schema='wa.inbound.event.v1', app_id=self.options['expected_app_id'], status=status, reason=None,
                    event={k:v for k, v in fields.items() if v is not None}, **extra)
        if source:
            (folder/'user.txt').write_text('旧问题')
            data.update(source_artifact=str(folder/'user.txt'), text_hash=digest('旧问题'.encode()))
        if answer:
            (folder/'final.txt').write_text(answer)
            data.update(final_text_hash=digest(answer.encode()),
                        final_receipt=dict(status='completed', verification_status='verified'))
        return self.store.record(inbound.KIND, data, ident=key)

    def export(self, key, day='2026-06-01'):
        root = self.engine.ledger.root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root/(day+' 12-00-00 · 示例组 · 旧问题 · '+key+'.txt')
        path.write_text('旧导出')
        return path

    def test_rebuild_includes_records_without_acceptance_fields(self):
        self.options['timezone'] = 'UTC'
        self.engine = self.new_engine()
        rows = [(self.legacy(0,'completed',answer='旧答复',agent_id='agent_old'), '已回复'),
                (self.legacy(1,'final_unknown',agent_id='agent_unknown'), '结果待确认'),
                (self.legacy(2,'needs_user',answer='请补充范围',result_hash='a'*64), '已回复'),
                (self.legacy(3,'needs_user',source=False), '未完成'),
                (self.legacy(4,'received'), '处理中'),
                (self.legacy(5,'ignored',answer='旧答复'), '已回复'),
                (self.legacy(6,'ignored'), '未完成'),
                (self.legacy(7,'completed',dict(chat_id=None,chat_type=None,message_id=None,sender_id=None,
                                                sender_type=None,message_type=None),answer='旧答复'), '已回复')]
        self.legacy(8,'ignored',source=False)
        self.legacy(9,'received',source=False)
        days = {'2026-06-01':len(rows)}
        self.assertEqual(self.engine.ledger.rebuild()['days'], days)
        self.assertEqual(self.engine.ledger.rebuild(apply=True)['days'], days)
        folder = self.engine.ledger.root/'2026-06-01'
        index = {r['id']:r for r in json.loads((folder/'index.json').read_text())}
        self.assertEqual({r['id']:status for r, status in rows}, {k:r['status'] for k, r in index.items()})
        for row in index.values():
            self.assertEqual((row['asker_class'],row['time']), ('本人','12:00:00'))
            self.assertTrue((folder/row['file']).is_file())
        self.assertEqual(index[rows[0][0]['id']]['deep_task']['id'], 'agent_old')
        self.assertIn('旧答复', (folder/index[rows[0][0]['id']]['file']).read_text())

    def test_rebuild_dates_a_record_without_event_time_from_its_creation(self):
        self.options['timezone'] = 'UTC'
        self.engine = self.new_engine()
        self.legacy(0,'completed',dict(create_time=None),answer='旧答复',created='2026-05-02T03:04:05+00:00')
        self.assertEqual(self.engine.ledger.rebuild(apply=True)['days'], {'2026-05-02':1})

    def test_rebuild_moves_only_exports_written_in_this_run(self):
        self.options['timezone'] = 'UTC'
        self.engine = self.new_engine()
        written = self.export(self.legacy(0,'completed',answer='旧答复')['id'][8:16])
        kept = [self.export(self.legacy(1,'ignored',source=False)['id'][8:16]), self.export('0'*8),
                self.export(self.legacy(2,'completed',dict(create_time='1780401600000'),answer='旧答复')['id'][8:16])]
        for apply in (False, True):
            result = self.engine.ledger.rebuild('2026-06-01',apply)
            self.assertEqual((result['days'],result['legacy'],result['legacy_source_missing'],result['kept']), ({'2026-06-01':1},1,0,3))
            self.assertEqual(written.exists(), not apply)
            self.assertTrue(all(p.read_text() == '旧导出' for p in kept))
        self.assertEqual((written.parent/'_legacy'/written.name).read_text(), '旧导出')
        self.assertEqual(self.engine.ledger.rebuild(apply=True)['kept'], 2)

    def test_rebuild_counts_moved_exports_that_hold_more_than_the_summary(self):
        self.options['timezone'] = 'UTC'
        self.engine = self.new_engine()
        for i in range(5):
            record = self.legacy(i, 'completed', source=i != 4, answer=None if i == 3 else '旧答复')
            folder = self.store.root/'inbound'/record['id']
            if i == 1:
                (folder/'user.txt').unlink()
            if i == 2:
                (folder/'final.txt').write_text('改动过')
            self.export(record['id'][8:16])
        for apply in (False, True):
            result = self.engine.ledger.rebuild(apply=apply)
            self.assertEqual((result['legacy'],result['legacy_source_missing'],result['kept']), (1,4,0))
        self.assertEqual(len(list((self.engine.ledger.root/'_legacy').glob('*.txt'))), 5)

    def check_status(self, record, status):
        for rebuild in (False, True):
            if rebuild:
                self.engine.ledger.rebuild(apply=True)
            row, path = self.row(record)
            self.assertEqual(row['status'], status)
            self.assertIn(' · '+status, path.read_text().splitlines()[0])

    def test_delivered_guest_failure_is_not_an_answer(self):
        for i, (category, (_, text)) in enumerate(inbound_guest.FAILURES.items()):
            for sender in ('user','bot'):
                with self.subTest(category=category, sender=sender):
                    r = self.accept(**ext.GROUP, message_id='om_'+sender+str(i), sender_id='ou_guest'+str(i),
                                    sender_type=sender)
                    done = self.engine.final(self.engine.save(r,guest_failure=category), text, 'needs_user')
                    self.assertEqual(done['data']['final_receipt']['verification_status'], 'verified')
                    self.check_status(done, '未答出')
        done = self.engine.final(self.accept(**ext.GROUP, message_id='om_empty', sender_id='ou_guest'), ' ')
        self.check_status(done, '未答出')

    def test_delivered_owner_failure_is_not_an_answer(self):
        for i, place in enumerate(({}, ext.GROUP)):
            r = self.deep(message_id='om_error'+str(i), **place)
            self.engine.save(r, gpt_unresolved=False)
            done = self.engine.processing_error(self.store.get(r['id']), ValueError('synthetic'))
            self.check_status(done, '未答出')
            for state in ('needs_user','terminal'):
                with self.subTest(place=i, state=state):
                    self.paseo.matches = []
                    r = self.deep(message_id='om_'+state+str(i), **place)
                    self.paseo.state = state
                    if state == 'terminal':
                        Path(r['data']['result_path']).unlink(missing_ok=True)
                    done = self.engine.poll(r)
                    self.engine.save(done, gpt_unresolved=False)
                    self.assertEqual(done['data']['completion_status'], 'needs_user')
                    self.check_status(done, '未答出')

    def test_real_answers_and_unverified_failures_keep_their_status(self):
        # A diagnostic flag alone cannot relabel an answer that was already frozen.
        for i, extra in enumerate((dict(result_hash='a'*64), dict(diagnostic_final=True))):
            r = self.engine.save(self.accept(**ext.GROUP, message_id='om_real'+str(i)), **extra)
            self.check_status(self.engine.final(r, '示例答复，仍需确认。', 'needs_user'), '已回复')
        self.reply_status = 'outcome_unknown'
        r = self.accept(**ext.GROUP, message_id='om_unverified')
        self.check_status(self.engine.final(r, inbound.GROUP_FAILURE, 'needs_user'), '结果待确认')

    def test_none_keeps_quick_and_limited_answers_and_hash_boundaries(self):
        original = inbound.settings_hash(self.engine.settings)
        self.options.update(group_history_dir=str(self.root/'history'))
        self.assertEqual(original, inbound.settings_hash(self.new_engine().settings))
        self.options.update(host='none')
        del self.options['gpt_provider']
        self.engine = self.new_engine()
        self.assertNotEqual(original, inbound.settings_hash(self.engine.settings))
        for i, text in enumerate(('你好！', '未配置深度任务宿主')):
            r = self.engine.advance(self.accept(message_id='om_example'+str(i), **(ext.GROUP if i else {})))
            row, path = self.row(r)
            self.assertIn(text, path.read_text())
            self.assertEqual(row['status'], '已回复')
        self.assertFalse(self.paseo.calls or self.paseo.workspaces)
        self.options.update(host='other')
        with self.assertRaises(ValueError):
            self.new_engine()

    def test_deep_task_evidence_and_legacy_inspect(self):
        r = self.engine.advance(self.accept(**ext.GROUP))
        row, path = self.row(r)
        data = r['data']
        folder = Path(data['task_folder'])
        self.assertEqual(folder, path.parent/'tasks'/r['id'][8:16])
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(row['deep_task'], dict(id=data['agent_id'],title=self.paseo.title))
        self.assertEqual(Worktrees.task_changes(folder, data['result_path']), [])
        (folder/'nested').mkdir()
        self.assertEqual(len(Worktrees.task_changes(folder, data['result_path'])), 1)
        # A legacy running record predates both hash changes and per-day cwd.
        for key in ('host','ledger','task_folder','task_title','day_workspace_id'):
            data.pop(key)
        data.update(settings_hash=inbound.settings_hash(self.engine.settings,legacy=True),
                    cwd=str(folder), head='a'*40)
        self.store.update_record(r['id'],data)
        self.engine.inspect(r['id'])
        self.assertEqual(self.paseo.calls[-1], ('inspect',data['agent_id'],str(folder)))
        self.assertEqual(self.engine.advance(r)['data']['status'],'completed')
        self.assertEqual(self.worktrees.calls[-1][1], str(folder))

    def test_absent_launch_releases_the_slot_with_instructions(self):
        self.paseo.crash = ProtocolError('synthetic archived workspace')
        r = self.deep(message_id='om_absent', **ext.GROUP)
        self.assertEqual(r['data']['status'], 'outcome_unknown')
        self.paseo.matches, self.paseo.crash = [], None
        started = inbound.datetime.fromisoformat(r['data']['launch_intent']['at']).timestamp()
        with patch.object(inbound.time, 'time', return_value=started+inbound.LAUNCH_SETTLE_S-1):
            self.assertEqual(self.engine.advance(r)['data']['status'], 'outcome_unknown')
        with patch.object(inbound.time, 'time', return_value=started+inbound.LAUNCH_SETTLE_S+1):
            done = self.engine.advance(self.store.get(r['id']))
        self.assertEqual((done['data']['status'],done['data']['gpt_unresolved']), ('needs_user',False))
        for text in ('原任务仍可能稍后启动', '重新提问前，请先在 Paseo 当天的工作区查看', '同时跑两个'):
            self.assertIn(text, self.replies[-1][2])
        self.assertTrue(inbound_ledger.FAILURE_NOTICE.fullmatch(inbound_ledger.LAUNCH_UNCONFIRMED))
        self.assertEqual(sum(c[0] == 'run' for c in self.paseo.calls), 1)
        self.assertEqual(self.row(done)[0]['status'], '未答出')
        self.assertEqual(self.deep(message_id='om_after', **ext.GROUP)['data']['status'], 'gpt_running')

    def test_failed_lookups_after_an_unknown_launch_still_release_the_slot(self):
        self.paseo.crash = ProtocolError('synthetic lost acknowledgement')
        r = self.deep(message_id='om_lost', **ext.GROUP)
        self.paseo.matches, self.paseo.crash = [], None
        with patch.object(self.paseo, 'lookup', side_effect=QueryError('synthetic')):
            for _ in range(inbound.MAX_QUERY_FAILURES+2):
                r = self.advance_due(r)
        self.assertTrue(r['data']['diagnostic_final'])
        replies = len(self.replies)
        started = inbound.datetime.fromisoformat(r['data']['launch_intent']['at']).timestamp()
        with patch.object(inbound.time, 'time', return_value=started+inbound.LAUNCH_SETTLE_S+1):
            r = self.engine.advance(r)
        self.assertFalse(r['data']['gpt_unresolved'])
        self.assertEqual(r['data']['status'], 'needs_user')
        self.assertEqual(len(self.replies), replies)

    def test_archived_running_task_releases_the_slot(self):
        r = self.deep(message_id='om_archived', **ext.GROUP)
        with patch.object(self.paseo, 'inspect', return_value=dict(state='needs_user',stopped=True)):
            done = self.engine.advance(r)
        self.assertEqual((done['data']['status'],done['data']['gpt_unresolved']), ('needs_user',False))
        self.paseo.matches = []
        self.assertEqual(self.deep(message_id='om_after', **ext.GROUP)['data']['status'], 'gpt_running')
        # A task that waits for a permission is still running.
        with patch.object(self.paseo, 'inspect', return_value=dict(state='needs_user')):
            waiting = self.engine.advance(self.engine.records()[0])
        self.assertTrue(waiting['data']['gpt_unresolved'])

    def test_operator_can_release_deleted_or_duplicate_agents(self):
        r = self.deep(message_id='om_deleted', **ext.GROUP)
        with patch.object(self.paseo, 'inspect', side_effect=QueryError('synthetic missing agent')):
            for _ in range(inbound.MAX_QUERY_FAILURES):
                r = self.advance_due(r)
            self.assertTrue(r['data']['gpt_unresolved'])
            with self.assertRaises(QueryError):
                self.engine.resolve_finished(r['id'], 'still listed')
            self.paseo.matches = []
            self.assertFalse(self.engine.resolve_finished(r['id'], 'deleted')['data']['gpt_unresolved'])
        self.paseo.crash = ProtocolError('synthetic lost acknowledgement')
        r = self.deep(message_id='om_duplicate', **ext.GROUP)
        self.paseo.matches = ['agent_a','agent_b']
        r = self.engine.advance(r)
        with self.assertRaises(ValueError):
            self.engine.resolve(r['id'], True, 'still listed')
        self.paseo.matches = []
        self.assertFalse(self.engine.resolve(r['id'], True, 'deleted')['data']['gpt_unresolved'])

    def test_only_deep_tasks_query_the_host(self):
        self.options.update(guest_enabled=True)
        with patch.object(self.engine.host, 'ensure_day', side_effect=QueryError('synthetic')) as query, \
                patch.object(self.engine.guest, 'launch', side_effect=lambda r: self.engine.save(r,status='guest_running')):
            guest = self.engine.advance(self.accept(**ext.GROUP, message_id='om_guest', sender_id='ou_guest'))
            self.assertEqual(guest['data']['status'], 'guest_running')
            notice = self.accept(**ext.GROUP, message_id='om_notice', sender_id='ou_guest', message_type='file')
            self.assertEqual(self.engine.advance(notice)['data']['status'], 'completed')
            self.assertEqual(self.engine.advance(self.accept(message_id='om_quick'))['data']['status'], 'completed')
        query.assert_not_called()
        self.assertFalse(self.paseo.calls)

    def at(self, record, clock):
        with patch.object(inbound.time, 'time', return_value=clock):
            return self.engine.advance(self.store.get(record['id']))

    def test_transient_host_failure_waits_without_blocking_then_launches_once(self):
        clock = time.time()
        for i, stage in enumerate(('ensure_day','lookup')):
            with self.subTest(stage=stage):
                target = getattr(self.engine.host, stage)
                failures = [QueryError('synthetic'), Unknown('synthetic') if not i else QueryError('synthetic')]
                calls = []
                def flaky(*args, **kwargs):
                    calls.append(args)
                    if failures:
                        raise failures.pop(0)
                    return target(*args, **kwargs)
                self.paseo.matches = []
                before = sum(c[0] == 'run' for c in self.paseo.calls)
                with patch.object(self.engine.host, stage, flaky):
                    with patch.object(inbound.time, 'time', return_value=clock):
                        r = self.deep(message_id='om_retry'+str(i), **ext.GROUP)
                    self.assertEqual(r['data']['status'], 'escalating')
                    r = self.at(r, clock+1)
                    self.assertEqual(len(calls), 1)
                    # Another conversation is answered while this one waits.
                    self.ds.value = base.decision()
                    self.assertEqual(self.engine.advance(self.accept(message_id='om_other'+str(i)))['data']['status'], 'completed')
                    r = self.at(r, clock+inbound.DISPATCH_BACKOFF[0]+1)
                    self.assertEqual((r['data']['status'],len(calls)), ('escalating',2))
                    r = self.at(r, clock+sum(inbound.DISPATCH_BACKOFF[:2])+2)
                self.assertEqual(r['data']['status'], 'gpt_running')
                self.assertEqual(sum(c[0] == 'run' for c in self.paseo.calls), before+1)
                self.engine.save(r, status='completed', gpt_unresolved=False)

    def test_host_failures_end_with_exact_instructions(self):
        clock = time.time()
        for i, (error, attempts, text) in enumerate([
                (QueryError('synthetic'), len(inbound.DISPATCH_BACKOFF)+1, '确认 Paseo 正在运行后重新提问'),
                (Ambiguous('synthetic'), 1, '只留一个，归档其余的，再重新提问')]):
            with self.subTest(error=type(error).__name__), \
                    patch.object(self.engine.host, 'ensure_day', side_effect=error) as query:
                with patch.object(inbound.time, 'time', return_value=clock):
                    r = self.deep(message_id='om_down'+str(i), **ext.GROUP)
                for step in range(1, 12):
                    r = self.at(r, clock+step*1000)
                self.assertEqual(query.call_count, attempts)
                self.assertEqual(r['data']['status'], 'needs_user')
                self.assertIn(text, self.replies[-1][2])
                self.assertEqual(self.row(r)[0]['status'], '未答出')
        self.assertFalse([c for c in self.paseo.calls if c[0] == 'run'])
        self.assertEqual(self.deep(message_id='om_up', **ext.GROUP)['data']['status'], 'gpt_running')

    def test_backoff_covers_an_interrupted_workspace_creation(self):
        self.assertGreater(sum(inbound.DISPATCH_BACKOFF), host_module.CREATE_SETTLE_S)

    def test_status_reports_everything_a_rollback_must_wait_for(self):
        expected = {}
        for i, (changes, in_flight) in enumerate([
                (dict(status='completed'),False), (dict(status='needs_user'),False), (dict(status='final_unknown'),False),
                (dict(status='finalizing'),True), (dict(status='escalating'),True), (dict(status='guest_running'),True),
                (dict(status='needs_user',gpt_unresolved=True),True), (dict(status='completed',guest_cleanup_pending=True),True)]):
            r = self.engine.save(self.accept(message_id='om_status'+str(i)), **changes)
            expected[r['id']] = in_flight
        config = self.root/'test.json'
        config.write_text(dumps(dict(self.conf, state_dir=str(self.store.root))))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(inbound.main(['status','--config',str(config)]), 0)
        value = json.loads(output.getvalue())
        self.assertEqual({e['key']:e['in_flight'] for e in value['events']}, expected)
        self.assertEqual(value['in_flight'], 5)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        base.InboundTests.setUp(self)
        self.options = dict(self.engine.settings, paseo_project_id='prj_fixture')
        self.day = '2026-06-01'
        self.folder = self.store.root/self.day
        self.folder.mkdir(mode=0o700)
        self.calls, self.rows = [], []
        self.workspace = dict(cwd=str(self.folder), workspaceId='wks_fixture', name=self.day+' · 群聊记录')
        self.cli = Paseo(self.options, self.command)
        self.host = PaseoHost(self.options, self.store, self.cli)
        self.clock = time.time()

    new_engine = base.InboundTests.new_engine

    def command(self, argv, stdin, **kw):
        args = argv[1:]
        self.calls.append(args)
        self.assertEqual(kw['cwd'], str(self.folder))
        if args[:2] == ['workspace','ls']:
            return ProcessResult(dumps(self.rows))
        if args[:2] == ['workspace','create']:
            self.assertEqual(self.store.records('inbound_day')[0]['data']['status'], 'creating')
            self.assertIn('prj_fixture', args)
            self.assertEqual(args[args.index('--title')+1], self.workspace['name'])
            return ProcessResult(timed_out=True)
        if args[0] == 'run':
            return ProcessResult(dumps(dict(agentId='agent_fixture',cwd=str(self.folder),status='created')))
        if args[0] == 'inspect':
            return ProcessResult(dumps(dict(Id='agent_fixture', Cwd=str(self.folder), Status='running', PendingPermissions=[])))
        if args[0] == 'stop':
            return ProcessResult()
        raise AssertionError(args)

    def ensure(self, clock=None):
        # A new adapter each time models a listener restart.
        self.host = PaseoHost(self.options, self.store, self.cli)
        with patch.object(host_module.time, 'time', return_value=clock or self.clock):
            return self.host.ensure_day(self.day, self.folder)

    def creations(self):
        return sum(c[:2] == ['workspace','create'] for c in self.calls)

    def created(self, wid='wks_fixture'):
        """Make the synthetic daemon create the workspace and acknowledge it."""
        row = dict(self.workspace, workspaceId=wid)
        original = self.cli.process
        def process(argv, stdin, **kw):
            if argv[1:3] == ['workspace','create']:
                self.calls.append(argv[1:])
                self.rows.append(row)
                return ProcessResult(dumps(row))
            return original(argv, stdin, **kw)
        return patch.object(self.cli, 'process', process)

    def test_renamed_day_workspace_is_found_by_recorded_id(self):
        with self.created():
            self.assertEqual(self.ensure().id, 'wks_fixture')
        self.rows[0]['name'] = '改过的名字'
        self.rows.append(dict(self.workspace, workspaceId='wks_other'))
        for restart in (False, True):
            self.assertEqual((self.ensure() if restart else self.host.ensure_day(self.day, self.folder)).id, 'wks_fixture')
        self.assertEqual(self.creations(), 1)

    def test_archived_day_workspace_is_replaced_once_even_without_restart(self):
        with self.created():
            self.ensure()
        self.rows.clear()
        with self.created('wks_second'):
            with patch.object(host_module.time, 'time', return_value=self.clock):
                self.assertEqual(self.host.ensure_day(self.day, self.folder).id, 'wks_second')
            self.assertEqual(self.ensure().id, 'wks_second')
        self.assertEqual(self.creations(), 2)
        self.assertEqual(self.store.records('inbound_day')[0]['data']['replaced'], ['wks_fixture'])

    def test_failed_listing_never_proves_absence(self):
        with self.created():
            self.ensure()
        for reply, error in ((ProcessResult(timed_out=True), QueryError), (ProcessResult('{}'), ProtocolError),
                             (ProcessResult('[{"cwd":1}]'), ProtocolError)):
            with patch.object(self.cli, 'process', return_value=reply), self.assertRaises(error):
                self.ensure(self.clock+10**6)
        self.assertEqual(self.creations(), 1)

    def test_kill_around_creation_recovers_from_a_settled_listing(self):
        for exists in (False, True):
            with self.subTest(exists=exists):
                self.rows.clear()
                self.calls.clear()
                self.store.db.execute("DELETE FROM records WHERE kind='inbound_day'")
                with patch.object(self.cli, 'create_workspace', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    self.ensure()
                if exists:
                    self.rows.append(dict(self.workspace))
                    self.assertEqual(self.ensure().id, 'wks_fixture')
                    self.assertEqual(self.creations(), 0)
                    continue
                # The interrupted request may still reach the daemon.
                with self.assertRaises(Unknown):
                    self.ensure(self.clock+host_module.CREATE_SETTLE_S-1)
                self.assertEqual(self.creations(), 0)
                with self.created():
                    self.assertEqual(self.ensure(self.clock+host_module.CREATE_SETTLE_S+1).id, 'wks_fixture')
                self.assertEqual(self.creations(), 1)

    def test_late_creation_is_adopted_even_after_a_rename(self):
        with self.assertRaises(Unknown):
            self.ensure()
        self.rows.append(dict(self.workspace, name='改过的名字'))
        self.assertEqual(self.ensure(self.clock+10**6).id, 'wks_fixture')
        self.assertEqual(self.creations(), 1)

    def test_queries_before_dispatch_use_a_short_timeout(self):
        seen = []
        def process(argv, stdin, **kw):
            seen.append(kw['timeout'])
            return ProcessResult('[]') if argv[1] == 'ls' else ProcessResult(dumps([self.workspace]))
        self.options['cli_timeout'] = 75
        self.cli.process = process
        self.ensure()
        self.host.lookup('inbound_'+'a'*32, str(self.folder), quick=True)
        self.assertEqual(seen, [host_module.QUERY_TIMEOUT_S]*2)
        self.assertLessEqual(host_module.QUERY_TIMEOUT_S, 10)

    def test_stopped_agents_are_distinguished_from_waiting_ones(self):
        base_row = dict(Id='agent_fixture', Cwd=str(self.folder), PendingPermissions=[])
        for changes, stopped in ((dict(Status='idle',Archived=True),True), (dict(Status='closed'),True), (dict(Status='error'),True),
                                 (dict(Status='idle',PendingPermissions=[{}]),False), (dict(Status='running',Archived=True),False)):
            with self.subTest(changes=changes), patch.object(self.cli,'process',return_value=ProcessResult(dumps(dict(base_row,**changes)))):
                view = self.host.inspect(TaskRef('agent_fixture',str(self.folder)))
                self.assertEqual(view['state'], 'needs_user')
                self.assertEqual(view.get('stopped',False), stopped)

    def test_unknown_creation_lookup_only_across_restart_then_launch_and_stop(self):
        for _ in range(2):
            with self.assertRaises(Unknown):
                self.host.ensure_day(self.day, self.folder)
            self.host = PaseoHost(self.options, self.store, self.cli)
        self.rows = [dict(self.workspace,cwd=str(self.root))]
        with self.assertRaises(Unknown):
            self.host.ensure_day(self.day,self.folder)
        self.rows.append(self.workspace)
        ref = self.host.ensure_day(self.day, self.folder)
        self.assertEqual(ref.id,'wks_fixture')
        self.assertEqual(sum(c[:2]==['workspace','create'] for c in self.calls),1)
        key = inbound.ident('x','y')
        prompt = self.store.root/'request.json'
        folder = ref.folder/'tasks'/key[8:16]
        prompt.write_text(dumps(dict(key=key,result_path=str(folder/inbound.RESULT))))
        task = self.host.start_task(ref,'11:22 · 问题',prompt,{'wa_event':key})
        run = self.calls[-1]
        self.assertEqual(run[run.index('--workspace')+1],ref.id)
        self.assertEqual(run[run.index('--title')+1],'11:22 · 问题')
        self.assertNotIn('--cwd',run)
        self.assertIn(str(folder),run[-1])
        self.assertIn('git worktree',run[-1])
        self.assertEqual(task,TaskRef('agent_fixture',str(self.folder)))
        with self.assertRaises(NotStarted):
            self.host.start_task(ref,'duplicate',prompt,{'wa_event':key})
        self.host.stop(task)
        self.assertEqual(self.calls[-1], ['stop',task.id])

    def test_ambiguous_existing_workspaces_never_create(self):
        self.rows = [self.workspace,dict(self.workspace,workspaceId='wks_other')]
        with self.assertRaises(ProtocolError):
            self.host.ensure_day(self.day, self.folder)
        self.assertEqual(len(self.calls),1)
