"""Offline day ledger and host contracts. All records and CLI rows are synthetic."""
import contextlib
import io
import json
from pathlib import Path
import stat
import unittest
from unittest.mock import patch

import test_inbound as base
import test_inbound_extended as ext
from work_assistant import inbound, inbound_guest, inbound_ledger
from work_assistant.hosts.base import TaskRef, Unknown, ProtocolError, NotStarted
from work_assistant.hosts.paseo import Paseo, PaseoHost, Worktrees
from work_assistant.process import ProcessResult
from work_assistant.util import digest, dumps


class LedgerTests(unittest.TestCase):
    setUp = ext.InboundExtended.setUp
    setUpBase = base.InboundTests.setUp
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept
    deep = base.InboundTests.deep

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
            r = self.accept(message_id='om_item'+str(i), content='说明 / 计划 ou_private',
                            thread_id='omt_topic', root_id='om_root', **args)
            row, path = self.row(r)
            self.assertEqual(row['asker_class'], role)
            self.assertEqual(row['status'], '处理中')
            self.assertEqual(row['topic_key'], digest('omt_topic'))
            self.assertIn('示例组 · 话题' if i else '私聊 · 私聊', path.name)
            raw = '引文 om_hidden'.encode()
            (self.store.root/'inbound'/r['id']/'root_id.txt').write_bytes(raw)
            r = self.engine.save(r, context_sources={'root_id':digest(raw)})
            self.reply_status = 'outcome_unknown' if i == 3 else 'completed'
            self.engine.final(r, '说明 oc_hidden')
            row, path = self.row(r)
            self.assertEqual(row['status'], '结果待确认' if i == 3 else '已回复')
            content = path.read_text()
            self.assertIn('引文', content)
            self.assertIn('## 回复\n\n说明', content)
            self.assertNotRegex(content + dumps(row), r'(?:ou|oc|omt?)_[a-z]+')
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
            self.assertEqual((result['days'],result['legacy'],result['kept']), ({'2026-06-01':1},1,3))
            self.assertEqual(written.exists(), not apply)
            self.assertTrue(all(p.read_text() == '旧导出' for p in kept))
        self.assertEqual((written.parent/'_legacy'/written.name).read_text(), '旧导出')
        self.assertEqual(self.engine.ledger.rebuild(apply=True)['kept'], 2)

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

    def test_unknown_creation_lookup_only_across_restart_then_launch_and_stop(self):
        for _ in range(2):
            with self.assertRaises(Unknown):
                self.host.ensure_day(self.day, self.folder)
            self.host = PaseoHost(self.options, self.store, self.cli)
        self.rows = [dict(self.workspace,name='other'),dict(self.workspace,cwd=str(self.root))]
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
