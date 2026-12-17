"""Durable per-chat delivery. Network calls never hold SQLite write locks."""

import json
import time

from store import meta, set_meta
from telegram_client import TelegramError


def owner(db, client):
    """Migrate the existing private chat once. Never infer ownership from /start."""
    admin = client.bound_id()
    if type(admin) is not int or admin <= 0:
        raise ValueError("Нет подтверждённого чата администратора")
    with db:
        db.execute("BEGIN IMMEDIATE")
        pinned = meta(db, "admin_id")
        if pinned and pinned != str(admin):
            raise ValueError("Привязка администратора изменилась")
        if not pinned:
            set_meta(db, "admin_id", admin)
            db.execute("""
                INSERT INTO subscriptions(chat_id,name,username,state,requested,changed)
                VALUES(?, 'Администратор', '', 'active', unixepoch(), unixepoch())
            """, (admin,))
    return admin


def notify(db, chat_id, text, keyboard=None, subscription=None):
    """Queue a command reply in the same transaction as the change it confirms."""
    db.execute("""INSERT INTO outbox(chat_id,body,keyboard,subscription_id)
                  VALUES(?,?,?,?)""",
               (chat_id, text, json.dumps(keyboard) if keyboard else None, subscription))


def broadcast(db, kind, ids, text, now):
    # Freeze the audience at publication time. A later approval starts with the next issue.
    issue = db.execute("""INSERT INTO broadcasts(kind,created,body,item_ids)
                          VALUES(?,?,?,?)""", (kind, now, text, json.dumps(ids))).lastrowid
    db.execute("""INSERT INTO outbox(chat_id,subscription_id,broadcast_id)
                  SELECT chat_id,id,? FROM subscriptions WHERE state='active'""", (issue,))


def claim(db, now):
    # The scanner, 09:00 timer and command service can run concurrently.
    # An interrupted worker's lease expires automatically.
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT o.*,b.kind,b.body AS issue_text,b.item_ids
            FROM outbox o LEFT JOIN broadcasts b ON b.id=o.broadcast_id
            WHERE o.state='pending' AND o.next_try<=?
            ORDER BY o.broadcast_id IS NOT NULL,o.id LIMIT 1
        """, (now,)).fetchone()
        if row:
            db.execute("UPDATE outbox SET attempts=attempts+1,next_try=? WHERE id=?",
                       (now + 90, row["id"]))
        return row


def confirm(db, row, message_id, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if row["broadcast_id"] is None:
            # Private command responses (which can include names and IDs) need no history.
            db.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
            return
        db.execute("""UPDATE outbox SET state='sent',message_id=?,sent=? WHERE id=?""",
                   (message_id, now, row["id"]))
        issue = row["broadcast_id"]
        if db.execute("SELECT receipt_id FROM broadcasts WHERE id=?", (issue,)).fetchone()[0]:
            return
        # Preserve the old receipts semantics: one verified receipt per issue,
        # irrespective of retries or number of recipients.
        ids = json.loads(row["item_ids"])
        receipt = db.execute("INSERT INTO receipts(kind,sent,amount,message_id) VALUES(?,?,?,?)",
                             (row["kind"], now, len(ids), message_id)).lastrowid
        db.execute("UPDATE broadcasts SET receipt_id=? WHERE id=?", (receipt, issue))
        db.executemany("UPDATE items SET sent=? WHERE id=?", [(now, i) for i in ids])


def flush(db, client, now=None, limit=30):
    sent = failed = 0
    for _ in range(limit):
        current = int(time.time()) if now is None else now
        row = claim(db, current)
        if not row:
            break
        try:
            message_id = client.send(
                row["issue_text"] or row["body"], recipient=row["chat_id"],
                quiet=row["kind"] == "first",
                keyboard=json.loads(row["keyboard"]) if row["keyboard"] else None,
            )
        except TelegramError as exc:
            # Blocking the bot or an invalid chat is permanent for this delivery.
            state = "failed" if exc.status in (400, 403) else "pending"
            delay = max(exc.retry_after, min(3600, 10 * 2 ** min(9, row["attempts"])))
            with db:
                db.execute("""UPDATE outbox SET state=?,next_try=? WHERE id=? AND state='pending'""",
                           (state, current + delay, row["id"]))
            failed += 1
            continue
        confirm(db, row, message_id, current)
        sent += 1
    if sent or failed:
        print(f"Telegram: отправлено сообщений {sent}, ошибок {failed}.")
    return sent
