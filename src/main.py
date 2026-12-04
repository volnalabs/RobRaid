"""Application entry point, GuardRuntime orchestrator, and pywebview JS-Python BridgeAPI."""

from __future__ import annotations

import argparse
import atexit
import io
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# Ensure repository root is on sys.path when executed as `python src/main.py`
_THIS_FILE = Path(__file__).resolve()
_PROJECT_ROOT = _THIS_FILE.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from src import __version__
from src.core.config_store import (
    ConfigStore,
    get_resource_path,
    get_screenshots_dir,
)
from src.core.logger import AppLogger, LogEntry
from src.core.power import PowerManager
from src.core.state_machine import GuardState, GuardStateMachine
from src.game.audio import GameAudioController
from src.game.config_guard import ConfigGuard
from src.game.launcher import GameLauncher
from src.game.reconnector import AntiAfkController, GameReconnector
from src.telegram.bot import TelegramBot
from src.telegram.pairing import TelegramPairingManager
from src.vision.capture import ScreenCapture
from src.vision.detector import VisionDetector

try:
    import webview
except ImportError:  # pragma: no cover - allows headless checks without GUI backend
    webview = None  # type: ignore[assignment]


class GuardRuntime:
    """Wires core, game, vision, and Telegram services together and executes the FSM loop."""

    def __init__(self, config_store: Optional[ConfigStore] = None) -> None:
        self.config = config_store or ConfigStore()
        self.logger = AppLogger()
        self.power = PowerManager(logger=self.logger)
        self.fsm = GuardStateMachine(logger=self.logger)
        self.config_guard = ConfigGuard(logger=self.logger)
        self.launcher = GameLauncher(logger=self.logger)
        self.audio = GameAudioController(logger=self.logger)
        self.capture = ScreenCapture(logger=self.logger)
        self.detector = VisionDetector(logger=self.logger)
        self.reconnector = GameReconnector(logger=self.logger)
        self.anti_afk = AntiAfkController(logger=self.logger)

        self._window: Any = None
        self._window_ready = threading.Event()
        self._worker_lock = threading.RLock()
        self._worker: Optional[threading.Thread] = None
        self._force_close_game_on_stop = False
        self._shutdown_called = False
        self._last_reconnect_reason = ""
        self._active_launch_args: list[str] = []

        self.telegram_bot = TelegramBot(
            config_store=self.config,
            logger=self.logger,
            on_status=self.format_status_text,
            on_screen=self.capture_screenshot_for_telegram,
            on_reconnect=self.handle_telegram_reconnect,
            on_pause=self.handle_telegram_pause,
            on_stop=self.handle_telegram_stop,
            on_sleep=self.handle_telegram_sleep,
        )
        self.pairing = TelegramPairingManager(
            config_store=self.config,
            logger=self.logger,
            on_pairing_update=self._push_pairing_update,
            on_pause_bot_polling=self.telegram_bot.pause_polling,
            on_resume_bot_polling=self.telegram_bot.resume_polling,
        )

        # Crash-recovery check on every launch
        self.recovery_notice: dict[str, Any] = self.config_guard.recover_if_needed()
        self.fsm.set_config_status(self.config_guard.is_temporary_active())

        # Subscribe to real-time updates for UI push
        self.logger.subscribe(self._push_log_entry)
        self.fsm.subscribe(self._push_state_update)

        self.logger.info(f"RobRun Raid Guard v{__version__} запущен в режиме IDLE.", source="system")
        missing_tpls = [t["filename"] for t in self.detector.get_templates_status() if not t["loaded"]]
        if missing_tpls:
            self.logger.info(
                f"Не заданы шаблоны: {', '.join(missing_tpls)}. "
                "Загрузите их в Настройки → Детект или assets/templates/.",
                source="vision",
            )

    def attach_window(self, window: Any) -> None:
        self._window = window

    def mark_window_ready(self) -> None:
        self._window_ready.set()

    def start_background_services(self) -> None:
        """Start Telegram owner-command listener cleanly in IDLE or active mode."""
        self.telegram_bot.start()

    # ------------------------------------------------------------------
    # Guard lifecycle controls
    # ------------------------------------------------------------------

    def start_guard(self) -> dict[str, Any]:
        """Begin guard duty (IDLE -> PREPARING -> LAUNCHING -> CONNECTING -> MONITORING)."""
        with self._worker_lock:
            if self.fsm.is_active:
                return {"ok": False, "message": "Дежурство уже активно."}

            self._force_close_game_on_stop = False
            try:
                self.fsm.transition(GuardState.PREPARING, reason="Запуск пользователем")
            except Exception as exc:
                return {"ok": False, "message": str(exc)}

            self._worker = threading.Thread(
                target=self._guard_worker,
                name="GuardLifecycleThread",
                daemon=True,
            )
            self._worker.start()
        return {"ok": True, "message": "Дежурство запущено."}

    def stop_guard(self, close_game_override: Optional[bool] = None, wait: bool = False) -> dict[str, Any]:
        """Request clean stop, rollback game config, unmute audio, and restore Windows power."""
        worker: Optional[threading.Thread]
        with self._worker_lock:
            if close_game_override is True:
                self._force_close_game_on_stop = True

            if not self.fsm.is_active:
                # Still ensure any stray config lock / power state is cleaned
                res = self.config_guard.restore()
                self.power.restore_normal_power()
                self.fsm.set_config_status(self.config_guard.is_temporary_active())
                self.fsm.set_power_awake(False)
                return {
                    "ok": True,
                    "message": res.get("message", "Дежурство уже остановлено."),
                }

            self.fsm.request_stop()
            worker = self._worker

        if wait and worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=20.0)
        return {"ok": True, "message": "Остановка дежурства и откат настроек игры..."}

    def shutdown(self) -> None:
        """Full graceful shutdown invoked on window closing, atexit, and OS signals."""
        with self._worker_lock:
            if self._shutdown_called:
                return
            self._shutdown_called = True

        self.logger.info("Завершение работы RobRun Raid Guard...", source="system")
        try:
            self.pairing.cancel_pairing(notify=False)
        except Exception:
            pass
        try:
            self.telegram_bot.stop()
        except Exception:
            pass

        if self.fsm.is_active:
            self.stop_guard(wait=True)

        # Guaranteed final safety net even if worker didn't finish cleanly
        self.emergency_cleanup()

    def emergency_cleanup(self) -> None:
        """Idempotent rollback of game config, audio mute, and Windows power state."""
        try:
            settings = self.config.get()
            procs = self.launcher.find_game_processes(settings.game)
            self.audio.unmute_game([p.pid for p in procs], settings.game.process_name)
        except Exception:
            pass
        try:
            self.config_guard.restore()
        except Exception:
            pass
        try:
            self.power.restore_normal_power()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # FSM Worker Loop
    # ------------------------------------------------------------------

    def _guard_worker(self) -> None:
        try:
            # 1. PREPARING
            settings = self.config.get()
            self.telegram_bot.reset_alert_timers()
            self.anti_afk.reset_timer()
            self.launcher.reset_hang_tracker()
            self.fsm.set_game_status("Подготовка")

            preset_res = self.config_guard.apply_temporary_preset(settings.game)
            self._active_launch_args = list(preset_res.get("cli_args") or [])
            self.fsm.set_config_status(self.config_guard.is_temporary_active())

            self.power.prevent_sleep(keep_display_awake=True)
            self.fsm.set_power_awake(self.power.is_active)

            if self.fsm.stop_event.is_set():
                return

            # 2. LAUNCHING
            self.fsm.transition(GuardState.LAUNCHING, reason="Запуск ROB RUN")
            self.fsm.set_game_status("Запуск")
            launch_ok = self._run_launching_phase(settings)
            if self.fsm.stop_event.is_set():
                return

            if launch_ok:
                # 3. CONNECTING
                self.fsm.transition(GuardState.CONNECTING, reason="Ожидание входа в игру")
                self.fsm.set_game_status("Подключение")
                connected = self.reconnector.wait_and_enter_world(
                    settings=self.config.get(),
                    fsm=self.fsm,
                    capture=self.capture,
                    detector=self.detector,
                    launcher=self.launcher,
                )
                if self.fsm.stop_event.is_set():
                    return

                if connected:
                    self.fsm.transition(GuardState.MONITORING, reason="Мониторинг активен")
                    self.fsm.set_game_status("Активна")
                else:
                    self._last_reconnect_reason = "Не удалось войти в мир из главного меню"
                    self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)
            else:
                self._last_reconnect_reason = "Игра не запустилась в отведённый таймаут"
                self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)

            # 4 & 5. MONITORING <-> RECONNECTING loop
            while not self.fsm.stop_event.is_set():
                current_state = self.fsm.state
                if current_state == GuardState.MONITORING:
                    self._run_monitoring_step()
                elif current_state == GuardState.RECONNECTING:
                    ok = self.reconnector.execute_reconnect(
                        reason=self._last_reconnect_reason or "Сбой соединения",
                        settings=self.config.get(),
                        fsm=self.fsm,
                        capture=self.capture,
                        detector=self.detector,
                        launcher=self.launcher,
                        audio=self.audio,
                        launch_args=self._active_launch_args,
                    )
                    if self.fsm.stop_event.is_set():
                        break
                    if ok:
                        self.telegram_bot.send_reconnect_alert(True)
                        self.anti_afk.reset_timer()
                        self.fsm.transition(GuardState.MONITORING, reason="Реконнект успешен")
                    else:
                        self.telegram_bot.send_reconnect_alert(
                            False,
                            details="Исчерпан лимит попыток переподключения. Дежурство остановлено.",
                        )
                        break
                else:
                    break
        except Exception as exc:
            self.logger.error(f"Непредвиденная ошибка цикла дежурства: {exc}", source="fsm")
            self.fsm.set_last_error(str(exc))
        finally:
            self._run_stopping_phase()

    def _run_launching_phase(self, settings: Any) -> bool:
        game_cfg = settings.game
        health = self.launcher.check_health(game_cfg)

        if not health.running:
            if not self.launcher.launch(game_cfg, extra_args=self._active_launch_args):
                return False

            deadline = time.monotonic() + float(game_cfg.launch_timeout_sec)
            while time.monotonic() < deadline:
                if self.fsm.stop_event.is_set():
                    return False
                health = self.launcher.check_health(game_cfg)
                if health.running and (health.window is not None or sys.platform != "win32"):
                    break
                if self.fsm.wait_or_stop(1.0):
                    return False

            if not health.running:
                self.logger.warn(
                    f"Процесс игры ({game_cfg.process_name}) не появился за {game_cfg.launch_timeout_sec} сек.",
                    source="launcher",
                )
                return False
        else:
            self.logger.info(
                f"Игра {game_cfg.process_name} уже запущена (PID: {health.pids[0]}).",
                source="launcher",
            )

        if game_cfg.mute_game_audio:
            self.audio.mute_game(
                pids=health.pids,
                process_name=game_cfg.process_name,
                wait_sec=8.0,
                stop_event=self.fsm.stop_event,
            )
            self.fsm.set_audio_muted(self.audio.is_muted)
        return True

    def _run_monitoring_step(self) -> None:
        settings = self.config.get()
        game_cfg = settings.game
        vision_cfg = settings.vision
        notif_cfg = settings.notifications

        if self.fsm.force_reconnect_event.is_set():
            self.fsm.force_reconnect_event.clear()
            self._last_reconnect_reason = "Принудительный реконнект по команде владельца"
            self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)
            return

        # 1. Process & Hang check (IsHungAppWindow)
        health = self.launcher.check_health(game_cfg)
        if not health.running:
            self.fsm.set_game_status("Вылет")
            self._last_reconnect_reason = "Процесс игры завершился"
            self.logger.warn(self._last_reconnect_reason, source="launcher")
            self.telegram_bot.send_disconnect_alert(self._last_reconnect_reason)
            self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)
            return

        if health.hung:
            self.fsm.set_game_status("Зависла")
            self._last_reconnect_reason = (
                f"Окно игры не отвечает более {game_cfg.hang_timeout_sec} сек (IsHungAppWindow)"
            )
            self.logger.warn(self._last_reconnect_reason, source="launcher")
            shot = self.capture.capture_screenshot_bytes(
                vision_cfg,
                window_rect=health.window.rect_dict if health.window else None,
                mode="full",
            )
            self.telegram_bot.send_disconnect_alert(self._last_reconnect_reason, photo_bytes=shot)
            self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)
            return

        self.fsm.set_game_status("Активна")

        # Keep game process muted if WASAPI session appeared lazily
        if game_cfg.mute_game_audio and not self.audio.is_muted:
            if self.audio.ensure_muted(health.pids, game_cfg.process_name):
                self.fsm.set_audio_muted(True)

        # 2. Screen / window capture & OpenCV scans
        window_rect = health.window.rect_dict if (health.window and vision_cfg.capture_game_window) else None
        frame_bundle = self.capture.grab_frame(
            monitor_index=vision_cfg.monitor_index,
            window_rect=window_rect,
        )

        raid_score = 0.0
        if frame_bundle is not None:
            frame, _, _ = frame_bundle

            # Scan central ROI for raid banner
            if self.detector.has_template("raid_banner"):
                raid_match = self.detector.detect_raid_in_frame(frame, vision_cfg)
                raid_score = raid_match.score
                if raid_match.found:
                    if notif_cfg.screenshot_mode == "roi":
                        roi_frame, _, _ = ScreenCapture.crop_roi(
                            frame,
                            vision_cfg.roi_x1,
                            vision_cfg.roi_y1,
                            vision_cfg.roi_x2,
                            vision_cfg.roi_y2,
                        )
                        photo_bytes = ScreenCapture.encode_png(roi_frame)
                    else:
                        photo_bytes = ScreenCapture.encode_png(frame)

                    dispatched = self.telegram_bot.send_raid_alert(
                        score=raid_match.score,
                        photo_bytes=photo_bytes,
                        alerts_paused=self.fsm.alerts_paused,
                        stop_event=self.fsm.stop_event,
                        is_paused_fn=lambda: self.fsm.alerts_paused,
                    )
                    if dispatched:
                        self.fsm.record_raid_alert(raid_match.score)

            # Scan for disconnect popup
            if self.detector.has_template("disconnect"):
                dc_match = self.detector.match_template(
                    frame,
                    "disconnect",
                    threshold=vision_cfg.disconnect_threshold,
                    use_hsv=False,
                )
                if dc_match.found:
                    self.fsm.set_game_status("Разрыв связи")
                    self._last_reconnect_reason = (
                        f"Обнаружен экран разрыва связи ({dc_match.score * 100:.1f}%)"
                    )
                    self.logger.warn(self._last_reconnect_reason, source="vision")
                    shot = ScreenCapture.encode_png(frame)
                    self.telegram_bot.send_disconnect_alert(self._last_reconnect_reason, photo_bytes=shot)
                    self.fsm.record_check(raid_score)
                    self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)
                    return

            # Scan for unexpected return to main menu (play_btn)
            if self.detector.has_template("play_btn"):
                menu_match = self.detector.match_template(
                    frame,
                    "play_btn",
                    threshold=vision_cfg.play_btn_threshold,
                    use_hsv=False,
                )
                if menu_match.found:
                    self.fsm.set_game_status("Главное меню")
                    self._last_reconnect_reason = (
                        f"Персонаж выброшен в главное меню ({menu_match.score * 100:.1f}%)"
                    )
                    self.logger.warn(self._last_reconnect_reason, source="vision")
                    shot = ScreenCapture.encode_png(frame)
                    self.telegram_bot.send_disconnect_alert(self._last_reconnect_reason, photo_bytes=shot)
                    self.fsm.record_check(raid_score)
                    self.fsm.transition(GuardState.RECONNECTING, reason=self._last_reconnect_reason)
                    return

        self.fsm.record_check(raid_score)

        # 3. Anti-AFK pulse (independent timer)
        self.anti_afk.maybe_trigger(settings, self.launcher)

        # 4. Periodic Heartbeat
        self.telegram_bot.maybe_send_heartbeat(self.format_status_text())

        # Wait scan interval (1..5s)
        self.fsm.wait_step(vision_cfg.scan_interval_sec)

    def _run_stopping_phase(self) -> None:
        settings = self.config.get()
        try:
            if self.fsm.state not in {GuardState.STOPPING, GuardState.IDLE}:
                self.fsm.transition(GuardState.STOPPING, reason="Остановка и откат настроек")
        except Exception:
            pass

        self.fsm.set_game_status("Остановка")

        # 1. Unmute game process before closing (or restore if kept running)
        try:
            procs = self.launcher.find_game_processes(settings.game)
            self.audio.unmute_game([p.pid for p in procs], settings.game.process_name)
        except Exception:
            pass
        self.fsm.set_audio_muted(False)

        # 2. Optionally close the game (always close if requested via /stop or /sleep)
        should_close = self._force_close_game_on_stop or settings.game.close_game_on_stop
        if should_close:
            self.launcher.terminate_game(settings.game)
            time.sleep(0.6)

        # 3. Guaranteed rollback of original game config
        self.config_guard.restore()
        self.fsm.set_config_status(self.config_guard.is_temporary_active())

        # 4. Restore normal Windows power policy
        self.power.restore_normal_power()
        self.fsm.set_power_awake(False)

        self._force_close_game_on_stop = False
        self._active_launch_args = []

        try:
            if self.fsm.state != GuardState.IDLE:
                self.fsm.transition(GuardState.IDLE, reason="Откат завершён")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Telegram command handlers & helpers
    # ------------------------------------------------------------------

    def format_status_text(self) -> str:
        snap = self.fsm.snapshot()
        paused_str = "На паузе" if snap["alerts_paused"] else "Активны"
        return (
            f"Состояние: {snap['state_label']} ({snap['state']})\n"
            f"Игра: {snap['game_status']}\n"
            f"Аптайм: {snap['uptime_formatted']}\n"
            f"Реконнекты: {snap['reconnect_count']}\n"
            f"Проверок: {snap['total_checks']} (последняя: {snap['last_check_time']})\n"
            f"Конфиг игры: {snap['config_status']}\n"
            f"Тревоги: {paused_str}"
        )

    def capture_screenshot_for_telegram(self) -> Optional[bytes]:
        settings = self.config.get()
        health = self.launcher.check_health(settings.game)
        window_rect = health.window.rect_dict if (health.window and settings.vision.capture_game_window) else None
        return self.capture.capture_screenshot_bytes(
            vision_cfg=settings.vision,
            window_rect=window_rect,
            mode=settings.notifications.screenshot_mode,
        )

    def handle_telegram_reconnect(self) -> str:
        if not self.fsm.is_active:
            return "Дежурство сейчас не запущено (режим IDLE)."
        if self.fsm.request_force_reconnect():
            return "Запущен принудительный цикл переподключения."
        return f"Невозможно запустить реконнект в текущем состоянии ({self.fsm.state.value})."

    def handle_telegram_pause(self, paused: bool) -> str:
        self.fsm.set_alerts_paused(paused)
        if paused:
            self.logger.info("Тревоги поставлены на паузу через Telegram (/pause).", source="telegram")
            return "Отправка тревог о рейде поставлена на паузу. Отправьте /resume для возобновления."
        self.logger.info("Отправка тревог возобновлена через Telegram (/resume).", source="telegram")
        return "Отправка тревог о рейде возобновлена."

    def handle_telegram_stop(self, close_game: bool = True) -> str:
        self.logger.info("Получена команда /stop от владельца.", source="telegram")
        self.stop_guard(close_game_override=close_game, wait=True)
        cfg_state = "Временный (требуется ручной откат)" if self.config_guard.has_active_lock() else "Оригинал"
        return f"Дежурство остановлено, игра закрыта. Статус конфига: {cfg_state}."

    def handle_telegram_sleep(self) -> None:
        self.logger.warn("Выполняется подтверждённая команда /sleep...", source="telegram")
        self.stop_guard(close_game_override=True, wait=True)
        time.sleep(1.5)
        self.power.sleep_computer()

    # ------------------------------------------------------------------
    # Real-time UI push helpers (safe no-op if window not ready)
    # ------------------------------------------------------------------

    def _eval_js(self, fn_name: str, payload: Any) -> None:
        if not self._window or not self._window_ready.is_set():
            return
        try:
            encoded = json.dumps(payload, ensure_ascii=False)
            self._window.evaluate_js(
                f"window.{fn_name} && window.{fn_name}({encoded});"
            )
        except Exception:
            pass

    def _push_log_entry(self, entry: LogEntry) -> None:
        self._eval_js("onGuardLogEntry", entry.to_dict())

    def _push_state_update(
        self,
        _prev: GuardState,
        _curr: GuardState,
        snapshot: dict[str, Any],
    ) -> None:
        self._eval_js("onGuardStateUpdate", snapshot)

    def _push_pairing_update(self, status: dict[str, Any]) -> None:
        self._eval_js("onPairingStatusUpdate", status)
        if status.get("completed"):
            self._eval_js("onSettingsRefreshed", self.config.to_dict())


class BridgeAPI:
    """
    JS-Python bridge exposed to pywebview (`window.pywebview.api.*`).

    Note: All internal state attributes are prefixed with `_` so pywebview ignores them
    during API introspection.
    """

    def __init__(self, runtime: GuardRuntime) -> None:
        self._runtime = runtime
        self._window: Any = None

    def _bind_window(self, window: Any) -> None:
        self._window = window
        self._runtime.attach_window(window)

    def _open_file_dialog(
        self,
        file_types: tuple[str, ...],
        save: bool = False,
        save_filename: str = "",
    ) -> Optional[str]:
        if not self._window or webview is None:
            return None
        file_dialog_enum = getattr(webview, "FileDialog", None)
        if save:
            dialog_type = (
                file_dialog_enum.SAVE
                if file_dialog_enum is not None
                else getattr(webview, "SAVE_DIALOG", 30)
            )
            result = self._window.create_file_dialog(
                dialog_type,
                save_filename=save_filename,
                file_types=file_types,
            )
        else:
            dialog_type = (
                file_dialog_enum.OPEN
                if file_dialog_enum is not None
                else getattr(webview, "OPEN_DIALOG", 10)
            )
            result = self._window.create_file_dialog(
                dialog_type,
                allow_multiple=False,
                file_types=file_types,
            )

        if not result:
            return None
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else None
        return str(result)

    # ---- Bootstrap & dashboard ----

    def get_initial_state(self) -> dict[str, Any]:
        self._runtime.mark_window_ready()
        return {
            "version": __version__,
            "telemetry": self._runtime.fsm.snapshot(),
            "settings": self._runtime.config.to_dict(),
            "templates": self._runtime.detector.get_templates_status(),
            "recent_logs": self._runtime.logger.get_recent(5),
            "logs": self._runtime.logger.get_entries("ALL", limit=400),
            "pairing": self._runtime.pairing.get_status(),
            "recovery_notice": self._runtime.recovery_notice,
            "monitors": self._runtime.capture.list_monitors(),
        }

    def get_dashboard_state(self) -> dict[str, Any]:
        return {
            "telemetry": self._runtime.fsm.snapshot(),
            "recent_logs": self._runtime.logger.get_recent(5),
            "pairing": self._runtime.pairing.get_status(),
        }

    def dismiss_recovery_notice(self) -> dict[str, Any]:
        self._runtime.recovery_notice = {"recovered": False, "had_lock": False, "message": ""}
        return {"ok": True}

    def toggle_guard(self) -> dict[str, Any]:
        if self._runtime.fsm.is_active:
            return self._runtime.stop_guard(wait=False)
        return self._runtime.start_guard()

    def toggle_alerts_pause(self) -> dict[str, Any]:
        new_paused = not self._runtime.fsm.alerts_paused
        self._runtime.fsm.set_alerts_paused(new_paused)
        msg = "Тревоги поставлены на паузу." if new_paused else "Тревоги возобновлены."
        self._runtime.logger.info(msg, source="system")
        return {"ok": True, "alerts_paused": new_paused, "message": msg}

    # ---- Quick actions ----

    def test_telegram(self) -> dict[str, Any]:
        return self._runtime.telegram_bot.send_test_notification()

    def take_quick_screenshot(self) -> dict[str, Any]:
        settings = self._runtime.config.get()
        health = self._runtime.launcher.check_health(settings.game)
        window_rect = health.window.rect_dict if (health.window and settings.vision.capture_game_window) else None
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = get_screenshots_dir() / f"robrun_{stamp}.png"

        saved = self._runtime.capture.save_screenshot(
            target_path=out_path,
            vision_cfg=settings.vision,
            window_rect=window_rect,
            mode=settings.notifications.screenshot_mode,
        )
        if not saved:
            return {"ok": False, "message": "Не удалось снять скриншот экрана."}

        sent_tg = False
        if settings.telegram.bot_token and settings.telegram.alert_chat_ids:
            photo_bytes = saved.read_bytes()
            sent_count, _ = self._runtime.telegram_bot.broadcast_alert(
                f"Ручной скриншот ({datetime.now().strftime('%H:%M:%S')})",
                photo_bytes=photo_bytes,
            )
            sent_tg = sent_count > 0

        msg = f"Скриншот сохранён: {saved.name}" + (" и отправлен в Telegram." if sent_tg else ".")
        self._runtime.logger.info(msg, source="vision")
        return {"ok": True, "path": str(saved), "sent_tg": sent_tg, "message": msg}

    def manual_restore_config(self) -> dict[str, Any]:
        cfg_path = self._runtime.config.get().game.game_config_path
        res = self._runtime.config_guard.manual_restore(cfg_path)
        self._runtime.fsm.set_config_status(self._runtime.config_guard.is_temporary_active())
        return res

    # ---- Settings ----

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        try:
            updated = self._runtime.config.update_from_dict(patch)
            self._runtime.logger.info("Настройки сохранены.", source="config")
            return {"ok": True, "settings": updated.to_dict(), "message": "Настройки сохранены."}
        except Exception as exc:
            return {"ok": False, "message": f"Ошибка сохранения настроек: {exc}"}

    # ---- Telegram pairing ----

    def start_telegram_pairing(self, token: str, allow_simple_start: bool = False) -> dict[str, Any]:
        return self._runtime.pairing.start_pairing(
            token=token,
            allow_simple_start=allow_simple_start,
        )

    def cancel_telegram_pairing(self) -> dict[str, Any]:
        status = self._runtime.pairing.cancel_pairing(notify=True)
        return {"ok": True, "pairing": status}

    def get_pairing_status(self) -> dict[str, Any]:
        return {
            "pairing": self._runtime.pairing.get_status(),
            "settings": self._runtime.config.to_dict(),
        }

    # ---- Vision templates & calibration ----

    def get_templates_status(self) -> list[dict[str, Any]]:
        self._runtime.detector.reload_templates()
        return self._runtime.detector.get_templates_status()

    def browse_and_upload_template(self, template_key: str) -> dict[str, Any]:
        chosen = self._open_file_dialog(
            file_types=("Изображения PNG/JPG (*.png;*.jpg;*.jpeg)", "Все файлы (*.*)"),
        )
        if not chosen:
            return {"ok": False, "cancelled": True, "message": ""}
        return self._runtime.detector.upload_template(template_key, chosen)

    def remove_template(self, template_key: str) -> dict[str, Any]:
        return self._runtime.detector.remove_user_template(template_key)

    def test_detect_screen(self, template_key: str = "raid_banner") -> dict[str, Any]:
        settings = self._runtime.config.get()
        health = self._runtime.launcher.check_health(settings.game)
        window_rect = health.window.rect_dict if (health.window and settings.vision.capture_game_window) else None
        res = self._runtime.detector.test_on_current_screen(
            capture=self._runtime.capture,
            vision_cfg=settings.vision,
            template_key=template_key,
            window_rect=window_rect,
        )
        if res.get("ok"):
            self._runtime.logger.info(f"Тест экрана ({template_key}): {res['message']}", source="vision")
        return res

    def test_detect_screenshot_file(self, template_key: str = "raid_banner") -> dict[str, Any]:
        chosen = self._open_file_dialog(
            file_types=("Изображения (*.png;*.jpg;*.jpeg;*.bmp)", "Все файлы (*.*)"),
        )
        if not chosen:
            return {"ok": False, "cancelled": True, "message": ""}
        settings = self._runtime.config.get()
        res = self._runtime.detector.test_on_image_file(
            image_path=chosen,
            vision_cfg=settings.vision,
            template_key=template_key,
        )
        if res.get("ok"):
            self._runtime.logger.info(
                f"Тест скриншота ({Path(chosen).name}, {template_key}): {res['message']}",
                source="vision",
            )
        return res

    # ---- Game path pickers & config auto-discovery ----

    def browse_game_exe(self) -> dict[str, Any]:
        chosen = self._open_file_dialog(
            file_types=("Исполняемые файлы (*.exe)", "Все файлы (*.*)"),
        )
        if not chosen:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": chosen, "process_name": Path(chosen).name}

    def browse_game_config(self) -> dict[str, Any]:
        chosen = self._open_file_dialog(
            file_types=("Файлы настроек (*.ini;*.json;*.cfg)", "Все файлы (*.*)"),
        )
        if not chosen:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": chosen}

    def browse_custom_preset(self) -> dict[str, Any]:
        chosen = self._open_file_dialog(
            file_types=("Файлы настроек (*.ini;*.json;*.cfg)", "Все файлы (*.*)"),
        )
        if not chosen:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": chosen}

    def auto_find_game_config(self, exe_path: str = "") -> dict[str, Any]:
        paths = self._runtime.config_guard.auto_discover_config_paths(exe_path)
        if paths:
            return {
                "ok": True,
                "paths": paths,
                "selected": paths[0],
                "message": f"Найдено конфигов: {len(paths)}. Выбран: {Path(paths[0]).name}",
            }
        return {
            "ok": False,
            "paths": [],
            "message": "Конфиг игры не найден автоматически — укажите файл вручную.",
        }

    # ---- Logs ----

    def get_logs(self, level_filter: str = "ALL") -> list[dict[str, Any]]:
        return self._runtime.logger.get_entries(level_filter=level_filter, limit=500)

    def clear_logs(self) -> dict[str, Any]:
        self._runtime.logger.clear_buffer()
        self._runtime.logger.info("Буфер логов очищен.", source="system")
        return {"ok": True}

    def export_logs(self, level_filter: str = "ALL") -> dict[str, Any]:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_name = f"robrun_guard_logs_{stamp}.txt"
        chosen = self._open_file_dialog(
            file_types=("Текстовые файлы (*.txt)", "Все файлы (*.*)"),
            save=True,
            save_filename=default_name,
        )
        if not chosen:
            return {"ok": False, "cancelled": True, "message": ""}
        target = Path(chosen)
        if target.suffix.lower() != ".txt":
            target = target.with_suffix(".txt")
        try:
            saved = self._runtime.logger.export_text(target, level_filter=level_filter)
            return {"ok": True, "path": str(saved), "message": f"Логи экспортированы: {saved.name}"}
        except OSError as exc:
            return {"ok": False, "message": f"Ошибка экспорта логов: {exc}"}


def _configure_stdio_utf8() -> None:
    """
    Safely switch sys.stdout and sys.stderr to UTF-8 with replacement error handling.

    Handles `stream is None` (PyInstaller windowed mode `console=False`) and falls back
    to `io.TextIOWrapper` when `reconfigure()` is unavailable.
    """
    for attr in ("stdout", "stderr"):
        stream = getattr(sys, attr, None)
        if stream is None:
            continue

        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
                continue
            except Exception:
                pass

        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            try:
                wrapped = io.TextIOWrapper(
                    buffer,
                    encoding="utf-8",
                    errors="replace",
                    line_buffering=True,
                )
                setattr(sys, attr, wrapped)
            except Exception:
                pass


def _safe_print(text: str, stream_name: str = "stdout") -> None:
    """Write a line to stdout/stderr without raising on None streams or narrow encodings."""
    stream = getattr(sys, stream_name, None)
    if stream is None:
        return
    line = f"{text}\n"
    try:
        stream.write(line)
        stream.flush()
    except UnicodeEncodeError:
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            try:
                buffer.write(line.encode("utf-8", errors="replace"))
                buffer.flush()
                return
            except Exception:
                pass
        encoding = getattr(stream, "encoding", None) or "ascii"
        try:
            stream.write(line.encode(encoding, errors="replace").decode(encoding, errors="replace"))
            stream.flush()
        except Exception:
            pass
    except Exception:
        pass


def _install_signal_handlers(runtime: GuardRuntime) -> None:
    def _handle_sig(_signum: int, _frame: Any) -> None:
        runtime.shutdown()
        sys.exit(0)

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_sig)
            except (ValueError, OSError):
                pass


def main(argv: Optional[list[str]] = None) -> int:
    _configure_stdio_utf8()

    parser = argparse.ArgumentParser(description="RobRun Raid Guard")
    parser.add_argument(
        "--headless-check",
        action="store_true",
        help="Инициализировать приложение в режиме IDLE без открытия окна GUI и выйти (для проверки).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Включить DevTools WebView2.",
    )
    args = parser.parse_args(argv)

    runtime = GuardRuntime()
    atexit.register(runtime.shutdown)
    _install_signal_handlers(runtime)

    if args.headless_check:
        runtime.start_background_services()
        state = runtime.fsm.snapshot()
        templates = runtime.detector.get_templates_status()
        _safe_print(
            json.dumps(
                {
                    "ok": True,
                    "version": __version__,
                    "state": state["state"],
                    "config_status": state["config_status"],
                    "templates": [
                        {"filename": t["filename"], "loaded": t["loaded"]} for t in templates
                    ],
                },
                ensure_ascii=False,
            )
        )
        runtime.shutdown()
        return 0

    if webview is None:
        runtime.logger.error("Пакет pywebview не установлен.", source="system")
        runtime.shutdown()
        return 1

    ui_index = get_resource_path(Path("src") / "ui" / "index.html")
    if not ui_index.exists():
        runtime.logger.error(f"Не найден файл интерфейса: {ui_index}", source="system")
        runtime.shutdown()
        return 1

    api = BridgeAPI(runtime)
    window = webview.create_window(
        title="RobRun Raid Guard",
        url=ui_index.as_uri(),
        js_api=api,
        width=820,
        height=540,
        min_size=(760, 500),
        resizable=True,
        background_color="#0D0D10",
    )
    api._bind_window(window)

    def _on_closing() -> bool:
        runtime.shutdown()
        return True

    window.events.closing += _on_closing
    runtime.start_background_services()

    gui_backend = "edgechromium" if sys.platform == "win32" else None
    try:
        if gui_backend:
            webview.start(gui=gui_backend, debug=args.debug)
        else:
            webview.start(debug=args.debug)
    finally:
        runtime.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
