"""Per-beacon presence state and restart checkpoints."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Progress:
    """Checkpoint offsets survive process restarts without persisting a monotonic clock."""

    duration_ms: int
    entry_delay_ms: int = 0
    first_detected_at: str | None = None
    last_received_at: str | None = None
    last_valid_seen_at: str | None = None
    estimated_duration_ms: int | None = None
    weak_windows: int = 0


@dataclass
class State:
    filtered: float | None = None
    consecutive: int = 0
    missing: int = 0
    weak: int = 0
    session_id: str | None = None
    entered_at: str = ""
    started: float = 0
    first: float = 0
    last_seen: float = 0
    first_detected_at: str | None = None
    last_received_at: str | None = None
    last_valid_seen_at: str | None = None
    estimated_duration_ms: int | None = None

    def observations(self) -> dict[str, Any]:
        return {
            "first_detected_at": self.first_detected_at,
            "last_received_at": self.last_received_at,
            "last_valid_seen_at": self.last_valid_seen_at,
            "estimated_duration_ms": self.estimated_duration_ms,
        }

    def progress(self, now: float) -> Progress:
        return Progress(
            duration_ms=round((now - self.started) * 1000),
            entry_delay_ms=round((self.started - self.first) * 1000),
            weak_windows=self.weak,
            **self.observations(),
        )
