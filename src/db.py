"""SQLite persistence for seen posts, job runs, and agy quota/rate-limit logs."""

from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from src.watcher import JobPost

SECONDS_PER_HOUR = 3600.0
SECONDS_PER_DAY = 86400.0
VALID_POST_FEEDBACK: frozenset[str] = frozenset({"", "good", "bad"})


class JobDatabase:
    """SQLite database wrapper tracking seen posts, POC runs, and agy usage."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self.init_db()

    @property
    def db_path(self) -> Path:
        """Return the configured database file path."""
        return self._db_path

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        if str(self._db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            if str(self._db_path) != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create required SQLite tables and indexes if they do not exist."""
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_posts (
                    post_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    author TEXT NOT NULL,
                    created_utc REAL NOT NULL,
                    first_seen_utc REAL NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    feasible INTEGER NOT NULL DEFAULT 0,
                    user_feedback TEXT NOT NULL DEFAULT '',
                    feedback_utc REAL
                );

                CREATE TABLE IF NOT EXISTS job_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id TEXT NOT NULL,
                    started_utc REAL NOT NULL,
                    finished_utc REAL,
                    build_status TEXT NOT NULL,
                    sandbox_status TEXT,
                    exit_code INTEGER,
                    notified INTEGER NOT NULL DEFAULT 0,
                    workspace_path TEXT NOT NULL,
                    error_message TEXT,
                    FOREIGN KEY (post_id) REFERENCES seen_posts(post_id)
                );

                CREATE TABLE IF NOT EXISTS agy_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id TEXT,
                    invoked_utc REAL NOT NULL,
                    success INTEGER NOT NULL,
                    rate_limited INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL NOT NULL DEFAULT 0.0,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS telegram_cursors (
                    channel TEXT PRIMARY KEY,
                    last_message_id INTEGER NOT NULL,
                    updated_utc REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS facebook_state (
                    group_url TEXT PRIMARY KEY,
                    last_checked_utc REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_agy_usage_invoked_utc
                    ON agy_usage(invoked_utc);
                CREATE INDEX IF NOT EXISTS idx_job_runs_post_id
                    ON job_runs(post_id);
                """
            )
            self._migrate_seen_posts_columns(conn)

    @staticmethod
    def _migrate_seen_posts_columns(conn: sqlite3.Connection) -> None:
        """Safely add feedback columns to existing seen_posts tables if missing."""
        rows = conn.execute("PRAGMA table_info(seen_posts)").fetchall()
        existing_columns = {str(row["name"]) for row in rows}
        if "user_feedback" not in existing_columns:
            conn.execute(
                "ALTER TABLE seen_posts ADD COLUMN user_feedback TEXT NOT NULL DEFAULT ''"
            )
        if "feedback_utc" not in existing_columns:
            conn.execute("ALTER TABLE seen_posts ADD COLUMN feedback_utc REAL")

    def is_post_seen(self, post_id: str) -> bool:
        """Return True if a post_id has already been recorded."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_posts WHERE post_id = ?",
                (post_id,),
            ).fetchone()
            return row is not None

    def record_seen_post(
        self,
        post: JobPost,
        status: str,
        reason: str = "",
        feasible: bool = False,
        now_utc: float | None = None,
    ) -> bool:
        """Insert a post into seen_posts if not already present.

        Returns True if the post was newly inserted, False if it already existed.
        """
        timestamp = now_utc if now_utc is not None else time.time()
        feasible_int = 1 if feasible else 0
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO seen_posts (
                    post_id, source, title, url, author, created_utc,
                    first_seen_utc, status, reason, feasible
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post.id,
                    post.source,
                    post.title,
                    post.url,
                    post.author,
                    post.created_utc,
                    timestamp,
                    status,
                    reason,
                    feasible_int,
                ),
            )
            return cursor.rowcount > 0

    def update_post_status(self, post_id: str, status: str, reason: str = "") -> None:
        """Update the processing status and optional reason for a seen post."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE seen_posts SET status = ?, reason = ? WHERE post_id = ?",
                (status, reason, post_id),
            )

    def set_post_feedback(
        self,
        post_id: str,
        feedback: str,
        feedback_utc: float | None = None,
    ) -> bool:
        """Persist human feedback ('', 'good', 'bad') for a seen post.

        Returns True if a matching seen_posts row was updated, False otherwise.
        """
        normalized_feedback = feedback.strip().lower()
        if normalized_feedback not in VALID_POST_FEEDBACK:
            raise ValueError(
                f"feedback must be one of '', 'good', or 'bad', got {feedback!r}"
            )
        if feedback_utc is None:
            timestamp = time.time()
        else:
            if (
                isinstance(feedback_utc, bool)
                or not math.isfinite(feedback_utc)
                or feedback_utc < 0
            ):
                raise ValueError(
                    "feedback_utc must be a non-negative finite float, "
                    f"got {feedback_utc!r}"
                )
            timestamp = float(feedback_utc)

        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE seen_posts
                SET user_feedback = ?, feedback_utc = ?
                WHERE post_id = ?
                """,
                (normalized_feedback, timestamp, post_id),
            )
            return cursor.rowcount > 0

    def get_state(self, key: str) -> str | None:
        """Fetch a persisted key-value state entry, or None if not set."""
        normalized_key = key.strip()
        if not normalized_key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM kv_state WHERE key = ?",
                (normalized_key,),
            ).fetchone()
            if row is None:
                return None
            return str(row["value"])

    def set_state(self, key: str, value: str) -> None:
        """Insert or update a persisted key-value state entry."""
        normalized_key = key.strip()
        if not normalized_key:
            raise ValueError("State key must not be empty")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_state (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value
                """,
                (normalized_key, value),
            )

    def get_post(self, post_id: str) -> dict[str, object] | None:
        """Fetch a single seen post row as a dictionary."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM seen_posts WHERE post_id = ?",
                (post_id,),
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    def create_job_run(
        self,
        post_id: str,
        workspace_path: str,
        build_status: str = "started",
        now_utc: float | None = None,
    ) -> int:
        """Insert a new job run record and return its primary key ID."""
        timestamp = now_utc if now_utc is not None else time.time()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO job_runs (
                    post_id, started_utc, build_status, workspace_path
                ) VALUES (?, ?, ?, ?)
                """,
                (post_id, timestamp, build_status, workspace_path),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite did not return a lastrowid for job_runs insert")
            return int(cursor.lastrowid)

    def update_job_run(
        self,
        run_id: int,
        build_status: str,
        sandbox_status: str | None = None,
        exit_code: int | None = None,
        notified: bool = False,
        error_message: str | None = None,
        finished_utc: float | None = None,
    ) -> None:
        """Update an existing job run with build, sandbox, and notification results."""
        completed_at = finished_utc if finished_utc is not None else time.time()
        notified_int = 1 if notified else 0
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE job_runs
                SET finished_utc = ?,
                    build_status = ?,
                    sandbox_status = ?,
                    exit_code = ?,
                    notified = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (
                    completed_at,
                    build_status,
                    sandbox_status,
                    exit_code,
                    notified_int,
                    error_message,
                    run_id,
                ),
            )

    def get_job_runs(self, post_id: str) -> list[dict[str, object]]:
        """Return all job run rows for a given post_id ordered by start time."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_runs WHERE post_id = ? ORDER BY id ASC",
                (post_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def record_agy_invocation(
        self,
        post_id: str | None,
        success: bool,
        rate_limited: bool = False,
        duration_seconds: float = 0.0,
        notes: str = "",
        now_utc: float | None = None,
    ) -> int:
        """Log an invocation of the agy CLI for quota tracking and auditing."""
        timestamp = now_utc if now_utc is not None else time.time()
        success_int = 1 if success else 0
        rate_limited_int = 1 if rate_limited else 0
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO agy_usage (
                    post_id, invoked_utc, success, rate_limited, duration_seconds, notes
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    timestamp,
                    success_int,
                    rate_limited_int,
                    duration_seconds,
                    notes,
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite did not return a lastrowid for agy_usage insert")
            return int(cursor.lastrowid)

    def count_agy_runs_since(self, since_utc: float) -> int:
        """Count how many agy invocations occurred at or after since_utc."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS run_count FROM agy_usage WHERE invoked_utc >= ?",
                (since_utc,),
            ).fetchone()
            if row is None:
                return 0
            return int(row["run_count"])

    def can_run_agy(
        self,
        max_per_hour: int,
        max_per_day: int,
        now_utc: float | None = None,
    ) -> tuple[bool, str]:
        """Check whether hourly and daily agy invocation quotas allow another run."""
        current = now_utc if now_utc is not None else time.time()
        hourly_count = self.count_agy_runs_since(current - SECONDS_PER_HOUR)
        if hourly_count >= max_per_hour:
            return (
                False,
                f"Hourly agy quota reached ({hourly_count}/{max_per_hour})",
            )

        daily_count = self.count_agy_runs_since(current - SECONDS_PER_DAY)
        if daily_count >= max_per_day:
            return (
                False,
                f"Daily agy quota reached ({daily_count}/{max_per_day})",
            )

        return (True, "OK")

    @staticmethod
    def _normalize_telegram_channel(channel: str) -> str:
        return channel.strip().lstrip("@").strip("/").lower()

    def get_telegram_cursor(self, channel: str) -> int | None:
        """Return the last processed message ID for a Telegram channel, or None."""
        key = self._normalize_telegram_channel(channel)
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_message_id FROM telegram_cursors WHERE channel = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return int(row["last_message_id"])

    def set_telegram_cursor(
        self,
        channel: str,
        last_message_id: int,
        now_utc: float | None = None,
    ) -> None:
        """Insert or update the last processed message ID for a Telegram channel."""
        key = self._normalize_telegram_channel(channel)
        if not key:
            raise ValueError("Telegram channel name must not be empty")
        if last_message_id < 0:
            raise ValueError(f"last_message_id must be non-negative, got {last_message_id}")
        timestamp = now_utc if now_utc is not None else time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO telegram_cursors (channel, last_message_id, updated_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET
                    last_message_id = excluded.last_message_id,
                    updated_utc = excluded.updated_utc
                """,
                (key, last_message_id, timestamp),
            )

    @staticmethod
    def _normalize_facebook_group_url(group_url: str) -> str:
        return group_url.strip().rstrip("/").lower()

    def get_facebook_last_checked(self, group_url: str) -> float | None:
        """Return the last checked UTC timestamp for a Facebook group URL, or None."""
        key = self._normalize_facebook_group_url(group_url)
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_checked_utc FROM facebook_state WHERE group_url = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return float(row["last_checked_utc"])

    def set_facebook_last_checked(
        self,
        group_url: str,
        last_checked_utc: float | None = None,
    ) -> None:
        """Insert or update the last checked UTC timestamp for a Facebook group URL."""
        key = self._normalize_facebook_group_url(group_url)
        if not key:
            raise ValueError("Facebook group URL must not be empty")
        if last_checked_utc is None:
            timestamp = time.time()
        else:
            if (
                isinstance(last_checked_utc, bool)
                or not math.isfinite(last_checked_utc)
                or last_checked_utc < 0
            ):
                raise ValueError(
                    "last_checked_utc must be a non-negative finite float, "
                    f"got {last_checked_utc!r}"
                )
            timestamp = float(last_checked_utc)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO facebook_state (group_url, last_checked_utc)
                VALUES (?, ?)
                ON CONFLICT(group_url) DO UPDATE SET
                    last_checked_utc = excluded.last_checked_utc
                """,
                (key, timestamp),
            )
