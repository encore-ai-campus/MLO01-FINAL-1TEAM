"""규칙 조립 2a: 문서 관리의 권한을 규칙 하나로 모은 뒤에도, 회사가 아무것도 바꾸지 않았으면 응답 · SQL 글과 인자 · 감사가 모으기 전(`ba0a6aae`)과 같은지.

사람 × 문서 × 요청마다 앱 전체를 실제 `rag_app` 계정으로 부르고 되돌린다. 고정 파일에는 상태 코드 · 오류 코드 · 감사의 까닭과, 응답 · SQL · 감사 전체의 지문이 있다.
다르면 `DUMP_RULES=<파일>` 로 두 코드에서 전체를 떠 견준다. 고정 파일은 모으기 전 코드에서 `WRITE_RULES=1` 로 떴다.
그 뒤 원문에 맞춰 바꾼 줄만 다시 떴다: 사원이 자기 부서 A급을 검수하던 16줄(서비스 기획서 v2.0 46줄), 부서 관리자와 지정 검수자가 열람 부서에 없는
문서를 관리하고 검수하던 20줄과 부서 관리자의 목록 SQL(19차 39줄), 부서 관리자의 존재 공개(22차 78줄), 볼 수 없는 문서를 번호로 연 96줄의 감사와 번호로 읽는 SQL 글(서비스 기획서 v2.0 46줄, 응답은 그대로),
반려 · 내리기 · 확인이 할 일을 닫고 검수 표시를 다시 세는 SQL 글(경계 계약 4.16, 서비스 기획서 v2.0 137줄. 응답 · 감사는 그대로),
판을 읽는 SQL 글에 접수(`source_intake_id`)가 더해진 것(서비스 기획서 v2.0 55줄. 회사가 올린 문서로 넣어 응답 · 감사는 그대로),
문서 상세 26줄에 감사의 분기를 읽는 SQL 하나가 더해진 것(떼어 낸 분기의 반려를 밀려난 것과 가름. 응답 · 감사는 그대로),
문서를 읽는 SQL 글 562줄에 대체 문서 칸이 더해지고 그 가운데 상세 33줄의 응답에 `replaced_by_doc_id: null` 이 더해진 것(상태 코드 · 감사는 그대로),
변경점 13줄에 충돌 후보를 읽는 SQL 하나, 등급 · 부서 · 소관을 바꾸는 줄에 등록된 충돌 쌍을 읽는 SQL 하나가 더해진 것(사용자 12-28. 응답의 다른 칸 · 감사는 그대로),
반려 · 내리기 · 확인 37줄에서 할 일에 까닭을 적던 칸이 빠진 것(까닭은 감사에만. 응답 · 감사는 그대로),
변경점 13줄의 할 일을 읽는 SQL 에 종류와 까닭의 칸이 더해지고, 등급 · 소관을 바꾸거나 되돌리는 20줄에서 새로 더하는 부서가 없으면 켜진 부서를 묻지 않게 된 것(서비스 기획서 v2.0 136줄. 응답 · 감사는 그대로),
판을 읽는 446줄의 SQL 글에 접수의 길(`via`)이 더해진 것(이관한 판의 승인. 응답 · 감사는 그대로),
변경점 13줄에 걸린 개인정보의 자리를 읽는 SQL 하나가 더해진 것(사용자 12-29. 응답의 다른 칸 · 감사는 그대로).
"""
import asyncio
import hashlib
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path

import asyncpg
from fastapi import Request
from integration_common import apply_increment
from test_api_documents_admin import ADMIN_UID, DOCS, EMP_UID, _ctx, _header, _make_app, _seed_users, mark_uploaded
from test_api_rate_limits import FIN, HR, http, isolated_db

from rag_api.audit import later
from rag_shared.auth_context import get_auth_context
from rag_shared.current_version import KST, today_kst
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions
from rag_shared.review_tasks import DocTask, open_task

FIXTURE = Path(__file__).parents[1] / "fixtures" / "document_rules_before.json"
PICKED = uuid.UUID(int=2097)  # 지정 검수자
KINDS = ["official_policy", "ojt_guide", "standard_template", "benchmark_reference"]
PEOPLE = {
    "admin": _ctx(ADMIN_UID, "ADMIN", "COMMON"), "admin_hr": _ctx(ADMIN_UID, "ADMIN", "HR"), "fin": _ctx(FIN, "DEPT_MANAGER", "FIN"),
    "hr": _ctx(HR, "DEPT_MANAGER", "HR"), "hr_extra_fin": _ctx(HR, "DEPT_MANAGER", "HR", extra=("FIN",)), "no_dept": _ctx(HR, "DEPT_MANAGER", None),
    "emp": _ctx(EMP_UID, "EMPLOYEE", "FIN"), "newhire": _ctx(EMP_UID, "NEW_HIRE", "HR"),
}
PICKED_PEOPLE = {"picked": _ctx(PICKED, "EMPLOYEE", "HR"), "picked_mgr": _ctx(PICKED, "DEPT_MANAGER", "HR"), "opened": _ctx(EMP_UID, "EMPLOYEE", "FIN")}
# (문서, 소관, 종류, 등급, 열람 부서, 판들). 판 = (번호, 상태, 머리말 등급, 머리말 부서, 올린 사람)
DOCUMENTS = [
    ("R-C", "FIN", "official_policy", "C", ["ALL_EMP"], [("v1.0", "archived", "C", ["ALL_EMP"], None), ("v1.1", "active", "C", ["ALL_EMP"], None), ("v1.2", "pending_review", "C", ["ALL_EMP"], EMP_UID)]),
    ("R-SELF", "FIN", "ojt_guide", "B", ["FIN"], [("v1.0", "pending_review", "B", ["FIN"], FIN)]),
    ("R-A-IN", "FIN", "official_policy", "A", ["FIN"], [("v1.0", "archived", "A", ["FIN"], None), ("v1.1", "active", "A", ["FIN"], None), ("v1.2", "pending_review", "A", ["FIN"], None)]),
    ("R-A-OUT", "FIN", "ojt_guide", "A", ["HR"], [("v1.0", "archived", "A", ["HR"], None), ("v1.1", "active", "A", ["HR"], None), ("v1.2", "pending_review", "A", ["HR"], None)]),
    ("R-B", "HR", "ojt_guide", "B", ["HR", "FIN"], [("v1.0", "archived", "A", ["HR"], None), ("v1.1", "active", "B", ["HR", "FIN"], None)]),
    ("R-DRAFT", "FIN", "official_policy", "B", ["FIN"], [("v1.0", "rejected", "B", ["FIN"], None)]),
    ("R-CLOSED", "HR", "official_policy", "B", ["HR"], [("v1.0", "archived", "B", ["HR"], None)]),
    ("R-BROKEN", "HR", "ojt_guide", "C", ["ALL_EMP"], [("v1.0", "pending_review", None, None, EMP_UID)]),
]
VERSIONS = {(doc, v[0]): uuid.uuid5(uuid.NAMESPACE_OID, f"{doc}/{v[0]}") for doc, *_, versions in DOCUMENTS for v in versions}
LOGS = {name: uuid.uuid5(uuid.NAMESPACE_OID, name) for name in ("log-acl", "log-owner", "log-notice", "log-other")}
JOBS = {name: uuid.uuid5(uuid.NAMESPACE_OID, name) for name in ("job-approve", "job-rollback", "job-done")}
NAMES = {str(v): f"<{'/'.join(k) if isinstance(k, tuple) else k}>" for k, v in (*VERSIONS.items(), *LOGS.items(), *JOBS.items())}
UUIDS = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def policy(picked: bool) -> UploadReviewPermissions:
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    if picked:
        raw["review"]["roles"]["EMPLOYEE"] = {"scope": "own_dept", "doc_types": KINDS, "can_approve": True, "can_reject": False}
        raw["review"]["designated_reviewers"] = [{"user_id": str(PICKED), "dept_codes": ["*"], "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": True}]
    return read_old(raw)


class Recorder:
    """연결 하나를 바깥 트랜잭션 안에서 돌려 쓰고 SQL 글과 인자를 적음. 요청의 트랜잭션은 저장점이 됨."""
    def __init__(self, conn):
        self.conn, self.calls, self.lock = conn, [], asyncio.Lock()

    def transaction(self, **_):
        return self.conn.transaction()

    def __getattr__(self, name):
        def run(sql, *args, **kw):
            self.calls.append([" ".join(sql.split()), args])
            return getattr(self.conn, name)(sql, *args, **kw)
        return run

    @asynccontextmanager
    async def acquire(self):
        async with self.lock:  # 응답 뒤의 감사는 요청이 연결을 놓은 다음
            yield self


async def seed(o):
    await _seed_users(o)
    await o.executemany("INSERT INTO user_account (user_id, login_id, name, requested_dept_code, dept_code, role, status, approved_at)"
                        " VALUES ($1, $2, $2, 'FIN', 'FIN', 'employee', 'active', NOW())", [(EMP_UID, "rules-emp"), (PICKED, "rules-picked")])
    created = datetime.combine(today_kst() - timedelta(days=30), time(9), KST)
    for doc, owner, kind, level, depts, versions in DOCUMENTS:
        waits = versions[-1][1] == "pending_review"
        await o.execute("INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, security_level, allowed_depts,"
                        " is_discoverable, is_admin_review_needed, review_reason) VALUES ($1, $2, $3, 1, 'it_service', $4, $5, $6, $7, $8, $9)",
                        doc, f"{doc} 문서", kind, owner, level, depts, doc == "R-B", waits, "manual_review" if waits else None)
        for n, (tag, status, head_level, head_depts, by) in enumerate(versions):
            head = "깨진 머리말\n" if head_level is None else _header(doc, dept=owner, allowed=head_depts, level=head_level, review_reason="manual_review" if status == "pending_review" else None)
            head = head.replace("---\n", f"---\ntitle: {doc} 문서\ndoc_type: {kind}\n", 1)
            await o.execute("INSERT INTO document_version (version_id, doc_id, doc_version, raw_markdown, content_hash, version_status, effective_from, effective_to,"
                            " created_at, uploaded_by, source_format) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)", VERSIONS[doc, tag], doc, tag,
                            f"{head}# 본문\n{tag} 내용\n", hashlib.sha256(tag.encode()).hexdigest(), status, date(2026, 1, 1),
                            today_kst() - timedelta(days=1) if status == "archived" else None, created + timedelta(hours=n), by, "pdf" if status in ("pending_review", "rejected") else "md")
            if status == "pending_review":
                await open_task(o, DocTask("doc_classify", doc, VERSIONS[doc, tag]), owner, "manual_review")
            await mark_uploaded(o, VERSIONS[doc, tag])
            if status == "active":
                await o.execute("UPDATE document SET current_version_id = $2 WHERE doc_id = $1", doc, VERSIONS[doc, tag])

    async def log(log_id, action, at=1, **detail):
        await o.execute("INSERT INTO auth_audit_log (log_id, action, actor_user_id, detail_json, created_at) VALUES ($1, $2, $3, $4::jsonb, $5)",
                        log_id, action, ADMIN_UID, json.dumps(detail, ensure_ascii=False), created + timedelta(days=at))
    await log(uuid.uuid4(), "doc_reject", doc_id="R-DRAFT", version_id=str(VERSIONS["R-DRAFT", "v1.0"]), reason="기한이 틀림")
    await log(LOGS["log-acl"], "doc_acl_update", doc_id="R-C", before={"security_level": "B", "allowed_depts": ["FIN"]}, after={"security_level": "C", "allowed_depts": ["ALL_EMP"]})
    await log(LOGS["log-owner"], "doc_acl_update", doc_id="R-C", before={"dept_owner": "HR"}, after={"dept_owner": "FIN"})
    await log(LOGS["log-notice"], "doc_acl_update", doc_id="R-B", before={"is_discoverable": False}, after={"is_discoverable": True})
    before = {"security_level": "C", "allowed_depts": ["ALL_EMP"], "is_discoverable": False}
    for name, kind, doc, tag in (("job-approve", "approve", "R-C", "v1.2"), ("job-rollback", "rollback", "R-A-OUT", "v1.0"), ("job-done", "rollback", "R-B", "v1.0")):
        await log(uuid.uuid4(), f"doc_{kind}", 2, doc_id=doc, version_id=str(VERSIONS[doc, tag]), job_id=str(JOBS[name]), before=before, after=None)
        if name == "job-done":
            await o.execute("INSERT INTO pipeline_job_result (job_id, job_type, doc_lineage_key, outcome, version_id, finished_at) VALUES ($1, 'restore', $2, 'done', $3, $4)",
                            JOBS[name], doc, VERSIONS[doc, tag], created + timedelta(days=2))
        else:
            await o.execute("INSERT INTO pipeline_job (job_id, job_type, job_status, doc_lineage_key, doc_id, target_version_id, created_at) VALUES ($1, 'restore', 'pending', $2, $2, $3, $4)",
                            JOBS[name], doc, VERSIONS[doc, tag], created + timedelta(days=2))


def requests():
    """이름 → (방법, 경로, 물음 · 본문)."""
    for view in ("all", "review", "draft", "expiring", "unverified"):
        yield f"목록 {view}", "GET", "", {"params": {"view": view}}
    yield "목록 all HR", "GET", "", {"params": {"dept_owner": "HR"}}
    yield "목록 review HR", "GET", "", {"params": {"view": "review", "dept_owner": "HR"}}
    for name, job in JOBS.items():
        yield f"복원 결과 {name}", "GET", f"/restore-jobs/{job}", {}
    why = {"json": {"reason": "규칙 시험"}}
    for doc, *_, versions in DOCUMENTS:
        last, first = VERSIONS[doc, versions[-1][0]], VERSIONS[doc, versions[0][0]]
        now = next((VERSIONS[doc, v[0]] for v in versions if v[1] == "active"), last)
        yield f"{doc} 상세", "GET", f"/{doc}", {}
        yield f"{doc} 변경점", "GET", f"/{doc}/versions/{last}/diff", {}
        yield f"{doc} 바뀐 글", "GET", f"/{doc}/versions/{last}/markdown", {}
        yield f"{doc} 승인", "POST", f"/{doc}/versions/{last}/approve", why
        yield f"{doc} 반려", "POST", f"/{doc}/versions/{last}/reject", why
        for name, path in (("버림", "abandon"), ("내리기", "unpublish"), ("종료", "expire"), ("확인", "verify")):
            yield f"{doc} {name}", "POST", f"/{doc}/{path}", {} if path == "verify" else why
        yield f"{doc} 연장", "POST", f"/{doc}/extend", {"json": {"effective_to": "2099-12-31"}}
        yield f"{doc} 되돌리기", "POST", f"/{doc}/rollback", {"json": {"current_version_id": str(now), "reason": "규칙 시험"}}
        yield f"{doc} 되살리기", "POST", f"/{doc}/reactivate", {"json": {"version_id": str(first), "effective_to": None, "reason": "규칙 시험"}}
        yield f"{doc} 등급", "PATCH", f"/{doc}/acl", {"json": {"security_level": "B", "allowed_depts": ["HR"], "reason": "규칙 시험"}}
        yield f"{doc} A급으로", "PATCH", f"/{doc}/acl", {"json": {"security_level": "A", "allowed_depts": ["HR"], "reason": "규칙 시험"}}
        yield f"{doc} 소관", "PATCH", f"/{doc}/acl", {"json": {"dept_owner": "HR", "reason": "규칙 시험"}}
        yield f"{doc} 존재 공개", "PUT", f"/{doc}/discoverable", {"json": {"is_discoverable": True}}
    for name, doc in (("log-acl", "R-C"), ("log-owner", "R-C"), ("log-notice", "R-B"), ("log-other", "R-C"), ("log-acl", "R-B")):
        yield f"{doc} 열람 값 되돌리기 {name}", "POST", f"/{doc}/acl/rollback", {"json": {"log_id": str(LOGS[name]), "reason": "규칙 시험"}}
    yield "R-C 없는 판 승인", "POST", f"/R-C/versions/{uuid.UUID(int=5)}/approve", why
    yield "R-A-OUT 없는 판 변경점", "GET", f"/R-A-OUT/versions/{uuid.UUID(int=5)}/diff", {}
    yield "R-A-OUT 게시된 판 승인", "POST", f"/R-A-OUT/versions/{VERSIONS['R-A-OUT', 'v1.1']}/approve", why
    yield "없는 문서 상세", "GET", "/R-NONE", {}
    yield "없는 문서 내리기", "POST", "/R-NONE/unpublish", why


def plain(value):
    """실행마다 달라지는 것(새 ID · 시각 · 오늘을 기준으로 한 날짜)과, 고정 파일을 뜬 뒤에 열람 기록에 더한 `other_dept` 를 지움(감사의 상세와 그것을 넣는 SQL 의 인자)."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k != "other_dept"}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (datetime, date)):
        value = value.isoformat()
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = UUIDS.sub(lambda m: NAMES.get(m[0], "<id>"), re.sub(r'"other_dept": (true|false|null), ', "", str(value)))
    text = re.sub(r"\b[a-z]{1,8}-[0-9a-f]{32}\b", "<trace>", text)
    text = re.sub(r"20\d\d-\d\d-\d\d[T ]\d\d:\d\d[\d:.]*(?:[+-]\d\d:?\d\d|Z)?", "<time>", text)
    return re.sub(r"\b20\d\d-\d\d-\d\d\b", lambda m: m[0] if m[0] in ("2026-01-01", "2099-12-31") else "<today>" if m[0] == today_kst().isoformat() else "<day>", text)


def compared(calls: list) -> list:
    """바꾼 뒤 문서를 다시 읽는 둘(문서 · 모든 판)은 글을 견주지 않음: 권한은 이미 봤으므로 이제 문서 번호로만 읽음. 읽은 것은 응답이 견줌."""
    out, wrote = [], False
    for sql, args in calls:
        wrote = wrote or sql.startswith(("UPDATE", "INSERT"))
        again = wrote and next((name for start, name in (("SELECT (to_jsonb(d)", "문서"), ("SELECT v.version_id", "모든 판")) if sql.startswith(start)), None)
        out.append([f"<다시 읽기: {again}>", []] if again else [sql, args])
    return out


def old_keys(body, new=("allowed_actions", "conflicts", "conflicts_note", "is_coarse", "findings")):
    """모으기 전에는 없던 칸(`allowed_actions`, 변경점의 충돌 후보와 `is_coarse` · `findings`)을 뺀 응답."""
    if isinstance(body, dict):
        return {k: old_keys(v, new) for k, v in body.items() if k not in new}
    return [old_keys(v, new) for v in body] if isinstance(body, list) else body


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


async def ask(app, recorder, actor, method, path, kw) -> dict:
    tr = recorder.conn.transaction()
    await tr.start()
    try:
        recorder.calls = []
        async with http(app) as client:
            res = await client.request(method, DOCS + path, headers={"X-Actor": actor}, **kw)
        await later.drain()
        calls = compared(plain(recorder.calls))
        logs = await recorder.conn.fetch("SELECT action, actor_user_id::text AS actor, detail_json::text AS detail FROM auth_audit_log WHERE created_at = now() ORDER BY action, detail_json::text")
        body = plain(res.json()) if res.headers.get("content-type", "").startswith("application/json") else plain(res.text)
        return {"status": res.status_code, "body": body, "sql": calls, "audit": [[r["action"], r["actor"], plain(json.loads(r["detail"]))] for r in logs]}
    finally:
        await tr.rollback()


async def snapshot() -> dict[str, dict]:
    out = {}
    async with isolated_db() as db:
        await apply_increment(db.owner, "20261209_01_review_task_update_grant")
        await apply_increment(db.owner, "20261209_02_pipeline_job_result_select_grant")
        await seed(db.owner)
        conn = await asyncpg.connect(db.dsn("rag_app"), server_settings={"timezone": "Asia/Seoul"})
        try:
            for picked, people in ((False, PEOPLE), (True, PICKED_PEOPLE)):
                recorder = Recorder(conn)
                app = _make_app(recorder)
                app.state.upload_review_policy = policy(picked)

                app.dependency_overrides[get_auth_context] = sign_in(people)
                for actor in people:
                    for name, method, path, kw in requests():
                        out[f"{actor} · {name}"] = await ask(app, recorder, actor, method, path, kw)
                        if picked:  # 지정 검수자의 조건은 글이 달라짐(고르는 문서는 같음). 응답과 감사만 견줌
                            out[f"{actor} · {name}"]["sql"] = []
        finally:
            await conn.close()
    return out


def sign_in(people):
    async def auth(request: Request):
        return people[request.headers["x-actor"]]
    return auth


def short(seen: dict) -> list:
    """고정 파일의 한 줄: 상태 코드 · 오류 코드 · 감사(종류:길:까닭) · 응답 · SQL · 감사의 지문."""
    error = seen["body"].get("error") if isinstance(seen["body"], dict) else None
    code = "" if error is None else error["code"] + (f":{error['detail']['reason']}" if (error.get("detail") or {}).get("reason") else "")
    return [seen["status"], code, [":".join(filter(None, (a, d.get("via"), d.get("reason") if a == "acl_denied" else None))) for a, _, d in seen["audit"]],
            digest(old_keys(seen["body"])), digest(seen["sql"]), digest(seen["audit"])]


def test_everything_is_what_it_was_when_the_company_changed_nothing():
    now = asyncio.run(snapshot())
    if path := os.environ.get("DUMP_RULES"):
        Path(path).write_text(json.dumps(now, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = {name: short(seen) for name, seen in now.items()}
    if os.environ.get("WRITE_RULES"):
        FIXTURE.write_text("{\n" + ",\n".join(f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}" for k, v in lines.items()) + "\n}\n", encoding="utf-8")
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))
    changed = {name: (before.get(name), line) for name, line in lines.items() if before.get(name) != line}
    assert not changed and set(before) == set(lines), f"{len(changed)}건: {list(changed.items())[:5]}"
