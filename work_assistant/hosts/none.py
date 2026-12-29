"""Ledger-only operation."""
from .base import NotStarted


class NoHost:
    def validate(self):
        pass

    def ensure_day(self, day, folder):
        return None

    def day_recorded(self, folder):
        return True  # Nothing to create.

    def cancel_with(self, event):
        pass

    def start_task(self, day_ref, title, prompt_file, labels, model=None, thinking=None):
        raise NotStarted('no deep-task host')

    def send(self, task, text):
        raise NotStarted('no deep-task host')

    def lookup(self, key, cwd, quick=False):
        raise NotStarted('no deep-task host')

    def inspect(self, task):
        raise NotStarted('no deep-task host')

    def tool_logs(self, task, offset):
        raise NotStarted('no deep-task host')

    def stop(self, task):
        raise NotStarted('no deep-task host')
