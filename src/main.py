"""Main daemon polling loop, graceful shutdown, backoff handling, and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

import httpx

from src.builder import generate_poc
from src.config import Config, load_config
from src.db import JobDatabase
from src.filter import evaluate_post
from src.notifier import (
    send_manual_lead_notification,
    send_telegram_notification,
    sync_telegram_feedback,
)
from src.sandbox import build_sandbox_image, run_in_sandbox
from src.watcher import JobPost, poll_all_sources

LOGGER = logging.getLogger("job_hunter")


class BackoffTracker:
    """Tracks exponential backoff windows after agy quota or rate-limit errors."""

    def __init__(self, base_seconds: int = 60, max_seconds: int = 3600) -> None:
        self._base_seconds = max(1, base_seconds)
        self._max_seconds = max(self._base_seconds, max_seconds)
        self._consecutive_failures = 0
        self._next_allowed_utc = 0.0

    @property
    def consecutive_failures(self) -> int:
        """Return the number of consecutive rate-limit events."""
        return self._consecutive_failures

    def remaining_seconds(self, now_utc: float | None = None) -> float:
        """Return remaining backoff seconds, or 0.0 if builds are currently allowed."""
        current = now_utc if now_utc is not None else time.time()
        remaining = self._next_allowed_utc - current
        if remaining <= 0:
            return 0.0
        return remaining

    def is_backing_off(self, now_utc: float | None = None) -> bool:
        """Return True if currently inside a backoff cooldown window."""
        return self.remaining_seconds(now_utc) > 0.0

    def record_rate_limit(self, now_utc: float | None = None) -> float:
        """Advance exponential backoff and return the computed delay in seconds."""
        current = now_utc if now_utc is not None else time.time()
        self._consecutive_failures += 1
        delay = min(
            self._max_seconds,
            self._base_seconds * (2 ** (self._consecutive_failures - 1)),
        )
        self._next_allowed_utc = current + float(delay)
        return float(delay)

    def reset(self) -> None:
        """Reset backoff state after a successful agy invocation."""
        self._consecutive_failures = 0
        self._next_allowed_utc = 0.0


@dataclass(frozen=True, slots=True)
class CycleSummary:
    """Summary counters for a single polling and processing cycle."""

    fetched: int
    matched: int
    feasible: int
    built: int
    notified: int
    rate_limited: bool


def _read_pitch_text(pitch_path: Path | None) -> str:
    if pitch_path is None or not pitch_path.is_file():
        return ""
    try:
        return pitch_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _print_dry_run_match(
    post: JobPost,
    keywords: tuple[str, ...],
    feasible: bool,
    signals: tuple[str, ...],
) -> None:
    feasibility_label = "FEASIBLE" if feasible else "LOW-DETAIL"
    signal_text = ", ".join(signals) if signals else "none"
    keyword_text = ", ".join(keywords)
    print(f"[{feasibility_label}] ({post.source}) {post.title}")
    print(f"  URL: {post.url}")
    print(f"  Keywords: {keyword_text} | Feasibility signals: {signal_text}")


def run_poll_cycle(
    config: Config,
    db: JobDatabase | None,
    backoff: BackoffTracker,
    dry_run: bool = False,
    enforce_age_limit: bool = True,
    client: httpx.Client | None = None,
    now_utc: float | None = None,
) -> CycleSummary:
    """Execute one poll -> filter -> build -> sandbox -> notify cycle."""
    if (
        not dry_run
        and db is not None
        and config.telegram_bot_token.strip()
        and config.telegram_chat_id.strip()
    ):
        feedback_result = sync_telegram_feedback(
            config=config,
            db=db,
            client=client,
            now_utc=now_utc,
        )
        if feedback_result.feedback_saved > 0:
            LOGGER.info(
                "Synced %d Telegram feedback update(s)",
                feedback_result.feedback_saved,
            )

    posts = poll_all_sources(config=config, client=client, db=db)
    LOGGER.info("Fetched %d posts from configured sources", len(posts))

    _ = enforce_age_limit
    max_age_hours = config.max_post_age_hours
    matched_count = 0
    feasible_count = 0
    built_count = 0
    notified_count = 0
    encountered_rate_limit = False

    for post in posts:
        if db is not None and not dry_run and db.is_post_seen(post.id):
            continue

        decision = evaluate_post(post=post, now_utc=now_utc, max_age_hours=max_age_hours)

        if dry_run:
            if decision.accepted:
                matched_count += 1
                if decision.feasible:
                    feasible_count += 1
                _print_dry_run_match(
                    post=post,
                    keywords=decision.matched_keywords,
                    feasible=decision.feasible,
                    signals=decision.feasibility_signals,
                )
            continue

        if db is None:
            raise RuntimeError("JobDatabase is required when dry_run is False")

        if not decision.accepted:
            db.record_seen_post(
                post=post,
                status="filtered_out",
                reason=decision.reason,
                feasible=False,
                now_utc=now_utc,
            )
            continue

        matched_count += 1
        if not decision.feasible:
            inserted = db.record_seen_post(
                post=post,
                status="matched_not_feasible",
                reason=decision.reason,
                feasible=False,
                now_utc=now_utc,
            )
            if not inserted:
                continue

            notify_result = send_manual_lead_notification(
                post=post,
                matched_keywords=decision.matched_keywords,
                config=config,
                reason=decision.reason,
                client=client,
            )
            if notify_result.message_sent:
                notified_count += 1
                db.update_post_status(post.id, "notified", decision.reason)
                LOGGER.info(
                    "Sent manual lead alert for %s (%s) without auto-POC",
                    post.id,
                    post.title,
                )
            else:
                db.update_post_status(
                    post.id,
                    "matched_not_feasible",
                    notify_result.error or decision.reason,
                )
                LOGGER.warning(
                    "Telegram manual lead notify failed for %s: %s",
                    post.id,
                    notify_result.error,
                )
            continue

        feasible_count += 1
        if backoff.is_backing_off(now_utc=now_utc):
            remaining = backoff.remaining_seconds(now_utc=now_utc)
            LOGGER.info(
                "In rate-limit backoff (%.0fs remaining); deferring %s",
                remaining,
                post.id,
            )
            encountered_rate_limit = True
            break

        inserted = db.record_seen_post(
            post=post,
            status="building",
            reason=decision.reason,
            feasible=True,
            now_utc=now_utc,
        )
        if not inserted:
            continue

        build_result = generate_poc(post=post, config=config, db=db, now_utc=now_utc)
        run_id = db.create_job_run(
            post_id=post.id,
            workspace_path=str(build_result.workspace_dir),
            build_status="started",
            now_utc=now_utc,
        )

        if build_result.rate_limited:
            delay = backoff.record_rate_limit(now_utc=now_utc)
            encountered_rate_limit = True
            db.update_post_status(post.id, "rate_limited", build_result.error or "rate_limited")
            db.update_job_run(
                run_id=run_id,
                build_status="rate_limited",
                error_message=build_result.error,
                finished_utc=now_utc,
            )
            LOGGER.warning(
                "agy rate limit hit on %s; backing off for %.0fs",
                post.id,
                delay,
            )
            break

        if not build_result.success:
            db.update_post_status(post.id, "build_failed", build_result.error or "build_failed")
            db.update_job_run(
                run_id=run_id,
                build_status="failed",
                error_message=build_result.error,
                finished_utc=now_utc,
            )
            LOGGER.warning("POC build failed for %s: %s", post.id, build_result.error)
            continue

        backoff.reset()
        built_count += 1

        sandbox_result = run_in_sandbox(
            workspace_dir=build_result.workspace_dir,
            image_name=config.sandbox_image,
            timeout_seconds=config.sandbox_timeout_seconds,
        )
        sandbox_status = "passed" if sandbox_result.success else "failed"

        pitch_text = _read_pitch_text(build_result.pitch_path)
        notify_result = send_telegram_notification(
            post=post,
            sandbox_result=sandbox_result,
            workspace_dir=build_result.workspace_dir,
            pitch_text=pitch_text,
            config=config,
            matched_keywords=decision.matched_keywords,
            client=client,
        )

        if notify_result.message_sent:
            notified_count += 1
            final_post_status = "notified"
        else:
            final_post_status = f"sandbox_{sandbox_status}"
            LOGGER.warning("Telegram notify failed for %s: %s", post.id, notify_result.error)

        db.update_post_status(post.id, final_post_status, notify_result.error or "")
        db.update_job_run(
            run_id=run_id,
            build_status="succeeded",
            sandbox_status=sandbox_status,
            exit_code=sandbox_result.exit_code,
            notified=notify_result.message_sent,
            error_message=sandbox_result.error or notify_result.error,
            finished_utc=now_utc,
        )

    return CycleSummary(
        fetched=len(posts),
        matched=matched_count,
        feasible=feasible_count,
        built=built_count,
        notified=notified_count,
        rate_limited=encountered_rate_limit,
    )


def run_daemon(
    config: Config,
    dry_run: bool = False,
    run_once: bool = False,
) -> int:
    """Run the polling loop with graceful SIGINT/SIGTERM handling."""
    stop_event = threading.Event()

    def _handle_shutdown(signum: int, _frame: FrameType | None) -> None:
        LOGGER.info("Received signal %d; shutting down gracefully...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_shutdown)

    backoff = BackoffTracker(
        base_seconds=config.backoff_base_seconds,
        max_seconds=config.backoff_max_seconds,
    )

    if dry_run:
        summary = run_poll_cycle(
            config=config,
            db=None,
            backoff=backoff,
            dry_run=True,
            enforce_age_limit=True,
        )
        print(
            f"\nDry-run complete: fetched={summary.fetched}, "
            f"matched={summary.matched}, feasible={summary.feasible}"
        )
        return 0

    db = JobDatabase(config.db_path)

    while not stop_event.is_set():
        try:
            summary = run_poll_cycle(
                config=config,
                db=db,
                backoff=backoff,
                dry_run=False,
                enforce_age_limit=True,
            )
            LOGGER.info(
                "Cycle complete: fetched=%d matched=%d feasible=%d built=%d notified=%d",
                summary.fetched,
                summary.matched,
                summary.feasible,
                summary.built,
                summary.notified,
            )
        except Exception:
            LOGGER.exception("Unhandled error in polling cycle; will retry after interval")

        if run_once:
            break

        sleep_seconds = float(config.poll_interval_seconds)
        if backoff.is_backing_off():
            sleep_seconds = max(sleep_seconds, min(backoff.remaining_seconds(), 300.0))
        stop_event.wait(timeout=sleep_seconds)

    LOGGER.info("job-hunter daemon stopped cleanly")
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the job-hunter daemon."""
    parser = argparse.ArgumentParser(
        prog="job-hunter",
        description="Monitor freelance/bounty feeds, build POCs via agy, validate in Docker.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Fetch live posts, run the filter, and print matches without invoking agy or Telegram."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single polling cycle and exit.",
    )
    parser.add_argument(
        "--build-sandbox",
        action="store_true",
        help="Build the Docker sandbox image from Dockerfile.sandbox and exit.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to a .env configuration file.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity level (default: INFO).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `uv run python -m src.main`."""
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    config = load_config(env_path=args.env_file)

    if args.build_sandbox:
        dockerfile = Path("Dockerfile.sandbox")
        ok, output = build_sandbox_image(
            dockerfile_path=dockerfile,
            image_name=config.sandbox_image,
        )
        print(output)
        return 0 if ok else 1

    return run_daemon(config=config, dry_run=args.dry_run, run_once=args.once)


if __name__ == "__main__":
    sys.exit(main())
