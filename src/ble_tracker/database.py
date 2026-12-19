"""One SQLite owner thread. Only plain values cross its boundary."""

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Concatenate

from alembic import command
from alembic.config import Config as MigrationConfig
from sqlalchemy import URL, create_engine, delete, event, func, literal_column, select
from sqlalchemy.orm import Session

from .config import Config, Policy
from .context import get_trace_id, timestamp
from .models import Beacon, Outbox, ProcessedCommand, ScanPolicy, TrackingEvent, TrackingSession

log = logging.getLogger(__name__)


class Store:
    def __init__(self, config: Config):
        self.config = config
        self.scope = config.scope
        self.path = config.root / config.database.path
        self.engine = create_engine(
            URL.create("sqlite", database=str(self.path)), hide_parameters=True, connect_args={"autocommit": False}
        )
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gateway-db")

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.autocommit = True
            connection.execute("PRAGMA foreign_keys=ON")
            connection.autocommit = False

    async def _submit[R](self, operation: Callable[[], R]) -> R:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.worker, copy_context().run, operation)

    async def open(self):
        def migrate():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            cfg = MigrationConfig()
            cfg.set_main_option("script_location", str(Path(__file__).with_name("migrations")).replace("%", "%%"))
            with self.engine.begin() as connection:
                cfg.attributes["connection"] = connection
                command.upgrade(cfg, "head")
            log.info("Database ready")

        await self._submit(migrate)

    async def close(self):
        try:
            await self._submit(self.engine.dispose)
        finally:
            self.worker.shutdown()

    async def call[R, **P](
        self, operation: Callable[Concatenate[Session, P], R], *args: P.args, **kwargs: P.kwargs
    ) -> R:
        def transaction() -> R:
            with Session(self.engine) as session, session.begin():
                log.debug("Database operation %s", operation.__name__)
                return operation(session, *args, **kwargs)

        return await self._submit(transaction)

    def active_sessions(self, db: Session) -> list[tuple[str, str, str, int]]:
        rows = db.scalars(
            select(TrackingSession).where(TrackingSession.scope == self.scope, TrackingSession.exited_at.is_(None))
        )
        result = []
        for row in rows:
            row.interrupted = True
            result.append((row.beacon_id, row.session_id, row.entered_at, row.duration_ms or 0))
        return result

    def checkpoint(self, db: Session, durations: dict[str, int]):
        # Checkpoint only active sessions. An EXIT in an earlier queued transaction wins.
        for row in db.scalars(
            select(TrackingSession).where(TrackingSession.scope == self.scope, TrackingSession.exited_at.is_(None))
        ):
            if row.session_id in durations:
                row.duration_ms = durations[row.session_id]

    def policy(self, db: Session) -> Policy:
        existing = db.get(ScanPolicy, self.scope)
        return Policy.from_runtime(existing.settings) if existing else self.config.policy

    def claim(
        self, db: Session, request_id: str, policy: Policy | None = None, durations: dict[str, int] | None = None
    ) -> bool:
        if db.get(ProcessedCommand, (self.scope, request_id)):
            return False
        now = timestamp()
        db.add(ProcessedCommand(scope=self.scope, request_id=request_id, trace_id=get_trace_id(), created_at=now))
        if policy:
            previous = db.get(ScanPolicy, self.scope)
            version = previous.version + 1 if previous else 1
            db.merge(ScanPolicy(scope=self.scope, version=version, settings=asdict(policy), updated_at=now))
            if policy.excluded_uuids:
                # A policy change is not evidence of physical departure.
                for row in db.scalars(
                    select(TrackingSession)
                    .join(Beacon)
                    .where(
                        TrackingSession.scope == self.scope,
                        TrackingSession.exited_at.is_(None),
                        Beacon.uuid.in_(policy.excluded_uuids),
                    )
                ):
                    row.exited_at = now
                    row.interrupted = True
                    if durations and row.session_id in durations:
                        row.duration_ms = durations[row.session_id]
        return True

    def record(self, db: Session, messages: list[dict[str, Any]]):
        for message in messages:
            data = message["data"]
            session_id, event_id = data["session_id"], data["event_id"]
            if data["action"] == "enter":
                key = data["beacon_id"]
                if not db.get(Beacon, key):
                    uuid, major, minor = key.split(":")
                    db.add(Beacon(beacon_id=key, uuid=uuid, major=int(major), minor=int(minor), created_at=timestamp()))
                    db.flush()
                db.add(
                    TrackingSession(
                        session_id=session_id,
                        scope=self.scope,
                        beacon_id=data["beacon_id"],
                        entered_at=data["entered_at"],
                    )
                )
            else:
                current = db.get(TrackingSession, session_id)
                if not current or current.scope != self.scope or current.exited_at:
                    raise ValueError("Missing active tracking session")
                current.exited_at = data["exited_at"]
                current.duration_ms = data["duration_ms"]
                data["interrupted"] = current.interrupted
            db.flush()
            common = {"event_id": event_id, "trace_id": message["trace_id"], "created_at": message["timestamp"]}
            db.add(TrackingEvent(**common, session_id=session_id, action=data["action"]))
            db.flush()
            db.add(Outbox(**common, scope=self.scope, payload=message))
            log.info("Recorded %s", data["action"], extra={"event_id": event_id, "session_id": session_id})

    def next_pending(self, db: Session) -> dict[str, Any] | None:
        item = db.scalar(
            select(Outbox)
            .where(Outbox.scope == self.scope, Outbox.sent_at.is_(None))
            .order_by(literal_column("rowid"))
            .limit(1)
        )
        if not item:
            return None
        return item.payload

    def delivery(self, db: Session, event_id: str, confirmed: bool):
        row = db.get(Outbox, event_id)
        if not row or row.scope != self.scope or row.sent_at:
            raise ValueError("Unknown pending event")
        if confirmed:
            row.sent_at = timestamp()
        else:
            row.attempts += 1
        log.info(
            "Event confirmed" if confirmed else "Sending event", extra={"event_id": event_id, "attempt": row.attempts}
        )

    def pending_count(self, db: Session) -> int:
        return (
            db.scalar(
                select(func.count()).select_from(Outbox).where(Outbox.scope == self.scope, Outbox.sent_at.is_(None))
            )
            or 0
        )

    def cleanup(self, db: Session):
        now = datetime.now(UTC)

        def cutoff(days: int):
            return (now - timedelta(days=days)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        db.execute(
            delete(ProcessedCommand).where(
                ProcessedCommand.scope == self.scope, ProcessedCommand.created_at < cutoff(1)
            )
        )
        db.execute(
            delete(Outbox).where(
                Outbox.scope == self.scope, Outbox.sent_at < cutoff(self.config.database.outbox_retention_days)
            )
        )
        history = cutoff(self.config.database.event_retention_days)
        sessions = select(TrackingSession.session_id).where(TrackingSession.scope == self.scope)
        db.execute(
            delete(TrackingEvent).where(
                TrackingEvent.created_at < history,
                TrackingEvent.session_id.in_(sessions),
                TrackingEvent.event_id.not_in(select(Outbox.event_id)),
            )
        )
        db.execute(
            delete(TrackingSession).where(
                TrackingSession.scope == self.scope,
                TrackingSession.exited_at < history,
                TrackingSession.session_id.not_in(select(TrackingEvent.session_id)),
            )
        )
