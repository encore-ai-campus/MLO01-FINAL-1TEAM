"""설정 API 2부 단위 시험(계획 v0.5 4절 A·C·E · 5절).

커버 범위:
- `Config` (APP · PIPE) 설정값 검증 (`APP_PIPE_SYNC_*` 부분 설정, origin, timeout, gate 기준)
- `parse_active_packs_setting` / `active_packs_setting_value`
- `validate_ojt_questions` 공용 입력 검증 순서(NUL → NFC/strip → 빈 항목 → 길이 → 순서 유지 중복 제거 → 개수 범위)
- `evaluate_pack_gate` 보안 · 품질 · `retrieval` · `qa` · `NULL` 지표 · `passed` 독립 계산
- `PipeSyncClient` / `sync_pipe` (`synced` / `stale` / `unreachable` / 타임아웃 / 미설정 / 토큰 로그 금지)
- PIPE `POST /internal/v1/settings/sync` (OpenAPI 비노출 · 토큰 미설정 fail-closed 404 · 불일치 401 · `probe` 200 · 검증 422)
- OJT GET P3-1(`503` 원인 체이닝 `request.error` 로그) · P3-2(손상 JSONB 공용 정제)
"""
import asyncio
import logging
import math
import unicodedata
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
import yaml
from asgi_client import post, request
from pydantic import ValidationError

from rag_api.auth.context import AuthContext
from rag_api.main import create_app as create_api_app
from rag_api.settings import departments, ojt, pipe_sync as pipe_sync_mod
from rag_api.settings.packs import evaluate_pack_gate
from rag_api.settings.pipe_sync import PipeSyncClient, sync_pipe
from rag_api.settings.snapshot import AppSettingsSnapshot
from rag_api.shared.config import Config as ApiConfig
from rag_pipeline import internal_sync as internal_sync_mod
from rag_pipeline.config import Config as PipeConfig
from rag_pipeline.main import create_app as create_pipe_app
from rag_pipeline.settings_snapshot import PipeSettingsSnapshot
from rag_shared.errors import ApiError
from rag_shared.internal_http import SETTINGS_SYNC_PATH, SETTINGS_SYNC_TOKEN_HEADER, normalize_internal_token
from rag_shared.packs import active_packs_setting_value, parse_active_packs_setting
from rag_shared.policy_settings import DEFAULTS, parse_setting

NOW = datetime(2026, 12, 9, tzinfo=UTC)
SECRET_SYNC_TOKEN = "unit-only-internal-sync-secret-98765"


# --- 1. Config · packs 파싱 -----------------------------------------------------------


@pytest.mark.parametrize("overrides", [
    {"app_pipe_sync_origin": "https://pipe.internal:8443"},
    {"app_pipe_sync_origin": "https://pipe.internal:8443", "app_pipe_sync_ca_file": "/etc/ssl/ca.pem"},
    {"app_pipe_sync_token": "tok"},
    {"app_pipe_sync_origin": "http://pipe.internal:8443", "app_pipe_sync_ca_file": "/ca.pem", "app_pipe_sync_token": "tok"},
    {"app_pipe_sync_origin": "https://pipe.internal/path", "app_pipe_sync_ca_file": "/ca.pem", "app_pipe_sync_token": "tok"},
    {"settings_refresh_s": 0.0},
    {"settings_refresh_s": math.nan},
    {"pipe_sync_timeout_s": -1.0},
    {"pipe_sync_timeout_s": math.inf},
])
def test_api_config_rejects_invalid_settings_values(overrides):
    with pytest.raises(ValueError):
        ApiConfig(database_url="postgresql://u@127.0.0.1/d", **overrides)


def test_api_config_accepts_full_pipe_sync_and_hides_token_in_repr():
    cfg = ApiConfig(
        database_url="postgresql://u@127.0.0.1/d",
        app_pipe_sync_origin="https://pipe.internal:8443",
        app_pipe_sync_ca_file="/etc/ssl/internal-ca.pem",
        app_pipe_sync_token=SECRET_SYNC_TOKEN,
    )
    assert cfg.pipe_sync_enabled() is True
    assert SECRET_SYNC_TOKEN not in repr(cfg)


@pytest.mark.parametrize("overrides", [
    {"settings_refresh_s": 0.0},
    {"settings_refresh_s": math.inf},
    {"settings_refresh_s": math.nan},
])
def test_pipe_config_rejects_invalid_refresh_and_hides_token_in_repr(overrides):
    with pytest.raises(ValueError):
        PipeConfig(database_url="postgresql://u@127.0.0.1/d", raw_bucket="raw", **overrides)
    cfg = PipeConfig(database_url="postgresql://u@127.0.0.1/d", raw_bucket="raw", pipe_settings_sync_token=SECRET_SYNC_TOKEN)
    assert SECRET_SYNC_TOKEN not in repr(cfg)


@pytest.mark.parametrize("bad", [
    "[]",
    '{"active_pack": "base", "active_packs": ["base"]}',
    '{"active_pack": "benchmark", "active_packs": ["base", "benchmark"]}',
    '{"active_pack": "it_service", "active_packs": ["it_service"]}',
    '{"active_pack": "it_service", "active_packs": ["base", "ecommerce"]}',
    '{"active_pack": "it_service", "active_packs": ["base", "it_service", "ecommerce"]}',
    '{"active_pack": " it_service ", "active_packs": ["base", "it_service"]}',
])
def test_parse_active_packs_setting_validation(bad):
    with pytest.raises(ValueError):
        parse_active_packs_setting(bad)


def test_parse_and_build_active_packs_setting_round_trip():
    value = active_packs_setting_value("ecommerce")
    assert value == {"active_pack": "ecommerce", "active_packs": ["base", "ecommerce"]}
    assert parse_active_packs_setting(value) == "ecommerce"


# --- 2. OJT 공용 입력 검증 순서 ----------------------------------------------------------------------------------


def test_validate_ojt_questions_order_nfc_strip_dedup_and_bounds():
    nfd = unicodedata.normalize("NFD", "연차 신청 방법은?")
    nfc = unicodedata.normalize("NFC", "연차 신청 방법은?")
    assert nfd != nfc
    # NFC 정규화 + strip 뒤 동일 항목은 순서를 유지하며 중복 제거
    cleaned = ojt.validate_ojt_questions(
        ["  첫째 질문  ", nfd, "둘째 질문", f"  {nfc}  ", "첫째 질문"],
        min_items=3,
        max_items=5,
        max_chars=500,
    )
    assert cleaned == ["첫째 질문", nfc, "둘째 질문"]

    # 중복 제거 전에는 6개지만 중복 제거 후 5개면 통과
    six_to_five = ["질문1", "질문2", "질문3", "질문4", "질문5", "질문1"]
    assert len(ojt.validate_ojt_questions(six_to_five, min_items=3, max_items=5, max_chars=500)) == 5

    # 앞뒤 공백을 떼고 500자면 통과
    assert ojt.validate_ojt_questions(["  " + "가" * 500 + "  "], min_items=0, max_items=10, max_chars=500) == ["가" * 500]


@pytest.mark.parametrize("items, min_items, max_items", [
    (["정상", "널\x00포함"], 0, 10),
    (["정상", ""], 0, 10),
    (["정상", "   \t\n  "], 0, 10),
    (["가" * 501], 0, 10),
    (["질문1", "질문1", "질문2"], 3, 5),         # 중복 제거 후 2개 < min 3
    ([f"질문{i}" for i in range(6)], 3, 5),     # > max 5
    ([f"질문{i}" for i in range(11)], 0, 10),   # > max 10
])
def test_validate_ojt_questions_rejects_with_422(items, min_items, max_items):
    with pytest.raises(ApiError) as exc:
        ojt.validate_ojt_questions(items, min_items=min_items, max_items=max_items, max_chars=500)
    assert (exc.value.http_status, exc.value.code) == (422, "VALIDATION_FAILED")


# --- 3. 팩 평가 게이트 순수 계산 ----------------------------------------------------------------------------------


def _eval_row(**kw):
    base = {
        "eval_id": uuid4(),
        "eval_scope": "full",
        "recall_at_5": 0.90,
        "citation_precision": 0.95,
        "acl_leak_count": 0,
        "law_mix_count": 0,
        "passed": True,
        "evaluated_at": NOW,
    }
    return {**base, **kw}


CRITERIA = DEFAULTS["pack_gate"]


def test_evaluate_pack_gate_all_cases():
    # 결과 없음
    none_res = evaluate_pack_gate([], enforce=False, criteria=CRITERIA)
    assert (none_res.security_ok, none_res.quality_ok, none_res.failure_code) == (True, False, "NO_RECENT_EVAL")

    # full 정상 통과 (passed=False 여도 지표로 직접 계산)
    ok_res = evaluate_pack_gate([_eval_row(passed=False)], enforce=True, criteria=CRITERIA)
    assert (ok_res.security_ok, ok_res.quality_ok, ok_res.failure_code) == (True, True, None)

    # retrieval 단독은 recall_at_5 만 충족하면 통과 (citation_precision NULL 허용)
    ret_ok = evaluate_pack_gate(
        [_eval_row(eval_scope="retrieval", recall_at_5=0.85, citation_precision=None)],
        enforce=True,
        criteria=CRITERIA,
    )
    assert (ret_ok.security_ok, ret_ok.quality_ok, ret_ok.failure_code) == (True, True, None)

    # qa 단독은 recall_at_5 NULL 이므로 미달
    qa_fail = evaluate_pack_gate(
        [_eval_row(eval_scope="qa", recall_at_5=None, citation_precision=0.98)],
        enforce=False,
        criteria=CRITERIA,
    )
    assert (qa_fail.security_ok, qa_fail.quality_ok, qa_fail.failure_code) == (True, False, "INCOMPLETE_METRICS")

    # 기준 미달 (passed=True 여도 지표로 거부)
    low_recall = evaluate_pack_gate(
        [_eval_row(recall_at_5=0.8499, citation_precision=0.99, passed=True)],
        enforce=False,
        criteria=CRITERIA,
    )
    assert (low_recall.security_ok, low_recall.quality_ok, low_recall.failure_code) == (True, False, "QUALITY_BELOW_THRESHOLD")

    low_cit = evaluate_pack_gate(
        [_eval_row(recall_at_5=0.95, citation_precision=0.8999, passed=True)],
        enforce=False,
        criteria=CRITERIA,
    )
    assert (low_cit.security_ok, low_cit.quality_ok, low_cit.failure_code) == (True, False, "QUALITY_BELOW_THRESHOLD")

    # 보안 위반(ACL 누수 · 법령 혼입) → 절대 차단
    for bad in ({"acl_leak_count": 1}, {"law_mix_count": 1}):
        sec_fail = evaluate_pack_gate([_eval_row(**bad)], enforce=False, criteria=CRITERIA)
        assert (sec_fail.security_ok, sec_fail.quality_ok, sec_fail.failure_code) == (False, False, "SECURITY_VIOLATION")



RETRIEVAL, QA = {"eval_scope": "retrieval", "citation_precision": None}, {"eval_scope": "qa", "recall_at_5": None}


@pytest.mark.parametrize("rows, failure, because", [
    # 26차 3-2: "보안 위반 절대 차단". 가장 새 결과가 깨끗한 검색 평가여도 답변 평가의 위반은 남음
    ([RETRIEVAL, QA | {"law_mix_count": 1}], "SECURITY_VIOLATION", 1),
    ([RETRIEVAL | {"acl_leak_count": 1}, QA], "SECURITY_VIOLATION", 0),
    ([RETRIEVAL, {"eval_scope": "full"}, QA | {"acl_leak_count": 1}], "SECURITY_VIOLATION", 2),
    # 품질: 지표마다 가장 새 값. "Recall@5 ≥ 0.85 AND Citation Precision ≥ 0.90"
    ([RETRIEVAL, QA], None, 0),
    ([QA, RETRIEVAL], None, 0),
    ([RETRIEVAL, QA | {"citation_precision": 0.89}], "QUALITY_BELOW_THRESHOLD", 1),
    ([QA, RETRIEVAL | {"recall_at_5": 0.84}], "QUALITY_BELOW_THRESHOLD", 1),
    ([RETRIEVAL | {"recall_at_5": 0.84}, {"eval_scope": "full"}], "QUALITY_BELOW_THRESHOLD", 0),  # 옛 full 의 0.90 이 아니라 새 값
    ([RETRIEVAL, {"eval_scope": "full", "recall_at_5": 0.1}], None, 0),
    # "검색 단독 평가만 존재할 경우 Recall@5 단독 판정": 답변 평가가 함께 있으면 인용 정확도도 있어야 함
    ([RETRIEVAL], None, 0),
    ([RETRIEVAL, QA | {"citation_precision": None}], "INCOMPLETE_METRICS", 0),
    ([QA], "INCOMPLETE_METRICS", 0),
])
def test_the_gate_looks_at_the_newest_result_of_each_kind(rows, failure, because):
    """`rows` 는 평가 종류마다 가장 새 것 하나씩, 새 것부터. 응답에는 막은 까닭이 된 줄, 없으면 가장 새 줄."""
    rows = [_eval_row(**row) for row in rows]
    gate = evaluate_pack_gate(rows, enforce=True, criteria=CRITERIA)
    assert (gate.failure_code, gate.security_ok, gate.quality_ok) == (failure, failure != "SECURITY_VIOLATION", failure is None)
    assert gate.summary["eval_id"] == str(rows[because]["eval_id"]) and gate.summary["eval_scope"] == rows[because]["eval_scope"]
    assert set(gate.summary) == set(evaluate_pack_gate([_eval_row()], enforce=True, criteria=CRITERIA).summary)


def test_a_company_changes_the_criteria_but_not_the_security_rule():
    """기준은 회사가 바꾸고 감사에 그때의 값이 남음. 보안 위반은 가장 낮은 기준에서도 막힘(26차 3-2 "절대 차단")."""
    loose, strict = (parse_setting("pack_gate", {"recall_at_5": n, "citation_precision": n, "evaluation_days": 90}) for n in (0.01, 1))
    middling = _eval_row(recall_at_5=0.5, citation_precision=0.5)
    assert [evaluate_pack_gate([middling], enforce=True, criteria=c).quality_ok for c in (loose, CRITERIA, strict)] == [True, False, False]
    assert evaluate_pack_gate([middling], enforce=True, criteria=loose).summary["criteria"] == {"recall_at_5": 0.01, "citation_precision": 0.01, "evaluation_days": 90}
    for bad in ({"acl_leak_count": 1}, {"law_mix_count": 1}):
        assert evaluate_pack_gate([_eval_row(**bad)], enforce=False, criteria=loose).failure_code == "SECURITY_VIOLATION"


@pytest.mark.parametrize("bad", [{"acl_leak_count": 1}, {"law_mix_count": 1}])
def test_security_violation_outside_evaluation_days_still_blocks(bad):
    """품질 유효 기간(`is_recent=False`) 밖의 보안 위반도 최근 깨끗한 다른 평가 종류가 덮어쓰지 못함."""
    recent_clean_retrieval = _eval_row(**RETRIEVAL, recall_at_5=0.99, is_recent=True)
    older_unsafe_full = _eval_row(eval_scope="full", is_recent=False, **bad)

    blocked = evaluate_pack_gate([recent_clean_retrieval, older_unsafe_full], enforce=False, criteria=CRITERIA)
    assert (blocked.security_ok, blocked.quality_ok, blocked.failure_code) == (False, False, "SECURITY_VIOLATION")
    assert blocked.summary["eval_id"] == str(older_unsafe_full["eval_id"])
    assert blocked.summary["eval_scope"] == "full"

    # 최근 평가가 전혀 없어도 기간 밖 보안 위반이 NO_RECENT_EVAL 로 약화되지 않음
    only_old_unsafe = evaluate_pack_gate([older_unsafe_full], enforce=False, criteria=CRITERIA)
    assert (only_old_unsafe.security_ok, only_old_unsafe.quality_ok, only_old_unsafe.failure_code) == (
        False, False, "SECURITY_VIOLATION",
    )

    # 같은 eval_scope(full)를 다시 돌려 깨끗해지면 해제
    reclean_full = _eval_row(eval_scope="full", is_recent=True)
    passed = evaluate_pack_gate([reclean_full, recent_clean_retrieval], enforce=True, criteria=CRITERIA)
    assert (passed.security_ok, passed.quality_ok, passed.failure_code) == (True, True, None)


def test_clean_expired_eval_without_recent_rows_returns_no_recent_eval():
    """보안 위반이 없는 기간 밖 평가만 있으면 NO_RECENT_EVAL 반환."""
    old_clean = _eval_row(eval_scope="full", is_recent=False)
    res = evaluate_pack_gate([old_clean], enforce=False, criteria=CRITERIA)
    assert (res.security_ok, res.quality_ok, res.failure_code) == (True, False, "NO_RECENT_EVAL")


@pytest.mark.parametrize("change", [*({name: v} for name in ("recall_at_5", "citation_precision") for v in (0, -0.1, 1.01, "0.9", True, None)),
                                    *({"evaluation_days": v} for v in (0, 91, 14.0, "14", True, None)), {"law_mix_count": 1}])
def test_pack_gate_refuses_values_outside(change):
    with pytest.raises(ValidationError):
        parse_setting("pack_gate", CRITERIA.model_dump(mode="json") | change)


# --- 4. PipeSyncClient & PIPE /internal/v1/settings/sync -------------------------------------------------------


def test_pipe_sync_client_states_and_never_logs_token(caplog):
    seen_headers = []
    seen_bodies = []

    async def run():
        assert await sync_pipe(None, "probe", 1) == "unreachable"

        async def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            seen_bodies.append(request.content.decode())
            mode = request.headers.get("x-test-mode", "synced")
            if mode == "synced":
                return httpx.Response(200, json={"active_pack": "ecommerce", "version": 5})
            if mode == "stale":
                return httpx.Response(200, json={"active_pack": "it_service", "version": 4})
            if mode == "bad_bool":
                return httpx.Response(200, json={"active_pack": "ecommerce", "version": True})
            if mode == "bad_json":
                return httpx.Response(200, content=b"not-json")
            if mode == "http_401":
                return httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED"}})
            if mode == "timeout":
                await asyncio.sleep(0.2)
                return httpx.Response(200, json={"active_pack": "ecommerce", "version": 5})
            raise httpx.ConnectError("connection refused")

        with caplog.at_level(logging.WARNING):
            for mode, expected in (
                ("synced", "synced"),
                ("stale", "stale"),
                ("bad_bool", "unreachable"),
                ("bad_json", "unreachable"),
                ("http_401", "unreachable"),
                ("timeout", "unreachable"),
                ("connect_err", "unreachable"),
            ):
                http_client = httpx.AsyncClient(
                    base_url="https://pipe.internal",
                    headers={"x-test-mode": mode},
                    transport=httpx.MockTransport(handler),
                )
                try:
                    sync_client = PipeSyncClient(http_client, token=SECRET_SYNC_TOKEN, timeout_s=0.05)
                    assert await sync_client.sync("reload", 5) == expected
                finally:
                    await http_client.aclose()

    asyncio.run(run())
    assert seen_headers[0]["x-internal-sync-token"] == SECRET_SYNC_TOKEN
    assert '"reload"' in seen_bodies[0]
    assert SECRET_SYNC_TOKEN not in caplog.text


@pytest.mark.parametrize(("body", "expected"), [
    ({"policy_versions": {"input_pii_policy": 3}}, "synced"),
    ({"policy_versions": {"input_pii_policy": 4}}, "synced"),
    ({"policy_versions": {"input_pii_policy": 2}}, "stale"),  # PIPE 가 이전 값을 씀
    ({"policy_versions": {"upload_review_permissions": 9}}, "stale"),
    ({"policy_versions": {"input_pii_policy": True}}, "stale"),
    ({}, "stale"),  # 필드 없는 옛 PIPE: 활성 팩 판이 높아도 반영 확인 불가
])
def test_pipe_sync_policy_key_compares_the_version_pipe_actually_uses(body, expected):
    async def run():
        transport = httpx.MockTransport(
            lambda _: httpx.Response(200, json={"active_pack": "it_service", "version": 99, **body}))
        async with httpx.AsyncClient(base_url="https://pipe.internal", transport=transport) as http_client:
            client = PipeSyncClient(http_client, token=SECRET_SYNC_TOKEN, timeout_s=1.0)
            return await sync_pipe(client, "reload", 3, "input_pii_policy")

    assert asyncio.run(run()) == expected


def test_pipe_internal_sync_route_fail_closed_auth_and_probe(caplog):
    app = create_pipe_app()
    assert "/internal/v1/settings/sync" not in app.openapi()["paths"]

    # 1. PIPE_SETTINGS_SYNC_TOKEN 미설정 → 본문이 잘못돼도 fail-closed 404
    app.state.cfg = PipeConfig(database_url="postgresql://u@127.0.0.1/d", raw_bucket="raw", pipe_settings_sync_token="")
    r_unset = post(app, "/internal/v1/settings/sync", {"op": "invalid"})
    assert r_unset.status_code == 404 and r_unset.json()["error"]["code"] == "NOT_FOUND"

    # 2. 토큰 설정 뒤 누락 · 불일치 → 401 (토큰 값 로그 금지)
    app.state.cfg = PipeConfig(
        database_url="postgresql://u@127.0.0.1/d", raw_bucket="raw", pipe_settings_sync_token=SECRET_SYNC_TOKEN,
    )
    app.state.settings_snapshot = PipeSettingsSnapshot(
        active_pack="it_service", active_packs_version=3, departments={"FIN": True}, fingerprint="fp",
        policy_versions={"upload_review_permissions": 2, "input_pii_policy": 0},
    )
    with caplog.at_level(logging.WARNING):
        r_missing = post(app, "/internal/v1/settings/sync", {"op": "probe"})
        r_wrong = post(
            app, "/internal/v1/settings/sync", {"op": "probe"}, headers={"X-Internal-Sync-Token": "wrong-secret"},
        )
    assert r_missing.status_code == 401 and r_missing.headers.get("WWW-Authenticate") == "Bearer"
    assert r_wrong.status_code == 401 and r_wrong.json()["error"]["code"] == "UNAUTHENTICATED"
    assert SECRET_SYNC_TOKEN not in caplog.text and "wrong-secret" not in caplog.text

    # 3. 정상 토큰 probe → 200 메모리 스냅샷 + Cache-Control: no-store
    r_probe = post(
        app, "/internal/v1/settings/sync", {"op": "probe"}, headers={"X-Internal-Sync-Token": SECRET_SYNC_TOKEN},
    )
    assert r_probe.status_code == 200 and r_probe.headers["Cache-Control"] == "no-store"
    assert r_probe.json() == {"active_pack": "it_service", "version": 3,
                              "policy_versions": {"upload_review_permissions": 2, "input_pii_policy": 0}}

    # 4. 허용되지 않은 op / extra 필드 → 422
    r_bad_op = post(
        app, "/internal/v1/settings/sync", {"op": "other"}, headers={"X-Internal-Sync-Token": SECRET_SYNC_TOKEN},
    )
    r_extra = post(
        app,
        "/internal/v1/settings/sync",
        {"op": "probe", "extra": 1},
        headers={"X-Internal-Sync-Token": SECRET_SYNC_TOKEN},
    )
    assert r_bad_op.status_code == 422 and r_extra.status_code == 422

    # 5. 직접 생성 Config 에 공백만 든 토큰도 fail-closed 404
    app.state.cfg = PipeConfig(database_url="postgresql://u@127.0.0.1/d", raw_bucket="raw", pipe_settings_sync_token="  \n\t ")
    r_ws = post(app, SETTINGS_SYNC_PATH, {"op": "probe"}, headers={SETTINGS_SYNC_TOKEN_HEADER: "   "})
    assert r_ws.status_code == 404 and r_ws.json()["error"]["code"] == "NOT_FOUND"


def test_internal_sync_token_and_ca_normalization_symmetry_and_safe_errors(monkeypatch):
    # 공용 경로·헤더 상수 단일 출처 확인 (P3-1)
    assert pipe_sync_mod.SETTINGS_SYNC_PATH == internal_sync_mod.SETTINGS_SYNC_PATH == SETTINGS_SYNC_PATH
    assert pipe_sync_mod.SETTINGS_SYNC_TOKEN_HEADER == internal_sync_mod.SETTINGS_SYNC_TOKEN_HEADER == SETTINGS_SYNC_TOKEN_HEADER

    # 앞뒤 공백·개행이 포함된 동일 토큰과 CA 경로 → APP·PIPE 대칭 정규화 + 200 synced + CA .strip() 전달 (P2-1)
    pipe_app = create_pipe_app()
    pipe_app.state.cfg = PipeConfig(
        database_url="postgresql://u@127.0.0.1/d",
        raw_bucket="raw",
        pipe_settings_sync_token=f"\n  {SECRET_SYNC_TOKEN} \n",
    )
    pipe_app.state.settings_snapshot = PipeSettingsSnapshot(
        active_pack="it_service", active_packs_version=4, departments={"FIN": True}, fingerprint="fp",
        policy_versions={},
    )

    api_cfg = ApiConfig(
        database_url="postgresql://u@127.0.0.1/d",
        app_pipe_sync_origin="https://pipe.internal:8443",
        app_pipe_sync_ca_file="  /etc/ssl/internal-ca.pem \n ",
        app_pipe_sync_token=f"  {SECRET_SYNC_TOKEN}\n",
        pipe_sync_timeout_s=1.0,
    )
    assert api_cfg.pipe_sync_enabled() is True

    captured = {}

    def fake_internal_https_client(origin_value, ca_file, *, setting, timeout):
        captured["origin"] = origin_value
        captured["ca_file"] = ca_file
        captured["setting"] = setting
        captured["timeout"] = timeout
        return httpx.AsyncClient(base_url=origin_value, transport=httpx.ASGITransport(app=pipe_app))

    monkeypatch.setattr(pipe_sync_mod, "internal_https_client", fake_internal_https_client)

    async def run():
        client = PipeSyncClient.from_config(api_cfg)
        assert client is not None
        try:
            assert await client.sync("probe", 4) == "synced"
        finally:
            await client.close()

    asyncio.run(run())
    assert captured["ca_file"] == "/etc/ssl/internal-ca.pem"
    assert captured["origin"] == "https://pipe.internal:8443"

    # 내부 공백·개행·제어문자·비ASCII 토큰 → APP·PIPE 양쪽 ValueError 거부 + 예외 메시지에 토큰 원문 미포함
    for bad_token in ("abc\ndef", "abc def", "abc\tdef", "tok\x00val", "비밀토큰"):
        with pytest.raises(ValueError) as app_exc:
            ApiConfig(
                database_url="postgresql://u@127.0.0.1/d",
                app_pipe_sync_origin="https://pipe.internal:8443",
                app_pipe_sync_ca_file="/etc/ssl/internal-ca.pem",
                app_pipe_sync_token=bad_token,
            )
        assert "APP_PIPE_SYNC_TOKEN" in str(app_exc.value)
        assert bad_token not in str(app_exc.value) and "abc" not in str(app_exc.value) and "비밀" not in str(app_exc.value)

        with pytest.raises(ValueError) as pipe_exc:
            PipeConfig(database_url="postgresql://u@127.0.0.1/d", raw_bucket="raw", pipe_settings_sync_token=bad_token)
        assert "PIPE_SETTINGS_SYNC_TOKEN" in str(pipe_exc.value)
        assert bad_token not in str(pipe_exc.value) and "abc" not in str(pipe_exc.value) and "비밀" not in str(pipe_exc.value)

        with pytest.raises(ValueError) as helper_exc:
            normalize_internal_token(bad_token, "CUSTOM_TOKEN")
        assert "CUSTOM_TOKEN" in str(helper_exc.value) and bad_token not in str(helper_exc.value)

    # 직접 생성 PipeSyncClient 도 앞뒤 공백 정규화 · 내부 공백 거부
    dummy_http = httpx.AsyncClient(base_url="https://pipe.internal")
    try:
        direct = PipeSyncClient(dummy_http, token=f" {SECRET_SYNC_TOKEN}\n")
        assert direct._token == SECRET_SYNC_TOKEN
        with pytest.raises(ValueError):
            PipeSyncClient(dummy_http, token="bad token")
    finally:
        asyncio.run(dummy_http.aclose())


# --- 5. OJT GET P3-1 (503 원인 체이닝 로그) · P3-2 (손상 JSONB 공용 정제) ---------------------------------------


def test_ojt_get_503_chains_check_failed_and_logs_request_error(caplog):
    bad_ctx = AuthContext.model_construct(
        principal_type="user",
        user_id=UUID("00000000-0000-0000-0000-000000000101"),
        status=None,
        role="EMPLOYEE",
        dept_code="FIN",
        extra_depts=[],
        active_pack="it_service",
        snapshot_at=NOW,
    )

    async def resolver(request):
        return bad_ctx

    app = create_api_app(auth_resolver=resolver)
    app.state.settings_snapshot = AppSettingsSnapshot(
        active_pack="it_service",
        active_packs_version=1,
        public_ojt_questions=("공개1", "공개2", "공개3"),
        public_ojt_version=1,
        pack_gate_enforce=False,
        pack_gate_version=1,
        departments={"FIN": "재무"},
        qa_departments=departments.QADepartments({"FIN": ("재무",)}, {"FIN": ["질문"]}),
        fingerprint="fp",
    )
    with caplog.at_level(logging.ERROR):
        res = request(app, "GET", "/api/v1/ojt/questions")
    assert res.status_code == 503
    tid = res.json()["error"]["trace_id"]
    errors = [r for r in caplog.records if getattr(r, "event", None) == "request.error"]
    assert len(errors) == 1
    assert getattr(errors[0], "trace_id", None) == tid
    assert getattr(errors[0], "code", None) == "CheckFailed"


def test_corrupted_jsonb_sanitization_shared_between_departments_load_and_ojt():
    class FakeConn:
        async def fetch(self, _sql):
            return [
                {"dept_code": "OK", "default_name": "정상", "labels": "{}", "ojt": '["질문1", "질문2"]'},
                {"dept_code": "BAD_OBJ", "default_name": "객체", "labels": "{}", "ojt": '{"a": 1}'},
                {"dept_code": "BAD_MIX", "default_name": "혼합", "labels": "{}", "ojt": '["질문", 123]'},
                {"dept_code": "BAD_STR", "default_name": "깨짐", "labels": "{}", "ojt": "{not-json"},
            ]

    _, qa_depts = asyncio.run(departments.load(FakeConn(), "it_service"))
    assert qa_depts.ojt_questions == {"OK": ["질문1", "질문2"], "BAD_OBJ": [], "BAD_MIX": [], "BAD_STR": []}
    assert departments.sanitize_questions('["a", true]') == ()
