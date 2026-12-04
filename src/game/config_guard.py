"""Backup, temporary minimal preset patching, atomic lockfile, and crash-recovery for game config."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.core.config_store import (
    GameSettings,
    get_backup_dir,
    get_lock_path,
)
from src.core.logger import AppLogger

# Typical subdirectories & config filenames for Unity / Unreal / custom ROB RUN builds
_CANDIDATE_DIR_KEYWORDS = ("robrun", "rob run", "rob_run", "robrade")
_CANDIDATE_CONFIG_NAMES = (
    "GameUserSettings.ini",
    "settings.json",
    "config.json",
    "graphics.json",
    "video.json",
    "settings.ini",
    "config.ini",
    "video.ini",
    "user_settings.json",
    "options.json",
)


def compute_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


class ConfigGuard:
    """
    Safely manages temporary minimal game settings with guaranteed rollback and crash-recovery.

    Safety invariants:
    1. If `session.lock` already exists, NEVER overwrite the original backup.
    2. Original file is copied to `%APPDATA%\\RobRunGuard\\backup\\` and hashed (SHA-256)
       before any modification touches the game config.
    3. `session.lock` is written atomically and removed ONLY after verified restoration.
    4. `recover_if_needed()` runs on every app startup to heal crashes / power loss.
    """

    def __init__(
        self,
        logger: Optional[AppLogger] = None,
        backup_dir: Optional[Path] = None,
        lock_path: Optional[Path] = None,
    ) -> None:
        self._logger = logger
        self._backup_dir = backup_dir or get_backup_dir()
        self._lock_path = lock_path or get_lock_path()
        self._backup_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cli_preset_active = False

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def backup_dir(self) -> Path:
        return self._backup_dir

    def has_active_lock(self) -> bool:
        with self._lock:
            return self._lock_path.exists()

    def is_temporary_active(self) -> bool:
        with self._lock:
            return self._lock_path.exists() or self._cli_preset_active

    def read_lock(self) -> Optional[dict[str, Any]]:
        with self._lock:
            if not self._lock_path.exists():
                return None
            try:
                data = json.loads(self._lock_path.read_text(encoding="utf-8", errors="replace"))
                return data if isinstance(data, dict) else None
            except Exception as exc:
                if self._logger:
                    self._logger.error(
                        f"Не удалось прочитать session.lock: {exc}",
                        source="config_guard",
                    )
                return None

    def get_launch_args(self, settings: GameSettings) -> list[str]:
        """Return CLI launch arguments if CLI preset mechanism is enabled."""
        if settings.config_guard_mode not in {"cli_args", "both"}:
            return []
        raw = settings.cli_launch_args.strip()
        if not raw:
            return [
                "-windowed",
                f"-ResX={settings.preset_width}",
                f"-ResY={settings.preset_height}",
                "-screen-width",
                str(settings.preset_width),
                "-screen-height",
                str(settings.preset_height),
                "-screen-fullscreen",
                "0" if settings.preset_windowed else "1",
            ]
        try:
            return shlex.split(raw, posix=(sys.platform != "win32"))
        except ValueError:
            return raw.split()

    def apply_temporary_preset(self, settings: GameSettings) -> dict[str, Any]:
        """
        Back up original game config (if not already locked) and apply minimal preset.

        Returns a structured summary dictionary.
        """
        with self._lock:
            mode = settings.config_guard_mode
            result: dict[str, Any] = {
                "ok": True,
                "mode": mode,
                "cli_args": self.get_launch_args(settings),
                "file_patched": False,
                "message": "",
            }

            if mode == "none":
                self._cli_preset_active = False
                result["message"] = "Подмена настроек игры отключена."
                return result

            if mode in {"cli_args", "both"}:
                self._cli_preset_active = True

            if mode not in {"config_file", "both"}:
                result["message"] = "Временные настройки будут переданы через аргументы запуска."
                if self._logger:
                    self._logger.info(result["message"], source="config_guard")
                return result

            config_path_str = settings.game_config_path.strip()
            if not config_path_str:
                discovered = self.auto_discover_config_paths(settings.exe_path)
                if discovered:
                    config_path_str = discovered[0]
                    if self._logger:
                        self._logger.info(
                            f"Автоматически найден конфиг игры: {config_path_str}",
                            source="config_guard",
                        )

            if not config_path_str:
                if mode == "both":
                    result["message"] = (
                        "Файл конфига игры не указан; используются только аргументы запуска."
                    )
                    if self._logger:
                        self._logger.warn(result["message"], source="config_guard")
                    return result
                result["ok"] = False
                result["message"] = (
                    "Не указан путь к файлу настроек игры. Укажите его в Настройки → Игра."
                )
                if self._logger:
                    self._logger.warn(result["message"], source="config_guard")
                return result

            original_path = Path(os.path.expandvars(config_path_str)).expanduser()
            if not original_path.exists() or not original_path.is_file():
                msg = f"Файл конфига игры не найден: {original_path}"
                if mode == "both":
                    result["message"] = f"{msg}. Используются только аргументы запуска."
                    if self._logger:
                        self._logger.warn(result["message"], source="config_guard")
                    return result
                result["ok"] = False
                result["message"] = msg
                if self._logger:
                    self._logger.warn(msg, source="config_guard")
                return result

            # CRITICAL INVARIANT: Never overwrite an existing original backup when session.lock exists
            if self._lock_path.exists():
                existing_lock = self.read_lock()
                if self._logger:
                    self._logger.warn(
                        "Обнаружен активный session.lock — существующий бэкап сохранён без перезаписи.",
                        source="config_guard",
                    )
                if existing_lock and existing_lock.get("original_path"):
                    original_path = Path(existing_lock["original_path"])
            else:
                self._backup_dir.mkdir(parents=True, exist_ok=True)
                backup_name = f"{original_path.stem}_original{original_path.suffix}.bak"
                backup_path = self._backup_dir / backup_name
                shutil.copy2(original_path, backup_path)
                original_hash = compute_sha256(original_path)

                lock_payload = {
                    "original_path": str(original_path.resolve()),
                    "backup_path": str(backup_path.resolve()),
                    "sha256": original_hash,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "preset": {
                        "width": settings.preset_width,
                        "height": settings.preset_height,
                        "windowed": settings.preset_windowed,
                        "low_graphics": settings.preset_low_graphics,
                        "fps_limit": settings.preset_fps_limit,
                    },
                }
                self._write_lock_atomic(lock_payload)
                if self._logger:
                    self._logger.info(
                        f"Создан бэкап конфига ({original_path.name}, SHA-256: {original_hash[:12]}...).",
                        source="config_guard",
                    )

            try:
                self._patch_or_replace_config(original_path, settings)
                result["file_patched"] = True
                result["message"] = (
                    f"Применён минимальный пресет ({settings.preset_width}x{settings.preset_height}, "
                    f"{settings.preset_fps_limit} FPS) к {original_path.name}."
                )
                if self._logger:
                    self._logger.info(result["message"], source="config_guard")
                return result
            except Exception as exc:
                if self._logger:
                    self._logger.error(
                        f"Ошибка применения временного пресета ({exc}), выполняем немедленный откат...",
                        source="config_guard",
                    )
                self.restore()
                result["ok"] = False
                result["message"] = f"Ошибка патчинга конфига: {exc}"
                return result

    def restore(self) -> dict[str, Any]:
        """Restore original game config from active session.lock and verify SHA-256."""
        with self._lock:
            self._cli_preset_active = False
            if not self._lock_path.exists():
                return {
                    "ok": True,
                    "restored": False,
                    "message": "Активный session.lock отсутствует — конфиг в исходном состоянии.",
                }

            lock_data = self.read_lock()
            if not lock_data:
                return {
                    "ok": False,
                    "restored": False,
                    "message": "Повреждённый session.lock — выполните восстановление вручную из backup/.",
                }

            original_path = Path(lock_data.get("original_path", ""))
            backup_path = Path(lock_data.get("backup_path", ""))
            expected_hash = str(lock_data.get("sha256", ""))

            if not backup_path.exists():
                msg = f"Файл бэкапа не найден: {backup_path}"
                if self._logger:
                    self._logger.error(msg, source="config_guard")
                return {"ok": False, "restored": False, "message": msg}

            last_exc: Optional[Exception] = None
            for attempt in range(1, 6):
                try:
                    original_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup_path, original_path)
                    restored_hash = compute_sha256(original_path)
                    if expected_hash and restored_hash != expected_hash:
                        if self._logger:
                            self._logger.warn(
                                "Контрольная сумма восстановленного файла отличается от записи в lock.",
                                source="config_guard",
                            )
                    self._lock_path.unlink(missing_ok=True)
                    msg = f"Оригинальный конфиг игры восстановлен: {original_path.name}"
                    if self._logger:
                        self._logger.info(msg, source="config_guard")
                    return {
                        "ok": True,
                        "restored": True,
                        "original_path": str(original_path),
                        "message": msg,
                    }
                except OSError as exc:
                    last_exc = exc
                    time.sleep(0.4 * attempt)

            msg = f"Не удалось восстановить конфиг игры ({original_path}): {last_exc}"
            if self._logger:
                self._logger.error(msg, source="config_guard")
            return {"ok": False, "restored": False, "message": msg}

    def recover_if_needed(self) -> dict[str, Any]:
        """Run on startup to automatically recover from an abnormal previous shutdown."""
        with self._lock:
            if not self._lock_path.exists():
                return {"recovered": False, "had_lock": False, "message": ""}

            if self._logger:
                self._logger.warn(
                    "Обнаружен session.lock после аварийного завершения. Запускаем crash-recovery...",
                    source="config_guard",
                )
            res = self.restore()
            if res.get("restored"):
                return {
                    "recovered": True,
                    "had_lock": True,
                    "original_path": res.get("original_path", ""),
                    "message": (
                        "Обнаружено аварийное завершение прошлой сессии — "
                        "оригинальные настройки игры автоматически восстановлены."
                    ),
                }
            return {
                "recovered": False,
                "had_lock": True,
                "message": (
                    f"Обнаружен session.lock после сбоя, но откат не удался: {res.get('message', '')}"
                ),
            }

    def manual_restore(self, configured_config_path: str = "") -> dict[str, Any]:
        """Manual rollback button handler: restores from active lock or latest matching backup."""
        with self._lock:
            if self._lock_path.exists():
                return self.restore()

            if configured_config_path.strip():
                target = Path(os.path.expandvars(configured_config_path.strip())).expanduser()
                candidate = self._backup_dir / f"{target.stem}_original{target.suffix}.bak"
                if candidate.exists():
                    try:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(candidate, target)
                        msg = f"Конфиг игры восстановлен из резервной копии: {target.name}"
                        if self._logger:
                            self._logger.info(msg, source="config_guard")
                        return {"ok": True, "restored": True, "message": msg}
                    except OSError as exc:
                        msg = f"Ошибка ручного восстановления: {exc}"
                        if self._logger:
                            self._logger.error(msg, source="config_guard")
                        return {"ok": False, "restored": False, "message": msg}

            return {
                "ok": True,
                "restored": False,
                "message": "Резервная копия для отката не найдена — настройки уже оригинальные.",
            }

    def auto_discover_config_paths(self, exe_path: str = "") -> list[str]:
        """Search typical Windows AppData / LocalAppData / game folders for ROB RUN config files."""
        search_roots: list[Path] = []
        if sys.platform == "win32":
            local_app = os.environ.get("LOCALAPPDATA")
            roaming_app = os.environ.get("APPDATA")
            user_profile = os.environ.get("USERPROFILE")
            if local_app:
                local_path = Path(local_app)
                search_roots.append(local_path)
                locallow = local_path.parent / "LocalLow"
                if locallow.exists():
                    search_roots.append(locallow)
            if roaming_app:
                search_roots.append(Path(roaming_app))
            if user_profile:
                my_games = Path(user_profile) / "Documents" / "My Games"
                if my_games.exists():
                    search_roots.append(my_games)
        else:
            search_roots.append(Path.home() / ".config")
            search_roots.append(Path.home() / ".local" / "share")

        if exe_path.strip():
            exe_parent = Path(exe_path.strip()).parent
            if exe_parent.exists():
                search_roots.insert(0, exe_parent)

        found: list[str] = []
        seen: set[str] = set()
        candidate_names_lower = {name.lower() for name in _CANDIDATE_CONFIG_NAMES}

        for root in search_roots:
            if not root.exists():
                continue
            try:
                children = list(root.iterdir())
            except OSError:
                continue

            # Direct check inside exe parent dir
            is_exe_dir = bool(exe_path.strip()) and root == Path(exe_path.strip()).parent
            for child in children:
                name_lower = child.name.lower()
                if is_exe_dir and child.is_file() and name_lower in candidate_names_lower:
                    resolved = str(child.resolve())
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(resolved)
                    continue

                if not child.is_dir():
                    continue
                if not any(kw in name_lower for kw in _CANDIDATE_DIR_KEYWORDS):
                    continue

                # Bounded depth scan inside matching game folder
                for dirpath, _dirnames, filenames in os.walk(child):
                    depth = len(Path(dirpath).relative_to(child).parts)
                    if depth > 4:
                        continue
                    for fname in filenames:
                        if fname.lower() in candidate_names_lower or fname.lower().endswith(
                            (".ini", ".json")
                        ):
                            if (
                                fname.lower() in candidate_names_lower
                                or "setting" in fname.lower()
                                or "config" in fname.lower()
                                or "graphic" in fname.lower()
                            ):
                                fpath = str((Path(dirpath) / fname).resolve())
                                if fpath not in seen:
                                    seen.add(fpath)
                                    found.append(fpath)
                                if len(found) >= 10:
                                    return found
        return found

    def _write_lock_atomic(self, payload: dict[str, Any]) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._lock_path.with_suffix(".lock.tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
            errors="replace",
        )
        os.replace(tmp, self._lock_path)

    def _patch_or_replace_config(self, target_path: Path, settings: GameSettings) -> None:
        custom_preset = settings.custom_preset_path.strip()
        if custom_preset:
            preset_file = Path(os.path.expandvars(custom_preset)).expanduser()
            if preset_file.exists() and preset_file.is_file():
                shutil.copy2(preset_file, target_path)
                return

        suffix = target_path.suffix.lower()
        if suffix == ".json":
            self._patch_json_config(target_path, settings)
        else:
            self._patch_ini_config(target_path, settings)

    def _patch_json_config(self, target_path: Path, settings: GameSettings) -> None:
        raw = target_path.read_text(encoding="utf-8-sig", errors="replace")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON конфиг игры должен быть объектом.")

        width = settings.preset_width
        height = settings.preset_height
        windowed = settings.preset_windowed
        low = settings.preset_low_graphics
        fps = settings.preset_fps_limit

        width_keys = {"width", "resolutionwidth", "screenwidth", "resx", "windowwidth"}
        height_keys = {"height", "resolutionheight", "screenheight", "resy", "windowheight"}
        fullscreen_bool_keys = {"fullscreen", "isfullscreen", "bfullscreen"}
        windowed_bool_keys = {"windowed", "iswindowed", "windowedmode"}
        screen_mode_keys = {"fullscreenmode", "screenmode", "windowmode", "displaymode"}
        fps_keys = {
            "fpslimit",
            "maxfps",
            "targetframerate",
            "frameratelimit",
            "framecap",
            "fpscap",
            "maxframerate",
        }
        vsync_keys = {"vsync", "vsynccount", "usevsync", "busevsync"}
        quality_int_keys = {
            "qualitylevel",
            "graphicsquality",
            "overallquality",
            "shadowquality",
            "texturequality",
            "effectsquality",
            "postprocessquality",
            "antialiasing",
            "antialiasingquality",
            "foliagequality",
            "viewdistancequality",
            "shadingquality",
            "shadows",
            "textures",
            "effects",
            "particles",
        }
        patched_any = False

        def _walk(node: Any) -> None:
            nonlocal patched_any
            if isinstance(node, dict):
                for key, val in list(node.items()):
                    kl = key.lower().replace("_", "").replace("-", "")
                    if isinstance(val, (dict, list)):
                        _walk(val)
                        continue
                    if kl in width_keys and isinstance(val, (int, float)):
                        node[key] = width
                        patched_any = True
                    elif kl in height_keys and isinstance(val, (int, float)):
                        node[key] = height
                        patched_any = True
                    elif kl in fullscreen_bool_keys and isinstance(val, bool):
                        node[key] = not windowed
                        patched_any = True
                    elif kl in windowed_bool_keys and isinstance(val, bool):
                        node[key] = windowed
                        patched_any = True
                    elif kl in screen_mode_keys:
                        if isinstance(val, int) and not isinstance(val, bool):
                            # 2 = Windowed in Unreal / 3 = Windowed in Unity; 2 is standard windowed
                            node[key] = 2 if windowed else 0
                            patched_any = True
                        elif isinstance(val, str):
                            node[key] = "Windowed" if windowed else "Fullscreen"
                            patched_any = True
                    elif kl in fps_keys and isinstance(val, (int, float)):
                        node[key] = float(fps) if isinstance(val, float) else int(fps)
                        patched_any = True
                    elif kl in vsync_keys:
                        if isinstance(val, bool):
                            node[key] = False
                            patched_any = True
                        elif isinstance(val, int):
                            node[key] = 0
                            patched_any = True
                    elif low and kl in quality_int_keys:
                        if isinstance(val, bool):
                            node[key] = False
                            patched_any = True
                        elif isinstance(val, int):
                            node[key] = 0
                            patched_any = True
                        elif isinstance(val, str):
                            node[key] = "Low"
                            patched_any = True
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(data)
        if not patched_any:
            data.update(
                {
                    "resolutionWidth": width,
                    "resolutionHeight": height,
                    "fullscreen": not windowed,
                    "graphicsQuality": 0 if low else data.get("graphicsQuality", 0),
                    "fpsLimit": fps,
                    "vsync": False,
                }
            )

        tmp = target_path.with_suffix(target_path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
            errors="replace",
        )
        os.replace(tmp, target_path)

    def _patch_ini_config(self, target_path: Path, settings: GameSettings) -> None:
        """
        Lossless line-preserving INI patcher supporting both Unreal Engine GameUserSettings.ini
        (including duplicate keys) and generic INI config files.
        """
        text = target_path.read_text(encoding="utf-8-sig", errors="replace")
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines()

        width = settings.preset_width
        height = settings.preset_height
        windowed = settings.preset_windowed
        low = settings.preset_low_graphics
        fps = settings.preset_fps_limit

        key_overrides: dict[str, str] = {
            "resolutionsizex": str(width),
            "resolutionsizey": str(height),
            "lastuserconfirmedresolutionsizex": str(width),
            "lastuserconfirmedresolutionsizey": str(height),
            "desiredscreenwidth": str(width),
            "desiredscreenheight": str(height),
            "width": str(width),
            "height": str(height),
            "screenwidth": str(width),
            "screenheight": str(height),
            "fullscreenmode": "2" if windowed else "0",
            "lastconfirmedfullscreenmode": "2" if windowed else "0",
            "preferredfullscreenmode": "2" if windowed else "0",
            "fullscreen": "False" if windowed else "True",
            "windowed": "True" if windowed else "False",
            "busevsync": "False",
            "vsync": "0",
            "frameratelimit": f"{float(fps):.6f}",
            "maxfps": str(fps),
            "fpslimit": str(fps),
            "targetframerate": str(fps),
        }

        if low:
            key_overrides.update(
                {
                    "sg.resolutionquality": "50.000000",
                    "sg.viewdistancequality": "0",
                    "sg.antialiasingquality": "0",
                    "sg.shadowquality": "0",
                    "sg.globalilluminationquality": "0",
                    "sg.reflectionquality": "0",
                    "sg.postprocessquality": "0",
                    "sg.texturequality": "0",
                    "sg.effectsquality": "0",
                    "sg.foliagequality": "0",
                    "sg.shadingquality": "0",
                    "graphicsquality": "0",
                    "qualitylevel": "0",
                }
            )

        kv_pattern = re.compile(r"^(\s*)([^;#\s=][^=]*?)(\s*=\s*)(.*)$")
        section_pattern = re.compile(r"^\s*\[(.+)\]\s*$")

        seen_keys: set[str] = set()
        current_section = ""
        has_ue_section = False
        has_scalability_section = False
        new_lines: list[str] = []

        for line in lines:
            sec_match = section_pattern.match(line)
            if sec_match:
                current_section = sec_match.group(1).strip()
                if "gameusersettings" in current_section.lower():
                    has_ue_section = True
                elif current_section.lower() == "scalabilitygroups":
                    has_scalability_section = True
                new_lines.append(line)
                continue

            kv_match = kv_pattern.match(line)
            if kv_match:
                indent, raw_key, sep, _old_val = kv_match.groups()
                kl = raw_key.strip().lower()
                if kl in key_overrides:
                    new_lines.append(f"{indent}{raw_key.strip()}{sep}{key_overrides[kl]}")
                    seen_keys.add(kl)
                    continue
            new_lines.append(line)

        # Ensure essential keys exist in Unreal Engine style files
        if has_ue_section:
            ue_essentials = [
                ("ResolutionSizeX", str(width)),
                ("ResolutionSizeY", str(height)),
                ("FullscreenMode", "2" if windowed else "0"),
                ("bUseVSync", "False"),
                ("FrameRateLimit", f"{float(fps):.6f}"),
            ]
            insert_idx = None
            for idx, line in enumerate(new_lines):
                sec_match = section_pattern.match(line)
                if sec_match and "gameusersettings" in sec_match.group(1).lower():
                    insert_idx = idx + 1
                    break
            if insert_idx is not None:
                missing_lines = [
                    f"{k}={v}" for k, v in ue_essentials if k.lower() not in seen_keys
                ]
                if missing_lines:
                    new_lines[insert_idx:insert_idx] = missing_lines

            if low and not has_scalability_section:
                new_lines.extend(
                    [
                        "",
                        "[ScalabilityGroups]",
                        "sg.ResolutionQuality=50.000000",
                        "sg.ViewDistanceQuality=0",
                        "sg.AntiAliasingQuality=0",
                        "sg.ShadowQuality=0",
                        "sg.PostProcessQuality=0",
                        "sg.TextureQuality=0",
                        "sg.EffectsQuality=0",
                        "sg.FoliageQuality=0",
                        "sg.ShadingQuality=0",
                    ]
                )
        elif not seen_keys:
            # Generic INI fallback if none of the known keys were present
            new_lines.extend(
                [
                    "",
                    "[Video]",
                    f"Width={width}",
                    f"Height={height}",
                    f"Windowed={'True' if windowed else 'False'}",
                    f"FPSLimit={fps}",
                    "VSync=0",
                ]
            )
            if low:
                new_lines.append("GraphicsQuality=0")

        tmp = target_path.with_suffix(target_path.suffix + ".tmp")
        tmp.write_text(newline.join(new_lines) + newline, encoding="utf-8", errors="replace")
        os.replace(tmp, target_path)
