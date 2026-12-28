"""화면이 `upload_rules` 만 읽고 낸 답이 접수의 답과 같은지: 무작위 새 규칙 × 새 문서 · 새 판. 화면 쪽은 규칙의 함수를 부르지 않고 손으로 읽음."""
import itertools
import random
from dataclasses import asdict, replace

from company_rules import ACTIONS, DIRECT, KINDS, UPLOADS, new_setting, read_by_hand
from test_protection import person
from test_upload_review_same_as_before import ACCESS, DOCS, PEOPLE

from readers import default_reader
from rag_pipeline import ingestion
from rag_shared.policy.permission import granted
from rag_shared.policy_settings.upload_review_permissions import DEFAULT_UPLOAD_REVIEW_PERMISSIONS, UploadReviewPermissions
from rag_shared.source_check import DOC_TYPES
from rag_shared.upload_formats import FORMATS
from rag_shared.workflow_policy import capabilities_for, evaluate_upload


def test_new_documents():
    rnd, answers = random.Random(1), set()
    for policy, ctx in itertools.product([new_setting(rnd) for _ in range(40)], PEOPLE):
        seen, g = capabilities_for(policy, default_reader(ctx)), granted(default_reader(ctx), policy.rules)
        assert seen["can_upload"] == bool(seen["upload_rules"])
        for owner, kind, (level, depts) in itertools.product(("HR", "FIN"), KINDS, ACCESS):
            form = rnd.choice(tuple(FORMATS))
            answer = evaluate_upload(policy, g, form, {"dept_owner": owner, "doc_type": kind, "security_level": level, "allowed_depts": depts})
            opened = [read_by_hand(seen["upload_rules"], action, owner, kind, level, form) for action in ("upload_new", "publish_new")]
            assert opened[0] == (answer.refused is None) and (not opened[0] or opened[1] != answer.requires_review)
            merged = (seen["can_upload"] and "new" in seen["allowed_modes"] and kind in seen["allowed_doc_types"] and level in seen["allowed_security_levels"]
                      and (not seen["own_dept_only"] or owner == ctx.dept_code))
            assert merged or not opened[0], "합친 칸이 되는 일을 막음"
            answers.add((opened[0], answer.requires_review))
    assert answers == {(True, True), (True, False), (False, False)}


def test_new_versions_are_asked_as_they_are_and_as_they_will_be():
    rnd, answers = random.Random(2), set()
    for policy in [new_setting(rnd) for _ in range(150)]:
        for ctx, doc, kind, form in ((rnd.choice(PEOPLE), rnd.choice(DOCS), rnd.choice(KINDS), rnd.choice(tuple(FORMATS))) for _ in range(120)):
            if not ingestion._can_see(default_reader(ctx), doc):
                continue
            answer = evaluate_upload(policy, granted(default_reader(ctx), policy.rules), form, asdict(replace(doc, doc_type=kind)), asdict(doc))
            rows = capabilities_for(policy, default_reader(ctx))["upload_rules"]
            asked = ["upload_version", *(["change_doc_type"] if kind != doc.doc_type else [])]
            opened = all(read_by_hand(rows, action, doc.dept_owner, t, doc.security_level, form) for action in asked for t in (doc.doc_type, kind))
            assert opened == (answer.refused is None)
            answers.add(opened)
    assert answers == {True, False}


def test_direct_publishing_in_ones_own_department_means_nothing_without_a_department():
    """자기 부서에 바로 게시하는 줄만 받은 사람: 주 부서가 비면 바로 게시도 없는 것으로 알림."""
    policy = UploadReviewPermissions.model_validate({"rules": [{"who": {"roles": ["EMPLOYEE"]}, "scope": "own_dept", "formats": ["md"], "actions": ["upload_new", "publish_new"]}],
                                                     "deny": [], "block_overwrite_pending_review": True})
    keys = ("can_upload", "always_requires_review", "auto_publish_doc_types", "allowed_modes")
    assert [capabilities_for(policy, default_reader(person("EMPLOYEE", None)))[key] for key in keys] == [False, True, [], []]
    assert [capabilities_for(policy, default_reader(person("EMPLOYEE", "FIN")))[key] for key in ("can_upload", "always_requires_review")] == [True, False]


def test_own_dept_is_told_as_the_real_department():
    kinds = ["ojt_guide", "standard_template", "benchmark_reference"]
    row = {"actions": ["upload_new", "upload_version"], "dept_owners": ["FIN"], "doc_types": kinds, "security_levels": ["B", "C"], "formats": list(FORMATS)}
    assert capabilities_for(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, default_reader(person("EMPLOYEE", "FIN")))["upload_rules"] == [row]
    work, direct = capabilities_for(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, default_reader(person("ADMIN", "FIN")))["upload_rules"]
    assert work["dept_owners"] == direct["dept_owners"] == ["*"] and work["actions"] == list(ACTIONS[:3])  # 검수는 올리기의 줄이 아님
    assert (direct["actions"], direct["formats"], work["formats"]) == ([*UPLOADS, *DIRECT], ["md"], list(FORMATS))
    for blank in (None, " "):
        seen = capabilities_for(DEFAULT_UPLOAD_REVIEW_PERMISSIONS, default_reader(person("DEPT_MANAGER", blank)))
        assert (seen["can_upload"], seen["upload_rules"], seen["always_requires_review"], seen["can_review"]) == (False, [], True, True)


def test_the_company_administrator_sees_only_upload_actions_and_every_document():
    """규칙이 없어도. 화면의 올리기 표에 문서 관리의 행위가 섞이지 않음."""
    policy = UploadReviewPermissions(rules=(), deny=(), block_overwrite_pending_review=True)
    seen = capabilities_for(policy, default_reader(person("CEO", None)))
    assert seen["upload_rules"] == [{"actions": ["upload_new", "upload_version", "change_doc_type", "publish_new", "publish_version"], "dept_owners": ["*"],
                                     "doc_types": list(DOC_TYPES), "security_levels": ["A", "B", "C", "D"], "formats": list(FORMATS)}]
    assert [seen[key] for key in ("can_upload", "can_review", "can_self_approve", "always_requires_review", "is_designated_reviewer")] == [True, True, True, False, False]
