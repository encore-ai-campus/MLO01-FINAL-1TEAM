"""Single operator file for startup request limits and published rate policy."""
import os
import re
from datetime import date, time
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator,
)

from rag_shared.yaml_loader import UniqueKeyLoader

DEFAULT_PATH = Path(__file__).with_name("api_limits.yaml")
PATH_ENV = "RAG_API_LIMITS_FILE"
KEY_ENV = "RAG_RATE_LIMIT_KEY"
Positive = Annotated[StrictInt, Field(gt=0)]
NonNegative = Annotated[StrictInt, Field(ge=0)]
# Request limits reach SQL (LIMIT n + 1) and request models; PostgreSQL integer keeps every one representable.
REQUEST_LIMIT_MAX = 2**31 - 1
Feature = Literal["search", "qa", "document", "upload", "archive", "feedback"]
FEATURES = frozenset(("search", "qa", "document", "upload", "archive", "feedback"))
PUBLIC_FEATURES = frozenset(("search", "document"))
ARCHIVE_REQUEST_FIELDS = {"archive_limit_default", "archive_limit_max"}
FEEDBACK_REQUEST_FIELDS = {"feedback_answer_max_chars", "feedback_comment_max_chars", "feedback_cited_chunk_ids_max_items"}
REVIEW_PAGE_FIELDS = {"feedback_review_limit_default", "feedback_review_limit_max"}
SETTINGS_REQUEST_FIELDS = {
    "ojt_dept_questions_max",
    "ojt_public_questions_min",
    "ojt_public_questions_max",
    "ojt_question_max_chars",
    "reason_max_chars",
}
QA_HISTORY_REQUEST_FIELDS = {"qa_history_max_turns", "qa_history_item_max_chars"}
AUDIT_REQUEST_FIELDS = {"audit_limit_default", "audit_limit_max", "audit_range_max_days", "audit_export_max_rows"}
CONCEPT_REQUEST_FIELDS = {
    "concept_term_max_chars",
    "concept_synonyms_max_items",
    "concept_description_max_chars",
    "concept_query_max_chars",
}
CANDIDATE_PAGE_FIELDS = {"concept_candidate_limit_default", "concept_candidate_limit_max"}
PROFILE_FEATURES = {
    "employee": FEATURES, "manager": FEATURES, "pending": PUBLIC_FEATURES,
    "rejected": PUBLIC_FEATURES, "anonymous": PUBLIC_FEATURES, "system": PUBLIC_FEATURES,
}


def _ordered(default: int | None, maximum: int | None) -> bool:
    """페이지 기본값 · 상한 짝: 둘 다 있고 기본값 <= 상한."""
    return None not in (default, maximum) and default <= maximum


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class RequestLimits(SettingsModel):
    max_body_bytes: Positive
    search_query_max_chars: Positive
    search_dept_filter_max_items: Positive
    dept_code_max_chars: Annotated[StrictInt, Field(gt=0, le=32)]  # 부서 코드 DB 열 폭 32(정책 설정화 계획 1.1 D6)
    search_doc_types_max_items: Positive
    search_limit_default: Positive
    search_limit_max: Positive
    search_cursor_max_chars: Positive
    archive_limit_default: Positive | None = None
    archive_limit_max: Positive | None = None
    qa_question_max_chars: Positive
    qa_previous_query_max_chars: Positive
    qa_history_max_turns: Positive | None = None
    qa_history_item_max_chars: Positive | None = None
    qa_doc_ids_max_items: Positive
    doc_id_max_chars: Positive
    doc_version_max_chars: Positive
    chunk_id_max_chars: Positive
    upload_max_bytes: Positive
    feedback_answer_max_chars: Positive | None = None
    feedback_comment_max_chars: Positive | None = None
    feedback_cited_chunk_ids_max_items: Positive | None = None
    feedback_review_limit_default: Positive | None = None
    feedback_review_limit_max: Positive | None = None
    ojt_dept_questions_max: Positive | None = None
    ojt_public_questions_min: NonNegative | None = None
    ojt_public_questions_max: NonNegative | None = None
    ojt_question_max_chars: Positive | None = None
    reason_max_chars: Positive | None = None
    # Audit ceilings are the operator's call (no policy cap, plan 1.1 C1-C3); 128 is ontology_concept.canonical_term width.
    audit_limit_default: Positive | None = None
    audit_limit_max: Positive | None = None
    # A period longer than the whole calendar has no meaning and overflows timedelta.
    audit_range_max_days: Annotated[StrictInt, Field(gt=0, le=(date.max - date.min).days + 1)] | None = None
    audit_export_max_rows: Positive | None = None
    concept_term_max_chars: Annotated[StrictInt, Field(gt=0, le=128)] | None = None
    concept_synonyms_max_items: Positive | None = None
    concept_description_max_chars: Positive | None = None
    concept_query_max_chars: Positive | None = None
    concept_candidate_limit_default: Positive | None = None
    concept_candidate_limit_max: Positive | None = None

    @field_validator("*")
    @classmethod
    def check_representable(cls, value):
        if value is not None and value > REQUEST_LIMIT_MAX:
            raise ValueError(f"request limits must not exceed {REQUEST_LIMIT_MAX}")
        return value

    @model_validator(mode="after")
    def check_default(self):
        if self.search_limit_default > self.search_limit_max:
            raise ValueError("search_limit_default must not exceed search_limit_max")
        if self.model_fields_set & ARCHIVE_REQUEST_FIELDS and (
            self.archive_limit_default is None or self.archive_limit_max is None
            or self.archive_limit_default > self.archive_limit_max
        ):
            raise ValueError("archive_limit_default and archive_limit_max must be supplied together in order")
        if self.model_fields_set & FEEDBACK_REQUEST_FIELDS and any(
            getattr(self, name) is None for name in FEEDBACK_REQUEST_FIELDS
        ):
            raise ValueError("feedback request limits must be supplied together")
        if self.model_fields_set & REVIEW_PAGE_FIELDS and (
            self.feedback_review_limit_default is None or self.feedback_review_limit_max is None
            or self.feedback_review_limit_default > self.feedback_review_limit_max
        ):
            raise ValueError("feedback_review_limit_default and feedback_review_limit_max must be supplied together in order")
        if self.model_fields_set & SETTINGS_REQUEST_FIELDS and (
            any(getattr(self, name) is None for name in SETTINGS_REQUEST_FIELDS)
            or self.ojt_public_questions_min > self.ojt_public_questions_max
        ):
            raise ValueError(
                "settings request limits must be supplied together with"
                " 0 <= ojt_public_questions_min <= ojt_public_questions_max"
            )
        if self.model_fields_set & QA_HISTORY_REQUEST_FIELDS and any(
            getattr(self, name) is None for name in QA_HISTORY_REQUEST_FIELDS
        ):
            raise ValueError("qa history request limits must be supplied together")
        audit_error = "audit request limits must be supplied together with audit_limit_default <= audit_limit_max"
        if self.model_fields_set & AUDIT_REQUEST_FIELDS and any(
            getattr(self, name) is None for name in AUDIT_REQUEST_FIELDS
        ):
            raise ValueError(audit_error)
        # The group is complete here whenever audit_limit_default is set.
        if self.audit_limit_default is not None and self.audit_limit_default > self.audit_limit_max:
            raise ValueError(audit_error)
        if self.model_fields_set & CONCEPT_REQUEST_FIELDS and any(
            getattr(self, name) is None for name in CONCEPT_REQUEST_FIELDS
        ):
            raise ValueError("concept request limits must be supplied together")
        if self.model_fields_set & CANDIDATE_PAGE_FIELDS and not _ordered(
            self.concept_candidate_limit_default, self.concept_candidate_limit_max
        ):
            raise ValueError("concept_candidate_limit_default and concept_candidate_limit_max must be supplied together in order")
        return self


class Quota(SettingsModel):
    minute: Positive
    day: Positive


class Exemption(SettingsModel):
    user_id: UUID
    purpose: Literal["smoke", "batch", "golden_qa", "demo"]
    expires_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_demo_end(self):
        if self.purpose == "demo" and self.expires_at is None:
            raise ValueError("demo exemptions require expires_at")
        return self


class RatePolicy(SettingsModel):
    enabled: StrictBool
    features: dict[Feature, StrictBool]
    limits: dict[str, dict[Feature, Quota]]
    minute_seconds: Positive
    timezone: str
    daily_reset: str
    exemptions: tuple[Exemption, ...]
    alert_count: Positive
    alert_window_seconds: Positive
    alert_cooldown_seconds: Positive
    alert_history_seconds: Positive
    alert_history_max_events: Positive
    timeout_ms: Positive
    reload_seconds: Positive
    idle_retention_seconds: Positive

    @model_validator(mode="after")
    def check_policy(self):
        missing = {"archive", "feedback"} - self.features.keys()
        profiles = {profile: features - missing for profile, features in PROFILE_FEATURES.items()}
        actual = {k: frozenset(v) for k, v in self.limits.items()}
        if "employee" in actual and "upload" not in actual["employee"]:
            profiles["employee"] = profiles["employee"] - {"upload"}
        if set(self.features) != FEATURES - missing or actual != profiles:
            raise ValueError("features and limits must cover the supported subjects and operations")
        if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", self.daily_reset):
            raise ValueError("daily_reset must be HH:MM")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must name an installed IANA zone") from exc
        if len({exemption.user_id for exemption in self.exemptions}) != len(self.exemptions):
            raise ValueError("duplicate exemption user_id")
        if self.alert_window_seconds > self.alert_history_seconds or self.alert_count > self.alert_history_max_events:
            raise ValueError("the alert window and count must fit within the history bounds")
        if self.idle_retention_seconds < max(self.alert_history_seconds, self.alert_cooldown_seconds):
            raise ValueError("idle_retention_seconds must cover alert history and cooldown")
        return self

    @property
    def reset_time(self) -> time:
        return time.fromisoformat(self.daily_reset)


class LimitSettings(SettingsModel):
    version: Positive
    # Bootstrap and refresh must be able to recover from a short admission budget.
    policy_sync_timeout_ms: Positive
    request: RequestLimits
    rate: RatePolicy

    @model_validator(mode="after")
    def check_sync_budget(self):
        if self.policy_sync_timeout_ms < self.rate.timeout_ms:
            raise ValueError("policy_sync_timeout_ms must cover rate.timeout_ms")
        return self

    def publication_data(self) -> dict:
        # List page size and settings, audit and concept request bounds are local to API startup.
        # They do not require a new policy version.
        omitted = (
            REVIEW_PAGE_FIELDS
            | SETTINGS_REQUEST_FIELDS
            | QA_HISTORY_REQUEST_FIELDS
            | AUDIT_REQUEST_FIELDS
            | CONCEPT_REQUEST_FIELDS
            | CANDIDATE_PAGE_FIELDS
            | ((ARCHIVE_REQUEST_FIELDS | FEEDBACK_REQUEST_FIELDS) - self.request.model_fields_set)
        )
        return self.model_dump(mode="json", exclude={"request": omitted})


def settings_path() -> Path:
    return Path(os.environ[PATH_ENV]) if PATH_ENV in os.environ else DEFAULT_PATH


def read_settings(path: Path) -> LimitSettings:
    return LimitSettings.model_validate(yaml.load(path.read_bytes(), Loader=UniqueKeyLoader))


@lru_cache(maxsize=1)
def startup_settings() -> LimitSettings:
    conflicts = sorted(name.upper() for name in RequestLimits.model_fields if name.upper() in os.environ)
    if conflicts:
        raise ValueError(f"Move legacy environment settings to {PATH_ENV}: {', '.join(conflicts)}")
    return read_settings(settings_path())


@lru_cache(maxsize=1)
def bundled_request_limits(path: Path) -> RequestLimits:
    return read_settings(path).request


def request_limit(name: str, *, required: bool = True) -> int | None:
    value = getattr(startup_settings().request, name)
    if value is None:
        value = getattr(bundled_request_limits(DEFAULT_PATH), name)
        if value is None and required:
            raise ValueError(f"Missing bundled request limit {name}")
    return value


def rate_key() -> bytes | None:
    raw = os.environ.get(KEY_ENV)
    if raw is None:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise ValueError(f"{KEY_ENV} must contain 32 hexadecimal bytes")
    return bytes.fromhex(raw)
