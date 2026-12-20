"""Per-beacon presence and dwell time, measured on the monotonic clock."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from ..config import Policy
from ..models.scanning import ScanRow
from ..models.tracking import Progress, State
from ..utils.context import generate_trace_id


def _sample_time(timestamp: str, now: float, sample: float) -> str:
    if sample >= now:
        return timestamp
    wall = datetime.fromisoformat(timestamp) - timedelta(seconds=now - sample)
    return wall.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Tracker:
    def __init__(self):
        self.states: dict[str, State] = {}
        self.resume_at: float | None = None

    def restore(self, sessions: Iterable[tuple[str, str, str, Progress | int]], now: float):
        for beacon_id, session_id, entered_at, saved in sessions:
            progress = Progress(saved) if isinstance(saved, int) else saved
            started = now - progress.duration_ms / 1000
            first = started - progress.entry_delay_ms / 1000
            # Recover the already observed gap. Offline time never advances either timer.
            last_valid = (
                now if progress.estimated_duration_ms is None else first + progress.estimated_duration_ms / 1000
            )
            self.states[beacon_id] = State(
                session_id=session_id,
                entered_at=entered_at,
                started=started,
                last_seen=last_valid,
                first=first,
                weak=progress.weak_windows,
                first_detected_at=progress.first_detected_at,
                last_received_at=progress.last_received_at,
                last_valid_seen_at=progress.last_valid_seen_at,
                estimated_duration_ms=progress.estimated_duration_ms,
            )
        self.pause(now)

    def snapshots(self, now: float) -> dict[str, Progress]:
        end = now if self.resume_at is None else self.resume_at
        return {s.session_id: s.progress(end) for s in self.states.values() if s.session_id}

    def durations(self, now: float) -> dict[str, int]:
        return {key: p.duration_ms for key, p in self.snapshots(now).items()}

    def pause(self, now: float):
        if self.resume_at is None:
            self.resume_at = now

    def resume(self, now: float, policy: Policy):
        if self.resume_at is None:
            return
        gap = max(0.0, now - self.resume_at)
        adaptive = policy.tracking_strategy == "adaptive"
        for state in self.states.values():
            state.started += gap
            state.first += gap
            state.last_seen = state.last_seen + gap if adaptive else now
            state.filtered = None
            state.consecutive = state.missing = 0
            if not adaptive or state.weak < policy.weak_windows:
                state.weak = 0
        self.resume_at = None

    def update(self, rows: list[dict[str, Any]], policy: Policy, now: float, timestamp: str) -> list[dict[str, Any]]:
        adaptive = policy.tracking_strategy == "adaptive"
        self.resume(now, policy)
        events = []
        seen = set()
        for row in rows:
            key = row["beacon_id"]
            seen.add(key)
            state = self.states.setdefault(key, State())
            median = row["median_rssi"] if "median_rssi" in row else row["filtered_rssi"]
            signal = median
            if state.filtered is not None and not (adaptive and state.missing >= policy.ema_reset_windows):
                signal = policy.ema_alpha * median + (1 - policy.ema_alpha) * state.filtered
            state.filtered = signal
            state.missing = 0
            row["filtered_rssi"] = round(signal, 2)
            # Adaptive decisions use fresh evidence. EMA is a trend, never a substitute for a current observation.
            evidence = median if adaptive else signal
            samples = row.samples if isinstance(row, ScanRow) else ()
            received = min(samples[-1].received, now) if samples else now
            state.last_received_at = _sample_time(timestamp, now, received)
            entering = state.session_id is None
            if entering:
                enough = not adaptive or row.get("sample_count", 0) >= policy.min_samples_per_window
                if not enough or evidence < policy.enter_rssi:
                    state.consecutive = 0
                    continue
                if not state.consecutive:
                    state.first = min(now, next((s.received for s in samples if s.rssi >= policy.enter_rssi), now))
                    state.first_detected_at = _sample_time(timestamp, now, state.first)
                state.consecutive += 1
                if state.consecutive < policy.enter_windows:
                    continue
                state.session_id = generate_trace_id()
                state.entered_at = timestamp
                state.started = now
            elif evidence < policy.exit_rssi:
                state.weak += 1
                continue

            state.weak = 0
            valid = min(now, next((s.received for s in reversed(samples) if s.rssi >= policy.exit_rssi), received))
            state.last_seen = valid if adaptive else now
            state.last_valid_seen_at = _sample_time(timestamp, now, valid)
            if state.first_detected_at is not None:
                state.estimated_duration_ms = max(0, round((valid - state.first) * 1000))
            if entering:
                state.consecutive = 0
                events.append(
                    {
                        "event_id": generate_trace_id(),
                        "beacon_id": key,
                        "session_id": state.session_id,
                        "action": "enter",
                        "rssi": row.get("rssi", median),
                        "entered_at": timestamp,
                        **state.observations(),
                    }
                )

        for key, state in list(self.states.items()):
            if not state.session_id:
                if key not in seen:
                    del self.states[key]
                continue
            if key not in seen:
                state.missing += 1
                # A confirmed weak streak keeps the shorter deadline even if the radio then falls silent.
                if state.weak < policy.weak_windows:
                    state.weak = 0
            weak = state.weak >= policy.weak_windows if adaptive else key in seen
            timeout = policy.exit_timeout_seconds if weak or not adaptive else policy.missing_timeout_seconds
            if now - state.last_seen >= timeout:
                events.append(
                    {
                        "event_id": generate_trace_id(),
                        "beacon_id": key,
                        "session_id": state.session_id,
                        "action": "exit",
                        "rssi": None,
                        "entered_at": state.entered_at,
                        "exited_at": timestamp,
                        "duration_ms": round((now - state.started) * 1000),
                        "exit_reason": "weak_signal" if weak else "missing",
                        **state.observations(),
                    }
                )
                del self.states[key]
        return events
