# Architecture — `job-hunter`

`job-hunter` is a local Python 3.12+ automated daemon (managed with `uv`) that polls freelance and bounty boards (Reddit via the Arctic Shift API and optionally GitHub Issues), filters for fresh technical tasks, generates a Proof-of-Concept (POC) via the `agy` CLI, validates it inside an isolated Docker container, and delivers actionable alerts to Telegram.

Automation strictly stops at the Telegram notification (**human-in-the-loop**): no automated DMs, Reddit comments, or GitHub PRs are ever sent.

---

## 1. Directory Structure & Module Responsibilities

```text
job-hunter/
├── ARCHITECTURE.md          # System architecture reference (this document)
├── SPEC.md                  # Original technical specification
├── GEMINI.md                # Project coding standards and security guardrails
├── pyproject.toml           # Project metadata, dependencies, ruff & pytest config
├── uv.lock                  # Locked dependency graph for `uv`
├── Dockerfile.sandbox       # Isolated Python 3.12-slim Docker image for POC execution
├── .env.example             # Documented environment variable template
├── .env                     # Local runtime secrets & overrides (gitignored)
├── .gitignore               # Ignores venvs, caches, .env, SQLite DBs, *.session*, fb_profile/, jobs/, logs/
├── auth_telegram.py         # One-time interactive Telethon login helper for Telegram session setup
├── auth_facebook.py         # One-time interactive Playwright login helper for Facebook persistent profile
├── fb_profile/              # Local Playwright persistent Chromium profile for Facebook (gitignored)
├── job_hunter.db            # Runtime SQLite database in WAL mode (gitignored)
├── jobs/                    # Per-post isolated POC workspaces: jobs/<safe_post_id>/ (gitignored)
├── src/
│   ├── __init__.py          # Package marker
│   ├── config.py            # `.env` loading and validation into immutable `Config`
│   ├── watcher.py           # Source polling (Arctic Shift, whitelisted GitHub, Telegram, Facebook) & `JobPost`
│   ├── telegram_watcher.py  # Read-only Telethon monitor for public Telegram channels/groups
│   ├── facebook_watcher.py  # Read-only Playwright monitor for Facebook Groups (interval-gated)
│   ├── filter.py            # Exclusion (EN + Hebrew salaried), freshness, technical & creative/AI keywords, feasibility
│   ├── db.py                # SQLite schema, deduplication, job runs, `agy` quotas, Telegram cursors, Facebook state
│   ├── builder.py           # Prompt-hardened non-interactive `agy` CLI POC generator
│   ├── sandbox.py           # Resource-capped Docker runner and output file discovery
│   ├── notifier.py          # HTML-safe Telegram alerts, outreach drafts, and file attachments
│   └── main.py              # CLI entrypoint, poll-cycle orchestration, backoff, and signals
└── tests/
    ├── test_config.py       # Unit tests for config parsing and validation
    ├── test_watcher.py      # Unit tests for Arctic Shift & hardened GitHub fetching/parsing
    ├── test_telegram_watcher.py # Unit tests for read-only Telethon polling & cursor handling
    ├── test_facebook_watcher.py # Unit tests for read-only Playwright polling, interval gating & login walls
    ├── test_filter.py       # Unit tests for EN/Hebrew exclusions, keywords, disambiguation, feasibility
    ├── test_db.py           # Unit tests for SQLite tables, deduplication, and rolling quotas
    ├── test_builder.py      # Unit tests for XML escaping, command building, quotas, rate limits
    ├── test_sandbox.py      # Unit tests for Docker flags, output discovery, and timeout cleanup
    ├── test_notifier.py     # Unit tests for HTML escaping, outreach drafts, and Telegram HTTP
    └── test_main.py         # Unit tests for poll cycles, manual leads, dry-run, and backoff
```

### Python Module Responsibilities

| Module | Responsibility |
| --- | --- |
| `src/config.py` | Loads `.env` via `python-dotenv` (`override=False`), validates integers/floats/booleans/CSV lists, and returns a frozen `Config` dataclass. |
| `src/watcher.py` | Polls configured subreddits via the Arctic Shift API (`https://arctic-shift.photon-reddit.com/api/posts/search`, 24h `after` window, single retry on HTTP 422), optionally polls **strictly whitelisted** GitHub repos/orgs (`GITHUB_BOUNTY_WHITELIST`, pre-filtering PRs, closed/assigned issues, `>3` comments, open-PR links, suspicious binary/link/crypto content, and repos with `<200` stars or `>60` days inactive using per-cycle metadata caching), and delegates to `src/telegram_watcher.py` and `src/facebook_watcher.py` when enabled. |
| `src/telegram_watcher.py` | Strictly read-only Telethon monitor for configured public Telegram channels/groups. Fetches only new messages (`min_id=last_message_id`), normalizes them into `JobPost` (`telegram:<channel>:<id>`, `tg:<channel>`), updates `telegram_cursors`, and isolates `FloodWaitError`, `ChannelPrivateError`, and network errors per channel. |
| `auth_telegram.py` | Root one-time interactive CLI helper to authenticate Telethon and create the `.session` file at `TELEGRAM_SESSION_PATH` so daemon/Task Scheduler runs never prompt for stdin. |
| `src/facebook_watcher.py` | Strictly read-only Playwright monitor for configured Facebook Groups. Checks `facebook_state` against `FACEBOOK_POLL_INTERVAL_MINUTES` before launching Chromium, appends `?sorting_setting=CHRONOLOGICAL`, extracts top posts into `JobPost` (`fb:<id_or_hash>`, `fb:<group_slug>`), detects login walls/checkpoints cleanly without crashing, and isolates per-group timeouts/errors while updating `facebook_state`. |
| `auth_facebook.py` | Root one-time interactive Playwright helper (requires `uv run playwright install chromium` once) that launches headed Chromium with `FACEBOOK_PROFILE_DIR` on `https://www.facebook.com/` so the user can log in manually and save cookies locally. |
| `src/filter.py` | Evaluates each `JobPost` against: (1) title exclusion tags (`[For Hire]`, `[Offer]`, etc.), (2) spam regexes, (3) Hebrew full-time/salaried role exclusions (e.g., `משרה מלאה`, `שכיר`, `תנאים סוציאליים`, `הפרשות לפנסיה`), (4) valid UTC timestamp and strict `max_post_age_hours` freshness, (5) English and Hebrew technical/freelance and non-technical AI/creative lead keywords (with non-programming `"script"` disambiguation), and (6) POC feasibility signals (routing creative-only leads as manual leads with outreach drafts). |
| `src/db.py` | Wraps `sqlite3` (`JobDatabase`) with `PRAGMA foreign_keys = ON` and `PRAGMA journal_mode = WAL`. Manages `seen_posts`, `job_runs`, `agy_usage`, `telegram_cursors`, and `facebook_state` tables, post deduplication, Telegram cursors (`get_telegram_cursor`/`set_telegram_cursor`), Facebook group poll timestamps (`get_facebook_last_checked`/`set_facebook_last_checked`), and rolling 1h/24h `agy` quota enforcement. |
| `src/builder.py` | Enforces SQLite `agy` quotas before execution, creates sanitized workspaces under `jobs/<safe_post_id>/` (preventing path traversal), wraps post content in `<untrusted_post>` XML tags (escaping embedded tags and capping body at 12,000 chars), invokes `agy` non-interactively (`--mode accept-edits --disable-slash-commands --add-dir <workspace> --print=<prompt>`), detects quota/rate-limit errors via regex, records every attempt in `agy_usage`, and expects `poc.py`, `requirements.txt`, and `pitch.txt`. |
| `src/sandbox.py` | Builds the reusable `job-hunter-sandbox` Docker image from `Dockerfile.sandbox` (`python:3.12-slim` + `requests`, `httpx`, `beautifulsoup4`, `lxml`, `pandas`, `openpyxl`) and runs `poc.py` inside a constrained container (`--rm`, `--network=bridge`, `--memory=512m`, `--cpus=1`, `--pids-limit=128`, mounting only the job workspace at `/workspace`). Enforces timeout with `docker rm -f` cleanup and detects newly created/modified output files (`.csv`, `.json`, `.txt`, `.xlsx`, `.xml`, `.md`). |
| `src/notifier.py` | Formats HTML-escaped Telegram alerts and sends them via Bot API (`sendMessage` + `sendDocument` for output files `<= 1 MB`). Handles both full POC notifications (`send_telegram_notification`) and lightweight low-detail manual lead alerts (`send_manual_lead_notification`), generating ready-to-copy DM outreach drafts (`build_outreach_draft`) when no `pitch.txt` exists or for manual leads. |
| `src/main.py` | Provides the `job-hunter` / `python -m src.main` CLI (`--dry-run`, `--once`, `--build-sandbox`, `--env-file`, `--log-level`), orchestrates `run_poll_cycle`, tracks exponential rate-limit backoff (`BackoffTracker`), and manages the daemon loop with `SIGINT`/`SIGTERM` graceful shutdown. |

---

## 2. Environment Variables

All environment variables are loaded exclusively in `src/config.py` using `load_dotenv(..., override=False)` (existing OS environment variables take precedence over `.env`). Secret values are never hardcoded.

### Notification & Credentials

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | `str` (secret) | `""` | Telegram Bot API token. Required for live alerts; if empty, `notifier.py` returns an error without crashing. |
| `TELEGRAM_CHAT_ID` | `str` (secret) | `""` | Target Telegram chat ID. Required alongside `TELEGRAM_BOT_TOKEN`. |

### Reddit Source Configuration

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `SUBREDDITS` | `tuple[str, ...]` (CSV) | `forhire,slavelabour,webscraping,Jobs4Bitcoins` | Comma-separated list of subreddits polled via Arctic Shift API. Leading `r/` is stripped and duplicates are removed case-insensitively. Empty value falls back to defaults. *(There is no disable toggle for Reddit; it is always polled.)* |
| `REDDIT_USER_AGENT` | `str` | `windows:job-hunter:v0.1.0 (by /u/local_job_hunter)` | Sent as `User-Agent` header to Arctic Shift API and GitHub Search API. |
| `REDDIT_SESSION_COOKIE` | `str \| None` (secret) | `None` | Parsed into `Config.reddit_session_cookie` for legacy compatibility, but **currently unused** by `src/watcher.py` (which queries Arctic Shift directly via `httpx` rather than authenticated Reddit endpoints or `curl_cffi`). |

### GitHub Source Configuration & Toggle Flags

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `ENABLE_GITHUB_WATCHER` | `bool` | `True` if `GITHUB_TOKEN` is set, else `False` | Explicit toggle (`1/true/yes/on` or `0/false/no/off`, case-insensitive). When set to `false` (as in `.env.example`), GitHub polling is skipped even if `GITHUB_TOKEN` is present. |
| `GITHUB_BOUNTY_WHITELIST` | `tuple[str, ...]` (CSV) | `()` (`.env.example`: `Expensify/App,tenstorrent/tt-metal`) | Lowercased, deduplicated CSV of `owner/repo` or `org` names. Global GitHub search is disabled; if empty when `ENABLE_GITHUB_WATCHER=true`, a `WARNING` is logged and `[]` is returned. |
| `GITHUB_TOKEN` | `str \| None` (secret) | `None` | Optional Bearer token for GitHub Search & Repo APIs (`Authorization: Bearer <token>`). Also determines the default for `ENABLE_GITHUB_WATCHER` when that flag is unset. |
| `GITHUB_BOUNTY_LABELS` | `tuple[str, ...]` (CSV) | `bounty,algora,reward` | Labels joined into the GitHub issue search query (`label:...`). |
| `GITHUB_LANGUAGES` | `tuple[str, ...]` (CSV) | `Python,TypeScript,C++,Java` | Retained in `Config` for compatibility; whitelisted repo/org queries do not perform global language-wide scans. |

### Read-Only Telegram Source Configuration (Telethon)

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `ENABLE_TELEGRAM_WATCHER` | `bool` | `False` | Enables read-only polling of public Telegram channels/groups via `src/telegram_watcher.py`. |
| `TELEGRAM_API_ID` | `int \| None` (secret) | `None` | Positive integer Telegram API ID from `my.telegram.org`. Required when `ENABLE_TELEGRAM_WATCHER=true`. |
| `TELEGRAM_API_HASH` | `str \| None` (secret) | `None` | Telegram API hash from `my.telegram.org`. Required when `ENABLE_TELEGRAM_WATCHER=true`. |
| `TELEGRAM_CHANNELS` | `tuple[str, ...]` (CSV) | `()` | Public channel/group usernames (leading `@` stripped, deduplicated case-insensitively). |
| `TELEGRAM_SESSION_PATH` | `Path` | `telegram_watcher.session` | Path to the Telethon `.session` file created via `auth_telegram.py` (gitignored via `*.session`). |

### Read-Only Facebook Groups Configuration (Playwright)

*One-time browser setup:* run `uv run playwright install chromium`, then run `uv run python auth_facebook.py` to log in once and save the persistent profile.

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `ENABLE_FACEBOOK_WATCHER` | `bool` | `False` | Enables read-only polling of Facebook Groups via `src/facebook_watcher.py` when `FACEBOOK_GROUP_URLS` is non-empty. |
| `FACEBOOK_GROUP_URLS` | `tuple[str, ...]` (CSV) | `()` | Comma-separated Facebook group URLs (trailing slashes stripped, deduplicated case-insensitively). |
| `FACEBOOK_PROFILE_DIR` | `Path` | `fb_profile` | Directory for Playwright's persistent Chromium user data / session cookies (gitignored via `fb_profile/`). |
| `FACEBOOK_POLL_INTERVAL_MINUTES` | `int` (> 0) | `25` | Minimum minutes between checks per group (tracked in `facebook_state` so 3-minute `--once` runs skip groups not yet due). |
| `FACEBOOK_HEADLESS` | `bool` | `True` | Runs Playwright Chromium headless during automated polling (`false` for visible debugging). |

### Polling, Freshness, Quotas & Backoff

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `POLL_INTERVAL_SECONDS` | `int` (> 0) | `120` | Sleep duration between cycles in continuous daemon mode (unused when `--once` is passed). |
| `MAX_POST_AGE_HOURS` | `float` (> 0) | `2.0` | Maximum allowed age of a post (`now_utc - created_utc`) enforced by `filter.py`; also influences GitHub query lookback (`max(max_post_age_hours, 2.0)`). |
| `MAX_AGY_RUNS_PER_HOUR` | `int` (> 0) | `4` | Rolling 1-hour cap on `agy` invocations enforced via SQLite `agy_usage`. |
| `MAX_AGY_RUNS_PER_DAY` | `int` (> 0) | `24` | Rolling 24-hour cap on `agy` invocations enforced via SQLite `agy_usage`. |
| `BACKOFF_BASE_SECONDS` | `int` (> 0) | `60` | Initial exponential backoff delay after an `agy` rate-limit/quota error (`base * 2^(failures - 1)`). |
| `BACKOFF_MAX_SECONDS` | `int` (`>= BACKOFF_BASE_SECONDS`) | `3600` | Maximum cap for exponential backoff delay. |

### `agy` CLI, Storage & Docker Sandbox

| Variable | Type | Default | Notes / Behavior |
| --- | --- | --- | --- |
| `AGY_CLI_COMMAND` | `str` | `agy --mode accept-edits --disable-slash-commands --print-timeout 180s` | Command template parsed via `shlex.split(..., posix=False)`. `builder.py` guarantees `--mode accept-edits`, `--disable-slash-commands`, `--add-dir <workspace>`, and appends `--print=<prompt>`. |
| `AGY_TIMEOUT_SECONDS` | `int` (> 0) | `180` | Host `subprocess.run` timeout for `agy` execution. |
| `DB_PATH` | `Path` | `job_hunter.db` | Path to the SQLite database file (parent directories are created automatically). |
| `JOBS_DIR` | `Path` | `jobs` | Root directory for per-post POC workspaces (`jobs/<safe_post_id>/`). |
| `SANDBOX_IMAGE` | `str` | `job-hunter-sandbox` | Docker image name built from `Dockerfile.sandbox` and used by `docker run`. |
| `SANDBOX_TIMEOUT_SECONDS` | `int` (> 0) | `60` | Maximum container execution time before `docker rm -f` cleanup. |

---

## 3. SQLite Schema (`job_hunter.db`) & Deduplication Logic

`JobDatabase` (`src/db.py`) opens each connection with `timeout=30.0`, `PRAGMA foreign_keys = ON`, and `PRAGMA journal_mode = WAL` (verified active on `job_hunter.db`).

### Tables & Indexes

```sql
CREATE TABLE seen_posts (
    post_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    author TEXT NOT NULL,
    created_utc REAL NOT NULL,
    first_seen_utc REAL NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    feasible INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT NOT NULL,
    started_utc REAL NOT NULL,
    finished_utc REAL,
    build_status TEXT NOT NULL,
    sandbox_status TEXT,
    exit_code INTEGER,
    notified INTEGER NOT NULL DEFAULT 0,
    workspace_path TEXT NOT NULL,
    error_message TEXT,
    FOREIGN KEY (post_id) REFERENCES seen_posts(post_id)
);

CREATE TABLE agy_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT,
    invoked_utc REAL NOT NULL,
    success INTEGER NOT NULL,
    rate_limited INTEGER NOT NULL DEFAULT 0,
    duration_seconds REAL NOT NULL DEFAULT 0.0,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE telegram_cursors (
    channel TEXT PRIMARY KEY,
    last_message_id INTEGER NOT NULL,
    updated_utc REAL NOT NULL
);

CREATE TABLE facebook_state (
    group_url TEXT PRIMARY KEY,
    last_checked_utc REAL NOT NULL
);

CREATE INDEX idx_agy_usage_invoked_utc ON agy_usage(invoked_utc);
CREATE INDEX idx_job_runs_post_id ON job_runs(post_id);
```

*(SQLite also maintains its internal `sqlite_sequence(name, seq)` table due to `AUTOINCREMENT` on `job_runs` and `agy_usage`.)*

### Deduplication & State Lifecycle

1. **In-cycle deduplication (`src/watcher.py`):**
   - Subreddit names are normalized and deduplicated case-insensitively before querying.
   - `fetch_reddit_posts`, `fetch_github_bounties`, and `poll_all_sources` track `seen_ids: set[str]` on `JobPost.id` (`reddit:<submission_id>` or `github:<issue_id>`) so crossposts or multi-language GitHub matches appear at most once per cycle.
2. **Cross-cycle persistent deduplication (`src/db.py` & `src/main.py`):**
   - Before evaluating a post in live mode (`dry_run=False`), `run_poll_cycle` checks `db.is_post_seen(post.id)` (`SELECT 1 FROM seen_posts WHERE post_id = ?`) and skips previously seen IDs.
   - When recording a post, `db.record_seen_post(...)` executes `INSERT OR IGNORE INTO seen_posts (...)` and returns `cursor.rowcount > 0`. For accepted posts, `main.py` guards with `if not inserted: continue` so duplicate processing cannot proceed if already inserted.
3. **Post status transitions (`seen_posts.status`):**
   - Rejected by filter → `filtered_out`
   - Accepted, not feasible (low-detail lead) → `matched_not_feasible` → `notified` (stays `matched_not_feasible` if Telegram delivery fails)
   - Accepted, feasible → `building` → one of:
     - `rate_limited` (stops remaining builds in the current cycle and triggers backoff)
     - `build_failed` (continues to next post)
     - `notified` (Telegram alert succeeded after sandbox run)
     - `sandbox_passed` / `sandbox_failed` (sandbox completed, but Telegram alert failed)
   - *Note:* Once a `post_id` is inserted into `seen_posts` (in any status), subsequent cycles skip it. The only deferral case that leaves a post unseen is when `backoff.is_backing_off()` breaks out of the loop *before* `record_seen_post` is called.
4. **Quota accounting (`agy_usage`):**
   - `can_run_agy` counts rows where `invoked_utc >= now - 3600` (hourly) and `invoked_utc >= now - 86400` (daily) using `idx_agy_usage_invoked_utc`. Every executed/timed-out/failed `agy` subprocess call is logged.

---

## 4. Pipeline Data Structures & Flow

### Lead Dataclass (`src/watcher.py`)

Every lead source normalizes external payloads into the same immutable dataclass:

```python
@dataclass(frozen=True, slots=True)
class JobPost:
    id: str           # Globally unique ID: "reddit:<id>", "github:<issue_id>", "telegram:<channel>:<message_id>", or "fb:<id_or_hash>"
    source: str       # Origin label: "r/<subreddit>", "github:<owner>/<repo>", "tg:<channel>", or "fb:<group_slug>"
    title: str        # Trimmed post/issue title (or first non-empty line for Telegram/Facebook)
    body: str         # Trimmed selftext, issue body, or full Telegram/Facebook post text
    url: str          # Direct permalink, html_url, "https://t.me/<channel>/<message_id>", or Facebook post/group URL
    author: str       # Username/login/channel/name, defaulting to "[unknown]" when unavailable
    created_utc: float  # Strict UTC Unix timestamp in seconds
```

### Downstream Stage Dataclasses (all `frozen=True, slots=True`)

- **`FilterResult`** (`src/filter.py`): `accepted: bool`, `feasible: bool`, `reason: str`, `matched_keywords: tuple[str, ...]`, `feasibility_signals: tuple[str, ...]`
- **`BuildResult`** (`src/builder.py`): `success: bool`, `rate_limited: bool`, `workspace_dir: Path`, `poc_path: Path | None`, `requirements_path: Path | None`, `pitch_path: Path | None`, `stdout: str`, `stderr: str`, `exit_code: int`, `error: str | None = None`
- **`SandboxResult`** (`src/sandbox.py`): `success: bool`, `exit_code: int`, `stdout: str`, `stderr: str`, `timed_out: bool`, `output_files: tuple[Path, ...]`, `duration_seconds: float`, `error: str | None = None`
- **`NotificationResult`** (`src/notifier.py`): `message_sent: bool`, `documents_sent: tuple[Path, ...]`, `error: str | None = None`
- **`CycleSummary`** (`src/main.py`): `fetched: int`, `matched: int`, `feasible: int`, `built: int`, `notified: int`, `rate_limited: bool`

### End-to-End Pipeline Flow

```mermaid
flowchart TD
    W["watcher.poll_all_sources()<br/>(Arctic Shift + optional GitHub)"] -->|list of JobPost| D1{"db.is_post_seen(post.id)?"}
    D1 -->|Yes| SKIP["Skip post"]
    D1 -->|No| F["filter.evaluate_post(post)<br/>-> FilterResult"]
    F -->|accepted = False| DBF["db.record_seen_post(status='filtered_out')"]
    F -->|accepted = True, feasible = False| ML["db.record_seen_post(status='matched_not_feasible')<br/>notifier.send_manual_lead_notification(post, keywords)"]
    ML --> DBML["Update status -> 'notified'<br/>(or keep 'matched_not_feasible' on failure)"]
    F -->|accepted = True, feasible = True| BO{"Backoff active?"}
    BO -->|Yes| BREAK["Break cycle (defer post)"]
    BO -->|No| B["db.record_seen_post(status='building')<br/>builder.generate_poc(post, config, db)<br/>-> BuildResult"]
    B -->|rate_limited = True| RL["Record backoff, update DB 'rate_limited', break cycle"]
    B -->|success = False| BF["Update DB 'build_failed', continue"]
    B -->|success = True| S["sandbox.run_in_sandbox(workspace_dir)<br/>-> SandboxResult"]
    S --> N["notifier.send_telegram_notification(post, sandbox_result, workspace_dir, pitch_text, keywords)<br/>-> NotificationResult"]
    N --> DBDONE["Update seen_posts ('notified' or 'sandbox_*')<br/>and job_runs row"]
```

---

## 5. Task Scheduler Execution, Logging & Error Handling

### Windows Task Scheduler Invocation

The daemon is scheduled via Windows Task Scheduler under task `\JobHunter`:

| Setting | Configured Value |
| --- | --- |
| **Task Name / Path** | `\JobHunter` |
| **Action (Execute)** | `C:\Users\a6500\.local\bin\uv.exe` |
| **Arguments** | `run python -m src.main --once` |
| **Working Directory** | `D:\Projects\job-hunter` |
| **Trigger** | Time trigger (`MSFT_TaskTimeTrigger`), repeating every **3 minutes** (`PT3M`), indefinite duration |
| **Principal** | Local user (`S4U` logon type — runs whether logged in or not; `Limited` privileges) |
| **Multiple Instances** | `IgnoreNew` (prevents overlapping runs if a build/sandbox exceeds 3 minutes) |
| **Execution Time Limit** | `PT10M` (10 minutes) |
| **Power / Missed Runs** | `DisallowStartIfOnBatteries = False`, `StartWhenAvailable = True` |

**Important operational detail of `--once`:**
- Each Task Scheduler trigger executes a single `run_poll_cycle` and exits with status `0`.
- `seen_posts` deduplication and rolling hourly/daily `agy` caps (`agy_usage`) **persist across scheduled runs** in `job_hunter.db`.
- `BackoffTracker` in `src/main.py` is **in-memory only**, so its exponential backoff timer applies across cycles only when running continuously (without `--once`); under Task Scheduler `--once`, quota persistence is enforced by SQLite `agy_usage` and the 3-minute trigger cadence.

### Logging Conventions

- Configured once in `src/main.py:main()` via standard library `logging.basicConfig`:
  - **Format:** `%(asctime)s %(levelname)s [%(name)s] %(message)s`
  - **Output stream:** `stderr` (default `StreamHandler`; no log file handler is configured inside Python).
  - **Verbosity:** Defaults to `INFO`; configurable via `--log-level DEBUG|INFO|WARNING|ERROR`.
- Module loggers use `logging.getLogger(__name__)` (`src.watcher`, `src.builder`, `src.sandbox`, `src.notifier`), while `src/main.py` uses `logging.getLogger("job_hunter")`.

### Error-Handling Conventions

- **Fail-fast configuration (`src/config.py`):** Invalid environment variable types, non-positive limits, or `BACKOFF_MAX_SECONDS < BACKOFF_BASE_SECONDS` raise `ValueError` at startup.
- **Resilient source polling (`src/watcher.py`):** Network errors (`httpx.HTTPError`), JSON decode errors (`ValueError`), and non-200 HTTP responses are logged at `WARNING` and yield `[]` (or skip/stop remaining queries on GitHub HTTP `403`/`429`) so one source failure does not abort the cycle. Arctic Shift HTTP `422` responses are retried once after `1.5s`. Malformed records or invalid `created_utc` values are silently dropped (with `DEBUG` logging).
- **Structured failure results (`builder.py`, `sandbox.py`, `notifier.py`):** Subprocess failures (`TimeoutExpired`, `FileNotFoundError`), quota rejections, non-zero exit codes, and Telegram HTTP/attachment errors are caught and returned in frozen result dataclasses (`BuildResult`, `SandboxResult`, `NotificationResult`) with `success`/`message_sent = False` and a populated `error` string, rather than propagating unhandled exceptions.
- **Container cleanup (`src/sandbox.py`):** On sandbox timeout, `_force_remove_container` invokes `docker rm -f <container_name>` to prevent orphaned containers.
- **Transactional SQLite (`src/db.py`):** `_connect()` commits on clean exit, executes `conn.rollback()` on any exception, and always closes the connection in `finally`.
- **Top-level daemon resilience & shutdown (`src/main.py`):** `run_daemon` wraps each `run_poll_cycle` in `try/except Exception` with `LOGGER.exception(...)` so unexpected errors do not kill the loop. `SIGINT` and `SIGTERM` handlers set a `threading.Event` (`stop_event`) to interrupt sleeps and exit cleanly.
