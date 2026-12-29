"""Read-only Facebook Groups monitor powered by Playwright persistent browser profiles.

SECURITY GUARDRAIL: This module is strictly read-only. It NEVER posts, comments,
likes, reacts, clicks interactive forms, or sends messages through the user's
Facebook session.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from src.config import Config
from src.db import JobDatabase
from src.watcher import JobPost

LOGGER = logging.getLogger(__name__)

FACEBOOK_BASE_URL = "https://www.facebook.com"
DEFAULT_NAVIGATION_TIMEOUT_MS = 45_000
DEFAULT_FEED_WAIT_MS = 10_000
DEFAULT_SCROLL_STEPS = 3
DEFAULT_SCROLL_PAUSE_MS = 1_500
DEFAULT_MAX_POSTS_PER_GROUP = 10
SECONDS_PER_MINUTE = 60.0

POST_ID_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"/posts/(pfbid[A-Za-z0-9]+|\d+)", re.IGNORECASE),
    re.compile(r"/permalink/(pfbid[A-Za-z0-9]+|\d+)", re.IGNORECASE),
    re.compile(r"[?&]multi_permalinks=(\d+)", re.IGNORECASE),
    re.compile(r"[?&]story_fbid=([A-Za-z0-9]+)", re.IGNORECASE),
    re.compile(r"/videos/(\d+)", re.IGNORECASE),
)

PRESERVED_PERMALINK_QUERY_KEYS: frozenset[str] = frozenset(
    {"story_fbid", "id", "multi_permalinks"}
)

LOGIN_URL_MARKERS: tuple[str, ...] = (
    "/checkpoint",
    "/login",
    "login.php",
    "/two_step_verification",
    "/recover/",
)

LOGIN_TITLE_MARKERS: tuple[str, ...] = (
    "log in",
    "log into facebook",
    "login",
    "security check",
    "checkpoint",
)

LOGIN_BODY_PHRASES: tuple[str, ...] = (
    "you must log in to continue",
    "log in to facebook",
    "confirm your identity",
    "we suspended your account",
    "your account has been locked",
)

_CHECK_LOGIN_FORM_JS = """
() => {
    const emailInput = document.querySelector("input[name='email']");
    const passInput = document.querySelector("input[name='pass']");
    const loginForm = document.querySelector("#login_form, form[action*='login']");
    const hasLoginForm = Boolean((emailInput && passInput) || loginForm);
    const bodyText = document.body && document.body.innerText
        ? document.body.innerText.slice(0, 1500)
        : "";
    return { has_login_form: hasLoginForm, body_text: bodyText };
}
"""

_EXTRACT_POSTS_JS = """
(maxPosts) => {
    const feed = document.querySelector("div[role='feed']");
    const root = feed || document;
    const allArticles = Array.from(root.querySelectorAll("div[role='article']"));
    const topLevelArticles = allArticles.filter((el) => {
        const parent = el.parentElement;
        const parentArticle = parent ? parent.closest("div[role='article']") : null;
        return parentArticle === null;
    });

    const permalinkRe = new RegExp(
        "/(?:posts|permalink|videos)/|permalink\\\\.php|story_fbid=|multi_permalinks=",
        "i"
    );
    const results = [];

    for (const article of topLevelArticles) {
        if (results.length >= maxPosts) {
            break;
        }

        // Extract post text (prefer Facebook message container, fall back to dir="auto" blocks)
        let text = "";
        const msgNodes = article.querySelectorAll(
            "[data-ad-preview='message'], [data-ad-comet-preview='message']"
        );
        if (msgNodes.length > 0) {
            text = Array.from(msgNodes)
                .map((n) => (n.innerText || "").trim())
                .filter(Boolean)
                .join("\\n");
        }
        if (!text) {
            const autoBlocks = Array.from(article.querySelectorAll("div[dir='auto']"))
                .filter((node) => node.closest("div[role='article']") === article)
                .map((node) => (node.innerText || "").trim())
                .filter((line) => line.length >= 10);
            const deduped = [];
            for (const block of autoBlocks) {
                if (!deduped.includes(block)) {
                    deduped.push(block);
                }
            }
            text = deduped.join("\\n");
        }
        if (!text) {
            continue;
        }

        // Extract author from article header elements
        let author = "";
        const authorSelectors = [
            "h2 a",
            "h3 a",
            "h4 a",
            "strong a",
            "a[role='link'] strong",
            "h2",
            "h3",
            "h4",
        ];
        for (const selector of authorSelectors) {
            const candidate = article.querySelector(selector);
            if (candidate && candidate.closest("div[role='article']") === article) {
                const candidateText = (candidate.innerText || "").trim();
                if (candidateText && candidateText.length <= 120) {
                    author = candidateText;
                    break;
                }
            }
        }

        // Extract permalink URL from anchor elements inside this article
        let permalink = "";
        const links = Array.from(article.querySelectorAll("a[href]")).filter(
            (a) => a.closest("div[role='article']") === article
        );
        for (const anchor of links) {
            const href = anchor.getAttribute("href") || "";
            if (permalinkRe.test(href)) {
                permalink = href;
                break;
            }
        }

        results.push({ text, author, permalink });
    }
    return results;
}
"""


class ReadOnlyFacebookPage(Protocol):
    """Minimal read-only subset of Playwright's Page used by this module."""

    @property
    def url(self) -> str: ...

    def goto(
        self,
        url: str,
        *,
        wait_until: Any = ...,
        timeout: float | None = ...,
    ) -> Any: ...

    def title(self) -> str: ...

    def wait_for_selector(
        self,
        selector: str,
        *,
        timeout: float | None = ...,
    ) -> Any: ...

    def wait_for_timeout(self, timeout: float) -> None: ...

    def evaluate(self, expression: str, arg: Any = ...) -> Any: ...

    def close(self) -> None: ...


class ReadOnlyBrowserContext(Protocol):
    """Minimal read-only subset of Playwright's persistent BrowserContext."""

    def new_page(self) -> ReadOnlyFacebookPage: ...

    def close(self) -> None: ...


ContextFactory = Callable[[Path, bool], AbstractContextManager[ReadOnlyBrowserContext]]


@contextmanager
def _default_context_factory(
    profile_dir: Path,
    headless: bool,
) -> Any:
    """Launch a persistent Chromium browser context via Playwright."""
    from playwright.sync_api import sync_playwright

    resolved_dir = profile_dir.resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(resolved_dir),
            headless=headless,
        )
        try:
            yield context
        finally:
            context.close()


def build_chronological_group_url(group_url: str) -> str:
    """Return group_url with sorting_setting=CHRONOLOGICAL while preserving query params."""
    cleaned = group_url.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key != "sorting_setting"
    ]
    query_pairs.append(("sorting_setting", "CHRONOLOGICAL"))
    new_query = urlencode(query_pairs)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def extract_group_slug(group_url: str) -> str:
    """Extract a concise group identifier/slug from a Facebook group URL."""
    cleaned = group_url.strip()
    if not cleaned:
        return "group"
    parsed = urlsplit(cleaned)
    segments = [segment.strip() for segment in parsed.path.split("/") if segment.strip()]
    for idx, segment in enumerate(segments):
        if segment.lower() == "groups" and idx + 1 < len(segments):
            return segments[idx + 1]
    if segments:
        return segments[-1]
    return "group"


def normalize_facebook_permalink(raw_url: str | None, fallback_group_url: str) -> str:
    """Normalize a Facebook post permalink (resolving relative links and stripping tracking)."""
    fallback = fallback_group_url.strip().rstrip("/")
    if not raw_url or not raw_url.strip():
        return fallback

    candidate = raw_url.strip()
    if candidate.startswith("/"):
        candidate = f"{FACEBOOK_BASE_URL}{candidate}"
    elif not candidate.startswith(("http://", "https://")):
        return fallback

    parsed = urlsplit(candidate)
    kept_query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key in PRESERVED_PERMALINK_QUERY_KEYS
    ]
    clean_path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme, parsed.netloc, clean_path, urlencode(kept_query), ""))


def extract_facebook_post_id(
    permalink: str | None,
    text: str,
    group_slug: str,
) -> str:
    """Extract a stable numeric/pfbid post ID from permalink, or hash normalized text."""
    if permalink:
        for pattern in POST_ID_PATTERNS:
            match = pattern.search(permalink)
            if match:
                return match.group(1)

    normalized_text = " ".join(text.split()).lower()
    payload = f"{group_slug.strip().lower()}:{normalized_text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _extract_first_non_empty_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def normalize_facebook_post(
    raw_text: str,
    group_url: str,
    author: str | None = None,
    permalink: str | None = None,
    now_utc: float | None = None,
) -> JobPost | None:
    """Normalize scraped Facebook post fields into an immutable JobPost."""
    cleaned_body = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned_body:
        return None

    title = _extract_first_non_empty_line(cleaned_body)
    if not title:
        return None

    group_slug = extract_group_slug(group_url)
    post_url = normalize_facebook_permalink(permalink, fallback_group_url=group_url)
    stable_id = extract_facebook_post_id(
        permalink=post_url if permalink else None,
        text=cleaned_body,
        group_slug=group_slug,
    )

    if author is not None and author.strip():
        clean_author = " ".join(author.split())
    else:
        clean_author = "[unknown]"

    timestamp = now_utc if now_utc is not None else time.time()

    return JobPost(
        id=f"fb:{stable_id}",
        source=f"fb:{group_slug}",
        title=title,
        body=cleaned_body,
        url=post_url,
        author=clean_author,
        created_utc=timestamp,
    )


def is_group_due(
    group_url: str,
    db: JobDatabase | None,
    poll_interval_minutes: int,
    now_utc: float,
) -> bool:
    """Return True if a Facebook group should be polled based on last_checked_utc."""
    if db is None:
        return True
    last_checked = db.get_facebook_last_checked(group_url)
    if last_checked is None:
        return True
    interval_seconds = float(poll_interval_minutes) * SECONDS_PER_MINUTE
    return (now_utc - last_checked) >= interval_seconds


def select_due_groups(
    group_urls: Sequence[str],
    db: JobDatabase | None,
    poll_interval_minutes: int,
    max_groups_per_cycle: int,
    now_utc: float,
) -> list[str]:
    """Select due Facebook groups sorted oldest-checked first (never-checked first), capped."""
    if max_groups_per_cycle <= 0:
        raise ValueError(f"max_groups_per_cycle must be positive, got {max_groups_per_cycle!r}")

    interval_seconds = float(poll_interval_minutes) * SECONDS_PER_MINUTE
    due_entries: list[tuple[int, float, int, str]] = []

    for index, group_url in enumerate(group_urls):
        if db is None:
            last_checked: float | None = None
        else:
            last_checked = db.get_facebook_last_checked(group_url)

        if last_checked is None:
            due_entries.append((0, 0.0, index, group_url))
        elif (now_utc - last_checked) >= interval_seconds:
            due_entries.append((1, last_checked, index, group_url))

    due_entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return [entry[3] for entry in due_entries[:max_groups_per_cycle]]


def detect_login_wall_or_checkpoint(
    current_url: str,
    page_title: str = "",
    body_text: str = "",
    has_login_form: bool = False,
) -> str | None:
    """Return a reason label if the page shows a Facebook login wall or checkpoint."""
    if has_login_form:
        return "login_form_detected"

    lower_url = current_url.strip().lower()
    for marker in LOGIN_URL_MARKERS:
        if marker in lower_url:
            if "checkpoint" in marker:
                return "checkpoint_url"
            return "login_redirect"

    lower_title = page_title.strip().lower()
    for marker in LOGIN_TITLE_MARKERS:
        if marker in lower_title:
            return "login_or_checkpoint_title"

    lower_body = body_text.strip().lower()
    for phrase in LOGIN_BODY_PHRASES:
        if phrase in lower_body:
            return "login_or_checkpoint_text"

    return None


def _inspect_page_for_login_wall(page: ReadOnlyFacebookPage) -> str | None:
    current_url = page.url or ""
    try:
        page_title = page.title() or ""
    except Exception:
        page_title = ""

    has_login_form = False
    body_text = ""
    try:
        probe: object = page.evaluate(_CHECK_LOGIN_FORM_JS)
        if isinstance(probe, dict):
            has_login_form = bool(probe.get("has_login_form", False))
            raw_body = probe.get("body_text", "")
            if isinstance(raw_body, str):
                body_text = raw_body
    except Exception:
        pass

    return detect_login_wall_or_checkpoint(
        current_url=current_url,
        page_title=page_title,
        body_text=body_text,
        has_login_form=has_login_form,
    )


def _scrape_single_group(
    page: ReadOnlyFacebookPage,
    group_url: str,
    now_utc: float,
    navigation_timeout_ms: int,
    feed_wait_ms: int,
    scroll_steps: int,
    scroll_pause_ms: int,
    max_posts: int,
) -> tuple[list[JobPost], str | None]:
    """Navigate to one Facebook group, check for login/checkpoint, scroll, and extract posts."""
    target_url = build_chronological_group_url(group_url)
    page.goto(target_url, wait_until="domcontentloaded", timeout=navigation_timeout_ms)

    try:
        page.wait_for_selector(
            "div[role='feed'], div[role='article'], #login_form, input[name='email']",
            timeout=feed_wait_ms,
        )
    except Exception:
        # Continue so login-wall detection and fallback extraction can still inspect the page
        pass

    wall_reason = _inspect_page_for_login_wall(page)
    if wall_reason is not None:
        return ([], wall_reason)

    for _ in range(max(0, scroll_steps)):
        page.evaluate("window.scrollBy(0, 900)")
        if scroll_pause_ms > 0:
            page.wait_for_timeout(scroll_pause_ms)

    raw_posts: object = page.evaluate(_EXTRACT_POSTS_JS, max_posts)
    if not isinstance(raw_posts, list):
        return ([], None)

    posts: list[JobPost] = []
    seen_ids: set[str] = set()
    for item in raw_posts:
        if not isinstance(item, dict):
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        raw_author = item.get("author")
        author = raw_author if isinstance(raw_author, str) else None
        raw_permalink = item.get("permalink")
        permalink = raw_permalink if isinstance(raw_permalink, str) else None

        normalized = normalize_facebook_post(
            raw_text=raw_text,
            group_url=group_url,
            author=author,
            permalink=permalink,
            now_utc=now_utc,
        )
        if normalized is not None and normalized.id not in seen_ids:
            seen_ids.add(normalized.id)
            posts.append(normalized)

    return (posts, None)


def fetch_facebook_posts(
    config: Config,
    db: JobDatabase | None = None,
    now_utc: float | None = None,
    context_factory: ContextFactory = _default_context_factory,
    navigation_timeout_ms: int = DEFAULT_NAVIGATION_TIMEOUT_MS,
    feed_wait_ms: int = DEFAULT_FEED_WAIT_MS,
    scroll_steps: int = DEFAULT_SCROLL_STEPS,
    scroll_pause_ms: int = DEFAULT_SCROLL_PAUSE_MS,
    max_posts_per_group: int = DEFAULT_MAX_POSTS_PER_GROUP,
) -> list[JobPost]:
    """Fetch recent posts from due Facebook Groups in strictly read-only mode."""
    if not config.enable_facebook_watcher:
        return []
    if not config.facebook_group_urls:
        return []

    current_time = now_utc if now_utc is not None else time.time()

    due_groups = select_due_groups(
        group_urls=config.facebook_group_urls,
        db=db,
        poll_interval_minutes=config.facebook_poll_interval_minutes,
        max_groups_per_cycle=config.facebook_max_groups_per_cycle,
        now_utc=current_time,
    )
    if not due_groups:
        LOGGER.debug(
            "Skipping Facebook watcher: all %d configured groups were checked within %d minutes",
            len(config.facebook_group_urls),
            config.facebook_poll_interval_minutes,
        )
        return []

    collected: list[JobPost] = []
    seen_ids: set[str] = set()

    try:
        with context_factory(config.facebook_profile_dir, config.facebook_headless) as context:
            for group_url in due_groups:
                page: ReadOnlyFacebookPage | None = None
                hit_login_wall = False
                try:
                    page = context.new_page()
                    group_posts, wall_reason = _scrape_single_group(
                        page=page,
                        group_url=group_url,
                        now_utc=current_time,
                        navigation_timeout_ms=navigation_timeout_ms,
                        feed_wait_ms=feed_wait_ms,
                        scroll_steps=scroll_steps,
                        scroll_pause_ms=scroll_pause_ms,
                        max_posts=max_posts_per_group,
                    )
                    if wall_reason is not None:
                        LOGGER.warning(
                            "Facebook login wall or checkpoint detected (%s) on %s. "
                            "Run `uv run python auth_facebook.py` to refresh the session.",
                            wall_reason,
                            group_url,
                        )
                        hit_login_wall = True
                    else:
                        for post in group_posts:
                            if post.id not in seen_ids:
                                seen_ids.add(post.id)
                                collected.append(post)
                except Exception as exc:
                    LOGGER.warning(
                        "Failed to scrape Facebook group %s: %s",
                        group_url,
                        exc,
                    )
                finally:
                    if page is not None:
                        try:
                            page.close()
                        except Exception as exc:
                            LOGGER.debug("Error closing Facebook page: %s", exc)
                    if db is not None:
                        try:
                            db.set_facebook_last_checked(group_url, current_time)
                        except Exception as exc:
                            LOGGER.warning(
                                "Failed to update facebook_state for %s: %s",
                                group_url,
                                exc,
                            )

                if hit_login_wall:
                    return []
    except Exception as exc:
        LOGGER.warning("Facebook watcher failed to launch Playwright context: %s", exc)
        return []

    return collected
