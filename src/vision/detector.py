"""OpenCV template detector with Unicode-safe loading, optional HSV color mask, and calibration tests."""

from __future__ import annotations

import math
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

from src.core.config_store import (
    VisionSettings,
    get_resource_path,
    get_runtime_root,
    get_user_templates_dir,
)
from src.core.logger import AppLogger
from src.vision.capture import ScreenCapture

TEMPLATE_SPECS: dict[str, dict[str, str]] = {
    "raid_banner": {
        "filename": "raid_banner.png",
        "label": "Баннер рейда",
        "description": "Текст или баннер начала рейда в центральной ROI-зоне",
    },
    "disconnect": {
        "filename": "disconnect.png",
        "label": "Разрыв связи / кик",
        "description": "Диалоговое окно ошибки соединения или вылета",
    },
    "play_btn": {
        "filename": "play_btn.png",
        "label": "Кнопка входа / Играть",
        "description": "Кнопка подключения или входа в мир из главного меню",
    },
}


@dataclass(frozen=True)
class MatchResult:
    """Result of an OpenCV template matching pass."""

    found: bool
    score: float
    threshold: float
    center_x: int
    center_y: int
    bbox: tuple[int, int, int, int]  # (x, y, w, h)
    template_key: str
    hsv_used: bool
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["score_percent"] = round(self.score * 100.0, 2)
        data["threshold_percent"] = round(self.threshold * 100.0, 2)
        return data


def load_image_unicode(path: Path) -> Optional[np.ndarray]:
    """
    Load a BGR image from a path that may contain non-ASCII (e.g. Cyrillic) characters on Windows.

    Standard `cv2.imread` fails silently on Windows when paths contain Cyrillic usernames.
    """
    try:
        if not path.exists() or not path.is_file():
            return None
        raw = np.fromfile(str(path), dtype=np.uint8)
        if raw.size == 0:
            return None
        img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if img is None or img.size == 0:
            return None
        return np.ascontiguousarray(img)
    except Exception:
        return None


def _build_hsv_mask(frame_bgr: np.ndarray, vision_cfg: VisionSettings) -> np.ndarray:
    hsv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2HSV)
    lower = np.array(
        [vision_cfg.hsv_h_min, vision_cfg.hsv_s_min, vision_cfg.hsv_v_min],
        dtype=np.uint8,
    )
    upper = np.array(
        [vision_cfg.hsv_h_max, vision_cfg.hsv_s_max, vision_cfg.hsv_v_max],
        dtype=np.uint8,
    )
    return cv2.inRange(hsv, lower, upper)


class VisionDetector:
    """
    Manages PNG templates and performs OpenCV TM_CCOEFF_NORMED detection.

    Gracefully tolerates an empty `assets/templates/` folder without crashing.
    """

    def __init__(
        self,
        logger: Optional[AppLogger] = None,
        user_templates_dir: Optional[Path] = None,
    ) -> None:
        self._logger = logger
        self._user_dir = user_templates_dir or get_user_templates_dir()
        self._user_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._cache: dict[str, np.ndarray] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self.reload_templates()

    def _resolve_template_path(self, filename: str) -> tuple[Optional[Path], str]:
        """Look up template in priority order: user APPDATA -> exe/assets -> bundled _MEIPASS."""
        user_candidate = self._user_dir / filename
        if user_candidate.exists() and user_candidate.is_file():
            return user_candidate, "user"

        runtime_candidate = get_runtime_root() / "assets" / "templates" / filename
        if runtime_candidate.exists() and runtime_candidate.is_file():
            return runtime_candidate, "local"

        bundled_candidate = get_resource_path(Path("assets") / "templates" / filename)
        if bundled_candidate.exists() and bundled_candidate.is_file():
            return bundled_candidate, "bundled"

        return None, "missing"

    def reload_templates(self) -> None:
        """Reload all known PNG templates from disk safely."""
        with self._lock:
            self._cache.clear()
            self._meta.clear()
            for key, spec in TEMPLATE_SPECS.items():
                filename = spec["filename"]
                path, source = self._resolve_template_path(filename)
                if path is not None:
                    img = load_image_unicode(path)
                    if img is not None:
                        h, w = img.shape[:2]
                        self._cache[key] = img
                        self._meta[key] = {
                            "key": key,
                            "filename": filename,
                            "label": spec["label"],
                            "description": spec["description"],
                            "loaded": True,
                            "status_label": "Загружен",
                            "source": source,
                            "width": int(w),
                            "height": int(h),
                            "path": str(path),
                        }
                        continue
                    if self._logger:
                        self._logger.warn(
                            f"Шаблон {filename} найден ({path}), но не читается как изображение.",
                            source="vision",
                        )

                self._meta[key] = {
                    "key": key,
                    "filename": filename,
                    "label": spec["label"],
                    "description": spec["description"],
                    "loaded": False,
                    "status_label": "Не задан",
                    "source": "missing",
                    "width": 0,
                    "height": 0,
                    "path": "",
                }

    def has_template(self, key: str) -> bool:
        with self._lock:
            return key in self._cache

    def get_templates_status(self) -> list[dict[str, Any]]:
        """Return UI-ready status list for all 3 template slots."""
        with self._lock:
            return [dict(self._meta[k]) for k in TEMPLATE_SPECS]

    def upload_template(self, key: str, source_file: str | Path) -> dict[str, Any]:
        """Validate and save a user-selected PNG image as a template override."""
        if key not in TEMPLATE_SPECS:
            return {"ok": False, "message": f"Неизвестный тип шаблона: {key}"}

        src_path = Path(source_file)
        img = load_image_unicode(src_path)
        if img is None:
            return {"ok": False, "message": "Выбранный файл не является корректным изображением PNG/JPG."}

        filename = TEMPLATE_SPECS[key]["filename"]
        dest_path = self._user_dir / filename
        try:
            self._user_dir.mkdir(parents=True, exist_ok=True)
            png_bytes = ScreenCapture.encode_png(img)
            dest_path.write_bytes(png_bytes)
        except OSError as exc:
            return {"ok": False, "message": f"Не удалось сохранить шаблон: {exc}"}

        self.reload_templates()
        h, w = img.shape[:2]
        msg = f"Шаблон {filename} загружен ({w}×{h} px)."
        if self._logger:
            self._logger.info(msg, source="vision")
        return {
            "ok": True,
            "message": msg,
            "templates": self.get_templates_status(),
        }

    def remove_user_template(self, key: str) -> dict[str, Any]:
        """Remove a user-uploaded template override from %APPDATA%\\RobRunGuard\\templates\\."""
        if key not in TEMPLATE_SPECS:
            return {"ok": False, "message": f"Неизвестный тип шаблона: {key}"}

        filename = TEMPLATE_SPECS[key]["filename"]
        user_file = self._user_dir / filename
        if user_file.exists():
            try:
                user_file.unlink()
            except OSError as exc:
                return {"ok": False, "message": f"Не удалось удалить шаблон: {exc}"}

        self.reload_templates()
        if self._logger:
            self._logger.info(f"Пользовательский шаблон {filename} удалён.", source="vision")
        return {
            "ok": True,
            "message": f"Шаблон {filename} сброшен.",
            "templates": self.get_templates_status(),
        }

    def match_template(
        self,
        frame_bgr: np.ndarray,
        template_key: str,
        threshold: float = 0.80,
        use_hsv: bool = False,
        vision_cfg: Optional[VisionSettings] = None,
    ) -> MatchResult:
        """Run OpenCV TM_CCOEFF_NORMED template matching on a BGR frame."""
        with self._lock:
            tpl = self._cache.get(template_key)

        if tpl is None:
            return MatchResult(
                found=False,
                score=0.0,
                threshold=threshold,
                center_x=0,
                center_y=0,
                bbox=(0, 0, 0, 0),
                template_key=template_key,
                hsv_used=use_hsv,
                note="Шаблон не загружен",
            )

        fh, fw = frame_bgr.shape[:2]
        th, tw = tpl.shape[:2]
        if th > fh or tw > fw:
            return MatchResult(
                found=False,
                score=0.0,
                threshold=threshold,
                center_x=0,
                center_y=0,
                bbox=(0, 0, 0, 0),
                template_key=template_key,
                hsv_used=use_hsv,
                note=f"Шаблон ({tw}×{th}) больше области кадра ({fw}×{fh})",
            )

        if use_hsv and vision_cfg is not None:
            src_img = _build_hsv_mask(frame_bgr, vision_cfg)
            tpl_img = _build_hsv_mask(tpl, vision_cfg)
            if int(np.count_nonzero(tpl_img)) == 0:
                return MatchResult(
                    found=False,
                    score=0.0,
                    threshold=threshold,
                    center_x=0,
                    center_y=0,
                    bbox=(0, 0, 0, 0),
                    template_key=template_key,
                    hsv_used=True,
                    note="HSV-маска отфильтровала весь шаблон (проверьте диапазоны H/S/V)",
                )
            if int(np.count_nonzero(src_img)) == 0:
                return MatchResult(
                    found=False,
                    score=0.0,
                    threshold=threshold,
                    center_x=0,
                    center_y=0,
                    bbox=(0, 0, 0, 0),
                    template_key=template_key,
                    hsv_used=True,
                    note="HSV-маска не нашла целевых пикселей в кадре",
                )
            result_map = cv2.matchTemplate(
                src_img.astype(np.float32),
                tpl_img.astype(np.float32),
                cv2.TM_CCOEFF_NORMED,
            )
        else:
            result_map = cv2.matchTemplate(frame_bgr, tpl, cv2.TM_CCOEFF_NORMED)

        _, max_val, _, max_loc = cv2.minMaxLoc(result_map)
        score = float(max_val) if math.isfinite(max_val) else 0.0
        score = max(0.0, min(1.0, score))

        x, y = int(max_loc[0]), int(max_loc[1])
        cx = x + tw // 2
        cy = y + th // 2
        return MatchResult(
            found=score >= float(threshold),
            score=score,
            threshold=float(threshold),
            center_x=cx,
            center_y=cy,
            bbox=(x, y, int(tw), int(th)),
            template_key=template_key,
            hsv_used=bool(use_hsv and vision_cfg is not None),
        )

    def detect_raid_in_frame(
        self,
        full_frame_bgr: np.ndarray,
        vision_cfg: VisionSettings,
    ) -> MatchResult:
        """Crop the configured percentage ROI and scan for `raid_banner.png`."""
        roi_frame, offset_x, offset_y = ScreenCapture.crop_roi(
            full_frame_bgr,
            vision_cfg.roi_x1,
            vision_cfg.roi_y1,
            vision_cfg.roi_x2,
            vision_cfg.roi_y2,
        )
        raw = self.match_template(
            frame_bgr=roi_frame,
            template_key="raid_banner",
            threshold=vision_cfg.match_threshold,
            use_hsv=vision_cfg.hsv_enabled,
            vision_cfg=vision_cfg,
        )
        rx, ry, rw, rh = raw.bbox
        return MatchResult(
            found=raw.found,
            score=raw.score,
            threshold=raw.threshold,
            center_x=raw.center_x + offset_x,
            center_y=raw.center_y + offset_y,
            bbox=(rx + offset_x, ry + offset_y, rw, rh),
            template_key=raw.template_key,
            hsv_used=raw.hsv_used,
            note=raw.note,
        )

    def test_on_current_screen(
        self,
        capture: ScreenCapture,
        vision_cfg: VisionSettings,
        template_key: str = "raid_banner",
        window_rect: Optional[dict[str, int]] = None,
    ) -> dict[str, Any]:
        """Calibration helper: run detection against the live screen/window."""
        if not self.has_template(template_key):
            return {
                "ok": False,
                "message": f"Шаблон {TEMPLATE_SPECS.get(template_key, {}).get('filename', template_key)} не задан.",
            }

        bundle = capture.grab_frame(
            monitor_index=vision_cfg.monitor_index,
            window_rect=window_rect if vision_cfg.capture_game_window else None,
        )
        if bundle is None:
            return {"ok": False, "message": "Не удалось захватить экран (mss)."}

        frame, _, _ = bundle
        result = self._run_calibration_match(frame, vision_cfg, template_key)
        return {
            "ok": True,
            "result": result.to_dict(),
            "frame_size": [int(frame.shape[1]), int(frame.shape[0])],
            "message": self._format_test_message(result),
        }

    def test_on_image_file(
        self,
        image_path: str | Path,
        vision_cfg: VisionSettings,
        template_key: str = "raid_banner",
    ) -> dict[str, Any]:
        """Calibration helper: test detection against any saved PNG/JPG screenshot."""
        if not self.has_template(template_key):
            return {
                "ok": False,
                "message": f"Шаблон {TEMPLATE_SPECS.get(template_key, {}).get('filename', template_key)} не задан.",
            }

        frame = load_image_unicode(Path(image_path))
        if frame is None:
            return {"ok": False, "message": "Не удалось прочитать выбранный тестовый скриншот."}

        result = self._run_calibration_match(frame, vision_cfg, template_key)
        return {
            "ok": True,
            "result": result.to_dict(),
            "frame_size": [int(frame.shape[1]), int(frame.shape[0])],
            "message": self._format_test_message(result),
        }

    def _run_calibration_match(
        self,
        frame: np.ndarray,
        vision_cfg: VisionSettings,
        template_key: str,
    ) -> MatchResult:
        if template_key == "raid_banner":
            return self.detect_raid_in_frame(frame, vision_cfg)
        threshold = (
            vision_cfg.disconnect_threshold
            if template_key == "disconnect"
            else vision_cfg.play_btn_threshold
        )
        return self.match_template(
            frame_bgr=frame,
            template_key=template_key,
            threshold=threshold,
            use_hsv=False,
            vision_cfg=vision_cfg,
        )

    @staticmethod
    def _format_test_message(result: MatchResult) -> str:
        pct = result.score * 100.0
        thr = result.threshold * 100.0
        status = "ОБНАРУЖЕНО" if result.found else "Не обнаружено"
        suffix = f" ({result.note})" if result.note else ""
        return f"{status}: макс. совпадение {pct:.1f}% (порог {thr:.0f}%){suffix}"
