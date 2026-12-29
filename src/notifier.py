"""Telegram notification formatting and delivery (human-in-the-loop endpoint)."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from src.config import Config
from src.db import JobDatabase
from src.sandbox import SandboxResult
from src.watcher import JobPost

LOGGER = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
MANUAL_LEAD_TAG = "[Manual Lead - No Auto-POC]"
MAX_OUTPUT_PREVIEW_CHARS = 800
MAX_PITCH_PREVIEW_CHARS = 1000
MAX_OUTREACH_DRAFT_CHARS = 900
MAX_LEAD_BODY_PREVIEW_CHARS = 600
MAX_TELEGRAM_MESSAGE_CHARS = 4096
MAX_ATTACHMENT_BYTES = 1_048_576
MAX_CALLBACK_DATA_BYTES = 64
DEFAULT_NOTIFY_TIMEOUT_SECONDS = 20.0
FEEDBACK_CALLBACK_PREFIX = "fb:"
TELEGRAM_UPDATE_OFFSET_KEY = "telegram_update_offset"
IGNORED_AUTHOR_NAMES: frozenset[str] = frozenset({"[unknown]", "[deleted]", "[removed]"})
OUTREACH_TITLE_PREFIX_PATTERN = re.compile(
    r"^(?:\[(?:hiring|task|bounty|job)\]\s*|\((?:hiring|task|bounty|job)\)\s*)+",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class NotificationResult:
    """Result of sending a Telegram alert and any sample output files."""

    message_sent: bool
    documents_sent: tuple[Path, ...]
    error: str | None = None


@dataclass(frozen=True, slots=True)
class FeedbackSyncResult:
    """Result summary for syncing Telegram inline keyboard feedback callbacks."""

    updates_fetched: int
    feedback_saved: int
    next_offset: int | None = None
    error: str | None = None


def build_feedback_callback_data(feedback: str, post_id: str) -> str:
    """Build Telegram inline callback_data within the 64-byte UTF-8 limit."""
    normalized = feedback.strip().lower()
    if normalized not in ("good", "bad"):
        raise ValueError(f"Unsupported feedback value: {feedback!r}")

    # Check against the longest prefix ("fb:good:") so both buttons stay consistent.
    longest_candidate = f"{FEEDBACK_CALLBACK_PREFIX}good:{post_id}"
    if len(longest_candidate.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES:
        return f"{FEEDBACK_CALLBACK_PREFIX}{normalized}:{post_id}"

    digest = hashlib.sha256(post_id.encode("utf-8")).hexdigest()[:24]
    return f"{FEEDBACK_CALLBACK_PREFIX}{normalized}:h:{digest}"


def parse_feedback_callback_data(callback_data: str) -> tuple[str, str] | None:
    """Parse 'fb:<good|bad>:<post_id>' callback data into (feedback, post_id)."""
    if not callback_data.startswith(FEEDBACK_CALLBACK_PREFIX):
        return None
    parts = callback_data.split(":", 2)
    if len(parts) != 3:
        return None
    feedback = parts[1].strip().lower()
    post_id = parts[2].strip()
    if feedback not in ("good", "bad") or not post_id:
        return None
    return (feedback, post_id)


def build_feedback_reply_markup(
    post_id: str,
    selected_feedback: str | None = None,
) -> dict[str, object]:
    """Build a Telegram InlineKeyboardMarkup payload for lead feedback buttons."""
    if selected_feedback == "good":
        good_label = "Good ✓"
        bad_label = "Not relevant"
    elif selected_feedback == "bad":
        good_label = "Good"
        bad_label = "Not relevant ✓"
    else:
        good_label = "Good"
        bad_label = "Not relevant"

    return {
        "inline_keyboard": [
            [
                {
                    "text": good_label,
                    "callback_data": build_feedback_callback_data("good", post_id),
                },
                {
                    "text": bad_label,
                    "callback_data": build_feedback_callback_data("bad", post_id),
                },
            ]
        ]
    }


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return f"{cleaned[: max_chars - 3]}..."


def _build_output_preview(sandbox_result: SandboxResult) -> str:
    if sandbox_result.stdout.strip():
        raw_preview = sandbox_result.stdout.strip()
    elif sandbox_result.stderr.strip():
        raw_preview = f"[stderr]\n{sandbox_result.stderr.strip()}"
    elif sandbox_result.error:
        raw_preview = sandbox_result.error
    else:
        raw_preview = "(no output captured)"
    return _truncate_text(raw_preview, MAX_OUTPUT_PREVIEW_CHARS)


def _clean_title_for_outreach(title: str, max_chars: int = 120) -> str:
    collapsed = " ".join(title.split())
    stripped = OUTREACH_TITLE_PREFIX_PATTERN.sub("", collapsed).strip()
    if stripped:
        final_title = stripped
    else:
        final_title = collapsed
    return _truncate_text(final_title, max_chars)


def _format_greeting(post: JobPost) -> str:
    author = " ".join(post.author.split())
    if not author or author.lower() in IGNORED_AUTHOR_NAMES:
        return "Hi there,"
    if post.source.lower().startswith("r/"):
        return f"Hi u/{author},"
    return f"Hi {author},"


def _normalize_keywords(matched_keywords: Sequence[str], max_items: int = 5) -> tuple[str, ...]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in matched_keywords:
        keyword = " ".join(raw.split())
        if not keyword:
            continue
        key = keyword.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(keyword)
        if len(cleaned) >= max_items:
            break
    return tuple(cleaned)


def build_outreach_draft(
    post: JobPost,
    matched_keywords: Sequence[str] = (),
    has_working_poc: bool = False,
) -> str:
    """Build a ready-to-copy DM outreach draft tailored to the post and POC status."""
    greeting = _format_greeting(post)
    clean_title = _clean_title_for_outreach(post.title)
    keywords = _normalize_keywords(matched_keywords)

    if keywords:
        skill_clause = f" (I work regularly with {', '.join(keywords)})"
    else:
        skill_clause = ""

    if has_working_poc:
        intro_line = (
            f'I saw your post about "{clean_title}" and I can help with this{skill_clause}.'
        )
        body_line = (
            "I already put together and tested a quick working proof-of-concept for this task. "
            "Happy to share the sample output and script, and tailor it to your exact requirements."
        )
        closing_line = "Let me know if you'd like to take a look!"
    else:
        intro_line = (
            f'I saw your post about "{clean_title}" and I\'d love to help with this{skill_clause}.'
        )
        body_line = (
            "Could you share a few more details on the exact inputs, target site/data, or "
            "expected output format? Once I have those, I can put together a quick sample or "
            "get started right away."
        )
        closing_line = "Let me know if you'd like to chat!"

    draft = f"{greeting}\n\n{intro_line}\n\n{body_line}\n\n{closing_line}"
    return _truncate_text(draft, MAX_OUTREACH_DRAFT_CHARS)


def format_telegram_message(
    post: JobPost,
    sandbox_result: SandboxResult,
    workspace_dir: Path,
    pitch_text: str,
    matched_keywords: Sequence[str] = (),
) -> str:
    """Format an HTML-safe Telegram alert for a processed job post."""
    if sandbox_result.success:
        status_label = "SUCCESS"
    elif sandbox_result.timed_out:
        status_label = "FAILED (TIMEOUT)"
    else:
        status_label = f"FAILED (exit {sandbox_result.exit_code})"

    escaped_source = html.escape(post.source)
    escaped_title = html.escape(_truncate_text(post.title, 220))
    escaped_url = html.escape(post.url, quote=True)
    escaped_workspace = html.escape(str(workspace_dir))
    escaped_output = html.escape(_build_output_preview(sandbox_result))
    clean_pitch = pitch_text.strip()

    lines = [
        f"<b>[{escaped_source}] {escaped_title}</b>",
        f'Link: <a href="{escaped_url}">{escaped_url}</a>',
        f"Sandbox: <b>{html.escape(status_label)}</b>",
        f"Workspace: <code>{escaped_workspace}</code>",
        "",
        "<b>Output Preview:</b>",
        f"<pre>{escaped_output}</pre>",
    ]
    if clean_pitch:
        escaped_pitch = html.escape(_truncate_text(clean_pitch, MAX_PITCH_PREVIEW_CHARS))
        lines.extend(
            [
                "",
                "<b>Draft Pitch:</b>",
                escaped_pitch,
            ]
        )
    else:
        outreach_draft = build_outreach_draft(
            post=post,
            matched_keywords=matched_keywords,
            has_working_poc=sandbox_result.success,
        )
        escaped_outreach = html.escape(outreach_draft)
        lines.extend(
            [
                "",
                "<b>Ready-to-Copy Outreach Draft:</b>",
                f"<pre>{escaped_outreach}</pre>",
            ]
        )
    message = "\n".join(lines)
    if len(message) <= MAX_TELEGRAM_MESSAGE_CHARS:
        return message
    return _truncate_text(message, MAX_TELEGRAM_MESSAGE_CHARS)


def format_manual_lead_message(
    post: JobPost,
    matched_keywords: Sequence[str] = (),
    reason: str = "",
) -> str:
    """Format a lightweight HTML-safe Telegram alert for a low-detail manual lead."""
    escaped_tag = html.escape(MANUAL_LEAD_TAG)
    escaped_source = html.escape(post.source)
    escaped_title = html.escape(_truncate_text(post.title, 220))
    escaped_url = html.escape(post.url, quote=True)
    keywords = _normalize_keywords(matched_keywords)
    if keywords:
        keyword_text = ", ".join(keywords)
    else:
        keyword_text = "none"
    escaped_keywords = html.escape(keyword_text)

    clean_body = post.body.strip()
    if clean_body:
        escaped_snippet = html.escape(_truncate_text(clean_body, MAX_LEAD_BODY_PREVIEW_CHARS))
    else:
        escaped_snippet = "(no post body provided)"

    outreach_draft = build_outreach_draft(
        post=post,
        matched_keywords=keywords,
        has_working_poc=False,
    )
    escaped_outreach = html.escape(outreach_draft)

    lines = [
        f"<b>{escaped_tag} [{escaped_source}] {escaped_title}</b>",
        f'Link: <a href="{escaped_url}">{escaped_url}</a>',
        f"Keywords: <code>{escaped_keywords}</code>",
    ]
    clean_reason = reason.strip()
    if clean_reason:
        lines.append(f"Note: {html.escape(_truncate_text(clean_reason, 240))}")
    lines.extend(
        [
            "",
            "<b>Post Snippet:</b>",
            f"<pre>{escaped_snippet}</pre>",
            "",
            "<b>Ready-to-Copy Outreach Draft:</b>",
            f"<pre>{escaped_outreach}</pre>",
        ]
    )

    message = "\n".join(lines)
    if len(message) <= MAX_TELEGRAM_MESSAGE_CHARS:
        return message
    return _truncate_text(message, MAX_TELEGRAM_MESSAGE_CHARS)


def _post_telegram_message(
    http_client: httpx.Client,
    token: str,
    chat_id: str,
    message_text: str,
    reply_markup: dict[str, object] | None = None,
) -> str | None:
    send_msg_url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload: dict[str, object] = {
        "chat_id": chat_id,
        "text": message_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    msg_response = http_client.post(send_msg_url, json=payload)
    if msg_response.status_code != 200:
        return (
            f"Telegram sendMessage failed with HTTP {msg_response.status_code}: "
            f"{msg_response.text[:300]}"
        )
    return None


def send_telegram_notification(
    post: JobPost,
    sandbox_result: SandboxResult,
    workspace_dir: Path,
    pitch_text: str,
    config: Config,
    matched_keywords: Sequence[str] = (),
    client: httpx.Client | None = None,
) -> NotificationResult:
    """Send a Telegram alert message and attach small generated output files."""
    token = config.telegram_bot_token.strip()
    chat_id = config.telegram_chat_id.strip()
    if not token or not chat_id:
        return NotificationResult(
            message_sent=False,
            documents_sent=(),
            error="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not configured",
        )

    message_text = format_telegram_message(
        post=post,
        sandbox_result=sandbox_result,
        workspace_dir=workspace_dir,
        pitch_text=pitch_text,
        matched_keywords=matched_keywords,
    )

    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=DEFAULT_NOTIFY_TIMEOUT_SECONDS)
    else:
        http_client = client

    reply_markup = build_feedback_reply_markup(post.id)
    sent_docs: list[Path] = []
    try:
        send_error = _post_telegram_message(
            http_client=http_client,
            token=token,
            chat_id=chat_id,
            message_text=message_text,
            reply_markup=reply_markup,
        )
        if send_error is not None:
            return NotificationResult(
                message_sent=False,
                documents_sent=(),
                error=send_error,
            )

        send_doc_url = f"{TELEGRAM_API_BASE}/bot{token}/sendDocument"
        for file_path in sandbox_result.output_files:
            if not file_path.is_file():
                continue
            try:
                file_size = file_path.stat().st_size
            except OSError:
                continue
            if file_size <= 0 or file_size > MAX_ATTACHMENT_BYTES:
                LOGGER.info(
                    "Skipping attachment %s (size=%d bytes, limit=%d bytes)",
                    file_path,
                    file_size,
                    MAX_ATTACHMENT_BYTES,
                )
                continue

            try:
                with file_path.open("rb") as handle:
                    doc_response = http_client.post(
                        send_doc_url,
                        data={
                            "chat_id": chat_id,
                            "caption": f"Sample output for {post.source}: {file_path.name}",
                        },
                        files={"document": (file_path.name, handle)},
                    )
                if doc_response.status_code == 200:
                    sent_docs.append(file_path)
                else:
                    LOGGER.warning(
                        "Telegram sendDocument failed for %s with HTTP %d",
                        file_path.name,
                        doc_response.status_code,
                    )
            except (httpx.HTTPError, OSError) as exc:
                LOGGER.warning("Failed to send document %s: %s", file_path.name, exc)
    except httpx.HTTPError as exc:
        return NotificationResult(
            message_sent=False,
            documents_sent=tuple(sent_docs),
            error=f"Telegram HTTP error: {exc}",
        )
    finally:
        if owns_client:
            http_client.close()

    return NotificationResult(
        message_sent=True,
        documents_sent=tuple(sent_docs),
        error=None,
    )


def send_manual_lead_notification(
    post: JobPost,
    matched_keywords: Sequence[str],
    config: Config,
    reason: str = "",
    client: httpx.Client | None = None,
) -> NotificationResult:
    """Send a lightweight Telegram alert for a relevant but low-detail manual lead."""
    token = config.telegram_bot_token.strip()
    chat_id = config.telegram_chat_id.strip()
    if not token or not chat_id:
        return NotificationResult(
            message_sent=False,
            documents_sent=(),
            error="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not configured",
        )

    message_text = format_manual_lead_message(
        post=post,
        matched_keywords=matched_keywords,
        reason=reason,
    )

    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=DEFAULT_NOTIFY_TIMEOUT_SECONDS)
    else:
        http_client = client

    reply_markup = build_feedback_reply_markup(post.id)
    try:
        send_error = _post_telegram_message(
            http_client=http_client,
            token=token,
            chat_id=chat_id,
            message_text=message_text,
            reply_markup=reply_markup,
        )
        if send_error is not None:
            return NotificationResult(
                message_sent=False,
                documents_sent=(),
                error=send_error,
            )
    except httpx.HTTPError as exc:
        return NotificationResult(
            message_sent=False,
            documents_sent=(),
            error=f"Telegram HTTP error: {exc}",
        )
    finally:
        if owns_client:
            http_client.close()

    return NotificationResult(
        message_sent=True,
        documents_sent=(),
        error=None,
    )


def _answer_callback_query(
    http_client: httpx.Client,
    token: str,
    callback_query_id: str,
    text: str,
) -> None:
    answer_url = f"{TELEGRAM_API_BASE}/bot{token}/answerCallbackQuery"
    try:
        response = http_client.post(
            answer_url,
            json={
                "callback_query_id": callback_query_id,
                "text": text,
            },
        )
        if response.status_code != 200:
            LOGGER.warning(
                "Telegram answerCallbackQuery failed with HTTP %d: %s",
                response.status_code,
                response.text[:300],
            )
    except httpx.HTTPError as exc:
        LOGGER.warning("Telegram answerCallbackQuery HTTP error: %s", exc)


def _update_feedback_reply_markup(
    http_client: httpx.Client,
    token: str,
    chat_id: str,
    message_id: int,
    post_id: str,
    selected_feedback: str,
) -> None:
    edit_url = f"{TELEGRAM_API_BASE}/bot{token}/editMessageReplyMarkup"
    try:
        response = http_client.post(
            edit_url,
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": build_feedback_reply_markup(
                    post_id=post_id,
                    selected_feedback=selected_feedback,
                ),
            },
        )
        if response.status_code != 200:
            if "message is not modified" in response.text.lower():
                LOGGER.debug("Telegram reply markup unchanged for message_id=%d", message_id)
            else:
                LOGGER.warning(
                    "Telegram editMessageReplyMarkup failed with HTTP %d: %s",
                    response.status_code,
                    response.text[:300],
                )
    except httpx.HTTPError as exc:
        LOGGER.warning("Telegram editMessageReplyMarkup HTTP error: %s", exc)


def sync_telegram_feedback(
    config: Config,
    db: JobDatabase,
    client: httpx.Client | None = None,
    now_utc: float | None = None,
) -> FeedbackSyncResult:
    """Poll Telegram callback_query updates once (non-blocking) and persist user feedback."""
    token = config.telegram_bot_token.strip()
    chat_id = config.telegram_chat_id.strip()
    if not token or not chat_id:
        return FeedbackSyncResult(
            updates_fetched=0,
            feedback_saved=0,
            error="TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not configured",
        )

    raw_offset = db.get_state(TELEGRAM_UPDATE_OFFSET_KEY)
    offset: int | None = None
    if raw_offset is not None:
        try:
            offset = int(raw_offset.strip())
        except ValueError:
            LOGGER.warning(
                "Ignoring invalid stored %s value: %r",
                TELEGRAM_UPDATE_OFFSET_KEY,
                raw_offset,
            )

    owns_client = client is None
    if client is None:
        http_client = httpx.Client(timeout=DEFAULT_NOTIFY_TIMEOUT_SECONDS)
    else:
        http_client = client

    try:
        get_updates_url = f"{TELEGRAM_API_BASE}/bot{token}/getUpdates"
        request_payload: dict[str, object] = {
            "timeout": 0,
            "allowed_updates": ["callback_query"],
        }
        if offset is not None:
            request_payload["offset"] = offset

        try:
            response = http_client.post(get_updates_url, json=request_payload)
        except httpx.HTTPError as exc:
            error_msg = f"Telegram getUpdates HTTP error: {exc}"
            LOGGER.warning(error_msg)
            return FeedbackSyncResult(
                updates_fetched=0,
                feedback_saved=0,
                next_offset=offset,
                error=error_msg,
            )

        if response.status_code != 200:
            error_msg = (
                f"Telegram getUpdates failed with HTTP {response.status_code}: "
                f"{response.text[:300]}"
            )
            LOGGER.warning(error_msg)
            return FeedbackSyncResult(
                updates_fetched=0,
                feedback_saved=0,
                next_offset=offset,
                error=error_msg,
            )

        try:
            body = response.json()
        except ValueError as exc:
            error_msg = f"Telegram getUpdates returned invalid JSON: {exc}"
            LOGGER.warning(error_msg)
            return FeedbackSyncResult(
                updates_fetched=0,
                feedback_saved=0,
                next_offset=offset,
                error=error_msg,
            )

        if not isinstance(body, dict) or body.get("ok") is not True:
            error_msg = f"Telegram getUpdates returned unexpected payload: {str(body)[:200]}"
            LOGGER.warning(error_msg)
            return FeedbackSyncResult(
                updates_fetched=0,
                feedback_saved=0,
                next_offset=offset,
                error=error_msg,
            )

        updates = body.get("result")
        if not isinstance(updates, list):
            error_msg = "Telegram getUpdates result field is not a list"
            LOGGER.warning(error_msg)
            return FeedbackSyncResult(
                updates_fetched=0,
                feedback_saved=0,
                next_offset=offset,
                error=error_msg,
            )

        max_update_id: int | None = None
        saved_count = 0

        for update in updates:
            if not isinstance(update, dict):
                continue

            raw_update_id = update.get("update_id")
            if isinstance(raw_update_id, int) and not isinstance(raw_update_id, bool):
                if max_update_id is None or raw_update_id > max_update_id:
                    max_update_id = raw_update_id

            callback_query = update.get("callback_query")
            if not isinstance(callback_query, dict):
                continue

            message = callback_query.get("message")
            if not isinstance(message, dict):
                LOGGER.warning("Ignoring Telegram callback_query without message metadata")
                continue

            chat = message.get("chat")
            if not isinstance(chat, dict):
                LOGGER.warning("Ignoring Telegram callback_query without chat metadata")
                continue

            raw_chat_id = chat.get("id")
            if isinstance(raw_chat_id, bool) or not isinstance(raw_chat_id, (int, str)):
                LOGGER.warning(
                    "Ignoring Telegram callback_query with invalid chat id: %r",
                    raw_chat_id,
                )
                continue

            if str(raw_chat_id).strip() != chat_id:
                LOGGER.warning(
                    "Ignoring Telegram callback_query from unauthorized chat_id=%r",
                    raw_chat_id,
                )
                continue

            raw_data = callback_query.get("data")
            if not isinstance(raw_data, str):
                continue

            parsed = parse_feedback_callback_data(raw_data)
            if parsed is None:
                continue

            feedback, post_id = parsed
            feedback_ts = now_utc if now_utc is not None else time.time()
            updated = db.set_post_feedback(
                post_id=post_id,
                feedback=feedback,
                feedback_utc=feedback_ts,
            )

            if updated:
                saved_count += 1
                if feedback == "good":
                    confirmation_text = "Saved: good"
                else:
                    confirmation_text = "Saved: not relevant"
            else:
                LOGGER.debug("Feedback callback referenced unknown post_id=%s", post_id)
                confirmation_text = "Post not found"

            callback_query_id = callback_query.get("id")
            if isinstance(callback_query_id, str) and callback_query_id.strip():
                _answer_callback_query(
                    http_client=http_client,
                    token=token,
                    callback_query_id=callback_query_id,
                    text=confirmation_text,
                )

            message_id = message.get("message_id")
            if updated and isinstance(message_id, int) and not isinstance(message_id, bool):
                _update_feedback_reply_markup(
                    http_client=http_client,
                    token=token,
                    chat_id=chat_id,
                    message_id=message_id,
                    post_id=post_id,
                    selected_feedback=feedback,
                )

        next_offset = offset
        if max_update_id is not None:
            next_offset = max_update_id + 1
            db.set_state(TELEGRAM_UPDATE_OFFSET_KEY, str(next_offset))

        return FeedbackSyncResult(
            updates_fetched=len(updates),
            feedback_saved=saved_count,
            next_offset=next_offset,
            error=None,
        )
    finally:
        if owns_client:
            http_client.close()
