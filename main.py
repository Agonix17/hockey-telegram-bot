import asyncio
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from draft_format import parse_draft_message, render_draft_message


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("hockey_bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_USER_ID = int(os.environ["ADMIN_USER_ID"])
DRAFT_CHANNEL = os.environ["DRAFT_CHANNEL_ID"]
PUBLISH_CHANNEL = os.environ["CHANNEL_ID"]
DB_PATH = Path(os.getenv("DB_PATH", "data/hockey_bot.sqlite3"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

DRAFT_CHAT_ID: Optional[int] = None
PUBLISH_CHAT_ID: Optional[int] = None
BOT_USER_ID: Optional[int] = None


@contextmanager
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout = 30000")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _ensure_column(con, table: str, column: str, definition: str) -> None:
    columns = {
        row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _ensure_drafts_schema(con) -> None:
    """Add current columns to an older drafts table without deleting old data."""
    columns = {
        row["name"] for row in con.execute("PRAGMA table_info(drafts)").fetchall()
    }
    aliases = {
        "id": ("draft_id",),
        "chat_id": ("draft_chat_id", "telegram_chat_id", "channel_id"),
        "message_id": ("telegram_message_id", "channel_message_id", "msg_id"),
        "post": ("draft_text", "text", "content"),
        "original_post": ("original_text", "ai_post", "generated_post"),
        "source_url": ("source", "url"),
        "moderation_note": ("editorial_note", "reason"),
        "note": ("user_note", "comment"),
    }
    definitions = {
        "id": "INTEGER",
        "chat_id": "TEXT NOT NULL DEFAULT ''",
        "message_id": "INTEGER NOT NULL DEFAULT 0",
        "post": "TEXT NOT NULL DEFAULT ''",
        "original_post": "TEXT NOT NULL DEFAULT ''",
        "processing_action": "TEXT",
        "source_url": "TEXT NOT NULL DEFAULT ''",
        "moderation_note": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT 'pending'",
        "importance_rating": "INTEGER",
        "writing_rating": "INTEGER",
        "note": "TEXT NOT NULL DEFAULT ''",
        # SQLite cannot add a non-constant CURRENT_TIMESTAMP default to a
        # populated table, so timestamps are backfilled below.
        "created_at": "TEXT",
        "updated_at": "TEXT",
    }

    for column, definition in definitions.items():
        old_columns = columns.copy()
        if column not in columns:
            con.execute(f"ALTER TABLE drafts ADD COLUMN {column} {definition}")
            columns.add(column)
            old_alias = next(
                (name for name in aliases.get(column, ()) if name in old_columns),
                None,
            )
            if old_alias:
                con.execute(
                    f'UPDATE drafts SET "{column}" = "{old_alias}"',
                )

    # Backfill IDs for legacy rows and keep future inserts addressable even if
    # the old table did not declare id as INTEGER PRIMARY KEY.
    con.execute("UPDATE drafts SET id = rowid WHERE id IS NULL")
    con.execute(
        """CREATE TRIGGER IF NOT EXISTS drafts_fill_id
           AFTER INSERT ON drafts
           WHEN NEW.id IS NULL
           BEGIN
             UPDATE drafts SET id = NEW.rowid WHERE rowid = NEW.rowid;
           END"""
    )
    con.execute(
        "UPDATE drafts SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"
    )
    con.execute(
        "UPDATE drafts SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL"
    )
    con.execute(
        "UPDATE drafts SET original_post = post "
        "WHERE original_post IS NULL OR original_post = ''"
    )
    con.execute(
        """CREATE INDEX IF NOT EXISTS drafts_chat_message_idx
           ON drafts(chat_id, message_id)"""
    )


def init_db() -> None:
    with db() as con:
        con.executescript(
            """
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                post TEXT NOT NULL,
                original_post TEXT NOT NULL DEFAULT '',
                processing_action TEXT,
                source_url TEXT NOT NULL DEFAULT '',
                moderation_note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                importance_rating INTEGER,
                writing_rating INTEGER,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS user_state (
                user_id INTEGER PRIMARY KEY,
                action TEXT NOT NULL,
                draft_id INTEGER NOT NULL,
                prompt_message_id INTEGER,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        # Upgrade old schemas in place. Existing draft rows and feedback remain.
        _ensure_drafts_schema(con)
        _ensure_column(con, "drafts", "processing_action", "TEXT")
        _ensure_column(con, "user_state", "prompt_message_id", "INTEGER")


def get_draft(draft_id: int):
    with db() as con:
        return con.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()


def get_or_create_draft(message):
    """Save a Make-posted draft the first time its inline button is pressed."""
    chat_id = str(message.chat.id)
    message_id = message.message_id
    raw = message.text or message.caption or ""
    post, moderation_note, source_url = parse_draft_message(raw)
    if not post:
        log.error(
            "Draft message parsed to empty post (chat_id=%s, message_id=%s, "
            "text_length=%s, has_caption=%s)",
            chat_id,
            message_id,
            len(raw),
            bool(message.caption),
        )
        raise ValueError("Черновик пустой: нечего сохранять или публиковать.")

    with db() as con:
        row = con.execute(
            "SELECT * FROM drafts WHERE chat_id=? AND message_id=?",
            (chat_id, message_id),
        ).fetchone()
        if row:
            # Repair records created by the previous parser, but never overwrite
            # a draft that has already been edited or processed.
            if row["status"] == "pending":
                con.execute(
                    """UPDATE drafts
                       SET post=?, moderation_note=?, source_url=?,
                           original_post=CASE
                             WHEN original_post IS NULL OR original_post=''
                             THEN ? ELSE original_post END,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND status='pending'""",
                    (post, moderation_note, source_url, post, row["id"]),
                )
                row = con.execute(
                    "SELECT * FROM drafts WHERE id=?", (row["id"],)
                ).fetchone()
            return row

        fields = {
            "chat_id": chat_id,
            "message_id": message_id,
            "post": post,
            "original_post": post,
            "moderation_note": moderation_note,
            "source_url": source_url,
            "status": "pending",
        }
        table_info = con.execute("PRAGMA table_info(drafts)").fetchall()
        columns = {item["name"] for item in table_info}
        insert_fields = {key: value for key, value in fields.items() if key in columns}

        # Older database versions may contain additional NOT NULL columns.
        # Populate known legacy names from the current draft, and safely default
        # any remaining required legacy field instead of failing the callback.
        aliases = {
            "draft_chat_id": chat_id,
            "telegram_chat_id": chat_id,
            "channel_id": chat_id,
            "telegram_message_id": message_id,
            "channel_message_id": message_id,
            "msg_id": message_id,
            "draft_text": post,
            "text": post,
            "content": post,
            "original_text": post,
            "ai_post": post,
            "generated_post": post,
            "source": source_url,
            "url": source_url,
            "editorial_note": moderation_note,
            "reason": moderation_note,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        for item in table_info:
            name = item["name"]
            if name in insert_fields or item["pk"]:
                continue
            if name in aliases:
                insert_fields[name] = aliases[name]
            elif item["notnull"] and item["dflt_value"] is None:
                data_type = (item["type"] or "").upper()
                insert_fields[name] = (
                    0 if any(token in data_type for token in ("INT", "REAL", "NUM")) else ""
                )

        insert_columns = list(insert_fields)
        quoted_columns = ", ".join(f'"{name.replace(chr(34), chr(34) * 2)}"' for name in insert_columns)
        placeholders = ", ".join("?" for _ in insert_columns)
        cur = con.execute(
            f"INSERT INTO drafts ({quoted_columns}) VALUES ({placeholders})",
            [insert_fields[name] for name in insert_columns],
        )
        return con.execute(
            "SELECT * FROM drafts WHERE id=?", (cur.lastrowid,)
        ).fetchone()


def set_state(action: str, draft_id: int, prompt_message_id: Optional[int] = None):
    with db() as con:
        con.execute(
            """INSERT INTO user_state(user_id,action,draft_id,prompt_message_id)
               VALUES(?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 action=excluded.action,
                 draft_id=excluded.draft_id,
                 prompt_message_id=excluded.prompt_message_id,
                 updated_at=CURRENT_TIMESTAMP""",
            (ADMIN_USER_ID, action, draft_id, prompt_message_id),
        )


def get_state():
    with db() as con:
        return con.execute(
            "SELECT * FROM user_state WHERE user_id=?", (ADMIN_USER_ID,)
        ).fetchone()


def clear_state():
    with db() as con:
        con.execute("DELETE FROM user_state WHERE user_id=?", (ADMIN_USER_ID,))


def moderation_keyboard(draft_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Опубликовать", callback_data=f"publish:{draft_id}"
                ),
                InlineKeyboardButton(
                    "❌ Отклонить", callback_data=f"reject:{draft_id}"
                ),
            ],
            [InlineKeyboardButton("✏️ Изменить", callback_data=f"edit:{draft_id}")],
        ]
    )


def rating_keyboard(draft_id: int, metric: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    str(value), callback_data=f"rate:{metric}:{draft_id}:{value}"
                )
                for value in range(5, 0, -1)
            ]
        ]
    )


def note_keyboard(draft_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Без примечаний", callback_data=f"note_none:{draft_id}")]]
    )


def draft_status_text(status: str, row) -> str:
    labels = {
        "rejected": "❌ ОТКЛОНЕНО",
        "published": "✅ ОПУБЛИКОВАНО",
    }
    label = labels.get(status, "📝 ЧЕРНОВИК")
    body = render_draft_message(
        row["post"], row["moderation_note"], row["source_url"]
    )
    # Replace the draft heading with the final status while keeping the
    # moderator-only note and source visible in the draft channel.
    return body.replace("📝 ЧЕРНОВИК", label, 1)


async def _send_admin_notice(context, text: str) -> None:
    if DRAFT_CHAT_ID is None:
        log.error("Не удалось отправить уведомление администратору: %s", text)
        return
    await context.bot.send_message(chat_id=DRAFT_CHAT_ID, text=text)


async def callback_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    message = query.message if query else None
    if not query or not message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN_USER_ID:
        await query.answer("Нет доступа.", show_alert=True)
        return
    if DRAFT_CHAT_ID is None or message.chat.id != DRAFT_CHAT_ID:
        await query.answer("Это не черновой канал.", show_alert=True)
        return

    parts = (query.data or "").split(":")
    action = parts[0].strip().lower()
    # Earlier Make examples used "approve" for the publish button. Accept it
    # as an alias so old inline keyboards do not fail after deployment.
    if action == "approve":
        action = "publish"
    draft_id = None
    row = None

    if action in {"publish", "reject", "edit"}:
        if len(parts) == 2:
            try:
                draft_id = int(parts[1])
            except ValueError:
                await query.answer("Некорректная кнопка.", show_alert=True)
                return
            row = get_draft(draft_id)
        elif len(parts) == 1:
            try:
                row = get_or_create_draft(message)
                draft_id = int(row["id"])
            except (ValueError, sqlite3.Error):
                log.exception("Не удалось разобрать черновик из сообщения")
                await query.answer(
                    "Не удалось прочитать черновик. Проверь формат сообщения.",
                    show_alert=True,
                )
                return
        else:
            await query.answer("Некорректная кнопка.", show_alert=True)
            return
    elif action == "rate" and len(parts) == 4:
        metric = parts[1]
        if metric not in {"importance", "writing"}:
            await query.answer("Неизвестный тип оценки.", show_alert=True)
            return
        try:
            draft_id = int(parts[2])
            rating = int(parts[3])
        except ValueError:
            await query.answer("Некорректная оценка.", show_alert=True)
            return
        if rating not in range(1, 6):
            await query.answer("Оценка должна быть от 1 до 5.", show_alert=True)
            return
        row = get_draft(draft_id)
    elif action == "note_none" and len(parts) == 2:
        try:
            draft_id = int(parts[1])
        except ValueError:
            await query.answer("Некорректная кнопка.", show_alert=True)
            return
        row = get_draft(draft_id)
    else:
        await query.answer("Неизвестное действие.", show_alert=True)
        return

    if not row:
        await query.answer("Черновик не найден.", show_alert=True)
        return
    if action in {"publish", "reject", "edit"} and (
        row["status"] != "pending"
        or row["processing_action"] not in (None, "")
    ):
        await query.answer("Этот черновик уже обработан.", show_alert=True)
        return
    if action in {"rate", "note_none"} and row["status"] != "published":
        await query.answer("Оценивать можно только опубликованный пост.", show_alert=True)
        return

    await query.answer()

    if action == "publish":
        with db() as con:
            changed = con.execute(
                """UPDATE drafts
                   SET processing_action='publishing',
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='pending'
                     AND (processing_action IS NULL OR processing_action='')""",
                (draft_id,),
            ).rowcount
        if not changed:
            await _send_admin_notice(
                context, "⚠️ Черновик уже обрабатывается или был обработан."
            )
            return

        try:
            # Only the post body is published. The editorial note and RSS
            # source are retained in SQLite and never sent to the public channel.
            await context.bot.send_message(
                chat_id=PUBLISH_CHAT_ID,
                text=row["post"],
                disable_web_page_preview=True,
            )
        except Exception:
            with db() as con:
                con.execute(
                    """UPDATE drafts
                       SET processing_action=NULL,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE id=? AND processing_action='publishing'""",
                    (draft_id,),
                )
            log.exception("Публикация черновика %s не удалась", draft_id)
            await query.edit_message_text(
                "⚠️ Не удалось опубликовать пост. Проверь права бота и чистовой канал.\n\n"
                + draft_status_text("pending", row),
                reply_markup=moderation_keyboard(draft_id),
                disable_web_page_preview=True,
            )
            return

        with db() as con:
            con.execute(
                """UPDATE drafts
                   SET status='published', processing_action=NULL,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND processing_action='publishing'""",
                (draft_id,),
            )
        try:
            await query.edit_message_text(
                draft_status_text("published", row)
                + "\n\nОцени важность новости:",
                reply_markup=rating_keyboard(draft_id, "importance"),
                disable_web_page_preview=True,
            )
        except Exception:
            # Publishing has succeeded; do not reset status and risk a duplicate.
            log.exception(
                "Пост опубликован, но не удалось обновить черновое сообщение %s",
                draft_id,
            )
            await _send_admin_notice(
                context,
                "✅ Пост опубликован. Не удалось обновить сообщение модерации; "
                "проверь чистовой канал.",
            )
        return

    if action == "reject":
        with db() as con:
            changed = con.execute(
                """UPDATE drafts SET status='rejected',updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='pending'""",
                (draft_id,),
            ).rowcount
        if not changed:
            await _send_admin_notice(context, "⚠️ Черновик уже был обработан.")
            return
        await query.edit_message_text(
            draft_status_text("rejected", row),
            disable_web_page_preview=True,
        )
        return

    if action == "edit":
        with db() as con:
            changed = con.execute(
                """UPDATE drafts
                   SET processing_action='editing',
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='pending'
                     AND (processing_action IS NULL OR processing_action='')""",
                (draft_id,),
            ).rowcount
        if not changed:
            await _send_admin_notice(context, "⚠️ Черновик уже обрабатывается.")
            return
        await query.edit_message_reply_markup(reply_markup=None)
        prompt = await context.bot.send_message(
            chat_id=DRAFT_CHAT_ID,
            text=(
                "✏️ Пришли следующим сообщением в этот черновой канал "
                "исправленный текст поста.\n"
                "Отправляй только текст публикации. Сообщения самого бота "
                "не будут приняты как исправление."
            ),
        )
        set_state("await_edit", draft_id, prompt.message_id)
        return

    if action == "rate":
        column = "importance_rating" if metric == "importance" else "writing_rating"
        with db() as con:
            con.execute(
                f"""UPDATE drafts SET {column}=?,updated_at=CURRENT_TIMESTAMP
                    WHERE id=? AND status='published'""",
                (rating, draft_id),
            )
        if metric == "importance":
            await query.edit_message_text(
                draft_status_text("published", row)
                + f"\n\nОценка важности: {rating}/5.\nОцени качество написания:",
                reply_markup=rating_keyboard(draft_id, "writing"),
                disable_web_page_preview=True,
            )
        else:
            await query.edit_message_text(
                draft_status_text("published", row)
                + f"\n\nОценка важности: {row['importance_rating'] or '—'}/5."
                + f"\nОценка написания: {rating}/5.\n"
                + "Если есть примечание, ответь на это сообщение. "
                + "Если нет — нажми кнопку.",
                reply_markup=note_keyboard(draft_id),
                disable_web_page_preview=True,
            )
            set_state("await_note", draft_id, message.message_id)
        return

    if action == "note_none":
        state = get_state()
        if state and state["draft_id"] == draft_id:
            clear_state()
        with db() as con:
            con.execute(
                """UPDATE drafts SET note='',updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='published'""",
                (draft_id,),
            )
        await query.edit_message_text(
            draft_status_text("published", row) + "\n\n✅ Оценки сохранены. Примечаний нет.",
            disable_web_page_preview=True,
        )
async def channel_post_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.channel_post
    if not message or DRAFT_CHAT_ID is None or message.chat.id != DRAFT_CHAT_ID:
        return
    state = get_state()
    if not state:
        return

    # Make uses this same bot token to post drafts. Ignore bot-authored posts,
    # otherwise a new RSS draft arriving while an edit/note is pending could
    # be mistaken for the user's reply.
    if (
        BOT_USER_ID is not None
        and message.from_user is not None
        and message.from_user.id == BOT_USER_ID
    ):
        return

    reply = message.reply_to_message
    expected_prompt_id = state["prompt_message_id"]
    if not message.text:
        return
    # If Telegram provides reply metadata, only accept a reply to the current
    # prompt. A regular new post is also accepted because channel clients do
    # not always expose a reply action for channel posts.
    if reply and expected_prompt_id is not None and reply.message_id != expected_prompt_id:
        return

    draft_id = int(state["draft_id"])
    text = message.text.strip()
    if not text:
        await _send_admin_notice(
            context, "⚠️ Получен пустой ответ. Отправь текст ответом на запрос бота."
        )
        return

    if state["action"] == "await_edit":
        if len(text) > 4096:
            await _send_admin_notice(
                context,
                "⚠️ Текст длиннее лимита Telegram (4096 символов). Сократи пост и пришли ответом на запрос.",
            )
            return
        with db() as con:
            con.execute(
                """UPDATE drafts
                   SET post=?, status='pending', processing_action=NULL,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND processing_action='editing'""",
                (text, draft_id),
            )
        clear_state()
        row = get_draft(draft_id)
        try:
            await context.bot.edit_message_text(
                chat_id=DRAFT_CHAT_ID,
                message_id=expected_prompt_id,
                text="✅ Исправленный текст принят. Новый черновик ниже.",
            )
        except Exception:
            log.exception("Не удалось обновить приглашение к редактированию")
        if row:
            await context.bot.send_message(
                chat_id=DRAFT_CHAT_ID,
                text=render_draft_message(
                    row["post"], row["moderation_note"], row["source_url"]
                ),
                reply_markup=moderation_keyboard(draft_id),
                disable_web_page_preview=True,
            )
        return

    if state["action"] == "await_note":
        with db() as con:
            con.execute(
                """UPDATE drafts SET note=?,updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='published'""",
                (text, draft_id),
            )
        clear_state()
        try:
            await context.bot.edit_message_text(
                chat_id=DRAFT_CHAT_ID,
                message_id=expected_prompt_id,
                text="✅ Примечание сохранено вместе с оценками.",
            )
        except Exception:
            log.exception("Не удалось обновить сообщение с запросом примечания")


async def verify_channel_permissions(bot) -> None:
    global DRAFT_CHAT_ID, PUBLISH_CHAT_ID, BOT_USER_ID
    me = await bot.get_me()
    draft_chat = await bot.get_chat(DRAFT_CHANNEL)
    publish_chat = await bot.get_chat(PUBLISH_CHANNEL)
    if draft_chat.id == publish_chat.id:
        raise RuntimeError("Черновой и чистовой каналы должны быть разными.")

    for chat in (draft_chat, publish_chat):
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in {"administrator", "creator"}:
            raise RuntimeError(
                f"Бот не является администратором канала {chat.title!r}."
            )
        if getattr(member, "can_post_messages", True) is False:
            raise RuntimeError(
                f"У бота нет права публиковать сообщения в канале {chat.title!r}."
            )

    DRAFT_CHAT_ID = draft_chat.id
    PUBLISH_CHAT_ID = publish_chat.id
    BOT_USER_ID = me.id
    log.info("Черновой канал: %s (%s)", draft_chat.title, DRAFT_CHAT_ID)
    log.info("Чистовой канал: %s (%s)", publish_chat.title, PUBLISH_CHAT_ID)


def build_app() -> Application:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(
        MessageHandler(filters.UpdateType.CHANNEL_POST, channel_post_handler)
    )
    return app


async def main() -> None:
    init_db()
    app = build_app()
    await app.initialize()
    await verify_channel_permissions(app.bot)
    await app.start()
    if not app.updater:
        raise RuntimeError("Telegram polling недоступен.")

    log.info("Бот запущен в polling. На хосте должен работать только один экземпляр.")
    try:
        await app.updater.start_polling(drop_pending_updates=False)
        await asyncio.Event().wait()
    finally:
        if app.updater.running:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    # Keep the host entry point stable while the isolated v2 storage and
    # moderation workflow replaces the old schema-dependent implementation.
    from bot_v2 import run

    asyncio.run(run())
