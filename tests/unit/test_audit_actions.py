"""감사 액션 목록(경계 계약 1.3, 31종)과 DB 감사 가드 증분(20261225_02)이 같은 것을 가리키는지."""
import hashlib
import re
from pathlib import Path

from rag_shared.audit import AUDIT_ACTIONS
from rag_shared.db_contract_v24 import FEATURES

GUARD = Path(__file__).parents[2] / "infra/database/migrations/v2.1/20261225_02_scheduled_jobs.sql"


def test_audit_actions_are_the_thirty_one_the_guard_allows():
    sql = GUARD.read_text(encoding="utf-8")
    app_list = re.search(r"NEW\.action NOT IN \(('signup'.*?)\) OR NEW\.action IS NULL", sql, re.S).group(1)
    allowed = set(re.findall(r"'([a-z_]+)'", app_list)) | {"doc_upload"}  # doc_upload 는 rag_pipeline 만 씀
    assert len(AUDIT_ACTIONS) == len(set(AUDIT_ACTIONS)) == 31
    assert set(AUDIT_ACTIONS) == allowed
    assert AUDIT_ACTIONS[-4:] == ("audit_log_view", "golden_export", "policy_update", "ojt_update")


def test_pipe_image_accepts_the_guard_body_in_the_increment():
    """본문만 고치고 지문을 빠뜨리면 증분을 넣은 뒤 PIPE 가 뜨지 않음."""
    body = re.search(r"AS \$guard\$(.*?)\$guard\$;", GUARD.read_text(encoding="utf-8"), re.S).group(1)  # DB 의 prosrc 와 같은 글
    assert hashlib.sha256(body.encode()).hexdigest() in FEATURES["pipe-guards"]["rag_pipeline"]
