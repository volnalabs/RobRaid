"""Thread-safe ring-buffer logger with rotating file persistence and UI event streaming."""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from src.core.config_store import get_logs_dir

MAX_RING_BUFFER = 2000
MAX_LOG_FILE_BYTES = 5 * 1024 * 1024  # 5 MB


@dataclass(frozen=True)
class LogEntry:
    """Single structured log event."""

    id: int
    timestamp: str
    iso_time: str
    level: str  # INFO | WARN | SECURITY | ERROR | DEBUG
    source: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def format_line(self) -> str:
        return f"[{self.iso_time}] [{self.level:<8}] [{self.source}] {self.message}"


class AppLogger:
    """Thread-safe application logger supporting ring buffer, file rotation, filtering, and export."""

    def __init__(
        self,
        log_file: Optional[Path] = None,
        maxlen: int = MAX_RING_BUFFER,
    ) -> None:
        self._log_file = log_file or (get_logs_dir() / "guard.log")
        self._log_file.parent.mkdir(parents=True, exist_ok=True)
        self._buffer: deque[LogEntry] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._next_id = 1
        self._subscribers: list[Callable[[LogEntry], None]] = []

    @property
    def log_file(self) -> Path:
        return self._log_file

    def subscribe(self, callback: Callable[[LogEntry], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def log(self, level: str, message: str, source: str = "system") -> LogEntry:
        normalized_level = level.upper()
        if normalized_level not in {"INFO", "WARN", "SECURITY", "ERROR", "DEBUG"}:
            normalized_level = "INFO"

        now = datetime.now()
        with self._lock:
            entry = LogEntry(
                id=self._next_id,
                timestamp=now.strftime("%H:%M:%S"),
                iso_time=now.strftime("%Y-%m-%d %H:%M:%S"),
                level=normalized_level,
                source=source,
                message=str(message),
            )
            self._next_id += 1
            self._buffer.append(entry)
            self._append_to_file_locked(entry)
            subscribers = list(self._subscribers)

        for callback in subscribers:
            try:
                callback(entry)
            except Exception:
                pass
        return entry

    def info(self, message: str, source: str = "system") -> LogEntry:
        return self.log("INFO", message, source=source)

    def warn(self, message: str, source: str = "system") -> LogEntry:
        return self.log("WARN", message, source=source)

    def security(self, message: str, source: str = "security") -> LogEntry:
        return self.log("SECURITY", message, source=source)

    def error(self, message: str, source: str = "system") -> LogEntry:
        return self.log("ERROR", message, source=source)

    def debug(self, message: str, source: str = "system") -> LogEntry:
        return self.log("DEBUG", message, source=source)

    def get_entries(
        self,
        level_filter: str = "ALL",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        normalized = (level_filter or "ALL").upper()
        with self._lock:
            items = list(self._buffer)

        if normalized != "ALL":
            items = [e for e in items if e.level == normalized]

        if limit > 0 and len(items) > limit:
            items = items[-limit:]
        return [e.to_dict() for e in items]

    def get_recent(self, count: int = 5) -> list[dict[str, Any]]:
        with self._lock:
            items = [e for e in self._buffer if e.level != "DEBUG"]
        if count > 0 and len(items) > count:
            items = items[-count:]
        return [e.to_dict() for e in items]

    def clear_buffer(self) -> None:
        with self._lock:
            self._buffer.clear()

    def export_text(self, target_path: Path, level_filter: str = "ALL") -> Path:
        """Export filtered ring buffer entries to a UTF-8 .txt file."""
        normalized = (level_filter or "ALL").upper()
        with self._lock:
            items = list(self._buffer)
        if normalized != "ALL":
            items = [e for e in items if e.level == normalized]

        target_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [entry.format_line() for entry in items]
        content = "\n".join(lines) + ("\n" if lines else "")
        target_path.write_text(content, encoding="utf-8", errors="replace")
        return target_path

    def _append_to_file_locked(self, entry: LogEntry) -> None:
        try:
            if self._log_file.exists() and self._log_file.stat().st_size >= MAX_LOG_FILE_BYTES:
                rotated = self._log_file.with_name(f"{self._log_file.name}.1")
                if rotated.exists():
                    rotated.unlink(missing_ok=True)
                self._log_file.replace(rotated)
            with self._log_file.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(entry.format_line() + "\n")
        except OSError:
            pass
