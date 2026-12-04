"""Configuration persistence and PyInstaller-safe path resolution for RobRun Raid Guard."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

APP_DIR_NAME = "RobRunGuard"


def get_bundle_root() -> Path:
    """Return the root directory containing bundled read-only assets (PyInstaller _MEIPASS aware)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent.parent


def get_runtime_root() -> Path:
    """Return the directory where the executable (or project root in dev mode) resides."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def get_resource_path(relative_path: str | Path) -> Path:
    """Resolve a bundled resource path cleanly both from source and PyInstaller onefile."""
    return get_bundle_root() / Path(relative_path)


def get_app_data_dir() -> Path:
    """Return the writable per-user application data directory (%APPDATA%\\RobRunGuard on Windows)."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    app_dir = base / APP_DIR_NAME
    app_dir.mkdir(parents=True, exist_ok=True)
    return app_dir


def get_settings_path() -> Path:
    """Return path to settings.json inside app data dir."""
    return get_app_data_dir() / "settings.json"


def get_backup_dir() -> Path:
    """Return path to backup directory for original game configs."""
    backup_dir = get_app_data_dir() / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


def get_lock_path() -> Path:
    """Return path to session.lock for ConfigGuard crash-recovery."""
    return get_app_data_dir() / "session.lock"


def get_user_templates_dir() -> Path:
    """Return writable directory for user-uploaded OpenCV templates."""
    tpl_dir = get_app_data_dir() / "templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    return tpl_dir


def get_logs_dir() -> Path:
    """Return directory for persisted log files."""
    logs_dir = get_app_data_dir() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    return logs_dir


def get_screenshots_dir() -> Path:
    """Return directory for manually saved screenshots."""
    shots_dir = get_app_data_dir() / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    return shots_dir


def _clamp_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, parsed))


def _clamp_float(value: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, parsed))


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _parse_optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_chat_id_list(value: Any) -> list[int]:
    if value is None:
        return []
    raw_items: list[Any]
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.replace(";", ",").replace("\n", ",").split(",")]
    elif isinstance(value, (list, tuple, set)):
        raw_items = list(value)
    else:
        return []

    seen: set[int] = set()
    result: list[int] = []
    for item in raw_items:
        parsed = _parse_optional_int(item)
        if parsed is not None and parsed not in seen:
            seen.add(parsed)
            result.append(parsed)
    return result


@dataclass
class TelegramSettings:
    """Telegram bot credentials and strict owner-only access settings."""

    bot_token: str = ""
    bot_username: str = ""
    owner_user_id: Optional[int] = None
    alert_chat_ids: list[int] = field(default_factory=list)
    allow_sleep_command: bool = False
    pairing_allow_simple_start: bool = False

    def sanitize(self) -> None:
        self.bot_token = str(self.bot_token or "").strip()
        self.bot_username = str(self.bot_username or "").strip().lstrip("@")
        self.owner_user_id = _parse_optional_int(self.owner_user_id)
        self.alert_chat_ids = _parse_chat_id_list(self.alert_chat_ids)
        self.allow_sleep_command = _parse_bool(self.allow_sleep_command, False)
        self.pairing_allow_simple_start = _parse_bool(self.pairing_allow_simple_start, False)


@dataclass
class NotificationSettings:
    """Raid alert cadence, alarm burst, screenshot mode, and heartbeat preferences."""

    raid_cooldown_sec: int = 90
    alarm_mode: bool = True
    alarm_count: int = 4
    alarm_interval_sec: float = 2.0
    screenshot_mode: str = "full"  # "full" | "roi"
    notify_disconnect: bool = True
    notify_reconnect: bool = True
    heartbeat_enabled: bool = False
    heartbeat_interval_hours: int = 4

    def sanitize(self) -> None:
        self.raid_cooldown_sec = _clamp_int(self.raid_cooldown_sec, 90, 30, 300)
        self.alarm_mode = _parse_bool(self.alarm_mode, True)
        self.alarm_count = _clamp_int(self.alarm_count, 4, 3, 5)
        self.alarm_interval_sec = _clamp_float(self.alarm_interval_sec, 2.0, 1.0, 5.0)
        self.screenshot_mode = self.screenshot_mode if self.screenshot_mode in {"full", "roi"} else "full"
        self.notify_disconnect = _parse_bool(self.notify_disconnect, True)
        self.notify_reconnect = _parse_bool(self.notify_reconnect, True)
        self.heartbeat_enabled = _parse_bool(self.heartbeat_enabled, False)
        self.heartbeat_interval_hours = _clamp_int(self.heartbeat_interval_hours, 4, 1, 24)


@dataclass
class VisionSettings:
    """Screen capture, percentage ROI, OpenCV matching threshold, and optional HSV mask."""

    scan_interval_sec: float = 2.0
    match_threshold: float = 0.80
    disconnect_threshold: float = 0.80
    play_btn_threshold: float = 0.80
    monitor_index: int = 1
    capture_game_window: bool = True
    roi_x1: float = 25.0
    roi_y1: float = 20.0
    roi_x2: float = 75.0
    roi_y2: float = 60.0
    hsv_enabled: bool = False
    hsv_h_min: int = 0
    hsv_h_max: int = 179
    hsv_s_min: int = 80
    hsv_s_max: int = 255
    hsv_v_min: int = 80
    hsv_v_max: int = 255

    def sanitize(self) -> None:
        self.scan_interval_sec = round(_clamp_float(self.scan_interval_sec, 2.0, 1.0, 5.0), 2)
        self.match_threshold = round(_clamp_float(self.match_threshold, 0.80, 0.70, 0.95), 2)
        self.disconnect_threshold = round(_clamp_float(self.disconnect_threshold, 0.80, 0.70, 0.95), 2)
        self.play_btn_threshold = round(_clamp_float(self.play_btn_threshold, 0.80, 0.70, 0.95), 2)
        self.monitor_index = _clamp_int(self.monitor_index, 1, 1, 8)
        self.capture_game_window = _parse_bool(self.capture_game_window, True)

        self.roi_x1 = round(_clamp_float(self.roi_x1, 25.0, 0.0, 95.0), 1)
        self.roi_x2 = round(_clamp_float(self.roi_x2, 75.0, 5.0, 100.0), 1)
        if self.roi_x2 <= self.roi_x1 + 2.0:
            self.roi_x1, self.roi_x2 = 25.0, 75.0

        self.roi_y1 = round(_clamp_float(self.roi_y1, 20.0, 0.0, 95.0), 1)
        self.roi_y2 = round(_clamp_float(self.roi_y2, 60.0, 5.0, 100.0), 1)
        if self.roi_y2 <= self.roi_y1 + 2.0:
            self.roi_y1, self.roi_y2 = 20.0, 60.0

        self.hsv_enabled = _parse_bool(self.hsv_enabled, False)
        self.hsv_h_min = _clamp_int(self.hsv_h_min, 0, 0, 179)
        self.hsv_h_max = _clamp_int(self.hsv_h_max, 179, 0, 179)
        if self.hsv_h_min > self.hsv_h_max:
            self.hsv_h_min, self.hsv_h_max = self.hsv_h_max, self.hsv_h_min

        self.hsv_s_min = _clamp_int(self.hsv_s_min, 80, 0, 255)
        self.hsv_s_max = _clamp_int(self.hsv_s_max, 255, 0, 255)
        if self.hsv_s_min > self.hsv_s_max:
            self.hsv_s_min, self.hsv_s_max = self.hsv_s_max, self.hsv_s_min

        self.hsv_v_min = _clamp_int(self.hsv_v_min, 80, 0, 255)
        self.hsv_v_max = _clamp_int(self.hsv_v_max, 255, 0, 255)
        if self.hsv_v_min > self.hsv_v_max:
            self.hsv_v_min, self.hsv_v_max = self.hsv_v_max, self.hsv_v_min


@dataclass
class GameSettings:
    """ROB RUN launch options, temporary low-spec preset, audio mute, reconnect & anti-AFK."""

    launch_mode: str = "exe"  # "exe" | "steam"
    steam_uri: str = "steam://rungameid/0"
    exe_path: str = ""
    process_name: str = "RobRun.exe"
    window_title_hint: str = "ROB RUN"
    config_guard_mode: str = "both"  # "cli_args" | "config_file" | "both" | "none"
    cli_launch_args: str = (
        "-windowed -ResX=1280 -ResY=720 "
        "-screen-width 1280 -screen-height 720 -screen-fullscreen 0"
    )
    game_config_path: str = ""
    custom_preset_path: str = ""
    preset_width: int = 1280
    preset_height: int = 720
    preset_windowed: bool = True
    preset_low_graphics: bool = True
    preset_fps_limit: int = 12
    mute_game_audio: bool = True
    close_game_on_stop: bool = True
    launch_timeout_sec: int = 90
    connect_timeout_sec: int = 90
    hang_timeout_sec: int = 15
    max_reconnect_attempts: int = 5
    reconnect_base_delay_sec: int = 5
    anti_afk_enabled: bool = True
    anti_afk_interval_sec: int = 240
    anti_afk_key: str = "space"

    def sanitize(self) -> None:
        self.launch_mode = self.launch_mode if self.launch_mode in {"exe", "steam"} else "exe"
        self.steam_uri = str(self.steam_uri or "").strip()
        self.exe_path = str(self.exe_path or "").strip()
        self.process_name = str(self.process_name or "RobRun.exe").strip() or "RobRun.exe"
        self.window_title_hint = str(self.window_title_hint or "").strip()
        self.config_guard_mode = (
            self.config_guard_mode
            if self.config_guard_mode in {"cli_args", "config_file", "both", "none"}
            else "both"
        )
        self.cli_launch_args = str(self.cli_launch_args or "").strip()
        self.game_config_path = str(self.game_config_path or "").strip()
        self.custom_preset_path = str(self.custom_preset_path or "").strip()
        self.preset_width = _clamp_int(self.preset_width, 1280, 640, 3840)
        self.preset_height = _clamp_int(self.preset_height, 720, 480, 2160)
        self.preset_windowed = _parse_bool(self.preset_windowed, True)
        self.preset_low_graphics = _parse_bool(self.preset_low_graphics, True)
        self.preset_fps_limit = _clamp_int(self.preset_fps_limit, 12, 10, 15)
        self.mute_game_audio = _parse_bool(self.mute_game_audio, True)
        self.close_game_on_stop = _parse_bool(self.close_game_on_stop, True)
        self.launch_timeout_sec = _clamp_int(self.launch_timeout_sec, 90, 15, 300)
        self.connect_timeout_sec = _clamp_int(self.connect_timeout_sec, 90, 15, 300)
        self.hang_timeout_sec = _clamp_int(self.hang_timeout_sec, 15, 5, 120)
        self.max_reconnect_attempts = _clamp_int(self.max_reconnect_attempts, 5, 1, 20)
        self.reconnect_base_delay_sec = _clamp_int(self.reconnect_base_delay_sec, 5, 2, 60)
        self.anti_afk_enabled = _parse_bool(self.anti_afk_enabled, True)
        self.anti_afk_interval_sec = _clamp_int(self.anti_afk_interval_sec, 240, 30, 1800)
        allowed_keys = {"space", "w", "a", "s", "d", "f", "e", "mouse_nudge"}
        key_clean = str(self.anti_afk_key or "space").strip().lower()
        self.anti_afk_key = key_clean if key_clean in allowed_keys else "space"


@dataclass
class AppSettings:
    """Complete application configuration."""

    telegram: TelegramSettings = field(default_factory=TelegramSettings)
    notifications: NotificationSettings = field(default_factory=NotificationSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    game: GameSettings = field(default_factory=GameSettings)

    def sanitize(self) -> None:
        self.telegram.sanitize()
        self.notifications.sanitize()
        self.vision.sanitize()
        self.game.sanitize()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppSettings":
        def _build(dc_cls: type[Any], raw: Any) -> Any:
            if not isinstance(raw, dict):
                return dc_cls()
            valid_fields = set(dc_cls.__dataclass_fields__.keys())
            filtered = {k: v for k, v in raw.items() if k in valid_fields}
            return dc_cls(**filtered)

        settings = cls(
            telegram=_build(TelegramSettings, data.get("telegram")),
            notifications=_build(NotificationSettings, data.get("notifications")),
            vision=_build(VisionSettings, data.get("vision")),
            game=_build(GameSettings, data.get("game")),
        )
        settings.sanitize()
        return settings


class ConfigStore:
    """Thread-safe persistent JSON store for application settings."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path or get_settings_path()
        self._lock = threading.RLock()
        self._listeners: list[Callable[[AppSettings], None]] = []
        self._settings: AppSettings = self._load()

    @property
    def path(self) -> Path:
        return self._path

    def subscribe(self, callback: Callable[[AppSettings], None]) -> None:
        with self._lock:
            self._listeners.append(callback)

    def get(self) -> AppSettings:
        """Return a safe deep copy of the current settings."""
        with self._lock:
            return copy.deepcopy(self._settings)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return self._settings.to_dict()

    def save(self, settings: AppSettings) -> AppSettings:
        """Validate, atomically write, and broadcast updated settings."""
        with self._lock:
            settings_copy = copy.deepcopy(settings)
            settings_copy.sanitize()
            self._write_atomic(settings_copy)
            self._settings = settings_copy
            snapshot = copy.deepcopy(self._settings)
            listeners = list(self._listeners)

        for callback in listeners:
            try:
                callback(copy.deepcopy(snapshot))
            except Exception:
                pass
        return snapshot

    def update_from_dict(self, patch: dict[str, Any]) -> AppSettings:
        """Merge a partial or full settings dict, validate, and persist."""
        with self._lock:
            merged = self._settings.to_dict()
            for section in ("telegram", "notifications", "vision", "game"):
                if isinstance(patch.get(section), dict):
                    merged[section].update(patch[section])
            updated = AppSettings.from_dict(merged)
        return self.save(updated)

    def set_paired_owner(
        self,
        owner_user_id: int,
        chat_id: int,
        bot_username: str = "",
    ) -> AppSettings:
        """Persist paired Telegram owner_user_id and ensure private chat is in alert_chat_ids."""
        with self._lock:
            current = copy.deepcopy(self._settings)
            current.telegram.owner_user_id = int(owner_user_id)
            if bot_username:
                current.telegram.bot_username = bot_username.lstrip("@")
            if int(chat_id) not in current.telegram.alert_chat_ids:
                current.telegram.alert_chat_ids.insert(0, int(chat_id))
        return self.save(current)

    def _load(self) -> AppSettings:
        if not self._path.exists():
            defaults = AppSettings()
            defaults.sanitize()
            try:
                self._write_atomic(defaults)
            except OSError:
                pass
            return defaults

        try:
            raw_text = self._path.read_text(encoding="utf-8", errors="replace")
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError("Settings root must be a JSON object")
            return AppSettings.from_dict(parsed)
        except Exception:
            corrupt_path = self._path.with_suffix(".json.corrupt")
            try:
                shutil.copy2(self._path, corrupt_path)
            except OSError:
                pass
            defaults = AppSettings()
            defaults.sanitize()
            try:
                self._write_atomic(defaults)
            except OSError:
                pass
            return defaults

    def _write_atomic(self, settings: AppSettings) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".json.tmp")
        payload = json.dumps(settings.to_dict(), ensure_ascii=False, indent=2)
        tmp_path.write_text(payload, encoding="utf-8", errors="replace")
        os.replace(tmp_path, self._path)
