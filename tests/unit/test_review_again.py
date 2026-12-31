"""게시 직전에 다시 보는 검수(`review_again`): 접수 때와 같은 판정을 지금의 계정과 설정으로. DB 없이."""
import asyncio
import json
import logging
import uuid
from types import SimpleNamespace

import pytest
from company_rules import ADMIN_PUBLISHES, COMPANIES

from rag_pipeline.review_again import review_is_on

NEW = {"doc_type": "official_policy", "dept_owner": "FIN", "allowed_depts": ["FIN"], "security_level": "B"}
MANAGER, CHIEF = {"role": "dept_manager", "dept_code": "FIN", "extra_depts": []}, {"role": "company_admin", "dept_code": "COMMON", "extra_depts": []}
OFF = COMPANIES["라: 부서 관리자의 검수를 끔"]


class Conn:
    def __init__(self, account, **stored):
        self.account, self.stored = account, stored

    async def fetchrow(self, sql, user_id):
        assert "status = 'active'" in sql
        return self.account

    async def fetch(self, sql, names):
        return [{"setting_key": name, "val": json.dumps(self.stored[name]), "version": 1} for name in names if name in self.stored]


def on(account, new=NEW, now=None, seen=None, **stored) -> bool:
    """`seen` 은 접수 때 작업 행에 남긴 것 가운데 지금과 다른 것. 적지 않으면 그사이 바뀐 것이 없음."""
    kept = {"accepted_role": account and account["role"], "accepted_doc_type": now and now["doc_type"],
            "accepted_scope": {"security_level": (now or new).get("security_level"), "allowed_depts": ["FIN"]}} | (seen or {})
    job = SimpleNamespace(uploaded_by=uuid.UUID(int=1), trace_id="t-5", **kept)
    return asyncio.run(review_is_on(Conn(account, **stored), job, new, now))


@pytest.mark.parametrize("now", [None, NEW], ids=["new", "version"])
def test_it_answers_as_the_intake_does(now):
    assert on(MANAGER, now=now, upload_review_permissions=OFF) is False  # 검수를 끈 사람
    assert on(CHIEF, now=now) is False  # 전사 관리자는 기본으로 꺼짐
    assert on(MANAGER, now=now) is True  # 기본값은 켜짐
    assert on(CHIEF, now=now, upload_review_permissions=COMPANIES["마: 전사 관리자의 검수도 켬"]) is True


@pytest.mark.parametrize("account", [None, MANAGER | {"role": "employee"}, MANAGER | {"dept_code": "HR"}, MANAGER | {"role": "gone_role"}],
                         ids=["unknown or inactive", "demoted", "moved", "a role the settings do not know"])
def test_who_may_not_upload_it_any_more_is_reviewed(account):
    assert on(account, upload_review_permissions=OFF) is True


@pytest.mark.parametrize("now, seen", [
    (None, {"accepted_role": "admin"}), (NEW, {"accepted_role": "admin"}), (NEW, {"accepted_doc_type": "ojt_guide"}),
    (NEW, {"accepted_scope": {"security_level": "A", "allowed_depts": ["FIN"]}}), (NEW, {"accepted_scope": {"security_level": "C", "allowed_depts": ["ALL_EMP"]}}),
    (None, {"accepted_role": None}), (NEW, {"accepted_role": None}), (NEW, {"accepted_doc_type": None}), (NEW, {"accepted_scope": None}),
    (None, {"accepted_doc_type": "official_policy"}),  # 새 판으로 접수했는데 문서가 없음
], ids=["role, new", "role", "kind", "grade was A", "grade was C", "no role, new", "no role", "no kind", "no grade", "document gone"])
def test_what_changed_since_the_intake_is_reviewed_even_if_it_may_be_published_at_once(now, seen):
    assert on(CHIEF, now=now) is False
    assert on(CHIEF, now=now, seen=seen) is True


def test_a_kind_the_uploader_changes_is_not_a_change_of_the_document():
    assert on(CHIEF, NEW | {"doc_type": "ojt_guide"}, NEW) is False


def test_a_document_he_cannot_see_any_more_is_reviewed():
    assert on(MANAGER, now=NEW | {"allowed_depts": ["HR"]}, upload_review_permissions=OFF) is True


@pytest.mark.parametrize("mode,relation,extra", [
    ("direct_hire", None, []), ("standard", "r", []), ("direct_hire", "v", []),
    ("standard", None, ["HR"]), ("unknown", None, []), ("", "r", []),
])
def test_untrusted_admin_view_requires_review(monkeypatch, mode, relation, extra):
    monkeypatch.setenv("PIPE_WORKER_ACCOUNT_MODE", mode)
    account = MANAGER | {"role": "admin", "hire_relation": relation, "extra_depts": extra}
    assert on(account, now=NEW, upload_review_permissions=ADMIN_PUBLISHES.model_dump(mode="json"))


def test_a_version_without_a_grade_is_judged_with_the_grade_of_the_document():
    limited = json.loads(json.dumps(OFF))
    next(r for r in limited["rules"] if "publish_version" in r["actions"] and r["who"]["roles"] == ["DEPT_MANAGER"])["security_levels"] = ["B"]
    bare = {k: v for k, v in NEW.items() if k != "security_level"}
    assert on(MANAGER, bare, NEW, upload_review_permissions=limited) is False
    assert on(MANAGER, bare, NEW | {"security_level": "C"}, upload_review_permissions=limited) is True


@pytest.mark.parametrize("key", ["upload_review_permissions", "document_view_permissions", "roles"])
def test_a_setting_that_cannot_be_read_is_reviewed(key, caplog):
    with caplog.at_level(logging.WARNING):
        assert on(CHIEF, **{key: [1]}) is True
    [rec] = [r for r in caplog.records if getattr(r, "event", None) == "worker.setting_invalid"]
    assert (rec.key, rec.trace_id) == (key, "t-5") and not hasattr(rec, "user_id")
