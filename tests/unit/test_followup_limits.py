"""감사 로그 · 용어 사전 요청 상한(9경로 계획 v0.2 0.3 절).

- 두 묶음은 함께 주거나 함께 뺀다, 승인 상한 · DB 열 폭을 넘으면 거부.
- 기동 전용이라 D1 공개 정책(`publication_data()`)과 다이제스트는 `dc0facd0` 과 같다.
"""
import hashlib
import json

import pytest
import yaml
from pydantic import ValidationError

from rag_shared.limit_settings import (
    AUDIT_REQUEST_FIELDS,
    CONCEPT_REQUEST_FIELDS,
    DEFAULT_PATH,
    LimitSettings,
    read_settings,
)

# dc0facd0 의 배포본 `api_limits.yaml` 로 계산한 D1 다이제스트(`RateLimiter.publish` 와 같은 계산).
BASE_DIGEST = "5623e20a3a9c9c70e85791f727e1f0fe24a3aab47dc039c3d7548721bc883fe5"


def raw() -> dict:
    return yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))


def digest(settings: LimitSettings) -> str:
    return hashlib.sha256(json.dumps(settings.publication_data(), sort_keys=True).encode()).hexdigest()


def test_bundled_values():
    request = read_settings(DEFAULT_PATH).request
    assert (request.audit_limit_default, request.audit_limit_max) == (100, 500)
    assert (request.audit_range_max_days, request.audit_export_max_rows) == (366, 100000)
    assert (request.concept_term_max_chars, request.concept_synonyms_max_items) == (128, 50)
    assert (request.concept_description_max_chars, request.concept_query_max_chars) == (2000, 100)


def test_publication_digest_matches_base():
    settings = read_settings(DEFAULT_PATH)
    published = settings.publication_data()["request"]
    assert not (AUDIT_REQUEST_FIELDS | CONCEPT_REQUEST_FIELDS) & published.keys()
    assert digest(settings) == BASE_DIGEST
    legacy = raw()
    for key in AUDIT_REQUEST_FIELDS | CONCEPT_REQUEST_FIELDS:
        del legacy["request"][key]
    assert digest(LimitSettings.model_validate(legacy)) == BASE_DIGEST


@pytest.mark.parametrize("key", sorted(AUDIT_REQUEST_FIELDS | CONCEPT_REQUEST_FIELDS))
def test_partial_group_rejected(key):
    data = raw()
    del data["request"][key]
    with pytest.raises(ValidationError, match="must be supplied together"):
        LimitSettings.model_validate(data)


@pytest.mark.parametrize(("key", "value"), [
    ("audit_limit_max", 501),
    ("audit_range_max_days", 367),
    ("audit_export_max_rows", 100001),
    ("concept_term_max_chars", 129),
    ("concept_query_max_chars", 0),
])
def test_ceiling_rejected(key, value):
    data = raw()
    data["request"][key] = value
    with pytest.raises(ValidationError):
        LimitSettings.model_validate(data)


def test_audit_default_above_max_rejected():
    data = raw()
    data["request"]["audit_limit_default"] = 300
    data["request"]["audit_limit_max"] = 200
    with pytest.raises(ValidationError, match="audit_limit_default <= audit_limit_max"):
        LimitSettings.model_validate(data)
