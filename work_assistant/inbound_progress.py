"""Bounded, display-only progress observations. Never persist tool arguments."""
import os
import re
import stat

from .util import strict_json


LABELS = {
    'read': '查看文件', 'search': '搜索资料', 'records': '查看记录',
    'command': '运行命令', 'edit': '修改文件', 'web': '查资料',
    'delegate': '分派子任务', 'plan': '整理计划', 'other': '使用工具',
}
GUEST_KINDS = {
    'mcp__project__list_files': 'read', 'mcp__project__read_file': 'read',
    'mcp__project__search': 'search', 'mcp__project__recent_commits': 'records',
}
OWNER_KINDS = {
    category: kind for kind, categories in {
        'read': 'read view open cat list ls',
        'command': 'shell bash terminal exec command run',
        'edit': 'edit write patch create replace multiedit applypatch',
        'search': 'search grep glob find',
        'web': 'web websearch webfetch fetch browse',
        'delegate': 'task agent delegate spawn',
        'plan': 'todo todowrite plan',
    }.items() for category in categories.split()
}
READ_LIMIT = 1024 * 1024
STDOUT_LIMIT = 32 * READ_LIMIT


def add(groups, kind):
    if groups and groups[-1][0] == kind:
        groups[-1][1] += 1
    else:
        groups.append([kind, 1])
        del groups[:-4]


def owner_steps(output):
    groups = []
    shell = None
    for line in output.splitlines()[-40:]:
        match = re.fullmatch(r'\[([A-Za-z][A-Za-z _-]{0,30})\]\s?(.*)', line)
        if not match:
            shell = None
            continue
        category = match[1].lower()
        if category != 'terminal' or shell != match[2]:
            add(groups, OWNER_KINDS.get(category, 'other'))
        shell = match[2] if category == 'shell' else None
    return groups


def guest_steps(path, offset, previous):
    """Parse complete stream lines only, without following stdout links."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags), 'rb', buffering=0) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not offset < info.st_size <= STDOUT_LIMIT:
            return previous, offset
        # Look back one byte to recognize a line longer than one read.
        # Skip its tail through the next newline, even if the tail is valid JSON.
        start = max(0, offset - 1)
        stream.seek(start)
        raw = stream.read(READ_LIMIT)
    begin = raw.find(b'\n') + 1 if offset else 0
    complete = raw.rfind(b'\n') + 1
    if complete <= begin:
        # A skipped tail can end just before the next line crosses the window.
        if begin > offset - start:
            return previous, start + begin
        if len(raw) == READ_LIMIT:
            return previous, start + len(raw)
        return previous, max(offset, start + complete)
    groups = [list(group) for group in previous]
    for line in raw[begin:complete].split(b'\n'):
        if not line:
            continue
        try:
            row = strict_json(line.decode())
        except (ValueError, RecursionError):
            continue
        if type(row) is not dict or row.get('type') != 'assistant':
            continue
        message = row.get('message')
        content = message.get('content') if type(message) is dict else None
        if type(content) is not list:
            continue
        for item in content:
            if type(item) is dict and item.get('type') == 'tool_use' and type(item.get('name')) is str:
                add(groups, GUEST_KINDS.get(item['name'], 'other'))
    return groups, start + complete


def body(groups):
    if not groups:
        return '收到，正在处理。'
    rows = ['• ' + LABELS[kind] + (f' ×{count}' if count > 1 else '') for kind, count in groups]
    return '\n'.join(rows) + '…'
