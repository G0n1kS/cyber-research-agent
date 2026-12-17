"""One-shot jobs for the systemd user timers."""

import argparse
import fcntl
import logging
import os
import sys
import time
import tomllib
import warnings

from dotenv import dotenv_values

import delivery
import store
from telegram_client import ROOT, STATE, Telegram


def settings():
    with (ROOT / "config.toml").open("rb") as f:
        cfg = tomllib.load(f)
    if not (7 <= cfg["daily_score"] <= cfg["urgent_score"] <= 10
            and 1 <= cfg["batch_size"] <= 30 and 1 <= cfg["batches_per_run"] <= 5
            and 1 <= cfg["daily_limit"] <= 8 and 1 <= cfg["catchup_days"] <= 30
            and 30 <= cfg["model_timeout"] <= 300):
        raise ValueError("config.toml")
    return cfg


def status(db):
    def count(query):
        return db.execute("SELECT COUNT(*) FROM " + query).fetchone()[0]

    print("Чат привязан:", "да" if Telegram().bound_id() else "нет")
    print("Подписчиков:", count("subscriptions WHERE state='active'"),
          "· Заявок:", count("subscriptions WHERE state='pending'"))
    print("Доставок в очереди:", count("outbox WHERE state='pending' AND broadcast_id IS NOT NULL"))
    print("Источники без ошибки:", count("feeds WHERE error=''"), "/", count("feeds"))
    for row in db.execute("SELECT name,error FROM feeds WHERE error<>''"):
        print(row["name"], row["error"])
    print("Ожидают анализа:", count("items WHERE score IS NULL"))
    print("Оценено:", count("items WHERE score IS NOT NULL"))
    print("В подборке:", count("items WHERE score IS NOT NULL AND disposition IS NULL"))
    print("Следующая сводка:", store.meta(db, "next_daily"), "09:00")
    for row in db.execute("SELECT * FROM receipts ORDER BY id DESC LIMIT 5"):
        print(time.strftime("%Y-%m-%d %H:%M", time.localtime(row["sent"])),
              "Telegram OK:", row["kind"], row["amount"])


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    warnings.filterwarnings("ignore", category=UserWarning)
    parser = argparse.ArgumentParser(description="Локальный мониторинг ИИ и ИБ")
    parser.add_argument("action", choices=["run", "collect", "analyze", "send", "preview", "status"])
    action = parser.parse_args().action
    STATE.mkdir(mode=0o700, exist_ok=True)
    cfg = settings()
    db = store.connect(STATE / "news.sqlite3")
    if action == "status":
        status(db)
        return 0
    if action == "preview":
        result = delivery.message(db, cfg, int(time.time()))
        print(result[2] if result else "Сейчас нет публикаций к отправке.")
        return 0
    if action == "send":
        return 0 if delivery.send(db, cfg, Telegram()) else 1

    with (STATE / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Сбор уже выполняется.")
            return 0
        ok = True
        if action in ("run", "collect"):
            token = dotenv_values(ROOT / ".env", interpolate=False).get("X_BEARER_TOKEN")
            ok = bool(store.collect(db, cfg, token))
        if action in ("run", "analyze"):
            for _ in range(cfg["batches_per_run"]):
                if not store.analyze_batch(db, cfg):
                    break
                if action == "run" and store.meta(db, "welcomed"):
                    delivery.send(db, cfg, Telegram())
        if action == "run":
            delivery.send(db, cfg, Telegram())
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - public log boundary
        # In particular, do not print tracebacks with Bot API URLs.
        print("Ошибка запуска:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
