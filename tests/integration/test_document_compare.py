"""지난 판 비교표를 HTTP 로. 시험 문서는 원문 보기의 표(`test_api_documents.DOC_TABLE`)를 같이 쓰고, 열리고 막히는 것은 원문 보기와 짝지어 봄."""
import json

from requester import headers
from test_api_documents import DOC_TABLE, WHO, _requester, audit_rows, doc_views, docs, hdr, open_doc  # noqa: F401 (고정물)

from rag_api.documents import compare as comparing


async def compare(client, who, doc_id, **params):
    return await client.get(f"/api/v1/documents/{doc_id}/compare", params=params, headers=headers(WHO[who]))


def without_trace(response):
    error = response.json()["error"]
    return response.status_code, {key: value for key, value in error.items() if key != "trace_id"}


async def denials(conn, response):
    trace = response.json()["error"]["trace_id"]
    return [{**json.loads(row["detail"]), "trace_id": None} for row in await audit_rows(conn, trace)]


def test_every_version_opens_and_is_refused_like_the_document_view(api):
    async def run(client, conn):
        opened = set()
        for doc_id in (*DOC_TABLE, "V-NOPE"):
            tags = [version["tag"] for version in DOC_TABLE[doc_id][5] if not version["current"]] if doc_id in DOC_TABLE else []
            for tag in (*tags, "v9.9"):
                for who in WHO:
                    label = (doc_id, tag, who)
                    seen, found = await open_doc(client, who, doc_id, doc_version=tag), await compare(client, who, doc_id, doc_version=tag)
                    assert found.status_code == seen.status_code, label
                    if seen.status_code != 200:
                        assert without_trace(found) == without_trace(seen), label
                        assert await denials(conn, found) == await denials(conn, seen), label
                        assert not await doc_views(conn, found.json()["error"]["trace_id"]), label
                        continue
                    body, current = found.json(), (await open_doc(client, who, doc_id)).json()
                    assert "".join(h["text"] for h in body["hunks"] if h["op"] != "insert") == seen.json()["body"], label
                    assert "".join(h["text"] for h in body["hunks"] if h["op"] != "delete") == current["body"], label
                    assert found.headers["cache-control"] == "private, no-store"
                    opened.add(label)
        assert ("V-PUB", "v1.0", "anonymous") in opened and ("V-ALL", "v2.0", "hr") in opened and ("V-ALL", "v2.0", "fin") not in opened
        assert not {label for label in opened if label[1] in ("v0.9", "v9.9") or label[0] == "V-PEND"}
    api(run)


def test_the_answer_names_both_versions_and_leaves_one_view(api):
    async def run(client, conn):
        found = await compare(client, "hr", "V-ALL", doc_version="v2.0")
        body = found.json()
        assert (body["doc_id"], body["title"]) == ("V-ALL", "제목#V-ALL")
        base, target = body["base"], body["target"]
        assert [base[key] for key in ("doc_version", "effective_from", "effective_to", "is_current", "version_badge")] == ["v2.0", "2026-03-01", "2026-05-31", False, "previous"]
        assert [target[key] for key in ("doc_version", "effective_from", "effective_to", "is_current", "version_badge")] == ["v3.0", "2026-06-01", None, True, None]
        assert {"op": "delete", "text": "판 v2.0\n"} in body["hunks"] and {"op": "insert", "text": "판 v3.0\n"} in body["hunks"]
        row, = await doc_views(conn, body["trace_id"])
        assert json.loads(row["detail"]) == {"doc_id": "V-ALL", "version_id": base["version_id"], "doc_version": "v2.0", "security_level": "C",
                                             "via": "compare", "other_dept": False, "compared_with": "v3.0", "trace_id": body["trace_id"]}
    api(run)


def test_the_current_version_a_missing_version_and_an_unknown_document(api):
    async def run(client, conn):
        refused = await compare(client, "fin", "V-ALL", doc_version="v3.0")
        assert refused.status_code == 422 and "현행" in refused.json()["error"]["message"]
        assert not await doc_views(conn, refused.json()["error"]["trace_id"])
        assert (await compare(client, "fin", "V-ALL")).status_code == 422
        # 볼 수 없는 문서의 현행 판은 422 가 아니라 원문 보기와 같은 답(422 면 그 판이 있다고 알려 줌)
        assert (await compare(client, "fin", "V-HR2", doc_version="v1.0")).status_code == 404
        assert (await compare(client, "fin", "V-NARROW", doc_version="v2.0")).status_code == 403
    api(run)


def test_the_recorded_grade_is_the_stricter_one_and_grade_a_stays_closed(api):
    async def run(client, conn):
        async def level_of(who, level_now, level_then, *, depts="HR"):
            await conn.execute("UPDATE document SET security_level = $1 WHERE doc_id = 'V-NARROW'", level_now)
            await conn.execute("UPDATE document_version SET raw_markdown = $1 WHERE doc_id = 'V-NARROW' AND doc_version = 'v1.0'",
                               f"---\nallowed_depts: [{depts}]\nsecurity_level: {level_then}\n---\n이전 본문\n")
            found = await compare(client, who, "V-NARROW", doc_version="v1.0")
            if found.status_code != 200:
                (denied,) = await denials(conn, found)
                return found.status_code, denied["reason"]
            row, = await doc_views(conn, found.json()["trace_id"])
            return found.status_code, json.loads(row["detail"])["security_level"]
        try:
            await conn.execute("UPDATE document SET is_discoverable = false WHERE doc_id = 'V-NARROW'")
            assert await level_of("hr", "B", "C") == (200, "B")
            assert await level_of("hr", "B", "A") == (200, "A")
            assert await level_of("hr", "A", "B") == (200, "A")
            assert await level_of("admin", "B", "A") == (404, "dept_forbidden")
            await conn.execute("UPDATE document SET allowed_depts = ARRAY['HR', 'PLN'] WHERE doc_id = 'V-NARROW'")
            assert await level_of("pln_sls", "B", "A", depts="HR, PLN") == (404, "grade_a_denied")  # 지금은 B급, 지난 판이 A급
        finally:
            await conn.execute("UPDATE document SET security_level = 'B', allowed_depts = ARRAY['HR'], is_discoverable = true WHERE doc_id = 'V-NARROW'")
            await conn.execute("UPDATE document_version SET raw_markdown = $1 WHERE doc_id = 'V-NARROW' AND doc_version = 'v1.0'", hdr("V-NARROW", "ALL_EMP") + "본문\n")
    api(run)


def test_a_text_too_tangled_to_line_up_comes_in_one_piece(api, monkeypatch):
    """줄 단위로 못 견준 것을 화면이 알림. 글은 그대로 다 옴."""
    async def run(client, conn):
        found = (await compare(client, "hr", "V-ALL", doc_version="v2.0")).json()
        assert found["is_coarse"] is False
        monkeypatch.setattr(comparing, "MAX_STEPS", 1)
        coarse = (await compare(client, "hr", "V-ALL", doc_version="v2.0")).json()
        assert coarse["is_coarse"] is True and {hunk["op"] for hunk in coarse["hunks"]} >= {"delete", "insert"}
        for left_out in ("insert", "delete"):
            assert "".join(h["text"] for h in coarse["hunks"] if h["op"] != left_out) == "".join(h["text"] for h in found["hunks"] if h["op"] != left_out)
    api(run)
