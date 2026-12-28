"""질문을 가르는 낱말 · 패턴(rules.md). 값은 `rules.yaml`, 판정은 `qa/question.py` 가 합니다.
회사가 더한 낱말은 설정 `question_words`(`with_words`), 문구는 `answer_texts`, 근거가 충분한지의 기준값은 `answer_evidence`."""
import re
from collections.abc import Iterable
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import yaml

from rag_shared.policy_settings.answer_texts import GUIDES
from rag_shared.policy_settings.question_words import DEFAULT_QUESTION_WORDS, QuestionWords
from rag_shared.tokenize import _normalize

DEFAULT_PATH = Path(__file__).with_name("rules.yaml")
# 옛 규칙 파일의 문구 칸 → 옮겨 간 자리. 남아 있으면 시작하지 않음: 회사가 고쳐 둔 문구가 말없이 기본값으로 돌아가지 않게
MOVED_TEXTS = {
    "insufficient_message": "insufficient", "cooperation_request": "cooperation_request", "standard_template_header": "standard_template_header",
    "scheduled_revision_notice": "scheduled_revision", "legal_disclaimer": "legal_disclaimer.text", "legal_disclaimer_depts": "legal_disclaimer.depts",
    "groupware_guide_default": "personal_guides.default", "groupware_guides[].text": "personal_guides 의 안내 이름(파일에는 text 대신 guide: 이름)",
}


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
    guide: str  # `answer_texts.personal_guides` 의 이름


class Ends(NamedTuple):
    """회사가 더한 낱말 뒤에 올 맺음. `personal_values` 의 `name`."""
    left: re.Pattern    # 남은 날. 낱말 앞에 `남은` · `잔여` 를 붙임
    used: re.Pattern    # 쓴 날
    amount: re.Pattern  # 금액 · 내역
    spent: re.Pattern   # 쓴 양


@dataclass(frozen=True)
class Rules:
    """패턴은 정규식 목록(하나라도 맞으면 맞음), 안내는 낱말 목록과 안내의 이름(처음 맞는 것)."""
    personal_lookup_patterns: tuple[re.Pattern, ...]  # 개인·실시간 조회(본인 지칭·특정인·실시간 시점)
    personal_values: tuple[WordsThen, ...]            # 본인 지칭이 없는 개인 조회(남은 연차 며칠이야?)
    case_status_patterns: tuple[re.Pattern, ...]      # 특정 건의 처리 현황 조회 → 근거 부족(LLM 안 부름)
    case_status: CaseStatus                           # 신청 · 결재 · 문의의 처리 현황 → 위와 같음
    procedure_patterns: tuple[re.Pattern, ...]        # 절차 질문 → graph_hybrid
    groupware_guides: tuple[Guide, ...]               # 개인·실시간 조회의 메뉴별 그룹웨어 안내
    ends: Ends


def _reject_moved_texts(src: str, data: dict) -> None:
    guides = data.get("groupware_guides")
    found = [key for key in MOVED_TEXTS if key in data]
    if isinstance(guides, list) and any(isinstance(g, dict) and "text" in g for g in guides):
        found.append("groupware_guides[].text")
    if found:
        raise ValueError(f"{src}: 문구는 이 파일이 아니라 DB system_setting('answer_texts') 에서 읽음. 그 설정으로 옮기고 파일에서 지울 것: "
                         + ", ".join(f"{key} → {MOVED_TEXTS[key]}" for key in found))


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
    return _literal(value)


def _literal(words: Iterable[str]) -> Words:
    return tuple(re.compile(r"\s?".join(map(re.escape, _normalize(word).split()))) for word in words)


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
    if not isinstance(pattern, str):
        raise ValueError(f"{where}: 문자열이 아님")
    for name, end in ends.items():
        pattern = pattern.replace(f"<{name}>", end)
    return _compile(where, rf"({pattern})\s?[?.!]?")


def load(path: str | Path = "") -> Rules:
    """`path` 가 비면 패키지 안 rules.yaml. 빠진 키·모양이 틀린 값·없는 안내 이름·정규식 오류와 옮겨 간 문구 칸은
    ValueError(앱이 시작하지 않음). 요청 중에 실패하지 않게 시작 때 봄."""
    src = f"규칙 파일 {path or DEFAULT_PATH}"
    data = yaml.safe_load(Path(path or DEFAULT_PATH).read_text(encoding="utf-8"))
    data = data if isinstance(data, dict) else {}
    _reject_moved_texts(src, data)
    missing = [k for k in (*(f.name for f in fields(Rules) if f.name != "ends"), "sentence_ends") if k not in data]
    if missing:
        raise ValueError(f"{src}: 없는 키 {missing}")
    pats = lambda k: tuple(_compile(f"{src}: {k}[{i}]", v) for i, v in enumerate(_list(f"{src}: {k}", data[k])))
    ends = _table(f"{src}: sentence_ends", data["sentence_ends"], {"verb", "please"})
    values, named = [], {}
    for i, v in enumerate(_list(f"{src}: personal_values", data["personal_values"])):
        where = f"{src}: personal_values[{i}]"
        _table(where, v, {"words", "then"}, frozenset({"name"}))
        if "name" in v and v["name"] not in Ends._fields:
            raise ValueError(f"{where}.name: {'·'.join(Ends._fields)} 가운데 하나가 아님")
        values.append(WordsThen(_words(f"{where}.words", v["words"]), _ending(f"{where}.then", v["then"], ends)))
        named[v.get("name")] = values[-1].then
    guides = []
    for i, g in enumerate(_list(f"{src}: groupware_guides", data["groupware_guides"])):
        where = f"{src}: groupware_guides[{i}]"
        _table(where, g, {"words", "guide"}, frozenset({"status_words"}))
        if g["guide"] not in GUIDES:
            raise ValueError(f"{where}.guide: {'·'.join(GUIDES)} 가운데 하나가 아님")
        extra = _words(f"{where}.status_words", g["status_words"]) if "status_words" in g else ()
        guides.append(Guide(_words(f"{where}.words", g["words"]), extra, g["guide"]))
    return Rules(personal_lookup_patterns=pats("personal_lookup_patterns"),
                 personal_values=tuple(values), case_status=_case_status(f"{src}: case_status", data["case_status"], ends),
                 case_status_patterns=pats("case_status_patterns"),
                 procedure_patterns=pats("procedure_patterns"),
                 groupware_guides=tuple(guides), ends=_named_ends(named))


def _named_ends(named: dict[str | None, re.Pattern]) -> Ends:
    """이름이 생기기 전에 만든 회사의 규칙 파일이면 없는 것만 패키지 안 파일의 맺음."""
    missing = [name for name in Ends._fields if name not in named]
    own = load().ends._asdict() if missing else {}
    return Ends(**{name: named.get(name) or own[name] for name in Ends._fields})


@lru_cache(maxsize=4)
def with_words(rules: Rules, words: QuestionWords) -> Rules:
    """회사가 더한 낱말(설정 `question_words`)까지 보는 규칙. 설정이 바뀔 때 한 번만 만듦."""
    if words == DEFAULT_QUESTION_WORDS:
        return rules
    leave, money, case = map(_literal, (words.leave, words.money, words.case))
    left = _literal(f"{head} {word}" for head in ("남은", "잔여") for word in words.leave)
    approval = _literal(f"{word} {tail}" for word in words.leave for tail in ("신청", "승인", "건"))  # 휴가 신청의 승인은 전자결재(협업안내 v2.4 3.1절 ⑤)
    asked = (WordsThen(left, rules.ends.left), WordsThen(leave, rules.ends.used), WordsThen(money, rules.ends.amount), WordsThen(leave + money, rules.ends.spent))
    sure = rules.case_status.sure
    return replace(rules, personal_values=rules.personal_values + asked,
                   case_status=rules.case_status._replace(sure=sure._replace(words=sure.words + leave + case)),
                   procedure_patterns=rules.procedure_patterns + tuple(re.compile(word.pattern, re.I) for word in _literal(words.procedure)),
                   groupware_guides=(Guide((), approval, "approval"), *rules.groupware_guides, Guide(leave, (), "attendance")))
