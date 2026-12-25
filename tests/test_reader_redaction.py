"""Synthetic redaction comparisons and growth checks. Never read a real project."""
import random
import re
import statistics
import time
import unittest

from work_assistant import project_reader as wr


# Keep the earlier matching semantics as an independent, slow test oracle.
OLD_ASSIGNMENT = re.compile(
    r'''(?<![\w.-])([\w.-]+)(?:\\?["'])?\]?\s*'''
    r'''(?::\s*[\w.]+(?:\[[^\]]*\])?\s*(?==))?(=>|:=|\?=|\+=|=|:)\s*''')
OLD_VALUE = re.compile(r'''\\(["'])(.*?)\\\1|"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'|([^\s,;"'&]+)''')
OLD_TOKEN = re.compile(
    r'(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|'
    r'glpat-[A-Za-z0-9_-]{16,}|xox[abposr]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{20,}|'
    r'(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|'
    r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})')


def reference(line):
    line = wr.HEADER.sub(r'\1' + wr.MASK, line)
    line = wr.URL_LOGIN.sub(r'\1' + wr.MASK, line)
    parts, offset = [], 0
    for key in OLD_ASSIGNMENT.finditer(line):
        if key.start() < offset or not wr.sensitive_key(key[1]):
            continue
        match = OLD_VALUE.match(line, key.end())
        if match and wr.literal_value(key, match[match.lastindex], match.lastindex != 5):
            start, end = match.span(match.lastindex)
            parts.extend((line[offset:start], wr.MASK))
            offset = end
    return OLD_TOKEN.sub(wr.MASK, ''.join(parts) + line[offset:])


def token_lines(count=200000, seed=15901):
    rng = random.Random(seed)
    atoms = ['eyJ', 'eyJ_', '.', '-', '_', 'a', ' ', '!', 'sk-', 'ghp_', 'github_pat_', 'glpat-', 'xoxb-',
             'hf_', 'AKIA', 'ASIA', 'AIza', 'Q'*8, 'R'*16, 'x'*35, 'eyJ' + 'a'*9 + '.' + 'b'*8 + '.' + 'c'*10]
    for _ in range(count):
        yield ''.join(rng.choices(atoms, k=rng.randint(1, 14)))


def grammar_lines(count=50000, seed=15902):
    rng = random.Random(seed)
    keys = ['token', 'foo', 'api_key', 'auth', 'password', 'userToken', 'secret_url', 'pwd', 'x.y', 'credential']
    operators = ['=', ':', '?=', '+=', '=>', ':=', '":', r'\":', ': Optional[str] = ', ': Literal["[x"] = ']
    quotes = ['"', "'", r'\"', r"\'", '', '']
    values = ['a'*15, '/a?token=abcdefgh12345678&x=1', '3'*16, 'config.field', 'your_token=abcdef12345',
              'https://user:samplepass@host', 'Authorization: Bearer sample1234', 'sk-'+'K'*18,
              'token=('*16, 'token:/'*32, '${placeholder}', '<placeholder>', 'token=/', '', '()']
    for _ in range(count):
        parts = []
        for _ in range(rng.randint(1, 5)):
            q = rng.choice(quotes)
            parts.append(rng.choice(keys) + rng.choice(operators) + q + rng.choice(values) +
                         (q if rng.randrange(2) else rng.choice(quotes)) + rng.choice([' ', '&', '', ',', ';']))
        yield ''.join(parts)


# Absolute CPU seconds per call only catch catastrophic backtracking. Linear
# redaction of 2 MiB takes about 2-3 s on GitHub's Intel macOS runners.
MAX_CPU_S = 10.0
# The quadratic guard is relative. The input grows 16x from 128 KiB to 2 MiB,
# so linear work grows about 16x and quadratic work about 256x. A 40x limit
# sits between them with room for timing noise on shared runners.
MAX_SPAN_GROWTH = 40.0

SHAPES = ['token:/', 'password=/', '"token":"', r'\"token\":\"', 'token=(', 'a:', 'k: a[', 'token: a[',
          'k: a[[', 'eyJ_', '-----BEGIN A ']


def sample(unit, size):
    suffix = ' token=sk-' + 'Z'*24
    return (unit * (size // len(unit) + 1))[:size-len(suffix)] + suffix


class RedactionTests(unittest.TestCase):
    def test_hidden_lengths(self):
        for size in list(range(1, 100)) + [256, 4096]:
            line = ' '.join('token_%d="%s"' % (i, 'v'*size) for i in range(30)) + ' note=public_marker_text'
            self.assertEqual(wr.redact(line), reference(line), size)

    def test_key_count_limit(self):
        unit = 'token=/ '
        prefix = unit * 50000
        self.assertEqual(wr.redact(prefix), prefix)
        self.assertEqual(wr.redact(prefix + unit + 'end'), prefix + 'token=' + wr.MASK)
        self.assertEqual(wr.redact('url=/a?token=abcdefgh12345678&x=1'), 'url=/a?token=[REDACTED]&x=1')

    def test_value_positions(self):
        for line in grammar_lines(6000, seed=78):
            scanner = wr.ValueScanner(line)
            for key in wr.ASSIGNMENT.finditer(line):
                pos = key.end()
                actual = scanner.match(pos)
                for pattern in (OLD_VALUE, wr.VALUE):
                    match = pattern.match(line, pos)
                    expected = (*match.span(match.lastindex), match.lastindex != 5) if match else None
                    self.assertEqual(actual, expected, (line, pos))

    def test_overlapping_rejected_values(self):
        for unit in ('token:/', 'password=/', 'token=(', 'token=your_', 'token=<', 'token=${',
                     'secret_url=https://', 'token=1234/', 'token=[', 'token=abc.'):
            for end in ('token=abcdefghijklmnop!', '>', '}'):
                line = unit*80 + end
                self.assertEqual(wr.redact(line), reference(line))

    def test_grammar(self):
        for i, line in enumerate(grammar_lines()):
            self.assertEqual(wr.redact(line), reference(line), i)

    def test_tokens(self):
        for i, line in enumerate(token_lines()):
            self.assertEqual(wr.redact(line), OLD_TOKEN.sub(wr.MASK, line), i)

    def test_annotation(self):
        for key in ('password: Literal["[a"]', 'api_key: Annotated[str, "["]', 'token: Foo[[x]'):
            self.assertEqual(wr.redact(key + ' = "abcdefghijklmnop"'), key + ' = "[REDACTED]"')

    def test_pem(self):
        for prefix in ('RSA ', 'EC ', 'DSA ', 'OPENSSH ', 'ENCRYPTED ', 'PGP ', 'X9-42 ', ''):
            kind = prefix + 'PRIVATE KEY' + (' BLOCK' if prefix == 'PGP ' else '')
            lines = ['-----BEGIN ' + kind + '-----', 'body', '-----END ' + kind + '-----', 'after']
            self.assertEqual(wr.mask_pem(lines), [wr.MASK]*3 + ['after'])
        self.assertIsNone(wr.PEM.search('-----BEGIN ' + 'A '*9 + 'PRIVATE KEY-----'))

    def check_cost(self, unit, operation):
        times = []
        for size in (128*1024, 2**20, 2**21):
            line = sample(unit, size)
            samples = []
            for _ in range(3):
                start = time.process_time()
                operation(line)
                samples.append(time.process_time() - start)
            times.append(statistics.median(samples))
            self.assertLess(times[-1], MAX_CPU_S, (unit, times))
        self.assertLessEqual(times[-1], times[0] * MAX_SPAN_GROWTH, (unit, times))

    def test_pem_cost(self):
        self.check_cost('-----BEGIN A ', lambda line: wr.mask_pem([line]))

    def test_jwt_cost(self):
        self.check_cost('eyJ_', wr.redact)

    def test_annotation_cost(self):
        self.check_cost('k: a[', wr.redact)

    def test_assignment_cost(self):
        for unit in SHAPES + [''.join(SHAPES)]:
            if unit not in ('k: a[', 'eyJ_'):
                with self.subTest(unit=unit):
                    self.check_cost(unit, wr.redact)
