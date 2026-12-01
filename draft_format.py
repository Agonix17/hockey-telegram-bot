"""Formatting helpers shared by the bot and its tests."""

import re


_HEADER_RE = re.compile(r"^\s*📝\s*ЧЕРНОВИК[^\n]*\n+", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"^\s*(?:🔗\s*)?Источник:\s*(\S+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_NOTE_RE = re.compile(
    r"^\s*(?:📝\s*)?Заметка редактору:\s*([\s\S]*)$",
    re.IGNORECASE | re.MULTILINE,
)


def parse_draft_message(raw: str) -> tuple[str, str, str]:
    """Return (post, moderation_note, source_url) from Make's draft message.

    Supported layout:
        📝 ЧЕРНОВИК

        Post text

        Заметка редактору: optional moderation-only note
        Источник: https://...

    The moderation note and source are deliberately separated from the post so
    neither can accidentally be published into the public channel.
    """
    text = (raw or "").strip()
    text = _HEADER_RE.sub("", text, count=1).strip()

    source_url = ""
    source_match = _SOURCE_RE.search(text)
    if source_match:
        source_url = source_match.group(1).strip()
        text = _SOURCE_RE.sub("", text, count=1).strip()

    moderation_note = ""
    note_match = _NOTE_RE.search(text)
    if note_match:
        moderation_note = note_match.group(1).strip()
        text = text[: note_match.start()].strip()

    return text, moderation_note, source_url


def render_draft_message(post: str, moderation_note: str = "", source_url: str = "") -> str:
    """Build the channel message with clear boundaries between its sections."""
    parts = ["📝 ЧЕРНОВИК", "", (post or "").strip()]
    if moderation_note and moderation_note.strip():
        parts.extend(["", f"Заметка редактору: {moderation_note.strip()}"])
    if source_url and source_url.strip():
        parts.extend(["", f"🔗 Источник: {source_url.strip()}"])
    return "\n".join(parts)
