"""Thread-safe Finite State Machine (FSM) and telemetry store for RobRun Raid Guard."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Optional

from src.core.logger import AppLogger


class GuardState(str, Enum):
    """Strict guard lifecycle states."""

    IDLE = "IDLE"
    PREPARING = "PREPARING"
    LAUNCHING = "LAUNCHING"
    CONNECTING = "CONNECTING"
    MONITORING = "MONITORING"
    RECONNECTING = "RECONNECTING"
    STOPPING = "STOPPING"


STATE_LABELS_RU: dict[GuardState, str] = {
    GuardState.IDLE: "Ожидание",
    GuardState.PREPARING: "Подготовка",
    GuardState.LAUNCHING: "Запуск игры",
    GuardState.CONNECTING: "Подключение",
    GuardState.MONITORING: "Дежурство",
    GuardState.RECONNECTING: "Реконнект",
    GuardState.STOPPING: "Остановка",
}

ALLOWED_TRANSITIONS: dict[GuardState, set[GuardState]] = {
    GuardState.IDLE: {GuardState.PREPARING},
    GuardState.PREPARING: {GuardState.LAUNCHING, GuardState.STOPPING},
    GuardState.LAUNCHING: {GuardState.CONNECTING, GuardState.RECONNECTING, GuardState.STOPPING},
    GuardState.CONNECTING: {GuardState.MONITORING, GuardState.RECONNECTING, GuardState.STOPPING},
    GuardState.MONITORING: {GuardState.RECONNECTING, GuardState.STOPPING},
    GuardState.RECONNECTING: {
        GuardState.LAUNCHING,
        GuardState.CONNECTING,
        GuardState.MONITORING,
        GuardState.STOPPING,
    },
    GuardState.STOPPING: {GuardState.IDLE},
}


class StateTransitionError(RuntimeError):
    """Raised when an illegal FSM state transition is requested."""


def format_uptime(seconds: int) -> str:
    """Format elapsed seconds as HH:MM:SS."""
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class GuardStateMachine:
    """Thread-safe FSM enforcing strict state transitions and runtime telemetry."""

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger
        self._lock = threading.RLock()
        self._state: GuardState = GuardState.IDLE
        self._observers: list[Callable[[GuardState, GuardState, dict[str, Any]], None]] = []

        self.stop_event = threading.Event()
        self.force_reconnect_event = threading.Event()

        # Session telemetry
        self._started_monotonic: Optional[float] = None
        self._started_wall: Optional[str] = None
        self._reconnect_count: int = 0
        self._current_reconnect_attempt: int = 0
        self._total_checks: int = 0
        self._last_check_time: Optional[str] = None
        self._last_raid_score: float = 0.0
        self._last_raid_alert_time: Optional[str] = None
        self._alerts_paused: bool = False
        self._game_status: str = "Не запущена"
        self._config_status: str = "Оригинал"
        self._audio_muted: bool = False
        self._power_awake: bool = False
        self._last_error: str = ""

    @property
    def state(self) -> GuardState:
        with self._lock:
            return self._state

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._state != GuardState.IDLE

    @property
    def alerts_paused(self) -> bool:
        with self._lock:
            return self._alerts_paused

    def subscribe(
        self,
        callback: Callable[[GuardState, GuardState, dict[str, Any]], None],
    ) -> None:
        with self._lock:
            self._observers.append(callback)

    def can_transition(self, target: GuardState) -> bool:
        with self._lock:
            return target in ALLOWED_TRANSITIONS[self._state]

    def transition(self, target: GuardState, reason: str = "") -> GuardState:
        """Perform a validated state transition and notify observers."""
        with self._lock:
            prev = self._state
            if prev == target:
                return prev
            if target not in ALLOWED_TRANSITIONS[prev]:
                raise StateTransitionError(
                    f"Недопустимый переход состояния FSM: {prev.value} -> {target.value}"
                )

            self._state = target
            if target == GuardState.PREPARING:
                self._started_monotonic = time.monotonic()
                self._started_wall = datetime.now().strftime("%H:%M:%S")
                self._reconnect_count = 0
                self._current_reconnect_attempt = 0
                self._total_checks = 0
                self._last_check_time = None
                self._last_raid_score = 0.0
                self._last_error = ""
                self.stop_event.clear()
                self.force_reconnect_event.clear()
            elif target == GuardState.IDLE:
                self._started_monotonic = None
                self._current_reconnect_attempt = 0
                self._game_status = "Не запущена"
                self.stop_event.clear()
                self.force_reconnect_event.clear()

            snap = self.snapshot()
            observers = list(self._observers)

        if self._logger:
            suffix = f" ({reason})" if reason else ""
            self._logger.info(
                f"Состояние: {STATE_LABELS_RU[prev]} -> {STATE_LABELS_RU[target]}{suffix}",
                source="fsm",
            )

        for callback in observers:
            try:
                callback(prev, target, snap)
            except Exception:
                pass
        return target

    def request_stop(self) -> None:
        """Signal any waiting loops to unwind immediately."""
        self.stop_event.set()

    def request_force_reconnect(self) -> bool:
        """Trigger a manual reconnect cycle if currently monitoring or connecting."""
        with self._lock:
            if self._state not in {GuardState.MONITORING, GuardState.CONNECTING}:
                return False
            self.force_reconnect_event.set()
            return True

    def wait_or_stop(self, seconds: float) -> bool:
        """Sleep up to `seconds`, waking early if stop_event is set. Returns True if stopping."""
        if seconds <= 0:
            return self.stop_event.is_set()
        return self.stop_event.wait(timeout=seconds)

    def wait_step(self, seconds: float) -> bool:
        """Sleep in short slices, waking early on stop OR force_reconnect."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                return True
            if self.force_reconnect_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            self.stop_event.wait(timeout=min(0.25, max(0.01, remaining)))
        return self.stop_event.is_set()

    def set_alerts_paused(self, paused: bool) -> None:
        with self._lock:
            self._alerts_paused = bool(paused)
            snap = self.snapshot()
            state = self._state
            observers = list(self._observers)
        for callback in observers:
            try:
                callback(state, state, snap)
            except Exception:
                pass

    def set_game_status(self, status: str) -> None:
        with self._lock:
            self._game_status = status

    def set_config_status(self, temporary_active: bool) -> None:
        with self._lock:
            self._config_status = "Временный" if temporary_active else "Оригинал"

    def set_audio_muted(self, muted: bool) -> None:
        with self._lock:
            self._audio_muted = bool(muted)

    def set_power_awake(self, awake: bool) -> None:
        with self._lock:
            self._power_awake = bool(awake)

    def set_last_error(self, message: str) -> None:
        with self._lock:
            self._last_error = str(message)

    def record_check(self, raid_score: float = 0.0) -> None:
        with self._lock:
            self._total_checks += 1
            self._last_check_time = datetime.now().strftime("%H:%M:%S")
            self._last_raid_score = round(float(raid_score), 4)

    def record_raid_alert(self, score: float) -> None:
        with self._lock:
            self._last_raid_score = round(float(score), 4)
            self._last_raid_alert_time = datetime.now().strftime("%H:%M:%S")

    def increment_reconnects(self, attempt: int = 0) -> int:
        with self._lock:
            self._reconnect_count += 1
            self._current_reconnect_attempt = attempt
            return self._reconnect_count

    def set_reconnect_attempt(self, attempt: int) -> None:
        with self._lock:
            self._current_reconnect_attempt = max(0, int(attempt))

    def snapshot(self) -> dict[str, Any]:
        """Return thread-safe JSON-serializable telemetry snapshot."""
        with self._lock:
            uptime_sec = (
                int(time.monotonic() - self._started_monotonic)
                if self._started_monotonic is not None and self._state != GuardState.IDLE
                else 0
            )
            return {
                "state": self._state.value,
                "state_label": STATE_LABELS_RU[self._state],
                "is_active": self._state != GuardState.IDLE,
                "started_wall": self._started_wall,
                "uptime_sec": uptime_sec,
                "uptime_formatted": format_uptime(uptime_sec),
                "reconnect_count": self._reconnect_count,
                "current_reconnect_attempt": self._current_reconnect_attempt,
                "total_checks": self._total_checks,
                "last_check_time": self._last_check_time or "—",
                "last_raid_score": self._last_raid_score,
                "last_raid_alert_time": self._last_raid_alert_time or "—",
                "alerts_paused": self._alerts_paused,
                "game_status": self._game_status,
                "config_status": self._config_status,
                "audio_muted": self._audio_muted,
                "power_awake": self._power_awake,
                "last_error": self._last_error,
            }
