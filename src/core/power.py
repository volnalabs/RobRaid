"""Windows power management via Win32 SetThreadExecutionState and suspend support."""

from __future__ import annotations

import ctypes
import subprocess
import sys
import threading
from typing import Optional

from src.core.logger import AppLogger

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_AWAYMODE_REQUIRED = 0x00000040


class PowerManager:
    """
    Prevents Windows sleep and display lock while guarding is active.

    Because Win32 SetThreadExecutionState is bound to the calling thread, this class runs
    a dedicated lightweight keeper thread so acquiring and releasing the execution state
    always occur on the exact same OS thread regardless of which caller initiates stop.
    """

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._active = False
        self._keep_display = True

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def prevent_sleep(self, keep_display_awake: bool = True) -> bool:
        """Enable Windows anti-sleep and anti-lock execution state."""
        with self._lock:
            if self._active and self._worker and self._worker.is_alive():
                return True
            self._keep_display = keep_display_awake
            self._stop_event.clear()
            self._active = True
            self._worker = threading.Thread(
                target=self._keeper_loop,
                name="PowerKeeperThread",
                daemon=True,
            )
            self._worker.start()

        if self._logger:
            self._logger.info(
                "Режим анти-сна Windows активирован (SetThreadExecutionState).",
                source="power",
            )
        return True

    def restore_normal_power(self) -> None:
        """Release anti-sleep flags and restore normal Windows power policy."""
        worker: Optional[threading.Thread]
        was_active: bool
        with self._lock:
            was_active = self._active
            self._active = False
            self._stop_event.set()
            worker = self._worker
            self._worker = None

        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)

        # Also clear flags defensively on current thread if on Windows
        self._call_set_execution_state(ES_CONTINUOUS)

        if was_active and self._logger:
            self._logger.info(
                "Обычный режим электропитания Windows восстановлен.",
                source="power",
            )

    def sleep_computer(self) -> bool:
        """Restore execution state and suspend Windows PC to sleep."""
        self.restore_normal_power()
        if sys.platform != "win32":
            if self._logger:
                self._logger.warn(
                    "Команда перехода ПК в сон доступна только на Windows.",
                    source="power",
                )
            return False

        try:
            powrprof = ctypes.windll.powrprof  # type: ignore[attr-defined]
            powrprof.SetSuspendState.argtypes = [ctypes.c_bool, ctypes.c_bool, ctypes.c_bool]
            powrprof.SetSuspendState.restype = ctypes.c_bool
            result = powrprof.SetSuspendState(False, False, False)
            if result:
                return True
        except Exception as exc:
            if self._logger:
                self._logger.warn(
                    f"SetSuspendState вернул ошибку ({exc}), пробуем rundll32...",
                    source="power",
                )

        try:
            subprocess.Popen(
                ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
                close_fds=True,
            )
            return True
        except Exception as exc:
            if self._logger:
                self._logger.error(f"Не удалось перевести ПК в сон: {exc}", source="power")
            return False

    def _keeper_loop(self) -> None:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        if self._keep_display:
            flags |= ES_DISPLAY_REQUIRED

        pulse_flags = ES_SYSTEM_REQUIRED | (ES_DISPLAY_REQUIRED if self._keep_display else 0)

        self._call_set_execution_state(flags)
        try:
            while not self._stop_event.wait(timeout=30.0):
                self._call_set_execution_state(flags)
                self._call_set_execution_state(pulse_flags)
        finally:
            self._call_set_execution_state(ES_CONTINUOUS)

    def _call_set_execution_state(self, flags: int) -> bool:
        if sys.platform != "win32":
            return False
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint]
            kernel32.SetThreadExecutionState.restype = ctypes.c_uint
            prev = kernel32.SetThreadExecutionState(flags)
            return prev != 0
        except Exception as exc:
            if self._logger:
                self._logger.warn(
                    f"Ошибка вызова SetThreadExecutionState: {exc}",
                    source="power",
                )
            return False
