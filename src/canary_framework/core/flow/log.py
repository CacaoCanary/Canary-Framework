"""Report completed lifecycle stages using the scheduler's existing timings."""

from __future__ import annotations

import logging

from canary_framework.common import CanaryLog


class LifecycleLog(CanaryLog):
    def completed(self, unit: type, phase: str, outcome: str, seconds: float) -> None:
        level = logging.ERROR if outcome == "failed" else logging.INFO
        if not self.isEnabledFor(level):
            return
        self.log(
            level,
            "%s.%s %s (%.2f ms)",
            unit.__name__,
            phase,
            outcome,
            seconds * 1000,
            extra={
                "unit": unit.__name__,
                "phase": phase,
                "outcome": outcome,
                "duration_seconds": seconds,
            },
        )


lifecycle = LifecycleLog(logging.getLogger("canary_framework.core.lifecycle"))
