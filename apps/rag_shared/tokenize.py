"""한국어 토큰화 `tokenize_ko` 와 사용자 사전 (경계 계약 2절).

적재·재태깅·빌더·질의가 모두 이 모듈 하나를 씁니다.
"""
import re
import unicodedata
from dataclasses import dataclass
from importlib.metadata import version
from typing import NamedTuple

from kiwipiepy import Kiwi, MorphemeSet, Token

RULES_VERSION = 1  # 이 파일의 정규화 · 거르기 규칙을 고쳐 결과가 달라지면 올림: 그날 밤 `retag` 가 모든 청크를 다시 봄
KEEP_TAGS = {"NNG", "NNP", "SL", "SN", "SH", "XR"}  # 2.3. W_SERIAL 은 따로 펼침
_FULLWIDTH = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}  # U+FF01~FF5E → 반각


@dataclass(frozen=True)
class ConceptTerm:
    canonical_term: str
    synonyms: tuple[str, ...] = ()


class Loaded(NamedTuple):
    kiwi: Kiwi
    version: str
    spaced: re.Pattern | None  # 띄어쓰기 든 용어
    terms: MorphemeSet  # 넣은 용어
    key: tuple[frozenset[str], frozenset[str]]  # 만든 용어 집합. 같으면 다시 만들지 않음


_state: Loaded | None = None  # 한 참조로 바꿔 요청이 옛·새 사전 중 하나로만 처리되게 함(2.1)


def tokenizer_version() -> str:
    """사전 말고 토큰화 결과를 바꾸는 것의 판: 형태소 분석기 · 그 모델 · 이 파일의 규칙."""
    return f"{version('kiwipiepy')}/{version('kiwipiepy_model')}/{RULES_VERSION}"


def _normalize(text: str) -> str:
    """2.2의 1~3번: 전각 → 반각, NFC, 소문자."""
    return unicodedata.normalize("NFC", text.translate(_FULLWIDTH)).lower()


def dictionary_match_key(text: str) -> str:
    """Conservative candidate key for changed dictionary terms across spacing and punctuation."""
    return "".join(ch for ch in _normalize(text) if ch.isalnum())


def _strip_symbols(token: str) -> str:
    """2.2의 8번: 글자·숫자·`.`·`,` 만 남김."""
    return "".join(ch for ch in token if ch.isalnum() or ch in ".,")


def _add_term(term: str, words: set[str], spaced: set[str]) -> None:
    """정규화한 용어 하나를 사전 낱말(`words`)과 띄어쓰기 든 용어(`spaced`)에 더함."""
    joined = "".join(term.split())
    if len(joined) < 2:  # 한 글자 용어는 넣지 않음
        return
    words.add(joined)
    stripped = _strip_symbols(joined)  # 기호 든 용어는 기호 뺀 형태도
    if len(stripped) >= 2:
        words.add(stripped)
    if joined == term:
        return
    spaced.add(" ".join(term.split()))
    bare = " ".join(filter(None, map(_strip_symbols, term.split())))
    if " " in bare:  # 띄어 쓴 기호 용어는 기호 뺀 꼴도 접음(경계 계약 2.4, 7차 회신 2절 확정)
        spaced.add(bare)


def load_dictionary(concepts: list[ConceptTerm], dict_version: str) -> None:
    """사용자 사전(2.4)으로 새 Kiwi 를 다 만든 뒤 프로세스 전역 참조만 바꿉니다.
    넣을 용어 집합이 지금 올라온 것과 같으면 `dict_version` 만 바꿉니다: Kiwi 를 새로 만드는 데 약 1.2초(개념 수와 거의 무관)
    걸려 이벤트 루프가 멈추는데, 열람 값·설명·팩만 바뀐 수정은 용어가 그대로입니다."""
    global _state
    words: set[str] = set()
    spaced: set[str] = set()
    for c in concepts:
        for term in (c.canonical_term, *c.synonyms):
            # 사전 용어도 본문과 같이 정규화(경계 계약 2.4, 7차 회신 2절 확정)
            _add_term(_normalize(term), words, spaced)
    key = (frozenset(words), frozenset(spaced))
    if (now := _state) is not None and key == now.key:
        _state = now._replace(version=dict_version)
        return
    kiwi = Kiwi()
    for w in sorted(words):
        kiwi.add_user_word(w, "NNP", 0.0)
    kiwi.tokenize("")  # 첫 분석 준비(약 0.6초)를 교체 전에 끝냄
    # 2.2의 4번: 긴 용어부터, 공백 여러 칸도 같은 것으로
    alts = [r"\s+".join(map(re.escape, t.split())) for t in sorted(spaced, key=len, reverse=True)]
    terms = MorphemeSet(kiwi, [(w, "NNP") for w in words])  # `낱말/품사` 글로 넘기면 용어 안의 `/` 뒤를 품사로 읽음
    _state = Loaded(kiwi, dict_version, re.compile("|".join(alts)) if alts else None, terms, key)


def current_dict_version() -> str:
    return _loaded().version


def _loaded() -> Loaded:
    if _state is None:
        raise RuntimeError("load_dictionary 를 먼저 불러야 합니다")
    return _state


def tokenize_ko(text: str) -> list[str]:
    kiwi, _, spaced, *_ = _loaded()
    text = _normalize(text)
    if spaced is not None:
        text = spaced.sub(lambda m: "".join(m.group().split()), text)
    out: list[str] = []
    for t in kiwi.tokenize(text):
        tag = t.tag.split("-")[0]
        if tag in KEEP_TAGS:
            out.append(t.form)
        elif tag == "W_SERIAL":  # 2.2의 7번: 2026-11-20 → 2026.11.20 2026 11 20
            parts = re.findall(r"[0-9a-z]+", t.form)
            out += [".".join(parts), *parts]
    return [s for s in map(_strip_symbols, out) if s]


def morphemes(text: str) -> list[Token]:
    """정규화한 글의 형태소(품사 · 글 안의 자리). 읽기만 하고 검색 토큰과는 따로임.
    사용자 사전의 용어로는 뭉치지 않음: 회사가 `전자결재` 를 용어로 넣어도 그 안의 `결재` 가 보이게."""
    loaded = _loaded()
    return loaded.kiwi.tokenize(text, blocklist=loaded.terms)


def tsv_source(title: str, section_path: str, content: str) -> str:
    """`chunks.tsv = to_tsvector('simple', 이 글)` 의 글(2.6). tsv 는 이 함수로만 만듭니다."""
    return " ".join(tokenize_ko("\n".join((title, section_path, content))))
