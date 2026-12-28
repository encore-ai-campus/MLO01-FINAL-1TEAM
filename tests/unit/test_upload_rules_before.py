"""규칙 조립 2b: 올리기와 검수의 권한을 규칙 하나로 모은 뒤에도, 접수의 답과 화면에 알려 주는 값이 모으기 전(`fa04b9ee`)과 같은지.

사람 × 요청마다 접수 앱을 부른다(DB 없이). 옛 기본값을 저장해 둔 회사와, 회사가 옛 설정에서 바로 게시 · 검수자를 바꿔 둔 설정에서 본다.
고정 파일의 한 줄: 상태, 오류 코드, 오류 글, 감사의 까닭, 접수에 적은 것(검수로 보낼지 · 열람 범위) · 응답 · 감사 전체의 지문. 모으기 전 코드에서 `WRITE_RULES=1` 로 떴다.
사원 · 신입이 자기 부서 A급에 올리는 28줄은 원문(서비스 기획서 v2.0 46줄)에 맞춰 없는 문서와 같은 답으로 바꿔 다시 떴다.
검수를 형식으로 나누지 않게 되어, 바로 게시가 켜진 역할의 PDF 49줄은 검수(또는 대기 판의 409)에서 바로 게시로 바꿔 다시 떴다.
부서 관리자의 화면 값에서는 존재 공개가 빠졌고(22차 78줄), 있는데 못 보는 문서의 감사는 `dept_forbidden` 이다(16차 93줄).
"""
import asyncio
import hashlib
import itertools
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import Request
from intake_fakes import MemoryIntake
from fakes import settings_snapshot
from storage_fakes import MemoryOriginalStore

from rag_api.main import create_app as create_api
from rag_pipeline.ingestion import DocInfo
from rag_pipeline.main import Config, create_app
from rag_shared.auth_context import AuthContext, get_auth_context
from old_workflow_policy import DEFAULT_WORKFLOW_POLICY, read_old
from rag_shared.policy_settings.upload_review_permissions import UploadReviewPermissions

FIXTURE = Path(__file__).parents[1] / "fixtures" / "upload_rules_before.json"
URL = "/admin/v1/ingestion/uploads"
PICKED = uuid.UUID(int=9)  # 지정 검수자
KINDS = ("official_policy", "ojt_guide", "standard_template", "benchmark_reference")


def person(role="ADMIN", dept="FIN", *, status="ACTIVE", extra=(), user_id=uuid.UUID(int=1)) -> AuthContext:
    return AuthContext(principal_type="user", user_id=user_id, status=status, dept_code=dept, role=role, extra_depts=list(extra),
                       active_pack="it_service", snapshot_at=datetime.now(UTC))


PEOPLE = {
    "admin": person(dept="COMMON"), "admin_fin": person(), "fin": person("DEPT_MANAGER"), "hr": person("DEPT_MANAGER", "HR"),
    "hr_extra_fin": person("DEPT_MANAGER", "HR", extra=["FIN"]), "no_dept": person("DEPT_MANAGER", None), "emp": person("EMPLOYEE"),
    "newhire": person("NEW_HIRE", "HR"), "picked": person("EMPLOYEE", "HR", user_id=PICKED), "pending": person("EMPLOYEE", status="PENDING"),
    "anonymous": AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime.now(UTC)),
}
# 문서 번호 → 소관, 열람 부서, 등급, 종류, 검수 대기 판이 있는지
DOCUMENTS = {
    "IT-FIN-001": DocInfo("FIN", ("ALL_EMP",), "C", "official_policy"), "IT-FIN-002": DocInfo("FIN", ("FIN",), "B", "ojt_guide", True),
    "IT-FIN-003": DocInfo("FIN", ("FIN",), "A", "ojt_guide"), "IT-FIN-004": DocInfo("FIN", ("HR",), "A", "official_policy"),
    "IT-FIN-005": DocInfo("FIN", ("PUBLIC",), "D", "ojt_guide"), "IT-FIN-006": DocInfo("FIN", ("ALL_EMP",), "C", "official_policy", True),
    "STD-FIN-007": DocInfo("FIN", ("FIN", "HR"), "B", "standard_template"),
    "IT-HR-001": DocInfo("HR", ("ALL_EMP",), "C", "ojt_guide"), "IT-HR-002": DocInfo("HR", ("HR",), "B", "official_policy"),
}
DEPTS_OF = {"A": ["FIN"], "B": ["FIN", "HR"], "C": ["ALL_EMP"], "D": ["PUBLIC"], None: ["FIN"]}


def company() -> UploadReviewPermissions:
    """회사가 저장해 둔 옛 설정: 서식 · OJT 는 바로 게시, 직원은 전 부서에 새 문서만, 신입은 C급 OJT 의 새 판만, 검수는 지정 검수자."""
    raw = DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")
    direct = {"auto_publish_doc_types": ["ojt_guide", "standard_template"], "auto_publish_security_levels": ["B", "C"]}
    raw["upload"] |= {"non_admin_own_dept_only": False, "block_overwrite_pending_review": False}
    raw["upload"]["roles"]["DEPT_MANAGER"] |= {**direct, "auto_publish_modes": ["new_version"]}
    raw["upload"]["roles"]["EMPLOYEE"] |= {**direct, "allowed_modes": ["new"], "auto_publish_modes": ["new"]}
    raw["upload"]["roles"]["NEW_HIRE"] = {"enabled": True, "allowed_doc_types": ["ojt_guide"], "allowed_security_levels": ["C"], "allowed_modes": ["new_version"]}
    raw["review"] |= {"block_self_reject_roles": ["EMPLOYEE"], "roles": {"ADMIN": raw["review"]["roles"]["ADMIN"]}, "designated_reviewers": [
        {"user_id": str(PICKED), "dept_codes": ["FIN"], "doc_types": ["ojt_guide"], "can_approve": True, "can_reject": False}]}
    return read_old(raw)


POLICIES = {"기본": read_old(DEFAULT_WORKFLOW_POLICY.model_dump(mode="json")),  # 옛 기본값을 저장해 둔 회사
             "회사": company()}


def text(doc_id: str, kind: str, owner: str, depts: list[str], level: str | None) -> bytes:
    head = [f"doc_id: {doc_id}", "title: 규칙 시험", f"doc_type: {kind}", f"source_tier: {1 if kind in KINDS[:2] else 2}", "knowledge_pack: it_service",
            f"dept_owner: {owner}", f"allowed_depts: [{', '.join(depts)}]", 'effective_from: "2026-12-01"', *([f"security_level: {level}"] if level else [])]
    return ("---\n" + "\n".join(head) + "\n---\n# 본문\n\n글.\n").encode()


def requests():
    """이름 → (파일 이름, 내용, 폼)."""
    for owner, kind, level in itertools.product(("FIN", "HR"), KINDS, ("A", "B", "C", "D", None)):
        yield f"새 문서 {owner} {kind} {level}", "a.md", text("IT-FIN-900", kind, owner, DEPTS_OF[level], level), {"mode": "new"}
    for doc_id, kind in itertools.product(("IT-FIN-001", "IT-FIN-004", "IT-HR-002"), KINDS[:2]):
        yield f"있는 번호로 새 문서 {doc_id} {kind}", "a.md", text(doc_id, kind, "FIN", ["FIN"], "B"), {"mode": "new"}
    for doc_id, doc in [*DOCUMENTS.items(), ("IT-FIN-999", DocInfo("FIN", ("FIN",), "B"))]:
        same = (doc.doc_type, doc.dept_owner, list(doc.allowed_depts), doc.security_level)
        other = KINDS[1] if doc.doc_type == KINDS[0] else KINDS[0]
        for name, values in (("그대로", same), ("등급을 안 적음", (*same[:3], None)), ("종류를 바꿈", (other, *same[1:])),
                             ("소관을 바꿈", (doc.doc_type, "HR" if doc.dept_owner == "FIN" else "FIN", *same[2:])), ("등급을 바꿈", (*same[:2], ["FIN"], "B" if doc.security_level != "B" else "A"))):
            yield f"새 판 {doc_id} {name}", "a.md", text(doc_id, *values), {"mode": "new_version", "doc_id": doc_id}
        yield f"머리말 없는 새 판 {doc_id}", "a.md", "# 본문\n\n글.\n".encode(), {"mode": "new_version", "doc_id": doc_id, "effective_from": "2026-12-01"}
        yield f"PDF 새 판 {doc_id}", "a.pdf", b"%PDF-1.7\n%%EOF\n", {"mode": "new_version", "doc_id": doc_id, "effective_from": "2026-12-01"}
    form = {"mode": "new", "title": "규칙 시험", "source_tier": "1", "dept_owner": "FIN", "allowed_depts": "FIN", "effective_from": "2026-12-01"}
    for kind in KINDS[:2]:
        yield f"번호 없는 PDF {kind}", "a.pdf", b"%PDF-1.7\n%%EOF\n", {**form, "doc_type": kind}
    broken = text("IT-FIN-901", "official_policy", "FIN", ["FIN"], "B")
    yield "머리말이 틀림", "a.md", broken.replace(b"dept_owner: FIN\n", b""), {"mode": "new"}
    yield "사유에 번호", "a.md", broken, {"mode": "new", "reason": "카드 4111-1111-1111-1111"}


def make_pipe(actor: AuthContext, policy):
    app = create_app(upload_review_policy=policy)

    async def lookup(doc_id):
        return DOCUMENTS.get(doc_id)

    async def previous(doc_id):
        doc = DOCUMENTS[doc_id]
        return {"title": "앞 판", "doc_type": doc.doc_type, "dept_owner": doc.dept_owner, "allowed_depts": list(doc.allowed_depts), "source_tier": 1, "knowledge_pack": "it_service"}

    async def auth(request: Request):
        return actor
    app.state.cfg, app.state.active_pack = Config("x", "raw"), "it_service"
    app.state.departments = {"FIN": True, "HR": True, "LGL": True}
    app.state.lookup_doc, app.state.lookup_previous = lookup, previous
    app.dependency_overrides[get_auth_context] = auth
    return app


def plain(value):
    """실행마다 달라지는 번호를 지움."""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True)
    raw = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", raw)
    return json.loads(re.sub(r"\badm-[0-9a-f]{32}\b", "<trace>", raw))


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


async def upload(app, name: str, data: bytes, form: dict) -> list:
    app.state.original_store, app.state.intake = MemoryOriginalStore(bucket="raw"), MemoryIntake(DOCUMENTS)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.post(URL, files={"file": (name, data, "application/octet-stream")}, data=form)
    error = res.json().get("error") or {}
    message = error.pop("message", "")
    kept = [[r.requires_review, r.accepted_scope, r.source_format] for r in app.state.intake.reservations.values()]
    assert [j.requires_review for j in app.state.intake.jobs.values()] == [k[0] for k in kept]  # 예약과 작업이 같은 값
    body = plain({**res.json(), "error": error} if error else res.json())
    return [res.status_code, error.get("code", ""), message, [d["reason"] for d in app.state.intake.denied], kept, digest(body), digest(plain(app.state.intake.denied))]


async def snapshot() -> dict[str, list]:
    out = {}
    for (setting, policy), (who, actor) in itertools.product(POLICIES.items(), PEOPLE.items()):
        app = make_pipe(actor, policy)
        for name, file, data, form in requests():
            out[f"{setting} · {who} · {name}"] = await upload(app, file, data, form)
        out[f"{setting} · {who} · 화면"] = await context(actor, policy)
    return out


async def context(actor: AuthContext, policy) -> dict:
    app = create_api(upload_review_policy=policy)

    async def auth(request: Request):
        return actor
    app.dependency_overrides[get_auth_context] = auth
    app.state.settings_snapshot = settings_snapshot(departments={"FIN": "재무"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        seen = (await client.get("/api/v1/ui/context")).json()["workflow_capabilities"]
        for later in ("can_change_roles", "features", "can_open_review_tasks"):  # 올리기 · 검수의 값이 아님(뒤에 더한 칸)
            seen.pop(later)
    seen.pop("upload_rules")  # 모은 뒤에 생긴 칸. `test_upload_rules_for_screen` 이 봄
    return seen


def test_uploads_are_answered_as_before():
    now = asyncio.run(snapshot())
    if os.environ.get("WRITE_RULES"):
        FIXTURE.write_text("{\n" + ",\n".join(f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}" for k, v in now.items()) + "\n}\n", encoding="utf-8")
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))
    changed = {name: (before.get(name), line) for name, line in now.items() if before.get(name) != line}
    assert not changed and set(before) == set(now), f"{len(changed)}건: {list(changed.items())[:5]}"
