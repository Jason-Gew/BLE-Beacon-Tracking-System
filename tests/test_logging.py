import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from ble_tracker.config import Logging
from ble_tracker.models.scanning import Sample, Window
from ble_tracker.services.bluetooth import log_summary
from ble_tracker.services.logging import DailyFiles, LogService, startup_banner
from ble_tracker.utils.context import get_trace_id, trace_id_context


def test_startup_banner_prints_version():
    banner = startup_banner("3.0.1", "gateway-001", "test-region", "ble", "public")
    lines = banner.splitlines()
    assert lines[0] == lines[3] == "+" + "-" * 69 + "+"
    assert lines[1].startswith("+") and lines[1].endswith("+") and "BLE Beacon Tracking System" in lines[1]
    assert "Version 3.0.1" in lines[2]
    assert lines[4] == "Gateway=gateway-001 | site=test-region | source=ble | profile=public"
    assert all(len(line) == 71 for line in lines[:4])


def test_terminal_timestamp_matches_utc_json(tmp_path, capsys):
    service = LogService(Logging(), tmp_path, "unit")
    try:
        logger = logging.getLogger("ble_tracker.test")
        logger.info("ready")
        logger.warning("check")
    finally:
        service.close()
    lines = capsys.readouterr().err.splitlines()
    records = [json.loads(line) for f in sorted(tmp_path.rglob("*.jsonl")) for line in f.read_text().splitlines()]
    assert len(lines) == len(records) == 2
    for line, record in zip(lines, records, strict=True):
        stamp = datetime.fromisoformat(record["timestamp"]).astimezone(UTC)
        assert line.startswith(f"{stamp:%Y-%m-%d %H:%M:%S} {record['level']} [{record['trace_id']}] ")


def test_top_20_is_ranked_without_truncating_scan(tmp_path, capsys):
    window = Window()
    for i in range(25):
        window.add(Sample(f"{UUID(int=i)}:3:4", -65, -90 + i))
    rows = window.rows()
    service = LogService(Logging(), tmp_path, "unit")
    try:
        log_summary(window, rows, 5000, 20)
        log_summary(window, rows, 5000, 0)
        log_summary(window, [], 5000, 20)
    finally:
        service.close()
    output = capsys.readouterr().err
    assert output.count("by latest RSSI") == 1
    assert "Top 20" in output and "iBeacons=25" in output and "iBeacons=0" in output
    assert output.index(str(UUID(int=24))) < output.index(str(UUID(int=5)))
    assert str(UUID(int=4)) not in output
    records = [json.loads(line) for log_file in tmp_path.rglob("*.jsonl") for line in log_file.read_text().splitlines()]
    assert records[0]["beacon_count"] == len(rows) == 25
    assert [row["rssi"] for row in records[0]["top_beacons"]] == list(range(-66, -86, -1))
    assert rows[0]["uuid"] == str(UUID(int=0))
    assert records[1]["top_beacons"] == records[2]["top_beacons"] == []


async def test_trace_isolation(tmp_path):
    logger = logging.getLogger("ble_tracker.test")

    async def emit(number):
        trace = f"{number:032x}"
        with trace_id_context.set(trace):
            await asyncio.sleep(0)
            await asyncio.to_thread(logger.info, "window %d", number)
        assert get_trace_id() == "startup"

    with trace_id_context.set("startup"):
        service = LogService(Logging(console_enabled=False), tmp_path, "unit")
        try:
            await asyncio.gather(*(emit(i) for i in range(100)))
            logger.info("password = secret-value", extra={"other": "bad-value"})
            logger.warning("Bearer super-sensitive")
            logger.error("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----")
        finally:
            service.close()
    content = next(tmp_path.rglob("*.jsonl")).read_text(encoding="utf-8")
    for secret in ("secret-value", "bad-value", "super-sensitive", "PRIVATE KEY"):
        assert secret not in content
    rows = [json.loads(line) for line in content.splitlines()]
    traces = {r["message"]: r["trace_id"] for r in rows if r["message"].startswith("window")}
    assert traces == {f"window {i}": f"{i:032x}" for i in range(100)}
    assert rows[-1]["trace_id"] == "startup"


def test_retention_and_rotation(tmp_path):
    today = datetime.now(UTC).date()

    def archive(age):
        day = today - timedelta(days=age)
        path = tmp_path / f"ble-tracker.{day}.0000.jsonl"
        path.touch()
        return path

    old, kept = archive(7), archive(6)
    foreign = tmp_path / "other.2001-01-01.0001.jsonl"
    foreign.touch()
    files = DailyFiles(tmp_path, Logging())
    try:
        files.cleanup(today)
        assert kept.exists() and foreign.exists() and not old.exists()
        files.max_bytes = 5
        record = logging.LogRecord("unit", logging.INFO, __file__, 1, "hello", (), None)
        record.trace_id, record.gateway_id = "abc", "test"
        files.emit(record)
        files.emit(record)
        assert len(list(tmp_path.glob(f"ble-tracker.{today}.*.jsonl"))) == 2
        files.cleanup(today + timedelta(days=7))
        assert list(tmp_path.iterdir()) == [foreign]
    finally:
        files.close()
