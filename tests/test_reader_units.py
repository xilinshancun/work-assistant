"""Read-only MCP protocol, index budgets and Git scope regression tests."""
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from work_assistant import project_reader as wr


def escaped_probe(prefix):
    # Fixed regression input for the former Git matcher. Synthetic fixtures only.
    return r'\E^(?=' + prefix + r')(?:[\w=./+-]*[\w=./+-]*[\w=./+-]*)*[#~]'


class Units(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'data'
        self.root.mkdir()
        self.repo = self.root / 'repo'
        self.repo.mkdir()

    def git(self, repo, *args):
        return subprocess.run(['git', '-C', str(repo), *args], env=wr.ENV, check=True, capture_output=True)

    def test_init_no_walk_or_git_even_with_large_excluded_directory(self):
        wd = self.root / 'scratch'
        wd.mkdir()
        for i in range(20000):
            (wd / str(i)).touch()
        req = dict(id=1, method='initialize', params=dict(protocolVersion='test'))
        with patch.object(os, 'scandir', side_effect=AssertionError), patch.object(wr, 'git', side_effect=AssertionError):
            reader = wr.Reader(self.root, exclude=['scratch'])
            self.assertIn('result', wr.respond(reader, req))
        with patch.object(reader, 'walk', wraps=reader.walk) as walk:
            self.assertEqual(reader.list_files()['units'], [dict(name='repo', kind='dir')])
            self.assertFalse(walk.called)
            reader.search('text')
            walk.assert_called_once_with(self.repo)
        started = time.monotonic()
        result = subprocess.run([sys.executable, '-I', '-S', wr.__file__, '--root', str(self.root), '--exclude', 'scratch'],
                                input=json.dumps(req)+'\n', text=True, capture_output=True, timeout=2, check=True)
        self.assertLess(time.monotonic()-started, 1)
        self.assertEqual(json.loads(result.stdout)['result']['protocolVersion'], 'test')

    def test_layout_pinned_against_core_worktree(self):
        self.git(self.repo, 'init', '-q')
        (self.repo/'visible').write_text('safe')
        self.git(self.repo, 'add', 'visible')
        outside = self.root.parent / 'outside'
        outside.mkdir()
        (outside/'visible').write_text('canary')
        self.git(self.repo, 'config', 'core.worktree', str(outside))
        reader = wr.Reader(self.root)
        self.assertEqual(reader.search('canary')['hits'], [])
        self.assertEqual(reader.search('safe')['hits'], ['repo/visible:1: safe'])
        self.assertEqual(wr.environment(self.repo)['GIT_CEILING_DIRECTORIES'], str(self.root))

    def test_hollow_child_cannot_discover_outer_history(self):
        outer = self.root.parent
        self.git(outer, 'init', '-q')
        # Build a synthetic object in the temporary outer repo without committing a checkout.
        tree = self.git(outer, 'write-tree').stdout.decode().strip()
        commit = self.git(outer, '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                          'commit-tree', tree, '-m', 'outside subject').stdout.decode().strip()
        self.git(outer, 'update-ref', 'HEAD', commit)
        (self.repo / '.git').mkdir()
        with patch.object(wr, 'run', side_effect=AssertionError), self.assertRaises(ValueError):
            wr.Reader(self.root).recent_commits('repo')

    def test_gitlink_and_layout_symlink(self):
        self.git(self.repo, 'init', '-q')
        self.git(self.repo, 'update-index', '--add', '--cacheinfo', '160000,'+'1'*40+',child')
        reader = wr.Reader(self.root)
        self.assertEqual(reader.list_files('repo/')['paths'], [])
        (self.repo/'.git').rename(self.root/'meta')
        (self.repo/'.git').symlink_to(self.root/'meta')
        self.assertIsNone(reader.repo_allowed(self.repo))
        alias = self.root.parent/'alias'
        alias.symlink_to(self.root)
        with self.assertRaises(ValueError):
            wr.Reader(alias)

    def test_name_policy_and_excluded_subtrees(self):
        denied = ['secrets/prod.yaml','credentials/aws.json','tokens/gh.txt','k8s/config','service-account.json',
                  'terraform.tfstate','ssh_host_ed25519_key','api_key.sh','private_key/file.ini','password.cfg',
                  'KEY.PPK','serviceaccount.json','wandb/log.py','.hidden/file.md','custom.py']
        allowed = ['tokenizer/bench_tokenizer.py','auth/ExamplePasswordForm.jsx','token_group.cuh',
                   'example_credential_refresh.go','secret/example.md']
        for name in denied + allowed:
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('text')
        reader = wr.Reader(self.root, deny=['REPO/cuSTom*'])
        self.assertEqual(reader.list_files('repo/')['paths'], sorted('repo/'+name for name in allowed))
        self.assertEqual(len(reader.search('text')['hits']), len(allowed))

    def test_caches_caps_and_prefix(self):
        (self.root/'other').mkdir()
        for name in ['a', 'b', 'c']:
            (self.repo/name).write_text('line')
        reader = wr.Reader(self.root)
        with patch.object(reader, 'walk', wraps=reader.walk) as walk:
            self.assertEqual(reader.list_files('repo/')['total'], 3)
            reader.search('line', 'repo/a')
            walk.assert_called_once_with(self.repo)
            reader.cache_ttl = 0
            with patch.object(wr, 'WALK_LIMIT', 1):
                self.assertTrue(reader.list_files('repo/')['truncated'])
        self.git(self.repo, 'init', '-q')
        self.git(self.repo, 'add', '.')
        with patch.object(wr, 'REPO_LIMIT', 1):
            result = reader.list_files('repo/')
            self.assertTrue(result['truncated'])
            self.assertEqual(result['total'], 1)

    def test_search_deadline_returns_partial_and_unsearched(self):
        (self.root/'a').write_text('hit')
        reader = wr.Reader(self.root)
        with patch.object(reader, 'walk', side_effect=wr.BudgetExpired):
            result = reader.search('hit')
        self.assertEqual(result, dict(hits=['a:1: hit'], truncated=True, unsearched=['repo'], pruned=[]))

    def test_search_checks_opened_file_and_size(self):
        self.git(self.repo, 'init', '-q')
        (self.repo/'large').write_text('hit\n'+'x'*wr.MAX_SIZE)
        self.git(self.repo, 'add', '.')
        reader = wr.Reader(self.root)
        self.assertIn('repo/large', reader.list_files('repo/')['paths'])
        self.assertFalse(reader.search('hit')['hits'])

    def test_secret_families_and_no_prefix_oracle(self):
        self.git(self.repo, 'init', '-q')
        value = 'ExampleValue' * 2
        tokens = [p + value for p in ('sk-', 'sk-ant-', 'sk-proj-', 'github_pat_', 'glpat-', 'hf_')]
        tokens += ['gh'+c+'_'+value for c in 'pousr']
        tokens += ['xox'+c+'-'+value for c in 'abposr']
        tokens += [p+'Q'*16 for p in ('AKIA', 'ASIA')]
        tokens += ['AIza'+'Q'*35, 'eyJ'+value+'.'+value+'.'+value]
        rows = tokens + ['Authorization: Bearer '+value, 'https://user:'+value+'@example.invalid']
        keys = 'api_key apikey api-key secret token password passwd access_key private_key auth'.split()
        rows += ['"App_'+key.upper()+'_value": "'+value+'"' for key in keys]
        rows += ["export EXAMPLE_API_KEY='"+value+"'", 'PASSWORD="'+value+'"',
                 'script="AUTH_TOKEN='+value+'-v"', "cfg = {'Secret': '"+value+"'}"]
        body = '\n'.join('public '+row for row in rows)
        for path in (self.repo/'sample.py', self.root/'plain.md'):
            path.write_text(body)
        self.git(self.repo, 'add', '.')
        reader = wr.Reader(self.root)
        for path in ('repo/sample.py', 'plain.md'):
            clean = reader.read_file(path)
            self.assertEqual(clean.count(wr.MASK), len(rows))
            self.assertIn('://user:[REDACTED]@', clean)
            self.assertNotIn(value, clean)
        for fold in (True, False):
            hits = reader.search('public', case_insensitive=fold, max_results=200)['hits']
            self.assertEqual(len(hits), len(rows)*2)
            self.assertTrue(all(wr.MASK in line and value not in line for line in hits))
            self.assertFalse(reader.search(tokens[0][:10], case_insensitive=fold)['hits'])
            self.assertFalse(reader.search(value[:10], case_insensitive=fold)['hits'])
        self.assertFalse(reader.search('public(?= sk-)')['hits'])

    def test_search_independent_of_hidden_values(self):
        """Compare complete MCP results across equal and unequal secret lengths."""
        readers, queries = [], set()
        for label, letter, length in [('one','Q',16),('two','Z',16),('long','J',23)]:
            root=self.root/label
            values=['sk-'+letter*length, 'AKIA'+letter*16, letter*length+'-a',
                    letter*length+'-b', letter*length+'-c', letter*length+'-d']
            body=('public %s end\npublic %s end\npublic api_key="%s" end\n'
                  'public Authorization: Bearer %s end\npublic https://user:%s@host end\n'
                  '-----BEGIN PRIVATE KEY-----\n%s\n-----END PRIVATE KEY-----\n') % tuple(values)
            # Long lines inside a masked block exercise each prefix at column zero.
            body += '-----BEGIN PRIVATE KEY-----\n'
            body += ''.join(value+'A'*96+'\n' for value in values)
            body += '-----END PRIVATE KEY-----\n'
            for unit in ('repo','plain'):
                for rel in ('view.md','deploy.env','restricted/note.md'):
                    path=root/unit/rel
                    path.parent.mkdir(parents=True,exist_ok=True)
                    path.write_text(body)
            self.git(root/'repo','init','-q')
            self.git(root/'repo','add','-f','.')
            readers.append(wr.Reader(root,deny=['*/restricted/']))
            for value in values:
                for n in range(1,len(value)+1):
                    prefix=value[:n]
                    queries.update((prefix,prefix+'|REDACTED',prefix.lower()))
                    queries.add(escaped_probe(prefix))
                    for offset in (0, 1, 4):
                        queries.add(r'\E(?=.{' + str(offset) + '}' + prefix + ')')
            # Former alternation, character-class and backtracking probes are inert literals.
            queries.update((r'sk-'+letter+r'|\[REDACTED\]',r'sk-['+letter+r'A-Z]|REDACTED',
                            r'^(?=sk-'+letter+r')(?:\w*\w*)*[#~]',letter+r'(?:\w*\w*)*[#~]'))
        for i in range(len(wr.MASK)):
            for j in range(i+1,len(wr.MASK)+1):
                queries.add(wr.MASK[i:j])
        queries.update(('public [','D] end','public  end','public [REDACTED] end',
                        'PUBLIC','public','api_key','Bearer','@host','https://user:'))
        queries.add(r'\Efoo.bar')
        for q in tuple(queries):
            if any(char in q for char in r'\|[](){}.*?^$'):
                queries.update((r'\E'+q, r'\Q'+q, r'x\E'+q, q+r'\E'))
        self.assertGreaterEqual(len(queries),200)
        scopes=['']
        for unit in ('repo','plain'):
            for leaf in ('view.md','deploy.env','restricted/note.md'):
                path=unit+'/'+leaf
                scopes.extend(path[:n] for n in range(1,len(path)+1))
        scopes=sorted(set(scopes))
        first = escaped_probe('sk-Q')
        for i,query in enumerate([first]+sorted(queries-{first})):
            for prefix,fold in [('',False),('',True),(scopes[i%len(scopes)],bool(i%2))]:
                req=dict(id=1,method='tools/call',params=dict(name='search',arguments=dict(
                    query=query,path_prefix=prefix,case_insensitive=fold)))
                results=[wr.respond(reader,req)['result'] for reader in readers]
                self.assertFalse(results[0]['isError'])
                self.assertEqual(results[0],results[1])
                self.assertEqual(results[0],results[2])
                if '|' in query or '(?:' in query or query in ('REDACTED','public [','D] end','public  end'):
                    self.assertFalse(json.loads(results[0]['content'][0]['text'])['hits'])
        hits=readers[0].search('public', max_results=6)['hits']
        self.assertEqual(len(hits),6)
        self.assertTrue(all('/view.md:' in hit and wr.MASK in hit for hit in hits))

    def test_no_guest_input_reaches_subprocess(self):
        self.git(self.repo, 'init', '-q')
        query = 'query-marker-458e'
        nested = 'prefix-marker-154a'
        folder = self.repo / nested
        folder.mkdir()
        (folder/'doc.md').write_text(query)
        self.git(self.repo, 'add', '.')
        calls = []

        def tracked(function):
            def record(argv, *args, **kwargs):
                calls.append((list(argv), dict(kwargs.get('env', {}))))
                return function(argv, *args, **kwargs)
            return record

        prefix = 'repo/' + nested + '/'
        path = prefix + 'doc.md'
        reader = wr.Reader(self.root, cache_ttl=0)
        with patch.object(wr.subprocess, 'Popen', tracked(subprocess.Popen)), \
             patch.object(wr.subprocess, 'run', tracked(subprocess.run)), \
             patch.object(wr.subprocess, 'check_output', tracked(subprocess.check_output)):
            self.assertEqual(reader.list_files(prefix)['paths'], [path])
            self.assertIn(query, reader.read_file(path))
            self.assertEqual(reader.search(query, prefix)['hits'], [path+':1: '+query])
            self.assertEqual(reader.search(query.upper(), prefix, True)['hits'], [path+':1: '+query])
        self.assertTrue(any('ls-files' in argv for argv, _ in calls))
        for argv, env in calls:
            for marker in (query, nested):
                self.assertFalse(any(marker in value.lower() for value in argv+list(env.values())),
                                 'guest marker reached subprocess')
            self.assertNotIn('grep', argv)
            self.assertTrue('ls-files' in argv or 'rev-parse' in argv)

    def test_index_error_isolated_from_other_units(self):
        self.git(self.repo, 'init', '-q')
        (self.repo/'deploy.env').write_text('unavailable fixture')
        self.git(self.repo, 'add', '-f', '.')
        healthy = self.root/'working'
        healthy.mkdir()
        self.git(healthy, 'init', '-q')
        (healthy/'note').write_text('public fixture')
        self.git(healthy, 'add', '.')
        run = wr.run
        for error in (subprocess.CalledProcessError(1, 'git'), OSError('unavailable')):
            def fail(repo, meta, *args, **kwargs):
                if repo == self.repo and args[0] == 'ls-files':
                    raise error
                return run(repo, meta, *args, **kwargs)
            reader = wr.Reader(self.root)
            with patch.object(wr, 'run', side_effect=fail):
                result = reader.search('fixture')
                self.assertEqual(result['hits'], ['working/note:1: public fixture'])
                self.assertEqual(result['unsearched'], [dict(unit='repo', reason='index_error')])
                self.assertTrue(result['truncated'])
                self.assertEqual(reader.search('unavailable'), reader.search('missing'))

    def test_escaped_literals_cannot_distinguish_hidden_sources(self):
        self.git(self.repo, 'init', '-q')
        paths = ['deploy.env', 'restricted/note.md', 'visible.py', 'large.md']
        for i, rel in enumerate(paths):
            path = self.repo/rel
            path.parent.mkdir(exist_ok=True)
            body = 'sk-fixture'+str(i)+'Q'*100+'\n'
            if rel == 'large.md':
                body += 'x'*wr.MAX_SIZE
            path.write_text(body)
        self.git(self.repo, 'add', '-f', '.')
        reader = wr.Reader(self.root, deny=['repo/restricted'])
        self.assertIn(wr.MASK, reader.read_file('repo/visible.py'))
        with patch.object(reader, 'lines', wraps=reader.lines) as opened:
            for i, rel in enumerate(paths):
                with self.subTest(path=rel):
                    a = reader.search(escaped_probe('sk-fixture'+str(i)))
                    b = reader.search(escaped_probe('sk-absent'+str(i)))
                    self.assertEqual(a, b)
                    self.assertEqual(a, dict(hits=[], truncated=False, unsearched=[], pruned=[]))
            self.assertEqual({call.args[0] for call in opened.call_args_list},
                             {'repo/visible.py', 'repo/large.md'})

    def test_literal_line_numbers_and_query_contract(self):
        self.git(self.repo,'init','-q')
        for path in (self.repo/'code',self.root/'plain.md'):
            path.write_bytes('café\r\nfoo\fbar\v中\u2028文\r\nlast\r\n'.encode())
        self.git(self.repo,'add','.')
        reader=wr.Reader(self.root)
        for query in ('FOO','CAFÉ'):
            self.assertEqual(len(reader.search(query,case_insensitive=True)['hits']),2)
        self.assertEqual(reader.search('文')['hits'],[p+':2: foo\fbar\v中\u2028文' for p in ('plain.md','repo/code')])
        for path in ('plain.md','repo/code'):
            self.assertTrue(reader.read_file(path,3).endswith('3: last'))
        for query in ('','x'*201,'a\0b','a\nb','a\rb'):
            with self.assertRaises(ValueError):
                reader.search(query)
        with self.assertRaises(ValueError):
            reader.search('x',case_insensitive=1)
        properties=wr.TOOLS['search'][2]
        self.assertNotIn('regex',properties)
        self.assertIn('case_insensitive',properties)

    def test_pruning_only_for_related_paths(self):
        (self.repo/'ok').mkdir()
        (self.repo/'ok/a').write_text('visible')
        for i in range(24):
            (self.repo/('nested'+str(i))/'.git').mkdir(parents=True)
        reader=wr.Reader(self.root)
        for prefix,limited in [('repo/ok/',False),('repo/nested21/',True),('repo/nested21/x',True)]:
            for result in (reader.list_files(prefix),reader.search('absent',prefix)):
                self.assertEqual(result['truncated'],limited)
                self.assertEqual(len(result['pruned']),int(limited))

    def test_pem_slices_placeholders_and_clipped_output(self):
        self.git(self.repo,'init','-q')
        body = ('-----BEGIN RSA PRIVATE KEY-----\n'+'Q'*64+'\n-----END RSA PRIVATE KEY-----\n'
                'public\n'+'x'*285+' sk-'+'W'*40)
        for path in (self.repo/'source.py',self.root/'notes.md'):
            path.write_text(body)
        self.git(self.repo,'add','.')
        reader = wr.Reader(self.root)
        for path in ('repo/source.py','notes.md'):
            self.assertTrue(reader.read_file(path,2,1).endswith('2: [REDACTED]'))
            self.assertEqual(reader.read_file(path).count(wr.MASK),4)
        self.assertFalse(reader.search('Q'*10)['hits'])
        self.assertNotIn('sk-', str(reader.search('xxx')['hits']))
        for value in ('x'*18, '<place-holder>', '$'+'{MY_VARIABLE}', 'your_key_goes_here', 'changeme'):
            self.assertEqual(wr.redact('Token='+value), 'Token='+value)

    def test_deep_walk_pruning_and_symlink(self):
        folder = self.repo
        for i in range(1,34):
            if i > 1:
                folder = folder/'d'
                folder.mkdir()
            if i in (6,32,33):
                (folder/'visible.md').write_text('visible')
        nested = self.repo/'nested'
        nested.mkdir()
        self.git(nested,'init','-q')
        (nested/'untracked').write_text('visible')
        outside = self.root.parent/'outside'
        outside.mkdir()
        (outside/'canary').write_text('visible')
        (self.repo/'link').symlink_to(outside)
        (self.repo/'file-link').symlink_to(outside/'canary')
        reader = wr.Reader(self.root)
        listing = reader.list_files('repo/')
        self.assertEqual(listing['total'], 2)
        self.assertEqual(sorted(p.count('/') for p in listing['paths']), [6,32])
        result = reader.search('visible')
        self.assertEqual(len(result['hits']),2)
        for row in (result, listing):
            self.assertTrue(row['truncated'])
            self.assertIn(dict(path='repo/nested',reason='nested_repo'), row['pruned'])
            self.assertIn(dict(path='repo/'+'d/'*31+'d',reason='depth_limit'),row['pruned'])
        for i in range(22):
            (self.repo/str(i)/'.git').mkdir(parents=True)
        self.assertEqual(len(wr.Reader(self.root).list_files('repo/')['pruned']),20)

    def test_search_is_literal_only(self):
        self.git(self.repo,'init','-q')
        for path in (self.repo/'text',self.root/'z.md'):
            path.write_text('foo 42')
        self.git(self.repo,'add','.')
        reader = wr.Reader(self.root)
        for query in (r'\bfoo\b',r'\d+',r'(?i)FOO','foo(?= )'):
            self.assertFalse(reader.search(query)['hits'])
        response = wr.respond(reader,dict(id=1,method='tools/call',params=dict(
            name='search',arguments=dict(query='[',regex=True))))['result']
        self.assertTrue(response['isError'])

    def test_owner_patterns_and_name_exemptions(self):
        allowed = ['example-service/infra/k8s/tokenizers/catalog.json','ui/tokens/colors.css',
                   'example.env','foo.env.example','foo.env.sample','tokenizer/config.yaml']
        allowed += ['tokens/x.'+ext for ext in 'scss less sql proto graphql html htm ipynb'.split()]
        denied = ['secrets/prod.yaml','tokens/gh.txt','netrc','_netrc','pgpass','npmrc','pypirc',
                  'docker/config.json','docs/private/nested/item.py','private-key/credentials.ini']
        for name in allowed+denied:
            path=self.repo/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text('visible')
        for suffix in ('','/'):
            reader=wr.Reader(self.root,deny=['REPO/docs/Private'+suffix])
            self.assertEqual(reader.list_files('repo/')['paths'], sorted('repo/'+p for p in allowed))
        self.git(self.repo,'init','-q')
        reader=wr.Reader(self.root,deny=['REp*/'])
        self.assertFalse(reader.list_files()['units'])
        with patch.object(wr,'run',side_effect=AssertionError), self.assertRaises(ValueError):
            reader.recent_commits('repo')

    def test_outside_commondir_and_nested_symlink_swap(self):
        outer=self.root.parent/'outer'
        outer.mkdir()
        self.git(outer,'init','-q')
        meta=self.root/'meta'
        meta.mkdir()
        (meta/'HEAD').write_text('ref: refs/heads/main\n')
        (meta/'commondir').write_text(str(outer/'.git')+'\n')
        (self.repo/'.git').write_text('gitdir: ../meta\n')
        reader=wr.Reader(self.root)
        self.assertIsNone(reader.repo_allowed(self.repo))
        with self.assertRaises(ValueError):
            reader.recent_commits('repo')
        (self.repo/'.git').unlink()
        self.git(self.repo,'init','-q')
        docs=self.repo/'docs'
        docs.mkdir()
        (docs/'a.md').write_text('inside')
        (outer/'a.md').write_text('outside')
        self.git(self.repo,'add','.')
        self.assertIn('repo/docs/a.md',reader.list_files('repo/')['paths'])
        docs.rename(self.repo/'moved')
        docs.symlink_to(outer)
        with self.assertRaises(ValueError):
            reader.read_file('repo/docs/a.md')
        docs.unlink()
        docs.mkdir()
        (docs/'a.md').symlink_to(outer/'a.md')
        with self.assertRaises(ValueError):
            reader.read_file('repo/docs/a.md')

    def test_cli_excludes_only_configured_units(self):
        (self.root / 'scratch').mkdir()
        self.assertEqual(wr.Reader(self.root).exclude, set())
        request = dict(id=1, method='tools/call', params=dict(name='list_files'))
        for args, names in [([], ['repo', 'scratch']), (['--exclude', 'scratch'], ['repo'])]:
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, '-I', '-S', wr.__file__, '--root', str(self.root), *args],
                                        input=json.dumps(request)+'\n', capture_output=True, text=True,
                                        check=True, timeout=5)
                items = json.loads(json.loads(result.stdout)['result']['content'][0]['text'])['units']
                self.assertEqual([u['name'] for u in items], names)

    def test_cli_search_budget(self):
        (self.repo / 'sample.txt').write_text('hit')
        request = dict(id=1, method='tools/call', params=dict(name='search', arguments=dict(query='hit')))
        scan = os.scandir

        def slow_scan(path):
            # Charge the initial unit listing to the search without sleeping.
            if path == self.root:
                clock.return_value = elapsed
            return scan(path)

        for budget, elapsed, expired in [('1', 1.5, True), (None, 9, False), (None, 11, True), ('120', 11, False)]:
            argv = [wr.__file__, '--root', str(self.root)]
            if budget is not None:
                argv.extend(['--search-budget', budget])
            stdin = io.StringIO(json.dumps(request) + '\n')
            stdout = io.StringIO()
            with self.subTest(budget=budget, elapsed=elapsed):
                with patch.multiple(sys, argv=argv, stdin=stdin, stdout=stdout), patch.object(os, 'scandir', slow_scan):
                    with patch.object(time, 'monotonic', return_value=0) as clock:
                        runpy.run_path(wr.__file__, run_name='__main__')
                result = json.loads(json.loads(stdout.getvalue())['result']['content'][0]['text'])
                self.assertEqual(result['truncated'], expired)
                self.assertEqual(result['unsearched'], ['repo'] if expired else [])
                self.assertEqual(result['hits'], [] if expired else ['repo/sample.txt:1: hit'])

    def test_cli_rejects_invalid_search_budget(self):
        for value in ('0', '121', '1.5', 'true'):
            with self.subTest(value=value):
                result = subprocess.run([sys.executable, '-I', '-S', wr.__file__, '--root', str(self.root),
                                         '--search-budget', value], input='', text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2)
                self.assertIn('--search-budget', result.stderr)
                self.assertNotIn('unrecognized arguments', result.stderr)

    def test_blocked_index_deadline_and_git_overrides(self):
        self.git(self.repo,'init','-q')
        reader=wr.Reader(self.root,search_budget=.3)
        real=wr.git
        def blocked(repo,meta,*args):
            argv=real(repo,meta,*args)
            for option in ('core.fsmonitor=false','core.hooksPath=/dev/null'):
                self.assertEqual(argv[argv.index(option)-1],'-c')
            self.assertEqual(args[0],'rev-parse')
            return [sys.executable,'-B','-I','-c','import time;time.sleep(3)']
        with patch.object(wr,'git',side_effect=blocked) as called:
            start=time.monotonic()
            result=reader.search('foo')
            self.assertLess(time.monotonic()-start,2)
        called.assert_called_once()
        self.assertTrue(result['truncated'])
        self.assertIn('repo',result['unsearched'])

    def test_common_assignment_forms_and_expression_controls(self):
        value = 'SyntheticAlphaValue9'
        pairs = [
            r'"api_key = \"{}\"\n"',r'{{"env":"{{\"password\":\"{}\"}}"}}',
            'password: str = "{}"', 'os.environ["WANDB_API_KEY"] = "{}"',
            "os.environ['PASSWORD'] = '{}'", "cfg['password'] = '{}'",
            "$cfg = ['password' => '{}']", 'apiKey := "{}"', 'SECRET ?= {}', 'PASSWORD += {}',
            'privateKey = "{}"', 'accessKey = "{}"', 'myCredential = "{}"', 'pwd: "{}"',
            'service.API_KEY = "{}"', 'user-auth = "{}"', 'api_key = "{}"',
            'Authorization: Basic {}==', 'Authorization: Token {}', 'Authorization: Bearer {}',
            'url = "https://example.invalid/?token={}"']
        for template in pairs:
            clean=wr.redact(template.format(value))
            self.assertNotIn(value,clean,template)
            self.assertIn(wr.MASK,clean,template)
        self.assertIn(wr.MASK,wr.redact('export WANDB_API_KEY='+'0123abcf'*5))
        block=['-----BEGIN PGP PRIVATE KEY BLOCK-----', '',value,'=abcd',
               '-----END PGP PRIVATE KEY BLOCK-----','public']
        self.assertEqual(wr.mask_pem(block),[wr.MASK]*5+['public'])
        code=['self.tokenizer = AutoTokenizer.from_pretrained(model_name)',
              'tokenizer.pad_token = tokenizer.eos_token','max_tokens = config.max_new_tokens_value',
              'author = "Jane Example Doe"', 'authority = "Example Organization"',
              'parser.add_argument("--mask-strategy-for-video")', 'task-specific-configuration',
              'token_type_ids: Optional[torch.Tensor] = None','password_reset_url = "https://example.com/reset"',
              'tokens_per_second = 123456789012', 'token = 123456789012', 'auth = authorized_user',
              'credential = config.credential', 'password = fetch_password()', 'token = configs["field"]',
              'token = "/workspace/model"', 'token = ./some/long/path']
        code += ['"'+key+'": "'+'af'*32+'"' for key in
                 ('tokenizer_path','tokenizer_sha256','tokenizer.json','tokenizer_config.json')]
        for line in code:
            self.assertEqual(wr.redact(line),line)
        self.git(self.repo,'init','-q')
        for path in (self.repo/'example.py',self.root/'example.py'):
            path.write_text('\n'.join(code))
        self.git(self.repo,'add','.')
        self.assertEqual(len(wr.Reader(self.root).search('AutoTokenizer.from_pretrained')['hits']),2)

    def test_plain_prefilter_skips_files_and_lines_but_preserves_pem_state(self):
        (self.repo/'miss.md').write_text('no match here')
        (self.repo/'hit.md').write_text('ignored\nStraße\n-----BEGIN PRIVATE KEY-----\n'
                                       'STRASSE\n-----END PRIVATE KEY-----\n'
                                       'password="STRASSE-EXAMPLE"\n')
        reader=wr.Reader(self.root)
        with patch.object(wr,'git_lines',wraps=wr.git_lines) as split, \
             patch.object(wr,'redact',wraps=wr.redact) as redact:
            result=reader.search('strasse',case_insensitive=True)
            self.assertEqual(result['hits'],['repo/hit.md:2: Straße'])
            self.assertEqual(split.call_count,1)
            self.assertEqual(redact.call_count,2)
        self.assertFalse(reader.search('STRASSE')['hits'])
        (self.repo/'miss.md').write_bytes(b'invalid \xff\n')
        self.assertEqual(reader.search('\ufffd')['hits'],['repo/miss.md:1: invalid \ufffd'])

    def test_commit_subjects_use_content_redaction(self):
        self.git(self.repo,'init','-q')
        reader=wr.Reader(self.root)
        reader.list_files('repo/')
        subject='abcd 2026-01-01 change password: "SyntheticCredentialValue"'
        with patch.object(wr,'run',return_value=subject):
            self.assertEqual(reader.recent_commits('repo'),'abcd 2026-01-01 change password: "[REDACTED]"')
