"""Unit tests for the read-only Playwright Facebook Groups watcher."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from src.config import Config
from src.db import JobDatabase
from src.facebook_watcher import (
    build_chronological_group_url,
    detect_login_wall_or_checkpoint,
    extract_facebook_post_id,
    extract_group_slug,
    fetch_facebook_posts,
    is_group_due,
    normalize_facebook_permalink,
    normalize_facebook_post,
    select_due_groups,
)

NOW = 1_750_000_000.0


@dataclass
class FakeGroupBehavior:
    """Simulated page state for a single Facebook group URL."""

    final_url: str
    title: str = "Freelance IL | Facebook"
    has_login_form: bool = False
    body_text: str = "Recent group posts"
    raw_posts: list[dict[str, str]] = field(default_factory=list)
    goto_error: Exception | None = None


@dataclass
class FakeReadOnlyPage:
    """Strictly read-only mock Playwright Page: exposes NO click/fill/type methods."""

    behaviors: dict[str, FakeGroupBehavior]
    visited_urls: list[str]
    scroll_count: int = 0
    closed: bool = False
    _url: str = ""
    _current: FakeGroupBehavior | None = None

    @property
    def url(self) -> str:
        return self._url

    def goto(
        self,
        url: str,
        *,
        wait_until: Any = None,
        timeout: float | None = None,
    ) -> None:
        _ = (wait_until, timeout)
        self.visited_urls.append(url)
        behavior = self.behaviors.get(url)
        if behavior is None:
            raise AssertionError(f"Unexpected URL navigated in test: {url!r}")
        if behavior.goto_error is not None:
            raise behavior.goto_error
        self._current = behavior
        self._url = behavior.final_url

    def title(self) -> str:
        if self._current is None:
            return ""
        return self._current.title

    def wait_for_selector(
        self,
        selector: str,
        *,
        timeout: float | None = None,
    ) -> None:
        _ = (selector, timeout)

    def wait_for_timeout(self, timeout: float) -> None:
        _ = timeout

    def evaluate(self, expression: str, arg: Any = None) -> Any:
        _ = arg
        if "window.scrollBy" in expression:
            self.scroll_count += 1
            return None
        if "has_login_form" in expression:
            assert self._current is not None
            return {
                "has_login_form": self._current.has_login_form,
                "body_text": self._current.body_text,
            }
        assert self._current is not None
        return list(self._current.raw_posts)

    def close(self) -> None:
        self.closed = True


@dataclass
class FakeReadOnlyContext:
    """Mock persistent BrowserContext that tracks created pages."""

    behaviors: dict[str, FakeGroupBehavior]
    visited_urls: list[str] = field(default_factory=list)
    pages: list[FakeReadOnlyPage] = field(default_factory=list)
    closed: bool = False

    def new_page(self) -> FakeReadOnlyPage:
        page = FakeReadOnlyPage(behaviors=self.behaviors, visited_urls=self.visited_urls)
        self.pages.append(page)
        return page

    def close(self) -> None:
        self.closed = True


def test_build_chronological_group_url_preserves_and_sets_query_params() -> None:
    assert (
        build_chronological_group_url("https://www.facebook.com/groups/freelanceil")
        == "https://www.facebook.com/groups/freelanceil?sorting_setting=CHRONOLOGICAL"
    )
    assert (
        build_chronological_group_url(
            "https://www.facebook.com/groups/freelanceil/?ref=bookmarks&foo=bar"
        )
        == "https://www.facebook.com/groups/freelanceil/?ref=bookmarks&foo=bar&sorting_setting=CHRONOLOGICAL"
    )
    assert (
        build_chronological_group_url(
            "https://www.facebook.com/groups/freelanceil?sorting_setting=TOP_POSTS&ref=1"
        )
        == "https://www.facebook.com/groups/freelanceil?ref=1&sorting_setting=CHRONOLOGICAL"
    )


def test_extract_group_slug_and_normalize_permalink() -> None:
    assert extract_group_slug("https://www.facebook.com/groups/freelanceil/") == "freelanceil"
    assert extract_group_slug("https://www.facebook.com/groups/123456789/posts/999") == "123456789"

    cleaned = normalize_facebook_permalink(
        "/groups/freelanceil/posts/987654321/?__cft__[0]=abc&__tn__=def&fbclid=xyz",
        fallback_group_url="https://www.facebook.com/groups/freelanceil",
    )
    assert cleaned == "https://www.facebook.com/groups/freelanceil/posts/987654321"

    kept_query = normalize_facebook_permalink(
        "https://www.facebook.com/permalink.php?story_fbid=555&id=111&__tn__=R",
        fallback_group_url="https://www.facebook.com/groups/freelanceil",
    )
    assert kept_query == "https://www.facebook.com/permalink.php?story_fbid=555&id=111"

    fallback = normalize_facebook_permalink(
        None,
        fallback_group_url="https://www.facebook.com/groups/freelanceil/",
    )
    assert fallback == "https://www.facebook.com/groups/freelanceil"


def test_normalize_facebook_post_builds_stable_id_and_fallback_hash() -> None:
    group_url = "https://www.facebook.com/groups/il_ai_jobs"
    post_with_link = normalize_facebook_post(
        raw_text="\n  מחפש עזרה בהכנת מצגת עסקית  \nפרטים בפרטי.\n",
        group_url=group_url,
        author="  Dana Levi ",
        permalink="/groups/il_ai_jobs/posts/1029384756/?__tn__=xyz",
        now_utc=NOW,
    )
    assert post_with_link is not None
    assert post_with_link.id == "fb:1029384756"
    assert post_with_link.source == "fb:il_ai_jobs"
    assert post_with_link.title == "מחפש עזרה בהכנת מצגת עסקית"
    assert post_with_link.body == "מחפש עזרה בהכנת מצגת עסקית  \nפרטים בפרטי."
    assert post_with_link.url == "https://www.facebook.com/groups/il_ai_jobs/posts/1029384756"
    assert post_with_link.author == "Dana Levi"
    assert post_with_link.created_utc == NOW

    post_no_link_a = normalize_facebook_post(
        raw_text="Looking for an AI video editor\nNeed 3 short clips.",
        group_url=group_url,
        author="",
        permalink=None,
        now_utc=NOW,
    )
    post_no_link_b = normalize_facebook_post(
        raw_text="  Looking   for an AI video editor \n Need 3 short clips.  ",
        group_url=group_url,
        author=None,
        permalink="",
        now_utc=NOW + 10.0,
    )
    assert post_no_link_a is not None
    assert post_no_link_b is not None
    assert post_no_link_a.id == post_no_link_b.id
    assert post_no_link_a.id.startswith("fb:")
    assert post_no_link_a.url == group_url
    assert post_no_link_a.author == "[unknown]"
    assert extract_facebook_post_id(None, "hello", "g1") == extract_facebook_post_id(
        None, "  HELLO ", "g1"
    )
    assert normalize_facebook_post("   \n  ", group_url=group_url, now_utc=NOW) is None


def test_detect_login_wall_or_checkpoint_variants() -> None:
    assert (
        detect_login_wall_or_checkpoint("https://www.facebook.com/checkpoint/?next=1")
        == "checkpoint_url"
    )
    assert (
        detect_login_wall_or_checkpoint("https://www.facebook.com/login/?next=groups")
        == "login_redirect"
    )
    assert (
        detect_login_wall_or_checkpoint(
            "https://www.facebook.com/groups/test",
            has_login_form=True,
        )
        == "login_form_detected"
    )
    assert (
        detect_login_wall_or_checkpoint(
            "https://www.facebook.com/groups/test",
            page_title="Log into Facebook",
        )
        == "login_or_checkpoint_title"
    )
    assert (
        detect_login_wall_or_checkpoint(
            "https://www.facebook.com/groups/test",
            body_text="You must log in to continue.",
        )
        == "login_or_checkpoint_text"
    )
    assert (
        detect_login_wall_or_checkpoint(
            "https://www.facebook.com/groups/freelanceil?sorting_setting=CHRONOLOGICAL",
            page_title="Freelance IL | Facebook",
            body_text="מחפש פרילנסר לסרטון AI ומצגת",
            has_login_form=False,
        )
        is None
    )


def test_interval_gating_skips_recently_checked_groups_without_launching_browser(
    tmp_path: Path,
) -> None:
    db = JobDatabase(tmp_path / "test.db")
    group_url = "https://www.facebook.com/groups/freelanceil"
    chrono_url = build_chronological_group_url(group_url)

    assert is_group_due(group_url, db, poll_interval_minutes=25, now_utc=NOW) is True

    launch_calls: list[tuple[Path, bool]] = []
    created_contexts: list[FakeReadOnlyContext] = []

    @contextmanager
    def fake_factory(profile_dir: Path, headless: bool) -> Any:
        launch_calls.append((profile_dir, headless))
        ctx = FakeReadOnlyContext(
            behaviors={
                chrono_url: FakeGroupBehavior(
                    final_url=chrono_url,
                    raw_posts=[
                        {
                            "text": "מחפש פרילנסר להכנת מצגת\nפרטים נוספים בהודעה.",
                            "author": "Yael Cohen",
                            "permalink": "/groups/freelanceil/posts/777111/",
                        }
                    ],
                )
            }
        )
        created_contexts.append(ctx)
        try:
            yield ctx
        finally:
            ctx.close()

    config = Config(
        enable_facebook_watcher=True,
        facebook_group_urls=(group_url,),
        facebook_profile_dir=tmp_path / "fb_profile",
        facebook_poll_interval_minutes=25,
        facebook_headless=True,
    )

    posts_first = fetch_facebook_posts(
        config=config,
        db=db,
        now_utc=NOW,
        context_factory=fake_factory,
        scroll_steps=2,
        scroll_pause_ms=0,
    )
    assert len(posts_first) == 1
    assert posts_first[0].id == "fb:777111"
    assert posts_first[0].source == "fb:freelanceil"
    assert len(launch_calls) == 1
    assert created_contexts[0].closed is True
    assert created_contexts[0].pages[0].closed is True
    assert created_contexts[0].pages[0].scroll_count == 2
    assert not hasattr(created_contexts[0].pages[0], "click")
    assert not hasattr(created_contexts[0].pages[0], "fill")
    assert db.get_facebook_last_checked(group_url) == NOW

    # 3 minutes later (Task Scheduler --once run): group is NOT due -> Playwright not launched
    posts_too_soon = fetch_facebook_posts(
        config=config,
        db=db,
        now_utc=NOW + (3 * 60.0),
        context_factory=fake_factory,
        scroll_steps=1,
        scroll_pause_ms=0,
    )
    assert posts_too_soon == []
    assert len(launch_calls) == 1

    # 25 minutes later: group IS due again
    posts_due_again = fetch_facebook_posts(
        config=config,
        db=db,
        now_utc=NOW + (25 * 60.0),
        context_factory=fake_factory,
        scroll_steps=1,
        scroll_pause_ms=0,
    )
    assert len(posts_due_again) == 1
    assert len(launch_calls) == 2
    assert db.get_facebook_last_checked(group_url) == NOW + (25 * 60.0)


def test_login_wall_logs_warning_and_returns_empty_cleanly(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = JobDatabase(tmp_path / "test.db")
    group_url = "https://www.facebook.com/groups/freelanceil"
    chrono_url = build_chronological_group_url(group_url)

    @contextmanager
    def checkpoint_factory(_profile_dir: Path, _headless: bool) -> Any:
        ctx = FakeReadOnlyContext(
            behaviors={
                chrono_url: FakeGroupBehavior(
                    final_url="https://www.facebook.com/checkpoint/?next=groups",
                    title="Security Check | Facebook",
                    has_login_form=False,
                )
            }
        )
        try:
            yield ctx
        finally:
            ctx.close()

    config = Config(
        enable_facebook_watcher=True,
        facebook_group_urls=(group_url,),
        facebook_profile_dir=tmp_path / "fb_profile",
    )

    with caplog.at_level("WARNING"):
        posts = fetch_facebook_posts(
            config=config,
            db=db,
            now_utc=NOW,
            context_factory=checkpoint_factory,
            scroll_steps=1,
            scroll_pause_ms=0,
        )

    assert posts == []
    assert "auth_facebook.py" in caplog.text
    assert "checkpoint_url" in caplog.text
    assert db.get_facebook_last_checked(group_url) == NOW


def test_per_group_timeout_is_isolated_and_updates_state(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = JobDatabase(tmp_path / "test.db")
    group_bad = "https://www.facebook.com/groups/broken_group"
    group_good = "https://www.facebook.com/groups/good_group"
    chrono_bad = build_chronological_group_url(group_bad)
    chrono_good = build_chronological_group_url(group_good)

    @contextmanager
    def mixed_factory(_profile_dir: Path, _headless: bool) -> Any:
        ctx = FakeReadOnlyContext(
            behaviors={
                chrono_bad: FakeGroupBehavior(
                    final_url=chrono_bad,
                    goto_error=TimeoutError("Navigation timeout exceeded"),
                ),
                chrono_good: FakeGroupBehavior(
                    final_url=chrono_good,
                    raw_posts=[
                        {
                            "text": "Looking for landing page designer\nQuick project.",
                            "author": "Alex",
                            "permalink": "https://www.facebook.com/groups/good_group/posts/444555",
                        }
                    ],
                ),
            }
        )
        try:
            yield ctx
        finally:
            ctx.close()

    config = Config(
        enable_facebook_watcher=True,
        facebook_group_urls=(group_bad, group_good),
        facebook_profile_dir=tmp_path / "fb_profile",
    )

    with caplog.at_level("WARNING"):
        posts = fetch_facebook_posts(
            config=config,
            db=db,
            now_utc=NOW,
            context_factory=mixed_factory,
            scroll_steps=1,
            scroll_pause_ms=0,
        )

    assert [post.id for post in posts] == ["fb:444555"]
    assert "broken_group" in caplog.text
    assert db.get_facebook_last_checked(group_bad) == NOW
    assert db.get_facebook_last_checked(group_good) == NOW


def test_fetch_facebook_posts_skips_when_disabled_or_no_urls(tmp_path: Path) -> None:
    called = False

    @contextmanager
    def failing_factory(_profile_dir: Path, _headless: bool) -> Any:
        nonlocal called
        called = True
        raise AssertionError("Playwright context should not be launched")
        yield

    disabled_cfg = Config(
        enable_facebook_watcher=False,
        facebook_group_urls=("https://www.facebook.com/groups/test",),
        facebook_profile_dir=tmp_path / "fb_profile",
    )
    assert fetch_facebook_posts(disabled_cfg, context_factory=failing_factory) == []
    assert called is False

    empty_cfg = Config(
        enable_facebook_watcher=True,
        facebook_group_urls=(),
        facebook_profile_dir=tmp_path / "fb_profile",
    )
    assert fetch_facebook_posts(empty_cfg, context_factory=failing_factory) == []
    assert called is False


def test_select_due_groups_prioritizes_never_checked_then_oldest_and_caps(
    tmp_path: Path,
) -> None:
    db = JobDatabase(tmp_path / "test.db")
    g_checked_mid = "https://www.facebook.com/groups/checked_mid"
    g_recent = "https://www.facebook.com/groups/recent"
    g_never_a = "https://www.facebook.com/groups/never_a"
    g_checked_oldest = "https://www.facebook.com/groups/checked_oldest"
    g_never_b = "https://www.facebook.com/groups/never_b"

    db.set_facebook_last_checked(g_checked_mid, NOW - (30 * 60.0))
    db.set_facebook_last_checked(g_recent, NOW - (5 * 60.0))
    db.set_facebook_last_checked(g_checked_oldest, NOW - (45 * 60.0))

    groups = (g_checked_mid, g_recent, g_never_a, g_checked_oldest, g_never_b)

    selected_all_due = select_due_groups(
        group_urls=groups,
        db=db,
        poll_interval_minutes=25,
        max_groups_per_cycle=10,
        now_utc=NOW,
    )
    assert selected_all_due == [g_never_a, g_never_b, g_checked_oldest, g_checked_mid]

    selected_capped = select_due_groups(
        group_urls=groups,
        db=db,
        poll_interval_minutes=25,
        max_groups_per_cycle=3,
        now_utc=NOW,
    )
    assert selected_capped == [g_never_a, g_never_b, g_checked_oldest]


def test_fetch_facebook_posts_enforces_max_groups_per_cycle_and_oldest_first_rotation(
    tmp_path: Path,
) -> None:
    db = JobDatabase(tmp_path / "test.db")
    g_checked_mid = "https://www.facebook.com/groups/checked_mid"
    g_recent = "https://www.facebook.com/groups/recent"
    g_never_a = "https://www.facebook.com/groups/never_a"
    g_checked_oldest = "https://www.facebook.com/groups/checked_oldest"
    g_never_b = "https://www.facebook.com/groups/never_b"

    db.set_facebook_last_checked(g_checked_mid, NOW - (30 * 60.0))
    db.set_facebook_last_checked(g_recent, NOW - (5 * 60.0))
    db.set_facebook_last_checked(g_checked_oldest, NOW - (45 * 60.0))

    groups = (g_checked_mid, g_recent, g_never_a, g_checked_oldest, g_never_b)
    behaviors = {
        build_chronological_group_url(url): FakeGroupBehavior(
            final_url=build_chronological_group_url(url),
            raw_posts=[
                {
                    "text": f"מחפש פרילנסר לפרויקט ב-{extract_group_slug(url)}",
                    "author": "Client",
                    "permalink": f"/groups/{extract_group_slug(url)}/posts/{idx + 100}/",
                }
            ],
        )
        for idx, url in enumerate(groups)
    }

    visited_per_run: list[list[str]] = []

    @contextmanager
    def tracking_factory(_profile_dir: Path, _headless: bool) -> Any:
        ctx = FakeReadOnlyContext(behaviors=behaviors)
        try:
            yield ctx
        finally:
            visited_per_run.append(list(ctx.visited_urls))
            ctx.close()

    config = Config(
        enable_facebook_watcher=True,
        facebook_group_urls=groups,
        facebook_profile_dir=tmp_path / "fb_profile",
        facebook_poll_interval_minutes=25,
        facebook_max_groups_per_cycle=2,
        facebook_headless=True,
    )

    # Cycle 1: scans the 2 never-checked groups first
    posts_run_1 = fetch_facebook_posts(
        config=config,
        db=db,
        now_utc=NOW,
        context_factory=tracking_factory,
        scroll_steps=0,
        scroll_pause_ms=0,
    )
    assert [post.source for post in posts_run_1] == ["fb:never_a", "fb:never_b"]
    assert visited_per_run[0] == [
        build_chronological_group_url(g_never_a),
        build_chronological_group_url(g_never_b),
    ]
    assert db.get_facebook_last_checked(g_never_a) == NOW
    assert db.get_facebook_last_checked(g_never_b) == NOW
    assert db.get_facebook_last_checked(g_checked_oldest) == NOW - (45 * 60.0)
    assert db.get_facebook_last_checked(g_checked_mid) == NOW - (30 * 60.0)

    # Cycle 2 (3 minutes later): scans the remaining 2 due groups in oldest-first order
    cycle_2_time = NOW + (3 * 60.0)
    posts_run_2 = fetch_facebook_posts(
        config=config,
        db=db,
        now_utc=cycle_2_time,
        context_factory=tracking_factory,
        scroll_steps=0,
        scroll_pause_ms=0,
    )
    assert [post.source for post in posts_run_2] == ["fb:checked_oldest", "fb:checked_mid"]
    assert visited_per_run[1] == [
        build_chronological_group_url(g_checked_oldest),
        build_chronological_group_url(g_checked_mid),
    ]
    assert db.get_facebook_last_checked(g_checked_oldest) == cycle_2_time
    assert db.get_facebook_last_checked(g_checked_mid) == cycle_2_time

    # Cycle 3 (6 minutes after cycle 1): all groups are fresh -> browser is not launched
    cycle_3_time = NOW + (6 * 60.0)
    posts_run_3 = fetch_facebook_posts(
        config=config,
        db=db,
        now_utc=cycle_3_time,
        context_factory=tracking_factory,
        scroll_steps=0,
        scroll_pause_ms=0,
    )
    assert posts_run_3 == []
    assert len(visited_per_run) == 2
