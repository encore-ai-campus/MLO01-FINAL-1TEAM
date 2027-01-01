"""신고 상세 · 처리 · Golden QA 후보 내보내기(9경로 계획 B)를 REST 라우터와 v2.4 의 실제 `rag_app` 권한으로."""
import asyncio
import hashlib
import csv
import io
import json
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import asyncpg
import pytest
from fakes import cut_by, real_tokenizer_path, settings_snapshot
from feature_rules import feature_rules
from integration_common import apply_increment
from test_api_feedback import HEADER, add_version
from test_api_feedback_review import add_feedback
from test_api_policy_settings import _restore_guard_without_increment
from test_api_rate_limits import FIN, HR, http, isolated_db, role_pool, user

from rag_api.audit import later
from rag_api import main
from rag_api.feedback import review
from rag_shared.auth_context import get_auth_context
from rag_shared.chunking import archive_json, chunk_markdown, version_chunks
from rag_shared.current_version import KST
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import parse_setting

BASE = "/admin/v1/feedback/"
EXPORT = BASE + "golden-candidates/export"
# 한국 시각으로 새 분기(2027 Q1)의 첫 아홉 시간(목록 시험과 같은 시각)
STAMP = datetime(2026, 12, 31, 17, tzinfo=UTC)
DENIALS = """
SELECT detail_json->>'doc_id' AS doc_id, detail_json->>'reason' AS reason, detail_json->>'doc_version' AS doc_version
FROM auth_audit_log WHERE action = 'acl_denied' AND detail_json->>'via' = 'feedback' ORDER BY doc_id
"""
GOLDEN_AUDITS = """
SELECT actor_user_id, (detail_json - 'trace_id')::text AS d, detail_json->>'trace_id' AS t
FROM auth_audit_log WHERE action = 'golden_export' ORDER BY created_at, log_id
"""
STORED = """
SELECT review_status, resolved_by, resolved_at, resolution_note, is_golden_candidate, golden_candidate_at
FROM answer_feedback WHERE feedback_id = $1
"""


def head(level: str, depts: str) -> str:
    return f"---\nsecurity_level: {level}\nallowed_depts: [{depts}]\n---\nfixture archived body"


async def add_doc(conn, doc_id, level, *, dept="FIN", **kw):
    """C · D 는 B 로 넣은 뒤 등급 짝(ALL_EMP · PUBLIC)으로 바꿈(add_version 은 allowed_depts = [소관])."""
    cited = await add_version(conn, doc_id, level="B" if level in "CD" else level, dept=dept, **kw)
    if level in "CD":
        await conn.execute("UPDATE document SET security_level=$2, allowed_depts=$3 WHERE doc_id=$1",
                           doc_id, level, ["ALL_EMP" if level == "C" else "PUBLIC"])
    return cited


def feedback_of(key: int) -> str:
    return str(UUID(int=key))


class Clock:
    def __init__(self):
        self.at = STAMP


@pytest.fixture()
def clock(monkeypatch):
    shared = Clock()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz):
            return shared.at.astimezone(tz)

    monkeypatch.setattr(review, "datetime", FixedDateTime)
    return shared


class Api:
    """요청자를 바꿔 가며 부르는 앱(`ctx` 를 바꾸면 다음 요청부터)."""

    def __init__(self, pool):
        self.ctx = user(role="ADMIN")
        self.app = main.create_app()
        self.app.state.pool, self.app.state.active_pack = pool, "it_service"
        self.app.state.departments = {"HR": "인사·노무", "FIN": "재무·회계·세무"}
        self.app.state.split_version = lambda version: {}  # 쪼갠 것이 없음

        async def auth():
            return self.ctx

        self.app.dependency_overrides[get_auth_context] = auth


def archived_sha256(version_id, tag, chunks) -> str:
    return hashlib.sha256(archive_json(version_id, "FB-CUT", tag, [
        {"chunk_id": c.chunk_id, "chunk_index": i, "section_path": c.section_path, "content": c.content} for i, c in enumerate(chunks, 1)])).hexdigest()


def test_a_cleaned_up_chunk_is_found_again_in_the_text_of_its_version(clock):
    """13차 85줄 "파기 청크 … PG `raw_markdown` 대체 조회": 다시 쪼갠 조각이 게시 때와 같을 때만(보관본의 SHA-256) 같은 번호의 글을 보임."""
    tok = load_tokenizer(real_tokenizer_path())
    raw = head("C", "ALL_EMP").replace("fixture archived body", "# 제목\n\n" + "\n".join(
        f"## 제{i}장\n### 제{i}조 (기준)\n{i}번째 조의 옛 기준입니다. " + "정산 기한과 절차를 적습니다. " * 20 + "\n" for i in (1, 2, 3)))
    same = chunk_markdown({"doc_id": "FB-CUT", "doc_version": "v0.8", "title": ""}, raw.split("---\n", 2)[2], cut_by(tok))
    assert len(same) == 3

    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            await add_doc(owner, "FB-CUT", "C", pack="it_service")
            _, version = await add_version(owner, "FB-CUT", version="v0.8", status="archived", current=False, raw=raw)
            _, hidden = await add_version(owner, "FB-CUT", version="v0.7", status="archived", current=False, raw=raw.replace("level: C", "level: A").replace("ALL_EMP", "HR"))
            await owner.execute("DELETE FROM chunk_history")
            second, unknown, closed = "FB-CUT::v0.8::c002", "FB-CUT::v0.8::c009", "FB-CUT::v0.7::c002"
            feedback = await add_feedback(owner, 311, [second, unknown, closed], [version, hidden])
            api = Api(pool)
            api.app.state.split_version = partial(version_chunks, cut=cut_by(tok))
            async with http(api.app) as client:
                async def evidence():
                    shown = await client.get(BASE + feedback)
                    assert shown.status_code == 200, shown.text
                    return shown.json()["evidence"]
                not_the_same = {"visible": True, "section_path": None, "text": None}
                assert (await evidence())[0].items() >= not_the_same.items()  # 보관본이 없어 같은 조각인지 모름
                await owner.execute("UPDATE document_version SET chunk_archive_uri = 's3://x', chunk_archive_version_id = 'x', chunk_archive_sha256 = $2"
                                    " WHERE version_id = $1", version, archived_sha256(version, "v0.8", same))
                found, missing, denied = await evidence()
                api.app.state.split_version = partial(version_chunks, cut=cut_by(tok, 150))  # 게시한 뒤 상한이 바뀜: 번호는 같고 글이 다름
                assert version_chunks({"raw_markdown": raw, "doc_id": "FB-CUT", "doc_version": "v0.8"}, cut_by(tok, 150))[second].content != same[1].content
                assert (await evidence())[0].items() >= not_the_same.items()
            assert (found["section_path"], found["is_current"]) == (same[1].section_path, False)
            assert found["text"].startswith("2번째 조의 옛 기준입니다.") and found["text"].strip() == same[1].content.strip()
            assert (missing["visible"], missing["section_path"], missing["text"]) == (True, None, None)
            assert denied == {"chunk_id": closed, "visible": False}  # 열람 판정은 그대로 앞에서
            await later.drain()
            # 세 번 열었지만 글을 보인 것은 조각이 게시 때와 같던 한 번: 그 판의 열람 한 줄만
            views = await owner.fetch("SELECT detail_json->>'doc_version' AS version, detail_json->>'version_id' AS id FROM auth_audit_log WHERE action = 'doc_view'")
            assert [tuple(view) for view in views] == [("v0.8", str(version))]
    asyncio.run(run())


def test_detail_scope_evidence_and_denial_audit(clock):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            c_cur = await add_doc(owner, "FB-C", "C", pack="it_service")
            unreadable = await add_version(owner, "FB-C", version="v0.9", status="archived", current=False, raw="no header")
            gone = await add_version(owner, "FB-C", version="v0.8", status="archived", current=False,
                                     raw=head("C", "ALL_EMP"))
            await owner.execute("DELETE FROM chunk_history WHERE chunk_id=$1", gone[0])
            b_hr = await add_version(owner, "FB-B", dept="HR")
            a_hr = await add_version(owner, "FB-A", level="A", dept="HR")
            off = await add_doc(owner, "FB-OFF", "C", pack="ecommerce")
            cites = [c_cur, b_hr, a_hr, off, unreadable, gone]
            mixed = await add_feedback(owner, 301, [c[0] for c in cites] + ["FB-C::v1.0::bad"], [c[1] for c in cites])
            b_only = await add_feedback(owner, 302, [c_cur[0], b_hr[0]], [c_cur[1], b_hr[1]])
            hr_only = await add_feedback(owner, 303, [b_hr[0]], [b_hr[1]])
            old = await add_feedback(owner, 304, [c_cur[0]], [c_cur[1]], created=datetime(2025, 12, 31, 23, tzinfo=UTC))
            api = Api(pool)
            async with http(api.app) as client:
                async def get(feedback_id, status=200):
                    response = await client.get(BASE + feedback_id)
                    assert response.status_code == status, response.text
                    if status == 200:
                        assert response.headers["Cache-Control"] == "private, no-store"
                    return response.json()

                shown = await get(mixed)
                assert shown["answer"] is None and shown["trace_id"].startswith("adm-")
                assert shown["question"] == "synthetic question" and shown["comment"] == "synthetic comment"
                assert [c["chunk_id"] for c in shown["cited"]] == [e["chunk_id"] for e in shown["evidence"]]
                evidence = {e["chunk_id"]: e for e in shown["evidence"]}
                assert evidence[c_cur[0]] == {"chunk_id": c_cur[0], "visible": True, "doc_id": "FB-C", "doc_version": "v1.0",
                                              "is_current": True, "section_path": "fixture", "text": "synthetic evidence"}
                assert evidence[b_hr[0]] == {"chunk_id": b_hr[0], "visible": False, "dept_owner": "HR", "dept_name": "인사·노무"}  # 기본값에서 FIN ADMIN 은 HR B급 못 봄(12-31 사용자)
                assert evidence[gone[0]] | {"text": "?"} == {
                    "chunk_id": gone[0], "visible": True, "doc_id": "FB-C", "doc_version": "v0.8", "is_current": False,
                    "section_path": None, "text": "?"} and evidence[gone[0]]["text"] is None
                for hidden in (a_hr[0], off[0], unreadable[0], "FB-C::v1.0::bad"):
                    assert evidence[hidden] == {"chunk_id": hidden, "visible": False}
                await later.drain()
                # 못 보는 문서마다 한 줄(B급 · A급 · 머리말 손상), 활성 팩 밖 · 모양 불일치는 감사 없음
                assert set(tuple(r) for r in await owner.fetch(DENIALS)) == {
                    ("FB-B", "dept_forbidden", None), ("FB-A", "grade_a_denied", None), ("FB-C", "header_unreadable", "v0.9")}

                api.ctx = user()  # FIN 부서 관리자
                manager = await get(b_only)
                assert manager["answer"] == "synthetic answer"  # 못 보는 B급만이면 답변 공개
                assert manager["evidence"][1] == {"chunk_id": b_hr[0], "visible": False, "dept_owner": "HR",
                                                  "dept_name": "인사·노무"}
                await later.drain()
                assert ("FB-B", "dept_forbidden", None) in [tuple(r) for r in await owner.fetch(DENIALS)]
                before = await owner.fetchval("SELECT count(*) FROM auth_audit_log")
                for missing in (hr_only, feedback_of(999)):  # 소관 밖 · 없음
                    body = await get(missing, 404)
                    assert body["error"]["code"] == "NOT_FOUND"
                api.ctx = user(role="ADMIN")
                assert (await get(hr_only))["cited"][0]["doc_id"] is None  # FIN ADMIN 은 HR 전용 FB-B 를 못 봄(12-31 사용자)
                assert (await get(old, 404))["error"]["code"] == "NOT_FOUND"  # 붙은 분기 밖
                await later.drain()
                assert await owner.fetchval("SELECT count(*) FROM auth_audit_log") == before + 1  # FIN ADMIN 이 HR 전용 FB-B 를 열며 dept_forbidden 1건
                views = await owner.fetch("SELECT detail_json->>'doc_id', detail_json->>'doc_version', detail_json->>'feedback_id' FROM auth_audit_log WHERE action = 'doc_view' AND detail_json->>'via' = 'feedback'")
                assert sorted(tuple(r) for r in views) == sorted([("FB-C", "v1.0", mixed), ("FB-C", "v1.0", b_only)])  # 글이 null 인 v0.8 · 거부된 FB-B 는 없음
                assert (await client.get(BASE + "not-a-uuid")).status_code == 422
                api.ctx = user(role="EMPLOYEE")
                assert (await client.get(BASE + mixed)).json()["error"]["code"] == "ROLE_REQUIRED"

    asyncio.run(run())


def test_patch_privileges_transitions_and_candidate_guard(clock, caplog):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            assert not await owner.fetchval(
                "SELECT has_column_privilege('rag_app','answer_feedback','review_status','UPDATE')")
            assert await owner.fetchval(
                "SELECT has_column_privilege('rag_app','answer_feedback','is_golden_candidate','UPDATE')")
            c_cur = await add_doc(owner, "FB-C", "C", pack="it_service")
            a_hr = await add_version(owner, "FB-A", level="A", dept="HR")
            off = await add_doc(owner, "FB-OFF", "C", pack="ecommerce")
            opened = await add_feedback(owner, 401, [c_cur[0]], [c_cur[1]])
            like = await add_feedback(owner, 402, [c_cur[0]], [c_cur[1]], kind="like")
            closed = await add_feedback(owner, 403, [c_cur[0]], [c_cur[1]], status="resolved", resolved=True)
            reviewing = await add_feedback(owner, 404, [c_cur[0]], [c_cur[1]], status="in_review")
            unverified = await add_feedback(owner, 405, [off[0]], [off[1]])
            empty = await add_feedback(owner, 406)
            grade_a = await add_feedback(owner, 407, [a_hr[0], c_cur[0]], [a_hr[1], c_cur[1]])
            closed_a = await add_feedback(owner, 408, [a_hr[0]], [a_hr[1]], status="resolved", resolved=True)
            others = "SELECT count(*) FROM auth_audit_log WHERE action NOT IN ('acl_denied', 'doc_view')"
            other_audits = await owner.fetchval(others)
            api = Api(pool)
            async with http(api.app) as client:
                async def patch(feedback_id, status=200, **fields):
                    response = await client.patch(BASE + feedback_id, json=fields)
                    assert response.status_code == status, response.text
                    return response.json()

                async def stored(feedback_id):
                    return dict(await owner.fetchrow(STORED, UUID(feedback_id)))

                # 처리 열 권한이 없는 서버: 처리 상태 PATCH 는 503 + 변경 없음(후보 표시도 같이 되돌림)
                untouched = await stored(opened)
                with caplog.at_level(logging.ERROR):
                    for fields in ({"review_status": "in_review"}, {"review_status": "in_review", "is_golden_candidate": True}):
                        body = await patch(opened, 503, **fields)
                        assert body["error"]["message"] == "신고 처리 수정 권한이 아직 서버 DB 에 없습니다"
                assert await stored(opened) == untouched
                assert any(getattr(r, "event", None) == "db.privilege_missing" and "review_status" in r.getMessage()
                           for r in caplog.records)
                # 권한이 있는 후보 표시만 · 바뀐 것 없는 PATCH 는 권한 없어도 200
                marked = await patch(opened, is_golden_candidate=True)
                assert marked["is_golden_candidate"] and marked["golden_candidate_at"] == STAMP.astimezone(KST).isoformat()
                assert marked["warnings"] == [] and marked["answer"] == "synthetic answer"
                clock.at = STAMP + timedelta(minutes=5)
                again = await patch(opened, is_golden_candidate=True, review_status="open")
                assert again["golden_candidate_at"] == marked["golden_candidate_at"]  # 다시 켜도 표시 시각 그대로
                assert (await stored(opened))["golden_candidate_at"] == STAMP

                async def reason(feedback_id, **fields):
                    body = await patch(feedback_id, 409, **fields)
                    assert body["error"]["code"] == "CONFLICT"
                    return body["error"]["detail"]["reason"]

                assert await reason(reviewing, review_status="open") == "FEEDBACK_TRANSITION_INVALID"
                assert await reason(closed, resolution_note="new memo") == "FEEDBACK_CLOSED"
                assert await reason(closed, review_status="dismissed") == "FEEDBACK_CLOSED"
                assert await reason(like, review_status="resolved") == "LIKE_NOT_REVIEWABLE"
                assert await reason(unverified, is_golden_candidate=True) == "GOLDEN_EVIDENCE_UNVERIFIED"
                assert await reason(empty, is_golden_candidate=True) == "GOLDEN_EVIDENCE_UNVERIFIED"
                # 못 보는 A급을 인용한 신고도 503 · 409 로 끝난 PATCH 에는 거부 감사가 없음(9경로 계획 0.2)
                await patch(grade_a, 503, review_status="in_review")
                assert await reason(closed_a, review_status="open") == "FEEDBACK_CLOSED"
                await later.drain()
                assert await owner.fetch(DENIALS) == []
                assert (await patch(like, is_golden_candidate=True))["is_golden_candidate"]  # 좋아요도 후보 표시
                assert (await patch(closed, is_golden_candidate=True))["is_golden_candidate"]  # 처리 상태와 관계없음
                # 못 보는 A급 인용: 후보 표시는 받고(수동 평가셋), 응답은 상세와 같은 필터 · 같은 거부 감사
                hidden = await patch(grade_a, is_golden_candidate=True)
                assert hidden["answer"] is None and hidden["evidence"][0] == {"chunk_id": a_hr[0], "visible": False}
                await later.drain()
                assert [tuple(r) for r in await owner.fetch(DENIALS)] == [("FB-A", "grade_a_denied", None)]
                assert (await patch(empty, 422))["error"]["code"] == "VALIDATION_FAILED"
                assert (await patch(empty, 422, note="x"))["error"]["code"] == "VALIDATION_FAILED"

                await apply_increment(owner, "20261221_01_rag_app_feedback_ontology_update")
                blocked = await patch(reviewing, 400, resolution_note="주민 900101-1234567 확인")
                assert blocked["error"]["field"] == "resolution_note"
                done = await patch(reviewing, review_status="resolved", resolution_note="연락 010-1234-5678 로 확인")
                assert done["warnings"] == ["WARN:PII_IN_REASON"] and "010-1234-5678" not in done["resolution_note"]
                assert done["review_status"] == "resolved" and done["resolved_by"] == str(FIN)
                assert done["resolved_at"] == clock.at.astimezone(KST).isoformat()
                row = await stored(reviewing)
                assert (row["review_status"], row["resolved_by"], row["resolved_at"]) == ("resolved", FIN, clock.at)
                assert row["resolution_note"] == done["resolution_note"]
                moved = await patch(opened, review_status="in_review", resolution_note="검토 시작")
                assert moved["resolved_by"] is None and moved["resolution_note"] == "검토 시작"
                assert (await patch(opened, resolution_note=None))["resolution_note"] is None
                assert await reason(reviewing, review_status="in_review") == "FEEDBACK_CLOSED"
                assert await owner.fetchval(others) == other_audits  # 처리 자체는 감사 없음

                api.ctx = user(HR, dept="HR")  # 소관 밖(FB-C 는 FIN 소관)
                assert (await patch(opened, 404, is_golden_candidate=False))["error"]["code"] == "NOT_FOUND"
                assert (await stored(opened))["is_golden_candidate"]

    asyncio.run(run())


def test_golden_candidate_export(clock):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner = db.owner
            c_cur = await add_doc(owner, "GQ-C", "C", pack="it_service")
            d_pub = await add_doc(owner, "GQ-D", "D")
            b_fin = await add_version(owner, "GQ-B")
            c_arch_b = await add_doc(owner, "GQ-CB", "C")
            b_version = await add_version(owner, "GQ-CB", version="v0.9", status="archived", current=False,
                                          raw=head("B", "FIN"))
            a_hr = await add_version(owner, "GQ-A", level="A", dept="HR")
            off = await add_doc(owner, "GQ-OFF", "C", pack="ecommerce")

            async def candidate(key, cited, at, **kw):
                feedback_id = await add_feedback(owner, key, [c[0] for c in cited], [c[1] for c in cited], **kw)
                if at is not None:
                    await owner.execute("UPDATE answer_feedback SET is_golden_candidate=true, golden_candidate_at=$2"
                                        " WHERE feedback_id=$1", UUID(feedback_id), at)
                return feedback_id

            first = await candidate(501, [c_cur, d_pub, c_cur], datetime(2026, 11, 30, 15, 30, tzinfo=UTC))  # KST 12-01 00:30
            liked = await candidate(502, [d_pub], datetime(2026, 12, 2, 1, tzinfo=UTC), kind="like", dept="FIN",
                                    pack="it_service")
            for key, cited in ((503, [c_cur, b_fin]), (504, [b_version]), (505, [off]), (506, []), (507, [a_hr]),
                               (508, [c_arch_b, d_pub])):
                await candidate(key, cited, datetime(2026, 12, 1, 3, tzinfo=UTC))
            await candidate(509, [d_pub], None)  # 후보 아님
            await candidate(510, [d_pub], datetime(2026, 12, 1, 3, tzinfo=UTC), created=datetime(2025, 12, 1, tzinfo=UTC))
            others = "SELECT count(*) FROM auth_audit_log WHERE action NOT IN ('golden_export', 'doc_view')"
            audits = await owner.fetchval(others)
            api = Api(pool)
            async with http(api.app) as client:
                async def cases(**params):
                    response = await client.get(EXPORT, params=params)
                    assert response.status_code == 200, response.text
                    assert response.headers["Cache-Control"] == "private, no-store"
                    return response.json()["cases"]

                exported = await cases()
                assert [c["id"] for c in exported] == [f"GQA-FB-{first}", f"GQA-FB-{feedback_of(508)}", f"GQA-FB-{liked}"]
                assert exported[0] == {
                    "id": f"GQA-FB-{first}", "category": None, "mode": "qa", "actor_dept": "HR", "pack": "base",
                    "query": "synthetic question", "expected_doc_ids": ["GQ-C", "GQ-D"], "expected_behavior": None,
                    "expected_answer_points": [], "source_feedback_id": first}
                assert exported[2]["expected_behavior"] == "answer_with_citation" and exported[2]["pack"] == "it_service"
                assert [c["id"] for c in await cases(**{"from": "2026-12-01", "to": "2026-12-01"})] == [
                    f"GQA-FB-{first}", f"GQA-FB-{feedback_of(508)}"]  # KST 날짜, 양끝 포함
                assert [c["source_feedback_id"] for c in await cases(**{"from": "2026-12-02"})] == [liked]
                assert [c["source_feedback_id"] for c in await cases(to="2026-11-30")] == []

                response = await client.get(EXPORT, params={"format": "csv", "from": "2026-12-01"})
                assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
                assert response.headers["Content-Disposition"] == 'attachment; filename="golden_candidates_2026-12-01_all.csv"'
                assert response.content.startswith(b"\xef\xbb\xbf")
                table = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
                as_csv = [{**row, "expected_doc_ids": row["expected_doc_ids"].split("|")} for row in table]
                assert as_csv == [{**case, "category": "", "expected_behavior": case["expected_behavior"] or "",
                                   "expected_answer_points": ""} for case in exported]
                empty = await client.get(EXPORT, params={"format": "csv", "to": "2026-11-30"})
                assert empty.content.decode("utf-8-sig").splitlines() == [",".join(exported[0])]

                # 후보를 풀었다 다시 표시해도 같은 문항 ID(표시 순서만 바뀜)
                for flag in (False, True):
                    assert (await client.patch(BASE + first, json={"is_golden_candidate": flag})).status_code == 200
                assert [c["id"] for c in await cases()] == [
                    f"GQA-FB-{feedback_of(508)}", f"GQA-FB-{liked}", f"GQA-FB-{first}"]
                assert await owner.fetchval(others) == audits  # 후보 표시는 감사 없음
                # 내보내기 한 번 = golden_export 한 줄(조건만: 기간 · 형식 · 등급 설정 값 · trace_id, 결과 행 · 질문 없음)
                rows = await owner.fetch(GOLDEN_AUDITS)
                cond = [(None, None, "json"), ("2026-12-01", "2026-12-01", "json"), ("2026-12-02", None, "json"),
                        (None, "2026-11-30", "json"), ("2026-12-01", None, "csv"), (None, "2026-11-30", "csv"), (None, None, "json")]
                assert [(r["actor_user_id"], json.loads(r["d"])) for r in rows] == [
                    (FIN, {"from": f, "to": t, "format": fmt, "levels": ["C", "D"]}) for f, t, fmt in cond]
                assert all(r["t"] for r in rows) and len({r["t"] for r in rows}) == len(rows)

                # 범위는 신고 검수 설정 · 역할 · 부서와 상관없이 전사(계획 1.2): 검수를 끄거나 ADMIN 을 own_dept 로 둬도,
                # export_golden 을 받은 EMPLOYEE(주 부서 없음 포함)도 기본값 ADMIN 과 같은 결과(소관은 모두 FIN, 요청자는 HR · 없음)
                baseline = await cases()
                for rows, role, dept in (([], "ADMIN", "HR"), ([("ADMIN", "own_dept", ["review_feedback"])], "ADMIN", "HR"),
                                           ([], "ADMIN", None), ([], "EMPLOYEE", "HR"), ([], "EMPLOYEE", None)):
                    api.app.state.settings_snapshot = settings_snapshot(
                        feature_permissions=feature_rules(*rows, ({"roles": ["ADMIN", "EMPLOYEE"]}, "all", ["export_golden"])))
                    api.ctx = user(role=role, dept=dept)
                    assert await cases() == baseline, (rows, role, dept)
                del api.app.state.settings_snapshot
                api.ctx = user(role="ADMIN")

                bad = await client.get(EXPORT, params={"from": "2026-12-02", "to": "2026-12-01"})
                assert (bad.status_code, bad.json()["error"]["field"]) == (422, "to")
                api.ctx = user()
                assert (await client.get(EXPORT)).json()["error"]["code"] == "ROLE_REQUIRED"
                assert len(await owner.fetch(GOLDEN_AUDITS)) == len(cond) + 6  # 422 · 403 은 감사 없음

                # 질문의 개인정보는 설정 `questions` 와 상관없이 늘 가려서 내고, 회사가 더한 직함도 씀. DB 의 글은 그대로
                told = "900101-1234567 · 010-1234-5678, 탁봄 매니저 연봉 5,200만 원이 맞나요?"
                await owner.execute("UPDATE answer_feedback SET query_text = $2 WHERE feedback_id = $1", UUID(first), told)
                api.ctx = user(role="ADMIN")
                for changes, pay in (({}, "5,200만 원"), ({"questions": "mask"}, "5,200만 원"), ({"person_titles": ["매니저"]}, "●●●●●● ●")):
                    api.app.state.settings_snapshot = settings_snapshot(input_pii_policy=parse_setting("input_pii_policy", changes))
                    text = (await client.get(EXPORT, params={"format": "csv"})).content.decode("utf-8-sig")
                    for out in (await cases(), list(csv.DictReader(io.StringIO(text)))):
                        assert {c["source_feedback_id"]: c["query"] for c in out}[first] == f"●●●●●●-●●●●●●● · ●●●-●●●●-●●●●, 탁봄 매니저 연봉 {pay}이 맞나요?"
                assert await owner.fetchval("SELECT query_text FROM answer_feedback WHERE feedback_id = $1", UUID(first)) == told

    asyncio.run(run())


def test_golden_export_stops_with_503_before_the_audit_increment(clock, caplog):
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            await _restore_guard_without_increment(db.owner)  # 20261220_02 전 가드: golden_export 를 모름
            async with http(Api(pool).app) as client:
                with caplog.at_level(logging.ERROR):
                    for fmt in ("json", "csv"):
                        r = await client.get(EXPORT, params={"format": fmt})
                        assert (r.status_code, r.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE"), r.text
                        assert "cases" not in r.json() and "text/csv" not in r.headers["content-type"]
            assert await db.owner.fetchval("SELECT count(*) FROM auth_audit_log") == 0
            assert [r.action for r in caplog.records if getattr(r, "event", None) == "db.privilege_missing"] == [
                "golden_export", "golden_export"]

    asyncio.run(run())


MANAGERS = ("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at)"
            " SELECT u, 'moved-' || right(u::text, 4), 'synthetic', 'HR', 'HR', 'dept_manager', 'active', now() FROM unnest($1::uuid[]) AS u ON CONFLICT DO NOTHING")


async def received(conn, uid, docs) -> str:
    """그 사람이 받은 답변의 기록. `docs` 는 화면에 보인 (조각 번호, 판 번호, 답한 때의 등급)."""
    trace_id = f"qa-{uuid4().hex}"
    detail = {"trace_id": trace_id, "answered_at": "2026-12-27T10:00:00.000+09:00", "result": "answered", "llm": "local", "docs": [{"doc_id": chunk_id.split("::")[0], "version_id": str(version_id), "security_level": level, "shown": True, "sent": True}
                                             for chunk_id, version_id, level in docs]}
    await conn.execute("INSERT INTO auth_audit_log (action, actor_user_id, detail_json) VALUES ('qa_answer', $1, $2::jsonb)", uid, json.dumps(detail))
    return trace_id


def test_a_report_after_moving_to_another_department(clock):
    """답을 받은 뒤 부서를 옮겨 근거를 못 읽게 된 사람의 신고. 검수자마다 자기 권한으로 판정: B급은 인용만, A급은 답변까지 가림(22차 37 · 65줄)."""
    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner, api = db.owner, Api(pool)
            b_fin, a_fin = await add_version(owner, "MV-B"), await add_version(owner, "MV-A", level="A")
            b_old = await add_version(owner, "MV-B", version="v0.9", status="archived", current=False, raw=head("B", "FIN"))
            open_doc = await add_doc(owner, "MV-C", "C")
            old = await add_version(owner, "MV-C", version="v0.9", status="archived", current=False, raw=head("C", "ALL_EMP"))
            hr_doc = await add_version(owner, "MV-HR", dept="HR", raw=HEADER.replace("FIN", "HR"))
            hr_old = await add_version(owner, "MV-HR", dept="HR", version="v0.9", status="archived", current=False, raw=head("B", "HR"))
            admin, fin, hr = user(uid=HR, role="ADMIN", dept="HR"), user(), user(uid=HR, dept="HR")
            await owner.execute(MANAGERS, [HR, FIN])
            async with http(api.app) as client:
                async def seen(who, cited, shown=()) -> tuple:
                    """`shown` 이 보인 답변을 신고하고 `who` 로 엶: (답변, 볼 수 있는 인용, 못 보는 인용의 소관 부서, 목록에 뜨는지, 남은 거부)."""
                    api.ctx = user(uid=HR, role="EMPLOYEE", dept="HR")  # 재무에서 인사로 옮긴 사람
                    body = {"feedback_type": "error_report", "question": "질문", "answer": "답변 글", "cited_chunk_ids": cited}
                    if shown:
                        body["answer_trace_id"] = await received(owner, HR, shown)
                    sent = await client.post("/api/v1/feedback", json=body)
                    assert sent.status_code == 201 and sent.json()["warnings"] == [], sent.text
                    await owner.execute("UPDATE answer_feedback SET created_at = $2 WHERE feedback_id = $1", UUID(sent.json()["feedback_id"]), STAMP)
                    before = Counter(r["reason"] for r in await owner.fetch(DENIALS))
                    api.ctx = who
                    listed = [f["feedback_id"] for f in (await client.get("/admin/v1/feedback")).json()["feedback"]]
                    got = await client.get(BASE + sent.json()["feedback_id"])
                    if got.status_code == 404:
                        return "없음", sent.json()["feedback_id"] in listed
                    body = got.json()
                    await later.drain()
                    denied = list((Counter(r["reason"] for r in await owner.fetch(DENIALS)) - before).elements())
                    return (body["answer"], [e["visible"] for e in body["evidence"]], [e.get("dept_owner") for e in body["evidence"] if not e["visible"]],
                            sent.json()["feedback_id"] in listed, denied)

                b, a = [(*b_fin, "B")], [(*a_fin, "A")]
                assert await seen(admin, [b_fin[0]], b) == ("답변 글", [False], ["FIN"], True, ["dept_forbidden"])  # HR ADMIN 도 FIN B급 인용은 가림, 답변은 B급 유지(결정 19)
                assert await seen(fin, [b_fin[0]], b) == ("답변 글", [True], [], True, [])  # 소관 부서의 신고로 뜸
                assert await seen(hr, [b_fin[0]], b) == ("없음", False)
                assert await seen(hr, [hr_doc[0], b_fin[0]], b) == ("답변 글", [True, False], ["FIN"], True, ["dept_forbidden"])
                assert await seen(admin, [a_fin[0]], a) == (None, [False], [None], True, ["grade_a_denied"])
                assert (await seen(fin, [a_fin[0]], a))[:2] == ("답변 글", [True])
                assert await seen(admin, [b_old[0]], [(*b_old, "B")]) == ("답변 글", [False], ["FIN"], True, ["dept_forbidden"])  # FIN B급 지난 판도 가림
                assert await seen(admin, [b_old[0]], b) == (None, [], [], True, ["dept_forbidden"])  # 답변이 보인 판과 다른 판을 적음
                assert await seen(admin, [hr_old[0]], [(*hr_doc, "B")]) == ("답변 글", [True], [], True, [])  # 답변이 보인 판이 빠졌지만 검수자는 읽을 수 있음
                assert await seen(admin, [hr_doc[0]], [(*hr_doc, "B"), *b]) == ("답변 글", [True], [], True, ["dept_forbidden"])
                assert await seen(hr, [hr_doc[0]], [(*hr_doc, "B"), *b]) == ("답변 글", [True], [], True, ["dept_forbidden"])  # 빠진 B급은 응답에 없고 감사에만
                assert await seen(admin, [hr_doc[0]], [(*hr_doc, "B"), *a]) == (None, [True], [], True, ["grade_a_denied"])
                assert await seen(admin, [hr_old[0]]) == ("답변 글", [True], [], True, [])
                assert await seen(admin, [b_fin[0]]) == (None, [], [], True, [])  # 이어진 답변이 없음: 받은 적이 있는지 모름
                assert await seen(admin, [open_doc[0]]) == ("답변 글", [True], [], True, [])
                assert await seen(admin, [old[0]]) == ("답변 글", [True], [], True, [])  # 답을 받은 뒤 개정된 문서
                assert await seen(admin, [open_doc[0], "MV-C::v9.9::c001"]) == (None, [True], [], True, [])  # 그런 판이 없음: 확인 못 한 근거

    asyncio.run(run())


def test_guessed_numbers_look_the_same_whether_or_not_the_document_exists(clock, monkeypatch):
    """신고한 사람이 검수도 하는 부서 관리자. 짐작한 번호로 못 보는 문서의 번호 · 판 · 등급 · 소관 부서를 알아낼 수 없음(서비스 기획서 v2.0 46 · 47줄)."""
    LINES, asked = "SELECT count(*) FROM auth_audit_log", []
    for name in ("fetch", "fetchrow", "fetchval", "execute"):
        def counting(conn, sql, *args, real=getattr(asyncpg.pool.PoolConnectionProxy, name), **kwargs):
            asked.append(sql)
            return real(conn, sql, *args, **kwargs)
        monkeypatch.setattr(asyncpg.pool.PoolConnectionProxy, name, counting)

    async def run():
        async with isolated_db() as db, role_pool(db, "rag_app") as pool:
            owner, api = db.owner, Api(pool)
            await owner.execute(MANAGERS, [HR])
            mine = await add_version(owner, "GS-HR", dept="HR", raw=HEADER.replace("FIN", "HR"))
            await add_version(owner, "GS-A", level="A")
            await add_version(owner, "GS-B")
            await add_version(owner, "GS-B", version="v0.9", status="archived", current=False)
            await add_version(owner, "GS-CLOSED", current=False)
            await add_version(owner, "GS-HR", dept="HR", version="v0.9", status="archived", current=False, raw=head("A", "FIN"))
            await add_version(owner, "GS-HR", dept="HR", version="v0.8", status="archived", current=False, raw="no header")
            await add_version(owner, "GS-HR", dept="HR", version="v2.0", status="pending_review", current=False, raw=HEADER.replace("FIN", "HR"))
            await add_version(owner, "GS-OWNED", dept="HR")  # 소관이지만 열람 부서가 아닌 문서
            await owner.execute("UPDATE document SET allowed_depts = '{FIN}' WHERE doc_id = 'GS-OWNED'")
            guesses = ["GS-NONE::v1.0::c001", "GS-A::v1.0::c001", "GS-A::v7.7::c001", "GS-B::v1.0::c001", "GS-B::v0.9::c001", "GS-B::v7.7::c001", "GS-CLOSED::v1.0::c001",
                       "GS-HR::v0.9::c001", "GS-HR::v0.8::c001", "GS-HR::v2.0::c001", "GS-HR::v7.7::c001", "GS-OWNED::v1.0::c001"]
            api.ctx = user(uid=HR, dept="HR")
            other = await received(owner, FIN, [("GS-A::v1.0::c001", uuid4(), "A")])  # 남이 받은 답변의 번호
            own = await received(owner, HR, [(*mine, "B")])
            seen = {}
            async with http(api.app) as client:
                for linked in (None, own, other):
                    for guess in guesses:
                        before = await owner.fetchval(LINES)
                        asked.clear()
                        body = {"feedback_type": "error_report", "question": "질문", "answer": "답변 글", "cited_chunk_ids": [mine[0], guess, guess], "answer_trace_id": linked}
                        sent = await client.post("/api/v1/feedback", json=body)
                        queries, feedback_id = tuple(asked), sent.json()["feedback_id"]
                        await owner.execute("UPDATE answer_feedback SET created_at = $2 WHERE feedback_id = $1", UUID(feedback_id), STAMP)
                        replies = [sent, await client.get(BASE + feedback_id), await client.get("/admin/v1/feedback")]
                        await later.drain()
                        written = await owner.fetchval(LINES) - before
                        await owner.execute("DELETE FROM answer_feedback WHERE feedback_id = $1", UUID(feedback_id))
                        texts = [r.text.replace(feedback_id, "ID").replace(r.json()["trace_id"], "TRACE") for r in replies]
                        assert [r.status_code for r in replies] == [201, 200, 200] and mine[0] in texts[1] and mine[0] in texts[2]
                        seen[linked, guess] = (texts, queries, written)
                    assert [guess for guess in guesses if seen[linked, guess] != seen[linked, guesses[0]]] == [], linked
                only = [(await client.post("/api/v1/feedback", json={"feedback_type": "like", "question": "질문", "cited_chunk_ids": [guess]})).json()["feedback_id"] for guess in guesses]
                assert {(await client.get(BASE + feedback_id)).status_code for feedback_id in only} == {404}  # 소관 문서의 신고로도 뜨지 않음

    asyncio.run(run())
