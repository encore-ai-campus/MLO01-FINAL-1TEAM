"""Single operator file for startup request limits and published rate policy."""
import os
import re
from datetime import datetime, time
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

DEFAULT_PATH = Path(__file__).with_name("api_limits.yaml")
PATH_ENV = "RAG_API_LIMITS_FILE"
KEY_ENV = "RAG_RATE_LIMIT_KEY"
Positive = Annotated[StrictInt, Field(gt=0)]
Feature = Literal["search", "qa", "document", "upload"]
FEATURES = frozenset(("search", "qa", "document", "upload"))
PUBLIC_FEATURES = frozenset(("search", "document"))
PROFILE_FEATURES = {
    "employee": FEATURES - {"upload"}, "manager": FEATURES, "pending": PUBLIC_FEATURES,
    "rejected": PUBLIC_FEATURES, "anonymous": PUBLIC_FEATURES, "system": PUBLIC_FEATURES,
}


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class RequestLimits(SettingsModel):
    max_body_bytes: Positive
    search_query_max_chars: Positive
    search_dept_filter_max_items: Positive
    dept_code_max_chars: Positive
    search_doc_types_max_items: Positive
    search_limit_default: Positive
    search_limit_max: Positive
    search_cursor_max_chars: Positive
    qa_question_max_chars: Positive
    qa_previous_query_max_chars: Positive
    qa_doc_ids_max_items: Positive
    doc_id_max_chars: Positive
    doc_version_max_chars: Positive
    chunk_id_max_chars: Positive
    upload_max_bytes: Positive

    @model_validator(mode="after")
    def check_default(self):
        if self.search_limit_default > self.search_limit_max:
            raise ValueError("search_limit_default must not exceed search_limit_max")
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
        if set(self.features) != FEATURES or {k: frozenset(v) for k, v in self.limits.items()} != PROFILE_FEATURES:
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

    def exempt(self, user_id: UUID, now: datetime) -> bool:
        return any(entry.user_id == user_id and (entry.expires_at is None or entry.expires_at > now)
                   for entry in self.exemptions)

    @property
    def reset_time(self) -> time:
        return time.fromisoformat(self.daily_reset)


class LimitSettings(SettingsModel):
    version: Positive
    # Bootstrap and refresh must be able to recover from a short admission budget.
    policy_sync_timeout_ms: Annotated[StrictInt, Field(ge=250)]
    request: RequestLimits
    rate: RatePolicy

    @model_validator(mode="after")
    def check_sync_budget(self):
        if self.policy_sync_timeout_ms < self.rate.timeout_ms:
            raise ValueError("policy_sync_timeout_ms must cover rate.timeout_ms")
        return self


def settings_path() -> Path:
    return Path(os.environ[PATH_ENV]) if PATH_ENV in os.environ else DEFAULT_PATH


class UniqueKeyLoader(yaml.SafeLoader):
    """An operator mapping must specify each key exactly once."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, MappingNode):
            self.flatten_mapping(node)
            keys = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str):
                    raise ConstructorError("while loading the API limits file", node.start_mark,
                                           "mapping keys must be strings", key_node.start_mark)
                if key in keys:
                    raise ConstructorError("while loading the API limits file", node.start_mark,
                                           "duplicate mapping key", key_node.start_mark)
                keys.add(key)
        return super().construct_mapping(node, deep=deep)


def read_settings(path: Path) -> LimitSettings:
    return LimitSettings.model_validate(yaml.load(path.read_bytes(), Loader=UniqueKeyLoader))


@lru_cache(maxsize=1)
def startup_settings() -> LimitSettings:
    conflicts = sorted(name.upper() for name in RequestLimits.model_fields if name.upper() in os.environ)
    if conflicts:
        raise ValueError(f"Move legacy environment settings to {PATH_ENV}: {', '.join(conflicts)}")
    return read_settings(settings_path())


def request_limit(name: str) -> int:
    return getattr(startup_settings().request, name)


def rate_key() -> bytes | None:
    raw = os.environ.get(KEY_ENV)
    if raw is None:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise ValueError(f"{KEY_ENV} must contain 32 hexadecimal bytes")
    return bytes.fromhex(raw)
