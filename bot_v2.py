"""Moderation workflow. Only v2 tables are written; old tables stay intact."""

import asyncio
import html
import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, MessageHandler, filters

from draft_format import parse_draft_message, render_draft_message

log = logging.getLogger("hockey_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)  # Requests contain the bot token.
TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_USER_ID"])
DRAFT = os.environ["DRAFT_CHANNEL_ID"]
PUBLIC = os.environ["CHANNEL_ID"]
DB_PATH = Path(os.getenv("DB_PATH", "data/hockey_bot.sqlite3"))
DRAFT_ID = PUBLIC_ID = BOT_ID = None


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS v2_drafts (
            id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            original_post TEXT NOT NULL, post TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending', published_message_id INTEGER,
            importance_rating INTEGER, writing_rating INTEGER, note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(chat_id,message_id));
        CREATE TABLE IF NOT EXISTS v2_state (
            admin_id INTEGER PRIMARY KEY, action TEXT NOT NULL,
            draft_id INTEGER NOT NULL, prompt_message_id INTEGER,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
        """)


def get_draft(draft_id):
    with db() as con:
        return con.execute("SELECT * FROM v2_drafts WHERE id=?", (draft_id,)).fetchone()


def get_or_create(message):
    with db() as con:
        row = con.execute("SELECT * FROM v2_drafts WHERE chat_id=? AND message_id=?",
                          (message.chat.id, message.message_id)).fetchone()
        if row:
            return row
        raw = message.text or message.caption or ""
        post, reason, source = parse_draft_message(raw)
        if not raw.lstrip().startswith("📝 ЧЕРНОВИК") or not post:
            raise ValueError("Некорректный черновик")
        cur = con.execute("""INSERT INTO v2_drafts
            (chat_id,message_id,original_post,post,reason,source_url)
            VALUES(?,?,?,?,?,?)""",
            (message.chat.id, message.message_id, post, post, reason, source))
        return con.execute("SELECT * FROM v2_drafts WHERE id=?", (cur.lastrowid,)).fetchone()


def state():
    with db() as con:
        return con.execute("SELECT * FROM v2_state WHERE admin_id=?", (ADMIN,)).fetchone()


def set_state(action, draft_id, prompt_id):
    with db() as con:
        con.execute("""INSERT INTO v2_state(admin_id,action,draft_id,prompt_message_id)
            VALUES(?,?,?,?) ON CONFLICT(admin_id) DO UPDATE SET
            action=excluded.action,draft_id=excluded.draft_id,
            prompt_message_id=excluded.prompt_message_id,updated_at=CURRENT_TIMESTAMP""",
            (ADMIN, action, draft_id, prompt_id))


def clear_state(draft_id):
    with db() as con:
        con.execute("DELETE FROM v2_state WHERE admin_id=? AND draft_id=?", (ADMIN, draft_id))


def keyboard(draft_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Опубликовать", callback_data=f"publish:{draft_id}"),
         InlineKeyboardButton("❌ Отклонить", callback_data=f"reject:{draft_id}")],
        [InlineKeyboardButton("✏️ Изменить", callback_data=f"edit:{draft_id}")]])


def ratings(draft_id, metric):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(str(n), callback_data=f"rate:{metric}:{draft_id}:{n}")
        for n in range(5, 0, -1)]])


def no_note(draft_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Без примечаний", callback_data=f"note_none:{draft_id}")]])


def caption(row, heading="📝 ЧЕРНОВИК"):
    return render_draft_message(row["post"], row["reason"], row["source_url"]).replace(
        "📝 ЧЕРНОВИК", heading, 1)


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.message or not update.effective_user:
        return
    if update.effective_user.id != ADMIN or q.message.chat.id != DRAFT_ID:
        await q.answer("Нет доступа", show_alert=True)
        return
    parts = (q.data or "").split(":")
    action = "publish" if parts[0] == "approve" else parts[0]
    try:
        if action in {"publish", "reject", "edit"} and len(parts) == 1:
            row = get_or_create(q.message)
        elif action in {"publish", "reject", "edit", "note_none"} and len(parts) == 2:
            row = get_draft(int(parts[1]))
        elif action == "rate" and len(parts) == 4 and parts[1] in {"importance", "writing"} and int(parts[3]) in range(1, 6):
            row = get_draft(int(parts[2]))
        else:
            raise ValueError("Неизвестная кнопка")
    except (ValueError, sqlite3.Error):
        log.exception("Ошибка кнопки на сообщении %s", q.message.message_id)
        await q.answer("Ошибка черновика. См. логи Bothost", show_alert=True)
        return
    if row is None:
        await q.answer("Черновик не найден", show_alert=True)
        return
    draft_id = row["id"]
    if action in {"publish", "reject", "edit"} and row["status"] != "pending":
        await q.answer("Уже обработано", show_alert=True)
        return
    if action in {"rate", "note_none"} and row["status"] != "published":
        await q.answer("Пост ещё не опубликован", show_alert=True)
        return

    if action == "reject":
        with db() as con:
            changed = con.execute("UPDATE v2_drafts SET status='rejected',updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'", (draft_id,)).rowcount
        await q.answer("Отклонено" if changed else "Уже обработано")
        if changed:
            clear_state(draft_id)
            await q.edit_message_text(caption(row, "❌ ОТКЛОНЕНО"), disable_web_page_preview=True)
        return

    if action == "edit":
        await q.answer()
        # Keep the Telegram message below 4096 characters even for long posts.
        copy_text = row["post"][:3000]
        clipped = "\n\nТекст сокращён для копирования." if len(row["post"]) > 3000 else ""
        prompt = await context.bot.send_message(
            chat_id=DRAFT_ID, parse_mode=ParseMode.HTML,
            text=f"✏️ Черновик #{draft_id}. Пришли исправленный текст следующим сообщением "
                 "в черновой канал. Скопируй исходный текст нажатием на блок:\n\n"
                 f"<code>{html.escape(copy_text)}</code>{clipped}")
        set_state("edit", draft_id, prompt.message_id)
        return

    if action == "publish":
        if len(row["post"]) > 4096:
            await q.answer("Слишком длинный текст, сначала измени", show_alert=True)
            return
        with db() as con:
            changed = con.execute("UPDATE v2_drafts SET status='sending' WHERE id=? AND status='pending'", (draft_id,)).rowcount
        if not changed:
            await q.answer("Уже обрабатывается", show_alert=True)
            return
        await q.answer()
        try:
            sent = await context.bot.send_message(chat_id=PUBLIC_ID, text=row["post"], disable_web_page_preview=True)
        except Exception:
            log.exception("Публикация #%s: результат неизвестен", draft_id)
            with db() as con:
                con.execute("UPDATE v2_drafts SET status='uncertain' WHERE id=? AND status='sending'", (draft_id,))
            await context.bot.send_message(chat_id=DRAFT_ID,
                text=f"⚠️ Проверь чистовой канал: результат публикации #{draft_id} неизвестен; повтор заблокирован.")
            return
        with db() as con:
            con.execute("UPDATE v2_drafts SET status='published',published_message_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (sent.message_id, draft_id))
        clear_state(draft_id)
        try:
            await q.edit_message_text(caption(row, "✅ ОПУБЛИКОВАНО") + "\n\nОцени интересность новости (1–5):",
                                      reply_markup=ratings(draft_id, "importance"), disable_web_page_preview=True)
        except Exception:
            log.exception("Пост #%s опубликован, обновление кнопок не удалось", draft_id)
            await context.bot.send_message(chat_id=DRAFT_ID, text=f"Пост #{draft_id} опубликован. Оцени интересность:",
                                           reply_markup=ratings(draft_id, "importance"))
        return

    if action == "rate":
        metric, score = parts[1], int(parts[3])
        if metric == "writing" and row["importance_rating"] is None:
            await q.answer("Сначала оцени интересность", show_alert=True)
            return
        column = "importance_rating" if metric == "importance" else "writing_rating"
        with db() as con:
            con.execute(f"UPDATE v2_drafts SET {column}=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (score, draft_id))
        await q.answer("Оценка сохранена")
        if metric == "importance":
            await q.edit_message_text(caption(row, "✅ ОПУБЛИКОВАНО") + f"\n\nИнтересность: {score}/5. Оцени написание (1–5):",
                                      reply_markup=ratings(draft_id, "writing"), disable_web_page_preview=True)
        else:
            await q.edit_message_text(caption(row, "✅ ОПУБЛИКОВАНО")
                + f"\n\nИнтересность: {row['importance_rating']}/5. Написание: {score}/5.\n"
                  "Пришли примечание следующим сообщением в черновой канал или нажми «Без примечаний».",
                reply_markup=no_note(draft_id), disable_web_page_preview=True)
            set_state("note", draft_id, q.message.message_id)
        return

    if action == "note_none":
        if row["importance_rating"] is None or row["writing_rating"] is None:
            await q.answer("Сначала поставь обе оценки", show_alert=True)
            return
        clear_state(draft_id)
        await q.answer("Сохранено")
        await q.edit_message_text(caption(row, "✅ ОПУБЛИКОВАНО")
            + f"\n\nИнтересность: {row['importance_rating']}/5. Написание: {row['writing_rating']}/5. Без примечаний.",
            disable_web_page_preview=True)


async def channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post
    if not msg or msg.chat.id != DRAFT_ID or not msg.text:
        return
    current = state()
    if not current or msg.text.lstrip().startswith("📝 ЧЕРНОВИК") or msg.reply_markup:
        return
    # Channel posts may be anonymous, but posts made by this same bot (including
    # its edit prompt) are not editor input. Only messages after the prompt count.
    if msg.message_id <= current["prompt_message_id"] or (
        BOT_ID is not None and msg.from_user and msg.from_user.id == BOT_ID
    ):
        return
    if msg.reply_to_message and msg.reply_to_message.message_id != current["prompt_message_id"]:
        return
    row = get_draft(current["draft_id"])
    if not row:
        clear_state(current["draft_id"])
        return
    text = msg.text.strip()
    if current["action"] == "edit" and row["status"] == "pending":
        if not text or len(text) > 4096:
            await context.bot.send_message(chat_id=DRAFT_ID, text="Нужен непустой текст не длиннее 4096 символов")
            return
        with db() as con:
            con.execute("UPDATE v2_drafts SET post=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'", (text, row["id"]))
        clear_state(row["id"])
        await context.bot.send_message(chat_id=DRAFT_ID,
            text=render_draft_message(text, row["reason"], row["source_url"]),
            reply_markup=keyboard(row["id"]), disable_web_page_preview=True)
    elif current["action"] == "note" and row["status"] == "published":
        with db() as con:
            con.execute("UPDATE v2_drafts SET note=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (text, row["id"]))
        clear_state(row["id"])
        await context.bot.send_message(chat_id=DRAFT_ID, text=f"✅ Примечание к посту #{row['id']} сохранено")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Ошибка обработки Telegram update", exc_info=context.error)


async def verify_channels(bot):
    global DRAFT_ID, PUBLIC_ID, BOT_ID
    me = await bot.get_me()
    draft = await bot.get_chat(DRAFT)
    public = await bot.get_chat(PUBLIC)
    if draft.id == public.id:
        raise RuntimeError("Черновой и чистовой каналы должны быть разными")
    for chat in (draft, public):
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in {"administrator", "creator"} or getattr(member, "can_post_messages", True) is False:
            raise RuntimeError(f"Нет прав публикации в канале {chat.title}")
    DRAFT_ID, PUBLIC_ID, BOT_ID = draft.id, public.id, me.id
    log.info("Черновой канал: %s; чистовой канал: %s", DRAFT_ID, PUBLIC_ID)


def build_app():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, channel_post))
    app.add_error_handler(on_error)
    return app


async def run():
    init_db()
    app = build_app()
    try:
        await app.initialize()
        await verify_channels(app.bot)
        await app.start()
        if not app.updater:
            raise RuntimeError("Polling недоступен")
        await app.updater.start_polling(drop_pending_updates=False)
        log.info("Бот запущен")
        await asyncio.Event().wait()
    finally:
        if app.updater and app.updater.running:
            await app.updater.stop()
        if app.running:
            await app.stop()
        await app.shutdown()
