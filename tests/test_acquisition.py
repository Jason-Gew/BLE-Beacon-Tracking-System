import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from ble_tracker.config import DEMO_BEACON, Policy
from ble_tracker.models.scanning import Sample, Window
from ble_tracker.services.bluetooth import Scanner, parse_ibeacon
from ble_tracker.services.tracking import Tracker

PACKET = b"\x02\x15" + UUID(DEMO_BEACON.split(":")[0]).bytes + bytes.fromhex("0001 0200 bf")


def test_parse_and_filter():
    assert parse_ibeacon({76: PACKET}, -47) == Sample(DEMO_BEACON, -65, -47)
    for bad in (b"", PACKET[:-1], PACKET + b"0", b"xx" + PACKET[2:]):
        assert parse_ibeacon({76: bad}, -47) is None
    assert parse_ibeacon({77: PACKET}, -47) is None
    assert parse_ibeacon({76: PACKET}, 127) is None
    window = Window()
    for reading in (-59, -61, -100):
        window.add(Sample(DEMO_BEACON, -65, reading))
    (row,) = window.rows()
    assert row["filtered_rssi"] == -61
    assert row["rssi"] == -100
    assert row["sample_count"] == 3
    assert row["minor"] == 512


async def test_shared_scanner_and_random_address(caplog):
    caplog.set_level("INFO", logger="ble_tracker.services.bluetooth")
    radio = AsyncMock()
    factory = Mock(return_value=radio)
    scanner = Scanner(False, factory)
    scanner.set_exclusions((str(UUID(int=2)),))
    async with scanner.lease():
        one = asyncio.create_task(scanner.collect(0.03))
        two = asyncio.create_task(scanner.collect(0.03))
        await asyncio.sleep(0)
        callback = factory.call_args.kwargs["detection_callback"]
        for address in ("mac1", "mac2"):
            callback(SimpleNamespace(address=address), SimpleNamespace(manufacturer_data={76: PACKET}, rssi=-58))
        callback(
            SimpleNamespace(address="ignored"),
            SimpleNamespace(manufacturer_data={76: PACKET[:2] + UUID(int=2).bytes + PACKET[18:]}, rssi=-58),
        )
        callback(SimpleNamespace(address="ignored"), SimpleNamespace(manufacturer_data={}, rssi=-58))
        assert (await one)[0]["sample_count"] == 2
        assert (await two)[0]["beacon_id"] == DEMO_BEACON
        radio.stop.assert_not_called()
    radio.start.assert_awaited_once()
    radio.stop.assert_awaited_once()
    assert not scanner.healthy
    summaries = [vars(r) for r in caplog.records if getattr(r, "event", "") == "scan.completed"]
    assert len(summaries) == 2
    for summary in summaries:
        assert summary["device_count"] == 3
        assert summary["advertisement_count"] == 4
        assert summary["beacon_count"] == 1
        assert len(summary["top_beacons"]) == 1
        assert summary["top_beacons"][0]["sample_count"] == 2


async def test_default_all_and_live_exclusion_across_majors():
    scanner = Scanner(False, Mock(return_value=AsyncMock()))
    uuid = DEMO_BEACON.split(":")[0]
    ids = [DEMO_BEACON, f"{uuid}:5:12", f"{UUID(int=99)}:2:1"]
    async with scanner.lease():
        for exclude, expected in [(False, ids), (True, ids[2:]), (False, ids)]:
            scan = asyncio.create_task(scanner.collect(0.01))
            await asyncio.sleep(0)
            for key in ids:
                scanner._receive(key, Sample(key, -65, -70))
            scanner.set_exclusions((uuid,) if exclude else ())
            for key in ids:
                scanner._receive(key, Sample(key, -65, -60))
            rows = await scan
            assert sorted(row["beacon_id"] for row in rows) == sorted(expected)
            assert all(row["rssi"] == -60 for row in rows)


async def test_silent_adapter_failure_and_recovery():
    radio = AsyncMock()
    radio.start.side_effect = [None, OSError("unplugged"), None, None]
    scanner = Scanner(False, Mock(return_value=radio))
    with pytest.raises(OSError):
        await scanner.collect(0)
    assert not scanner.healthy
    assert await scanner.collect(0) == []


def test_hysteresis_pause_and_recovery():
    tracker = Tracker()
    policy = Policy()

    def update(now, rssi=None):
        rows = [{"beacon_id": DEMO_BEACON, "filtered_rssi": rssi}] if rssi is not None else []
        return tracker.update(rows, policy, now, str(now))

    assert not update(0, -60)
    assert not update(5)
    assert not update(10, -60)
    (enter,) = update(15, -60)
    assert enter["action"] == "enter"
    assert not update(20, -90)
    assert tracker.states[DEMO_BEACON].filtered == -69
    tracker.pause(21)
    assert not update(121)
    assert not update(140)
    (exit_event,) = update(141)
    assert exit_event["action"] == "exit"
    assert exit_event["duration_ms"] == 26000
    assert exit_event["session_id"] == enter["session_id"]
    assert not update(180)
    tracker.restore([(DEMO_BEACON, enter["session_id"], "15", 26000)], 200)
    assert not update(300, -60)
    assert not update(310, -60)
    assert tracker.durations(310)[enter["session_id"]] == 36000
    (resumed,) = update(330)
    assert resumed["session_id"] == enter["session_id"]
    assert resumed["duration_ms"] == 56000
