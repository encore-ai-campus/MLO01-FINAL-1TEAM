"""메인기획 고정 문구·판별 패턴(rules.md). 값은 `rules.yaml`, 판정은 쓰는 모듈의 코드가 합니다.
근거가 충분한지의 기준값은 회사 설정 `answer_evidence`."""
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import NamedTuple

import yaml

from rag_shared.tokenize import _normalize

DEFAULT_PATH = Path(__file__).with_name("rules.yaml")


Words = tuple[re.Pattern, ...]  # 낱말 목록. 낱말로 쓰였는지는 `qa/question.py` 가 형태소로 봄


class WordsThen(NamedTuple):
    words: Words
    then: re.Pattern  # 낱말 뒤부터 문장 끝까지


class CaseStatus(NamedTuple):
    """처리 현황: 무엇 + 하는 일* + 상태(또는 됐나) 로 문장이 끝남."""
    sure: WordsThen    # 찾지 않고 바로 안내
    unsure: WordsThen  # 뜻이 여럿인 말(교환 · 티켓). 찾은 뒤 근거가 없을 때만 안내


class Guide(NamedTuple):
    words: Words
    status_words: Words  # 처리 현황을 물을 때만 보는 낱말
    text: str


@dataclass(frozen=True)
class Rules:
    """문구는 str, 패턴은 정규식 목록(하나라도 맞으면 맞음), 안내는 낱말 목록과 문구(처음 맞는 것)."""
    cooperation_request: str                          # 협조전 안내. {dept_name} 은 소관 부서 표시 이름, {dept_owner} 는 부서 코드
    insufficient_message: str                         # R3 근거 부족 문구
    personal_lookup_patterns: tuple[re.Pattern, ...]  # 개인·실시간 조회(본인 지칭·특정인·실시간 시점)
    personal_values: tuple[WordsThen, ...]            # 본인 지칭이 없는 개인 조회(남은 연차 며칠이야?)
    case_status_patterns: tuple[re.Pattern, ...]      # 특정 건의 처리 현황 조회 → 근거 부족(LLM 안 부름)
    case_status: CaseStatus                           # 신청 · 결재 · 문의의 처리 현황 → 위와 같음
    procedure_patterns: tuple[re.Pattern, ...]        # 절차 질문 → graph_hybrid
    groupware_guides: tuple[Guide, ...]               # 개인·실시간 조회의 메뉴별 그룹웨어 안내
    groupware_guide_default: str                      # 맞는 메뉴가 없을 때
    standard_template_header: str                     # R1 인용에 공식 사규가 없고 표준 양식만 인용했을 때 머리말. {title}
    scheduled_revision_notice: str                    # 5-08 시행 예정 안내. {effective_from}
    legal_disclaimer: str                             # 5-11 면책 문구
    legal_disclaimer_depts: tuple[str, ...]           # 면책 문구를 붙이는 소관 부서(HR·LGL)


def _check_text(where: str, value, placeholders: tuple[str, ...] = ()) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{where}: 문자열이 아님")
    if placeholders:  # format 으로 채우는 문구만 시작 때 한 번 채워 봄. 그 밖은 글자 그대로 냄
        try:
            value.format(**dict.fromkeys(placeholders, ""))
        except (KeyError, IndexError, AttributeError, TypeError, ValueError) as e:  # 허용 밖 이름·위치·속성·변환·형식, 깨진 중괄호
            raise ValueError(f"{where}: 문구를 채울 수 없음({type(e).__name__}: {e}). 쓸 수 있는 자리표시자 "
                             f"{sorted(placeholders)}, 글자 그대로의 중괄호는 {{{{ }}}}") from None
    return value


def _compile(where: str, value) -> re.Pattern:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}: 비어 있지 않은 문자열이 아님")
    try:
        return re.compile(value)
    except re.error as e:
        raise ValueError(f"{where}: 정규식 오류({e})") from None


def _list(where: str, value) -> list:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where}: 비어 있지 않은 목록이 아님")
    return value


def _words(where: str, value) -> Words:
    """낱말 하나가 정규식 하나: 글자 그대로이고 띄어 쓴 자리는 붙여 써도 맞음."""
    for i, word in enumerate(_list(where, value)):
        if not isinstance(word, str) or not word.strip():
            raise ValueError(f"{where}[{i}]: 비어 있지 않은 문자열이 아님")
    return tuple(re.compile(r"\s?".join(map(re.escape, _normalize(word).split()))) for word in value)


def _table(where: str, value, keys: set[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or not keys <= set(value) <= keys | optional:
        raise ValueError(f"{where}: {'·'.join(sorted(keys))} 키가 아님")
    return value


def _case_status(where: str, value, ends: dict[str, str]) -> CaseStatus:
    table = _table(where, value, {"things", "unsure_things", "acts", "states", "done", "asked"})
    acts, states = ("|".join(p.pattern for p in _words(f"{where}.{k}", table[k])) for k in ("acts", "states"))
    josa = r"(은|는|이|가|을|를|의)?"
    then = _ending(where, rf"{josa}\s?(({acts}){josa}\s?)*(({table['done']})|({states}){josa}({table['asked']})?)", ends)
    return CaseStatus(*(WordsThen(_words(f"{where}.{k}", table[k]), then) for k in ("things", "unsure_things")))


def _ending(where: str, pattern, ends: dict[str, str]) -> re.Pattern:
    """`<이름>` 자리에 sentence_ends 의 맺음말을 넣음."""
    pattern = _check_text(where, pattern)
    for name, end in ends.items():
        pattern = pattern.replace(f"<{name}>", end)
    return _compile(where, rf"({pattern})\s?[?.!]?")


def load(path: str | Path = "") -> Rules:
    """`path` 가 비면 패키지 안 rules.yaml. 빠진 키·모양이 틀린 값·허용하지 않는 자리표시자·깨진 `{`·`}`·
    정규식 오류는 ValueError(앱이 시작하지 않음). 요청 중에 format·정규식이 실패하지 않게 시작 때 봄."""
    src = f"규칙 파일 {path or DEFAULT_PATH}"
    data = yaml.safe_load(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))
    data = data if isinstance(data, dict) else {}
    missing = [k for k in (*(f.name for f in fields(Rules)), "sentence_ends") if k not in data]
    if missing:
        raise ValueError(f"{src}: 없는 키 {missing}")
    text = lambda k, placeholders=(): _check_text(f"{src}: {k}", data[k], placeholders)
    pats = lambda k: tuple(_compile(f"{src}: {k}[{i}]", v) for i, v in enumerate(_list(f"{src}: {k}", data[k])))
    texts = lambda k: tuple(_check_text(f"{src}: {k}[{i}]", v) for i, v in enumerate(_list(f"{src}: {k}", data[k])))
    ends = _table(f"{src}: sentence_ends", data["sentence_ends"], {"verb", "please"})
    values = []
    for i, v in enumerate(_list(f"{src}: personal_values", data["personal_values"])):
        where = f"{src}: personal_values[{i}]"
        _table(where, v, {"words", "then"})
        values.append(WordsThen(_words(f"{where}.words", v["words"]), _ending(f"{where}.then", v["then"], ends)))
    guides = []
    for i, g in enumerate(_list(f"{src}: groupware_guides", data["groupware_guides"])):
        where = f"{src}: groupware_guides[{i}]"
        _table(where, g, {"words", "text"}, frozenset({"status_words"}))
        extra = _words(f"{where}.status_words", g["status_words"]) if "status_words" in g else ()
        guides.append(Guide(_words(f"{where}.words", g["words"]), extra, _check_text(f"{where}.text", g["text"])))
    return Rules(cooperation_request=text("cooperation_request", ("dept_name", "dept_owner")),
                 insufficient_message=text("insufficient_message"),
                 personal_lookup_patterns=pats("personal_lookup_patterns"),
                 personal_values=tuple(values), case_status=_case_status(f"{src}: case_status", data["case_status"], ends),
                 case_status_patterns=pats("case_status_patterns"),
                 procedure_patterns=pats("procedure_patterns"),
                 groupware_guides=tuple(guides), groupware_guide_default=text("groupware_guide_default"),
                 standard_template_header=text("standard_template_header", ("title",)),
                 scheduled_revision_notice=text("scheduled_revision_notice", ("effective_from",)),
                 legal_disclaimer=text("legal_disclaimer"), legal_disclaimer_depts=texts("legal_disclaimer_depts"))
