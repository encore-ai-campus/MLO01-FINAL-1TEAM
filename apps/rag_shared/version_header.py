"""원천 머리말 읽기·내용 해시·버전 ID·버전 머리말 (경계 계약 5.4·5.2·4.10·5.1).

파이프라인·사규 빌더·시드 들여오기와 서버가 같은 함수를 씁니다. 해시·ID 는 메인기획 정제 스크립트·조각 규격과 같은 값을 냅니다.
머리말 키 검사(5.4 의 필수 키·허용 값)는 이 모듈의 일이 아닙니다(적재하는 쪽이 함).
"""
import hashlib
import json
import math
import re
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

import yaml

FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n(.*)\Z", re.S)
HEADER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.S)
HASH_META_KEYS = ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name",
                  "dept_owner", "allowed_depts", "effective_from", "effective_to", "step_prev", "step_next",
                  "glossary_terms", "required_form_id", "source_org", "source_url")  # 5.2
HEADER_KEYS = ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner",
               "allowed_depts", "security_level", "effective_from", "source_org", "source_url", "classification_method",
               "confidence_score", "review_reason", "step_prev", "step_next", "required_form_id", "glossary_terms")  # 5.1 의 순서

REPLACES_KEY = "replaces_doc_id"  # 이 사규가 대신할 표준 양식. 빌더의 발행에서 서버만 적고, 게시할 때 그 양식에 연결을 남김

HEAD_CHARS = 4096  # 머리말을 읽으려고 본문 앞에서 가져오는 글자 수. 이보다 긴 머리말은 읽을 수 없는 것으로 봄
TERMS_ROOM = 3500  # 용어 목록까지 넣은 머리말이 이보다 길면 목록을 비움: 용어 때문에 문서가 닫히지 않게

INT_TEXT = re.compile(r"[0-9]+")  # 정수로 읽는 글: ASCII 숫자만(자릿수 무관, 정제 스크립트와 같음). `²`·아랍 숫자는 문자열로 남아 검사가 값 오류로 돌려줌

LIST_KEYS = ("step_prev", "step_next", "glossary_terms", "allowed_depts")  # 한 줄에 하나씩 적은 목록도 읽는 칸
# 글 하나가 아닌 항목(YAML 1.2.2 5.3 의 표시 글자로 시작, 안의 목록, `키: 값`)
NOT_ONE_TEXT = re.compile(r"""[\[\]{}&*!|>%@`]|[-?](\s|$)|[^"'].*:(\s|$)|(["']).*?\3\s*:(\s|$)""")


def _is_quoted(val: str, quote: str) -> bool:
    return val.startswith(quote) and val.endswith(quote)


def _scalar_or_list(raw: str) -> Any:
    val = raw.strip()
    if val.startswith("[") and val.endswith("]"):
        return [item for part in val[1:-1].split(",") if (item := part.strip().strip('"').strip("'"))]
    if _is_quoted(val, '"') or _is_quoted(val, "'"):  # 스크립트 그대로(`"` 한 글자면 빈 값)
        return val[1:-1]
    return int(val) if INT_TEXT.fullmatch(val) else val  # `isdigit` 은 "²"·아랍 숫자도 참이고, 4,300자리를 넘으면 int 가 거절(ValueError → 읽기 오류)


def _listed(value: Any) -> Any:
    """목록 칸의 값. 글 하나는 한 개짜리 목록이고, 목록도 글도 아닌 값은 그대로 두어 검사(`source_check`)가 틀린 값으로 알림.
    `null` 은 판의 머리말(`render_header`)이 빈 칸에 적는 말이고 `~` 도 YAML 의 빈 값(1.2.2 10.3.2)이라 빈 값으로 봄."""
    if value in (None, "", "null", "~"):
        return []
    return [value] if isinstance(value, str) else value


def _uncommented(val: str) -> str:
    """값 뒤의 주석을 뗌. 큰따옴표로 연 값은 닫는 따옴표 뒤를 모두 버림."""
    if val.startswith('"'):
        end = val.find('"', 1)
        return val[:end + 1] if end > 0 else val
    return re.sub(r"(?<!\s)\s+#.*$", "", val)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _items(key_line: str, lines: Iterable[str]) -> list[str] | dict | None:
    """칸 다음 줄부터 `- 글` 로 한 줄에 하나씩 적은 목록(YAML 1.2.2 8.2.1). 그런 줄이 없으면 None.
    글 하나가 아닌 항목(`키: 값`, 안의 목록, 여러 줄에 걸친 글)이나 `-` 없이 들여 쓴 값이 있으면 빈 dict: 일부만 읽지 않고 검사(`source_check`)가 틀린 값으로 알림."""
    items, depth = [], math.inf
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        at, dash = _indent(line), re.match(r"-(\s|$)", s)
        if not dash and at <= (_indent(key_line) if depth == math.inf else depth):
            break
        depth = min(depth, at)
        if at > depth or not dash:  # 앞 항목이나 칸에 딸린 줄
            return {}
        raw = s[1:].strip()
        val = "" if raw.startswith("#") else _uncommented(raw)
        if NOT_ONE_TEXT.match(raw if raw.startswith('"') else val):
            return {}
        items.append(val.strip('"').strip("'"))
    return None if depth == math.inf else [item for item in items if item]


def parse_source(text: str) -> tuple[dict[str, Any], str]:
    """원천 파일(텍스트 모드로 읽은 글) → (선택 키 기본값을 채운 머리말, 앞뒤 공백을 자른 본문). 정제 스크립트 `parse_markdown_doc` 의 읽기와 같음
    (목록 칸에 적은 글 하나와 한 줄에 하나씩 적은 목록만 다름: 스크립트는 버림).
    YAML 일반 파서가 아님: 한 줄 `키: 값` 과 목록 칸(`LIST_KEYS`)의 한 줄에 하나씩 적은 항목만 읽고, `[a, b]` 는 문자열 목록, 따옴표 없는 ASCII 숫자는 자릿수와 관계없이 정수, 그 밖은 문자열(5.2).
    머리말이 없거나 숫자가 정수 변환 상한(4,300자리)을 넘으면 ValueError."""
    m = FRONTMATTER.match(text)
    if not m:
        raise ValueError("머리말(---)이 없습니다")
    meta: dict[str, Any] = {}
    lines = m[1].splitlines()
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if ":" not in s:
            continue
        key, val = s.split(":", 1)
        key, val = key.strip(), _uncommented(val.strip())
        items = _items(line, lines[i:]) if key in LIST_KEYS and val[:1] in ("", "#") else None
        meta[key] = _scalar_or_list(val) if items is None else items
    meta.setdefault("chapter_id", "ch00")
    meta.setdefault("chapter_name", "공통·미분류")
    for k in ("step_prev", "step_next", "glossary_terms"):
        meta[k] = _listed(meta.get(k))
    for k in ("effective_from", "effective_to", "source_org", "source_url"):
        meta.setdefault(k, "")
    # COMPAT(version_tag): 옛 머리말 키를 여기서 한 번만 doc_version 으로 바꿈(메인기획 대기 항목 확정 회신(2026-11-27) ②).
    # 안쪽 코드는 doc_version 만 읽음. 릴리스 전, 메인기획 정제본·더미가 doc_version 으로 바뀐 뒤 이 두 줄을 지움.
    if meta.get("doc_version") in (None, "") and "version_tag" in meta:
        meta["doc_version"] = meta.pop("version_tag")
    return meta, m[2].strip()


def content_hash(meta: Mapping[str, Any], body: str) -> str:
    """5.2. `meta`·`body` 는 parse_source 결과. 목록은 정렬해 넣어 순서가 달라도 같은 값."""
    payload = {k: sorted(str(x) for x in v) if isinstance(v, list) else v for k in HASH_META_KEYS for v in [meta.get(k, "")]}
    meta_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{meta_json}\n---\n{body}".encode("utf-8")).hexdigest()


def version_id(doc_id: str, doc_version: str, content_hash: str) -> str:
    """4.10. PostgreSQL(`document_version.version_id`)과 파이프라인이 같은 값을 씀. 이름 규칙(`{doc_id}::{doc_version}::{content_hash}`)은 바꾸지 않음."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"rag-policy://document-version/{doc_id}::{doc_version}::{content_hash}"))


def own_header(raw: str | None, doc_id: str) -> dict:
    """`doc_id` 문서의 판 원문에서 읽은 머리말. 읽을 수 없거나 다른 문서의 머리말이면 빈 값."""
    head = header_or_empty(raw or "")
    return head if head.get("doc_id") == doc_id else {}


def render_header(meta: Mapping[str, Any]) -> str:
    """5.1 버전 머리말(`---` 두 줄 포함). 키와 순서는 HEADER_KEYS 로 고정하고 없는 키는 null. 대신할 양식은 있을 때만, 용어 목록은 자리가 남을 때만."""
    replaces = {REPLACES_KEY: meta[REPLACES_KEY]} if meta.get(REPLACES_KEY) else {}

    def rendered(terms: Any) -> str:
        head = yaml.safe_dump({k: meta.get(k) for k in HEADER_KEYS} | {"glossary_terms": terms} | replaces, allow_unicode=True, sort_keys=False,
                              default_flow_style=None, width=10**6)
        return f"---\n{head}---\n"
    header = rendered(meta.get("glossary_terms"))
    return header if len(header) <= TERMS_ROOM else rendered(None)


def split_header(raw: str) -> tuple[dict, str]:
    """`raw_markdown` → (머리말, 본문). 머리말이 없으면 ({}, 그대로), 있는데 읽을 수 없으면 ({}, 머리말 뗀 본문)."""
    m = HEADER.match(raw)
    if not m:
        return {}, raw
    try:
        meta = yaml.safe_load(m[1])
    except yaml.YAMLError:
        meta = None
    return (meta if isinstance(meta, dict) else {}), body_of(raw)


def body_of(raw: str) -> str:
    """머리말을 뗀 본문. 머리말을 해석하지 않아 내용이 깨진 판도 본문은 뗌."""
    m = HEADER.match(raw)
    return raw[m.end():] if m else raw


def header_or_empty(raw: str) -> dict:
    """머리말. 깨진 날짜 · 너무 깊은 글처럼 `split_header` 가 예외를 내는 것도 `{}`.
    열람을 판정하는 자리에는 `{}` 가 모든 문서를 보는 사람 말고는 닫힘일 때만 씀(지난 판). 검수 화면(`_review_access`)은 `review_a` 설정이 있는 역할을 통과시키므로 쓰지 않음:
    지금은 오류로 끝나는 못 읽은 대기 판의 본문이 열리게 됨."""
    try:
        return split_header(raw)[0]
    except (ValueError, RecursionError):
        return {}
