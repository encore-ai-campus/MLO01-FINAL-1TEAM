"""화면 입력 → 원본 머리말(경계 계약 5.4). 업로드 API 와 발행 전 점검이 같은 함수를 씀."""
import contextlib
import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from rag_shared.cleanse import reason_pii
from rag_shared.errors import ApiError
from rag_shared.policy_settings.input_pii_policy import InputPiiPolicy
from rag_shared.source_check import ID_PREFIX
from rag_shared.version_header import FRONTMATTER, INT_TEXT, REPLACES_KEY, body_of, own_header, parse_source

# 머리말이 없을 때 머리말 대신 받는 화면 입력(경계 계약 5.4). 이 순서로 머리말을 씀
FORM_KEYS = ("doc_id", "title", "doc_type", "source_tier", "knowledge_pack", "chapter_id", "chapter_name", "dept_owner",
             "allowed_depts", "security_level", "effective_from", "effective_to", "source_org", "source_url")
LINK_KEYS = ("step_prev", "step_next", "required_form_id")
REFUSED_KEYS = (*LINK_KEYS, "glossary_terms")  # 화면 입력으로 받지 않는 칸. 값을 보내면 거부하고, 연결 칸의 빈 값은 "연결을 비움"
HEADER_TEXT_KEYS = ("title", "chapter_name", "source_org", "source_url", "glossary_terms")  # 개인정보를 검사하는 머리말 글 값(15차 1절 2번)
# 회사가 정한 종류 말고도 머리말에서 늘 막는 것: 특정 사람의 급여(2026-12-27 사용자: 어느 문서에도 남으면 안 됨). 머리말은 해시에 들어가 가릴 수 없음
HEADER_BLOCKS = frozenset({"salary"})
# 개정에서 화면이 보내지 않으면 잇는 값(`kept_values`). 시행일은 판마다 새로 정하고 등급은 문서 값을 따르므로 잇지 않음
_ACCESS_KEYS = ("dept_owner", "allowed_depts")  # 늘 문서의 지금 값
_DOCUMENT_KEYS = ("title", "doc_type", "source_tier", "knowledge_pack")  # 게시된 적이 있으면 문서의 지금 값
_CELL = re.compile(r"(\s*)[A-Za-z_]\w*\s*:")  # 머리말의 칸 한 줄. 앞의 묶음은 들여쓰기
_VERSION_KEYS = ("chapter_id", "chapter_name", "source_org", "source_url", *LINK_KEYS)  # 늘 앞 판의 머리말


def kept_values(document: Mapping[str, Any], previous: str | None, *, published: bool) -> dict[str, Any]:
    """개정에서 이을 값. `document` 는 문서 행, `previous` 는 앞 판의 원문, `published` 는 앞 판이 게시된 적이 있는지.
    되돌린 판의 머리말에는 옛 업무 팩이 남아 있어 게시된 문서는 문서 행을 믿고, 게시된 적이 없는 문서의 행은 첫 판의 값에
    머물러 있어 머리말을 믿음. 앞 판의 머리말을 읽을 수 없으면 아무것도 잇지 않음."""
    head = own_header(previous, document["doc_id"])
    if not head:
        return {}
    current = document if published else head
    kept = ({k: document[k] for k in _ACCESS_KEYS} | {k: current.get(k) for k in _DOCUMENT_KEYS}
            | {k: head.get(k) for k in _VERSION_KEYS})
    return {k: [str(item) for item in v] if isinstance(v, list) else v for k, v in kept.items()}  # YAML 은 따옴표 없는 숫자를 정수로 읽음


def invalid(issues: list[str], message: str = "입력·머리말 검사에 걸렸습니다.") -> ApiError:
    return ApiError(422, "VALIDATION_FAILED", message, {"issues": issues})


def _line(key: str, value: Any) -> str:
    """`parse_source` 가 읽는 한 줄. 목록은 `[a, b]`, 정수는 그대로, 그 밖은 큰따옴표."""
    if isinstance(value, list):
        return f"{key}: [{', '.join(value)}]"
    return f"{key}: {value}" if isinstance(value, int) else f'{key}: "{value}"'


def _fallback_line(key: str, value: Any) -> str:
    """이은 값 한 줄. 앞 판이 갖고 있던 큰따옴표는 작은따옴표로 감싸야 같은 값으로 읽힘."""
    return f"{key}: '{value}'" if isinstance(value, str) and '"' in value else _line(key, value)


def _clean(value: Any) -> Any:
    """화면 입력 값 하나: 앞뒤 공백을 자른 글, 목록이면 빈 것을 뺀 글의 목록."""
    if isinstance(value, list):
        return [text for item in value if (text := str(item).strip())]
    return "" if value is None else str(value).strip()


def _form_meta(form: Mapping[str, Any], doc_id: str | None = None) -> dict[str, Any]:
    """화면 입력 → 머리말 값. 빈 값은 뺌. `doc_id` 는 서버가 매긴 문서 ID."""
    meta: dict[str, Any] = {"doc_id": doc_id} if doc_id else {}
    for key in FORM_KEYS:
        if key in meta:
            continue
        value = _clean(form.get(key))
        if key == "source_tier" and INT_TEXT.fullmatch(str(value)):  # 머리말 읽기와 같은 판정(`isdigit` 은 "²" 도 참)
            with contextlib.suppress(ValueError):  # 정수 변환 상한(4,300자리)을 넘는 숫자는 문자열로 남겨 검사가 값 오류로 돌려줌
                value = int(value)
        if value not in ("", []):
            meta[key] = value
    return meta


def number_prefix(form: Mapping[str, Any]) -> str:
    """머리말 없는 새 문서의 번호 앞부분 `{유형}-{소관 부서}-`(18차 1절 2번). 종류를 모르면 `IT`, 그 검사는 `validate_source` 가 함."""
    return f"{ID_PREFIX.get(str(form.get('doc_type') or ''), 'IT')}-{str(form.get('dept_owner') or '').strip()}-"


def trial_number(prefix: str) -> str:
    """순번을 매기기 전에 머리말을 검사할 때 쓰는 번호. 매기는 순번은 1 부터라 겹치지 않음."""
    return prefix + "000"


def header_pii(meta: dict[str, Any], policy: InputPiiPolicy) -> tuple[list[str], list[str]]:
    """(막을 것, 경고) — `DATA:PII_IN_HEADER:{키}:{종류}`·`WARN:PII_IN_HEADER:{키}:{종류}`. 막을 종류는 설정 `policy` 의 것이고 `HEADER_BLOCKS` 는 늘 막음."""
    block, warn = [], []
    for key in HEADER_TEXT_KEYS:
        value = meta.get(key)
        text = " ".join(value) if isinstance(value, list) else value
        if not text:
            continue
        _, b, w = reason_pii(str(text), HEADER_BLOCKS.union(policy.block_types), policy.person_titles)
        block += [f"DATA:PII_IN_HEADER:{key}:{k}" for k in b]
        warn += [f"WARN:PII_IN_HEADER:{key}:{k}" for k in w]
    return block, warn


def write_replaces(text: str, doc_id: str) -> str:
    """검사를 마친 글의 머리말 끝에 대신할 양식을 적음."""
    m = FRONTMATTER.match(text)
    return f"{text[:m.end(1)]}\n{_line(REPLACES_KEY, doc_id)}{text[m.end(1):]}"


def render_upload(document: Mapping[str, Any], raw: str, *, effective_from: date, effective_to: date | None) -> str:
    """판의 원문 → 그대로 다시 올릴 수 있는 글(머리말 + 본문). 판 머리말을 그대로 내면 서버만 쓰는 칸과 `null` 이 섞여 접수가 거부하거나
    출처가 "null" 이 됨. 열람 값 · 소관 부서는 문서의 지금 값이라 새 판의 불변 검사를 지나고, 종료일은 판의 칸에서 옮겨 적음."""
    values = {"doc_id": document["doc_id"], **kept_values(document, raw, published=False), "security_level": document["security_level"],
              "effective_from": effective_from.isoformat(), "effective_to": effective_to and effective_to.isoformat()}
    lines = [_fallback_line(k, values[k]) for k in (*FORM_KEYS, *LINK_KEYS) if values.get(k) not in (None, "", [])]
    return "---\n" + "\n".join(lines) + "\n---\n" + body_of(raw)


def _parse(text: str) -> dict[str, Any]:
    """`parse_source` 의 ValueError 를 `read_source` 와 같이 422 `DATA:FRONTMATTER_PARSE` 로."""
    try:
        return parse_source(text)[0]
    except ValueError:
        raise invalid(["DATA:FRONTMATTER_PARSE"], "머리말을 읽을 수 없습니다.") from None


def _depts_unsaid(head: Mapping[str, Any], raw: str) -> bool:
    """머리말에 허용 부서를 적지 않았는지: 칸이 없거나, 한 번 적은 칸이 비었고 바로 다른 칸이나 머리말의 끝이 이어짐(빈 줄은 건너뜀).
    그 밖의 꼴(여러 줄 목록 · 다음 줄의 값 · 두 번 적음)은 우리가 읽지 못한 값일 수 있어 안 적은 것으로 보지 않음."""
    lines = [line for line in raw.splitlines() if line.strip()]
    at = [i for i, line in enumerate(lines) if line.partition(":")[0].strip() == "allowed_depts"]
    if not at:
        return True
    if len(at) > 1 or head.get("allowed_depts") != "":
        return False
    own, *after = lines[at[0]:at[0] + 2]
    if not after:
        return True
    following = _CELL.match(after[0])
    return following is not None and len(following[1]) <= len(_CELL.match(own)[1])


def with_header(text: str, form: Mapping[str, Any], doc_id: str | None = None, *,
                fallback: Mapping[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """(저장할 글, 머리말에 써 넣은 값). 머리말이 있으면 화면 입력은 `effective_to`(와 새 버전의 대상 `doc_id`)만, 없으면 화면 입력으로 머리말을 씀.
    쓴 머리말을 다시 읽어 값이 같지 않으면(큰따옴표·쉼표·줄바꿈이 든 값) 받지 않음. `doc_id` 는 머리말 없는 새 문서에 서버가 매긴 ID.
    `form` 은 보낸 칸만 든 값(허용 부서는 목록). `fallback` 은 머리말이 없을 때 칸째 보내지 않은 값을 채울 값이고,
    빈 값으로 보낸 칸은 채우지 않음(비우겠다는 뜻). 머리말이 있으면 적지 않은(없거나 빈 글자) `allowed_depts` 만 채움."""
    given = _form_meta(form, doc_id)
    m = FRONTMATTER.match(text)
    if not m and text.startswith("---"):  # 머리말을 열고 닫지 않음: 머리말을 덧씌우지 않고 돌려보냄(read_source 와 같은 판정)
        raise invalid(["DATA:FRONTMATTER_PARSE"], "머리말을 읽을 수 없습니다.")
    if refused := [k for k in REFUSED_KEYS if _clean(form.get(k))]:
        raise invalid([f"DATA:INVALID_VALUE:{k}" for k in refused], "앞뒤 업무 · 필수 서식 · 용어는 화면 입력으로 받지 않습니다.")
    if m:
        extra = sorted(set(given) - {"effective_to", "doc_id"})  # doc_id 는 새 버전의 대상(머리말과 같은지 따로 봄)
        if extra:
            raise invalid([f"DATA:INVALID_VALUE:{k}" for k in extra], "머리말이 있는 파일에는 화면 입력을 보내지 않습니다.")
        given = {k: v for k, v in given.items() if k == "effective_to"}
        depts = (fallback or {}).get("allowed_depts")
        if not (given or depts):
            return text, {}
        head = _parse(text)
        if given and head.get("effective_to") not in ("", None, given["effective_to"]):
            raise invalid(["DATA:INVALID_VALUE:effective_to"], "머리말의 효력 종료일과 화면 입력이 다릅니다.")
        if depts and _depts_unsaid(head, m[1]):
            given["allowed_depts"] = depts
        if not given:
            return text, {}
        # 같은 칸이 두 줄이 되지 않게 빈 줄을 지우고 씀
        kept = "".join(line for line in m[1].splitlines(keepends=True) if line.partition(":")[0].strip() not in given).removesuffix("\n")
        text = "\n".join([text[:m.start(1)] + kept, *(_line(k, v) for k, v in given.items())]) + text[m.end(1):]
    else:
        filled = {k: v for k, v in (fallback or {}).items() if k not in form and v not in (None, "", [])}
        lines = [*(_line(k, v) for k, v in given.items()), *(_fallback_line(k, v) for k, v in filled.items())]
        text = "---\n" + "\n".join(lines) + "\n---\n" + text
        given |= filled
    parsed = _parse(text)
    if bad := [k for k, v in given.items() if parsed.get(k) != v]:
        raise invalid([f"DATA:INVALID_VALUE:{k}" for k in bad])
    return text, given
