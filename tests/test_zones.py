import json
import sys
from io import StringIO

import pytest

from ble_tracker.services.zones import estimates
from ble_tracker.zones import main


def packet(t, gateway, rssi, site="factory", present=True):
    return {
        "type": "beacon.telemetry",
        "site_id": site,
        "gateway_id": gateway,
        "timestamp": f"2026-01-01T00:00:{t:02}Z",
        "data": [{"beacon_id": "tag", "median_rssi": rssi, "filtered_rssi": rssi, "present": present}],
    }


def test_zone_margin_freshness_and_scope():
    messages = [
        packet(0, "a", -60),
        packet(1, "b", -56),
        packet(1, "c", -35, "warehouse"),
        packet(5, "a", -51),
        packet(6, "b", -53),
        packet(10, "a", -49),
        packet(10, "b", -56),
        packet(11, "c", -44, present=False),
        packet(16, "b", -60),
        packet(16, "a", -90),
        packet(25, "a", -50),
        packet(26, "b", -51),
    ]
    results = list(estimates(messages, {"factory/a": "Room 1", "factory/b": "Room 2"}))
    assert [r["zone"] for r in results] == ["Room 2", "c", "Room 2", "Room 1", "Room 2", None]
    assert results[1]["site_id"] == "warehouse"
    with pytest.raises(ValueError, match="ordered"):
        list(estimates(reversed(messages), {}))


def test_cli(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["zones", "--zone", "factory/a=hall"])
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(packet(0, "a", -60))))
    main()
    assert json.loads(capsys.readouterr().out)["zone"] == "hall"
    monkeypatch.setattr(sys, "stdin", StringIO('{"type":"beacon.telemetry"}'))
    with pytest.raises(SystemExit):
        main()
