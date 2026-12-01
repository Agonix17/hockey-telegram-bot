"""Export moderation history and ratings to a UTF-8 CSV file."""

import argparse
import csv
import os
import sqlite3
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export saved hockey post moderation feedback to CSV."
    )
    parser.add_argument(
        "--db",
        default=os.getenv("DB_PATH", "data/hockey_bot.sqlite3"),
        help="Path to the bot SQLite database (defaults to DB_PATH).",
    )
    parser.add_argument(
        "--output",
        default="feedback_export.csv",
        help="Output CSV path (default: feedback_export.csv).",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    output_path = Path(args.output)
    if not db_path.is_file():
        parser.error(f"Database file not found: {db_path}")

    with sqlite3.connect(db_path) as con:
        con.row_factory = sqlite3.Row
        table = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='v2_drafts'"
        ).fetchone()
        if not table:
            parser.error("The bot has not created v2_drafts yet. Start the updated bot first.")
        rows = con.execute(
            """SELECT id, created_at, updated_at, status, original_post, post,
                      reason, source_url, importance_rating,
                      writing_rating, note
               FROM v2_drafts
               ORDER BY created_at, id"""
        ).fetchall()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    columns = [
        "id",
        "created_at",
        "updated_at",
        "status",
        "original_post",
        "post",
        "reason",
        "source_url",
        "importance_rating",
        "writing_rating",
        "note",
    ]
    with output_path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(dict(row) for row in rows)

    print(f"Экспортировано записей: {len(rows)}")
    print(f"Файл: {output_path.resolve()}")


if __name__ == "__main__":
    main()
