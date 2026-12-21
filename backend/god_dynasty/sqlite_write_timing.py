"""Privacy-preserving timing for slow SQLite write transactions."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from time import monotonic_ns, time_ns


LOG = logging.getLogger(__name__)
_NANOSECONDS_IN_MILLISECOND = 1_000_000
_WAIT_LIMIT_MS = 150
_HOLD_LIMIT_MS = 200


def _operation() -> str:
    # Use the nearest application caller, skipping this measurement and the DB wrapper.
    frame = sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module == "__main__":
            module = getattr(frame.f_globals.get("__spec__"), "name", "") or ""
        if module.startswith("god_dynasty.") and module not in (LOG.name, "god_dynasty.db"):
            return f"{module.removeprefix('god_dynasty.')}.{frame.f_code.co_qualname}"
        frame = frame.f_back
    return "unknown"


@dataclass(slots=True)
class SQLiteWriteTiming:
    started_epoch_ms: int = field(default_factory=lambda: time_ns() // _NANOSECONDS_IN_MILLISECOND)
    started_ns: int = field(default_factory=monotonic_ns)
    begin_ns: int | None = None
    acquired_ns: int | None = None
    commit_ns: int | None = None
    released_ns: int | None = None
    outcome: str = "connect_failed"
    phase_exit_ns: int | None = None
    rollback_start_ns: int | None = None
    rollback_result: str | None = None
    cancelled: bool = False

    def report(self) -> None:
        end = self.released_ns or self.phase_exit_ns or monotonic_ns()
        # Cancellation ends the caller's await, while SQLite's connection worker can still be busy.
        phase_exit = self.phase_exit_ns or end
        wait = None if self.begin_ns is None else _elapsed(self.begin_ns, self.acquired_ns or phase_exit)
        hold = None if self.acquired_ns is None else _elapsed(self.acquired_ns, end)
        if ((wait or 0) < _WAIT_LIMIT_MS and (hold or 0) < _HOLD_LIMIT_MS
                and _elapsed(self.started_ns, end) < _HOLD_LIMIT_MS and not self.outcome.endswith("_busy")):
            return
        commit = None if self.commit_ns is None else _elapsed(self.commit_ns, phase_exit)
        rollback = None if self.rollback_start_ns is None else _elapsed(self.rollback_start_ns, end)
        acquired_epoch_ms = None if self.acquired_ns is None else (
            self.started_epoch_ms + _elapsed(self.started_ns, self.acquired_ns)
        )
        LOG.warning(
            "GOD SQLite write operation=%s outcome=%s started_epoch_ms=%s acquired_epoch_ms=%s "
            "released_epoch_ms=%s wait_ms=%s hold_ms=%s commit_ms=%s "
            "phase_exit_epoch_ms=%s rollback_await_ms=%s cancelled=%d rollback_result=%s",
            _operation(), self.outcome, self.started_epoch_ms, acquired_epoch_ms,
            self.started_epoch_ms + _elapsed(self.started_ns, end), wait, hold, commit,
            self.started_epoch_ms + _elapsed(self.started_ns, phase_exit), rollback,
            self.cancelled, self.rollback_result,
        )


def _elapsed(start: int, end: int) -> int:
    return (end - start) // _NANOSECONDS_IN_MILLISECOND
