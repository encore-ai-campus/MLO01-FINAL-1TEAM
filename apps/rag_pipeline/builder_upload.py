"""사규 빌더의 발행(builder.md 5.2 · 6.2): 업로드에 더하는 입력 넷과 근거 문서의 재판정. 접수 · 저장 · 검수 판정은 여느 업로드와 같음(`ingestion`).

빌더 화면이 이미 본 것을 서버가 다시 봄: 이 API 를 바로 불러도 못 보는 문서를 근거로 쓰거나 근거보다 넓게 열 수 없음.
"""
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from starlette.datastructures import FormData

from rag_pipeline.document_lookup import DocInfo, LookupDoc
from rag_shared.errors import ApiError
from rag_shared.policy import approval_scope_fits
from rag_shared.policy.document_view import Viewer, can_view
from rag_shared.policy.protection import denial_reason, withheld
from rag_shared.processing import Source
from rag_shared.source_check import RULE, TEMPLATE, is_doc_id
from rag_shared.source_header import invalid
from rag_shared.version_header import REPLACES_KEY

BUILDER = "builder"  # 접수의 길(`via`) · 종류(`source_type`)와 판의 `source_origin` 이 같은 낱말(15차 2절 5번)
VIAS = ("upload", BUILDER)
BUILDER_FIELDS = ("figures_confirmed", "source_doc_ids", REPLACES_KEY)


@dataclass(frozen=True)
class Publishing:
    """빌더가 발행한다고 표시한 업로드 하나."""
    source_doc_ids: tuple[str, ...]  # 근거로 고른 문서. 법령만 썼으면 비어 있음
    replaces_doc_id: str | None  # 이 사규가 대신할 표준 양식

    def detail(self) -> dict[str, Any]:
        """감사 `builder_publish` 에 더하는 칸(16차 107줄)."""
        return {"via": BUILDER, "source_origin": BUILDER, "source_doc_ids": list(self.source_doc_ids),
                "replaces_doc_id": self.replaces_doc_id, "figures_confirmed": True}


def read_publishing(form: FormData, max_sources: int) -> Publishing | None:
    """빌더의 발행이 아니면 None. 여느 업로드에 빌더의 칸이 오면 422(무시하면 발행으로 여긴 화면이 기록이 없는 것을 모름)."""
    via = form.get("via", "upload")
    if via not in VIAS:
        raise invalid(["DATA:INVALID_VALUE:via"])
    if via != BUILDER:
        if sent := [name for name in BUILDER_FIELDS if name in form]:
            raise invalid([f"DATA:INVALID_VALUE:{name}" for name in sent], "사규 빌더의 발행(via=builder)에만 보내는 칸입니다.")
        return None
    if form.get("figures_confirmed") != "true":
        raise invalid(["DATA:INVALID_VALUE:figures_confirmed"], "핵심 수치를 확인한 뒤 발행합니다.")
    if "source_doc_ids" not in form:
        raise invalid(["DATA:MISSING_FIELD:source_doc_ids"], "근거로 고른 문서를 모두 보냅니다. 법령만 썼으면 빈 글자를 보냅니다.")
    sources = tuple(dict.fromkeys(doc_id for sent in form.getlist("source_doc_ids") for part in str(sent).split(",") if (doc_id := part.strip())))
    if len(sources) > max_sources or not all(map(is_doc_id, sources)):
        raise invalid(["DATA:INVALID_VALUE:source_doc_ids"], f"근거 문서는 문서 ID 로 {max_sources}개까지 보냅니다.")
    replaces = str(form.get(REPLACES_KEY) or "").strip() or None
    if replaces is not None and not is_doc_id(replaces):
        raise invalid([f"DATA:INVALID_VALUE:{REPLACES_KEY}"])
    return Publishing(sources, replaces)


def _open(view: Viewer, doc: DocInfo | None) -> bool:
    """근거 · 양식으로 쓸 수 있는 문서: 게시돼 있고(승인 전 초안은 등급과 상관없이 없는 것, 서비스 기획서 v2.0 42줄) 볼 수 있음."""
    if doc is None or not doc.is_published:
        return False
    return can_view(view, asdict(doc))


@dataclass(frozen=True)
class Rule:
    """발행할 사규와 발행하는 사람이 볼 수 있는 범위."""
    doc_id: str | None  # 서버가 매길 번호면 None
    doc_type: str
    scope: Mapping[str, Any]  # 등급과 허용 부서
    view: Viewer


async def check_publishing(publishing: Publishing, rule: Rule, lookup: LookupDoc, deny: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
    """근거와 대신할 양식을 봄.
    없는 문서와 못 보는 문서는 응답도 하는 일도 같음: 모두 찾아보고, 막은 것마다 `acl_denied` 를 남김(16차 92줄)."""
    named = tuple(dict.fromkeys((*publishing.source_doc_ids, *([publishing.replaces_doc_id] if publishing.replaces_doc_id else ()))))
    docs = {name: await lookup(name) for name in named}
    if hidden := [name for name in named if not _open(rule.view, docs[name])]:
        for name in hidden:
            doc = docs[name]
            reason = denial_reason(doc.security_level) if doc is not None and doc.is_published else "not_found"
            await deny({"via": "builder_sources", "doc_id": name, "http_status": 404, "reason": reason})
        raise ApiError(404, "NOT_FOUND", "근거로 고른 문서를 찾을 수 없습니다.")
    if wider := [name for name in publishing.source_doc_ids if not approval_scope_fits(rule.scope, {"security_level": docs[name].security_level, "allowed_depts": list(docs[name].allowed_depts)})]:
        raise invalid([f"SCOPE_WIDER_THAN_SOURCE:{name}" for name in wider], "근거 문서를 볼 수 없는 사람에게 공개할 수 없습니다.")
    if publishing.replaces_doc_id is not None:
        await _check_template(publishing.replaces_doc_id, docs[publishing.replaces_doc_id], rule, lookup)


async def _check_template(name: str, template: DocInfo, rule: Rule, lookup: LookupDoc) -> None:
    """사규가 표준 양식을 대신함(04 ERD v2.5 89줄). A급 사규는 대신할 수 없음: 양식을 보는 사람에게 그 번호가 드러남."""
    is_rule_for_template = (rule.doc_type, template.doc_type) == (RULE, TEMPLATE)
    if not is_rule_for_template or withheld(rule.scope["security_level"]):
        raise invalid([f"DATA:INVALID_VALUE:{REPLACES_KEY}"], "사규만 표준 양식을 대신할 수 있고, A급 사규는 대신할 수 없습니다.")
    if template.replaced_by in (None, rule.doc_id):
        return
    if _open(rule.view, await lookup(template.replaced_by)):
        raise ApiError(409, "CONFLICT", "이미 다른 사규가 대신한 양식입니다.")
    # 대신한 사규를 볼 수 없으면 있다는 것도 알리지 않음(관리 상세도 null). 접수하고, 게시할 때 앞의 연결을 덮지 않음


async def replaces_notices(doc_id: str, template_id: str, view: Viewer, lookup: LookupDoc) -> tuple[str, ...]:
    """게시했지만 양식을 다른 사규가 먼저 대신해 이어지지 않았으면 그 경고. 양식이나 앞의 사규를 볼 수 없는 사람에게는 알리지 않음."""
    template = await lookup(template_id)
    if not _open(view, template):
        return ()
    first = template.replaced_by
    if first in (None, doc_id) or not _open(view, await lookup(first)):
        return ()
    return ("WARN:REPLACES_TAKEN",)


def take_replaces(source: Source) -> tuple[Source, str | None]:
    """빌더가 발행한 원본에서 서버가 적은 칸을 뗀 것과 그 값. 남은 머리말은 여느 업로드와 같은 검사를 지남."""
    meta = dict(source.meta)
    return Source(meta, source.body, source.has_header, source.parse_error), meta.pop(REPLACES_KEY, None)
