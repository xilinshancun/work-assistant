"""Offline inbound fixtures. No live CLI, provider, sandbox or Feishu calls."""
import base64
import itertools
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, Mock

import test_inbound as base
from work_assistant import inbound, inbound_guest as guest, inbound_images as images, messages, project_reader
from work_assistant.config import load
from work_assistant.inbound_paseo import Paseo
from work_assistant.lark_cli import LarkCLI
from work_assistant.message_cards import card_projection
from work_assistant.process import ProcessResult
from work_assistant.util import digest, dumps


GROUP = dict(chat_type='group', mentions=[dict(id='ou_bot', key='@_user_1', name='助理')])
PNG = b'\x89PNG\r\n\x1a\nfixture'


class ImageClient:
    def __init__(self, body):
        self.body = body
        self.gets = 0
        self.keys = []

    def request(self, method, path):
        assert method == 'GET'
        self.gets += 1
        return {'items': [dict(message_id=path.split('/')[-1], chat_id='oc_fixture', body=dict(content=dumps(self.body)))]}

    def download_image(self, message, key, path):
        self.keys.append(key)
        if len(self.keys) == 1:
            raise OSError()
        path.write_bytes({'bad': b'html', 'large': PNG * 4}.get(key, PNG))


class InboundExtended(unittest.TestCase):
    setUpBase = base.InboundTests.setUp
    new_engine = base.InboundTests.new_engine
    accept = base.InboundTests.accept

    def setUp(self):
        self.setUpBase()
        self.root = self.root.resolve()
        # Guest processes are mocked. Keep these fixtures usable on Linux.
        if not guest.SANDBOX_EXEC.is_file():
            sandbox = patch.object(guest, 'SANDBOX_EXEC', self.root / 'sandbox-exec')
            sandbox.start().touch()
            self.addCleanup(sandbox.stop)
        self.cfg = self.root / 'cfg'
        self.cfg.mkdir()
        (self.cfg / 'settings.json').write_text(dumps({'env': {'PROXY': 'fixture', 'BAD': 5,
                                        'NODE_EXTRA_CA_CERTS': str(self.root / 'test.crt')}}))
        self.options = self.conf['inbound']
        self.options.update(guest_enabled=True, guest_read_root=str(self.root / 'project'),
                            guest_claude_argv=[str(self.root / '.local/bin/fixture')],
                            guest_claude_config_dir=str(self.cfg), guest_model='fixture',
                            group_ack_policy='card', group_routing='direct', group_final_delivery='patch')
        self.engine = self.new_engine()

    def test_policy_matrix(self):
        senders = [('owner', 'ou_owner', 'user'), ('guest_user', 'ou_other', 'user'),
                   ('guest_bot', 'ou_other', 'bot'), ('guest_bot', 'ou_other', 'app'),
                   ('guest_bot', 'ou_owner', 'bot'), (None, 'ou_bot', 'bot'), (None, 'ou_other', 'unknown')]
        for (role, sender, kind), group, mention, typ in itertools.product(
                senders, (True, False), (True, False), ('text', 'image', 'post', 'file')):
            raw = base.event(chat_type='group' if group else 'p2p', sender_id=sender, sender_type=kind,
                             mentions=GROUP['mentions'] if mention else [], message_type=typ, sender_class='owner')
            e, _, reason = inbound.parse_event(raw, self.engine.settings, 'ou_bot')
            allowed = role is not None and typ != 'file' and (mention if group else role == 'owner')
            self.assertEqual(reason is None, allowed, (role, group, mention, typ, reason))
            if allowed:
                self.assertEqual(e['sender_class'], role)
            if kind == 'unknown':
                self.assertEqual(reason, 'unsupported_sender')

    def test_flattened_markers_names_and_context(self):
        r = self.accept(**GROUP, message_type='post', reply_to='om_p', root_id='om_r', thread_id='omt_t',
                        content='@助理 @_user_1 <at user_id="ou_bot">助理</at> @其他 ![Image](x)[Image: y][Image]')
        self.assertEqual(self.engine._text(r), '@其他 [图片1][图片2][图片3]')
        self.assertEqual(r['data']['event']['thread_id'], 'omt_t')
        self.assertFalse(r['data']['has_images'])
        self.assertTrue(r['data']['event']['image_hint'])
        self.assertIsNone(self.accept(message_id='om_bad', reply_to='../../a'))
        self.assertEqual(self.accept(message_id='om_i', content='', message_type='image')['data']['status'], 'received')
        self.assertEqual(self.accept(content='', message_id=json.loads(base.event())['message_id']+'empty',
                                     create_time=str(int(time.time()*1000)-1000))['data']['status'], 'notice_pending')

    def test_journal_limits_and_human_reset(self):
        self.options.update(bot_max_per_window=1, bot_max_consecutive=2, bot_idle_reset_s=1200, guest_max_per_hour=1, group_scope='all')
        def add(n, sender='ou_a', typ='bot', chat='oc_fixture'):
            return self.new_engine().ingest(base.event(**GROUP, message_id='om_' + str(n), sender_id=sender,
                                                        sender_type=typ, chat_id=chat))
        a = add(1)
        self.assertEqual(add(2)['data']['reason'], 'bot_rate_limited')
        self.engine.save(a, accepted_at=time.time() - 601)
        self.assertIsNone(add(3)['data']['reason'])
        self.assertEqual(add(4, 'ou_b')['data']['reason'], 'bot_rate_limited')
        self.assertIsNone(add(5, 'ou_h', 'user')['data']['reason'])
        self.assertEqual(add(6, 'ou_h', 'user', 'oc_other')['data']['reason'], 'guest_rate_limited')
        self.assertIsNone(add(7, 'ou_b')['data']['reason'])
        self.assertEqual(self.replies, [])

    def test_config_validation_and_hash(self):
        old = self.engine.settings
        presentation = dict(old, group_ack_policy='none', group_final_delivery='new_message', thinking_tick_s=40, thinking_max_ticks=1)
        self.assertEqual(inbound.settings_hash(old), inbound.settings_hash(presentation))
        for field in ('guest_enabled', 'guest_model', 'guest_timeout_s', 'guest_deny_paths', 'max_images',
                      'guest_read_root', 'bot_window_s', 'guest_max_per_hour', 'max_inflight_guest'):
            self.assertNotEqual(inbound.settings_hash(old), inbound.settings_hash(dict(old, **{field: 7})))
        for key, bad in [('guest_read_root', '/missing-fixture'), ('guest_read_root', 'relative'),
                         ('guest_claude_config_dir', 'cfg'), ('guest_claude_argv', ['relative']),
                         ('guest_deny_paths', ['/bad"quote']), ('guest_read_root', '/bad\\slash'),
                         ('guest_enabled', 1), ('group_final_delivery', 'recall'), ('max_images', 0), ('thinking_tick_s', 9),
                         ('bot_window_s', False), ('guest_model', '--extra')]:
            with self.subTest(key=key), patch.dict(self.options, {key: bad}), self.assertRaises(ValueError):
                self.new_engine()
        del self.options['guest_model']
        with self.assertRaises(ValueError):
            self.new_engine()

    def test_p2p_guest_policy(self):
        # Private chats from non-owners are accepted as guests only when both guest switches are on.
        p2p = lambda sender, kind: base.event(chat_type='p2p', sender_id=sender, sender_type=kind)
        for guest_enabled, p2p_enabled, expected in [(True, True, None), (True, False, 'unauthorized_sender'),
                                                      (False, True, 'unauthorized_sender'), (False, False, 'unauthorized_sender')]:
            with self.subTest(guest_enabled=guest_enabled, p2p_enabled=p2p_enabled), \
                    patch.dict(self.options, dict(guest_enabled=guest_enabled, guest_p2p_enabled=p2p_enabled)):
                settings = self.new_engine().settings
                self.assertEqual(settings['guest_p2p_enabled'], p2p_enabled)
                for sender, kind, role in [('ou_other', 'user', 'guest_user'), ('ou_other', 'bot', 'guest_bot')]:
                    e, _, reason = inbound.parse_event(p2p(sender, kind), settings, 'ou_bot')
                    self.assertEqual(reason, expected, (sender, kind))
                    if expected is None:
                        self.assertEqual(e['sender_class'], role)
                e, _, reason = inbound.parse_event(p2p('ou_owner', 'user'), settings, 'ou_bot')
                self.assertIsNone(reason)
                self.assertEqual(e['sender_class'], 'owner')
        self.assertFalse(self.engine.settings['guest_p2p_enabled'])
        self.assertNotEqual(inbound.settings_hash(self.engine.settings),
                            inbound.settings_hash(dict(self.engine.settings, guest_p2p_enabled=True)))
        for bad in (1, 'true', None):
            with self.subTest(bad=bad), patch.dict(self.options, {'guest_p2p_enabled': bad}), self.assertRaises(ValueError):
                self.new_engine()

    def test_guest_role_label_overrides_role_sentence(self):
        cases = [
            (dict(guest_role_label=' 示例平台负责人（示例机器人） ', guest_owner_label='示例甲'),
             '你是示例平台负责人（示例机器人），正在飞书里回复群成员或私聊的同事。用 project 工具查阅资料后作答。'),
            (dict(guest_role_label='Bot', guest_project_label='Atlas'),
             '你是 Bot，正在飞书里回复群成员或私聊的同事。用 project 工具查阅 Atlas 的资料后作答。'),
            (dict(guest_role_label='', guest_owner_label='Alex'), '你是 Alex 的工作助理，正在飞书群里回复非本人的群成员。'),
        ]
        for settings, start in cases:
            with self.subTest(settings=settings):
                guest.validate(settings)
                prompt = guest.system_prompt(settings)
                self.assertTrue(prompt.startswith(start), prompt[:120])
                self.assertIn('不要署名或落款', prompt)
        for bad in (None, 1, 'x' * 49, 'a\nb', '<r', 'r>'):
            with self.subTest(bad=bad), patch.dict(self.options, {'guest_role_label': bad}), self.assertRaises(ValueError):
                self.new_engine()
        with patch.dict(self.options, {'guest_role_label': 'x' * 48}):
            self.assertEqual(self.new_engine().settings['guest_role_label'], 'x' * 48)

    def test_guest_requires_sandbox_exec_only_when_enabled(self):
        with patch.object(guest, 'SANDBOX_EXEC', self.root / 'missing-sandbox-exec'):
            with self.assertRaisesRegex(ValueError, 'macOS.*sandbox-exec'):
                self.new_engine()
            guest.validate(dict(self.options, guest_enabled=False))

    def test_guest_settings_file_optional_but_malformed_fails(self):
        settings = self.cfg / 'settings.json'
        settings.unlink()
        run = self.root / 'no-settings'
        run.mkdir()
        _, env = guest.prepare(self.engine.settings, run, 'question', [])
        self.assertEqual(env['CLAUDE_CONFIG_DIR'], str(self.cfg))
        self.assertNotIn('PROXY', env)
        settings.write_text('{')
        invalid_run = self.root / 'invalid-settings'
        invalid_run.mkdir()
        with self.assertRaises(json.JSONDecodeError):
            guest.prepare(self.engine.settings, invalid_run, 'question', [])

    def test_guest_read_root_must_be_disjoint_from_runs(self):
        with patch.object(Path, 'home', return_value=self.root):
            runs = guest.run_path('inbound_' + 'a' * 32).parent
            runs.parent.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, 'guest_read_root.*guest-runs'):
                guest.validate(dict(self.options, guest_read_root=str(runs.parent)))
            child = runs / 'nested'
            child.mkdir(parents=True)
            alias = self.root / 'alias'
            alias.symlink_to(child)
            roots = [runs, child, alias]
            # On a case-insensitive filesystem resolve() can preserve a different spelling.
            alternate = runs.with_name('GUEST-RUNS')
            if alternate.is_dir():
                roots.extend([alternate, alternate / 'nested'])
            for root in roots:
                with self.subTest(root=root), self.assertRaisesRegex(ValueError, 'guest_read_root.*guest-runs'):
                    guest.validate(dict(self.options, guest_read_root=str(root)))
            sibling = runs.with_name('guest-runs-archive')
            sibling.mkdir()
            guest.validate(dict(self.options, guest_read_root=str(sibling)))

    def test_images_count_retries_private_files_paseo_and_restart(self):
        tags = [dict(tag='img', image_key=k) for k in ('one', 'bad', 'large', 'two', 'skip')]
        client = ImageClient(dict(content=[[dict(tag='media'), *tags]]))
        self.options.update(max_image_bytes=20)
        engine = self.new_engine()
        engine.image_client = client
        r = engine.ingest(base.event(message_type='post', content='[Image: fake]'))
        with patch.object(engine, 'classify', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.advance(r)
        engine = self.new_engine()
        engine.image_client = client
        running = engine.advance(self.store.get(r['id']))
        data = running['data']
        self.assertEqual(data['status'], 'gpt_running')
        self.assertTrue(data['images_done'])
        self.assertEqual((client.gets, client.keys), (1, ['one'] * 2 + ['bad'] + ['large'] + ['two']))
        self.assertEqual(len(data['images']), 2)
        self.assertEqual(len(data['image_errors']), 3)
        self.assertEqual(self.ds.calls, [])
        self.assertIn('untrusted', self.paseo.request['instructions'])
        for image, attachment, path in zip(data['images'], self.paseo.request['attachments'], self.paseo.images):
            self.assertEqual(attachment, dict(path=path, mime='image/png', sha256=digest(PNG)))
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(path).parent.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(Path(data['cwd']), Path(path).parents)
        fake = Mock(return_value=ProcessResult(dumps(dict(status='created', cwd=data['cwd'], agentId='agent_test'))))
        Paseo(engine.settings, fake).launch('key', data['cwd'], 'request', 'result', images=self.paseo.images)
        argv = fake.call_args.args[0]
        self.assertEqual([argv[i+1] for i, arg in enumerate(argv) if arg == '--image'], self.paseo.images)
        engine.advance(running)
        self.assertIn('部分图片未能读取', self.replies[-1][2])

    def test_post_keys_empty_single_malformed_and_magic(self):
        for rows, expected in [([], []), ([[dict(tag='img', image_key='one')]], ['one'])]:
            self.assertEqual(images.image_keys(dict(body=dict(content=dumps(dict(content=rows)))), 'post'), expected)
        self.assertEqual(images.image_keys(dict(body=dict(content='{"image_key":"real"}')), 'image'), ['real'])
        for raw, ext in [(PNG, 'png'), (b'\xff\xd8\xff', 'jpg'), (b'GIF89a', 'gif'), (b'RIFFxxxxWEBP', 'webp')]:
            self.assertEqual(images.image_type(raw)[0], ext)
        self.engine.image_client = ImageClient({})
        r = self.engine.advance(self.accept(message_type='image', content=''))
        self.assertEqual(self.engine.image_client.gets, 1)
        self.assertTrue(r['data']['image_errors'])
        self.assertFalse(self.ds.calls)

    def test_raw_download_relative_file_absolute_profile(self):
        def fake(argv, prompt, **kwargs):
            self.assertEqual(kwargs['cwd'], str(self.root))
            self.assertEqual(argv[-2:], ['-o', 'test.part'])
            self.assertEqual(kwargs['env']['LARKSUITE_CLI_CONFIG_DIR'], str(self.root / 'private'))
            self.assertIn('/open-apis/im/v1/messages/om_a/resources/img_a', argv)
            output.write_bytes(PNG)
            return ProcessResult(dumps(dict(saved_path=output.name, size_bytes=len(PNG), content_type='image/png')))
        output = self.root / 'test.part'
        cli = LarkCLI(self.conf['publisher'], fake)
        cli.authenticate = Mock()
        cli.download_image('om_a', 'img_a', output)

    def due(self, r):
        return self.engine.save(r, progress_at='2000-01-01T00:00:00+00:00')

    def test_thinking_tick_cap_restart_and_frozen_patch_unknown(self):
        self.options.update(thinking_max_ticks=1)
        engine = self.new_engine()
        self.paseo.state = 'running'
        r = engine.advance(self.accept(**GROUP))
        self.assertEqual(len(self.replies), 1)
        self.assertFalse(r['data']['thinking_intent']['delivery']['reply_in_thread'])
        self.assertIn('处理中', self.replies[0][2])
        r = self.new_engine().advance(self.due(r))
        self.assertEqual(r['data']['progress_seq'], 1)
        self.assertNotEqual(self.replies[0][2], self.replies[1][2])
        r = self.new_engine().advance(r)  # Slow tick is not due yet.
        self.assertEqual(len(self.replies), 2)
        with patch.object(engine, 'reply', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.final(r, 'https://example.invalid/abc')
        plan = self.store.get(r['id'])
        self.assertEqual(plan['data']['final_delivery']['update_parent'], 'synthetic')
        self.reply_status = 'outcome_unknown'
        # Model an actual PATCH that may already have taken effect.
        request = 'inbound:'+plan['id']+':final'
        self.store.record(messages.KIND, dict(status='sending', request_id=request, operation='update_card'),
                          ident=messages._action_id(request))
        done = self.new_engine().advance(plan)
        self.assertEqual(done['data']['status'], 'final_unknown')
        self.assertIn('example.invalid/abc', self.replies[-1][2])
        self.assertNotIn('https://', self.replies[-1][2])
        self.new_engine().advance(done)
        self.assertEqual(len(self.replies), 3)

    def test_progress_interrupted_never_repeated(self):
        self.paseo.state = 'running'
        running = self.engine.advance(self.accept(**GROUP))
        with patch.object(self.engine, 'sender', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.advance(self.due(running))
        r = self.new_engine().advance(self.store.get(running['id']))
        self.assertTrue(r['data']['progress_blocked'])
        self.paseo.state = 'terminal'
        done = self.new_engine().advance(self.due(r))
        self.assertNotIn('update_parent', done['data']['final_delivery'])
        self.assertEqual(len(self.replies), 2)

    def test_thinking_preflight_failure_reacts_once(self):
        self.engine.reactor = Mock(return_value={'status': 'completed'})
        self.engine.sender = Mock(return_value={'status': 'failed', 'verification_status': 'not_sent'})
        r = self.engine.advance(self.accept(**GROUP))
        self.engine.reactor.assert_called_once()
        self.assertEqual(r['data']['ack_mode'], 'reaction')
        done = self.new_engine().advance(r)
        self.assertNotIn('update_parent', done['data']['final_delivery'])
        self.assertEqual(len(self.replies), 1)

    def test_thinking_interrupted_falls_back_without_reaction(self):
        r = self.accept(**GROUP)
        with patch.object(self.engine, 'sender', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.advance(r)
        running = self.new_engine().advance(self.store.get(r['id']))
        self.assertTrue(running['data']['progress_blocked'])
        self.assertNotIn('ack_reaction_intent', running['data'])
        done = self.new_engine().advance(running)
        self.assertNotIn('update_parent', done['data']['final_delivery'])
        self.assertEqual(len(self.replies), 1)

    def test_real_message_journal_one_quote_two_patches(self):
        class Transport(base.FakeReplyHTTP):
            def __call__(self, method, url, body=None, headers=None):
                if method == 'PATCH':
                    self.calls.append((method, url, body))
                    msg = self.reply_messages[url.split('/')[-1]]
                    msg['body']['content'] = dumps(card_projection(json.loads(body['content'])))
                    return {'code': 0, 'data': {}}
                return super().__call__(method, url, body, headers)
        transport = Transport(self.store, 'om_synthetic')
        transport.message_changes['create_time'] = str(int(time.time() * 1000) - 1000)
        settings = load(self.root / 'blank.json')['publisher']
        real_update = messages.update_card
        def adapter(fn):
            return lambda store, cfg, *a, **kw: fn(store, settings, *a, transport=transport, **kw)
        self.engine.sender = self.engine._send
        with patch.dict(os.environ, dict(FEISHU_APP_ID='cli_fixture', FEISHU_APP_SECRET='fixture-only')), \
             patch.object(inbound, 'send_message', adapter(messages.send)), \
             patch.object(messages, 'update_card', adapter(real_update)):
            r = self.engine.advance(self.accept(**GROUP))
            done = self.engine.advance(self.due(r))
        self.assertEqual(done['data']['status'], 'completed')
        self.assertEqual(len(transport.posts()), 1)
        self.assertEqual(sum(m == 'PATCH' for m, _, _ in transport.calls), 2)
        self.assertEqual(done['data']['final_receipt']['update_parent'], done['data']['progress_head'])

    def test_default_patch_frozen_across_restart(self):
        del self.options['group_final_delivery']
        self.engine = self.new_engine()
        record = self.accept(**GROUP)
        self.assertEqual(record['data']['group_final_delivery'], 'patch')
        running = self.engine.advance(record)
        self.options['group_final_delivery'] = 'new_message'
        done = self.new_engine().advance(running)
        self.assertEqual(done['data']['status'], 'completed')
        self.assertEqual(done['data']['final_delivery']['update_parent'], running['data']['progress_head'])
        self.assertNotIn('done_intent', done['data'])

    def test_new_message_frozen_restart_done_unknown(self):
        self.options['group_final_delivery'] = 'new_message'
        self.engine = self.new_engine()
        r = self.engine.advance(self.accept(**GROUP))
        self.options['group_final_delivery'] = 'patch'
        engine = self.new_engine()
        with patch.object(engine, 'mark_replied', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.advance(r)
        plan = self.store.get(r['id'])
        self.assertEqual(plan['data']['status'], 'finalizing')
        self.assertNotIn('update_parent', plan['data']['final_delivery'])
        self.assertEqual(plan['data']['final_delivery']['reply_to_message_id'], 'om_synthetic')
        self.assertFalse(plan['data']['final_delivery']['reply_in_thread'])
        with patch.object(engine, 'sender', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.advance(plan)
        done = self.new_engine().advance(self.store.get(r['id']))
        self.assertEqual(done['data']['status'], 'completed')
        self.assertEqual(done['data']['done_receipt']['status'], 'outcome_unknown')
        self.assertEqual(done['data']['done_intent']['delivery']['update_parent'], 'synthetic')
        self.assertEqual(len(self.replies), 2)

    def test_new_message_done_card_success(self):
        self.options['group_final_delivery'] = 'new_message'
        self.engine = self.new_engine()
        r = self.engine.advance(self.accept(**GROUP))
        done = self.engine.advance(self.due(r))
        kinds = [request.split(':')[-1] for request, _, _ in self.replies]
        self.assertEqual(kinds, ['thinking', 'progress-1', 'final', 'done'])
        self.assertEqual(done['data']['done_intent']['delivery']['update_parent'], done['data']['progress_head'])
        for value in ('已回复', '用时 ', '答案见下方回复。'):
            self.assertIn(value, self.replies[-1][2])
        self.assertEqual(done['data']['status'], 'completed')

    def test_new_message_no_done_for_unverified_answer_or_blocked_chain(self):
        self.options['group_final_delivery'] = 'new_message'
        self.engine = self.new_engine()
        r = self.engine.advance(self.accept(**GROUP))
        self.reply_status = 'outcome_unknown'
        done = self.engine.advance(r)
        self.assertEqual(done['data']['status'], 'final_unknown')
        self.assertNotIn('done_intent', done['data'])
        self.paseo.matches = []
        blocked = self.engine.advance(self.accept(**GROUP, message_id='om_second'))
        self.reply_status = 'completed'
        final = self.engine.advance(blocked)
        self.assertEqual(final['data']['status'], 'completed')
        self.assertNotIn('done_intent', final['data'])

    def fake_runner(self):
        home = patch.object(Path, 'home', return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.proc = Mock(pid=123456, returncode=None)
        self.proc.poll.side_effect = lambda: self.proc.returncode
        popen = patch.object(subprocess, 'Popen', return_value=self.proc)
        lookup = patch.object(guest, 'ps', return_value=[])
        self.ps = lookup.start()
        self.addCleanup(lookup.stop)
        self.popen = popen.start()
        self.addCleanup(popen.stop)

    def test_strip_signature(self):
        core = '来自示例用户的 AI 助理'
        signature = '  —— ' + core + '  '
        for prefix in ('—— ', '-- ', '–', '― ', '', '  — - '):
            with self.subTest(prefix=prefix):
                line = prefix + core + '  '
                self.assertEqual(inbound.strip_signature('回答。\n\n' + line + '\n', signature), '回答。')
                self.assertEqual(inbound.strip_signature('首行\r\n' + line + '\r\n尾行', signature), '首行\r\n尾行')
        for dashes in ('——', '-', '–––', '――――'):
            self.assertEqual(inbound.strip_signature('首行\n回答。 ' + dashes + ' ' + core + '\n\n', signature),
                             '首行\n回答。')
        self.assertEqual(inbound.strip_signature(signature + '\n答复\n' + core + '\n-- ' + core, signature), '答复')
        self.assertEqual(inbound.strip_signature('答复—— A.[B]+', 'A.[B]+'), '答复')
        for text in ('他说回复要写"' + core + '"', '答复 ' + core, '原样\n\n'):
            self.assertEqual(inbound.strip_signature(text, signature), text)
        for missing in (None, False, 12, [], '', '  ', '—— –-'):
            self.assertEqual(inbound.strip_signature(signature, missing), signature)

    def test_strip_signature_variants_and_idempotence(self):
        core = '来自示例用户的 AI 助理'
        sig = '—— ' + core
        mention = '他说要写"' + core + '"'
        cases = [
            (sig + ' ' + sig, ''), (sig + sig, ''), ('答复' + sig + '。', '答复'),
            ('答复' + sig + '\n尾行', '答复\n尾行'),
            ('首行\r\n答复' + sig.replace(' ', '') + '！\r\n尾行', '首行\r\n答复\r\n尾行'),
            ('答复' + sig + '。下一句' + sig + '.', '答复下一句'),
            ('答复—— 来自' + sig + '示例用户的 AI 助理', '答复'),
            ('前文\n> ' + sig + ' ' + sig + '\n后文', '前文\n后文'),
            ('>\r\n' + mention + '\n\n', '>\r\n' + mention + '\n\n'),
            (mention, mention),
        ]
        partial = sig.replace('AI 助理', '**AI 助理**')
        for wrapped in (
                '> ' + sig, '**' + sig + '**', '（' + sig + '）', '－－ ' + core, '⸺ ' + core,
                '⸻ ' + core, '【' + core + '．】', '(_`' + core + '!`_)', core.replace(' ', ''),
                '—— *' + core + '*', '—— **' + core + '**', '—— _' + core + '_', '—— `' + core + '`',
                '—— （' + core + '）', '—— 【' + core + '】', '> —— *' + core + '*', '**' + sig + '**。',
                partial, '「“#' + core.replace('用户', '用－…；;~～户') + '”"\'」',
                '# ⸻ ~ ' + sig + sig + '；…'):
            cases.append(('首行\r\n' + wrapped + '\r\n尾行', '首行\r\n尾行'))
        for signoff in (partial, '—— **' + core + '**', '—— 「' + core + '」', '—— 【' + core + '】',
                        '—— “' + core + '”', '—— （' + core + '）', '—— "' + core + '"',
                        '—— `' + core + '`', '—— _' + core + '_', '—— (' + core + ')'):
            cases.append(('答复' + signoff + '；下文', '答复下文'))
        for unchanged in ('他说要写 **' + core + '**', '答复\r\n# —— **其他**。\r\n…\n\n', '—— #；~'):
            cases.append((unchanged, unchanged))
        for text, expected in cases:
            with self.subTest(text=text):
                result = inbound.strip_signature(text, sig)
                self.assertEqual(result, expected)
                self.assertEqual(inbound.strip_signature(result, sig), result)

    def test_signature_normalizes_config_for_whole_lines_only(self):
        self.assertEqual(inbound.strip_signature('开头\n示例用户\n结尾', '—— 示*例；用-户'), '开头\n结尾')
        self.assertEqual(inbound.strip_signature('开头\n——\n结尾', '—— **'), '开头\n——\n结尾')

    def test_guest_card_note_rejects_urls(self):
        for note in ('说明见 https://x.example', 'HTTP://x'):
            with self.subTest(note=note), patch.dict(self.options, guest_card_note=note):
                with self.assertRaisesRegex(ValueError, 'guest_card_note.*URL'):
                    self.new_engine()

    def test_processing_error_by_sender(self):
        owner = self.accept()
        self.engine.processing_error(owner, RuntimeError('fixture'))
        self.assertEqual(self.replies[-1][2], '处理遇到问题，请检查本地记录 ' + owner['id'] + '；未重新派发或重发操作。')
        for kind in ('user', 'bot'):
            with self.subTest(kind=kind):
                r = self.accept(**GROUP, sender_id='ou_other', sender_type=kind, message_id='om_error_' + kind)
                done = self.engine.processing_error(r, RuntimeError('fixture'))
                self.assertEqual(done['data']['status'], 'needs_user')
                reply = self.replies[-1][2]
                self.assertNotIn(r['id'], reply)
                if kind == 'bot':
                    self.assertEqual(reply, '<at user_id="ou_other"></at> ' + guest.FAILURES['generic'][1])
                else:
                    self.assertEqual(json.loads(reply)['elements'][-1]['text']['content'], guest.FAILURES['generic'][1])

    def test_owner_final_strips_signature_before_freeze(self):
        signature = '—— 来自示例用户的 AI 助理'
        self.conf['publisher']['card_signature'] = signature
        for i, (text, expected) in enumerate([('回答。\n\n' + signature, '回答。'), (signature, '未取得可显示的回答。')]):
            r = self.accept(message_id='om_text' + str(i))
            done = self.engine.final(r, text)
            raw = (self.store.root / 'inbound' / r['id'] / 'final.txt').read_bytes()
            self.assertEqual(raw, expected.encode())
            self.assertEqual(done['data']['final_text_hash'], digest(raw))
            self.assertEqual(self.replies[-1][2], expected)
        self.ds.value = base.decision(answer='快速答复。' + signature)
        self.engine.advance(self.accept(message_id='om_quick'))
        elements = json.loads(self.replies[-1][2])['elements']
        self.assertEqual(elements[0]['elements'][0]['content'], '未查询项目状态 · 未执行操作')
        self.assertEqual(elements[-1]['text']['content'], '快速答复。')

    def test_owner_text_fallback_without_note(self):
        body = 'https://example.invalid/guide'
        for i, note in enumerate((None, '', '   ')):
            r = self.accept(message_id='om_url' + str(i))
            self.engine.final(r, body, title='示例', note=note)
            self.assertEqual(self.replies[-1][2], '【示例】\n\n' + body)
            elements = json.loads(self.engine.card('示例', note, '回答'))['elements']
            self.assertEqual([e['tag'] for e in elements], ['div'])

    def test_guest_final_note_and_signature(self):
        signature = '—— 来自示例用户的 AI 助理'
        self.conf['publisher']['card_signature'] = signature
        self.options['guest_project_label'] = '示例项目'
        cases = [(None, False, ''), (' 示例说明 ', False, '示例说明'),
                 ('', True, '部分图片未能读取'), ('示例说明', True, '示例说明 · 部分图片未能读取')]
        for i, (note, missing, expected) in enumerate(cases):
            with self.subTest(note=note, missing=missing):
                if note is not None:
                    self.options['guest_card_note'] = note
                self.engine = self.new_engine()
                r = self.accept(**GROUP, sender_id='ou_other', message_id='om_guest' + str(i))
                if missing:
                    r = self.engine.save(r, image_errors=['missing'])
                done = self.engine.final(r, '回答。\n\n' + signature)
                raw = (self.store.root / 'inbound' / r['id'] / 'final.json').read_bytes()
                self.assertEqual(done['data']['final_text_hash'], digest(raw))
                self.assertEqual(self.replies[-1][2], raw.decode())
                elements = json.loads(raw)['elements']
                self.assertEqual(elements[0]['text']['content'], '<at id=ou_other></at>')
                self.assertEqual([e['tag'] for e in elements[1:]], ['note', 'hr', 'div'] if expected else ['div'])
                if expected:
                    self.assertEqual(elements[1]['elements'][0]['content'], expected)
                self.assertEqual(elements[-1]['text']['content'], '回答。')
                self.assertNotIn('示例项目', raw.decode())

    def test_context_signature_after_raw_digest(self):
        signature = '—— 示例 @name <at>'
        self.conf['publisher']['card_signature'] = signature
        r = self.accept(**GROUP, sender_id='ou_other', thread_id='omt_topic',
                        reply_to='om_parent', root_id='om_root')
        folder = self.store.root / 'inbound' / r['id']
        raw = ('原文 @name\n' + signature).encode()
        for field in ('reply_to', 'root_id'):
            (folder / (field + '.txt')).write_bytes(raw)
        r = self.engine.save(r, context_sources=dict(reply_to=digest(raw), root_id=digest(raw)))
        self.assertEqual(self.engine.context_block(r), '<context>\nreply_to 原文 ＠name\nroot_id 原文 ＠name\n</context>')
        self.assertEqual((folder / 'reply_to.txt').read_bytes(), raw)
        (folder / 'root_id.txt').write_bytes('原文 @name'.encode())
        with self.assertRaisesRegex(inbound.ProtocolError, 'changed context artifact'):
            self.engine.context_block(r)

    def test_frozen_reply_replays_without_stripping(self):
        r = self.accept()
        signature = '—— 来自示例用户的 AI 助理'
        text = '旧答复\n' + signature
        with patch.object(self.engine, 'reply', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.final(r, text)
        self.conf['publisher']['card_signature'] = signature
        done = self.new_engine().advance(self.store.get(r['id']))
        self.assertEqual(self.replies[-1][2], text)
        self.assertEqual(done['data']['final_text_hash'], digest(text.encode()))

    def test_guest_label_defaults_and_spacing(self):
        cases = [
            ({}, '你是工作助理', '查阅资料后作答。'),
            (dict(guest_owner_label='  ', guest_project_label=''), '你是工作助理', '查阅资料后作答。'),
            (dict(guest_owner_label=' Alex '), '你是 Alex 的工作助理', '查阅资料后作答。'),
            (dict(guest_owner_label='小明', guest_project_label=' Atlas 项目 '), '你是小明的工作助理', '查阅 Atlas 项目的资料后作答。'),
            (dict(guest_owner_label='7', guest_project_label='示例项目'), '你是 7 的工作助理', '查阅示例项目的资料后作答。'),
            (dict(guest_project_label='Atlas'), '你是工作助理', '查阅 Atlas 的资料后作答。'),
        ]
        for settings, role, access in cases:
            with self.subTest(settings=settings):
                guest.validate(settings)
                prompt = guest.system_prompt(settings)
                self.assertTrue(prompt.startswith(role + '，正在飞书群里回复非本人的群成员。用 project 工具' + access))
                self.assertIn('不要提到资料来源', prompt)
                self.assertIn('不要署名或落款', prompt)
                self.assertNotIn('引用相对文件路径', prompt)
                self.assertEqual(guest.card_note(settings), '')

    def test_guest_label_validation_and_authority(self):
        for key in ('guest_owner_label', 'guest_project_label', 'guest_card_note'):
            for bad in (None, False, 1, [], 'x'*33, 'a\nb', 'a\n', '\rb', '\x00', '\u2028', '<name', 'name>'):
                with self.subTest(key=key, bad=bad), patch.dict(self.options, {key: bad}), self.assertRaises(ValueError):
                    self.new_engine()
            with patch.dict(self.options, {key: ' ' + 'x'*32 + ' '}):
                settings = self.new_engine().settings
                self.assertEqual(settings[key], 'x'*32)
                if key != 'guest_card_note':
                    self.assertNotEqual(inbound.settings_hash(settings), inbound.settings_hash(self.engine.settings))

    def test_guest_note_hash_compatibility(self):
        settings = dict(guest_enabled=True, guest_project_label='示例项目', group_final_delivery='patch')
        # Round 10 hashed these two authority fields and omitted the delivery choice.
        expected = digest(dict(guest_enabled=True, guest_project_label='示例项目'))
        for extra in ({}, {'guest_card_note': ''}, {'guest_card_note': 'x'}):
            self.assertEqual(inbound.settings_hash(dict(settings, **extra)), expected)

    def test_guest_launch_isolated_input_success_history_and_cleanup(self):
        self.fake_runner()
        history = self.root / 'history'
        history.mkdir(mode=0o700)
        self.options.update(group_history_dir=str(history), guest_read_exclude=['scratch'],
                            guest_owner_label='Alex', guest_project_label='示例项目')
        self.engine = self.new_engine()
        self.engine.image_client = ImageClient(dict(image_key='real'))
        with patch.dict(os.environ, {'UNRELATED': 'unused'}):
            r = self.engine.advance(self.accept(**GROUP, sender_id='ou_guest', content='/cost @/bad @"unsafe"',
                                                message_type='image'))
        d = r['data']
        self.assertEqual(d['status'], 'guest_running')
        self.assertTrue(d['guest_launch_intent'])
        run = Path(d['guest_run_dir'])
        argv = self.popen.call_args.args[0]
        kw = self.popen.call_args.kwargs
        self.assertEqual(argv[:3], [str(guest.SANDBOX_EXEC), '-f', str(run / 'profile.sb')])
        self.assertEqual(argv[4:], ['-p', '--setting-sources', '', '--tools', '', '--strict-mcp-config',
                         '--mcp-config', str(run / 'mcp.json'), '--allowedTools', guest.TOOLS, '--permission-mode',
                         'dontAsk', '--disable-slash-commands', '--no-session-persistence', '--model', 'fixture',
                         '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                         '--append-system-prompt', guest.system_prompt(self.engine.settings)])
        self.assertIn('你是 Alex 的工作助理', argv[-1])
        self.assertIn('查阅示例项目的资料后作答。', argv[-1])
        self.assertEqual(guest.TOOLS.split(','), ['mcp__project__list_files', 'mcp__project__read_file',
                                                 'mcp__project__search', 'mcp__project__recent_commits'])
        self.assertTrue(kw['start_new_session'])
        self.assertEqual(kw['cwd'], str(run / 'tmp'))
        self.assertEqual(kw['env']['CLAUDE_CODE_TMPDIR'], str(run / 'tmp'))
        self.assertEqual(kw['env']['PROXY'], 'fixture')
        self.assertEqual(kw['env']['CLAUDE_CODE_DISABLE_CLAUDE_MDS'], '1')
        self.assertNotIn('UNRELATED', kw['env'])
        self.assertNotIn('BAD', kw['env'])
        sb = (run / 'profile.sb').read_text()
        for path in [self.root, self.root / 'test.crt', self.cfg / 'projects', self.cfg / 'CLAUDE.md', run]:
            self.assertIn('"' + str(path) + '"', sb)
        rules = sb.splitlines()
        self.assertIn(f'(allow file-read* (literal "{self.root}"))', rules)
        self.assertFalse(any('allow file-read*' in line and f'(subpath "{self.root}")' in line for line in rules))
        def rule(action, kind, path):
            return next(i for i, line in enumerate(rules) if line.startswith('('+action+' ')
                        and f'({kind} "{path}")' in line)
        allow_cfg = rule('allow file-read*','subpath',self.cfg)
        for name in 'projects sessions file-history skills commands plugins shell-snapshots session-env backups todos'.split():
            self.assertGreater(rule('deny file-read*','subpath',self.cfg / name), allow_cfg)
        self.assertGreater(rule('deny file-read*','literal',self.cfg / 'CLAUDE.md'), allow_cfg)
        for path in ('/private/tmp','/Volumes'):
            self.assertGreater(rule('deny file-read*','subpath',path),
                               max(i for i, line in enumerate(rules) if line.startswith('(allow ')))
        for path in (self.cfg, run):
            allowed = rule('allow file-write*','subpath',path)
            self.assertGreater(allowed,rule('deny file-write*','subpath',self.root))
            self.assertLess(allowed,rule('deny file-write*','subpath',self.root / 'project'))
        server = json.loads((run / 'mcp.json').read_text())['mcpServers']['project']
        self.assertEqual(server['args'], ['-I', '-S', str(run / 'project_reader.py'), '--root',
                                          str(self.root / 'project'), '--exclude', 'scratch',
                                          '--cache-ttl', '120', '--search-budget', '20'])
        self.assertEqual(server['env']['HOME'], str(run / 'tmp'))
        blocks = json.loads((run / 'input.jsonl').read_text())['message']['content']
        self.assertFalse(blocks[0]['text'].startswith('/'))
        self.assertNotIn('@', blocks[0]['text'].split('<message>',1)[1])
        self.assertEqual(base64.b64decode(blocks[1]['source']['data']), PNG)
        self.assertEqual(self.engine.advance(r)['data']['status'], 'guest_running')
        (run / 'stdout').write_text('{"type":"result","subtype":"error"}\n' + dumps(
            dict(type='result', subtype='success', result='@_user <at id> @a https://example.invalid token=fixture')))
        self.proc.returncode = 0
        done = self.engine.advance(r)
        self.assertEqual(done['data']['status'], 'completed')
        self.assertFalse(run.exists())
        final = self.replies[-1][2]
        self.assertEqual([e['tag'] for e in json.loads(final)['elements']], ['div', 'div'])
        self.assertNotIn('示例项目', final)
        for part in ('＠_user', '＜at', 'example.invalid', '[REDACTED]'):
            self.assertIn(part, final)
        for part in ('@', 'https://', 'token=fixture'):
            self.assertNotIn(part, final)
        self.assertIn('群成员', next(history.glob('*/*.md')).read_text())
        self.assertFalse(self.ds.calls or self.paseo.calls)

    def test_guest_queue_creation_time_owner_slot_and_error(self):
        self.fake_runner()
        self.options['max_inflight_guest'] = 1
        self.engine = self.new_engine()
        later = self.accept(**GROUP, sender_id='ou_a', message_id='om_a')
        first = self.accept(**GROUP, sender_id='ou_b', message_id='om_b',
                            create_time=str(int(time.time() * 1000) - 2000))
        queued = self.engine.advance(later)
        self.assertEqual(queued['data']['status'], 'guest_queued')
        self.assertIn('排队中', self.replies[0][2])
        r = self.engine.advance(first)
        self.assertEqual(self.engine.advance(queued)['data']['status'], 'guest_queued')
        self.assertEqual(self.engine.advance(self.accept(**GROUP))['data']['status'], 'gpt_running')
        run = Path(r['data']['guest_run_dir'])
        (run / 'stdout').write_text('{"type":"result","subtype":"error","result":"hidden"}')
        self.proc.returncode = 0
        self.assertEqual(self.engine.advance(r)['data']['status'], 'needs_user')
        self.assertIn('这次没能给出回答，请稍后再试，或联系管理员。', self.replies[-1][2])
        self.assertNotIn('hidden', self.replies[-1][2])
        self.assertEqual(self.engine.advance(queued)['data']['status'], 'guest_running')
        self.assertEqual(self.popen.call_count, 2)

    def test_timeout_kills_process_group(self):
        self.fake_runner()
        r = self.engine.advance(self.accept(**GROUP, sender_id='ou_a'))
        def kill(pid, sig):
            if sig == signal.SIGKILL:
                self.proc.returncode = -9
        with patch.object(os, 'killpg', side_effect=kill) as killed, patch.object(time, 'monotonic', return_value=time.monotonic()+301):
            done = self.engine.advance(r)
        self.assertEqual([c.args for c in killed.call_args_list], [(123456, signal.SIGTERM), (123456, signal.SIGKILL)])
        self.assertEqual(done['data']['status'], 'needs_user')
        self.assertIn('处理超时，请缩小问题范围后再试。', self.replies[-1][2])

    def test_recovered_result_and_pid_reuse(self):
        self.fake_runner()
        running = self.engine.advance(self.accept(**GROUP, sender_id='ou_a'))
        run = Path(running['data']['guest_run_dir'])
        (run / 'stdout').write_text(dumps(dict(type='result', subtype='success', result='recovered')))
        with patch.object(os, 'kill'), patch.object(os, 'getpgid', return_value=987), patch.object(os, 'killpg') as kill:
            done = self.new_engine().advance(running)
        self.assertEqual(done['data']['status'], 'completed')
        self.assertIn('recovered', self.replies[-1][2])
        self.assertFalse(run.exists())
        self.popen.assert_called_once()
        kill.assert_not_called()

    def test_guest_launch_interruption_does_not_retry(self):
        self.fake_runner()
        self.popen.side_effect = KeyboardInterrupt
        record = self.accept(**GROUP, sender_id='ou_a')
        with self.assertRaises(KeyboardInterrupt):
            self.engine.advance(record)
        interrupted = self.store.get(record['id'])
        self.assertTrue(interrupted['data']['guest_launch_intent'])
        self.assertNotIn('guest_pid', interrupted['data'])
        self.assertEqual(self.new_engine().advance(interrupted)['data']['status'], 'needs_user')
        self.popen.assert_called_once()

    def test_restart_live_then_gone_no_relaunch(self):
        self.fake_runner()
        r = self.engine.advance(self.accept(**GROUP, sender_id='ou_a'))
        self.ps.return_value = ['123456 cli --mcp-config ' + r['data']['guest_run_dir'] + '/mcp.json']
        with patch.object(os, 'kill'):
            self.assertEqual(self.new_engine().advance(r)['data']['status'], 'guest_running')
        with patch.object(os, 'kill', side_effect=ProcessLookupError):
            self.assertEqual(self.new_engine().advance(r)['data']['status'], 'needs_user')
        self.popen.assert_called_once()


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'root'
        self.repo = self.root / 'repo'
        self.repo.mkdir(parents=True)
        (self.root / 'guide.md').write_text('needle in docs')
        (self.root / 'outside.py').write_text('needle')
        (self.root.parent / 'private.txt').write_text('needle outside root')
        (self.root / 'escape.md').symlink_to(self.root.parent / 'private.txt')
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, check=True, env=project_reader.ENV)
        for name in ('visible.py', 'SECRET.txt', 'server.pem', '.hidden', 'Id_RSA2', 'credential.dat',
                     'kubeconfig', 'tOkEn', 'data.sqlite3', 'node_modules/b.txt', 'wandb/a.md'):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('alpha\nneedle @name\n')
        (self.repo / 'binary').write_bytes(b'\x00needle')
        (self.repo / 'huge').write_bytes(b'x' * (project_reader.MAX_SIZE+1))
        (self.repo / 'link').symlink_to(self.root.parent / 'private.txt')
        subprocess.run(['git', 'add', '-f', '.'], cwd=self.repo, check=True, env=project_reader.ENV)
        (self.repo / 'untracked.md').write_text('needle')
        self.reader = project_reader.Reader(self.root)

    def test_index_read_binary_and_symlink_swap(self):
        self.assertEqual([unit['name'] for unit in self.reader.list_files()['units']], ['guide.md','outside.py','repo'])
        self.assertEqual(self.reader.list_files('repo/')['paths'], ['repo/binary','repo/huge','repo/visible.py'])
        self.assertTrue(self.reader.list_files('repo/', 1)['truncated'])
        for path in ('../private.txt', 'repo/binary', 'repo/link', 'repo/SECRET.txt', 'repo/untracked.md',
                     'repo/huge', 'escape.md', '/etc/passwd'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.reader.read_file(path)
        self.assertEqual(self.reader.read_file('repo/visible.py', 2, 1), 'repo/visible.py (2 lines)\n2: needle @name')
        (self.root / 'guide.md').unlink()
        (self.root / 'guide.md').symlink_to(self.root.parent / 'private.txt')
        with self.assertRaises(ValueError):
            self.reader.read_file('guide.md')

    def test_grep_and_docs_limit_literal_and_log_scope(self):
        self.assertEqual(self.reader.search('needle')['hits'], ['guide.md:1: needle in docs','outside.py:1: needle','repo/visible.py:2: needle @name'])
        self.assertEqual(self.reader.search('NeEdle', case_insensitive=True, path_prefix='guide')['hits'], ['guide.md:1: needle in docs'])
        self.assertEqual(self.reader.search('NeEdle', case_insensitive=True, max_results=1, path_prefix='repo/')['hits'], ['repo/visible.py:2: needle @name'])
        self.assertEqual(self.reader.search('needle', path_prefix='repo/SECRET')['hits'], [])
        with patch.object(project_reader, 'run', return_value='abc 2020-01-01 fixture') as run:
            self.assertIn('fixture', self.reader.recent_commits('repo'))
            self.assertEqual(run.call_args.args, (self.repo,self.repo/'.git','log','--no-color','--date=short','--format=%h %ad %s','-n','20'))
            with self.assertRaises(ValueError):
                self.reader.recent_commits('../')
        for fn, kw in [(self.reader.list_files, dict(limit=1001)), (self.reader.search, dict(query='')),
                       (self.reader.search, dict(query='a', max_results=201)),
                       (self.reader.recent_commits, dict(repo='repo', limit=51))]:
            with self.assertRaises(ValueError):
                fn(**kw)

    def test_reject_outside_gitdir_and_changed_repo(self):
        outside = self.root.parent / 'elsewhere'
        self.repo.rename(outside)
        self.repo.mkdir()
        (self.repo / '.git').write_text('gitdir: ' + str(outside / '.git') + '\n')
        with self.assertRaises(ValueError):
            self.reader.recent_commits('repo')
        self.assertIsNone(self.reader.repo_allowed(self.repo))
        self.assertEqual(self.reader.list_files('repo/')['paths'], [])

    def test_rebuild_and_nested_repository_boundary(self):
        nested = self.repo / 'nested'
        nested.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=nested, check=True, env=project_reader.ENV)
        (nested / 'tracked.py').write_text('nested')
        subprocess.run(['git', 'add', 'tracked.py'], cwd=nested, check=True, env=project_reader.ENV)
        self.reader.cache_ttl = 0
        reply = project_reader.respond(self.reader, dict(id=1, method='tools/call', params=dict(name='list_files')))
        self.assertFalse(reply['result']['isError'])
        self.assertEqual(self.reader.list_files('repo/nested/')['paths'], [])

    def test_mcp_isolated_stdio(self):
        requests = [dict(id=1, method='initialize', params=dict(protocolVersion='fixture')),
                    dict(method='notifications/initialized'), dict(id=2, method='tools/list'),
                    dict(id=3, method='tools/call', params=dict(name='read_file', arguments=dict(path='repo/visible.py'))),
                    dict(id=4, method='tools/call', params=dict(name='read_file', arguments=dict(path='../private.txt'))),
                    dict(id=5, method='ping'), dict(id=6, method='unknown')]
        proc = subprocess.run([sys.executable, '-I', '-S', project_reader.__file__, '--root', str(self.root)],
                              input=''.join(dumps(dict(req, jsonrpc='2.0')) + '\n' for req in requests),
                              text=True, capture_output=True, timeout=10, check=True)
        rows = [json.loads(row) for row in proc.stdout.splitlines()]
        self.assertEqual([row['id'] for row in rows], list(range(1, 7)))
        self.assertEqual(rows[0]['result']['protocolVersion'], 'fixture')
        self.assertEqual(rows[0]['result']['serverInfo'], dict(name='project', version='1.0'))
        self.assertEqual(len(rows[1]['result']['tools']), 4)
        self.assertIn('needle ＠name', rows[2]['result']['content'][0]['text'])
        self.assertTrue(rows[3]['result']['isError'])
        self.assertEqual(rows[4]['result'], {})
        self.assertEqual(rows[5]['error']['code'], -32601)
        self.assertNotIn(str(self.root), proc.stdout)

