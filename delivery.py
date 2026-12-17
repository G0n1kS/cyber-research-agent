"""Prepare one issue for all active subscribers, independently of analysis."""

import re
import time
from datetime import datetime, timedelta
from html import escape, unescape
from urllib.parse import urlsplit

import outbox
from sources import DAY
from store import meta, set_meta


def card(row):
    domain = urlsplit(row["url"]).hostname.removeprefix("www.")
    date = datetime.fromtimestamp(row["published"]).strftime("%d.%m")
    link = f'<a href="{escape(row["url"])}">{escape(domain)}</a>'
    if row["ref"]:
        context = row["source"]
        if context.startswith("X · "):
            context = urlsplit(row["ref"]).hostname.removeprefix("www.")
        link += f' · <a href="{escape(row["ref"])}">{escape(context)}</a>'
    return (
        f'<b>{row["score"]}/10 · {escape(row["headline"])}</b>\n'
        f'{escape(row["summary"])}\n'
        f'<b>На практике:</b> {escape(row["practical"])}\n'
        f'{date} · {link}'
    )


def message(db, config, now):
    local = datetime.fromtimestamp(now)
    daily = local.hour >= 9 and local.date().isoformat() >= meta(db, "next_daily")
    first = not meta(db, "welcomed")
    kind = "daily" if daily else "first" if first else "urgent"
    cutoff = config["urgent_score"] if kind == "urgent" else config["daily_score"]
    oldest = now - (2 if kind == "urgent" else config["catchup_days"]) * DAY
    limit = {"first": 4, "daily": config["daily_limit"], "urgent": 4}[kind]
    rows = db.execute("""
        WITH ranked AS (
            SELECT *, row_number() OVER (
               PARTITION BY CASE
                   WHEN source LIKE 'arXiv%' OR source='HF Papers' THEN 'papers'
                   WHEN source LIKE 'TG %' THEN 'tg'
                   WHEN source LIKE 'X %' THEN 'x'
                   ELSE source END
               ORDER BY score DESC, published DESC, priority DESC
            ) AS position
            FROM items WHERE disposition IS NULL AND score>=? AND published>=?
        )
        SELECT * FROM ranked ORDER BY score DESC,position,published DESC,priority DESC LIMIT ?
    """, (cutoff, oldest, limit)).fetchall()
    if not rows and not daily:
        return None

    heading = {
        "first": "Первая подборка · ИИ и безопасность",
        "daily": "Утренняя сводка · " + local.strftime("%d.%m.%Y"),
        "urgent": "Важное · ИИ и безопасность",
    }[kind]
    text = f"<b>{heading}</b>"
    ids = []
    for row in rows:
        candidate = text + "\n\n" + card(row)
        visible = unescape(re.sub("<[^>]+>", "", candidate))
        if len(visible.encode("utf-16-le")) // 2 > 4000:
            break
        text = candidate
        ids.append(row["id"])
    if not ids:
        pending = db.execute("SELECT COUNT(*) FROM items WHERE score IS NULL").fetchone()[0]
        text += "\n\nНовых отобранных материалов пока нет."
        if pending:
            text += f" Ожидают анализа: {pending}."
    return kind, ids, text


def schedule(db, config, now):
    # Serializes the 09:00 timer and the regular scan even if they start together.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM subscriptions WHERE state='active' LIMIT 1").fetchone():
            return
        outgoing = message(db, config, now)
        if not outgoing:
            return
        kind, ids, text = outgoing
        outbox.broadcast(db, kind, ids, text, now)
        db.executemany("UPDATE items SET disposition=? WHERE id=?", [(kind, i) for i in ids])
        if ids:
            set_meta(db, "welcomed", 1)
        if kind == "daily":
            tomorrow = datetime.fromtimestamp(now).date() + timedelta(days=1)
            set_meta(db, "next_daily", tomorrow.isoformat())
            # Do not keep surfacing yesterday's runners-up on quiet days.
            db.execute("""UPDATE items SET disposition='archive'
                          WHERE disposition IS NULL AND score IS NOT NULL AND score<?""",
                       (config["urgent_score"],))
        db.execute("""UPDATE items SET disposition='archive' WHERE disposition IS NULL
                      AND score IS NOT NULL AND published<?""", (now - config["catchup_days"] * DAY,))
    print(f"Сформирована рассылка: {kind}, публикаций: {len(ids)}.")


def send(db, config, client, now=None):
    outbox.owner(db, client)
    schedule(db, config, int(time.time()) if now is None else now)
    outbox.flush(db, client, now)
    return not db.execute("""
        SELECT 1 FROM outbox o JOIN broadcasts b ON b.id=o.broadcast_id
        WHERE o.state='pending' AND b.receipt_id IS NULL LIMIT 1
    """).fetchone()
