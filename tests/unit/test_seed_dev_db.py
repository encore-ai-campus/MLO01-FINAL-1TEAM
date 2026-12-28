"""개발 DB 시드가 원문(raw_markdown)을 경계 계약 5.1 모양으로 넣는지(원문 보기가 개발 DB 에서 되게), v2.1 입력을 맞추는지. DB·임베딩 없이 함수만.
문서 값은 모두 시험용 합성 값."""
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import traceback
from dataclasses import fields

import pytest
import yaml

import seed_dev_db
from seed_dev_db import (EmbedCache, Inputs, blank, conflict_rows, create_db, graph_edges, header_row, law_header,
                         load_concept_terms, load_yaml, main, pair_versions, render_raw, reset_refusal)

from readers import sees
from rag_api.documents.service import locate
from rag_shared import tokenize
from rag_shared.policy.document_view import can_view_version
from rag_shared.version_header import header_or_empty, parse_source, split_header

ROW = {"doc_id": "T-DOC-008", "title": "시험 규정: 작성 및 정산", "doc_type": "official_policy", "source_tier": 1,
       "knowledge_pack": "it_service", "chapter_id": "ch99", "chapter_name": "시험 장 이름", "dept_owner": "FIN",
       "allowed_depts": ["FIN", "HR"], "effective_from": "2026-12-01", "source_org": "", "source_url": "",
       "classification_method": "manual_frontmatter", "version_tag": "v1.1"}
SOURCE = '---\ndoc_id: "T-DOC-008"\ntitle: "시험 규정"\nversion_tag: "v1.1"\nallowed_depts: ["FIN"]\n---\n\n# 제목\n\n### 제1조\n본문\n'


def test_render_raw_has_contract_5_1_header_that_the_viewer_reads_back():
    body = parse_source(SOURCE)[1]
    raw = render_raw(ROW, body)
    meta, rest = split_header(raw)
    assert rest == body  # 뷰어가 머리말을 떼면 정제 본문 그대로
    assert list(meta) == ["doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner",
                          "allowed_depts", "security_level", "effective_from", "source_org", "source_url", "classification_method",
                          "confidence_score", "review_reason", "step_prev", "step_next", "required_form_id", "glossary_terms"]  # 5.1 의 20키·순서
    assert (meta["security_level"], meta["step_prev"], meta["step_next"], meta["required_form_id"]) == ("B", [], [], None)  # 부서 둘 → B
    assert meta["title"] == "시험 규정: 작성 및 정산" and meta["allowed_depts"] == ["FIN", "HR"] and meta["effective_from"] == "2026-12-01"
    assert meta["source_org"] is None and meta["source_url"] is None and meta["review_reason"] is None
    assert len(raw) - len(rest) > 250  # 판 목록이 본문 앞부분만 읽어도 머리말이 닫히는 길이대
    # 이전 판 열람 판정이 이 머리말로 되는지
    head = header_or_empty(raw[:4096])
    assert can_view_version(sees(("FIN",), ()), head, "C") and not can_view_version(sees(("LGL",), ()), head, "C")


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


def test_chunk_text_is_found_in_rendered_body_after_locate():
    body = split_header(render_raw(ROW, parse_source(SOURCE)[1]))[1]
    assert locate(body, "본문") in body


# --- v2.1 입력(12-01 통합 전달) 맞추기 ---


def doc(doc_id, current, path="a.md", **kw):
    return {"doc_id": doc_id, "current_version_id": current, "relative_path": path, **kw}


def ver(version_id, doc_id, status="active"):
    return {"version_id": version_id, "doc_id": doc_id, "version_status": status}


def test_pair_versions_matches_the_old_file_row_to_the_leftover_version():
    """IT-TST-001 모양: 문서 행 둘(현행·구버전 파일, 구버전은 current_version_id 빈 값), 버전 둘."""
    docs = [doc("D1", "v-1"), doc("D2", "v-2new", "new.md"), doc("D2", "", "old.md")]
    versions = [ver("v-1", "D1"), ver("v-2new", "D2"), ver("v-2old", "D2", "archived")]
    pairs = pair_versions(docs, versions)
    assert {k: v["relative_path"] for k, v in pairs.items()} == {"v-1": "a.md", "v-2new": "new.md", "v-2old": "old.md"}


@pytest.mark.parametrize("docs, versions", [
    ([doc("D1", "v-x")], [ver("v-1", "D1")]),                                            # 없는 버전을 가리킴
    ([doc("D1", "v-1")], [ver("v-1", "D2")]),                                            # 다른 문서의 버전
    ([doc("D1", "v-1"), doc("D1", ""), doc("D1", "")], [ver("v-1", "D1"), ver("v-2", "D1"), ver("v-3", "D1")]),  # 짝이 둘 이상
    ([doc("D1", "v-1")], [ver("v-1", "D1"), ver("v-2", "D1")]),                          # 짝 없는 버전
    ([doc("D1", "v-1", "a.md"), doc("D1", "v-1", "b.md")], [ver("v-1", "D1")]),           # 같은 현행 판을 가리키는 행 둘
    ([doc("D1", "v-1", "a.md"), doc("D1", "v-2", "b.md")], [ver("v-1", "D1"), ver("v-2", "D1")]),  # 한 문서에 현행 행 둘
    ([doc("D1", "v-1")], [ver("v-1", "D1", "archived")]),                                # 현행이 archived 판
    ([doc("D1", "v-1")], [ver("v-1", "D1", "pending_review")]),                          # 현행이 active 아닌 다른 판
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
        ("conflictsWith", "A", "B", "A", None, "C"), ("conflictsWith", "B", "A", "B", None, "B")]
    assert rows[0][4] == "나" and rows[1][4] == "F"  # 이름은 가리키는 문서 제목, 없는 문서면 키
    assert [r[10] for r in rows] == ["rule", "rule", "manual", "manual"] and rows[2][4] == "B"  # 화면에서 등록한 쌍과 같은 꼴
    assert yaml.safe_load(rows[3][5]) == {"clause_pair": "b2 ↔ a3"}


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
    assert EmbedCache(str(path), "m1").embed(first, ["가", "나나", "가", "가나다"], "시험") == [[1.0], [2.0], [1.0], [3.0]]
    assert first.seen == ["가", "나나", "가나다"]  # 같은 글은 한 번만(첫 글자가 같아도 다른 글은 따로)
    again = Client()
    assert EmbedCache(str(path), "m1").embed(again, ["나나", "다다다"], "시험") == [[2.0], [3.0]]
    assert again.seen == ["다다다"]  # 파일에 있는 것은 다시 계산하지 않음
    assert EmbedCache(None, "m1").embed(Client(), ["가"], "시험") == [[1.0]]  # 캐시 없이도 됨
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[0]) == {"model": "m1"}


def test_embed_cache_of_another_model_or_without_a_model_line_is_refused(tmp_path):
    path = tmp_path / "cache.jsonl"
    EmbedCache(str(path), "m1")
    with pytest.raises(ValueError):
        EmbedCache(str(path), "m2")  # 옛 모델 벡터를 조용히 쓰지 않음
    old = tmp_path / "old.jsonl"
    old.write_text(json.dumps(["k", [1.0]]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        EmbedCache(str(old), "m1")  # 모델 줄이 없는 캐시


# --- 입력 맞추기(Inputs) 전체 경로: IT-TST-001 모양의 합성 입력(문서 2개·행 3·판 3, 법령 조각 1) ---
class ClippedText(str):
    pass


class PackDumper(yaml.SafeDumper):
    pass


PackDumper.add_representer(ClippedText, lambda dumper, value: dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|"))


def _row(doc_id, current, path, title):
    return {"doc_id": doc_id, "title": title, "doc_type": "official_policy", "source_tier": 1, "knowledge_pack": "base",
            "dept_owner": "HR", "security_level": "C", "allowed_depts": ["ALL_EMP"], "classification_method": "manual_frontmatter",
            "is_admin_review_needed": False, "review_reason": "", "is_discoverable": False, "replaced_by_doc_id": "",
            "sync_quarter": "2026-Q4", "last_verified_at": "", "current_version_id": current, "updated_at": "2026-12-01T06:17:35Z",
            "relative_path": path, "chunk_count": 1}


def _version(version_id, doc_id, tag, status, body):
    return {"version_id": version_id, "doc_id": doc_id, "doc_version": tag, "version_status": status, "effective_from": "2026-01-01",
            "effective_to": "", "source_org": "사내", "source_url": "", "raw_markdown": ClippedText(body + "\n"),
            "content_hash": "0" * 64, "chunk_archive_uri": f"s3://fixture/{version_id}.json"}


def _source(doc_id, title, version_key, tag, chapter_name, body, step_next=()):
    nxt = ", ".join(f'"{s}"' for s in step_next)
    return (f'---\ndoc_id: "{doc_id}"\ntitle: "{title}"\nchapter_id: "ch01"\nchapter_name: "{chapter_name}"\n'
            f'allowed_depts: ["ALL_EMP"]\nstep_next: [{nxt}]\n{version_key}: "{tag}"\n---\n\n{body}\n')


def _chunk(doc_id, tag, version_id, title, content):
    return {"chunk_id": f"{doc_id}::{tag}::c001", "doc_id": doc_id, "title": title, "chapter_id": "ch01", "chapter_name": "규정 장",
            "section_path": "제1조", "content": ClippedText(content + "\n"),
            "embed_text": ClippedText(f"[{title} | ch01 규정 장 | 제1조]\n{content}\n"),
            "chunk_index": "1", "version_id": version_id}


def write_inputs(root, edit=lambda files: None):
    """합성 입력을 root 에 씀. `edit` 이 파일 내용(dict)을 고친 뒤 씀. (rag_ready_v2 폴더, 정제 원문 뿌리, 충돌 파일)."""
    files = {
        "documents_v2.yaml": [_row("T-A-001", "va1", "refined_docs/a.md", "가 규정"),
                              _row("T-B-002", "vb2", "refined_docs/b.md", "나 규정"),
                              _row("T-B-002", "", "refined_docs/b_v0.9_archived.md", "나 규정")],
        "document_versions_v2.yaml": [_version("va1", "T-A-001", "v1.0", "active", "가 본문"),
                                      _version("vb2", "T-B-002", "v1.0", "active", "나 새 본문\n둘째 줄"),
                                      _version("vb1", "T-B-002", "v0.9", "archived", "나 옛 본문")],  # 구버전이 뒤
        "chunks_v2.yaml": [_chunk("T-A-001", "v1.0", "va1", "가 규정", "가 본문"), _chunk("T-B-002", "v1.0", "vb2", "나 규정", "나 새 본문")],
        "ontology_concepts_v2.yaml": [{"concept_id": "CON-T-1", "dept_owner": "COMMON", "canonical_term": "가나다라", "synonyms": [], "dict_version": "v9",
                                       "status": "approved", "is_active": True},
                                      {"concept_id": "CON-T-2", "dept_owner": "HR", "canonical_term": "마바사아", "synonyms": [], "dict_version": "v8",
                                       "status": "candidate", "is_active": True},
                                      {"concept_id": "CON-T-3", "dept_owner": "FIN", "canonical_term": "자차카타", "synonyms": [], "dict_version": "v7",
                                       "status": "approved", "is_active": False}],
        "law_reference_v2_1.jsonl": [{"law_version_id": "lv1", "title": "[법령 원문] 시험법", "doc_code": "LAW-T",
                                     "law_version": "v1.0", "content_markdown": "법 본문"}],
        "law_chunk_v2_1.jsonl": [{"law_chunk_id": "LAW-T::v1.0::c001", "law_version_id": "lv1", "section_path": "제1조 (목적 | 정의)",
                                  "doc_code": "LAW-T", "law_version": "v1.0", "chunk_index": 1,
                                  "content": "법 본문", "embed_text": "[[법령 원문] 시험법 | ch01 정관·기획 | 제1조 (목적 | 정의)]\n법 본문"}],
        "conflicts": [{"source_doc_id": "T-A-001", "target_doc_id": "T-B-002", "clause_pair": "a ↔ b", "priority_rule": "b 우선"},
                      {"source_doc_id": "T-B-002", "target_doc_id": "T-A-001", "clause_pair": "b ↔ a", "priority_rule": "b 우선"}],
        "refined_docs/a.md": _source("T-A-001", "가 규정", "version_tag", "v1.0", "규정 장", "가 본문", ["T-B-002"]),
        "refined_docs/b.md": _source("T-B-002", "나 규정", "doc_version", "v1.0", "규정 장", "나 새 본문\n둘째 줄"),  # 새 키, 두 줄(CRLF 가 가운데 남지 않는지)
        "refined_docs/b_v0.9_archived.md": _source("T-B-002", "나 규정", "version_tag", "v0.9", "옛 장", "나 옛 본문"),
    }
    edit(files)
    data, refined = root / "rag_ready_v2", root / "refined"
    (data).mkdir()
    (refined / "refined_docs").mkdir(parents=True)
    for name, value in files.items():
        if name.startswith("refined_docs/"):
            (refined / name).write_text(value, encoding="utf-8", newline="\r\n" if name.endswith("b.md") else None)  # CRLF 원문도
        elif name.endswith(".jsonl"):
            (data / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in value), encoding="utf-8")
        elif name == "conflicts":
            (root / "conflicts.yaml").write_text(yaml.safe_dump({"conflicts": value}, allow_unicode=True), encoding="utf-8")
        else:
            (data / name).write_text(yaml.dump(value, Dumper=PackDumper, allow_unicode=True), encoding="utf-8")
    return data, refined, root / "conflicts.yaml"


def test_inputs_pick_current_rows_and_build_texts(tmp_path):
    inp = Inputs(*write_inputs(tmp_path))
    assert [c["dept_owner"] for c in inp.concepts] == ["COMMON", "HR", "FIN"]
    assert list(inp.doc_rows) == ["T-A-001", "T-B-002"] and inp.doc_rows["T-B-002"]["relative_path"] == "refined_docs/b.md"
    assert {d: h["version_id"] for d, h in inp.head.items()} == {"T-A-001": "va1", "T-B-002": "vb2"}  # 구버전 판이 뒤에 와도 현행
    old_meta, old_body = split_header(inp.raw["vb1"])
    assert (old_meta["chapter_name"], old_body) == ("옛 장", "나 옛 본문")  # 구버전 판은 구버전 파일 머리말로
    assert split_header(inp.raw["va1"])[0]["step_next"] == ["T-B-002"]
    assert [c["content"] for c in inp.chunks] == ["가 본문", "나 새 본문"]  # DB 에 넣는 content 도 끝 줄바꿈 뗌
    assert inp.chunk_texts == ["[가 규정 | ch01 규정 장 | 제1조]\n가 본문", "[나 규정 | ch01 규정 장 | 제1조]\n나 새 본문"]  # 끝 줄바꿈 뗌
    assert inp.archive_rows == inp.manifest_files == 0
    assert inp.law_texts == ["[[법령 원문] 시험법 | ch01 정관·기획 | 제1조 (목적 | 정의)]\n법 본문"]
    assert [(r[0], r[1], r[3]) for r in graph_edges(inp.head, inp.conflicts)] == [
        ("precedes", "T-A-001", "T-B-002"), ("conflictsWith", "T-A-001", "T-B-002"), ("conflictsWith", "T-B-002", "T-A-001")]


@pytest.mark.parametrize("owner", [{}, {"dept_owner": None}, {"dept_owner": ""}, {"dept_owner": " \t"}])
def test_concept_owner_must_be_present_before_seeding(tmp_path, owner):
    def edit(files):
        concept = files["ontology_concepts_v2.yaml"][0]
        del concept["dept_owner"]
        concept.update(owner)

    with pytest.raises(ValueError, match="CON-T-1.*dept_owner"):
        Inputs(*write_inputs(tmp_path, edit))


def _set(name, i, **kw):
    return lambda files: files[name][i].update(kw)


def _replace(name, old, new):
    def edit(files):
        assert old in files[name]
        files[name] = files[name].replace(old, new)
    return edit


def _add(name, *rows):
    return lambda files: files[name].extend(rows)


def _doc_without_current_row(files):
    """구버전 파일 행과 그 판만 있는 문서(짝은 맞고, 현행 행이 없음)."""
    files["documents_v2.yaml"].append(_row("T-C-003", "", "refined_docs/c.md", "다 규정"))
    files["document_versions_v2.yaml"].append(_version("vc1", "T-C-003", "v1.0", "archived", "다 본문"))
    files["refined_docs/c.md"] = _source("T-C-003", "다 규정", "version_tag", "v1.0", "규정 장", "다 본문")  # 다른 대조는 모두 통과


@pytest.mark.parametrize("edit", [
    _replace("refined_docs/a.md", "가 본문", "가 바뀐 본문"),                         # 정제 원문 본문 ≠ v2 raw_markdown
    _replace("refined_docs/b_v0.9_archived.md", '"v0.9"', '"v0.8"'),               # 머리말 판 ≠ v2 판
    _replace("refined_docs/a.md", '"T-A-001"', '"T-A-999"'),                       # 머리말 문서 ≠ v2 문서
    _doc_without_current_row,                                                      # 현행 행이 없는 문서
    _set("law_chunk_v2_1.jsonl", 0, embed_text="[[법령 원문] 시험법 | ch01 | 제1조 (목적 | 정의)]\n법 본문"),  # 장 이름 없음 → 다시 만든 입력이 다름
    _set("chunks_v2.yaml", 0, version_id="v-없음"),                                 # 없는 판의 청크
    _set("chunks_v2.yaml", 0, version_id="vb2"),                                   # 다른 문서(T-B-002)의 판을 가리키는 청크
    _add("conflicts", {"source_doc_id": "T-A-001", "target_doc_id": "T-없음", "clause_pair": "", "priority_rule": ""}),  # 없는 문서
], ids=["body", "header_version", "header_doc", "no_current_row", "law_text", "chunk_version", "chunk_other_doc", "conflict_target"])
def test_inputs_refuse_mismatches_before_touching_the_db(tmp_path, edit):
    with pytest.raises(ValueError):
        Inputs(*write_inputs(tmp_path, edit))


@pytest.mark.parametrize("edit, hidden", [
    (_replace("refined_docs/a.md", "가 본문", "가 바뀐 본문"), "바뀐"),                      # 본문
    (_replace("refined_docs/a.md", '"T-A-001"', '"T-A-999"'), "T-A-999"),               # 머리말 doc_id 값
    (_replace("refined_docs/b_v0.9_archived.md", '"v0.9"', '"v0.8"'), "v0.8"),          # 머리말 판 값
    (_set("chunks_v2.yaml", 0, embed_text="[가 규정 | ch01 규정 장 | 제1조]\n표지-본문-7F3A"), "표지-본문-7F3A"),  # 임베딩 입력
], ids=["body", "header_doc", "header_version", "embed_text"])
def test_mismatch_messages_name_ids_not_source_text_or_header_values(tmp_path, edit, hidden):
    with pytest.raises(ValueError) as e:
        Inputs(*write_inputs(tmp_path, edit))
    assert hidden not in str(e.value)


@pytest.mark.parametrize("name", ["document_versions_v2.yaml", "chunks_v2.yaml"])
def test_broken_yaml_names_file_and_line_without_its_text(tmp_path, capsys, name):
    """본문이 든 파일이 깨지면 PyYAML 오류 글에 그 줄이 나옴: 파일 이름 · 줄 · 열만 내고, 원인 예외도 매달지 않음."""
    data, refined, conflicts = write_inputs(tmp_path)
    (data / name).write_text('- version_id: "v1"\n  raw_markdown: "합성 본문 SECRET-7F3A 첫 줄\n  둘째 줄\n', encoding="utf-8")
    with pytest.raises(ValueError) as e:
        Inputs(data, refined, conflicts)
    shown = "".join(traceback.format_exception(e.value)) + "".join(capsys.readouterr())
    assert "SECRET-7F3A" not in shown and e.value.__context__ is None
    assert str(e.value).startswith(f"{name}: YAML 을 읽을 수 없음") and re.search(r"\d+줄 \d+열", str(e.value))


def test_chunk_pointing_at_another_documents_version_names_the_chunk(tmp_path):
    with pytest.raises(ValueError) as e:
        Inputs(*write_inputs(tmp_path, _set("chunks_v2.yaml", 0, version_id="vb2")))
    assert str(e.value) == "T-A-001::v1.0::c001: 판과 문서 식별자가 다름"  # 이 구조(group_chunks)의 문구: 청크 ID, 값 없음


def test_load_concept_terms_loads_only_approved_active_concepts(monkeypatch):
    monkeypatch.setattr(tokenize, "_state", tokenize._state)  # 시험 뒤 전역 사전을 되돌림
    monkeypatch.setattr(tokenize, "_loaded_key", tokenize._loaded_key)
    concepts = [{"canonical_term": "가나다라", "synonyms": ["가나"], "dict_version": "v9", "status": "approved", "is_active": True},
                {"canonical_term": "마바사아", "synonyms": [], "dict_version": "v8", "status": "candidate", "is_active": True},
                {"canonical_term": "자차카타", "synonyms": [], "dict_version": "v7", "status": "approved", "is_active": False}]
    assert load_concept_terms(concepts) == "v9"
    words, _ = tokenize._loaded_key
    assert words == {"가나다라", "가나"} and tokenize.current_dict_version() == "v9"



def test_yaml_removes_one_newline_only_from_default_block_clipping(tmp_path):
    path = tmp_path / "text.yaml"
    path.write_text(r'''- content: |2 # clip
    한글 뒤 공백
    다음 줄

  embed_text: "본문\n"
  raw_markdown: |+
    본문

- content: |-
    본문
  embed_text: >
    첫 줄
    둘째 줄
  title: |
    제목
- content: &body !!str |2 # clip
    태그 본문
  embed_text: !!str "본문\n"
  raw_markdown: !!str |+
    본문

- content: *body
  embed_text: !!str >
    첫 줄
    둘째 줄
''', encoding="utf-8")
    assert load_yaml(path) == [
        {"content": "한글 뒤 공백\n다음 줄", "embed_text": "본문\n", "raw_markdown": "본문\n\n"},
        {"content": "본문", "embed_text": "첫 줄 둘째 줄", "title": "제목\n"},
        {"content": "태그 본문", "embed_text": "본문\n", "raw_markdown": "본문\n\n"},
        {"content": "태그 본문", "embed_text": "첫 줄 둘째 줄"},
    ]


def with_archives(files):
    rows = []
    active = files["chunks_v2.yaml"]
    old = _chunk("T-B-002", "v0.9", "vb1", "나 규정", "나 옛 본문")
    old["embed_text"] = ClippedText("[나 규정 | ch01 옛 장 | 제1조]\n나 옛 본문\n")
    for chunk, version in zip([*active, old], files["document_versions_v2.yaml"]):
        refs = ("version_id", "doc_id", "doc_version", "content_hash", "chunk_archive_uri")
        keys = ("chunk_id", "chunk_index", "section_path", "content", "embed_text")
        row = {key: version[key] for key in refs}
        row["chunks"] = [{key: chunk[key].removesuffix("\n") if isinstance(chunk[key], ClippedText) else chunk[key] for key in keys}]
        rows.append(row)
    files["chunk_archives_v2_1.jsonl"] = rows


def test_optional_archives_and_sha_list_are_verified(tmp_path):
    data, refined, conflicts = write_inputs(tmp_path, with_archives)
    inp = Inputs(data, refined, conflicts)
    assert (inp.archive_rows, inp.extra_archive_texts) == (3, [("T-B-002::v0.9::c001", "[나 규정 | ch01 옛 장 | 제1조]\n나 옛 본문")])
    archive = data / "chunk_archives_v2_1.jsonl"
    manifest = tmp_path / "SHA256SUMS.outputs"
    manifest.write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.relative_to(tmp_path)}\n", encoding="utf-8")
    assert Inputs(data, refined, conflicts).manifest_files == 1
    archive.write_bytes(archive.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256 불일치"):
        Inputs(data, refined, conflicts)


@pytest.mark.parametrize(("change", "message"), [
    (lambda rows: rows.pop(), "아카이브가 없는 판"),
    (lambda rows: rows.append(rows[0]), "아카이브가 중복"),
    (lambda rows: rows[0].update(doc_version="v0.0"), "아카이브 doc_version"),
    (lambda rows: rows[0]["chunks"][0].update(content="틀린 본문"), "아카이브와 YAML 청크가 다름"),
])
def test_rejects_inconsistent_archives(tmp_path, change, message):
    def edit(files):
        with_archives(files)
        change(files["chunk_archives_v2_1.jsonl"])
    with pytest.raises(ValueError, match=message):
        Inputs(*write_inputs(tmp_path, edit))


def over_limit(files):
    body = "나" * 1100
    files["refined_docs/a.md"] = files["refined_docs/a.md"].replace("가 본문", body)
    files["document_versions_v2.yaml"][0]["raw_markdown"] = ClippedText(body + "\n")
    files["chunks_v2.yaml"][0] = _chunk("T-A-001", "v1.0", "va1", "가 규정", body)


def nul_raw_body(files):
    body = "가 본문\x00끝"
    files["refined_docs/a.md"] = files["refined_docs/a.md"].replace("가 본문", body)
    files["document_versions_v2.yaml"][0]["raw_markdown"] = body


def seed_env(paths, tokenizer, cache):
    data, refined, conflicts = paths
    return {"RAG_DATA_DIR": str(data), "RAG_REFINED_ROOT": str(refined), "RAG_CONFLICTS": str(conflicts),
            "EMBED_TOKENIZER_PATH": str(tokenizer), "EMBED_CACHE": str(cache),
            "DATABASE_URL": "postgresql://fixture@127.0.0.1:1/no_seed_db", "EMBED_BASE_URL": "http://127.0.0.1:1/v1"}


@pytest.mark.parametrize("check_only", [True, False], ids=["check", "normal"])
@pytest.mark.parametrize(("edit", "settings", "message"), [
    (_set("chunks_v2.yaml", 0, embed_text="[가 규정 | ch01 규정 장 | 제1조]\n가  본문"), {}, "파일 embed_text"),
    (_set("chunks_v2.yaml", 0, embed_text="[가 규정 | ch01 규정 장 | 제1조]\n가 본문\n"), {}, "파일 embed_text"),
    (_set("document_versions_v2.yaml", 0, raw_markdown="가 본문 "), {}, "원문 본문"),
    (_set("chunks_v2.yaml", 0, content=None, embed_text="[가 규정 | ch01 규정 장 | 제1조]\nNone"), {}, "본문 문자열"),
    (nul_raw_body, {}, "raw_markdown.*NUL"),
    (_set("chunks_v2.yaml", 0, content="가 본문\x00끝", embed_text="[가 규정 | ch01 규정 장 | 제1조]\n가 본문\x00끝"),
     {}, "content.*NUL"),
    (_set("law_chunk_v2_1.jsonl", 0, content="법 본문\x00끝",
          embed_text="[[법령 원문] 시험법 | ch01 정관·기획 | 제1조 (목적 | 정의)]\n법 본문\x00끝"), {}, "content.*NUL"),
    (_set("law_reference_v2_1.jsonl", 0, content_markdown=None), {}, "content_markdown.*본문 문자열"),
    (_set("law_reference_v2_1.jsonl", 0, content_markdown="법 본문\x00끝"), {}, "content_markdown.*NUL"),
    (lambda files: files.pop("chunks_v2.yaml"), {}, "chunks_v2.yaml"),
    (lambda files: files["chunks_v2.yaml"].pop(), {}, "chunk_count"),
    (lambda files: files["chunks_v2.yaml"].append(files["chunks_v2.yaml"][0]), {}, "중복 chunk_id"),
    (lambda files: files["document_versions_v2.yaml"].append(files["document_versions_v2.yaml"][0]), {}, "중복 version_id"),
    (lambda files: files["documents_v2.yaml"].append(files["documents_v2.yaml"][0]), {}, "중복 원문 경로"),
    (_set("chunks_v2.yaml", 0, version_id="other"), {}, "없는 판 참조"),
    (_set("chunks_v2.yaml", 0, doc_id="T-B-002"), {}, "판과 문서 식별자"),
    (_set("law_chunk_v2_1.jsonl", 0, law_version_id="missing"), {}, "없는 판 참조"),
    (lambda files: None, {"EMBED_TOKENIZER_SHA256": "0" * 64}, "EMBED_TOKENIZER_SHA256"),
    (lambda files: None, {"EMBED_TOKENIZER_PATH": ""}, "EMBED_TOKENIZER_PATH"),
    (over_limit, {}, "EMBED_MAX_TOKENS 1024"),
], ids=["embed-mismatch", "explicit-linefeed", "raw-space", "null-content", "nul-raw", "nul-chunk", "nul-law-chunk",
        "null-law-body", "nul-law-body", "missing-asset", "missing-chunk",
        "duplicate-chunk", "duplicate-version", "duplicate-doc", "missing-version-ref", "wrong-doc-ref",
        "missing-law-ref", "wrong-tokenizer-sha", "missing-tokenizer", "too-many-tokens"])
def test_seed_preflight_stops_before_cache_client_and_db(tmp_path, monkeypatch, kure, check_only, edit, settings, message):
    paths = write_inputs(tmp_path, edit)
    cache = tmp_path / "cache.jsonl"
    tokenizer = os.environ["EMBED_TOKENIZER_PATH"]
    for field in fields(seed_dev_db.Config):
        monkeypatch.delenv(field.name.upper(), raising=False)
    for name, value in (seed_env(paths, tokenizer, cache) | settings).items():
        monkeypatch.setenv(name, value)

    def unexpected(*args, **kwargs):
        pytest.fail("seed preflight touched the cache, client or DB")

    monkeypatch.setattr(seed_dev_db, "EmbedCache", unexpected)
    monkeypatch.setattr(seed_dev_db, "OpenAIEmbeddingClient", unexpected)
    monkeypatch.setattr(seed_dev_db.asyncpg, "connect", unexpected)
    with pytest.raises((FileNotFoundError, ValueError), match=message):
        asyncio.run(seed_dev_db.main(reset=False, check_only=check_only))
    assert not cache.exists()


# --- --reset 보호: DB 없이 판정만(실제 DB 에 --reset 을 돌리지 않음) ---
@pytest.mark.parametrize("dsn", [
    "postgresql://postgres@10.0.0.5:5432/rag_v21",             # 다른 서버
    "postgresql://postgres@db.example.invalid/rag_v21",        # 이름으로 적은 다른 서버
    "postgresql://postgres@127.0.0.1,10.0.0.5:5432/rag_v21",   # 여러 호스트 중 하나라도 밖
    "postgresql:///rag_v21?host=10.0.0.5",                     # ?host= 로 준 다른 서버
    "postgresql://postgres@127.0.0.1:5432/rag_dev",            # 서비스 DB 이름(infra/app/.env.example)
    "postgresql://postgres@127.0.0.1:5432/rag",
    "postgresql://postgres@127.0.0.1:5432/postgres",           # 시스템 DB
    "postgresql://postgres@127.0.0.1:5432/template1",
    "postgresql://postgres@127.0.0.1:5432/rag_v21_prod",       # 규칙 밖 이름
    "postgresql://postgres@127.0.0.1:5432/myapp",
    "postgresql://postgres@127.0.0.1:5432/",                   # 이름 없음
    "postgresql://postgres@127.0.0.1:5432/rag%5Fdev",          # 인코딩한 이름(create_db 는 이 글자 그대로 지움)
    "postgresql:///rag_v22?service=team",                      # 서비스 파일(~/.pg_service.conf)의 host 로 붙음
    "postgresql:///rag_v21?host=/tmp,db.example.invalid",      # ?host= 의 쉼표 목록: 소켓이 없으면 다음 원격에 붙음
    "postgresql://u@db.example.invalid,z@localhost/rag_v21",   # asyncpg 는 첫 @ 에서 잘라 원격에 먼저 붙음
    "postgresql://postgres@127.0.0.1:5432/rag_v\u0662\u0661",  # ASCII 밖 숫자(아랍-인도 숫자 ٢١)
])
def test_reset_refuses_remote_hosts_and_names_outside_the_dev_rule(dsn):
    assert reset_refusal(dsn, env={})


@pytest.mark.parametrize("dsn", [
    "postgresql://postgres@127.0.0.1:5432/rag_v21", "postgresql://postgres@localhost/rag_v22",
    "postgresql://postgres@[::1]:5432/rag_v22", "postgresql://postgres@127.0.0.2/rag_test_0a1b2c3d",
    "postgresql:///rag_v21", "postgresql:///rag_v21?host=/tmp", "postgresql://%2Ftmp/rag_v21",  # 유닉스 소켓
])
def test_reset_allows_local_dev_and_test_databases(dsn):
    assert reset_refusal(dsn, env={}) is None


def test_reset_without_a_host_in_the_url_follows_pghost():
    assert reset_refusal("postgresql:///rag_v21", env={"PGHOST": "10.0.0.5"})
    assert reset_refusal("postgresql:///rag_v21", env={"PGHOST": "/var/run/postgresql"}) is None


def test_refused_reset_stops_before_reading_inputs_or_connecting(monkeypatch):
    calls = []

    async def connect(*args, **kwargs):
        calls.append(args)
    monkeypatch.setattr(seed_dev_db.asyncpg, "connect", connect)
    remote = seed_dev_db.Config(database_url="postgresql://postgres@10.0.0.5:5432/rag_dev")
    monkeypatch.setattr(seed_dev_db.Config, "from_env", classmethod(lambda cls: remote))  # 시험을 돌리는 환경 변수와 상관없이
    monkeypatch.delenv("RAG_DATA_DIR", raising=False)  # 입력을 읽으러 가면 KeyError
    with pytest.raises(SystemExit) as e:
        asyncio.run(main(True, False))
    assert str(e.value.code).startswith("--reset 거부") and calls == []


class FakeAdmin:
    """create_db 의 admin 연결 대신: DB 는 이미 있고, inet_server_addr() 는 주어진 값(유닉스 소켓이면 None)."""

    def __init__(self, server_addr=None):
        self.server_addr, self.queries, self.sql = server_addr, [], []

    async def fetchval(self, query, *args):
        self.queries.append(query)
        return self.server_addr if "inet_server_addr" in query else 1

    async def execute(self, query):
        self.sql.append(query)

    async def close(self):
        pass


def use_admin(monkeypatch, admin):
    async def connect(dsn):
        return admin
    monkeypatch.setattr(seed_dev_db.asyncpg, "connect", connect)


def test_existing_db_without_reset_still_stops_and_drops_nothing(monkeypatch):
    use_admin(monkeypatch, admin := FakeAdmin())
    with pytest.raises(SystemExit, match="이미 있습니다"):
        asyncio.run(create_db("postgresql://postgres@127.0.0.1:5432/rag_v21", reset=False))
    assert admin.sql == [] and not any("inet_server_addr" in q for q in admin.queries)


@pytest.mark.parametrize("addr", [ipaddress.ip_address("10.0.0.5"), ipaddress.ip_address("2001:db8::5")])
def test_reset_refuses_to_drop_when_the_connected_server_is_remote(monkeypatch, addr):
    """주소 판정을 빠져나가도(여기선 127.0.0.1 로 적었지만 실제로 붙은 서버가 원격) DROP 은 돌지 않음."""
    use_admin(monkeypatch, admin := FakeAdmin(addr))
    with pytest.raises(SystemExit) as e:
        asyncio.run(create_db("postgresql://postgres@127.0.0.1:5432/rag_v21", reset=True))
    assert str(e.value.code) == f"--reset 거부: 붙은 DB 서버 {addr} 가 이 기기가 아님" and admin.sql == []


@pytest.mark.parametrize("addr", [None, ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")])
def test_reset_drops_once_when_the_connected_server_is_this_machine(monkeypatch, addr):
    use_admin(monkeypatch, admin := FakeAdmin(addr))  # None = 유닉스 소켓
    asyncio.run(create_db("postgresql://postgres@127.0.0.1:5432/rag_v21", reset=True))
    assert admin.sql == ['DROP DATABASE "rag_v21" WITH (FORCE)', 'CREATE DATABASE "rag_v21"']


def test_insert_all_routes_noncurrent_chunks_to_chunk_history_and_counts_both():
    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def __init__(self):
            self.many = []

        def transaction(self):
            return FakeTx()

        async def execute(self, sql, *args):
            return None

        async def executemany(self, sql, rows):
            self.many.append((sql, list(rows)))

    class FakeInputs:
        doc_rows = {
            "D1": {
                "doc_id": "D1", "title": "제목", "doc_type": "official_policy", "source_tier": 1,
                "knowledge_pack": "base", "dept_owner": "HR", "allowed_depts": ["ALL_EMP"],
                "security_level": "C", "classification_method": "manual_frontmatter",
                "is_admin_review_needed": False, "review_reason": "", "is_discoverable": False,
                "replaced_by_doc_id": "", "sync_quarter": "2026-Q4", "last_verified_at": "",
                "current_version_id": "v-cur", "updated_at": "2026-12-01T00:00:00Z",
            },
        }
        versions = []
        raw = {}
        chunks = [
            {"chunk_id": "D1::v2.0::c001", "doc_id": "D1", "version_id": "v-cur", "chunk_index": 1,
             "title": "제목", "section_path": "제1조", "content": "현행"},
            {"chunk_id": "D1::v1.0::c001", "doc_id": "D1", "version_id": "v-old", "chunk_index": 1,
             "title": "제목", "section_path": "제1조", "content": "이전"},
        ]
        concepts = []
        head = {}
        conflicts = {}
        laws = []
        law_chunks = []
        law_titles = {}

    tokenize.load_dictionary([], "v2.3")
    conn = FakeConn()
    asyncio.run(seed_dev_db.insert_all(conn, FakeInputs(), [[0.1], [0.2]], [], "v2.3"))
    chunk_inserts = [rows for sql, rows in conn.many if sql.startswith("INSERT INTO chunk (")]
    history_inserts = [rows for sql, rows in conn.many if sql.startswith("INSERT INTO chunk_history (")]
    assert [[r[0] for r in rows] for rows in chunk_inserts] == [["D1::v2.0::c001"]]
    assert [[r[0] for r in rows] for rows in history_inserts] == [["D1::v1.0::c001"]]
    assert "FROM chunk_history) AS history_chunks" in seed_dev_db.COUNT_SQL
