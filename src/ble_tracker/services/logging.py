"""One non-blocking producer and a single writer for console and UTC JSONL files."""

import asyncio
import json
import logging
import logging.handlers
import queue
import re
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TextIO

from ..config import Logging
from ..utils.context import generate_trace_id, get_trace_id

_NAME = re.compile(r"ble-tracker\.(\d{4}-\d{2}-\d{2})\.(\d+)\.jsonl")
_SECRET = re.compile(r"""(?ix)
    password | passwd | token | secret | authorization | bearer\s | api[_-]?key |
    private[ _-]?key | -----BEGIN | ://[^/\s]+:[^/\s]+@
""")
_BANNER_WIDTH = 71


def startup_banner(version: str, gateway_id: str, site_id: str, source: str, profile: str) -> str:
    inner = _BANNER_WIDTH - 2

    def row(text: str) -> str:
        return "+" + text.center(inner) + "+"

    edge = "+" + "-" * inner + "+"
    return "\n".join(
        (
            edge,
            row("BLE Beacon Tracking System"),
            row(f"Version {version}"),
            edge,
            f"Gateway={gateway_id} | site={site_id} | source={source} | profile={profile}",
        )
    )


_FIELDS = (
    "event",
    "device_count",
    "advertisement_count",
    "beacon_count",
    "top_beacons",
    "topic",
    "qos",
    "retain",
    "profile",
    "source",
    "site_id",
    "version",
    "duration_ms",
    "event_id",
    "request_id",
    "session_id",
    "exit_reason",
    "short_return",
    "estimated_duration_ms",
    "error_type",
    "attempt",
    "reason_code",
    "dropped",
    "count",
    "mid",
)


class RecordQueue(logging.handlers.QueueHandler):
    def __init__(self, gateway_id: str):
        super().__init__(queue.Queue(maxsize=4096))
        self.gateway_id = gateway_id
        self.fallback = get_trace_id() or generate_trace_id()
        self.dropped = 0

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # Format here: the listener thread has no access to the producer context.
        result = super().prepare(record)
        result.trace_id = get_trace_id() or self.fallback
        result.gateway_id = self.gateway_id
        if _SECRET.search(result.getMessage()):
            result.msg = "[redacted]"
        if self.dropped:
            result.dropped = self.dropped
        return result

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
            self.dropped = 0
        except queue.Full:
            self.dropped += 1


class ConsoleFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        if getattr(record, "event", None) == "gateway.starting":
            return startup_banner(
                str(getattr(record, "version", "")),
                str(getattr(record, "gateway_id", "")),
                str(getattr(record, "site_id", "")),
                str(getattr(record, "source", "")),
                str(getattr(record, "profile", "")),
            )
        top = getattr(record, "top_beacons", None)
        if not top:
            return message
        lines = [
            message,
            f"  Top {len(top)} iBeacons by latest RSSI",
            f"  {'#':>2}  {'UUID':36}  {'Major':>5}  {'Minor':>5}  {'RSSI (dBm)':>10}  {'Median':>6}  {'Samples':>7}",
        ]
        for rank, row in enumerate(top, 1):
            lines.append(
                f"  {rank:2}  {row['uuid']}  {row['major']:5}  {row['minor']:5}  {row['rssi']:10}  "
                f"{row['median_rssi']:6.1f}  {row['sample_count']:7}"
            )
        return "\n".join(lines)


class JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        result = {
            "timestamp": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "trace_id": vars(record)["trace_id"],
            "gateway_id": vars(record)["gateway_id"],
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in _FIELDS:
            if key in vars(record):
                value = vars(record)[key]
                result[key] = "[redacted]" if _SECRET.search(str(value)) else value
        return json.dumps(result, ensure_ascii=False, default=str)


class DailyFiles(logging.Handler):
    """Date-based files avoid renaming an open file on Windows."""

    def __init__(self, directory: Path, config: Logging):
        super().__init__()
        self.directory = directory
        directory.mkdir(exist_ok=True, parents=True)
        self.max_bytes = config.max_file_size_mb * 1024**2
        self.retention_days = config.retention_days
        self.stream: TextIO | None = None
        self.day = ""
        self.part = 0
        self.setFormatter(JSONFormatter())

    def _close_file(self):
        if self.stream:
            self.stream.close()
            self.stream = None

    def cleanup(self, today: date | None = None):
        today = today or datetime.now(UTC).date()
        cutoff = (today - timedelta(days=self.retention_days - 1)).isoformat()
        self.acquire()
        try:
            if self.day < today.isoformat():
                self._close_file()
            for path in self.directory.glob("ble-tracker.*.jsonl"):
                match = _NAME.fullmatch(path.name)
                if not match or match[1] >= cutoff or path.is_symlink() or not path.is_file():
                    continue
                try:
                    date.fromisoformat(match[1])
                    path.unlink()
                except ValueError:
                    continue
                except OSError:
                    logging.getLogger(__name__).warning("Log archive cleanup failed")
        finally:
            self.release()

    def _open(self, day: str, size: int) -> TextIO:
        if day != self.day:
            self._close_file()
            self.day = day
            self.part = max(
                (
                    int(m[2])
                    for p in self.directory.glob(f"ble-tracker.{day}.*.jsonl")
                    if (m := _NAME.fullmatch(p.name))
                ),
                default=0,
            )
        while True:
            if self.stream is None:
                path = self.directory / f"ble-tracker.{day}.{self.part:04d}.jsonl"
                if path.is_symlink():
                    raise OSError("Unexpected log symlink")
                self.stream = path.open("a", encoding="utf-8", newline="\n")
            if not self.stream.tell() or self.stream.tell() + size <= self.max_bytes:
                return self.stream
            self._close_file()
            self.part += 1

    def emit(self, record: logging.LogRecord):
        try:
            line = self.format(record) + "\n"
            day = datetime.fromtimestamp(record.created, UTC).date().isoformat()
            stream = self._open(day, len(line.encode()))
            stream.write(line)
            stream.flush()
        except ValueError, TypeError, OSError:
            self.handleError(record)

    def close(self):
        self._close_file()
        super().close()


class Listener(logging.handlers.QueueListener):
    def enqueue_sentinel(self):
        # The default put_nowait can fail on a full queue during shutdown.
        while True:
            try:
                return super().enqueue_sentinel()
            except queue.Full:
                time.sleep(0.01)


class LogService:
    def __init__(self, config: Logging, root: Path, gateway_id: str):
        self.files = DailyFiles(root / config.directory, config) if config.file_enabled else None
        self.interval = config.cleanup_interval_hours * 3600
        self.producer = RecordQueue(gateway_id)
        self.handlers: list[logging.Handler] = []
        if config.console_enabled:
            console = logging.StreamHandler(sys.stderr)
            console.setFormatter(
                ConsoleFormatter(
                    "%(asctime)s %(levelname)s [%(trace_id)s] %(name)s %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            self.handlers.append(console)
        if self.files:
            self.handlers.append(self.files)
        self.listener = Listener(self.producer.queue, *self.handlers)
        self.logger = logging.getLogger()
        self.old_level = self.logger.level
        self.logger.setLevel(config.level)
        self.logger.addHandler(self.producer)
        self.listener.start()
        self.cleanup()

    def cleanup(self):
        if self.files:
            try:
                self.files.cleanup()
            except OSError:
                self.logger.warning("Cannot enumerate log files")

    async def maintain(self):
        while True:
            await asyncio.sleep(self.interval)
            await asyncio.to_thread(self.cleanup)

    def close(self):
        self.logger.removeHandler(self.producer)
        self.logger.setLevel(self.old_level)
        self.listener.stop()
        for handler in self.handlers:
            handler.close()
