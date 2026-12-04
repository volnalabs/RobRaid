"""Auto-reconnect engine with exponential backoff and anti-AFK input module."""

from __future__ import annotations

import ctypes
import sys
import time
from typing import Any, Optional

from src.core.config_store import AppSettings
from src.core.logger import AppLogger
from src.core.state_machine import GuardStateMachine
from src.game.audio import GameAudioController
from src.game.launcher import GameLauncher

if sys.platform == "win32":
    try:
        import pydirectinput

        pydirectinput.PAUSE = 0.05
        pydirectinput.FAILSAFE = False
        _PYDIRECTINPUT_AVAILABLE = True
    except ImportError:
        pydirectinput = None  # type: ignore[assignment]
        _PYDIRECTINPUT_AVAILABLE = False
else:
    pydirectinput = None  # type: ignore[assignment]
    _PYDIRECTINPUT_AVAILABLE = False

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


def _click_point(x: int, y: int, logger: Optional[AppLogger] = None) -> bool:
    """Click an absolute screen coordinate using pydirectinput with Win32 fallback."""
    if sys.platform != "win32":
        if logger:
            logger.debug(f"Клик ({x}, {y}) пропущен вне Windows.", source="input")
        return False

    if _PYDIRECTINPUT_AVAILABLE and pydirectinput is not None:
        try:
            pydirectinput.moveTo(int(x), int(y))
            time.sleep(0.08)
            pydirectinput.click(int(x), int(y))
            return True
        except Exception as exc:
            if logger:
                logger.debug(f"pydirectinput click fallback ({exc})", source="input")

    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.05)
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.05)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        return True
    except Exception as exc:
        if logger:
            logger.warn(f"Не удалось выполнить клик ({x}, {y}): {exc}", source="input")
        return False


def _press_key(key: str, logger: Optional[AppLogger] = None) -> bool:
    """Send a brief game-compatible DirectInput keypress or small camera nudge."""
    if sys.platform != "win32":
        return False
    if not _PYDIRECTINPUT_AVAILABLE or pydirectinput is None:
        if logger:
            logger.warn("pydirectinput недоступен — анти-AFK действие пропущено.", source="anti_afk")
        return False

    try:
        if key == "mouse_nudge":
            pydirectinput.moveRel(12, 0, relative=True)
            time.sleep(0.12)
            pydirectinput.moveRel(-12, 0, relative=True)
            return True
        pydirectinput.keyDown(key)
        time.sleep(0.08)
        pydirectinput.keyUp(key)
        return True
    except Exception as exc:
        if logger:
            logger.warn(f"Ошибка отправки анти-AFK ({key}): {exc}", source="anti_afk")
        return False


class AntiAfkController:
    """Periodic minimal input sender to keep the character active in-world."""

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger
        self._last_action_ts: float = time.monotonic()

    def reset_timer(self) -> None:
        self._last_action_ts = time.monotonic()

    def maybe_trigger(self, settings: AppSettings, launcher: GameLauncher) -> bool:
        """Execute an anti-AFK pulse if enabled and interval has elapsed."""
        game_cfg = settings.game
        if not game_cfg.anti_afk_enabled:
            return False

        now = time.monotonic()
        if (now - self._last_action_ts) < float(game_cfg.anti_afk_interval_sec):
            return False

        health = launcher.check_health(game_cfg)
        if not health.running or health.hung:
            return False

        if health.window:
            launcher.focus_window(health.window.hwnd)
            time.sleep(0.15)

        ok = _press_key(game_cfg.anti_afk_key, logger=self._logger)
        self._last_action_ts = now
        if ok and self._logger:
            self._logger.info(
                f"Анти-AFK: выполнено действие ({game_cfg.anti_afk_key}).",
                source="anti_afk",
            )
        return ok


class GameReconnector:
    """Handles initial menu entry (CONNECTING) and exponential-backoff recovery (RECONNECTING)."""

    def __init__(self, logger: Optional[AppLogger] = None) -> None:
        self._logger = logger

    def wait_and_enter_world(
        self,
        settings: AppSettings,
        fsm: GuardStateMachine,
        capture: Any,
        detector: Any,
        launcher: GameLauncher,
    ) -> bool:
        """
        Wait for main menu (`play_btn.png`), click it, and confirm transition into the game world.

        If `play_btn.png` template is not configured, performs a short stabilization wait and
        proceeds into MONITORING cleanly.
        """
        game_cfg = settings.game
        vision_cfg = settings.vision

        if not detector.has_template("play_btn"):
            if self._logger:
                self._logger.info(
                    "Шаблон play_btn.png не задан — ожидание стабилизации окна перед мониторингом.",
                    source="reconnector",
                )
            if fsm.wait_or_stop(4.0):
                return False
            health = launcher.check_health(game_cfg)
            return health.running and not health.hung

        deadline = time.monotonic() + float(game_cfg.connect_timeout_sec)
        clicked = False
        click_time = 0.0

        while time.monotonic() < deadline:
            if fsm.stop_event.is_set():
                return False

            health = launcher.check_health(game_cfg)
            if not health.running or health.hung:
                if self._logger:
                    self._logger.warn(
                        "Игра закрылась или зависла на этапе подключения.",
                        source="reconnector",
                    )
                return False

            window_rect = health.window.rect_dict if (health.window and vision_cfg.capture_game_window) else None
            frame_bundle = capture.grab_frame(
                monitor_index=vision_cfg.monitor_index,
                window_rect=window_rect,
            )
            if frame_bundle is None:
                if fsm.wait_or_stop(1.0):
                    return False
                continue

            frame, origin_x, origin_y = frame_bundle

            # Clear disconnect popup if present
            if detector.has_template("disconnect"):
                dc_match = detector.match_template(
                    frame,
                    "disconnect",
                    threshold=vision_cfg.disconnect_threshold,
                    use_hsv=False,
                )
                if dc_match.found:
                    abs_x = origin_x + dc_match.center_x
                    abs_y = origin_y + dc_match.center_y
                    if health.window:
                        launcher.focus_window(health.window.hwnd)
                        time.sleep(0.15)
                    _click_point(abs_x, abs_y, logger=self._logger)
                    if self._logger:
                        self._logger.info(
                            f"Закрыто окно разрыва связи (совпадение {dc_match.score * 100:.1f}%).",
                            source="reconnector",
                        )
                    if fsm.wait_or_stop(2.0):
                        return False
                    continue

            play_match = detector.match_template(
                frame,
                "play_btn",
                threshold=vision_cfg.play_btn_threshold,
                use_hsv=False,
            )
            if play_match.found:
                if not clicked or (time.monotonic() - click_time) >= 6.0:
                    abs_x = origin_x + play_match.center_x
                    abs_y = origin_y + play_match.center_y
                    if health.window:
                        launcher.focus_window(health.window.hwnd)
                        time.sleep(0.15)
                    _click_point(abs_x, abs_y, logger=self._logger)
                    clicked = True
                    click_time = time.monotonic()
                    if self._logger:
                        self._logger.info(
                            f"Нажата кнопка входа play_btn.png ({play_match.score * 100:.1f}%).",
                            source="reconnector",
                        )
            elif clicked and (time.monotonic() - click_time) >= 3.0:
                if self._logger:
                    self._logger.info("Кнопка меню исчезла — вход в игровой мир подтверждён.", source="reconnector")
                return True

            if fsm.wait_or_stop(1.5):
                return False

        # If game stays healthy even after connect timeout without seeing menu, proceed if already in world
        health = launcher.check_health(game_cfg)
        if health.running and not health.hung and not clicked:
            if self._logger:
                self._logger.info(
                    "Главное меню не обнаружено в течение таймаута — считаем, что персонаж уже в мире.",
                    source="reconnector",
                )
            return True
        return False

    def execute_reconnect(
        self,
        reason: str,
        settings: AppSettings,
        fsm: GuardStateMachine,
        capture: Any,
        detector: Any,
        launcher: GameLauncher,
        audio: GameAudioController,
        launch_args: list[str],
    ) -> bool:
        """
        Execute bounded reconnect attempts with exponential backoff.

        Restarts the game if crashed/hung, re-applies audio mute, dismisses disconnect
        popups, and re-enters the world.
        """
        game_cfg = settings.game
        vision_cfg = settings.vision
        max_attempts = game_cfg.max_reconnect_attempts
        base_delay = game_cfg.reconnect_base_delay_sec

        if self._logger:
            self._logger.warn(
                f"Начат цикл переподключения (причина: {reason}, лимит попыток: {max_attempts}).",
                source="reconnector",
            )

        for attempt in range(1, max_attempts + 1):
            if fsm.stop_event.is_set():
                return False

            fsm.set_reconnect_attempt(attempt)
            fsm.set_game_status(f"Реконнект ({attempt}/{max_attempts})")
            if self._logger:
                self._logger.info(
                    f"Попытка переподключения {attempt}/{max_attempts}...",
                    source="reconnector",
                )

            health = launcher.check_health(game_cfg)
            need_restart = (not health.running) or health.hung

            if need_restart:
                if health.running:
                    if self._logger:
                        self._logger.warn(
                            "Обнаружено зависание процесса — принудительно перезапускаем игру.",
                            source="reconnector",
                        )
                    launcher.terminate_game(game_cfg)
                    if fsm.wait_or_stop(2.0):
                        return False

                if not launcher.launch(game_cfg, extra_args=launch_args):
                    if self._logger:
                        self._logger.error(
                            f"Не удалось перезапустить игру на попытке {attempt}.",
                            source="reconnector",
                        )
                else:
                    # Wait for game process & window
                    wait_deadline = time.monotonic() + float(game_cfg.launch_timeout_sec)
                    launched_ok = False
                    while time.monotonic() < wait_deadline:
                        if fsm.stop_event.is_set():
                            return False
                        health = launcher.check_health(game_cfg)
                        if health.running and (health.window is not None or sys.platform != "win32"):
                            launched_ok = True
                            break
                        if fsm.wait_or_stop(1.0):
                            return False

                    if launched_ok and game_cfg.mute_game_audio:
                        audio.mute_game(
                            health.pids,
                            game_cfg.process_name,
                            wait_sec=8.0,
                            stop_event=fsm.stop_event,
                        )
                        fsm.set_audio_muted(audio.is_muted)
            else:
                # Game is alive; try dismissing disconnect popup first
                if detector.has_template("disconnect"):
                    window_rect = (
                        health.window.rect_dict
                        if (health.window and vision_cfg.capture_game_window)
                        else None
                    )
                    frame_bundle = capture.grab_frame(
                        monitor_index=vision_cfg.monitor_index,
                        window_rect=window_rect,
                    )
                    if frame_bundle is not None:
                        frame, origin_x, origin_y = frame_bundle
                        dc_match = detector.match_template(
                            frame,
                            "disconnect",
                            threshold=vision_cfg.disconnect_threshold,
                            use_hsv=False,
                        )
                        if dc_match.found:
                            if health.window:
                                launcher.focus_window(health.window.hwnd)
                                time.sleep(0.15)
                            _click_point(
                                origin_x + dc_match.center_x,
                                origin_y + dc_match.center_y,
                                logger=self._logger,
                            )
                            if fsm.wait_or_stop(3.0):
                                return False

            # Attempt menu entry & verify health
            if self.wait_and_enter_world(settings, fsm, capture, detector, launcher):
                post_health = launcher.check_health(game_cfg)
                if post_health.running and not post_health.hung:
                    fsm.increment_reconnects(attempt=0)
                    fsm.set_game_status("Активна")
                    if self._logger:
                        self._logger.info(
                            f"Переподключение успешно выполнено (попытка {attempt}/{max_attempts}).",
                            source="reconnector",
                        )
                    return True

            if attempt < max_attempts:
                backoff = min(60, int(base_delay * (2 ** (attempt - 1))))
                if self._logger:
                    self._logger.warn(
                        f"Попытка {attempt} не удалась. Пауза {backoff} сек перед следующей...",
                        source="reconnector",
                    )
                if fsm.wait_or_stop(float(backoff)):
                    return False

        fsm.set_reconnect_attempt(0)
        fsm.set_last_error(f"Исчерпан лимит попыток реконнекта ({max_attempts}).")
        if self._logger:
            self._logger.error(
                f"Все {max_attempts} попыток переподключения завершились неудачей.",
                source="reconnector",
            )
        return False
