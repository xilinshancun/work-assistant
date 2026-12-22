"""Synthetic reader limits, repository failures and path policy."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import patch

from work_assistant import project_reader as wr


def race(root):
    folder = root / 'deep' / Path(*(['a'] * 25))
    folder.mkdir(parents=True)
    for i in range(400):
        (folder / str(i)).write_text('sample')
    reader = wr.Reader(root, search_budget=0.006, cache_ttl=1e6)
    assert reader.list_files('deep/')['total'] == 400
    request = dict(id=1, method='tools/call', params=dict(name='search', arguments=dict(query='nomatch-zz')))
    handler = signal.getsignal(signal.SIGALRM)
    before = len(os.listdir('/dev/fd'))
    errors = invalid = partial = 0
    for _ in range(2000):
        reply = wr.respond(reader, request)['result']
        if reply['isError']:
            errors += 1
            continue
        result = json.loads(reply['content'][0]['text'])
        partial += result['truncated']
        invalid += result['unsearched'] != (['deep'] if result['truncated'] else [])
    print(json.dumps(dict(errors=errors, invalid=invalid, partial=partial,
                          fd_delta=len(os.listdir('/dev/fd')) - before,
                          unchanged=handler == signal.getsignal(signal.SIGALRM))))


class ReaderLimits(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_nested_token_prefixes_and_unclosed_quotes(self):
        token = 'sk-' + 'K'*32
        self.assertEqual(wr.redact('eyJ_'*10000 + token), 'eyJ_'*10000 + wr.MASK)
        self.assertEqual(wr.redact('eyJ_'*10000 + '.abcdefgh.abcdefgh'), wr.MASK)
        for opener in ('"', "'", r'\"', r"\'"):
            line = 'token=' + opener + 'x'*10000 + ' ' + token
            self.assertNotIn(token, wr.redact(line))

    def test_quadratic_fixture_search(self):
        value = 'sk-' + 'Z'*40
        (self.root / 'gen.sh').write_text('echo ' + 'token:/'*32000 + ' KEY=' + value)
        reader = wr.Reader(self.root)
        result = reader.search(value)
        self.assertEqual(result, reader.search(value[:-1] + 'Y'))
        self.assertEqual(result, dict(hits=[], truncated=False, unsearched=[], pruned=[]))

    def test_search_without_signal_changes(self):
        (self.root / 'note').write_text('match')
        reader = wr.Reader(self.root)
        with patch.object(signal, 'signal', side_effect=AssertionError):
            self.assertEqual(reader.search('match')['hits'], ['note:1: match'])

    def test_search_loop(self):
        code = ('import sys; sys.path[:0]=sys.argv[1:3]; from test_reader_limits import race, Path; '
                'race(Path(sys.argv[3]))')
        tests = Path(__file__).resolve().parent
        result = subprocess.run([sys.executable, '-I', '-S', '-c', code, str(tests), str(tests.parent),
                                 str(self.root)], text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        counts = json.loads(result.stdout)
        self.assertEqual(counts['errors'], 0, counts)
        self.assertEqual(counts['invalid'], 0, counts)
        self.assertTrue(counts['unchanged'])
        self.assertLessEqual(abs(counts['fd_delta']), 2, counts)

    def test_fd_ownership_changes_before_close(self):
        (self.root / 'note').write_text('match')
        close = os.close
        closed = []

        def interrupted(fd):
            closed.append(fd)
            close(fd)
            if len(closed) == 1:
                raise wr.BudgetExpired()
        with patch.object(os, 'close', side_effect=interrupted), self.assertRaises(wr.BudgetExpired):
            wr.Reader(self.root).lines('note')
        self.assertEqual(len(set(closed)), 2)

    def test_deadline_after_lines(self):
        (self.root / 'note').write_text('public')
        reader = wr.Reader(self.root)

        def slow(*args):
            clock.return_value = 20
            return ['public']

        with patch.object(time, 'monotonic', return_value=0) as clock, patch.object(reader, 'lines', slow):
            result = reader.search('public')
        self.assertTrue(result['truncated'])
        self.assertEqual(result['hits'], [])
        self.assertEqual(result['unsearched'], ['note'])

    def test_deadline_inside_long_file(self):
        (self.root / 'note').write_text('public')
        reader = wr.Reader(self.root)

        def slow():
            clock.return_value = 20
            for _ in range(5000):
                yield 'miss'
            self.fail('deadline ignored')
        with patch.object(time, 'monotonic', return_value=0) as clock, patch.object(reader, 'lines', return_value=slow()):
            result = reader.search('query')
        self.assertTrue(result['truncated'])
        self.assertEqual(result['unsearched'], ['note'])

    def test_normalized_path_policy(self):
        for form, other in [('NFD', 'NFC'), ('NFC', 'NFD')]:
            name = unicodedata.normalize(form, 'résumé')
            pattern = unicodedata.normalize(other, 'résumé')
            root = self.root / form
            for path in (root / 'plain' / name / 'note', root / name / 'note'):
                path.parent.mkdir(parents=True)
                path.write_text('marker')
            paths = wr.Reader(root).list_files('plain/')['paths']
            disk = [p.name for p in root.iterdir() if p.name != 'plain'][0]
            paths.append(disk + '/note')
            reader = wr.Reader(root, exclude=[pattern], deny=['PLAIN/' + pattern])
            self.assertEqual(reader.list_files()['units'], [dict(name='plain', kind='dir')])
            self.assertEqual(reader.list_files('plain/')['paths'], [])
            self.assertEqual(reader.search('marker')['hits'], [])
            for path in paths:
                with self.assertRaises(ValueError):
                    reader.read_file(path)

    def broken_repo(self):
        repo = self.root / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], env=wr.ENV, check=True, capture_output=True)
        (repo / 'note').write_text('untracked marker')
        return repo

    def assert_closed(self):
        reader = wr.Reader(self.root)
        result = reader.search('marker')
        self.assertEqual(result, dict(hits=[], truncated=True, pruned=[],
                                      unsearched=[dict(unit='repo', reason='index_error')]))
        listing = reader.list_files('repo/')
        self.assertEqual(listing, dict(paths=[], total=0, truncated=True,
                                       pruned=[dict(path='repo', reason='index_error')]))
        for tool, args in [('read_file', dict(path='repo/note')), ('recent_commits', dict(repo='repo'))]:
            reply = wr.respond(reader, dict(id=1, method='tools/call', params=dict(name=tool, arguments=args)))
            self.assertTrue(reply['result']['isError'])
            self.assertNotIn('marker', json.dumps(reply))

    def test_missing_head(self):
        (self.broken_repo() / '.git/HEAD').unlink()
        self.assert_closed()

    def test_symlink_metadata(self):
        meta = self.broken_repo() / '.git'
        meta.rename(meta.parent / '.meta')
        meta.symlink_to('.meta')
        self.assert_closed()

    def test_symlink_objects(self):
        objects = self.broken_repo() / '.git/objects'
        objects.rename(objects.parent / 'real')
        objects.symlink_to('real')
        self.assert_closed()

    def test_outside_gitdir(self):
        meta = self.broken_repo() / '.git'
        with tempfile.TemporaryDirectory() as other:
            target = Path(other).resolve() / 'metadata'
            meta.rename(target)
            meta.write_text('gitdir: ' + str(target) + '\n')
            self.assert_closed()

    def test_missing_metadata_race(self):
        meta = self.broken_repo() / '.git'
        with patch.object(wr.Reader, 'repo_allowed', side_effect=[meta, None]*4), \
                patch.object(wr.Reader, 'walk', side_effect=AssertionError):
            self.assert_closed()

    def test_listing_timeouts(self):
        self.broken_repo()
        (self.root / 'report').write_text('public')
        for error in (subprocess.TimeoutExpired('git', 1), wr.BudgetExpired()):
            with self.subTest(error=error), patch.object(wr, 'run', side_effect=error):
                self.assertEqual(wr.Reader(self.root).list_files('rep'),
                                 dict(paths=['report'], total=1, truncated=True,
                                      pruned=[dict(path='repo', reason='index_error')]))

    def test_toplevel_mismatch(self):
        self.broken_repo()
        with patch.object(wr, 'run', return_value='/elsewhere\n'):
            self.assert_closed()

    def test_bad_head_and_isolated_listing(self):
        repo = self.broken_repo()
        (repo / '.git/HEAD').write_text('garbage\n')
        self.assert_closed()
        (self.root / 'report').write_text('healthy')
        self.assertEqual(wr.Reader(self.root).list_files('rep'),
                         dict(paths=['report'], total=1, truncated=True,
                              pruned=[dict(path='repo', reason='index_error')]))

    def test_window_independent_of_hidden_length(self):
        def hit(size):
            secret = 'sk-' + 'X'*size
            return wr.visible_hit('ß'*500 + ' ' + secret + ' Straße ' + 'a'*500, 'STRASSE', True)
        self.assertEqual(hit(20), hit(5000))
        self.assertIn(wr.MASK + ' Straße', hit(20))

    def test_long_folded_match(self):
        for char in ('ß', 'ﬃ', 'ŉ'):
            query = char*200
            text = query.casefold()
            line = 'İ'*500 + ' ' + text + ' ' + 'x'*500
            self.assertEqual(wr.visible_hit(line, query, True), '…' + text + '…')

    def test_hit_window(self):
        for line, query, fold, expected in [
                ('a'*500 + 'simple' + 'b'*500, 'simple', False, 'simple'),
                ('x'*1000 + ' final', 'final', False, 'final'),
                ('ß'*1000 + ' Straße ' + 'y'*1000, 'STRASSE', True, 'Straße'),
                ('x'*800 + ' sk-' + 'Q'*30 + ' visible ' + 'y'*900, 'visible', False, wr.MASK + ' visible')]:
            with self.subTest(query=query):
                hit = wr.visible_hit(line, query, fold)
                self.assertLessEqual(len(hit), 400)
                self.assertIn(expected, hit)
                self.assertTrue(hit.startswith('…'))
                self.assertEqual(hit.endswith('…'), query != 'final')
