"""Guest profile boundaries and a local macOS sandbox integration test."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from work_assistant import inbound_guest as guest, project_reader


class GuestSandbox(unittest.TestCase):
    def setUp(self):
        # The production profile denies /private/tmp, including its /tmp alias.
        temp_root = Path(tempfile.gettempdir()).resolve()
        temp = tempfile.TemporaryDirectory(dir='/var/tmp' if temp_root.is_relative_to('/private/tmp') else None)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / 'home'
        self.run_dir = self.home / 'run'
        self.run_dir.mkdir(parents=True)
        self.cfg = self.home / 'cfg'
        self.cfg.mkdir()
        (self.cfg / 'settings.json').write_text('{}')
        self.settings = dict(guest_claude_argv=['/usr/bin/true'], guest_model='fixture',
                             guest_claude_config_dir=str(self.cfg))

    def test_only_intermediate_directories_get_literal_metadata_access(self):
        env = dict(HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.cfg))
        a = self.home / 'a'
        b = a / 'b'
        for root, ancestors in ((b / 'root', [a, b]), (self.home / 'root', []),
                                (self.home.parent / 'home-other' / 'work' / 'root', [])):
            with self.subTest(root=root):
                settings = dict(self.settings, guest_read_root=str(root))
                rules = guest.profile(settings, self.run_dir, env).splitlines()
                deny = rules.index(f'(deny file-read* (subpath "{self.home}"))')
                expected = [f'(allow file-read-metadata (literal "{p}"))' for p in ancestors]
                self.assertCountEqual([r for r in rules if 'file-read-metadata' in r], expected)
                for path, rule in zip(ancestors, expected):
                    self.assertGreater(rules.index(rule), deny)
                    self.assertEqual([r for r in rules if f'"{path}"' in r], [rule])

    @unittest.skipUnless(Path('/usr/bin/sandbox-exec').is_file() and Path('/usr/bin/git').is_file(),
                         'requires macOS sandbox-exec and git')
    def test_reader_git_and_home_boundaries_in_sandbox(self):
        work = self.home / 'work'
        root = work / 'root'
        repo = root / 'repo1'
        repo.mkdir(parents=True)
        sibling = work / 'other' / 'private.txt'
        sibling.parent.mkdir()
        sibling.write_text('private fixture')
        for name in ('tracked.txt', 'untracked.txt'):
            (repo / name).write_text('fixture match\n')

        def git(*args):
            return subprocess.run(['/usr/bin/git', *args], cwd=repo, env=project_reader.ENV,
                                  check=True, capture_output=True, text=True, timeout=10).stdout.strip()

        git('init', '-q')
        git('add', 'tracked.txt')
        commit = git('-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                     'commit-tree', git('write-tree'), '-m', 'fixture subject')
        git('update-ref', 'HEAD', commit)
        self.settings['guest_read_root'] = str(root)
        with patch.object(Path, 'home', return_value=self.home):
            guest.validate(self.settings)
            guest.prepare(self.settings, self.run_dir, 'fixture', [])
        servers = json.loads((self.run_dir / 'mcp.json').read_text())['mcpServers']
        self.assertEqual(list(servers), ['project'])
        server = servers['project']
        self.assertNotIn('--exclude', server['args'])
        self.assertEqual((self.run_dir / 'project_reader.py').read_bytes(), Path(project_reader.__file__).read_bytes())

        def sandbox(*args, stdin=''):
            return subprocess.run(['/usr/bin/sandbox-exec', '-f', str(self.run_dir / 'profile.sb'), *args],
                                  cwd=self.run_dir / 'tmp', env=server['env'], input=stdin,
                                  text=True, capture_output=True, timeout=30)

        calls = [('list_files', dict(prefix='repo1/')), ('recent_commits', dict(repo='repo1')),
                 ('search', dict(query='fixture match')), ('read_file', dict(path='repo1/tracked.txt'))]
        requests = [dict(jsonrpc='2.0', id=0, method='initialize', params=dict(protocolVersion='2024-11-05'))]
        for i, (name, arguments) in enumerate(calls, 1):
            requests.append(dict(jsonrpc='2.0', id=i, method='tools/call', params=dict(name=name, arguments=arguments)))
        result = sandbox(server['command'], *server['args'], stdin=''.join(json.dumps(r) + '\n' for r in requests))
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([r['id'] for r in replies], [0, 1, 2, 3, 4])
        for reply in replies[1:]:
            self.assertFalse(reply['result']['isError'], reply)
        files, history, search, contents = [r['result']['content'][0]['text'] for r in replies[1:]]
        self.assertEqual(json.loads(files)['paths'], ['repo1/tracked.txt'])
        self.assertIn('fixture subject', history)
        self.assertIn('1: fixture match', contents)
        search = json.loads(search)
        self.assertEqual(search['unsearched'], [])
        self.assertEqual(search['hits'], ['repo1/tracked.txt:1: fixture match'])
        for command, path in (('/bin/cat', sibling), ('/bin/ls', work)):
            with self.subTest(command=command):
                denied = sandbox(command, str(path))
                self.assertNotEqual(denied.returncode, 0)
                self.assertEqual(denied.stdout, '')
                self.assertIn('Operation not permitted', denied.stderr)
