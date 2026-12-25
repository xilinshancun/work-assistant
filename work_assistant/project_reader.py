"""Standalone, lazy read-only project MCP server. Run with python3 -I -S."""
import argparse
import fnmatch
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import unicodedata


MAX_SIZE = 2 * 1024 * 1024
HIT_LIMIT = 400
REPO_LIMIT = 20000
WALK_LIMIT = 20000
WALK_DEPTH = 32
KEYS = ('*.pem *.key *.p12 *.pfx *.jks *.keystore *.kdbx *.ppk *.ovpn id_rsa* id_dsa* '
        'id_ed25519* id_ecdsa* ssh_host_* *_key *kubeconfig* *.tfstate* *.tfvars *.env '
        '*.sqlite* *.db *service-account*.json *serviceaccount*.json *credentials*.json *htpasswd*').split()
WORDS = set(('secret secrets credential credentials token tokens password passwords passwd '
             'apikey apikeys privatekey').split())
SOURCE = set(('.py .pyi .go .rs .c .cc .cpp .h .hpp .cu .cuh .java .kt .scala .js .jsx .ts .tsx '
              '.mjs .cjs .vue .swift .rb .php .md .markdown .rst .css .scss .less .sql .proto .graphql .html .htm .ipynb').split())
ENV = dict(PATH='/usr/bin:/bin', HOME='/nonexistent', GIT_CONFIG_NOSYSTEM='1',
           GIT_CONFIG_GLOBAL='/dev/null', GIT_TERMINAL_PROMPT='0', LC_ALL='C',
           GIT_OPTIONAL_LOCKS='0', GIT_ALLOW_PROTOCOL='', GIT_LITERAL_PATHSPECS='1')


MASK = '[REDACTED]'
TOKEN = re.compile(
    r'(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|'
    r'glpat-[A-Za-z0-9_-]{16,}|xox[abposr]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{20,}|'
    r'(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|'
    r'(?P<jwt>eyJ))')
JWT_RUN = re.compile(r'[A-Za-z0-9_-]*')
JWT_TAIL = re.compile(r'\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}')
HEADER = re.compile(r'''(?i)(authorization(?:\\?["'])?\s*:\s*(?:\\?["'])?(?:basic|token|bearer)\s+)[^\s"',;\\]+''')
URL_LOGIN = re.compile(r'''(://[^/\s:@"']+:)[^/\s@"']+(?=@)''')
ASSIGNMENT = re.compile(
    r'''(?<![\w.-])([\w.-]+)(?:\\?["'])?\]?\s*'''
    r'''(?::\s*[\w.]+(?:\[[^\[\]]*(?:\[[^\[\]]*)?\])?\s*(?==))?(=>|:=|\?=|\+=|=|:)\s*''')
VALUE = re.compile(r'''\\(["'])(.*?)\\\1|"([^"\\]*(?:\\.[^"\\]*)*)"|'([^'\\]*(?:\\.[^'\\]*)*)'|([^\s,;"'&]+)''')
KEY_WORDS = set('secret password passwd pwd token apikey auth credential'.split())
KEY_SPLIT = re.compile(r'[_.-]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
PLACEHOLDER = re.compile(r'x+|<[^>]*>|\$\{[^}]*\}|your[_-].*|changeme', re.I)
PEM = re.compile(r'-----BEGIN (?:[A-Z0-9][A-Z0-9-]* ){0,8}PRIVATE KEY(?: BLOCK)?-----')


def sensitive_key(name):
    if len(name) < 3:
        return False
    if name in KEY_WORDS:
        return True
    words = [word.lower() for word in KEY_SPLIT.split(name)]
    return bool(KEY_WORDS.intersection(words)) or any(
        left in ('api', 'access', 'private') and right == 'key' for left, right in zip(words, words[1:]))


def literal_value(key, value, quoted):
    if len(value) < 12 or PLACEHOLDER.fullmatch(value):
        return False
    if value.startswith(('/', './')) or value.isnumeric():
        return False
    if key[1].lower().endswith('url') and value.startswith(('https://', 'http://')):
        return False
    if quoted:
        return True
    if '(' in value or '[' in value:
        return False
    # Makefile assignments and URL parameters contain literal strings.
    if key[2] in ('?=', '+=') or key.string[key.start()-1:key.start()] in ('?', '&'):
        return True
    return not all(part.isidentifier() for part in value.split('.'))


# Cheap, query-independent gates. Only run the structured parsers on lines
# containing a possible key word, header, URL login or token prefix.
TOKEN_START = re.compile(r'sk-|gh[pousr]_|github_pat_|glpat-|xox[abposr]-|hf_|AKIA|ASIA|AIza|eyJ')
KEY_START = re.compile('secret|passw|pwd|token|key|auth|credential')


def mask_tokens(line):
    parts, offset, checked = [], 0, 0
    for match in TOKEN.finditer(line):
        if match.start() < offset:
            continue
        end = match.end()
        if match.lastgroup == 'jwt':
            # Nested eyJ prefixes in the same base64url run share its end.
            # Check the suffix once, still allowing other token types inside.
            if end <= checked:
                continue
            checked = JWT_RUN.match(line, end).end()
            tail = JWT_TAIL.match(line, checked) if checked - end >= 8 else None
            if not tail:
                continue
            end = tail.end()
        parts.extend((line[offset:match.start()], MASK))
        offset = end
    return ''.join(parts) + line[offset:]


class ValueScanner:
    """Return VALUE group spans for increasing assignment ends on one line."""

    def __init__(self, line):
        self.line = line
        self.run_start = self.run_end = 0
        self.no_close = set()
        self.quote_failed = set()

    def match(self, pos):
        line = self.line
        if pos == len(line):
            return None
        head = line[pos]
        if head in ('"', "'"):
            # A later value-start quote follows an operator or whitespace.
            # It cannot be escaped, so it would have closed a failed scan.
            if head in self.quote_failed:
                return None
            match = VALUE.match(line, pos)
            if not match:
                self.quote_failed.add(head)
                return None
            return (*match.span(match.lastindex), True)
        if head == '\\' and line[pos+1:pos+2] in ('"', "'"):
            # Even inside an unquoted run, try the escaped pair first.
            # Failure rules out any later backslash + same quote on this line.
            quote = line[pos+1]
            if quote not in self.no_close:
                match = VALUE.match(line, pos)
                if match.lastindex == 2:
                    return (*match.span(2), True)
                self.no_close.add(quote)
            return pos, pos+1, False
        if not self.run_start <= pos < self.run_end:
            match = VALUE.match(line, pos)
            if not match:
                return None
            self.run_start, self.run_end = match.span(5)
            self.last_expr = max(line.rfind('(', pos, self.run_end), line.rfind('[', pos, self.run_end))
            self.placeholder = None
        return pos, self.run_end, False

    def literal(self, key, start, end, quoted):
        line = self.line
        if end - start < 12:
            return False
        if quoted:
            return literal_value(key, line[start:end], True)
        # Avoid copying or rescanning rejected suffixes. Numbers and dotted
        # identifiers contain no assignment operator, so cannot overlap keys.
        if start <= self.last_expr or line.startswith(('/', './'), start):
            return False
        if line.startswith(('http://', 'https://'), start) and key[1].lower().endswith('url'):
            return False
        if line[start:start+5].lower() in ('your_', 'your-'):
            return False
        # Once <...> or ${...} matched, any later suffix in the same run
        # with the same opener shares its only closing delimiter.
        if self.placeholder and line.startswith(self.placeholder, start):
            return False
        if line.startswith(('<', '${'), start) and PLACEHOLDER.fullmatch(line, start, end):
            self.placeholder = '<' if line[start] == '<' else '${'
            return False
        return literal_value(key, line[start:end], False)


def redact(line):
    if ':' in line or '=' in line:
        lower = line.lower()
    else:
        lower = ''
    if 'authorization' in lower:
        line = HEADER.sub(r'\1' + MASK, line)
    if '://' in line:
        line = URL_LOGIN.sub(r'\1' + MASK, line)
    if lower and KEY_START.search(lower):
        parts, offset = [], 0
        scanner = ValueScanner(line)
        examined = 0
        for key in ASSIGNMENT.finditer(line):
            if key.start() < offset or not sensitive_key(key[1]):
                continue
            # Defence in depth. Only count examined keys, never hidden lengths.
            examined += 1
            if examined > 50000:
                parts.extend((line[offset:key.end()], MASK))
                offset = len(line)
                break
            span = scanner.match(key.end())
            if not span or not scanner.literal(key, *span):
                continue
            start, end, _ = span
            parts.extend((line[offset:start], MASK))
            offset = end
        line = ''.join(parts) + line[offset:]
    return mask_tokens(line) if TOKEN_START.search(line) else line


def hit_window(clean, start, end):
    # Reserve one character for each cut. Only clean offsets affect clipping.
    width = max(HIT_LIMIT - 2, end - start)
    left = max(0, min((start + end - width) // 2, len(clean) - width))
    right = left + width
    return ('…' if left else '') + clean[left:right] + ('…' if right < len(clean) else '')


def visible_hit(line, query, insensitive):
    clean = redact(line)
    needle = query.casefold() if insensitive else query
    offset = 0
    for segment in clean.split(MASK):
        text = segment.casefold() if insensitive else segment
        start = text.find(needle)
        if start >= 0:
            if len(clean) <= HIT_LIMIT:
                return clean
            end = start + len(needle)
            if len(text) != len(segment):
                # A fold may expand one character into several (ß -> ss).
                # Map both boundaries without allocating a per-character table.
                folded_start, folded_end = start, end
                pos = 0
                for i, char in enumerate(segment):
                    following = pos + len(char.casefold())
                    if pos <= folded_start < following:
                        start = i
                    if following >= folded_end:
                        end = i + 1
                        break
                    pos = following
            return hit_window(clean, offset + start, offset + end)
        offset += len(segment) + len(MASK)
    return None


def git_lines(text):
    lines = text.split('\n')
    if not lines[-1]:
        lines.pop()
    return [line.removesuffix('\r') for line in lines]


def add_pruned(result, entries, prefix):
    for entry in entries:
        if len(result) >= 20:
            break
        path = entry['path']
        if path.startswith(prefix) or prefix.startswith(path + '/'):
            result.append(entry)


def mask_pem(lines):
    # Scan from the beginning even for a page starting halfway through a key.
    inside = False
    for index, line in enumerate(lines):
        if inside or PEM.search(line):
            inside = '-----END' not in line
            lines[index] = MASK
    return lines


def nfc(value):
    return unicodedata.normalize('NFC', value)


def denied(name):
    name = nfc(name)
    return (not name or not name.isprintable() or name.startswith('.') or
            name.lower() in {'wandb', 'node_modules', '__pycache__', 'venv'})


def excluded(path, patterns):
    if not patterns:
        return False
    parts = nfc(path).lower().split('/')
    return any(fnmatch.fnmatchcase('/'.join(parts[:i]), pattern)
               for i in range(1, len(parts)+1) for pattern in patterns)


def sensitive_name(name):
    words = re.split(r'[\W_]+', name)
    return any(word in WORDS for word in words) or any(
        a in ('api', 'private') and b == 'key' for a, b in zip(words, words[1:]))


def permitted(path, patterns):
    lower = nfc(path).lower()
    parts = lower.split('/')
    if any(denied(p) for p in parts) or excluded(lower, patterns):
        return False
    name = parts[-1]
    if name == 'example.env' or name.endswith(('.env.example', '.env.sample')):
        return True
    if name in {'netrc', '_netrc', 'pgpass', 'npmrc', 'pypirc'} or parts[-2:] == ['docker', 'config.json']:
        return False
    if any(fnmatch.fnmatchcase(name, pat) for pat in KEYS):
        return False
    if name == 'config' and len(parts) > 1 and ('kube' in parts[-2] or 'k8s' in parts[-2]):
        return False
    return os.path.splitext(name)[1] in SOURCE or not any(sensitive_name(p) for p in parts)


def number(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError()
    return value


class BudgetExpired(Exception):
    pass


def remaining(deadline):
    rest = deadline - time.monotonic()
    if rest <= 0:
        raise BudgetExpired()
    return rest


def git(repo, meta, *args):
    return ['git', '--git-dir=' + str(meta), '--work-tree=' + str(repo), '-C', str(repo),
            '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
            '-c', 'log.showSignature=false', *args]


def environment(repo):
    return dict(ENV, GIT_CEILING_DIRECTORIES=str(repo.parent))


def run(repo, meta, *args, deadline):
    return subprocess.run(git(repo, meta, *args), env=environment(repo), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
                          timeout=remaining(deadline)).stdout.decode('utf-8', 'replace')


def pointer(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
        raise ValueError()
    return path.read_text(encoding='utf-8').strip()


class Reader:
    def __init__(self, root, exclude=(), deny=(), cache_ttl=120, search_budget=10):
        self.root = Path(root)
        if self.root.resolve(strict=True) != self.root or not self.root.is_dir():
            raise ValueError('expected canonical absolute root directory')
        self.exclude = {nfc(name) for name in exclude}
        self.deny = [nfc(pattern).lower().rstrip('/') for pattern in deny]
        self.cache_ttl = cache_ttl
        self.search_budget = search_budget
        self.cache = {}

    def metadata(self, path):
        target = Path(os.path.abspath(path))
        if self.root not in target.parents or not target.is_dir() or target.resolve(strict=True) != target:
            raise ValueError()
        return target

    def repo_allowed(self, repo):
        """Return the pinned gitdir, including for a linked worktree."""
        try:
            self.metadata(repo)
            meta = repo / '.git'
            if meta.is_file():
                link = pointer(meta)
                if not link.startswith('gitdir: '):
                    return None
                meta = repo / link[8:]
            meta = self.metadata(meta)
            if not stat.S_ISREG((meta / 'HEAD').lstat().st_mode):
                return None
            common = meta / 'commondir'
            shared = self.metadata(meta / pointer(common)) if os.path.lexists(common) else meta
            for name in ('objects', 'refs'):
                self.metadata(shared / name)
            return meta
        except (OSError, ValueError, RuntimeError):
            return None

    def units(self, prefix):
        entries = {}
        with os.scandir(self.root) as scan:
            for entry in scan:
                name = entry.name
                if (nfc(name) in self.exclude or denied(name) or excluded(name, self.deny) or
                        not (name.startswith(prefix) or prefix.startswith(name + '/'))):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    folder = self.root / name
                    # A broken Git marker must never expose untracked files.
                    repo = self.repo_allowed(folder) or os.path.lexists(folder / '.git')
                    entries[name] = 'repo' if repo else 'dir'
                elif entry.is_file(follow_symlinks=False) and permitted(name, self.deny):
                    entries[name] = 'file'
        return dict(sorted(entries.items()))

    def walk(self, folder):
        files, pruned = set(), []
        visited = 0

        def prune(path, reason):
            pruned.append(dict(path=Path(path).relative_to(self.root).as_posix(), reason=reason))

        def visit(path, depth):
            nonlocal visited
            with os.scandir(path) as entries:
                for entry in entries:
                    if visited >= WALK_LIMIT:
                        prune(path, 'entry_limit')
                        return True
                    visited += 1
                    if denied(entry.name):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if self.deny and excluded(Path(entry.path).relative_to(self.root).as_posix(), self.deny):
                            continue
                        if os.path.lexists(os.path.join(entry.path, '.git')):
                            prune(entry.path, 'nested_repo')
                        elif depth >= WALK_DEPTH:
                            prune(entry.path, 'depth_limit')
                        elif visit(entry.path, depth + 1):
                            return True
                    elif entry.is_file(follow_symlinks=False):
                        name = Path(entry.path).relative_to(self.root).as_posix()
                        if permitted(name, self.deny):
                            files.add(name)
            return False

        visit(folder, 1)
        return files, pruned

    def index(self, name, kind, deadline):
        folder = self.root / name
        meta = self.repo_allowed(folder) if kind == 'repo' else None
        cached = self.cache.get(name)
        if cached and cached[:2] == (kind, meta) and time.monotonic() - cached[2] < self.cache_ttl:
            return cached[3]
        remaining(deadline)
        files, pruned = set(), []
        if kind == 'repo':
            if not meta:
                raise OSError('unavailable repository metadata')
            top = run(folder, meta, 'rev-parse', '--show-toplevel', deadline=deadline).rstrip('\n')
            if top != str(folder):
                raise OSError('repository root mismatch')
            tracked = run(folder, meta, 'ls-files', '--stage', '-z', deadline=deadline)
            for entry in tracked.split('\0'):
                if not entry:
                    continue
                attrs, rel = entry.split('\t', 1)
                if attrs.split()[0] not in ('100644', '100755'):
                    continue  # no gitlinks or symlinks
                path = name + '/' + rel
                if permitted(path, self.deny):
                    if len(files) == REPO_LIMIT:
                        pruned.append(dict(path=name, reason='repo_limit'))
                        break
                    files.add(path)
        elif kind == 'file':
            files.add(name)
        else:
            files, pruned = self.walk(folder)
        result = files, pruned, meta
        self.cache[name] = kind, meta, time.monotonic(), result
        return result

    def list_files(self, prefix='', limit=200):
        limit = number(limit, 1000)
        units = self.units(prefix)
        if not prefix:
            overview = [dict(name=name, kind=kind) for name, kind in units.items()]
            return dict(units=overview[:limit], total=len(overview), truncated=len(overview) > limit, pruned=[])
        paths, pruned = [], []
        for name, kind in units.items():
            try:
                files, capped, _ = self.index(name, kind, time.monotonic() + 15)
            except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, BudgetExpired):
                add_pruned(pruned, [dict(path=name, reason='index_error')], prefix)
                continue
            paths.extend(p for p in files if p.startswith(prefix))
            add_pruned(pruned, capped, prefix)
        return dict(paths=sorted(paths)[:limit], total=len(paths),
                    truncated=bool(pruned) or len(paths) > limit, pruned=pruned)

    def lines(self, path, needle=None, insensitive=False):
        # Call only for exact index members. Never follow a replaced component.
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in path.split('/'):
                if denied(part):
                    raise ValueError()
                parent = fd
                fd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                # The finally block now owns the child even if closing the parent fails.
                os.close(parent)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SIZE:
                raise ValueError()
            with os.fdopen(fd, 'rb', closefd=False) as f:
                raw = f.read(MAX_SIZE + 1)
        finally:
            os.close(fd)
        if len(raw) > MAX_SIZE or b'\x00' in raw[:8192]:
            raise ValueError()
        # Every visible segment is a raw substring. Skip misses before
        # splitting, but keep the whole file for PEM state on candidate hits.
        if isinstance(needle, bytes) and needle not in raw:
            return []
        text = raw.decode('utf-8', 'replace')
        if isinstance(needle, str) and needle not in (text.casefold() if insensitive else text):
            return []
        lines = git_lines(text)
        return mask_pem(lines) if b'-----BEGIN' in raw else lines

    def read_file(self, path, start_line=1, max_lines=400):
        first = number(start_line, MAX_SIZE + 1) - 1
        end = first + number(max_lines, MAX_SIZE)
        unit = path.split('/', 1)[0]
        kind = self.units(path).get(unit)
        if not kind or path not in self.index(unit, kind, time.monotonic()+15)[0]:
            raise ValueError()
        try:
            lines = self.lines(path)
        except OSError:
            raise ValueError() from None
        header = f'{path} ({len(lines)} lines)\n'
        body = '\n'.join(f'{i}: {redact(line)}' for i, line in enumerate(lines[first:min(end, first+16384)], first+1))
        return (header + body).encode()[:65536].decode('utf-8', 'ignore')

    def search(self, query, path_prefix='', case_insensitive=False, max_results=50):
        limit = number(max_results, 200)
        if (type(query) is not str or not 1 <= len(query) <= 200 or any(c in query for c in '\0\r\n')
                or type(case_insensitive) is not bool or type(path_prefix) is not str):
            raise ValueError()
        needle = query.casefold() if case_insensitive else query
        # A replacement character can also be produced by invalid UTF-8.
        file_needle = needle if case_insensitive or '\ufffd' in needle else needle.encode('utf-8')
        deadline = time.monotonic() + self.search_budget
        units = self.units(path_prefix)
        pending = list(units)
        hits, truncated = [], False
        pruned, failed = [], []
        try:
            remaining(deadline)
            for name, kind in units.items():
                remaining(deadline)
                try:
                    files, capped, _ = self.index(name, kind, deadline)
                except (OSError, subprocess.CalledProcessError):
                    failed.append(dict(unit=name, reason='index_error'))
                    truncated = True
                    pending.pop(0)
                    continue
                remaining(deadline)
                add_pruned(pruned, capped, path_prefix)
                # Only Python sees the query. Even fixed-string Git matchers
                # can interpret parts of it as regex on unfiltered files.
                for path in sorted(files):
                    if not path.startswith(path_prefix):
                        continue
                    remaining(deadline)
                    try:
                        lines = self.lines(path, file_needle, case_insensitive)
                    except (ValueError, OSError):
                        continue
                    remaining(deadline)
                    for n, line in enumerate(lines, 1):
                        if n % 4096 == 0:
                            remaining(deadline)
                        if needle not in (line.casefold() if case_insensitive else line):
                            continue
                        hit = visible_hit(line, query, case_insensitive)
                        if hit is not None:
                            hits.append(f'{path}:{n}: {hit}')
                            if len(hits) >= limit:
                                break
                    if len(hits) >= limit:
                        break
                if len(hits) >= limit:
                    truncated = True
                    break
                pending.pop(0)
        except (BudgetExpired, subprocess.TimeoutExpired):
            truncated = True
        return dict(hits=hits, truncated=truncated or bool(pruned), unsearched=failed + pending, pruned=pruned)

    def recent_commits(self, repo, limit=20):
        if self.units(repo).get(repo) != 'repo':
            raise ValueError()
        deadline = time.monotonic() + 15
        try:
            meta = self.index(repo, 'repo', deadline)[2]
        except OSError:
            raise ValueError('unavailable repository') from None
        if not meta:
            raise ValueError()
        log = run(self.root / repo, meta, 'log', '--no-color', '--date=short', '--format=%h %ad %s',
                   '-n', str(number(limit, 50)), deadline=deadline)
        return '\n'.join(redact(line) for line in mask_pem(git_lines(log)))[:65536]


TOOLS = {
    'list_files': ('List top-level units, or files under a root-relative prefix', [], {'prefix': 'string', 'limit': 'integer'}),
    'read_file': ('Read numbered lines with pattern-based redaction. Rotate any real key found.', ['path'],
                  {'path': 'string', 'start_line': 'integer', 'max_lines': 'integer'}),
    'search': ('Use literal substring search over redacted text. Matches cannot cross masks. Regex could reveal secrets through hits, errors or timing.', ['query'],
               {'query': 'string', 'path_prefix': 'string', 'case_insensitive': 'boolean', 'max_results': 'integer'}),
    'recent_commits': ('List recent commits for a root-relative repository', ['repo'],
                       {'repo': 'string', 'limit': 'integer'}),
}


def respond(reader, request):
    if 'id' not in request:
        return None
    reply = dict(jsonrpc='2.0', id=request['id'])
    method, params = request.get('method'), request.get('params', {})
    if method == 'initialize':
        result = dict(protocolVersion=params['protocolVersion'], capabilities={'tools': {}},
                      serverInfo={'name': 'project', 'version': '1.0'})
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        result = {'tools': [dict(name=name, description=desc, inputSchema=dict(
            type='object', required=required, additionalProperties=False,
            properties={k: {'type': t} for k, t in fields.items()}))
            for name, (desc, required, fields) in TOOLS.items()]}
    elif method == 'tools/call':
        try:
            name = params['name']
            if name not in TOOLS:
                raise ValueError()
            value = getattr(reader, name)(**params.get('arguments', {}))
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            error = False
        except Exception:
            text, error = 'Invalid request, denied path or unavailable data.', True
        result = dict(content=[dict(type='text', text=text.replace('@', '＠'))], isError=error)
    else:
        return dict(reply, error=dict(code=-32601, message='Method not found'))
    return dict(reply, result=result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--exclude', action='append')
    parser.add_argument('--deny', action='append', default=[])
    parser.add_argument('--cache-ttl', type=int, default=120)
    parser.add_argument('--search-budget', type=int, metavar='SECONDS', default=10,
                        help='time limit per search in seconds (1 to 120, default 10)')
    args = parser.parse_args()
    if not 1 <= args.search_budget <= 120:
        parser.error('--search-budget must be an integer from 1 to 120')
    exclude = args.exclude or []
    reader = Reader(args.root, exclude, args.deny, args.cache_ttl, search_budget=args.search_budget)
    for line in sys.stdin:
        try:
            response = respond(reader, json.loads(line))
        except Exception:
            response = dict(jsonrpc='2.0', id=None, error=dict(code=-32600, message='Invalid request'))
        if response is not None:
            print(json.dumps(response), flush=True)
