"""등급 ↔ 허용 부서 짝 사본 셋(사전 색인 · 팩 개념 · 머리말 검사)이 `source_check._grade_fits_depts` 하나로 모인 뒤에도
옛 식과 결과가 같은지 모든 조합으로 대조한다(옛 식은 아래에 그대로 둠)."""
from itertools import product

import pytest

from rag_pipeline.index_dictionary import index_acl
from rag_shared.source_check import SECURITY_LEVELS, WHOLE, _grade_fits_depts, validate_source

ACLS = [["PUBLIC"], ["ALL_EMP"], ["FIN"], ["FIN", "HR"], ["PUBLIC", "FIN"], ["ALL_EMP", "PUBLIC"], ["FIN", "ALL_EMP"]]


def old_index_ok(grade, readers):
    whole = {reader for reader in readers if reader in WHOLE}
    return not (whole and (len(readers) != 1 or WHOLE[readers[0]] != grade) or not whole and grade in ("C", "D"))


def old_concept_ok(grade, acl):
    return {"B": not {"PUBLIC", "ALL_EMP"}.intersection(acl), "C": acl == ["ALL_EMP"], "D": acl == ["PUBLIC"]}[grade]


def old_header_ok(level, depts):
    whole = WHOLE.get(depts[0]) if len(depts) == 1 else None
    return not ((level in ("C", "D")) != (whole is not None) or (whole is not None and whole != level))


@pytest.mark.parametrize(("grade", "acl"), list(product(SECURITY_LEVELS, ACLS)))
def test_index_acl_matches_the_old_pairing(grade, acl):
    meta = {"knowledge_pack": "base", "allowed_depts": acl, "security_level": grade}
    assert (index_acl(meta) == ("base", acl, grade)) is old_index_ok(grade, acl)


@pytest.mark.parametrize(("grade", "acl"), list(product("BCD", ACLS)))
def test_pack_concept_acl_matches_the_old_pairing(grade, acl):
    # pack_knowledge_input._concepts 는 모델이 등급을 B · C · D 로, 앞 검사가 빈 목록 · 겹침을 거른 뒤 이 판정만 부름
    assert _grade_fits_depts(grade, acl) is old_concept_ok(grade, acl)


@pytest.mark.parametrize(("grade", "acl"), list(product(SECURITY_LEVELS, ACLS)))
def test_header_check_matches_the_old_pairing(grade, acl):
    meta = {"allowed_depts": acl, "security_level": grade}
    errors, _ = validate_source(meta, departments={"FIN": True, "HR": True})
    if "DATA:ALLOWED_DEPTS" in errors:
        return  # 짝 검사 전에 걸러지는 목록(옛 식도 depts_ok 일 때만 봄)
    assert ("DATA:INVALID_VALUE:security_level" not in errors) is old_header_ok(grade, acl)
