"""개발 DB 적재(knowledge_engine 구현 계획 4.4, 12-01 통합 전달 반영 계획 2단계). 통합 전달 v2.1 데이터로 검색 평가용 개발 DB 를 채웁니다.

개발·평가용입니다. 파이프라인의 시드 들여오기 도구(경계 계약 5.2)를 대신하지 않습니다.
- 입력은 `rag_ready_v2/`(문서·버전·청크·사전·법령)와 `dictionary/conflicts.yaml` 입니다. 옛 `rag_ready/` 는 쓰지 않습니다(README_폴더구조_v2.1 2절).
- 문서·버전·청크는 v2 파일 값을 그대로 넣습니다(버전 ID·청크 ID 포함). 문서 행은 문서마다 하나: `current_version_id` 가 있는 행
  (IT-TST-001 처럼 구버전 행이 따로 있으면 그 행은 그 버전의 머리말에만 씀).
- 원문(raw_markdown)은 정제 원문(`relative_path`, RAG_REFINED_ROOT 기준)의 머리말과 v2 값으로 경계 계약 5.1 버전 머리말을 만들어 본문 앞에 붙입니다
  (원문 보기·이전 버전 열람 판정이 읽음). 정제 원문 본문이 v2 버전의 raw_markdown 과 같은지, 머리말 버전이 v2 버전과 같은지 확인합니다.
- 협업 그래프: 문서마다 현행 판 머리말의 단계·필수 양식으로 규칙 엣지(`rule_edges`, 경계 계약 4.9), conflicts.yaml 로 `conflictsWith` 를 넣습니다.
- 사전: init.sql 의 시드 개념을 지우고 `ontology_concepts_v2.yaml` 을 넣습니다. tsv 는 그 사전을 Kiwi 에 올린 뒤 `rag_shared.tokenize.tsv_source` 로 자릅니다.
- 법령: `law_reference`·`law_chunk` 에만 넣습니다(경계 계약 4.15). 임베딩 입력은 사내 조각과 같은 3.2 형식이고, 장은 정제 스크립트가 정한 값
  (파일 `embed_text` 의 머리)을 씁니다. 만든 입력이 파일 `embed_text` 와 글자까지 같은지 확인합니다.
- 두 실행 모드 모두 캐시·임베딩·DB 전에 파일 참조와 실제 `embed_text`(3.2)를 확인합니다.
  기본 클리핑 블록 스칼라의 마지막 줄바꿈 한 개만 떼며, 아카이브와 SHA256SUMS.outputs가 있으면 대조합니다.
- 검증한 토크나이저로 `passage: `를 포함한 임베딩 입력을 세고 EMBED_MAX_TOKENS 초과를 거부합니다(경계 계약 3.4).

환경 변수
- DATABASE_URL: 만들 개발 DB(예: postgresql://postgres@127.0.0.1:5432/rag_v21). 같은 서버의 postgres DB 로 붙어 만듭니다.
  --reset 은 이 기기(localhost·127.0.0.0/8·::1·유닉스 소켓)의 개발·시험 이름(rag_v<숫자>·rag_test_<16진수>) DB 만 지웁니다.
  붙은 뒤 DROP 직전에 서버 주소(inet_server_addr)를 한 번 더 확인합니다. ssh 터널처럼 원격을 루프백으로 끌어온 경우는
  이 확인으로 못 막고 이름 규칙이 벽입니다
- RAG_INIT_SQL: init.sql 경로
- RAG_DATA_DIR: `rag_ready_v2` 폴더
- RAG_CONFLICTS: 충돌 쌍 파일(기본 RAG_DATA_DIR/../dictionary/conflicts.yaml)
- RAG_REFINED_ROOT: 정제 원문 뿌리(documents_v2.yaml 의 relative_path `refined_docs/…` 가 이 아래에 있음)
- EMBED_CACHE: 임베딩 캐시 파일(JSONL, 선택). 첫 줄 `{"model": EMBED_MODEL}`, 그 뒤 입력 글의 SHA-256 → 벡터. 다시 돌릴 때
  이미 계산한 것을 씀. 모델이 다른 캐시면 멈춤
- EMBED_TOKENIZER_PATH·EMBED_TOKENIZER_SHA256: KURE-v3 tokenizer.json 경로와 기대 SHA-256(3.4)
- EMBED_BASE_URL·EMBED_MODEL·EMBED_MAX_TOKENS 등: shared.config

사용: PYTHONPATH=apps python scripts/seed_dev_db.py [--reset] [--check]
  --reset: 같은 이름의 DB 를 지우고 다시 만듦. 주소·이름이 위 규칙 밖이거나 rag·rag_dev·postgres·template0·template1 이면
  DB 에 붙기 전에 거부하고 멈춤. --check: 입력만 읽고 맞춰 본 뒤 끝냄(DB·임베딩 없음)
"""
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime
from operator import itemgetter
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import asyncpg
import yaml

from rag_api.settings import ontology
from rag_api.shared.config import Config
from rag_shared import tokenize
from rag_shared.embed_tokens import count_embed_tokens, load_verified_tokenizer
from rag_shared.embedding import OpenAIEmbeddingClient, embed_text
from rag_shared.rule_edges import rule_edges
from rag_shared.source_check import security_level
from rag_shared.tokenize import ConceptTerm, load_dictionary, tsv_source
from rag_shared.version_header import parse_source, render_header

BATCH = 32          # 계약 3.4 파이프라인 묶음
EMBED_TIMEOUT_S = 60  # 계약 3.4 파이프라인 시간 제한(서버 질의의 EMBED_TIMEOUT_S 와 다름). 법령 긴 조각 묶음이 30초를 넘을 때가 있음


class SeedYamlLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    _CLIP = re.compile(r"[|>][1-9]?(?:\s|$)")
    _TEXT_FIELDS = {"raw_markdown", "content", "embed_text"}

    def __init__(self, text: str):
        self.source = text
        self.block_starts = None
        super().__init__(text)

    def _clips_block(self, node):
        start = node.start_mark.index
        if self.source[start] not in "|>":
            # Node positions include tags and anchors. The scalar token starts at the block marker.
            if self.block_starts is None:
                self.block_starts = {
                    token.end_mark.index: token.start_mark.index
                    for token in yaml.scan(self.source, Loader=SeedYamlLoader)
                    if isinstance(token, yaml.ScalarToken) and token.style in ("|", ">")
                }
            start = self.block_starts[node.end_mark.index]
        return self._CLIP.match(self.source, start) is not None

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        seen = set()
        for key, value in reversed(node.value):
            if not isinstance(key, yaml.ScalarNode) or key.value not in self._TEXT_FIELDS or key.value in seen:
                continue
            seen.add(key.value)
            if (isinstance(value, yaml.ScalarNode) and value.style in ("|", ">")
                    and isinstance(mapping[key.value], str) and self._clips_block(value)):
                mapping[key.value] = mapping[key.value].removesuffix("\n")
        return mapping


def load_yaml(path: Path):
    """깨진 파일이면 파일 이름 · 줄 · 열만 담은 ValueError. PyYAML 오류 글에는 그 줄의 본문이 들어가므로 쓰지 않음."""
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=SeedYamlLoader)
    except yaml.YAMLError as e:
        marks = [(label, m) for label, m in (("", getattr(e, "problem_mark", None)), ("시작 ", getattr(e, "context_mark", None))) if m]
        where = ", ".join(f"{label}{m.line + 1}줄 {m.column + 1}열" for label, m in marks) or "위치 모름"
        kind = type(e).__name__
    # 블록 밖에서 던짐: 안에서 던지면 __context__ 에 원인 예외(본문 줄 포함)가 남음(rag_shared/embed_tokens.py 와 같은 까닭)
    raise ValueError(f"{path.name}: YAML 을 읽을 수 없음({kind}, {where})")


def verify_manifest(data: Path) -> int:
    """검증에 쓰는 팩에 SHA 목록이 있으면 그 목록이 가리키는 파일을 읽어 맞춰 봅니다."""
    manifest = next((root / "SHA256SUMS.outputs" for root in (data, data.parent)
                     if (root / "SHA256SUMS.outputs").is_file()), None)
    if manifest is None:
        return 0
    root = manifest.parent.resolve()
    seen = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, separator, name = line.partition("  ")
        path = root / name
        if not separator or not re.fullmatch(r"[0-9a-fA-F]{64}", digest) or not name or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("SHA256SUMS.outputs: 잘못된 SHA-256 항목")
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or resolved in seen:
            raise ValueError(f"SHA256SUMS.outputs: 범위 밖 또는 중복 파일 {name}")
        seen.add(resolved)
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest.lower():
                raise ValueError(f"SHA256SUMS.outputs: SHA-256 불일치 {name}")
    if not seen:
        raise ValueError("SHA256SUMS.outputs: 목록이 비어 있습니다")
    return len(seen)


def iter_jsonl(path: Path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def load_jsonl(path: Path) -> list[dict]:
    return list(iter_jsonl(path))


def blank(v):
    """v2 파일의 빈 문자열 → NULL."""
    return None if v in ("", None) else v


def day(v):
    return date.fromisoformat(v) if v else None


def stamp(v):
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def render_raw(row: dict, body: str) -> str:
    """`document_versions.raw_markdown`: 5.1 모양 머리말 + 본문. 개발용이라 신뢰도·검수 사유는 고정값(수동 머리말 1.0, 없음)."""
    meta = {**row, "source_org": row.get("source_org") or None, "source_url": row.get("source_url") or None, "review_reason": None,
            "confidence_score": 1.0 if row["classification_method"] == "manual_frontmatter" else None,
            "security_level": security_level(row), "step_prev": row.get("step_prev") or [], "step_next": row.get("step_next") or [],
            "required_form_id": row.get("required_form_id") or None}  # 규칙 엣지 입력도 머리말에(5.1, 4.9)
    return render_header(meta) + body


def pair_versions(docs: list[dict], versions: list[dict]) -> dict[str, dict]:
    """version_id → 그 버전의 문서 행. `current_version_id` 가 가리키는 행이 먼저, 남은 행(구버전 파일)은 같은 문서의 남은 버전과
    하나씩 짝지음. 현행 행은 문서마다 하나이고 그 문서의 active 판을 가리켜야 함. 짝이 하나로 정해지지 않으면 ValueError."""
    by_id = {v["version_id"]: v for v in versions}
    pairs, current_docs = {}, set()
    for d in docs:
        if d["current_version_id"]:
            v = by_id.get(d["current_version_id"])
            if v is None or v["doc_id"] != d["doc_id"]:
                raise ValueError(f"{d['doc_id']}: current_version_id {d['current_version_id']} 가 그 문서의 버전이 아님")
            if v["version_status"] != "active":
                raise ValueError(f"{d['doc_id']}: current_version_id 가 {v['version_status']} 판을 가리킴")
            if d["doc_id"] in current_docs or v["version_id"] in pairs:
                raise ValueError(f"{d['doc_id']}: 현행 행이 둘 이상")
            current_docs.add(d["doc_id"])
            pairs[v["version_id"]] = d
    left_rows, left_versions = defaultdict(list), defaultdict(list)
    for d in docs:
        if not d["current_version_id"]:
            left_rows[d["doc_id"]].append(d)
    for v in versions:
        if v["version_id"] not in pairs:
            left_versions[v["doc_id"]].append(v)
    for doc_id in left_rows.keys() | left_versions.keys():
        rows, vers = left_rows[doc_id], left_versions[doc_id]
        if len(rows) != 1 or len(vers) != 1:
            raise ValueError(f"{doc_id}: 구버전 행 {len(rows)}개와 남은 버전 {len(vers)}개를 짝지을 수 없음")
        pairs[vers[0]["version_id"]] = rows[0]
    return pairs


def header_row(doc: dict, version: dict, front: dict) -> dict:
    """5.1 머리말 값: 정제 원문 머리말(장·단계·필수 양식) 위에 v2 문서 행·버전 행 값을 얹음(DB 에 넣는 값과 같게)."""
    return {**front, **{k: doc[k] for k in ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "dept_owner",
                                            "allowed_depts", "security_level", "classification_method")},
            **{k: version[k] for k in ("effective_from", "source_org", "source_url")}}


def law_header(lc: dict, title: str) -> tuple[str, str]:
    """법령 조각 파일 `embed_text` 의 머리 `[제목 | 장 아이디 장 이름 | 경로]` 에서 장(정제 스크립트가 정한 값)을 꺼냄.
    제목·경로는 알므로 그 사이만 잘라 읽음(제목·경로에 ` | ` 가 있어도 됨)."""
    head = f"[{title} | "
    tail = f" | {lc['section_path']}]\n{lc['content']}"
    text = lc["embed_text"]
    if not (text.startswith(head) and text.endswith(tail)):
        raise ValueError(f"{lc['law_chunk_id']}: embed_text 머리가 [제목 | 장 | 경로] 모양이 아님")
    chapter_id, _, chapter_name = text[len(head):len(text) - len(tail)].partition(" ")
    return chapter_id, chapter_name


def conflict_rows(conflicts: list[dict]) -> dict[str, list[tuple]]:
    """출처 문서 → [(대상 문서, 조건)]. 파일은 양방향을 다 적음(대칭, 경계 계약 4.9)."""
    out = defaultdict(list)
    for c in conflicts:
        out[c["source_doc_id"]].append((c["target_doc_id"], {"clause_pair": c["clause_pair"], "priority_rule": c["priority_rule"]}))
    return out


EDGE_SQL = (
    "INSERT INTO knowledge_assertion (relation_type, subject_key, subject_name, object_key, object_name, condition_json,"
    " source_doc_id, evidence_version_id, security_level, allowed_depts, source_type, status)"
    " VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10, 'rule', 'approved')")


def graph_edges(head: dict[str, dict], conflicts: dict[str, list[tuple]]) -> list[tuple]:
    """문서(현행 판 머리말 값) → knowledge_assertion 행. 출처 문서의 보안 등급·허용 부서를 엣지에 넣음(경계 계약 4.9).
    `head` 는 doc_id → 현행 판 머리말 값(+ version_id). 이름은 가리키는 문서의 제목(없는 문서면 키), 128자까지."""
    name = lambda key: (head[key]["title"] if key in head else key)[:128]  # noqa: E731
    rows = []
    for d in head.values():
        acl = (d["version_id"], security_level(d), d["allowed_depts"])
        edges = [*((e, {}) for e in rule_edges(d)),
                 *((("conflictsWith", d["doc_id"], target), cond) for target, cond in conflicts.get(d["doc_id"], []))]
        for (rel, sub, obj), cond in edges:
            rows.append((rel, sub, name(sub), obj, name(obj), json.dumps(cond, ensure_ascii=False), d["doc_id"], *acl))
    return rows


def unique_index(rows, key, label: str) -> dict:
    index = {}
    for row in rows:
        value = key(row)
        if value in index:
            raise ValueError(f"중복 {label}: {value}")
        index[value] = row
    return index


def check_chunk_positions(rows: list[dict], label: str) -> None:
    positions = {int(str(row["chunk_index"])) for row in rows}
    if positions != set(range(1, len(rows) + 1)):
        raise ValueError(f"{label}: chunk_index 중복 또는 누락")


def group_chunks(rows, versions, *, id_key: str, version_key: str, owner_key: str, version_label: str) -> dict[str, list[dict]]:
    unique_index(rows, itemgetter(id_key), id_key)
    groups = defaultdict(list)
    for chunk in rows:
        vid = chunk[version_key]
        v = versions.get(vid)
        if v is None:
            raise ValueError(f"{chunk[id_key]}: 없는 판 참조 {vid}")
        if chunk[owner_key] != v[owner_key] or chunk.get(version_label, v[version_label]) != v[version_label]:
            raise ValueError(f"{chunk[id_key]}: 판과 문서 식별자가 다름")
        groups[vid].append(chunk)
    for vid, group in groups.items():
        check_chunk_positions(group, vid)
    return groups


def check_stored_body(content, label: str) -> None:
    if not isinstance(content, str):
        raise ValueError(f"{label}: 본문 문자열이 필요합니다")
    if "\x00" in content:
        raise ValueError(f"{label}: 본문에 NUL 문자가 있습니다")


def checked_embed_text(chunk: dict, title: str, chapter_id: str | None, chapter_name: str | None, key: str) -> str:
    section, content = chunk["section_path"], chunk["content"]
    check_stored_body(content, f"{chunk[key]} content")
    if not (isinstance(title, str) and isinstance(section, str) and content.strip()):
        raise ValueError(f"{chunk[key]}: 청크 제목·절 경로는 문자열이고 본문 문자열은 비어 있으면 안 됩니다")
    text = embed_text(title, chapter_id, chapter_name, section, content)
    if text != chunk["embed_text"] or text.endswith("\n"):
        raise ValueError(f"{chunk[key]}: 만든 입력이 파일 embed_text 와 다름 또는 끝 줄바꿈이 남음")
    return text


class Inputs:
    """파일을 읽고 서로 맞춰 봄. 어긋나면 DB에 붙기 전에 멈춤."""

    def __init__(self, data: Path, refined_root: Path, conflicts_path: Path):
        self.manifest_files = verify_manifest(data)
        self.docs = load_yaml(data / "documents_v2.yaml")
        self.versions = load_yaml(data / "document_versions_v2.yaml")
        self.chunks = load_yaml(data / "chunks_v2.yaml")
        self.concepts = load_yaml(data / "ontology_concepts_v2.yaml")
        for concept in self.concepts:
            owner = concept.get("dept_owner")
            if not isinstance(owner, str) or not owner.strip():
                raise ValueError(f"개념 {concept['concept_id']}: dept_owner에 부서 코드가 필요합니다.")
        self.laws = load_jsonl(data / "law_reference_v2_1.jsonl")
        self.law_chunks = load_jsonl(data / "law_chunk_v2_1.jsonl")
        self.conflicts = conflict_rows(load_yaml(conflicts_path)["conflicts"])

        versions = unique_index(self.versions, itemgetter("version_id"), "version_id")
        unique_index(self.versions, itemgetter("doc_id", "doc_version"), "문서 판")
        unique_index(self.docs, itemgetter("relative_path"), "원문 경로")
        pairs = pair_versions(self.docs, self.versions)
        chunks_by_version = group_chunks(self.chunks, versions, id_key="chunk_id", version_key="version_id",
                                        owner_key="doc_id", version_label="doc_version")
        self.raw, self.head = {}, {}
        fronts = {}
        source_root = refined_root.resolve()
        for vid, v in versions.items():
            d = pairs[vid]
            path = (source_root / d["relative_path"]).resolve()
            if not path.is_relative_to(source_root):
                raise ValueError(f"{vid}: 정제 원문 경로가 RAG_REFINED_ROOT 밖입니다")
            # 텍스트 모드라 CRLF 도 LF 로 읽음(5.2). parse_source가 옛 version_tag를 doc_version으로 통일합니다.
            front, body = parse_source(path.read_text(encoding="utf-8"))
            if body != v["raw_markdown"]:
                raise ValueError(f"{vid}: 정제 원문 본문이 v2 raw_markdown 과 다름")
            if (front.get("doc_id"), str(front.get("doc_version"))) != (v["doc_id"], v["doc_version"]):
                raise ValueError(f"{vid}: 정제 원문 머리말의 문서 ID 또는 판이 다름")
            row = header_row(d, v, front)
            fronts[vid] = row
            self.raw[vid] = render_raw(row, body)
            check_stored_body(self.raw[vid], f"{vid} raw_markdown")
            current = d["current_version_id"] == vid
            if current:
                self.head[v["doc_id"]] = {**row, "version_id": vid}
            elif v["version_status"] == "active":
                raise ValueError(f"{vid}: active 판을 가리키는 현행 문서 행이 없음")
            if (current or vid in chunks_by_version) and "chunk_count" in d:
                if int(str(d["chunk_count"])) != len(chunks_by_version.get(vid, ())):
                    raise ValueError(f"{vid}: 문서의 chunk_count와 YAML 청크 수가 다름")
        self.doc_rows = {d["doc_id"]: d for d in self.docs if d["current_version_id"]}
        if missing := {d["doc_id"] for d in self.docs} - self.doc_rows.keys():
            raise ValueError(f"현행 버전이 없는 문서: {sorted(missing)[:5]}")
        for doc in self.doc_rows.values():
            if (replacement := doc.get("replaced_by_doc_id")) and replacement not in self.doc_rows:
                raise ValueError(f"{doc['doc_id']}: 없는 대체 문서 참조 {replacement}")
        if unknown := (self.conflicts.keys() | {t for src in self.conflicts.values() for t, _ in src}) - self.doc_rows.keys():
            raise ValueError(f"충돌 쌍의 없는 문서: {sorted(unknown)[:5]}")

        self.chunk_texts = []
        for chunk in self.chunks:
            row = fronts[chunk["version_id"]]
            if chunk["title"] != row["title"]:
                raise ValueError(f"{chunk['chunk_id']}: 청크의 제목이 문서와 다름")
            self.chunk_texts.append(checked_embed_text(chunk, chunk["title"], chunk.get("chapter_id"),
                                                       chunk.get("chapter_name"), "chunk_id"))

        laws = unique_index(self.laws, itemgetter("law_version_id"), "law_version_id")
        unique_index(self.laws, itemgetter("doc_code", "law_version"), "법령 판")
        for vid, law in laws.items():
            check_stored_body(law.get("content_markdown"), f"{vid} content_markdown")
        group_chunks(self.law_chunks, laws, id_key="law_chunk_id", version_key="law_version_id",
                     owner_key="doc_code", version_label="law_version")
        self.law_titles = {vid: law["title"] for vid, law in laws.items()}
        self.law_texts = []
        for chunk in self.law_chunks:
            title = self.law_titles[chunk["law_version_id"]]
            self.law_texts.append(checked_embed_text(chunk, title, *law_header(chunk, title), "law_chunk_id"))

        archive_path = data / "chunk_archives_v2_1.jsonl"
        self.extra_archive_texts = []
        self.archive_rows = 0
        if archive_path.is_file():
            self._check_archives(archive_path, versions, pairs, fronts, chunks_by_version)

    def _check_archives(self, path, versions, pairs, fronts, chunks_by_version) -> None:
        seen = set()
        chunk_ids = set()
        for archive in iter_jsonl(path):
            vid = archive["version_id"]
            version = versions.get(vid)
            if version is None or vid in seen:
                raise ValueError(f"{vid}: 아카이브가 중복됐거나 없는 판을 가리킴")
            seen.add(vid)
            for key in ("doc_id", "doc_version", "content_hash", "chunk_archive_uri"):
                if archive[key] != version[key]:
                    raise ValueError(f"{vid}: 아카이브 {key}가 판과 다름")
            entries = archive["chunks"]
            indexed = unique_index(entries, itemgetter("chunk_id"), "아카이브 chunk_id")
            if duplicates := chunk_ids & indexed.keys():
                raise ValueError(f"{vid}: 아카이브 간 중복 chunk_id {sorted(duplicates)[:5]}")
            chunk_ids.update(indexed)
            check_chunk_positions(entries, vid)
            doc = pairs[vid]
            if "chunk_count" in doc and len(entries) != int(str(doc["chunk_count"])):
                raise ValueError(f"{vid}: 아카이브 청크 수가 문서의 chunk_count와 다름")
            if doc["current_version_id"] or vid in chunks_by_version:
                chunks = chunks_by_version.get(vid, ())
                if len(indexed) != len(chunks):
                    raise ValueError(f"{vid}: 아카이브와 YAML 청크 수가 다름")
                for chunk in chunks:
                    before = indexed.get(chunk["chunk_id"])
                    keys = ("section_path", "content", "embed_text")
                    if before is None or any(before[key] != chunk[key] for key in keys) or int(str(before["chunk_index"])) != int(str(chunk["chunk_index"])):
                        raise ValueError(f"{chunk['chunk_id']}: 아카이브와 YAML 청크가 다름")
            else:
                row = fronts[vid]
                for chunk in entries:
                    text = checked_embed_text(chunk, row["title"], row["chapter_id"], row["chapter_name"], "chunk_id")
                    self.extra_archive_texts.append((chunk["chunk_id"], text))
        if missing := versions.keys() - seen:
            raise ValueError(f"아카이브가 없는 판: {sorted(missing)[:5]}")
        self.archive_rows = len(seen)

    def check_token_limit(self, tok, max_tokens: int) -> int:
        groups = (zip((c["chunk_id"] for c in self.chunks), self.chunk_texts),
                  zip((c["law_chunk_id"] for c in self.law_chunks), self.law_texts),
                  self.extra_archive_texts)
        maximum = 0
        for group in groups:
            for key, text in group:
                count = count_embed_tokens(tok, text)
                if count > max_tokens:
                    raise ValueError(f"{key}: 임베딩 입력 {count} 토큰 > EMBED_MAX_TOKENS {max_tokens}")
                maximum = max(maximum, count)
        return maximum


class EmbedCache:
    """입력 글의 SHA-256 → 벡터(JSONL 한 줄에 하나). 몇 시간 걸리는 법령 임베딩을 중간에 멈춰도 다시 계산하지 않게.
    첫 줄은 `{"model": 모델}` 이고, 다른 모델의 캐시면 ValueError(옛 모델 벡터를 조용히 쓰지 않게)."""

    def __init__(self, path: str | None, model: str):
        self.path, self.vectors = (Path(path) if path else None), {}
        if not self.path:
            return
        if not self.path.exists():
            self.path.write_text(json.dumps({"model": model}) + "\n", encoding="utf-8")
            return
        head, *rows = self.path.read_text(encoding="utf-8").splitlines()
        if (cached := json.loads(head).get("model") if head.startswith("{") else None) != model:
            raise ValueError(f"EMBED_CACHE {self.path} 는 모델 {cached!r} 의 캐시입니다(지금 {model!r})")
        for line in rows:
            key, vec = json.loads(line)
            self.vectors[key] = vec

    @staticmethod
    def key(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def embed(self, client, texts: list[str], label: str) -> list[list[float]]:
        keys = [self.key(t) for t in texts]
        todo = list(dict.fromkeys(k for k in keys if k not in self.vectors))
        by_key = {k: t for k, t in zip(keys, texts)}
        t0, done = time.monotonic(), 0
        out = self.path.open("a", encoding="utf-8") if self.path else None
        try:
            for i in range(0, len(todo), BATCH):
                batch = todo[i:i + BATCH]
                for k, v in zip(batch, client.embed_passages([by_key[k] for k in batch])):
                    self.vectors[k] = v
                    if out:
                        out.write(json.dumps([k, v]) + "\n")
                done += len(batch)
                if out:
                    out.flush()
                if done % (BATCH * 20) == 0 or done == len(todo):
                    rate = done / (time.monotonic() - t0)
                    print(f"  {label} 임베딩 {done}/{len(todo)} ({rate:.1f}건/초, 남은 {(len(todo) - done) / rate / 60:.0f}분)", flush=True)
        finally:
            if out:
                out.close()
        print(f"  {label}: {len(texts)}건 중 새로 계산 {len(todo)}건, {time.monotonic() - t0:.0f}초", flush=True)
        return [self.vectors[k] for k in keys]


RESET_NAME = re.compile(r"rag_v[0-9]+|rag_test_[0-9a-f]+")  # 개발 DB(rag_v21·rag_v22, 시연 DEMO_DB)·통합 시험 DB(conftest) 이름
PROTECTED_DBS = {"rag", "rag_dev", "postgres", "template0", "template1"}  # 서비스(infra/app/.env.example)·시스템 DB


def reset_refusal(dsn: str, env=os.environ) -> str | None:
    """--reset 으로 지워도 되는지: 이 기기의 DB 이고 이름이 개발·시험 규칙에 맞을 때만 None, 아니면 거부 이유.
    주소는 DSN 의 호스트(여럿이면 모두)·`?host=`, 없으면 PGHOST, 그것도 없으면 유닉스 소켓(이 기기).
    asyncpg(0.32.0 connect_utils)와 같게 읽음: netloc 은 첫 @ 에서 자르고, `?service=` 는 서비스 파일의 host 로 붙어 주소를 알 수 없어 거부.
    문자열 판정이라 붙은 뒤 create_db 가 DROP 직전에 서버 주소를 한 번 더 확인함(원격을 루프백으로 끌어온 터널은 이름 규칙만 막음)."""
    url = urlsplit(dsn)
    query = parse_qs(url.query)
    if "service" in query:
        return "DSN 의 service 는 서비스 파일의 주소로 붙어 이 기기인지 알 수 없음"
    hostspec = url.netloc.partition("@")[2] if "@" in url.netloc else url.netloc
    hosts = [h for h in hostspec.split(",") if h] + [h for v in query.get("host", []) for h in v.split(",") if h]
    for h in hosts or [h for h in env.get("PGHOST", "").split(",") if h]:
        host = unquote(h[1:h.find("]")] if h.startswith("[") else h.split(":")[0]).lower()
        try:
            local = host.startswith("/") or host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = False
        if not local:
            return f"DB 주소 {host} 가 이 기기가 아님"
    name = url.path.lstrip("/")  # create_db 가 지우는 이름 그대로(디코딩 안 함)
    if name in PROTECTED_DBS:
        return f"DB {name} 는 서비스·시스템 DB"
    if not RESET_NAME.fullmatch(name):
        return f"DB {name!r} 가 개발·시험 이름(rag_v<숫자>·rag_test_<16진수>)이 아님"
    return None


async def create_db(dsn: str, reset: bool) -> None:
    url = urlsplit(dsn)
    name = url.path.lstrip("/")
    admin = await asyncpg.connect(url._replace(path="/postgres").geturl())
    try:
        if await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            if not reset:
                sys.exit(f"DB {name} 가 이미 있습니다. 다시 만들려면 --reset")
            # 마지막 벽: 문자열 판정을 어떤 길로 빠져나가도 실제로 붙은 서버가 원격이면 지우지 않음
            addr = await admin.fetchval("SELECT inet_server_addr()")  # 유닉스 소켓이면 NULL. asyncpg 는 ipaddress 값으로 줌
            if addr is not None and not ipaddress.ip_interface(str(addr)).ip.is_loopback:
                sys.exit(f"--reset 거부: 붙은 DB 서버 {addr} 가 이 기기가 아님")
            await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()


def load_concept_terms(concepts: list[dict]) -> str:
    """tsv 를 자르기 전에 v2 사전을 Kiwi 에 올림. 서버(settings/ontology.py)처럼 승인·켜진 개념만, 판은 그 개념들의 dict_version."""
    live = [c for c in concepts if c["status"] == "approved" and c["is_active"]]
    version = ",".join(sorted({c["dict_version"] for c in live}))
    load_dictionary([ConceptTerm(c["canonical_term"], tuple(c["synonyms"])) for c in live], version)
    return version


async def insert_all(conn, inp: Inputs, chunk_vecs, law_vecs, dict_version: str) -> None:
    async with conn.transaction():
        await conn.execute("DELETE FROM ontology_concept")  # init.sql 시드 사전을 v2 사전으로 바꿈
        await conn.executemany(
            # 현행 포인터도 여기서 넣음(FK 없음). 나중에 UPDATE 하면 BEFORE UPDATE 트리거가 updated_at 을 NOW() 로 덮음
            "INSERT INTO document (doc_id, title, doc_type, source_tier, knowledge_pack, dept_owner, allowed_depts, security_level,"
            " classification_method, is_admin_review_needed, review_reason, is_discoverable, replaced_by_doc_id, sync_quarter,"
            " last_verified_at, current_version_id, updated_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)",
            [(d["doc_id"], d["title"], d["doc_type"], d["source_tier"], d["knowledge_pack"], d["dept_owner"], d["allowed_depts"],
              d["security_level"], d["classification_method"], d["is_admin_review_needed"], blank(d["review_reason"]),
              d["is_discoverable"], blank(d["replaced_by_doc_id"]), d["sync_quarter"], stamp(d["last_verified_at"]),
              d["current_version_id"], stamp(d["updated_at"])) for d in inp.doc_rows.values()])
        await conn.executemany(
            "INSERT INTO document_version (version_id, doc_id, doc_version, sync_quarter, source_origin, uploaded_by, snapshot_uri,"
            " raw_markdown, pii_masked_count, chunk_archive_uri, content_hash, version_status, effective_from, effective_to,"
            " source_org, source_url, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)",
            [(v["version_id"], v["doc_id"], v["doc_version"], v["sync_quarter"], v["source_origin"], blank(v["uploaded_by"]),
              blank(v["snapshot_uri"]), inp.raw[v["version_id"]], v["pii_masked_count"], blank(v["chunk_archive_uri"]),
              v["content_hash"], v["version_status"], day(v["effective_from"]), day(v["effective_to"]), blank(v["source_org"]),
              blank(v["source_url"]), stamp(v["created_at"])) for v in inp.versions])
        await conn.executemany(
            "INSERT INTO chunk (chunk_id, doc_id, version_id, chunk_index, section_path, content, tsv, embedding,"
            " applied_dict_version) VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec, $9)",
            [(c["chunk_id"], c["doc_id"], c["version_id"], int(c["chunk_index"]), c["section_path"], c["content"],
              tsv_source(c["title"], c["section_path"], c["content"]), str(v), dict_version)
             for c, v in zip(inp.chunks, chunk_vecs)])
        # 개념: 상위 개념 참조(parent_concept_id)가 순서와 관계없이 맞게 두 번에 나눠 넣음
        await conn.executemany(
            "INSERT INTO ontology_concept (concept_id, dict_version, schema_version, canonical_term, synonyms, term_type, dept_owner,"
            " related_doc_ids, description, knowledge_pack, source_type, source_doc_id, security_level, allowed_depts, status, is_active)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)",
            [(c["concept_id"], c["dict_version"], c["schema_version"], c["canonical_term"], c["synonyms"], c["term_type"],
              c["dept_owner"], c["related_doc_ids"], c["description"], c["knowledge_pack"], c["source_type"],
              blank(c["source_doc_id"]), c["security_level"], c["allowed_depts"], c["status"], c["is_active"]) for c in inp.concepts])
        await conn.executemany("UPDATE ontology_concept SET parent_concept_id = $1 WHERE concept_id = $2",
                               [(c["parent_concept_id"], c["concept_id"]) for c in inp.concepts if c["parent_concept_id"]])
        await conn.executemany(EDGE_SQL, graph_edges(inp.head, inp.conflicts))
        # 법령: 사내 document·chunk 와 따로(4.15)
        await conn.executemany(
            "INSERT INTO law_reference (law_version_id, doc_code, law_version, title, category, source_org, promulgated_date,"
            " effective_from, effective_to, source_type, raw_uri, content_markdown, status, collected_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)",
            [(r["law_version_id"], r["doc_code"], r["law_version"], r["title"], r["category"], blank(r["source_org"]),
              day(r["promulgated_date"]), day(r["effective_from"]), day(r["effective_to"]), r["source_type"], blank(r["raw_uri"]),
              r["content_markdown"], r["status"], stamp(r["collected_at"])) for r in inp.laws])
        await conn.executemany(
            "INSERT INTO law_chunk (law_chunk_id, law_version_id, doc_code, chunk_index, section_path, content, tsv, embedding)"
            " VALUES ($1, $2, $3, $4, $5, $6, to_tsvector('simple', $7), $8::halfvec)",
            [(lc["law_chunk_id"], lc["law_version_id"], lc["doc_code"], int(lc["chunk_index"]), lc["section_path"], lc["content"],
              tsv_source(inp.law_titles[lc["law_version_id"]], lc["section_path"], lc["content"]), str(v))
             for lc, v in zip(inp.law_chunks, law_vecs)])


COUNT_SQL = """
SELECT (SELECT count(*) FROM document) AS documents, (SELECT count(*) FROM document_version) AS versions,
       (SELECT count(*) FROM chunk) AS chunks,
       (SELECT count(*) FROM chunk c JOIN document d ON d.current_version_id = c.version_id) AS current_chunks,
       (SELECT count(*) FROM ontology_concept) AS concepts,
       (SELECT count(*) FROM knowledge_assertion WHERE is_active) AS assertions,
       (SELECT count(*) FROM law_reference) AS laws, (SELECT count(*) FROM law_chunk) AS law_chunks
"""


async def main(reset: bool, check_only: bool) -> None:
    cfg = Config.from_env()
    if reset and (why := reset_refusal(cfg.database_url)):  # 입력·임베딩·DB 연결 전에 멈춤(지우는 것 없음)
        sys.exit(f"--reset 거부: {why}")
    data = Path(os.environ["RAG_DATA_DIR"])
    t0 = time.monotonic()
    tok = load_verified_tokenizer(cfg.embed_tokenizer_path, cfg.embed_tokenizer_sha256)
    inp = Inputs(data, Path(os.environ["RAG_REFINED_ROOT"]),
                 Path(os.environ.get("RAG_CONFLICTS") or data.parent / "dictionary" / "conflicts.yaml"))
    max_tokens = inp.check_token_limit(tok, cfg.embed_max_tokens)
    print(f"입력: 문서 {len(inp.doc_rows)}·버전 {len(inp.versions)}·청크 {len(inp.chunks)}·개념 {len(inp.concepts)}·"
          f"법령 {len(inp.laws)}·법령 조각 {len(inp.law_chunks)}, 맞춤 {time.monotonic() - t0:.1f}초")
    print(f"임베딩 입력 최대 {max_tokens}/{cfg.embed_max_tokens} 토큰, 아카이브 {inp.archive_rows}판, SHA-256 확인 {inp.manifest_files}파일")
    if check_only:
        return

    init_sql = Path(os.environ["RAG_INIT_SQL"]).read_text(encoding="utf-8")
    client = OpenAIEmbeddingClient(cfg.embed_base_url, cfg.embed_model, EMBED_TIMEOUT_S, cfg.embed_api_key,
                                   tokenizer=tok, max_tokens=cfg.embed_max_tokens)
    cache = EmbedCache(os.environ.get("EMBED_CACHE"), cfg.embed_model)
    t1 = time.monotonic()
    chunk_vecs = cache.embed(client, inp.chunk_texts, "사내 조각")
    t2 = time.monotonic()
    law_vecs = cache.embed(client, inp.law_texts, "법령 조각")
    t3 = time.monotonic()

    dict_version = load_concept_terms(inp.concepts)
    await create_db(cfg.database_url, reset)
    conn = await asyncpg.connect(cfg.database_url)
    try:
        await conn.execute(init_sql)
        await insert_all(conn, inp, chunk_vecs, law_vecs, dict_version)
        t4 = time.monotonic()
        loaded = tokenize._loaded_key  # tsv 를 자른 사전(용어 집합·판)
        ontology._current = None
        await ontology.reload_if_changed(conn)  # 서버가 DB 에서 올리는 사전이 같은 용어·판이어야 함
        assert tokenize._loaded_key == loaded, "서버가 올린 사전이 tsv 를 자른 사전과 다름"
        counts = dict(await conn.fetchrow(COUNT_SQL))
    finally:
        await conn.close()
    print(counts, f"사전 {dict_version}")
    print(f"임베딩 사내 {t2 - t1:.0f}초·법령 {t3 - t2:.0f}초, 넣기 {t4 - t3:.0f}초, 전체 {time.monotonic() - t0:.0f}초")


if __name__ == "__main__":
    args = sys.argv[1:]
    asyncio.run(main("--reset" in args, "--check" in args))
