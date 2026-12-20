"""Persist tracked identities, state changes and delivery metadata."""

from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Beacon(Base):
    __tablename__ = "beacons"

    __table_args__ = (UniqueConstraint("uuid", "major", "minor"),)
    beacon_id: Mapped[str] = mapped_column(primary_key=True)
    uuid: Mapped[str]
    major: Mapped[int]
    minor: Mapped[int]
    created_at: Mapped[str]


class TrackingSession(Base):
    __tablename__ = "tracking_sessions"
    __table_args__ = (Index("ix_sessions_recent", "scope", "beacon_id", "exited_at"),)

    session_id: Mapped[str] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(index=True)
    beacon_id: Mapped[str] = mapped_column(ForeignKey("beacons.beacon_id"))
    entered_at: Mapped[str]
    exited_at: Mapped[str | None]
    duration_ms: Mapped[int | None]
    interrupted: Mapped[bool] = mapped_column(default=False)
    first_detected_at: Mapped[str | None]
    last_received_at: Mapped[str | None]
    last_valid_seen_at: Mapped[str | None]
    entry_delay_ms: Mapped[int | None]
    weak_windows: Mapped[int | None]
    estimated_duration_ms: Mapped[int | None]
    exit_reason: Mapped[str | None]
    short_return: Mapped[bool] = mapped_column(default=False, server_default="0")


class TrackingEvent(Base):
    __tablename__ = "tracking_events"

    event_id: Mapped[str] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("tracking_sessions.session_id"), index=True)
    trace_id: Mapped[str] = mapped_column(index=True)
    action: Mapped[str]
    created_at: Mapped[str] = mapped_column(index=True)


class Outbox(Base):
    __tablename__ = "mqtt_outbox"

    event_id: Mapped[str] = mapped_column(ForeignKey("tracking_events.event_id"), primary_key=True)
    scope: Mapped[str] = mapped_column(index=True)
    trace_id: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[str]
    sent_at: Mapped[str | None] = mapped_column(index=True)


class ProcessedCommand(Base):
    __tablename__ = "processed_commands"

    scope: Mapped[str] = mapped_column(primary_key=True)
    request_id: Mapped[str] = mapped_column(primary_key=True)
    trace_id: Mapped[str]
    created_at: Mapped[str] = mapped_column(index=True)


class ScanPolicy(Base):
    __tablename__ = "scan_policies"

    scope: Mapped[str] = mapped_column(primary_key=True)
    settings: Mapped[dict[str, Any]] = mapped_column(JSON)
    version: Mapped[int]
    updated_at: Mapped[str]
