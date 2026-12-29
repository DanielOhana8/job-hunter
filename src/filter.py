"""Rule-based relevance and POC feasibility filtering for scraped job posts."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from src.config import DEFAULT_MAX_POST_AGE_HOURS
from src.watcher import JobPost

SECONDS_PER_HOUR = 3600.0

EXCLUSION_TAG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[\s*for\s*hire\s*\]", re.IGNORECASE),
    re.compile(r"\(\s*for\s*hire\s*\)", re.IGNORECASE),
    re.compile(r"^\s*for\s+hire\s*[:\-]", re.IGNORECASE),
    re.compile(r"\[\s*offer(?:ing)?\s*\]", re.IGNORECASE),
    re.compile(r"\(\s*offer(?:ing)?\s*\)", re.IGNORECASE),
    re.compile(r"^\s*offer\s*[:\-]", re.IGNORECASE),
)

SPAM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "referral_or_signup",
        re.compile(
            r"\b(?:referral\s+link|sign[\s-]?up\s+bonus|use\s+my\s+code|cashapp\s+flip)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "engagement_farming",
        re.compile(
            r"\b(?:upvote\s+for|karma\s+farming|fake\s+review|google\s+reviews?\s+for\s+\$|"
            r"trustpilot\s+review|onlyfans\s+chatter)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "crypto_giveaway",
        re.compile(
            r"\b(?:free\s+airdrop|crypto\s+giveaway|send\s+\d+\s*(?:btc|eth|usdt)\s+get)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "academic_cheating",
        re.compile(
            r"\b(?:take\s+my\s+exam|proctored\s+exam|do\s+my\s+quiz)\b",
            re.IGNORECASE,
        ),
    ),
)

HEBREW_FULLTIME_EXCLUSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "hebrew_full_time_role",
        re.compile(r"(?<![א-ת])(?:ל|ב|ה)?משרה\s+מלאה(?![א-ת])"),
    ),
    (
        "hebrew_full_time_dev_role",
        re.compile(r"(?<![א-ת])(?:ל|ב|ה)?משרת\s+פיתוח\s+מלאה(?![א-ת])"),
    ),
    (
        "hebrew_salaried_employee",
        re.compile(r"(?<![א-ת])(?:כ|ל)?שכיר(?:ה|ים)?(?![א-ת])"),
    ),
    (
        "hebrew_hiring_full_time_dev",
        re.compile(r"(?<![א-ת])דרוש(?:ה|ים)?\s+מפתח(?:ת|ים)?\s+למשרה\s+מלאה(?![א-ת])"),
    ),
    (
        "hebrew_hiring_full_time_programmer",
        re.compile(r"(?<![א-ת])דרוש(?:ה|ים)?\s+מתכנת(?:ת|ים)?\s+למשרה\s+מלאה(?![א-ת])"),
    ),
    (
        "hebrew_social_benefits",
        re.compile(r"(?<![א-ת])תנאים\s+סוציאלי(?:ים|ות)(?![א-ת])"),
    ),
    (
        "hebrew_pension_benefits",
        re.compile(r"(?<![א-ת])הפרש(?:ות|ה)\s+לפנסיה(?![א-ת])"),
    ),
)

HEBREW_CLIENT_INTENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![א-ת])מחפש(?:ת|ים|ות)?(?![א-ת])"),
    re.compile(r"(?<![א-ת])דרוש(?:ה|ים|ות)?(?![א-ת])"),
    re.compile(r"(?<![א-ת])(?:צריך|צריכ(?:ה|ים|ות))(?![א-ת])"),
    re.compile(r"(?<![א-ת])ל?המלצ(?:ה|ות)\s+על(?![א-ת])"),
    re.compile(r"(?<![א-ת])מישה(?:ו|י)\s+ש(?:יודע(?:ת)?|יוכל|תוכל)(?![א-ת])"),
)

HEBREW_EXPLICIT_SELF_PROMO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "hebrew_offering_services",
        re.compile(r"(?<![א-ת])(?:אני\s+)?מציע(?:ה|ים|ות)?\s+שירות(?:י|ים)(?![א-ת])"),
    ),
    (
        "hebrew_first_person_service_provider",
        re.compile(r"(?<![א-ת])אני\s+נות(?:ן|נת)\s+שירות(?:י|ים)(?![א-ת])"),
    ),
    (
        "hebrew_first_person_web_builder",
        re.compile(r"(?<![א-ת])אני\s+(?:בונה|מעצב(?:ת)?|מקים(?:ה)?)\s+אתר(?:ים)?(?![א-ת])"),
    ),
)

HEBREW_SELF_PROMO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "hebrew_service_provider_offer",
        re.compile(r"(?<![א-ת])נות(?:ן|נת|נים|נות)\s+שירות(?:י|ים)(?![א-ת])"),
    ),
    (
        "hebrew_video_production_for_businesses",
        re.compile(r"(?<![א-ת])הפקת\s+סרטונים\s+לעסקים(?![א-ת])"),
    ),
    (
        "hebrew_video_editing_for_businesses",
        re.compile(r"(?<![א-ת])עריכת\s+וידאו\s+לעסקים(?![א-ת])"),
    ),
    (
        "hebrew_launch_price",
        re.compile(r"(?<![א-ת])מחיר(?:י)?\s+השקה(?![א-ת])"),
    ),
    (
        "hebrew_website_package",
        re.compile(r"(?<![א-ת])חביל(?:ת|ות)\s+אתר(?:ים)?(?![א-ת])"),
    ),
    (
        "hebrew_promo_for",
        re.compile(r"(?<![א-ת])מבצע\s+ל(?:[א-ת]|-?\d)"),
    ),
    (
        "hebrew_discount_or_promo",
        re.compile(r"(?<![א-ת])(?:ב?הנח(?:ה|ות)|ב?מבצע(?:ים)?)(?![א-ת])"),
    ),
    (
        "hebrew_for_businesses",
        re.compile(r"(?<![א-ת])לעסקים(?![א-ת])"),
    ),
)

SCRIPT_KEYWORD_PATTERN = re.compile(r"\bscript(?:ing|s)?\b", re.IGNORECASE)

NON_PROGRAMMING_SCRIPT_PATTERN = re.compile(
    r"(?:"
    r"\b(?:"
    r"sales?|cold[\s-]+call(?:s|ing)?|sales?[\s-]+call(?:s|ing)?|"
    r"discovery[\s-]+call|outbound[\s-]+call|inbound[\s-]+call|"
    r"phone(?:[\s-]+call)?|telemarketing|outreach|cold[\s-]+email|"
    r"follow[\s-]*up|pitch|closing|closer|appointment[\s-]+sett(?:ing|er)|setter|"
    r"objection[\s-]+handling|customer[\s-]+(?:service|support)|"
    r"video|youtube|yt|tiktok|tik[\s-]+tok|reels?|shorts|"
    r"short[\s-]+form|long[\s-]+form|"
    r"(?:instagram|ig)[\s-]+(?:reels?|video|ads?|stor(?:y|ies))|"
    r"podcast|radio|audio|voice[\s-]*over|narration|narrator|"
    r"ugc|ads?|commercial|vsl|promo(?:tional)?|marketing|explainer|webinar|"
    r"movie|film|tv|television|screenplay|stage|theat(?:er|re)|"
    r"comedy|drama|documentary|comic|manga|anime|speech|interview|"
    r"role[\s-]*play|faceless|social[\s-]+media"
    r")(?:[\s/\-]+(?:video|ads?|call(?:s|ing)?|episode|channel|shorts|reels?|"
    r"short[\s-]+form|long[\s-]+form|stor(?:y|ies)|interview))*"
    r"[\s/\-]+\bscript(?:ing|s)?\b"
    r"|"
    r"\bscript(?:ing|s)?\b[\s\-]+(?:"
    r"writers?|writing|editors?|editing|doctors?|supervisors?|coverage|"
    r"fonts?|lettering|calligraphy|typeface"
    r")\b"
    r"|"
    r"\bscript(?:ing|s)?\b\s+for\s+"
    r"(?:(?:a|an|my|our|the|your|this|these|some|"
    r"\d+[\s-]*(?:sec(?:ond)?s?|min(?:ute)?s?))\s+){0,2}"
    r"(?:cold[\s-]+call(?:s|ing)?|phone[\s-]+calls?|telemarketing|"
    r"sales?[\s-]+(?:calls?|pitches?|teams?|reps?)|"
    r"videos?|youtube\s+(?:videos?|channels?|shorts)|tiktok(?:\s+videos?)?|"
    r"reels?|podcasts?(?:\s+episodes?)?|commercials?|voice[\s-]*overs?|"
    r"narration|movies?|films?|documentar(?:y|ies)|speeches?|webinars?)\b"
    r")",
    re.IGNORECASE,
)

TECHNICAL_KEYWORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("python", re.compile(r"\bpython\b", re.IGNORECASE)),
    ("scrape", re.compile(r"\bscrape\b", re.IGNORECASE)),
    ("scraping", re.compile(r"\bscraping\b", re.IGNORECASE)),
    ("scraper", re.compile(r"\bscraper\b", re.IGNORECASE)),
    ("script", SCRIPT_KEYWORD_PATTERN),
    ("automation", re.compile(r"\bautomation\b", re.IGNORECASE)),
    ("automate", re.compile(r"\bautomate\b", re.IGNORECASE)),
    ("api", re.compile(r"\bapi\b", re.IGNORECASE)),
    ("bot", re.compile(r"\bbot\b", re.IGNORECASE)),
    ("csv", re.compile(r"\bcsv\b", re.IGNORECASE)),
    ("excel", re.compile(r"\b(?:excel|xlsx?)\b", re.IGNORECASE)),
    ("json", re.compile(r"\bjson\b", re.IGNORECASE)),
    ("sql", re.compile(r"\bsql\b", re.IGNORECASE)),
    ("sqlite", re.compile(r"\bsqlite\b", re.IGNORECASE)),
    ("postgres", re.compile(r"\bpostgres(?:ql)?\b", re.IGNORECASE)),
    ("bug", re.compile(r"\bbug\b", re.IGNORECASE)),
    ("fix", re.compile(r"\bfix\b", re.IGNORECASE)),
    ("c++", re.compile(r"(?<![A-Za-z0-9_])c\+\+(?![A-Za-z0-9_])", re.IGNORECASE)),
    ("java", re.compile(r"\bjava\b", re.IGNORECASE)),
    ("פייתון", re.compile(r"(?<![א-ת])(?:[בלהומכש])?פייתון(?![א-ת])")),
    ("אוטומציה", re.compile(r"(?<![א-ת])(?:[בלהומכש])?אוטומצי(?:ה|ות)(?![א-ת])")),
    ("סקריפט", re.compile(r"(?<![א-ת])(?:[בלהומכש])?סקריפט(?:ים)?(?![א-ת])")),
    ("סקרייפינג", re.compile(r"(?<![א-ת])(?:[בלהומכש])?סקרייפינג(?![א-ת])")),
    ("בוט", re.compile(r"(?<![א-ת])(?:[בלהומכש])?בוט(?:ים)?(?![א-ת])")),
    ("משימה", re.compile(r"(?<![א-ת])(?:[בלהומכש])?משימ(?:ה|ות|ת)(?![א-ת])")),
    ("פרילנס", re.compile(r"(?<![א-ת])(?:[בלהומכש])?פרילנס(?![א-ת])")),
    ("פרילנסר", re.compile(r"(?<![א-ת])(?:[בלהומכש])?פרילנסר(?:ים|ית)?(?![א-ת])")),
    ("פרויקט", re.compile(r"(?<![א-ת])(?:[בלהומכש])?פרויקט(?:ים)?(?![א-ת])")),
    ("משיכה", re.compile(r"(?<![א-ת])(?:[בלהומכש])?משיכ(?:ה|ת)(?![א-ת])")),
    ("אתר", re.compile(r"(?<![א-ת])(?:[בלהומכש])?אתר(?:ים)?(?![א-ת])")),
    ("אקסל", re.compile(r"(?<![א-ת])(?:[בלהומכש])?אקסל(?![א-ת])")),
    ("טלגרם", re.compile(r"(?<![א-ת])(?:[בלהומכש])?טלגרם(?![א-ת])")),
)

GENERIC_NON_CODING_KEYWORDS: frozenset[str] = frozenset(
    {
        "משימה",
        "פרילנס",
        "פרילנסר",
        "פרויקט",
        "אתר",
    }
)

CREATIVE_AI_KEYWORD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("מצגת", re.compile(r"(?<![א-ת])(?:[בלהומכש])?מצגת(?![א-ת])")),
    ("מצגות", re.compile(r"(?<![א-ת])(?:[בלהומכש])?מצגות(?![א-ת])")),
    (
        "סרטון ai",
        re.compile(
            r"(?<![א-ת])(?:[בלהומכש])?סרטו(?:ן|נים|ני)[\s\-]+(?:ב[\s\-]?)?"
            r"(?:ai\b|בינה\s+מלאכותית(?![א-ת]))",
            re.IGNORECASE,
        ),
    ),
    ("סרטונים", re.compile(r"(?<![א-ת])(?:[בלהומכש])?סרטונ(?:ים|י)(?![א-ת])")),
    (
        "תמונות ai",
        re.compile(
            r"(?<![א-ת])(?:[בלהומכש])?תמונ(?:ות|ת|ה)[\s\-]+(?:ב[\s\-]?)?"
            r"(?:ai\b|בינה\s+מלאכותית(?![א-ת]))",
            re.IGNORECASE,
        ),
    ),
    ("קליפ", re.compile(r"(?<![א-ת])(?:[בלהומכש])?קליפ(?:ים)?(?![א-ת])")),
    ("עריכת וידאו", re.compile(r"(?<![א-ת])(?:[בלהומכש])?עריכת\s+וידאו(?![א-ת])")),
    ("דף נחיתה", re.compile(r"(?<![א-ת])(?:[בלהומכש])?ד(?:ף|פי)\s+נחיתה(?![א-ת])")),
    ("בניית אתר", re.compile(r"(?<![א-ת])(?:[בלהומכש])?בניית\s+אתר(?:ים)?(?![א-ת])")),
    ("ai video", re.compile(r"\bai[\s\-]+videos?\b", re.IGNORECASE)),
    ("ai images", re.compile(r"\bai[\s\-]+images?\b", re.IGNORECASE)),
    ("presentation", re.compile(r"\bpresentations?\b", re.IGNORECASE)),
    ("pitch deck", re.compile(r"\bpitch\s+decks?\b", re.IGNORECASE)),
    ("landing page", re.compile(r"\blanding\s+pages?\b", re.IGNORECASE)),
    ("video editing", re.compile(r"\bvideo\s+edit(?:ing|or)\b", re.IGNORECASE)),
)

URL_PATTERN = re.compile(
    r"(?:https?://[^\s<>)\]]+|www\.[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
DATA_FORMAT_PATTERN = re.compile(
    r"\b(?:csv|json|xml|html|xlsx?|table|columns?|fields?|headers?|schema|endpoint|"
    r"payload|response|stack\s*trace|traceback|error\s+message|regex)\b",
    re.IGNORECASE,
)
IO_DESCRIPTION_PATTERN = re.compile(
    r"\b(?:input|output|extract|export\s+to|convert\s+.+\s+to|parse|reproduce|expected|"
    r"actual|returns?|transform|fetch\s+.+\s+from|save\s+as)\b",
    re.IGNORECASE,
)
CODE_BLOCK_PATTERN = re.compile(r"```|`[^`\n]{4,}`")


@dataclass(frozen=True, slots=True)
class FilterResult:
    """Decision and diagnostics produced by evaluating a JobPost."""

    accepted: bool
    feasible: bool
    reason: str
    matched_keywords: tuple[str, ...]
    feasibility_signals: tuple[str, ...]


def _check_exclusion_tags(title: str) -> str | None:
    for pattern in EXCLUSION_TAG_PATTERNS:
        if pattern.search(title):
            return f"Excluded by title tag pattern: {pattern.pattern}"
    return None


def _check_spam(combined_text: str) -> str | None:
    for spam_label, pattern in SPAM_PATTERNS:
        if pattern.search(combined_text):
            return f"Excluded as spam ({spam_label})"
    return None


def _check_hebrew_fulltime_exclusions(combined_text: str) -> str | None:
    for exclusion_label, pattern in HEBREW_FULLTIME_EXCLUSION_PATTERNS:
        if pattern.search(combined_text):
            return f"Excluded as salaried/full-time role ({exclusion_label})"
    return None


def _has_hebrew_client_intent(combined_text: str) -> bool:
    for pattern in HEBREW_CLIENT_INTENT_PATTERNS:
        if pattern.search(combined_text):
            return True
    return False


def _check_hebrew_self_promotion(combined_text: str) -> str | None:
    for promo_label, pattern in HEBREW_EXPLICIT_SELF_PROMO_PATTERNS:
        if pattern.search(combined_text):
            return f"Excluded as Hebrew self-promotion ({promo_label})"

    if _has_hebrew_client_intent(combined_text):
        return None

    for promo_label, pattern in HEBREW_SELF_PROMO_PATTERNS:
        if pattern.search(combined_text):
            return f"Excluded as Hebrew self-promotion ({promo_label})"

    return None


def _has_programming_script_keyword(combined_text: str) -> bool:
    sanitized = NON_PROGRAMMING_SCRIPT_PATTERN.sub(" ", combined_text)
    return SCRIPT_KEYWORD_PATTERN.search(sanitized) is not None


def _find_technical_keywords(combined_text: str) -> tuple[str, ...]:
    matched: list[str] = []
    for keyword, pattern in TECHNICAL_KEYWORD_PATTERNS:
        if keyword == "script":
            if _has_programming_script_keyword(combined_text):
                matched.append(keyword)
        elif pattern.search(combined_text):
            matched.append(keyword)
    return tuple(matched)


def _find_creative_ai_keywords(combined_text: str) -> tuple[str, ...]:
    matched: list[str] = []
    for keyword, pattern in CREATIVE_AI_KEYWORD_PATTERNS:
        if pattern.search(combined_text):
            matched.append(keyword)
    return tuple(matched)


def _has_core_technical_keyword(technical_keywords: tuple[str, ...]) -> bool:
    return any(keyword not in GENERIC_NON_CODING_KEYWORDS for keyword in technical_keywords)


def _find_feasibility_signals(post: JobPost) -> tuple[str, ...]:
    signals: list[str] = []
    body = post.body
    combined = f"{post.title}\n{body}"

    if URL_PATTERN.search(body) or URL_PATTERN.search(post.title):
        signals.append("target_url")
    if DATA_FORMAT_PATTERN.search(combined):
        signals.append("data_format")
    if IO_DESCRIPTION_PATTERN.search(combined):
        signals.append("io_description")
    if CODE_BLOCK_PATTERN.search(body):
        signals.append("code_snippet")
    if post.source.startswith("github:") and len(body.strip()) >= 40:
        signals.append("github_issue_details")

    return tuple(signals)


def _is_valid_utc_timestamp(timestamp: float) -> bool:
    if isinstance(timestamp, bool) or not math.isfinite(timestamp) or timestamp <= 0:
        return False
    try:
        datetime.fromtimestamp(timestamp, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return False
    return True


def evaluate_post(
    post: JobPost,
    now_utc: float | None = None,
    max_age_hours: float = DEFAULT_MAX_POST_AGE_HOURS,
) -> FilterResult:
    """Evaluate a job post against exclusion, strict freshness, keyword, and feasibility rules."""
    tag_rejection = _check_exclusion_tags(post.title)
    if tag_rejection is not None:
        return FilterResult(
            accepted=False,
            feasible=False,
            reason=tag_rejection,
            matched_keywords=(),
            feasibility_signals=(),
        )

    combined_text = f"{post.title}\n{post.body}"
    spam_rejection = _check_spam(combined_text)
    if spam_rejection is not None:
        return FilterResult(
            accepted=False,
            feasible=False,
            reason=spam_rejection,
            matched_keywords=(),
            feasibility_signals=(),
        )

    hebrew_role_rejection = _check_hebrew_fulltime_exclusions(combined_text)
    if hebrew_role_rejection is not None:
        return FilterResult(
            accepted=False,
            feasible=False,
            reason=hebrew_role_rejection,
            matched_keywords=(),
            feasibility_signals=(),
        )

    hebrew_self_promo_rejection = _check_hebrew_self_promotion(combined_text)
    if hebrew_self_promo_rejection is not None:
        return FilterResult(
            accepted=False,
            feasible=False,
            reason=hebrew_self_promo_rejection,
            matched_keywords=(),
            feasibility_signals=(),
        )

    if not _is_valid_utc_timestamp(post.created_utc):
        return FilterResult(
            accepted=False,
            feasible=False,
            reason="Missing or invalid post timestamp",
            matched_keywords=(),
            feasibility_signals=(),
        )

    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError(f"max_age_hours must be positive, got {max_age_hours!r}")

    if now_utc is not None:
        reference_now = now_utc
    else:
        reference_now = datetime.now(tz=UTC).timestamp()

    max_age_seconds = max_age_hours * SECONDS_PER_HOUR
    age_seconds = reference_now - post.created_utc
    if age_seconds > max_age_seconds:
        return FilterResult(
            accepted=False,
            feasible=False,
            reason=f"Post older than {max_age_hours:.1f}h",
            matched_keywords=(),
            feasibility_signals=(),
        )

    technical_keywords = _find_technical_keywords(combined_text)
    creative_keywords = _find_creative_ai_keywords(combined_text)
    matched_keywords = tuple(dict.fromkeys((*technical_keywords, *creative_keywords)))
    if not matched_keywords:
        return FilterResult(
            accepted=False,
            feasible=False,
            reason="No technical or creative lead keywords matched",
            matched_keywords=(),
            feasibility_signals=(),
        )

    is_creative_only_lead = bool(creative_keywords) and not _has_core_technical_keyword(
        technical_keywords
    )
    if is_creative_only_lead:
        return FilterResult(
            accepted=True,
            feasible=False,
            reason=(
                f"Matched creative/AI keywords ({', '.join(matched_keywords)}); "
                "routed as manual lead (not a Python Docker POC)"
            ),
            matched_keywords=matched_keywords,
            feasibility_signals=(),
        )

    feasibility_signals = _find_feasibility_signals(post)
    if feasibility_signals:
        feasible = True
        reason = f"Matched keywords ({', '.join(matched_keywords)}) with concrete POC details"
    else:
        feasible = False
        reason = f"Matched keywords ({', '.join(matched_keywords)}) but lacks concrete POC details"

    return FilterResult(
        accepted=True,
        feasible=feasible,
        reason=reason,
        matched_keywords=matched_keywords,
        feasibility_signals=feasibility_signals,
    )
