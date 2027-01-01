"""AI 답변 `qa.answer`(qa.md, 약속서 03B, qa 계획 3.1~3.6).

요청 확인 → 질문 판별 → 고정 계획(retrieve 1회 + 완화 재검색 1회) → 근거 부족 판정(R3) → 근거 선택(R1)
→ LLM(슬롯, 구조화 출력, R2 병기 지시. 넘기지 않은 근거를 인용하면 한 번 더) → 인용 검증 → 조립(배지·머리말·안내·충돌 카드)
LLM 으로 보내기 직전마다, 그리고 내보내기 직전에 이 사람이 근거를 지금도 볼 수 있는지 다시 봄(25차 61줄이 승인한 설계).
LLM 이 없거나(LLM_BASE_URL 빈 값) 실패하면 근거 상위 청크를 그대로 내는 대체 응답(fallback_excerpts)입니다.
"""
import dataclasses
import logging
import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from typing import Literal

from rag_api.contracts.common import Status, discoverable_notices, version_badge
from rag_api.contracts.qa import (Answered, ConflictClause, ConversationTurn, Evidence, Excerpt, FallbackExcerpts, GuideNotice,
                                  InsufficientEvidence, QARequest, ScheduledNotice, Sentence)
from rag_api.documents.service import denial_detail
from rag_api.knowledge_engine import ranking, term_stats
from rag_api.knowledge_engine.engine import KnowledgeEngine
from rag_api.knowledge_engine.types import GraphQuery, RetrievalQuery, RetrievalResult, RetrievedChunk
from rag_api.qa.cited_values import ground
from rag_api.qa.evidence import Judged, Question, check_documents, judge
from rag_api.qa.generate import generate
from rag_api.qa.prompt import (INVISIBLE, MULTITURN_SYSTEM_APPENDIX, PRIMARY, SECONDARY, SECTION, SYSTEM_PROMPT, TAG,
                               LLMAnswer, LLMSentence, _inert, _line, extended, messages, validate)
from rag_api.qa.question import Analysis, analyze
from rag_api.qa.rewrite import RewriteResult, novel_tokens, rewrite_query, sanitize_history, should_rewrite
from rag_api.qa.trail import AnswerTrail, Attempt
from rag_api.rules.values import Rules
from rag_api.settings.departments import QADepartments
from rag_shared import metrics
from rag_shared.current_version import today_kst
from rag_shared.llm import LLMClient, LLMFailed
from rag_shared.llm_policy import BASE_FIELDS, InputScope
from rag_shared.policy.document_view import Reader
from rag_shared.policy.protection import Gate, denial_reason
from rag_shared.policy_settings.answer_evidence import AnswerEvidence
from rag_shared.policy_settings.answer_texts import AnswerTexts
from rag_shared.policy_settings.document_review_cycle import DocumentReviewCycle
from rag_shared.policy_settings.qa_history import QaHistoryPolicy
from rag_shared.policy_settings.search_tuning import SearchTuning
from rag_shared.source_check import COMMON_DEPT
from rag_shared.tokenize import tokenize_ko

log = logging.getLogger(__name__)


def select_evidence(chunks: list[RetrievedChunk], n: int) -> list[RetrievedChunk]:
    """근거 선택(R1, 7차 회신 1절 4절): 상위 n 청크의 공식 사규(주 근거)와 표준 양식(보조 근거)을 모두 넘김.
    근거 번호(E1…) 순서 = 공식 사규 먼저, 구역 안에서는 검색 순위대로."""
    return sorted(chunks[:n], key=lambda c: c.doc.source_tier != 1)


# 조각(` > `·` & ` 로 나뉨)마다 맨 앞 조만. 괄호 안 제목의 다른 법 조(제2조 (상법 제289조 …))는 잡지 않음
CLAUSE = re.compile(r"(?:^|> |& )(제\s*\d+\s*조(?:의\s*\d+)?)")


def clause_label(title: str, section_path: str) -> str:
    """`[문서명 제1조·제2조]`, 조가 없으면 `[문서명]`(qa 계획 3.4)."""
    clauses = CLAUSE.findall(section_path)
    return f"[{title} {'·'.join(clauses)}]" if clauses else f"[{title}]"


def conflict_cards(graph: dict[str, list[dict]], owners: dict[str, str], base: set[str], present: set[str]
                   ) -> dict[frozenset, dict]:
    """R2(qa 계획 3.6, 7차 회신 3절): 근거 문서의 conflicts 중 낼 것. 쌍 → 항목. COMMON 이 아닌 쪽(부서 세칙) 문서가
    근거(`present`)에 있거나 그 소관 부서가 기준 부서일 때(양쪽 다 부서 문서면 어느 한쪽, 양쪽 다 COMMON 이면 늘).
    같은 쌍의 양쪽 문서가 모두 근거에 있으면 한 장, COMMON 문서의 항목."""
    cards: dict[frozenset, dict] = {}
    for doc_id, entries in graph.items():
        for c in entries:
            sides = {doc_id: owners[doc_id], c["target_doc_id"]: c["target_dept_owner"]}
            dept_docs = {d for d, o in sides.items() if o != COMMON_DEPT}
            if dept_docs and not {sides[d] for d in dept_docs} & base and not dept_docs & present:
                continue
            pair = frozenset(sides)
            if pair not in cards or owners[doc_id] == COMMON_DEPT:
                cards[pair] = c
    return cards


@dataclass(frozen=True)
class QASettings:
    """답변 하나가 쓰는 회사 설정: 요청에 고정한 스냅샷의 값."""
    departments: dict[str, str]  # 부서 코드 → 표시 이름
    qa_departments: QADepartments
    pii_block: Collection[str]  # `input_pii_policy.block_types`
    max_question_chars: int  # `request_limits.qa_question_max_chars`. 다시 쓴 질문도 이 길이까지
    history: QaHistoryPolicy
    review_cycle: DocumentReviewCycle  # `unverified` 배지
    evidence: AnswerEvidence  # 근거가 충분한지의 기준값, 넘기는 근거 수, 관련 법령의 하한
    texts: AnswerTexts
    tuning: SearchTuning
    ranker: ranking.Ranker | None = None  # 회사가 고른 `ranking` 모델(`model_ranking.champion`). None 이면 규칙의 차례


async def answer(engine: KnowledgeEngine, llm: LLMClient | None, rules: Rules, settings: QASettings, req: QARequest,
                 who: Reader, trace_id: str, today: date | None = None, *,
                 trail: AnswerTrail, purpose: Literal["qa", "evaluation"] = "qa") -> Answered | InsufficientEvidence | FallbackExcerpts:
    """ACTIVE 확인은 라우트의 의존성이 함(auth.require_active). `llm` 이 None 이면(LLM_BASE_URL 빈 값) LLM 을 부르지
    않고 대체 응답(LLM_UNAVAILABLE). `trail`(답변 기록)에는 지나온 값을 넣기만 하고 읽지 않음. 볼 수 없는 문서를 고른
    거부 감사도 `trail.denied` 에 모으기만 하고 쓰는 것은 부르는 쪽(`run_qa`)이라, 빠뜨리지 않게 기본값이 없음(재검토 N1).
    평가 스크립트는 쓰지 않음(개발 DB 에 감사 로그를 남기지 않게, 검토 K2)."""
    ctx, texts = who.ctx, settings.texts
    today = today or today_kst()  # 현행 판 조건·배지가 같은 "오늘"을 씀(요청마다 한 번)
    cfg = engine.cfg
    orig_analysis = analyze(req.question, rules, settings.qa_departments.name_parts)
    analysis = orig_analysis
    search_query = req.question
    # 관련 법령(참고, 경계 계약 4.15): 첫 찾기 때 함께 찾아 세 result 모두에 붙임. 찾기 전에 끝나는 응답은 빈 배열
    laws: list = []

    async def discoverable() -> list:
        """존재 공개 안내(03B 3.3). 근거 부족·답변 모두, 근거 건수와 관계없이(7차 회신 2.3절). 대상 판정(승인된 사용자)·
        볼 수 없는 문서만은 엔진이 함. 대체 응답에도 붙임(LLM 이 죽어도 협조전 안내가 빠지지 않게, 백엔드 결정).
        멀티턴 재작성 시 원 질문 + 재작성 질문 합집합 보강(P1-1)."""
        hints = list(await engine.discoverable_hints(req.question, who, today=today, tuning=settings.tuning))
        if search_query != req.question:
            seen_ids = {h.doc_id for h in hints}
            for h in await engine.discoverable_hints(search_query, who, today=today, tuning=settings.tuning):
                if h.doc_id not in seen_ids:
                    seen_ids.add(h.doc_id)
                    hints.append(h)
            hints = hints[: settings.tuning.display.hidden_notices]
        return discoverable_notices(hints, settings.departments, texts.cooperation_request)

    async def insufficient(status: Status) -> InsufficientEvidence:
        """근거 부족 응답(03B 3.4): R3 문구 + 존재 공개 안내 + (개인·실시간 조회면) 그룹웨어 안내 + 주 부서 OJT 질문."""
        notices = await discoverable()
        if analysis.personal_lookup or analysis.case_status:
            notices.append(GuideNotice(kind="personal_data_guide", text=getattr(texts.personal_guides, analysis.guide or "default")))
        return InsufficientEvidence(message=texts.insufficient, notices=notices,
                                    suggested_questions=settings.qa_departments.ojt_questions.get(ctx.dept_code or "", []),
                                    related_laws=laws, status=status, trace_id=trace_id)

    suggested = req.from_ojt or settings.qa_departments.suggests(ctx.dept_code, orig_analysis.text)  # 화면이 알리지 않아도 A급을 뺌(22차 4-1)
    gate = Gate.DERIVE if suggested else Gate.READ
    visible_now = await engine.watch(who, today=today, gate=gate)
    doc_ids: tuple[str, ...] = ()
    if req.doc_ids:  # 고른 문서 안에서만(5-13). 볼 수 없거나 현행이 아닌 문서는 알리지 않고 뺌
        visible = await engine.visible_doc_ids(req.doc_ids, who, today=today, gate=gate)
        denied = [d for d in dict.fromkeys(req.doc_ids) if d not in visible]
        # 뺀 문서 중 현행·활성 팩인데 볼 수 없는 문서만 감사 로그 ACL_DENIED 한 줄씩(없는 ID·옛 문서는 거짓 기록이라 안 남김).
        # from_ojt 로 빠진 A급은 권한 거부가 아니므로 hidden_doc_ids(실제 거부만)에 들지 않아 acl_denied 를 남기지 않음.
        # 원문 보기 거부와 같은 모양(via qa_doc_ids). 응답에는 알리지 않음. 여기서는 모으기만 하고, 쓰는 것은
        # 답변 기록을 저장한 뒤 응답 밖에서(`run_qa`): 응답이 감사 INSERT 를 기다리거나 저장이 그것과 겹치면 그 시간으로 볼 수 없는 문서가 있는지 드러남
        hidden = await engine.hidden_doc_ids(denied, who, today=today) if denied else {}
        for doc_id, level in hidden.items():
            trail.denied.append(denial_detail(ctx, doc_id, "qa_doc_ids", denial_reason(level), trace_id))
        if not visible:  # 찾지 않고 근거 부족(03B 3.4 "볼 수 있는 문서가 없어서 근거가 없을 때도 같은 문구")
            return await insufficient(Status())
        doc_ids = tuple(visible)

    # 특정 건의 처리 현황(백엔드 결정)은 규정 문서에 답이 없음: 찾지 않고 LLM 도 부르지 않고
    # 근거 부족 + 그룹웨어 안내. 넓은 개인 조회 패턴("내 ~")은 막지 않음(내 연차 신청은 며칠 전에? 는 규정 질문).
    # ponytail: 같은 질문에 규정 질문이 함께 들어 있어도(…처리 상태와 환불 기한은?) 막음. 그런 질문이 나오면 패턴을 좁히거나 규정 부분만 다시 찾음
    # shortcut: 개인 수치(5-12, QA 기준서 3.1 ④)는 앞막음 없이 보통 흐름으로 감, 지금 방식 유지(메인기획 확인 2026-12-03, 관련 규정 안내로 충분): 판별 방식(검색 전 분류기 등)은 추후 보완 예정
    if orig_analysis.case_status:
        return await insufficient(Status())

    # 멀티턴 이력 정제(P1-2, P2-4): 치명 PII 턴 drop + _inert, 유효 user 턴 0건이면 previous_query 경로로 안전 폴백
    llm_cfg = getattr(llm, "cfg", None) or cfg
    llm_is_local = bool(llm_cfg is not None and llm_cfg.llm_is_local)
    clean_history = sanitize_history(req.history, settings.history, pii_block=settings.pii_block, trace_id=trace_id) if req.history else ()
    if clean_history and not any(t.role == "user" for t in clean_history):
        clean_history = ()
    # 재작성문은 원격 임베딩으로도 감: LLM 이나 임베딩 중 하나라도 원격이면 사용자 턴만.
    # 순서 지킴: 벡터 채널이 꺼지면 EMBED_BASE_URL 을 검사하지 않아(config.py) embed_is_local 이 예외를 낼 수 있음
    embed_is_remote = cfg.vector_channel_enabled and not cfg.embed_is_local
    rewrite_history = (
        tuple(t for t in clean_history if t.role == "user")
        if (not llm_is_local or embed_is_remote) else clean_history
    )
    if should_rewrite(req.question, rewrite_history, settings.history):
        with trail.timed("rewrite"):
            rewrite_res = await rewrite_query(req.question, rewrite_history, llm, cfg, pack=ctx.active_pack, trace_id=trace_id,
                                              max_chars=settings.max_question_chars)
    else:
        rewrite_res = RewriteResult(req.question, "none", False)
    search_query, trail.rewrite = rewrite_res.query, rewrite_res.source
    if search_query != req.question:
        rewritten_analysis = analyze(search_query, rules, settings.qa_departments.name_parts)
        analysis = Analysis(
            text=rewritten_analysis.text, procedure=orig_analysis.procedure or rewritten_analysis.procedure,
            personal_lookup=orig_analysis.personal_lookup or rewritten_analysis.personal_lookup,
            case_status=orig_analysis.case_status or rewritten_analysis.case_status, guide=orig_analysis.guide or rewritten_analysis.guide,
            depts=tuple(dict.fromkeys((*rewritten_analysis.depts, *orig_analysis.depts))),
        )
        if analysis.case_status:
            return await insufficient(Status())

    strategy = "graph_hybrid" if analysis.procedure else "hybrid"
    stats = term_stats.current()
    # 판정하는 낱말은 이번 질문의 것만. LLM 이 다시 쓴 이어 묻기만 그 글의 낱말로 보고 이번 질문의 새 낱말을 더 봄
    law_min = settings.evidence.similarity_min  # 사내 근거와 같은 하한(18차 회신 2절 2)
    own = Question(tokenize_ko(req.question), analysis.procedure, picked=len(set(req.doc_ids)))
    question_text = req.question if search_query != req.question else None  # 검색 글에 앞 대화가 섞였을 때만

    async def look(kind: str, text: str, asked: Question, **options) -> tuple[RetrievalResult, Judged]:
        """한 번 찾고 근거가 부족한지 판정."""
        with trail.timed("retrieve"):
            found = await engine.retrieve(RetrievalQuery(text, strategy, doc_ids=doc_ids, gate=gate, tuning=settings.tuning, ranker=settings.ranker, **options), who, today=today)
        judged = judge(found, asked, stats, settings.evidence)
        trail.attempts.append(Attempt(kind, strategy, found, judged))
        return found, judged

    if rewrite_res.source == "llm" and rewrite_res.is_followup:
        follow = Question(tokenize_ko(search_query), analysis.procedure, novel_tokens(req.question, rewrite_history), own.picked)
        res, judged = await look("rewritten", search_query, follow, law_min=law_min, question_text=question_text)
        laws = res.related_laws
    elif rewrite_res.source == "rule":
        res, judged = await look("rewritten", search_query, own, law_min=law_min, law_text=question_text, question_text=question_text)
        laws = res.related_laws
    else:
        res, judged = await look("question", req.question, own, law_min=law_min)
        laws = res.related_laws  # 완화 재검색은 법령을 다시 찾지 않음(법령은 앞 질문을 섞지 않은 이번 질문으로)
        # 앞 질문도 이력 턴과 같은 개인정보 규칙: 막을 종류가 있으면 빠져 다시 찾지 않고, 나머지 종류는 가린 글로
        prev = (sanitize_history([ConversationTurn.model_construct(role="user", content=req.previous_query)], settings.history,
                                 pii_block=settings.pii_block, trace_id=trace_id)
                if judged.lacking and not clean_history and req.previous_query else ())
        if prev:  # 완화 재검색 1회: 앞 질문으로 검색어를 보충(없으면 같은 입력이라 다시 찾지 않음)
            res, judged = await look("with_previous", f"{prev[0].content} {req.question}", own, question_text=req.question)  # 코사인도 새 결과의 것
    status = Status(is_fallback=res.status.is_fallback, reason_codes=list(res.status.reason_codes))
    if judged.lacking:
        return await insufficient(status)

    evidence = trail.evidence = select_evidence(res.chunks, settings.evidence.evidence_chunks)
    stale = await engine.unverified_doc_ids([c.doc.doc_id for c in evidence], who, today=today,
                                            cycle=settings.review_cycle)  # 낡은 문서 배지(4.11)
    sent_docs = list(dict.fromkeys(c.doc.doc_id for c in evidence))

    async def still_visible(others: Collection[str] = ()) -> set[str]:
        """근거 문서와 `others` 가운데 지금의 DB 로도 볼 수 있는 것. 답을 만드는 사이 문서나 요청자의 계정이 바뀌었을 수 있음."""
        with trail.timed("recheck"):
            return set(await visible_now([*sent_docs, *others]))

    def too_few(shown: list[RetrievedChunk]) -> bool:
        """응답에 싣는 근거가 회사가 더한 조건에 모자란지. 넘길 때는 여럿이었어도 인용이나 남은 발췌는 하나일 수 있음."""
        trail.shown = check_documents((c.doc for c in shown), settings.evidence, own.picked)
        return any(p.short for p in trail.shown)

    async def check_before_sending() -> None:
        if not (await still_visible()).issuperset(sent_docs):
            raise LLMFailed("LLM_UNAVAILABLE", "evidence_closed")

    async def fallback(code: str) -> FallbackExcerpts | InsufficientEvidence:
        """대체 응답(03B 3.5): 근거 상위 청크 원문 + 존재 공개 안내(답변과 같은 자리, 백엔드 결정) + LLM 코드.
        그사이 볼 수 없게 된 문서의 발췌는 빼고, 남는 것이 없으면 근거 부족."""
        trail.llm_error = code
        notices, visible = await discoverable(), await still_visible()
        left = [c for c in evidence if c.doc.doc_id in visible]
        if not left or too_few(left):
            return await insufficient(status)
        return FallbackExcerpts(
            excerpts=[Excerpt(**dataclasses.asdict(c.doc), chunk_id=c.chunk_id, section_path=c.section_path, text=c.content,
                              version_badge=version_badge(c.doc.effective_from, today, stale=c.doc.doc_id in stale))
                      for c in left],
            notices=notices, related_laws=laws,
            status=Status(is_fallback=True, reason_codes=[*status.reason_codes, code]), trace_id=trace_id)

    if llm is None:
        return await fallback("LLM_UNAVAILABLE")

    # R2: 충돌은 근거 문서의 그래프 메타 conflicts 만(임시 규칙은 7차 회신 3절로 폐기). LLM 앞에서 한 번 읽어
    # <CONFLICT_RULES> 와 (인용 검증 뒤 남은 근거 문서의) 카드에 같이 씀
    owners = {c.doc.doc_id: c.doc.dept_owner for c in evidence}
    titles = {c.doc.doc_id: c.doc.title for c in evidence}
    graph = {g.source_doc_id: g.meta.get("conflicts", [])
             for g in await engine.procedure_graph(GraphQuery(list(owners), gate=gate, hops=settings.tuning.graph.hops), who, today=today)}
    base = {d for d in (ctx.dept_code, *ctx.extra_depts, *analysis.depts) if d}  # 기준 부서(qa.md §3 R2)
    # 주 · 보조 근거 우선(R1)은 시스템 프롬프트 2번 규칙. 충돌 병기(R2)는 쌍의 두 문서가 모두 근거에 있을 때만 <CONFLICT_RULES> 에
    # (기준서 1.1 "상위 5개 결과로 임의 충돌 추측 금지"). 상대를 더 불러오지 않음
    # ponytail: 상대 조항이 근거에 없어 병기가 빠지는 문항이 나오면 상대 청크를 근거에 더함
    conflicts = []
    for pair, c in conflict_cards(graph, owners, base, set(owners)).items():
        if pair <= set(owners):
            a, b = sorted(pair, key=lambda d: owners[d] != COMMON_DEPT)  # 전사 공통 쪽이 a
            conflicts.append({"common_doc_id": a, "common_title": titles[a], "dept_doc_id": b, "dept_title": titles[b],
                              "clause_pair": c["clause_pair"], "priority_rule": c["priority_rule"]})
    # 질문자 소속 부서(기준서 2.1 [USER_CONTEXT]): 승인된 계정의 소속 · 겸직. 비로그인 · 승인 전은 없음
    depts = ([(d, settings.departments.get(d, d)) for d in dict.fromkeys((ctx.dept_code, *ctx.extra_depts)) if d]
             if ctx.principal_type == "user" and ctx.status == "ACTIVE" else [])

    # P1-1: 외부(비-루프백) LLM 본 답변에도 assistant 턴 제외(rewrite_history = user 턴 한정)
    # P2-1: LLM Rewrite가 주제 전환(is_followup=False)을 확정한 경우 구 주제 이력을 프롬프트에서 제거
    topic_shifted = rewrite_res.source == "llm" and not rewrite_res.is_followup
    history_for_prompt = () if topic_shifted else (clean_history if llm_is_local else rewrite_history)
    prompt_history = (
        history_for_prompt[-settings.history.prompt_turns :]
        if (history_for_prompt and settings.history.prompt_turns > 0) else ()
    )
    cited_values = llm_is_local and os.getenv("QA_CITED_VALUES") == "1"
    fields = BASE_FIELDS | {"conflicts"} if conflicts else BASE_FIELDS
    grades = tuple(c.doc.security_level for c in evidence)
    if prompt_history:
        allows = getattr(llm, "policy_allows_field", None)
        if allows is not None and not allows(purpose, ctx.active_pack, grades, "history", fields=fields):
            # P2-2: 기본 fields 자체는 정책을 통과할 때만 history 미승인 제거·경고 기록(A급/전체 차단 시 오해 소지 경고 억제)
            base_field = next(iter(fields))
            if allows(purpose, ctx.active_pack, grades, base_field, fields=fields):
                log.warning("외부 LLM 정책에 history 미승인 — 이력 제외 후 단발 답변 실행",
                            extra={"event": "qa.history_stripped", "trace_id": trace_id})
                prompt_history = ()
            else:
                fields = fields | {"history"}
        else:
            fields = fields | {"history"}
    scope = InputScope(purpose, trace_id, ctx.active_pack, grades, fields, check_before_sending)
    trail.llm = "local" if llm_is_local else "remote"
    sent = [c.chunk_id for c in evidence]
    prompt = messages(evidence, req.question, today, depts, conflicts, history=prompt_history)
    try:
        with trail.timed("generate"):
            out = await generate(lambda more="": llm.parse(extended(prompt, more), LLMAnswer, scope=scope), sent, llm_cfg.llm_timeout_s, trace_id)
        trail.sent = True
    except LLMFailed as e:
        trail.sent = e.sent
        # 예외 글(`str(e)`)은 남기지 않음(logs.py). 코드와 원인 예외 종류만
        log.warning("LLM 실패 %s: %s", e.code, e.detail,
                    extra={"event": "qa.fallback", "trace_id": trace_id, "code": e.code})
        return await fallback(e.code)
    answered = out.status == "answered"
    validated = validate(out.answer, sent) if answered else []
    kept = validated
    if cited_values:
        checked_question = search_query if rewrite_res.is_followup else req.question
        kept = ground(checked_question, validated, evidence, conflicts=bool(conflicts))
    dropped = (len(out.answer) - len(validated)) + max(0, len(validated) - len(kept)) if answered else 0
    metrics.citations_dropped(dropped)
    trail.sentences = {"written": len(out.answer), "kept": len(kept)}
    if not kept:  # 근거로 답할 수 없다고 했거나 인용이 있는 문장이 없음
        return await insufficient(status)
    cited = [evidence[i] for i in sorted({i for _, idx in kept for i in idx})]
    if too_few(cited):
        return await insufficient(status)
    by_doc = {c.doc.doc_id: c.doc for c in cited}  # 인용 문서(처음 나온 순서)
    notices = await discoverable()
    notices += [ScheduledNotice(kind="scheduled_revision", doc_id=d.doc_id, effective_from=d.effective_from,
                                text=texts.scheduled_revision.format(effective_from=d.effective_from.isoformat()))
                for d in by_doc.values() if version_badge(d.effective_from, today)]
    if any(d.dept_owner in texts.legal_disclaimer.depts for d in by_doc.values()):
        notices.append(GuideNotice(kind="legal_disclaimer", text=texts.legal_disclaimer.text))
    # ponytail: 응답 카드는 인용된 문서의 conflicts 만 읽음. 충돌이 COMMON 쪽에만 적히면 부서 세칙만 인용될 때 카드가 안 나옴.
    # 지금 데이터는 양쪽에 적힘
    cards = conflict_cards({d: graph.get(d, []) for d in by_doc}, owners, base, set(by_doc))
    visible = await still_visible({d for pair in cards for d in pair})
    if not visible.issuperset(sent_docs):  # 인용하지 않은 근거도 봄: LLM 이 읽은 글이 다른 문장에 섞였을 수 있음
        return await insufficient(status)
    return Answered(
        header=None if any(c.doc.source_tier == 1 for c in cited) else texts.standard_template_header.format(title=cited[0].doc.title),
        answer=[Sentence(text=t, citations=[evidence[i].chunk_id for i in idx]) for t, idx in kept],
        evidence=[Evidence(**dataclasses.asdict(c.doc), chunk_id=c.chunk_id, section_path=c.section_path, text=c.content,
                           dept_name=settings.departments.get(c.doc.dept_owner, c.doc.dept_owner),
                           clause_label=clause_label(c.doc.title, c.section_path),
                           source_badge="official" if c.doc.source_tier == 1 else None,
                           version_badge=version_badge(c.doc.effective_from, today, stale=c.doc.doc_id in stale)) for c in cited],
        conflict_clauses=[ConflictClause.model_validate(c) for pair, c in cards.items() if pair <= visible],  # 엔진 안쪽 키(target_dept_owner)는 버림
        notices=notices, related_laws=laws, status=status, trace_id=trace_id)
