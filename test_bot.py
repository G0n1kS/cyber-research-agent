import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import delivery
import editor
import sources
import store
from telegram_client import Telegram, TelegramError


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.cfg = bot.settings()
        self.db = store.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = int(datetime(2026, 12, 14, 8, 59).timestamp())
        self.tg = Mock()
        self.tg.bound_id.return_value = 1
        self.tg.send.return_value = 42
        with self.db:
            store.set_meta(self.db, "next_daily", "2026-12-14")
            store.set_meta(self.db, "welcomed", 1)

    def add(self, n, score=None):
        article = sources.Item("arXiv", f"https://arxiv.org/abs/2612.{10000+n}v2",
                               f"Agent skills for local LLM {n}", "A study", self.now)
        with self.db:
            self.assertEqual(store.save(self.db, article, self.now, self.cfg), 1)
            if score is not None:
                self.db.execute("""UPDATE items SET score=?, headline=?, summary=?, practical=?
                                   WHERE id=?""", (score, f"Отчёт {n}", "<проверка>", "Сравнить", n))
        return article

    def test_delivery_recovers_from_outage_and_sleep_without_duplicate_alert(self):
        self.add(1, 9)
        self.add(2, 8)
        self.add(3, 7)
        self.tg.send.side_effect = [TelegramError(429, 15), 100, 101]
        self.assertFalse(delivery.send(self.db, self.cfg, self.tg, self.now))
        self.assertFalse(delivery.send(self.db, self.cfg, self.tg, self.now + 12))
        delivery.send(self.db, self.cfg, self.tg, self.now + 18)
        self.assertEqual(self.tg.send.call_count, 2)
        delivery.send(self.db, self.cfg, self.tg, self.now + 3600)
        delivery.send(self.db, self.cfg, self.tg, self.now + 3601)
        self.assertEqual(self.tg.send.call_count, 3)
        text = self.tg.send.call_args.args[0]
        self.assertNotIn("Отчёт 1", text)
        self.assertIn("Отчёт 2", text)
        self.assertIn("&lt;проверка&gt;", text)
        self.assertEqual(store.meta(self.db, "next_daily"), "2026-12-15")

    def test_offline_model_and_partial_response_leave_items_pending(self):
        self.add(1)
        self.add(2)
        with patch("editor.run_model", side_effect=editor.ModelError("HTTP 429", 3600)):
            self.assertEqual(store.analyze_batch(self.db, self.cfg), 0)
        self.assertEqual(len(store.batch(self.db, self.cfg, self.now)), 2)
        with patch("editor.run_model", return_value={"items": [
            {"id": 1, "score": 4}, {"id": 2, "score": 10, "headline": "Not valid"},
            {"id": 3, "score": 0}
        ]}) as call:
            self.assertEqual(store.analyze_batch(self.db, self.cfg), 0)
            call.assert_not_called()
            with self.db:
                store.set_meta(self.db, "blocked:" + self.cfg["model"], 0)
            self.assertEqual(store.analyze_batch(self.db, self.cfg), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM items WHERE score IS NULL").fetchone()[0], 1)

    def test_cross_source_duplicates_and_unsafe_links(self):
        item = self.add(1)
        item.url = "https://arxiv.org/pdf/2612.10001v3.pdf?utm_source=news"
        item.source = "HF Papers"
        item.title = "Local LLM agents, second edition"
        self.assertEqual(store.save(self.db, item, self.now, self.cfg), 0)
        self.assertFalse(sources.canonical("https://example.net@evil.com/"))
        self.assertFalse(sources.canonical("tg://example.com/"))
        self.assertFalse(editor.validate({"id": 1, "score": True}))

    def test_failed_collection_keeps_per_source_checkpoint(self):
        self.cfg["catchup_days"] = 7
        def broken(win):
            raise TimeoutError("do not log exception details")

        with self.db:
            self.db.execute("INSERT INTO feeds(name,success) VALUES('offline',?)", (self.now - 2*86400,))
        with patch("store.jobs", return_value={"offline": broken, "online": lambda win: []}), \
                patch("store.time.time", return_value=self.now):
            self.assertEqual(store.collect(self.db, self.cfg), 1)
        missed = store.window(self.db, "offline", self.now, self.cfg)
        current = store.window(self.db, "online", self.now, self.cfg)
        self.assertEqual(current.since - missed.since, 2 * 86400)

    def test_private_binding_requires_matching_account_and_start(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env").write_text("TELEGRAM_BOT_TOKEN=1:mock\nTELEGRAM_CHAT_ID=@target\n")
            client = Telegram(root, root)
            sender = {"id": 12, "is_bot": False, "username": "other"}
            chat = {"type": "private", "id": 12, "username": "target"}
            msg = {"text": "/start", "chat": chat, "from": sender}
            client._call = Mock(return_value=[{"message": msg}])
            self.assertFalse(client.bind())
            sender["username"] = "target"
            msg["text"] = "hello"
            self.assertFalse(client.bind())
            msg["text"] = "/start"
            client._call.side_effect = [[{"message": msg}], chat]
            self.assertTrue(client.bind())
            self.assertEqual(Telegram(root, root).bound_id(), 12)
            self.assertEqual(os.stat(root / "recipient.json").st_mode & 0o777, 0o600)
