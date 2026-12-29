"""Unit tests for SQLite persistence and agy quota tracking."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from src.db import JobDatabase
from src.watcher import JobPost

NOW = 1_750_000_000.0


def _sample_post(post_id: str = "reddit:xyz789") -> JobPost:
    return JobPost(
        id=post_id,
        source="r/webscraping",
        title="Need a scraper for https://example.com",
        body="Extract title and price into CSV.",
        url="https://www.reddit.com/r/webscraping/comments/xyz789/test/",
        author="poster",
        created_utc=NOW - 120.0,
    )


def test_record_and_query_seen_posts(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")
    post = _sample_post()

    assert db.is_post_seen(post.id) is False
    assert db.record_seen_post(
        post,
        status="building",
        reason="matched",
        feasible=True,
        now_utc=NOW,
    )
    assert db.is_post_seen(post.id) is True

    # Duplicate insert should return False and not raise
    assert not db.record_seen_post(post, status="duplicate", now_utc=NOW)

    db.update_post_status(post.id, status="notified", reason="sent")
    row = db.get_post(post.id)
    assert row is not None
    assert row["status"] == "notified"
    assert row["reason"] == "sent"
    assert row["feasible"] == 1


def test_job_run_lifecycle(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")
    post = _sample_post()
    db.record_seen_post(post, status="building", feasible=True, now_utc=NOW)

    run_id = db.create_job_run(
        post_id=post.id,
        workspace_path=str(tmp_path / "jobs" / "reddit_xyz789"),
        build_status="started",
        now_utc=NOW,
    )
    db.update_job_run(
        run_id=run_id,
        build_status="succeeded",
        sandbox_status="passed",
        exit_code=0,
        notified=True,
        finished_utc=NOW + 15.0,
    )

    runs = db.get_job_runs(post.id)
    assert len(runs) == 1
    assert runs[0]["build_status"] == "succeeded"
    assert runs[0]["sandbox_status"] == "passed"
    assert runs[0]["exit_code"] == 0
    assert runs[0]["notified"] == 1


def test_hourly_and_daily_agy_quota_enforcement(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")

    allowed, reason = db.can_run_agy(max_per_hour=2, max_per_day=3, now_utc=NOW)
    assert allowed is True
    assert reason == "OK"

    db.record_agy_invocation("reddit:1", success=True, now_utc=NOW - 100.0)
    db.record_agy_invocation("reddit:2", success=True, now_utc=NOW - 50.0)

    allowed, reason = db.can_run_agy(max_per_hour=2, max_per_day=5, now_utc=NOW)
    assert allowed is False
    assert "hourly" in reason.lower()

    # Two hours later, hourly window is clear, but daily window still counts the 2 runs
    later = NOW + 7200.0
    allowed, _ = db.can_run_agy(max_per_hour=2, max_per_day=3, now_utc=later)
    assert allowed is True

    db.record_agy_invocation("reddit:3", success=True, now_utc=later - 10.0)
    allowed, reason = db.can_run_agy(max_per_hour=2, max_per_day=3, now_utc=later)
    assert allowed is False
    assert "daily" in reason.lower()


def test_telegram_cursor_get_set_and_normalization(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")

    assert db.get_telegram_cursor("python_freelance") is None
    assert db.get_telegram_cursor("") is None

    db.set_telegram_cursor("@Python_Freelance", 101, now_utc=NOW)
    assert db.get_telegram_cursor("python_freelance") == 101
    assert db.get_telegram_cursor("@PYTHON_FREELANCE") == 101

    db.set_telegram_cursor("python_freelance", 250, now_utc=NOW + 60.0)
    assert db.get_telegram_cursor("python_freelance") == 250

    db.set_telegram_cursor("other_channel", 12, now_utc=NOW + 90.0)
    assert db.get_telegram_cursor("other_channel") == 12
    assert db.get_telegram_cursor("python_freelance") == 250


def test_facebook_state_get_set_and_normalization(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")
    group_a = "https://www.facebook.com/groups/FreelanceIL/"
    group_b = "https://www.facebook.com/groups/ai_creators"

    assert db.get_facebook_last_checked(group_a) is None
    assert db.get_facebook_last_checked("") is None

    db.set_facebook_last_checked(group_a, last_checked_utc=NOW)
    assert db.get_facebook_last_checked("https://www.facebook.com/groups/freelanceil") == NOW
    assert db.get_facebook_last_checked(group_a) == NOW

    db.set_facebook_last_checked(
        "https://www.facebook.com/groups/freelanceil",
        last_checked_utc=NOW + 1800.0,
    )
    assert db.get_facebook_last_checked(group_a) == NOW + 1800.0

    db.set_facebook_last_checked(group_b, last_checked_utc=NOW + 2000.0)
    assert db.get_facebook_last_checked(group_b) == NOW + 2000.0
    assert db.get_facebook_last_checked(group_a) == NOW + 1800.0

    with pytest.raises(ValueError, match="empty"):
        db.set_facebook_last_checked("   ", last_checked_utc=NOW)

    with pytest.raises(ValueError, match="last_checked_utc"):
        db.set_facebook_last_checked(group_a, last_checked_utc=-1.0)


def test_migrate_legacy_seen_posts_preserves_existing_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE seen_posts (
            post_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            author TEXT NOT NULL,
            created_utc REAL NOT NULL,
            first_seen_utc REAL NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            feasible INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO seen_posts (
            post_id, source, title, url, author, created_utc,
            first_seen_utc, status, reason, feasible
        ) VALUES (
            'reddit:legacy1', 'r/forhire', 'Legacy task',
            'https://www.reddit.com/r/forhire/comments/legacy1/test/',
            'legacy_author', 1749999000.0, 1749999500.0, 'notified', 'ok', 1
        );
        """
    )
    conn.commit()
    conn.close()

    db = JobDatabase(db_path)
    row = db.get_post("reddit:legacy1")
    assert row is not None
    assert row["title"] == "Legacy task"
    assert row["status"] == "notified"
    assert row["user_feedback"] == ""
    assert row["feedback_utc"] is None

    # Re-opening should be idempotent and preserve data
    db_reopened = JobDatabase(db_path)
    assert db_reopened.set_post_feedback("reddit:legacy1", "good", NOW) is True
    updated = db_reopened.get_post("reddit:legacy1")
    assert updated is not None
    assert updated["user_feedback"] == "good"
    assert updated["feedback_utc"] == NOW


def test_set_post_feedback_updates_and_validates(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")
    post = _sample_post("reddit:fb1")
    db.record_seen_post(post, status="notified", feasible=True, now_utc=NOW)

    initial = db.get_post(post.id)
    assert initial is not None
    assert initial["user_feedback"] == ""
    assert initial["feedback_utc"] is None

    assert db.set_post_feedback(post.id, "good", NOW + 10.0) is True
    good_row = db.get_post(post.id)
    assert good_row is not None
    assert good_row["user_feedback"] == "good"
    assert good_row["feedback_utc"] == NOW + 10.0

    assert db.set_post_feedback(post.id, "bad", NOW + 25.0) is True
    bad_row = db.get_post(post.id)
    assert bad_row is not None
    assert bad_row["user_feedback"] == "bad"
    assert bad_row["feedback_utc"] == NOW + 25.0

    assert db.set_post_feedback("reddit:does_not_exist", "good", NOW + 30.0) is False

    with pytest.raises(ValueError, match="feedback"):
        db.set_post_feedback(post.id, "maybe", NOW + 35.0)

    with pytest.raises(ValueError, match="feedback_utc"):
        db.set_post_feedback(post.id, "good", -5.0)


def test_kv_state_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    db = JobDatabase(db_path)

    assert db.get_state("telegram_update_offset") is None
    assert db.get_state("   ") is None

    db.set_state("telegram_update_offset", "100")
    assert db.get_state("telegram_update_offset") == "100"

    db.set_state("telegram_update_offset", "105")
    assert db.get_state("telegram_update_offset") == "105"

    reopened = JobDatabase(db_path)
    assert reopened.get_state("telegram_update_offset") == "105"

    with pytest.raises(ValueError, match="empty"):
        db.set_state("   ", "1")
