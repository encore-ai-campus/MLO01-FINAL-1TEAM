"""머리말 없이 옮겨 오는 문서의 종류 · 부서 · 등급을 용어 사전으로 정함(04 ERD v2.1 62 · 701줄). 부르는 곳은 이관 명령 하나.

틀렸을 때 넓게 열리지 않는 것이 먼저임: 정하는 등급은 부서 하나에만 열리는 `B` 나 `A` 뿐이고, 조금이라도 애매하면 직원이 없는 부서에
두고 사람이 정함. 전 직원 공개가 맞는 문서는 사람이 나중에 넓힘.
"""
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from rag_shared.cleanse import DEFAULT_PII_TYPES, cleanse, mask_pii
from rag_shared.policy.protection import GRADE_A
from rag_shared.policy_settings.auto_classify import AutoClassifyPolicy
from rag_shared.source_check import COMMON_DEPT, security_level
from rag_shared.tokenize import dictionary_match_key

HEAVY, LIGHT = 3, 1  # 제목 · 제1조 · 폴더 이름은 세 배(04 ERD v2.1 701줄)
DOUBT = 3  # 근거가 적으면 신뢰도가 스스로 낮아지게 분모에 더함: 제목 하나만 맞으면 3 / 6. 원문 없음
TOP_SECRET = "극비"  # A급으로 두는 말(서비스 기획서 v2.0 46줄)
_ARTICLE_1 = re.compile(r"제\s*1\s*조(?!\s*의).*?(?=\n#+\s|\n\s*제\s*2\s*조|\Z)", re.S)
_RULE_TITLE = re.compile(r"(?:규정|규칙|세칙|내규|지침)$")
_FORM_TITLE = re.compile(r"양식|서식|신청서")
_TEAM = re.compile(r"(?<=..)(?:팀|부|실|본부|부서)$")  # `인사팀` 폴더와 `인사·노무` 부서를 같은 것으로
_ASCII = re.compile(r"[\x00-\x7f]+")


@dataclass(frozen=True)
class Term:
    """승인된 용어 하나와 그 부서."""
    dept: str
    words: tuple[str, ...]


@dataclass(frozen=True)
class Company:
    """분류할 때 보는 회사의 것."""
    terms: Sequence[Term]
    departments: Mapping[str, str]  # 부서 코드 → 이름
    active: frozenset[str]


@dataclass(frozen=True)
class Paper:
    """분류할 문서."""
    title: str
    body: str  # 가리기 전의 글
    folders: tuple[str, ...] = ()  # 파일이 든 폴더의 이름들


@dataclass(frozen=True)
class Classified:
    doc_type: str
    dept: str | None  # 가장 그럴듯한 부서. 근거가 없으면 None
    confidence: float
    security_level: str
    hold: str | None = None  # 보류하는 까닭(`review_reason`). 분명하면 None


class _Text:
    """찾기 좋게 맞춘 글. 한글은 띄어쓰기와 상관없이, 영문은 낱말째로 찾음(`AR` 이 `market` 에 걸리지 않게)."""

    def __init__(self, text: str) -> None:
        self.joined = dictionary_match_key(text)
        self.spaced = " ".join(unicodedata.normalize("NFKC", text).lower().split())

    def has(self, word: str) -> bool:
        if _ASCII.fullmatch(word):
            return re.search(rf"(?<![a-z0-9]){re.escape(' '.join(word.lower().split()))}(?![a-z0-9])", self.spaced) is not None
        key = dictionary_match_key(word)
        return key != "" and key in self.joined


def _weight(words: Iterable[str], title: _Text, article: _Text, body: _Text) -> int:
    """용어 하나는 한 번만, 가장 무거운 자리로."""
    words = [word for word in words if len(dictionary_match_key(word)) >= 2]
    if any(title.has(word) or article.has(word) for word in words):
        return HEAVY
    return LIGHT if any(body.has(word) for word in words) else 0


def _scores(paper: Paper, company: Company) -> dict[str, int]:
    """부서 → 점수. 전사 공통은 부서가 아니라 세지 않음."""
    first = _ARTICLE_1.search(paper.body)
    texts = _Text(paper.title), _Text(first[0] if first else ""), _Text(paper.body)
    scores: dict[str, int] = defaultdict(int)
    for term in company.terms:
        scores[term.dept] += _weight(term.words, *texts)
    named = {dictionary_match_key(_TEAM.sub("", folder.strip())) for folder in paper.folders}
    for code, name in company.departments.items():
        if named & {dictionary_match_key(_TEAM.sub("", part)) for part in (name, *name.split("·"))}:
            scores[code] += HEAVY
    return {code: score for code, score in scores.items() if score and code != COMMON_DEPT}


def _doc_type(paper: Paper) -> str:
    if _FORM_TITLE.search(paper.title):
        return "standard_template"
    return "official_policy" if _RULE_TITLE.search(paper.title.strip()) or _ARTICLE_1.search(paper.body) else "ojt_guide"


def _hold_reason(paper: Paper, scores: Mapping[str, int], best: Classified, rules: tuple[Company, AutoClassifyPolicy]) -> str | None:
    """보류하는 까닭. 사람이 꼭 보아야 하는 것이 먼저."""
    company, policy = rules
    whole = _Text(f"{paper.title}\n{paper.body}")
    if best.security_level == GRADE_A or any(whole.has(word) for word in policy.hold_words):
        return "manual_review"
    if any(mask_pii(cleanse(f"{paper.title}\n{paper.body}"), DEFAULT_PII_TYPES)[1].values()):
        return "manual_review"
    share = sum(score for code, score in scores.items() if code in policy.sensitive_depts) / max(sum(scores.values()), 1)
    if best.dept in policy.sensitive_depts or (scores and share >= policy.sensitive_share):
        return "sensitive_dept"
    return "low_confidence" if best.confidence < policy.min_confidence or best.dept not in company.active else None


def classify(paper: Paper, company: Company, policy: AutoClassifyPolicy) -> Classified:
    scores = _scores(paper, company)
    dept = max(scores, key=lambda code: (scores[code], code), default=None)
    confidence = round(scores[dept] / (sum(scores.values()) + DOUBT), 4) if dept else 0.0
    is_secret = _Text(f"{paper.title}\n{paper.body}").has(TOP_SECRET)
    level = GRADE_A if is_secret else security_level({"allowed_depts": [policy.hold_dept]})  # 부서 하나에만 열리는 등급
    best = Classified(_doc_type(paper), dept, confidence, level)
    return replace(best, hold=_hold_reason(paper, scores, best, (company, policy)))
