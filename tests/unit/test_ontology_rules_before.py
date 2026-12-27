"""정책 설정화 C: 용어 사전의 등급 짝 · 전사 공통 코드 · 업무 팩 · 등급 목록을 공용 계약 값(`source_check`)과 규칙 ①
(`rag_shared.policy`)에서 가져온 뒤에도 고치기 전(C 병합 커밋)과 같은지. 고정 파일 `tests/fixtures/ontology_rules_before.json`
은 고치기 전 코드로 뜬 입력 · 결과다(만든 스크립트는 저장소 밖 증거 폴더)."""
import asyncio
import json
from pathlib import Path
from typing import get_args

from rag_api.settings import ontology_admin
from rag_shared.concept_input import ConceptCreateRequest, ConceptLevel, Pack
from rag_shared.errors import ApiError
from rag_shared.policy import GRADE_A
from rag_shared.source_check import COMMON_DEPT, KNOWLEDGE_PACKS, SECURITY_LEVELS

BEFORE = json.loads((Path(__file__).parents[1] / "fixtures" / "ontology_rules_before.json").read_text(encoding="utf-8"))


def test_grade_pairs_match_before():
    for case in BEFORE["acl"]:
        level, depts, sent = case["input"]
        try:
            got = {"ok": ontology_admin._acl(level, depts, set(sent))}
        except ApiError as e:
            got = {"error": e.extra["field"]}
        assert got == case["output"], case["input"]


def test_checked_departments_match_before(monkeypatch):
    """보낸 칸이 지금 값과 다를 때 묻는 부서는 전과 같음. 같은 값을 다시 보내면 묻지 않음(이미 든 부서는 꺼졌어도 됨).
    고정 파일의 A · X 등급은 용어에 없는 등급이라 뺌."""
    for case in BEFORE["check_depts"]:
        level, sent = case["input"]
        if level not in get_args(ConceptLevel):
            continue
        seen = []

        async def active_codes(_conn, codes):
            seen.append(list(codes))
            return set(codes)

        monkeypatch.setattr(ontology_admin.dept_store, "active_codes", active_codes)
        row = {"dept_owner": "FIN", "security_level": level, "allowed_depts": {"C": ["ALL_EMP"], "D": ["PUBLIC"]}.get(level, ["HR"])}
        before = {"dept_owner": "OPS"} if "dept_owner" in sent else {"allowed_depts": ["SLS"]} if sent != ["description"] else {}
        asyncio.run(ontology_admin._check_depts(None, row | before, row))
        assert seen == case["output"], case["input"]
        asyncio.run(ontology_admin._check_depts(None, row, row))
        assert seen == case["output"], case["input"]


def test_create_defaults_and_common_code_match_before():
    body = ConceptCreateRequest(concept_id="X", canonical_term="t", description="d")
    assert body.model_dump(include=set(BEFORE["create_defaults"])) == BEFORE["create_defaults"]
    assert body.dept_owner == COMMON_DEPT


def test_literal_enums_equal_the_contract_values():
    """OpenAPI enum 인 Literal 은 그대로 두고 계약 값과 같은 집합인지(D4), 사전 등급에 A 가 없는지(★3, 규칙 ① · DB CHECK 와 이중)."""
    assert set(get_args(Pack)) == set(KNOWLEDGE_PACKS)
    assert GRADE_A not in get_args(ConceptLevel) and set(get_args(ConceptLevel)) < set(SECURITY_LEVELS)
