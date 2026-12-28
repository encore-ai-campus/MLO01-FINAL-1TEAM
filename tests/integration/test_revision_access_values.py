"""머리말이 있는 개정판이 적지 않은 열람 값은 문서의 지금 값이 되고, 그 판의 머리말에도 남아 나중에 그 판으로 되돌릴 수 있음(16차 회신 4절 #8)."""
import pytest
from fakes import real_tokenizer_path
from test_api_documents_admin import DOCS, _as
from test_pipeline_worker import doc
from test_upload_unsent_values import head_of, post_ok, scene, versions

from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy import version_scope

ID = "IT-FIN-977"


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.mark.parametrize("unsaid", [("allowed_depts: [FIN]\n",), ("allowed_depts: [FIN]\n", "security_level: B\n"), ("security_level: B\n",)])
def test_a_version_without_access_values_can_be_restored_later(tokenizer, unsaid):
    async def go(send, publish, api, owner):
        full = doc(ID, extra="security_level: B\n")
        assert (await send("admin", full, mode="new")).status_code == 202
        await publish()
        res = await api.patch(f"{DOCS}/{ID}/acl", json={"security_level": "B", "allowed_depts": ["FIN", "HR"], "reason": "넓힘"}, headers=_as("admin"))
        assert res.status_code == 200, res.text
        text = full.replace("30일", "20일").replace("allowed_depts: [FIN]", "allowed_depts: [FIN, HR]")
        for line in unsaid:
            text = text.replace(line.replace("[FIN]", "[FIN, HR]"), "")
        res = await send("admin", text, mode="new_version", doc_id=ID)
        assert res.status_code == 202, res.text
        await publish()
        assert version_scope(await head_of(owner, ID, "v1.1")) == ("B", ["FIN", "HR"])

        assert (await send("admin", "## 제1조\n셋째 글.\n", mode="new_version", doc_id=ID, effective_from="2027-02-01")).status_code == 202
        await publish()
        await post_ok(api, f"{ID}/rollback", 202, current_version_id=str((await versions(owner, ID))["v1.2"]["version_id"]))
        await publish()
        assert (await versions(owner, ID))["v1.1"]["version_status"] == "active"
        now = await owner.fetchrow("SELECT security_level, allowed_depts FROM document WHERE doc_id = $1", ID)
        assert tuple(now) == ("B", ["FIN", "HR"])
    scene(tokenizer, go)
