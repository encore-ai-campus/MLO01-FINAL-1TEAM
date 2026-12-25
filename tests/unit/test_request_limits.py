"""요청 한도 설정(`request_limits` · `qa_history`)의 범위 · 규칙과, 검사하는 순간에 값을 읽는 도구가 숫자를 박은 모델과 같은지."""
import json
from typing import Annotated

import pytest
from pydantic import BaseModel, BeforeValidator, Field, StrictInt, StringConstraints, ValidationError

from rag_api.contracts.common import PgText
from rag_shared.policy_settings import DEFAULTS, PIPE_KEYS, parse_setting
from rag_shared.policy_settings.request_limits import ORDERED, RequestLimitsPolicy
from rag_shared.request_limits import at_most, current_limits, default_of, limits_scope, max_chars, max_items

LIMITS = DEFAULTS["request_limits"]
RAW = LIMITS.model_dump(mode="json")
SMALL = LIMITS.model_copy(update={"search_query_max_chars": 5, "search_dept_filter_max_items": 2, "search_limit_default": 2,
                                  "search_limit_max": 4})
Trim = BeforeValidator(lambda v: v.strip() if isinstance(v, str) else v)


def test_defaults_are_the_values_of_the_old_bundled_file():
    assert RAW == {
        "max_body_bytes": 65536, "upload_max_bytes": 2097152, "search_query_max_chars": 200, "search_dept_filter_max_items": 10,
        "search_limit_default": 10, "search_limit_max": 30, "archive_limit_default": 20, "archive_limit_max": 50,
        "qa_question_max_chars": 500, "qa_previous_query_max_chars": 500, "qa_history_max_turns": 6,
        "qa_history_item_max_chars": 500, "qa_doc_ids_max_items": 10, "feedback_answer_max_chars": 8000,
        "feedback_comment_max_chars": 1000, "feedback_cited_chunk_ids_max_items": 20, "feedback_review_limit_default": 50,
        "feedback_review_limit_max": 200, "ojt_dept_questions_max": 10, "ojt_public_questions_min": 3,
        "ojt_public_questions_max": 5, "ojt_question_max_chars": 500, "reason_max_chars": 200, "audit_limit_default": 100,
        "audit_limit_max": 500, "audit_range_max_days": 366, "audit_export_max_rows": 100000, "concept_term_max_chars": 128,
        "concept_synonyms_max_items": 50, "concept_description_max_chars": 2000, "concept_query_max_chars": 100,
        "concept_candidate_limit_default": 50, "concept_candidate_limit_max": 200, "document_query_max_chars": 100}
    assert DEFAULTS["qa_history"].model_dump(mode="json") == {"prompt_turns": 4, "include_assistant": True, "rewrite_mode": "always"}
    assert "request_limits" in PIPE_KEYS and "qa_history" not in PIPE_KEYS


def _refused(key: str, value: dict) -> str:
    with pytest.raises(ValidationError) as exc:
        parse_setting(key, value)
    return str(exc.value)


@pytest.mark.parametrize("name", RAW)
def test_every_request_limit_is_required_and_a_whole_number_in_range(name):
    assert "Field required" in _refused("request_limits", {k: v for k, v in RAW.items() if k != name})
    for bad in (str(RAW[name]), RAW[name] + 0.5, True, None, -1, 1_000_000_000):
        assert name in _refused("request_limits", RAW | {name: bad})
    if name != "ojt_public_questions_min":
        _refused("request_limits", RAW | {name: 0})


@pytest.mark.parametrize(("name", "low", "high"), [
    ("max_body_bytes", 16384, 1048576), ("upload_max_bytes", 1, 20971520), ("concept_term_max_chars", 1, 128),
    ("audit_range_max_days", 1, 3652059), ("ojt_public_questions_min", 0, 5), ("reason_max_chars", 1, 999999999)])
def test_range_edges(name, low, high):
    for edge in (low, high):
        assert getattr(parse_setting("request_limits", RAW | {name: edge}), name) == edge
    for outside in (low - 1, high + 1):
        _refused("request_limits", RAW | {name: outside})


@pytest.mark.parametrize(("low", "high"), ORDERED)
def test_paired_limits_must_stay_in_order_and_the_message_names_both(low, high):
    message = _refused("request_limits", RAW | {low: RAW[high] + 1})
    assert "must not exceed" in message and low in message
    together = RAW | {low: RAW[high] + 1, high: RAW[high] + 1}
    if low == "ojt_question_max_chars" or low == "qa_question_max_chars":  # 질문 넷은 함께 올림
        together |= dict.fromkeys(("qa_question_max_chars", "qa_previous_query_max_chars", "qa_history_item_max_chars"), RAW[high] + 1)
    parse_setting("request_limits", together)


def test_every_broken_pair_is_named_at_once():
    message = _refused("request_limits", RAW | {"qa_question_max_chars": 1000, "search_limit_default": 31})
    for low, high in (("search_limit_default", "search_limit_max"), ("qa_question_max_chars", "qa_previous_query_max_chars"),
                      ("qa_question_max_chars", "qa_history_item_max_chars")):
        assert f"{low} must not exceed {high}" in message


def test_unknown_or_wrong_items_are_refused():
    _refused("request_limits", RAW | {"typo": 1})
    good = {"prompt_turns": 0, "include_assistant": False, "rewrite_mode": "off"}
    parse_setting("qa_history", good)
    for bad in ({"prompt_turns": -1}, {"prompt_turns": True}, {"include_assistant": 1}, {"rewrite_mode": "ALWAYS"}, {"typo": 1}):
        _refused("qa_history", good | bad)
    for name in good:
        _refused("qa_history", {k: v for k, v in good.items() if k != name})


class Fixed(BaseModel):
    """숫자를 박은 옛 꼴."""
    q: Annotated[PgText, StringConstraints(strip_whitespace=True, min_length=1, max_length=5)] = "a"
    optional: Annotated[PgText, StringConstraints(strip_whitespace=True, max_length=5)] | None = None
    normalized: Annotated[PgText, Field(min_length=1, max_length=5), Trim] | None = None
    items: list[Annotated[PgText, Field(max_length=3)]] = Field(default=[], max_length=2)
    limit: int = Field(default=2, ge=1, le=4)
    strict: StrictInt = Field(default=2, ge=1, le=4)


class Live(BaseModel):
    q: Annotated[PgText, StringConstraints(strip_whitespace=True, min_length=1), max_chars("search_query_max_chars")] = "a"
    optional: Annotated[PgText, StringConstraints(strip_whitespace=True), max_chars("search_query_max_chars")] | None = None
    normalized: Annotated[PgText, Field(min_length=1), max_chars("search_query_max_chars"), Trim] | None = None
    items: Annotated[list[Annotated[PgText, Field(max_length=3)]], max_items("search_dept_filter_max_items")] = []
    limit: Annotated[int, Field(ge=1), at_most("search_limit_max")] = Field(default_factory=default_of("search_limit_default"))
    strict: Annotated[StrictInt, Field(ge=1), at_most("search_limit_max")] = Field(default_factory=default_of("search_limit_default"))


TEXTS = ("abcde", "abcdef", "", "   ", "  abcde ", "a\x00", "abcde\x00", "abc\x00def", "가나다라마바", 3, None, ["a"])
LISTS = ([], ["a", "b"], ["a", "b", "c"], [1, "b", "c"], ["abcd", "b", "c"], ["a", "b", "c", 4], ["abcd", 1], ["a\x00"], "글",
         {"a": 1}, None)
NUMBERS = (1, 4, 5, 0, -1, "3", "9", 1.5, True, None, 10**20)
CASES = [{name: v} for name in ("q", "optional", "normalized") for v in TEXTS]
CASES += [{"items": v} for v in LISTS] + [{name: v} for name in ("limit", "strict") for v in NUMBERS]
CASES += [{}, {"q": "abcdef", "items": [1, 2, 3], "limit": 9}]


@pytest.mark.parametrize("body", CASES, ids=lambda b: json.dumps(b)[:60])
def test_live_checks_judge_and_word_errors_like_fixed_numbers(body):
    def outcome(read):
        try:
            return read().model_dump()
        except ValidationError as e:
            return e.errors(include_url=False)
    with limits_scope(SMALL):
        assert outcome(lambda: Live.model_validate(body)) == outcome(lambda: Fixed.model_validate(body))
        text = json.dumps(body)
        assert outcome(lambda: Live.model_validate_json(text)) == outcome(lambda: Fixed.model_validate_json(text))


def test_scope_changes_the_next_check_and_falls_back_to_defaults():
    assert current_limits() is LIMITS and Live().limit == 10
    with limits_scope(SMALL):
        assert Live().limit == 2
        with pytest.raises(ValidationError):
            Live(q="abcdef")
        with limits_scope(LIMITS):
            assert Live(q="abcdef").limit == 10
        assert current_limits() is SMALL
    assert Live(q="가" * 200).q


def test_schema_shows_defaults_in_words_and_no_fixed_company_number():
    props = Live.model_json_schema()["properties"]
    assert props["q"] == {"default": "a", "description": "기본 200자, 회사 설정에 따라 다름", "minLength": 1,
                          "pattern": r"^[^\x00]*$", "title": "Q", "type": "string"}
    assert props["items"]["description"] == "기본 10개, 회사 설정에 따라 다름" and "maxItems" not in props["items"]
    assert props["limit"] == {"description": "안 보내면 10, 상한 30(기본), 회사 설정에 따라 다름", "minimum": 1, "title": "Limit",
                              "type": "integer"}
    assert not Live.model_json_schema().get("required")


@pytest.mark.parametrize("make", [max_chars, max_items, at_most, default_of])
def test_a_wrong_name_fails_when_the_app_is_built(make):
    with pytest.raises(AttributeError):
        make("no_such_limit")
    assert set(RAW) == set(RequestLimitsPolicy.model_fields)
