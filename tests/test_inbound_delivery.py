"""Synthetic preflight failures across the engine and the shared message journal."""
import json
import os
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
from work_assistant.util import dumps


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
        self.assertIn('回复未发出', next(self.history.iterdir()).read_text())

    def test_ambiguous_post_after_preflight_retry_never_replayed(self):
        self.http.source_failures = 1
        self.http.send_error = AmbiguousError('uncertain')
        r = self.resume(self.answer(),2)
        self.assertEqual(self.new_engine().advance(r)['data']['status'],'final_unknown')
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
        self.assertIn('已私信',next(self.history.iterdir()).read_text())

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
