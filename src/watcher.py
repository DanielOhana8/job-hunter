"""Fetch and normalize job posts from Reddit (via Arctic Shift API) and GitHub."""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx

from src.config import Config

if TYPE_CHECKING:
    from src.db import JobDatabase

LOGGER = logging.getLogger(__name__)

REDDIT_BASE_URL = "https://www.reddit.com"
ARCTIC_SHIFT_POSTS_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
ARCTIC_SHIFT_LOOKBACK_HOURS = 24.0
ARCTIC_SHIFT_RETRY_BACKOFF_SECONDS = 1.5
GITHUB_SEARCH_ISSUES_URL = "https://api.github.com/search/issues"
GITHUB_REPO_API_BASE = "https://api.github.com/repos"
GITHUB_BLOCKED_REPO_SUBSTRINGS: tuple[str, ...] = (
    "bounty-board",
    "bounty-plaza",
    "floky-board",
)
MAX_GITHUB_ISSUE_COMMENTS = 3
MIN_GITHUB_REPO_STARS = 200
MAX_GITHUB_REPO_INACTIVE_DAYS = 60
GITHUB_OPEN_PR_LABEL_MARKERS: frozenset[str] = frozenset(
    {
        "pr open",
        "pr-open",
        "open pr",
        "open-pr",
        "has pr",
        "has-pr",
        "linked pr",
        "linked-pr",
    }
)
GITHUB_SUSPICIOUS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "unknown_binary",
        re.compile(
            r"(?:"
            r"(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:ba|z|da)?sh\b"
            r"|\b(?:iex|invoke-expression)\b"
            r"|\b(?:download\s+and\s+(?:run|execute)|run\s+(?:this|the)\s+"
            r"(?:binary|executable|\.exe)|execute\s+(?:this|the)\s+binary|"
            r"compiled\s+binary\s+attached)\b"
            r"|\b(?:run|execute|launch|install)\b[^\n]{0,40}\."
            r"(?:exe|msi|bat|cmd|scr|ps1|dmg|pkg|apk)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
    (
        "suspicious_external_link",
        re.compile(
            r"(?:"
            r"https?://(?:www\.)?(?:bit\.ly|tinyurl\.com|goo\.gl|rb\.gy|is\.gd|"
            r"cutt\.ly|shorturl\.at|rebrand\.ly|t\.co|ow\.ly)/"
            r"|https?://(?:www\.)?(?:mega\.nz|mediafire\.com|gofile\.io|"
            r"anonfiles\.[a-z]+|file\.io|transfer\.sh|catbox\.moe|pastebin\.com/raw)/"
            r"|https?://\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?:/|\b)"
            r"|https?://[^\s<>)\]]+\.(?:exe|msi|bat|cmd|scr|ps1|dll|dmg|pkg|apk)"
            r"(?:[?#][^\s<>)\]]*)?(?=$|[\s<>)\"'])"
            r")",
            re.IGNORECASE,
        ),
    ),
    (
        "unverified_crypto_payout",
        re.compile(
            r"(?:"
            r"\b(?:connect\s+(?:your\s+)?wallet|seed\s+phrase|private\s+key|"
            r"send\s+(?:your\s+)?wallet\s+address|free\s+airdrop)\b"
            r"|\b(?:pay(?:ing|out|ment)?|reward|bounty|compensated?)\b[^\n]{0,50}"
            r"\b(?:usdt|usdc|btc|bitcoin|eth|ethereum|sol|solana|bnb|trx|crypto(?:currency)?)\b"
            r"|\b(?:usdt|usdc|btc|bitcoin|eth|ethereum|sol|solana|bnb|trx|crypto(?:currency)?)\b"
            r"[^\n]{0,40}\b(?:payout|payment|reward|bounty|transfer)\b"
            r"|\b(?:dm|message|contact)\b[^\n]{0,40}\b(?:telegram|whatsapp|discord)\b"
            r"[^\n]{0,50}\b(?:payout|payment|usdt|btc|eth|crypto|wallet)\b"
            r")",
            re.IGNORECASE,
        ),
    ),
)
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True, slots=True)
class JobPost:
    """Normalized representation of a freelance job or bounty posting."""

    id: str
    source: str
    title: str
    body: str
    url: str
    author: str
    created_utc: float


def _as_str(value: object, default: str = "") -> str:
    if isinstance(value, str):
        return value
    return default


def _parse_utc_timestamp(value: object) -> float | None:
    """Parse a positive Unix timestamp strictly as UTC seconds, returning None if invalid."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        ts = float(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        ts = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            ts = float(stripped)
        except ValueError:
            return None
        if not math.isfinite(ts):
            return None
    else:
        return None

    if ts <= 0:
        return None

    try:
        parsed = datetime.fromtimestamp(ts, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return parsed.timestamp()


def _parse_iso_timestamp(value: object) -> float:
    if not isinstance(value, str) or not value.strip():
        return 0.0
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _clean_subreddit(raw: str) -> str:
    sub = raw.strip()
    if sub.lower().startswith("r/"):
        sub = sub[2:]
    return sub.strip("/")


def _clean_subreddits(subreddits: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in subreddits:
        sub = _clean_subreddit(raw)
        if not sub:
            continue
        key = sub.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(sub)
    return cleaned


def _extract_github_repo_name(repository_url: str, html_url: str) -> str:
    if repository_url:
        parsed = urlparse(repository_url)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2:
            return f"github:{parts[-2]}/{parts[-1]}"
    if html_url:
        parsed = urlparse(html_url)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2:
            return f"github:{parts[0]}/{parts[1]}"
    return "github:unknown"


def _is_blocked_github_repo(source: str) -> bool:
    repo_full_name = source.removeprefix("github:").lower()
    return any(blocked in repo_full_name for blocked in GITHUB_BLOCKED_REPO_SUBSTRINGS)


def _normalize_github_whitelist(whitelist: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in whitelist:
        entry = raw.strip().strip("/").lower()
        if not entry:
            continue
        if entry not in seen:
            seen.add(entry)
            cleaned.append(entry)
    return tuple(cleaned)


def _is_repo_whitelisted(repo_full_name: str, whitelist: Sequence[str]) -> bool:
    normalized_repo = repo_full_name.strip().strip("/").lower()
    if not normalized_repo or "/" not in normalized_repo:
        return False
    owner = normalized_repo.split("/", 1)[0]
    allowed = set(_normalize_github_whitelist(whitelist))
    return normalized_repo in allowed or owner in allowed


def _has_assignees(item: dict[str, object]) -> bool:
    if item.get("assignee") is not None:
        return True
    assignees = item.get("assignees")
    if isinstance(assignees, list) and len(assignees) > 0:
        return True
    return False


def _exceeds_comment_limit(
    item: dict[str, object],
    max_comments: int = MAX_GITHUB_ISSUE_COMMENTS,
) -> bool:
    comments = item.get("comments", 0)
    if isinstance(comments, int) and not isinstance(comments, bool):
        return comments > max_comments
    return False


def _has_open_pr_reference(item: dict[str, object]) -> bool:
    for key in ("linked_pull_requests", "linked_prs"):
        linked = item.get(key)
        if not isinstance(linked, list):
            continue
        for entry in linked:
            if isinstance(entry, dict):
                state = _as_str(entry.get("state"), "open").strip().lower()
                if state in {"", "open"}:
                    return True
            elif entry:
                return True

    for key in ("timeline_events", "events"):
        events = item.get(key)
        if not isinstance(events, list):
            continue
        for event in events:
            if not isinstance(event, dict):
                continue
            event_type = _as_str(event.get("event")).strip().lower()
            if event_type not in {"cross-referenced", "connected"}:
                continue
            source = event.get("source")
            if not isinstance(source, dict):
                continue
            source_issue = source.get("issue")
            if not isinstance(source_issue, dict):
                continue
            if "pull_request" not in source_issue:
                continue
            state = _as_str(source_issue.get("state"), "open").strip().lower()
            if state in {"", "open"}:
                return True

    labels = item.get("labels")
    if isinstance(labels, list):
        for label in labels:
            if isinstance(label, dict):
                label_name = _as_str(label.get("name")).strip().lower()
            elif isinstance(label, str):
                label_name = label.strip().lower()
            else:
                continue
            if label_name in GITHUB_OPEN_PR_LABEL_MARKERS:
                return True

    return False


def _detect_suspicious_github_issue(title: str, body: str) -> str | None:
    combined = f"{title}\n{body}"
    for reason_label, pattern in GITHUB_SUSPICIOUS_PATTERNS:
        if pattern.search(combined):
            return reason_label
    return None


def _fetch_github_repo_metadata(
    repo_full_name: str,
    headers: dict[str, str],
    http_client: httpx.Client,
) -> tuple[dict[str, object] | None, bool]:
    url = f"{GITHUB_REPO_API_BASE}/{repo_full_name}"
    try:
        response = http_client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        LOGGER.warning("Failed to fetch GitHub repo metadata for %s: %s", repo_full_name, exc)
        return (None, False)

    if response.status_code in {403, 429}:
        LOGGER.warning(
            "GitHub rate limit or forbidden (HTTP %d) fetching repo metadata for %s",
            response.status_code,
            repo_full_name,
        )
        return (None, True)
    if response.status_code != 200:
        LOGGER.warning(
            "GitHub repo metadata API returned HTTP %d for %s",
            response.status_code,
            repo_full_name,
        )
        return (None, False)

    try:
        payload: object = response.json()
    except ValueError as exc:
        LOGGER.warning("Invalid JSON from GitHub repo metadata for %s: %s", repo_full_name, exc)
        return (None, False)

    if not isinstance(payload, dict):
        return (None, False)
    return (payload, False)


def _is_github_repo_eligible(
    repo_metadata: dict[str, object] | None,
    reference_time: datetime,
    min_stars: int = MIN_GITHUB_REPO_STARS,
    max_inactive_days: int = MAX_GITHUB_REPO_INACTIVE_DAYS,
) -> bool:
    if repo_metadata is None:
        return False
    if repo_metadata.get("archived") is True or repo_metadata.get("disabled") is True:
        return False

    stars = repo_metadata.get("stargazers_count")
    if isinstance(stars, bool) or not isinstance(stars, int) or stars < min_stars:
        return False

    pushed_utc = _parse_iso_timestamp(repo_metadata.get("pushed_at"))
    if pushed_utc <= 0:
        return False

    max_inactive_seconds = float(max_inactive_days) * 86400.0
    if (reference_time.timestamp() - pushed_utc) > max_inactive_seconds:
        return False

    return True


def _normalize_reddit_submission(
    post_data: dict[str, object],
    default_subreddit: str,
) -> JobPost | None:
    raw_id = _as_str(post_data.get("id")).strip()
    title = _as_str(post_data.get("title")).strip()
    if not raw_id or not title:
        return None

    item_subreddit = _as_str(post_data.get("subreddit")).strip()
    if item_subreddit:
        source = f"r/{item_subreddit}"
    else:
        source = f"r/{default_subreddit}"

    body = _as_str(post_data.get("selftext")).strip()
    permalink = _as_str(post_data.get("permalink")).strip()
    if permalink.startswith("/"):
        url = f"{REDDIT_BASE_URL}{permalink}"
    else:
        full_link = _as_str(post_data.get("full_link")).strip()
        if full_link:
            url = full_link
        else:
            url = _as_str(post_data.get("url")).strip()

    author = _as_str(post_data.get("author"), "[unknown]").strip()
    if not author:
        author = "[unknown]"

    created_utc = _parse_utc_timestamp(post_data.get("created_utc"))
    if created_utc is None:
        LOGGER.debug(
            "Discarding Reddit post %s due to missing or invalid created_utc: %r",
            raw_id,
            post_data.get("created_utc"),
        )
        return None

    return JobPost(
        id=f"reddit:{raw_id}",
        source=source,
        title=title,
        body=body,
        url=url,
        author=author,
        created_utc=created_utc,
    )


def parse_reddit_search_response(
    payload: object,
    default_subreddit: str = "reddit",
) -> list[JobPost]:
    """Parse an Arctic Shift submission search payload into JobPost objects."""
    if not isinstance(payload, dict):
        LOGGER.warning("Unexpected Reddit search payload type: %s", type(payload))
        return []

    items = payload.get("data")
    if not isinstance(items, list):
        return []

    posts: list[JobPost] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        normalized = _normalize_reddit_submission(item, default_subreddit)
        if normalized is not None:
            posts.append(normalized)
    return posts


def fetch_arctic_shift_subreddit(
    subreddit: str,
    user_agent: str,
    limit: int = 25,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    client: httpx.Client | None = None,
    retry_backoff_seconds: float = ARCTIC_SHIFT_RETRY_BACKOFF_SECONDS,
    lookback_hours: float = ARCTIC_SHIFT_LOOKBACK_HOURS,
    now_utc: datetime | None = None,
) -> list[JobPost]:
    """Fetch recent posts for a single subreddit via Arctic Shift API.

    Restricts results with an ``after`` Unix timestamp (default 24 hours ago) to avoid
    full historical scans, and waits ``retry_backoff_seconds`` (default 1.5s) before
    retrying once on HTTP 422.
    """
    clean_sub = _clean_subreddit(subreddit)
    if not clean_sub:
        return []

    if now_utc is not None:
        reference_time = now_utc
    else:
        reference_time = datetime.now(tz=UTC)
    after_timestamp = int((reference_time - timedelta(hours=max(lookback_hours, 1.0))).timestamp())

    params = {
        "subreddit": clean_sub,
        "sort": "desc",
        "limit": str(max(1, min(limit, 100))),
        "after": str(after_timestamp),
    }
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
    }

    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    else:
        http_client = client

    max_attempts = 2
    try:
        for attempt in range(1, max_attempts + 1):
            response = http_client.get(ARCTIC_SHIFT_POSTS_URL, headers=headers, params=params)
            if response.status_code == 422 and attempt < max_attempts:
                LOGGER.warning(
                    "Arctic Shift API returned HTTP 422 for r/%s; retrying once after %.1fs",
                    clean_sub,
                    retry_backoff_seconds,
                )
                if retry_backoff_seconds > 0:
                    time.sleep(retry_backoff_seconds)
                continue
            if response.status_code != 200:
                LOGGER.warning(
                    "Arctic Shift API returned HTTP %d for r/%s",
                    response.status_code,
                    clean_sub,
                )
                return []
            payload: object = response.json()
            return parse_reddit_search_response(payload, default_subreddit=clean_sub)
    except (httpx.HTTPError, ValueError) as exc:
        LOGGER.warning("Arctic Shift API failed for r/%s: %s", clean_sub, exc)
        return []
    finally:
        if owns_client:
            http_client.close()

    return []


def fetch_reddit_subreddit(
    subreddit: str,
    user_agent: str,
    limit: int = 25,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    client: httpx.Client | None = None,
    now_utc: datetime | None = None,
) -> list[JobPost]:
    """Fetch recent posts for one subreddit directly from the Arctic Shift API."""
    return fetch_arctic_shift_subreddit(
        subreddit=subreddit,
        user_agent=user_agent,
        limit=limit,
        timeout_seconds=timeout_seconds,
        client=client,
        now_utc=now_utc,
    )


def fetch_reddit_posts(
    subreddits: Sequence[str],
    user_agent: str,
    limit: int = 25,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    client: httpx.Client | None = None,
) -> list[JobPost]:
    """Fetch recent Reddit posts by querying each configured subreddit via Arctic Shift."""
    clean_subs = _clean_subreddits(subreddits)
    if not clean_subs:
        return []

    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    else:
        http_client = client

    collected: list[JobPost] = []
    seen_ids: set[str] = set()
    try:
        for subreddit in clean_subs:
            sub_posts = fetch_reddit_subreddit(
                subreddit=subreddit,
                user_agent=user_agent,
                limit=limit,
                timeout_seconds=timeout_seconds,
                client=http_client,
            )
            for post in sub_posts:
                if post.id not in seen_ids:
                    seen_ids.add(post.id)
                    collected.append(post)
    finally:
        if owns_client:
            http_client.close()

    return collected


def parse_github_search_response(
    payload: object,
    whitelist: Sequence[str] | None = None,
) -> list[JobPost]:
    """Parse and pre-filter a GitHub Search Issues API response into JobPost objects."""
    if not isinstance(payload, dict):
        LOGGER.warning("Unexpected GitHub payload type: %s", type(payload))
        return []

    items = payload.get("items")
    if not isinstance(items, list):
        return []

    posts: list[JobPost] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if "pull_request" in item or item.get("draft") is True:
            continue
        if "state" in item and _as_str(item.get("state")).strip().lower() != "open":
            continue
        if _has_assignees(item):
            continue
        if _exceeds_comment_limit(item):
            continue
        if _has_open_pr_reference(item):
            continue

        raw_id = item.get("id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
            continue
        issue_id = str(raw_id).strip()
        title = _as_str(item.get("title")).strip()
        if not issue_id or not title:
            continue

        body = _as_str(item.get("body")).strip()
        html_url = _as_str(item.get("html_url")).strip()
        repository_url = _as_str(item.get("repository_url")).strip()
        source = _extract_github_repo_name(repository_url, html_url)
        if _is_blocked_github_repo(source):
            LOGGER.debug("Skipping issue from blocked GitHub repository %s", source)
            continue

        repo_full_name = source.removeprefix("github:")
        if whitelist is not None and not _is_repo_whitelisted(repo_full_name, whitelist):
            LOGGER.debug("Skipping issue from non-whitelisted GitHub repository %s", source)
            continue

        suspicious_reason = _detect_suspicious_github_issue(title, body)
        if suspicious_reason is not None:
            LOGGER.debug(
                "Skipping suspicious GitHub issue %s (%s): %s",
                issue_id,
                source,
                suspicious_reason,
            )
            continue

        user_obj = item.get("user")
        if isinstance(user_obj, dict):
            author = _as_str(user_obj.get("login"), "[unknown]").strip()
        else:
            author = "[unknown]"
        if not author:
            author = "[unknown]"

        created_utc = _parse_iso_timestamp(item.get("created_at"))

        posts.append(
            JobPost(
                id=f"github:{issue_id}",
                source=source,
                title=title,
                body=body,
                url=html_url,
                author=author,
                created_utc=created_utc,
            )
        )
    return posts


def fetch_github_bounties(
    labels: tuple[str, ...],
    languages: tuple[str, ...],
    user_agent: str,
    github_token: str | None = None,
    whitelist: Sequence[str] = (),
    lookback_hours: float = 24.0,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    client: httpx.Client | None = None,
    now_utc: datetime | None = None,
) -> list[JobPost]:
    """Fetch recent open, unassigned GitHub bounty issues from whitelisted repos/orgs only."""
    _ = languages
    whitelist_entries = _normalize_github_whitelist(whitelist)
    if not whitelist_entries:
        LOGGER.warning(
            "GitHub watcher skipped: GITHUB_BOUNTY_WHITELIST is empty "
            "(global GitHub search is disabled)"
        )
        return []

    if not labels:
        return []

    reference_time = now_utc if now_utc is not None else datetime.now(tz=UTC)
    since = reference_time - timedelta(hours=max(lookback_hours, 1.0))
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")

    label_clause = ",".join(label.strip() for label in labels if label.strip())
    if not label_clause:
        return []

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    queries: list[str] = []
    for entry in whitelist_entries:
        if "/" in entry:
            scope = f"repo:{entry}"
        else:
            scope = f"org:{entry}"
        queries.append(
            f"is:issue is:open no:assignee {scope} label:{label_clause} created:>={since_iso}"
        )

    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=timeout_seconds, follow_redirects=True)
    else:
        http_client = client

    collected: list[JobPost] = []
    seen_ids: set[str] = set()
    repo_metadata_cache: dict[str, dict[str, object] | None] = {}
    hit_rate_limit = False
    try:
        for query in queries:
            params = {
                "q": query,
                "sort": "created",
                "order": "desc",
                "per_page": "20",
            }
            try:
                response = http_client.get(
                    GITHUB_SEARCH_ISSUES_URL,
                    headers=headers,
                    params=params,
                )
                if response.status_code in {403, 429}:
                    LOGGER.warning(
                        "GitHub rate limit or forbidden (HTTP %d) for query %r",
                        response.status_code,
                        query,
                    )
                    break
                if response.status_code != 200:
                    LOGGER.warning(
                        "GitHub Search API returned HTTP %d for query %r",
                        response.status_code,
                        query,
                    )
                    continue
                payload: object = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                LOGGER.warning("Failed GitHub query %r: %s", query, exc)
                continue

            for post in parse_github_search_response(payload, whitelist=whitelist_entries):
                if post.id in seen_ids:
                    continue

                repo_full_name = post.source.removeprefix("github:")
                repo_key = repo_full_name.lower()
                if repo_key not in repo_metadata_cache:
                    meta, rate_limited = _fetch_github_repo_metadata(
                        repo_full_name=repo_full_name,
                        headers=headers,
                        http_client=http_client,
                    )
                    if rate_limited:
                        hit_rate_limit = True
                        break
                    repo_metadata_cache[repo_key] = meta

                if not _is_github_repo_eligible(repo_metadata_cache[repo_key], reference_time):
                    LOGGER.debug(
                        "Skipping GitHub issue %s: repo %s failed star/activity threshold",
                        post.id,
                        repo_full_name,
                    )
                    continue

                seen_ids.add(post.id)
                collected.append(post)

            if hit_rate_limit:
                break
    finally:
        if owns_client:
            http_client.close()

    return collected


def poll_all_sources(
    config: Config,
    client: httpx.Client | None = None,
    db: JobDatabase | None = None,
) -> list[JobPost]:
    """Poll Reddit, optional whitelisted GitHub bounties, Telegram, and Facebook."""
    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, follow_redirects=True)
    else:
        http_client = client

    all_posts: list[JobPost] = []
    seen_ids: set[str] = set()
    try:
        reddit_posts = fetch_reddit_posts(
            subreddits=config.subreddits,
            user_agent=config.reddit_user_agent,
            limit=25,
            client=http_client,
        )
        for post in reddit_posts:
            if post.id not in seen_ids:
                seen_ids.add(post.id)
                all_posts.append(post)

        if config.enable_github_watcher:
            if not config.github_bounty_whitelist:
                LOGGER.warning(
                    "ENABLE_GITHUB_WATCHER is true but GITHUB_BOUNTY_WHITELIST is empty; "
                    "skipping GitHub polling"
                )
            else:
                github_posts = fetch_github_bounties(
                    labels=config.github_bounty_labels,
                    languages=config.github_languages,
                    user_agent=config.reddit_user_agent,
                    github_token=config.github_token,
                    whitelist=config.github_bounty_whitelist,
                    lookback_hours=max(config.max_post_age_hours, 2.0),
                    client=http_client,
                )
                for post in github_posts:
                    if post.id not in seen_ids:
                        seen_ids.add(post.id)
                        all_posts.append(post)

        if config.enable_telegram_watcher:
            from src.telegram_watcher import fetch_telegram_posts

            telegram_posts = fetch_telegram_posts(config=config, db=db)
            for post in telegram_posts:
                if post.id not in seen_ids:
                    seen_ids.add(post.id)
                    all_posts.append(post)

        if config.enable_facebook_watcher and config.facebook_group_urls:
            from src.facebook_watcher import fetch_facebook_posts

            facebook_posts = fetch_facebook_posts(config=config, db=db)
            for post in facebook_posts:
                if post.id not in seen_ids:
                    seen_ids.add(post.id)
                    all_posts.append(post)
    finally:
        if owns_client:
            http_client.close()

    return all_posts
