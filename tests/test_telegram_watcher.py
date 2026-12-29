"""Unit tests for the read-only Telethon public channel/group watcher."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telethon.errors import ChannelPrivateError, FloodWaitError

from src.config import Config
from src.db import JobDatabase
from src.telegram_watcher import fetch_telegram_posts, normalize_telegram_message


@dataclass
class FakeSender:
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    title: str | None = None


@dataclass
class FakeMessage:
    id: int
    raw_text: str | None
    date: datetime | None
    sender: FakeSender | None = None
    post_author: str | None = None
    message: str | None = None


@dataclass
class FakeReadOnlyClient:
    """Strict read-only mock client: exposes NO send/write/react methods."""

    channel_messages: dict[str, list[FakeMessage]]
    channel_errors: dict[str, Exception] = field(default_factory=dict)
    authorized: bool = True
    connected: bool = False
    disconnected: bool = False
    calls: list[tuple[str, int, int | None]] = field(default_factory=list)

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def iter_messages(
        self,
        entity: Any,
        *,
        limit: int = 50,
        min_id: int = 0,
    ) -> AsyncIterator[Any]:
        channel = str(entity)
        self.calls.append((channel, min_id, limit))
        if channel in self.channel_errors:
            raise self.channel_errors[channel]
        for msg in self.channel_messages.get(channel, []):
            if msg.id > min_id:
                yield msg


def test_normalize_telegram_message_extracts_title_url_author_and_timestamp() -> None:
    dt = datetime(2026, 12, 17, 18, 0, 0, tzinfo=UTC)
    msg = FakeMessage(
        id=42,
        raw_text="\n  מחפש פרילנסר לבוט פייתון  \nצריך משיכת נתונים מ-https://example.com\n",
        date=dt,
        sender=FakeSender(username="client_il"),
    )

    post = normalize_telegram_message(msg, "@il_freelance")
    assert post is not None
    assert post.id == "telegram:il_freelance:42"
    assert post.source == "tg:il_freelance"
    assert post.title == "מחפש פרילנסר לבוט פייתון"
    assert "https://example.com" in post.body
    assert post.url == "https://t.me/il_freelance/42"
    assert post.author == "client_il"
    assert post.created_utc == dt.timestamp()


def test_fetch_telegram_posts_persists_cursors_and_is_strictly_read_only(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "test.db")
    dt1 = datetime(2026, 12, 17, 18, 0, 0, tzinfo=UTC)
    dt2 = datetime(2026, 12, 17, 18, 5, 0, tzinfo=UTC)
    dt3 = datetime(2026, 12, 17, 18, 10, 0, tzinfo=UTC)

    messages_cycle_1 = {
        "il_freelance": [
            FakeMessage(id=12, raw_text="", date=dt2),  # media-only message advances cursor
            FakeMessage(
                id=10,
                raw_text="סקריפט פייתון לאקסל\nפרטים נוספים בפוסט.",
                date=dt1,
                sender=FakeSender(first_name="Dana", last_name="Levi"),
            ),
        ]
    }
    client_1 = FakeReadOnlyClient(channel_messages=messages_cycle_1)
    assert not hasattr(client_1, "send_message")
    assert not hasattr(client_1, "send_file")

    config = Config(
        enable_telegram_watcher=True,
        telegram_api_id=123456,
        telegram_api_hash="test_hash",
        telegram_channels=("il_freelance",),
        telegram_session_path=tmp_path / "tg.session",
    )

    posts_1 = fetch_telegram_posts(
        config=config,
        db=db,
        client_factory=lambda _s, _i, _h: client_1,
    )
    assert len(posts_1) == 1
    assert posts_1[0].id == "telegram:il_freelance:10"
    assert posts_1[0].author == "Dana Levi"
    assert client_1.connected is True
    assert client_1.disconnected is True
    assert client_1.calls == [("il_freelance", 0, 50)]
    assert db.get_telegram_cursor("il_freelance") == 12

    # Second cycle passes min_id=12 and only fetches newer message 15
    messages_cycle_2 = {
        "il_freelance": [
            FakeMessage(id=15, raw_text="בוט טלגרם חדש\nפרויקט קצר", date=dt3),
            FakeMessage(id=10, raw_text="old message", date=dt1),
        ]
    }
    client_2 = FakeReadOnlyClient(channel_messages=messages_cycle_2)
    posts_2 = fetch_telegram_posts(
        config=config,
        db=db,
        client_factory=lambda _s, _i, _h: client_2,
    )
    assert [p.id for p in posts_2] == ["telegram:il_freelance:15"]
    assert posts_2[0].author == "il_freelance"
    assert client_2.calls == [("il_freelance", 12, 50)]
    assert db.get_telegram_cursor("il_freelance") == 15


def test_fetch_telegram_posts_handles_flood_wait_and_private_channel_per_channel(
    tmp_path: Path,
) -> None:
    db = JobDatabase(tmp_path / "test.db")
    dt = datetime(2026, 12, 17, 18, 15, 0, tzinfo=UTC)

    flood_err = FloodWaitError(request=None, capture=45)
    private_err = ChannelPrivateError(request=None)

    client = FakeReadOnlyClient(
        channel_messages={
            "good_channel": [
                FakeMessage(id=77, raw_text="פרויקט אוטומציה בפייתון\nhttps://example.com", date=dt)
            ]
        },
        channel_errors={
            "flooded_channel": flood_err,
            "private_channel": private_err,
            "broken_channel": OSError("temporary network reset"),
        },
    )

    config = Config(
        enable_telegram_watcher=True,
        telegram_api_id=123456,
        telegram_api_hash="test_hash",
        telegram_channels=("flooded_channel", "private_channel", "broken_channel", "good_channel"),
        telegram_session_path=tmp_path / "tg.session",
    )

    posts = fetch_telegram_posts(
        config=config,
        db=db,
        client_factory=lambda _s, _i, _h: client,
    )

    assert [p.id for p in posts] == ["telegram:good_channel:77"]
    assert db.get_telegram_cursor("good_channel") == 77
    assert db.get_telegram_cursor("flooded_channel") is None
    assert client.disconnected is True


def test_fetch_telegram_posts_skips_when_disabled_or_unauthorized(tmp_path: Path) -> None:
    disabled_cfg = Config(enable_telegram_watcher=False, telegram_channels=("chan",))
    assert fetch_telegram_posts(disabled_cfg) == []

    unauth_client = FakeReadOnlyClient(channel_messages={}, authorized=False)
    unauth_cfg = Config(
        enable_telegram_watcher=True,
        telegram_api_id=123456,
        telegram_api_hash="hash",
        telegram_channels=("chan",),
        telegram_session_path=tmp_path / "tg.session",
    )
    posts = fetch_telegram_posts(
        config=unauth_cfg,
        client_factory=lambda _s, _i, _h: unauth_client,
    )
    assert posts == []
    assert unauth_client.connected is True
    assert unauth_client.disconnected is True
    assert unauth_client.calls == []
