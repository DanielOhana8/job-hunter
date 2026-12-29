"""Unit tests for configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.config import DEFAULT_AGY_CLI_COMMAND, DEFAULT_SUBREDDITS, load_config


def test_load_config_defaults() -> None:
    cfg = load_config(environ={})
    assert cfg.poll_interval_seconds == 120
    assert cfg.max_agy_runs_per_hour == 4
    assert cfg.max_agy_runs_per_day == 24
    assert cfg.subreddits == DEFAULT_SUBREDDITS
    assert cfg.reddit_session_cookie is None
    assert cfg.github_token is None
    assert cfg.github_bounty_whitelist == ()
    assert cfg.enable_github_watcher is False
    assert cfg.enable_telegram_watcher is False
    assert cfg.telegram_api_id is None
    assert cfg.telegram_api_hash is None
    assert cfg.telegram_channels == ()
    assert cfg.telegram_session_path == Path("telegram_watcher.session")
    assert cfg.enable_facebook_watcher is False
    assert cfg.facebook_group_urls == ()
    assert cfg.facebook_profile_dir == Path("fb_profile")
    assert cfg.facebook_poll_interval_minutes == 25
    assert cfg.facebook_max_groups_per_cycle == 5
    assert cfg.facebook_headless is True
    assert cfg.agy_cli_command == DEFAULT_AGY_CLI_COMMAND
    assert "--mode accept-edits" in cfg.agy_cli_command
    assert "--disable-slash-commands" in cfg.agy_cli_command
    assert "--print-timeout 180s" in cfg.agy_cli_command
    assert "--print " not in cfg.agy_cli_command


def test_load_config_custom_values() -> None:
    cfg = load_config(
        environ={
            "TELEGRAM_BOT_TOKEN": "123:abc",
            "TELEGRAM_CHAT_ID": "99999",
            "POLL_INTERVAL_SECONDS": "60",
            "MAX_AGY_RUNS_PER_HOUR": "2",
            "MAX_AGY_RUNS_PER_DAY": "10",
            "SUBREDDITS": "forhire, webscraping",
            "REDDIT_SESSION_COOKIE": "session_abc_123",
            "GITHUB_TOKEN": "ghp_123",
            "GITHUB_BOUNTY_WHITELIST": (
                " Expensify/App , tenstorrent/tt-metal , expensify/app/ , Tenstorrent "
            ),
            "ENABLE_TELEGRAM_WATCHER": "true",
            "TELEGRAM_API_ID": "123456",
            "TELEGRAM_API_HASH": "hash_secret_value",
            "TELEGRAM_CHANNELS": " @py_jobs_il , freelance_il , @PY_JOBS_IL ",
            "TELEGRAM_SESSION_PATH": "sessions/tg_watch.session",
            "ENABLE_FACEBOOK_WATCHER": "true",
            "FACEBOOK_GROUP_URLS": (
                " https://www.facebook.com/groups/freelanceil/ , "
                "https://www.facebook.com/groups/ai_il , "
                "HTTPS://WWW.FACEBOOK.COM/GROUPS/FREELANCEIL "
            ),
            "FACEBOOK_PROFILE_DIR": "profiles/fb_session",
            "FACEBOOK_POLL_INTERVAL_MINUTES": "30",
            "FACEBOOK_MAX_GROUPS_PER_CYCLE": "3",
            "FACEBOOK_HEADLESS": "false",
            "DB_PATH": "data/state.db",
            "JOBS_DIR": "work/jobs",
        }
    )
    assert cfg.telegram_bot_token == "123:abc"
    assert cfg.telegram_chat_id == "99999"
    assert cfg.poll_interval_seconds == 60
    assert cfg.max_agy_runs_per_hour == 2
    assert cfg.max_agy_runs_per_day == 10
    assert cfg.subreddits == ("forhire", "webscraping")
    assert cfg.reddit_session_cookie == "session_abc_123"
    assert cfg.github_token == "ghp_123"
    assert cfg.github_bounty_whitelist == (
        "expensify/app",
        "tenstorrent/tt-metal",
        "tenstorrent",
    )
    assert cfg.enable_github_watcher is True
    assert cfg.enable_telegram_watcher is True
    assert cfg.telegram_api_id == 123456
    assert cfg.telegram_api_hash == "hash_secret_value"
    assert cfg.telegram_channels == ("py_jobs_il", "freelance_il")
    assert cfg.telegram_session_path == Path("sessions/tg_watch.session")
    assert cfg.enable_facebook_watcher is True
    assert cfg.facebook_group_urls == (
        "https://www.facebook.com/groups/freelanceil",
        "https://www.facebook.com/groups/ai_il",
    )
    assert cfg.facebook_profile_dir == Path("profiles/fb_session")
    assert cfg.facebook_poll_interval_minutes == 30
    assert cfg.facebook_max_groups_per_cycle == 3
    assert cfg.facebook_headless is False
    assert cfg.db_path == Path("data/state.db")
    assert cfg.jobs_dir == Path("work/jobs")


def test_load_config_rejects_invalid_numbers() -> None:
    with pytest.raises(ValueError, match="POLL_INTERVAL_SECONDS"):
        load_config(environ={"POLL_INTERVAL_SECONDS": "0"})

    with pytest.raises(ValueError, match="BACKOFF_MAX_SECONDS"):
        load_config(environ={"BACKOFF_BASE_SECONDS": "300", "BACKOFF_MAX_SECONDS": "60"})

    with pytest.raises(ValueError, match="TELEGRAM_API_ID"):
        load_config(environ={"TELEGRAM_API_ID": "0"})

    with pytest.raises(ValueError, match="TELEGRAM_API_ID"):
        load_config(environ={"TELEGRAM_API_ID": "not_an_int"})

    with pytest.raises(ValueError, match="FACEBOOK_POLL_INTERVAL_MINUTES"):
        load_config(environ={"FACEBOOK_POLL_INTERVAL_MINUTES": "0"})

    with pytest.raises(ValueError, match="FACEBOOK_POLL_INTERVAL_MINUTES"):
        load_config(environ={"FACEBOOK_POLL_INTERVAL_MINUTES": "abc"})

    with pytest.raises(ValueError, match="FACEBOOK_MAX_GROUPS_PER_CYCLE"):
        load_config(environ={"FACEBOOK_MAX_GROUPS_PER_CYCLE": "0"})

    with pytest.raises(ValueError, match="FACEBOOK_MAX_GROUPS_PER_CYCLE"):
        load_config(environ={"FACEBOOK_MAX_GROUPS_PER_CYCLE": "-2"})

    with pytest.raises(ValueError, match="FACEBOOK_MAX_GROUPS_PER_CYCLE"):
        load_config(environ={"FACEBOOK_MAX_GROUPS_PER_CYCLE": "abc"})

    with pytest.raises(ValueError, match="Invalid boolean value"):
        load_config(environ={"FACEBOOK_HEADLESS": "maybe"})
