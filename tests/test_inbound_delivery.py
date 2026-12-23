"""Synthetic preflight failures across the engine and the shared message journal."""
import json
import os
import signal
import sqlite3
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import test_inbound_extended as ext
from test_inbound_escalation import ANSWER
from test_inbound_progress import mid
from test_inbound_topics import TOPIC, TopicTransport
from work_assistant import inbound, messages
from work_assistant.config import load
from work_assistant.feishu import AmbiguousError
from work_assistant.message_cards import card_projection
from work_assistant.process import TerminationRequested, termination_guard
from work_assistant.store import Busy, Store
from work_assistant.util import digest, dumps


class DeliveryHTTP(TopicTransport):
    source_failures = 0
    dm_failures = 0
    dm_id = mid(88)

    def __call__(self, method, url, body=None, headers=None):
        key = url.split('/')[-1]
        if method == 'GET' and key in self.sources and self.source_failures:
            self.source_failures -= 1
            raise AmbiguousError('synthetic source timeout')
        if method == 'POST' and 'receive_id_type=open_id' in url:
            self.calls.append((method,url,body))
            ack = dict(message_id=self.dm_id,chat_id='oc_other')
            self.reply_messages[self.dm_id] = dict(ack,msg_type='interactive',
                sender=dict(id='cli_fixture',id_type='app_id',sender_type='app'),
                body=dict(content=dumps(card_projection(json.loads(body['content'])))))
            return dict(code=0,data=ack)
        response = super().__call__(method,url,body,headers)
        if method == 'GET' and key in self.reply_messages:
            item = response['data']['items'][0]
            if item['msg_type'] == 'text':
                text = json.loads(item['body']['content'])['text']
                item['mentions'] = []
                for index, target in enumerate(('ou_guest1','ou_owner'),1):
                    token = '<at user_id="'+target+'"></at>'
                    if token in text:
                        marker = '@_user_'+str(index)
                        text = text.replace(token,marker)
                        item['mentions'].append(dict(key=marker,id=target,id_type='open_id'))
                item['body'] = dict(content=dumps(dict(text=text)))
        return response


class Delivery(unittest.TestCase):
    setUpBase = ext.InboundExtended.setUpBase
    new_engine = ext.InboundExtended.new_engine
    accept = ext.InboundExtended.accept

    def setUp(self):
        ext.InboundExtended.setUp(self)
        self.history = self.root/'history'
        self.history.mkdir(mode=0o700)
        self.options.update(group_history_dir=str(self.history))
        self.http = DeliveryHTTP(self.store, mid(0), TOPIC)
        settings = load(self.root/'blank.json')['publisher']
        self.attempts = []
        def send(store,cfg,request,kind,target,path,**kw):
            self.attempts.append((request,target,Path(path or kw['card_file']).read_bytes()))
            if kind == 'open_id' and self.http.dm_failures:
                self.http.dm_failures -= 1
                self.http.auth_error = AmbiguousError('synthetic DM auth timeout')
            else:
                self.http.auth_error = None
            return messages.send(store,settings,request,kind,target,path,transport=self.http,**kw)
        self.update = messages.update_card
        def update(store,cfg,*args,**kw):
            return self.update(store,settings,*args,transport=self.http,**kw)
        for context in (patch.dict(os.environ, FEISHU_APP_ID='cli_fixture',FEISHU_APP_SECRET='fixture-only'),
                        patch.object(inbound,'send_message',send),patch.object(messages,'update_card',update),
                        patch.object(time,'sleep')):
            context.start()
            self.addCleanup(context.stop)

    def start(self,bot=True):
        self.engine = self.new_engine()
        self.engine.sender = self.engine._send
        r = self.accept(**TOPIC,message_id=mid(0),sender_id='ou_guest1',sender_type='bot' if bot else 'user')
        return self.engine.save(r,guest_prompt_version=2)

    def resume(self,r,delay):
        engine = self.new_engine()
        engine.sender = engine._send
        before = len(self.attempts)
        with patch.object(time,'time',return_value=self.clock+delay-0.1):
            waiting = engine.advance(self.store.get(r['id']))
        self.assertEqual(len(self.attempts),before)
        self.assertEqual(waiting['data']['status'],'finalizing')
        self.clock += delay
        with patch.object(time,'time',return_value=self.clock):
            return engine.advance(waiting)

    def answer(self,answer='正文',bot=True):
        self.clock = time.time()
        with patch.object(time,'time',return_value=self.clock):
            r = self.start(bot)
            return self.engine.final(r,answer)

    def restart(self, r):
        self.clock = time.time()
        engine = self.new_engine()
        engine.sender = engine._send
        with patch.object(time,'time',return_value=self.clock):
            return engine.advance(self.store.get(r['id']))

    def terminate_preflight(self, stage):
        r = self.start()
        original = self.http.__class__.__call__
        def interrupt(http,method,url,*args,**kwargs):
            if ((stage=='source' and method=='GET' and url.endswith(mid(0))) or
                    (stage=='auth' and url.endswith('/tenant_access_token/internal'))):
                signal.raise_signal(signal.SIGTERM)
            return original(http,method,url,*args,**kwargs)
        with termination_guard(),patch.object(DeliveryHTTP,'__call__',interrupt),self.assertRaises(TerminationRequested):
            self.engine.final(r,'正文')
        self.assertEqual(self.store.get(r['id'])['data']['final_receipt']['status'],'outcome_unknown')
        self.assertEqual(self.http.posts(),[])
        done = self.resume(self.restart(r),2)
        self.assertEqual(done['data']['final_receipt']['verification_status'],'verified')
        self.assertEqual(self.attempts,[self.attempts[0]]*2)
        self.assertEqual(len(self.http.posts()),1)

    def test_sigterm_during_auth(self):
        self.terminate_preflight('auth')

    def test_sigterm_during_source_get(self):
        self.terminate_preflight('source')

    def interrupt_send(self, stage, kind='final', bot=True):
        # Stop at a committed boundary and skip receipt cleanup as on a hard kill.
        self.options.update(group_final_delivery='new_message')
        r = self.start(bot)
        action = messages._action_id('inbound:'+r['id']+':'+kind)
        original_attempt = self.engine._attempt_reply
        original_save = messages._save
        save = self.engine.save
        def before_send(record,name,path):
            if name==kind and stage=='absent':
                raise KeyboardInterrupt()
            return original_attempt(record,name,path)
        def checkpoint(store,record,**changes):
            if record['id']==action and stage=='preparing' and changes.get('status')=='failed':
                raise KeyboardInterrupt()  # A hard kill cannot save a cleanup receipt.
            saved = original_save(store,record,**changes)
            if record['id']==action and saved['data']['status']==stage:
                raise KeyboardInterrupt()
            return saved
        def skip_receipt(record,**changes):
            if kind+'_receipt' in changes:
                raise KeyboardInterrupt()
            return save(record,**changes)
        with patch.object(self.engine,'_attempt_reply',before_send),patch.object(messages,'_save',checkpoint), \
             patch.object(self.engine,'save',skip_receipt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,ANSWER if kind=='escalation' else '正文')
        other = Store(self.store.root)
        try:
            row = messages._find(other,action)
            self.assertEqual(row['data']['status'] if row else 'absent',stage)
            self.assertNotIn(kind+'_receipt',other.get(r['id'])['data'])
        finally:
            other.close()
        return r

    def check_ledger_rebuild(self, record, status):
        before = self.store.get(record['id'])
        attempts = len(self.attempts)
        index, = self.history.glob('*/index.json')
        for rebuild in (False, True):
            if rebuild:
                self.new_engine().ledger.rebuild(apply=True)
            row, = json.loads(index.read_text())
            self.assertEqual((row['id'], row['status']), (record['id'], status))
            text = (index.parent/row['file']).read_text()
            self.assertIn(status, text.splitlines()[0])
            self.assertIn('正文', text)
            self.assertEqual('回复未发出' in text, status == '未完成')
        self.assertEqual(self.store.get(record['id']), before)
        self.assertEqual(len(self.attempts), attempts)

    def test_rebuild_during_owner_dm_retry_keeps_group_result(self):
        self.http.dm_failures = 1
        waiting = self.answer(ANSWER)
        self.assertEqual(waiting['data']['status'], 'finalizing')
        self.check_ledger_rebuild(waiting, '已回复')
        done = self.resume(waiting, 2)
        self.check_ledger_rebuild(done, '已回复')
        self.assertIn('已私信', next(self.history.glob('*/*.md')).read_text())
        self.assertEqual(len(self.http.posts()), 2)

    def test_restart_bot_intent_without_action(self):
        r = self.interrupt_send('absent')
        done = self.resume(self.restart(r),2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(len(self.http.posts()),1)
        self.assertEqual(self.store.records('message_preflight_retry'),[])

    def test_restart_person_preparing(self):
        r = self.interrupt_send('preparing',bot=False)
        done = self.resume(self.restart(r),2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(self.attempts,[self.attempts[0]]*2)
        self.assertEqual(len(self.http.posts()),1)

    def test_recovered_preparing_is_still_pre_post(self):
        r = self.interrupt_send('preparing')
        request = 'inbound:'+r['id']+':final'
        with self.store.inspection_lock(['message:'+digest(request)]):
            action = self.store.get(messages._action_id(request))
            failed = messages._recover(self.store,action)
        self.assertFalse(messages.send_preflight_failed(failed['data']))
        done = self.resume(self.restart(r),2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(len(self.http.posts()),1)

    def test_sending_during_backoff_cancels_recovery(self):
        r = self.interrupt_send('preparing')
        waiting = self.restart(r)
        self.assertEqual(waiting['data']['status'],'finalizing')
        action = self.store.get(messages._action_id('inbound:'+r['id']+':final'))
        messages._save(self.store,action,status='sending',verification_status='unresolved')
        done = self.resume(waiting,2)
        self.assertEqual(done['data']['status'],'final_unknown')
        self.assertEqual(len(self.attempts),1)
        self.assertEqual(self.http.posts(),[])

    def test_restart_owner_dm_without_action(self):
        r = self.interrupt_send('absent','escalation')
        done = self.resume(self.restart(r),2)
        self.assertEqual(done['data']['escalation_receipt']['verification_status'],'verified')
        self.assertEqual(len(self.http.posts()),2)

    def test_restart_owner_dm_preparing(self):
        r = self.interrupt_send('preparing','escalation')
        done = self.resume(self.restart(r),2)
        self.assertEqual(done['data']['escalation_receipt']['verification_status'],'verified')
        self.assertEqual(self.attempts[1:], [self.attempts[1]]*2)
        self.assertEqual(len(self.http.posts()),2)

    def test_sending_checkpoint_is_durable_and_never_replayed(self):
        r = self.interrupt_send('sending')
        request = 'inbound:'+r['id']+':final'
        find = messages._find
        def locked_read(store,ident):
            if ident==messages._action_id(request):
                with self.assertRaises(Busy), store.inspection_lock(['message:'+digest(request)]):
                    pass
            return find(store,ident)
        with patch.object(messages,'_find',locked_read):
            done = self.restart(r)
        self.assertEqual(done['data']['status'],'final_unknown')
        self.assertEqual(self.restart(done)['data']['status'],'final_unknown')
        self.assertEqual(len(self.attempts),1)
        self.assertEqual(self.http.posts(),[])

    def test_busy_request_rechecked_after_release(self):
        r = self.start()
        self.clock = time.time()
        lock = 'message:'+digest('inbound:'+r['id']+':final')
        with self.store.inspection_lock([lock]),patch.object(time,'time',return_value=self.clock):
            waiting = self.engine.final(r,'正文')
            self.assertEqual(self.http.posts(),[])
            self.assertEqual(waiting['data']['status'],'finalizing')
        done = self.resume(waiting,2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(len(self.http.posts()),1)

    def test_live_lock_never_authorizes_retry(self):
        r = self.interrupt_send('preparing')
        lock = 'message:'+digest('inbound:'+r['id']+':final')
        with self.store.inspection_lock([lock]):
            waiting = self.restart(r)
            for delay in (2,5,10):
                self.check_ledger_rebuild(waiting, '处理中')
                waiting = self.resume(waiting,delay)
        self.assertEqual(waiting['data']['status'],'final_unknown')
        self.check_ledger_rebuild(waiting, '结果待确认')
        self.assertEqual(len(self.attempts),1)
        self.assertEqual(self.http.posts(),[])

    def test_database_locked_at_insert(self):
        original = self.store.record
        def locked(kind,*args,**kw):
            if kind==messages.KIND:
                raise sqlite3.OperationalError('database is locked')
            return original(kind,*args,**kw)
        with patch.object(self.store,'record',locked):
            waiting = self.answer()
        done = self.resume(waiting,2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(self.attempts,[self.attempts[0]]*2)
        self.assertEqual(len(self.http.posts()),1)

    def test_database_locked_saving_sending_for_fallback(self):
        r = self.start(bot=False)
        r = self.engine.acknowledge(r)
        update = self.update
        def unavailable(*args,**kwargs):
            if args[3].endswith(':final'):
                raise OSError('preflight')
            return update(*args,**kwargs)
        self.update = unavailable
        original = self.store.update_record
        def locked(ident,data,*args,**kw):
            if data.get('status')=='sending' and data['request_id'].endswith(':final-reply'):
                raise sqlite3.OperationalError('database is locked')
            return original(ident,data,*args,**kw)
        self.clock = time.time()
        with patch.object(time,'time',return_value=self.clock):
            r = self.engine.final(r,'正文')
        with patch.object(self.store,'update_record',locked):
            for delay in (2,5,10):
                r = self.resume(r,delay)
        self.assertEqual(len(self.http.posts()),1)
        done = self.resume(r,2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(self.attempts[-2],self.attempts[-1])
        self.assertEqual(len(self.http.posts()),2)
        self.assertEqual(done['data']['done_receipt']['verification_status'],'verified')

    def test_bot_source_retry_posts_once(self):
        self.http.source_failures = 2
        r = self.resume(self.resume(self.answer(),2),5)
        self.assertEqual(r['data']['final_receipt']['verification_status'],'verified')
        self.assertEqual(self.attempts,[self.attempts[0]]*3)
        self.assertEqual(len(self.http.posts()),1)
        self.assertTrue(self.http.posts()[0][2]['reply_in_thread'])

    def test_new_message_source_retry_for_person(self):
        self.options.update(group_final_delivery='new_message')
        self.http.source_failures = 1
        r = self.resume(self.answer(bot=False),2)
        self.assertEqual(r['data']['status'],'completed')
        self.assertEqual(len(self.http.posts()),1)
        self.assertEqual(self.http.posts()[0][2]['msg_type'],'interactive')

    def test_exhausted_reply_is_failed_in_history(self):
        self.http.source_failures = 4
        r = self.answer()
        for delay in (2,5,10):
            r = self.resume(r,delay)
        self.assertEqual(r['data']['status'],'final_failed')
        self.assertEqual(self.http.posts(),[])
        self.assertEqual(self.attempts,[self.attempts[0]]*4)
        self.check_ledger_rebuild(r, '未完成')

    def test_ambiguous_post_after_preflight_retry_never_replayed(self):
        self.http.source_failures = 1
        self.http.send_error = AmbiguousError('uncertain')
        waiting = self.answer()
        self.check_ledger_rebuild(waiting, '处理中')
        r = self.resume(waiting,2)
        self.assertEqual(self.new_engine().advance(r)['data']['status'],'final_unknown')
        self.check_ledger_rebuild(r, '结果待确认')
        self.assertEqual(len(self.http.posts()),1)

    def test_dm_failed_journal_survives_missing_inbound_receipt(self):
        self.http.dm_failures = 1
        r = self.start()
        save = self.engine.save
        def interrupt(record,**changes):
            if 'escalation_receipt' in changes:
                raise KeyboardInterrupt()
            return save(record,**changes)
        with patch.object(self.engine,'save',side_effect=interrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,ANSWER)
        self.clock = time.time()
        with patch.object(time,'time',return_value=self.clock):
            waiting = self.new_engine().advance(self.store.get(r['id']))
        done = self.resume(waiting,2)
        self.assertEqual(done['data']['escalation_receipt']['verification_status'],'verified')
        self.assertEqual(len(self.http.posts()),2)

    def test_changed_journal_target_blocks_scheduled_retry(self):
        self.http.source_failures = 1
        r = self.answer()
        self.assertEqual(r['data']['status'],'finalizing')
        action = self.store.get(r['data']['final_receipt']['action_id'])
        self.store.update_record(action['id'],dict(action['data'],target_sha256='different'))
        done = self.resume(r,2)
        self.assertEqual(done['data']['status'],'final_unknown')
        self.assertEqual(len(self.attempts),1)
        self.assertEqual(self.http.posts(),[])

    def test_changed_dm_during_backoff_stops_without_resending_group(self):
        self.http.dm_failures = 1
        r = self.answer(ANSWER)
        self.assertEqual(r['data']['status'],'finalizing')
        (self.store.root/'inbound'/r['id']/'escalation.json').write_text('changed')
        done = self.resume(r,2)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(done['data']['escalation_receipt']['verification_status'],'not_sent')
        self.assertEqual(len(self.http.posts()),1)
        self.assertEqual(len(self.attempts),2)

    def test_dm_auth_retry_reuses_frozen_card(self):
        self.http.dm_failures = 2
        r = self.resume(self.resume(self.answer(ANSWER),2),5)
        self.assertEqual(r['data']['escalation_receipt']['verification_status'],'verified')
        self.assertEqual(self.attempts[1:],[self.attempts[1]]*3)
        self.assertEqual(len(self.http.posts()),2)
        self.assertEqual(self.attempts[1][1],'ou_owner')

    def test_failed_group_answer_still_forwards_after_exhaustion(self):
        self.http.source_failures = 4
        r = self.answer(ANSWER)
        for delay in (2,5,10):
            self.assertEqual(self.http.posts(),[])
            r = self.resume(r,delay)
        self.assertEqual(r['data']['status'],'final_failed')
        self.assertEqual(len(self.http.posts()),1)
        self.assertIn('群里的回复未发出，请直接回复对方',self.attempts[-1][2].decode())
        self.assertEqual(r['data']['escalation_receipt']['verification_status'],'verified')
        self.assertIn('已私信',next(self.history.glob('*/*.md')).read_text())

    def test_killed_last_patch_preflight_releases_fallback(self):
        r = self.start(bot=False)
        r = self.engine.acknowledge(r)
        update = self.update
        attempts = []
        def interrupt(*args,**kw):
            attempts.append(args[3])
            if len(attempts)<4:
                raise OSError('fixture')
            if len(attempts)==4:
                with patch.object(messages,'make_client',side_effect=KeyboardInterrupt), \
                     patch.object(messages,'_save',side_effect=KeyboardInterrupt):
                    return update(*args,**kw)
            return update(*args,**kw)
        self.update = interrupt
        self.clock = time.time()
        with patch.object(time,'time',return_value=self.clock):
            r = self.engine.final(r,'正文')
        r = self.resume(self.resume(r,2),5)
        with self.assertRaises(KeyboardInterrupt):
            self.resume(r,10)
        action = messages._action_id(attempts[0])
        self.assertEqual(self.store.get(action)['data']['status'],'preparing')
        engine = self.new_engine()
        engine.sender = engine._send
        done = engine.advance(self.store.get(r['id']))['data']
        self.assertEqual(self.store.get(action)['data']['verification_status'],'not_updated')
        self.assertEqual(self.store.get(action)['data']['status'],'failed')
        self.assertEqual(done['status'],'completed')
        self.assertEqual(len(self.http.posts()),2)
        self.assertEqual(done['done_receipt']['verification_status'],'verified')
        self.assertEqual(sum(m=='PATCH' for m,_,_ in self.http.calls),1)
