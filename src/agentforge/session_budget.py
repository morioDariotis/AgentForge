"""Cooperative cancellation, wall-clock admission and bounded Git subprocesses."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from threading import Event, Thread
from time import monotonic

from .repository import _entry

_deadline = ContextVar("agentforge_operation_deadline", default=None)


class BudgetExhausted(ValueError):
    pass


def bounded_timeout(limit):
    deadline = _deadline.get()
    if deadline is None:
        return limit
    available = min(limit, deadline - monotonic())
    if available <= 0:
        raise BudgetExhausted("Session deadline reached before a Git operation")
    return available


class Budget:
    def __init__(self, authorization, files, caller):
        self.authorization = authorization
        self.files = files
        self.caller = caller
        self.cancel = Event()
        self.stop = Event()
        self.deadline = monotonic() + self.remaining()

    def remaining(self):
        now = datetime.now(UTC)
        if now < self.authorization.started:
            return 0
        return max(0, (self.authorization.deadline - now).total_seconds())

    def expired(self):
        return monotonic() >= self.deadline or self.remaining() <= 0

    def admit(self, seconds):
        if min(self.remaining(), self.deadline - monotonic()) < seconds:
            raise BudgetExhausted("Remaining wall-clock budget cannot cover the next authorized operation")

    def _watch(self):
        while not self.stop.is_set():
            path = self.files.root / "cancel"
            try:
                marker = _entry(path, directory=False, missing=True)
            except (OSError, ValueError):
                self.cancel.set()
                return
            if self.caller.is_set() or marker is not None or self.expired():
                self.cancel.set()
                return
            self.stop.wait(0.1)

    @contextmanager
    def active(self):
        token = _deadline.set(self.deadline)
        watcher = Thread(target=self._watch, daemon=True)
        watcher.start()
        try:
            yield self
        finally:
            _deadline.reset(token)
            self.stop.set()
            watcher.join()
