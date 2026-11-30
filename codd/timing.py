"""Best-effort timing for execution records."""

from collections.abc import Callable
from datetime import datetime, timezone
import time


class RunTimer:
    def __init__(self, *, deadline_clock: Callable[[], float] | None = None) -> None:
        self.started = None
        self.started_at = None
        try:
            if deadline_clock is None:
                self.started = time.monotonic()
            self.started_at = datetime.now(timezone.utc).isoformat()
        except Exception:  # A missing timestamp must not affect the run.
            pass
        if deadline_clock is not None:
            # Sample a deadline's origin after the optional wall-clock work.
            self.started = deadline_clock()

    def elapsed(self, clock: Callable[[], float]) -> float:
        assert self.started is not None
        return clock() - self.started

    def fields(self, seconds: float | None = None) -> dict[str, str | float]:
        if self.started_at is None:
            return {}
        try:
            return {
                "started_at": self.started_at,
                "seconds": self.elapsed(time.monotonic) if seconds is None else seconds,
            }
        except Exception:  # Execution does not depend on recording elapsed time.
            return {}
