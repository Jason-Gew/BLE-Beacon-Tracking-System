"""Strict wire validation. No payload text is included in diagnostics."""

import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from .config import ID_PATTERN, Policy
from .context import generate_trace_id


@dataclass(frozen=True)
class Command:
    name: str
    request_id: str
    trace_id: str
    duration: int = 5
    policy: Policy | None = None


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate fields")
    return values


def parse_command(payload: bytes, current: Policy, timeout_seconds: int = 30) -> Command:
    if len(payload) > 4096:
        raise ValueError("Oversized command")
    obj = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise TypeError("Expected object")
    trace_id = obj.get("trace_id", generate_trace_id())
    request_id = obj.get("request_id")
    if not isinstance(trace_id, str) or not re.fullmatch("[a-f0-9]{32}", trace_id):
        raise ValueError("Invalid trace_id")
    if not isinstance(request_id, str) or not ID_PATTERN.fullmatch(request_id):
        raise ValueError("Invalid request_id")
    stamp = obj.get("timestamp")
    if not isinstance(stamp, str):
        raise TypeError("Timestamp required")
    issued = datetime.fromisoformat(stamp)
    if issued.tzinfo is None or not -5 <= (datetime.now(UTC) - issued).total_seconds() <= timeout_seconds:
        raise ValueError("Command outside time window")
    name = obj.get("command")
    extra = set(obj) - {"trace_id", "request_id", "timestamp", "command"}
    if name == "status" and not extra:
        return Command(name, request_id, trace_id)
    if name == "scan" and extra <= {"duration"}:
        duration = obj.get("duration", 5)
        if type(duration) is int and 1 <= duration <= 10:
            return Command(name, request_id, trace_id, duration=duration)
    if name == "set_scan_policy" and extra == {"policy"} and isinstance(obj["policy"], dict) and obj["policy"]:
        policy = Policy.from_runtime(asdict(current) | obj["policy"])
        return Command(name, request_id, trace_id, policy=policy)
    raise ValueError("Invalid command")
