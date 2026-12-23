"""Write intents reach stable storage before the external call. All I/O is synthetic."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import test_inbound as base
import test_inbound_delivery as delivery
import test_messages
import test_reactions
import test_update_cards
from work_assistant import inbound, messages, reactions
from work_assistant.hosts.base import NotStarted
from work_assistant.store import Store

FULL = getattr(fcntl, 'F_FULLFSYNC', None)


class SyncProbe:
    """Observe real system calls. The probe never replaces a successful sync."""
    def __init__(self, case, store):
        self.store, self.events, self.fail = store, [], False
        main = store.root/'state.sqlite3'
        self.names = {}
        for name, path in (('main',main), ('wal',Path(str(main)+'-wal'))):
            info = path.stat()
            self.names[info.st_dev,info.st_ino] = name
        for context in (patch.object(fcntl,'fcntl',self.wrap(fcntl.fcntl,FULL)), patch.object(os,'fsync',self.wrap(os.fsync,None))):
            context.start()
            case.addCleanup(context.stop)

    def wrap(self, call, command):
        def observed(fd, *args):
            info = os.fstat(fd)
            name = self.names.get((info.st_dev,info.st_ino))
            wanted = args[:1] == (command,) if command is not None else FULL is None and not args
            if not name or not wanted:
                return call(fd,*args)
            if self.fail:
                raise OSError(5,'synthetic sync failure')
            result = call(fd,*args)
            self.events.append((name,self.rows()))
            return result
        return observed

    def rows(self):
        # A separate connection sees committed rows only.
        db = sqlite3.connect((self.store.root/'state.sqlite3').as_uri()+'?mode=ro',uri=True)
        try:
            return ''.join(row[0] for row in db.execute('SELECT data FROM records'))
        finally:
            db.close()

    def check(self, case, needle):
        """Both files were synced after the intent was committed."""
        self.events, events = [], self.events
        case.assertEqual([name for name,rows in events if needle in rows][-2:],['wal','main'])


class MessageSync(unittest.TestCase):
    setUp = test_messages.MessageTests.setUp

    def deliver(self, **kwargs):
        def transport(method,url,body=None,headers=None):
            if method == 'POST' and '/im/v1/messages' in url:
                self.probe.check(self,'"status":"sending"')
                self.posts += 1
            return self.transport(method,url,body,headers)
        return messages.send(self.store,self.settings,'sync-fixture','chat_id','oc_fixture',self.source,
                             confirm=True,transport=transport,**kwargs)

    def test_send_syncs_intent_before_post(self):
        self.posts, self.probe = 0, SyncProbe(self,self.store)
        self.assertEqual(self.deliver()['status'],'completed')
        self.assertEqual(self.posts,1)

    def test_failed_sync_is_proven_unsent_and_can_be_retried(self):
        self.posts, self.probe = 0, SyncProbe(self,self.store)
        self.probe.fail = True
        failed = self.deliver()
        self.assertEqual((failed['status'],failed['verification_status'],self.posts),('failed','not_sent',0))
        self.assertTrue(messages.send_preflight_failed(self.store.get(failed['action_id'])['data']))
        self.probe.fail = False
        self.assertEqual(self.deliver(retry_preflight=True,reason='synthetic retry')['status'],'completed')
        self.assertEqual(self.posts,1)

    def test_checkpoint_before_sync_still_reaches_storage(self):
        self.probe = SyncProbe(self,self.store)
        other = Store(self.store.root)
        self.addCleanup(other.close)
        self.store.record('fixture',{'marker':'checkpointed'})
        self.assertEqual(other.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
        self.assertEqual((self.store.root/'state.sqlite3-wal').stat().st_size,0)
        self.store.sync_intent()
        self.probe.check(self,'checkpointed')
        self.assertIn(b'checkpointed',(self.store.root/'state.sqlite3').read_bytes())

    def test_sync_refuses_an_open_transaction(self):
        with self.assertRaises(ValueError), self.store.transaction():
            self.store.sync_intent()

    def test_main_descriptor_is_shared_and_released(self):
        from work_assistant import store as module
        info = (self.store.root/'state.sqlite3').stat()
        key = info.st_dev,info.st_ino
        fd = module._MAIN_FILES[key][0]
        other = Store(self.store.root)
        self.assertEqual(module._MAIN_FILES[key],[fd,2])
        other.close()
        other.close()
        self.assertEqual(module._MAIN_FILES[key],[fd,1])
        self.store.sync_intent()
        self.store.close()
        self.assertNotIn(key,module._MAIN_FILES)
        with self.assertRaises(OSError):
            os.fstat(fd)


class UpdateSync(unittest.TestCase):
    setUp = test_messages.MessageTests.setUp
    prepare = test_update_cards.UpdateCardTests.prepare

    def http(self, method, *args):
        if method == 'PATCH':
            self.probe.check(self,'"status":"sending"')
        return test_update_cards.UpdateCardTests.http(self,method,*args)

    def update(self, **kwargs):
        return messages.update_card(self.store,self.settings,self.original['action_id'],'update-fixture',
                                    self.card_file,confirm=True,transport=self.http,**kwargs)

    def patches(self):
        return sum(call[0] == 'PATCH' for call in self.calls)

    def test_patch_syncs_intent_first(self):
        self.prepare()
        self.probe = SyncProbe(self,self.store)
        self.assertEqual(self.update()['status'],'completed')
        self.assertEqual(self.patches(),1)

    def test_failed_sync_restores_parent_and_allows_proven_retry(self):
        self.prepare()
        parent = self.store.get(self.original['action_id'])['data']
        self.probe = SyncProbe(self,self.store)
        self.probe.fail = True
        failed = self.update()
        self.assertEqual((failed['status'],failed['verification_status'],self.patches()),('failed','not_updated',0))
        self.assertEqual(self.store.get(self.original['action_id'])['data'],parent)
        self.assertTrue(messages.patch_not_sent(self.store,'update-fixture',self.original['action_id']))
        self.probe.fail = False
        self.assertEqual(self.update(retry_preflight_hash=failed['text_sha256'])['status'],'completed')
        self.assertEqual(self.patches(),1)
        self.assertFalse(messages.patch_not_sent(self.store,'update-fixture',self.original['action_id']))


class ReactionSync(unittest.TestCase):
    setUp = test_reactions.ReactionTests.setUp

    def add(self):
        def process(argv, stdin, **kwargs):
            if argv[3:5] == ['api','POST']:
                self.probe.check(self,'"status":"sending"')
            return self.cli(argv,stdin,**kwargs)
        return reactions.add(self.store,self.settings,'sync-reaction','oc_fixture','om_source',confirm=True,process=process)

    def test_reaction_syncs_intent_first(self):
        self.probe = SyncProbe(self,self.store)
        self.assertEqual(self.add()['status'],'completed')
        self.assertEqual(len(self.cli.posts()),1)

    def test_failed_sync_never_posts(self):
        self.probe = SyncProbe(self,self.store)
        self.probe.fail = True
        failed = self.add()
        self.assertEqual((failed['status'],failed['verification_status']),('failed','not_added'))
        self.assertEqual(self.cli.posts(),[])


class DispatchSync(unittest.TestCase):
    setUp = base.InboundTests.setUp
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept
    deep = base.InboundTests.deep

    def test_launch_syncs_intent_first(self):
        self.probe = SyncProbe(self,self.store)
        launch = self.paseo.launch
        def checked(*args,**kwargs):
            self.probe.check(self,'"status":"gpt_dispatching"')
            return launch(*args,**kwargs)
        self.paseo.launch = checked
        self.assertEqual(self.deep()['data']['status'],'gpt_running')

    def test_failed_sync_never_launches_or_holds_the_slot(self):
        self.probe = SyncProbe(self,self.store)
        # The day workspace already exists, so only the launch intent is left to sync.
        r = self.accept()
        self.engine.day_ref(r)
        self.ds.value = base.decision(decision='escalate',answer=None)
        self.probe.fail = True
        done = self.engine.advance(r)
        self.assertFalse([call for call in self.paseo.calls if call[0] == 'run'])
        self.assertEqual(done['data']['error'],'task_not_started')
        self.assertFalse(done['data']['gpt_unresolved'])
        self.assertEqual(done['data']['status'],'needs_user')
        self.probe.fail = False
        self.assertEqual(self.deep(message_id='om_next')['data']['status'],'gpt_running')

    def test_workspace_creation_syncs_intent_first(self):
        day, folder = '2026-06-01', self.store.root/'2026-06-01'
        folder.mkdir(mode=0o700)
        self.probe = SyncProbe(self,self.store)
        create = self.paseo.create_workspace
        def checked(*args):
            self.probe.check(self,'"status":"creating"')
            return create(*args)
        self.paseo.create_workspace = checked
        self.probe.fail = True
        with self.assertRaises(NotStarted):
            self.engine.host.ensure_day(day,folder)
        self.assertEqual(self.paseo.workspaces,[])
        self.probe.fail = False
        self.assertEqual(self.engine.host.ensure_day(day,folder).id,'wks_synthetic')


class InboundSync(unittest.TestCase):
    setUpBase = delivery.Delivery.setUpBase
    setUp = delivery.Delivery.setUp
    new_engine = delivery.Delivery.new_engine
    accept = delivery.Delivery.accept
    start = delivery.Delivery.start
    answer = delivery.Delivery.answer
    resume = delivery.Delivery.resume

    def test_answer_retries_after_a_failed_sync(self):
        self.probe = SyncProbe(self,self.store)
        self.probe.fail = True
        waiting = self.answer()
        self.assertEqual(waiting['data']['status'],'finalizing')
        self.assertEqual(self.http.posts(),[])
        self.probe.fail = False
        self.assertEqual(self.resume(waiting,2)['data']['status'],'completed')
        self.assertEqual(len(self.http.posts()),1)


if __name__ == '__main__':
    unittest.main()
