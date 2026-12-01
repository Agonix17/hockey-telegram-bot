import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path

from test_storage import FakeBot, FakeQuery, FakeMessage, FakeChat
import bot_v2 as bot


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        bot.DB_PATH = Path(self.tmp.name) / "old.sqlite3"
        # A legacy table with incompatible constraints must be preserved.
        con = sqlite3.connect(bot.DB_PATH)
        try:
            con.execute("CREATE TABLE drafts(original_post TEXT NOT NULL, status TEXT CHECK(status IN ('pending','rejected'))) ")
            con.commit()
        finally:
            con.close()
        bot.init_db()
        bot.DRAFT_ID, bot.PUBLIC_ID, bot.BOT_ID = FakeChat.id, -100999, 9876
        self.fake_bot = FakeBot()
        self.context = types.SimpleNamespace(bot=self.fake_bot)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def press(self, data, message):
        query = FakeQuery(data, message)
        update = types.SimpleNamespace(callback_query=query, effective_user=types.SimpleNamespace(id=bot.ADMIN))
        await bot.callback(update, self.context)
        return query

    async def post(self, text, message_id, reply_id=None, author_id=None):
        msg = types.SimpleNamespace(
            chat=FakeChat(), message_id=message_id, text=text,
            caption=None, reply_markup=None,
            reply_to_message=(types.SimpleNamespace(message_id=reply_id) if reply_id else None),
            from_user=(types.SimpleNamespace(id=author_id) if author_id else None),
        )
        await bot.channel_post(types.SimpleNamespace(channel_post=msg), self.context)

    async def test_edit_publish_rate_and_note(self):
        msg = FakeMessage()
        await self.press("edit", msg)
        row = bot.get_or_create(msg)
        self.assertEqual(row["post"], "Только текст самого поста.")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(bot.state()["action"], "edit")
        # Bot prompt, Make draft and an unrelated reply cannot change the post.
        await self.post("Подсказка бота", 990, author_id=bot.BOT_ID)
        await self.post("📝 ЧЕРНОВИК\n\nНовая новость", 991)
        await self.post("Чужой ответ", 992, reply_id=123)
        self.assertEqual(bot.get_draft(row["id"])["post"], row["post"])
        await self.post("Исправленный текст.", 993, reply_id=990)
        self.assertEqual(bot.get_draft(row["id"])["post"], "Исправленный текст.")
        self.assertEqual(bot.get_draft(row["id"])["original_post"], row["post"])
        self.assertIsNone(bot.state())
        # The follow-up bot message carries the draft ID, unlike Make's initial keyboard.
        edited = types.SimpleNamespace(chat=FakeChat(), message_id=994, text="📝 ЧЕРНОВИК\n\nИсправленный текст.", caption=None)
        await self.press(f"publish:{row['id']}", edited)
        public = [x for x in self.fake_bot.sent if x["chat_id"] == bot.PUBLIC_ID]
        self.assertEqual([x["text"] for x in public], ["Исправленный текст."])
        await self.press(f"publish:{row['id']}", edited)
        self.assertEqual(len([x for x in self.fake_bot.sent if x["chat_id"] == bot.PUBLIC_ID]), 1)
        await self.press(f"rate:importance:{row['id']}:5", edited)
        await self.press(f"rate:writing:{row['id']}:4", edited)
        await self.post("Слишком длинно", 995, reply_id=994)
        saved = bot.get_draft(row["id"])
        self.assertEqual((saved["importance_rating"], saved["writing_rating"], saved["note"]), (5, 4, "Слишком длинно"))

    async def test_reject_and_note_none(self):
        msg = FakeMessage()
        await self.press("reject", msg)
        self.assertEqual(bot.get_or_create(msg)["status"], "rejected")
        self.assertEqual(self.fake_bot.sent, [])
        second = types.SimpleNamespace(chat=FakeChat(), message_id=79, text=msg.text, caption=None)
        row = bot.get_or_create(second)
        await self.press("approve", second)
        await self.press(f"rate:importance:{row['id']}:3", second)
        await self.press(f"rate:writing:{row['id']}:2", second)
        await self.press(f"note_none:{row['id']}", second)
        self.assertIsNone(bot.state())
        self.assertEqual(bot.get_draft(row["id"])["note"], "")

    async def test_network_failure_does_not_allow_duplicate_publication(self):
        class FailingBot(FakeBot):
            async def send_message(self, **kwargs):
                if kwargs["chat_id"] == bot.PUBLIC_ID:
                    raise TimeoutError("simulated timeout")
                return await super().send_message(**kwargs)

        self.fake_bot = FailingBot()
        self.context = types.SimpleNamespace(bot=self.fake_bot)
        msg = FakeMessage()
        await self.press("publish", msg)
        row = bot.get_or_create(msg)
        self.assertEqual(row["status"], "uncertain")
        await self.press("publish", msg)
        self.assertEqual(bot.get_draft(row["id"])["status"], "uncertain")
        self.assertEqual(len([x for x in self.fake_bot.sent if x["chat_id"] == bot.PUBLIC_ID]), 0)

    async def test_export_contains_original_and_edited_post(self):
        import csv
        import subprocess
        import sys

        msg = FakeMessage()
        row = bot.get_or_create(msg)
        with bot.db() as con:
            con.execute("""UPDATE v2_drafts SET post=?, status='published',
                         importance_rating=5, writing_rating=4, note=? WHERE id=?""",
                        ("Исправленный текст.", "Короче", row["id"]))
        output = Path(self.tmp.name) / "feedback.csv"
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "export_feedback.py"),
             "--db", str(bot.DB_PATH), "--output", str(output)],
            capture_output=True, text=True, check=True,
        )
        with output.open(encoding="utf-8-sig", newline="") as file:
            records = list(csv.DictReader(file))
        self.assertIn("1", result.stdout)
        self.assertEqual(records[0]["original_post"], "Только текст самого поста.")
        self.assertEqual(records[0]["post"], "Исправленный текст.")
        self.assertEqual(records[0]["note"], "Короче")


if __name__ == "__main__":
    unittest.main()
