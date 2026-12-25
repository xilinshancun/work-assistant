"""Offline Codex guest protocol tests. The executable is a local JSONL fixture."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_inbound_extended as ext
from work_assistant import inbound, inbound_guest as guest
from work_assistant.util import digest


class Routing(unittest.TestCase):
    setUpBase = ext.InboundExtended.setUpBase
    setUp = ext.InboundExtended.setUp
    new_engine = ext.InboundExtended.new_engine
    accept = ext.InboundExtended.accept
    fake_runner = ext.InboundExtended.fake_runner

    def configure(self):
        self.options.update(guest_provider='codex', guest_codex_argv=[sys.executable], guest_model='gpt-fixture')
        self.engine = self.new_engine()

    def test_bot_and_human_use_pinned_guest_without_claude_or_owner_slot(self):
        self.configure()
        self.fake_runner()
        (self.cfg / 'settings.json').write_text('broken')
        for kind in ('bot', 'user'):
            item = self.accept(**ext.GROUP, sender_id='ou_fixture', sender_type=kind, message_id='om_' + kind)
            running = self.engine.advance(item)
            data = running['data']
            self.assertEqual(data['status'], 'guest_running')
            self.assertEqual((data['guest_provider'], data['guest_model']), ('codex', 'gpt-fixture'))
            args, kwargs = self.popen.call_args
            self.assertTrue(guest.matches(' '.join(args[0]), Path(data['guest_run_dir'])))
            self.assertNotIn('CLAUDE_CONFIG_DIR', kwargs['env'])
            self.assertNotIn('PROXY', kwargs['env'])
            self.assertFalse(data['authority']['external_effects'])
            (Path(data['guest_run_dir']) / 'stdout').write_text(
                '{"type":"result","subtype":"success","result":"fixture answer"}\n')
            self.proc.returncode = 0
            self.assertEqual(self.engine.advance(running)['data']['status'], 'completed')
            self.assertIn('fixture answer', self.replies[-1][2])
            self.proc.returncode = None
        self.assertFalse(self.ds.calls or self.paseo.calls)

    def test_provider_never_guessed_and_authorization_changes(self):
        old = self.engine.settings
        self.configure()
        self.assertNotEqual(inbound.settings_hash(old), inbound.settings_hash(self.engine.settings))
        for change in (dict(guest_provider='automatic'), dict(guest_provider='claude'),
                       dict(guest_model='claude-fixture'), dict(guest_codex_argv=[]),
                       dict(guest_codex_argv=['relative']), dict(guest_codex_argv=[sys.executable, '--extra']),
                       dict(guest_codex_argv=['/missing/fixture/binary']), dict(p2p_routing='other')):
            with self.subTest(change=change), patch.dict(self.options, change), self.assertRaises(ValueError):
                self.new_engine()
        del self.options['guest_codex_argv']
        with self.assertRaises(ValueError):
            self.new_engine()

    def test_owner_can_use_direct_model_in_private_chat(self):
        self.configure()
        self.options.update(p2p_routing='direct', gpt_model='gpt-fixture')
        self.engine = self.new_engine()
        item = self.engine.advance(self.accept(chat_type='p2p'))
        self.assertEqual(item['data']['status'], 'gpt_running')
        self.assertEqual(item['data']['decision']['model'], 'gpt-fixture')
        self.assertFalse(self.ds.calls)

    def test_service_outage_is_not_a_request_to_shorten_the_question(self):
        for text in ('HTTP 503', 'API Error: 502', 'status_code=504', 'HTTP 403'):
            self.assertEqual(guest.failure(dict(error=text), self.root / 'missing', True), 'service')
        self.assertEqual(guest.failure(dict(error='counter 503'), self.root / 'missing', True), 'timeout')
        self.assertNotIn('缩小', guest.FAILURES['timeout'][1])


# A real child exercises stdio framing and the existing sandboxed project reader.
SERVER = r"""
import json, os, sys
from pathlib import Path
def send(**values):
    print(json.dumps(values), flush=True)
def request(method):
    row = json.loads(input())
    assert row['method'] == method
    return row.get('id'), row.get('params')
def event(method, **params):
    send(method=method, params=dict(threadId='t', **params))
mode = Path(__file__).name
assert sys.argv[1] == 'app-server'
assert not {'PASEO_AGENT_ID', 'OPENAI_API_KEY', 'CLAUDE_CONFIG_DIR', 'CODEX_HOME'}.intersection(os.environ)
config = {'features': {}}
for i, arg in enumerate(sys.argv):
    if arg == '-c':
        k, v = sys.argv[i+1].split('=', 1)
        if k.startswith('features.'):
            config['features'][k.split('.')[1]] = json.loads(v)
        else:
            config[k] = json.loads(v)
assert config['features']['shell_tool'] is False and config['features']['hooks'] is False
assert config['web_search'] == 'disabled' and config['mcp_servers'] == {}
i, p = request('initialize')
send(id=i, result={})
request('initialized')
i, p = request('config/read')
if mode == 'inherited':
    config['mcp_servers'] = {'ambient': {}}
send(id=i, result={'config':config})
i, p = request('thread/start')
assert p['model'] == 'gpt-fixture' and p['allowProviderModelFallback'] is False
assert p['ephemeral'] and p['approvalPolicy']=='never' and p['sandbox']=='read-only'
assert p['environments']==[] and p['runtimeWorkspaceRoots']==[]
assert '工作助理' in p['baseInstructions'] and 'synthetic-message' not in json.dumps(p)
assert sorted(t['name'] for t in p['dynamicTools']) == [
    'project_list_files','project_read_file','project_recent_commits','project_search']
model = 'other' if mode == 'downgrade' else p['model']
t = dict(id='t', model=model, modelProvider='openai', ephemeral=True, path=None,
         environments=['ambient'] if mode == 'environment' else [])
send(id=i, result=dict(thread=t, model=model, modelProvider='openai', approvalPolicy='never',
     sandbox=dict(type='readOnly', networkAccess=mode == 'network'), instructionSources=[], runtimeWorkspaceRoots=[]))
i, p = request('mcpServerStatus/list')
send(id=i, result={'data': ['ambient'] if mode == 'mcp' else []})
i, p = request('turn/start')
assert p['threadId']=='t' and p['environments']==[]
assert 'synthetic-message' in p['input'][0]['text'] and 'context-fixture' in p['input'][0]['text']
assert p['input'][1]['url'].startswith('data:image/png;base64,')
send(id=i, result={'turn':{'id':'r'}})
if mode=='unavailable':
    event('error', turnId='r', error={'message': 'HTTP 503 private-marker'}, willRetry=True)
if mode=='rerouted':
    event('model/rerouted', turnId='r', toModel='other')
if mode=='approval':
    send(id=105, method='item/commandExecution/requestApproval', params={})
if mode=='command':
    event('item/started', turnId='r', item={'type':'commandExecution'})
for j, path in enumerate(('file.txt', '../private.txt')):
    args = dict(threadId='t',turnId='wrong' if mode=='wrong' else 'r',callId=str(j),
                tool='shell' if mode=='unknown' else 'project_read_file',
                namespace=None,arguments={'path':path})
    send(id=100+j, method='item/tool/call', params=args)
    reply = json.loads(input())
    assert reply['id']==100+j and reply['result']['success']==(j==0)
    assert ('fixture-answer' in str(reply))==(j==0) and 'private-marker' not in str(reply)
event('item/completed', turnId='r',item=dict(type='agentMessage',phase='commentary',text='private-marker'))
if mode!='no-final':
    event('item/completed', turnId='r',item=dict(type='agentMessage',phase='final_answer',text='fixture-answer'))
if mode!='truncated':
    event('turn/completed', turn=dict(id='r', status='failed' if mode=='failed' else 'completed'))
"""


class Stdio(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir='/var/tmp' if sys.platform == 'darwin' else None)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        (self.project / 'file.txt').write_text('fixture-answer')
        (self.home / 'private.txt').write_text('private-marker')
        if not guest.SANDBOX_EXEC.is_file():
            binary = self.home / 'mock-sandbox'
            binary.write_text('#!/bin/sh\nshift 3\nexec "' + sys.executable + '" "$@"\n')
            binary.chmod(0o700)
            sandbox = patch.object(guest, 'SANDBOX_EXEC', binary)
            sandbox.start()
            self.addCleanup(sandbox.stop)

    def run_case(self, mode):
        fake = self.home / mode
        fake.write_text('#!'+sys.executable+'\n'+SERVER)
        fake.chmod(0o700)
        settings = dict(guest_provider='codex', guest_codex_argv=[str(fake)], guest_model='gpt-fixture',
                        guest_enabled=True, guest_read_root=str(self.project))
        run = self.home / ('run-'+mode)
        run.mkdir()
        image = run / 'fixture.png'
        image.write_bytes(ext.PNG)
        with patch.object(Path, 'home', return_value=self.home), patch.dict(os.environ,
                {'PASEO_AGENT_ID':'private-marker','OPENAI_API_KEY':'private-marker','CODEX_HOME':'private-marker'}):
            guest.validate(settings)
            argv, env = guest.prepare(settings, run, 'synthetic-message', [dict(path=str(image),
                bytes=len(ext.PNG), mime='image/png', sha256=digest(ext.PNG))], 'context-fixture')
        self.assertNotIn('synthetic-message', str(argv))
        self.assertNotIn('private-marker', str(env))
        result = subprocess.run(argv, input=(run/'input.jsonl').read_bytes(), cwd=run/'tmp',
                                env=env, capture_output=True, timeout=20)
        self.assertNotIn(b'private-marker', result.stdout+result.stderr)
        self.assertNotIn(b'file.txt', result.stdout+result.stderr)
        return [json.loads(row) for row in result.stdout.splitlines()]

    def test_reads_only_through_the_reader_and_returns_only_final_text(self):
        rows = self.run_case('normal')
        self.assertEqual(rows[-1]['subtype'], 'success')
        self.assertEqual(rows[-1]['result'], 'fixture-answer')
        self.assertEqual(rows[0]['message']['content'][0]['name'], 'mcp__project__read_file')

    def test_fail_closed_without_provider_fallback_or_partial_answers(self):
        for mode in ('inherited','downgrade','environment','network','mcp','rerouted','approval',
                     'command','wrong','unknown','no-final','truncated','failed','unavailable'):
            with self.subTest(mode=mode):
                rows = self.run_case(mode)
                self.assertTrue(rows[-1]['is_error'])
                self.assertNotIn('fixture-answer', str(rows))
                if mode == 'unavailable':
                    self.assertEqual(guest.failure(rows[-1],self.home/'absent',False), 'service')
