import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import delivery
import outbox
import sources
import store
import subscriptions
from telegram_client import TelegramError


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.db = store.connect(self.path)
        self.addCleanup(lambda: self.db.close())
        self.cfg = bot.settings()
        self.client = Mock()
        self.client.bound_id.return_value = 10
        self.client.send.return_value = 77
        self.admin = outbox.owner(self.db, self.client)
        self.seq = 0
        self.now = int(datetime(2026, 12, 16, 8, 59).timestamp())
        with self.db:
            store.set_meta(self.db, "next_daily", "2026-12-16")
            store.set_meta(self.db, "welcomed", 1)

    def update(self, **payload):
        self.seq += 1
        update = {"update_id": self.seq, **payload}
        subscriptions.handle(self.db, self.client, self.admin, update)
        return update

    def command(self, uid, text, username="", chat_type="private"):
        return self.update(message={
            "from": {"id": uid, "is_bot": False, "first_name": "<Анна & Олег>", "username": username},
            "chat": {"id": uid, "type": chat_type}, "text": text,
        })

    def click(self, data, by=10, chat=10):
        self.update(callback_query={
            "from": {"id": by, "is_bot": False}, "id": "test", "data": data,
            "message": {"chat": {"id": chat, "type": "private"}, "message_id": 41},
        })

    def member(self, uid):
        return subscriptions.current(self.db, uid)

    def drain(self):
        self.client.send.reset_mock()
        outbox.flush(self.db, self.client, self.now)
        return self.client.send.call_args_list

    def approve(self, uid):
        self.command(uid, "/start")
        self.click(f'approve:{self.member(uid)["id"]}')
        self.drain()

    def article(self, number, score=None):
        item = sources.Item("arXiv", f"https://arxiv.org/abs/2612.{10000+number}",
                            f"Agent skills for local LLM {number}", "Research", self.now)
        with self.db:
            self.assertEqual(store.save(self.db, item, self.now, self.cfg), 1)
            if score is not None:
                self.db.execute("""UPDATE items SET score=?, headline='Новый результат',
                    summary='Описание', practical='Сравнение' WHERE id=?""", (score, number))

    def test_request_survives_restart_and_duplicate_updates(self):
        update = self.command(20, "/start", "anna")
        self.db.close()
        self.db = store.connect(self.path)
        self.assertEqual(outbox.owner(self.db, self.client), self.admin)
        subscriptions.handle(self.db, self.client, self.admin, update)
        self.command(20, "/start", "anna")
        calls = self.drain()
        notices = [c for c in calls if c.kwargs["recipient"] == self.admin]
        self.assertEqual(len(notices), 1)
        card = notices[0]
        self.assertIn("&lt;Анна &amp; Олег&gt;", card.args[0])
        self.assertIn("@anna", card.args[0])
        self.assertIn("<code>20</code>", card.args[0])
        buttons = card.kwargs["keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["Одобрить", "Отклонить"])
        self.click(buttons[0]["callback_data"])
        self.assertEqual(self.member(20)["state"], "active")
        self.assertIn("одобрена", self.drain()[0].args[0])
        self.click(buttons[1]["callback_data"])
        self.assertEqual(self.member(20)["state"], "active")
        self.assertFalse(self.drain())

    def test_commands_and_callbacks_require_the_bound_private_admin(self):
        self.command(20, "/start")
        self.assertIn("нет username", self.drain()[0].args[0])
        key = self.member(20)["id"]
        for cmd in ("/users", "/pending", "/stats", "/remove 10"):
            self.command(20, cmd, username="admin")
        self.command(10, "/users", chat_type="group")
        replies = self.drain()
        self.assertEqual(len(replies), 4)
        for reply in replies:
            self.assertTrue(reply.args[0].startswith("Доступны /start"))
        for sender, chat in ((20, 10), (10, 20), (20, 20)):
            self.click(f"approve:{key}", by=sender, chat=chat)
        self.assertEqual(self.member(20)["state"], "pending")
        self.client.edit.assert_not_called()
        self.command(10, "/pending")
        self.assertEqual(self.drain()[0].kwargs["keyboard"][0][0]["callback_data"], f"approve:{key}")
        self.command(10, "/remove 10")
        self.assertEqual(self.member(10)["state"], "active")
        self.client.bound_id.return_value = 20
        with self.assertRaises(ValueError):
            outbox.owner(self.db, self.client)

    def test_rejection_cancellation_reapplication_and_stale_buttons(self):
        self.command(20, "/start")
        first = self.member(20)["id"]
        self.click(f"reject:{first}")
        self.assertIsNone(self.member(20))
        self.assertIn("отклонил", self.drain()[0].args[0])
        self.command(20, "/start")
        second = self.member(20)["id"]
        self.command(20, "/stop")
        self.command(20, "/start")
        self.click(f"approve:{first}")
        self.click(f"approve:{second}")
        self.assertEqual(self.member(20)["state"], "pending")
        self.assertNotIn(self.member(20)["id"], (first, second))

    def test_removal_by_id_and_button_and_owner_resubscribe(self):
        self.approve(20)
        self.command(10, "/users")
        self.command(10, "/stats")
        self.command(10, "/remove")
        users, stats, menu = self.drain()
        self.assertIn("<code>20</code>", users.args[0])
        self.assertIn("Подписчиков: 2", stats.args[0])
        button = menu.kwargs["keyboard"][0][0]["callback_data"]
        self.click(button)
        self.assertIsNone(self.member(20))
        self.approve(20)
        self.click(button)
        self.assertEqual(self.member(20)["state"], "active")
        self.command(10, "/remove 20")
        self.assertIsNone(self.member(20))
        self.command(10, "/stop")
        outbox.owner(self.db, self.client)
        self.assertIsNone(self.member(10))
        self.command(10, "/start")
        self.assertEqual(self.member(10)["state"], "active")

    def test_one_analysis_and_one_issue_with_independent_retries(self):
        self.approve(20)
        self.approve(30)
        self.command(40, "/start")
        self.drain()
        self.article(1)
        reply = {"items": [{"id": 1, "score": 9, "topic": "important", "headline": "Новая модель",
                            "summary": "Вышли открытые веса", "use": "Проверить на своих данных"}]}
        with patch("editor.run_model", return_value=reply) as model:
            self.assertEqual(store.analyze_batch(self.db, self.cfg), 1)
            self.client.send.reset_mock()
            self.client.send.side_effect = [11, TelegramError(429, 30), 13, 14]
            delivery.send(self.db, self.cfg, self.client, self.now)
            first = self.client.send.call_args_list
            self.assertEqual([c.kwargs["recipient"] for c in first], [10, 20, 30])
            self.assertEqual(len({c.args[0] for c in first}), 1)
            self.assertEqual(store.analyze_batch(self.db, self.cfg), 0)
            delivery.send(self.db, self.cfg, self.client, self.now + 10)
            self.assertEqual(self.client.send.call_count, 3)
            self.db.close()
            self.db = store.connect(self.path)
            delivery.send(self.db, self.cfg, self.client, self.now + 31)
            self.assertEqual(self.client.send.call_count, 4)
            self.assertEqual(self.client.send.call_args.kwargs["recipient"], 20)
            model.assert_called_once()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox WHERE state='sent'").fetchone()[0], 3)

    def test_stop_cancels_delayed_delivery_and_daily_only_reaches_active_chats(self):
        self.approve(20)
        self.approve(30)
        self.article(1, 9)
        self.article(2, 8)
        self.client.send.side_effect = [TelegramError(403), TelegramError(429, 60), 21]
        delivery.send(self.db, self.cfg, self.client, self.now)
        self.assertEqual(self.client.send.call_args.kwargs["recipient"], 30)
        self.client.send.side_effect = None
        self.command(20, "/stop")
        self.drain()
        self.client.send.reset_mock()
        for t in (60, 61):
            delivery.send(self.db, self.cfg, self.client, self.now + t)
        calls = self.client.send.call_args_list
        self.assertEqual([c.kwargs["recipient"] for c in calls], [10, 30])
        self.assertIn("Утренняя сводка", calls[0].args[0])
        self.assertNotIn("2612.10001", calls[0].args[0])
        self.assertEqual(calls[0].args[0], calls[1].args[0])

    def test_timer_and_listener_share_one_issue_and_recover_interrupted_send(self):
        self.article(1, 8)
        morning = self.now + 60
        worker = store.connect(self.path)
        self.addCleanup(worker.close)
        delivery.schedule(self.db, self.cfg, morning)
        delivery.schedule(worker, self.cfg, morning)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM broadcasts").fetchone()[0], 1)
        claimed = outbox.claim(worker, morning)
        self.assertEqual(claimed["chat_id"], self.admin)
        self.assertIsNone(outbox.claim(self.db, morning + 1))
        # A new subscriber must not receive the old issue, even when it is retried.
        self.approve(20)
        self.client.send.reset_mock()
        outbox.flush(self.db, self.client, morning + 91)
        self.client.send.assert_called_once()
        self.assertEqual(self.client.send.call_args.kwargs["recipient"], self.admin)
        self.assertIsNone(outbox.claim(worker, morning + 92))
