"""Offline guest owner-decision cards, caps, identity checks and crash boundaries."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_inbound_extended as ext
from test_inbound_progress import mid
from test_inbound_recovery import drain_retries
from test_reply_messages import project_mentions
from work_assistant import inbound, inbound_escalation as esc, inbound_guest as guest, messages
from work_assistant.message_cards import card_projection, matches_card_projection, mention_id, parse_card
from work_assistant.util import dumps


ANSWER = '正文\n<<待确认>>\n- 审批日期\n2、指定人选\n<</待确认>>'


def targets(raw):
    return [mention_id(e) for e in parse_card(raw)['elements'] if mention_id(e)]


class Blocks(unittest.TestCase):
    def test_prompt(self):
        for settings, label in [({},'负责人'),({'guest_owner_label':'Alex'},'Alex')]:
            prompt = guest.system_prompt(settings)
            for part in ('不得代','同意','接受','承诺','答应','全部作为实现要求','照你说的做','列为待确认事项',guest.join_label(label,'确认'),'编号只能来自参与者列表','不要说已转达或已通知谁','待确认区块之后不要再写任何内容','不承诺回复时间','5 项','60 字','\n<<待确认>>\n','\n<</待确认>>'):
                self.assertIn(part,prompt)

    def test_only_final_block_and_item_bounds(self):
        text = '说明\r\n<<待确认>>\r\n- A   B\n• A\tB\n* C\n1. D\n1、E\n（1）'+ '长'*90 +'\n\n6) F\n<</待确认>>\n  '
        self.assertEqual(esc.parse(text),('说明',['A B','C','D','E','长'*79+'…'],False))
        self.assertEqual(esc.parse('说明\n<<待确认>>\n- \n\n<</待确认>>'),('说明',[],False))
        self.assertEqual(esc.parse(' 原文 \r\n'),(' 原文 \r\n',[],False))

    def test_clean_preserves_terms_and_deduplicates_before_hiding(self):
        text='AK/SK 读/写 12/30 Node.js README.md v2.0'
        self.assertEqual(esc.clean(text),text)
        for token in ('docs/a.md','https://x','~/x','/x','./x','../x','C:/x','www.example.invalid',r'x\y'):
            self.assertEqual(esc.clean(token),'[已隐藏]')
        block='<<待确认>>\ndocs/a.md\ndocs/b.md\ndocs/b.md\n读/写\n<</待确认>>'
        self.assertEqual(esc.parse(block)[1],['[已隐藏]','[已隐藏]','读/写'])

    def test_embedded_paths_keep_surrounding_text(self):
        cases = [('请确认/Volumes/data/secret目录可否共享','请确认[已隐藏]目录可否共享'),
                 ('核对/Volumes/data位置','核对[已隐藏]位置'),
                 ('核对/config.ini设置','核对[已隐藏]设置'),
                 ('`/opt/app/conf`','`[已隐藏]`'),('（/etc/hosts）','（[已隐藏]）'),
                 ('请看~/work/a目录','请看[已隐藏]目录'),
                 ('请核实/Users/<name>/private/a.md。','请核实[已隐藏]。'),
                 ('请核实/Users/示例/private/a.md。','请核实[已隐藏]。'),
                 ('请读：docs/a.md，再看../b.txt。','请读：[已隐藏]，再看[已隐藏]。'),
                 (r'路径C:\demo\file.txt可读','路径[已隐藏]可读')]
        for raw,expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(esc.clean(raw),expected)

    def test_slashes_in_versions_and_labels_are_ordinary(self):
        for text in ('v1.0/v2.0','GPT-4.1/GPT-5.2','12.30/12.31','2026/12.30',
                     'A:方案一','是否从v1.9/v2.0升级','AK/SK','读/写',
                     '确认文档/API是否一致','确认中文/English两版','审批/AK由谁给'):
            with self.subTest(text=text):
                self.assertEqual(esc.clean(text),text)

    def test_private_identifiers_and_key_values_are_masked(self):
        for marker in ('inbound_'+'a'*32,'oc_'+'0a1b'*8,'ou_'+'0a1b'*8,'om_'+'0a1b'*8,'om_x100b'+'0a1b'*7,
                       'AK='+'fixture-01','SK='+'fixture/02+=='):
            with self.subTest(kind=marker[:2]):
                self.assertEqual(esc.clean('请核查'+marker+'，再确认。'),'请核查[已隐藏]，再确认。')

    def test_ordinary_labels_and_names_stay_readable(self):
        for text in ('AK=/SK=由谁提供','AK：/SK：由谁提供','AK=由谁提供','负责人/PM/QA谁签字',
                     '开发/test/prod环境哪个先上','确认文档/API/SDK三处是否一致','React/Next.js',
                     '前端/Next.js是否升级','inbound_escalation.py','inbound_deadline','日志/data由谁看',
                     '方案A:/方案B:选哪个','risk:3 由谁跟进'):
            with self.subTest(text=text):
                self.assertEqual(esc.clean(text),text)

    def test_key_values_hide_only_ascii_values(self):
        for raw,expected in [('AK=abc123，SK=def456由谁轮换','[已隐藏]，[已隐藏]由谁轮换'),
                             ('AK：abc123由谁轮换','[已隐藏]由谁轮换'),('sk: a!b$c%d由谁','[已隐藏]由谁'),
                             ('AK=abc/SK=def由谁','[已隐藏]/[已隐藏]由谁'),('AK=SK=abc由谁','AK=[已隐藏]由谁')]:
            with self.subTest(raw=raw):
                self.assertEqual(esc.clean(raw),expected)
        for name in ('access_key','secret_key','access_key_id','secret_access_key','SECRET_ACCESS_KEY'):
            for sign in '=:：':
                with self.subTest(name=name,sign=sign):
                    self.assertEqual(esc.clean('核对'+name+sign+'fixture/02+==由谁轮换'),'核对[已隐藏]由谁轮换')

    def test_rooted_paths_hide_chinese_segments(self):
        for raw,expected in [('/data/共享盘/机密目录','[已隐藏]'),('~/工作/机密.md','[已隐藏]'),
                             ('请看/data/共享盘/机密目录由谁负责','请看[已隐藏]由谁负责'),
                             ('请看~/工作/机密.md是否公开','请看[已隐藏]是否公开'),
                             ('核对/srv/a目录/b.txt，再确认','核对[已隐藏]，再确认'),
                             ('核对/Users/示例/文档/机密','核对[已隐藏]'),
                             (r'C:\用户\机密.md可读','[已隐藏]可读'),
                             ('核对/工具/run.sh设置','核对/工具[已隐藏]设置')]:
            with self.subTest(raw=raw):
                self.assertEqual(esc.clean(raw),expected)
        for root in ('Users','home','Volumes','opt','etc','private','tmp','var','usr','data','mnt','srv','root'):
            with self.subTest(root=root):
                self.assertEqual(esc.clean('核对/'+root+'/fixture位置'),'核对[已隐藏]位置')

    def test_identifiers_need_an_id_shape(self):
        for raw in ('inbound_'+'a'*32,'inbound_deadbeef','omt_'+'0a1b'*3,'omt_'+'0a1b'*4,'cli_a'+'0a1b2'*3,
                    'cli_a5'+'0b0x26e'*2):
            with self.subTest(raw=raw):
                self.assertEqual(esc.clean('核对'+raw+'由谁'),'核对[已隐藏]由谁')
        self.assertEqual(esc.clean('inbound_'+'a'*32+'_tail'),'[已隐藏]_tail')
        for text in ('cli_timeout','cli_timeout_seconds','cli_argv','om_id','oc_name','ou_id','omt_topic','on_message',
                     'on_call_end','om_fixture1','on_sha256checksum','oc_conversationname'):
            with self.subTest(text=text):
                self.assertEqual(esc.clean('核对'+text+'由谁'),'核对'+text+'由谁')

    def test_url_keeps_attached_chinese_text(self):
        for raw,expected in [('请看https://example.invalid/a?b=c是否公开','请看[已隐藏]是否公开'),
                             ('请看https://example.invalid，由谁确认','请看[已隐藏]，由谁确认'),
                             ('[说明](https://example.invalid/a)由谁写','[说明]([已隐藏])由谁写'),
                             ('https://example.invalid/文档/secret由谁写','[已隐藏]由谁写'),
                             ('SK=https://example.invalid/a由谁写','SK=[已隐藏]由谁写')]:
            with self.subTest(raw=raw):
                self.assertEqual(esc.clean(raw),expected)

    def test_visible_items_take_display_slots_before_hidden_ones(self):
        lines=['/tmp/item'+str(i) for i in range(5)]+['审批日期','指定人选']
        _,items,reason,omitted=esc.parse_with_count('<<待确认>>\n'+'\n'.join(lines)+'\n<</待确认>>')
        self.assertEqual(items,['[已隐藏]']*3+['审批日期','指定人选'])
        self.assertEqual((reason,omitted),(False,2))

    def test_list_marks_preserve_numbers_and_emphasis(self):
        for text in ('12.31 前给出密钥','12.31前确认','2.0 是否上线','3.0版本是否发布',
                     '3、5 两项需要审批','-20% 预算','*重要* 是否同意','12/30'):
            with self.subTest(text=text):
                self.assertEqual(esc.parse('<<待确认>>\n'+text+'\n<</待确认>>')[1],[text])
        self.assertEqual(esc.parse('<<待确认>>\n1. 12.31前确认\n- * 保留\n<</待确认>>')[1],
                         ['12.31前确认','* 保留'])

    def test_inline_confirmation_keeps_sentence_and_numbered_list(self):
        for text in ('上线时间【待确认】，其余三项已就绪：接口、文档、测试。',
                     '1. 接口已就绪\n2. 上线时间：「待确认」，由负责人定\n3. 文档[待确认]'):
            with self.subTest(text=text):
                self.assertEqual(esc.parse(text),(text,[],False))

    def test_inline_exact_tokens_remove_only_tokens(self):
        text='前<<待确认>>中<</待确认>>后\r\n状态【待确认】\r\n'
        self.assertEqual(esc.parse(text),('前中后\r\n状态【待确认】\r\n',[],False))

    def test_unclosed_block_keeps_all_non_marker_lines(self):
        text='上线时间【待确认】\n  <<待确认>>\n保留<<待确认>>这行\n文档[待确认]'
        self.assertEqual(esc.parse(text),('上线时间【待确认】\n保留这行\n文档[待确认]',[],'malformed_marker'))

    def test_malformed_block_keeps_close_suffix(self):
        text='前言\n《待确认》\n说明\n<</待确认>> 后续「待确认」\n< < / 待 确 认 > >'
        self.assertEqual(esc.parse(text),('前言\n说明\n后续「待确认」',[],'malformed_marker'))

    def test_marker_whitespace_and_trailing_body(self):
        for space in (' ', '\u3000'):
            text='正文\n'+space+'<<待确认>>'+space+'\n事项\n<</待确认>>'+space+'\n补充'
            self.assertEqual(esc.parse(text),('正文\n补充',['事项'],False))
        self.assertEqual(esc.parse(ANSWER+' trailing')[0],'正文\ntrailing')
        self.assertEqual(esc.parse(ANSWER+'\n<</待确认>>补充'),('正文\n补充',['审批日期','指定人选'],False))

    def test_multiple_mentions_bound_by_key_not_position(self):
        card = json.loads(inbound.Engine.card('Title',None,'text',mention='ou_guest1',
                          tail=[{'tag':'hr'},esc.mention('ou_owner'),esc.plain('details')]))
        expected = card_projection(card)
        message = dict(body=dict(content=dumps(expected)))
        project_mentions(message)
        projection = json.loads(message['body']['content'])
        entries = message['mentions']
        self.assertTrue(matches_card_projection(card,projection,entries[::-1]+[dict(key='other')]))
        self.assertFalse(matches_card_projection(card,projection,entries[:1]))
        self.assertFalse(matches_card_projection(card,projection,entries+[entries[1]]))
        self.assertFalse(matches_card_projection(card,projection,[entries[0],dict(entries[1],id='ou_other')]))
        self.assertFalse(matches_card_projection(card,projection,[entries[0],dict(entries[1],id_type='user_id')]))
        projection['elements'][-2] = projection['elements'][0]
        self.assertFalse(matches_card_projection(card,projection,entries))
        card['elements'][-2] = card['elements'][0]
        self.assertTrue(matches_card_projection(card,projection,entries[:1]))
        card['elements'].insert(-1,esc.mention('ou_other'))
        with self.assertRaises(ValueError):
            card_projection(card)


class Forwarding(unittest.TestCase):
    setUpBase = ext.InboundExtended.setUpBase
    setUp = ext.InboundExtended.setUp
    new_engine = ext.InboundExtended.new_engine
    accept = ext.InboundExtended.accept
    fake_runner = ext.InboundExtended.fake_runner

    def question(self,i=0,**changes):
        fields = dict(ext.GROUP,message_id=mid(i),sender_id='ou_guest1')
        fields.update(changes)
        return self.engine.save(self.accept(**fields),guest_prompt_version=2)

    def test_presentation_settings_validated_and_hash_stable(self):
        old = inbound.settings_hash(self.engine.settings)
        self.options.update(owner_escalation=False,owner_escalation_max_per_hour=0)
        self.assertEqual(old,inbound.settings_hash(self.new_engine().settings))
        for key,value in [('owner_escalation',1),('owner_escalation_max_per_hour',True),
                          ('owner_escalation_max_per_hour',-1),('owner_escalation_max_per_hour',1.5)]:
            with patch.dict(self.options,{key:value}),self.assertRaises(ValueError):
                self.new_engine()
        self.options['owner_open_id']='ou_other'
        self.assertNotEqual(old,inbound.settings_hash(self.new_engine().settings))

    def test_card_title_setting_names_the_bot(self):
        # A dedicated bot signs its cards with its own name; the default stays the assistant's.
        old = inbound.settings_hash(self.engine.settings)
        self.options['card_title'] = ' 示例平台负责人 '
        self.engine = self.new_engine()
        self.assertEqual(self.engine.settings['card_title'], '示例平台负责人')
        self.assertEqual(old, inbound.settings_hash(self.engine.settings))
        done = self.engine.final(self.question(), '普通答复')
        self.assertEqual(self.replies[-1][2], inbound.Engine.card('示例平台负责人', '', '普通答复', mention='ou_guest1'))
        owner = self.engine.final(self.question(1, sender_id='ou_owner'), ANSWER)
        self.assertEqual(json.loads(self.replies[-1][2])['header']['title']['content'], '示例平台负责人')
        for bad in (None, 7, '', '   ', 'x' * 49, 'a\nb', '<t', 't>'):
            with self.subTest(bad=bad), patch.dict(self.options, {'card_title': bad}), self.assertRaises(ValueError):
                self.new_engine()

    def test_guest_success_topic_patch_and_private_card(self):
        self.fake_runner()
        self.options.update(group_names={'oc_fixture':'示例群'},timezone='Asia/Shanghai',guest_owner_label='Alex')
        self.engine=self.new_engine()
        r=self.engine.advance(self.question(thread_id='omt_topic',content='问题'+'长'*330))
        run=Path(r['data']['guest_run_dir'])
        (run/'stdout').write_text(dumps(dict(type='result',subtype='success',result=ANSWER)))
        self.proc.returncode=0
        done=self.engine.advance(r)
        data=done['data']
        self.assertEqual(data['status'],'completed')
        self.assertIn('update_parent',data['final_delivery'])
        self.assertEqual(data['final_delivery']['expected_thread_id'],'omt_topic')
        self.assertEqual([req.split(':')[-1] for req,_,_ in self.replies],['thinking','final','escalation'])
        self.assertEqual([target for _,target,_ in self.replies],['oc_fixture','oc_fixture','ou_owner'])
        final=self.replies[1][2]
        self.assertEqual(targets(final),['ou_guest1','ou_owner'])
        self.assertIn('以下几项已转给 Alex 确认：',final)
        self.assertNotIn(esc.OPEN,final)
        req,_,raw=self.replies[-1]
        self.assertEqual(req,'inbound:'+r['id']+':escalation')
        card=parse_card(raw)
        self.assertEqual(targets(raw),[])
        self.assertIn('待你确认',raw)
        self.assertIn('示例群 · 群聊话题 · '+self.engine.event_time(data['event']).strftime('%Y-%m-%d %H:%M'),raw)
        self.assertIn('提问方：群成员',raw)
        self.assertIn('已在原话题回复',raw)
        self.assertEqual(card['elements'][3]['text']['content'],'原话：问题'+'长'*297+'…')
        button=card['elements'][-1]['actions'][0]
        self.assertEqual(button['url'],'https://applink.feishu.cn/client/chat/open?openChatId=oc_fixture')
        self.assertEqual(card_projection(card)['elements'][-1],[dict(tag='button',type='primary',text='打开群聊')])
        self.assertEqual(self.engine.inspect(r['id'])['record']['data']['escalation'],data['escalation'])
        self.assertFalse(self.ds.calls or self.paseo.calls or self.worktrees.calls)

    def test_existing_bot_card_mentions_both_and_keeps_tail_with_large_body(self):
        r=self.question(sender_type='bot')
        r['data'].pop('bot_reply',None)
        self.store.update_record(r['id'],r['data'])
        r=self.engine.acknowledge(r)
        self.assertEqual(targets(self.replies[0][2]),['ou_guest1'])
        done=self.engine.final(r,'😀'*4800+ANSWER)
        raw=self.replies[1][2]
        self.assertEqual(targets(raw),['ou_guest1','ou_owner'])
        self.assertTrue(done['data']['final_truncated'])
        self.assertLessEqual(len(raw.encode()),16384)
        self.assertIn('1. 审批日期\n2. 指定人选',json.loads(raw)['elements'][-1]['text']['content'])
        self.assertIn('提问方：机器人',self.replies[-1][2])
        self.assertIn('已在群里回复',self.replies[-1][2])

    def test_no_model_block_no_escalation_and_owner_never_parsed(self):
        r=self.question(content=ANSWER)
        r=self.engine.save(r,untrusted_context=ANSWER,image_text=ANSWER)
        done=self.engine.final(r,'普通答复')
        self.assertNotIn('escalation',done['data'])
        self.assertEqual(self.replies[-1][2],inbound.Engine.card('工作助理','','普通答复',mention='ou_guest1'))
        owner=self.question(1,sender_id='ou_owner')
        done=self.engine.final(owner,ANSWER)
        self.assertEqual(json.loads(self.replies[-1][2])['elements'][-1]['text']['content'],ANSWER)
        self.assertNotIn('escalation',done['data'])
        self.assertEqual(len(self.replies),2)

    def test_inline_mentions_keep_valid_block_and_owner_dm(self):
        text='上线时间【待确认】，文档<<待确认>>已就绪\n<<待确认>>\n日期「待确认」\n<</待确认>> 其余[待确认]'
        done=self.engine.final(self.question(),text)
        self.assertNotIn('escalation_parse',done['data'])
        self.assertEqual(done['data']['escalation']['items'],['日期「待确认」'])
        self.assertEqual(len(self.replies),2)
        body=parse_card(self.replies[0][2])['elements'][1]['text']['content']
        self.assertEqual(body,'上线时间【待确认】，文档已就绪\n其余[待确认]')
        self.assertIn('日期「待确认」',self.replies[1][2])

    def test_malformed_markers_never_forward_or_display(self):
        for i,text in enumerate(['正文\n《待 确 认》',ANSWER+'\n< 待 确认 >',ANSWER+'\n'+ANSWER,
                                 'intro\n<<待确认>>\nitem','intro\n【待确认】','<</待确认>>\ntext']):
            with self.subTest(i=i):
                done=self.engine.final(self.question(i),text)
                self.assertEqual(done['data']['escalation_parse'],'malformed_marker')
                self.assertNotIn('escalation',done['data'])
                self.assertNotIn('待',self.replies[-1][2])
        self.assertEqual(len(self.replies),6)

    def test_all_hidden_forwards_count_and_config_cleaned_once(self):
        self.options.update(guest_owner_label='~/x',guest_card_note='说明 docs/a.md')
        self.engine=self.new_engine()
        self.assertEqual(esc.owner_label(self.engine.settings),'负责人')
        for i,answer in enumerate(('正文','正文\n<<待确认>>\n~/x\ndocs/a.md\n<</待确认>>',ANSWER)):
            done=self.engine.final(self.question(i),answer)
            card=(self.store.root/'inbound'/done['id']/'final.json').read_text()
            self.assertIn('说明 [已隐藏]',card)
            if i==1:
                self.assertEqual(done['data']['escalation_parse'],'all_hidden')
                self.assertEqual(done['data']['escalation']['items'],[])
                self.assertEqual(done['data']['escalation']['hidden'],2)
        self.assertEqual(len(self.replies),5)

    def test_inbound_parent_never_shows_internal_session(self):
        earlier=self.question()
        self.store.record(messages.KIND,dict(message_id=mid(20),request_id='inbound:'+earlier['id']+':final'))
        self.engine.final(self.question(1,reply_to=mid(20),thread_id='omt_topic',sender_type='bot'),ANSWER)
        dm=self.replies[-1][2]
        self.assertNotIn('相关会话',dm)
        self.assertNotIn('inbound_',dm)
        self.assertNotIn(earlier['id'][8:],dm)

    def test_items_only_use_neutral_body_and_no_chat_suffix(self):
        self.engine.final(self.question(content='问'*305),'<<待确认>>\n'+'长'*82+'\n<</待确认>>')
        self.assertIn('以下几项需要确认。',self.replies[0][2])
        self.assertIn('长'*79+'…',self.replies[0][2])
        dm=parse_card(self.replies[1][2])
        self.assertTrue(dm['elements'][0]['elements'][0]['content'].startswith('群聊 · '))
        self.assertNotIn('ixture',dm['elements'][0]['elements'][0]['content'])
        self.assertIn('已在群里回复并提到了对方和你。',self.replies[1][2])
        self.assertIn('问'*299+'…',self.replies[1][2])

    def test_draft_bot_text_replace_only_before_freeze(self):
        r=self.question(sender_type='bot')
        path=self.store.root/'inbound'/r['id']/'final.txt'
        path.write_text('未冻结的旧草稿')
        with patch.object(self.engine,'reply',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,'新答复')
        frozen=self.store.get(r['id'])
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertIn('新答复',path.read_text())
        path.write_text('被改写')
        with self.assertRaises(inbound.ProtocolError):
            self.new_engine().advance(frozen)
        self.assertEqual(self.replies,[])

    def test_omitted_item_count_in_card_text_dm_and_history(self):
        history=self.root/'history'
        history.mkdir(mode=0o700)
        self.options['group_history_dir']=str(history)
        self.engine=self.new_engine()
        text='正文\n<<待确认>>\n一\n二\n三\n四\n五\n六\n- 六\n七\n<</待确认>>'
        for i,sender in enumerate(('user','bot')):
            done=self.engine.final(self.question(i,sender_type=sender),text)
            decision=done['data']['escalation']
            self.assertEqual(decision['items'],list('一二三四五'))
            self.assertEqual(decision.get('omitted'),2)
            path=next(history.glob('*/*'+done['id'][8:16]+'.md'))
            exported=path.read_text()
            self.assertEqual(exported.splitlines().count('另有 2 项未列出。'),1)
            self.engine.ledger.rebuild(apply=True)
            self.assertEqual(path.read_text(),exported)
            for content in (self.replies[-2][2],self.replies[-1][2],exported):
                self.assertIn('另有 2 项未列出',content)
                self.assertNotIn('6. 六',content)

    def test_all_hidden_items_notify_owner_with_count_only(self):
        history=self.root/'history'
        history.mkdir(mode=0o700)
        self.options['group_history_dir']=str(history)
        self.engine=self.new_engine()
        text='正文\n<<待确认>>\n'+'\n'.join('/tmp/item'+str(i) for i in range(7))+'\n<</待确认>>'
        for i,sender in enumerate(('user','bot')):
            done=self.engine.final(self.question(i,sender_type=sender),text)
            self.assertEqual(done['data']['escalation_parse'],'all_hidden')
            self.assertEqual(len(self.replies),2*i+2)
            self.assertEqual(self.replies[-1][1],'ou_owner')
            exported=next(history.glob('*/*'+done['id'][8:16]+'.md')).read_text()
            for content in (self.replies[-2][2],self.replies[-1][2],exported,dumps(done['data'])):
                self.assertNotIn('/tmp/item',content)
            for content in (self.replies[-2][2],self.replies[-1][2],exported):
                self.assertIn('有 7 项内容已隐藏，请查看原消息核对。',content)

    def test_all_hidden_items_obey_hourly_cap(self):
        self.options['owner_escalation_max_per_hour']=1
        self.engine=self.new_engine()
        text='正文\n<<待确认>>\n/tmp/item\n<</待确认>>'
        self.engine.final(self.question(),text)
        done=self.engine.final(self.question(1),text)
        self.assertEqual(done['data']['escalation']['reason'],'capped')
        self.assertEqual(len(self.replies),3)

    def test_draft_card_replace_only_before_freeze(self):
        r=self.question()
        path=self.store.root/'inbound'/r['id']/'final.json'
        path.write_text('未冻结的旧草稿')
        with patch.object(self.engine,'reply',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,'新答复')
        frozen=self.store.get(r['id'])
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertIn('新答复',path.read_text())
        path.write_text('被改写')
        with self.assertRaises(inbound.ProtocolError):
            self.engine.final(frozen,'第二次答复')
        self.assertEqual(path.read_text(),'被改写')
        self.assertEqual(self.replies,[])

    def test_pre_freeze_dm_plan_replaced_after_timezone_change(self):
        self.options['timezone']='UTC'
        self.engine=self.new_engine()
        r=self.engine.freeze_mention(self.question())
        with patch.object(self.engine,'_frozen_final',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,ANSWER)
        artifact=self.store.root/'inbound'/r['id']/'escalation-verified.json'
        before=artifact.read_bytes()
        self.options['timezone']='Asia/Shanghai'
        done=self.new_engine().final(self.store.get(r['id']),ANSWER)
        self.assertEqual(done['data']['status'],'completed')
        self.assertNotEqual(before,artifact.read_bytes())
        self.assertEqual(artifact.stat().st_mode & 0o777,0o600)
        self.assertIn('正文',self.replies[0][2])
        self.assertEqual(self.replies[1][2].encode(),artifact.read_bytes())

    def test_legacy_guest_text_and_new_run_version(self):
        r=self.accept(**ext.GROUP,message_id=mid(0),sender_id='ou_guest1')
        done=self.engine.final(r,ANSWER)
        self.assertNotIn('escalation',done['data'])
        self.assertIn(esc.OPEN,self.replies[0][2])
        self.fake_runner()
        running=self.engine.advance(self.accept(**ext.GROUP,message_id=mid(1),sender_id='ou_guest1'))
        self.assertEqual(running['data']['guest_prompt_version'],2)

    def test_bot_text_mention_cannot_be_disabled(self):
        self.options['group_mention_back']=False
        self.engine=self.new_engine()
        self.engine.final(self.question(sender_type='bot'),'答复')
        self.assertEqual(self.replies[0][2],'<at user_id="ou_guest1"></at> 答复')

    def test_bot_ack_none_still_quotes_and_mentions(self):
        self.options['group_ack_policy']='none'
        self.engine=self.new_engine()
        reactions=[]
        self.engine.reactor=lambda *args:reactions.append(args)
        r=self.engine.acknowledge(self.question(sender_type='bot'))
        self.assertEqual(reactions,[])
        self.assertNotIn('ack_reaction_intent',r['data'])
        done=self.engine.final(r,'答复')
        self.assertEqual(done['data']['final_delivery']['reply_to_message_id'],mid(0))
        self.assertEqual(self.replies[0][2],'<at user_id="ou_guest1"></at> 答复')

    def test_patch_attempt_log_only_records_exception_class(self):
        r=self.engine.acknowledge(self.question())
        def send(request,chat,path):
            if request.endswith(':final'):raise OSError('sensitive fixture')
            if request.endswith(':done'):raise inbound.ProtocolError('sensitive fixture')
            return self.sender(request,chat,path)
        self.engine.sender=send
        done=drain_retries(self.engine,self.engine.final(r,'答复'))
        attempts=done['data']['patch_attempts']
        self.assertEqual([(a['kind'],a['error_type']) for a in attempts],
                         [('final','OSError')]*4+[('done','ProtocolError')]*4)
        self.assertNotIn('sensitive fixture',dumps(done['data']))

    def test_untrusted_fields_cannot_supply_targets_links_or_paths(self):
        hostile='<at id=ou_other></at> @other https://example.invalid/private /tmp/private ../private C:\\private'
        self.options.update(guest_card_note='@other /tmp/private',guest_owner_label='@owner /tmp/private',
                            group_names={'oc_fixture':'https:example.invalid @other'})
        self.engine=self.new_engine()
        r=self.question(content=hostile+'\n'+ANSWER)
        text='正文\n<<待确认>>\n'+hostile+'\n<</待确认>>'
        done=self.engine.final(r,text)
        self.assertEqual(targets(self.replies[0][2]),['ou_guest1','ou_owner'])
        self.assertEqual(self.replies[1][1],'ou_owner')
        self.assertEqual(done['data']['escalation']['owner_open_id'],'ou_owner')
        for _,_,raw in self.replies:
            card=parse_card(raw)
            visible=dumps([e for e in card['elements'] if not mention_id(e) and e['tag']!='action'])
            for token in ('<at','@','https:','private','example.invalid','<<待确认>>'):
                self.assertNotIn(token,visible)
        self.assertFalse(self.paseo.calls or self.worktrees.calls)

    def test_cap_crosses_chats_counts_unknown_and_expires(self):
        self.options.update(group_scope='all',owner_escalation_max_per_hour=1)
        self.engine=self.new_engine()
        self.reply_status='outcome_unknown'
        first=self.engine.final(self.question(),ANSWER)
        self.assertTrue(first['data']['escalation']['forwarded'])
        self.reply_status='completed'
        second=self.engine.final(self.question(1,chat_id='oc_other'),ANSWER)
        self.assertEqual(second['data']['escalation']['reason'],'capped')
        self.assertNotIn('escalation_intent',second['data'])
        self.assertEqual(targets(self.replies[-1][2]),['ou_guest1'])
        self.assertIn('以下几项需要负责人确认',self.replies[-1][2])
        intent=first['data']['escalation_intent']
        old=(datetime.fromisoformat(intent['at'])-timedelta(hours=1)).isoformat()
        self.engine.save(first,escalation_intent=dict(intent,at=old))
        third=self.engine.final(self.question(2,chat_id='oc_other'),ANSWER)
        self.assertTrue(third['data']['escalation']['forwarded'])

    def test_sender_share_leaves_capacity_for_others(self):
        for i in range(4):
            done=self.engine.final(self.question(i),ANSWER)
            self.assertEqual(done['data']['escalation']['forwarded'],i<3)
        other=self.engine.final(self.question(4,sender_id='ou_other'),ANSWER)
        self.assertTrue(other['data']['escalation']['forwarded'])

    def test_dm_guard_rejection_without_action_is_not_sent(self):
        def send(request,target,path):
            if request.endswith(':escalation'):
                raise inbound.ProtocolError('guard')
            return self.sender(request,target,path)
        self.engine.sender=send
        done=self.engine.final(self.question(),ANSWER)
        self.assertEqual(done['data']['escalation_receipt']['verification_status'],'not_sent')
        self.assertIn('私信失败',esc.history(done['data'],'负责人'))

    def test_default_cap_is_six(self):
        for i in range(7):
            done=self.engine.final(self.question(i,sender_id='ou_other' if i%2 else 'ou_guest1'),ANSWER)
            self.assertEqual(done['data']['escalation']['forwarded'],i<6)
        self.assertEqual(len(self.replies),13)

    def test_disabled_zero_and_invalid_owner(self):
        for i,settings in enumerate([dict(owner_escalation=False),dict(owner_escalation_max_per_hour=0),
                                    dict(owner_open_id='oc_other')]):
            r=self.question(i)
            with patch.dict(self.engine.settings,settings):
                done=self.engine.final(r,ANSWER)
            self.assertFalse(done['data']['escalation']['forwarded'])
            self.assertNotIn('已转给',self.replies[-1][2])
            self.assertEqual(targets(self.replies[-1][2]),['ou_guest1'])
        self.assertEqual(len(self.replies),3)

    def test_related_session_only_for_unambiguous_outgoing_id(self):
        self.store.record(messages.KIND,dict(message_id=mid(20),request_id='paseo:fixture:send',chat_id='oc_fixture'))
        self.store.record(messages.KIND,dict(message_id=mid(21),request_id='paseo:other:send',chat_id='oc_fixture'))
        for i,fields in enumerate([dict(reply_to=mid(20)),dict(root_id=mid(20)),dict(reply_to=mid(22)),
                                   dict(reply_to=mid(20),root_id=mid(21))]):
            self.engine.final(self.question(i,**fields),ANSWER)
            raw=self.replies[-1][2]
            self.assertEqual('相关会话：paseo:fixture' in raw,i<2)
            self.assertNotIn(':send',raw)

    def test_frozen_plan_survives_policy_change_and_group_unknown(self):
        r=self.question()
        with patch.object(self.engine,'reply',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,ANSWER)
        plan=self.store.get(r['id'])
        self.assertIn('final_text_hash',plan['data'])
        self.assertIn('escalation_intent',plan['data'])
        folder=self.store.root/'inbound'/r['id']
        frozen=(folder/'escalation-unknown.json').read_bytes()
        self.options.update(owner_escalation=False,owner_escalation_max_per_hour=0,timezone='UTC')
        self.reply_status='outcome_unknown'
        with patch.object(esc,'dm_card',side_effect=AssertionError):
            done=self.new_engine().advance(plan)
        self.assertEqual(done['data']['status'],'final_unknown')
        self.assertEqual(self.replies[-1][2].encode(),frozen)
        self.assertIn('群里的回复发送结果未确认。',frozen.decode())
        self.new_engine().advance(done)
        self.assertEqual(len(self.replies),2)

    def test_crash_after_attempt_never_resends_dm(self):
        r=self.question()
        save=self.engine.save
        def interrupted(record,**changes):
            if 'escalation_receipt' in changes:
                raise KeyboardInterrupt
            return save(record,**changes)
        with patch.object(self.engine,'save',side_effect=interrupted),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,ANSWER)
        done=self.new_engine().advance(self.store.get(r['id']))
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(done['data']['escalation_receipt']['status'],'outcome_unknown')
        self.assertEqual(len(self.replies),2)

    def test_adapter_only_accepts_frozen_owner_and_artifact(self):
        r=self.question()
        send=self.engine._send
        def route(request,target,path):
            if request.endswith(':escalation'):
                for forged in ('oc_fixture','ou_other'):
                    with self.assertRaises(inbound.ProtocolError):
                        send(request,forged,path)
                return send(request,target,path)
            return self.sender(request,target,path)
        self.engine.sender=route
        with patch.object(inbound,'send_message',return_value=dict(status='completed',verification_status='verified')) as post:
            done=self.engine.final(r,ANSWER)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[2:6],('inbound:'+r['id']+':escalation','open_id','ou_owner',None))
        self.assertEqual(set(post.call_args.kwargs),{'confirm','card_file'})
        self.assertEqual(done['data']['escalation_receipt']['status'],'completed')

    def test_tampered_dm_artifact_never_sent(self):
        r=self.question()
        with patch.object(self.engine,'reply',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,ANSWER)
        (self.store.root/'inbound'/r['id']/'escalation-verified.json').write_text('changed')
        done=self.new_engine().advance(self.store.get(r['id']))
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(done['data']['escalation_receipt']['status'],'failed')
        self.assertEqual(len(self.replies),1)

    def test_history_states_and_dm_independence(self):
        history=self.root/'history'
        history.mkdir(mode=0o700)
        self.options['group_history_dir']=str(history)
        for i,(status,label) in enumerate([('completed','已私信'),('outcome_unknown','私信结果未确认'),
                                           ('failed','私信失败'),(None,'未转发（已关闭）')]):
            self.options['owner_escalation']=status is not None
            self.engine=self.new_engine()
            def sender(request,target,path):
                if request.endswith(':escalation'):
                    self.reply_status=status
                return self.sender(request,target,path)
            self.reply_status='completed'
            self.engine.sender=sender
            r=self.engine.final(self.question(i),ANSWER)
            self.assertEqual(r['data']['status'],'completed')
            path=next(history.glob('*/*'+r['id'][8:16]+'.md'))
            exported=path.read_text()
            self.assertIn('待负责人确认\n1. 审批日期\n2. 指定人选\n'+label,exported)
            self.assertNotIn('<at',exported)
            self.assertNotIn(esc.OPEN,exported)

    def test_preflight_rejection_does_not_change_group_answer(self):
        def send(request,target,path):
            if request.endswith(':escalation'):
                raise messages.MessageError('fixture')
            return self.sender(request,target,path)
        self.engine.sender=send
        r=self.engine.final(self.question(),ANSWER)
        self.assertEqual(r['data']['escalation_receipt']['verification_status'],'not_sent')
        self.assertEqual(r['data']['status'],'completed')
        self.assertEqual(len(self.replies),1)
        self.assertIn('已转给负责人确认',self.replies[0][2])

    def test_separate_final_and_verified_fallback_each_send_one_dm(self):
        for i,policy in enumerate(('patch','new_message')):
            with self.subTest(policy=policy):
                self.options['group_final_delivery']=policy
                self.engine=self.new_engine()
                r=self.engine.acknowledge(self.question(i))
                events=[]
                def send(request,target,path):
                    kind=request.split(':')[-1]
                    events.append(kind)
                    if policy=='patch' and kind=='final':
                        return dict(status='failed',verification_status='not_updated')
                    return self.sender(request,target,path)
                self.engine.sender=send
                done=drain_retries(self.engine,self.engine.final(r,ANSWER))
                self.new_engine().advance(done)
                self.assertEqual(events,['final']*4+['final-reply','escalation','done'] if not i else ['final','escalation','done'])
                self.assertEqual(done['data']['status'],'completed')
                self.assertIn('已在群里回复',(self.store.root/'inbound'/r['id']/'escalation.json').read_text())

    def test_existing_bot_card_keeps_frozen_null_mention(self):
        r=self.question(sender_type='bot')
        r['data'].pop('bot_reply',None)
        self.store.update_record(r['id'],r['data'])
        r=self.engine.save(r,mention_back=None)
        r=self.new_engine().acknowledge(r)
        done=self.new_engine().final(r,'answer')
        self.assertIn('update_parent',done['data']['final_delivery'])
        for _,_,raw in self.replies:
            self.assertEqual(targets(raw),[])

    def test_new_bot_main_and_topic_reaction_then_one_text_no_ticks(self):
        self.fake_runner()
        self.conf['publisher']['card_signature']='Fixture signature'
        self.options['group_final_delivery']='new_message'
        self.engine=self.new_engine()
        reactions=[]
        self.engine.reactor=lambda *a: reactions.append(a) or {'status':'completed'}
        for i,fields in enumerate([{},dict(thread_id='omt_topic')]):
            with self.subTest(fields=fields):
                r=self.question(i,sender_type=('bot','app')[i],**fields)
                self.assertEqual(r['data']['bot_reply'],'text')
                r=self.engine.advance(r)
                self.assertEqual(r['data']['ack_mode'],'reaction')
                self.assertEqual(r['data']['mention_back'],'ou_guest1')
                self.assertNotIn('thinking_intent',r['data'])
                self.assertEqual(len(self.replies),i)
                # Even a stray progress head, due now, cannot turn bot text into a PATCH.
                live=dict(r,data=dict(r['data'],progress_head='synthetic',progress_seq=0,
                                progress_at='2000-01-01T00:00:00+00:00',thinking_intent={'at':inbound.now()}))
                self.assertEqual(self.engine.tick(live),live)
                path=Path(r['data']['guest_run_dir'])/'stdout'
                answer='答复 @else <at user_id="ou_other"></at>\nFixture signature'
                path.write_text(dumps(dict(type='result',subtype='success',result=answer)))
                self.proc.returncode=0
                done=self.engine.advance(r)
                self.proc.returncode=None
                self.assertEqual(done['data']['final_msg_type'],'text')
                delivery=done['data']['final_delivery']
                self.assertIs(delivery['reply_in_thread'],bool(i))
                self.assertEqual(delivery['reply_to_message_id'],mid(i))
                self.assertEqual(delivery.get('expected_thread_id'),fields.get('thread_id'))
                self.assertNotIn('update_parent',delivery)
                self.assertEqual(self.replies[-1][2],'<at user_id="ou_guest1"></at> 答复 ＠else ＜at user_id="ou_other"></at>')
                self.new_engine().advance(done)
        self.assertEqual(len(self.replies),2)
        self.assertEqual(len(reactions),2)

    def test_bot_text_items_tail_and_history(self):
        history=self.root/'history'
        history.mkdir(mode=0o700)
        self.options['group_history_dir']=str(history)
        self.engine=self.new_engine()
        done=self.engine.final(self.question(sender_type='bot',thread_id='omt_topic'),ANSWER)
        self.assertEqual(done['data']['status'],'completed')
        self.assertEqual(self.replies[0][2],'<at user_id="ou_guest1"></at> 正文\n\n以下几项已转给 '
                         '<at user_id="ou_owner"></at> 确认：\n1. 审批日期\n2. 指定人选')
        self.assertIn('已在原话题回复并提到了对方和你。',self.replies[1][2])
        exported=next(history.glob('*/*.md')).read_text()
        self.assertNotIn('<at',exported)
        self.assertEqual(exported.count('审批日期'),1)
        self.assertIn('## 回复\n\n正文\n',exported)
        self.assertIn('已私信',exported)

    def test_bot_text_cut_preserves_tail_and_frozen_replay_after_restart(self):
        r=self.question(sender_type='bot')
        with patch.object(self.engine,'reply',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.engine.final(r,'😀'*5000+ANSWER)
        frozen=(self.store.root/'inbound'/r['id']/'final.txt').read_bytes()
        self.assertLessEqual(len(frozen),16384)
        self.options.update(group_mention_back=False,owner_escalation=False)
        done=self.new_engine().advance(self.store.get(r['id']))
        self.assertTrue(done['data']['final_truncated'])
        self.assertEqual(self.replies[0][2].encode(),frozen)
        self.assertEqual(frozen.count(b'<at '),2)
        self.assertIn('内容较长，已截断',frozen.decode())
        self.assertTrue(frozen.decode().endswith('2. 指定人选'))
        self.assertEqual(len(self.replies),2)

    def test_bot_text_no_forward_when_capped(self):
        self.options['owner_escalation_max_per_hour']=0
        self.engine=self.new_engine()
        self.engine.final(self.question(sender_type='bot'),ANSWER)
        self.assertEqual(len(self.replies),1)
        self.assertEqual(self.replies[0][2],'<at user_id="ou_guest1"></at> 正文\n\n以下几项需要负责人确认：\n1. 审批日期\n2. 指定人选')

    def test_alternating_bots_stop_before_any_reaction_notice_or_mention(self):
        self.options.update(bot_max_consecutive=3,bot_max_per_window=10)
        self.engine=self.new_engine()
        reactions=[]
        self.engine.reactor=lambda *a: reactions.append(a) or {'status':'completed'}
        for i in range(5):
            bot=('ou_first','ou_second')[i%2]
            r=self.question(i,sender_id=bot,sender_type='bot')
            if i<3:
                r=self.engine.acknowledge(r)
                self.engine.final(r,'答复')
                self.assertEqual(self.replies[-1][2],'<at user_id="'+bot+'"></at> 答复')
            else:
                self.assertEqual(r['data']['reason'],'bot_rate_limited')
                self.assertNotIn('bot_reply',r['data'])
                self.assertEqual(self.engine.advance(r),r)
        self.engine.advance(self.question(5,sender_type='bot',message_type='file'))
        self.assertEqual(len(reactions),3)
        self.assertEqual(len(self.replies),3)

    def test_bot_topic_text_verified_with_shared_message_journal(self):
        import os
        from test_reply_messages import FakeReplyHTTP
        from work_assistant.config import load
        source=mid(0)
        transport=FakeReplyHTTP(self.store,source)
        transport.relation.update(thread_id='omt_topic')
        transport.sources[source].update(thread_id='omt_topic')
        transport.message_changes.update(body=dict(content=dumps(dict(text='@_user_1 答复'))),
                                         mentions=[dict(key='@_user_1',id_type='open_id',id='ou_guest1')])
        settings=load(self.root/'blank.json')['publisher']
        def send(store,cfg,*a,**kwargs):
            return messages.send(store,settings,*a,transport=transport,**kwargs)
        self.engine.sender=self.engine._send
        r=self.question(sender_type='app',thread_id='omt_topic')
        with patch.dict(os.environ,dict(FEISHU_APP_ID='cli_fixture',FEISHU_APP_SECRET='fixture-only')), \
                patch.object(inbound,'send_message',send):
            done=self.engine.final(r,'答复')
        receipt=done['data']['final_receipt']
        self.assertEqual(receipt['verification_status'],'verified')
        self.assertEqual(receipt['observed_placement'],'thread')
        self.assertEqual(len(transport.posts()),1)
        self.assertIs(transport.posts()[0][2]['reply_in_thread'],True)
