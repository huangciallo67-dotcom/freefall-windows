"""Per-controller, monotonic working memory. No persistence or background timer."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Turn:
    utterance: str
    action_summary: str
    active_goal: str
    hwnd_title: str
    timestamp: float


class SessionMemory:
    def __init__(self, ttl_s: float = 60.0, *, clock=time.monotonic):
        self.ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._turns: deque[Turn] = deque(maxlen=3)
        self._epoch = 0
        self._last_write = None

    def _expire(self, now):
        while self._turns and now - self._turns[0].timestamp >= self.ttl_s:
            self._turns.popleft()

    def snapshot(self) -> tuple[Turn, ...]:
        with self._lock:
            self._expire(self._clock())
            return tuple(self._turns)

    @property
    def active_goal(self) -> str:
        turns = self.snapshot()
        return turns[-1].active_goal if turns else ""

    @property
    def pending_open(self) -> str:
        """Only explicit local open misses can authorize a later automatic double click."""
        turns = self.snapshot()
        return turns[-1].active_goal if turns and turns[-1].action_summary == "open_miss" else ""

    def begin(self) -> int:
        """A newer command supersedes late actions and writes from a previous turn."""
        with self._lock:
            self._epoch += 1
            return self._epoch

    def current(self, epoch: int) -> bool:
        with self._lock:
            return self._epoch == epoch

    def record(self, utterance, action_summary, active_goal="", hwnd_title="", *, epoch=None):
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return
            now = self._clock()
            self._expire(now)
            if epoch is not None and self._last_write == epoch and self._turns:
                self._turns.pop()  # Multiple observations still belong to one utterance.
            self._turns.append(Turn(utterance, action_summary, active_goal, hwnd_title, now))
            self._last_write = epoch

    def clear(self, *, epoch=None):
        with self._lock:
            if epoch is None or epoch == self._epoch:
                self._turns.clear()
                self._epoch += 1
