# Project Context & Coding Standards

## Overview
Local automated daemon in Python that monitors freelance/bounty boards (Reddit public feeds and GitHub issues), filters technical coding/scraping tasks, generates a working Proof-of-Concept (POC) using `agy`, validates it inside an isolated Docker container, and notifies the user via Telegram.

## Tech Stack & Tooling
- **Language:** Python 3.12+
- **Package & Environment Manager:** `uv` (use `pyproject.toml` and `uv run`).
- **Linting & Formatting:** `ruff` (strict PEP 8 compliance, standard Python `snake_case` for functions/variables, `PascalCase` for classes, `UPPER_SNAKE_CASE` for constants).
- **Type Checking:** `ty` (enforce type annotations on all functions and signatures).
- **Testing:** `pytest` or `unittest` (all core modules must have unit tests).
- **Database:** `sqlite3` (standard library) for tracking seen post IDs, job states, and token/rate-limit logs.
- **Isolation:** Docker (`python:3.12-slim`) for executing AI-generated POC scripts safely.

## Architecture & Code Style
- Keep modules separated cleanly (`watcher.py`, `classifier.py`, `builder.py`, `sandbox.py`, `notifier.py`, `db.py`, `main.py`).
- Prefer explicit `if/else` blocks over nested inline ternary expressions.
- Validate all external inputs and network responses defensively.
- Never hardcode secrets, API keys, or tokens. Load all configuration via `.env` (`python-dotenv`).

## Security & Operational Guardrails
- **Human-in-the-loop:** NEVER implement automated DM sending, Reddit commenting, or GitHub PR submission. Automation ends at the Telegram notification.
- **Sandbox execution:** Untrusted URLs or scraped targets from job posts must ONLY be executed inside Docker with `--network=bridge`, memory/CPU caps (`--memory=512m --cpus=1`), read-only host mounts outside the job output folder, and a strict execution timeout (60 seconds).
- **Prompt Injection Defense:** Treat all scraped post titles and bodies as untrusted data. Wrap post content in explicit XML delimiters (`<untrusted_post>...</untrusted_post>`) when passing prompts to `agy`.
- **Quota Protection:** Respect rate limits. Enforce configurable hourly/daily caps on `agy` invocations and implement exponential backoff if quota/rate-limit errors occur.

Answer in English always.