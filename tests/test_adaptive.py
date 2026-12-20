import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from ble_tracker.config import DEMO_BEACON, ConfigError, Policy, load_config
from ble_tracker.models.scanning import Sample, Window
from ble_tracker.services.bluetooth import Scanner
from ble_tracker.services.commands import parse_command
from ble_tracker.services.tracking import Tracker
from ble_tracker.utils.context import timestamp

ADAPTIVE = Policy(tracking_strategy="adaptive")
OTHER = "00000000-0000-4000-8000-000000000002:1:513"


def stamp(t):
    return (
        (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=t))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def rows(rssi, count=2, key=DEMO_BEACON):
    if rssi is None:
        return []
    return [{"beacon_id": key, "median_rssi": rssi, "filtered_rssi": rssi, "sample_count": count}]


def step(tracker, t, rssi=None, count=2, policy=ADAPTIVE):
    return tracker.update(rows(rssi, count), policy, t, stamp(t))


def entered():
    tracker = Tracker()
    assert not step(tracker, 0, -43)
    (event,) = step(tracker, 5, -43)
    assert event["action"] == "enter" and event["first_detected_at"] == stamp(0)
    assert event["estimated_duration_ms"] == 5000
    return tracker


def test_fresh_median_and_sample_gate():
    tracker = Tracker()
    assert not step(tracker, 0, -43)
    assert not step(tracker, 5, -90)
    assert tracker.states[DEMO_BEACON].filtered == pytest.approx(-57.1)
    assert not step(tracker, 10, -65)
    assert not step(tracker, 15, -65, 1)
    assert not step(tracker, 20, -70)
    (event,) = step(tracker, 25, -70)
    assert event["first_detected_at"] == stamp(20)
    for t in range(30, 80, 5):
        assert not step(tracker, t, -78 if t % 10 else -70, 1)
    assert tracker.states[DEMO_BEACON].last_seen == 75
    fixed = Tracker()
    assert not step(fixed, 0, -43, 1, Policy())
    assert step(fixed, 5, -90, 1, Policy())[0]["action"] == "enter"


@pytest.mark.parametrize("gap", [15, 25])
def test_recovery_and_ema_reset(gap):
    tracker = entered()
    session = tracker.states[DEMO_BEACON].session_id
    for t in range(10, 5 + gap, 5):
        assert not step(tracker, t)
    assert not step(tracker, 5 + gap, -77)
    state = tracker.states[DEMO_BEACON]
    assert state.session_id == session and state.filtered == -77 and state.missing == 0
    assert not step(tracker, 10 + gap)
    assert not step(tracker, 15 + gap, -67)
    assert state.filtered == pytest.approx(-74)


@pytest.mark.parametrize(
    ("sequence", "reason"),
    [
        ([-90] * 4, "weak_signal"),
        ([-85, -85, None, None], "weak_signal"),
        ([None] * 6, "missing"),
        ([None, None, None, -90, None, None], "missing"),
        ([-85, None, -90, None, -90, None], "missing"),
    ],
)
def test_deadline_never_moves_on_invalid_evidence(sequence, reason):
    tracker = entered()
    for i, rssi in enumerate(sequence[:-1], 2):
        assert not step(tracker, i * 5, rssi)
    (event,) = step(tracker, 5 + len(sequence) * 5, sequence[-1])
    assert event["action"] == "exit" and event["exit_reason"] == reason
    assert event["rssi"] is None
    assert event["duration_ms"] == len(sequence) * 5000
    assert event["last_valid_seen_at"] == stamp(5)
    assert event["last_received_at"] == stamp(max([5] + [i * 5 for i, v in enumerate(sequence, 2) if v]))
    assert event["estimated_duration_ms"] == 5000
    assert not step(tracker, 60) and not tracker.states


def test_pause_freezes_dwell_and_resets_candidates():
    tracker = entered()
    assert not tracker.update(rows(-78) + rows(-50, key=OTHER), ADAPTIVE, 10, stamp(10))
    tracker.pause(12)
    assert not tracker.update(rows(-65) + rows(-50, key=OTHER), ADAPTIVE, 112, stamp(112))
    assert not tracker.states[OTHER].session_id
    assert not step(tracker, 117, -60)
    tracker.pause(127)
    assert not step(tracker, 227)
    (event,) = step(tracker, 247)
    assert event["estimated_duration_ms"] == 17000
    assert event["duration_ms"] == 42000
    assert event["last_valid_seen_at"] == stamp(117)


def test_sample_times_exclude_outliers_and_confirmation_wait():
    for missing in (30, 45):
        policy = replace(ADAPTIVE, missing_timeout_seconds=missing)
        tracker = Tracker()
        for end in (5, 10, 15):
            window = Window()
            for offset, rssi in enumerate((-95, -65, -68, -66, -92)):
                window.add(Sample(DEMO_BEACON, -65, rssi, end - 5 + offset))
            data = window.rows()
            assert data[0]["median_rssi"] == -68
            assert "received" not in json.dumps(data)
            tracker.update(data, policy, end, stamp(end))
        assert not step(tracker, 12 + missing, policy=policy)
        (exit_event,) = step(tracker, 13 + missing, policy=policy)
        assert exit_event["first_detected_at"] == stamp(1)
        assert exit_event["last_valid_seen_at"] == stamp(13)
        assert exit_event["last_received_at"] == stamp(14)
        assert exit_event["duration_ms"] == (3 + missing) * 1000
        assert exit_event["estimated_duration_ms"] == 12000


def test_settings_and_old_defaults(tmp_path):
    cfg = tmp_path / "gateway.toml"
    cfg.write_text("[bluetooth]\nwindow_seconds=60\nexit_timeout_seconds=60\n")
    assert load_config(cfg).policy.tracking_strategy == "fixed"
    cfg.write_text('[bluetooth]\ntracking_strategy="adaptive"')
    policy = load_config(cfg).policy
    assert policy.allows(OTHER) and policy.allows(DEMO_BEACON)
    cfg.write_text(f'[bluetooth]\nallowed_beacon_ids=["{OTHER}"]')
    with pytest.raises(ConfigError):
        load_config(cfg)

    def command(**fields):
        payload = {"command": "set_scan_policy", "timestamp": timestamp(), "request_id": "change", "policy": fields}
        return parse_command(json.dumps(payload).encode(), Policy()).policy

    assert command(tracking_strategy="adaptive") == policy
    for fields in (
        {"tracking_strategy": "unknown"},
        {"min_samples_per_window": True},
        {"min_samples_per_window": 513},
        {"weak_windows": 0},
        {"ema_reset_windows": 0},
        {"missing_timeout_seconds": 19},
        {"weak_windows": 5},
        {"allowed_beacon_ids": [OTHER]},
    ):
        with pytest.raises((TypeError, ValueError)):
            command(**({"tracking_strategy": "adaptive"} | fields))


async def test_live_filter_and_shared_radio_interruption():
    radio = AsyncMock()
    scanner = Scanner(False, Mock(return_value=radio))
    async with scanner.lease():
        result = asyncio.create_task(scanner.collect(0.02))
        await asyncio.sleep(0)
        for key in (DEMO_BEACON, OTHER):
            scanner._receive(key, Sample(key, -65, -60))
        scanner.set_exclusions((DEMO_BEACON.split(":")[0],))
        scanner._receive("new", Sample(DEMO_BEACON, -65, -60))
        assert [r["beacon_id"] for r in await result] == [OTHER]
        scanner.set_exclusions((OTHER.split(":")[0],))
        interrupted = asyncio.create_task(scanner.collect(0.03))
        await asyncio.sleep(0)
        scanner._receive("ignored", Sample(OTHER, -65, -60))
        assert await scanner.collect(0) == []
        with pytest.raises(RuntimeError, match="interrupted"):
            await interrupted
