"""답변 기록의 두 줄: 갈래마다 무엇이 담기는지, 글과 사용자가 없는지, DB 가 못 받는 값은 그 값만 비우는지(계획 4절)."""
import asyncio
import dataclasses
import json
import re
import shutil
import uuid

import httpx
import pytest
import test_qa as t
from fakes import FakeLLM
from test_llm import empty_body, mock_llm
from test_qa import dictionary, stats  # noqa: F401  (autouse 고정물)

from readers import default_reader
from rag_api.contracts.qa import QARequest
from rag_api.knowledge_engine import term_stats
from rag_api.qa import service, versions
from rag_api.qa.evidence import Piece, Question, judge
from rag_api.qa.prompt import LLMAnswer
from rag_api.qa.trail import AnswerTrail, number
from rag_api.shared.config import Config
from rag_shared.llm import LLMClient, LLMFailed
from rag_shared.policy_settings import DEFAULTS, parse_setting

QUESTION = "출장비 정산"
RULE = DEFAULTS["answer_evidence"].model_dump(mode="json")
SECRET_ANSWER = "비밀스러운 답변 문장"
VERSIONS = {"code": "c0de", "prompt": "abc", "embedding": "m", "llm": "compatible/m@0123456789abcdef", "data": None, "policy": {"qa_history": 2}}


def graded(doc, n, level, lexemes=("출장비", "출장", "정산")):
    chunk = t.chunk(doc, n, lexemes=lexemes)
    chunk.bm25, chunk.keyword_rank, chunk.cosine, chunk.vector_rank, chunk.rrf = 3.14159, n, 0.612345, n, 0.0163934
    chunk.doc = dataclasses.replace(chunk.doc, security_level=level)
    return chunk


FOUND = [graded("IT-A", 1, "A"), graded("IT-B", 2, "B"), graded("IT-C", 3, "C"), graded("IT-A", 4, "A")]


def record(engine, llm, **body):
    """질문 하나를 돌려 (응답, 앞 줄, 뒤 줄). 두 줄은 JSON 으로 나갔다 온 것."""
    trail = AnswerTrail()
    llm = llm and llm(engine.cfg)
    response = asyncio.run(service.answer(engine, llm, t.RULES, t.SETTINGS, QARequest(**{"question": QUESTION, **body}), default_reader(t.FIN), "qa-" + "0" * 32,
                                          t.TODAY, pool=t.AuditPool(), ip="10.0.0.1", trail=trail))
    trail.finish(response.trace_id, response)
    event, run = trail.event(), trail.run(VERSIONS)
    text = json.dumps([event, run], ensure_ascii=False, allow_nan=False)
    assert not [w for w in (QUESTION, SECRET_ANSWER, "제목", "본문") if w in text]  # 질문 · 답변 · 제목 · 본문
    assert not [w for w in ("user", "actor", str(t.FIN.user_id), "10.0.0.1") if w in json.dumps(run)]
    return response, *json.loads(text)


def says(*cited):
    """근거 가운데 몇 번째를 인용할지 정한 LLM."""
    return lambda cfg: FakeLLM(lambda ids: {"status": "answered", "answer": [{"text": SECRET_ANSWER, "citations": [ids[i]]} for i in cited]}, cfg=cfg)


def flags(event):
    return {doc["doc_id"]: (doc["security_level"], doc["shown"], doc["sent"]) for doc in event["docs"]}


def test_answered_shows_only_cited_documents_and_sent_all_of_them():
    response, event, run = record(t.FakeEngine(t.result(FOUND)), says(1))
    assert {k: event[k] for k in ("trace_id", "result", "llm")} == {"trace_id": response.trace_id, "result": "answered", "llm": "remote"} and event["embedding"] == "none"
    assert event["answered_at"].endswith("+09:00") and set(event) == {"trace_id", "answered_at", "result", "llm", "embedding", "docs"}
    assert flags(event) == {"IT-A": ("A", False, True), "IT-B": ("B", True, True), "IT-C": ("C", False, True)}  # 문서마다 한 번
    assert uuid.UUID(event["docs"][0]["version_id"]) == FOUND[0].doc.version_id
    assert run["evidence"] == [c.chunk_id for c in FOUND] and run["sentences"] == {"written": 1, "kept": 1} and run["llm_error"] is None
    (attempt,) = run["attempts"]
    assert (attempt["attempt_no"], attempt["query"], attempt["strategy"]) == (0, "question", "hybrid")
    assert attempt["judged"] == {"lacking": False, "chunks": 10, "pieces": [{"piece": "coverage", "value": 1.0, "min": 0.4}, {"piece": "cosine", "value": 0.9, "min": 0.21}]}
    assert attempt["candidates"][0] == {"chunk_id": "IT-A::v1.0::c001", "grade": "A", "bm25": 3.1416, "keyword_rank": 1, "cosine": 0.6123,
                                        "vector_rank": 1, "rrf": 0.016393}
    assert {"retrieve", "generate", "total"} <= set(run["ms"]) and run["versions"] == {"dictionary": "v1.0", **VERSIONS}


@pytest.mark.parametrize("url, where", [("http://127.0.0.1:8000/v1", "local"), ("http://10.0.3.7:8000/v1", "remote"), ("http://vllm:8000/v1", "remote"),
                                        ("https://llm.example.invalid/v1", "remote")])
def test_the_llm_is_named_by_whether_it_is_on_this_server(url, where):
    engine = t.FakeEngine(t.result(FOUND))
    engine.cfg = dataclasses.replace(engine.cfg, llm_base_url=url, llm_model="m")
    assert record(engine, says(0))[1]["llm"] == where


@pytest.mark.parametrize("llm, sent, error, sentences", [
    (lambda cfg: FakeLLM(lambda ids: {"status": "insufficient", "answer": []}, cfg=cfg), True, None, {"written": 0, "kept": 0}),
    (lambda cfg: FakeLLM(lambda ids: {"status": "answered", "answer": [{"text": SECRET_ANSWER, "citations": []}]}, cfg=cfg), True, None,
     {"written": 1, "kept": 0}),
])
def test_the_llm_could_not_answer_so_nothing_was_shown(llm, sent, error, sentences):
    _, event, run = record(t.FakeEngine(t.result(FOUND)), llm)
    assert event["result"] == "insufficient" and {f[1:] for f in flags(event).values()} == {(False, sent)}
    assert (run["llm_error"], run["sentences"]) == (error, sentences) and run["attempts"][0]["judged"]["lacking"] is False


def test_an_answer_citing_unknown_evidence_twice_is_recorded_as_a_fallback():
    _, event, run = record(t.FakeEngine(t.result(FOUND)), lambda cfg: FakeLLM(
        lambda ids: {"status": "answered", "answer": [{"text": SECRET_ANSWER, "citations": ["없는::v1::c001"]}]}, cfg=cfg))
    assert (event["result"], run["llm_error"]) == ("fallback", "LLM_UNAVAILABLE") and {f[1:] for f in flags(event).values()} == {(True, True)}


def test_insufficient_before_the_llm_has_no_documents():
    _, event, run = record(t.FakeEngine(t.result(FOUND, cosine=0.1)), says(0))
    assert (event["result"], event["llm"], event["docs"]) == ("insufficient", "none", [])
    assert run["evidence"] == [] and run["sentences"] is None and "generate" not in run["ms"]
    assert run["attempts"][0]["judged"]["lacking"] is True and len(run["attempts"][0]["candidates"]) == 4  # 고르지 않은 후보도 남음


def test_fallback_shows_the_excerpts():
    _, event, run = record(t.FakeEngine(t.result(FOUND, is_fallback=True)), None)
    assert (event["result"], event["llm"], run["llm_error"]) == ("fallback", "none", "LLM_UNAVAILABLE")
    assert {f[1:] for f in flags(event).values()} == {(True, False)}
    attempt = run["attempts"][0]
    assert (attempt["is_fallback"], attempt["reason_codes"]) == (True, ["EMBEDDING_UNAVAILABLE"]) and attempt["judged"]["pieces"][1] == {"piece": "cosine", "value": None, "min": 0.21}


def test_second_search_is_a_second_attempt():
    _, event, run = record(t.FakeEngine(t.result([graded("IT-Z", 1, "D", ())]), t.result(FOUND)), says(0), previous_query="국내 출장")
    assert [(a["attempt_no"], a["query"], a["judged"]["lacking"], len(a["candidates"])) for a in run["attempts"]] == [
        (0, "question", True, 1), (1, "with_previous", False, 4)]
    assert "IT-Z" not in flags(event)


@pytest.mark.parametrize("reply, kind, source", [({"standalone_query": "출장비 정산 숙박비", "is_followup": True}, "rewritten", "llm"),
                                                 ({"standalone_query": "", "is_followup": False}, "question", "llm"),
                                                 ({"standalone_query": "", "is_followup": True}, "rewritten", "rule")])
def test_rewritten_question_is_named_but_not_written(reply, kind, source):
    found = [dataclasses.replace(c, lexemes=[*c.lexemes, "숙박비", "숙박", "국내"]) for c in FOUND]
    _, _, run = record(t.FakeEngine(t.result(found)), lambda cfg: FakeLLM(rewrite_reply=reply, cfg=cfg),
                       question="그럼 출장비 정산은?", history=[{"role": "user", "content": "국내 출장 숙박비"}])
    assert (run["rewrite"], run["attempts"][0]["query"]) == (source, kind) and "rewrite" in run["ms"] and "숙박" not in json.dumps(run, ensure_ascii=False)


def test_new_words_of_a_follow_up_are_one_more_judged_value():
    _, event, run = record(t.FakeEngine(t.result(FOUND)), lambda cfg: FakeLLM(rewrite_reply={"standalone_query": QUESTION, "is_followup": True}, cfg=cfg),
                           question="그럼 주차비는?", history=[{"role": "user", "content": QUESTION}])
    judged = run["attempts"][0]["judged"]
    assert judged["pieces"][-1] == {"piece": "novel", "value": 0.0, "min": 0.25} and judged["lacking"] is True and event["result"] == "insufficient"


def test_a_question_answered_without_searching_has_no_attempts():
    _, event, run = record(t.FakeEngine(t.result(FOUND), visible=set()), says(0), doc_ids=["IT-A"])
    assert (event["result"], event["docs"], run["attempts"], run["versions"]["dictionary"]) == ("insufficient", [], [], None)


def test_values_the_database_cannot_hold_are_left_empty_one_by_one():
    odd = graded("IT-A", 1, None)
    odd.bm25, odd.cosine, odd.rrf = float("nan"), float("inf"), float("-inf")
    odd.chunk_id = "예전 모양의 조각 번호"
    _, event, run = record(t.FakeEngine(t.result([odd], cosine=float("nan"))), says(0))
    assert run["attempts"][0]["candidates"] == [{"chunk_id": odd.chunk_id, "grade": None, "keyword_rank": 1, "vector_rank": 1}]
    assert run["attempts"][0]["judged"]["pieces"][-1]["value"] is None and event["docs"][0]["security_level"] is None
    assert [number(v) for v in (None, 0, 1.23456, float("nan"))] == [None, 0, 1.2346, None]
    assert versions.app_versions(Config(database_url="x", embed_model="m" * 500))["embedding"] == "m" * 200


def test_a_value_just_under_the_minimum_does_not_look_equal():
    _, _, run = record(t.FakeEngine(t.result(FOUND, cosine=0.20996)), says(0))
    assert run["attempts"][0]["judged"]["lacking"] and run["attempts"][0]["judged"]["pieces"][-1] == {"piece": "cosine", "value": 0.20996, "min": 0.21}


TOGETHER = {"chunks": 5, "min": 0.40, "procedure": {"one": 0.25, "joined": 0.50}}


@pytest.mark.parametrize("cover, procedure, chunks, cosine, looked, pieces", [
    ({}, False, [], 0.5, 10, []),
    ({}, True, [("a",)], 0.1, 10, [("coverage", 0.25, 0.4), ("cosine", 0.1, 0.21)]),  # 앞이 모자라도 끝까지 봄
    (TOGETHER, False, [("a",)], 0.5, 5, [("coverage", 0.25, 0.4), ("cosine", 0.5, 0.21)]),
    (TOGETHER, True, [("a",), ("b",)], 0.5, 5, [("coverage", 0.25, 0.4), ("cosine", 0.5, 0.21), ("union", 0.5, 0.5), ("single", 0.25, 0.25)]),
])
def test_judgment_carries_the_values_it_looked_at(cover, procedure, chunks, cosine, looked, pieces):
    rule = parse_setting("answer_evidence", RULE | {"coverage": RULE["coverage"] | cover})
    found = t.result([t.chunk(f"D{i}", lexemes=lex) for i, lex in enumerate(chunks)], cosine)
    judged = judge(found, Question(list("abcd"), procedure), term_stats.current(), rule)
    assert (judged.chunks, judged.pieces) == (looked, tuple(Piece(*p) for p in pieces))


# --- 근거가 밖으로 나갔는지: 진짜 LLM 클라이언트의 실패마다 --------------------------------------------------------------

def failure(call) -> LLMFailed:
    with pytest.raises(LLMFailed) as caught:
        asyncio.run(call())
    return caught.value


def test_failures_after_sending_are_marked_sent():
    async def slow(request):
        await request.extensions["trace"]("http11.send_request_headers.complete", {})
        await asyncio.sleep(5)

    async def refuse(request):
        raise httpx.ConnectError("거절", request=request)

    async def broken(request):
        return httpx.Response(500, json={})

    def ask(handler, **cfg):
        llm, _ = mock_llm(None, handler, **cfg)
        return failure(lambda: llm.parse([{"role": "user", "content": "x"}], LLMAnswer))
    assert ask(broken).sent is True
    assert ask(empty_body).sent is True
    late = ask(slow, llm_timeout_s=0.05, qa_rewrite_timeout_s=0.05)
    assert (late.code, late.sent) == ("LLM_TIMEOUT", True)
    assert ask(refuse).sent is False


def test_failures_before_sending_are_not():
    blocked = LLMClient(Config(database_url="x", llm_base_url="https://llm.example.invalid/v1", llm_model="m"))
    assert failure(lambda: blocked.parse([{"role": "user", "content": "x"}], LLMAnswer)).sent is False

    async def busy():
        llm = LLMClient(Config(database_url="x", llm_base_url="http://127.0.0.1:1/v1", llm_model="m", llm_slot_wait_s=0.01))
        await llm._slot.acquire()
        await llm.parse([{"role": "user", "content": "x"}], LLMAnswer)
    assert failure(busy).sent is False


class Late(FakeLLM):
    async def parse(self, *args, **kwargs):
        raise LLMFailed("LLM_TIMEOUT", "x", sent=True)


def test_a_failure_after_sending_reaches_the_record():
    _, event, run = record(t.FakeEngine(t.result(FOUND)), lambda cfg: Late(cfg=cfg))
    assert {f[1:] for f in flags(event).values()} == {(True, True)} and run["llm_error"] == "LLM_TIMEOUT"


# --- LLM 의 이름 ----------------------------------------------------------------------------------------------------

FOLLOW_UP = {"question": "그럼 주차비는?", "history": [{"role": "user", "content": QUESTION}]}  # 다시 써도 근거가 부족해 답변 LLM 까지 가지 않음


@pytest.mark.parametrize("found, llm, body, named", [
    ({}, says(0), {}, True),
    ({}, lambda cfg: Late(cfg=cfg), {}, True),  # 불렀으나 실패
    ({}, None, {}, False),
    ({"cosine": 0.1}, says(0), {}, False),  # 부르기 전에 근거 부족
    ({}, lambda cfg: FakeLLM(rewrite_reply={"standalone_query": QUESTION, "is_followup": True}, cfg=cfg), FOLLOW_UP, True),  # 다시 쓰기만
    ({}, lambda cfg: FakeLLM(rewrite_reply={"standalone_query": "", "is_followup": True}, cfg=cfg), FOLLOW_UP, False),  # 규칙이 대신 씀
], ids=["answered", "failed", "no-llm", "too-little", "only-rewritten", "rewritten-by-rule"])
def test_the_llm_is_named_when_it_answered_or_rewrote_the_question(found, llm, body, named):
    _, event, run = record(t.FakeEngine(t.result(FOUND, **found)), llm, **body)
    assert run["versions"]["llm"] == (VERSIONS["llm"] if named else None)
    assert body == {} or event["llm"] == "none"


KEY, HOST = "sk-made-up-key-0123456789", "llm.example.invalid"
CLAUDE = {"llm_provider": "anthropic", "llm_base_url": "", "llm_model": "claude-made-up"}


def llm_name(**changes) -> str | None:
    return versions.app_versions(Config(**{"database_url": "x", "llm_base_url": f"https://{HOST}/v1", "llm_model": "org/model-7b", "llm_api_key": KEY} | changes))["llm"]


def test_the_name_of_the_llm_shows_the_model_and_nothing_of_the_address_or_the_key():
    assert re.fullmatch("compatible/org/model-7b@[0-9a-f]{16}", llm_name()) and llm_name() == llm_name()
    assert not [w for w in (KEY, HOST, "https", "temperature") if w in llm_name()]
    assert llm_name(**CLAUDE).startswith("anthropic/claude-made-up@") and llm_name(llm_base_url="") is None
    long = llm_name(llm_model="m" * 500)
    assert len(long) == 200 and long[-17:] == f"@{long[-16:]}" and long != llm_name(llm_model="m" * 500, llm_temperature=0.7)  # 이름이 잘려도 해시는 남음


@pytest.mark.parametrize("base, change, other", [
    ({}, {"llm_base_url": "https://other.example.invalid/v1"}, True), ({}, {"llm_base_url": f"https://{HOST}/v2"}, True), ({}, {"llm_temperature": 0.7}, True),
    ({}, {"llm_max_tokens": 100}, True), ({}, {"llm_reasoning_effort": "low"}, True), (CLAUDE, {"llm_thinking": "adaptive"}, True),
    ({}, {"llm_api_key": "sk-another-key"}, False), (CLAUDE, {"llm_api_key": "sk-another-key"}, False), ({}, {"llm_timeout_s": 60.0}, False)])
def test_another_server_or_option_is_another_version_but_another_key_is_not(base, change, other):
    assert (llm_name(**base | change) != llm_name(**base)) is other


# --- 코드 판 --------------------------------------------------------------------------------------------------------

def test_code_version_depends_on_the_content_only(tmp_path):
    def install(where, order):
        for package, file, text in order:
            path = tmp_path / where / package / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return tmp_path / where
    files = [("rag_api", "main.py", "a"), ("rag_api", "rules/rules.yaml", "b: 1"), ("rag_shared", "x.py", "c")]
    one, two = install("one", files), install("elsewhere/two", files[::-1])
    install("elsewhere/two", [("rag_api", "__pycache__/main.cpython-314.pyc", "z"), ("rag_api", ".DS_Store", "z"), ("rag_pipeline", "y.py", "z")])
    same = versions.source_digest(apps=one)
    assert versions.source_digest(apps=two) == same
    rules = tmp_path / "company.yaml"
    shutil.copy(versions.DEFAULT_PATH, rules)
    assert versions.source_digest(str(rules), one) == same  # 내용이 같은 규칙 파일이면 자리가 달라도 같음
    rules.write_text("other: 1", encoding="utf-8")
    assert versions.source_digest(str(rules), one) != same
    for package, file, text in files:  # 어느 파일이든 한 글자만 바뀌어도 달라짐
        assert versions.source_digest(apps=install(f"changed-{file.replace('/', '-')}", [*files, (package, file, text + " ")])) != same
    moved = install("moved", [("rag_api", "main.py", "a"), ("rag_api", "rules/rules.yaml", "b: 1"), ("rag_shared", "y.py", "c")])
    assert versions.source_digest(apps=moved) != same
