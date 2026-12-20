"""Identifiers shared across async tasks, log records and durable messages."""

from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

trace_id_context: ContextVar[str | None] = ContextVar("trace_id", default=None)


def generate_trace_id() -> str:
    return uuid4().hex


def get_trace_id() -> str | None:
    return trace_id_context.get()


def timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
