"""머리말 없이 옮겨 오는 문서의 종류 · 부서 · 등급을 용어 사전으로 정함(04 ERD v2.1 62 · 701줄). 부르는 곳은 이관 명령 하나.

틀렸을 때 넓게 열리지 않는 것이 먼저임: 부서 하나에만 열고(그래서 등급은 `B` 하나뿐), 조금이라도 애매하면 직원이 없는 부서에 두고
사람이 정함. 전 직원 공개가 맞는 문서는 사람이 나중에 넓힘. `A` 는 추론하지 않음(경계 계약 1.2): 극비로 보이는 문서는 분류하지 않고 돌려보냄.
"""
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from rag_pipeline.convert.pii_left import left_codes
from rag_shared.cleanse import DEFAULT_PII_TYPES, cleanse, mask_pii
from rag_shared.policy_settings.auto_classify import AutoClassifyPolicy
from rag_shared.salary_left import pay_left
from rag_shared.source_check import COMMON_DEPT
from rag_shared.tokenize import dictionary_match_key

HEAVY, LIGHT = 3, 1  # 제목 · 제1조 · 폴더 이름은 세 배(04 ERD v2.1 701줄)
DOUBT = 3  # 근거가 적으면 신뢰도가 스스로 낮아지게 분모에 더함: 제목 하나만 맞으면 3 / 6. 원문 없음
# A급 문서의 말(서비스 기획서 v2.0 46줄). 회사가 고르는 보류 낱말과 달리 끌 수 없음. 띄어 쓴 것은 낱말로 설 때만(`적극 비교` 는 아님)
_TOP_SECRET = re.compile(r"극비|(?<!\w)극\s+비(?!\w)")
_ARTICLE_1 = re.compile(r"제\s*1\s*조(?!\s*의).*?(?=\n#+\s|\n\s*제\s*2\s*조|\Z)", re.S)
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
    titles: tuple[str, ...] = ()  # 회사가 더한 직함(설정 `input_pii_policy.person_titles`)


@dataclass(frozen=True)
class Paper:
    """분류할 문서."""
    title: str
    body: str  # 가리기 전의 글
    folders: tuple[str, ...] = ()  # 파일이 든 폴더의 이름들. 공유 폴더의 맨 위부터
    name: str = ""  # 파일 이름
    left_out: str = ""  # 변환기가 본문에서 뺀 글
    is_unread: bool = False  # 글을 알 수 없는 머리글 · 바닥글이나 쪽이 있음

    @property
    def everything(self) -> str:
        """비밀 표시를 찾는 자리. 표시는 대개 본문이 아니라 폴더 · 파일 이름과 머리글에 있음."""
        return "\n".join((*self.folders, self.name, self.title, self.body, self.left_out))


@dataclass(frozen=True)
class Classified:
    doc_type: str
    dept: str | None  # 가장 그럴듯한 부서. 근거가 없으면 None
    confidence: float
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


def _doc_type(paper: Paper, policy: AutoClassifyPolicy) -> str:
    title = _Text(paper.title)
    if any(title.has(word) for word in policy.form_title_words):
        return "standard_template"
    is_rule = any(title.joined.endswith(dictionary_match_key(word)) for word in policy.rule_title_words)
    return "official_policy" if is_rule or _ARTICLE_1.search(paper.body) else "ojt_guide"


def _has_personal(paper: Paper, titles: tuple[str, ...]) -> bool:
    """가릴 개인정보가 있거나, 가린 뒤에도 급여로 보이는 금액이나 흩어진 번호가 남는지.
    남은 것은 워커가 바로 게시하지 않으므로(`must_be_read`) 확인 표에도 그렇게 나와야 함."""
    masked, found = mask_pii(cleanse(paper.body), DEFAULT_PII_TYPES, titles)
    return any((*found.values(), *mask_pii(paper.title, DEFAULT_PII_TYPES, titles)[1].values(), pay_left(paper.title, masked, titles),
                left_codes(paper.title, masked)))


def _hold_reason(paper: Paper, scores: Mapping[str, int], best: Classified, rules: tuple[Company, AutoClassifyPolicy]) -> str | None:
    """보류하는 까닭. 사람이 꼭 보아야 하는 것이 먼저."""
    company, policy = rules
    whole = _Text(paper.everything)
    is_marked = paper.is_unread or any(whole.has(word) for word in policy.hold_words)
    if is_marked or _has_personal(paper, company.titles):
        return "manual_review"
    share = sum(score for code, score in scores.items() if code in policy.sensitive_depts) / max(sum(scores.values()), 1)
    if best.dept in policy.sensitive_depts or share >= policy.sensitive_share:
        return "sensitive_dept"
    return "low_confidence" if best.confidence < policy.min_confidence or best.dept not in company.active else None


def looks_top_secret(paper: Paper) -> bool:
    return _TOP_SECRET.search(unicodedata.normalize("NFKC", paper.everything)) is not None


def classify(paper: Paper, company: Company, policy: AutoClassifyPolicy) -> Classified:
    scores = _scores(paper, company)
    dept = max(scores, key=lambda code: (scores[code], code), default=None)
    confidence = round(scores[dept] / (sum(scores.values()) + DOUBT), 4) if dept else 0.0
    best = Classified(_doc_type(paper, policy), dept, confidence)
    return replace(best, hold=_hold_reason(paper, scores, best, (company, policy)))
