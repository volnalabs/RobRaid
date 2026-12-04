"""Secure one-time 6-digit code pairing for binding owner_user_id via Telegram /start."""

from __future__ import annotations

import secrets
import threading
import time
from typing import Any, Callable, Optional

import requests

from src.core.config_store import ConfigStore
from src.core.logger import AppLogger

TELEGRAM_API_BASE = "https://api.telegram.org"
PAIRING_TTL_SECONDS = 60.0


def validate_bot_token(token: str, timeout: float = 10.0) -> dict[str, Any]:
    """Validate a Telegram bot token via `getMe` and return bot identity details."""
    clean = (token or "").strip()
    if not clean or ":" not in clean:
        return {"ok": False, "error": "Некорректный формат Bot Token."}

    url = f"{TELEGRAM_API_BASE}/bot{clean}/getMe"
    try:
        resp = requests.get(url, timeout=timeout)
        payload = resp.json()
    except requests.RequestException as exc:
        return {"ok": False, "error": f"Ошибка сети при проверке токена: {exc}"}
    except ValueError:
        return {"ok": False, "error": "Некорректный ответ Telegram API."}

    if not payload.get("ok"):
        desc = payload.get("description") or f"HTTP {resp.status_code}"
        return {"ok": False, "error": f"Telegram отклонил токен: {desc}"}

    result = payload.get("result") or {}
    return {
        "ok": True,
        "bot_id": result.get("id"),
        "bot_username": str(result.get("username") or "").lstrip("@"),
        "first_name": str(result.get("first_name") or ""),
    }


class TelegramPairingManager:
    """
    Manages time-limited (60s) one-time 6-digit code pairing to bind `owner_user_id`.

    Pairing only succeeds from a private chat (`chat.type == "private"`).
    By default requires exact `/start <6-DIGIT-CODE>` so no bystander can hijack ownership.
    """

    def __init__(
        self,
        config_store: ConfigStore,
        logger: Optional[AppLogger] = None,
        on_pairing_update: Optional[Callable[[dict[str, Any]], None]] = None,
        on_pause_bot_polling: Optional[Callable[[], None]] = None,
        on_resume_bot_polling: Optional[Callable[[], None]] = None,
    ) -> None:
        self._config = config_store
        self._logger = logger
        self._on_pairing_update = on_pairing_update
        self._on_pause_bot_polling = on_pause_bot_polling
        self._on_resume_bot_polling = on_resume_bot_polling

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker: Optional[threading.Thread] = None

        self._active: bool = False
        self._completed: bool = False
        self._bot_username: str = ""
        self._code: str = ""
        self._require_code: bool = True
        self._expires_at: float = 0.0
        self._paired_owner_id: Optional[int] = None
        self._error: str = ""

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            seconds_left = max(0, int(round(self._expires_at - time.monotonic()))) if self._active else 0
            return {
                "active": self._active,
                "completed": self._completed,
                "bot_username": self._bot_username,
                "code": self._code if self._active else "",
                "require_code": self._require_code,
                "seconds_left": seconds_left,
                "paired_owner_id": self._paired_owner_id,
                "error": self._error,
            }

    def start_pairing(
        self,
        token: Optional[str] = None,
        allow_simple_start: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Validate bot token, generate one-time 6-digit code (60s TTL), and poll for /start."""
        self.cancel_pairing(notify=False)

        settings = self._config.get()
        bot_token = (token if token is not None else settings.telegram.bot_token).strip()
        if not bot_token:
            return {"ok": False, "error": "Сначала укажите Bot Token от @BotFather."}

        simple_mode = (
            bool(allow_simple_start)
            if allow_simple_start is not None
            else settings.telegram.pairing_allow_simple_start
        )

        check = validate_bot_token(bot_token)
        if not check.get("ok"):
            return {"ok": False, "error": check.get("error", "Ошибка валидации токена.")}

        bot_username = str(check.get("bot_username") or "")
        # Persist validated token & username immediately
        self._config.update_from_dict(
            {
                "telegram": {
                    "bot_token": bot_token,
                    "bot_username": bot_username,
                    "pairing_allow_simple_start": simple_mode,
                }
            }
        )

        # Pause main bot poller so Telegram getUpdates does not collide (HTTP 409)
        if self._on_pause_bot_polling:
            try:
                self._on_pause_bot_polling()
            except Exception:
                pass

        one_time_code = f"{secrets.randbelow(900000) + 100000:06d}"
        with self._lock:
            self._stop_event.clear()
            self._active = True
            self._completed = False
            self._bot_username = bot_username
            self._code = one_time_code
            self._require_code = not simple_mode
            self._expires_at = time.monotonic() + PAIRING_TTL_SECONDS
            self._paired_owner_id = None
            self._error = ""

            self._worker = threading.Thread(
                target=self._poll_loop,
                args=(bot_token, bot_username, one_time_code, not simple_mode),
                name="TelegramPairingThread",
                daemon=True,
            )
            self._worker.start()

        if self._logger:
            cmd_hint = f"/start {one_time_code}" if not simple_mode else "/start"
            self._logger.info(
                f"Режим привязки Telegram запущен для @{bot_username} (60 сек). Ожидается {cmd_hint}.",
                source="telegram",
            )

        status = self.get_status()
        self._emit_update(status)
        return {"ok": True, **status}

    def cancel_pairing(self, notify: bool = True) -> dict[str, Any]:
        """Cancel an active pairing session and resume regular bot polling."""
        worker: Optional[threading.Thread]
        was_active: bool
        with self._lock:
            was_active = self._active
            self._active = False
            self._code = ""
            self._expires_at = 0.0
            self._stop_event.set()
            worker = self._worker
            self._worker = None

        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=3.0)

        if was_active and self._on_resume_bot_polling:
            try:
                self._on_resume_bot_polling()
            except Exception:
                pass

        status = self.get_status()
        if notify and was_active:
            if self._logger:
                self._logger.info("Режим привязки Telegram отменён.", source="telegram")
            self._emit_update(status)
        return status

    def _poll_loop(
        self,
        bot_token: str,
        bot_username: str,
        expected_code: str,
        require_code: bool,
    ) -> None:
        session = requests.Session()
        base_url = f"{TELEGRAM_API_BASE}/bot{bot_token}"
        offset: Optional[int] = None

        try:
            # Flush stale updates so old /start messages cannot hijack pairing
            try:
                flush_resp = session.get(
                    f"{base_url}/getUpdates",
                    params={"offset": -1, "timeout": 0},
                    timeout=8.0,
                )
                flush_data = flush_resp.json()
                if flush_data.get("ok") and flush_data.get("result"):
                    last_uid = max(int(u["update_id"]) for u in flush_data["result"])
                    offset = last_uid + 1
            except Exception:
                pass

            while not self._stop_event.is_set():
                remaining = self._expires_at - time.monotonic()
                if remaining <= 0:
                    with self._lock:
                        self._active = False
                        self._code = ""
                        self._error = "Время ожидания привязки истекло (60 сек). Повторите попытку."
                    if self._logger:
                        self._logger.warn(
                            "Время привязки Telegram истекло (60 сек).",
                            source="telegram",
                        )
                    self._emit_update(self.get_status())
                    return

                poll_timeout = max(1, min(4, int(remaining)))
                params: dict[str, Any] = {
                    "timeout": poll_timeout,
                    "allowed_updates": '["message"]',
                }
                if offset is not None:
                    params["offset"] = offset

                try:
                    resp = session.get(
                        f"{base_url}/getUpdates",
                        params=params,
                        timeout=poll_timeout + 5.0,
                    )
                    data = resp.json()
                except requests.RequestException:
                    self._stop_event.wait(1.0)
                    continue
                except ValueError:
                    self._stop_event.wait(1.0)
                    continue

                if not data.get("ok"):
                    if data.get("error_code") == 409:
                        self._stop_event.wait(1.0)
                        continue
                    err_desc = str(data.get("description") or "Ошибка Telegram API")
                    with self._lock:
                        self._active = False
                        self._code = ""
                        self._error = err_desc
                    self._emit_update(self.get_status())
                    return

                updates = data.get("result") or []
                for upd in updates:
                    uid = int(upd.get("update_id", 0))
                    offset = uid + 1
                    msg = upd.get("message")
                    if not isinstance(msg, dict):
                        continue

                    if self._handle_candidate_message(
                        session=session,
                        base_url=base_url,
                        msg=msg,
                        bot_username=bot_username,
                        expected_code=expected_code,
                        require_code=require_code,
                    ):
                        return
        finally:
            session.close()
            if self._on_resume_bot_polling:
                try:
                    self._on_resume_bot_polling()
                except Exception:
                    pass

    def _handle_candidate_message(
        self,
        session: requests.Session,
        base_url: str,
        msg: dict[str, Any],
        bot_username: str,
        expected_code: str,
        require_code: bool,
    ) -> bool:
        chat = msg.get("chat") or {}
        chat_type = str(chat.get("type") or "")
        chat_id = chat.get("id")
        from_user = msg.get("from") or {}
        sender_id = from_user.get("id")
        text = str(msg.get("text") or "").strip()

        if sender_id is None or chat_id is None or not text:
            return False

        # Only private chats may bind ownership
        if chat_type != "private":
            if text.startswith("/start") and self._logger:
                self._logger.security(
                    f"[SECURITY] Попытка привязки из неличного чата ({chat_type}, user_id={sender_id}) отклонена.",
                    source="security",
                )
            return False

        parts = text.split()
        cmd_head = parts[0].split("@", 1)[0].lower()
        if cmd_head != "/start":
            return False

        provided_code = parts[1].strip() if len(parts) > 1 else ""
        if require_code:
            if not secrets.compare_digest(provided_code, expected_code):
                if self._logger:
                    self._logger.security(
                        f"[SECURITY] Неверный код привязки от user_id={sender_id} — проигнорировано.",
                        source="security",
                    )
                return False

        owner_int = int(sender_id)
        chat_int = int(chat_id)
        self._config.set_paired_owner(
            owner_user_id=owner_int,
            chat_id=chat_int,
            bot_username=bot_username,
        )

        with self._lock:
            self._active = False
            self._completed = True
            self._code = ""
            self._expires_at = 0.0
            self._paired_owner_id = owner_int
            self._error = ""

        confirm_text = (
            f"Подключено. Ваш Telegram ID: {owner_int}. "
            "Управление доступно только вам."
        )
        try:
            session.post(
                f"{base_url}/sendMessage",
                json={"chat_id": chat_int, "text": confirm_text},
                timeout=10.0,
            )
        except Exception:
            pass

        if self._logger:
            self._logger.info(
                f"Telegram успешно привязан к владельцу owner_user_id={owner_int} (@{bot_username}).",
                source="telegram",
            )
        self._emit_update(self.get_status())
        return True

    def _emit_update(self, status: dict[str, Any]) -> None:
        if self._on_pairing_update:
            try:
                self._on_pairing_update(status)
            except Exception:
                pass
