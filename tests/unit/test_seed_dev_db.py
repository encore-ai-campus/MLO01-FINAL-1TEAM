"""개발 DB 시드가 원문(raw_markdown)을 경계 계약 5.1 모양으로 넣는지(원문 보기가 개발 DB 에서 되게), v2.1 입력을 맞추는지. DB·임베딩 없이 함수만.
문서 값은 모두 시험용 합성 값."""
import pytest
import yaml
from seed_dev_db import (EmbedCache, blank, conflict_rows, graph_edges, header_row, law_header, pair_versions, read_bodies,
                         read_body, render_raw)

from rag_api.documents.service import header_allows, locate, split_header

ROW = {"doc_id": "T-DOC-008", "title": "시험 규정: 작성 및 정산", "doc_type": "official_policy", "source_tier": 1,
       "knowledge_pack": "it_service", "chapter_id": "ch99", "chapter_name": "시험 장 이름", "dept_owner": "FIN",
       "allowed_depts": ["FIN", "HR"], "effective_from": "2026-12-01", "source_org": "", "source_url": "",
       "classification_method": "manual_frontmatter", "version_tag": "v1.1"}
SOURCE = '---\ndoc_id: "T-DOC-008"\ntitle: "시험 규정"\nversion_tag: "v1.1"\nallowed_depts: ["FIN"]\n---\n\n# 제목\n\n### 제1조\n본문\n'


def test_read_body_drops_header_normalizes_newlines_and_strips(tmp_path):
    path = tmp_path / "a.md"
    path.write_bytes(SOURCE.replace("\n", "\r\n").encode())  # 정제 원문 중에는 CRLF 도 있음
    assert read_body(path) == "# 제목\n\n### 제1조\n본문"
    (tmp_path / "b.md").write_text("머리말 없는 글 \n", encoding="utf-8")
    assert read_body(tmp_path / "b.md") == "머리말 없는 글"


def test_read_bodies_follows_each_rows_relative_path(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "new.md").write_text(SOURCE, encoding="utf-8")
    (tmp_path / "x" / "old.md").write_text("---\ndoc_id: T-DOC-008\n---\n옛 판\n", encoding="utf-8")
    docs = [{"relative_path": "x/new.md"}, {"relative_path": "x/old.md"}]
    assert read_bodies(tmp_path, docs) == ["# 제목\n\n### 제1조\n본문", "옛 판"]  # 행 순서대로
    with pytest.raises(FileNotFoundError):
        read_bodies(tmp_path, [*docs, {"relative_path": "x/없음.md"}])


def test_read_body_of_a_missing_file_fails_loudly(tmp_path):
    with pytest.raises(FileNotFoundError):  # main 이 DB 에 붙기 전에 이렇게 멈춤
        read_body(tmp_path / "없는 파일.md")


def test_render_raw_has_contract_5_1_header_that_the_viewer_reads_back(tmp_path):
    path = tmp_path / "a.md"
    path.write_text(SOURCE, encoding="utf-8")
    body = read_body(path)
    raw = render_raw(ROW, body)
    meta, rest = split_header(raw)
    assert rest == body  # 뷰어가 머리말을 떼면 정제 본문 그대로
    assert list(meta) == ["doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner",
                          "allowed_depts", "security_level", "effective_from", "source_org", "source_url", "classification_method",
                          "confidence_score", "review_reason", "step_prev", "step_next", "required_form_id"]  # 5.1 의 19키·순서
    assert (meta["security_level"], meta["step_prev"], meta["step_next"], meta["required_form_id"]) == ("B", [], [], None)  # 부서 둘 → B
    assert meta["title"] == "시험 규정: 작성 및 정산" and meta["allowed_depts"] == ["FIN", "HR"] and meta["effective_from"] == "2026-12-01"
    assert meta["source_org"] is None and meta["source_url"] is None and meta["review_reason"] is None
    assert len(raw) - len(rest) > 250  # 판 목록이 본문 앞부분만 읽어도 머리말이 닫히는 길이대
    # 이전 판 열람 판정이 이 머리말로 되는지
    assert header_allows(raw[:4096], ["PUBLIC", "ALL_EMP", "FIN"]) and not header_allows(raw[:4096], ["PUBLIC", "ALL_EMP", "LGL"])


def test_render_raw_writes_level_and_rule_edge_keys_from_the_row():
    row = {**ROW, "allowed_depts": ["ALL_EMP"], "step_prev": ["T-DOC-007"], "step_next": ["T-DOC-009"], "required_form_id": "T-FORM-1"}
    meta = split_header(render_raw(row, "본문"))[0]
    assert (meta["security_level"], meta["step_prev"], meta["step_next"], meta["required_form_id"]) == (
        "C", ["T-DOC-007"], ["T-DOC-009"], "T-FORM-1")
    assert split_header(render_raw({**row, "security_level": "A"}, "본문"))[0]["security_level"] == "A"  # 머리말 값이 앞섬


def test_render_raw_is_valid_yaml_for_awkward_values():
    raw = render_raw({**ROW, "title": 'He said "x": #1 [a]', "source_org": "(주) 사내: 제정", "allowed_depts": ["ALL_EMP"]}, "본문")
    head = raw.split("---\n")[1]
    assert yaml.safe_load(head)["title"] == 'He said "x": #1 [a]' and split_header(raw)[0]["source_org"] == "(주) 사내: 제정"


def test_chunk_text_is_found_in_rendered_body_after_locate(tmp_path):
    path = tmp_path / "a.md"
    path.write_text(SOURCE, encoding="utf-8")
    body = split_header(render_raw(ROW, read_body(path)))[1]
    assert locate(body, "본문") in body


# --- v2.1 입력(12-01 통합 전달) 맞추기 ---


def doc(doc_id, current, path="a.md", **kw):
    return {"doc_id": doc_id, "current_version_id": current, "relative_path": path, **kw}


def test_pair_versions_matches_the_old_file_row_to_the_leftover_version():
    """IT-OPS-013 모양: 문서 행 둘(현행·구버전 파일, 구버전은 current_version_id 빈 값), 버전 둘."""
    docs = [doc("D1", "v-1"), doc("D2", "v-2new", "new.md"), doc("D2", "", "old.md")]
    versions = [{"version_id": "v-1", "doc_id": "D1"}, {"version_id": "v-2new", "doc_id": "D2"}, {"version_id": "v-2old", "doc_id": "D2"}]
    pairs = pair_versions(docs, versions)
    assert {k: v["relative_path"] for k, v in pairs.items()} == {"v-1": "a.md", "v-2new": "new.md", "v-2old": "old.md"}


@pytest.mark.parametrize("docs, versions", [
    ([doc("D1", "v-x")], [{"version_id": "v-1", "doc_id": "D1"}]),                       # 없는 버전을 가리킴
    ([doc("D1", "v-1")], [{"version_id": "v-1", "doc_id": "D2"}]),                       # 다른 문서의 버전
    ([doc("D1", "v-1"), doc("D1", ""), doc("D1", "")],
     [{"version_id": "v-1", "doc_id": "D1"}, {"version_id": "v-2", "doc_id": "D1"}, {"version_id": "v-3", "doc_id": "D1"}]),  # 짝이 둘 이상
    ([doc("D1", "v-1")], [{"version_id": "v-1", "doc_id": "D1"}, {"version_id": "v-2", "doc_id": "D1"}]),  # 짝 없는 버전
])
def test_pair_versions_refuses_ambiguous_or_broken_rows(docs, versions):
    with pytest.raises(ValueError):
        pair_versions(docs, versions)


def test_header_row_takes_db_values_over_the_source_header():
    """정제 원문 머리말은 장·단계·필수 양식을 주고, DB 에 넣는 값(문서 행·버전 행)이 겹치는 키를 덮음."""
    front = {"doc_id": "D1", "title": "옛 제목", "chapter_id": "ch09", "chapter_name": "장", "step_next": ["D2"],
             "required_form_id": "F1", "allowed_depts": ["HR"], "effective_from": "2020-01-01"}
    d = {"doc_id": "D1", "title": "새 제목", "doc_type": "official_policy", "source_tier": 1, "knowledge_pack": "base",
         "dept_owner": "HR", "allowed_depts": ["ALL_EMP"], "security_level": "C", "classification_method": "manual_frontmatter"}
    v = {"effective_from": "2026-01-01", "source_org": "사내", "source_url": ""}
    row = header_row(d, v, front)
    assert (row["title"], row["allowed_depts"], row["security_level"], row["effective_from"]) == ("새 제목", ["ALL_EMP"], "C", "2026-01-01")
    assert (row["chapter_id"], row["step_next"], row["required_form_id"]) == ("ch09", ["D2"], "F1")
    meta = split_header(render_raw(row, "본문"))[0]
    assert (meta["chapter_id"], meta["security_level"], meta["source_url"], meta["step_next"]) == ("ch09", "C", None, ["D2"])


def test_law_header_reads_the_chapter_between_known_title_and_path():
    lc = {"law_chunk_id": "L::v1::c001", "section_path": "제1장 > 제1조 (목적 | 정의)", "content": "본문"}
    lc["embed_text"] = "[[법령 원문] 시험법 | ch01 정관·기획·감사 | 제1장 > 제1조 (목적 | 정의)]\n본문"
    assert law_header(lc, "[법령 원문] 시험법") == ("ch01", "정관·기획·감사")  # 경로에 ` | ` 가 있어도
    with pytest.raises(ValueError):
        law_header({**lc, "content": "다른 본문"}, "[법령 원문] 시험법")
    with pytest.raises(ValueError):
        law_header(lc, "다른 제목")


def test_graph_edges_from_steps_form_and_both_conflict_directions():
    conflicts = conflict_rows([
        {"source_doc_id": "A", "target_doc_id": "B", "clause_pair": "a3 ↔ b2", "priority_rule": "B 우선"},
        {"source_doc_id": "B", "target_doc_id": "A", "clause_pair": "b2 ↔ a3", "priority_rule": "B 우선"}])
    head = {"A": {"doc_id": "A", "title": "가", "version_id": "va", "allowed_depts": ["ALL_EMP"], "security_level": "C",
                  "step_next": ["B"], "required_form_id": "F"},
            "B": {"doc_id": "B", "title": "나", "version_id": "vb", "allowed_depts": ["HR"], "security_level": "B"}}
    rows = graph_edges(head, conflicts)
    assert [(r[0], r[1], r[3], r[6], r[7], r[8]) for r in rows] == [
        ("precedes", "A", "B", "A", "va", "C"), ("requiresForm", "A", "F", "A", "va", "C"),
        ("conflictsWith", "A", "B", "A", "va", "C"), ("conflictsWith", "B", "A", "B", "vb", "B")]
    assert rows[2][4] == "나" and rows[1][4] == "F"  # 이름은 가리키는 문서 제목, 없는 문서면 키
    assert yaml.safe_load(rows[3][5]) == {"clause_pair": "b2 ↔ a3", "priority_rule": "B 우선"}


def test_blank_turns_empty_strings_into_null_only():
    assert (blank(""), blank(None), blank("x"), blank(0), blank(False)) == (None, None, "x", 0, False)


def test_embed_cache_reuses_vectors_across_runs(tmp_path):
    class Client:
        def __init__(self):
            self.seen = []

        def embed_passages(self, texts):
            self.seen += texts
            return [[float(len(t))] for t in texts]
    path = tmp_path / "cache.jsonl"
    first = Client()
    assert EmbedCache(str(path)).embed(first, ["가", "나나", "가"], "시험") == [[1.0], [2.0], [1.0]]
    assert first.seen == ["가", "나나"]  # 같은 글은 한 번만
    again = Client()
    assert EmbedCache(str(path)).embed(again, ["나나", "다다다"], "시험") == [[2.0], [3.0]]
    assert again.seen == ["다다다"]  # 파일에 있는 것은 다시 계산하지 않음
    assert EmbedCache(None).embed(Client(), ["가"], "시험") == [[1.0]]  # 캐시 없이도 됨
