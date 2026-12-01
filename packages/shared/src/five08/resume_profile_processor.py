"""Resume extraction + CRM profile update workflow."""

from __future__ import annotations

import ast
import ipaddress
import json
import logging
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from typing import Any, cast
from urllib.parse import urljoin, urlsplit, urlunsplit

from curl_cffi import CurlOpt, requests as curl_requests
from curl_cffi.requests import BrowserTypeLiteral, RequestsError
from psycopg import connect

from five08.model_catalog import DEFAULT_OPENAI_MODEL
from five08.clients.espo import EspoAPIError, EspoClient
from five08.crm_normalization import (
    ROLE_NORMALIZATION_MAP,
    normalized_website_identity_key,
    normalize_city,
    normalize_country,
    normalize_role,
    normalize_roles,
    normalize_state,
    normalize_seniority,
    normalize_timezone,
    normalize_website_url,
)
from five08.skills import (
    DISALLOWED_RESUME_SKILLS,
    normalize_skill,
    normalize_skill_list,
    normalize_skill_payload,
)
from five08.resume_document_processor import DocumentProcessor
from five08.openai_fallback import (
    OpenAICompatibleProvider,
    build_openai_compatible_provider_attempts,
)
from five08.resume_extractor import ResumeExtractedProfile, ResumeProfileExtractor
from five08.resume_processing_models import (
    ResumeApplyResult,
    ExtractedSkills,
    ResumeExtractionResult,
    ResumeFieldChange,
    ResumeSkipReason,
    ResumeSourceEnrichment,
    SkillAttributes,
)
from five08.resume_skills_extractor import SkillsExtractor

logger = logging.getLogger(__name__)
DEFAULT_SKILL_STRENGTH = 3
SUPPORTED_RESUME_FILE_EXTENSIONS = ("pdf", "docx")
DEFAULT_RESUME_MAX_FILE_SIZE_MB = 10
LINKEDIN_FIELD = "cLinkedIn"
PROFILE_SOURCE_FETCH_TIMEOUT_SECONDS = 10.0
PROFILE_SOURCE_BROWSER_TIMEOUT_SECONDS = 20.0
PROFILE_SOURCE_BROWSER_TIMEOUT_MS = int(PROFILE_SOURCE_BROWSER_TIMEOUT_SECONDS * 1000)
PROFILE_SOURCE_BROWSER_POST_NAV_WAIT_MS = 5000
PROFILE_SOURCE_DIRECT_BROWSER_ALLOWED_HOSTS = frozenset(
    {
        "beacons.ai",
        "linktr.ee",
        "carrd.co",
    }
)
PROFILE_SOURCE_MAX_REDIRECTS = 3
PROFILE_SOURCE_MAX_BYTES = 512 * 1024
PROFILE_SOURCE_LINKEDIN_MAX_BYTES = 2 * 1024 * 1024
PROFILE_SOURCE_BROWSER_RESOURCE_MAX_BYTES = 10 * 1024 * 1024
PROFILE_SOURCE_MAX_TEXT_CHARS = 12000
PROFILE_SOURCE_MAX_WEBSITES = 2
PROFILE_SOURCE_ALLOWED_PORTS = frozenset({80, 443})
PROFILE_SOURCE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
PROFILE_SOURCE_BROWSER_VIEWPORT = {"width": 412, "height": 915}
PROFILE_SOURCE_BROWSER_DEVICE_SCALE_FACTOR = 2.625
PROFILE_SOURCE_IMPERSONATE: BrowserTypeLiteral = "chrome131_android"
PROFILE_SOURCE_ALLOWED_CONTENT_TYPES = (
    "text/html",
    "text/plain",
    "application/xhtml+xml",
    "text/markdown",
)
PROFILE_SOURCE_BLOCKED_STATUS_CODES = frozenset({401, 403, 429, 503})
PROFILE_SOURCE_BLOCKED_PATTERNS = (
    re.compile(r"access denied", re.IGNORECASE),
    re.compile(r"attention required", re.IGNORECASE),
    re.compile(r"\bcaptcha\b", re.IGNORECASE),
    re.compile(r"_cf_chl_opt", re.IGNORECASE),
    re.compile(r"/cdn-cgi/challenge-platform", re.IGNORECASE),
    re.compile(r"checking your browser", re.IGNORECASE),
    re.compile(r"enable javascript and cookies(?: to continue)?", re.IGNORECASE),
    re.compile(r"unusual traffic", re.IGNORECASE),
    re.compile(r"verify you are human", re.IGNORECASE),
)
PROFILE_SOURCE_TRANSIENT_BROWSER_ERROR_MARKERS = (
    "target page, context or browser has been closed",
    "browser has been closed",
)
PROFILE_SOURCE_JS_SPARSE_TEXT_MAX_CHARS = 250
PROFILE_SOURCE_JS_SPARSE_TEXT_MAX_WORDS = 40
PROFILE_SOURCE_JS_HTML_MIN_CHARS = 2000
PROFILE_SOURCE_JS_RENDER_MARKERS = (
    'id="__next"',
    "id='__next'",
    'id="__nuxt"',
    "id='__nuxt'",
    'id="root"',
    "id='root'",
    'id="app"',
    "id='app'",
    "data-reactroot",
    "__next_data__",
    "__next_f",
    "__nuxt__",
    "window.__next_data__",
    "window.__nuxt__",
    "enable javascript",
    "requires javascript",
    "javascript to run this app",
    "please turn on javascript",
)
_HTML_BLOCK_RE = re.compile(
    r"(?is)<(script|style|noscript|svg|nav|header|footer|template)[^>]*>.*?</\1>"
)
_HTML_TAG_RE = re.compile(r"(?s)<[^>]+>")
_HTML_BREAK_RE = re.compile(r"(?i)<br\s*/?>")
_HTML_BLOCK_CLOSE_RE = re.compile(
    r"(?i)</(p|div|section|article|main|li|ul|ol|h[1-6])>"
)
_HTML_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_HTML_META_TAG_RE = re.compile(r"(?is)<meta\s+([^>]+)>")
_HTML_META_DESC_ATTR_RE = re.compile(
    r'(?:name|property)\s*=\s*["\'](?:description|og:description)["\']',
    flags=re.IGNORECASE,
)
_HTML_META_CONTENT_ATTR_RE = re.compile(
    r'content\s*=\s*["\']([^"\']*)["\']',
    flags=re.IGNORECASE,
)
_LINKEDIN_PROFILE_PAGEKEY_RE = re.compile(
    r'(?is)<meta\b(?=[^>]*\bname=["\']pagekey["\'])(?=[^>]*\bcontent=["\']public_profile_v3[^"\']*["\'])[^>]*>'
)
_LINKEDIN_PROFILE_CANONICAL_URL_RE = re.compile(
    r"(?is)(?:"
    r'<link\b(?=[^>]*\brel=["\']canonical["\'])(?=[^>]*\bhref=["\']https?://(?:[\w.-]+\.)?linkedin\.com/in/[^"\']+["\'])[^>]*>'
    r'|<meta\b(?=[^>]*\bproperty=["\']og:url["\'])(?=[^>]*\bcontent=["\']https?://(?:[\w.-]+\.)?linkedin\.com/in/[^"\']+["\'])[^>]*>'
    r'|<meta\b(?=[^>]*\bproperty=["\']al:(?:android|ios):url["\'])(?=[^>]*\bcontent=["\']https?://(?:[\w.-]+\.)?linkedin\.com/in/[^"\']+["\'])[^>]*>'
    r")"
)
_LINKEDIN_BAY_AREA_RE = re.compile(r"(?i)^(?:greater\s+)?[A-Za-z .'-]+ area$")
_GITHUB_USERNAME_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9-]{1,39})/?(?:[?#].*)?$",
    flags=re.IGNORECASE,
)
_LINKEDIN_PROFILE_RE = re.compile(
    r"^(?:https?://)?(?:[\w.-]+\.)?linkedin\.com/in/([A-Za-z0-9_%-]+)/?(?:[?#].*)?$",
    flags=re.IGNORECASE,
)
_DOMAIN_LINE_RE = re.compile(
    r"(?i)^(?:https?://)?(?:www\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?:[/?#].*)?$"
)
_LINKEDIN_SECTION_HEADINGS = (
    "Websites",
    "Experience",
    "Education",
    "Publications",
    "Patents",
    "Honors & Awards",
    "Languages",
)
_LINKEDIN_SECTION_HEADINGS_BY_CASEFOLD: dict[str, str] = {
    heading.casefold(): heading for heading in _LINKEDIN_SECTION_HEADINGS
}
_LINKEDIN_LOCATION_NEGATIVE_TERMS = (
    "founder",
    "co-founder",
    "engineer",
    "developer",
    "designer",
    "manager",
    "director",
    "consultant",
    "software",
    "product",
    "marketing",
    "science",
    "scientist",
    "master",
    "bachelor",
    "degree",
    "university",
    "college",
    "investor",
    "blogger",
    "writer",
    "researcher",
)


IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _normalize_allowed_resume_extensions(value: Any) -> set[str]:
    if isinstance(value, set):
        raw_extensions = value
    elif isinstance(value, (list, tuple)):
        raw_extensions = set(value)
    else:
        raw_extensions = set()

    normalized = {
        str(ext).strip().lower().lstrip(".")
        for ext in raw_extensions
        if str(ext).strip()
    }
    supported = {
        ext for ext in normalized if ext in set(SUPPORTED_RESUME_FILE_EXTENSIONS)
    }
    return supported or set(SUPPORTED_RESUME_FILE_EXTENSIONS)


def _extract_meta_description(html: str) -> str | None:
    for match in _HTML_META_TAG_RE.finditer(html):
        attrs = match.group(1)
        if not _HTML_META_DESC_ATTR_RE.search(attrs):
            continue
        content_match = _HTML_META_CONTENT_ATTR_RE.search(attrs)
        if content_match:
            return content_match.group(1)
    return None


def _format_curl_resolve_address(value: IPAddress) -> str:
    if value.version == 6:
        return f"[{value.compressed}]"
    return value.compressed


@dataclass(frozen=True)
class ResumeProcessorConfig:
    """Runtime configuration required by the shared resume processor."""

    espo_base_url: str
    espo_api_key: str
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    resume_model: str = DEFAULT_OPENAI_MODEL
    resume_extractor_max_tokens: int = 2000
    allowed_file_extensions: set[str] = field(
        default_factory=lambda: set(SUPPORTED_RESUME_FILE_EXTENSIONS)
    )
    max_file_size_mb: int = DEFAULT_RESUME_MAX_FILE_SIZE_MB
    resume_extractor_version: str = "v1"
    postgres_url: str = ""
    llm_provider_attempts: tuple[OpenAICompatibleProvider, ...] = ()

    @property
    def allowed_attachment_suffixes(self) -> frozenset[str]:
        return frozenset(f".{ext}" for ext in self.allowed_file_extensions)

    @property
    def allowed_file_extensions_label(self) -> str:
        labels = [
            ext.upper()
            for ext in SUPPORTED_RESUME_FILE_EXTENSIONS
            if ext in self.allowed_file_extensions
        ]
        if not labels:
            labels = [ext.upper() for ext in SUPPORTED_RESUME_FILE_EXTENSIONS]
        if len(labels) == 1:
            return labels[0]
        return f"{labels[0]} or {labels[1]}"

    @property
    def max_file_size_bytes(self) -> int:
        return max(1, int(self.max_file_size_mb)) * 1024 * 1024

    @classmethod
    def from_settings(cls, settings: Any) -> "ResumeProcessorConfig":
        allowed_extensions = getattr(settings, "allowed_file_extensions", None)
        if not isinstance(allowed_extensions, set):
            raw_allowed_types = str(getattr(settings, "allowed_file_types", "")).strip()
            allowed_extensions = {
                ext.strip().lower()
                for ext in raw_allowed_types.split(",")
                if ext.strip()
            }
        if not allowed_extensions:
            allowed_extensions = set(SUPPORTED_RESUME_FILE_EXTENSIONS)

        resume_model = (
            str(getattr(settings, "resolved_resume_ai_model", "")).strip()
            or str(getattr(settings, "resume_ai_model", "")).strip()
            or str(getattr(settings, "openai_model", "")).strip()
            or DEFAULT_OPENAI_MODEL
        )

        openai_api_key = getattr(
            settings, "resolved_resume_ai_api_key", None
        ) or getattr(settings, "openai_api_key", None)
        openai_base_url = getattr(
            settings, "resolved_resume_ai_base_url", None
        ) or getattr(settings, "openai_base_url", None)
        configured_attempts = getattr(
            settings,
            "resolved_resume_ai_provider_attempts",
            (),
        )
        provider_attempts = (
            configured_attempts
            if isinstance(configured_attempts, tuple)
            else build_openai_compatible_provider_attempts(
                primary_model=resume_model,
                primary_api_key=openai_api_key,
                primary_base_url=openai_base_url,
                openai_direct_api_key=(
                    getattr(settings, "openai_direct_api_key", None)
                    or getattr(settings, "openai_api_key_direct", None)
                ),
                openai_direct_base_url=getattr(
                    settings,
                    "openai_direct_base_url",
                    None,
                ),
                openai_direct_model=(
                    getattr(settings, "openai_direct_model", None)
                    or getattr(settings, "agent_fallback_model", None)
                ),
                fireworks_api_key=getattr(settings, "fireworks_api_key", None),
                openrouter_api_key=getattr(settings, "openrouter_api_key", None),
            )
        )

        return cls(
            espo_base_url=str(getattr(settings, "espo_base_url")),
            espo_api_key=str(getattr(settings, "espo_api_key")),
            openai_api_key=openai_api_key,
            openai_base_url=openai_base_url,
            resume_model=resume_model,
            resume_extractor_max_tokens=int(
                getattr(settings, "resume_extractor_max_tokens", 2000)
            ),
            allowed_file_extensions=_normalize_allowed_resume_extensions(
                allowed_extensions
            ),
            max_file_size_mb=int(
                getattr(settings, "max_file_size_mb", DEFAULT_RESUME_MAX_FILE_SIZE_MB)
            ),
            resume_extractor_version=str(
                getattr(settings, "resume_extractor_version", "v1")
            ).strip()
            or "v1",
            postgres_url=str(getattr(settings, "postgres_url", "")).strip(),
            llm_provider_attempts=provider_attempts,
        )


@dataclass(frozen=True)
class _ExternalProfileSourceCandidate:
    label: str
    url: str
    origin: str
    source_key: str


@dataclass(frozen=True)
class ProfileSourceHttpResponse:
    final_url: str
    status_code: int
    headers: dict[str, str]
    body: bytes

    @property
    def content_type(self) -> str:
        return str(self.headers.get("content-type", ""))


@dataclass(frozen=True)
class ProfileSourceFetchDiagnostics:
    url: str
    final_url: str | None
    content_type: str | None
    selected_text: str | None
    curl_text: str | None
    browser_attempted: bool
    browser_used: bool
    browser_text: str | None
    error: str | None


class ResumeProfileProcessor:
    """End-to-end extraction and apply operations for uploaded resumes."""

    def __init__(self, config: ResumeProcessorConfig) -> None:
        self.config = config
        self.crm = EspoClient(config.espo_base_url, config.espo_api_key)
        self.extractor = ResumeProfileExtractor(
            api_key=config.openai_api_key,
            base_url=config.openai_base_url,
            model=config.resume_model,
            max_tokens=config.resume_extractor_max_tokens,
            provider_attempts=config.llm_provider_attempts,
        )
        self.skills_extractor = SkillsExtractor(
            model=config.resume_model,
            openai_api_key=config.openai_api_key,
            openai_base_url=config.openai_base_url,
            provider_attempts=config.llm_provider_attempts,
        )
        self.document_processor = DocumentProcessor(
            allowed_extensions=config.allowed_file_extensions,
            max_file_size_mb=config.max_file_size_mb,
        )

    def extract_profile_proposal(
        self,
        *,
        contact_id: str,
        attachment_id: str | None,
        filename: str | None,
        confirmed_personal_websites: list[str] | None = None,
        confirmed_github_usernames: list[str] | None = None,
    ) -> ResumeExtractionResult:
        """Build preview proposal from an uploaded resume attachment or CRM sources."""
        content_hash: str | None = None
        model_name = self._configured_model_name()
        normalized_attachment_id = str(attachment_id or "").strip()
        normalized_filename = str(filename or "").strip()
        try:
            contact = self.crm.get_contact(contact_id)
            has_external_profile_sources = self._contact_has_external_profile_sources(
                contact=contact,
                explicit_personal_websites=confirmed_personal_websites,
                explicit_github_usernames=confirmed_github_usernames,
            )
            if normalized_attachment_id:
                content = self.crm.download_attachment(normalized_attachment_id)
                content_hash = self.document_processor.get_content_hash(
                    content, normalized_filename
                )
                text = self.document_processor.extract_text(
                    content, normalized_filename
                )
            else:
                if not has_external_profile_sources:
                    raise ValueError("No resume or external profile sources available")
                text = ""
                normalized_filename = normalized_filename or "crm-profile-sources"
            extracted, source_enrichments = self._extract_profile_with_external_sources(
                resume_text=text,
                contact=contact,
                confirmed_personal_websites=confirmed_personal_websites,
                confirmed_github_usernames=confirmed_github_usernames,
            )
            model_name = extracted.source
            extracted_skills_result = self._coerce_profile_skill_result(extracted, text)
            extracted_skills = extracted_skills_result.skills
            normalized_extracted_skills = self._dedupe_normalized_skills(
                extracted_skills
            )
            existing_skills = self._parse_existing_skills(contact.get("skills"))
            existing_skill_attrs = self._parse_skill_attrs(contact.get("cSkillAttrs"))
            existing_websites = self._coerce_website_links(contact.get("cWebsiteLink"))
            existing_social_links = self._coerce_website_links(
                contact.get("cSocialLinks")
            )
            existing_lower = {item.casefold() for item in existing_skills}
            new_skills = [
                skill
                for skill in normalized_extracted_skills
                if skill.casefold() not in existing_lower
            ]
            merged_skills = self._dedupe_normalized_skills(existing_skills + new_skills)
            merged_websites = self._merge_website_links(
                existing=existing_websites,
                extracted=extracted.website_links,
            )
            merged_social_links = self._merge_website_links(
                existing=existing_social_links,
                extracted=extracted.social_links,
            )
            merged_skill_attrs = self._merge_skill_attrs(
                existing_attrs=existing_skill_attrs,
                extracted_attrs=extracted_skills_result.skill_attrs,
                merged_skills=merged_skills,
            )

            proposed_updates: dict[str, Any] = {}
            proposed_changes: list[ResumeFieldChange] = []
            skipped: list[ResumeSkipReason] = []

            self._collect_change(
                crm_field="emailAddress",
                label="Email",
                current=contact.get("emailAddress"),
                proposed=extracted.email,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
                blocked_reason="Skipped because @508.dev emails are managed separately",
                is_blocked=lambda value: value.lower().endswith("@508.dev"),
            )
            if extracted.additional_emails:
                proposed_updates["additional_emails"] = extracted.additional_emails
                proposed_changes.append(
                    ResumeFieldChange(
                        field="additional_emails",
                        label="Additional Emails",
                        current=None,
                        proposed=", ".join(extracted.additional_emails),
                        reason=(
                            "Extracted additional emails from uploaded resume"
                            if normalized_attachment_id
                            else "Extracted additional emails from profile sources"
                        ),
                    )
                )
            self._collect_change(
                crm_field="cGitHubUsername",
                label="GitHub",
                current=contact.get("cGitHubUsername"),
                proposed=extracted.github_username,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field=LINKEDIN_FIELD,
                label="LinkedIn",
                current=contact.get(LINKEDIN_FIELD),
                proposed=extracted.linkedin_url,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field="phoneNumber",
                label="Phone",
                current=contact.get("phoneNumber"),
                proposed=extracted.phone,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field="addressCountry",
                label="Country",
                current=contact.get("addressCountry"),
                proposed=self._normalize_country(extracted.address_country),
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field="cTimezone",
                label="Timezone",
                current=contact.get("cTimezone"),
                proposed=self._normalize_timezone(extracted.timezone),
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field="addressCity",
                label="City",
                current=contact.get("addressCity"),
                proposed=self._normalize_city(extracted.address_city),
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field="addressState",
                label="State",
                current=contact.get("addressState"),
                proposed=self._normalize_state(extracted.address_state),
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            self._collect_change(
                crm_field="description",
                label="Description",
                current=contact.get("description"),
                proposed=extracted.description.strip()
                if extracted.description
                else None,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
            )
            extracted_roles = self._normalize_roles(extracted.primary_roles)
            existing_roles = self._normalize_roles(contact.get("cRoles"))
            if extracted_roles and sorted(extracted_roles) != sorted(existing_roles):
                proposed_updates["cRoles"] = extracted_roles
                proposed_changes.append(
                    ResumeFieldChange(
                        field="cRoles",
                        label="Roles",
                        current=", ".join(existing_roles),
                        proposed=", ".join(extracted_roles),
                        reason=(
                            "Extracted from uploaded resume"
                            if normalized_attachment_id
                            else "Extracted from profile sources"
                        ),
                    )
                )
            current_seniority = self._normalize_seniority(contact.get("cSeniority"))
            proposed_seniority = self._normalize_seniority(extracted.seniority_level)
            self._collect_change(
                crm_field="cSeniority",
                label="Seniority",
                current=current_seniority,
                proposed=proposed_seniority,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
                is_blocked=lambda value: bool(
                    current_seniority
                    and current_seniority != "unknown"
                    and value != current_seniority
                ),
                blocked_reason="Existing seniority preserved",
            )
            if new_skills:
                proposed_updates["skills"] = merged_skills
                if merged_skill_attrs:
                    skill_attrs_payload = self._serialize_skill_attrs(
                        merged_skill_attrs
                    )
                    if skill_attrs_payload:
                        proposed_updates["cSkillAttrs"] = skill_attrs_payload
                proposed_changes.append(
                    ResumeFieldChange(
                        field="skills",
                        label="Skills",
                        current=(
                            self._format_skills_with_strength(
                                existing_skills, existing_skill_attrs
                            )
                            if existing_skills
                            else None
                        ),
                        proposed=self._format_skills_with_strength(
                            merged_skills, merged_skill_attrs
                        ),
                        reason=(
                            "Added skills from resume extraction"
                            if normalized_attachment_id
                            else "Added skills from profile-source extraction"
                        ),
                    )
                )

            if merged_websites != existing_websites:
                proposed_updates["cWebsiteLink"] = merged_websites
                proposed_changes.append(
                    ResumeFieldChange(
                        field="cWebsiteLink",
                        label="Website",
                        current=", ".join(existing_websites),
                        proposed=", ".join(merged_websites),
                        reason=(
                            "Extracted from uploaded resume"
                            if normalized_attachment_id
                            else "Extracted from profile sources"
                        ),
                    )
                )

            if merged_social_links != existing_social_links:
                proposed_updates["cSocialLinks"] = merged_social_links
                proposed_changes.append(
                    ResumeFieldChange(
                        field="cSocialLinks",
                        label="Social Links",
                        current=", ".join(existing_social_links),
                        proposed=", ".join(merged_social_links),
                        reason=(
                            "Extracted from uploaded resume"
                            if normalized_attachment_id
                            else "Extracted from profile sources"
                        ),
                    )
                )

            self._record_processing_run(
                contact_id=contact_id,
                attachment_id=normalized_attachment_id,
                content_hash=content_hash,
                model_name=model_name,
                status="succeeded",
            )

            return ResumeExtractionResult(
                contact_id=contact_id,
                attachment_id=normalized_attachment_id,
                proposed_updates=proposed_updates,
                proposed_changes=proposed_changes,
                skipped=skipped,
                source_enrichments=source_enrichments,
                existing_websites=existing_websites,
                extracted_profile=extracted,
                extracted_skills=extracted_skills,
                new_skills=new_skills,
                success=True,
            )
        except Exception as exc:
            logger.error(
                "Resume extraction proposal failed contact_id=%s attachment_id=%s error=%s",
                contact_id,
                normalized_attachment_id,
                exc,
            )
            self._record_processing_run(
                contact_id=contact_id,
                attachment_id=normalized_attachment_id,
                content_hash=content_hash,
                model_name=model_name,
                status="failed",
                last_error=str(exc),
            )
            return ResumeExtractionResult(
                contact_id=contact_id,
                attachment_id=normalized_attachment_id,
                proposed_updates={},
                proposed_changes=[],
                skipped=[],
                source_enrichments=[],
                existing_websites=[],
                extracted_profile=ResumeExtractedProfile(
                    email=None,
                    github_username=None,
                    linkedin_url=None,
                    phone=None,
                    confidence=0.0,
                    source="error",
                ),
                extracted_skills=[],
                new_skills=[],
                success=False,
                error=str(exc),
            )

    def apply_profile_updates(
        self,
        *,
        contact_id: str,
        updates: dict[str, Any],
        link_discord: dict[str, str] | None = None,
    ) -> ResumeApplyResult:
        """Apply confirmed updates to contact in CRM."""
        try:
            candidate_email = None
            normalized_updates = dict(updates)

            pre_update_contact: dict[str, Any] | None = None
            try:
                pre_update_contact = self.crm.get_contact(contact_id)
            except Exception as exc:
                logger.debug(
                    "Failed to read pre-update contact for verification contact_id=%s: %s",
                    contact_id,
                    exc,
                )

            if "emailAddress" in normalized_updates:
                candidate_email = self._normalize_email_address(
                    normalized_updates.get("emailAddress")
                )
            if "emailAddress" in normalized_updates:
                normalized_updates.pop("emailAddress", None)

            additional_emails: list[str] = []
            if "additional_emails" in normalized_updates:
                additional_emails = self._coerce_additional_emails(
                    normalized_updates.get("additional_emails")
                )
                normalized_updates.pop("additional_emails", None)

            if "skills" in normalized_updates:
                normalized_skills = self._coerce_skills_updates(
                    normalized_updates["skills"]
                )
                if normalized_skills:
                    normalized_updates["skills"] = normalized_skills
                else:
                    normalized_updates.pop("skills", None)

            if "cSkillAttrs" in normalized_updates:
                serialized_attrs = self._coerce_skill_attrs_updates(
                    normalized_updates["cSkillAttrs"]
                )
                if serialized_attrs:
                    normalized_updates["cSkillAttrs"] = serialized_attrs
                else:
                    normalized_updates.pop("cSkillAttrs", None)

            if "cWebsiteLink" in normalized_updates:
                normalized_websites = self._coerce_website_links(
                    normalized_updates["cWebsiteLink"]
                )
                if normalized_websites:
                    normalized_updates["cWebsiteLink"] = normalized_websites
                else:
                    normalized_updates.pop("cWebsiteLink", None)

            if candidate_email is not None:
                if candidate_email.endswith("@508.dev"):
                    candidate_email = None
            if candidate_email is not None:
                existing_email_data = (
                    pre_update_contact.get("emailAddressData")
                    if pre_update_contact
                    else None
                )
                email_address_data = self._build_email_address_data(
                    email_candidate=candidate_email,
                    additional_emails=additional_emails,
                    existing_email_data=existing_email_data,
                )
                if email_address_data:
                    normalized_updates["emailAddressData"] = email_address_data
            elif additional_emails:
                existing_email_data = (
                    pre_update_contact.get("emailAddressData")
                    if pre_update_contact
                    else None
                )
                email_address_data = self._build_email_address_data(
                    email_candidate=None,
                    additional_emails=additional_emails,
                    existing_email_data=existing_email_data,
                )
                if email_address_data:
                    normalized_updates["emailAddressData"] = email_address_data

            if "emailAddressData" in normalized_updates:
                normalized_email_data = self._coerce_email_address_data(
                    normalized_updates["emailAddressData"]
                )
                if normalized_email_data is not None:
                    normalized_updates["emailAddressData"] = normalized_email_data
                else:
                    normalized_updates.pop("emailAddressData", None)

            if "cSeniority" in normalized_updates:
                normalized_updates["cSeniority"] = self._normalize_seniority(
                    normalized_updates.get("cSeniority")
                )
                if not normalized_updates["cSeniority"]:
                    normalized_updates.pop("cSeniority", None)
            if "cRoles" in normalized_updates:
                normalized_roles = self._normalize_roles(normalized_updates["cRoles"])
                if normalized_roles:
                    normalized_updates["cRoles"] = normalized_roles
                else:
                    normalized_updates.pop("cRoles", None)
            if "cTimezone" in normalized_updates:
                normalized_tz = self._normalize_timezone(
                    normalized_updates.get("cTimezone")
                )
                if normalized_tz:
                    normalized_updates["cTimezone"] = normalized_tz
                else:
                    normalized_updates.pop("cTimezone", None)
            if "addressCity" in normalized_updates:
                normalized_city = self._normalize_city(
                    normalized_updates.get("addressCity")
                )
                if normalized_city:
                    normalized_updates["addressCity"] = normalized_city
                else:
                    normalized_updates.pop("addressCity", None)
            if "addressState" in normalized_updates:
                normalized_state = self._normalize_state(
                    normalized_updates.get("addressState")
                )
                if normalized_state:
                    normalized_updates["addressState"] = normalized_state
                else:
                    normalized_updates.pop("addressState", None)

            allowed_fields = {
                "emailAddressData",
                "cGitHubUsername",
                LINKEDIN_FIELD,
                "cSeniority",
                "addressCountry",
                "cTimezone",
                "addressCity",
                "addressState",
                "description",
                "phoneNumber",
                "cRoles",
                "skills",
                "cSkillAttrs",
                "cWebsiteLink",
                "cSocialLinks",
            }
            approved_updates: dict[str, Any] = {
                field: value
                for field, value in normalized_updates.items()
                if field in allowed_fields and value
            }
            parsed_skills_for_apply = self._normalize_skills_for_apply(
                approved_updates.get("skills")
            )
            if parsed_skills_for_apply is not None:
                approved_updates["skills"] = parsed_skills_for_apply

            link_applied = False
            if link_discord:
                discord_user_id = str(link_discord.get("user_id", "")).strip()
                discord_username = str(link_discord.get("username", "")).strip()
                if discord_user_id and discord_username:
                    approved_updates["cDiscordUserID"] = discord_user_id
                    approved_updates["cDiscordUsername"] = discord_username
                    link_applied = True

            if not approved_updates:
                return ResumeApplyResult(
                    contact_id=contact_id,
                    updated_fields=[],
                    updated_values={},
                    success=False,
                    error="No valid profile fields provided",
                )

            # NOTE: cResumeLastProcessed is stored as UTC for CRM compatibility.
            processed_at = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            crm_update_payload = dict(approved_updates)
            crm_update_payload["cResumeLastProcessed"] = processed_at

            try:
                self.crm.update_contact(contact_id, crm_update_payload)
                verified_fields = self._verify_updated_fields(
                    contact_id=contact_id,
                    baseline_contact=pre_update_contact,
                    candidate_fields=list(approved_updates.keys()),
                )
                if verified_fields is None:
                    verified_fields = sorted(approved_updates.keys())
                return ResumeApplyResult(
                    contact_id=contact_id,
                    updated_fields=verified_fields,
                    updated_values={
                        field: approved_updates[field]
                        for field in verified_fields
                        if field in approved_updates
                    },
                    link_discord_applied=link_applied,
                    success=bool(verified_fields),
                    error=None if verified_fields else "No fields were updated",
                )
            except EspoAPIError as batch_error:
                logger.warning(
                    "Resume profile batch update failed for contact_id=%s; applying fields individually. error=%s",
                    contact_id,
                    batch_error,
                )

            updated_fields: list[str] = []
            batch_errors: list[str] = []
            for field, value in approved_updates.items():
                try:
                    self.crm.update_contact(contact_id, {field: value})
                    updated_fields.append(field)
                except EspoAPIError as field_error:
                    batch_errors.append(f"{field}: {field_error}")
                except Exception as field_error:
                    batch_errors.append(f"{field}: {field_error}")

            if updated_fields:
                try:
                    self.crm.update_contact(
                        contact_id, {"cResumeLastProcessed": processed_at}
                    )
                except EspoAPIError as timestamp_error:
                    batch_errors.append(f"cResumeLastProcessed: {timestamp_error}")
                except Exception as timestamp_error:
                    batch_errors.append(f"cResumeLastProcessed: {timestamp_error}")

                verified_fields = self._verify_updated_fields(
                    contact_id=contact_id,
                    baseline_contact=pre_update_contact,
                    candidate_fields=updated_fields,
                )
                if verified_fields is not None:
                    updated_fields = verified_fields
                warning_message = "; ".join(batch_errors) if batch_errors else None

                return ResumeApplyResult(
                    contact_id=contact_id,
                    updated_fields=sorted(updated_fields),
                    updated_values={
                        field: approved_updates[field]
                        for field in sorted(updated_fields)
                        if field in approved_updates
                    },
                    link_discord_applied=link_applied,
                    success=bool(updated_fields),
                    error=None
                    if updated_fields
                    else "Some fields did not persist after update",
                    warning=warning_message,
                )

            return ResumeApplyResult(
                contact_id=contact_id,
                updated_fields=[],
                updated_values={},
                link_discord_applied=link_applied,
                success=False,
                error="; ".join(batch_errors)
                if batch_errors
                else "No fields were updated",
            )
        except EspoAPIError as exc:
            logger.error("EspoCRM apply failed contact_id=%s error=%s", contact_id, exc)
            return ResumeApplyResult(
                contact_id=contact_id,
                updated_fields=[],
                updated_values={},
                success=False,
                error=str(exc),
            )
        except Exception as exc:
            logger.error(
                "Unexpected apply error contact_id=%s error=%s", contact_id, exc
            )
            return ResumeApplyResult(
                contact_id=contact_id,
                updated_fields=[],
                updated_values={},
                success=False,
                error=str(exc),
            )

    def _normalize_skills_for_apply(self, value: Any) -> list[str] | None:
        """Normalize optional skills updates into an array-shaped payload."""
        if value is None:
            return None

        if isinstance(value, str):
            raw_skills = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_skills = [str(item).strip() for item in value if str(item).strip()]
        else:
            return None

        normalized = normalize_skill_list(raw_skills)
        return normalized if normalized else None

    @staticmethod
    def _normalize_compare_value(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            try:
                return json.dumps(value, sort_keys=True, separators=(",", ":"))
            except Exception:
                return str(value)
        if isinstance(value, bool):
            return str(value).lower()
        return str(value).strip()

    def _coerce_skills_updates(self, value: Any) -> list[str]:
        if isinstance(value, (list, tuple, set)):
            raw_skills = [str(item).strip() for item in value if str(item).strip()]
        elif isinstance(value, str):
            raw_skills = [item.strip() for item in value.split(",") if item.strip()]
        else:
            return []

        return normalize_skill_list(raw_skills)

    def _verify_updated_fields(
        self,
        *,
        contact_id: str,
        baseline_contact: dict[str, Any] | None,
        candidate_fields: list[str],
    ) -> list[str] | None:
        if baseline_contact is None:
            return None

        baseline: dict[str, str] = {}
        for field_name in candidate_fields:
            baseline[field_name] = self._normalize_compare_value(
                baseline_contact.get(field_name, "")
            )

        try:
            after_contact = self.crm.get_contact(contact_id)
        except Exception as exc:
            logger.debug(
                "Failed to read post-update contact for verification contact_id=%s: %s",
                contact_id,
                exc,
            )
            return None
        if after_contact is baseline_contact:
            return None
        if not isinstance(after_contact, dict):
            return None

        changed_fields: list[str] = []
        for field_name in candidate_fields:
            after_value = self._normalize_compare_value(
                after_contact.get(field_name, "")
            )
            if after_value != baseline.get(field_name, ""):
                changed_fields.append(field_name)
        if not changed_fields:
            return candidate_fields
        return changed_fields

    def _collect_change(
        self,
        *,
        crm_field: str,
        label: str,
        current: Any,
        proposed: str | None,
        proposed_updates: dict[str, Any],
        proposed_changes: list[ResumeFieldChange],
        skipped: list[ResumeSkipReason],
        blocked_reason: str | None = None,
        is_blocked: Callable[[str], bool] | None = None,
    ) -> None:
        if not proposed:
            return

        normalized_proposed = proposed
        display_current: str | None = (
            str(current).strip() if current is not None else None
        )
        normalized_current: str | None = display_current
        if crm_field == LINKEDIN_FIELD:
            normalized_proposed = self._normalize_linkedin_profile_url(proposed) or ""
            if not normalized_proposed:
                return
            normalized_current = self._normalize_linkedin_profile_url(current)
            display_current = normalized_current

        if callable(is_blocked) and is_blocked(normalized_proposed):
            skipped.append(
                ResumeSkipReason(
                    field=crm_field,
                    value=normalized_proposed,
                    reason=blocked_reason or "Update blocked by policy",
                )
            )
            return

        if normalized_current and normalized_current == normalized_proposed:
            return

        proposed_updates[crm_field] = normalized_proposed
        proposed_changes.append(
            ResumeFieldChange(
                field=crm_field,
                label=label,
                current=display_current,
                proposed=normalized_proposed,
                reason="Extracted from uploaded resume",
            )
        )

    def _parse_existing_skills(self, value: Any) -> list[str]:
        if value is None:
            return []

        if isinstance(value, list):
            raw_skills = [str(item).strip() for item in value if str(item).strip()]
        elif isinstance(value, (tuple, set)):
            raw_skills = [str(item).strip() for item in value if str(item).strip()]
        else:
            raw_skills = [
                item.strip() for item in str(value).split(",") if item.strip()
            ]
        return self._dedupe_normalized_skills(raw_skills)

    @staticmethod
    def _normalize_seniority(value: Any) -> str | None:
        return normalize_seniority(value, empty_as_unknown=True)

    @staticmethod
    def _normalize_country(value: Any) -> str | None:
        return normalize_country(value)

    @staticmethod
    def _normalize_city(value: Any) -> str | None:
        return normalize_city(value, strip_parenthetical=False)

    @staticmethod
    def _normalize_state(value: Any) -> str | None:
        return normalize_state(value)

    @staticmethod
    def _normalize_timezone(value: Any) -> str | None:
        return normalize_timezone(value)

    @staticmethod
    def _normalize_role(value: Any) -> str | None:
        return normalize_role(value, ROLE_NORMALIZATION_MAP)

    @staticmethod
    def _normalize_roles(value: Any) -> list[str]:
        return normalize_roles(value, ROLE_NORMALIZATION_MAP)

    def _format_skills_with_strength(
        self,
        skills: list[str],
        attrs: dict[str, int],
    ) -> str:
        deduped_skills = self._dedupe_normalized_skills(skills)
        formatted: list[str] = []
        for raw_skill in deduped_skills:
            skill = raw_skill.strip()
            if not skill:
                continue
            strength = attrs.get(skill.casefold())
            if strength:
                formatted.append(f"{skill} ({strength})")
            else:
                formatted.append(skill)
        return ", ".join(formatted)

    def _dedupe_normalized_skills(self, value: Any) -> list[str]:
        if value is None:
            return []

        if isinstance(value, str):
            raw_skills = [item.strip() for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_skills = [str(item).strip() for item in value if str(item).strip()]
        else:
            return []

        return normalize_skill_list(raw_skills)

    def _normalize_skill(self, value: Any) -> str | None:
        normalized = normalize_skill(str(value))
        return normalized or None

    def _extract_profile_with_external_sources(
        self,
        *,
        resume_text: str,
        contact: dict[str, Any],
        confirmed_personal_websites: list[str] | None = None,
        confirmed_github_usernames: list[str] | None = None,
    ) -> tuple[ResumeExtractedProfile, list[ResumeSourceEnrichment]]:
        extra_sources: dict[str, str] = {}
        enrichments: list[ResumeSourceEnrichment] = []
        seen_source_keys: set[str] = set()
        source_label_counts: dict[str, int] = {}
        confirmed_personal_website_keys: set[str] = set()
        confirmed_github_keys: set[str] = set()
        for url in confirmed_personal_websites or []:
            identity_key = normalized_website_identity_key(url)
            if identity_key:
                confirmed_personal_website_keys.add(identity_key)
        for username in confirmed_github_usernames or []:
            normalized_username = self._normalize_github_username(username)
            if normalized_username:
                confirmed_github_keys.add(normalized_username.casefold())

        initial_candidates = self._build_initial_external_source_candidates(
            contact=contact,
            explicit_personal_websites=confirmed_personal_websites,
            explicit_github_usernames=confirmed_github_usernames,
        )
        if initial_candidates:
            initial_sources, initial_enrichments = self._fetch_external_profile_sources(
                initial_candidates,
                seen_source_keys=seen_source_keys,
                source_label_counts=source_label_counts,
            )
            extra_sources.update(initial_sources)
            enrichments.extend(initial_enrichments)

        extracted, used_extra_sources = self._extract_resume_profile_fail_open(
            resume_text=resume_text,
            extra_sources=extra_sources or None,
            fallback_extracted=None,
        )
        if extra_sources and not used_extra_sources:
            self._reset_unused_source_enrichments(enrichments)
        self._refresh_inferred_confirmation_enrichments(
            contact=contact,
            extracted=extracted,
            confirmed_personal_website_keys=(
                confirmed_personal_website_keys if used_extra_sources else set()
            ),
            confirmed_github_keys=(
                confirmed_github_keys if used_extra_sources else set()
            ),
            enrichments=enrichments,
            seen_source_keys=seen_source_keys,
        )
        return extracted, enrichments

    def _refresh_inferred_confirmation_enrichments(
        self,
        *,
        contact: dict[str, Any],
        extracted: ResumeExtractedProfile,
        confirmed_personal_website_keys: set[str],
        confirmed_github_keys: set[str],
        enrichments: list[ResumeSourceEnrichment],
        seen_source_keys: set[str],
    ) -> None:
        stale_confirmation_keys: set[str] = set()
        retained_enrichments: list[ResumeSourceEnrichment] = []
        for enrichment in enrichments:
            is_inferred_confirmation = (
                enrichment.label in {"Personal Website", "GitHub Profile"}
                and enrichment.origin == "resume_inference"
                and enrichment.status == "confirmation_needed"
            )
            if not is_inferred_confirmation:
                retained_enrichments.append(enrichment)
                continue
            if enrichment.label == "Personal Website":
                source_key = normalized_website_identity_key(enrichment.url)
                if source_key:
                    stale_confirmation_keys.add(f"website:{source_key}")
            else:
                github_username = self._normalize_github_username(enrichment.url)
                if github_username:
                    stale_confirmation_keys.add(f"github:{github_username.casefold()}")
        if stale_confirmation_keys:
            seen_source_keys.difference_update(stale_confirmation_keys)
            enrichments[:] = retained_enrichments

        existing_website_links = self._coerce_website_links(contact.get("cWebsiteLink"))
        existing_website_keys = {
            normalized_website_identity_key(url)
            for url in existing_website_links
            if normalized_website_identity_key(url)
        }

        added_count = 0
        for website_url in extracted.website_links:
            source_key = normalized_website_identity_key(website_url)
            if not source_key:
                continue
            if source_key in existing_website_keys:
                continue
            dedupe_source_key = f"website:{source_key}"
            if dedupe_source_key in seen_source_keys:
                continue
            if source_key in confirmed_personal_website_keys:
                continue
            enrichments.append(
                ResumeSourceEnrichment(
                    label="Personal Website",
                    url=website_url,
                    origin="resume_inference",
                    status="confirmation_needed",
                    detail="Inferred from the resume. Confirm to fetch and reparse.",
                )
            )
            seen_source_keys.add(dedupe_source_key)
            added_count += 1
            if added_count >= PROFILE_SOURCE_MAX_WEBSITES:
                break

        existing_github_username = self._normalize_github_username(
            contact.get("cGitHubUsername")
        )
        existing_github_key = (
            existing_github_username.casefold() if existing_github_username else None
        )
        inferred_github_username = self._normalize_github_username(
            extracted.github_username
        )
        if not inferred_github_username:
            return

        inferred_github_key = inferred_github_username.casefold()
        if inferred_github_key == existing_github_key:
            return

        dedupe_source_key = f"github:{inferred_github_key}"
        if dedupe_source_key in seen_source_keys:
            return
        if inferred_github_key in confirmed_github_keys:
            return

        enrichments.append(
            ResumeSourceEnrichment(
                label="GitHub Profile",
                url=f"https://github.com/{inferred_github_username}",
                origin="resume_inference",
                status="confirmation_needed",
                detail="Inferred from the resume. Confirm to fetch and reparse.",
            )
        )
        seen_source_keys.add(dedupe_source_key)

    def _build_initial_external_source_candidates(
        self,
        *,
        contact: dict[str, Any],
        explicit_personal_websites: list[str] | None = None,
        explicit_github_usernames: list[str] | None = None,
    ) -> list[_ExternalProfileSourceCandidate]:
        candidates: list[_ExternalProfileSourceCandidate] = []
        added_website_source_keys: set[str] = set()
        added_linkedin_website_keys: set[str] = set()
        website_budget = PROFILE_SOURCE_MAX_WEBSITES

        explicit_website_links = self._coerce_fetchable_website_links(
            explicit_personal_websites
        )
        for website_url, source_key in explicit_website_links:
            if not source_key or source_key in added_website_source_keys:
                continue
            if website_budget <= 0:
                break
            added_website_source_keys.add(source_key)
            linkedin_website_key = self._canonical_linkedin_website_source_key(
                website_url
            )
            if linkedin_website_key:
                added_linkedin_website_keys.add(linkedin_website_key)
            website_budget -= 1
            candidates.append(
                _ExternalProfileSourceCandidate(
                    label="Personal Website",
                    url=website_url,
                    origin="resume_confirmation",
                    source_key=f"website:{source_key}",
                )
            )

        website_links = self._coerce_fetchable_website_links(
            contact.get("cWebsiteLink")
        )
        for website_url, source_key in website_links:
            if not source_key or source_key in added_website_source_keys:
                continue
            if website_budget <= 0:
                break
            added_website_source_keys.add(source_key)
            linkedin_website_key = self._canonical_linkedin_website_source_key(
                website_url
            )
            if linkedin_website_key:
                added_linkedin_website_keys.add(linkedin_website_key)
            website_budget -= 1
            candidates.append(
                _ExternalProfileSourceCandidate(
                    label="Personal Website",
                    url=website_url,
                    origin="crm",
                    source_key=f"website:{source_key}",
                )
            )

        linkedin_profile_url = self._normalize_linkedin_profile_url(
            contact.get(LINKEDIN_FIELD)
        )
        if linkedin_profile_url:
            linkedin_source_key = self._canonical_linkedin_website_source_key(
                linkedin_profile_url
            )
            if linkedin_source_key in added_linkedin_website_keys:
                linkedin_profile_url = None
        if linkedin_profile_url:
            candidates.append(
                _ExternalProfileSourceCandidate(
                    label="LinkedIn Profile",
                    url=linkedin_profile_url,
                    origin="crm",
                    source_key=f"linkedin:{linkedin_profile_url.casefold()}",
                )
            )

        explicit_github_keys: set[str] = set()
        for username in explicit_github_usernames or []:
            normalized_username = self._normalize_github_username(username)
            if not normalized_username:
                continue
            github_key = normalized_username.casefold()
            if github_key in explicit_github_keys:
                continue
            explicit_github_keys.add(github_key)
            candidates.append(
                _ExternalProfileSourceCandidate(
                    label="GitHub Profile",
                    url=f"https://github.com/{normalized_username}",
                    origin="resume_confirmation",
                    source_key=f"github:{github_key}",
                )
            )

        github_username = self._normalize_github_username(
            contact.get("cGitHubUsername")
        )
        if github_username:
            candidates.append(
                _ExternalProfileSourceCandidate(
                    label="GitHub Profile",
                    url=f"https://github.com/{github_username}",
                    origin="crm",
                    source_key=f"github:{github_username.casefold()}",
                )
            )
        return candidates

    def _contact_has_external_profile_sources(
        self,
        *,
        contact: dict[str, Any],
        explicit_personal_websites: list[str] | None = None,
        explicit_github_usernames: list[str] | None = None,
    ) -> bool:
        if self._coerce_website_links(explicit_personal_websites):
            return True
        if self._normalize_linkedin_profile_url(contact.get(LINKEDIN_FIELD)):
            return True
        if any(
            self._normalize_github_username(username)
            for username in explicit_github_usernames or []
        ):
            return True
        if self._coerce_website_links(contact.get("cWebsiteLink")):
            return True
        return (
            self._normalize_github_username(contact.get("cGitHubUsername")) is not None
        )

    def _fetch_external_profile_sources(
        self,
        candidates: list[_ExternalProfileSourceCandidate],
        *,
        seen_source_keys: set[str],
        source_label_counts: dict[str, int],
    ) -> tuple[dict[str, str], list[ResumeSourceEnrichment]]:
        extra_sources: dict[str, str] = {}
        enrichments: list[ResumeSourceEnrichment] = []

        for candidate in candidates:
            if candidate.source_key in seen_source_keys:
                continue

            try:
                fetched = self._fetch_external_profile_source_text(
                    candidate.url,
                    allow_javascript_fallback=candidate.label == "Personal Website",
                )
            except Exception as exc:
                logger.warning(
                    "External profile source fetch failed label=%s origin=%s url=%s error=%s",
                    candidate.label,
                    candidate.origin,
                    candidate.url,
                    exc,
                )
                enrichments.append(
                    ResumeSourceEnrichment(
                        label=candidate.label,
                        url=candidate.url,
                        origin=candidate.origin,
                        status="failed",
                        detail=self._summarize_external_profile_source_error(exc),
                    )
                )
                continue
            seen_source_keys.add(candidate.source_key)

            label_base = (
                "github_profile"
                if candidate.label.casefold() == "github profile"
                else "linkedin_profile"
                if candidate.label.casefold() == "linkedin profile"
                else "personal_website"
            )
            next_index = source_label_counts.get(label_base, 0) + 1
            source_label_counts[label_base] = next_index
            source_label = (
                label_base if next_index == 1 else f"{label_base}_{next_index}"
            )
            extra_sources[source_label] = self._render_external_profile_source_text(
                label=candidate.label,
                url=candidate.url,
                content=fetched,
            )
            enrichments.append(
                ResumeSourceEnrichment(
                    label=candidate.label,
                    url=candidate.url,
                    origin=candidate.origin,
                    status="used",
                )
            )

        return extra_sources, enrichments

    @staticmethod
    def _summarize_external_profile_source_error(error: Exception) -> str:
        detail = str(error).strip()
        if not detail:
            return "External source fetch failed"
        if "Browser logs:" in detail:
            detail = detail.split("Browser logs:", 1)[0].strip()
        lines = [line.strip() for line in detail.splitlines() if line.strip()]
        if lines:
            detail = lines[0]
        if len(detail) > 240:
            detail = f"{detail[:237].rstrip()}..."
        return detail

    def _fetch_external_profile_source_text(
        self,
        url: str,
        *,
        allow_javascript_fallback: bool = False,
    ) -> str:
        diagnostics = self.inspect_profile_source_fetch(
            url,
            allow_javascript_fallback=allow_javascript_fallback,
        )
        if diagnostics.selected_text:
            return diagnostics.selected_text
        raise ValueError(
            diagnostics.error or "Profile page did not contain usable text"
        )

    def inspect_profile_source_fetch(
        self,
        url: str,
        *,
        allow_javascript_fallback: bool = False,
    ) -> ProfileSourceFetchDiagnostics:
        session = self._create_profile_source_http_session()
        try:
            response: ProfileSourceHttpResponse | None = None
            last_fetch_error: ValueError | None = None
            browser_attempted = False
            for candidate_url in self._iter_profile_source_fetch_urls(
                url,
                allow_javascript_fallback=allow_javascript_fallback,
            ):
                try:
                    response = self._fetch_external_profile_source_response(
                        candidate_url,
                        session=session,
                    )
                    break
                except ValueError as exc:
                    last_fetch_error = exc
                    retryable_browser_error = False
                    if (
                        allow_javascript_fallback
                        and self._should_reset_profile_source_session(str(exc))
                    ):
                        browser_attempted = True
                        try:
                            (
                                browser_final_url,
                                direct_browser_text,
                            ) = self._fetch_external_profile_source_text_with_browser_direct(
                                candidate_url
                            )
                        except ValueError as browser_exc:
                            last_fetch_error = browser_exc
                            retryable_browser_error = (
                                self._is_retryable_profile_fetch_error(str(browser_exc))
                            )
                            if not retryable_browser_error:
                                raise browser_exc
                        else:
                            return ProfileSourceFetchDiagnostics(
                                url=url,
                                final_url=browser_final_url,
                                content_type="text/html",
                                selected_text=direct_browser_text,
                                curl_text=None,
                                browser_attempted=True,
                                browser_used=True,
                                browser_text=direct_browser_text,
                                error=None,
                            )
                    if retryable_browser_error:
                        continue
                    if not self._is_retryable_profile_fetch_error(str(exc)):
                        raise

            if response is None:
                raise last_fetch_error or ValueError("Profile fetch failed")
            extracted = ""
            extraction_error: ValueError | None = None
            try:
                extracted = self._extract_profile_source_text(
                    body=response.body,
                    content_type=response.content_type,
                )
            except ValueError as exc:
                extraction_error = exc

            browser_used = False
            browser_text: str | None = None
            if (
                allow_javascript_fallback
                and self._should_retry_profile_source_with_browser(
                    body=response.body,
                    content_type=response.content_type,
                    extracted_text=extracted,
                )
            ):
                browser_attempted = True
                try:
                    browser_text = (
                        self._fetch_external_profile_source_text_with_browser(
                            response,
                            session=session,
                        )
                    )
                except ValueError as exc:
                    logger.info(
                        "Profile JS fallback failed url=%s error=%s",
                        response.final_url,
                        exc,
                    )
                else:
                    browser_used = self._rendered_profile_source_text_is_better(
                        rendered_text=browser_text,
                        extracted_text=extracted,
                    )

            selected_text: str | None = None
            error: str | None = None
            if browser_used and browser_text:
                selected_text = browser_text
            elif extracted:
                selected_text = extracted
            elif extraction_error is not None:
                error = str(extraction_error)
            else:
                error = "Profile page did not contain usable text"

            return ProfileSourceFetchDiagnostics(
                url=url,
                final_url=response.final_url,
                content_type=response.content_type,
                selected_text=selected_text,
                curl_text=extracted or None,
                browser_attempted=browser_attempted,
                browser_used=browser_used,
                browser_text=browser_text,
                error=error,
            )
        finally:
            session.close()

    def _iter_profile_source_fetch_urls(
        self,
        url: str,
        *,
        allow_javascript_fallback: bool,
    ) -> list[str]:
        candidates = [url]
        if not allow_javascript_fallback:
            return candidates

        try:
            parsed = urlsplit(url)
        except Exception:
            return candidates

        if parsed.scheme.lower() != "https":
            return candidates

        host = (parsed.hostname or "").strip()
        if not host:
            return candidates

        seen = {url}
        alternate_netloc = self._alternate_profile_host_netloc(parsed)
        if parsed.port in {None, 443} and alternate_netloc:
            alternate_https_candidate = urlunsplit(
                parsed._replace(netloc=alternate_netloc)
            )
            if alternate_https_candidate not in seen:
                seen.add(alternate_https_candidate)
                candidates.append(alternate_https_candidate)

        return candidates

    @staticmethod
    def _is_retryable_profile_fetch_error(error: str) -> bool:
        normalized = error.casefold()
        if "profile fetch failed:" in normalized and any(
            marker in normalized
            for marker in (
                "tls connect error",
                "tlsv1_alert_internal_error",
                "tlsv1 alert internal error",
                "ssl:",
            )
        ):
            return True
        return "javascript profile fetch failed:" in normalized and any(
            marker in normalized
            for marker in PROFILE_SOURCE_TRANSIENT_BROWSER_ERROR_MARKERS
        )

    @staticmethod
    def _alternate_profile_host_netloc(parsed: Any) -> str | None:
        host = (parsed.hostname or "").strip()
        if not host:
            return None
        if host.casefold().startswith("www."):
            alternate_host = host[4:]
        else:
            alternate_host = f"www.{host}"
        return ResumeProfileProcessor._swap_url_port(
            parsed,
            new_host=alternate_host,
            new_port=parsed.port,
        )

    @staticmethod
    def _swap_url_port(
        parsed: Any,
        *,
        new_host: str | None = None,
        new_port: int | None,
    ) -> str:
        host = new_host or (parsed.hostname or "").strip()
        if not host:
            return parsed.netloc
        if new_port is None:
            return host
        return f"{host}:{new_port}"

    def _fetch_external_profile_source_response(
        self,
        url: str,
        *,
        session: curl_requests.Session | None = None,
    ) -> ProfileSourceHttpResponse:
        return self._request_profile_http_response(
            url,
            method="GET",
            headers={
                "User-Agent": PROFILE_SOURCE_USER_AGENT,
                "Accept": ", ".join(PROFILE_SOURCE_ALLOWED_CONTENT_TYPES),
            },
            body=None,
            max_bytes=self._profile_source_max_bytes_for_url(url),
            require_success=True,
            size_limit_error="Profile page exceeds size limit",
            detect_blocked=True,
            session=session,
        )

    def _fetch_browser_profile_request_response(
        self,
        request: Any,
        *,
        session: curl_requests.Session,
    ) -> ProfileSourceHttpResponse:
        request_headers = {
            str(key): str(value)
            for key, value in getattr(request, "headers", {}).items()
            if str(key).strip().lower() not in {"host", "content-length"}
        }
        return self._request_profile_http_response(
            str(getattr(request, "url", "")).strip(),
            method=str(getattr(request, "method", "GET")).upper(),
            headers=request_headers,
            body=getattr(request, "post_data_buffer", None),
            max_bytes=PROFILE_SOURCE_BROWSER_RESOURCE_MAX_BYTES,
            require_success=False,
            size_limit_error="Browser profile resource exceeds size limit",
            detect_blocked=False,
            session=session,
        )

    def _request_profile_http_response(
        self,
        url: str,
        *,
        method: str,
        headers: dict[str, str],
        body: bytes | None,
        max_bytes: int,
        require_success: bool,
        size_limit_error: str,
        detect_blocked: bool,
        session: curl_requests.Session | None = None,
    ) -> ProfileSourceHttpResponse:
        current_url = url
        owns_session = session is None
        active_session = session or self._create_profile_source_http_session()

        try:
            for _ in range(PROFILE_SOURCE_MAX_REDIRECTS + 1):
                resolution = self._resolve_public_profile_request_target(current_url)
                if isinstance(resolution, str):
                    raise ValueError(resolution)
                host, port, resolved_ips, host_is_ip_literal = resolution

                try:
                    resolve_entries = None
                    if not host_is_ip_literal:
                        resolve_entries = [
                            f"{host}:{port}:{_format_curl_resolve_address(ip)}"
                            for ip in resolved_ips
                        ]
                    self._configure_profile_source_http_session(
                        active_session,
                        resolve_entries=resolve_entries,
                    )
                    response = active_session.request(
                        cast(Any, method),
                        current_url,
                        headers=headers,
                        data=body,
                        timeout=PROFILE_SOURCE_FETCH_TIMEOUT_SECONDS,
                        allow_redirects=False,
                        stream=True,
                    )
                    try:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            redirect_to = response.headers.get("Location")
                            if not redirect_to:
                                raise ValueError(
                                    "Profile URL redirect missing Location header"
                                )
                            current_url = urljoin(current_url, redirect_to)
                            continue

                        payload = self._read_profile_http_response_body(
                            response,
                            max_bytes=max_bytes,
                            size_limit_error=size_limit_error,
                        )
                        result = ProfileSourceHttpResponse(
                            final_url=current_url,
                            status_code=int(response.status_code),
                            headers={
                                str(key).lower(): str(value)
                                for key, value in response.headers.items()
                            },
                            body=payload,
                        )
                        if (
                            detect_blocked
                            and self._profile_source_response_looks_blocked(result)
                        ):
                            raise ValueError(
                                "Profile fetch hit a scraping block; reset session"
                            )
                        if require_success:
                            response.raise_for_status()
                        return result
                    finally:
                        response.close()
                except RequestsError as exc:
                    raise ValueError(f"Profile fetch failed: {exc}") from exc
        finally:
            if owns_session:
                active_session.close()

        raise ValueError("Profile URL exceeded redirect limit")

    def _create_profile_source_http_session(self) -> curl_requests.Session:
        return curl_requests.Session(
            headers={"User-Agent": PROFILE_SOURCE_USER_AGENT},
            impersonate=PROFILE_SOURCE_IMPERSONATE,
        )

    @staticmethod
    def _configure_profile_source_http_session(
        session: curl_requests.Session,
        *,
        resolve_entries: list[str] | None,
    ) -> None:
        if resolve_entries:
            session.curl_options = {CurlOpt.RESOLVE: resolve_entries}
            return
        session.curl_options = {}

    def _read_profile_http_response_body(
        self,
        response: Any,
        *,
        max_bytes: int,
        size_limit_error: str,
    ) -> bytes:
        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                content_length_value = int(content_length)
            except (TypeError, ValueError):
                content_length_value = None
            if content_length_value is not None and content_length_value > max_bytes:
                raise ValueError(size_limit_error)

        payload = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
            if not chunk:
                continue
            payload.extend(chunk)
            if len(payload) > max_bytes:
                raise ValueError(size_limit_error)
        return bytes(payload)

    def _profile_source_max_bytes_for_url(self, url: str) -> int:
        host = (urlsplit(url).hostname or "").strip().casefold()
        if host == "linkedin.com" or host.endswith(".linkedin.com"):
            return PROFILE_SOURCE_LINKEDIN_MAX_BYTES
        return PROFILE_SOURCE_MAX_BYTES

    def _fetch_external_profile_source_text_with_browser(
        self,
        initial_response: ProfileSourceHttpResponse,
        *,
        session: curl_requests.Session,
    ) -> str:
        try:
            from cloakbrowser import launch_context  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ValueError("JavaScript browser fallback is unavailable") from exc

        navigation_url = initial_response.final_url
        validation_error = self._validate_browser_profile_navigation_url(navigation_url)
        if validation_error:
            raise ValueError(validation_error)
        retry_with_fresh_session = False
        try:
            return self._fetch_external_profile_source_text_with_browser_once(
                initial_response,
                session=session,
                launch_context=launch_context,
            )
        except ValueError as exc:
            retry_with_fresh_session = self._should_reset_profile_source_session(
                str(exc)
            )
            if not retry_with_fresh_session:
                raise

        logger.info("Resetting shared profile fetch session for %s", navigation_url)
        fresh_session = self._create_profile_source_http_session()
        try:
            fresh_response = self._fetch_external_profile_source_response(
                navigation_url,
                session=fresh_session,
            )
            return self._fetch_external_profile_source_text_with_browser_once(
                fresh_response,
                session=fresh_session,
                launch_context=launch_context,
            )
        finally:
            fresh_session.close()

    def _fetch_external_profile_source_text_with_browser_direct(
        self,
        navigation_url: str,
    ) -> tuple[str, str]:
        try:
            from cloakbrowser import launch_context  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ValueError("JavaScript browser fallback is unavailable") from exc

        validation_error = self._validate_browser_profile_navigation_url(navigation_url)
        if validation_error:
            raise ValueError(validation_error)

        relaxed_navigation_url = (
            self._resolve_direct_browser_allowlisted_navigation_url(navigation_url)
        )
        allowed_browser_hosts = (
            self._direct_browser_allowed_host_roots(relaxed_navigation_url)
            if relaxed_navigation_url
            else frozenset()
        )
        active_navigation_url = relaxed_navigation_url or navigation_url
        session: curl_requests.Session | None = None
        response_cache: dict[str, ProfileSourceHttpResponse] = {}
        context = None
        try:
            context = launch_context(
                user_agent=PROFILE_SOURCE_USER_AGENT,
                viewport=PROFILE_SOURCE_BROWSER_VIEWPORT,
                is_mobile=True,
                has_touch=True,
                device_scale_factor=PROFILE_SOURCE_BROWSER_DEVICE_SCALE_FACTOR,
            )
            page = context.new_page()
            if relaxed_navigation_url:
                page.route(
                    "**/*",
                    lambda route: self._handle_relaxed_browser_profile_request_route(
                        route,
                        allowed_host_roots=allowed_browser_hosts,
                    ),
                )
            else:
                session = self._create_profile_source_http_session()
                page.route(
                    "**/*",
                    lambda route: self._handle_browser_profile_request_route(
                        route,
                        response_cache,
                        session=session,
                    ),
                )
            page.goto(
                active_navigation_url,
                wait_until="domcontentloaded",
                timeout=PROFILE_SOURCE_BROWSER_TIMEOUT_MS,
            )
            page.wait_for_timeout(PROFILE_SOURCE_BROWSER_POST_NAV_WAIT_MS)
            final_page_url = str(getattr(page, "url", "")).strip()
            validation_error = self._validate_browser_profile_navigation_url(
                final_page_url
            )
            if validation_error:
                raise ValueError(validation_error)
            if relaxed_navigation_url and not self._browser_host_matches_allowed_roots(
                final_page_url,
                allowed_host_roots=allowed_browser_hosts,
            ):
                raise ValueError("Direct browser fallback navigated outside allowlist")
            rendered_html = page.content()
            rendered_text = self._extract_browser_rendered_profile_source_text(
                rendered_html,
                navigation_url=final_page_url,
            )
            return final_page_url, rendered_text
        except Exception as exc:
            raise ValueError(f"JavaScript profile fetch failed: {exc}") from exc
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    logger.debug("Failed to close CloakBrowser for %s", navigation_url)
            if session is not None:
                session.close()

    def _resolve_direct_browser_allowlisted_navigation_url(
        self,
        navigation_url: str,
    ) -> str | None:
        if self._is_direct_browser_allowed_host(navigation_url):
            return navigation_url
        try:
            final_url = self._resolve_profile_redirect_target(navigation_url)
        except ValueError:
            return None
        if self._is_direct_browser_allowed_host(final_url):
            return final_url
        return None

    def _resolve_profile_redirect_target(
        self,
        url: str,
        *,
        session: curl_requests.Session | None = None,
    ) -> str:
        current_url = url
        owns_session = session is None
        active_session = session or self._create_profile_source_http_session()

        try:
            for _ in range(PROFILE_SOURCE_MAX_REDIRECTS + 1):
                resolution = self._resolve_public_profile_request_target(current_url)
                if isinstance(resolution, str):
                    raise ValueError(resolution)
                host, port, resolved_ips, host_is_ip_literal = resolution
                try:
                    resolve_entries = None
                    if not host_is_ip_literal:
                        resolve_entries = [
                            f"{host}:{port}:{_format_curl_resolve_address(ip)}"
                            for ip in resolved_ips
                        ]
                    self._configure_profile_source_http_session(
                        active_session,
                        resolve_entries=resolve_entries,
                    )
                    response = active_session.request(
                        "GET",
                        current_url,
                        headers={"User-Agent": PROFILE_SOURCE_USER_AGENT},
                        timeout=PROFILE_SOURCE_FETCH_TIMEOUT_SECONDS,
                        allow_redirects=False,
                        stream=True,
                    )
                    try:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            redirect_to = response.headers.get("Location")
                            if not redirect_to:
                                raise ValueError(
                                    "Profile URL redirect missing Location header"
                                )
                            current_url = urljoin(current_url, redirect_to)
                            continue
                        return current_url
                    finally:
                        response.close()
                except RequestsError as exc:
                    raise ValueError(f"Profile fetch failed: {exc}") from exc
        finally:
            if owns_session:
                active_session.close()

        raise ValueError("Profile URL exceeded redirect limit")

    @staticmethod
    def _is_direct_browser_allowed_host(candidate_url: str) -> bool:
        host = (urlsplit(candidate_url).hostname or "").strip().casefold().rstrip(".")
        if not host:
            return False
        return any(
            host == allowed_host or host.endswith(f".{allowed_host}")
            for allowed_host in PROFILE_SOURCE_DIRECT_BROWSER_ALLOWED_HOSTS
        )

    @staticmethod
    def _direct_browser_allowed_host_roots(candidate_url: str) -> frozenset[str]:
        host = (urlsplit(candidate_url).hostname or "").strip().casefold().rstrip(".")
        matched_roots = {
            allowed_host
            for allowed_host in PROFILE_SOURCE_DIRECT_BROWSER_ALLOWED_HOSTS
            if host == allowed_host or host.endswith(f".{allowed_host}")
        }
        return frozenset(matched_roots)

    @staticmethod
    def _browser_host_matches_allowed_roots(
        candidate_url: str,
        *,
        allowed_host_roots: frozenset[str],
    ) -> bool:
        host = (urlsplit(candidate_url).hostname or "").strip().casefold().rstrip(".")
        if not host:
            return False
        return any(
            host == allowed_host or host.endswith(f".{allowed_host}")
            for allowed_host in allowed_host_roots
        )

    def _handle_relaxed_browser_profile_request_route(
        self,
        route: Any,
        *,
        allowed_host_roots: frozenset[str],
    ) -> None:
        request = route.request
        request_url = str(getattr(request, "url", "")).strip()
        scheme = urlsplit(request_url).scheme.lower()
        if scheme in {"data", "about", "blob"}:
            route.continue_()
            return
        if not self._browser_host_matches_allowed_roots(
            request_url,
            allowed_host_roots=allowed_host_roots,
        ):
            logger.info(
                "Blocked relaxed direct browser request outside allowlist url=%s",
                request_url,
            )
            route.abort()
            return
        validation_error = self._validate_browser_profile_request_url(request_url)
        if validation_error:
            logger.info(
                "Blocked relaxed direct browser request url=%s error=%s",
                request_url,
                validation_error,
            )
            route.abort()
            return
        route.continue_()

    def _fetch_external_profile_source_text_with_browser_once(
        self,
        initial_response: ProfileSourceHttpResponse,
        *,
        session: curl_requests.Session,
        launch_context: Callable[..., Any],
    ) -> str:
        navigation_url = initial_response.final_url
        response_cache: dict[str, ProfileSourceHttpResponse] = {
            initial_response.final_url: initial_response
        }
        context = None
        try:
            context = launch_context(
                user_agent=PROFILE_SOURCE_USER_AGENT,
                viewport=PROFILE_SOURCE_BROWSER_VIEWPORT,
                is_mobile=True,
                has_touch=True,
                device_scale_factor=PROFILE_SOURCE_BROWSER_DEVICE_SCALE_FACTOR,
            )
            self._seed_browser_profile_session(
                context,
                session=session,
                navigation_url=navigation_url,
            )
            page = context.new_page()
            page.route(
                "**/*",
                lambda route: self._handle_browser_profile_request_route(
                    route,
                    response_cache,
                    session=session,
                ),
            )
            page.goto(
                navigation_url,
                wait_until="networkidle",
                timeout=PROFILE_SOURCE_BROWSER_TIMEOUT_MS,
            )
            final_page_url = str(getattr(page, "url", "")).strip()
            validation_error = self._validate_browser_profile_navigation_url(
                final_page_url
            )
            if validation_error:
                raise ValueError(validation_error)
            rendered_html = page.content()
        except Exception as exc:
            raise ValueError(f"JavaScript profile fetch failed: {exc}") from exc
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    logger.debug("Failed to close CloakBrowser for %s", navigation_url)

        return self._extract_browser_rendered_profile_source_text(
            rendered_html,
            navigation_url=final_page_url,
        )

    def _extract_profile_source_text(self, *, body: bytes, content_type: str) -> str:
        normalized_type = content_type.split(";", 1)[0].strip().lower()
        if (
            normalized_type
            and normalized_type not in PROFILE_SOURCE_ALLOWED_CONTENT_TYPES
        ):
            if not normalized_type.startswith("text/"):
                raise ValueError(f"Unsupported profile content type: {normalized_type}")

        decoded = body.decode("utf-8", errors="ignore")
        if normalized_type in {"text/html", "application/xhtml+xml"} or (
            "<html" in decoded.casefold()
        ):
            extracted = self._extract_text_from_html(decoded)
        else:
            extracted = re.sub(r"\s+", " ", decoded).strip()

        if not extracted:
            raise ValueError("Profile page did not contain usable text")
        return extracted[:PROFILE_SOURCE_MAX_TEXT_CHARS]

    def _should_retry_profile_source_with_browser(
        self,
        *,
        body: bytes,
        content_type: str,
        extracted_text: str,
    ) -> bool:
        normalized_type = content_type.split(";", 1)[0].strip().lower()
        decoded = body.decode("utf-8", errors="ignore")
        html_lower = decoded.casefold()
        is_html = normalized_type in {"text/html", "application/xhtml+xml"} or (
            "<html" in html_lower
        )
        if not is_html:
            return False

        stripped_text = extracted_text.strip()
        word_count = len(re.findall(r"\w+", stripped_text))
        is_sparse = (
            len(stripped_text) <= PROFILE_SOURCE_JS_SPARSE_TEXT_MAX_CHARS
            and word_count <= PROFILE_SOURCE_JS_SPARSE_TEXT_MAX_WORDS
        )
        if not is_sparse:
            return False

        if any(marker in html_lower for marker in PROFILE_SOURCE_JS_RENDER_MARKERS):
            return True
        return (
            len(decoded) >= PROFILE_SOURCE_JS_HTML_MIN_CHARS and "<script" in html_lower
        )

    def _rendered_profile_source_text_is_better(
        self,
        *,
        rendered_text: str,
        extracted_text: str,
    ) -> bool:
        rendered = rendered_text.strip()
        extracted = extracted_text.strip()
        if not rendered:
            return False
        if not extracted:
            return True

        rendered_words = len(re.findall(r"\w+", rendered))
        extracted_words = len(re.findall(r"\w+", extracted))
        return (
            len(rendered) >= len(extracted) + 20
            or rendered_words >= extracted_words + 5
        )

    def _handle_browser_profile_request_route(
        self,
        route: Any,
        response_cache: dict[str, ProfileSourceHttpResponse],
        *,
        session: curl_requests.Session,
    ) -> None:
        request = route.request
        request_url = str(getattr(request, "url", "")).strip()
        validation_error = self._validate_browser_profile_request_url(request_url)
        if validation_error:
            logger.info(
                "Blocked non-public browser profile request url=%s error=%s",
                request_url,
                validation_error,
            )
            route.abort()
            return
        scheme = urlsplit(request_url).scheme.lower()
        if scheme in {"data", "about", "blob"}:
            route.continue_()
            return

        request_method = str(getattr(request, "method", "GET")).upper()
        response = response_cache.get(request_url) if request_method == "GET" else None
        if response is None:
            response = self._fetch_browser_profile_request_response(
                request,
                session=session,
            )
            if request_method == "GET":
                response_cache[request_url] = response

        route.fulfill(
            status=response.status_code,
            headers=self._browser_route_response_headers(response),
            body=response.body,
        )

    def _validate_browser_profile_request_url(self, candidate_url: str) -> str | None:
        parsed = urlsplit(candidate_url)
        scheme = parsed.scheme.lower()
        if not scheme:
            return "Profile request URL must specify a scheme"
        if scheme in {"http", "https"}:
            return self._validate_public_profile_url(candidate_url)
        if scheme in {"data", "about", "blob"}:
            return None
        return f"Profile request URL scheme '{scheme}' is not allowed"

    def _validate_browser_profile_navigation_url(
        self, candidate_url: str
    ) -> str | None:
        parsed = urlsplit(candidate_url)
        if parsed.scheme.lower() not in {"http", "https"}:
            return "Profile URL must use http or https"
        return self._validate_public_profile_url(candidate_url)

    def _extract_rendered_profile_source_text(
        self,
        rendered_html: str,
        *,
        navigation_url: str | None = None,
    ) -> str:
        rendered_body = rendered_html.encode("utf-8")
        if len(rendered_body) > self._profile_source_max_bytes_for_url(
            navigation_url or ""
        ):
            raise ValueError("Rendered profile page exceeds size limit")
        return self._extract_profile_source_text(
            body=rendered_body,
            content_type="text/html",
        )

    def _extract_browser_rendered_profile_source_text(
        self,
        rendered_html: str,
        *,
        navigation_url: str | None = None,
    ) -> str:
        rendered_text = self._extract_rendered_profile_source_text(
            rendered_html,
            navigation_url=navigation_url,
        )
        if not self._profile_source_html_looks_blocked(rendered_html):
            return rendered_text

        stripped_text = rendered_text.strip()
        word_count = len(re.findall(r"\w+", stripped_text))
        if self._profile_source_html_looks_blocked(stripped_text) or (
            len(stripped_text) <= PROFILE_SOURCE_JS_SPARSE_TEXT_MAX_CHARS
            and word_count <= PROFILE_SOURCE_JS_SPARSE_TEXT_MAX_WORDS
        ):
            raise ValueError("JavaScript profile fetch hit a scraping block")
        return rendered_text

    @staticmethod
    def _browser_route_response_headers(
        response: ProfileSourceHttpResponse,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        content_type = response.content_type
        if content_type:
            headers["content-type"] = content_type
        cache_control = str(response.headers.get("cache-control", "")).strip()
        if cache_control:
            headers["cache-control"] = cache_control
        set_cookie = str(response.headers.get("set-cookie", "")).strip()
        if set_cookie:
            headers["set-cookie"] = set_cookie
        return headers

    def _seed_browser_profile_session(
        self,
        context: Any,
        *,
        session: curl_requests.Session,
        navigation_url: str,
    ) -> None:
        cookies: list[dict[str, Any]] = []
        for cookie in session.cookies.jar:
            cookie_payload = self._browser_cookie_from_curl_cookie(
                cookie,
                navigation_url=navigation_url,
            )
            if cookie_payload is not None:
                cookies.append(cookie_payload)
        if cookies:
            context.add_cookies(cookies)

    @staticmethod
    def _browser_cookie_from_curl_cookie(
        cookie: Any,
        *,
        navigation_url: str,
    ) -> dict[str, Any] | None:
        name = str(getattr(cookie, "name", "")).strip()
        value = str(getattr(cookie, "value", ""))
        if not name:
            return None

        payload: dict[str, Any] = {
            "name": name,
            "value": value,
            "path": str(getattr(cookie, "path", "/") or "/"),
            "secure": bool(getattr(cookie, "secure", False)),
        }
        domain = str(getattr(cookie, "domain", "") or "").strip()
        if domain:
            payload["domain"] = domain
        else:
            payload["url"] = navigation_url
        expires = getattr(cookie, "expires", None)
        if isinstance(expires, (int, float)) and expires > 0:
            payload["expires"] = float(expires)
        return payload

    @staticmethod
    def _should_reset_profile_source_session(error: str) -> bool:
        normalized = error.casefold()
        return any(
            marker in normalized
            for marker in (
                "scraping block",
                "timed out",
                "timeout",
                *PROFILE_SOURCE_TRANSIENT_BROWSER_ERROR_MARKERS,
            )
        )

    @staticmethod
    def _profile_source_html_looks_blocked(rendered_html: str) -> bool:
        return any(
            pattern.search(rendered_html) for pattern in PROFILE_SOURCE_BLOCKED_PATTERNS
        )

    @staticmethod
    def _profile_source_response_looks_blocked(
        response: ProfileSourceHttpResponse,
    ) -> bool:
        if response.status_code in PROFILE_SOURCE_BLOCKED_STATUS_CODES:
            return True
        return ResumeProfileProcessor._profile_source_html_looks_blocked(
            response.body.decode("utf-8", errors="ignore")
        )

    def _render_external_profile_source_text(
        self,
        *,
        label: str,
        url: str,
        content: str,
    ) -> str:
        return "\n".join(
            (
                f"Source: {label}",
                f"URL: {url}",
                "Content:",
                content,
            )
        )

    def _extract_text_from_html(self, value: str) -> str:
        linkedin_text = self._extract_text_from_linkedin_html(value)
        if linkedin_text:
            return linkedin_text

        main_match = re.search(r"(?is)<main[^>]*>(.*?)</main>", value)
        html_value = main_match.group(1) if main_match else value
        title_match = _HTML_TITLE_RE.search(value)
        meta_description = _extract_meta_description(value)

        normalized = _HTML_BLOCK_RE.sub(" ", html_value)
        normalized = _HTML_BREAK_RE.sub("\n", normalized)
        normalized = _HTML_BLOCK_CLOSE_RE.sub("\n", normalized)
        normalized = _HTML_TAG_RE.sub(" ", normalized)
        normalized = unescape(normalized)
        normalized = re.sub(r"[ \t\r\f\v]+", " ", normalized)
        normalized_lines = [
            line
            for line in (
                re.sub(r"\s+", " ", raw_line).strip()
                for raw_line in normalized.splitlines()
            )
            if line and not self._is_low_value_html_text_line(line)
        ]
        normalized = "\n".join(normalized_lines).strip()

        text_parts: list[str] = []
        if title_match:
            title = re.sub(r"\s+", " ", unescape(title_match.group(1))).strip()
            if title:
                text_parts.append(f"Title: {title}")
        if meta_description:
            description = re.sub(
                r"\s+",
                " ",
                unescape(meta_description),
            ).strip()
            if description:
                text_parts.append(f"Description: {description}")
        if normalized:
            text_parts.append(normalized)
        return "\n".join(text_parts).strip()

    def _extract_text_from_linkedin_html(self, value: str) -> str | None:
        if not self._is_linkedin_public_profile_html(value):
            return None

        lines = self._extract_html_text_lines(value)
        if not lines:
            return None
        filtered_lines = self._dedupe_lines(
            line for line in lines if not self._is_linkedin_noise_line(line)
        )
        if not filtered_lines:
            return None

        title_match = _HTML_TITLE_RE.search(value)
        name: str | None = None
        headline: str | None = None
        if title_match:
            title = re.sub(r"\s+", " ", unescape(title_match.group(1))).strip()
            if title:
                title_root = title.removesuffix(" | LinkedIn").strip()
                name, _, headline_part = title_root.partition(" - ")
                name = name.strip() or None
                headline = headline_part.strip() or None

        location = self._extract_linkedin_location_from_html(value)
        if not location:
            location = self._extract_linkedin_location(filtered_lines)

        sections = self._extract_linkedin_sections(filtered_lines)
        websites = self._format_linkedin_websites(sections.pop("Websites", []))
        has_structured_content = bool(websites) or any(sections.values())
        if not has_structured_content:
            return None

        parts: list[str] = []
        if name:
            parts.append(f"Name: {name}")
        if headline:
            parts.append(f"Headline: {headline}")
        if location:
            parts.append(f"Location: {location}")

        if websites:
            if parts:
                parts.append("")
            parts.append("Websites:")
            parts.extend(f"- {item}" for item in websites)

        for heading in (
            "Experience",
            "Education",
            "Publications",
            "Patents",
            "Honors & Awards",
            "Languages",
        ):
            section_lines = sections.get(heading, [])
            if not section_lines:
                continue
            if parts:
                parts.append("")
            parts.append(f"{heading}:")
            parts.extend(section_lines)

        return "\n".join(parts).strip() or None

    @staticmethod
    def _is_linkedin_public_profile_html(value: str) -> bool:
        lowered = value.casefold()
        if "| linkedin</title>" not in lowered:
            return False
        has_profile_pagekey = _LINKEDIN_PROFILE_PAGEKEY_RE.search(value) is not None
        has_profile_url = _LINKEDIN_PROFILE_CANONICAL_URL_RE.search(value) is not None
        if not has_profile_pagekey or not has_profile_url:
            return False
        title_match = _HTML_TITLE_RE.search(value)
        if not title_match:
            return False
        title = re.sub(r"\s+", " ", unescape(title_match.group(1))).strip()
        return " - " in title

    def _extract_html_text_lines(self, value: str) -> list[str]:
        main_match = re.search(r"(?is)<main[^>]*>(.*?)</main>", value)
        html_value = main_match.group(1) if main_match else value
        normalized = re.sub(r"(?is)<!--.*?-->", " ", html_value)
        normalized = _HTML_BLOCK_RE.sub(" ", normalized)
        normalized = _HTML_BREAK_RE.sub("\n", normalized)
        normalized = _HTML_BLOCK_CLOSE_RE.sub("\n", normalized)
        normalized = _HTML_TAG_RE.sub("\n", normalized)
        normalized = unescape(normalized)
        normalized = normalized.replace("\xa0", " ")
        return [
            line
            for line in (
                re.sub(r"\s+", " ", raw_line).strip()
                for raw_line in normalized.splitlines()
            )
            if line and not self._is_low_value_html_text_line(line)
        ]

    @staticmethod
    def _dedupe_lines(lines: Any) -> list[str]:
        deduped: list[str] = []
        previous: str | None = None
        for raw_line in lines:
            line = str(raw_line).strip()
            if not line or line == previous:
                continue
            deduped.append(line)
            previous = line
        return deduped

    @staticmethod
    def _is_linkedin_noise_line(line: str) -> bool:
        lowered = line.casefold()
        if re.search(r"\*]:|\[&|group-hover:|text-color-|font-|leading-\[", line):
            return True
        if line.endswith(" Graphic"):
            return True
        if re.fullmatch(r"sign in to view .+ full profile", lowered):
            return True
        exact_noise_tokens = {
            "skip to main content",
            "join now",
            "sign in",
            "join with email",
            "already on linkedin? sign in",
            "user agreement",
            "privacy policy",
            "cookie policy",
            "view mutual connections",
            "see your mutual connections",
            "report this post",
            "report this profile",
            "report this",
            "close menu",
            "copy",
            "copy link",
            "facebook",
            "x",
            "top content",
            "people",
            "learning",
            "jobs",
            "games",
            "contact info",
            "email or phone",
            "password",
            "forgot password?",
            "forgot password",
            "show all activity",
            "other similar profiles",
            "message",
            "send message",
            "view profile",
            "public_profile__posts",
        }
        return lowered in exact_noise_tokens

    @staticmethod
    def _is_low_value_html_text_line(line: str) -> bool:
        candidate = line.strip()
        if not candidate:
            return False
        if (
            candidate.count("%") >= 3
            and " " not in candidate
            and re.search(r"%[0-9A-Fa-f]{2}", candidate)
        ):
            return True
        if any(
            marker in candidate
            for marker in (
                "__NEXT_DATA__",
                "__NUXT__",
                "window.__",
                "webpackChunk",
            )
        ):
            return True
        if (
            (
                (candidate.startswith("{") and candidate.endswith("}"))
                or (candidate.startswith("[") and candidate.endswith("]"))
            )
            and ('"' in candidate or ":" in candidate)
            and candidate.count(" ") <= 2
        ):
            return True
        return False

    def _extract_linkedin_sections(self, lines: list[str]) -> dict[str, list[str]]:
        indexed_headings = [
            (index, heading)
            for index, line in enumerate(lines)
            if (heading := _LINKEDIN_SECTION_HEADINGS_BY_CASEFOLD.get(line.casefold()))
        ]
        sections: dict[str, list[str]] = {}
        for position, (start_index, heading) in enumerate(indexed_headings):
            end_index = (
                indexed_headings[position + 1][0]
                if position + 1 < len(indexed_headings)
                else len(lines)
            )
            section_lines = self._dedupe_lines(
                line
                for line in lines[start_index + 1 : end_index]
                if not self._is_linkedin_noise_line(line)
            )
            if not section_lines:
                continue
            if heading == "Websites":
                trimmed_lines: list[str] = []
                for line in section_lines:
                    if "similar profiles" in line.casefold():
                        break
                    trimmed_lines.append(line)
                section_lines = trimmed_lines
            sections[heading] = section_lines
        return sections

    @staticmethod
    def _format_linkedin_websites(lines: list[str]) -> list[str]:
        allowed_labels = {
            "blog",
            "company website",
            "other",
            "personal website",
            "portfolio",
            "rss feed",
            "website",
        }
        formatted: list[str] = []
        index = 0
        while index < len(lines):
            current = lines[index]
            if current.casefold().startswith("other similar profiles"):
                break
            if index + 1 < len(lines) and _DOMAIN_LINE_RE.fullmatch(lines[index + 1]):
                if current.casefold() not in allowed_labels:
                    formatted.append(lines[index + 1])
                    index += 2
                    continue
                formatted.append(f"{current}: {lines[index + 1]}")
                index += 2
                continue
            if _DOMAIN_LINE_RE.fullmatch(current):
                formatted.append(current)
            index += 1
        return formatted

    @staticmethod
    def _extract_linkedin_location(lines: list[str]) -> str | None:
        first_section_index = next(
            (
                index
                for index, line in enumerate(lines)
                if line in _LINKEDIN_SECTION_HEADINGS
            ),
            len(lines),
        )
        header_lines = lines[: min(first_section_index, 6)]
        for line in header_lines:
            candidate = line.strip()
            if ResumeProfileProcessor._looks_like_linkedin_location_candidate(
                candidate
            ):
                return candidate
        return None

    @staticmethod
    def _extract_linkedin_location_from_html(html: str) -> str | None:
        for match in re.finditer(
            r'"addressLocality"\s*:\s*"([^"]+)"',
            html,
            flags=re.IGNORECASE,
        ):
            candidate = re.sub(r"\s+", " ", unescape(match.group(1))).strip()
            if ResumeProfileProcessor._looks_like_linkedin_location_candidate(
                candidate
            ):
                return candidate
        return None

    @staticmethod
    def _looks_like_linkedin_location_candidate(candidate: str) -> bool:
        line = candidate.strip()
        if not line or any(char.isdigit() for char in line):
            return False
        if _LINKEDIN_BAY_AREA_RE.fullmatch(line):
            return True
        if "," not in line:
            return False
        lowered = line.casefold()
        if any(term in lowered for term in _LINKEDIN_LOCATION_NEGATIVE_TERMS):
            return False
        parts = [part.strip() for part in line.split(",") if part.strip()]
        if len(parts) < 2 or len(parts) > 3:
            return False
        if any(len(part.split()) > 4 for part in parts):
            return False
        return all(re.fullmatch(r"[A-Za-z .'-]+", part) for part in parts)

    def _validate_public_profile_url(self, candidate_url: str) -> str | None:
        resolution = self._resolve_public_profile_request_target(candidate_url)
        if isinstance(resolution, str):
            return resolution
        return None

    def _resolve_public_profile_request_target(
        self, candidate_url: str
    ) -> tuple[str, int, list[IPAddress], bool] | str:
        try:
            parsed = urlsplit(candidate_url)
        except Exception:
            return "Profile URL is invalid"

        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            return "Profile URL must use http or https"
        if parsed.username or parsed.password:
            return "Profile URL must not include credentials"

        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return "Profile URL must include a hostname"

        try:
            port = parsed.port
        except ValueError:
            return "Profile URL port is invalid"
        if port is None:
            port = 443 if scheme == "https" else 80
        if port not in PROFILE_SOURCE_ALLOWED_PORTS:
            return "Profile URL port must be 80 or 443"

        if host in {"localhost", "localhost.localdomain"}:
            return "Profile URL host resolves to a non-public address"

        ip_literal = self._parse_ip_literal(host)
        if ip_literal is not None:
            if not self._is_public_ip(ip_literal):
                return "Profile URL host resolves to a non-public address"
            if ip_literal.version != 4:
                return "Profile URL host must be a public IPv4 address"
            return host, port, [ip_literal], True

        try:
            addr_infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            return "Profile URL host resolves to a non-public address"
        except Exception:
            return "Profile URL host resolves to a non-public address"

        resolved_ips: set[IPAddress] = set()
        for _, _, _, _, sockaddr in addr_infos:
            if not sockaddr:
                continue
            parsed_ip = self._parse_ip_literal(str(sockaddr[0]).strip())
            if parsed_ip is None:
                continue
            if parsed_ip.version != 4:
                continue
            if not self._is_public_ip(parsed_ip):
                return "Profile URL host resolves to a non-public address"
            resolved_ips.add(parsed_ip)

        if not resolved_ips:
            return "Profile URL host must resolve to a public IPv4 address"

        ordered_ips = sorted(
            resolved_ips,
            key=lambda parsed_ip: parsed_ip.compressed,
        )
        return host, port, ordered_ips, False

    @staticmethod
    def _parse_ip_literal(value: str) -> IPAddress | None:
        try:
            return ipaddress.ip_address(value)
        except ValueError:
            return None

    @staticmethod
    def _is_public_ip(value: IPAddress) -> bool:
        return value.is_global

    @staticmethod
    def _normalize_github_username(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        candidate = value.strip().strip("/")
        if not candidate:
            return None
        match = _GITHUB_USERNAME_RE.fullmatch(candidate)
        if match:
            candidate = match.group(1)
        elif candidate.startswith("@"):
            candidate = candidate[1:]
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", candidate):
            return None
        return candidate

    @staticmethod
    def _normalize_linkedin_profile_url(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        candidate = value.strip()
        if not candidate:
            return None
        if candidate.casefold().startswith("www."):
            candidate = f"https://{candidate}"
        elif not candidate.casefold().startswith(("http://", "https://")):
            candidate = f"https://{candidate}"
        try:
            parsed = urlsplit(candidate)
        except Exception:
            return None
        if "@" in parsed.netloc:
            return None
        host = (parsed.hostname or "").strip().casefold()
        if host != "linkedin.com" and not host.endswith(".linkedin.com"):
            return None
        normalized_path = re.sub(r"/{2,}", "/", parsed.path or "").rstrip("/")
        match = _LINKEDIN_PROFILE_RE.fullmatch(f"https://linkedin.com{normalized_path}")
        if not match:
            return None
        return f"https://linkedin.com/in/{match.group(1)}"

    def _canonical_linkedin_website_source_key(self, value: Any) -> str | None:
        normalized_linkedin_url = self._normalize_linkedin_profile_url(value)
        if not normalized_linkedin_url:
            return None
        return normalized_website_identity_key(normalized_linkedin_url)

    @staticmethod
    def _reset_unused_source_enrichments(
        enrichments: list[ResumeSourceEnrichment],
    ) -> None:
        for enrichment in enrichments:
            if enrichment.status != "used":
                continue
            if enrichment.origin == "resume_confirmation":
                enrichment.origin = "resume_inference"
                enrichment.status = "confirmation_needed"
                enrichment.detail = "Fetched successfully, but parsing fell back without this source. Confirm to retry."
                continue
            enrichment.status = "failed"
            enrichment.detail = (
                "Fetched successfully, but parsing fell back without this source."
            )

    def _extract_resume_profile_fail_open(
        self,
        *,
        resume_text: str,
        extra_sources: dict[str, str] | None,
        fallback_extracted: ResumeExtractedProfile | None,
    ) -> tuple[ResumeExtractedProfile, bool]:
        if not extra_sources:
            return self.extractor.extract(resume_text, extra_sources=None), False
        try:
            return self.extractor.extract(
                resume_text, extra_sources=extra_sources
            ), True
        except Exception as exc:
            logger.warning(
                "Resume enrichment extract failed; falling back to last successful extraction: %s",
                exc,
            )
            if fallback_extracted is not None:
                return fallback_extracted, True
            return self.extractor.extract(resume_text, extra_sources=None), False

    def _coerce_profile_skill_result(
        self,
        extracted: ResumeExtractedProfile,
        resume_text: str,
    ) -> ExtractedSkills:
        raw_skills = extracted.skills or []
        normalized_skills, normalized_attrs_raw = normalize_skill_payload(
            skills_value=raw_skills,
            skill_attrs_value=getattr(extracted, "skill_attrs", {}),
            disallowed=DISALLOWED_RESUME_SKILLS,
        )
        normalized_attrs = {
            skill.casefold(): SkillAttributes(strength=strength)
            for skill, strength in normalized_attrs_raw.items()
        }

        if not normalized_attrs and normalized_skills:
            for skill in normalized_skills:
                normalized_attrs[skill.casefold()] = SkillAttributes(strength=3)

        if normalized_attrs or normalized_skills:
            return ExtractedSkills(
                skills=normalized_skills,
                skill_attrs=normalized_attrs,
                confidence=extracted.confidence,
                source=extracted.source,
            )

        fallback = self.skills_extractor.extract_skills(resume_text)
        fallback_skills = self._dedupe_normalized_skills(fallback.skills)
        if fallback_skills or fallback.skill_attrs:
            return ExtractedSkills(
                skills=fallback_skills,
                skill_attrs=fallback.skill_attrs,
                confidence=fallback.confidence,
                source=fallback.source,
            )
        return fallback

    def _parse_skill_attrs(self, value: Any) -> dict[str, int]:
        if value is None:
            return {}

        candidate = value
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return {}
            candidate = self._decode_json_like(raw)
            if candidate is None:
                return {}

        if not isinstance(candidate, dict):
            return {}

        parsed: dict[str, int] = {}
        for raw_skill, raw_payload in candidate.items():
            normalized = self._normalize_skill(raw_skill)
            if not normalized:
                continue
            skill = normalized.casefold()

            strength_value = raw_payload
            if isinstance(raw_payload, dict):
                strength_value = raw_payload.get("strength")

            try:
                strength = int(float(strength_value))
            except Exception:
                strength = 0
            parsed[skill] = max(1, min(5, strength)) if strength else 0

        return {skill: strength for skill, strength in parsed.items() if strength > 0}

    def _merge_skill_attrs(
        self,
        *,
        existing_attrs: dict[str, int],
        extracted_attrs: dict[str, SkillAttributes],
        merged_skills: list[str],
    ) -> dict[str, int]:
        merged: dict[str, int] = dict(existing_attrs)

        for skill, attrs in extracted_attrs.items():
            key = self._normalize_skill(skill)
            if not key:
                continue
            key = key.casefold()
            if key:
                merged[key] = max(1, min(5, int(attrs.strength)))

        # Ensure every merged skill has a structured strength so attrs never shrink
        # to a partial subset when extraction omitted some per-skill scores.
        for raw_skill in merged_skills:
            canonical = self._normalize_skill(raw_skill)
            if not canonical:
                continue
            key = canonical.casefold()
            if key not in merged:
                merged[key] = DEFAULT_SKILL_STRENGTH

        return merged

    def _coerce_skill_attrs_updates(self, value: Any) -> str | None:
        if value is None:
            return None

        candidate = value
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            candidate = self._decode_json_like(raw)
            if candidate is None:
                return None

        if not isinstance(candidate, dict):
            return None

        parsed: dict[str, int] = {}
        for raw_skill, raw_payload in candidate.items():
            skill = self._normalize_skill(raw_skill)
            if not skill:
                continue
            strength_source = raw_payload
            if isinstance(raw_payload, dict):
                strength_source = raw_payload.get("strength")
            try:
                strength = int(float(strength_source))
            except Exception:
                continue
            if not 1 <= strength <= 5:
                continue
            parsed[skill] = strength

        return self._serialize_skill_attrs(parsed)

    @staticmethod
    def _decode_json_like(raw: str) -> Any:
        """Decode JSON-like strings, including double-encoded and repr payloads."""
        parsed: Any
        try:
            parsed = json.loads(raw)
        except Exception:
            try:
                parsed = ast.literal_eval(raw)
            except Exception:
                return None

        if isinstance(parsed, str):
            nested = parsed.strip()
            if not nested:
                return None
            try:
                reparsed = json.loads(nested)
            except Exception:
                try:
                    reparsed = ast.literal_eval(nested)
                except Exception:
                    return parsed
            return reparsed

        return parsed

    def _serialize_skill_attrs(self, attrs: dict[str, int]) -> str | None:
        normalized: dict[str, dict[str, int]] = {}
        for raw_skill, raw_strength in attrs.items():
            skill = self._normalize_skill(raw_skill)
            if not skill:
                continue
            try:
                strength = int(float(raw_strength))
            except Exception:
                continue
            clamped = max(1, min(5, strength))
            normalized[skill] = {"strength": clamped}
        if not normalized:
            return None
        return json.dumps(normalized, sort_keys=True, separators=(",", ":"))

    def _coerce_website_links(self, value: Any) -> list[str]:
        if value is None:
            return []

        if isinstance(value, str):
            raw_values = [item for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_values = list(value)
        else:
            return []

        normalized: list[str] = []
        seen: set[str] = set()
        for raw_value in raw_values:
            if not isinstance(raw_value, str):
                continue
            normalized_link = self._normalize_website_url(raw_value.strip())
            if normalized_link is None:
                continue
            dedupe_key = normalized_website_identity_key(normalized_link)
            if dedupe_key is None or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            normalized.append(normalized_link)

        return normalized

    def _coerce_fetchable_website_links(self, value: Any) -> list[tuple[str, str]]:
        if value is None:
            return []

        if isinstance(value, str):
            raw_values = [item for item in value.split(",") if item.strip()]
        elif isinstance(value, (list, tuple, set)):
            raw_values = list(value)
        else:
            return []

        normalized: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_value in raw_values:
            if not isinstance(raw_value, str):
                continue
            raw_candidate = raw_value.strip()
            normalized_link = self._normalize_website_url(raw_candidate)
            if normalized_link is None:
                continue
            fetchable_link = self._normalize_fetchable_website_url(raw_candidate)
            if fetchable_link is None:
                continue
            dedupe_key = normalized_website_identity_key(normalized_link)
            if dedupe_key is None or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            normalized.append((fetchable_link, dedupe_key))

        return normalized

    def _merge_website_links(
        self, *, existing: list[str], extracted: list[str]
    ) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()

        for value in existing:
            if not isinstance(value, str):
                continue
            normalized = self._normalize_website_url(value)
            if not normalized:
                continue
            dedupe_key = normalized_website_identity_key(normalized)
            if dedupe_key is None or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            merged.append(normalized)

        for value in extracted:
            if not isinstance(value, str):
                continue
            normalized = self._normalize_website_url(value)
            if not normalized:
                continue
            dedupe_key = normalized_website_identity_key(normalized)
            if dedupe_key is None or dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            merged.append(normalized)

        return merged

    @staticmethod
    def _normalize_website_url(value: str) -> str | None:
        return normalize_website_url(value, allow_scheme_less=True)

    @staticmethod
    def _normalize_fetchable_website_url(value: str) -> str | None:
        candidate = value.strip().strip(")]},.;:")
        if not candidate:
            return None

        lower_candidate = candidate.lower()
        if lower_candidate.startswith("www."):
            candidate = f"https://{candidate}"
        elif not lower_candidate.startswith(("http://", "https://")):
            if not re.match(
                r"(?i)^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?:[/?#].*)?$",
                candidate,
            ):
                return None
            candidate = f"https://{candidate}"

        try:
            parsed = urlsplit(candidate)
        except Exception:
            return None

        if "@" in parsed.netloc:
            return None
        if not (parsed.hostname or "").strip():
            return None
        return parsed.geturl().rstrip("/")

    def _normalize_email_address(self, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        normalized = value.strip().lower()
        if not normalized or "@" not in normalized:
            return None
        return normalized

    @staticmethod
    def _coerce_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _coerce_additional_emails(self, value: Any) -> list[str]:
        if value is None:
            return []

        if isinstance(value, str):
            raw_value = value.strip()
            if not raw_value:
                return []
            try:
                parsed = json.loads(raw_value)
            except Exception:
                parsed = [raw_value]
            else:
                parsed = parsed if isinstance(parsed, list) else [parsed]
        elif isinstance(value, (list, tuple, set)):
            parsed = list(value)
        else:
            parsed = [value]

        deduped: list[str] = []
        seen: set[str] = set()
        for item in parsed:
            normalized = self._normalize_email_address(item)
            if normalized is None:
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(normalized)
        return deduped

    def _coerce_email_address_data(self, value: Any) -> list[dict[str, Any]] | None:
        parsed = self._parse_email_address_data(value)
        return parsed if parsed else None

    def _parse_email_address_data(self, value: Any) -> list[dict[str, Any]]:
        if value is None:
            return []

        candidate = value
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            try:
                candidate = json.loads(raw)
            except Exception:
                return []

        if not isinstance(candidate, list):
            if isinstance(candidate, dict):
                candidate = [candidate]
            else:
                return []

        parsed: list[dict[str, Any]] = []
        for entry in candidate:
            if not isinstance(entry, dict):
                continue
            raw_email = str(
                entry.get("lower")
                or entry.get("emailAddress")
                or entry.get("email")
                or ""
            ).strip()
            normalized_email = self._normalize_email_address(raw_email)
            if normalized_email is None:
                continue

            parsed.append(
                {
                    "emailAddress": str(
                        entry.get("emailAddress", normalized_email)
                    ).strip(),
                    "lower": normalized_email,
                    "primary": self._coerce_bool(entry.get("primary")),
                    "optOut": self._coerce_bool(entry.get("optOut")),
                    "invalid": self._coerce_bool(entry.get("invalid")),
                }
            )

        return parsed

    def _build_email_address_data(
        self,
        *,
        email_candidate: str | None,
        additional_emails: list[str] | None = None,
        existing_email_data: Any,
    ) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}

        for entry in self._parse_email_address_data(existing_email_data):
            merged[entry["lower"]] = entry
            merged[entry["lower"]]["emailAddress"] = (
                str(entry.get("emailAddress", entry["lower"])).strip().lower()
            )

        candidate_lower = self._normalize_email_address(email_candidate)
        if candidate_lower is None:
            if not additional_emails:
                return list(merged.values())
            candidate_lower = None

        if candidate_lower is not None:
            for entry in merged.values():
                entry["primary"] = False
            merged[candidate_lower] = {
                "emailAddress": candidate_lower,
                "lower": candidate_lower,
                "primary": True,
                "optOut": False,
                "invalid": False,
            }

        for extra in additional_emails or []:
            normalized_extra = self._normalize_email_address(extra)
            if normalized_extra is None or normalized_extra == candidate_lower:
                continue
            if normalized_extra in merged:
                if candidate_lower is not None:
                    merged[normalized_extra]["primary"] = False
                continue
            merged[normalized_extra] = {
                "emailAddress": normalized_extra,
                "lower": normalized_extra,
                "primary": False,
                "optOut": False,
                "invalid": False,
            }

        return list(merged.values())

    def _configured_model_name(self) -> str:
        """Model identity used for idempotency/ledger keys."""
        if self.config.openai_api_key:
            return self.config.resume_model
        return "heuristic"

    def _record_processing_run(
        self,
        *,
        contact_id: str,
        attachment_id: str,
        content_hash: str | None,
        model_name: str,
        status: str,
        last_error: str | None = None,
    ) -> None:
        """Persist one processing result keyed by contact+attachment+version+model."""
        query = """
            INSERT INTO resume_processing_runs (
                contact_id,
                attachment_id,
                content_hash,
                extractor_version,
                model_name,
                status,
                last_error,
                processed_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (contact_id, attachment_id, extractor_version, model_name)
            DO UPDATE SET
                content_hash = EXCLUDED.content_hash,
                status = EXCLUDED.status,
                last_error = EXCLUDED.last_error,
                processed_at = NOW();
        """
        if not self.config.postgres_url:
            return
        try:
            with connect(self.config.postgres_url) as conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        query,
                        (
                            contact_id,
                            attachment_id,
                            content_hash,
                            self.config.resume_extractor_version,
                            model_name,
                            status,
                            last_error,
                        ),
                    )
        except Exception as exc:
            logger.warning(
                "Failed to persist resume processing run contact_id=%s attachment_id=%s "
                "version=%s model=%s status=%s error=%s",
                contact_id,
                attachment_id,
                self.config.resume_extractor_version,
                model_name,
                status,
                exc,
            )
