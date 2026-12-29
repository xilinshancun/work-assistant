"""Shared request artifacts and the inbound host contract."""
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import tempfile
from typing import Optional, Protocol

from ..util import strict_json, digest, outbound_guard

MAX_RESULT = 256 * 1024  # Up to 20,000 characters, including JSON surrogate pairs.


class ProtocolError(ValueError):
    pass


class QueryError(ProtocolError):
    """A failed read-only CLI query, safe to observe again without new actions."""


class QueryTimeout(QueryError):
    """The query got no answer in time. This says nothing about the task."""


def private_write(path, raw, *, replace=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink(): raise ProtocolError('private artifact directory cannot be a symlink')
    if replace:
        # Replaceable projections and draft artifacts only, never frozen sends.
        fd, name = tempfile.mkstemp(dir=str(path.parent))
        try:
            with os.fdopen(fd,'wb') as out:
                os.fchmod(out.fileno(),0o600)
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
            os.replace(name,path)
        finally:
            Path(name).unlink(missing_ok=True)
        return
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if path.is_symlink() or not path.is_file() or path.read_bytes()!=raw or stat.S_IMODE(path.stat().st_mode)!=0o600:
            raise ProtocolError('private artifact changed; inspect before continuing')
        return
    with os.fdopen(fd,'wb') as out:
        os.fchmod(out.fileno(),0o600);out.write(raw);out.flush();os.fsync(out.fileno())


def read_result(path,key,nonce):
    flags=os.O_RDONLY|os.O_NONBLOCK|getattr(os,'O_NOFOLLOW',0)
    with os.fdopen(os.open(str(path),flags),'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):raise ProtocolError('result must be a regular file')
        raw=source.read(MAX_RESULT+1)
    if len(raw)>MAX_RESULT:raise ProtocolError('result artifact exceeds bound')
    try:value=strict_json(raw.decode('utf-8'))
    except (ValueError,UnicodeError):raise ProtocolError('invalid result JSON artifact') from None
    if (type(value) is not dict or set(value)!={'schema','key','nonce','outcome','answer'} or
            value['schema']!='wa.inbound.result.v1' or value['key']!=key or value['nonce']!=nonce or
            value['outcome'] not in {'answered','needs_user'} or type(value['answer']) is not str or
            not value['answer'].strip() or len(value['answer'])>20000):
        raise ProtocolError('result artifact does not match authorized schema/event')
    outbound_guard(value['answer'])
    return value,digest(raw)


class NotStarted(ProtocolError):
    """A precondition failed or the OS proved the operation never started."""


class Unknown(ProtocolError):
    """A mutation may have happened. Only read-only reconciliation is safe."""


class Ambiguous(ProtocolError):
    """Several candidates match. Only a person can choose one."""


@dataclass(frozen=True)
class DayRef:
    id: str
    folder: Path


@dataclass(frozen=True)
class TaskRef:
    id: str
    cwd: str

    @classmethod
    def from_record(cls, data):
        # Old records point at individual worktrees. Never derive cwd from today's settings.
        return cls(data['agent_id'], data['cwd'])


def task_dir(day, key):
    return day.folder / 'tasks' / key[8:16]


class Host(Protocol):
    """Reads fail with QueryTimeout (no answer), QueryError (transient) or
    ProtocolError (invalid). inspect and tool_logs also run in the message loop.
    Mutations raise NotStarted before launch, Unknown after ambiguous effects.
    A host without deep tasks returns None from ensure_day. Quick lookups and
    listings run in the message loop and must fail within seconds. ensure_day also
    runs in the background worker, on that thread's own store. Both callers share
    one journal row and lock, and Busy means the other one is still working.
    """
    def validate(self) -> None: ...
    def ensure_day(self, day: str, folder: Path) -> Optional[DayRef]: ...
    def day_recorded(self, folder: Path) -> bool: ...
    def cancel_with(self, event) -> None: ...
    def start_task(self, day_ref: DayRef, title: str, prompt_file: Path, labels: dict,
                   model: str = None, thinking: str = None) -> TaskRef: ...
    def send(self, task: TaskRef, text: str) -> None: ...
    def lookup(self, key: str, cwd: str, quick: bool = False) -> list: ...
    def inspect(self, task: TaskRef) -> dict: ...
    def tool_logs(self, task: TaskRef, offset: int) -> str: ...
    def stop(self, task: TaskRef) -> None: ...
