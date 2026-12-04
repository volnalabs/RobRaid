"""Pure-requests Telegram Bot API client with ironclad owner_user_id command whitelist."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional

import requests

from src.core.config_store import AppSettings, ConfigStore
from src.core.logger import AppLogger

TELEGRAM_API_BASE = "https://api.telegram.org"
STATE_CONTROL_COMMANDS = {"/stop", "/sleep", "/reconnect"}
SLEEP_CONFIRM_TTL_SEC = 30.0


class TelegramBot:
    """
    Sends raid/reconnect/heartbeat alerts to `alert_chat_ids` and accepts commands
    STRICTLY from `owner_user_id` (`message.from.id`).

    Security invariants:
    1. Every incoming message is checked against `owner_user_id` BEFORE any command routing.
       Unauthorized users receive ZERO response and trigger a `[SECURITY]` audit log.
    2. State-control commands (`/stop`, `/sleep`, `/reconnect`) are accepted ONLY from a
       private chat (`chat.type == "private"`) with `owner_user_id`.
    3. `/sleep` requires BOTH the UI toggle (`allow_sleep_command=True`) AND a 30-second
       two-step `/sleep confirm` confirmation.
    """

    def __init__(
        self,
        config_store: ConfigStore,
        logger: Optional[AppLogger] = None,
        on_status: Optional[Callable[[], str]] = None,
        on_screen: Optional[Callable[[], Optional[bytes]]] = None,
        on_reconnect: Optional[Callable[[], str]] = None,
        on_pause: Optional[Callable[[bool], str]] = None,
        on_stop: Optional[Callable[[bool], str]] = None,
        on_sleep: Optional[Callable[[], None]] = None,
    ) -> None:
        self._config = config_store
        self._logger = logger
        self._on_status = on_status
        self._on_screen = on_screen
        self._on_reconnect = on_reconnect
        self._on_pause = on_pause
        self._on_stop = on_stop
        self._on_sleep = on_sleep

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._poll_idle_event = threading.Event()
        self._poll_idle_event.set()
        self._worker: Optional[threading.Thread] = None
        self._send_session = requests.Session()

        self._offset: Optional[int] = None
        self._last_raid_alert_ts: float = 0.0
        self._last_heartbeat_ts: float = time.monotonic()
        self._pending_sleep_deadline: float = 0.0

    # ------------------------------------------------------------------
    # Lifecycle & polling control
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the background long-polling listener for owner commands."""
        with self._lock:
            if self._worker and self._worker.is_alive():
                return
            self._stop_event.clear()
            self._paused_event.clear()
            self._worker = threading.Thread(
                target=self._poll_loop,
                name="TelegramBotPoller",
                daemon=True,
            )
            self._worker.start()

    def stop(self) -> None:
        """Stop polling cleanly."""
        worker: Optional[threading.Thread]
        with self._lock:
            self._stop_event.set()
            worker = self._worker
            self._worker = None
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=6.0)

    def pause_polling(self) -> None:
        """Temporarily pause getUpdates and wait for any in-flight poll to release."""
        self._paused_event.set()
        self._poll_idle_event.wait(timeout=5.0)

    def resume_polling(self) -> None:
        """Resume getUpdates after pairing ends."""
        with self._lock:
            self._offset = None
        self._paused_event.clear()

    def reset_alert_timers(self) -> None:
        """Reset cooldown and heartbeat timers when a new guard session starts."""
        with self._lock:
            self._last_raid_alert_ts = 0.0
            self._last_heartbeat_ts = time.monotonic()
            self._pending_sleep_deadline = 0.0

    # ------------------------------------------------------------------
    # Outbound HTTP API helpers
    # ------------------------------------------------------------------

    def send_message(
        self,
        chat_id: int,
        text: str,
        token_override: Optional[str] = None,
    ) -> tuple[bool, str]:
        token = (token_override or self._config.get().telegram.bot_token).strip()
        if not token:
            return False, "Bot Token не задан."
        url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
        try:
            resp = self._send_session.post(
                url,
                json={"chat_id": int(chat_id), "text": text},
                timeout=12.0,
            )
            data = resp.json()
            if data.get("ok"):
                return True, ""
            return False, str(data.get("description") or f"HTTP {resp.status_code}")
        except requests.RequestException as exc:
            return False, str(exc)
        except ValueError:
            return False, "Некорректный JSON-ответ Telegram API"

    def send_photo(
        self,
        chat_id: int,
        photo_bytes: bytes,
        caption: str = "",
        token_override: Optional[str] = None,
    ) -> tuple[bool, str]:
        token = (token_override or self._config.get().telegram.bot_token).strip()
        if not token:
            return False, "Bot Token не задан."
        url = f"{TELEGRAM_API_BASE}/bot{token}/sendPhoto"
        try:
            resp = self._send_session.post(
                url,
                data={"chat_id": str(int(chat_id)), "caption": caption[:1024]},
                files={"photo": ("screenshot.png", photo_bytes, "image/png")},
                timeout=20.0,
            )
            data = resp.json()
            if data.get("ok"):
                return True, ""
            return False, str(data.get("description") or f"HTTP {resp.status_code}")
        except requests.RequestException as exc:
            return False, str(exc)
        except ValueError:
            return False, "Некорректный JSON-ответ Telegram API"

    def broadcast_alert(
        self,
        text: str,
        photo_bytes: Optional[bytes] = None,
    ) -> tuple[int, list[str]]:
        """Send an outbound alert (with optional PNG screenshot) to all `alert_chat_ids`."""
        settings = self._config.get()
        token = settings.telegram.bot_token.strip()
        chat_ids = list(settings.telegram.alert_chat_ids)
        if not token:
            if self._logger:
                self._logger.warn("Отправка уведомления пропущена: Bot Token не задан.", source="telegram")
            return 0, ["Bot Token не задан."]
        if not chat_ids:
            if self._logger:
                self._logger.warn(
                    "Список alert_chat_ids пуст — выполните привязку или добавьте ID чата.",
                    source="telegram",
                )
            return 0, ["Список alert_chat_ids пуст."]

        sent = 0
        errors: list[str] = []
        for cid in chat_ids:
            if photo_bytes:
                ok, err = self.send_photo(cid, photo_bytes, caption=text, token_override=token)
                if not ok:
                    # Fallback to text message if photo upload failed
                    ok_txt, err_txt = self.send_message(cid, text, token_override=token)
                    if ok_txt:
                        ok = True
                    else:
                        err = f"{err}; text fallback: {err_txt}"
            else:
                ok, err = self.send_message(cid, text, token_override=token)

            if ok:
                sent += 1
            else:
                errors.append(f"chat_id={cid}: {err}")
                if self._logger:
                    self._logger.warn(
                        f"Не удалось отправить уведомление в chat_id={cid}: {err}",
                        source="telegram",
                    )
        return sent, errors

    def send_test_notification(self) -> dict[str, Any]:
        """Send a test verification message to all configured `alert_chat_ids`."""
        settings = self._config.get()
        token = settings.telegram.bot_token.strip()
        if not token:
            return {"ok": False, "message": "Укажите Bot Token в настройках Telegram."}
        chat_ids = list(settings.telegram.alert_chat_ids)
        if not chat_ids:
            return {
                "ok": False,
                "message": "Не заданы чаты для уведомлений (alert_chat_ids). Выполните привязку.",
            }

        now_str = datetime.now().strftime("%H:%M:%S")
        text = (
            f"RobRun Raid Guard — тестовое уведомление ({now_str}).\n"
            f"Владелец управления: {settings.telegram.owner_user_id or 'не привязан'}."
        )
        sent, errors = self.broadcast_alert(text)
        if sent > 0:
            msg = f"Тестовое сообщение отправлено ({sent}/{len(chat_ids)} чатов)."
            if errors:
                msg += f" Ошибки: {'; '.join(errors)}"
            if self._logger:
                self._logger.info(msg, source="telegram")
            return {"ok": True, "sent": sent, "errors": errors, "message": msg}

        err_msg = f"Не удалось отправить тестовое сообщение: {'; '.join(errors)}"
        return {"ok": False, "sent": 0, "errors": errors, "message": err_msg}

    def send_raid_alert(
        self,
        score: float,
        photo_bytes: Optional[bytes],
        alerts_paused: bool = False,
        stop_event: Optional[threading.Event] = None,
        is_paused_fn: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """
        Send raid alert with cooldown protection and optional 'Будильник' burst mode.

        Returns True if an alert was actually dispatched (not suppressed by cooldown or pause).
        """
        if alerts_paused:
            return False

        settings = self._config.get()
        notif = settings.notifications
        now = time.monotonic()

        with self._lock:
            if self._last_raid_alert_ts > 0 and (now - self._last_raid_alert_ts) < float(
                notif.raid_cooldown_sec
            ):
                return False
            self._last_raid_alert_ts = now

        now_str = datetime.now().strftime("%H:%M:%S")
        caption = (
            f"[ТРЕВОГА] ОБНАРУЖЕН РЕЙД В ROB RUN!\n"
            f"Время: {now_str}\n"
            f"Совпадение шаблона: {score * 100:.1f}%"
        )
        sent, _ = self.broadcast_alert(caption, photo_bytes=photo_bytes)
        if self._logger:
            self._logger.warn(
                f"Отправлена тревога о рейде ({score * 100:.1f}%, доставлено в {sent} чат(ов)).",
                source="telegram",
            )

        # Alarm mode ("Будильник"): consecutive messages with 2s pause
        if notif.alarm_mode and sent > 0:
            burst_total = max(3, min(5, int(notif.alarm_count)))
            # First message was the screenshot/caption; send remaining burst messages
            for idx in range(2, burst_total + 1):
                if stop_event and stop_event.wait(timeout=notif.alarm_interval_sec):
                    break
                if not stop_event:
                    time.sleep(notif.alarm_interval_sec)
                if is_paused_fn and is_paused_fn():
                    break
                alarm_text = f"[БУДИЛЬНИК {idx}/{burst_total}] РЕЙД В ROB RUN! Проверьте игру!"
                self.broadcast_alert(alarm_text)

        return sent > 0

    def send_disconnect_alert(self, reason: str, photo_bytes: Optional[bytes] = None) -> None:
        settings = self._config.get()
        if not settings.notifications.notify_disconnect:
            return
        now_str = datetime.now().strftime("%H:%M:%S")
        text = (
            f"[ВНИМАНИЕ] Разрыв соединения / сбой игры ({now_str}).\n"
            f"Причина: {reason}\n"
            f"Запущен цикл автопереподключения..."
        )
        self.broadcast_alert(text, photo_bytes=photo_bytes)

    def send_reconnect_alert(self, success: bool, details: str = "") -> None:
        settings = self._config.get()
        if not settings.notifications.notify_reconnect:
            return
        now_str = datetime.now().strftime("%H:%M:%S")
        if success:
            text = f"[ОК] Автопереподключение выполнено успешно ({now_str})."
        else:
            text = f"[ОШИБКА] Не удалось переподключиться к игре ({now_str})."
        if details:
            text += f"\n{details}"
        self.broadcast_alert(text)

    def maybe_send_heartbeat(self, status_summary: str) -> bool:
        """Send periodic 'Бот работает' heartbeat if enabled and interval elapsed."""
        settings = self._config.get()
        notif = settings.notifications
        if not notif.heartbeat_enabled:
            return False

        interval_sec = float(notif.heartbeat_interval_hours) * 3600.0
        now = time.monotonic()
        with self._lock:
            if (now - self._last_heartbeat_ts) < interval_sec:
                return False
            self._last_heartbeat_ts = now

        now_str = datetime.now().strftime("%H:%M:%S")
        text = f"[HEARTBEAT {now_str}] Бот работает.\n{status_summary}"
        sent, _ = self.broadcast_alert(text)
        if sent > 0 and self._logger:
            self._logger.info("Отправлен периодический Heartbeat в Telegram.", source="telegram")
        return sent > 0

    # ------------------------------------------------------------------
    # Inbound command polling & strict security gate
    # ------------------------------------------------------------------

    def _poll_loop(self) -> None:
        poll_session = requests.Session()
        active_token = ""

        try:
            while not self._stop_event.is_set():
                if self._paused_event.is_set():
                    self._stop_event.wait(0.5)
                    continue

                settings = self._config.get()
                token = settings.telegram.bot_token.strip()
                owner_id = settings.telegram.owner_user_id

                if not token or not owner_id:
                    self._stop_event.wait(1.5)
                    continue

                if token != active_token:
                    active_token = token
                    self._offset = None

                base_url = f"{TELEGRAM_API_BASE}/bot{token}"

                # Skip historical backlog on initial attach so stale /stop or /sleep never execute
                if self._offset is None:
                    try:
                        init_resp = poll_session.get(
                            f"{base_url}/getUpdates",
                            params={"offset": -1, "timeout": 0},
                            timeout=8.0,
                        )
                        init_data = init_resp.json()
                        if init_data.get("ok") and init_data.get("result"):
                            last_id = max(int(u["update_id"]) for u in init_data["result"])
                            self._offset = last_id + 1
                        else:
                            self._offset = 0
                    except Exception:
                        self._stop_event.wait(2.0)
                        continue

                params: dict[str, Any] = {
                    "timeout": 4,
                    "allowed_updates": '["message"]',
                }
                if self._offset and self._offset > 0:
                    params["offset"] = self._offset

                self._poll_idle_event.clear()
                try:
                    resp = poll_session.get(
                        f"{base_url}/getUpdates",
                        params=params,
                        timeout=9.0,
                    )
                    if self._stop_event.is_set() or self._paused_event.is_set():
                        continue
                    data = resp.json()
                except requests.RequestException:
                    self._stop_event.wait(2.0)
                    continue
                except ValueError:
                    self._stop_event.wait(2.0)
                    continue
                finally:
                    self._poll_idle_event.set()

                if not data.get("ok"):
                    err_code = data.get("error_code")
                    if err_code == 409:
                        # Temporary getUpdates conflict (e.g. pairing started concurrently)
                        self._stop_event.wait(1.5)
                    else:
                        self._stop_event.wait(3.0)
                    continue

                updates = data.get("result") or []
                for upd in updates:
                    uid = int(upd.get("update_id", 0))
                    self._offset = uid + 1
                    msg = upd.get("message")
                    if isinstance(msg, dict):
                        self.process_incoming_message(msg, settings=self._config.get())
        finally:
            self._poll_idle_event.set()
            poll_session.close()

    def process_incoming_message(
        self,
        message: dict[str, Any],
        settings: Optional[AppSettings] = None,
    ) -> bool:
        """
        Validate sender against strict `owner_user_id` whitelist and route owner commands.

        Returns True if an authorized owner command was handled, False if rejected/ignored.
        Exposed cleanly for unit tests as well as the live poller.
        """
        cfg = settings or self._config.get()
        owner_user_id = cfg.telegram.owner_user_id

        from_user = message.get("from") or {}
        sender_id = from_user.get("id")
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = str(chat.get("type") or "")
        text = str(message.get("text") or "").strip()

        if not text:
            return False

        # =====================================================================
        # MANDATORY SECURITY CHECK — EXECUTED BEFORE ANY COMMAND ROUTING
        # =====================================================================
        if not owner_user_id or sender_id is None or int(sender_id) != int(owner_user_id):
            if text.startswith("/") or chat_type == "private":
                if self._logger:
                    self._logger.security(
                        f"[SECURITY] Отклонена команда от неавторизованного user_id={sender_id} "
                        f"(chat_id={chat_id}, chat_type={chat_type})",
                        source="security",
                    )
            return False  # STRICT: NO REPLY TO UNAUTHORIZED SENDER!

        if not text.startswith("/") or chat_id is None:
            return False

        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        chat_int = int(chat_id)

        # State-control commands MUST originate from a private chat with owner_user_id
        if cmd in STATE_CONTROL_COMMANDS and chat_type != "private":
            if self._logger:
                self._logger.security(
                    f"[SECURITY] Команда {cmd} отклонена: разрешена только в личном чате "
                    f"(получена в chat_type={chat_type}, chat_id={chat_int}).",
                    source="security",
                )
            return False

        if self._logger:
            self._logger.info(
                f"Принята команда владельца: {cmd}{(' ' + arg) if arg else ''}",
                source="telegram",
            )

        if cmd in {"/help", "/start"}:
            self.send_message(
                chat_int,
                (
                    "Команды владельца RobRun Raid Guard:\n"
                    "/status — состояние FSM, аптайм, реконнекты, конфиг\n"
                    "/screen — моментальный скриншот игры/экрана\n"
                    "/pause — пауза отправки тревог о рейде\n"
                    "/resume — возобновить отправку тревог\n"
                    "/reconnect — принудительный реконнект (только ЛС)\n"
                    "/stop — остановка дежурства, закрытие игры, откат конфига (только ЛС)\n"
                    "/sleep — остановка + сон ПК (только ЛС, при включённой опции и /sleep confirm)"
                ),
            )
            return True

        if cmd == "/status":
            reply = self._on_status() if self._on_status else "Статус недоступен."
            self.send_message(chat_int, reply)
            return True

        if cmd == "/screen":
            photo = self._on_screen() if self._on_screen else None
            if photo:
                now_str = datetime.now().strftime("%H:%M:%S")
                self.send_photo(chat_int, photo, caption=f"Скриншот экрана ({now_str})")
            else:
                self.send_message(chat_int, "Не удалось получить скриншот экрана.")
            return True

        if cmd == "/pause":
            reply = self._on_pause(True) if self._on_pause else "Тревоги поставлены на паузу."
            self.send_message(chat_int, reply)
            return True

        if cmd == "/resume":
            reply = self._on_pause(False) if self._on_pause else "Отправка тревог возобновлена."
            self.send_message(chat_int, reply)
            return True

        if cmd == "/reconnect":
            reply = (
                self._on_reconnect()
                if self._on_reconnect
                else "Невозможно выполнить реконнект."
            )
            self.send_message(chat_int, reply)
            return True

        if cmd == "/stop":
            reply = (
                self._on_stop(True)
                if self._on_stop
                else "Команда остановки принята."
            )
            self.send_message(chat_int, reply)
            return True

        if cmd == "/sleep":
            return self._handle_sleep_command(chat_int, arg, cfg)

        self.send_message(chat_int, f"Неизвестная команда: {cmd}. Используйте /help.")
        return True

    def _handle_sleep_command(
        self,
        chat_id: int,
        arg: str,
        settings: AppSettings,
    ) -> bool:
        if not settings.telegram.allow_sleep_command:
            if self._logger:
                self._logger.security(
                    "[SECURITY] Команда /sleep отклонена: тумблер «Разрешить команду /sleep» выключен.",
                    source="security",
                )
            self.send_message(
                chat_id,
                "Команда /sleep отключена в настройках приложения. "
                "Включите «Разрешить команду /sleep» в Настройки → Telegram и доступ.",
            )
            return True

        now = time.monotonic()
        if arg.lower() != "confirm":
            with self._lock:
                self._pending_sleep_deadline = now + SLEEP_CONFIRM_TTL_SEC
            self.send_message(
                chat_id,
                "Подтверждение перевода ПК в спящий режим:\n"
                "Отправьте /sleep confirm в течение 30 секунд.\n"
                "Будет выполнена остановка дежурства, закрытие игры и откат оригинального конфига.",
            )
            return True

        with self._lock:
            valid = now <= self._pending_sleep_deadline
            self._pending_sleep_deadline = 0.0

        if not valid:
            self.send_message(
                chat_id,
                "Время подтверждения истекло (30 сек) или не было предварительной команды /sleep. "
                "Отправьте /sleep заново.",
            )
            return True

        self.send_message(
            chat_id,
            "Подтверждение принято. Останавливаю дежурство, закрываю игру, "
            "восстанавливаю настройки и перевожу ПК в сон...",
        )
        if self._on_sleep:
            threading.Thread(
                target=self._on_sleep,
                name="TelegramSleepTrigger",
                daemon=True,
            ).start()
        return True
