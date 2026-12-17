"""SQLite is both the work queue and the delivery journal."""

import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import editor
from sources import DAY, Window, canonical, clean, jobs


def connect(path):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS feeds(
            name TEXT PRIMARY KEY, success INTEGER DEFAULT 0, etag TEXT DEFAULT '',
            modified TEXT DEFAULT '', error TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS items(
            id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, fingerprint TEXT UNIQUE NOT NULL,
            source TEXT NOT NULL, ref TEXT, published INTEGER, added INTEGER,
            title TEXT, text TEXT, priority INTEGER, attempts INTEGER DEFAULT 0,
            retry INTEGER DEFAULT 0, score INTEGER, topic TEXT, headline TEXT, summary TEXT,
            practical TEXT, analyzed INTEGER, disposition TEXT, sent INTEGER
        );
        CREATE INDEX IF NOT EXISTS queue ON items(score, retry);
        CREATE INDEX IF NOT EXISTS topics ON items(topic, analyzed);
        CREATE TABLE IF NOT EXISTS receipts(
            id INTEGER PRIMARY KEY, kind TEXT, sent INTEGER, amount INTEGER, message_id INTEGER
        );
        CREATE TABLE IF NOT EXISTS subscriptions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            name TEXT NOT NULL, username TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('pending','active','rejected','stopped','removed')),
            requested INTEGER NOT NULL, changed INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS current_subscription ON subscriptions(chat_id)
            WHERE state IN ('active','pending');
        CREATE TABLE IF NOT EXISTS broadcasts(
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, created INTEGER NOT NULL,
            body TEXT NOT NULL, item_ids TEXT NOT NULL, receipt_id INTEGER
        );
        CREATE TABLE IF NOT EXISTS outbox(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            subscription_id INTEGER, broadcast_id INTEGER, body TEXT, keyboard TEXT,
            state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_try INTEGER NOT NULL DEFAULT 0, sent INTEGER, message_id INTEGER,
            UNIQUE(broadcast_id,chat_id)
        );
        CREATE INDEX IF NOT EXISTS due_messages ON outbox(state,next_try);
    """)
    now = datetime.now()
    first = now.date() + timedelta(days=int(now.hour >= 9))
    with db:
        db.execute("INSERT OR IGNORE INTO meta VALUES('next_daily', ?)", (first.isoformat(),))
    return db


def meta(db, key, fallback=""):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else fallback


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (key, str(value)))


def window(db, name, now, config):
    row = db.execute("SELECT * FROM feeds WHERE name=?", (name,)).fetchone()
    if not row or not row["success"]:
        return Window(now, now - config["first_hours"] * 3600)
    # Keep overlap for delayed feeds, edits, timezone boundaries and clock drift.
    since = max(now - config["catchup_days"] * DAY, min(row["success"], now) - 8 * 3600)
    return Window(now, since, row["etag"], row["modified"])


def save(db, item, now, config):
    url = canonical(item.url)
    if not url or not now - config["catchup_days"] * DAY <= item.published <= now + 900:
        return 0
    item.title = clean(item.title)[:250]
    item.text = clean(item.text)[:1400]
    priority = editor.rank(item)
    if not priority:
        return 0
    key = re.sub(r"[\W_]+", "", item.title.casefold())
    if len(key) < 14:
        key = item.source + ":" + key
    cur = db.execute("""
        INSERT OR IGNORE INTO items
        (url, fingerprint, source, ref, published, added, title, text, priority)
        VALUES(?,?,?,?,?,?,?,?,?)
    """, (url, key, item.source, canonical(item.ref), item.published, now,
          item.title, item.text, priority))
    return cur.rowcount


def collect(db, config, x_token=None):
    now = int(time.time())
    tasks = jobs(config, x_token)
    seen = added = ok = 0

    def retrieve(job, win):
        return list(job(win))

    with ThreadPoolExecutor(max_workers=5) as pool:
        pending = {}
        for name, job in tasks.items():
            win = window(db, name, now, config)
            pending[pool.submit(retrieve, job, win)] = name, win
        for future in as_completed(pending):
            name, win = pending[future]
            try:
                results = future.result()
                seen += len(results)
                with db:
                    count = sum(save(db, entry, now, config) for entry in results)
                    db.execute("""INSERT OR REPLACE INTO feeds(name, success, etag, modified)
                                  VALUES(?,?,?,?)""", (name, now, win.etag, win.modified))
                added += count
                ok += 1
            except Exception as exc:  # noqa: BLE001 - isolate each external feed
                # Do not log exceptions that might contain a request URL or headers.
                error = type(exc).__name__
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if code:
                    error += f" {code}"
                with db:
                    db.execute("""INSERT INTO feeds(name,error) VALUES(?,?)
                                  ON CONFLICT(name) DO UPDATE SET error=excluded.error""", (name, error))
                print(f"Источник {name}: {error}")
    with db:
        db.execute("DELETE FROM items WHERE analyzed < ? AND disposition IS NOT NULL", (now - 90 * DAY,))
    print(f"Источники: {ok}/{len(tasks)}. Получено: {seen}, добавлено в очередь: {added}.")
    return ok


def batch(db, config, now):
    # One busy source must not crowd security advisories or new model releases out.
    return db.execute("""
        WITH candidates AS (
            SELECT *, row_number() OVER (
                PARTITION BY CASE
                    WHEN source LIKE 'arXiv%' OR source='HF Papers' THEN 'papers'
                    WHEN source LIKE 'TG %' THEN 'tg'
                    WHEN source LIKE 'X %' THEN 'x'
                    ELSE source END
                ORDER BY priority - (? - published)/43200 DESC, published DESC
            ) AS position
            FROM items WHERE score IS NULL AND retry<=?
        )
        SELECT * FROM candidates
        ORDER BY priority - (? - published)/43200 - (position-1) DESC, published DESC
        LIMIT ?
    """, (now, now, now, config["batch_size"])).fetchall()


def analyze_batch(db, config):
    now = int(time.time())
    cooldown = "blocked:" + config["model"]
    if int(meta(db, cooldown, "0")) > now:
        print("Ожидание окончания лимита модели. Очередь сохранена.")
        return 0
    rows = batch(db, config, now)
    if not rows:
        return 0
    previous = db.execute("""
        SELECT headline FROM items WHERE score>=7 AND analyzed>? ORDER BY analyzed DESC LIMIT 70
    """, (now - 7 * DAY,)).fetchall()
    try:
        answers = editor.analyze(config, rows, [row[0] for row in previous])
    except (editor.ModelError, ValueError, TypeError, KeyError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, editor.ModelError) else type(exc).__name__
        print(f"Модель: {reason}. Очередь сохранена.")
        with db:
            set_meta(db, cooldown, int(time.time()) + max(60, getattr(exc, "retry", 0)))
        return 0

    now = int(time.time())
    useful = 0
    with db:
        for row in rows:
            answer = answers.get(row["id"])
            if not answer:
                # A malformed or partial batch must never drop an unscored article.
                retry = now + min(6 * 3600, 900 * 2 ** min(5, row["attempts"]))
                db.execute("UPDATE items SET attempts=attempts+1,retry=? WHERE id=?", (retry, row["id"]))
                continue
            score = answer["score"]
            topic = answer.get("topic", "").casefold() if score >= 7 else ""
            if topic and db.execute("SELECT 1 FROM items WHERE topic=? AND score>=7 AND analyzed>?",
                                    (topic, now - 14 * DAY)).fetchone():
                score = 0
            selected = score >= config["daily_score"]
            useful += int(selected)
            fields = [clean(answer[k]) if selected else None for k in ("headline", "summary", "use")]
            db.execute("""
                UPDATE items SET score=?, topic=?, headline=?, summary=?, practical=?,
                analyzed=?, disposition=? WHERE id=?
            """, (score, topic, *fields, now, None if selected else "skip", row["id"]))
    print(f"Модель: оценено {len(answers)}/{len(rows)}, отобрано {useful}.")
    return len(answers)
