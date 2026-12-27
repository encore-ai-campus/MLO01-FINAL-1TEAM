"""문서 처리 단계(파이프라인 구현 계획 B.4~B.6): 원본 읽기 → 입력 검사 → 내용 해시 → 문서 유입 분기 → 정제·마스킹 →
청크 분할 → 임베딩 재사용 판정. DB·객체 저장소를 부르지 않는 순수 함수이고, 직전 상태(`Previous`)는 부르는 쪽이 읽어 넘깁니다.

규칙: W1-R4-03A v0.6 4.1(오류 코드)·4.5(분기 표), 경계 계약 v2.0.1 3.5(임베딩 재사용)·4.5(버전 번호)·5.2(해시)·5.4(검사).
"""
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tokenizers import Tokenizer

from rag_shared.chunking import Chunk, ChunkTokenLimitExceeded, TooManyChunks, chunk_markdown
from rag_shared.embed_tokens import EMBED_MAX_TOKENS
from rag_shared.cleanse import DEFAULT_PII_TYPES, cleanse, mask_pii
from rag_shared.source_check import validate_source
from rag_shared.version_header import content_hash, parse_source, version_id

BranchKind = Literal["skip", "retire", "new_doc", "version_up", "classify", "stage_pending", "failed"]
_VERSION = re.compile(r"v(\d+)\.(\d+)")


@dataclass(frozen=True)
class Branch:
    """문서 유입 분기. skip 건너뜀 · retire 보관 · new_doc 새 문서 · version_up 버전 올림 · classify 자동 분류가 필요함
    (머리말 없음, 분류 결과로 검수 대기 또는 게시) · failed 데이터 오류(`errors`)."""
    kind: BranchKind
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    meta: dict[str, Any]  # 머리말 없으면 {}
    body: str
    has_header: bool
    parse_error: str | None = None  # 여는 `---` 는 있는데 닫는 줄이 없음


@dataclass(frozen=True)
class Previous:
    """그 문서 ID 의 직전 상태(PostgreSQL). 처음 보는 문서면 `None` 을 넘깁니다."""
    latest_content_hash: str  # 가장 최근 버전(상태와 관계없음: 반려·급히 내린 내용이 그대로 다시 와도 건너뜀)
    classification_method: str  # manual_frontmatter | auto_dict_rule
    used_versions: tuple[str, ...]  # 그 문서가 쓴 문서 버전 값 전부(반려 포함, 4.5)
    other_live_paths: int = 0  # 이 원본 경로 말고 같은 문서 ID 를 가진 살아 있는 원본 경로 수
    embeddings: Mapping[str, Sequence[float]] = field(default_factory=dict)  # 직전 버전 청크의 임베딩 입력 글 → 벡터
    current_body: str | None = None  # 현행 버전의 저장된 본문(정제 · 가림을 마친 글). 가리는 규칙이 늘었는지 봄. 되돌렸거나 반려했으면 가장 최근 버전이 아님
    is_relinked: bool = False  # 이번 원본이 머리말에 없는 연결(대신할 양식)을 새로 정함


@dataclass(frozen=True)
class Processed:
    branch: Branch
    meta: dict[str, Any]
    content_hash: str | None = None
    doc_version: str | None = None
    version_id: str | None = None
    body: str | None = None  # 정제·마스킹한 본문(버전 머리말은 게시 함수가 붙임)
    pii_counts: Mapping[str, int] = field(default_factory=dict)
    chunks: tuple[Chunk, ...] = ()
    reuse: Mapping[str, Sequence[float]] = field(default_factory=dict)  # 청크 ID → 복사할 임베딩
    compute: tuple[Chunk, ...] = ()  # 새로 임베딩할 청크
    warnings: tuple[str, ...] = ()


def read_source(text: str) -> Source:
    """원본(텍스트 모드로 읽어 BOM·줄바꿈을 맞춘 글) → 머리말·본문. 다른 형식은 워커가 먼저 글로 바꿔 넘김(`convert_step`)."""
    if not text.startswith("---"):
        return Source({}, text.strip(), False)
    try:
        meta, body = parse_source(text)
    except ValueError:
        return Source({}, text.strip(), False, "DATA:FRONTMATTER_PARSE")
    return Source(meta, body, True)


def _is_doc_id_changed(doc_id, path_doc_id_before: str | None) -> bool:
    return bool(path_doc_id_before) and doc_id != path_doc_id_before


def _has_manual_classification(prev: Previous | None) -> bool:
    return prev is not None and prev.classification_method != "auto_dict_rule"


def _is_same_content(prev: Previous, digest: str | None) -> bool:
    return digest is not None and digest == prev.latest_content_hash


def _hides_more(prev: Previous, body: str, pii_types: Iterable[str]) -> bool:
    """내용은 같은데 가리는 규칙이 늘어, 지금 가리면 현행 글보다 더 가려지는지. 다시 올리면 새 판이 되어야 남은 값이 현행에서 사라짐.
    정제나 다른 까닭으로 달라진 글은 아님: 저장된 글을 한 번 더 가린 것과 같을 때만."""
    if prev.current_body is None:
        return False
    now = mask_pii(cleanse(body), pii_types)[0]
    return now != prev.current_body and now == mask_pii(prev.current_body, pii_types)[0]


def _is_worth_a_version(prev: Previous, body: str, pii_types: Iterable[str]) -> bool:
    """내용이 같아도 새 판으로 받을지."""
    return prev.is_relinked or _hides_more(prev, body, pii_types)


def decide_branch(source: Source, prev: Previous | None, *, errors: Sequence[str] = (), is_deleted: bool = False,
                  path_doc_id_before: str | None = None, digest: str | None = None, pii_types: Iterable[str] = ()) -> Branch:
    """W1-R4-03A 4.5 의 표를 위에서부터. `errors` 는 입력 검사 결과, `path_doc_id_before` 는 같은 원본 경로에서 직전에
    들어온 문서 ID, `digest` 는 내용 해시, `pii_types` 는 가릴 개인정보 종류. 머리말 없는 원본의 `prev` 는 그 경로의 직전 문서 ID 로 읽은 것."""
    if is_deleted:  # 1
        return Branch("retire") if prev is not None and prev.other_live_paths == 0 else Branch("skip")
    doc_id = source.meta.get("doc_id")
    errs = [source.parse_error] if source.parse_error else list(errors)  # 2: 검사 + 이전 상태가 있어야 아는 검사
    if source.has_header and _is_doc_id_changed(doc_id, path_doc_id_before):
        errs.append("DATA:DOC_ID_CHANGED")
    if prev is not None and prev.other_live_paths > 0:
        errs.append("DATA:DUPLICATE_DOC_ID")
    if not source.has_header and _has_manual_classification(prev):
        errs.append("DATA:FRONTMATTER_REMOVED")  # 자동 분류로 열람 대상이 몰래 바뀌는 것을 막음
    if errs:
        return Branch("failed", tuple(errs))
    is_same = prev is not None and _is_same_content(prev, digest)
    if is_same and not _is_worth_a_version(prev, source.body, pii_types):  # 3
        return Branch("skip")
    if prev is None:  # 4·5
        return Branch("new_doc" if source.has_header else "classify")
    return Branch("version_up" if source.has_header else "classify")  # 6·7


def next_doc_version(used: Iterable[str]) -> str:
    """경계 계약 4.5: 첫 버전 v1.0, 다음은 가장 큰 앞자리의 가장 큰 뒷자리 + 1(숫자로 비교, 앞자리는 올리지 않음).
    `used` 에는 반려된 번호까지 넣습니다(다시 쓰지 않음). 모양이 틀린 값은 ValueError."""
    parsed = []
    for label in used:
        m = _VERSION.fullmatch(label)
        if not m:
            raise ValueError(f"문서 버전 값 모양이 아님: {label!r}")
        parsed.append((int(m[1]), int(m[2])))
    if not parsed:
        return "v1.0"
    major = max(a for a, _ in parsed)
    return f"v{major}.{max(b for a, b in parsed if a == major) + 1}"


def plan_embeddings(chunks: Iterable[Chunk], prev: Mapping[str, Sequence[float]]
                    ) -> tuple[dict[str, Sequence[float]], list[Chunk]]:
    """(청크 ID → 복사할 임베딩, 새로 임베딩할 청크). 직전 버전과 임베딩 입력 글이 같으면 복사(경계 계약 3.5)."""
    reuse: dict[str, Sequence[float]] = {}
    compute: list[Chunk] = []
    for c in chunks:
        if c.embed_text in prev:
            reuse[c.chunk_id] = prev[c.embed_text]
        else:
            compute.append(c)
    return reuse, compute


def process_document(source: Source, prev: Previous | None, *, departments: Mapping[str, bool], tok: Tokenizer,
                     mask: bool = True, pii_types: Iterable[str] = DEFAULT_PII_TYPES, is_deleted: bool = False,
                     path_doc_id_before: str | None = None, max_tokens: int = EMBED_MAX_TOKENS) -> Processed:
    """B.1~B.5 를 잇습니다. 새 문서·버전 올림이면 청크와 임베딩 계획까지, 그 밖의 분기는 분기만 돌려줍니다.
    같은 내용이라도 가리는 규칙이 늘었거나 연결이 달라졌으면 새 판입니다.
    `mask` 는 사내 문서·사규 빌더 경로에서만 참(데이터 팩·법령은 마스킹하지 않음, 경계 계약 5.5)."""
    meta = dict(source.meta)
    errors, warnings = ([], []) if is_deleted or not source.has_header else validate_source(meta, departments=departments)
    digest = content_hash(meta, source.body) if source.has_header and not errors else None  # 정제·마스킹 전 본문(5.2)
    branch = decide_branch(source, prev, errors=errors, is_deleted=is_deleted, path_doc_id_before=path_doc_id_before,
                           digest=digest, pii_types=pii_types if mask else ())
    if branch.kind not in ("new_doc", "version_up"):
        return Processed(branch, meta, digest, warnings=tuple(warnings))

    body = cleanse(source.body)
    pii_counts: Mapping[str, int] = {}
    if mask:
        body, pii_counts = mask_pii(body, pii_types)
    if not body.strip():
        return Processed(Branch("failed", ("DATA:EMPTY_BODY",)), meta, digest, warnings=tuple(warnings))
    doc_version = next_doc_version(prev.used_versions if prev else ())  # 운영 적재는 머리말의 판 표기를 쓰지 않음(4.5)
    try:
        chunks = chunk_markdown({**meta, "doc_version": doc_version}, body, tok, max_tokens)
    except ChunkTokenLimitExceeded:
        return Processed(Branch("failed", ("DATA:EMBED_TOKEN_LIMIT",)), meta, digest, warnings=tuple(warnings))
    except TooManyChunks:
        return Processed(Branch("failed", ("DATA:TOO_MANY_CHUNKS",)), meta, digest, warnings=tuple(warnings))
    reuse, compute = plan_embeddings(chunks, prev.embeddings if prev else {})
    return Processed(branch, meta, digest, doc_version, version_id(meta["doc_id"], doc_version, digest), body, pii_counts,
                     tuple(chunks), reuse, tuple(compute), tuple(warnings))
