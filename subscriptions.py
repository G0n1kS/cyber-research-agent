"""Telegram commands and private, administrator-only subscription decisions."""

import fcntl
import logging
import os
import re
import sys
import time
import unicodedata
from contextlib import suppress
from datetime import datetime
from html import escape

import outbox
import store
from telegram_client import STATE, Telegram, TelegramError

ADMIN_HELP = "/users — подписчики\n/pending — заявки\n/remove — удалить подписчика\n/stats — статистика"
WELCOME = ("Подписка активна. Важные публикации придут сразу после анализа, "
           "сводка — в 09:00 МСК.\n/stop — отписаться.")


def profile(user):
    name = " ".join((user.get("first_name", ""), user.get("last_name", "")))
    name = "".join(c for c in name if unicodedata.category(c) != "Cf")
    username = user.get("username", "")
    return " ".join(name.split())[:150] or "Без имени", username[:32]


def identity(row):
    username = "@" + escape(row["username"]) if row["username"] else "нет username"
    return f'<b>{escape(row["name"])}</b> · {username}\nID: <code>{row["chat_id"]}</code>'


def request_card(db, admin, row):
    buttons = [[
        {"text": "Одобрить", "callback_data": f'approve:{row["id"]}'},
        {"text": "Отклонить", "callback_data": f'reject:{row["id"]}'},
    ]]
    outbox.notify(db, admin, "Заявка на подписку\n" + identity(row), buttons, row["id"])


def current(db, chat):
    return db.execute("""SELECT * FROM subscriptions WHERE chat_id=?
                         AND state IN ('active','pending')""", (chat,)).fetchone()


def transition(db, row, state):
    db.execute("UPDATE subscriptions SET state=?,changed=unixepoch() WHERE id=?", (state, row["id"]))
    # Cancel unsent notifications and retries belonging to this particular enrolment.
    db.execute("""UPDATE outbox SET state='cancelled',body=NULL,keyboard=NULL
                  WHERE subscription_id=? AND state='pending'""", (row["id"],))


def start(db, admin, user):
    chat = user["id"]
    row = current(db, chat)
    if not row:
        db.execute("""INSERT INTO subscriptions(chat_id,name,username,state,requested,changed)
                      VALUES(?,?,?,?,unixepoch(),unixepoch())""",
                   (chat, *profile(user), "active" if chat == admin else "pending"))
        row = current(db, chat)
        if chat != admin:
            request_card(db, admin, row)
            outbox.notify(db, chat, "Заявка отправлена администратору. Я сообщу о решении.\n"
                          "/stop — отменить заявку.", subscription=row["id"])
            return
    if row["state"] == "pending":
        text = "Заявка уже на рассмотрении. Для отмены — /stop."
    else:
        text = WELCOME + ("\n\n" + ADMIN_HELP if chat == admin else "")
    outbox.notify(db, chat, text, subscription=row["id"])


def stop(db, chat):
    row = current(db, chat)
    if row:
        transition(db, row, "stopped")
        text = "Заявка отменена." if row["state"] == "pending" else "Вы отписались от публикаций."
    else:
        text = "Активной подписки и заявки нет."
    outbox.notify(db, chat, text + " Для повторной подписки — /start.")


def stats(db):
    active, pending = db.execute("""SELECT count(*) FILTER(WHERE state='active'),
                                   count(*) FILTER(WHERE state='pending') FROM subscriptions""").fetchone()
    total, done, selected = db.execute("""SELECT count(*),count(score),
        count(*) FILTER(WHERE disposition IS NULL AND score IS NOT NULL) FROM items""").fetchone()
    good, sources, last = db.execute("""SELECT count(*) FILTER(WHERE error=''),count(*),
                                       max(success) FROM feeds""").fetchone()
    issues, articles = db.execute("SELECT count(*),coalesce(sum(amount),0) FROM receipts").fetchone()
    waiting, failed = db.execute("""SELECT count(*) FILTER(WHERE state='pending'),
        count(*) FILTER(WHERE state='failed') FROM outbox WHERE broadcast_id IS NOT NULL""").fetchone()
    checked = datetime.fromtimestamp(last).strftime("%d.%m %H:%M") if last else "ещё не было"
    return (
        "<b>Статистика бота</b>\n"
        f"Подписчиков: {active} · Заявок: {pending}\n"
        f"Источники: {good}/{sources} · Последний сбор: {checked}\n"
        f"Обработано: {done} · Ожидают анализа: {total - done}\n"
        f"Отобрано к отправке: {selected}\n"
        f"Выпусков: {issues} · Публикаций: {articles}\n"
        f"Доставок в очереди: {waiting} · Ошибок без повтора: {failed}\n"
        f"Следующая сводка: {store.meta(db, 'next_daily')} 09:00 МСК"
    )


def listing(db, admin, cmd, arg):
    pending = cmd == "/pending"
    size = 5 if pending else 10
    page = int(arg) if re.fullmatch(r"[1-9]\d{0,5}", arg) else 1
    rows = db.execute("""SELECT * FROM subscriptions WHERE state=? ORDER BY id LIMIT ? OFFSET ?""",
                      ("pending" if pending else "active", size + 1, (page - 1) * size)).fetchall()
    if not rows:
        outbox.notify(db, admin, "Ожидающих заявок нет." if pending else "Список пуст.")
        return
    if pending:
        for row in rows[:size]:
            request_card(db, admin, row)
    else:
        users = ["Вы (администратор)" if row["chat_id"] == admin else identity(row)
                 for row in rows[:size]]
        outbox.notify(db, admin, "<b>Подписчики</b>\n\n" + "\n\n".join(users))
    if len(rows) > size:
        outbox.notify(db, admin, f"Следующая страница: <code>{cmd} {page + 1}</code>")


def remove(db, admin, arg):
    if not arg:
        rows = db.execute("""SELECT * FROM subscriptions WHERE state='active' AND chat_id<>?
                             ORDER BY id LIMIT 10""", (admin,)).fetchall()
        buttons = [[{"text": f'Удалить: {row["name"][:30]} · {row["chat_id"]}',
                     "callback_data": f'remove:{row["id"]}'}] for row in rows]
        outbox.notify(db, admin, "Выберите подписчика или введите <code>/remove ID</code>. "
                      "Все ID доступны через /users." if rows else "Других подписчиков нет.", buttons)
        return
    if not re.fullmatch(r"[1-9]\d{0,17}", arg):
        outbox.notify(db, admin, "Формат: <code>/remove ID</code>. Посмотреть ID: /users.")
        return
    row = current(db, int(arg))
    if int(arg) == admin:
        outbox.notify(db, admin, "Администратора нельзя удалить. Для отключения публикаций — /stop.")
    elif not row or row["state"] != "active":
        outbox.notify(db, admin, "Активный подписчик не найден.")
    else:
        transition(db, row, "removed")
        outbox.notify(db, row["chat_id"], "Администратор отключил вашу подписку.")
        outbox.notify(db, admin, "Подписчик удалён.\n" + identity(row))


def command(db, admin, msg):
    user = msg.get("from", {})
    chat = msg.get("chat", {})
    uid = user.get("id")
    if (chat.get("type") != "private" or user.get("is_bot", True)
            or type(uid) is not int or uid <= 0 or chat.get("id") != uid):
        return
    parts = msg.get("text", "").strip().split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1] if len(parts) == 2 else ""
    db.execute("""UPDATE subscriptions SET name=?,username=? WHERE chat_id=?
                  AND state IN ('pending','active')""", (*profile(user), uid))
    if cmd == "/start":
        start(db, admin, user)
    elif cmd == "/stop":
        stop(db, uid)
    elif uid != admin:
        outbox.notify(db, uid, "Доступны /start — подписаться и /stop — отписаться.")
    elif cmd in ("/users", "/pending"):
        listing(db, admin, cmd, arg)
    elif cmd == "/remove":
        remove(db, admin, arg)
    elif cmd == "/stats":
        outbox.notify(db, admin, stats(db))
    else:
        outbox.notify(db, admin, ADMIN_HELP)


def decide(db, admin, query):
    sender = query.get("from", {})
    chat = query.get("message", {}).get("chat", {})
    if (sender.get("id") != admin or sender.get("is_bot", True)
            or chat.get("type") != "private" or chat.get("id") != admin):
        return "Нет доступа.", None
    match = re.fullmatch(r"(approve|reject|remove):([1-9]\d{0,17})", query.get("data", ""))
    if not match:
        return "Неизвестная кнопка.", None
    action, key = match.groups()
    expected = "active" if action == "remove" else "pending"
    row = db.execute("SELECT * FROM subscriptions WHERE id=? AND state=? AND chat_id<>?",
                     (int(key), expected, admin)).fetchone()
    if not row:
        return "Уже обработано или отменено.", None
    state, result, notice = {
        "approve": ("active", "Заявка одобрена.", "Заявка одобрена! " + WELCOME),
        "reject": ("rejected", "Заявка отклонена.", "Администратор отклонил заявку на подписку."),
        "remove": ("removed", "Подписчик удалён.", "Администратор отключил вашу подписку."),
    }[action]
    transition(db, row, state)
    outbox.notify(db, row["chat_id"], notice, subscription=row["id"])
    return result, result + "\n" + identity(row)


def handle(db, client, admin, update):
    """Commit state, outbound notifications and the getUpdates offset atomically."""
    uid = update["update_id"]
    query = update.get("callback_query")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if uid < int(store.meta(db, "telegram_offset", "0")):
            return
        if query:
            result, replacement = decide(db, admin, query)
        elif "message" in update:
            command(db, admin, update["message"])
        store.set_meta(db, "telegram_offset", uid + 1)
    if query:
        with suppress(TelegramError):
            client.answer(query["id"], result)
        if replacement:
            try:
                client.edit(admin, query["message"]["message_id"], replacement)
            except TelegramError:
                with db:
                    outbox.notify(db, admin, replacement)


def listen(db, client):
    admin = outbox.owner(db, client)
    configured = False
    print("Служба подписок запущена.")
    while True:
        if not configured:
            try:
                client.menu(admin)
                configured = True
                print("Меню Telegram настроено.")
            except TelegramError:
                print("Не удалось обновить меню Telegram.")
        outbox.flush(db, client)
        offset = int(store.meta(db, "telegram_offset", "0"))
        try:
            updates = client.updates(offset)
        except TelegramError as exc:
            print(f"{exc}. Приём команд будет возобновлён.")
            time.sleep(exc.retry_after if exc.status == 429 else 10)
            continue
        for update in updates:
            handle(db, client, admin, update)


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "updates.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        listen(store.connect(STATE / "news.sqlite3"), Telegram())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - never log URLs, chat IDs or message bodies
        print("Ошибка службы подписок:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
