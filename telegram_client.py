"""Telegram Bot API. Neither the URL nor the request/response go to the log."""

import hashlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import requests
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".state"


class TelegramError(Exception):
    def __init__(self, status=0, retry_after=60):
        super().__init__(f"Telegram: HTTP {status}" if status else "Telegram: ошибка связи")
        self.status = status
        self.retry_after = retry_after


class Telegram:
    def __init__(self, root=ROOT, state=STATE):
        # dotenv_values never exports secrets to the browser or CLI subprocess.
        config = dotenv_values(root / ".env", interpolate=False)
        token = config.get("TELEGRAM_BOT_TOKEN") or ""
        destination = config.get("TELEGRAM_CHAT_ID") or ""
        if not re.fullmatch(r"[0-9]+:[\w-]+", token) or not re.fullmatch(
            r"@[\w]{4,32}|[1-9]\d{0,18}", destination
        ):
            raise ValueError("Проверьте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env")
        self._api = f"https://api.telegram.org/bot{token}/"
        self._target = destination.casefold()
        self._key = hashlib.sha256(
            (token.split(":")[0] + ":" + self._target).encode()
        ).hexdigest()
        self._binding = state / "recipient.json"
        self._http = requests.Session()
        self._http.trust_env = False

    def _call(self, method, **body):
        try:
            response = self._http.post(
                self._api + method, json=body, allow_redirects=False,
                timeout=(8, 15 + body.get("timeout", 0)),
            )
            data = response.json()
            if not isinstance(data, dict):
                raise TelegramError(response.status_code)
            if response.status_code != 200 or not data.get("ok"):
                delay = int(data.get("parameters", {}).get("retry_after", 60))
                raise TelegramError(response.status_code, max(delay, 1))
            return data["result"]
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise TelegramError() from None

    def bound_id(self):
        if not self._target.startswith("@"):
            return int(self._target)
        if self._binding.exists():
            saved = json.loads(self._binding.read_text())
            if saved.get("key") == self._key:
                return int(saved["chat"])
        return None

    def bind(self, timeout=0):
        if self.bound_id():
            return True
        updates = self._call("getUpdates", limit=100, timeout=timeout)
        for update in reversed(updates):
            msg = update.get("message", {})
            chat = msg.get("chat", {})
            sender = msg.get("from", {})
            if not (
                chat.get("type") == "private"
                and chat.get("id") == sender.get("id")
                and not sender.get("is_bot", True)
                and "@" + sender.get("username", "").casefold() == self._target
                and re.match(r"^/start(?:@\w+)?(?:\s|$)", msg.get("text", ""))
            ):
                continue
            current = self._call("getChat", chat_id=chat["id"])
            if (current.get("type") != "private" or current.get("id") != chat["id"]
                    or "@" + current.get("username", "").casefold() != self._target):
                continue
            self._binding.parent.mkdir(mode=0o700, exist_ok=True)
            tmp = self._binding.with_suffix(f".{os.getpid()}.tmp")
            with tmp.open("x") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump({"key": self._key, "chat": chat["id"]}, f)
            tmp.replace(self._binding)
            return True
        return False

    def updates(self, offset, timeout=25):
        return self._call("getUpdates", offset=offset, timeout=timeout, limit=100,
                          allowed_updates=["message", "callback_query"])

    def menu(self, admin):
        public = [
            {"command": "start", "description": "Подать заявку на подписку"},
            {"command": "stop", "description": "Отписаться или отменить заявку"},
        ]
        private = [
            {"command": "users", "description": "Список подписчиков"},
            {"command": "pending", "description": "Заявки на рассмотрении"},
            {"command": "remove", "description": "Удалить подписчика"},
            {"command": "stats", "description": "Статистика бота"},
        ]
        self._call("setMyCommands", scope={"type": "all_private_chats"}, commands=public)
        self._call("setMyCommands", scope={"type": "chat", "chat_id": admin},
                   commands=private + public)

    def answer(self, callback_id, text):
        self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    def edit(self, chat_id, message_id, text):
        self._call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                   parse_mode="HTML", reply_markup={"inline_keyboard": []})

    def send(self, html, *, recipient=None, quiet=False, keyboard=None):
        recipient = self.bound_id() if recipient is None else recipient
        if not recipient:
            raise TelegramError()
        extra = {"reply_markup": {"inline_keyboard": keyboard}} if keyboard else {}
        result = self._call(
            "sendMessage", chat_id=recipient, text=html, parse_mode="HTML",
            link_preview_options={"is_disabled": True}, disable_notification=quiet, **extra,
        )
        if (not isinstance(result, dict) or result.get("chat", {}).get("id") != recipient
                or result["chat"].get("type") != "private"
                or not result.get("message_id")):
            raise TelegramError()
        return result["message_id"]


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        client = Telegram()
        until = time.monotonic() + (int(sys.argv[1]) if len(sys.argv) > 1 else 0)
        while True:
            remaining = max(0, int(until - time.monotonic()))
            if client.bind(min(40, remaining)):
                print("Личный чат привязан.")
                break
            if remaining == 0:
                print("Ожидание /start с настроенного аккаунта.")
                break
            time.sleep(2)
    except (OSError, ValueError, TelegramError) as exc:
        print("Ошибка привязки:", type(exc).__name__)
        sys.exit(1)
