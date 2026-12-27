"""원문 보기를 HTTP 로(원문보기 구현계획 6절 DB 와 함께). 시드 계정을 요청자로 넣어(requester.py) 엶.
시험 문서(`V-` 로 시작)는 모듈이 시작할 때 넣고 끝날 때 지웁니다: CP1 시험 문서·conftest 는 고치지 않음.

문서 표(개발자가 구현과 따로 적은 기대): 괄호는 allowed_depts·소관·존재 공개
  V-PUB     (PUBLIC)   현행 v2.0, 옛 v1.0(머리말 PUBLIC, 청크 있음), 옛 v0.5(머리말 PUBLIC, 청크 정리됨). 협업 흐름도 있음
  V-ALL     (ALL_EMP)  현행 v3.0, 옛 v2.0(머리말 HR: 옛 판이 더 좁음), 옛 v1.0(머리말 ALL_EMP), 옛 v0.9(머리말 없음)
  V-NARROW  (HR, 공개) 현행 v2.0, 옛 v1.0(머리말 ALL_EMP: 옛 판이 더 넓음)
  V-HR2     (HR)       현행 v1.0. 존재 공개 아님
  V-SLS     (SLS, 공개) 현행 v1.0
  V-FUT     (PUBLIC)   현행 v1.0 시행일 2099-01-01
  V-BENCH   (PUBLIC)   benchmark 팩
  V-BENCH-HR (HR)      benchmark 팩, 존재 공개 아님
  V-ECO     (PUBLIC)   활성 팩 밖(ecommerce)
  V-RETIRED (PUBLIC)   포인터 NULL(급히 내림)
  V-PEND    (PUBLIC)   현행 v1.0, 검수 대기 v2.0
"""
import asyncio
import json
from datetime import date

import asyncpg
import pytest
from integration_accounts import LOGIN
from integration_common import fake_vec
from requester import headers, install

from rag_api.audit.later import drain
from rag_shared.policy_settings import DEFAULTS
from rag_shared.source_check import security_level
from rag_shared.tokenize import tsv_source

COOPERATION = DEFAULTS["answer_texts"].cooperation_request
WHO = {"anonymous": None, "pending": LOGIN["pending"], "revision": LOGIN["revision"], "rejected": LOGIN["rejected"],
       "hr": LOGIN["hr"], "fin": LOGIN["fin"], "pln_sls": LOGIN["pln"], "admin": LOGIN["admin"]}
NOT_ACTIVE = {"anonymous", "pending", "revision", "rejected"}


def hdr(doc_id, allowed):
    """경계 계약 5.1 모양의 버전 머리말(15키, 약 350자). 판 목록이 본문 앞 HEAD_CHARS 만 가져오므로 실제 길이로 시험함. 없으면 빈 글."""
    if not allowed:
        return ""
    return (f"---\ndoc_id: {doc_id}\ntitle: 시험용 규정의 긴 제목 자리 채움 문구 제목#{doc_id}\ndoc_type: official_policy\nsource_tier: 1\nknowledge_pack: it_service\n"
            f"chapter_id: ch99\nchapter_name: 시험 장 이름\ndept_owner: FIN\nallowed_depts: [{allowed}]\neffective_from: 2026-12-01\n"
            "source_org: null\nsource_url: null\nclassification_method: manual_frontmatter\nconfidence_score: 1.0\nreview_reason: null\n---\n")


assert len(hdr("V-X", "ALL_EMP")) >= 340  # 실제 모양 길이(짧은 머리말로는 본문 앞부분 상한 변형을 못 잡음)


def v(tag, status="archived", allowed: str | None = "ALL_EMP", chunks=2, eff="2026-01-01", to=None, current=False, header=True,
      contents=None, raw=None):
    """chunks: 조각 수(내용은 표지 글). contents·raw 를 주면 조각 본문 목록·머리말 뒤 원문을 그대로 씀(합친 조각 시험)."""
    return {"tag": tag, "status": status, "allowed": allowed if header else None, "chunks": chunks, "eff": eff, "to": to,
            "current": current, "contents": contents, "raw": raw}


# V-PUB 이 출처인 명제(시험이라 단계 사슬 전체를 V-PUB 출처로 둠: 출처가 늘 보여 대상 문서의 열람만 가름)
GRAPH = [["precedes", "V-PUB", "V-ALL"], ["precedes", "V-ALL", "V-HR2"], ["precedes", "V-HR2", "V-RETIRED"],
         ["requiresForm", "V-ALL", "V-NARROW"],
         ["conflictsWith", "V-PUB", "V-NARROW", {"clause_pair": "제1조 ↔ 제1조"}],
         ["conflictsWith", "V-PUB", "V-ALL", {"clause_pair": "제2조 ↔ 제1조"}]]

# doc_id → (허용, 소관, 공개, 팩, 문서 유형, 판 목록, 그래프)
DOC_TABLE = {
    "V-PUB": ("PUBLIC", "COMMON", False, "base", "official_policy",
              [v("v2.0", "active", "PUBLIC", 3, "2026-01-01", current=True), v("v1.0", "archived", "PUBLIC", 1, "2025-01-01", "2025-12-31"),
               v("v0.5", "archived", "PUBLIC", 0, "2024-01-01", "2024-12-31"),
               v("v1.5", "archived", "PUBLIC", 1, "2024-06-01", "2024-12-31")], GRAPH),  # 판 이름 순(v1.5 > v1.0)과 시행일 순이 다름
    "V-ALL": ("ALL_EMP", "COMMON", True, "base", "official_policy",
              [v("v3.0", "active", "ALL_EMP", 2, "2026-06-01", current=True), v("v2.0", "archived", "HR", 2, "2026-03-01", "2026-05-31"),
               v("v1.0", "archived", "ALL_EMP", 1, "2026-01-01", "2026-02-28"),
               v("v0.9", "archived", None, 1, "2025-01-01", "2025-12-31", header=False)], None),
    "V-NARROW": ("HR", "HR", True, "base", "official_policy",
                 [v("v2.0", "active", "HR", 2, "2026-06-01", current=True), v("v1.0", "archived", "ALL_EMP", 2, "2026-01-01", "2026-05-31")], None),
    "V-HR2": ("HR", "HR", False, "base", "official_policy", [v("v1.0", "active", "HR", 2, current=True)], None),
    "V-SLS": ("SLS", "SLS", True, "base", "official_policy", [v("v1.0", "active", "SLS", 2, current=True)], None),
    "V-FUT": ("PUBLIC", "COMMON", False, "base", "official_policy", [v("v1.0", "active", "PUBLIC", 1, "2099-01-01", current=True)], None),
    "V-BENCH": ("PUBLIC", "PLN", False, "benchmark", "benchmark_reference", [v("v1.0", "active", "PUBLIC", 1, current=True)], None),
    "V-BENCH-HR": ("HR", "HR", False, "benchmark", "benchmark_reference", [v("v1.0", "active", "HR", 1, current=True)], None),
    # 합친 조각: 정제 스크립트가 `### 제N조` 줄을 버리고 문단을 빈 줄로 이은 조각(c001 = 제1·2조), 본문에는 그 줄이 남아 있음
    "V-MERGE": ("PUBLIC", "COMMON", False, "base", "official_policy",
                [v("v1.0", "active", "PUBLIC", current=True,
                   contents=["목적 문단입니다.\n\n범위 문단입니다.", "기타 문단입니다."],
                   raw="# 제목#V-MERGE\n\n## 제1장 총칙\n\n### 제1조 (목적)\n목적 문단입니다.\n\n### 제2조 (범위)\n범위 문단입니다.\n\n"
                       "### 제3조 (기타)\n기타 문단입니다.\n")], None),
    "V-ECO": ("PUBLIC", "CX", False, "ecommerce", "official_policy", [v("v1.0", "active", "PUBLIC", 1, current=True)], None),
    "V-RETIRED": ("PUBLIC", "COMMON", True, "base", "official_policy", [v("v1.0", "archived", "PUBLIC", 1)], None),
    "V-PEND": ("PUBLIC", "COMMON", False, "base", "official_policy",
               [v("v1.0", "active", "PUBLIC", 1, current=True), v("v2.0", "pending_review", "PUBLIC", 1, "2026-12-01")], None),
}
LIVE_RESTRICTED = {"V-ALL", "V-NARROW", "V-HR2", "V-SLS", "V-BENCH-HR"}  # 현행·활성 팩인데 요청자에 따라 볼 수 없는 문서(감사 대상)
# 요청자 → 열 수 있는 현행 문서(위 표에서 손으로)
OPEN = {
    "anonymous": {"V-PUB", "V-FUT", "V-BENCH", "V-PEND"}, "pending": {"V-PUB", "V-FUT", "V-BENCH", "V-PEND"},
    "revision": {"V-PUB", "V-FUT", "V-BENCH", "V-PEND"}, "rejected": {"V-PUB", "V-FUT", "V-BENCH", "V-PEND"},
    "hr": {"V-PUB", "V-ALL", "V-NARROW", "V-HR2", "V-FUT", "V-BENCH", "V-BENCH-HR", "V-PEND"},
    "fin": {"V-PUB", "V-ALL", "V-FUT", "V-BENCH", "V-PEND"},
    "pln_sls": {"V-PUB", "V-ALL", "V-SLS", "V-FUT", "V-BENCH", "V-PEND"},
    "admin": {"V-PUB", "V-ALL", "V-NARROW", "V-HR2", "V-SLS", "V-FUT", "V-BENCH", "V-BENCH-HR", "V-PEND"},
}
for _open in OPEN.values():
    _open.add("V-MERGE")
GONE = {"V-ECO", "V-RETIRED", "V-NOPE"}  # 누구에게나 404, 감사 없음(활성 팩 밖·현행 아님·없음)


def body_marker(doc_id, tag, i):
    return f"본문#{doc_id}#{tag}#{i}"


async def seed(conn):
    for doc_id, (allowed, owner, discoverable, pack, doc_type, versions, graph) in DOC_TABLE.items():
        await conn.execute(
            "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level,"
            " is_discoverable) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)", doc_id, f"제목#{doc_id}", doc_type,
            2 if doc_type == "benchmark_reference" else 1, pack, owner, [allowed], security_level({"allowed_depts": [allowed]}),
            discoverable)
        for ver in versions:
            contents = ver["contents"] or [body_marker(doc_id, ver["tag"], i) + " 조항 본문입니다." for i in range(1, ver["chunks"] + 1)]
            raw = hdr(doc_id, ver["allowed"]) + (ver["raw"] or f"# 제목#{doc_id}\n\n판 {ver['tag']}\n\n" + "\n\n".join(
                f"### 제{i}조\n{c}" for i, c in enumerate(contents, 1)))
            vid = await conn.fetchval(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING version_id", doc_id, ver["tag"], raw, "0" * 64, ver["status"],
                date.fromisoformat(ver["eff"]), date.fromisoformat(ver["to"]) if ver["to"] else None)
            chunk_table = "chunk" if ver["current"] else "chunk_history"
            for i, c in enumerate(contents, 1):
                section = f"제1장 > 제{i}조"
                await conn.execute(
                    f"INSERT INTO {chunk_table} (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding)"
                    " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)", f"{doc_id}::{ver['tag']}::c{i:03d}",
                    doc_id, vid, i, section, c, tsv_source(f"제목#{doc_id}", section, c), str(fake_vec(c)))
            if ver["current"]:
                await conn.execute("UPDATE document SET current_version_id = $1 WHERE doc_id = $2", vid, doc_id)
                current = vid
        for rel, sub, obj, *cond in graph or []:
            await conn.execute(
                "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name,"
                " condition_json, source_doc_id, evidence_version_id, security_level, allowed_depts, status)"
                " VALUES ($1, $2, $2, $3, $3, $4::jsonb, $5, $6, $7, $8, 'approved')", rel, sub, obj,
                json.dumps(cond[0] if cond else {}, ensure_ascii=False), doc_id, current,
                security_level({"allowed_depts": [allowed]}), [allowed])


@pytest.fixture(scope="module", autouse=True)
def docs(test_dsn):
    async def run(fn):
        conn = await asyncpg.connect(test_dsn)
        try:
            await fn(conn)
        finally:
            await conn.close()

    async def clean(conn):
        await conn.execute("DELETE FROM auth_audit_log WHERE detail_json->>'doc_id' LIKE 'V-%'")
        await conn.execute("DELETE FROM knowledge_assertion WHERE source_doc_id LIKE 'V-%'")  # 명제는 문서를 참조(CASCADE 아님)
        await conn.execute("DELETE FROM document WHERE doc_id LIKE 'V-%'")
    asyncio.run(run(clean))
    asyncio.run(run(seed))
    yield
    asyncio.run(run(clean))


@pytest.fixture(autouse=True)
def _requester(monkeypatch):
    install(monkeypatch)


async def open_doc(client, who, doc_id, **params):
    return await client.get(f"/api/v1/documents/{doc_id}", params=params, headers=headers(WHO[who]))


async def audit_rows(conn, trace_id):
    await drain()  # 감사는 응답 뒤에 써짐
    return await conn.fetch("SELECT actor_user_id, target_user_id, detail_json::text AS detail, ip_address FROM auth_audit_log"
                            " WHERE action = 'acl_denied' AND detail_json->>'trace_id' = $1", trace_id)


def title_leaks(text: str, visible: set[str], only_other_than: str = "") -> set[str]:
    """응답 글에 들어 있는, 요청자가 볼 수 없는 문서의 제목·본문 표지."""
    return {d for d in DOC_TABLE if d not in visible and d != only_other_than and (f"제목#{d}" in text or f"본문#{d}#" in text)}


# --- 문서 문: 요청자마다 열리는 문서·403 대 404·감사·누출 ---------------------------------------------------------

def test_open_matrix_status_audit_and_no_leak(api):
    async def run(client, conn):
        for who in WHO:
            actor = None if who == "anonymous" else await conn.fetchval("SELECT user_id FROM user_account WHERE login_id = $1", WHO[who])
            role = None if who == "anonymous" else await conn.fetchval("SELECT lower(role) FROM user_account WHERE login_id = $1", WHO[who])
            for doc_id in [*DOC_TABLE, "V-NOPE"]:
                r = await open_doc(client, who, doc_id)
                label = f"{who} {doc_id}"
                if doc_id in OPEN[who]:
                    expected = 200
                elif doc_id in LIVE_RESTRICTED and DOC_TABLE[doc_id][2] and who not in NOT_ACTIVE:
                    expected = 403  # 존재 공개 ∧ 승인된 계정
                else:
                    expected = 404
                assert r.status_code == expected, label
                trace = r.json().get("trace_id") or r.json()["error"]["trace_id"]
                assert trace.startswith("doc-"), label
                rows = await audit_rows(conn, trace)
                audited = doc_id in LIVE_RESTRICTED and doc_id not in OPEN[who]  # 있는데 볼 수 없음: ADMIN 은 모두 열려 없음
                assert len(rows) == int(audited), label
                if audited:
                    assert (rows[0]["actor_user_id"], rows[0]["target_user_id"], rows[0]["ip_address"]) == (actor, None, "127.0.0.1"), label
                    assert json.loads(rows[0]["detail"]) == {"doc_id": doc_id, "trace_id": trace, "actor_role": role,  # 표의 문서는 A급 없음
                                                         "reason": "dept_forbidden", "via": "direct_view"}, label
                if expected == 200:
                    assert r.json()["doc_id"] == doc_id and r.json()["is_current"] is True, label
                    assert r.headers["cache-control"] == "private, no-store"
                # 볼 수 없는 문서의 제목·본문 표지는 응답 어디에도(성공·오류 모두, 흐름도 포함)
                # V-RETIRED 는 PUBLIC·base 라 흐름도에는 is_active=false 로 남음(볼 수 있음). 직접 열 때는 404 라 제목이 없어야 함
                assert not title_leaks(r.text, OPEN[who] | {"V-RETIRED"}), label
                assert expected == 200 or f"제목#{doc_id}" not in r.text, label
                if expected == 403:
                    err = r.json()["error"]
                    owner = DOC_TABLE[doc_id][1]
                    name = await conn.fetchval("SELECT coalesce(pack_labels_json->>'it_service', default_name) FROM department WHERE dept_code = $1", owner)
                    assert set(err) == {"code", "message", "trace_id", "dept_owner", "dept_name", "text"}, label
                    assert (err["code"], err["dept_owner"]) == ("ACL_DENIED", owner) and err["text"] == COOPERATION.format(dept_name=err["dept_name"], dept_owner=owner)
                    assert err["dept_name"] == name, label  # 활성 팩(it_service) 표시 이름
    api(run)


def test_user_denials_record_via_reason_and_role(api):
    """일반 사용자 · 비로그인 거부도 관리자 거부와 같은 모양(audit.md:26): via · reason · actor_role(없으면 null) · 지난 판이면 doc_version.
    응답(403 협조 안내 · 404)은 그대로."""
    async def run(client, conn):
        # A급은 존재 공개일 수 없음(chk_security_level_discoverable)
        await conn.execute("UPDATE document SET security_level = 'A', is_discoverable = false WHERE doc_id = 'V-SLS'")
        try:
            for who, doc_id, params, status, detail in (
                ("fin", "V-NARROW", {}, 403, {"via": "direct_view", "reason": "dept_forbidden"}),  # 다른 부서 B급 현행
                ("fin", "V-SLS", {}, 404, {"via": "direct_view", "reason": "grade_a_denied"}),     # A급 현행
                ("fin", "V-ALL", {"doc_version": "v2.0"}, 404,                                       # 머리말이 막는 지난 판
                 {"via": "archive_view", "doc_version": "v2.0", "reason": "dept_forbidden"}),
                ("fin", "V-ALL", {"doc_version": "v0.9"}, 404,                                       # 머리말 없는 지난 판
                 {"via": "archive_view", "doc_version": "v0.9", "reason": "header_unreadable"}),
                ("admin", "V-ALL", {"doc_version": "v0.9"}, 404,                                     # ADMIN 에게도 닫힘
                 {"via": "archive_view", "doc_version": "v0.9", "reason": "header_unreadable"}),
                ("anonymous", "V-NARROW", {}, 404, {"via": "direct_view", "reason": "dept_forbidden"}),  # 역할 null
                ("fin", "V-NARROW", {"doc_version": "v1.0"}, 403,                                    # 볼 수 없는 문서의 있는 지난 판
                 {"via": "archive_view", "doc_version": "v1.0", "reason": "dept_forbidden"}),
                ("fin", "V-NARROW", {"doc_version": "v9.9"}, 403,                                    # 없는 판: 넣은 판 이름을 안 씀
                 {"via": "direct_view", "reason": "dept_forbidden"}),
            ):
                r = await open_doc(client, who, doc_id, **params)
                label = f"{who} {doc_id} {params}"
                assert r.status_code == status, label
                trace = r.json()["error"]["trace_id"]
                actor, role = (None, None) if who == "anonymous" else tuple(await conn.fetchrow(
                    "SELECT user_id, lower(role) FROM user_account WHERE login_id = $1", WHO[who]))
                row, = await audit_rows(conn, trace)
                assert row["actor_user_id"] == actor, label
                assert json.loads(row["detail"]) == {"doc_id": doc_id, "trace_id": trace, "actor_role": role, **detail}, label
        finally:
            await conn.execute("UPDATE document SET security_level = 'B', is_discoverable = true WHERE doc_id = 'V-SLS'")
    api(run)


def test_hidden_404_is_indistinguishable_from_missing(api):
    async def run(client, conn):
        for who in ("anonymous", "pending", "fin"):
            missing = (await open_doc(client, who, "V-NOPE")).json()["error"]
            for doc_id in ("V-HR2", "V-ECO", "V-RETIRED"):  # 존재 공개가 아닌 볼 수 없는 문서, 활성 팩 밖, 급히 내림
                r = await open_doc(client, who, doc_id)
                err = r.json()["error"]
                assert r.status_code == 404 and {k: v for k, v in err.items() if k != "trace_id"} == {k: v for k, v in missing.items() if k != "trace_id"}
    api(run)


def test_unapproved_accounts_get_404_even_for_discoverable_docs_but_are_audited(api):
    async def run(client, conn):
        for who in NOT_ACTIVE:
            r = await open_doc(client, who, "V-NARROW")  # 존재 공개 문서
            assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND", who
            rows = await audit_rows(conn, r.json()["error"]["trace_id"])
            assert len(rows) == 1 and (rows[0]["actor_user_id"] is None) is (who == "anonymous"), who
    api(run)


def test_gone_docs_are_404_without_audit_even_for_admin(api):
    async def run(client, conn):
        await drain()
        before = await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'")
        for who in WHO:
            for doc_id in ("V-ECO", "V-RETIRED", "V-NOPE"):
                r = await open_doc(client, who, doc_id)
                assert r.status_code == 404, (who, doc_id)
                r = await open_doc(client, who, doc_id, doc_version="v1.0")
                assert r.status_code == 404, (who, doc_id)
        await drain()
        assert await conn.fetchval("SELECT count(*) FROM auth_audit_log WHERE action = 'acl_denied'") == before
    api(run)


def test_benchmark_doc_opens_but_ecommerce_pack_does_not(api):
    async def run(client, conn):
        r = await open_doc(client, "anonymous", "V-BENCH")
        assert r.status_code == 200 and r.json()["doc_type"] == "benchmark_reference" and r.json()["source_tier"] == 2
        assert (await open_doc(client, "admin", "V-ECO")).status_code == 404
    api(run)


def test_validation_errors_never_audit_or_read(api):
    async def run(client, conn):
        await drain()
        before = await conn.fetchval("SELECT count(*) FROM auth_audit_log")
        for who in ("anonymous", "fin"):
            for params in ({"chunk_id": "bad"}, {"chunk_id": "V-HR2::v1.0::c001"}, {"doc_version": "v9", "chunk_id": "V-HR2::v1.0::c001"}):
                r = await open_doc(client, who, "V-PUB", **params)
                assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_FAILED", (who, params)
            assert (await open_doc(client, who, "V-HR2", chunk_id="V-PUB::v2.0::c001")).status_code == 422  # 경로가 볼 수 없는 문서여도 422 가 먼저
        await drain()
        assert await conn.fetchval("SELECT count(*) FROM auth_audit_log") == before
    api(run)


# --- 이전 버전: 이중 열람 조건 --------------------------------------------------------------------------------------

VERSIONS = {  # (문서, 요청자) → 판 선택기에 있어야 하는 판
    ("V-PUB", "anonymous"): ["v2.0", "v1.0", "v1.5", "v0.5"], ("V-PUB", "fin"): ["v2.0", "v1.0", "v1.5", "v0.5"],  # 시행일 내림차순
    ("V-ALL", "hr"): ["v3.0", "v2.0", "v1.0"],          # v0.9: 머리말 없음 → 닫힘(ADMIN 도)
    ("V-ALL", "fin"): ["v3.0", "v1.0"],                 # v2.0: 머리말이 HR 만
    ("V-ALL", "pln_sls"): ["v3.0", "v1.0"],
    ("V-ALL", "admin"): ["v3.0", "v2.0", "v1.0"],       # ADMIN 도 머리말 없는 v0.9 는 못 엶(등급을 모름, 계약 4.14)
    ("V-NARROW", "hr"): ["v2.0", "v1.0"], ("V-NARROW", "admin"): ["v2.0", "v1.0"],
    ("V-PEND", "anonymous"): ["v1.0"], ("V-PEND", "admin"): ["v1.0"],  # 검수 대기 v2.0 은 ADMIN 에게도 안 나옴(관리 화면 몫)
}


def test_version_selector_lists_only_openable_versions(api):
    async def run(client, conn):
        for (doc_id, who), tags in VERSIONS.items():
            r = await open_doc(client, who, doc_id)
            assert r.status_code == 200, (doc_id, who)
            versions = r.json()["versions"]
            assert [x["doc_version"] for x in versions] == tags, (doc_id, who)
            assert [x["is_current"] for x in versions] == [True] + [False] * (len(tags) - 1)
    api(run)


def test_direct_open_of_each_version_matches_selector_and_audits_header_blocks(api):
    async def run(client, conn):
        for (doc_id, who), tags in VERSIONS.items():
            for ver in DOC_TABLE[doc_id][5]:
                r = await open_doc(client, who, doc_id, doc_version=ver["tag"])
                label = (doc_id, who, ver["tag"])
                if ver["tag"] in tags:
                    assert r.status_code == 200 and r.json()["doc_version"] == ver["tag"], label
                    assert r.json()["is_current"] is ver["current"], label
                    assert r.json()["body"].startswith(f"# 제목#{doc_id}") and ver["tag"] in r.json()["body"], label
                    continue
                assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND", label
                rows = await audit_rows(conn, r.json()["error"]["trace_id"])
                if ver["status"] == "pending_review":
                    assert rows == [], label  # 검수 대기 판은 없는 판과 같음(감사 없음)
                else:  # 표의 머리말에는 등급이 없고 문서도 A급이 아니어서, 머리말이 없으면 header_unreadable 그 밖은 dept_forbidden
                    role = None if who == "anonymous" else await conn.fetchval("SELECT lower(role) FROM user_account WHERE login_id = $1", WHO[who])
                    assert [json.loads(x["detail"]) for x in rows] == [{
                        "doc_id": doc_id, "doc_version": ver["tag"], "trace_id": r.json()["error"]["trace_id"], "via": "archive_view",
                        "reason": "header_unreadable" if ver["allowed"] is None else "dept_forbidden", "actor_role": role}], label
                assert not title_leaks(r.text, set()) and "조항 본문" not in r.text, label
    api(run)


def test_old_version_needs_both_current_doc_and_its_own_header(api):
    async def run(client, conn):
        # 현행이 더 좁은 문서(V-NARROW: HR)의 옛 넓은 판(ALL_EMP): 현행 문 못 넘는 fin 은 열 수 없음(존재 공개라 403)
        for tag in (None, "v1.0"):
            params = {"doc_version": tag} if tag else {}
            r = await open_doc(client, "fin", "V-NARROW", **params)
            assert r.status_code == 403 and "조항 본문" not in r.text, tag
        assert (await open_doc(client, "hr", "V-NARROW", doc_version="v1.0")).status_code == 200  # 둘 다 통과
        # 현행이 더 넓은 문서(V-ALL)의 옛 좁은 판(HR): 문서 문은 넘지만 머리말이 막음
        assert (await open_doc(client, "fin", "V-ALL", doc_version="v2.0")).status_code == 404
        assert (await open_doc(client, "hr", "V-ALL", doc_version="v2.0")).status_code == 200
        # 머리말 없는 옛 판: 누구에게나 닫힘(ADMIN 포함, 그 판의 등급을 알 수 없음)
        for who in ("hr", "admin"):
            assert (await open_doc(client, who, "V-ALL", doc_version="v0.9")).status_code == 404, who
    api(run)


def test_previous_version_badge_and_todays_workflow(api):
    async def run(client, conn):
        r = (await open_doc(client, "anonymous", "V-PUB", doc_version="v1.0")).json()
        assert (r["is_current"], r["version_badge"], r["workflow"]) == (False, "previous", None)  # 볼 수 없는 단계에서 멈추는 것도 현행 판과 같음
        for who in ("fin", "hr"):
            old, now = [(await open_doc(client, who, "V-PUB", **params)).json()["workflow"] for params in ({"doc_version": "v1.0"}, {})]
            assert old == now and old["next_steps"], who
        assert (r["effective_from"], r["effective_to"]) == ("2025-01-01", "2025-12-31")
        cur = (await open_doc(client, "fin", "V-PUB")).json()
        assert (cur["version_badge"], cur["doc_version"]) == (None, "v2.0") and cur["workflow"] is not None
        fut = (await open_doc(client, "anonymous", "V-FUT")).json()
        assert (fut["version_badge"], fut["effective_from"]) == ("scheduled", "2099-01-01")
    api(run)


# --- chunk_id: 조항 위치·과거 인용 -------------------------------------------------------------------------------

def test_chunk_id_locates_clause_in_current_and_old_versions(api):
    async def run(client, conn):
        for who in ("anonymous", "fin"):
            r = (await open_doc(client, who, "V-PUB", chunk_id="V-PUB::v2.0::c002")).json()
            text = body_marker("V-PUB", "v2.0", 2) + " 조항 본문입니다."
            assert r["location"] == {"chunk_id": "V-PUB::v2.0::c002", "found": True, "section_path": "제1장 > 제2조", "text": text}, who
            assert text in r["body"] and r["is_current"] and r["version_badge"] is None
            old = (await open_doc(client, who, "V-PUB", chunk_id="V-PUB::v1.0::c001")).json()  # 과거 인용: 지금은 이전 버전
            assert (old["doc_version"], old["is_current"], old["version_badge"]) == ("v1.0", False, "previous")
            assert old["location"]["found"] is True and old["location"]["text"] in old["body"]
            same = (await open_doc(client, who, "V-PUB", doc_version="v1.0", chunk_id="V-PUB::v1.0::c001")).json()
            assert same == {**old, "trace_id": same["trace_id"]}
    api(run)


def test_merged_chunk_location_text_is_found_in_body(api):
    """합친 조각(c001 = 제1·2조): 조각 본문은 두 문단을 빈 줄로 이은 글이라 본문(사이에 `### 제2조` 줄이 낌)에 그대로 없음 →
    본문에서 첫 문단 시작~마지막 문단 끝을 잘라 돌려줌. 그대로 있는 조각은 그 글."""
    async def run(client, conn):
        r = (await open_doc(client, "anonymous", "V-MERGE", chunk_id="V-MERGE::v1.0::c001")).json()
        merged = "목적 문단입니다.\n\n### 제2조 (범위)\n범위 문단입니다."
        assert r["location"]["text"] == merged and merged in r["body"], r["location"]
        assert r["location"]["found"] and r["location"]["section_path"] == "제1장 > 제1조"
        plain = (await open_doc(client, "anonymous", "V-MERGE", chunk_id="V-MERGE::v1.0::c002")).json()["location"]
        assert plain["text"] == "기타 문단입니다."
    api(run)


def test_pruned_chunk_still_shows_that_version_without_location(api):
    async def run(client, conn):
        for chunk in ("V-PUB::v0.5::c001", "V-PUB::v2.0::c099"):
            r = await open_doc(client, "anonymous", "V-PUB", chunk_id=chunk)
            assert r.status_code == 200, chunk
            body = r.json()
            assert body["location"] == {"chunk_id": chunk, "found": False, "section_path": None, "text": None}, chunk
            assert body["doc_version"] == chunk.split("::")[1] and body["body"].startswith("# 제목#V-PUB"), chunk
        assert (await open_doc(client, "anonymous", "V-PUB", chunk_id="V-PUB::v9.9::c001")).status_code == 404  # 없는 판
    api(run)


def test_chunk_of_hidden_old_version_leaks_nothing(api):
    async def run(client, conn):
        r = await open_doc(client, "fin", "V-ALL", chunk_id="V-ALL::v2.0::c001")  # 머리말이 HR 만
        assert r.status_code == 404 and body_marker("V-ALL", "v2.0", 1) not in r.text and "조항 본문" not in r.text
        r = await open_doc(client, "hr", "V-ALL", chunk_id="V-ALL::v2.0::c001")
        assert r.status_code == 200 and r.json()["location"]["found"] is True
        # 경로의 문서와 chunk_id 의 문서가 다르면 422: 다른 문서의 조각을 경로 문서의 문 뒤에서 읽지 못함
        r = await open_doc(client, "fin", "V-PUB", chunk_id="V-HR2::v1.0::c001")
        assert r.status_code == 422 and "조항 본문" not in r.text
        # 판이 다르면 422: 쿼리의 doc_version 와 chunk_id 의 판이 어긋남
        assert (await open_doc(client, "fin", "V-ALL", doc_version="v3.0", chunk_id="V-ALL::v2.0::c001")).status_code == 422
    api(run)


# --- 협업 흐름도 ---------------------------------------------------------------------------------------------------

def test_workflow_hides_unviewable_targets_per_requester(api):
    async def run(client, conn):
        expected = {  # 요청자 → (단계 문서와 is_active, 서식 있는 단계, 충돌 상대)
            "fin": ([("V-ALL", True)], [], ["V-ALL"]),  # V-HR2 를 못 보므로 그 너머의 V-RETIRED 도 안 나옴
            "hr": ([("V-ALL", True), ("V-HR2", True), ("V-RETIRED", False)], ["V-ALL"], ["V-ALL", "V-NARROW"]),
            "admin": ([("V-ALL", True), ("V-HR2", True), ("V-RETIRED", False)], ["V-ALL"], ["V-ALL", "V-NARROW"]),
        }
        for who in ("anonymous", "pending"):  # 다음 단계(V-ALL)를 못 봄: 흐름도가 없는 문서와 같음
            assert (await open_doc(client, who, "V-PUB")).json()["workflow"] is None
        for who, (steps, forms, conflicts) in expected.items():
            r = (await open_doc(client, who, "V-PUB")).json()
            assert [s["step"] for s in r["workflow"]["next_steps"]] == list(range(2, 2 + len(steps))), who
            w = r["workflow"]
            assert (w["workflow_name"], w["current_step"], w["prev_steps"]) == ("제목#V-PUB 연계 절차", 1, []), who
            assert [(s["doc_id"], s["is_active"]) for s in w["next_steps"]] == steps, who  # is_active 는 현행 포인터로 다시 채움
            assert {s["source_doc_id"] for s in w["next_steps"]} == {"V-PUB"}
            assert [s["doc_id"] for s in w["next_steps"] if s["required_form_id"]] == forms, who
            assert [c["target_doc_id"] for c in w["conflicts"]] == conflicts, who
            assert not title_leaks(json.dumps(r, ensure_ascii=False), OPEN[who] | {"V-RETIRED"}), who
            assert all(set(c) == {"source_doc_id", "target_doc_id", "target_title", "clause_pair", "priority_rule", "priority_doc_id"} for c in w["conflicts"]), who
    api(run)


def test_workflow_is_null_for_docs_without_graph(api):
    async def run(client, conn):
        assert (await open_doc(client, "hr", "V-NARROW")).json()["workflow"] is None  # 서식·충돌 상대로만 가리켜짐(단계 아님)
    api(run)


# --- 검색 결과의 chunk_id 로 원문을 엶(시연 흐름) -----------------------------------------------------------------------

def test_search_hit_chunk_ids_open_in_viewer(api):
    async def run(client, conn):
        for who in ("anonymous", "hr", "admin"):
            r = await client.post("/api/v1/search/documents", json={"query": "조항 본문입니다 시험 규정 정산 기준", "limit": 30}, headers=headers(WHO[who]))
            hits = r.json()["documents"] + r.json()["reference_templates"]
            assert hits and any(d["doc_id"].startswith("V-") for d in hits), who
            for doc in hits:
                for snip in doc["snippets"]:
                    o = await open_doc(client, who, doc["doc_id"], chunk_id=snip["chunk_id"])
                    assert o.status_code == 200, (who, snip["chunk_id"])
                    loc = o.json()["location"]
                    assert loc["found"] is True and loc["section_path"] == snip["section_path"], who
                    assert o.json()["version_id"] == doc["version_id"] and o.json()["is_current"] is True
                    if doc["doc_id"].startswith("V-"):  # 고정물(T-*)의 원문은 '-' 라 글이 없음. 우리 문서는 본문 안에서 그대로 찾힘
                        assert loc["text"] in o.json()["body"], (who, snip["chunk_id"])
                    else:
                        assert loc["text"].startswith(snip["text"]), who
    api(run)


def test_fixture_old_version_without_header_is_closed_for_everyone_including_admin(api):
    """고정물 T-PUB 의 옛 판 v0.9 는 머리말이 없는 원문('-')(conftest 가 모든 판에 넣는 자리표시 글, 머리말을 보려는 고정물이 아님)이라
    ADMIN 도 닫힘. 머리말 없는 판 자체는 위 V-ALL v0.9 가 일부러 만든 것이고, 이 시험은 그 규칙이 conftest 고정물에도 같음을 봄."""
    async def run(client, conn):
        for who in ("anonymous", "hr", "admin"):
            assert (await open_doc(client, who, "T-PUB", chunk_id="T-PUB::v0.9::c001")).status_code == 404, who
        assert (await open_doc(client, "admin", "T-PUB", chunk_id="T-PUB::v1.0::c001")).status_code == 200  # 현행 판은 그대로
    api(run)


# --- 16차 회신: ADMIN의 소속 밖 A급 직접 지목 및 성공한 원문 보기 감사 -------------------------------------

async def doc_views(conn, trace_id):
    await drain()
    return await conn.fetch("SELECT actor_user_id, target_user_id, detail_json::text AS detail, ip_address FROM auth_audit_log"
                            " WHERE action = 'doc_view' AND detail_json->>'trace_id' = $1", trace_id)


def test_doc_view_fields_and_anonymous_address(api):
    async def run(client, conn):
        for who, doc_id, level, params, via, other_dept in (
            ("hr", "V-HR2", "B", {}, "current", False),
            ("hr", "V-ALL", "C", {}, "current", False),
            ("anonymous", "V-PUB", "D", {}, "current", None),
            ("anonymous", "V-PUB", "D", {"doc_version": "v1.0"}, "archive", None),
        ):
            r = await open_doc(client, who, doc_id, **params)
            assert r.status_code == 200
            body = r.json()
            trace = body["trace_id"]
            actor = None if who == "anonymous" else await conn.fetchval("SELECT user_id FROM user_account WHERE login_id=$1", WHO[who])
            row, = await doc_views(conn, trace)
            assert (row["actor_user_id"], row["target_user_id"], row["ip_address"]) == (actor, None, "127.0.0.1")
            assert json.loads(row["detail"]) == {"doc_id": doc_id, "version_id": body["version_id"], "doc_version": body["doc_version"],
                                                 "security_level": level, "via": via, "other_dept": other_dept, "trace_id": trace}
        blocked = await open_doc(client, "fin", "V-HR2")
        assert blocked.status_code == 404 and not await doc_views(conn, blocked.json()["error"]["trace_id"])
    api(run)


def test_admin_cannot_see_a_grade_outside_own_departments(api):
    async def run(client, conn):
        await conn.execute("UPDATE document SET security_level = 'A', is_discoverable = false WHERE doc_id = 'V-NARROW'")
        try:
            await conn.executemany(
                "INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                " VALUES ('V-NARROW', $1, $2, $3, 'archived')",
                [("v0.8", "---\nallowed_depts: [HR]\nsecurity_level: B\n---\n이전 본문", "0" * 64),
                 ("v0.7", "머리말 없는 이전 본문", "0" * 64)],
            )
            missing = await open_doc(client, "admin", "V-NOPE")
            missing_body = missing.json()["error"]
            assert missing.status_code == 404 and not await audit_rows(conn, missing_body["trace_id"])
            admin = await conn.fetchval("SELECT user_id FROM user_account WHERE login_id=$1", WHO["admin"])
            for params, detail in (
                ({}, {"via": "direct_view"}),
                ({"doc_version": "v1.0"}, {"via": "archive_view", "doc_version": "v1.0"}),
                ({"doc_version": "v0.8"}, {"via": "archive_view", "doc_version": "v0.8"}),
                ({"doc_version": "v0.7"}, {"via": "archive_view", "doc_version": "v0.7"}),
                ({"doc_version": "v9.9"}, {"via": "direct_view"}),  # 없는 판: 직원과 같게 문서만 남김
            ):
                blocked = await open_doc(client, "admin", "V-NARROW", **params)
                body = blocked.json()["error"]
                trace = body["trace_id"]
                assert blocked.status_code == 404 and body == {**missing_body, "trace_id": trace}
                row, = await audit_rows(conn, trace)
                assert row["actor_user_id"] == admin and row["target_user_id"] is None
                assert json.loads(row["detail"]) == {"doc_id": "V-NARROW", "trace_id": trace, "actor_role": "admin",
                                                     "reason": "grade_a_denied", **detail}
            found = await client.post("/api/v1/search/documents", json={"query": "제목#V-NARROW 조항 본문", "limit": 30},
                                      headers=headers(WHO["admin"]))
            assert "V-NARROW" not in {d["doc_id"] for d in found.json()["documents"]}
            r = await open_doc(client, "hr", "V-NARROW")
            assert r.status_code == 200
            row, = await doc_views(conn, r.json()["trace_id"])
            assert json.loads(row["detail"])["security_level"] == "A"
            r = await open_doc(client, "admin", "V-ALL")
            assert r.status_code == 200
        finally:
            await conn.execute("DELETE FROM document_version WHERE doc_id = 'V-NARROW' AND doc_version IN ('v0.8', 'v0.7')")
            await conn.execute("UPDATE document SET security_level = 'B', is_discoverable = true WHERE doc_id = 'V-NARROW'")
    api(run)
