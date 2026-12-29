"""Configuration loading and validation from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_POLL_INTERVAL_SECONDS = 120
DEFAULT_MAX_AGY_RUNS_PER_HOUR = 4
DEFAULT_MAX_AGY_RUNS_PER_DAY = 24
DEFAULT_MAX_POST_AGE_HOURS = 2.0
DEFAULT_AGY_CLI_COMMAND = "agy --mode accept-edits --disable-slash-commands --print-timeout 180s"
DEFAULT_AGY_TIMEOUT_SECONDS = 180
DEFAULT_SUBREDDITS: tuple[str, ...] = (
    "forhire",
    "slavelabour",
    "webscraping",
    "Jobs4Bitcoins",
)
DEFAULT_REDDIT_USER_AGENT = "windows:job-hunter:v0.1.0 (by /u/local_job_hunter)"
DEFAULT_GITHUB_BOUNTY_LABELS: tuple[str, ...] = ("bounty", "algora", "reward")
DEFAULT_GITHUB_LANGUAGES: tuple[str, ...] = ("Python", "TypeScript", "C++", "Java")
DEFAULT_GITHUB_BOUNTY_WHITELIST: tuple[str, ...] = ()
DEFAULT_TELEGRAM_CHANNELS: tuple[str, ...] = ()
DEFAULT_TELEGRAM_SESSION_PATH = Path("telegram_watcher.session")
DEFAULT_FACEBOOK_GROUP_URLS: tuple[str, ...] = ()
DEFAULT_FACEBOOK_PROFILE_DIR = Path("fb_profile")
DEFAULT_FACEBOOK_POLL_INTERVAL_MINUTES = 25
DEFAULT_FACEBOOK_MAX_GROUPS_PER_CYCLE = 5
DEFAULT_FACEBOOK_HEADLESS = True
DEFAULT_DB_PATH = Path("job_hunter.db")
DEFAULT_JOBS_DIR = Path("jobs")
DEFAULT_SANDBOX_IMAGE = "job-hunter-sandbox"
DEFAULT_SANDBOX_TIMEOUT_SECONDS = 60
DEFAULT_BACKOFF_BASE_SECONDS = 60
DEFAULT_BACKOFF_MAX_SECONDS = 3600


@dataclass(frozen=True, slots=True)
class Config:
    """Validated runtime configuration for the job-hunter daemon."""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS
    max_agy_runs_per_hour: int = DEFAULT_MAX_AGY_RUNS_PER_HOUR
    max_agy_runs_per_day: int = DEFAULT_MAX_AGY_RUNS_PER_DAY
    max_post_age_hours: float = DEFAULT_MAX_POST_AGE_HOURS
    agy_cli_command: str = DEFAULT_AGY_CLI_COMMAND
    agy_timeout_seconds: int = DEFAULT_AGY_TIMEOUT_SECONDS
    subreddits: tuple[str, ...] = DEFAULT_SUBREDDITS
    reddit_user_agent: str = DEFAULT_REDDIT_USER_AGENT
    reddit_session_cookie: str | None = None
    github_token: str | None = None
    github_bounty_labels: tuple[str, ...] = DEFAULT_GITHUB_BOUNTY_LABELS
    github_languages: tuple[str, ...] = DEFAULT_GITHUB_LANGUAGES
    github_bounty_whitelist: tuple[str, ...] = DEFAULT_GITHUB_BOUNTY_WHITELIST
    enable_github_watcher: bool = False
    enable_telegram_watcher: bool = False
    telegram_api_id: int | None = None
    telegram_api_hash: str | None = None
    telegram_channels: tuple[str, ...] = DEFAULT_TELEGRAM_CHANNELS
    telegram_session_path: Path = DEFAULT_TELEGRAM_SESSION_PATH
    enable_facebook_watcher: bool = False
    facebook_group_urls: tuple[str, ...] = DEFAULT_FACEBOOK_GROUP_URLS
    facebook_profile_dir: Path = DEFAULT_FACEBOOK_PROFILE_DIR
    facebook_poll_interval_minutes: int = DEFAULT_FACEBOOK_POLL_INTERVAL_MINUTES
    facebook_max_groups_per_cycle: int = DEFAULT_FACEBOOK_MAX_GROUPS_PER_CYCLE
    facebook_headless: bool = DEFAULT_FACEBOOK_HEADLESS
    db_path: Path = DEFAULT_DB_PATH
    jobs_dir: Path = DEFAULT_JOBS_DIR
    sandbox_image: str = DEFAULT_SANDBOX_IMAGE
    sandbox_timeout_seconds: int = DEFAULT_SANDBOX_TIMEOUT_SECONDS
    backoff_base_seconds: int = DEFAULT_BACKOFF_BASE_SECONDS
    backoff_max_seconds: int = DEFAULT_BACKOFF_MAX_SECONDS


def _parse_positive_int(raw: str | None, default: int, name: str) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"Environment variable {name} must be positive, got {value}")
    return value


def _parse_positive_float(raw: str | None, default: float, name: str) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"Environment variable {name} must be positive, got {value}")
    return value


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {raw!r}")


def _parse_optional_positive_int(raw: str | None, name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"Environment variable {name} must be positive, got {value}")
    return value


def _parse_csv_tuple(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return default
    items = [item.strip() for item in raw.split(",") if item.strip()]
    if not items:
        return default
    return tuple(items)


def _parse_github_whitelist(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        entry = part.strip().strip("/").lower()
        if not entry:
            continue
        if entry not in seen:
            seen.add(entry)
            cleaned.append(entry)
    return tuple(cleaned)


def _parse_telegram_channels(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        entry = part.strip().lstrip("@").strip("/")
        if not entry:
            continue
        key = entry.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(entry)
    return tuple(cleaned)


def _parse_facebook_group_urls(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        entry = part.strip().rstrip("/")
        if not entry:
            continue
        key = entry.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(entry)
    return tuple(cleaned)


def load_config(
    env_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Config:
    """Load and validate configuration from a .env file and environment mapping."""
    if environ is None:
        if env_path is not None:
            load_dotenv(dotenv_path=env_path, override=False)
        else:
            load_dotenv(override=False)
        env: Mapping[str, str] = os.environ
    else:
        env = environ

    telegram_bot_token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()

    raw_github_token = env.get("GITHUB_TOKEN", "").strip()
    if raw_github_token:
        github_token: str | None = raw_github_token
    else:
        github_token = None

    default_enable_github = github_token is not None
    enable_github_watcher = _parse_bool(
        env.get("ENABLE_GITHUB_WATCHER"),
        default=default_enable_github,
    )
    github_bounty_whitelist = _parse_github_whitelist(env.get("GITHUB_BOUNTY_WHITELIST"))

    enable_telegram_watcher = _parse_bool(
        env.get("ENABLE_TELEGRAM_WATCHER"),
        default=False,
    )
    telegram_api_id = _parse_optional_positive_int(
        env.get("TELEGRAM_API_ID"),
        "TELEGRAM_API_ID",
    )
    raw_telegram_api_hash = env.get("TELEGRAM_API_HASH", "").strip()
    if raw_telegram_api_hash:
        telegram_api_hash: str | None = raw_telegram_api_hash
    else:
        telegram_api_hash = None
    telegram_channels = _parse_telegram_channels(env.get("TELEGRAM_CHANNELS"))
    raw_telegram_session_path = env.get("TELEGRAM_SESSION_PATH", "").strip()
    if raw_telegram_session_path:
        telegram_session_path = Path(raw_telegram_session_path)
    else:
        telegram_session_path = DEFAULT_TELEGRAM_SESSION_PATH

    enable_facebook_watcher = _parse_bool(
        env.get("ENABLE_FACEBOOK_WATCHER"),
        default=False,
    )
    facebook_group_urls = _parse_facebook_group_urls(env.get("FACEBOOK_GROUP_URLS"))
    raw_facebook_profile_dir = env.get("FACEBOOK_PROFILE_DIR", "").strip()
    if raw_facebook_profile_dir:
        facebook_profile_dir = Path(raw_facebook_profile_dir)
    else:
        facebook_profile_dir = DEFAULT_FACEBOOK_PROFILE_DIR
    facebook_poll_interval_minutes = _parse_positive_int(
        env.get("FACEBOOK_POLL_INTERVAL_MINUTES"),
        DEFAULT_FACEBOOK_POLL_INTERVAL_MINUTES,
        "FACEBOOK_POLL_INTERVAL_MINUTES",
    )
    facebook_max_groups_per_cycle = _parse_positive_int(
        env.get("FACEBOOK_MAX_GROUPS_PER_CYCLE"),
        DEFAULT_FACEBOOK_MAX_GROUPS_PER_CYCLE,
        "FACEBOOK_MAX_GROUPS_PER_CYCLE",
    )
    facebook_headless = _parse_bool(
        env.get("FACEBOOK_HEADLESS"),
        default=DEFAULT_FACEBOOK_HEADLESS,
    )

    agy_cli_command = env.get("AGY_CLI_COMMAND", "").strip()
    if not agy_cli_command:
        agy_cli_command = DEFAULT_AGY_CLI_COMMAND

    reddit_user_agent = env.get("REDDIT_USER_AGENT", "").strip()
    if not reddit_user_agent:
        reddit_user_agent = DEFAULT_REDDIT_USER_AGENT

    raw_reddit_session = env.get("REDDIT_SESSION_COOKIE", "").strip()
    if raw_reddit_session:
        reddit_session_cookie: str | None = raw_reddit_session
    else:
        reddit_session_cookie = None

    raw_db_path = env.get("DB_PATH", "").strip()
    if raw_db_path:
        db_path = Path(raw_db_path)
    else:
        db_path = DEFAULT_DB_PATH

    raw_jobs_dir = env.get("JOBS_DIR", "").strip()
    if raw_jobs_dir:
        jobs_dir = Path(raw_jobs_dir)
    else:
        jobs_dir = DEFAULT_JOBS_DIR

    sandbox_image = env.get("SANDBOX_IMAGE", "").strip()
    if not sandbox_image:
        sandbox_image = DEFAULT_SANDBOX_IMAGE

    backoff_base_seconds = _parse_positive_int(
        env.get("BACKOFF_BASE_SECONDS"),
        DEFAULT_BACKOFF_BASE_SECONDS,
        "BACKOFF_BASE_SECONDS",
    )
    backoff_max_seconds = _parse_positive_int(
        env.get("BACKOFF_MAX_SECONDS"),
        DEFAULT_BACKOFF_MAX_SECONDS,
        "BACKOFF_MAX_SECONDS",
    )
    if backoff_max_seconds < backoff_base_seconds:
        raise ValueError(
            "BACKOFF_MAX_SECONDS must be greater than or equal to BACKOFF_BASE_SECONDS"
        )

    return Config(
        telegram_bot_token=telegram_bot_token,
        telegram_chat_id=telegram_chat_id,
        poll_interval_seconds=_parse_positive_int(
            env.get("POLL_INTERVAL_SECONDS"),
            DEFAULT_POLL_INTERVAL_SECONDS,
            "POLL_INTERVAL_SECONDS",
        ),
        max_agy_runs_per_hour=_parse_positive_int(
            env.get("MAX_AGY_RUNS_PER_HOUR"),
            DEFAULT_MAX_AGY_RUNS_PER_HOUR,
            "MAX_AGY_RUNS_PER_HOUR",
        ),
        max_agy_runs_per_day=_parse_positive_int(
            env.get("MAX_AGY_RUNS_PER_DAY"),
            DEFAULT_MAX_AGY_RUNS_PER_DAY,
            "MAX_AGY_RUNS_PER_DAY",
        ),
        max_post_age_hours=_parse_positive_float(
            env.get("MAX_POST_AGE_HOURS"),
            DEFAULT_MAX_POST_AGE_HOURS,
            "MAX_POST_AGE_HOURS",
        ),
        agy_cli_command=agy_cli_command,
        agy_timeout_seconds=_parse_positive_int(
            env.get("AGY_TIMEOUT_SECONDS"),
            DEFAULT_AGY_TIMEOUT_SECONDS,
            "AGY_TIMEOUT_SECONDS",
        ),
        subreddits=_parse_csv_tuple(env.get("SUBREDDITS"), DEFAULT_SUBREDDITS),
        reddit_user_agent=reddit_user_agent,
        reddit_session_cookie=reddit_session_cookie,
        github_token=github_token,
        github_bounty_labels=_parse_csv_tuple(
            env.get("GITHUB_BOUNTY_LABELS"),
            DEFAULT_GITHUB_BOUNTY_LABELS,
        ),
        github_languages=_parse_csv_tuple(
            env.get("GITHUB_LANGUAGES"),
            DEFAULT_GITHUB_LANGUAGES,
        ),
        github_bounty_whitelist=github_bounty_whitelist,
        enable_github_watcher=enable_github_watcher,
        enable_telegram_watcher=enable_telegram_watcher,
        telegram_api_id=telegram_api_id,
        telegram_api_hash=telegram_api_hash,
        telegram_channels=telegram_channels,
        telegram_session_path=telegram_session_path,
        enable_facebook_watcher=enable_facebook_watcher,
        facebook_group_urls=facebook_group_urls,
        facebook_profile_dir=facebook_profile_dir,
        facebook_poll_interval_minutes=facebook_poll_interval_minutes,
        facebook_max_groups_per_cycle=facebook_max_groups_per_cycle,
        facebook_headless=facebook_headless,
        db_path=db_path,
        jobs_dir=jobs_dir,
        sandbox_image=sandbox_image,
        sandbox_timeout_seconds=_parse_positive_int(
            env.get("SANDBOX_TIMEOUT_SECONDS"),
            DEFAULT_SANDBOX_TIMEOUT_SECONDS,
            "SANDBOX_TIMEOUT_SECONDS",
        ),
        backoff_base_seconds=backoff_base_seconds,
        backoff_max_seconds=backoff_max_seconds,
    )
