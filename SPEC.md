# Technical Specification: Freelance & Bounty POC Daemon

## 1. Goal
Build a resilient, low-resource background daemon in Python for Windows/WSL that detects fresh technical micro-jobs (web scraping, Python scripting, data processing, bug fixes), builds and verifies a minimal working POC using `agy` inside Docker, and sends an actionable alert with sample output and a draft pitch to Telegram.

## 2. Directory Structure
```text
job-hunter/
├── GEMINI.md
├── SPEC.md
├── pyproject.toml
├── .env.example
├── .gitignore
├── Dockerfile.sandbox
├── src/
│   ├── __init__.py
│   ├── config.py        # Env variables, subreddit list, keywords, rate limits
│   ├── db.py            # SQLite schema & CRUD for seen posts and job runs
│   ├── watcher.py       # Fetch & parse Reddit JSON/RSS feeds and GitHub bounties
│   ├── filter.py        # Rule-based + lightweight relevance filtering
│   ├── builder.py       # Invokes `agy` CLI non-interactively to generate POC + pitch
│   ├── sandbox.py       # Runs generated POC inside Docker with strict limits
│   ├── notifier.py      # Formats and sends Telegram messages + sample files
│   └── main.py          # Main polling loop, graceful shutdown, backoff handling
└── tests/
    ├── test_filter.py
    ├── test_db.py
    └── test_watcher.py
```

## 3. Detailed Component Requirements

### A. `config.py` & `.env.example`
Support the following environment variables:
- `TELEGRAM_BOT_TOKEN`: Telegram bot token from BotFather.
- `TELEGRAM_CHAT_ID`: User's personal chat ID.
- `POLL_INTERVAL_SECONDS`: Default `120`.
- `MAX_AGY_RUNS_PER_HOUR`: Default `4` (protects Google AI Pro quota).
- `AGY_CLI_COMMAND`: Configurable CLI command template (default `agy`, inspect `agy --help` during setup to wire exact non-interactive/headless flag).
- `SUBREDDITS`: Default `forhire,slavelabour,webscraping,Jobs4Bitcoins`.
- `GITHUB_TOKEN`: Optional, for querying GitHub issues with bounty labels (`bounty`, `algora`, `reward`).

### B. `watcher.py`
- Poll Reddit subreddits using public JSON endpoints (`https://www.reddit.com/r/{sub}/new.json?limit=25`) with a custom descriptive `User-Agent` header to avoid HTTP 429 blocks.
- Optionally query GitHub Search API for recently created open issues with bounty labels in Python/TypeScript/C++/Java repositories.
- Normalize each item into a dataclass `JobPost(id, source, title, body, url, author, created_utc)`.

### C. `filter.py`
- **Exclusion rules:** Reject posts tagged `[For Hire]`, `[Offer]`, or containing hiring-unrelated spam. Reject posts older than 2 hours on initial run.
- **Inclusion rules:** Require at least one technical keyword (`python`, `scrape`, `scraping`, `scraper`, `script`, `automation`, `automate`, `api`, `bot`, `csv`, `excel`, `json`, `sql`, `sqlite`, `postgres`, `bug`, `fix`, `c++`, `java`).
- **Feasibility check:** Flag whether the post contains concrete details (a target URL, sample data format, or clear input/output description) suitable for an automated POC.

### D. `builder.py`
- Create an isolated workspace directory `jobs/{post_id}/`.
- Check hourly quota counter in SQLite before running.
- Invoke `agy` via `subprocess.run(..., timeout=180)` with a structured prompt instructing `agy` to create inside `jobs/{post_id}/`:
  1. `poc.py`: Clean, minimal working script demonstrating the core requirement (e.g., fetching and parsing the first 5 records if a URL is provided, or solving the described logic).
  2. `requirements.txt`: Any third-party libraries needed (`requests`, `beautifulsoup4`, `httpx`, etc.).
  3. `pitch.txt`: A concise, natural, non-robotic 3-4 sentence DM pitch explaining what was tested and summarizing the sample output, without revealing full source code.
- Detect rate-limit/quota messages in `agy` stdout/stderr and pause processing with exponential backoff instead of crashing.

### E. `sandbox.py`
- Build a reusable Docker image (`job-hunter-sandbox`) from `Dockerfile.sandbox` (Python 3.12-slim + common scraping/data libraries: `requests`, `httpx`, `beautifulsoup4`, `lxml`, `pandas`, `openpyxl`).
- Run `poc.py` inside the container mounting only `jobs/{post_id}/` as `/workspace`:
  `docker run --rm --memory=512m --cpus=1 -v <abs_job_dir>:/workspace -w /workspace job-hunter-sandbox python poc.py`
- Capture stdout, stderr, exit code, and any generated output file (e.g., `.csv`, `.json`, `.txt`), enforcing a 60-second timeout.

### F. `notifier.py`
- Send a clean Telegram message via `https://api.telegram.org/bot{token}/sendMessage` containing:
  - Source subreddit/repo and post title
  - Direct link to the post
  - Sandbox execution status (`SUCCESS` / `FAILED`) and truncated output preview (max 800 chars)
  - Local path to `jobs/{post_id}/`
  - Ready-to-copy `pitch.txt`
- If `poc.py` generated a small sample output file (under 1 MB), attach it via `sendDocument`.

## 4. Setup & Verification Steps for Agent
1. Check `agy --help` to verify exact non-interactive execution flags and configure `builder.py` accordingly.
2. Initialize project with `uv`, install dependencies, and write all modules.
3. Build `Dockerfile.sandbox` and verify Docker execution works.
4. Run `ruff check .`, `ty check`, and `pytest` until all checks pass with zero errors.
5. Provide a dry-run CLI flag (`uv run python -m src.main --dry-run`) that fetches live posts, runs the filter, and prints matched jobs without invoking `agy` or Telegram.