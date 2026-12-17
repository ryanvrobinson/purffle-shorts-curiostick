"""Merge remote CurioStick slot history into the local SQLite database.

Used by the three slot GitHub Actions workflows when pushing publishing
history to ``main``. Remote slot runs only append to ``data/history.db``
(idempotent by ``date + slot`` key; each slot owns its key), so this script
merges remote ``slot_uploads`` rows into the local database without
overwriting the SQLite file wholesale.

Usage:
    python3 scripts/merge_slot_history.py <remote_db_path> <local_db_path>
"""

from __future__ import annotations

import sqlite3
import sys

COLUMNS = (
    "key", "run_date", "slot", "publish_at_utc", "youtube_id", "video_id",
    "instagram_state", "title", "status", "created_at", "updated_at", "error",
    "generation_status", "render_status", "youtube_upload_status",
    "youtube_schedule_status", "instagram_status",
)
PROGRESS_COLUMNS = {
    "generation_status": "TEXT NOT NULL DEFAULT 'pending'",
    "render_status": "TEXT NOT NULL DEFAULT 'pending'",
    "youtube_upload_status": "TEXT NOT NULL DEFAULT 'pending'",
    "youtube_schedule_status": "TEXT NOT NULL DEFAULT 'pending'",
    "instagram_status": "TEXT NOT NULL DEFAULT 'not_requested'",
}


def _column_names(connection: sqlite3.Connection) -> set[str]:
    return {row[1] for row in connection.execute("PRAGMA table_info(slot_uploads)")}


def merge(remote_path: str, local_path: str) -> int:
    """Insert or replace remote ``slot_uploads`` rows into the local DB.

    Returns the number of rows merged.
    """
    rcon = sqlite3.connect(remote_path)
    lcon = sqlite3.connect(local_path)
    try:
        local_columns = _column_names(lcon)
        for name, kind in (
            ("video_id", "INTEGER"), ("instagram_state", "TEXT"),
            *PROGRESS_COLUMNS.items(),
        ):
            if name not in local_columns:
                lcon.execute(f"ALTER TABLE slot_uploads ADD COLUMN {name} {kind}")
        local_columns = _column_names(lcon)
        remote_columns = _column_names(rcon)
        columns = [name for name in COLUMNS if name in local_columns and name in remote_columns]
        if "key" not in columns:
            raise sqlite3.DatabaseError("slot_uploads is missing its key column")
        column_sql = ", ".join(columns)
        rows = rcon.execute(f"SELECT {column_sql} FROM slot_uploads").fetchall()
        merged = 0
        for row in rows:
            updates = [name for name in columns if name != "key"]
            update_sql = ", ".join(f"{name} = excluded.{name}" for name in updates)
            freshness = (
                " WHERE COALESCE(excluded.updated_at, '') > COALESCE(slot_uploads.updated_at, '')"
                if "updated_at" in columns
                else ""
            )
            lcon.execute(
                f"""
                INSERT INTO slot_uploads ({column_sql})
                VALUES ({", ".join("?" for _ in columns)})
                ON CONFLICT(key) DO UPDATE SET {update_sql}{freshness}
                """,
                row,
            )
            merged += 1
        lcon.commit()
        return merged
    finally:
        rcon.close()
        lcon.close()


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(
            "usage: merge_slot_history.py <remote_db> <local_db>", file=sys.stderr
        )
        return 2
    remote_path, local_path = argv[1], argv[2]
    try:
        merged = merge(remote_path, local_path)
        print(f"merged {merged} remote slot history rows into {local_path}")
        return 0
    except sqlite3.Error as exc:
        print(f"error: sqlite merge failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
