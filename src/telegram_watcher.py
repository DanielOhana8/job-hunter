"""Read-only Telegram public channel/group monitor powered by Telethon.

SECURITY GUARDRAIL: This module is strictly read-only. It NEVER sends messages,
comments, replies, or reactions through the user's Telegram account.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from telethon import TelegramClient
from telethon.errors import ChannelPrivateError, FloodWaitError, RPCError

from src.config import Config
from src.db import JobDatabase
from src.watcher import JobPost

LOGGER = logging.getLogger(__name__)

DEFAULT_TELEGRAM_FETCH_LIMIT = 50


class ReadOnlyTelegramClient(Protocol):
    """Minimal read-only subset of Telethon's TelegramClient used by this module."""

    async def connect(self) -> None: ...

    async def disconnect(self) -> Any: ...

    async def is_user_authorized(self) -> bool: ...

    def iter_messages(
        self,
        entity: Any,
        *,
        limit: int = ...,
        min_id: int = 0,
    ) -> AsyncIterator[Any]: ...


ClientFactory = Callable[[str, int, str], ReadOnlyTelegramClient]


def _default_client_factory(
    session_path: str,
    api_id: int,
    api_hash: str,
) -> ReadOnlyTelegramClient:
    return TelegramClient(session_path, api_id, api_hash)


def _clean_channel_username(raw: str) -> str:
    return raw.strip().lstrip("@").strip("/")


def _extract_message_text(message: Any) -> str:
    raw_text = getattr(message, "raw_text", None)
    if isinstance(raw_text, str) and raw_text.strip():
        return raw_text.strip()
    fallback_text = getattr(message, "message", None)
    if isinstance(fallback_text, str) and fallback_text.strip():
        return fallback_text.strip()
    return ""


def _extract_title(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _extract_author(message: Any, channel: str) -> str:
    post_author = getattr(message, "post_author", None)
    if isinstance(post_author, str) and post_author.strip():
        return post_author.strip()

    sender = getattr(message, "sender", None)
    if sender is not None:
        username = getattr(sender, "username", None)
        if isinstance(username, str) and username.strip():
            return username.strip()

        first_name = getattr(sender, "first_name", None)
        last_name = getattr(sender, "last_name", None)
        name_parts = [
            part.strip()
            for part in (first_name, last_name)
            if isinstance(part, str) and part.strip()
        ]
        if name_parts:
            return " ".join(name_parts)

        sender_title = getattr(sender, "title", None)
        if isinstance(sender_title, str) and sender_title.strip():
            return sender_title.strip()

    return channel


def _parse_message_timestamp(raw_date: Any) -> float | None:
    if not isinstance(raw_date, datetime):
        return None
    if raw_date.tzinfo is None:
        dt_utc = raw_date.replace(tzinfo=UTC)
    else:
        dt_utc = raw_date.astimezone(UTC)
    ts = dt_utc.timestamp()
    if ts <= 0:
        return None
    return ts


def normalize_telegram_message(message: Any, channel: str) -> JobPost | None:
    """Normalize a single Telethon message into a JobPost, or return None if unusable."""
    clean_channel = _clean_channel_username(channel)
    if not clean_channel:
        return None

    raw_id = getattr(message, "id", None)
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        return None

    body = _extract_message_text(message)
    if not body:
        return None

    title = _extract_title(body)
    if not title:
        return None

    created_utc = _parse_message_timestamp(getattr(message, "date", None))
    if created_utc is None:
        LOGGER.debug(
            "Discarding Telegram message %s:%d due to missing or invalid date",
            clean_channel,
            raw_id,
        )
        return None

    author = _extract_author(message, clean_channel)
    return JobPost(
        id=f"telegram:{clean_channel}:{raw_id}",
        source=f"tg:{clean_channel}",
        title=title,
        body=body,
        url=f"https://t.me/{clean_channel}/{raw_id}",
        author=author,
        created_utc=created_utc,
    )


async def _fetch_telegram_posts_async(
    config: Config,
    db: JobDatabase | None = None,
    limit: int = DEFAULT_TELEGRAM_FETCH_LIMIT,
    client_factory: ClientFactory = _default_client_factory,
) -> list[JobPost]:
    if not config.enable_telegram_watcher:
        return []

    if not config.telegram_channels:
        LOGGER.warning("ENABLE_TELEGRAM_WATCHER is true but TELEGRAM_CHANNELS is empty")
        return []

    if config.telegram_api_id is None or not config.telegram_api_hash:
        LOGGER.warning(
            "ENABLE_TELEGRAM_WATCHER is true but TELEGRAM_API_ID or TELEGRAM_API_HASH is missing"
        )
        return []

    client = client_factory(
        str(config.telegram_session_path),
        config.telegram_api_id,
        config.telegram_api_hash,
    )

    collected: list[JobPost] = []
    seen_ids: set[str] = set()
    try:
        await client.connect()
        authorized = await client.is_user_authorized()
        if not authorized:
            LOGGER.warning(
                "Telegram session %s is not authorized. "
                "Run `uv run python auth_telegram.py` first.",
                config.telegram_session_path,
            )
            return []

        for raw_channel in config.telegram_channels:
            channel = _clean_channel_username(raw_channel)
            if not channel:
                continue

            last_cursor = db.get_telegram_cursor(channel) if db is not None else None
            min_id = last_cursor if last_cursor is not None else 0
            max_seen_id = min_id

            try:
                async for message in client.iter_messages(
                    channel,
                    limit=max(1, limit),
                    min_id=min_id,
                ):
                    msg_id = getattr(message, "id", None)
                    if isinstance(msg_id, int) and not isinstance(msg_id, bool):
                        if msg_id <= min_id:
                            continue
                        if msg_id > max_seen_id:
                            max_seen_id = msg_id

                    post = normalize_telegram_message(message, channel)
                    if post is not None and post.id not in seen_ids:
                        seen_ids.add(post.id)
                        collected.append(post)
            except FloodWaitError as exc:
                wait_seconds = getattr(exc, "seconds", "unknown")
                LOGGER.warning(
                    "Telegram FloodWaitError on channel %s (%ss); skipping channel this cycle",
                    channel,
                    wait_seconds,
                )
                continue
            except ChannelPrivateError:
                LOGGER.warning(
                    "Telegram channel %s is private or inaccessible; skipping",
                    channel,
                )
                continue
            except (RPCError, OSError, TimeoutError, ValueError) as exc:
                LOGGER.warning("Failed to fetch Telegram channel %s: %s", channel, exc)
                continue
            except Exception as exc:
                LOGGER.warning("Unexpected error fetching Telegram channel %s: %s", channel, exc)
                continue

            if db is not None and max_seen_id > min_id:
                db.set_telegram_cursor(channel, max_seen_id)
    except (RPCError, OSError, TimeoutError) as exc:
        LOGGER.warning("Telegram watcher connection failed: %s", exc)
        return collected
    finally:
        try:
            await client.disconnect()
        except Exception as exc:
            LOGGER.debug("Error disconnecting Telegram client: %s", exc)

    return collected


def fetch_telegram_posts(
    config: Config,
    db: JobDatabase | None = None,
    limit: int = DEFAULT_TELEGRAM_FETCH_LIMIT,
    client_factory: ClientFactory = _default_client_factory,
) -> list[JobPost]:
    """Synchronously fetch new messages from configured public Telegram channels (read-only)."""
    if not config.enable_telegram_watcher:
        return []
    return asyncio.run(
        _fetch_telegram_posts_async(
            config=config,
            db=db,
            limit=limit,
            client_factory=client_factory,
        )
    )
