"""Background day workspaces. Every daemon here is a fake; no Paseo or Feishu calls."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import test_inbound as base
import test_inbound_extended as ext
from work_assistant import inbound, inbound_day, process
from work_assistant.hosts import paseo as host_module
from work_assistant.hosts.base import QueryError, QueryTimeout, TaskRef
from work_assistant.hosts.paseo import Paseo
from work_assistant.process import ProcessLaunchError, ProcessResult
from work_assistant.store import Store
from work_assistant.util import dumps

# A stand-in executable. It logs each call, and hangs on the command named in the "hang" file.
CLI = '''#!{python}
import json, os, pathlib, sys, time
home = pathlib.Path({home!r})
args = sys.argv[1:]
with open(home/'calls', 'a') as out:
    out.write(json.dumps([os.getpid(), args]) + '\\n')
rows = home/'rows.json'
found = json.loads(rows.read_text()) if rows.exists() else []
hang = home/'hang'
if hang.exists() and hang.read_text() in args[:2]:
    time.sleep(60)
if args[0] == 'ls':
    agents = home/'agents.json'
    print(agents.read_text() if agents.exists() else '[]')
elif args[1] == 'create':
    row = dict(cwd=args[args.index('--path')+1], name=args[args.index('--title')+1], workspaceId='wks_script')
    rows.write_text(json.dumps(found + [row]))
    print(json.dumps(row))
else:
    print(json.dumps(found))
'''


class Feed:
    """Runs `script` once per main-loop turn, until it returns False."""
    def __init__(self, script, limit=30):
        self.script, self.end = script, time.monotonic()+limit
        self.proc, self.failure = Mock(returncode=0), None
        self.stopped = None

    def start(self, incoming, diagnostic):
        self.incoming = incoming

    def wait_ready(self):
        return True

    def alive(self):
        if time.monotonic() > self.end:
            raise AssertionError('listener script did not finish')
        if self.script(self.incoming) is not False:
            return True
        self.stopped = time.monotonic()
        return False

    def close(self):
        pass


class DayCase(unittest.TestCase):
    setUpBase = ext.InboundExtended.setUpBase
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept
    fake_runner = ext.InboundExtended.fake_runner

    def setUp(self):
        ext.InboundExtended.setUp(self)
        self.options.update(poll_interval=1)
        self.engine = self.new_engine()
        self.created = []
        create = self.paseo.create_workspace
        def counted(cwd, title):
            self.created.append(cwd)
            return create(cwd, title)
        self.paseo.create_workspace = counted
        tick = patch.object(inbound_day, 'TICK_S', .05)
        tick.start()
        self.addCleanup(tick.stop)

    def listen(self, script):
        client = Mock()
        client.app_id.return_value = 'cli_fixture'
        client.request.return_value = {'open_id':'ou_bot'}
        feed = Feed(script)
        def factory(store, conf, bot_id=None):
            return inbound.Engine(store, conf, self.ds, self.paseo, self.worktrees, self.sender, bot_id)
        with patch('builtins.print'):
            inbound.run(self.conf, self.store, lambda _: feed, factory, client)
        return time.monotonic()-feed.stopped

    def guest(self, i=0, **changes):
        return base.event(**dict(ext.GROUP, sender_id='ou_guest'+str(i), message_id='om_day'+str(i), **changes))

    def answering_guest(self):
        self.fake_runner()
        self.proc.returncode = 0
        def launch(*args, **kw):
            kw['stdout'].write((dumps(dict(type='result',subtype='success',result='ok'))+'\n').encode())
            kw['stdout'].flush()
            return self.proc
        self.popen.side_effect = launch

    def rows(self, kind='inbound_day'):
        return [r['data'] for r in self.store.records(kind)]

    def folder(self, day=None):
        folder = self.engine.ledger.root/(day or datetime.now().date().isoformat())
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.engine.ledger.root.chmod(0o700)
        (folder/'index.json').write_text('[]')
        return folder

    def worker(self, paseo=None):
        def factory(store, conf, bot_id=None):
            return inbound.Engine(store, conf, self.ds, paseo or self.paseo, self.worktrees, self.sender, bot_id)
        return inbound_day.DayWorker(self.engine, factory)


class ListenerTests(DayCase):
    def test_guest_questions_alone_get_exactly_one_workspace(self):
        self.answering_guest()
        sent = []
        def script(incoming):
            if len(sent) < 2:
                sent.append(incoming(self.guest(len(sent))))
            done = [r for r in self.engine.records() if r['data']['status'] == 'completed']
            return not (len(done) == 2 and self.rows() and self.rows()[0]['status'] == 'ready')
        self.listen(script)
        self.assertEqual(self.created, [str(self.engine.ledger.root/datetime.now().date().isoformat())])
        self.assertFalse(self.paseo.calls)

    def test_hung_paseo_delays_no_answer_and_shutdown_is_bounded(self):
        self.answering_guest()
        hung, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        def hang(*args, **kw):
            hung.set()
            gate.wait(60)
            return []
        self.paseo.call = hang
        sent, took = {}, {}
        def script(incoming):
            for r in self.engine.records():
                if r['data']['status'] == 'completed':
                    took.setdefault(r['id'], time.monotonic()-sent[r['data']['event']['message_id']])
            # The rest arrive only while the background query is stuck.
            if len(sent) < 6 and (hung.is_set() or not sent):
                i = len(sent)
                sent['om_day'+str(i)] = time.monotonic()
                incoming(self.guest(i) if i != 3 else base.event(message_id='om_day3'))
            return len(took) < 6
        closing = self.listen(script)
        self.assertTrue(hung.is_set())
        self.assertLess(max(took.values()), 8)
        self.assertLess(closing, inbound_day.STOP_S+2)
        self.assertFalse(self.created)

    def test_background_and_deep_task_together_create_one_workspace(self):
        self.options.update(group_routing='direct')
        creating, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)
        create = self.paseo.create_workspace
        def slow(cwd, title):
            creating.set()
            gate.wait(20)
            return create(cwd, title)
        self.paseo.create_workspace = slow
        self.paseo.output = False
        self.paseo.state = 'running'
        sent = []
        def script(incoming):
            if not sent:
                self.folder()
                sent.append('record')
            elif len(sent) == 1 and creating.is_set():
                incoming(base.event(**ext.GROUP, message_id='om_deep'))
                sent.append('deep')
            records = self.engine.records()
            if records and records[0]['data'].get('dispatch_error'):
                self.assertEqual(records[0]['data']['dispatch_error'], 'Busy')
                gate.set()
            return not (records and records[0]['data']['status'] == 'gpt_running')
        self.listen(script)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.paseo.workspace_id, 'wks_synthetic')

    def test_host_none_starts_no_background_work(self):
        self.options.update(host='none')
        self.engine = self.new_engine()
        with patch.object(inbound_day, 'DayWorker') as worker:
            self.listen(lambda incoming: False)
        worker.assert_not_called()


class WorkerTests(DayCase):
    def steps(self, worker, clock, count):
        with patch.object(worker, 'clock', lambda: clock[0]):
            for _ in range(count):
                worker.step()
                clock[0] += 1

    def test_failures_back_off_and_stop_for_the_day_across_restarts(self):
        self.folder()
        self.paseo.call = Mock(side_effect=host_module.QueryError('synthetic'))
        clock = [1000]
        worker = self.worker()
        self.steps(worker, clock, 1+inbound_day.BACKOFF[0]-1)
        self.assertEqual(self.paseo.call.call_count, 1)
        self.steps(worker, clock, 2)
        self.assertEqual(self.paseo.call.call_count, 2)
        for i in range(inbound_day.MAX_ATTEMPTS*2):
            clock[0] += max(inbound_day.BACKOFF)
            if i % 3 == 0:
                worker = self.worker()
            self.steps(worker, clock, 1)
        self.assertEqual(self.paseo.call.call_count, inbound_day.MAX_ATTEMPTS)
        self.assertEqual(self.rows('inbound_day_attempts')[0]['attempts'], inbound_day.MAX_ATTEMPTS)
        self.assertFalse(self.created)

    def test_no_attempt_without_a_record_or_for_other_days(self):
        self.paseo.call = Mock(return_value=[])
        for offset in (-1, -30, 1):
            self.folder((datetime.now()+timedelta(days=offset)).date().isoformat())
        worker = self.worker()
        self.steps(worker, [1000], 3)
        self.paseo.call.assert_not_called()
        self.folder()
        self.steps(worker, [1000], 3)
        self.assertEqual(len(self.created), 1)

    def test_configured_timezone_decides_today(self):
        for zone in ('Pacific/Kiritimati','Pacific/Pago_Pago'):  # Always on different dates.
            self.options.update(timezone=zone)
            self.engine = self.new_engine()
            self.created.clear()
            day = datetime.now(inbound.ZoneInfo(zone)).date().isoformat()
            self.folder(day)
            self.steps(self.worker(), [1000], 1)
            self.assertEqual([Path(p).name for p in self.created], [day])

    def test_recorded_workspace_is_never_queried_or_replaced_in_background(self):
        self.folder()
        self.steps(self.worker(), [1000], 1)
        self.assertEqual(len(self.created), 1)
        # The owner archives it. Only a deep task may need a replacement.
        self.paseo.workspaces.clear()
        self.paseo.call = Mock(return_value=[])
        self.steps(self.worker(), [1000], 3)
        self.paseo.call.assert_not_called()

    def test_new_day_starts_fresh(self):
        self.folder()
        worker = self.worker()
        self.paseo.call = Mock(side_effect=host_module.QueryError('synthetic'))
        self.steps(worker, [1000], 1)
        worker.day = '2026-06-01'  # As if the last step ran on another date.
        self.steps(worker, [1000], 1)
        self.assertEqual(self.paseo.call.call_count, 2)

    def test_an_unexpected_error_does_not_end_the_worker(self):
        self.folder()
        worker = self.worker()
        self.addCleanup(worker.close)
        step, calls = worker.step, []
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('synthetic')
            step()
        worker.step = flaky
        worker.start()
        deadline = time.monotonic()+10
        while not self.created and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(len(self.created), 1)


class ScriptTests(DayCase):
    """Real subprocesses run a synthetic executable."""
    def setUp(self):
        super().setUp()
        self.script = self.root/'paseo-fixture'
        self.script.write_text(CLI.format(python=sys.executable, home=str(self.root)))
        self.script.chmod(0o700)
        self.options.update(paseo_argv=[str(self.script)])
        self.engine = self.new_engine()

    def real(self):
        return Paseo(self.engine.settings)

    def calls(self, name=None):
        path = self.root/'calls'
        rows = [base.json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if name in (None, r[1][1])]

    def wait_for(self, name):
        deadline = time.monotonic()+15
        while not self.calls(name):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        return self.calls(name)[0][0]

    def assert_gone(self, pid):
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(.02)
        self.fail('Paseo command outlived the listener')

    def restart(self, clock):
        with patch.object(host_module.time, 'time', return_value=clock):
            self.worker(self.real()).step()

    def check_settle(self, folder):
        """The next start creates nothing until a listing after the settle time."""
        creations = len(self.calls('create'))
        started = self.rows()[0]['started']
        (self.root/'hang').unlink()
        self.restart(started+1)
        self.assertEqual(len(self.calls('create')), creations)
        self.assertNotEqual(self.rows()[0]['status'], 'ready')
        self.restart(started+host_module.CREATE_SETTLE_S+1)
        self.assertEqual(len(self.calls('create')), creations+1)
        self.assertEqual(self.rows()[0]['status'], 'ready')

    def test_shutdown_during_a_hung_query_or_create(self):
        for stage in ('ls','create'):
            with self.subTest(stage=stage):
                folder = self.folder()
                (self.root/'hang').write_text(stage)
                worker = self.worker(self.real())
                worker.start()
                pid = self.wait_for(stage)
                before = time.monotonic()
                worker.close()
                self.assertLess(time.monotonic()-before, inbound_day.STOP_S)
                self.assertFalse(worker.thread.is_alive())
                self.assert_gone(pid)
                if stage == 'ls':
                    self.assertFalse(self.rows())
                    (self.root/'calls').unlink()
                    continue
                self.assertEqual(self.rows()[0]['status'], 'unknown')
                self.check_settle(folder)

    def test_hung_launch_returns_soon_and_is_only_reconciled_by_label(self):
        self.paseo = self.real()
        self.engine = self.new_engine()
        (self.root/'hang').write_text('run')
        before = time.monotonic()
        with patch.object(host_module, 'LAUNCH_TIMEOUT_S', 1, create=True):
            r = self.engine.advance(self.accept(**ext.GROUP))
        self.assertLess(time.monotonic()-before, 15)
        def runs():
            return [c for c in self.calls() if c[1][0] == 'run']
        self.assert_gone(runs()[0][0])
        self.assertEqual((r['data']['status'], r['data']['gpt_unresolved']), ('outcome_unknown', True))
        r = self.engine.advance(r)
        self.assertEqual(r['data']['status'], 'outcome_unknown')
        # The daemon finishes the killed request later.
        (self.root/'agents.json').write_text(dumps([dict(id='agent_late', cwd=r['data']['cwd'])]))
        r = self.engine.advance(r)
        self.assertEqual((r['data']['status'], r['data']['agent_id']), ('gpt_running', 'agent_late'))
        self.assertEqual(len(runs()), 1)
        self.assertNotIn('final_intent', r['data'])

    def test_sigkill_during_background_creation(self):
        folder = self.folder()
        (self.root/'hang').write_text('create')
        config = self.root/'kill.json'
        # The child has no sandbox stand-in, and guests are irrelevant here.
        conf = dict(self.conf, inbound=dict(self.conf['inbound'], guest_enabled=False))
        config.write_text(dumps(dict(conf=conf, root=str(self.store.root))))
        code = ('import json,sys\n'
                'from work_assistant import inbound,inbound_day\n'
                'from work_assistant.store import Store\n'
                'v=json.load(open(sys.argv[1]));db=Store(v["root"])\n'
                'factory=lambda db,conf,bot_id=None:inbound.Engine(db,conf,bot_id=bot_id)\n'
                'inbound_day.DayWorker(factory(db,v["conf"]),factory).step()\n')
        child = subprocess.Popen([sys.executable,'-c',code,str(config)], cwd=str(Path(__file__).resolve().parent.parent))
        self.addCleanup(child.wait)
        try:
            pid = self.wait_for('create')
        finally:
            child.kill()
            child.wait()
        os.killpg(pid, signal.SIGKILL)  # Its own session, so it outlives the listener.
        self.assertEqual(self.rows()[0]['status'], 'creating')
        self.assertEqual(self.rows('inbound_day_attempts')[0]['attempts'], 1)
        self.check_settle(folder)

    def test_cancelled_command_is_killed_and_none_starts_afterwards(self):
        stop = threading.Event()
        threading.Timer(.3, stop.set).start()
        before = time.monotonic()
        result = process.execute([sys.executable,'-c','import time;time.sleep(60)'], '', self.root, cancel=stop)
        self.assertLess(time.monotonic()-before, 5)
        self.assertNotEqual(result.returncode, 0)
        with self.assertRaises(ProcessLaunchError):
            process.execute([sys.executable,'-c','pass'], '', self.root, cancel=stop)


class StatusTests(DayCase):
    """A stuck or failing status query while a deep task runs."""
    def setUp(self):
        super().setUp()
        self.queries = []
        self.stuck = True
        self.failure = ProcessResult(timed_out=True)
        def command(argv, stdin, **kw):
            name = argv[1]
            if name in ('inspect','logs','ls'):
                self.queries.append((name, kw['timeout']))
                if self.stuck:
                    time.sleep(kw['timeout'] if self.failure.timed_out and kw['timeout'] <= 1 else 0)
                    return self.failure
            if name == 'inspect':
                return ProcessResult(dumps(dict(Id='agent_fixture',Cwd=self.cwd,Status='running',PendingPermissions=[])))
            return ProcessResult('[Read] x' if name == 'logs' else '[]')
        self.paseo = Paseo(self.engine.settings, command)
        self.engine = self.new_engine()

    def running(self, status='gpt_running', **changes):
        r = self.engine.acknowledge(self.accept(**ext.GROUP, message_id='om_running'))
        self.cwd = str(self.folder())
        if status == 'gpt_running':
            changes['agent_id'] = 'agent_fixture'
        else:
            changes['launch_intent'] = {'at': inbound.now()}
        return self.engine.save(r, status=status, cwd=self.cwd, gpt_unresolved=True, **changes)

    def assert_undecided(self, r, status='gpt_running'):
        data = self.store.get(r['id'])['data']
        self.assertEqual((data['status'], data['gpt_unresolved']), (status, True))
        self.assertNotIn('final_intent', data)
        self.assertNotIn('diagnostic_final', data)
        self.assertFalse(data.get('query_failure_count'))
        self.assertFalse([x for x in self.replies if r['id'] in x[0] and x[0].endswith(':final')])
        return data

    def at(self, r, clock):
        with patch.object(inbound.time, 'time', return_value=clock):
            return self.engine.advance(self.store.get(r['id']))

    def test_hung_status_query_barely_delays_other_answers(self):
        self.answering_guest()
        r = self.running()
        sent, took = {}, {}
        def script(incoming):
            for row in self.engine.records():
                mid = row['data']['event']['message_id']
                if row['data']['status'] == 'completed' and mid in sent:
                    took.setdefault(mid, time.monotonic()-sent[mid])
            if len(sent) < 4 and self.queries and len(took) == len(sent):
                sent['om_day'+str(len(sent))] = time.monotonic()
                incoming(self.guest(len(sent)-1))
            return len(took) < 4
        with patch.object(host_module, 'QUERY_TIMEOUT_S', 1):
            self.listen(script)
        self.assertLess(max(took.values()), 5)
        self.assertLessEqual(len(self.queries), 2)  # The next attempt waits for its backoff.
        self.assert_undecided(r)

    def test_timeouts_back_off_without_deciding_then_resume(self):
        for status in ('gpt_running','outcome_unknown'):
            with self.subTest(status=status):
                self.store.db.execute('DELETE FROM records')
                self.queries.clear()
                self.replies.clear()
                self.stuck = True
                r = self.running(status)
                clock = time.time()
                r = self.at(r, clock)
                self.assertEqual(len(self.queries), 1)
                r = self.at(r, clock+inbound.QUERY_BACKOFF[0]-1)
                self.assertEqual(len(self.queries), 1)
                # Long after the launch settle time, still only timeouts.
                for i in range(1, 31):
                    r = self.at(r, clock+i*1000)
                self.assertEqual(len(self.queries), 31)
                self.assertTrue(all(timeout <= host_module.QUERY_TIMEOUT_S for _, timeout in self.queries))
                self.assert_undecided(r, status)
                self.stuck = False
                if status == 'gpt_running':
                    r = self.at(r, clock+40000)
                    self.assertEqual(self.assert_undecided(r)['agent_observation'], {'state':'running'})
                    self.assertEqual((r['data']['query_retries'], r['data']['query_retry_at']), (0, 0))

    def test_failing_tool_logs_never_starve_the_status_check(self):
        for failure in (ProcessResult(timed_out=True), ProcessResult(returncode=1)):
            with self.subTest(timed_out=failure.timed_out):
                self.store.db.execute('DELETE FROM records')
                self.queries.clear()
                self.stuck = False
                process, clock = self.paseo.process, time.time()
                def command(argv, stdin, **kw):
                    if argv[1] == 'logs':
                        self.queries.append(('logs', kw['timeout']))
                        return failure
                    return process(argv, stdin, **kw)
                with patch.object(self.paseo, 'process', command):
                    r = self.running()
                    # Each turn is late enough for a progress update and any pause.
                    for i in range(1, 7):
                        before = len(self.queries)
                        r = self.at(r, clock+i*130)
                        if i == 1:
                            self.assertEqual(len(self.queries)-before, 1)
                self.assertGreaterEqual(sum(name == 'inspect' for name, _ in self.queries), 5)
                self.assert_undecided(r)

    def test_a_timeout_neither_adds_to_nor_clears_other_failures(self):
        self.failure = ProcessResult(returncode=1)
        r = self.running()
        clock = time.time()
        step = max(inbound.QUERY_BACKOFF)+1
        # The card has expired, so each turn makes one query.
        r = self.engine.save(r, progress_stopped=True)
        for i in range(inbound.MAX_QUERY_FAILURES-1):
            r = self.at(r, clock+i*step)
        self.failure = ProcessResult(timed_out=True)
        for i in range(10, 20):
            r = self.at(r, clock+i*step)
        self.assertEqual((r['data']['status'], r['data']['query_failure_count']), ('gpt_running', inbound.MAX_QUERY_FAILURES-1))
        self.failure = ProcessResult(returncode=1)
        r = self.at(r, clock+20*step)
        self.assertTrue(r['data']['diagnostic_final'])
        self.assertTrue(r['data']['gpt_unresolved'])
        # The lookup that may release the slot later also backs off.
        self.failure = ProcessResult(timed_out=True)
        r = self.engine.save(r, status='outcome_unknown', agent_id=None, launch_intent={'at': inbound.now()})
        count = len(self.queries)
        for offset in (0, 1, 2):
            r = self.at(r, clock+21*step+offset)
        self.assertEqual(len(self.queries), count+1)
        self.assertTrue(r['data']['gpt_unresolved'])

    def test_one_status_check_shares_one_deadline(self):
        self.cwd = str(self.root)
        clock = [100]
        def command(argv, stdin, **kw):
            self.queries.append(kw['timeout'])
            clock[0] += 4
            if argv[1] == 'wait':
                return ProcessResult(dumps(dict(agentId='agent_fixture', status='idle')))
            return ProcessResult(dumps(dict(Id='agent_fixture',Cwd=self.cwd,Status='idle',PendingPermissions=[])))
        cli = Paseo(self.engine.settings, command)
        with patch.object(host_module.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(cli.inspect('agent_fixture', self.cwd)['state'], 'terminal')
            self.assertEqual(self.queries, [10, 6, 2])
            clock[0] += 1
            def slow(argv, stdin, **kw):
                result = command(argv, stdin, **kw)
                clock[0] += 7
                return result
            cli.process = slow
            with self.assertRaises(QueryTimeout):
                cli.inspect('agent_fixture', self.cwd)

    def test_timeout_is_still_a_timeout_when_macos_refuses_the_group_kill(self):
        # killpg gives EPERM on macOS when the group's only member has already exited.
        with patch.object(process.os, 'killpg', side_effect=PermissionError):
            result = process.execute([sys.executable,'-c','import time;time.sleep(30)'], '', self.root, timeout=.2)
        self.assertTrue(result.timed_out)
        self.assertNotEqual(result.returncode, 0)


class BoundTests(DayCase):
    def test_launch_timeout_is_thirty_seconds_or_a_shorter_cli_timeout(self):
        for configured, expected in ((75,30), (12,12)):
            call = Mock(return_value=ProcessResult(timed_out=True))
            cli = Paseo(dict(self.engine.settings, cli_timeout=configured), process=call)
            with self.assertRaises(ValueError):
                cli.launch('key', self.root, self.root/'request.json', self.root/inbound.RESULT)
            self.assertEqual(call.call_args.kwargs['timeout'], expected)

    def test_creation_timeout_is_short_and_inside_the_settle_time(self):
        call = Mock(return_value=ProcessResult(timed_out=True))
        with self.assertRaises(ValueError):
            Paseo(dict(paseo_argv=['fixture'], cli_timeout=75), process=call).create_workspace('/fixture', 'title')
        self.assertEqual(call.call_args.kwargs['timeout'], host_module.CREATE_TIMEOUT_S)
        self.assertLessEqual(host_module.CREATE_TIMEOUT_S, 20)
        # A deep task that arrives during a failing creation still outlasts it.
        self.assertGreater(sum(inbound.DISPATCH_BACKOFF),
                           host_module.QUERY_TIMEOUT_S+host_module.CREATE_TIMEOUT_S+host_module.CREATE_SETTLE_S)

    def test_waiting_for_the_background_attempt_uses_no_retries(self):
        self.options.update(group_routing='direct')
        self.engine = self.new_engine()
        folder = self.folder()
        clock = time.time()
        r = self.accept(**ext.GROUP)
        with self.store.inspection_lock(['inbound_day_'+host_module.digest(str(folder))]):
            for i in range(10):
                with patch.object(inbound.time, 'time', return_value=clock+i*3):
                    r = self.engine.advance(r)
        self.assertEqual((r['data']['status'], r['data'].get('dispatch_retries',0)), ('escalating',0))
        with patch.object(inbound.time, 'time', return_value=clock+100):
            self.assertEqual(self.engine.advance(r)['data']['status'], 'gpt_running')
        self.assertEqual(len(self.created), 1)


if __name__ == '__main__':
    unittest.main()
