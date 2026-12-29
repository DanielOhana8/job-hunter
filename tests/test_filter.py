"""Unit tests for rule-based job post filtering and POC feasibility checks."""

from __future__ import annotations

from src.filter import evaluate_post
from src.watcher import JobPost

NOW = 1_750_000_000.0


def _make_post(
    title: str = "[Hiring] Need a Python scraper",
    body: str = "Scrape product prices from https://example.com/shop and export to CSV.",
    source: str = "r/forhire",
    created_utc: float = NOW - 600.0,
) -> JobPost:
    return JobPost(
        id="reddit:abc123",
        source=source,
        title=title,
        body=body,
        url="https://www.reddit.com/r/forhire/comments/abc123/test/",
        author="client_user",
        created_utc=created_utc,
    )


def test_accepts_fresh_technical_post_with_concrete_details() -> None:
    post = _make_post()
    result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is True
    assert result.feasible is True
    assert "python" in result.matched_keywords
    assert "scraper" in result.matched_keywords
    assert "target_url" in result.feasibility_signals
    assert "data_format" in result.feasibility_signals


def test_rejects_for_hire_and_offer_tags() -> None:
    for title in (
        "[For Hire] Experienced Python developer for scraping",
        "[FOR HIRE] Automation specialist",
        "(For Hire) Building bots and APIs",
        "For Hire: C++ and Java bug fixer",
        "[Offer] I will write a Python script for $15",
        "[Offering] Custom Excel automation",
    ):
        result = evaluate_post(_make_post(title=title), now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is False
        assert result.feasible is False


def test_rejects_spam_posts() -> None:
    post = _make_post(
        title="[Task] Quick $5 sign up bonus with my referral link",
        body="Use my python referral link to get a free airdrop and upvote for $2.",
    )
    result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is False
    assert "spam" in result.reason.lower()


def test_rejects_posts_older_than_max_age_hours() -> None:
    old_post = _make_post(created_utc=NOW - (2.5 * 3600.0))
    result = evaluate_post(old_post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is False
    assert "older than" in result.reason.lower()

    wider_window = evaluate_post(old_post, now_utc=NOW, max_age_hours=3.0)
    assert wider_window.accepted is True
    assert wider_window.feasible is True


def test_rejects_missing_or_invalid_post_timestamps() -> None:
    for invalid_ts in (0.0, -100.0, float("nan"), float("inf"), float("-inf")):
        post = _make_post(created_utc=invalid_ts)
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is False
        assert "timestamp" in result.reason.lower()


def test_rejects_missing_technical_keywords() -> None:
    post = _make_post(
        title="[Hiring] Need a logo designer for a bakery",
        body="Looking for modern minimalist branding and social media banners.",
    )
    result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is False
    assert result.matched_keywords == ()


def test_matches_cpp_and_java_keywords_accurately() -> None:
    cpp_post = _make_post(
        title="[Hiring] Fix memory leak in C++ parser",
        body="Reproduce with input sample and expected output attached: ```int main() {}```",
    )
    result = evaluate_post(cpp_post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is True
    assert result.feasible is True
    assert "c++" in result.matched_keywords
    assert "fix" in result.matched_keywords
    assert "code_snippet" in result.feasibility_signals


def test_flags_vague_technical_post_as_not_feasible() -> None:
    vague_post = _make_post(
        title="[Hiring] Need a Python developer",
        body="DM me for details, looking for someone reliable for a quick gig.",
    )
    result = evaluate_post(vague_post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is True
    assert result.feasible is False
    assert result.feasibility_signals == ()


def test_github_issue_with_details_is_feasible() -> None:
    gh_post = _make_post(
        title="Bug: SQLite connection fails on retry",
        body=(
            "When running concurrent transactions in Python 3.12, the client raises "
            "an operational lock error on the second attempt."
        ),
        source="github:org/repo",
    )
    result = evaluate_post(gh_post, now_utc=NOW, max_age_hours=2.0)

    assert result.accepted is True
    assert result.feasible is True
    assert "github_issue_details" in result.feasibility_signals


def test_rejects_non_programming_script_false_positives() -> None:
    non_programming_cases = (
        ("[Hiring] Need a sales script for our B2B team", "Help us close more deals."),
        ("[Hiring] Looking for a video script", "60-second promo at https://example.com/promo"),
        ("[Hiring] YouTube script writer needed", "Write 5 YouTube scripts per week for finance."),
        ("[Hiring] TikTok script creator", "Need engaging TikTok scripts for a skincare brand."),
        ("[Hiring] Podcast script for true crime show", "Need a 20-minute podcast episode script."),
        ("[Hiring] Cold call script for real estate", "Looking for a cold-call script and pitch."),
        ("[Hiring] Need a cold-call script writer", "Write a script for cold calls."),
        ("[Hiring] Cold calling scripts for SDRs", "Need outbound call scripts for outreach."),
        ("[Hiring] Short-form YouTube script needed", "Write 60s YouTube short-form scripts."),
        ("[Hiring] Need script writing for UGC ads", "Looking for voiceover script and ad script."),
        ("[Hiring] Need a script font for bakery logo", "Modern calligraphy branding needed."),
        ("[Hiring] Write a script for my YouTube channel", "Need engaging storytelling."),
    )
    for title, body in non_programming_cases:
        result = evaluate_post(_make_post(title=title, body=body), now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is False, f"Unexpectedly accepted: {title!r}"
        assert "script" not in result.matched_keywords, f"False-positive 'script' on: {title!r}"


def test_accepts_programming_scripts_including_mixed_context_posts() -> None:
    programming_cases = (
        (
            "[Hiring] Need a short script to rename files",
            "Input folder of invoices, output renamed files.",
        ),
        (
            "[Hiring] Bash script to back up nightly logs",
            "Should read input directory and archive output.",
        ),
        (
            "[Hiring] Need a script to download YouTube videos",
            "Fetch metadata from https://example.com/list and save output.",
        ),
        (
            "[Hiring] Need a script to parse our sales script documents",
            "Read our sales script files and extract sections into a structured table.",
        ),
    )
    for title, body in programming_cases:
        result = evaluate_post(_make_post(title=title, body=body), now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is True, f"Expected acceptance for: {title!r}"
        assert "script" in result.matched_keywords, f"Expected 'script' keyword for: {title!r}"


def test_accepts_hebrew_freelance_and_automation_leads() -> None:
    hebrew_cases = (
        (
            "מחפש פרילנסר לפיתוח בוט בטלגרם בפייתון",
            "צריך אוטומציה למשיכת נתונים מאתר https://example.com וייצוא ל-CSV.",
            {"פרילנסר", "בוט", "טלגרם", "פייתון", "אוטומציה", "משיכה", "אתר", "csv"},
            True,
        ),
        (
            "דרוש סקריפט סקרייפינג ועיבוד אקסל",
            "משימה קטנה לפרויקט פרילנס - שלחו הודעה לפרטים.",
            {"סקריפט", "סקרייפינג", "אקסל", "משימה", "פרויקט", "פרילנס"},
            False,
        ),
        (
            "חיבור ל-API של חנות אונליין",
            "מחפש עזרה בפרויקט קצר, צריך לבדוק endpoint ב-JSON.",
            {"api", "פרויקט", "json"},
            True,
        ),
    )

    for title, body, expected_keywords, expected_feasible in hebrew_cases:
        post = _make_post(title=title, body=body, source="tg:il_freelance")
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is True, f"Expected acceptance for: {title!r}"
        assert result.feasible is expected_feasible, f"Feasibility mismatch for: {title!r}"
        assert expected_keywords.issubset(set(result.matched_keywords))


def test_rejects_hebrew_full_time_and_salaried_roles() -> None:
    salaried_cases = (
        ("דרוש מפתח למשרה מלאה בפייתון", "עבודה עם API ו-JSON, שלחו קורות חיים."),
        ("דרוש מתכנת למשרה מלאה", "פיתוח בוטים ואוטומציה באקסל."),
        ("מפתח פייתון - משרת פיתוח מלאה", "עבודה מהמשרד בתל אביב."),
        ("מחפשים מפתח אוטומציה כשכיר", "פרויקט ארוך טווח עם שכר גבוה."),
        ("דרוש מפתח פייתון (שכיר)", "משימה ראשונה תהיה סקרייפינג מ-https://example.com."),
        ("מפתח סקריפטים ו-API", "תנאים סוציאליים מלאים ובונוסים."),
        ("מפתח אוטומציה וטלגרם", "שכר מתגמל כולל הפרשות לפנסיה וקרן השתלמות."),
    )

    for title, body in salaried_cases:
        post = _make_post(title=title, body=body, source="tg:il_jobs")
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is False, f"Expected rejection for: {title!r}"
        assert result.feasible is False
        assert "salaried/full-time" in result.reason.lower()


def test_accepts_hebrew_and_english_creative_ai_leads_as_manual_leads() -> None:
    creative_cases = (
        (
            "מחפש מישהו להכנת מצגת עסקית",
            "צריך עזרה בבניית מצגת למשקיעים לשבוע הבא.",
            {"מצגת"},
        ),
        (
            "דרוש פרילנסר ליצירת סרטון AI ותמונות AI",
            "לקמפיין חדש, בסגנון https://example.com/reference - אשמח להצעות מחיר.",
            {"סרטון ai", "תמונות ai"},
        ),
        (
            "מחפשת עורך לעריכת וידאו וקליפ קצר",
            "צריכה מספר סרטונים לרשתות חברתיות וגם מצגות ללקוחות.",
            {"עריכת וידאו", "קליפ", "סרטונים", "מצגות"},
        ),
        (
            "מחפש מישהו לבניית אתר ודף נחיתה",
            "עסק קטן עם אתר דוגמה https://example.com/demo אשמח לשמוע עלויות.",
            {"בניית אתר", "דף נחיתה"},
        ),
        (
            "[Hiring] Need an AI video and landing page",
            "Looking for a freelancer to produce an AI video and a landing page like https://example.com.",
            {"ai video", "landing page"},
        ),
        (
            "Looking for help with a sales presentation",
            "Need a clean pitch deck presentation for our startup demo day.",
            {"presentation", "pitch deck"},
        ),
    )

    for title, body, expected_keywords in creative_cases:
        post = _make_post(title=title, body=body, source="fb:il_freelance")
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is True, f"Expected acceptance for: {title!r}"
        assert result.feasible is False, f"Expected manual lead (feasible=False) for: {title!r}"
        assert expected_keywords.issubset(set(result.matched_keywords)), (
            f"Missing expected keywords {expected_keywords} in {result.matched_keywords}"
        )


def test_creative_ai_leads_still_respect_fulltime_and_self_promotion_exclusions() -> None:
    rejected_cases = (
        ("[For Hire] I build landing pages and AI videos", "Portfolio at https://example.com"),
        ("[Offer] Custom presentations and video editing", "Fast turnaround, DM me."),
        ("דרוש עורך לעריכת וידאו למשרה מלאה", "עריכת סרטונים וקליפים מהמשרד בתל אביב."),
        ("מחפשים מעצב מצגות ודף נחיתה כשכיר", "כולל תנאים סוציאליים מלאים."),
    )

    for title, body in rejected_cases:
        post = _make_post(title=title, body=body, source="fb:il_freelance")
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is False, f"Expected exclusion for: {title!r}"
        assert result.feasible is False


def test_hybrid_technical_and_creative_post_remains_feasible() -> None:
    post = _make_post(
        title="Need a Python script to automate AI video rendering",
        body="Read input metadata from https://example.com/items.json and export CSV report.",
        source="fb:automation_il",
    )
    result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
    assert result.accepted is True
    assert result.feasible is True
    assert "python" in result.matched_keywords
    assert "ai video" in result.matched_keywords


def test_accepts_hebrew_client_requests_without_false_self_promotion_rejection() -> None:
    client_request_cases = (
        "מחפש בונה אתרים לעסק קטן",
        "דרוש מעצב גרפי לפרויקט חד פעמי",
        "צריך המלצה על מישהו לבניית אתר",
        "מחפש מישהו שיודע לעשות הפקת סרטונים לעסקים",
        "צריכה מישהו שיוכל לבנות דף נחיתה למבצע קיץ בהנחה",
    )

    for text in client_request_cases:
        post = _make_post(title=text, body="", source="fb:il_freelance")
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is True, f"Expected acceptance for client request: {text!r}"


def test_rejects_hebrew_self_promotion_posts() -> None:
    self_promo_cases = (
        "אני בונה אתרים לעסקים, מוזמנים לפנות בפרטי",
        "מציע שירותי עריכת וידאו ופורטפוליו בקישור",
        "אני מעצבת אתרים ודפי נחיתה, פנו אליי",
        "אני מקים אתרים במחיר השקה לחודש הקרוב",
        "נותנת שירותי עריכת וידאו לעסקים באיכות גבוהה",
        "הפקת סרטונים לעסקים - חבילת אתר במבצע",
        "מבצע לעסקים: בניית אתר בהנחה מיוחדת",
        "מחפש לקוחות חדשים - אני בונה אתרים לעסקים",
        "צריך עבודה חדשה, מציע שירותי בניית אתר",
    )

    for text in self_promo_cases:
        post = _make_post(title=text, body="", source="fb:il_freelance")
        result = evaluate_post(post, now_utc=NOW, max_age_hours=2.0)
        assert result.accepted is False, f"Expected rejection for self-promotion: {text!r}"
        assert result.feasible is False
        assert "self-promotion" in result.reason.lower()
