"""Presence hysteresis with independent per-beacon monotonic timers."""

from dataclasses import dataclass
from typing import Any

from .config import Policy
from .context import generate_trace_id


@dataclass
class State:
    filtered: float | None = None
    consecutive: int = 0
    session_id: str | None = None
    entered_at: str = ""
    started: float = 0
    last_seen: float = 0


class Tracker:
    def __init__(self):
        self.states: dict[str, State] = {}
        self.resume_at: float | None = None

    def restore(self, sessions: list[tuple[str, str, str, int]], now: float):
        for beacon_id, session_id, entered_at, elapsed_ms in sessions:
            self.states[beacon_id] = State(
                session_id=session_id, entered_at=entered_at, started=now - elapsed_ms / 1000, last_seen=now
            )
        self.pause(now)

    def durations(self, now: float) -> dict[str, int]:
        end = now if self.resume_at is None else self.resume_at
        return {
            state.session_id: round((end - state.started) * 1000) for state in self.states.values() if state.session_id
        }

    def pause(self, now: float):
        if self.resume_at is None:
            self.resume_at = now

    def update(self, rows: list[dict[str, Any]], policy: Policy, now: float, timestamp: str) -> list[dict[str, Any]]:
        if self.resume_at is not None:
            for state in self.states.values():
                state.last_seen = now
                state.started += now - self.resume_at
                state.filtered = None
                state.consecutive = 0
            self.resume_at = None

        events = []
        seen = set()
        for row in rows:
            key = row["beacon_id"]
            seen.add(key)
            state = self.states.setdefault(key, State())
            signal = row["filtered_rssi"]
            if state.filtered is not None:
                signal = policy.ema_alpha * signal + (1 - policy.ema_alpha) * state.filtered
            state.filtered = signal
            row["filtered_rssi"] = round(signal, 2)
            if state.session_id:
                if signal >= policy.exit_rssi:
                    state.last_seen = now
                continue
            state.consecutive = state.consecutive + 1 if signal >= policy.enter_rssi else 0
            if state.consecutive >= policy.enter_windows:
                state.session_id = generate_trace_id()
                state.entered_at = timestamp
                state.started = state.last_seen = now
                events.append(
                    {
                        "event_id": generate_trace_id(),
                        "beacon_id": key,
                        "session_id": state.session_id,
                        "action": "enter",
                        "entered_at": timestamp,
                    }
                )

        for key, state in list(self.states.items()):
            if not state.session_id:
                if key not in seen:
                    del self.states[key]
            elif now - state.last_seen >= policy.exit_timeout_seconds:
                events.append(
                    {
                        "event_id": generate_trace_id(),
                        "beacon_id": key,
                        "session_id": state.session_id,
                        "action": "exit",
                        "entered_at": state.entered_at,
                        "exited_at": timestamp,
                        "duration_ms": round((now - state.started) * 1000),
                    }
                )
                del self.states[key]
        return events
