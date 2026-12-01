"""External job lead source adapters."""

from __future__ import annotations

import html
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Literal, Protocol
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field
from lxml import html as lxml_html

from five08.job_channels import JobPostingType
from five08.job_leads import (
    JobLeadInput,
    existing_job_lead_external_ids,
    reject_unreviewed_irrelevant_job_leads,
    update_existing_job_lead,
    upsert_job_lead,
)
from five08.model_catalog import DEFAULT_OPENAI_FALLBACK_MODEL
from five08.openai_fallback import (
    FallbackOpenAIClient,
    build_openai_compatible_provider_attempts,
    completion_kwargs_for_model,
)
from five08.settings import SharedSettings

try:  # pragma: no cover - dependency is provided by worker runtime.
    from openai import OpenAI as OpenAIClient
except ImportError:  # pragma: no cover
    OpenAIClient = None  # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)

HN_FIREBASE_BASE_URL = "https://hacker-news.firebaseio.com/v0"
HN_ALGOLIA_BASE_URL = "https://hn.algolia.com/api/v1"
HN_WHO_IS_HIRING_SOURCE_KEY = "hackernews_who_is_hiring"
HN_WHO_IS_HIRING_SOURCE_TYPE = "hackernews"
JAPAN_JOB_BOARD_SOURCES = frozenset({"tokyodev", "japan_dev"})
HIMALAYAS_SOURCE_KEY = "himalayas_remote_jobs"
HIMALAYAS_API_URL = "https://himalayas.app/jobs/api/search"
HIMALAYAS_MAX_PAGES = 5
A16Z_SOURCE_KEY = "a16z_talent_network"
SEQUOIA_SOURCE_KEY = "sequoia_portfolio_ats"
A16Z_SEARCH_TERMS = ("contract", "contractor", "freelance", "part-time", "fractional")
SEQUOIA_GREENHOUSE_BOARDS = {"Reddit": "reddit"}
_GIG_TITLE_RE = re.compile(
    r"\b(?:contract(?:or)?|freelanc(?:e|er)|fractional|part[ -]time)\b", re.I
)
_NON_EMPLOYMENT_CONTRACT_RE = re.compile(
    r"\b(?:smart|customer|client|commercial|sales|government|enterprise|"
    r"legal|vendor|procurement)\s+contracts?\b|"
    r"\bcontracts?\s+(?:administrat(?:ion|or)|analy(?:sis|st)|"
    r"manag(?:ement|er)|specialist|counsel|negotiat(?:ion|or)|"
    r"operations|solutions|compliance|officer)\b",
    re.I,
)
_COOP_ROLE_RE = re.compile(
    r"\b(?:"
    r"(?:software|full[ -]?stack|front[ -]?end|back[ -]?end|web|mobile|"
    r"platform|infrastructure|cloud|devops|site reliability|security|"
    r"machine learning|ml|ai|data|analytics|mechanical|electrical|"
    r"systems?)\s+(?:engineer(?:ing)?|developer|architect)|"
    r"engineer(?:ing)?|developer|programmer|sre|devops|"
    r"full[ -]?stack|front[ -]?end|back[ -]?end|data science|"
    r"data\s+(?:scientist|analyst|architect|specialist)|"
    r"(?:product|technical product)\s+(?:manager|designer|lead|owner|analyst)|"
    r"(?:ux|ui|ux/ui|graphic|graphics|visual|brand|web|creative)\s+designer|"
    r"(?:ux|ui|ux/ui)\s+researcher|"
    r"(?:digital|performance|growth|product|content|email|social media)?\s*"
    r"marketing\s+(?:expert|specialist|manager|strategist|consultant|lead)|"
    r"(?:seo|sem|paid media|media buying)\s+"
    r"(?:expert|specialist|manager|strategist|consultant|lead)|"
    r"media\s+(?:buyer|planner)|"
    r"(?:shopify|e[ -]?commerce|amazon marketplace)\s+"
    r"(?:expert|specialist|developer|designer|consultant|manager|lead)|"
    r"(?:tech|technical|engineering)\s+(?:lead|architect)|"
    r"(?:database|db|business intelligence|bi)\s+(?:administrator|analyst|engineer)"
    r")\b",
    re.I,
)
_NON_COOP_ROLE_RE = re.compile(
    r"\b(?:recruit(?:er|ing|ment)|talent acquisition|sourc(?:er|ing)|"
    r"sales|account manager|copywriter|transcri(?:ber|ption)|"
    r"data (?:entry|rater|annotator)|ai trainer|"
    r"nurs(?:e|ing)|physician|therapist|psychologist|counselor)\b",
    re.I,
)


def _title_is_coop_role(title: str) -> bool:
    """Keep explicit technical roles; source descriptions often mention unrelated skills."""
    return any(
        _COOP_ROLE_RE.search(part) and not _NON_COOP_ROLE_RE.search(part)
        for part in re.split(r"[|,;]", title)
    )


def _lead_is_coop_role(source_key: str, title: str, body: str) -> bool:
    """HN's full first line can carry roles beyond its abbreviated display title."""
    if source_key == HN_WHO_IS_HIRING_SOURCE_KEY and body:
        return _title_is_coop_role(body.splitlines()[0])
    return _title_is_coop_role(title)


def _title_is_gig(title: str) -> bool:
    if _FULL_TIME_RE.search(title):
        return False
    return bool(_GIG_TITLE_RE.search(_NON_EMPLOYMENT_CONTRACT_RE.sub("", title)))


def _himalayas_location(job: dict[str, Any]) -> str:
    countries = job.get("locationRestrictions")
    timezones = job.get("timezoneRestrictions")
    parts = [str(value) for value in countries] if isinstance(countries, list) else []
    if isinstance(timezones, list) and timezones:
        offsets = [
            f"UTC{value:+g}" if isinstance(value, int | float) else str(value)
            for value in timezones
        ]
        parts.append(f"UTC offsets: {', '.join(offsets)}")
    return "; ".join(parts) if parts else "Worldwide"


def _curated_lead(
    *,
    source_key: str,
    source_type: str,
    source_url: str,
    title: str,
    organization: str,
    location: str | None,
    apply_url: str,
    posted_at: datetime | None = None,
) -> JobLeadInput:
    tags = ["part-time" if re.search(r"\bpart[ -]time\b", title, re.I) else "contract"]
    remote = bool(location and re.search(r"\bremote\b", location, re.I))
    if remote:
        tags.append("remote")
    body = f"{title} at {organization}. Location: {location or 'unspecified'}. Apply: {apply_url}"
    return JobLeadInput(
        source_key=source_key,
        source_type=source_type,
        external_id=source_url,
        source_url=source_url,
        source_posted_at=posted_at,
        title=title,
        organization=organization,
        body_raw=body,
        body_normalized=body,
        posting_type=JobPostingType.PART_TIME,
        location=location,
        remote=remote,
        apply_url=apply_url,
        tags=tags,
        confidence=0.75,
        metadata={
            "contractor_classification": {
                "is_contractor_friendly": True,
                "posting_type": JobPostingType.PART_TIME.value,
                "tags": tags,
                "confidence": 0.75,
                "confidence_label": "medium",
                "rationale": "Gig employment term appears in the job title; verify during review.",
                "method": "heuristic",
            }
        },
    )


def himalayas_job_is_open(source_url: str, *, timeout_seconds: float = 15.0) -> bool:
    """Use Himalayas' documented single-job endpoint before publishing a lead."""
    parsed = urlsplit(source_url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "himalayas.app"
        or not parsed.path.startswith("/companies/")
    ):
        raise ValueError("Invalid Himalayas job URL")
    request = Request(
        f"https://himalayas.app/jobs/api{parsed.path}",
        headers={"User-Agent": "508-workflows-job-leads/1.0"},
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            return response.status == 200
    except HTTPError as exc:
        if exc.code in {404, 410}:
            return False
        raise


DEFAULT_JOB_LEAD_CLASSIFIER_MODEL = DEFAULT_OPENAI_FALLBACK_MODEL

_OPENROUTER_DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
_DECISION_MIN_PROBABILITY = 0.90
_DECISION_MAX_INPUT_BYTES = 2000
_DECISION_CRITERIA = {
    "full_time": "Regular or permanent full-time employee only, including probation or explicitly excluded contractor options.",
    "part_time": "Freelance, fixed-term, contract-to-hire with a mandatory initial contract, or part-time only, even on a 40-hour schedule.",
    "part_time_or_full_time": "Both regular employment and contract or part-time are available choices when joining.",
    "unknown": "No supported arrangement is stated or only an internship is offered.",
}

_WHO_IS_HIRING_TITLE_RE = re.compile(
    r"^Ask HN: Who is hiring\? \((?P<month>[A-Za-z]+) (?P<year>20\d\d)\)$"
)
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SEEKING_WORK_RE = re.compile(r"^\s*SEEKING\s+WORK\b", re.IGNORECASE)
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)
_FULL_TIME_RE = re.compile(r"\bfull\s*-?\s*time\b", re.IGNORECASE)
_APPLICATION_CONTEXT_RE = re.compile(
    r"\b(?:apply(?:\s+here)?|application(?:\s+link)?|job(?:\s+(?:posting|description))?|"
    r"opening|role)\s*:?\s*$",
    re.IGNORECASE,
)
_CONTACT_CONTEXT_RE = re.compile(
    r"\b(?:apply|(?:direct\s+)?contact(?:\s+(?:to\s+me|us|me))?(?:\s+at)?|"
    r"email(?:\s+(?:us|me|your\s+resume))?(?:\s+(?:at|to))?|"
    r"reach\s+out(?:\s+to)?)\s*:?\s*$",
    re.IGNORECASE,
)
_NEGATED_CONTACT_CONTEXT_RE = re.compile(
    r"\b(?:(?:please\s+)?(?:do\s+not|don't|not\s+to)\s+"
    r"(?:\w+\s+){0,3}(?:contact|email|reach\s+out(?:\s+to)?)|"
    r"(?:please\s+)?(?:do\s+not|don't)\s+email(?:\s+\w+){0,4}"
    r"(?:\s+(?:to|at))?|"
    r"(?:do\s+not|don't)\s+send\s+(?:\w+\s+){0,4}(?:by|via)\s+email\s+(?:to\s+)?|"
    r"(?:cannot|can't|do\s+not|don't)\s+accept\s+applications?\s+"
    r"(?:by|via)\s+email|"
    r"applications?\s+(?:are\s+)?not\s+(?:accepted|received)\s+"
    r"(?:by|via)\s+email|"
    r"not\s+(?:by|via)\s+email|"
    r"no\s+email)\s*:?\s*$",
    re.IGNORECASE,
)
_NEGATED_EMPLOYMENT_PREFIX_RE = re.compile(
    r"\b(?:"
    r"(?:no|without)\s+(?:\w+\s+){0,2}|"
    r"not\s+(?:an?\s+)?|"
    r"(?:not|isn't|aren't|won't|cannot|can't|do\s+not|don't)\s+"
    r"(?:currently\s+)?(?:hire|hiring|offer|offering|accept|consider|allow|"
    r"seek|seeking|look\s+for|looking\s+for|open\s+to)(?:\s+\w+){0,3}|"
    r"no\s+longer\s+(?:hire|hiring|offer|offering|accept|consider|allow|"
    r"seek|seeking|look\s+for|looking\s+for|open\s+to)(?:\s+\w+){0,3}"
    r")\s*$",
    re.IGNORECASE,
)
_NEGATED_EMPLOYMENT_SUFFIX_RE = re.compile(
    r"^(?:\s+\w+){0,4}\s+(?:(?:is|are|will|would|can)\s+)?"
    r"(?:not(?:\s+be)?\s+(?:available|offered|accepted|considered|allowed|open)|"
    r"unavailable|closed)\b",
    re.IGNORECASE,
)
_EMPLOYMENT_CONTRACT_PREFIX_RE = re.compile(
    r"\b(?:open\s+to|available\s+for|seeking|hiring|hire|looking\s+for|either|or)"
    r"(?:\s+\w+){0,3}\s*$",
    re.IGNORECASE,
)
_EMPLOYMENT_CONTRACT_SUFFIX_RE = re.compile(
    r"^(?:\s+\w+){0,3}\s+(?:role|position|job|work|basis|opportunity|"
    r"engagement|hire|engineer|developer|employment|welcome|option|available)\b",
    re.IGNORECASE,
)
_JOB_URL_HINTS = (
    "job",
    "jobs",
    "career",
    "careers",
    "position",
    "role",
    "opening",
    "apply",
    "engineer",
    "developer",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "smartrecruiters.com",
    "notion.site",
)
_APPLICATION_CONTEXT_WINDOW_CHARS = 100
_CONTACT_CONTEXT_WINDOW_CHARS = 80
_EXPLICIT_CONTEXT_SCORE = 100
_MODEL_PROPOSAL_SCORE = 20
_CONTRACT_TERMS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("contract-to-hire", re.compile(r"\bcontract\s*-?\s*to\s*-?\s*hire\b", re.I), 0.35),
    ("contract", re.compile(r"\bcontracts?\b|\bcontractors?\b", re.I), 0.30),
    ("1099", re.compile(r"\b1099\b", re.I), 0.30),
    ("freelance", re.compile(r"\bfreelanc(?:e|er|ers|ing)\b", re.I), 0.30),
    ("consulting", re.compile(r"\bconsult(?:ant|ants|ing)\b", re.I), 0.10),
    ("part-time", re.compile(r"\bpart\s*-?\s*time\b", re.I), 0.20),
    ("fractional", re.compile(r"\bfractional\b", re.I), 0.20),
    (
        "b2b-contracting",
        re.compile(r"\bB2B\s+(?:contracting|engagement)\b", re.I),
        0.25,
    ),
    ("b2b", re.compile(r"\bB2B\b(?!\s+(?:contracting|engagement))", re.I), 0.15),
    ("deel", re.compile(r"\bDeel\b", re.I), 0.10),
)


class JobLeadSource(Protocol):
    """Contract for source adapters that produce job lead candidates."""

    source_key: str

    def collect(self) -> list[JobLeadInput]:
        """Return current leads from the source."""


@dataclass(frozen=True)
class JobLeadClassification:
    """Contractor-friendliness classification for one external lead."""

    is_contractor_friendly: bool
    posting_type: JobPostingType
    tags: list[str]
    confidence: float
    confidence_label: Literal["high", "medium", "low"]
    rationale: str
    method: Literal["decision_model", "llm", "heuristic", "source"]
    apply_url: str | None = None
    contact_email: str | None = None


class JobLeadLLMClassificationResponse(BaseModel):
    """Schema-backed model response for contractor-friendly lead detection."""

    model_config = ConfigDict(extra="ignore")

    is_contractor_friendly: bool
    posting_type: Literal[
        "part_time",
        "full_time",
        "part_time_or_full_time",
        "unknown",
    ] = "unknown"
    tags: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    confidence_label: Literal["high", "medium", "low"] = "low"
    rationale: str = ""
    apply_url: str | None = None
    contact_email: str | None = None


class _EmploymentDecision(BaseModel):
    type: Literal["choice"]
    choice: JobPostingType
    probabilities: dict[JobPostingType, float]


class _EmploymentDecisionResponse(BaseModel):
    answers: dict[str, _EmploymentDecision]
    truncated: bool = False


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"p", "br", "li"}:
            self._parts.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self._parts.append(f" {href} ")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def text(self) -> str:
        text = html.unescape("".join(self._parts))
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


@dataclass(frozen=True)
class HackerNewsThread:
    """HN monthly Who is hiring thread metadata."""

    story_id: int
    title: str
    created_at: datetime | None
    descendants: int | None = None


@dataclass
class HackerNewsThreadScrapeReport:
    """Observable collection counts for one monthly HN thread."""

    thread: HackerNewsThread
    potential_gigs_scraped: int = 0
    included: int = 0
    filtered_empty: int = 0
    filtered_seeking_work: int = 0
    filtered_not_contractor_friendly: int = 0
    filtered_irrelevant_role: int = 0

    @property
    def filtered_out(self) -> int:
        return (
            self.filtered_empty
            + self.filtered_seeking_work
            + self.filtered_not_contractor_friendly
            + self.filtered_irrelevant_role
        )

    def payload(self) -> dict[str, Any]:
        created_at = self.thread.created_at
        return {
            "story_id": self.thread.story_id,
            "title": self.thread.title,
            "url": f"https://news.ycombinator.com/item?id={self.thread.story_id}",
            "created_at": created_at.isoformat() if created_at is not None else None,
            "comments_reported": self.thread.descendants,
            "potential_gigs_scraped": self.potential_gigs_scraped,
            "included": self.included,
            "filtered_out": self.filtered_out,
            "filter_reasons": {
                "empty": self.filtered_empty,
                "seeking_work": self.filtered_seeking_work,
                "not_contractor_friendly": self.filtered_not_contractor_friendly,
                "irrelevant_role": self.filtered_irrelevant_role,
            },
        }


class HackerNewsClient:
    """Small HN API client using Algolia for search/tree and Firebase for freshness."""

    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self.timeout_seconds = timeout_seconds

    def _get_json(self, url: str) -> dict[str, Any]:
        request = Request(url, headers={"User-Agent": "508-workflows-job-leads/1.0"})
        with urlopen(request, timeout=self.timeout_seconds) as response:
            return json.loads(response.read().decode("utf-8"))

    def get_item(self, item_id: int) -> dict[str, Any]:
        return self._get_json(f"{HN_FIREBASE_BASE_URL}/item/{item_id}.json")

    def get_algolia_item_tree(self, item_id: int) -> dict[str, Any]:
        return self._get_json(f"{HN_ALGOLIA_BASE_URL}/items/{item_id}")

    def search_who_is_hiring_threads(
        self, *, hits_per_page: int = 12
    ) -> list[HackerNewsThread]:
        params = urlencode(
            {
                "tags": "story,author_whoishiring",
                "query": '"Who is hiring?"',
                "hitsPerPage": str(hits_per_page),
            }
        )
        payload = self._get_json(f"{HN_ALGOLIA_BASE_URL}/search_by_date?{params}")
        threads: list[HackerNewsThread] = []
        for hit in payload.get("hits", []):
            title = str(hit.get("title") or "")
            if not _WHO_IS_HIRING_TITLE_RE.match(title):
                continue
            story_id = int(hit["objectID"])
            created_at = _parse_datetime(hit.get("created_at"))
            threads.append(
                HackerNewsThread(
                    story_id=story_id,
                    title=title,
                    created_at=created_at,
                    descendants=hit.get("num_comments"),
                )
            )
        return threads


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def html_to_text(raw_html: str | None) -> str:
    """Convert HN/Algolia comment HTML into normalized text."""
    parser = _TextExtractor()
    parser.feed(raw_html or "")
    return parser.text()


def _url_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    for match in _URL_RE.finditer(text):
        raw_candidate = match.group(0)
        if raw_candidate.endswith(("...", "…")):
            continue
        candidate = raw_candidate.rstrip(".,);]}")
        if candidate in candidates:
            continue
        candidates.append(candidate)
    return candidates


def _email_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    normalized_candidates: set[str] = set()
    for match in _EMAIL_RE.finditer(text):
        candidate = match.group(0)
        normalized = candidate.casefold()
        if normalized in normalized_candidates:
            continue
        normalized_candidates.add(normalized)
        candidates.append(candidate)
    return candidates


def _preferred_apply_url(text: str, proposed: str | None = None) -> str | None:
    candidates = _url_candidates(text)
    if not candidates:
        return None
    proposed_value = str(proposed or "").strip().rstrip(".,);]}")
    if proposed_value not in candidates:
        proposed_value = ""

    def score(candidate: str) -> tuple[int, int, int, int]:
        start = text.find(candidate)
        prefix = text[max(0, start - _APPLICATION_CONTEXT_WINDOW_CHARS) : start]
        parsed = urlsplit(candidate)
        searchable = f"{parsed.netloc}{parsed.path}".casefold()
        has_specific_path = parsed.path not in {"", "/"}
        has_job_hint = any(hint in searchable for hint in _JOB_URL_HINTS)
        return (
            int(has_job_hint),
            int(has_specific_path),
            int(candidate == proposed_value),
            int(bool(_APPLICATION_CONTEXT_RE.search(prefix))),
        )

    return max(candidates, key=score)


def _preferred_contact_email(text: str, proposed: str | None = None) -> str | None:
    candidates = _email_candidates(text)
    if not candidates:
        return None
    proposed_value = str(proposed or "").strip().casefold()
    candidate_values = {candidate.casefold() for candidate in candidates}
    if proposed_value not in candidate_values:
        proposed_value = ""

    def score(candidate: str) -> int:
        start = text.casefold().find(candidate.casefold())
        prefix = text[max(0, start - _CONTACT_CONTEXT_WINDOW_CHARS) : start]
        if _NEGATED_CONTACT_CONTEXT_RE.search(prefix):
            return -1
        value = _EXPLICIT_CONTEXT_SCORE if _CONTACT_CONTEXT_RE.search(prefix) else 0
        if candidate.casefold() == proposed_value:
            value += _MODEL_PROPOSAL_SCORE
        return value

    selected = max(candidates, key=score)
    selected_score = score(selected)
    if selected_score > 0 or (selected_score == 0 and len(candidates) == 1):
        return selected
    return None


def _split_header(text: str) -> list[str]:
    first_line = text.splitlines()[0] if text.splitlines() else text
    return [part.strip() for part in first_line.split("|") if part.strip()]


def _employment_match_is_negated(text: str, match: re.Match[str]) -> bool:
    prefix = text[max(0, match.start() - 60) : match.start()]
    suffix = text[match.end() : match.end() + 60]
    return bool(
        _NEGATED_EMPLOYMENT_PREFIX_RE.search(prefix)
        or _NEGATED_EMPLOYMENT_SUFFIX_RE.search(suffix)
    )


def _contract_match_is_employment(text: str, match: re.Match[str]) -> bool:
    if "contractor" in match.group(0).casefold():
        return True

    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    relative_start = match.start() - line_start
    relative_end = match.end() - line_start
    segment_start = line.rfind("|", 0, relative_start) + 1
    segment_end = line.find("|", relative_end)
    if segment_end == -1:
        segment_end = len(line)
    segment = line[segment_start:segment_end].strip()
    if re.match(
        r"b2b\s+(?:contracting|engagement)\s*(?:$|[.:\-–—])",
        segment,
        re.IGNORECASE,
    ):
        return True
    if re.match(
        r"(?:(?:b2b|consulting)\s+)?"
        r"(?:(?:\d+|one|two|three|four|five|six|twelve)\s*[- ]?\s*"
        r"(?:day|week|month|year)s?\s+)?contracts?\s*(?:$|[.:\-–—])",
        segment,
        re.IGNORECASE,
    ):
        return True

    prefix = text[max(0, match.start() - 100) : match.start()]
    suffix = text[match.end() : match.end() + 60]
    return bool(
        _EMPLOYMENT_CONTRACT_PREFIX_RE.search(prefix)
        or _EMPLOYMENT_CONTRACT_SUFFIX_RE.search(suffix)
        or re.search(
            r"\b(?:work(?:ing)?\s+with\s+us|join(?:ing)?\s+us)\s+on"
            r"(?:\s+(?:an?|the))?(?:\s+\w+){0,3}\s*$",
            prefix,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:hire|hiring|seek|seeking|look\s+for|looking\s+for|need|"
            r"needing|want|wanted|wanting)\b(?:(?![.!?|\n]).){0,70}"
            r"\b(?:on|for)(?:\s+(?:an?|the))?(?:\s+\w+){0,5}\s*$",
            prefix,
            re.IGNORECASE,
        )
    )


def _contract_tags_and_confidence(text: str) -> tuple[list[str], float]:
    tags: list[str] = []
    confidence = 0.0
    for tag, pattern, weight in _CONTRACT_TERMS:
        matches = [
            match
            for match in pattern.finditer(text)
            if not _employment_match_is_negated(text, match)
        ]
        if tag in {"contract", "b2b-contracting"}:
            matches = [
                match
                for match in matches
                if _contract_match_is_employment(text, match)
                and (
                    tag != "contract"
                    or not re.search(
                        r"\b(?:customer|client|commercial|sales|government|enterprise)\s+$",
                        text[max(0, match.start() - 40) : match.start()],
                        re.IGNORECASE,
                    )
                )
            ]
        if matches:
            tags.append(tag)
            confidence += weight
    if len(tags) >= 2:
        confidence += 0.15
    return sorted(set(tags)), min(confidence, 1.0)


def _confidence_label(confidence: float) -> Literal["high", "medium", "low"]:
    if confidence >= 0.75:
        return "high"
    if confidence >= 0.45:
        return "medium"
    return "low"


def classify_contractor_lead(comment_text: str) -> tuple[bool, list[str], float]:
    """Return whether a HN job post looks contractor-friendly."""
    classification = classify_contractor_lead_heuristic(comment_text)
    return (
        classification.is_contractor_friendly,
        classification.tags,
        classification.confidence,
    )


def classify_contractor_lead_heuristic(comment_text: str) -> JobLeadClassification:
    """Return a deterministic fallback contractor-friendly classification."""
    if _SEEKING_WORK_RE.search(comment_text):
        return JobLeadClassification(
            is_contractor_friendly=False,
            posting_type=JobPostingType.UNKNOWN,
            tags=[],
            confidence=0.0,
            confidence_label="low",
            rationale="Post is a SEEKING WORK comment, not an employer lead.",
            method="heuristic",
            apply_url=_preferred_apply_url(comment_text),
            contact_email=_preferred_contact_email(comment_text),
        )
    tags, confidence = _contract_tags_and_confidence(comment_text)
    has_part_time_or_contract = bool(tags) and confidence >= 0.20
    has_full_time = any(
        not _employment_match_is_negated(comment_text, match)
        for match in _FULL_TIME_RE.finditer(comment_text)
    )
    if has_full_time and has_part_time_or_contract:
        posting_type = JobPostingType.PART_TIME_OR_FULL_TIME
    elif has_full_time:
        posting_type = JobPostingType.FULL_TIME
    elif has_part_time_or_contract:
        posting_type = JobPostingType.PART_TIME
    else:
        posting_type = JobPostingType.UNKNOWN
    if has_full_time:
        tags = sorted({*tags, "full-time"})
        confidence = max(confidence, 0.85)
    is_lead = posting_type in {
        JobPostingType.PART_TIME,
        JobPostingType.PART_TIME_OR_FULL_TIME,
    }
    if posting_type is JobPostingType.FULL_TIME:
        rationale = "Explicit full-time employment with no contract option."
    elif posting_type is JobPostingType.PART_TIME_OR_FULL_TIME:
        rationale = "Explicitly allows full-time and part-time or contract work."
    elif tags:
        rationale = f"Matched part-time or contract terms: {', '.join(tags)}."
    else:
        rationale = "No part-time, contract, or full-time terms were matched."
    return JobLeadClassification(
        is_contractor_friendly=is_lead,
        posting_type=posting_type,
        tags=tags,
        confidence=confidence,
        confidence_label=_confidence_label(confidence),
        rationale=rationale,
        method="heuristic",
        apply_url=_preferred_apply_url(comment_text),
        contact_email=_preferred_contact_email(comment_text),
    )


class JobLeadClassifier:
    """Classify unstructured listings with optional decision-model triage."""

    def __init__(
        self,
        *,
        settings: SharedSettings,
        client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.client = client if client is not None else _build_llm_client(settings)
        self.decision_model = _clean(getattr(settings, "job_lead_decision_model", None))
        self.decision_api_key = _clean(getattr(settings, "openrouter_api_key", None))

    def classify(self, comment_text: str) -> JobLeadClassification:
        if _SEEKING_WORK_RE.search(comment_text):
            return classify_contractor_lead_heuristic(comment_text)
        if (
            self.decision_model
            and self.decision_api_key
            and getattr(self.settings, "job_lead_classifier_enabled", True)
            and len(comment_text.encode("utf-8")) <= _DECISION_MAX_INPUT_BYTES
        ):
            try:
                decision = self._classify_with_decision_model(
                    comment_text, self.decision_model, self.decision_api_key
                )
                if decision is not None:
                    return decision
            except (OSError, KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "Job lead decision model %s failed (%s)",
                    self.decision_model,
                    type(exc).__name__,
                )
        if self.client is not None:
            try:
                return self._classify_with_llm(comment_text)
            except Exception as exc:
                logger.warning("Job lead LLM classification failed: %s", exc)
        return classify_contractor_lead_heuristic(comment_text)

    def _classify_with_decision_model(
        self, text: str, model: str, api_key: str
    ) -> JobLeadClassification | None:
        request = Request(
            _OPENROUTER_DECISIONS_URL,
            data=json.dumps(
                {
                    "model": model,
                    "state": text,
                    "questions": {
                        "employment": {
                            "type": "choice",
                            "criteria": _DECISION_CRITERIA,
                            "instructions": (
                                "Classify the employment offered when joining this role. "
                                "Ignore contracts with customers and possible future conversion."
                            ),
                        }
                    },
                }
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )
        timeout = min(
            2.0,
            float(getattr(self.settings, "job_lead_classifier_timeout_seconds", 8.0)),
        )
        with urlopen(request, timeout=timeout) as response:
            payload = _EmploymentDecisionResponse.model_validate_json(response.read())
        if payload.truncated:
            return None
        answer = payload.answers["employment"]
        posting_type = answer.choice
        probabilities = answer.probabilities
        if (
            posting_type not in {JobPostingType.PART_TIME, JobPostingType.FULL_TIME}
            or probabilities.keys() != _DECISION_CRITERIA.keys()
            or any(not 0 <= value <= 1 for value in probabilities.values())
            or not math.isclose(sum(probabilities.values()), 1.0, abs_tol=0.01)
        ):
            return None
        probability = probabilities[posting_type]
        if probability < _DECISION_MIN_PROBABILITY or probability != max(
            probabilities.values()
        ):
            return None
        heuristic = classify_contractor_lead_heuristic(text)
        if heuristic.posting_type not in {posting_type, JobPostingType.UNKNOWN}:
            return None
        return JobLeadClassification(
            is_contractor_friendly=posting_type is JobPostingType.PART_TIME,
            posting_type=posting_type,
            tags=heuristic.tags if heuristic.posting_type is posting_type else [],
            confidence=probability,
            confidence_label="high",
            rationale=f"Employment type classified by {model}.",
            method="decision_model",
            apply_url=heuristic.apply_url,
            contact_email=heuristic.contact_email,
        )

    @staticmethod
    def _messages(comment_text: str) -> list[dict[str, Any]]:
        return [
            {
                "role": "system",
                "content": (
                    "You classify job listings and Hacker News 'Who is hiring?' employer posts for "
                    "508.dev job-lead review. Return JSON only. A contractor-friendly "
                    "lead explicitly allows contract, contractor, 1099, freelance, "
                    "consulting, fractional, part-time, B2B contracting, or both "
                    "full-time and contract arrangements. Reject full-time employee-only "
                    "roles as contractor leads while still labeling them full_time. "
                    "Ignore generic company B2B descriptions, replies, and SEEKING WORK "
                    "comments. Use unknown when employment terms are absent. Prefer "
                    "explicit evidence over inference. Tags must be "
                    "short lowercase evidence labels such as contract, 1099, freelance, "
                    "consulting, fractional, part-time, full-time, b2b-contracting, "
                    "remote. Also return the best application URL and direct contact "
                    "email copied exactly from the post, or null when absent. Prefer a "
                    "role-specific application page over a company homepage. "
                    f"Choose posting_type using these definitions: {json.dumps(_DECISION_CRITERIA)}"
                ),
            },
            {
                "role": "user",
                "content": f"Classify this job listing:\n\n{comment_text[:12000]}",
            },
        ]

    @staticmethod
    def _coerce_message_content_to_text(value: Any) -> str | None:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return None

    def _classify_with_llm(self, comment_text: str) -> JobLeadClassification:
        client = self.client
        if client is None:
            raise RuntimeError("Job lead LLM client is unavailable")
        model = _classifier_model(self.settings)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": self._messages(comment_text),
            "max_tokens": 700,
            "temperature": 0,
        }
        if not isinstance(client, FallbackOpenAIClient):
            kwargs = completion_kwargs_for_model(kwargs, model)
        if _supports_structured_output(client):
            response = client.beta.chat.completions.parse(
                **kwargs,
                response_format=JobLeadLLMClassificationResponse,
            )
            parsed_model = _parsed_message_model(response)
            if parsed_model is None:
                raise ValueError("Empty structured job lead classification response")
            return _classification_from_llm_response(parsed_model, comment_text)

        response = client.chat.completions.create(
            **kwargs,
            response_format={"type": "json_object"},
        )
        raw_content = self._coerce_message_content_to_text(
            _first_message_content(response)
        )
        if not raw_content:
            raise ValueError("Empty job lead classification response")
        return _classification_from_llm_response(
            JobLeadLLMClassificationResponse.model_validate_json(raw_content),
            comment_text,
        )


def _clean(value: object) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def _classifier_model(settings: SharedSettings) -> str:
    return (
        _clean(getattr(settings, "job_lead_classifier_model", None))
        or _clean(getattr(settings, "agent_fast_model", None))
        or _clean(getattr(settings, "agent_fallback_model", None))
        or _clean(getattr(settings, "openai_model", None))
        or DEFAULT_JOB_LEAD_CLASSIFIER_MODEL
    )


def _fireworks_classifier_model(settings: SharedSettings) -> str | None:
    explicit_fast = _clean(getattr(settings, "agent_fast_model", None))
    if explicit_fast:
        return explicit_fast
    classifier_model = _classifier_model(settings)
    if classifier_model.startswith(("accounts/fireworks/", "fireworks/")):
        return classifier_model
    return None


def _openrouter_classifier_model(settings: SharedSettings) -> str | None:
    explicit_fast = _clean(getattr(settings, "agent_fast_model", None))
    if explicit_fast:
        return explicit_fast
    classifier_model = _classifier_model(settings)
    if classifier_model.startswith(("openai/", "openrouter/")):
        return classifier_model
    return None


def _build_llm_client(settings: SharedSettings) -> Any | None:
    if getattr(settings, "job_lead_classifier_enabled", True) is False:
        return None
    if OpenAIClient is None:
        return None
    providers = build_openai_compatible_provider_attempts(
        primary_model=_classifier_model(settings),
        primary_api_key=_clean(getattr(settings, "agent_fast_api_key", None))
        or _clean(getattr(settings, "openai_api_key", None)),
        primary_base_url=_clean(getattr(settings, "agent_fast_base_url", None))
        or _clean(getattr(settings, "openai_base_url", None)),
        openai_direct_api_key=_clean(getattr(settings, "openai_direct_api_key", None))
        or _clean(getattr(settings, "openai_api_key_direct", None)),
        openai_direct_base_url=_clean(
            getattr(settings, "openai_direct_base_url", None)
        ),
        openai_direct_model=_clean(getattr(settings, "openai_direct_model", None))
        or _clean(getattr(settings, "agent_fallback_model", None)),
        fireworks_api_key=_clean(getattr(settings, "fireworks_api_key", None)),
        fireworks_model=_fireworks_classifier_model(settings),
        openrouter_api_key=_clean(getattr(settings, "openrouter_api_key", None)),
        openrouter_model=_openrouter_classifier_model(settings),
    )
    if not providers:
        return None
    return FallbackOpenAIClient(
        providers=providers,
        client_factory=OpenAIClient,
        timeout_seconds=float(
            getattr(settings, "job_lead_classifier_timeout_seconds", 8.0) or 8.0
        ),
    )


def _supports_structured_output(client: Any) -> bool:
    beta = getattr(client, "beta", None)
    chat = getattr(beta, "chat", None)
    completions = getattr(chat, "completions", None)
    return hasattr(completions, "parse")


def _parsed_message_model(response: Any) -> JobLeadLLMClassificationResponse | None:
    choices = getattr(response, "choices", None)
    first_choice = choices[0] if choices else None
    message = getattr(first_choice, "message", None)
    parsed = getattr(message, "parsed", None) if message else None
    if isinstance(parsed, JobLeadLLMClassificationResponse):
        return parsed
    if parsed is not None:
        return JobLeadLLMClassificationResponse.model_validate(parsed)
    return None


def _first_message_content(response: Any) -> Any:
    choices = getattr(response, "choices", None)
    first_choice = choices[0] if choices else None
    message = getattr(first_choice, "message", None)
    return getattr(message, "content", None) if message else None


def _classification_from_llm_response(
    response: JobLeadLLMClassificationResponse,
    comment_text: str,
) -> JobLeadClassification:
    tags = sorted(
        {
            tag.strip().casefold()
            for tag in response.tags
            if isinstance(tag, str) and tag.strip()
        }
    )
    posting_type = JobPostingType(response.posting_type)
    return JobLeadClassification(
        is_contractor_friendly=response.is_contractor_friendly
        and posting_type
        in {JobPostingType.PART_TIME, JobPostingType.PART_TIME_OR_FULL_TIME},
        posting_type=posting_type,
        tags=tags,
        confidence=max(0.0, min(1.0, float(response.confidence))),
        confidence_label=response.confidence_label,
        rationale=response.rationale.strip()[:500],
        method="llm",
        apply_url=_preferred_apply_url(comment_text, response.apply_url),
        contact_email=_preferred_contact_email(comment_text, response.contact_email),
    )


def _classification_metadata(
    classification: JobLeadClassification,
) -> dict[str, Any]:
    return {
        "contractor_classification": {
            "is_contractor_friendly": classification.is_contractor_friendly,
            "posting_type": classification.posting_type.value,
            "tags": classification.tags,
            "confidence": classification.confidence,
            "confidence_label": classification.confidence_label,
            "rationale": classification.rationale,
            "method": classification.method,
            "contact_email": classification.contact_email,
        }
    }


def _lead_from_hn_comment(
    *,
    story_id: int,
    story_title: str,
    comment: dict[str, Any],
    classifier: JobLeadClassifier | None = None,
    include_non_contractor: bool = False,
) -> JobLeadInput | None:
    text = html_to_text(comment.get("text"))
    if not text:
        return None
    if _SEEKING_WORK_RE.search(text):
        return None
    classification = (
        classifier.classify(text)
        if classifier is not None
        else classify_contractor_lead_heuristic(text)
    )
    if not classification.is_contractor_friendly and not include_non_contractor:
        return None

    header_parts = _split_header(text)
    organization = header_parts[0] if header_parts else None
    title = " | ".join(header_parts[:4]) if header_parts else text[:120]
    if len(title) > 240:
        title = f"{title[:237]}..."
    location = None
    for part in header_parts[1:]:
        if any(
            token in part.casefold()
            for token in ("remote", "onsite", "hybrid", "us", "eu", "nyc", "sf")
        ):
            location = part
            break
    comment_id = str(comment["id"])
    comment_url = f"https://news.ycombinator.com/item?id={comment_id}"
    metadata = {
        "hn_story_id": story_id,
        "hn_story_title": story_title,
        "hn_author": comment.get("author"),
        "hn_parent_id": comment.get("parent_id"),
        **_classification_metadata(classification),
    }
    return JobLeadInput(
        source_key=HN_WHO_IS_HIRING_SOURCE_KEY,
        source_type=HN_WHO_IS_HIRING_SOURCE_TYPE,
        external_id=comment_id,
        external_parent_id=str(story_id),
        source_url=comment_url,
        source_posted_at=_parse_datetime(comment.get("created_at")),
        title=title,
        organization=organization,
        body_raw=str(comment.get("text") or ""),
        body_normalized=text,
        posting_type=classification.posting_type,
        location=location,
        remote=bool(_REMOTE_RE.search(text)) if text else None,
        apply_url=classification.apply_url or _preferred_apply_url(text),
        tags=classification.tags,
        confidence=classification.confidence,
        metadata=metadata,
    )


class HackerNewsWhoIsHiringLeadSource:
    """Scrape contractor-friendly posts from monthly HN Who is hiring threads."""

    source_key = HN_WHO_IS_HIRING_SOURCE_KEY

    def __init__(
        self,
        *,
        client: HackerNewsClient | None = None,
        classifier: JobLeadClassifier | None = None,
        story_id: int | None = None,
        include_latest: bool = True,
        include_non_contractor: bool = False,
    ) -> None:
        self.client = client or HackerNewsClient()
        self.classifier = classifier
        self.story_id = story_id
        self.include_latest = include_latest
        self.include_non_contractor = include_non_contractor
        self._thread_reports: list[HackerNewsThreadScrapeReport] = []
        self.irrelevant_external_ids: set[str] = set()

    def discover_threads(self) -> list[HackerNewsThread]:
        if self.story_id is not None:
            item = self.client.get_item(self.story_id)
            return [
                HackerNewsThread(
                    story_id=self.story_id,
                    title=str(item.get("title") or f"HN item {self.story_id}"),
                    created_at=_parse_datetime(item.get("time")),
                    descendants=item.get("descendants"),
                )
            ]
        threads = self.client.search_who_is_hiring_threads(hits_per_page=6)
        return threads[:1] if self.include_latest else threads

    def collect(self) -> list[JobLeadInput]:
        leads: list[JobLeadInput] = []
        self._thread_reports = []
        self.irrelevant_external_ids = set()
        for thread in self.discover_threads():
            tree = self.client.get_algolia_item_tree(thread.story_id)
            children = tree.get("children") or []
            report = HackerNewsThreadScrapeReport(thread=thread)
            for child in children:
                if not isinstance(child, dict):
                    continue
                if child.get("parent_id") != thread.story_id:
                    continue
                report.potential_gigs_scraped += 1
                text = html_to_text(child.get("text"))
                if not text:
                    report.filtered_empty += 1
                    continue
                if _SEEKING_WORK_RE.search(text):
                    report.filtered_seeking_work += 1
                    continue
                lead = _lead_from_hn_comment(
                    story_id=thread.story_id,
                    story_title=thread.title,
                    comment=child,
                    classifier=self.classifier,
                    include_non_contractor=self.include_non_contractor,
                )
                if lead is None:
                    report.filtered_not_contractor_friendly += 1
                    continue
                if not _lead_is_coop_role(
                    self.source_key, lead.title, lead.body_normalized
                ):
                    report.filtered_irrelevant_role += 1
                    self.irrelevant_external_ids.add(lead.external_id)
                    continue
                classification = (lead.metadata or {}).get(
                    "contractor_classification", {}
                )
                if classification.get("is_contractor_friendly") is True:
                    report.included += 1
                else:
                    report.filtered_not_contractor_friendly += 1
                leads.append(lead)
            self._thread_reports.append(report)
        return leads

    def collection_report(self) -> dict[str, Any]:
        """Return thread discovery and filtering counts from the last collection."""
        filter_reasons = {
            "empty": sum(report.filtered_empty for report in self._thread_reports),
            "seeking_work": sum(
                report.filtered_seeking_work for report in self._thread_reports
            ),
            "not_contractor_friendly": sum(
                report.filtered_not_contractor_friendly
                for report in self._thread_reports
            ),
            "irrelevant_role": sum(
                report.filtered_irrelevant_role for report in self._thread_reports
            ),
        }
        return {
            "thread_found": bool(self._thread_reports),
            "threads": [report.payload() for report in self._thread_reports],
            "potential_gigs_scraped": sum(
                report.potential_gigs_scraped for report in self._thread_reports
            ),
            "included": sum(report.included for report in self._thread_reports),
            "filtered_out": sum(report.filtered_out for report in self._thread_reports),
            "filter_reasons": filter_reasons,
        }


class HimalayasRemoteJobsLeadSource:
    """Collect recent contractor and part-time roles from the public jobs API."""

    source_key = HIMALAYAS_SOURCE_KEY

    def __init__(
        self, *, timeout_seconds: float = 15.0, max_pages: int = HIMALAYAS_MAX_PAGES
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.max_pages = max_pages
        self.scanned = 0
        self.expired = 0
        self.irrelevant_role = 0
        self.irrelevant_external_ids: set[str] = set()
        self.pages = 0
        self.included = 0
        self.incomplete = False
        self.incomplete_reason: str | None = None

    def collect(self) -> list[JobLeadInput]:
        leads: list[JobLeadInput] = []
        seen: set[str] = set()
        self.scanned = 0
        self.expired = 0
        self.irrelevant_role = 0
        self.irrelevant_external_ids = set()
        self.pages = 0
        self.included = 0
        self.incomplete = False
        self.incomplete_reason = None
        now = datetime.now(timezone.utc)
        for page in range(1, self.max_pages + 1):
            params = urlencode(
                {
                    "employment_type": "Contractor,Part Time",
                    "sort": "recent",
                    "page": page,
                }
            )
            request = Request(
                f"{HIMALAYAS_API_URL}?{params}",
                headers={"User-Agent": "508-workflows-job-leads/1.0"},
            )
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    payload = json.load(response)
                jobs = payload.get("jobs")
                if not isinstance(jobs, list):
                    raise ValueError("Himalayas jobs API returned an invalid jobs list")
            except Exception as exc:
                if self.pages == 0:
                    raise
                logger.warning(
                    "Himalayas page %s failed after %s completed pages: %s",
                    page,
                    self.pages,
                    exc,
                )
                self.incomplete = True
                self.incomplete_reason = (
                    f"Page {page} could not be loaded. Retry the sync."
                )
                break
            self.pages += 1
            if not jobs:
                break
            for job in jobs:
                self.scanned += 1
                if not isinstance(job, dict):
                    continue
                guid = job.get("guid")
                apply_url = job.get("applicationLink")
                title = job.get("title")
                employment_type = job.get("employmentType")
                expiry = _parse_datetime(job.get("expiryDate"))
                if expiry is not None and expiry <= now:
                    self.expired += 1
                    continue
                if (
                    not isinstance(guid, str)
                    or not isinstance(apply_url, str)
                    or not isinstance(title, str)
                    or employment_type not in {"Contractor", "Part Time"}
                    or urlsplit(guid).scheme != "https"
                    or urlsplit(guid).hostname != "himalayas.app"
                    or urlsplit(apply_url).scheme != "https"
                    or urlsplit(apply_url).hostname != "himalayas.app"
                    or guid in seen
                ):
                    continue
                seen.add(guid)
                if not _title_is_coop_role(title):
                    self.irrelevant_role += 1
                    self.irrelevant_external_ids.add(guid)
                    continue
                body_raw = str(job.get("description") or job.get("excerpt") or "")
                body = html_to_text(body_raw)
                posting_type = JobPostingType.PART_TIME
                location = _himalayas_location(job)
                leads.append(
                    JobLeadInput(
                        source_key=self.source_key,
                        source_type="himalayas",
                        external_id=guid,
                        source_url=guid,
                        source_posted_at=_parse_datetime(job.get("pubDate")),
                        title=title,
                        organization=str(job.get("companyName") or "") or None,
                        body_raw=body_raw,
                        body_normalized=body,
                        posting_type=posting_type,
                        location=location,
                        remote=True,
                        apply_url=apply_url,
                        tags=[
                            "remote",
                            "contract"
                            if employment_type == "Contractor"
                            else "part-time",
                        ],
                        confidence=1.0,
                        metadata={
                            "himalayas_expiry_date": expiry.isoformat()
                            if expiry
                            else None,
                            "himalayas_location_restrictions": job.get(
                                "locationRestrictions"
                            ),
                            "himalayas_timezone_restrictions": job.get(
                                "timezoneRestrictions"
                            ),
                            "contractor_classification": {
                                "is_contractor_friendly": True,
                                "posting_type": posting_type.value,
                                "tags": [
                                    "contract"
                                    if employment_type == "Contractor"
                                    else "part-time"
                                ],
                                "confidence": 1.0,
                                "confidence_label": "high",
                                "rationale": f"Himalayas employmentType is {employment_type}.",
                                "method": "heuristic",
                            },
                        },
                    )
                )
                self.included += 1
            if len(jobs) < 20:
                break
        return leads

    def collection_report(self) -> dict[str, Any]:
        return {
            "potential_gigs_scraped": self.scanned,
            "included": self.included,
            "filtered_out": self.scanned - self.included,
            "filter_reasons": {
                "expired": self.expired,
                "irrelevant_role": self.irrelevant_role,
                "invalid_or_duplicate": self.scanned
                - self.included
                - self.expired
                - self.irrelevant_role,
            },
            "pages_scanned": self.pages,
            "incomplete": self.incomplete,
            "incomplete_reason": self.incomplete_reason,
        }


class A16zTalentLeadSource:
    """Collect title-explicit gigs from bounded public a16z search results."""

    source_key = A16Z_SOURCE_KEY

    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self.timeout_seconds = timeout_seconds
        self.scanned = 0
        self.included = 0
        self.irrelevant_role = 0
        self.irrelevant_external_ids: set[str] = set()

    def collect(self) -> list[JobLeadInput]:
        leads: list[JobLeadInput] = []
        seen: set[str] = set()
        self.scanned = self.included = self.irrelevant_role = 0
        self.irrelevant_external_ids = set()
        for term in A16Z_SEARCH_TERMS:
            request = Request(
                f"https://jobs.a16z.com/jobs?{urlencode({'q': term})}",
                headers={"User-Agent": "508-workflows-job-leads/1.0"},
            )
            with urlopen(request, timeout=self.timeout_seconds) as response:
                document = lxml_html.fromstring(response.read())
            cards = document.xpath("//article[.//h2/a]")
            if not cards:
                if document.xpath(
                    "//p[normalize-space()='No roles match those filters.']"
                ):
                    continue
                raise ValueError(f"a16z search returned no job cards for {term}")
            for card in cards:
                self.scanned += 1
                title_links = card.xpath("./h2/a")
                if not title_links:
                    continue
                title = title_links[0].text_content().strip()
                path = title_links[0].get("href", "")
                if not path.startswith("/jobs/") or not _title_is_gig(title):
                    continue
                if not _title_is_coop_role(title):
                    self.irrelevant_role += 1
                    self.irrelevant_external_ids.add(f"https://jobs.a16z.com{path}")
                    continue
                source_url = f"https://jobs.a16z.com{path}"
                if source_url in seen:
                    continue
                company_links = card.xpath("./div[@data-nosnippet='true']/a")
                apply_links = card.xpath("./a[normalize-space()='Apply']")
                if not company_links or not apply_links:
                    continue
                apply_url = apply_links[0].get("href", "")
                if urlsplit(apply_url).scheme != "https":
                    continue
                location_nodes = card.xpath("./div[2]/span[1]/span")
                location = (
                    location_nodes[0].text_content().strip() if location_nodes else None
                )
                dates = card.xpath(".//time/@datetime | .//time/@dateTime")
                leads.append(
                    _curated_lead(
                        source_key=self.source_key,
                        source_type="a16z",
                        source_url=source_url,
                        title=title,
                        organization=company_links[0].text_content().strip(),
                        location=location,
                        apply_url=apply_url,
                        posted_at=_parse_datetime(dates[0]) if dates else None,
                    )
                )
                seen.add(source_url)
                self.included += 1
        return leads

    def collection_report(self) -> dict[str, Any]:
        return {
            "potential_gigs_scraped": self.scanned,
            "included": self.included,
            "filtered_out": self.scanned - self.included,
            "filter_reasons": {
                "irrelevant_role": self.irrelevant_role,
                "invalid_or_duplicate": self.scanned
                - self.included
                - self.irrelevant_role,
            },
            "searches_scanned": len(A16Z_SEARCH_TERMS),
        }


class SequoiaPortfolioATSLeadSource:
    """Collect roles from public ATS feeds for a curated Sequoia portfolio subset."""

    source_key = SEQUOIA_SOURCE_KEY

    def __init__(self, *, timeout_seconds: float = 15.0) -> None:
        self.timeout_seconds = timeout_seconds
        self.scanned = 0
        self.included = 0
        self.irrelevant_role = 0
        self.irrelevant_external_ids: set[str] = set()

    def collect(self) -> list[JobLeadInput]:
        leads: list[JobLeadInput] = []
        self.scanned = self.included = self.irrelevant_role = 0
        self.irrelevant_external_ids = set()
        for company, board in SEQUOIA_GREENHOUSE_BOARDS.items():
            request = Request(
                f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",
                headers={"User-Agent": "508-workflows-job-leads/1.0"},
            )
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.load(response)
            jobs = payload.get("jobs")
            if not isinstance(jobs, list):
                raise ValueError(f"Invalid Greenhouse jobs list for {board}")
            for job in jobs:
                self.scanned += 1
                if not isinstance(job, dict):
                    continue
                title = job.get("title")
                source_url = job.get("absolute_url")
                if not isinstance(title, str) or not _title_is_gig(title):
                    continue
                if not _title_is_coop_role(title):
                    self.irrelevant_role += 1
                    if isinstance(source_url, str):
                        self.irrelevant_external_ids.add(source_url)
                    continue
                if (
                    not isinstance(source_url, str)
                    or urlsplit(source_url).scheme != "https"
                    or urlsplit(source_url).hostname != "job-boards.greenhouse.io"
                ):
                    continue
                location_data = job.get("location") or {}
                location = (
                    location_data.get("name")
                    if isinstance(location_data, dict)
                    else None
                )
                leads.append(
                    _curated_lead(
                        source_key=self.source_key,
                        source_type="sequoia_portfolio_ats",
                        source_url=source_url,
                        title=title,
                        organization=company,
                        location=location if isinstance(location, str) else None,
                        apply_url=source_url,
                        posted_at=_parse_datetime(job.get("updated_at")),
                    )
                )
                self.included += 1
        return leads

    def collection_report(self) -> dict[str, Any]:
        return {
            "potential_gigs_scraped": self.scanned,
            "included": self.included,
            "filtered_out": self.scanned - self.included,
            "filter_reasons": {
                "irrelevant_role": self.irrelevant_role,
                "invalid_or_duplicate": self.scanned
                - self.included
                - self.irrelevant_role,
            },
            "portfolio_companies_scanned": len(SEQUOIA_GREENHOUSE_BOARDS),
        }


_JOB_BOARD_SITEMAPS = {
    "tokyodev": "https://www.tokyodev.com/sitemap.xml",
    "japan_dev": "https://japan-dev.com/cdn/sitemaps/sitemap.xml",
}
_JOB_BOARD_PATHS = {
    "tokyodev": re.compile(r"/companies/[^/]+/jobs/[^/]+"),
    "japan_dev": re.compile(r"/jobs/[^/]+/[^/]+"),
}
_JSON_LD_RE = re.compile(
    r"""<script\b[^>]*\btype=["']application/ld\+json["'][^>]*>(.*?)</script\s*>""",
    re.IGNORECASE | re.DOTALL,
)
_BOARD_EMPLOYMENT_TAGS = {
    "CONTRACT": "contract",
    "CONTRACTOR": "contract",
    "FIXED_TERM": "contract",
    "FREELANCE": "freelance",
    "FULL_TIME": "full-time",
    "PART_TIME": "part-time",
    "PER_DIEM": "contract",
    "TEMPORARY": "temporary",
    "正社員": "full-time",
    "契約社員": "contract",
    "業務委託": "contract",
}
_OPTIONAL_CONTRACT_START_RE = re.compile(
    r"\b(?:if (?:you prefer|preferred)|optionally),?\s+"
    r"(?:you (?:can|may)\s+)?(?:start|join)(?:\s+\w+){0,6}"
    r"\s+as\s+(?:an?\s+)?(?:independent\s+)?(?:contractor|freelancer)\b",
    re.IGNORECASE,
)


def _job_posting(document: str) -> dict[str, Any] | None:
    def find(value: Any) -> dict[str, Any] | None:
        if isinstance(value, dict):
            schema_type = value.get("@type")
            if schema_type == "JobPosting" or (
                isinstance(schema_type, list) and "JobPosting" in schema_type
            ):
                return value
            return find(value.get("@graph"))
        if isinstance(value, list):
            for item in value:
                if posting := find(item):
                    return posting
        return None

    for block in _JSON_LD_RE.findall(document):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if posting := find(data):
            return posting
    return None


def _board_classification(
    employment_type: Any, body: str, classifier: JobLeadClassifier | None
) -> JobLeadClassification:
    values = employment_type if isinstance(employment_type, list) else [employment_type]
    labels = [
        re.sub(r"[\s-]+", "_", value.strip().upper())
        for value in values
        if isinstance(value, str) and value.strip()
    ]
    tags = {
        _BOARD_EMPLOYMENT_TAGS[label]
        for label in labels
        if label in _BOARD_EMPLOYMENT_TAGS
    }
    full_time = "full-time" in tags
    rationale = f"Source employment type: {', '.join(labels)}."
    if full_time and _OPTIONAL_CONTRACT_START_RE.search(body):
        tags.add("contract")
        rationale += " The listing also explicitly offers a contractor start."
    flexible = any(tag != "full-time" for tag in tags)
    if flexible and full_time:
        posting_type = JobPostingType.PART_TIME_OR_FULL_TIME
    elif flexible:
        posting_type = JobPostingType.PART_TIME
    elif full_time:
        posting_type = JobPostingType.FULL_TIME
    elif not labels or all(label == "OTHER" for label in labels):
        return (
            classifier.classify(body)
            if classifier is not None
            else classify_contractor_lead_heuristic(body)
        )
    else:
        posting_type = JobPostingType.UNKNOWN
    return JobLeadClassification(
        is_contractor_friendly=flexible,
        posting_type=posting_type,
        tags=sorted(tags),
        confidence=1.0 if tags else 0.0,
        confidence_label="high" if tags else "low",
        rationale=rationale,
        method="source",
    )


class JapanJobBoardLeadSource:
    """Collect public JobPosting metadata from a Japanese job board."""

    def __init__(
        self, source_key: str, classifier: JobLeadClassifier | None = None
    ) -> None:
        self.source_key = source_key
        self.classifier = classifier
        self.discovered = 0
        self.removed = 0
        self.included = 0
        self.irrelevant_external_ids: set[str] = set()

    @staticmethod
    def _fetch(url: str) -> str:
        request = Request(url, headers={"User-Agent": "508-workflows-job-leads/1.0"})
        with urlopen(request, timeout=15) as response:
            return response.read().decode("utf-8")

    def _posting_urls(self) -> list[str]:
        sitemap_url = _JOB_BOARD_SITEMAPS[self.source_key]
        sitemap = ElementTree.fromstring(self._fetch(sitemap_url))
        urls = [entry.text or "" for entry in sitemap.findall("{*}url/{*}loc")]
        if self.source_key == "japan_dev":
            listing_url = "https://japan-dev.com/jobs"
            # The board can publish new jobs before they appear in the sitemap.
            links = re.findall(r"""\bhref=["']([^"']+)["']""", self._fetch(listing_url))
            urls = [*(urljoin(listing_url, link) for link in links), *urls]
        host = urlsplit(sitemap_url).netloc
        path_pattern = _JOB_BOARD_PATHS[self.source_key]
        paths = dict.fromkeys(
            parsed.path.rstrip("/")
            for url in urls
            if (parsed := urlsplit(url)).scheme == "https"
            and parsed.netloc == host
            and path_pattern.fullmatch(parsed.path.rstrip("/"))
        )
        return [f"https://{host}{path}" for path in paths]

    def collect(self) -> list[JobLeadInput]:
        urls = self._posting_urls()
        self.discovered = len(urls)
        self.removed = 0
        self.included = 0
        self.irrelevant_external_ids.clear()
        if not urls:
            raise RuntimeError(f"{self.source_key} discovery returned no job URLs")
        leads: list[JobLeadInput] = []
        for url in urls:
            try:
                posting = _job_posting(self._fetch(url))
            except HTTPError as exc:
                if exc.code in {404, 410}:
                    self.removed += 1
                    continue
                raise RuntimeError(
                    f"{self.source_key} job page returned HTTP {exc.code}: {url}"
                ) from exc
            if posting is None:
                raise RuntimeError(
                    f"{self.source_key} job page has no JobPosting data: {url}"
                )
            expiry = _parse_datetime(posting.get("validThrough"))
            if expiry and expiry.date() < datetime.now(timezone.utc).date():
                self.removed += 1
                continue
            title = _clean(posting.get("title"))
            raw_body = posting.get("description")
            if (
                not title
                or not isinstance(raw_body, str)
                or not (body := html_to_text(raw_body))
            ):
                raise RuntimeError(
                    f"{self.source_key} job page is missing title or description: {url}"
                )
            external_id = urlsplit(url).path
            if not _title_is_coop_role(title):
                self.irrelevant_external_ids.add(external_id)
                continue
            organization = posting.get("hiringOrganization")
            classification = _board_classification(
                posting.get("employmentType"), f"{title}\n{body}", self.classifier
            )
            leads.append(
                JobLeadInput(
                    source_key=self.source_key,
                    source_type=self.source_key,
                    external_id=external_id,
                    source_url=url,
                    source_posted_at=_parse_datetime(posting.get("datePosted")),
                    title=title[:240],
                    organization=_clean(organization.get("name"))
                    if isinstance(organization, dict)
                    else None,
                    body_raw=raw_body,
                    body_normalized=body,
                    posting_type=classification.posting_type,
                    remote=True
                    if posting.get("jobLocationType") == "TELECOMMUTE"
                    else None,
                    apply_url=url,
                    tags=classification.tags,
                    confidence=classification.confidence,
                    metadata={
                        "source_employment_type": posting.get("employmentType"),
                        **_classification_metadata(classification),
                    },
                )
            )
        self.included = len(leads)
        return leads

    def collection_report(self) -> dict[str, Any]:
        irrelevant = len(self.irrelevant_external_ids)
        return {
            "potential_gigs_scraped": self.discovered,
            "included": self.included,
            "filtered_out": self.removed + irrelevant,
            "filter_reasons": {"expired": self.removed, "irrelevant_role": irrelevant},
        }


def build_job_lead_source(
    source: str,
    *,
    classifier: JobLeadClassifier | None = None,
    story_id: int | None = None,
    include_non_contractor: bool = False,
) -> JobLeadSource:
    """Construct a source adapter by stable source id."""
    normalized = source.strip().casefold()
    if normalized in {"hn", "hackernews", HN_WHO_IS_HIRING_SOURCE_KEY}:
        return HackerNewsWhoIsHiringLeadSource(
            classifier=classifier,
            story_id=story_id,
            include_non_contractor=include_non_contractor,
        )
    if normalized in {"himalayas", HIMALAYAS_SOURCE_KEY}:
        if story_id is not None:
            raise ValueError("story_id is only supported for Hacker News")
        return HimalayasRemoteJobsLeadSource()
    if normalized in {"a16z", A16Z_SOURCE_KEY}:
        if story_id is not None:
            raise ValueError("story_id is only supported for Hacker News")
        return A16zTalentLeadSource()
    if normalized in {"sequoia", SEQUOIA_SOURCE_KEY}:
        if story_id is not None:
            raise ValueError("story_id is only supported for Hacker News")
        return SequoiaPortfolioATSLeadSource()
    if normalized in JAPAN_JOB_BOARD_SOURCES:
        if story_id is not None:
            raise ValueError("story_id is only supported for Hacker News")
        return JapanJobBoardLeadSource(normalized, classifier)
    raise ValueError(f"Unsupported job lead source: {source}")


def scrape_job_leads(
    settings: SharedSettings,
    *,
    source: str = HN_WHO_IS_HIRING_SOURCE_KEY,
    story_id: int | None = None,
) -> dict[str, Any]:
    """Collect leads from a source and upsert them for review."""
    classifier = JobLeadClassifier(settings=settings)
    adapter = build_job_lead_source(
        source,
        classifier=classifier,
        story_id=story_id,
        include_non_contractor=True,
    )
    created = 0
    updated = 0
    lead_ids: list[str] = []
    leads = adapter.collect()
    collection_report_factory = getattr(adapter, "collection_report", None)
    raw_collection_report = (
        collection_report_factory() if callable(collection_report_factory) else {}
    )
    collection_report: dict[str, Any] = {}
    if isinstance(raw_collection_report, dict):
        for key, value in raw_collection_report.items():
            if isinstance(key, str):
                collection_report[key] = value
    contractor_only = adapter.source_key not in JAPAN_JOB_BOARD_SOURCES
    rejected_external_ids = [
        lead.external_id
        for lead in leads
        if contractor_only
        and (lead.metadata or {})
        .get("contractor_classification", {})
        .get("is_contractor_friendly")
        is False
    ]
    existing_rejected_ids = existing_job_lead_external_ids(
        settings,
        source_key=adapter.source_key,
        external_ids=rejected_external_ids,
    )
    for lead in leads:
        classification = (lead.metadata or {}).get("contractor_classification", {})
        if contractor_only and classification.get("is_contractor_friendly") is False:
            if lead.external_id not in existing_rejected_ids:
                continue
            existing_id = update_existing_job_lead(settings, lead)
            if existing_id is not None:
                lead_ids.append(existing_id)
                updated += 1
            continue
        lead_id, was_created = upsert_job_lead(settings, lead)
        if lead_id is None:
            continue
        lead_ids.append(lead_id)
        if was_created:
            created += 1
        else:
            updated += 1
    rejected_existing = reject_unreviewed_irrelevant_job_leads(
        settings,
        source_key=adapter.source_key,
        lead_is_relevant=lambda title, body: _lead_is_coop_role(
            adapter.source_key, title, body
        ),
        current_irrelevant_external_ids=getattr(
            adapter, "irrelevant_external_ids", set()
        ),
    )
    return {
        "source": adapter.source_key,
        **collection_report,
        "created": created,
        "updated": updated,
        "total": len(lead_ids),
        "persisted": len(lead_ids),
        "rejected_existing": rejected_existing,
        "lead_ids": lead_ids,
    }


def hn_story_url(story_id: int) -> str:
    """Return canonical HN story URL."""
    return f"https://news.ycombinator.com/item?id={quote(str(story_id))}"
