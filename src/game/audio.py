"""Per-process Windows audio mute controller using pycaw (strictly game process only)."""

from __future__ import annotations

import contextlib
import sys
import threading
import time
from typing import Iterator, Optional

from src.core.logger import AppLogger

if sys.platform == "win32":
    try:
        import comtypes
        from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume

        _PYCAW_AVAILABLE = True
    except ImportError:
        comtypes = None  # type: ignore[assignment]
        AudioUtilities = None  # type: ignore[assignment]
        ISimpleAudioVolume = None  # type: ignore[assignment]
        _PYCAW_AVAILABLE = False
else:
    comtypes = None  # type: ignore[assignment]
    AudioUtilities = None  # type: ignore[assignment]
    ISimpleAudioVolume = None  # type: ignore[assignment]
    _PYCAW_AVAILABLE = False


@contextlib.contextmanager
def _com_apartment() -> Iterator[None]:
    """Initialize and safely uninitialize COM on the current worker thread."""
    if not _PYCAW_AVAILABLE or comtypes is None:
        yield
        return
    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
    except OSError:
        # COM may already be initialized in another apartment mode on this thread
        initialized = False
    try:
        yield
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


class GameAudioController:
    """
    Mutes strictly the ROB RUN process audio session via Windows Core Audio (pycaw).

    System master volume and all other applications remain completely untouched.
    """

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger
        self._lock = threading.Lock()
        # Maps PID -> original mute state prior to RobRun Raid Guard muting it
        self._muted_pids: dict[int, bool] = {}

    @property
    def is_muted(self) -> bool:
        with self._lock:
            return bool(self._muted_pids)

    def mute_game(
        self,
        pids: list[int],
        process_name: str,
        wait_sec: float = 10.0,
        stop_event: Optional[threading.Event] = None,
    ) -> bool:
        """Wait briefly for the game's WASAPI audio session and mute strictly that process."""
        if not _PYCAW_AVAILABLE:
            if self._logger:
                self._logger.warn(
                    "Модуль pycaw недоступен на текущей платформе — глушение звука пропущено.",
                    source="audio",
                )
            return False

        deadline = time.monotonic() + max(0.0, wait_sec)
        while True:
            if self._apply_mute_state(pids, process_name, mute=True):
                if self._logger:
                    self._logger.info(
                        f"Звук процесса игры ({process_name}) отключён через pycaw.",
                        source="audio",
                    )
                return True
            if time.monotonic() >= deadline:
                break
            if stop_event and stop_event.wait(timeout=0.75):
                return False
            if not stop_event:
                time.sleep(0.75)

        if self._logger:
            self._logger.warn(
                "Аудиосессия игры пока не появилась — повторная попытка при следующем скане.",
                source="audio",
            )
        return False

    def ensure_muted(self, pids: list[int], process_name: str) -> bool:
        """Non-blocking re-check to mute newly spawned game audio sessions."""
        if not _PYCAW_AVAILABLE:
            return False
        return self._apply_mute_state(pids, process_name, mute=True)

    def unmute_game(self, pids: list[int], process_name: str) -> bool:
        """Restore audio mute state strictly for the game process sessions we touched."""
        if not _PYCAW_AVAILABLE:
            with self._lock:
                self._muted_pids.clear()
            return False

        restored = self._apply_mute_state(pids, process_name, mute=False)
        with self._lock:
            self._muted_pids.clear()

        if restored and self._logger:
            self._logger.info(
                f"Звук процесса игры ({process_name}) восстановлен.",
                source="audio",
            )
        return restored

    def _apply_mute_state(
        self,
        pids: list[int],
        process_name: str,
        mute: bool,
    ) -> bool:
        if not _PYCAW_AVAILABLE or AudioUtilities is None or ISimpleAudioVolume is None:
            return False

        target_pids = set(pids)
        target_name = process_name.strip().lower()
        target_stem = target_name[:-4] if target_name.endswith(".exe") else target_name
        affected = False

        with _com_apartment():
            try:
                sessions = AudioUtilities.GetAllSessions()
            except Exception as exc:
                if self._logger:
                    self._logger.debug(f"pycaw GetAllSessions ошибка: {exc}", source="audio")
                return False

            for session in sessions:
                proc = getattr(session, "Process", None)
                if proc is None:
                    continue
                try:
                    spid = int(proc.pid)
                    sname = (proc.name() or "").lower()
                except Exception:
                    continue

                name_match = bool(
                    target_name and (sname == target_name or sname == f"{target_stem}.exe")
                )
                pid_match = spid in target_pids
                if not (pid_match or name_match):
                    continue

                try:
                    volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                    if mute:
                        with self._lock:
                            if spid not in self._muted_pids:
                                prev_muted = bool(volume.GetMute())
                                self._muted_pids[spid] = prev_muted
                        volume.SetMute(1, None)
                        affected = True
                    else:
                        with self._lock:
                            prev_muted = self._muted_pids.get(spid, False)
                        volume.SetMute(1 if prev_muted else 0, None)
                        affected = True
                except Exception as exc:
                    if self._logger:
                        self._logger.debug(
                            f"Не удалось изменить mute для PID={spid}: {exc}",
                            source="audio",
                        )
        return affected
