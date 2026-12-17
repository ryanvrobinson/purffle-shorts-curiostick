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
SERIES_COLUMNS = (
    "series_id", "title", "description", "total_episodes", "status", "created_at",
)
SERIES_EPISODE_COLUMNS = (
    "series_id", "episode_number", "headline", "slot", "run_date", "status",
    "youtube_id", "recovery_status", "created_at",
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


def _merge_table(lcon, rcon, table: str, columns: tuple[str, ...],
                 conflict_cols: tuple[str, ...], updated_col: str | None) -> int:
    """Merge one table from remote into local, idempotent by its conflict columns."""
    local_columns = {row[1] for row in lcon.execute(f"PRAGMA table_info({table})")}
    remote_columns = {row[1] for row in rcon.execute(f"PRAGMA table_info({table})")}
    cols = [name for name in columns if name in local_columns and name in remote_columns]
    if not cols:
        return 0
    key_cols = [c for c in conflict_cols if c in cols]
    if not key_cols:
        return 0
    column_sql = ", ".join(cols)
    updates = [name for name in cols if name not in key_cols]
    update_sql = ", ".join(f"{name} = excluded.{name}" for name in updates)
    freshness = (
        f" WHERE COALESCE(excluded.{updated_col}, '') > COALESCE({table}.{updated_col}, '')"
        if updated_col and updated_col in cols
        else ""
    )
    conflict = "(" + ", ".join(key_cols) + ")"
    rows = rcon.execute(f"SELECT {column_sql} FROM {table}").fetchall()
    merged = 0
    for row in rows:
        lcon.execute(
            f"""\
            INSERT INTO {table} ({column_sql})
            VALUES ({", ".join("?" for _ in cols)})
            ON CONFLICT{conflict} DO UPDATE SET {update_sql}{freshness}
            """,
            row,
        )
        merged += 1
    return merged


def merge(remote_path: str, local_path: str) -> int:
    """Insert or replace remote rows into the local DB.

    ``slot_uploads`` rows are idempotent by ``date + slot`` key; ``series`` by
    ``series_id`` and ``series_episodes`` by ``series_id + episode_number``.
    Series progress survives every history push so no episode is planned or
    produced twice across runners. Returns the total number of rows merged.
    """
    rcon = sqlite3.connect(remote_path)
    lcon = sqlite3.connect(local_path)
    try:
        for name, kind in (
            ("video_id", "INTEGER"), ("instagram_state", "TEXT"),
            *PROGRESS_COLUMNS.items(),
        ):
            if name not in _column_names(lcon):
                lcon.execute(f"ALTER TABLE slot_uploads ADD COLUMN {name} {kind}")
        merged = 0
        merged += _merge_table(lcon, rcon, "slot_uploads", COLUMNS, ("key",), "updated_at")
        merged += _merge_table(lcon, rcon, "series", SERIES_COLUMNS, ("series_id",), "created_at")
        merged += _merge_table(lcon, rcon, "series_episodes",
                               SERIES_EPISODE_COLUMNS, ("series_id", "episode_number"), "created_at")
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
