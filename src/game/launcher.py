"""ROB RUN process launcher, Win32 window locator, and hang detector (IsHungAppWindow)."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil

from src.core.config_store import GameSettings
from src.core.logger import AppLogger

WM_NULL = 0x0000
WM_CLOSE = 0x0010
SMTO_ABORTIFHUNG = 0x0002
SW_RESTORE = 9


@dataclass(frozen=True)
class WindowInfo:
    """Metadata and screen bounding box of the game window."""

    hwnd: int
    pid: int
    title: str
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def rect_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class GameHealth:
    """Snapshot of the game process and window responsiveness."""

    running: bool
    pids: list[int]
    window: Optional[WindowInfo]
    hung: bool
    hung_duration_sec: float


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class GameLauncher:
    """Launches ROB RUN via Steam URI or .exe and monitors process/window health."""

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger
        self._hung_since: Optional[float] = None

    def reset_hang_tracker(self) -> None:
        self._hung_since = None

    def launch(self, settings: GameSettings, extra_args: Optional[list[str]] = None) -> bool:
        """Start ROB RUN via configured Steam URI or executable path."""
        self.reset_hang_tracker()
        args = list(extra_args or [])

        if settings.launch_mode == "steam":
            uri = settings.steam_uri.strip()
            if not uri:
                if self._logger:
                    self._logger.error(
                        "Не указан Steam URI (например steam://rungameid/...).",
                        source="launcher",
                    )
                return False
            if args and self._logger:
                self._logger.info(
                    "При запуске через Steam URI дополнительные аргументы применяются "
                    "через параметры запуска Steam или режим .exe.",
                    source="launcher",
                )
            try:
                if sys.platform == "win32":
                    os.startfile(uri)  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["xdg-open", uri], close_fds=True)
                if self._logger:
                    self._logger.info(f"Запуск игры через Steam URI: {uri}", source="launcher")
                return True
            except Exception as exc:
                if self._logger:
                    self._logger.error(f"Ошибка запуска Steam URI ({uri}): {exc}", source="launcher")
                return False

        exe_raw = settings.exe_path.strip()
        if not exe_raw:
            if self._logger:
                self._logger.error(
                    "Не указан путь к исполняемому файлу (.exe) игры ROB RUN.",
                    source="launcher",
                )
            return False

        exe_path = Path(os.path.expandvars(exe_raw)).expanduser()
        if not exe_path.exists() or not exe_path.is_file():
            if self._logger:
                self._logger.error(f"Файл игры не найден: {exe_path}", source="launcher")
            return False

        cmd = [str(exe_path), *args]
        try:
            creation_flags = 0
            if sys.platform == "win32":
                creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0)
            subprocess.Popen(
                cmd,
                cwd=str(exe_path.parent),
                creationflags=creation_flags,
                close_fds=True,
            )
            if self._logger:
                arg_text = f" {' '.join(args)}" if args else ""
                self._logger.info(f"Запуск игры: {exe_path.name}{arg_text}", source="launcher")
            return True
        except Exception as exc:
            if self._logger:
                self._logger.error(f"Ошибка запуска {exe_path}: {exc}", source="launcher")
            return False

    def find_game_processes(self, settings: GameSettings) -> list[psutil.Process]:
        """Return all active psutil.Process instances matching ROB RUN."""
        target_names: set[str] = set()
        if settings.process_name.strip():
            pname = settings.process_name.strip().lower()
            target_names.add(pname)
            if pname.endswith(".exe"):
                target_names.add(pname[:-4])
            else:
                target_names.add(pname + ".exe")

        exe_resolved: Optional[str] = None
        if settings.exe_path.strip():
            exe_path = Path(os.path.expandvars(settings.exe_path.strip())).expanduser()
            target_names.add(exe_path.name.lower())
            target_names.add(exe_path.stem.lower())
            try:
                exe_resolved = str(exe_path.resolve()).lower()
            except OSError:
                exe_resolved = str(exe_path).lower()

        matches: list[psutil.Process] = []
        for proc in psutil.process_iter(["pid", "name", "exe", "status"]):
            try:
                info = proc.info
                if info.get("status") == psutil.STATUS_ZOMBIE:
                    continue
                name = (info.get("name") or "").lower()
                proc_exe = (info.get("exe") or "").lower()
                if name in target_names or (exe_resolved and proc_exe == exe_resolved):
                    matches.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return matches

    def is_game_running(self, settings: GameSettings) -> bool:
        return len(self.find_game_processes(settings)) > 0

    def find_game_window(
        self,
        settings: GameSettings,
        pids: Optional[list[int]] = None,
    ) -> Optional[WindowInfo]:
        """Locate the primary visible top-level Win32 window belonging to ROB RUN."""
        if sys.platform != "win32":
            return None

        target_pids = set(pids if pids is not None else [p.pid for p in self.find_game_processes(settings)])
        title_hint = settings.window_title_hint.strip().lower()
        if not target_pids and not title_hint:
            return None

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        candidates: list[WindowInfo] = []

        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _enum_callback(hwnd: int, _lparam: int) -> bool:
            try:
                hwnd_ptr = ctypes.c_void_p(hwnd)
                if not user32.IsWindowVisible(hwnd_ptr):
                    return True
                proc_id = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd_ptr, ctypes.byref(proc_id))
                pid_val = int(proc_id.value)

                length = user32.GetWindowTextLengthW(hwnd_ptr)
                title = ""
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd_ptr, buf, length + 1)
                    title = buf.value

                pid_match = pid_val in target_pids
                title_match = bool(title_hint and title and title_hint in title.lower())
                if not pid_match and not (not target_pids and title_match):
                    return True

                rect = _RECT()
                if not user32.GetWindowRect(hwnd_ptr, ctypes.byref(rect)):
                    return True
                width = rect.right - rect.left
                height = rect.bottom - rect.top
                if width < 100 or height < 100:
                    return True

                candidates.append(
                    WindowInfo(
                        hwnd=int(hwnd),
                        pid=pid_val,
                        title=title,
                        left=int(rect.left),
                        top=int(rect.top),
                        right=int(rect.right),
                        bottom=int(rect.bottom),
                    )
                )
            except Exception:
                pass
            return True

        try:
            user32.EnumWindows(enum_proc_type(_enum_callback), 0)
        except Exception:
            return None

        if not candidates:
            return None

        # Prefer windows matching the title hint and with largest area
        candidates.sort(
            key=lambda w: (
                1 if (title_hint and title_hint in w.title.lower()) else 0,
                w.width * w.height,
            ),
            reverse=True,
        )
        return candidates[0]

    def is_window_hung(self, hwnd: int) -> bool:
        """Check responsiveness via Win32 IsHungAppWindow and SendMessageTimeoutW."""
        if sys.platform != "win32" or not hwnd:
            return False
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            if bool(user32.IsHungAppWindow(ctypes.c_void_p(hwnd))):
                return True

            result_ptr = ctypes.c_ulonglong(0)
            ok = user32.SendMessageTimeoutW(
                ctypes.c_void_p(hwnd),
                WM_NULL,
                0,
                0,
                SMTO_ABORTIFHUNG,
                2000,
                ctypes.byref(result_ptr),
            )
            return ok == 0
        except Exception:
            return False

    def check_health(self, settings: GameSettings) -> GameHealth:
        """Return live process, window, and sustained hang status."""
        procs = self.find_game_processes(settings)
        pids = [p.pid for p in procs]
        if not pids:
            self._hung_since = None
            return GameHealth(
                running=False,
                pids=[],
                window=None,
                hung=False,
                hung_duration_sec=0.0,
            )

        window = self.find_game_window(settings, pids=pids)
        now = time.monotonic()
        currently_hung = bool(window and self.is_window_hung(window.hwnd))

        if currently_hung:
            if self._hung_since is None:
                self._hung_since = now
            duration = now - self._hung_since
        else:
            self._hung_since = None
            duration = 0.0

        is_sustained_hang = duration >= float(settings.hang_timeout_sec)
        return GameHealth(
            running=True,
            pids=pids,
            window=window,
            hung=is_sustained_hang,
            hung_duration_sec=round(duration, 1),
        )

    def focus_window(self, hwnd: int) -> bool:
        """Restore (if minimized) and focus the game window on Windows."""
        if sys.platform != "win32" or not hwnd:
            return False
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            if user32.IsIconic(ctypes.c_void_p(hwnd)):
                user32.ShowWindow(ctypes.c_void_p(hwnd), SW_RESTORE)
            user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            return True
        except Exception:
            return False

    def terminate_game(self, settings: GameSettings, grace_timeout: float = 8.0) -> bool:
        """Gracefully close ROB RUN (WM_CLOSE -> terminate -> kill)."""
        procs = self.find_game_processes(settings)
        if not procs:
            self.reset_hang_tracker()
            return True

        pids = [p.pid for p in procs]
        if sys.platform == "win32":
            window = self.find_game_window(settings, pids=pids)
            if window:
                try:
                    ctypes.windll.user32.PostMessageW(  # type: ignore[attr-defined]
                        ctypes.c_void_p(window.hwnd),
                        WM_CLOSE,
                        0,
                        0,
                    )
                except Exception:
                    pass

        gone, alive = psutil.wait_procs(procs, timeout=grace_timeout / 2.0)
        if alive:
            for proc in alive:
                try:
                    proc.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            _, alive = psutil.wait_procs(alive, timeout=grace_timeout / 2.0)

        if alive:
            for proc in alive:
                try:
                    proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            psutil.wait_procs(alive, timeout=2.0)

        self.reset_hang_tracker()
        still_running = self.is_game_running(settings)
        if self._logger:
            if not still_running:
                self._logger.info("Процесс игры ROB RUN завершён.", source="launcher")
            else:
                self._logger.warn("Не удалось полностью завершить процесс игры.", source="launcher")
        return not still_running
