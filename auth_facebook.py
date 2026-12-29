"""One-time interactive Playwright login helper for the read-only Facebook Groups watcher.

Prerequisites (run once):
    uv run playwright install chromium

Run with:
    uv run python auth_facebook.py

This opens Chromium with a persistent user profile at FACEBOOK_PROFILE_DIR so you
can log in manually once, save session cookies locally, and allow non-interactive
read-only daemon / Task Scheduler runs without prompting for login.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from src.config import load_config

FACEBOOK_HOME_URL = "https://www.facebook.com/"
NAVIGATION_TIMEOUT_MS = 60_000


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for the Facebook authentication helper."""
    parser = argparse.ArgumentParser(
        prog="auth_facebook.py",
        description=(
            "Launch Chromium with a persistent profile so you can log into Facebook once "
            "and save the session for read-only group monitoring."
        ),
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional path to a .env configuration file.",
    )
    return parser.parse_args(argv)


def authenticate(profile_dir: Path) -> None:
    """Launch a headed persistent Chromium session on Facebook and wait for manual login."""
    resolved_dir = profile_dir.resolve()
    resolved_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(resolved_dir),
            headless=False,
        )
        try:
            if context.pages:
                page = context.pages[0]
            else:
                page = context.new_page()

            page.goto(
                FACEBOOK_HOME_URL,
                wait_until="domcontentloaded",
                timeout=NAVIGATION_TIMEOUT_MS,
            )
            print("Chromium opened at https://www.facebook.com/")
            print(f"Persistent profile directory: {resolved_dir}")
            print(
                "Please log in to Facebook (including any 2FA / checkpoint prompts) in the "
                "browser window."
            )
            try:
                input("Press Enter here once you are logged in to save the session and close...")
            except (EOFError, KeyboardInterrupt):
                print("\nClosing browser and saving profile state...")
        finally:
            context.close()

    print(f"Facebook browser session saved in: {resolved_dir}")


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for one-time Facebook browser session setup."""
    args = parse_args(argv)
    config = load_config(env_path=args.env_file)

    try:
        authenticate(profile_dir=config.facebook_profile_dir)
    except PlaywrightError as exc:
        print(
            f"Playwright error: {exc}\n"
            "If Chromium is not installed yet, run: uv run playwright install chromium",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
