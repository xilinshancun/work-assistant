"""Topic placement and bounded context with local message and process fixtures."""
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import test_inbound as base
import test_inbound_extended as ext
from test_inbound_recovery import drain_retries
import test_reactions
from work_assistant import inbound, messages, reactions
from work_assistant.config import load
from work_assistant.feishu import APIError, AmbiguousError
from work_assistant.message_cards import card_projection
from work_assistant.util import dumps


TOPIC = dict(ext.GROUP, thread_id='omt_123456789', root_id='om_root', reply_to='om_parent')


class Sources:
    def __init__(self):
        self.calls = []
        self.overrides = {}

    def request(self, method, path):
        assert method == 'GET'
        mid = path.split('/')[-1]
        self.calls.append(mid)
        item = dict(message_id=mid, chat_id='oc_fixture', deleted=False, msg_type='text',
                    body=dict(content=dumps(dict(text='@/fixture parent ' + 'x'*2200))))
        if mid == 'om_root':
            post = dict(title='title', content=[[dict(tag='text', text='quoted'),
                                                 dict(tag='img', image_key='never_download'),
                                                 dict(tag='at', user_name='someone')]])
            item.update(msg_type='post', body=dict(content=dumps(post)))
        override = self.overrides.get(mid, {})
        if isinstance(override, Exception):
            raise override
        item.update(override)
        return dict(items=[item])


class TopicTransport(base.FakeReplyHTTP):
    def __init__(self, store, source, event, uncertain=False):
        super().__init__(store, source)
        self.sources[source].update(thread_id=event['thread_id'], root_id=event.get('root_id'),
                                    parent_id=event.get('reply_to'))
        self.relation.update(thread_id=event['thread_id'], root_id=event.get('root_id', source))
        self.message_changes['create_time'] = str(int(time.time()*1000)-1000)
        self.uncertain = uncertain

    def __call__(self, method, url, body=None, headers=None):
        if method == 'PATCH':
            self.calls.append((method, url, body))
            msg = self.reply_messages[url.split('/')[-1]]
            msg['body']['content'] = dumps(card_projection(json.loads(body['content'])))
            return {'code': 0, 'data': {}}
        if self.uncertain and method == 'POST' and url.endswith('/reply') and self.posts():
            self.send_error = AmbiguousError('fixture')
        return super().__call__(method, url, body, headers)


class Topics(unittest.TestCase):
    setUpBase = ext.InboundExtended.setUpBase
    new_engine = ext.InboundExtended.new_engine
    accept = ext.InboundExtended.accept
    fake_runner = ext.InboundExtended.fake_runner
    due = ext.InboundExtended.due

    def setUp(self):
        ext.InboundExtended.setUp(self)
        self.sources = Sources()
        self.history = self.root/'history'
        self.history.mkdir(mode=0o700)
        self.options['group_history_dir'] = str(self.history)
        self.engine = self.new_engine()
        self.engine.image_client = self.sources

    def flow(self, event, strategy, is_guest=False, uncertain=False):
        self.options['group_final_delivery'] = strategy
        self.engine = self.new_engine()
        self.engine.sender = self.engine._send
        self.engine.image_client = self.sources
        if is_guest:
            self.fake_runner()
        transport = TopicTransport(self.store, 'om_synthetic', event, uncertain)
        settings = load(self.root/'blank.json')['publisher']
        def adapter(fn):
            return lambda store, cfg, *a, **kw: fn(store, settings, *a, transport=transport, **kw)
        with patch.dict(os.environ, dict(FEISHU_APP_ID='cli_fixture',FEISHU_APP_SECRET='fixture-only')), \
             patch.object(inbound, 'send_message', adapter(messages.send)), \
             patch.object(messages, 'update_card', adapter(messages.update_card)):
            r = self.engine.advance(self.accept(**event, sender_id='ou_other' if is_guest else 'ou_owner'))
            if is_guest:
                run = Path(r['data']['guest_run_dir'])
                prompt = json.loads((run/'input.jsonl').read_text())['message']['content'][0]['text']
                self.assertNotIn('@', prompt.split('<message>',1)[1])
                self.assertLess(prompt.index('<message>'),prompt.index('<context>'))
                self.assertLess(prompt.index('</context>'),prompt.index('</message>'))
                self.assertIn('quoted[图片]＠someone',prompt)
                self.assertNotIn('never_download',prompt)
                (run/'stdout').write_text(dumps(dict(type='result',subtype='success',result='answer')))
                self.proc.returncode = 0
            done = self.engine.advance(self.due(r))['data']
        self.assertEqual(done['status'], 'final_unknown' if uncertain else 'completed')
        self.assertEqual(len(transport.posts()), 1 if strategy=='patch' else 2)
        for _, url, body in transport.posts():
            self.assertTrue(url.endswith('/messages/om_synthetic/reply'))
            self.assertFalse(body['reply_in_thread'])
        patches = [url for method,url,_ in transport.calls if method=='PATCH']
        self.assertEqual(len(patches),2)
        self.assertTrue(all(url.endswith('/messages/om_reply_1') for url in patches))
        kinds = ['thinking','progress-1','final']
        if strategy == 'new_message':
            kinds.append('unknown' if uncertain else 'done')
        for kind in kinds:
            delivery = done[kind+'_intent']['delivery']
            self.assertEqual(delivery['expected_thread_id'],event['thread_id'])
            self.assertEqual(delivery['reply_to_message_id'],'om_synthetic')
            receipt = done[kind+'_receipt']
            if uncertain and kind == 'final':
                self.assertEqual(receipt['status'],'outcome_unknown')
                continue
            self.assertTrue(receipt['checks']['reply_thread'])
            self.assertTrue(receipt['placement_matches_request'])
            self.assertEqual(receipt['observed_thread_id'],event['thread_id'])
            self.assertEqual(receipt['reply_source']['message_id'],'om_synthetic')
        if not uncertain:
            header = next(self.history.glob('*/*.md')).read_text().splitlines()[0]
            self.assertIn('话题', header)
            self.assertNotIn('23456789', header)

    def test_owner_topic_patch_flow(self):
        self.flow(TOPIC,'patch')
        self.assertEqual(self.sources.calls,['om_parent','om_root'])
        context = self.paseo.request['untrusted_context']
        self.assertIn('<context>',context)
        self.assertIn('＠/fixture parent',context)
        self.assertIn('title\nquoted[图片]',context)
        self.assertNotIn('x'*2001,context)

    def test_guest_topic_quoted_reply_done_flow(self):
        self.flow(TOPIC,'new_message',is_guest=True)

    def test_topic_root_without_root_id(self):
        self.flow(dict(ext.GROUP,thread_id=TOPIC['thread_id']),'patch')
        self.assertFalse(self.sources.calls)

    def test_uncertain_answer_stays_in_source_topic(self):
        self.flow(TOPIC,'new_message',uncertain=True)

    def test_different_thread_source_fails_before_post_and_bad_ack_fails_check(self):
        transport=TopicTransport(self.store,'om_synthetic',TOPIC)
        settings = load(self.root/'blank.json')['publisher']
        text=self.root/'text.txt'
        text.write_text('fixture')
        def send(request,expected):
            return messages.send(self.store,settings,request,'chat_id','oc_fixture',text,confirm=True,
                                 transport=transport,reply_to_message_id='om_synthetic',expected_thread_id=expected)
        with patch.dict(os.environ,dict(FEISHU_APP_ID='cli_fixture',FEISHU_APP_SECRET='fixture-only')):
            self.assertEqual(send('wrong-source','omt_other')['verification_status'],'not_sent')
            self.assertFalse(transport.posts())
            transport.relation.update(thread_id='omt_other')
            bad=send('wrong-placement',TOPIC['thread_id'])
            self.assertFalse(bad['reply_ack_checks']['reply_thread'])
            self.assertNotEqual(bad['verification_status'],'verified')

    def test_reaction_fallback_checks_topic(self):
        cli=test_reactions.FakeCLI(self)
        cli.source_changes.update(thread_id=TOPIC['thread_id'])
        self.conf['publisher'].update(cli_profile='fixture',cli_config_dir=str(self.root))
        original=reactions.add
        def react(*args,**kwargs):
            return original(*args,process=cli,**kwargs)
        self.engine.sender=lambda *_:dict(status='failed',verification_status='not_sent')
        with patch.object(reactions,'add',side_effect=react):
            r=self.engine.acknowledge(self.accept(**TOPIC,message_id='om_source'))
            self.assertEqual(r['data']['ack_reaction_receipt']['status'],'completed')
            self.assertEqual(r['data']['ack_reaction_intent']['expected_thread_id'],TOPIC['thread_id'])
            self.assertEqual(len(cli.posts()),1)
            wrong=original(self.store,self.conf['publisher'],'topic-mismatch','oc_fixture','om_source',
                           confirm=True,process=cli,expected_thread_id='omt_wrong')
            self.assertEqual(wrong['verification_status'],'not_added')
            self.assertEqual(len(cli.posts()),1)

    def test_context_denial_and_wrong_chat_or_deleted_are_silent(self):
        self.options.update(group_routing='auto')
        for i,bad in enumerate([APIError('230027'),dict(deleted=True),dict(chat_id='oc_other')]):
            self.engine=self.new_engine()
            self.engine.image_client=self.sources
            self.sources.overrides['om_parent']=bad
            event=dict(TOPIC,root_id='om_parent',message_id='om_case'+str(i))
            r=self.engine.advance(self.accept(**event))
            self.assertEqual(r['data']['context_errors'],['reply_to'])
            self.assertEqual(self.sources.calls.count('om_parent'),i+1)
            self.assertNotIn('untrusted_context',self.ds.calls[-1][0][1])
            self.assertNotIn('部分图片', self.replies[-1][2])
            self.assertEqual(r['data']['status'],'completed')

    def test_context_frozen_before_classifier_and_no_self_fetch(self):
        self.options.update(group_routing='auto')
        self.engine=self.new_engine()
        self.engine.image_client=self.sources
        r=self.accept(**dict(TOPIC,root_id='om_synthetic'))
        with patch.object(self.engine,'classify',side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.advance(r)
        self.assertEqual(self.sources.calls,['om_parent'])
        old=self.store.get(r['id'])
        self.assertTrue(old['data']['context_done'])
        self.assertNotIn('fixture parent',dumps(old))
        self.sources.overrides['om_parent']=dict(deleted=True)
        engine=self.new_engine()
        engine.image_client=self.sources
        engine.advance(old)
        self.assertIn('＠/fixture parent',self.ds.calls[-1][0][1])
        self.assertEqual(self.sources.calls,['om_parent'])

    def test_image_and_context_share_one_budget(self):
        self.engine.settings['image_budget_s']=2
        clock=[100.]
        def fetch(method,path):
            clock[0]+=2
            return dict(items=[dict(message_id='om_synthetic',chat_id='oc_fixture',
                                    body=dict(content=dumps(dict(content=[]))))])
        with patch.object(self.sources,'request',side_effect=fetch) as request, \
             patch.object(time,'monotonic',side_effect=lambda:clock[0]):
            r=self.engine.advance(self.accept(**TOPIC,message_type='post',content='[Image]'))
        self.assertEqual(request.call_count,1)
        self.assertEqual(r['data']['context_errors'],['reply_to','root_id'])
        self.assertFalse(r['data']['image_errors'])

    def test_bot_chain_separate_by_thread_window_across_chats(self):
        self.options.update(group_scope='all',bot_max_consecutive=1,bot_max_per_window=2)
        self.engine=self.new_engine()
        def add(n, sender, **fields):
            return self.accept(**dict(ext.GROUP, sender_type='bot', sender_id=sender, message_id='om_'+str(n),**fields))['data']['reason']
        self.assertIsNone(add(1,'ou_b',thread_id='omt_one'))
        self.assertIsNone(add(2,'ou_b',thread_id='omt_two'))
        self.assertEqual(add(3,'ou_b',chat_id='oc_other'),'bot_rate_limited')
        self.assertIsNone(add(4,'ou_c'))
        self.assertEqual(add(5,'ou_d',thread_id='omt_one'),'bot_rate_limited')
        self.assertEqual(add(6,'ou_e'),'bot_rate_limited')

    def test_guest_without_topic_fetches_only_direct_parent(self):
        self.fake_runner()
        event=dict(TOPIC,sender_id='ou_other')
        event.pop('thread_id')
        r=self.engine.advance(self.accept(**event))
        self.assertEqual(self.sources.calls,['om_parent'])
        self.assertEqual(r['data']['context_errors'],['root_skipped_guest'])
        self.assertIn('fixture parent',self.engine.context_block(r))
        self.assertNotIn('quoted',self.engine.context_block(r))

    def test_root_only_visibility_and_frozen_context_hash(self):
        event=dict(ext.GROUP,root_id='om_root',sender_id='ou_other')
        r=self.engine.sources(self.accept(**event))
        self.assertFalse(self.sources.calls)
        self.assertEqual(r['data']['context_errors'],['root_skipped_guest'])
        r=self.engine.sources(self.accept(**dict(event,sender_id='ou_owner',message_id='om_owner')))
        self.assertEqual(self.sources.calls,['om_root'])
        path=self.store.root/'inbound'/r['id']/'root_id.txt'
        path.write_text('changed')
        with self.assertRaises(inbound.ProtocolError):
            self.new_engine().context_block(r)

    def test_reaction_fallback_refuses_changed_topic_in_engine(self):
        cli=test_reactions.FakeCLI(self)
        cli.source_changes.update(thread_id='omt_different')
        self.conf['publisher'].update(cli_profile='fixture',cli_config_dir=str(self.root))
        original=reactions.add
        def react(*args,**kwargs):
            return original(*args,process=cli,**kwargs)
        self.engine.sender=lambda *_:dict(status='failed',verification_status='not_sent')
        with patch.object(reactions,'add',side_effect=react):
            r=self.engine.acknowledge(self.accept(**TOPIC,message_id='om_source'))
        self.assertNotEqual(r['data']['ack_reaction_receipt']['status'],'completed')
        self.assertEqual(cli.posts(),[])

    def test_verified_progress_then_final_auth_failure_retries_in_place(self):
        source=json.loads(base.event())['message_id']
        transport=TopicTransport(self.store,source,TOPIC)
        settings=load(self.root/'blank.json')['publisher']
        original=messages.update_card
        attempts=[]
        def update(store,cfg,parent,request,path,**kw):
            if request.endswith(':final'):
                attempts.append((parent,request,Path(path).read_bytes()))
                if len(attempts)==1:raise APIError('auth preflight')
            return original(store,settings,parent,request,path,transport=transport,**kw)
        def post(store,cfg,*args,**kw):
            return messages.send(store,settings,*args,transport=transport,**kw)
        self.engine.sender=self.engine._send
        with patch.dict(os.environ,dict(FEISHU_APP_ID='cli_fixture',FEISHU_APP_SECRET='fixture-only')), \
             patch.object(inbound,'send_message',post),patch.object(messages,'update_card',update):
            # A previously accepted bot event still has its original card plan.
            r=self.accept(**TOPIC,sender_id='ou_other',sender_type='bot')
            r['data'].pop('bot_reply')
            self.store.update_record(r['id'],r['data'])
            r=self.engine.acknowledge(r)
            for _ in range(3):
                r=self.engine.tick(self.due(r))
            self.assertEqual(r['data']['progress-3_receipt']['verification_status'],'verified')
            r=self.engine.final(r,'answer')
            self.assertEqual(r['data']['status'],'finalizing')
            self.assertIsNone(messages._find(self.store,messages._action_id(attempts[0][1])))
            engine=self.new_engine()
            engine.sender=engine._send
            done=drain_retries(engine,self.store.get(r['id']))['data']
            self.assertEqual(done['status'],'completed')
            self.assertEqual(attempts,[attempts[0]]*2)
            self.assertNotIn('final-reply_intent',done)
            self.assertEqual(len(transport.posts()),1)
            self.assertEqual(sum(m=='PATCH' for m,_,_ in transport.calls),4)
            self.assertEqual(done['final_receipt']['message_id'],done['thinking_receipt']['message_id'])

    def test_patch_preflight_interrupted_then_retry_same_action(self):
        transport=TopicTransport(self.store,'om_synthetic',TOPIC)
        settings=load(self.root/'blank.json')['publisher']
        original=messages.update_card
        def update(store,cfg,parent,request,path,**kw):
            transport.get_error=KeyboardInterrupt() if not kw.get('retry_preflight_hash') else None
            try:
                return original(store,settings,parent,request,path,transport=transport,**kw)
            finally:
                transport.get_error=None
        def post(store,cfg,*args,**kwargs):
            return messages.send(store,settings,*args,transport=transport,**kwargs)
        self.engine.sender=self.engine._send
        with patch.dict(os.environ,dict(FEISHU_APP_ID='cli_fixture',FEISHU_APP_SECRET='fixture-only')), \
             patch.object(inbound,'send_message',post),patch.object(messages,'update_card',update):
            r=self.engine.advance(self.accept(**TOPIC))
            with self.assertRaises(KeyboardInterrupt):
                self.engine.advance(r)
            saved=self.store.get(r['id'])
            self.assertEqual(saved['data']['final_receipt']['status'],'outcome_unknown')
            request='inbound:'+r['id']+':final'
            ident=messages._action_id(request)
            action=self.store.get(ident)['data']
            self.assertEqual(action['status'],'failed')
            self.assertFalse(self.store.records('message_update_intent'))
            engine=self.new_engine()
            engine.sender=engine._send
            done=drain_retries(engine,engine.advance(saved))
            self.assertEqual(done['data']['status'],'completed')
            self.assertEqual(done['data']['final_receipt']['request_id'],request)
            self.assertTrue(done['data']['final_receipt']['checks']['reply_thread'])
            engine.advance(done)
            self.assertEqual(len(transport.posts()),1)
            self.assertEqual(sum(method=='PATCH' for method,_,_ in transport.calls),1)

    def test_unknown_patch_requires_positive_preflight_evidence(self):
        r=self.engine.advance(self.accept(**TOPIC))
        parent=r['data']['progress_head']
        r=self.engine.save(r,final_delivery={'update_parent':parent})
        receipt=dict(status='outcome_unknown',verification_status='unresolved')
        check=self.engine.patch_preflight_failed
        self.assertTrue(check(r,receipt))
        request='inbound:'+r['id']+':final'
        ident=messages._action_id(request)
        data=dict(request_id=request,operation='update_card',update_parent=parent,status='preparing',
                  verification_status='not_updated',send_acknowledged=False)
        self.store.record(messages.KIND,data,ident=ident)
        self.assertTrue(check(r,receipt))
        for change in (dict(status='sending'),dict(send_acknowledged=True),dict(status='outcome_unknown'),
                       dict(status='failed',verification_status='unresolved'),dict(update_parent='different')):
            self.store.update_record(ident,dict(data,**change))
            self.assertFalse(check(r,receipt))
        self.store.update_record(ident,data)
        self.store.record('message_update_intent',dict(action_id=ident))
        self.assertFalse(check(r,receipt))

    def test_hard_kill_preflight_before_receipt_resume_only_unsent(self):
        for index,state in enumerate(('preparing','missing','sending')):
            self.paseo.matches=[]
            self.engine=self.new_engine()
            self.engine.image_client=self.sources
            r=self.engine.advance(self.accept(**dict(TOPIC,message_id='om_hard'+str(index))))
            request='inbound:'+r['id']+':final'
            ident=messages._action_id(request)
            def crash(req,chat,path):
                self.assertEqual(req,request)
                if state!='missing':
                    data=dict(operation='update_card',request_id=request,update_parent=r['data']['progress_head'],
                              status=state,verification_status='not_updated',send_acknowledged=False)
                    self.store.record(messages.KIND,data,ident=ident)
                raise KeyboardInterrupt()
            save=self.engine.save
            def no_receipt(record,**changes):
                if 'final_receipt' in changes:
                    raise KeyboardInterrupt()
                return save(record,**changes)
            self.engine.sender=crash
            with patch.object(self.engine,'save',side_effect=no_receipt),self.assertRaises(KeyboardInterrupt):
                self.engine.advance(r)
            frozen=self.store.get(r['id'])
            self.assertIn('final_intent',frozen['data'])
            self.assertNotIn('final_receipt',frozen['data'])
            before=len(self.replies)
            done=drain_retries(self.new_engine(),self.new_engine().advance(frozen))
            self.new_engine().advance(done)
            self.assertEqual(len(self.replies)-before,int(state!='sending'))
            if state=='sending':
                self.assertEqual(done['data']['status'],'final_unknown')
            else:
                self.assertEqual(done['data']['status'],'completed')
                self.assertEqual(self.replies[-1][0],request)
                delivery=done['data']['final_intent']['delivery']
                self.assertEqual(delivery['expected_thread_id'],TOPIC['thread_id'])
