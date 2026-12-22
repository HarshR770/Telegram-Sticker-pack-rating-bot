"""SQLite storage layer for sticker pack ratings."""

from __future__ import annotations

from contextlib import contextmanager
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterator

DB_PATH = Path(os.getenv("DB_PATH") or (Path(__file__).resolve().parent / "ratings.db"))


@contextmanager
def _connect(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    target = DB_PATH if db_path is None else db_path
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    """Create the ratings table if it does not already exist and migrate old schemas."""
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ratings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                first_name TEXT NOT NULL,
                pack_name TEXT NOT NULL,
                pack_title TEXT NOT NULL,
                best_file_id TEXT NOT NULL,
                best_emoji TEXT,
                best_thumb_id TEXT,
                mid_file_id TEXT NOT NULL,
                mid_emoji TEXT,
                mid_thumb_id TEXT,
                underrated_file_id TEXT NOT NULL,
                underrated_emoji TEXT,
                underrated_thumb_id TEXT,
                score REAL NOT NULL CHECK (score >= 0 AND score <= 10),
                comment TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        # Lightweight migration for existing databases created before thumb_id columns
        cols = {
            row["name"]: (row["type"] or "").upper()
            for row in conn.execute("PRAGMA table_info(ratings)").fetchall()
        }
        for col in ("best_thumb_id", "mid_thumb_id", "underrated_thumb_id"):
            if col not in cols:
                conn.execute(f"ALTER TABLE ratings ADD COLUMN {col} TEXT")

        # Migrate score column from INTEGER (1..10) to REAL (0..10) for decimal ratings
        if cols.get("score") == "INTEGER":
            conn.execute(
                """
                CREATE TABLE ratings_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    first_name TEXT NOT NULL,
                    pack_name TEXT NOT NULL,
                    pack_title TEXT NOT NULL,
                    best_file_id TEXT NOT NULL,
                    best_emoji TEXT,
                    best_thumb_id TEXT,
                    mid_file_id TEXT NOT NULL,
                    mid_emoji TEXT,
                    mid_thumb_id TEXT,
                    underrated_file_id TEXT NOT NULL,
                    underrated_emoji TEXT,
                    underrated_thumb_id TEXT,
                    score REAL NOT NULL CHECK (score >= 0 AND score <= 10),
                    comment TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                INSERT INTO ratings_new (
                    id, user_id, username, first_name, pack_name, pack_title,
                    best_file_id, best_emoji, best_thumb_id,
                    mid_file_id, mid_emoji, mid_thumb_id,
                    underrated_file_id, underrated_emoji, underrated_thumb_id,
                    score, comment, created_at
                )
                SELECT
                    id, user_id, username, first_name, pack_name, pack_title,
                    best_file_id, best_emoji, best_thumb_id,
                    mid_file_id, mid_emoji, mid_thumb_id,
                    underrated_file_id, underrated_emoji, underrated_thumb_id,
                    CAST(score AS REAL), comment, created_at
                FROM ratings
                """
            )
            conn.execute("DROP TABLE ratings")
            conn.execute("ALTER TABLE ratings_new RENAME TO ratings")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ratings_user ON ratings (user_id, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ratings_pack ON ratings (pack_name, created_at DESC)"
        )


def save_rating(
    *,
    user_id: int,
    username: str | None,
    first_name: str,
    pack_name: str,
    pack_title: str,
    best_file_id: str,
    best_emoji: str | None,
    best_thumb_id: str | None = None,
    mid_file_id: str,
    mid_emoji: str | None,
    mid_thumb_id: str | None = None,
    underrated_file_id: str,
    underrated_emoji: str | None,
    underrated_thumb_id: str | None = None,
    score: float,
    comment: str | None,
    db_path: Path | None = None,
) -> int:
    """Insert a new rating and return its row ID."""
    clean_comment = comment.strip() if comment and comment.strip() else None
    with _connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO ratings (
                user_id, username, first_name, pack_name, pack_title,
                best_file_id, best_emoji, best_thumb_id,
                mid_file_id, mid_emoji, mid_thumb_id,
                underrated_file_id, underrated_emoji, underrated_thumb_id,
                score, comment
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                username,
                first_name,
                pack_name,
                pack_title,
                best_file_id,
                best_emoji or "",
                best_thumb_id,
                mid_file_id,
                mid_emoji or "",
                mid_thumb_id,
                underrated_file_id,
                underrated_emoji or "",
                underrated_thumb_id,
                score,
                clean_comment,
            ),
        )
        return int(cursor.lastrowid)


def get_user_ratings(
    user_id: int,
    limit: int | None = None,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return ratings submitted by a user (newest first). Pass limit=None for all."""
    with _connect(db_path) as conn:
        if limit is None:
            rows = conn.execute(
                """
                SELECT * FROM ratings
                WHERE user_id = ?
                ORDER BY id DESC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM ratings
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, max(0, offset)),
            ).fetchall()
    return [dict(row) for row in rows]


def count_user_ratings(user_id: int, db_path: Path | None = None) -> int:
    """Return the total number of ratings submitted by a user."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM ratings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return int(row["total"]) if row else 0


def get_rating_by_id(
    rating_id: int, db_path: Path | None = None
) -> dict[str, Any] | None:
    """Return a single rating by ID, or None if not found."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM ratings WHERE id = ?",
            (rating_id,),
        ).fetchone()
    return dict(row) if row else None


def get_pack_stats(pack_name: str, db_path: Path | None = None) -> dict[str, Any] | None:
    """Return aggregate statistics for a sticker pack (case-insensitive)."""
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT
                pack_name,
                pack_title,
                COUNT(*) AS total_ratings,
                ROUND(AVG(score), 1) AS avg_score
            FROM ratings
            WHERE LOWER(pack_name) = LOWER(?)
            GROUP BY LOWER(pack_name)
            """,
            (pack_name,),
        ).fetchone()
        if not row:
            return None
        comments = conn.execute(
            """
            SELECT first_name, score, comment
            FROM ratings
            WHERE LOWER(pack_name) = LOWER(?) AND comment IS NOT NULL
            ORDER BY id DESC
            LIMIT 5
            """,
            (pack_name,),
        ).fetchall()
    return {
        "pack_name": row["pack_name"],
        "pack_title": row["pack_title"],
        "total_ratings": row["total_ratings"],
        "avg_score": row["avg_score"],
        "recent_comments": [dict(c) for c in comments],
    }
