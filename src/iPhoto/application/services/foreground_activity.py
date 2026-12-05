"""Idempotent foreground leases and cooperative background admission."""

from __future__ import annotations

from collections.abc import Callable
from threading import Condition


class ForegroundActivityLease:
    def __init__(self, owner: ForegroundActivity, token: object) -> None:
        self._owner: ForegroundActivity | None = owner
        self._token = token

    def close(self) -> None:
        owner, self._owner = self._owner, None
        if owner is not None:
            owner._release(self._token)

    release = close

    def __del__(self) -> None:
        self.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        self.close()


class ForegroundActivity:
    def __init__(self) -> None:
        self._condition = Condition()
        self._tokens: set[object] = set()
        self._listeners: set[Callable[[], None]] = set()
        self._closed = False

    @property
    def active(self) -> bool:
        with self._condition:
            return bool(self._tokens) and not self._closed

    @property
    def closed(self) -> bool:
        with self._condition:
            return self._closed

    def acquire(self) -> ForegroundActivityLease:
        token = object()
        with self._condition:
            if self._closed:
                return ForegroundActivityLease(self, token)
            changed = not self._tokens
            self._tokens.add(token)
        if changed:
            self._notify()
        return ForegroundActivityLease(self, token)

    def _release(self, token: object) -> None:
        with self._condition:
            changed = token in self._tokens and len(self._tokens) == 1
            self._tokens.discard(token)
            self._condition.notify_all()
        if changed:
            self._notify()

    def subscribe(self, callback: Callable[[], None]) -> None:
        with self._condition:
            self._listeners.add(callback)

    def unsubscribe(self, callback: Callable[[], None]) -> None:
        with self._condition:
            self._listeners.discard(callback)

    def _notify(self) -> None:
        with self._condition:
            listeners = tuple(self._listeners)
        for callback in listeners:
            callback()

    def wait_for_background(self, cancelled: Callable[[], bool]) -> bool:
        # Called before starting work, never while holding a repository or
        # mutation lease. Cancellation remains responsive while foreground owns it.
        with self._condition:
            while self._tokens and not self._closed and not cancelled():
                self._condition.wait(0.1)
            return not self._closed and not cancelled()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._tokens.clear()
            self._condition.notify_all()
        with self._condition:
            self._listeners.clear()
