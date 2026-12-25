"""Local fixtures for the owner task that ended after a permission prompt."""
from pathlib import Path
import stat
import unittest
from unittest.mock import patch

import test_inbound as base
from work_assistant import inbound
from work_assistant.inbound_paseo import Paseo, ProtocolError, QueryError
from work_assistant.util import digest


class OwnerSlot(unittest.TestCase):
    setUp = base.InboundTests.setUp
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept
    deep = base.InboundTests.deep

    def interrupted(self):
        row = self.deep()
        self.paseo.state = 'needs_user'
        held = self.engine.advance(row)
        self.assertEqual(held['data']['status'], 'needs_user')
        self.assertTrue(held['data']['gpt_unresolved'])
        return held

    def test_next_owner_question_checks_the_old_agent_once_and_never_replays(self):
        held = self.interrupted()
        self.paseo.state = 'terminal'
        self.paseo.matches = []
        sent = list(self.replies)
        started = self.new_engine().advance(self.accept(message_id='om_another'))
        self.assertEqual(started['data']['status'], 'gpt_running')
        self.assertEqual([x[1] for x in self.paseo.calls if x[0]=='run'], [held['id'], started['id']])
        self.assertTrue(all(started['id'] in key for key, _, _ in self.replies[len(sent):]))
        released = self.store.get(held['id'])
        self.assertFalse(released['data']['gpt_unresolved'])
        self.assertTrue(released['data']['resolution']['automatic'])
        for key in ('status', 'final_receipt', 'final_text_hash'):
            self.assertEqual(released['data'][key], held['data'][key])
        self.engine.recheck_slot(held)
        self.assertEqual(len(self.store.records('inbound_resolution')), 1)

    def test_unknown_agent_and_unconfirmed_states_do_not_allow_a_second_launch(self):
        held = self.interrupted()
        sent = list(self.replies)
        for view in (OSError(), QueryError(), ProtocolError(), {}, None, {'state':'running'},
                     {'state':'needs_user'}, {'state':'needs_user','stopped':'yes'}):
            with self.subTest(view=view), patch.object(self.paseo, 'inspect', side_effect=[view]):
                self.assertEqual(self.engine.recheck_slot(held), held)
        with patch.object(self.paseo, 'inspect', side_effect=AssertionError('must not query')):
            for change in (dict(agent_id=None), dict(settings_hash='changed'), dict(app_id='cli_other'),
                           dict(sender_class='guest_user'), dict(status='outcome_unknown'), dict(cwd='')):
                row = dict(held, data=dict(held['data'], **change))
                self.assertEqual(self.engine.recheck_slot(row), row)
        self.assertEqual(sent, self.replies)
        self.assertEqual(self.store.get(held['id']), held)
        busy = self.deep(message_id='om_two')
        self.assertIn('Paseo', self.replies[-1][2])
        self.assertEqual(busy['data']['status'], 'needs_user')
        self.assertEqual(sum(call[0]=='run' for call in self.paseo.calls), 1)

    def test_late_check_cannot_overwrite_an_operator_change(self):
        held = self.interrupted()
        current = self.engine.save(held, status='final_unknown')
        self.paseo.state = 'terminal'
        self.assertEqual(self.engine.recheck_slot(held), current)
        self.assertEqual(self.store.get(held['id']), current)
        self.assertFalse(self.store.records('inbound_resolution'))

    def test_request_is_private_and_next_to_the_owner_worktree(self):
        record = self.deep()
        data = record['data']
        path = Path(data['request_path'])
        self.assertEqual(path, Path(data['cwd']).parent/'.requests'/(record['id']+'.json'))
        self.assertEqual(digest(path.read_bytes()),data['launch_intent']['request_hash'])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertFalse(self.paseo.request['authority']['external_effects'])
        self.assertEqual(self.engine.advance(record)['data']['status'], 'completed')

    def test_redirected_input_directory_cannot_write_or_launch(self):
        root = Path(self.engine.settings['worktree_root'])
        root.mkdir()
        target = self.root/'unrelated'
        target.mkdir(mode=0o700)
        (root/'.requests').symlink_to(target, target_is_directory=True)
        with self.assertRaises(ProtocolError):
            self.deep()
        self.assertFalse(list(target.iterdir()))
        self.assertFalse(self.paseo.calls)

    def test_changed_input_cannot_launch(self):
        def change(*args):
            folder = Path(self.engine.settings['worktree_root'])/'.requests'
            next(folder.glob('*.json')).write_bytes(b'{}')
            return []
        with patch.object(self.paseo, 'lookup', side_effect=change), self.assertRaises(ProtocolError):
            self.deep()
        self.assertFalse(any(c[0]=='run' for c in self.paseo.calls))

    def test_stopped_and_pending_are_distinguished(self):
        cli = Paseo(self.engine.settings)
        for state, archived, pending, stopped in (
                ('closed',False,[],True), ('error',False,[],True), ('idle',True,[],True),
                ('running',True,[],False), ('error',False,[{}],False), ('idle',False,[{}],False)):
            snapshot=dict(Id='agent',Cwd=str(self.root),Status=state,Archived=archived,PendingPermissions=pending)
            with self.subTest(snapshot=snapshot), patch.object(cli,'call',return_value=snapshot):
                view=cli.inspect('agent', self.root)
                self.assertEqual(view.get('stopped', False),stopped)
                self.assertEqual(view['state'],'needs_user')
        with patch.object(cli,'call',return_value=dict(snapshot, Archived='false')), self.assertRaises(ProtocolError):
            cli.inspect('agent', self.root)
