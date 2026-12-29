"""One-time interactive Telethon authentication helper for the read-only Telegram watcher.

Run with:
    uv run python auth_telegram.py

This creates the session file at TELEGRAM_SESSION_PATH so the non-interactive
daemon / Task Scheduler runs can connect read-only without prompting for login.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import sys
from collections.abc import Sequence
from pathlib import Path

from telethon import TelegramClient

from src.config import load_config


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the Telegram authentication helper."""
    parser = argparse.ArgumentParser(
        prog="auth_telegram.py",
        description="Authenticate Telethon once and save the session file for read-only polling.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to a .env configuration file.",
    )
    return parser.parse_args(argv)


async def authenticate(session_path: Path, api_id: int, api_hash: str) -> None:
    """Run interactive Telethon login and persist the session file."""
    session_path.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(session_path), api_id, api_hash)
    try:
        start_result = client.start()
        if inspect.isawaitable(start_result):
            await start_result
        me = await client.get_me()
        username = getattr(me, "username", None)
        user_id = getattr(me, "id", None)
        if username:
            print(f"Authenticated Telegram session for @{username} (id={user_id}).")
        else:
            print(f"Authenticated Telegram session (id={user_id}).")
        print(f"Session saved at: {session_path.resolve()}")
    finally:
        await client.disconnect()


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for one-time Telegram session setup."""
    args = parse_args(argv)
    config = load_config(env_path=args.env_file)

    if config.telegram_api_id is None or not config.telegram_api_hash:
        print(
            "Error: TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env or environment.",
            file=sys.stderr,
        )
        return 1

    asyncio.run(
        authenticate(
            session_path=config.telegram_session_path,
            api_id=config.telegram_api_id,
            api_hash=config.telegram_api_hash,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
