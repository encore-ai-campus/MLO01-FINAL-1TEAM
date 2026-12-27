"""이관의 분류 기준을 정책 API 로 저장할 때: 보류한 문서가 직원에게 보이게 되는 부서는 받지 않음."""
import asyncio

from integration_common import keep_process_dictionary  # noqa: F401 (저절로 도는 fixture)
from test_api_request_limits import Setting, running

from rag_shared.policy_settings import DEFAULTS

BASE = DEFAULTS["auto_classify"].model_dump(mode="json")


def test_the_department_that_holds_documents_has_nobody_in_it(monkeypatch):
    async def run():
        async with running(monkeypatch) as (owner, _app, client, _):
            setting = Setting(client, "auto_classify")
            await owner.execute("INSERT INTO department (dept_code, default_name, layer_group) VALUES ('INBOX', '이관함', 'common')")
            await owner.execute("INSERT INTO department (dept_code, default_name, layer_group, is_active) VALUES ('SHUT', '끈 부서', 'common', FALSE)")
            for change, field in (({"hold_dept": "FIN"}, "value.hold_dept"), ({"hold_dept": "SHUT"}, "value.hold_dept"), ({"hold_dept": "NONE"}, "value.hold_dept"), ({"sensitive_depts": ["HR", "NONE"]}, "value.sensitive_depts")):
                refused = await setting.put(422, BASE | {"hold_dept": "INBOX"} | change)
                assert refused["error"]["field"] == field
            await setting.put(200, BASE | {"hold_dept": "INBOX", "min_confidence": 0.8})
            # 겸직으로만 든 사람도, 퇴사한 사람은 빼고
            someone = await owner.fetchval("UPDATE user_account SET extra_depts = ARRAY['INBOX'] WHERE user_id = (SELECT user_id FROM user_account WHERE dept_code = 'FIN' LIMIT 1) RETURNING user_id")
            assert (await setting.put(422, BASE | {"hold_dept": "INBOX"}))["error"]["field"] == "value.hold_dept"
            await owner.execute("UPDATE user_account SET status = 'inactive' WHERE user_id = $1", someone)
            await setting.put(200, BASE | {"hold_dept": "INBOX"})
    asyncio.run(run())
