"""Create today's Paseo workspace apart from message handling.

The listener owns one worker thread. It reads the ledger folder, opens its own
Store and host for each attempt, and shares the host's intent row and lock with
deep tasks. Nothing in the message loop waits for it.
"""
from datetime import datetime
from threading import Event, Thread
from time import monotonic
from zoneinfo import ZoneInfo

from .store import Store
from .util import digest, now

TICK_S = 1
STOP_S = 3
BACKOFF = (10, 30, 130, 300, 900, 1800)  # The last delay repeats.
MAX_ATTEMPTS = 20  # Per day, counted in the journal, so restarts do not add more.


class DayWorker:
    def __init__(self, engine, factory):
        zone = engine.settings.get('timezone')
        self.zone = ZoneInfo(zone) if zone else None
        self.root, self.history = engine.store.root, engine.ledger.root
        self.conf, self.bot, self.factory = engine.conf, engine.bot_id, factory
        self.clock = monotonic
        self.day, self.done, self.due = None, False, 0
        self.stopping = Event()
        self.thread = Thread(target=self._run, name='inbound-day', daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        """Kill a running Paseo command and wait briefly. An unfinished creation stays unresolved."""
        self.stopping.set()
        if self.thread.ident is not None:
            self.thread.join(timeout=STOP_S)

    def _run(self):
        while not self.stopping.wait(TICK_S):
            try:
                self.step()
            except Exception:
                # For example a full disk or a locked journal. Messages must go on.
                self.due = self.clock() + BACKOFF[1]

    def step(self):
        """Make at most one attempt, only for today and only once today has a ledger record."""
        day = datetime.now(self.zone).date().isoformat()
        if day != self.day:
            self.day, self.done, self.due = day, False, 0
        folder = self.history / day
        if self.done or self.clock() < self.due or not (folder / 'index.json').is_file():
            return
        db = Store(self.root)
        try:
            self._attempt(db, day, folder)
        finally:
            db.close()

    def _attempt(self, db, day, folder):
        host = self.factory(db, self.conf, bot_id=self.bot).host
        if host.day_recorded(folder):
            self.done = True
            return
        key = 'inbound_day_attempts_' + digest(str(folder))
        exists = db.db.execute('SELECT 1 FROM records WHERE id=?', (key,)).fetchone()
        used = db.get(key)['data']['attempts'] if exists else 0
        if used >= MAX_ATTEMPTS:
            self.done = True
            return
        data = dict(day=day, folder=str(folder), attempts=used + 1, at=now(), result='started')
        if exists:
            db.update_record(key, data)
        else:
            db.record('inbound_day_attempts', data, ident=key)
        host.cancel_with(self.stopping)
        try:
            host.ensure_day(day, folder)
        except Exception as exc:
            self.due = self.clock() + BACKOFF[min(used, len(BACKOFF) - 1)]
            db.update_record(key, dict(data, result=type(exc).__name__))
        else:
            self.done = True
            db.update_record(key, dict(data, result='ready'))
