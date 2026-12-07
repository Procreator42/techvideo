"""SQLite persistence for connected target chats and pending YouTube jobs."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

JOB_TTL_SECONDS = 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class TargetChat:
    """A Telegram channel or group connected as an upload destination."""

    user_id: int
    chat_id: int
    title: str
    username: str | None
    chat_type: str
    is_default: bool


@dataclass(frozen=True, slots=True)
class PendingJob:
    """A pending YouTube URL waiting for user quality/target selection."""

    job_id: str
    user_id: int
    url: str
    title: str
    duration: int | None
    formats: list[dict[str, Any]]
    target_chat_id: int | None
    created_at: int


class Database:
    """Lightweight SQLite store for bot targets and short-lived link jobs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS targets (
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    username TEXT,
                    chat_type TEXT NOT NULL,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, chat_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    duration INTEGER,
                    formats_json TEXT NOT NULL,
                    target_chat_id INTEGER,
                    created_at INTEGER NOT NULL
                )
                """
            )

    @staticmethod
    def _row_to_target(row: sqlite3.Row) -> TargetChat:
        return TargetChat(
            user_id=row["user_id"],
            chat_id=row["chat_id"],
            title=row["title"],
            username=row["username"],
            chat_type=row["chat_type"],
            is_default=bool(row["is_default"]),
        )

    def upsert_target(
        self,
        user_id: int,
        chat_id: int,
        title: str,
        username: str | None,
        chat_type: str,
        set_default: bool = True,
    ) -> TargetChat:
        """Save or update a target channel/group for a user."""
        now = int(time.time())
        with self._connect() as conn:
            existing_count = conn.execute(
                "SELECT COUNT(*) FROM targets WHERE user_id = ?",
                (user_id,),
            ).fetchone()[0]
            make_default = 1 if (set_default or existing_count == 0) else 0
            if make_default:
                conn.execute(
                    "UPDATE targets SET is_default = 0 WHERE user_id = ?",
                    (user_id,),
                )
            conn.execute(
                """
                INSERT INTO targets (user_id, chat_id, title, username, chat_type, is_default, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, chat_id) DO UPDATE SET
                    title = excluded.title,
                    username = excluded.username,
                    chat_type = excluded.chat_type,
                    is_default = CASE
                        WHEN excluded.is_default = 1 THEN 1
                        ELSE targets.is_default
                    END
                """,
                (user_id, chat_id, title, username, chat_type, make_default, now),
            )
            row = conn.execute(
                "SELECT * FROM targets WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
        return self._row_to_target(row)

    def list_targets(self, user_id: int) -> list[TargetChat]:
        """List all connected target chats for a user, default first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM targets
                WHERE user_id = ?
                ORDER BY is_default DESC, created_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [self._row_to_target(row) for row in rows]

    def get_target(self, user_id: int, chat_id: int) -> TargetChat | None:
        """Fetch a specific connected target chat."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM targets WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
        return self._row_to_target(row) if row is not None else None

    def get_default_target(self, user_id: int) -> TargetChat | None:
        """Fetch the active/default target chat for a user."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM targets
                WHERE user_id = ?
                ORDER BY is_default DESC, created_at DESC
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return self._row_to_target(row) if row is not None else None

    def set_default_target(self, user_id: int, chat_id: int) -> bool:
        """Mark an already-connected target as the user's default."""
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM targets WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            if exists is None:
                return False
            conn.execute(
                "UPDATE targets SET is_default = 0 WHERE user_id = ?",
                (user_id,),
            )
            conn.execute(
                "UPDATE targets SET is_default = 1 WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
        return True

    def remove_target(self, user_id: int, chat_id: int) -> bool:
        """Disconnect a target chat and promote another if it was default."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_default FROM targets WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            if row is None:
                return False
            was_default = bool(row["is_default"])
            conn.execute(
                "DELETE FROM targets WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            if was_default:
                next_row = conn.execute(
                    """
                    SELECT chat_id FROM targets
                    WHERE user_id = ?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (user_id,),
                ).fetchone()
                if next_row is not None:
                    conn.execute(
                        "UPDATE targets SET is_default = 1 WHERE user_id = ? AND chat_id = ?",
                        (user_id, next_row["chat_id"]),
                    )
        return True

    def create_job(
        self,
        user_id: int,
        url: str,
        title: str,
        duration: int | None,
        formats: list[dict[str, Any]],
        target_chat_id: int | None = None,
    ) -> str:
        """Create a short-lived pending YouTube selection job and prune expired ones."""
        now = int(time.time())
        job_id = secrets.token_hex(4)
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM jobs WHERE created_at < ?",
                (now - JOB_TTL_SECONDS,),
            )
            conn.execute(
                """
                INSERT INTO jobs (job_id, user_id, url, title, duration, formats_json, target_chat_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    user_id,
                    url,
                    title,
                    duration,
                    json.dumps(formats),
                    target_chat_id,
                    now,
                ),
            )
        return job_id

    def get_job(self, job_id: str, user_id: int) -> PendingJob | None:
        """Fetch a pending job owned by the given user."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ? AND user_id = ?",
                (job_id, user_id),
            ).fetchone()
        if row is None:
            return None
        return PendingJob(
            job_id=row["job_id"],
            user_id=row["user_id"],
            url=row["url"],
            title=row["title"],
            duration=row["duration"],
            formats=json.loads(row["formats_json"]),
            target_chat_id=row["target_chat_id"],
            created_at=row["created_at"],
        )

    def update_job_target(self, job_id: str, user_id: int, target_chat_id: int) -> bool:
        """Update the chosen target chat for a pending job."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET target_chat_id = ? WHERE job_id = ? AND user_id = ?",
                (target_chat_id, job_id, user_id),
            )
        return cursor.rowcount > 0

    def delete_job(self, job_id: str) -> None:
        """Delete a completed or cancelled job."""
        with self._connect() as conn:
            conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
