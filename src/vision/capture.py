"""Thread-safe screen and game-window capture via mss with percentage ROI cropping."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Optional

import cv2
import mss
import numpy as np
from PIL import Image

from src.core.config_store import VisionSettings
from src.core.logger import AppLogger


class ScreenCapture:
    """Captures monitor or game window regions via mss and produces BGR frames / PNG bytes."""

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger

    def list_monitors(self) -> list[dict[str, int]]:
        """Return metadata for all detected displays."""
        try:
            with mss.mss() as sct:
                monitors: list[dict[str, int]] = []
                for idx, mon in enumerate(sct.monitors):
                    if idx == 0:
                        continue  # Index 0 is the combined virtual desktop
                    monitors.append(
                        {
                            "index": idx,
                            "left": int(mon["left"]),
                            "top": int(mon["top"]),
                            "width": int(mon["width"]),
                            "height": int(mon["height"]),
                        }
                    )
                return monitors
        except Exception as exc:
            if self._logger:
                self._logger.debug(f"Не удалось получить список мониторов: {exc}", source="vision")
            return []

    def grab_frame(
        self,
        monitor_index: int = 1,
        window_rect: Optional[dict[str, int]] = None,
    ) -> Optional[tuple[np.ndarray, int, int]]:
        """
        Capture screen or window region as a BGR numpy array.

        Returns `(frame_bgr, origin_x, origin_y)` or `None` if capture fails.
        """
        try:
            with mss.mss() as sct:
                monitors = sct.monitors
                if not monitors:
                    return None

                virtual = monitors[0]
                v_left = int(virtual["left"])
                v_top = int(virtual["top"])
                v_right = v_left + int(virtual["width"])
                v_bottom = v_top + int(virtual["height"])

                region: dict[str, int]
                if window_rect and window_rect.get("width", 0) >= 64 and window_rect.get("height", 0) >= 64:
                    left = max(v_left, int(window_rect["left"]))
                    top = max(v_top, int(window_rect["top"]))
                    right = min(v_right, int(window_rect["left"]) + int(window_rect["width"]))
                    bottom = min(v_bottom, int(window_rect["top"]) + int(window_rect["height"]))
                    width = right - left
                    height = bottom - top
                    if width >= 64 and height >= 64:
                        region = {"left": left, "top": top, "width": width, "height": height}
                    else:
                        region = self._select_monitor(monitors, monitor_index)
                else:
                    region = self._select_monitor(monitors, monitor_index)

                shot = sct.grab(region)
                bgra = np.asarray(shot, dtype=np.uint8)
                bgr = np.ascontiguousarray(bgra[:, :, :3])
                return bgr, int(region["left"]), int(region["top"])
        except Exception as exc:
            if self._logger:
                self._logger.warn(f"Ошибка захвата экрана через mss: {exc}", source="vision")
            return None

    @staticmethod
    def crop_roi(
        frame: np.ndarray,
        roi_x1: float,
        roi_y1: float,
        roi_x2: float,
        roi_y2: float,
    ) -> tuple[np.ndarray, int, int]:
        """Crop frame using percentage coordinates (0..100). Returns `(roi_bgr, offset_x, offset_y)`."""
        height, width = frame.shape[:2]
        x1 = max(0, min(width - 1, int(round(width * (roi_x1 / 100.0)))))
        y1 = max(0, min(height - 1, int(round(height * (roi_y1 / 100.0)))))
        x2 = max(x1 + 1, min(width, int(round(width * (roi_x2 / 100.0)))))
        y2 = max(y1 + 1, min(height, int(round(height * (roi_y2 / 100.0)))))
        return np.ascontiguousarray(frame[y1:y2, x1:x2]), x1, y1

    @staticmethod
    def encode_png(frame: np.ndarray) -> bytes:
        """Encode a BGR frame to PNG bytes."""
        ok, buf = cv2.imencode(".png", frame)
        if ok:
            return buf.tobytes()
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        img = Image.fromarray(rgb)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    def capture_screenshot_bytes(
        self,
        vision_cfg: VisionSettings,
        window_rect: Optional[dict[str, int]] = None,
        mode: str = "full",
    ) -> Optional[bytes]:
        """Capture either the full screen/window or only the ROI zone as PNG bytes."""
        bundle = self.grab_frame(
            monitor_index=vision_cfg.monitor_index,
            window_rect=window_rect if vision_cfg.capture_game_window else None,
        )
        if bundle is None:
            return None
        frame, _, _ = bundle
        if mode == "roi":
            frame, _, _ = self.crop_roi(
                frame,
                vision_cfg.roi_x1,
                vision_cfg.roi_y1,
                vision_cfg.roi_x2,
                vision_cfg.roi_y2,
            )
        return self.encode_png(frame)

    def save_screenshot(
        self,
        target_path: Path,
        vision_cfg: VisionSettings,
        window_rect: Optional[dict[str, int]] = None,
        mode: str = "full",
    ) -> Optional[Path]:
        """Capture and persist a PNG screenshot to `target_path`."""
        png_bytes = self.capture_screenshot_bytes(
            vision_cfg=vision_cfg,
            window_rect=window_rect,
            mode=mode,
        )
        if not png_bytes:
            return None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(png_bytes)
        return target_path

    @staticmethod
    def _select_monitor(monitors: list[dict[str, Any]], monitor_index: int) -> dict[str, int]:
        if 1 <= monitor_index < len(monitors):
            mon = monitors[monitor_index]
        elif len(monitors) > 1:
            mon = monitors[1]
        else:
            mon = monitors[0]
        return {
            "left": int(mon["left"]),
            "top": int(mon["top"]),
            "width": int(mon["width"]),
            "height": int(mon["height"]),
        }
