"""Unit tests for Telegram notification formatting and HTTP delivery."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from src.config import Config
from src.db import JobDatabase
from src.notifier import (
    MANUAL_LEAD_TAG,
    MAX_ATTACHMENT_BYTES,
    MAX_CALLBACK_DATA_BYTES,
    MAX_OUTPUT_PREVIEW_CHARS,
    TELEGRAM_UPDATE_OFFSET_KEY,
    build_feedback_callback_data,
    build_feedback_reply_markup,
    build_outreach_draft,
    format_manual_lead_message,
    format_telegram_message,
    parse_feedback_callback_data,
    send_manual_lead_notification,
    send_telegram_notification,
    sync_telegram_feedback,
)
from src.sandbox import SandboxResult
from src.watcher import JobPost


def _sample_post() -> JobPost:
    return JobPost(
        id="reddit:123",
        source="r/forhire",
        title="[Hiring] Scrape <prices> & export CSV",
        body="Scrape https://example.com",
        url="https://www.reddit.com/r/forhire/comments/123/test/",
        author="buyer",
        created_utc=1_750_000_000.0,
    )


def test_format_telegram_message_escapes_html_and_truncates_output(tmp_path: Path) -> None:
    long_output = "X" * (MAX_OUTPUT_PREVIEW_CHARS + 200)
    sandbox_res = SandboxResult(
        success=True,
        exit_code=0,
        stdout=long_output,
        stderr="",
        timed_out=False,
        output_files=(),
        duration_seconds=1.2,
    )

    msg = format_telegram_message(
        post=_sample_post(),
        sandbox_result=sandbox_res,
        workspace_dir=tmp_path / "jobs" / "reddit_123",
        pitch_text="Hi, I built a quick prototype & verified 5 sample rows.",
        matched_keywords=("scrape", "csv"),
    )

    assert "&lt;prices&gt; &amp; export CSV" in msg
    assert "Sandbox: <b>SUCCESS</b>" in msg
    assert "Draft Pitch:" in msg
    assert "Hi, I built a quick prototype &amp; verified 5 sample rows." in msg
    assert "Ready-to-Copy Outreach Draft:" not in msg
    assert "..." in msg


def test_format_telegram_message_falls_back_to_outreach_draft_when_pitch_missing(
    tmp_path: Path,
) -> None:
    sandbox_res = SandboxResult(
        success=True,
        exit_code=0,
        stdout="Parsed 5 items",
        stderr="",
        timed_out=False,
        output_files=(),
        duration_seconds=1.0,
    )

    msg = format_telegram_message(
        post=_sample_post(),
        sandbox_result=sandbox_res,
        workspace_dir=tmp_path / "jobs" / "reddit_123",
        pitch_text="   ",
        matched_keywords=("scrape", "csv"),
    )

    assert "Draft Pitch:" not in msg
    assert "Ready-to-Copy Outreach Draft:" in msg
    assert "working proof-of-concept" in msg
    assert "scrape, csv" in msg


def test_build_outreach_draft_tailors_to_poc_status_keywords_and_author() -> None:
    post = _sample_post()

    poc_draft = build_outreach_draft(
        post=post,
        matched_keywords=("python", "scrape", "csv"),
        has_working_poc=True,
    )
    assert poc_draft.startswith("Hi u/buyer,")
    assert "Scrape <prices> & export CSV" in poc_draft
    assert "[Hiring]" not in poc_draft
    assert "python, scrape, csv" in poc_draft
    assert "working proof-of-concept" in poc_draft

    no_poc_draft = build_outreach_draft(
        post=post,
        matched_keywords=("python", "automation"),
        has_working_poc=False,
    )
    assert no_poc_draft.startswith("Hi u/buyer,")
    assert "Scrape <prices> & export CSV" in no_poc_draft
    assert "python, automation" in no_poc_draft
    assert "working proof-of-concept" not in no_poc_draft
    assert "more details" in no_poc_draft

    github_post = JobPost(
        id="github:42",
        source="github:acme/tools",
        title="Fix SQL parser crash",
        body="Details",
        url="https://github.com/acme/tools/issues/42",
        author="maintainer",
        created_utc=1_750_000_000.0,
    )
    gh_draft = build_outreach_draft(post=github_post, matched_keywords=("sql",))
    assert gh_draft.startswith("Hi maintainer,")

    anon_post = JobPost(
        id="reddit:999",
        source="r/forhire",
        title="[Task] Python helper",
        body="",
        url="https://www.reddit.com/r/forhire/comments/999/test/",
        author="[unknown]",
        created_utc=1_750_000_000.0,
    )
    anon_draft = build_outreach_draft(post=anon_post, matched_keywords=())
    assert anon_draft.startswith("Hi there,")


def test_format_telegram_message_failed_sandbox_omits_working_poc_claim(tmp_path: Path) -> None:
    sandbox_res = SandboxResult(
        success=False,
        exit_code=1,
        stdout="",
        stderr="RuntimeError: boom",
        timed_out=False,
        output_files=(),
        duration_seconds=0.4,
    )

    msg = format_telegram_message(
        post=_sample_post(),
        sandbox_result=sandbox_res,
        workspace_dir=tmp_path / "jobs" / "reddit_123",
        pitch_text="",
        matched_keywords=("python", "scrape"),
    )

    assert "Sandbox: <b>FAILED (exit 1)</b>" in msg
    assert "Draft Pitch:" not in msg
    assert "Ready-to-Copy Outreach Draft:" in msg
    assert "working proof-of-concept" not in msg
    assert "more details" in msg

    msg_with_pitch = format_telegram_message(
        post=_sample_post(),
        sandbox_result=sandbox_res,
        workspace_dir=tmp_path / "jobs" / "reddit_123",
        pitch_text="Tailored pitch text.",
        matched_keywords=("python", "scrape"),
    )
    assert "Draft Pitch:" in msg_with_pitch
    assert "Tailored pitch text." in msg_with_pitch
    assert "Ready-to-Copy Outreach Draft:" not in msg_with_pitch


def test_format_manual_lead_message_includes_tag_keywords_and_outreach_draft() -> None:
    msg = format_manual_lead_message(
        post=_sample_post(),
        matched_keywords=("python", "scrape"),
        reason="Matched keywords (python, scrape) but lacks concrete POC details",
    )

    assert MANUAL_LEAD_TAG in msg
    assert "&lt;prices&gt; &amp; export CSV" in msg
    assert "Keywords: <code>python, scrape</code>" in msg
    assert "Post Snippet:" in msg
    assert "Ready-to-Copy Outreach Draft:" in msg
    assert "working proof-of-concept" not in msg
    assert "python, scrape" in msg


def test_send_telegram_notification_sends_message_and_small_document(tmp_path: Path) -> None:
    small_file = tmp_path / "sample.csv"
    small_file.write_text("col1,col2\n1,2\n", encoding="utf-8")

    large_file = tmp_path / "too_large.csv"
    large_file.write_bytes(b"a" * (MAX_ATTACHMENT_BYTES + 10))

    sandbox_res = SandboxResult(
        success=True,
        exit_code=0,
        stdout="Parsed 5 items",
        stderr="",
        timed_out=False,
        output_files=(small_file, large_file),
        duration_seconds=1.0,
    )

    requests_seen: list[tuple[str, dict[str, object] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.content.decode("utf-8"))
            requests_seen.append(("sendMessage", body))
        elif request.url.path.endswith("/sendDocument"):
            requests_seen.append(("sendDocument", None))
        return httpx.Response(status_code=200, json={"ok": True})

    config = Config(telegram_bot_token="bot-token", telegram_chat_id="chat-42")
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        result = send_telegram_notification(
            post=_sample_post(),
            sandbox_result=sandbox_res,
            workspace_dir=tmp_path,
            pitch_text="Ready to help!",
            config=config,
            client=client,
        )

    assert result.message_sent is True
    assert result.documents_sent == (small_file,)
    assert [name for name, _ in requests_seen] == ["sendMessage", "sendDocument"]
    payload = requests_seen[0][1]
    assert payload is not None
    assert payload["chat_id"] == "chat-42"
    assert "Draft Pitch:" in str(payload["text"])
    assert "Ready to help!" in str(payload["text"])
    assert "Ready-to-Copy Outreach Draft:" not in str(payload["text"])
    assert payload["reply_markup"] == {
        "inline_keyboard": [
            [
                {"text": "Good", "callback_data": "fb:good:reddit:123"},
                {"text": "Not relevant", "callback_data": "fb:bad:reddit:123"},
            ]
        ]
    }


def test_send_manual_lead_notification_sends_lightweight_message() -> None:
    requests_seen: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append((request.url.path, body))
        return httpx.Response(status_code=200, json={"ok": True})

    config = Config(telegram_bot_token="bot-token", telegram_chat_id="chat-42")
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        result = send_manual_lead_notification(
            post=_sample_post(),
            matched_keywords=("python", "scrape"),
            config=config,
            reason="Low detail post",
            client=client,
        )

    assert result.message_sent is True
    assert result.documents_sent == ()
    assert result.error is None
    assert len(requests_seen) == 1
    path, payload = requests_seen[0]
    assert path.endswith("/sendMessage")
    assert payload["chat_id"] == "chat-42"
    assert payload["parse_mode"] == "HTML"
    text = str(payload["text"])
    assert MANUAL_LEAD_TAG in text
    assert "Ready-to-Copy Outreach Draft:" in text
    assert payload["reply_markup"] == {
        "inline_keyboard": [
            [
                {"text": "Good", "callback_data": "fb:good:reddit:123"},
                {"text": "Not relevant", "callback_data": "fb:bad:reddit:123"},
            ]
        ]
    }


def test_send_manual_lead_notification_requires_credentials() -> None:
    result = send_manual_lead_notification(
        post=_sample_post(),
        matched_keywords=("python",),
        config=Config(),
    )
    assert result.message_sent is False
    assert result.error is not None


def test_send_telegram_notification_requires_credentials(tmp_path: Path) -> None:
    sandbox_res = SandboxResult(
        success=False,
        exit_code=1,
        stdout="",
        stderr="error",
        timed_out=False,
        output_files=(),
        duration_seconds=0.5,
    )
    result = send_telegram_notification(
        post=_sample_post(),
        sandbox_result=sandbox_res,
        workspace_dir=tmp_path,
        pitch_text="",
        config=Config(),
    )
    assert result.message_sent is False
    assert result.error is not None


def test_feedback_inline_keyboard_and_64_byte_limit() -> None:
    standard_ids = [
        "reddit:abc123",
        "github:9876543210",
        "telegram:python_freelance:4501",
        "fb:1a2b3c4d5e6f7890",
    ]
    for post_id in standard_ids:
        good_cb = build_feedback_callback_data("good", post_id)
        bad_cb = build_feedback_callback_data("bad", post_id)
        assert good_cb == f"fb:good:{post_id}"
        assert bad_cb == f"fb:bad:{post_id}"
        assert len(good_cb.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES
        assert len(bad_cb.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES

    long_ascii_id = "telegram:" + ("very_long_channel_name_" * 4) + ":999999"
    long_utf8_id = "fb:" + ("משרה" * 15)
    for long_id in (long_ascii_id, long_utf8_id):
        good_cb = build_feedback_callback_data("good", long_id)
        bad_cb = build_feedback_callback_data("bad", long_id)
        assert len(good_cb.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES
        assert len(bad_cb.encode("utf-8")) <= MAX_CALLBACK_DATA_BYTES
        assert good_cb.startswith("fb:good:h:")
        assert bad_cb.startswith("fb:bad:h:")
        assert good_cb.split(":", 2)[2] == bad_cb.split(":", 2)[2]

    selected_markup = build_feedback_reply_markup("reddit:123", selected_feedback="good")
    keyboard = selected_markup["inline_keyboard"]
    assert isinstance(keyboard, list)
    assert keyboard[0][0]["text"] == "Good ✓"
    assert keyboard[0][1]["text"] == "Not relevant"

    assert parse_feedback_callback_data("fb:good:telegram:chan:42") == (
        "good",
        "telegram:chan:42",
    )
    assert parse_feedback_callback_data("fb:bad:reddit:123") == ("bad", "reddit:123")
    assert parse_feedback_callback_data("other:good:reddit:123") is None
    assert parse_feedback_callback_data("fb:unknown:reddit:123") is None
    assert parse_feedback_callback_data("fb:good:") is None


def test_sync_telegram_feedback_validates_chat_saves_and_advances_offset(
    tmp_path: Path,
) -> None:
    now = 1_750_000_500.0
    db = JobDatabase(tmp_path / "feedback.db")
    db.record_seen_post(_sample_post(), status="notified", feasible=True, now_utc=now - 60.0)
    tg_post = JobPost(
        id="telegram:devjobs:88",
        source="tg:devjobs",
        title="Need Python bot",
        body="Looking for a developer",
        url="https://t.me/devjobs/88",
        author="devjobs",
        created_utc=now - 120.0,
    )
    db.record_seen_post(tg_post, status="notified", feasible=False, now_utc=now - 50.0)
    db.set_state(TELEGRAM_UPDATE_OFFSET_KEY, "50")

    calls: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        endpoint = request.url.path.rsplit("/", 1)[-1]
        calls.append((endpoint, body))
        if endpoint == "getUpdates":
            return httpx.Response(
                status_code=200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 50,
                            "callback_query": {
                                "id": "cbq-1",
                                "data": "fb:good:reddit:123",
                                "message": {
                                    "message_id": 701,
                                    "chat": {"id": 123456},
                                },
                            },
                        },
                        {
                            "update_id": 51,
                            "callback_query": {
                                "id": "cbq-unauth",
                                "data": "fb:bad:reddit:123",
                                "message": {
                                    "message_id": 702,
                                    "chat": {"id": 999999},
                                },
                            },
                        },
                        {
                            "update_id": 52,
                            "callback_query": {
                                "id": "cbq-2",
                                "data": "fb:bad:telegram:devjobs:88",
                                "message": {
                                    "message_id": 703,
                                    "chat": {"id": 123456},
                                },
                            },
                        },
                    ],
                },
            )
        return httpx.Response(status_code=200, json={"ok": True})

    config = Config(telegram_bot_token="bot-token", telegram_chat_id="123456")
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        result = sync_telegram_feedback(
            config=config,
            db=db,
            client=client,
            now_utc=now,
        )

    assert result.error is None
    assert result.updates_fetched == 3
    assert result.feedback_saved == 2
    assert result.next_offset == 53
    assert db.get_state(TELEGRAM_UPDATE_OFFSET_KEY) == "53"

    reddit_row = db.get_post("reddit:123")
    assert reddit_row is not None
    assert reddit_row["user_feedback"] == "good"
    assert reddit_row["feedback_utc"] == now

    tg_row = db.get_post("telegram:devjobs:88")
    assert tg_row is not None
    assert tg_row["user_feedback"] == "bad"
    assert tg_row["feedback_utc"] == now

    assert calls[0][0] == "getUpdates"
    assert calls[0][1] == {
        "timeout": 0,
        "allowed_updates": ["callback_query"],
        "offset": 50,
    }

    answer_calls = [payload for endpoint, payload in calls if endpoint == "answerCallbackQuery"]
    assert answer_calls == [
        {"callback_query_id": "cbq-1", "text": "Saved: good"},
        {"callback_query_id": "cbq-2", "text": "Saved: not relevant"},
    ]

    edit_calls = [payload for endpoint, payload in calls if endpoint == "editMessageReplyMarkup"]
    assert len(edit_calls) == 2
    assert edit_calls[0]["message_id"] == 701
    assert edit_calls[1]["message_id"] == 703


def test_sync_telegram_feedback_fails_safely_on_http_and_network_errors(tmp_path: Path) -> None:
    db = JobDatabase(tmp_path / "errors.db")
    db.set_state(TELEGRAM_UPDATE_OFFSET_KEY, "10")
    config = Config(telegram_bot_token="bot-token", telegram_chat_id="123456")

    def http_error_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=502, text="Bad Gateway")

    with httpx.Client(transport=httpx.MockTransport(http_error_handler)) as client:
        http_result = sync_telegram_feedback(config=config, db=db, client=client)

    assert http_result.updates_fetched == 0
    assert http_result.feedback_saved == 0
    assert http_result.next_offset == 10
    assert http_result.error is not None
    assert "502" in http_result.error
    assert db.get_state(TELEGRAM_UPDATE_OFFSET_KEY) == "10"

    def network_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection failed", request=request)

    with httpx.Client(transport=httpx.MockTransport(network_error_handler)) as client:
        net_result = sync_telegram_feedback(config=config, db=db, client=client)

    assert net_result.updates_fetched == 0
    assert net_result.feedback_saved == 0
    assert net_result.next_offset == 10
    assert net_result.error is not None
    assert "HTTP error" in net_result.error
    assert db.get_state(TELEGRAM_UPDATE_OFFSET_KEY) == "10"
