"""감사 로그 · 용어 사전 요청 상한(9경로 계획 v0.2 0.3 절).

- 두 묶음은 함께 주거나 함께 뺀다, DB 열 폭을 넘으면 거부. 감사 상한은 코드 상한 없음(정책 설정화 계획 1.1 C1 · C2 · C3).
- 기동 전용이라 D1 공개 정책(`publication_data()`)에 들지 않는다. 다이제스트는 v6(부서 코드 32, 계획 1.1 D6) 배포본 값.
"""
import hashlib
import json

import pytest
import yaml
from pydantic import ValidationError

from rag_shared.limit_settings import (
    AUDIT_REQUEST_FIELDS,
    CANDIDATE_PAGE_FIELDS,
    CONCEPT_REQUEST_FIELDS,
    DEFAULT_PATH,
    LimitSettings,
    read_settings,
)

# 배포본 `api_limits.yaml` v6(dept_code_max_chars 32)로 계산한 D1 다이제스트(`RateLimiter.publish` 와 같은 계산).
# v5(dc0facd0 · 부서 코드 16)는 5623e20a3a9c9c70e85791f727e1f0fe24a3aab47dc039c3d7548721bc883fe5
BASE_DIGEST = "65f2d7e39e170c1462221655905b3d246fe37c162538eff6ddbbdae6a5e831d4"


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
    assert (request.concept_candidate_limit_default, request.concept_candidate_limit_max) == (50, 200)


def test_publication_digest_matches_base():
    settings = read_settings(DEFAULT_PATH)
    published = settings.publication_data()["request"]
    assert not (AUDIT_REQUEST_FIELDS | CONCEPT_REQUEST_FIELDS | CANDIDATE_PAGE_FIELDS) & published.keys()
    assert digest(settings) == BASE_DIGEST
    legacy = raw()
    for key in AUDIT_REQUEST_FIELDS | CONCEPT_REQUEST_FIELDS | CANDIDATE_PAGE_FIELDS:
        del legacy["request"][key]
    assert digest(LimitSettings.model_validate(legacy)) == BASE_DIGEST


@pytest.mark.parametrize("key", sorted(AUDIT_REQUEST_FIELDS | CONCEPT_REQUEST_FIELDS | CANDIDATE_PAGE_FIELDS))
def test_partial_group_rejected(key):
    data = raw()
    del data["request"][key]
    with pytest.raises(ValidationError, match="must be supplied together"):
        LimitSettings.model_validate(data)


@pytest.mark.parametrize(("key", "value"), [
    ("audit_limit_max", 0),
    ("audit_range_max_days", 0),
    ("audit_export_max_rows", 0),
    ("concept_term_max_chars", 129),
    ("concept_query_max_chars", 0),
])
def test_ceiling_rejected(key, value):
    data = raw()
    data["request"][key] = value
    with pytest.raises(ValidationError):
        LimitSettings.model_validate(data)


def test_audit_values_above_the_old_code_ceilings_start(tmp_path):
    """코드 상한(500 · 366 · 100,000)을 지움: 회사가 YAML 에 더 큰 값을 넣어도 읽힘(0 보다 큼만 검사)."""
    data = raw()
    data["request"].update(audit_limit_max=1000, audit_range_max_days=731, audit_export_max_rows=500000)
    path = tmp_path / "limits.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    request = read_settings(path).request
    assert (request.audit_limit_max, request.audit_range_max_days, request.audit_export_max_rows) == (1000, 731, 500000)


@pytest.mark.parametrize(("key", "edge"), [
    ("audit_range_max_days", 3_652_059),  # 0001-01-01 ~ 9999-12-31, timedelta 가 넘치기 전
    ("audit_export_max_rows", 2_147_483_647),  # PG integer 최대: 요청 한도 전부(LIMIT n + 1 포함)
    ("search_limit_max", 2_147_483_647),
])
def test_values_beyond_calendar_or_integer_are_rejected_at_startup(tmp_path, key, edge):
    data = raw()
    data["request"][key] = edge
    path = tmp_path / "limits.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert getattr(read_settings(path).request, key) == edge
    data["request"][key] = edge + 1
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        read_settings(path)


def test_dept_code_length_is_capped_at_the_db_column_width():
    data = raw()
    assert data["version"] == 6 and data["request"]["dept_code_max_chars"] == 32
    data["request"]["dept_code_max_chars"] = 33
    with pytest.raises(ValidationError):
        LimitSettings.model_validate(data)


def test_audit_default_above_max_rejected():
    data = raw()
    data["request"]["audit_limit_default"] = 300
    data["request"]["audit_limit_max"] = 200
    with pytest.raises(ValidationError, match="audit_limit_default <= audit_limit_max"):
        LimitSettings.model_validate(data)
