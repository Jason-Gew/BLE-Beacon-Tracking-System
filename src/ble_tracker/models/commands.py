"""Validated gateway commands."""

from dataclasses import dataclass

from ..config import Policy


@dataclass(frozen=True)
class Command:
    name: str
    request_id: str
    trace_id: str
    duration: int = 5
    policy: Policy | None = None
