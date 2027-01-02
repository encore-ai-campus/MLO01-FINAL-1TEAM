"""Single operator file for the published rate policy. 요청 한도는 DB `system_setting('request_limits')`."""
import os
import re
from datetime import time
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator,
)

from rag_shared.yaml_loader import UniqueKeyLoader

DEFAULT_PATH = Path(__file__).with_name("api_limits.yaml")
PATH_ENV = "RAG_API_LIMITS_FILE"
KEY_ENV = "RAG_RATE_LIMIT_KEY"
Positive = Annotated[StrictInt, Field(gt=0)]
Feature = Literal["search", "qa", "document", "upload", "archive", "feedback"]
FEATURES = frozenset(("search", "qa", "document", "upload", "archive", "feedback"))
PUBLIC_FEATURES = frozenset(("search", "document"))
PROFILE_FEATURES = {
    "employee": FEATURES, "manager": FEATURES, "pending": PUBLIC_FEATURES,
    "rejected": PUBLIC_FEATURES, "anonymous": PUBLIC_FEATURES, "system": PUBLIC_FEATURES,
}


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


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


class RateSettings(SettingsModel):
    version: Positive
    # Bootstrap and refresh must be able to recover from a short admission budget.
    policy_sync_timeout_ms: Positive
    rate: RatePolicy

    @model_validator(mode="before")
    @classmethod
    def refuse_moved_request(cls, data):
        """옛 `request` 묶음을 조용히 무시하면 회사가 줄여 둔 한도가 기본값으로 넓어짐: 시작을 멈추고 옮긴 자리를 알림."""
        if isinstance(data, dict) and "request" in data:
            raise ValueError("request 묶음은 더 이상 쓰지 않습니다: DB system_setting('request_limits') 로 옮김. "
                             "그 숫자를 설정으로 옮긴 뒤 묶음을 지우고 version 을 올려 주세요")
        return data

    @model_validator(mode="after")
    def check_sync_budget(self):
        if self.policy_sync_timeout_ms < self.rate.timeout_ms:
            raise ValueError("policy_sync_timeout_ms must cover rate.timeout_ms")
        return self

    def publication_data(self) -> dict:
        return self.model_dump(mode="json")


def settings_path() -> Path:
    return Path(os.environ[PATH_ENV]) if PATH_ENV in os.environ else DEFAULT_PATH


def read_settings(path: Path) -> RateSettings:
    return RateSettings.model_validate(yaml.load(path.read_bytes(), Loader=UniqueKeyLoader))


@lru_cache(maxsize=1)
def startup_settings() -> RateSettings:
    return read_settings(settings_path())


def rate_key() -> bytes | None:
    raw = os.environ.get(KEY_ENV)
    if not raw:  # compose 가 빈 값으로 넘기는 것도 없는 것
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise ValueError(f"{KEY_ENV} 의 꼴이 틀립니다: 16진수 64자(32바이트)여야 합니다")
    return bytes.fromhex(raw)
