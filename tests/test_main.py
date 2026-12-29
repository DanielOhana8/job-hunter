"""Unit tests for the main daemon polling cycle and exponential backoff."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from src.builder import BuildResult
from src.config import Config
from src.db import JobDatabase
from src.main import BackoffTracker, parse_args, run_poll_cycle
from src.notifier import FeedbackSyncResult, NotificationResult
from src.sandbox import SandboxResult
from src.watcher import JobPost

NOW = 1_750_000_000.0


def _feasible_post(post_id: str = "reddit:job1") -> JobPost:
    return JobPost(
        id=post_id,
        source="r/forhire",
        title="[Hiring] Python scraper for product catalog",
        body="Scrape https://example.com/items and export title and price to CSV.",
        url="https://www.reddit.com/r/forhire/comments/job1/test/",
        author="client",
        created_utc=NOW - 300.0,
    )


def _low_detail_post(post_id: str = "reddit:lead1") -> JobPost:
    return JobPost(
        id=post_id,
        source="r/forhire",
        title="[Hiring] Need a Python automation script",
        body="Looking for someone experienced to help out quickly. DM for budget.",
        url="https://www.reddit.com/r/forhire/comments/lead1/test/",
        author="lead_client",
        created_utc=NOW - 200.0,
    )


def test_backoff_tracker_exponential_growth_and_reset() -> None:
    tracker = BackoffTracker(base_seconds=60, max_seconds=300)
    assert tracker.is_backing_off(NOW) is False

    assert tracker.record_rate_limit(NOW) == 60.0
    assert tracker.is_backing_off(NOW + 10.0) is True
    assert tracker.record_rate_limit(NOW) == 120.0
    assert tracker.record_rate_limit(NOW) == 240.0
    assert tracker.record_rate_limit(NOW) == 300.0

    tracker.reset()
    assert tracker.is_backing_off(NOW) is False
    assert tracker.consecutive_failures == 0


def test_dry_run_does_not_invoke_builder_sandbox_or_notifier(tmp_path: Path) -> None:
    config = Config(
        telegram_bot_token="token",
        telegram_chat_id="chat",
        jobs_dir=tmp_path / "jobs",
        db_path=tmp_path / "db.sqlite",
    )
    backoff = BackoffTracker()

    with (
        patch("src.main.sync_telegram_feedback") as mock_feedback_sync,
        patch("src.main.poll_all_sources", return_value=[_feasible_post(), _low_detail_post()]),
        patch("src.main.generate_poc") as mock_build,
        patch("src.main.run_in_sandbox") as mock_sandbox,
        patch("src.main.send_telegram_notification") as mock_notify,
        patch("src.main.send_manual_lead_notification") as mock_manual_notify,
    ):
        summary = run_poll_cycle(
            config=config,
            db=None,
            backoff=backoff,
            dry_run=True,
            enforce_age_limit=True,
            now_utc=NOW,
        )

    assert summary.fetched == 2
    assert summary.matched == 2
    assert summary.feasible == 1
    assert summary.built == 0
    assert summary.notified == 0
    mock_feedback_sync.assert_not_called()
    mock_build.assert_not_called()
    mock_sandbox.assert_not_called()
    mock_notify.assert_not_called()
    mock_manual_notify.assert_not_called()


def test_full_poll_cycle_executes_pipeline_and_records_db(tmp_path: Path) -> None:
    workspace = tmp_path / "jobs" / "reddit_job1"
    workspace.mkdir(parents=True)
    poc_path = workspace / "poc.py"
    poc_path.write_text("print('ok')\n", encoding="utf-8")
    req_path = workspace / "requirements.txt"
    req_path.write_text("", encoding="utf-8")
    pitch_path = workspace / "pitch.txt"
    pitch_path.write_text("Draft pitch text.", encoding="utf-8")

    config = Config(
        telegram_bot_token="token",
        telegram_chat_id="chat",
        jobs_dir=tmp_path / "jobs",
        db_path=tmp_path / "db.sqlite",
    )
    db = JobDatabase(config.db_path)
    backoff = BackoffTracker()

    fake_build = BuildResult(
        success=True,
        rate_limited=False,
        workspace_dir=workspace,
        poc_path=poc_path,
        requirements_path=req_path,
        pitch_path=pitch_path,
        stdout="Built",
        stderr="",
        exit_code=0,
    )
    fake_sandbox = SandboxResult(
        success=True,
        exit_code=0,
        stdout="ok",
        stderr="",
        timed_out=False,
        output_files=(),
        duration_seconds=0.8,
    )
    fake_notify = NotificationResult(message_sent=True, documents_sent=())
    fake_sync = FeedbackSyncResult(updates_fetched=0, feedback_saved=0)

    with (
        patch("src.main.sync_telegram_feedback", return_value=fake_sync) as mock_feedback_sync,
        patch("src.main.poll_all_sources", return_value=[_feasible_post()]),
        patch("src.main.generate_poc", return_value=fake_build),
        patch("src.main.run_in_sandbox", return_value=fake_sandbox),
        patch("src.main.send_telegram_notification", return_value=fake_notify) as mock_notify,
    ):
        summary = run_poll_cycle(
            config=config,
            db=db,
            backoff=backoff,
            dry_run=False,
            enforce_age_limit=True,
            now_utc=NOW,
        )

    assert summary.built == 1
    assert summary.notified == 1
    assert summary.rate_limited is False
    assert mock_feedback_sync.call_count == 1
    assert mock_notify.call_count == 1
    assert "python" in mock_notify.call_args.kwargs["matched_keywords"]

    stored = db.get_post("reddit:job1")
    assert stored is not None
    assert stored["status"] == "notified"
    assert len(db.get_job_runs("reddit:job1")) == 1


def test_low_detail_match_sends_manual_lead_alert_without_agy_or_docker_and_deduplicates(
    tmp_path: Path,
) -> None:
    config = Config(
        telegram_bot_token="token",
        telegram_chat_id="chat",
        jobs_dir=tmp_path / "jobs",
        db_path=tmp_path / "db.sqlite",
    )
    db = JobDatabase(config.db_path)
    backoff = BackoffTracker()
    lead_post = _low_detail_post()
    fake_notify = NotificationResult(message_sent=True, documents_sent=())
    fake_sync = FeedbackSyncResult(updates_fetched=0, feedback_saved=0)

    with (
        patch("src.main.sync_telegram_feedback", return_value=fake_sync),
        patch("src.main.poll_all_sources", return_value=[lead_post]),
        patch("src.main.generate_poc") as mock_build,
        patch("src.main.run_in_sandbox") as mock_sandbox,
        patch("src.main.send_telegram_notification") as mock_poc_notify,
        patch(
            "src.main.send_manual_lead_notification",
            return_value=fake_notify,
        ) as mock_manual_notify,
    ):
        first_summary = run_poll_cycle(
            config=config,
            db=db,
            backoff=backoff,
            dry_run=False,
            enforce_age_limit=True,
            now_utc=NOW,
        )
        second_summary = run_poll_cycle(
            config=config,
            db=db,
            backoff=backoff,
            dry_run=False,
            enforce_age_limit=True,
            now_utc=NOW + 60.0,
        )

    assert first_summary.fetched == 1
    assert first_summary.matched == 1
    assert first_summary.feasible == 0
    assert first_summary.built == 0
    assert first_summary.notified == 1

    assert second_summary.fetched == 1
    assert second_summary.matched == 0
    assert second_summary.notified == 0

    mock_build.assert_not_called()
    mock_sandbox.assert_not_called()
    mock_poc_notify.assert_not_called()
    assert mock_manual_notify.call_count == 1
    call_kwargs = mock_manual_notify.call_args.kwargs
    assert call_kwargs["post"] == lead_post
    assert set(call_kwargs["matched_keywords"]) >= {"python", "automation", "script"}

    stored = db.get_post(lead_post.id)
    assert stored is not None
    assert stored["status"] == "notified"
    assert stored["feasible"] == 0
    assert db.get_job_runs(lead_post.id) == []


def test_low_detail_match_keeps_not_feasible_status_when_telegram_fails(tmp_path: Path) -> None:
    config = Config(
        telegram_bot_token="token",
        telegram_chat_id="chat",
        jobs_dir=tmp_path / "jobs",
        db_path=tmp_path / "db.sqlite",
    )
    db = JobDatabase(config.db_path)
    backoff = BackoffTracker()
    lead_post = _low_detail_post("reddit:lead_fail")
    failed_notify = NotificationResult(
        message_sent=False,
        documents_sent=(),
        error="Telegram sendMessage failed with HTTP 500",
    )

    with (
        patch(
            "src.main.sync_telegram_feedback",
            return_value=FeedbackSyncResult(updates_fetched=0, feedback_saved=0),
        ),
        patch("src.main.poll_all_sources", return_value=[lead_post]),
        patch("src.main.generate_poc") as mock_build,
        patch("src.main.run_in_sandbox") as mock_sandbox,
        patch("src.main.send_manual_lead_notification", return_value=failed_notify),
    ):
        summary = run_poll_cycle(
            config=config,
            db=db,
            backoff=backoff,
            dry_run=False,
            enforce_age_limit=True,
            now_utc=NOW,
        )

    assert summary.matched == 1
    assert summary.feasible == 0
    assert summary.built == 0
    assert summary.notified == 0
    mock_build.assert_not_called()
    mock_sandbox.assert_not_called()

    stored = db.get_post(lead_post.id)
    assert stored is not None
    assert stored["status"] == "matched_not_feasible"
    assert "HTTP 500" in str(stored["reason"])


def test_parse_args_supports_dry_run_flag() -> None:
    args = parse_args(["--dry-run", "--log-level", "DEBUG"])
    assert args.dry_run is True
    assert args.once is False
    assert args.log_level == "DEBUG"


def test_poll_cycle_skips_feedback_sync_without_telegram_credentials(tmp_path: Path) -> None:
    config = Config(jobs_dir=tmp_path / "jobs", db_path=tmp_path / "db.sqlite")
    db = JobDatabase(config.db_path)
    backoff = BackoffTracker()

    with (
        patch("src.main.sync_telegram_feedback") as mock_feedback_sync,
        patch("src.main.poll_all_sources", return_value=[]),
    ):
        summary = run_poll_cycle(
            config=config,
            db=db,
            backoff=backoff,
            dry_run=False,
            enforce_age_limit=True,
            now_utc=NOW,
        )

    assert summary.fetched == 0
    mock_feedback_sync.assert_not_called()
