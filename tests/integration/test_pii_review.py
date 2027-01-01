"""걸린 개인정보는 가리지 않고 검수로 감. 실제로 올린 파일이 검수 화면 밖에 나오지 않고, 반려하면 DB 에서 사라지고, 승인하면 쓰인 그대로 게시되는지.

실권한 PG · 저장소 · 접수 · 워커 · 앱. 이름과 번호는 지어낸 것."""
import json
import logging
import unicodedata

import pytest
from convert_files import docx, tbl
from fakes import FakeLLM, settings_snapshot
from integration_accounts import ACCOUNTS
from integration_common import FakeEmbedder
from requester import headers, install
from test_api_documents_admin import _as
from test_api_rate_limits import http
from test_upload_convert import on_site, tokenizer  # noqa: F401 (고정물)

from rag_shared.cleanse import LABELS, Finding, hide
from rag_shared.policy_settings import parse_setting

MARK = "정산표식"
FOUND = {"900101-1234567": "resident_registration_number", "010-2345-6789": "phone_number", "110-234-567890": "account_number", "5,200만 원": "salary"}
LINES = (f"제1조({MARK}) {MARK} 담당 번호는 900101-1234567 이다.", "연락처는 010-2345-6789 이다.", "계좌는 110-234-567890 이다.", "홍길동 과장의 연봉은 5,200만 원이다.")
WORD = docx(*LINES)
TRACES = ("1234567", "2345-6789", "567890", "5,200")  # 값의 토막. 색인의 낱말로 갈라져도 하나는 남음
TOLD = ["WARN:CONVERT_PII_ACCOUNT_NUMBER:1", "WARN:CONVERT_PII_PHONE_NUMBER:1", "WARN:CONVERT_PII_RESIDENT_REGISTRATION_NUMBER:1", "WARN:SALARY_HIDDEN:1"]


async def tables_with(owner, words=TRACES) -> set[str]:
    """그 말이 어느 칸에든 있는 표. 감사 · 작업 · 결과 · 검수함 · 문서 이력까지 모든 표를 봄."""
    names = [r[0] for r in await owner.fetch("SELECT oid::regclass::text FROM pg_class WHERE relkind IN ('r', 'p') AND relnamespace = 'public'::regnamespace")]
    assert {"document_version", "chunk", "chunk_history", "review_task", "doc_lineage_event", "pipeline_job_result", "document_pii_finding"} <= set(names)
    likes = [f"%{word}%" for word in words]
    return {name for name in names if await owner.fetchval(f"SELECT EXISTS (SELECT FROM {name} AS t WHERE t::text LIKE ANY($1))", likes)}


async def findings(owner, version_id):
    """걸린 자리: (종류, 그 자리의 글)."""
    return [(r["kind"], r["words"]) for r in await owner.fetch(
        "SELECT f.kind, substr(v.raw_markdown, f.start_at + 1, f.end_at - f.start_at) AS words FROM document_pii_finding f"
        " JOIN document_version v USING (version_id) WHERE version_id = $1 ORDER BY start_at, end_at, kind", version_id)]


async def uploaded(s, data=WORD, name="글.docx", actor="company_admin", **form):
    """바로 게시할 수 있는 사람이 올려도. (작업, 가장 최근 판)."""
    got = await s.accepted(name, data.encode() if isinstance(data, str) else data, actor, **form)
    await s.run()
    return got, await s.version(got["doc_id"])


async def decide(s, version, what, actor="admin", **body):
    return await s.call("POST", f"/{version['doc_id']}/versions/{version['version_id']}/{what}", actor, json=body)


def asking(s, monkeypatch):
    """찾기 · 답변 · 지난 자료 찾기 · 문서 보기를 묻는 앱 전체(`rag_app`)."""
    from rag_api import main
    install(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", s.pipe_pool._connect_args[0].replace("rag_pipeline@", "rag_app@"))
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.setenv("EMBED_BASE_URL", "http://127.0.0.1:1/v1")  # 상태를 묻는 주소
    monkeypatch.setattr(main, "OpenAIEmbeddingClient", lambda *args: FakeEmbedder())
    monkeypatch.setattr(main, "_embeds_as_promised", lambda *args: True)
    monkeypatch.setattr(main, "LLMClient", lambda cfg, *, approve=None: FakeLLM(cfg=cfg))
    return main


def test_only_the_review_screen_and_the_uploader_see_what_was_found(on_site, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)  # 운영과 같은 단계

    async def go(s):
        got, waiting = await uploaded(s)
        doc_id = got["doc_id"]
        assert waiting["version_status"] == "pending_review" and all(line.split(") ")[-1] in waiting["raw_markdown"] for line in LINES)
        assert (waiting["convert_warnings"], waiting["pii_masked_count"]) == (TOLD, 0)
        assert await findings(s.owner, waiting["version_id"]) == [(kind, words) for words, kind in FOUND.items()]
        assert await tables_with(s.owner) == {"document_version", "chunk_history"}

        state = await s.status(got["job_id"], "company_admin")
        shown = [state, (await s.call("GET", "?view=review")).json(), (await s.call("GET", f"/{doc_id}")).json()]
        assert state["warnings"] == TOLD and not any(word in json.dumps(shown, ensure_ascii=False) for word in TRACES)
        for actor, path in (("admin", "diff"), ("company_admin", "markdown")):
            text = (await s.call("GET", f"/{doc_id}/versions/{waiting['version_id']}/{path}", actor)).text
            assert all(word in text for word in FOUND), path

        main = asking(s, monkeypatch)
        await s.owner.execute("GRANT SELECT ON department, ontology_concept, chunk, chunk_history, document_version, document, law_reference, law_chunk,"
                              " knowledge_assertion, user_account TO rag_app")
        fin = ACCOUNTS["fin"]
        await s.owner.execute("INSERT INTO user_account (login_id, name, requested_dept_code, dept_code, extra_depts, role, status, approved_at)"
                              " VALUES ($1, $2, $3, $4::varchar, $5, $6, $7, now())", *fin)
        app = main.create_app()
        async with main.lifespan(app), http(app) as client:
            async def told() -> list[str]:
                """물은 말(`MARK`)은 답에도 되풀이되므로 본문에만 있는 말로 봄."""
                who, seen = headers(fin.login_id), []
                for path, body in (("search/documents", {"query": MARK}), ("search/archive", {"query": MARK}), ("qa/answers", {"question": f"{MARK} 알려줘"})):
                    res = await client.post(f"/api/v1/{path}", json=body, headers=who)
                    assert res.status_code == 200, res.text
                    seen.append(res.text)
                view = await client.get(f"/api/v1/documents/{doc_id}", headers=who)
                return [doc_id in seen[0], doc_id in seen[1], doc_id in seen[2], view.status_code, any(word in "".join([*seen, view.text]) for word in TRACES)]
            assert await told() == [False, False, False, 404, False]
            assert not any(word in caplog.text for word in TRACES)

            assert (await decide(s, waiting, "approve", reason="공개한 자료라 그대로 둠")).status_code == 202
            await s.run()
            assert await told() == [True, True, True, 200, True]  # 두기로 한 글은 쓰인 그대로 쓰임
        now = await s.version(doc_id)
        assert (now["version_status"], now["raw_markdown"]) == ("active", waiting["raw_markdown"])
        assert await tables_with(s.owner) - {"answer_run"} == {"document_version", "chunk"}
    on_site(go)


def test_a_rejected_version_keeps_no_value_and_the_fixed_text_comes_back(on_site):  # noqa: F811
    async def go(s):
        got, waiting = await uploaded(s)
        doc_id, before = got["doc_id"], waiting["raw_markdown"]
        assert (await decide(s, waiting, "reject", reason="번호를 지움")).status_code == 200
        gone = await s.version(doc_id)
        assert await tables_with(s.owner) == set()
        hidden = before
        for words in FOUND:
            hidden = hidden.replace(words, "".join("●" if letter not in "- " else letter for letter in words))
        assert (gone["version_status"], gone["raw_markdown"], gone["content_hash"]) == ("rejected", hidden, waiting["content_hash"])
        assert await s.owner.fetchval("SELECT count(*) FROM chunk_history WHERE version_id = $1", waiting["version_id"]) == 0
        back = (await s.call("GET", f"/{doc_id}/versions/{waiting['version_id']}/markdown", "company_admin")).text
        assert "담당 번호는 ●●●●●●-●●●●●●● 이다." in back and not any(word in back for word in TRACES)

        same = await s.accepted("글.docx", WORD, "company_admin", mode="new_version", doc_id=doc_id)
        await s.run()
        assert (await s.result(same["job_id"]))["result_code"] == "SKIP:UNCHANGED"
        clean = f"## 제1조({MARK})\n\n담당은 재무팀이다.\n"
        _, fixed = await uploaded(s, clean, "글.md", mode="new_version", doc_id=doc_id)
        assert (fixed["version_status"], fixed["convert_warnings"]) == ("active", []) and await findings(s.owner, fixed["version_id"]) == []
    on_site(go)


def test_pay_is_published_only_with_a_reason(on_site):  # noqa: F811
    async def go(s):
        phone = "## 제1조\n\n연락처는 010-2345-6789 이다.\n"
        _, waiting = await uploaded(s, phone, "글.md")
        assert (await decide(s, waiting, "approve")).status_code == 202  # 급여가 아니면 지금처럼 사유는 선택
        await s.run()
        assert (await s.version(waiting["doc_id"]))["version_status"] == "active"
        _, waiting = await uploaded(s, "## 제1조\n\n이수민 씨 매월 350만 원\n", "글.md", title="첫째")  # 급여인지 사람이 확인할 것도
        assert waiting["convert_warnings"] == ["WARN:SALARY_LEFT:1"] and (await decide(s, waiting, "approve")).status_code == 202
        await s.run()
        _, waiting = await uploaded(s, "## 제2조\n\n이수민 씨 매월 350만 원\n", "글.md", title="둘째")
        await s.owner.execute("UPDATE document_pii_finding SET score = NULL")  # 점수를 두기 전에 찾은 것은 사유를 물음
        assert (await decide(s, waiting, "approve")).status_code == 422
        for title, text, places in (("대장", "## 제1조\n\n홍길동 과장의 연봉은 5,200만 원이다.\n", ["5,200만 원"]), ("명단", "## 제1조\n\n| 이름 | 연봉 |\n|---|---|\n| 홍산 | 5,200 |\n", ["5,200"]),
                                    ("홍길동 연봉 5200만원 통지", "## 제1조\n\n본문이다.\n", ["5200만원"])):
            _, waiting = await uploaded(s, text, "글.md", title=title)
            assert await findings(s.owner, waiting["version_id"]) == [("salary", words) for words in places]
            refused = await decide(s, waiting, "approve")
            assert (refused.status_code, refused.json()["error"]["field"]) == (422, "reason")
            assert (await decide(s, waiting, "approve", "fin")).status_code in (403, 404, 422)  # 권한이 먼저
            assert await s.owner.fetchval("SELECT count(*) FROM pipeline_job WHERE doc_lineage_key = $1", waiting["doc_id"]) == 0
            assert (await decide(s, waiting, "approve", reason="공시한 금액")).status_code == 202
            assert await s.owner.fetchval("SELECT detail_json ->> 'reason' FROM auth_audit_log WHERE action = 'doc_approve' AND detail_json ->> 'version_id' = $1",
                                          str(waiting["version_id"])) == "공시한 금액"
            await s.run()
            now = await s.version(waiting["doc_id"])
            assert (now["version_status"], now["raw_markdown"]) == ("active", waiting["raw_markdown"])
        again = await s.accepted("글.md", text.encode(), "company_admin", title=title, mode="new_version", doc_id=waiting["doc_id"])
        await s.run()
        assert (await s.result(again["job_id"]))["result_code"] == "SKIP:UNCHANGED"  # 승인한 문서를 다시 올려도 새 검수 판이 생기지 않음
    on_site(go)


HARD = ("## 제1조(담당) 🙂🧑‍💻\n\n"
        + unicodedata.normalize("NFD", "담당자의 연락처는") + " 010-2345-6789, 010-3456-7890 이다 👍🏽 계좌 110-234-567890\n\n"
        "| 성명 | 앞 | 뒤 |\n|---|---|---|\n| 홍길동 🙂 | 900101 | 1234567 |\n\n전화 010\n4567 8901\n\n끝이다.\n")


@pytest.mark.parametrize("form", ["md", "docx"])
def test_the_review_screen_points_at_each_place(on_site, form):  # noqa: F811
    """이모지 · 풀어쓴 한글 뒤, 한 줄에 여럿, 표의 칸과 줄로 갈라진 번호."""
    data = HARD if form == "md" else docx("제1조(담당) 🙂 연락처는 010-2345-6789, 010-3456-7890 이다", tbl(("성명", "앞", "뒤"), ("홍길동 🙂", "900101", "1234567")))
    want = {"md": ["010-2345-6789", "010-3456-7890", "110-234-567890", "900101 | 1234567", "010\n4567 8901"], "docx": ["010-2345-6789", "010-3456-7890", "900101 | 1234567"]}[form]

    async def go(s):
        got, waiting = await uploaded(s, data, f"글.{form}")
        assert [words for _, words in await findings(s.owner, waiting["version_id"])] == want
        diff = (await s.call("GET", f"/{got['doc_id']}/versions/{waiting['version_id']}/diff")).json()
        body = waiting["raw_markdown"].split("\n---\n", 1)[1].split("\n")
        assert [one["text"][one["start"]:one["end"]] for one in diff["findings"]] == want
        for one in diff["findings"]:
            lines = one["text"].split("\n")
            assert body[one["line"] - 1:one["line"] - 1 + len(lines)] == lines
        assert (await decide(s, waiting, "reject", reason="번호를 지움")).status_code == 200
        gone = (await s.version(got["doc_id"]))["raw_markdown"]
        assert len(gone) == len(waiting["raw_markdown"]) and gone.count("\n") == waiting["raw_markdown"].count("\n") and "| ●●●●●● | ●●●●●●● |" in gone
        assert not any(number in gone for number in ("2345", "3456", "567890", "900101", "4567"))
    on_site(go)


def test_a_place_in_the_title_has_no_line(on_site):  # noqa: F811
    async def go(s):
        for title in ("홍길동 연봉 5200만원 통지", "홍길동: 연봉 5200만원 통지"):
            got, waiting = await uploaded(s, "## 제1조\n\n본문이다.\n", "글.md", title=title)
            [one] = (await s.call("GET", f"/{got['doc_id']}/versions/{waiting['version_id']}/diff")).json()["findings"]
            assert (one["kind"], one["line"], one["text"][one["start"]:one["end"]]) == ("salary", None, "5200만원") and one["text"].startswith("title: ")
    on_site(go)


def test_an_amount_in_the_title_of_a_new_document_is_gone_after_the_rejection(on_site):  # noqa: F811
    async def go(s):
        title, body, words = "홍길동: 연봉 5200만원 통지", "## 제1조\n\n본문이다.\n", ("5200만원",)
        _, waiting = await uploaded(s, body, "글.md", title=title)
        assert await tables_with(s.owner, words) == {"document", "document_version"}  # 제목의 사본은 여기뿐. 색인의 낱말은 조각과 함께 지워짐
        assert (await decide(s, waiting, "reject", reason="금액을 지움")).status_code == 200
        assert await tables_with(s.owner, words) == set() and not await s.owner.fetchval("SELECT count(*) FROM chunk_history")
        assert (await s.call("GET", f"/{waiting['doc_id']}")).json()["title"] == "홍길동: 연봉 ●●●●●● 통지"

        _, fixed = await uploaded(s, body.replace("본문", "고친 본문"), "글.md", title="홍산 통지", mode="new_version", doc_id=waiting["doc_id"])
        assert fixed["version_status"] == "active" and (await s.call("GET", f"/{waiting['doc_id']}")).json()["title"] == "홍산 통지"
        _, again = await uploaded(s, body, "글.md", title=title, mode="new_version", doc_id=waiting["doc_id"])
        assert again["version_status"] == "pending_review" and (await decide(s, again, "reject", reason="금액을 지움")).status_code == 200
        assert (await s.call("GET", f"/{waiting['doc_id']}")).json()["title"] == "홍산 통지" and await tables_with(s.owner, words) == set()
    on_site(go)


def test_the_header_is_reviewed_and_hidden_like_the_body(on_site):  # noqa: F811
    """제목 · 장 이름 · 출처. 접수는 막지도 알리지도 않고, 반려하면 판의 출처 두 칸과 문서의 제목까지 남지 않음."""
    values = {"title": "담당 900101-1234567 안내", "chapter_name": "계좌 110-234-567890", "source_org": "재무팀 010-2345-6789", "source_url": "https://a.test/?tel=010-3456-7890"}
    words = ("1234567", "567890", "2345-6789", "3456-7890")

    async def go(s):
        _, waiting = await uploaded(s, "## 제1조\n\n본문이다.\n", "글.md", **values)
        assert waiting["version_status"] == "pending_review" and await tables_with(s.owner, words) == {"document", "document_version", "chunk_history"}  # 조각에는 색인의 낱말로
        assert [found for _, found in await findings(s.owner, waiting["version_id"])] == ["900101-1234567", "110-234-567890", "010-2345-6789", "010-3456-7890"]
        assert (await decide(s, waiting, "reject", reason="번호를 지움")).status_code == 200
        gone = await s.version(waiting["doc_id"])
        assert await tables_with(s.owner, words) == set()
        assert (gone["source_org"], gone["source_url"]) == ("재무팀 ●●●-●●●●-●●●●", "https://a.test/?tel=●●●-●●●●-●●●●")
        assert (await s.call("GET", f"/{waiting['doc_id']}")).json()["title"] == "담당 ●●●●●●-●●●●●●● 안내"
    on_site(go)


def test_a_title_in_another_form_of_letters_is_found_and_hidden(on_site):  # noqa: F811
    """풀어 쓴 한글(맥의 파일 이름), 탭으로 갈라진 번호. 찾은 글과 저장한 글이 같아야 반려한 뒤 문서의 제목과 출처에도 남지 않음."""
    async def go(s):
        apart = unicodedata.normalize("NFD", "홍길동 과장 연봉 5,200만원 안내")
        for n, (values, words, shown) in enumerate((({"title": apart}, "5,200", "홍길동 과장 연봉 ●●●●●●● 안내"), ({"title": "담당 900101\t1234567 안내", "source_org": "재무팀 900101\t1234567"}, "1234567", "담당 ●●●●●● ●●●●●●● 안내"))):
            _, waiting = await uploaded(s, f"## 제{n}조\n\n본문이다.\n", "글.md", **values)
            assert waiting["version_status"] == "pending_review" and "document" in await tables_with(s.owner, (words,))
            assert (await decide(s, waiting, "reject", reason="지움")).status_code == 200
            assert await tables_with(s.owner, (words,)) == set() and (await s.call("GET", f"/{waiting['doc_id']}")).json()["title"] == shown
    on_site(go)


def test_the_pay_of_an_employee_waits_for_a_reader_whatever_follows_the_name(on_site):  # noqa: F811
    async def go(s):
        await s.owner.execute("INSERT INTO user_account (login_id, name, employee_no, requested_dept_code, role, status)"
                              " SELECT 'p' || n, name, 'H19011' || n, 'HR', 'employee', 'inactive' FROM unnest(ARRAY['김민지', '옥정수', '박지성']) WITH ORDINALITY AS t(name, n)")
        for n, text in enumerate(("김민지의 내년도 연봉은 5,200만 원으로 한다.", "옥정수에 대한 월 급여는 3,050,000원이다.", "박지성은 월 412만 원을 받는다.", "성과급 700만 원은 옥정수로 확정한다.", "H190111의 연봉은 5,200만 원이다.")):
            _, waiting = await uploaded(s, f"## 제{n}조\n\n{text}\n", "글.md", title=f"인사위원회 회의록 {n}")
            assert waiting["version_status"] == "pending_review", text
    on_site(go)


def test_two_amounts_in_a_title_are_both_gone_after_the_rejection(on_site):  # noqa: F811
    """하나가 다른 것의 꼬리: 짧은 것을 먼저 가리면 긴 것의 앞자리가 남음."""
    async def go(s):
        _, waiting = await uploaded(s, "## 제1조\n\n본문이다.\n", "글.md", title="홍길동 연봉 5,200만원, 상여 200만원 안내")
        assert [words for _, words in await findings(s.owner, waiting["version_id"])] == ["5,200만원", "200만원"]
        assert (await decide(s, waiting, "reject", reason="금액을 지움")).status_code == 200
        assert (await s.call("GET", f"/{waiting['doc_id']}")).json()["title"] == "홍길동 연봉 ●●●●●●●, 상여 ●●●●● 안내"
    on_site(go)


def test_the_list_of_staff_tells_whose_amount_it_is(on_site, caplog):  # noqa: F811
    """워커는 직원의 이름과 사번으로 문서를 봄(막힌 계정도). 이름과 사번은 글과 계정 말고 어디에도 남지 않음."""
    caplog.set_level(logging.DEBUG)

    async def go(s):
        await s.owner.execute("INSERT INTO user_account (login_id, name, employee_no, requested_dept_code, role, status) VALUES ('sol', '빛나라', 'K70418', 'HR', 'employee', 'inactive')")
        text = "## 제1조\n\n빛나라에게 1,036,000원을 준다.\n\n## 제2조\n\n대상(사번): K70418 성과급 4,100,000원\n"
        got, waiting = await uploaded(s, text, "글.md")
        assert waiting["convert_warnings"] == ["WARN:SALARY_HIDDEN:1", "WARN:SALARY_LEFT:1"]
        shown = (await s.call("GET", f"/{got['doc_id']}/versions/{waiting['version_id']}/diff")).json()["findings"]
        assert [(one["text"][one["start"]:one["end"]], one["score"]) for one in shown] == [("1,036,000원", 0.3), ("4,100,000원", 0.9)]
        assert await tables_with(s.owner, ("빛나라", "K70418")) == {"user_account", "document_version", "chunk_history"} and not any(word in caplog.text for word in ("빛나라", "K70418"))
        _, plain = await uploaded(s, "## 제1조\n\n과장급 연봉은 5,200만 원이다. 빛나는 1,036,000원\n", "글.md", title="기준")
        assert (plain["version_status"], plain["convert_warnings"]) == ("active", [])
    on_site(go)


def test_lists_of_accounts_and_licences_wait_for_a_reader(on_site):  # noqa: F811
    """낱말이 표의 열 이름에만 있음. 대장의 거래일자 · 금액 · 순번은 걸리지 않음."""
    accounts = docx("제1조(계좌)", tbl(("순번", "거래일자", "은행명", "계좌번호", "입금자명", "입금금액"), ("1", "2026-01-15", "신한", "110-234-567890", "홍길동", "150,000"), ("2", "2026-01-16", "국민은행", "123456-04-123456", "김철수", "98,000")))
    drivers = docx("제1조(운전자)", tbl(("성명", "면허번호", "차량"), ("홍길동", "11-22-333333-44", "승합")))

    spaced = docx("제1조(운전자)", tbl(("성 명", "면 허 번 호", "차 량"), ("홍길동", "11-22-333333-44", "승합")))

    async def go(s):
        for title, data, want in (("계좌 대장", accounts, ["110-234-567890", "123456-04-123456"]), ("운전자 명단", drivers, ["11-22-333333-44"]), ("벌려 쓴 명단", spaced, ["11-22-333333-44"])):
            _, waiting = await uploaded(s, data, title=title)
            assert waiting["version_status"] == "pending_review" and [words for kind, words in await findings(s.owner, waiting["version_id"]) if kind != "salary"] == want
    on_site(go)


def test_the_table_takes_every_kind_the_rules_know(on_site):  # noqa: F811
    async def go(s):
        _, waiting = await uploaded(s)
        for at, kind in enumerate(LABELS):
            await s.owner.execute("INSERT INTO document_pii_finding VALUES ($1, $2, $3, $4, 'rule')", waiting["version_id"], kind, 1000 + at, 1001 + at)
    on_site(go)


def test_a_feedback_is_stored_as_written_unless_the_company_protects_it(on_site):  # noqa: F811
    async def go(s):
        async def told(status, **texts):
            res = await s.admin.post("/api/v1/feedback", json={"feedback_type": "error_report", "question": "출장비 기준은?"} | texts, headers=_as("fin"))
            assert res.status_code == status, res.text
            return res.json()
        stored = "SELECT query_text, answer_snapshot, comment FROM answer_feedback ORDER BY created_at DESC LIMIT 1"
        words = {"question": "900101-1234567 이 맞나요?", "answer": "계좌 110-234-567890", "comment": "홍길동 과장의 연봉은 5,200만 원"}
        assert (await told(201, **words))["warnings"] == [] and list(await s.owner.fetchrow(stored)) == list(words.values())
        s.apps[1].state.settings_snapshot = settings_snapshot(input_pii_policy=parse_setting("input_pii_policy", {"feedback": "protect"}))
        for field in ("question", "answer"):
            assert (await told(400, **{field: words[field]}))["error"]["field"] == field
        assert (await told(201, comment=words["comment"]))["warnings"] == ["WARN:PII_IN_REASON"]
        assert (await s.owner.fetchrow(stored))["comment"] == "홍길동 과장의 연봉은 ●●●●●● ●"
    on_site(go)


@pytest.mark.parametrize("locale", ["C", "und-x-icu"])
def test_the_database_hides_a_rejected_text_exactly_as_the_application_does(with_pool, locale):
    """반려한 판은 DB 트리거가, 나머지는 앱의 `hide` 가 가림. DB 의 `\\s` 는 로캘을 따르므로 두 로캘에서 견줌."""
    letters = "".join(map(chr, (*range(1, 0x180), 0x1680, *range(0x2000, 0x2070), 0x3000, 0xFEFF, 0xFF0D, 0x1F642))) + "가나 각 5,200만 원\r\n| 홍 | 900101 |"

    async def go(pool):
        async with pool.acquire() as conn:
            kept = conn.transaction()
            await kept.start()
            await conn.execute("INSERT INTO document (doc_id, title, doc_type, dept_owner, security_level, allowed_depts) VALUES ('T-HIDE', 't', 'official_policy', 'HR', 'C', '{ALL_EMP}')")
            version = await conn.fetchval("INSERT INTO document_version (doc_id, doc_version, raw_markdown, content_hash, version_status)"
                                          " VALUES ('T-HIDE', 'v1.0', '-', repeat('0', 64), 'pending_review') RETURNING version_id")
            await conn.execute("INSERT INTO document_pii_finding VALUES ($1, 'salary', 0, $2, 'rule')", version, len(letters))
            await conn.execute(f'CREATE TEMP TABLE text_of (version_id uuid, doc_id text, version_status text, source_org text, source_url text, raw_markdown text COLLATE "{locale}")')
            await conn.execute("CREATE TRIGGER t BEFORE UPDATE ON text_of FOR EACH ROW EXECUTE FUNCTION public.fn_hide_rejected_text()")
            await conn.execute("INSERT INTO text_of (version_id, doc_id, version_status, raw_markdown) VALUES ($1, 'T-HIDE', 'pending_review', $2)", version, letters)
            got = await conn.fetchval("UPDATE text_of SET version_status = 'rejected' RETURNING raw_markdown")
            await kept.rollback()
            return got
    got, want = with_pool(go), hide(letters, [Finding("salary", 0, len(letters), 1.0)])
    assert [(hex(ord(a)), b, c) for a, b, c in zip(letters, got, want) if b != c] == [] and len(got) == len(want)
