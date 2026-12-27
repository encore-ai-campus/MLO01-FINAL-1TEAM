"""부서와 임시 조직(`/admin/v1/departments`), 그리고 부서를 껐을 때 있던 문서."""
import asyncio

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from knowledge_common import DOCUMENTS, world


def go(steps):
    async def run():
        async with world() as w:
            await steps(w)
    asyncio.run(run())


def test_a_closed_department_stays_in_the_documents_it_was_in():
    """이미 든 꺼진 부서는 묻지 않고, 새로 더하는 것만 막음. 되돌리기도 같음."""
    async def steps(w):
        for code in ("TF_NEW", "TF_OLD", "TF_OWN"):
            await w.owner.execute("INSERT INTO department (dept_code, default_name, layer_group) VALUES ($1, $1, 'tf')", code)
        await w.publish("BUY-1", allowed=["FIN", "TF_OLD"])
        await w.publish("BUY-2", allowed=["FIN"])
        await w.owner.execute("UPDATE document SET dept_owner = 'TF_OWN' WHERE doc_id = 'BUY-1'")
        await w.owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code LIKE 'TF%'")

        async def change(doc_id, **body):
            return await w.call("admin", "PATCH", f"{DOCUMENTS}/{doc_id}/acl", body)
        status, out = await change("BUY-1", security_level="B", allowed_depts=["FIN", "TF_OLD", "SLS"], dept_owner="TF_OWN")
        assert status == 200 and out["allowed_depts"] == ["FIN", "TF_OLD", "SLS"], out
        added = out["audit_log_id"]
        for body in ({"security_level": "B", "allowed_depts": ["FIN", "TF_OLD", "TF_NEW"]}, {"dept_owner": "TF_OLD"}):
            assert (await change("BUY-1", **body))[0] == 422, body
        assert (await change("BUY-2", security_level="B", allowed_depts=["FIN", "TF_OLD"]))[0] == 422
        status, out = await w.call("admin", "POST", f"{DOCUMENTS}/BUY-1/acl/rollback", {"log_id": added})
        assert status == 200 and out["allowed_depts"] == ["FIN", "TF_OLD"], out
        # 뺀 뒤에는 새로 더하는 것
        status, out = await change("BUY-1", security_level="B", allowed_depts=["FIN"])
        assert await w.refused("admin", "POST", f"{DOCUMENTS}/BUY-1/acl/rollback", {"log_id": out["audit_log_id"]}) == (409, "ROLLBACK_INVALID")
    go(steps)
