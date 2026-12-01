import importlib
import os
import sqlite3
import sys
import tempfile
import types
import unittest
import asyncio
from pathlib import Path


def install_telegram_import_stubs():
    """Allow storage tests to run without installing the Telegram SDK."""
    telegram = types.ModuleType("telegram")
    class InlineKeyboardButton:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    telegram.InlineKeyboardButton = InlineKeyboardButton
    telegram.InlineKeyboardMarkup = InlineKeyboardMarkup
    telegram.Update = type("Update", (), {})
    constants = types.ModuleType("telegram.constants")
    constants.ParseMode = types.SimpleNamespace(HTML="HTML")

    telegram_ext = types.ModuleType("telegram.ext")
    telegram_ext.Application = type("Application", (), {})
    telegram_ext.CallbackQueryHandler = type("CallbackQueryHandler", (), {})
    telegram_ext.ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=object)
    telegram_ext.MessageHandler = type("MessageHandler", (), {})
    telegram_ext.filters = types.SimpleNamespace(
        UpdateType=types.SimpleNamespace(CHANNEL_POST=object())
    )

    sys.modules.setdefault("telegram", telegram)
    sys.modules.setdefault("telegram.ext", telegram_ext)
    sys.modules.setdefault("telegram.constants", constants)


install_telegram_import_stubs()
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_USER_ID", "123456789")
os.environ.setdefault("DRAFT_CHANNEL_ID", "@draft")
os.environ.setdefault("CHANNEL_ID", "@published")
main = importlib.import_module("main")


class FakeChat:
    id = -100123


class FakeMessage:
    chat = FakeChat()
    message_id = 77
    text = (
        "📝 ЧЕРНОВИК\n\n"
        "Только текст самого поста.\n\n"
        "Заметка редактору: Это не должно публиковаться.\n"
        "Источник: https://example.com/news"
    )
    caption = None


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        main.DB_PATH = Path(self.temp_dir.name) / "bot.sqlite3"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_migrates_legacy_database_and_keeps_moderation_note_separate(self):
        con = sqlite3.connect(main.DB_PATH)
        try:
            con.executescript(
                """
                CREATE TABLE drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    post TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    importance_rating INTEGER,
                    writing_rating INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, message_id)
                );
                CREATE TABLE user_state (
                    user_id INTEGER PRIMARY KEY,
                    action TEXT NOT NULL,
                    draft_id INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
        finally:
            con.close()

        main.init_db()
        row = main.get_or_create_draft(FakeMessage())

        self.assertEqual(row["post"], "Только текст самого поста.")
        self.assertEqual(row["moderation_note"], "Это не должно публиковаться.")
        self.assertEqual(row["source_url"], "https://example.com/news")
        self.assertEqual(row["status"], "pending")

        with main.db() as con:
            draft_columns = {
                item["name"] for item in con.execute("PRAGMA table_info(drafts)")
            }
            state_columns = {
                item["name"] for item in con.execute("PRAGMA table_info(user_state)")
            }
        self.assertIn("moderation_note", draft_columns)
        self.assertIn("prompt_message_id", state_columns)

    def test_migrates_legacy_drafts_table_missing_chat_id(self):
        con = sqlite3.connect(main.DB_PATH)
        try:
            con.executescript(
                """
                CREATE TABLE drafts (
                    message_id INTEGER,
                    draft_text TEXT,
                    source_url TEXT,
                    original_post TEXT NOT NULL
                );
                INSERT INTO drafts(message_id,draft_text,source_url,original_post)
                VALUES(
                    12,
                    'Старый сохранённый пост',
                    'https://example.com/old',
                    'Старый исходный текст'
                );
                """
            )
        finally:
            con.close()

        main.init_db()
        with main.db() as con:
            legacy_row = con.execute(
                "SELECT * FROM drafts WHERE message_id=12"
            ).fetchone()

        self.assertEqual(legacy_row["post"], "Старый сохранённый пост")
        self.assertEqual(legacy_row["source_url"], "https://example.com/old")
        self.assertEqual(legacy_row["original_post"], "Старый исходный текст")
        self.assertEqual(legacy_row["chat_id"], "")
        self.assertEqual(legacy_row["status"], "pending")

        # New callback inserts should also work after the in-place migration.
        new_row = main.get_or_create_draft(FakeMessage())
        self.assertEqual(new_row["post"], "Только текст самого поста.")
        self.assertEqual(new_row["original_post"], "Только текст самого поста.")
        self.assertIsNotNone(new_row["id"])


class FakeQuery:
    def __init__(self, data, message):
        self.data = data
        self.message = message
        self.edited_text = None
        self.edited_markup = None
        self.answer_text = None

    async def answer(self, text=None, **kwargs):
        self.answer_text = text

    async def edit_message_text(self, text, **kwargs):
        self.edited_text = text
        self.edited_markup = kwargs.get("reply_markup")

    async def edit_message_reply_markup(self, **kwargs):
        self.edited_markup = kwargs.get("reply_markup")


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return types.SimpleNamespace(message_id=990)


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        main.DB_PATH = Path(self.temp_dir.name) / "callbacks.sqlite3"
        main.DRAFT_CHAT_ID = FakeChat.id
        main.PUBLISH_CHAT_ID = -100999
        main.init_db()

    async def asyncTearDown(self):
        self.temp_dir.cleanup()

    async def test_publish_sends_only_post_and_saves_status(self):
        message = FakeMessage()
        # "approve" was used in an earlier Make example; it should remain a
        # compatible alias for the current "publish" action.
        query = FakeQuery("approve", message)
        update = types.SimpleNamespace(
            callback_query=query,
            effective_user=types.SimpleNamespace(id=main.ADMIN_USER_ID),
        )
        bot = FakeBot()
        context = types.SimpleNamespace(bot=bot)

        await main.callback_handler(update, context)

        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0]["chat_id"], -100999)
        self.assertEqual(bot.sent[0]["text"], "Только текст самого поста.")
        self.assertNotIn("Это не должно публиковаться", bot.sent[0]["text"])
        self.assertNotIn("example.com", bot.sent[0]["text"])
        self.assertIn("ОПУБЛИКОВАНО", query.edited_text)
        row = main.get_or_create_draft(message)
        self.assertEqual(row["status"], "published")
        self.assertEqual(row["moderation_note"], "Это не должно публиковаться.")

    async def test_publish_and_edit_work_with_legacy_status_check(self):
        legacy_dir = tempfile.TemporaryDirectory()
        main.DB_PATH = Path(legacy_dir.name) / "legacy_status.sqlite3"
        con = sqlite3.connect(main.DB_PATH)
        try:
            con.executescript(
                """
                CREATE TABLE drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    post TEXT NOT NULL,
                    original_post TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    moderation_note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL
                        CHECK(status IN ('pending','published','rejected')),
                    importance_rating INTEGER,
                    writing_rating INTEGER,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(chat_id, message_id)
                );
                INSERT INTO drafts
                    (chat_id,message_id,post,original_post,status)
                VALUES
                    ('-100123',77,'Пост для публикации','Пост для публикации','pending'),
                    ('-100123',78,'Пост для изменения','Пост для изменения','pending');
                """
            )
        finally:
            con.close()

        # The old CHECK constraint accepts only final statuses, not transient
        # values such as "publishing" or "editing".
        main.init_db()
        bot = FakeBot()
        context = types.SimpleNamespace(bot=bot)

        publish_message = types.SimpleNamespace(
            chat=FakeChat(),
            message_id=77,
            text="📝 ЧЕРНОВИК\n\nПост для публикации",
            caption=None,
        )
        publish_query = FakeQuery("publish", publish_message)
        await main.callback_handler(
            types.SimpleNamespace(
                callback_query=publish_query,
                effective_user=types.SimpleNamespace(id=main.ADMIN_USER_ID),
            ),
            context,
        )

        edit_message = types.SimpleNamespace(
            chat=FakeChat(),
            message_id=78,
            text="📝 ЧЕРНОВИК\n\nПост для изменения",
            caption=None,
        )
        edit_query = FakeQuery("edit", edit_message)
        await main.callback_handler(
            types.SimpleNamespace(
                callback_query=edit_query,
                effective_user=types.SimpleNamespace(id=main.ADMIN_USER_ID),
            ),
            context,
        )

        publish_row = main.get_draft(1)
        edit_row = main.get_draft(2)
        self.assertEqual(publish_row["status"], "published")
        self.assertEqual(publish_row["processing_action"], None)
        self.assertEqual(edit_row["status"], "pending")
        self.assertEqual(edit_row["processing_action"], "editing")
        legacy_dir.cleanup()


if __name__ == "__main__":
    unittest.main()
