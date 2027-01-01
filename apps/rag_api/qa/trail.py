"""답변 하나가 어떻게 만들어졌는지 모으는 그릇(요청마다 하나). 흐름 코드는 값을 넣기만 하고 읽지 않음: 여기 있는 값으로 답이 달라지지 않음.

응답을 돌려주기 전에 `event()` · `run()` 이 두 줄을 만듦: 앞은 사람이 본 일(`auth_audit_log` 의 `qa_answer`), 뒤는 계산한 과정(`answer_run`).
질문 · 답변 · 다시 쓴 질문의 글과 제목은 어느 쪽에도 넣지 않고, 뒤에는 사용자도 없음. 모양은 DB 가 다시 봄(증분 20261226_04).
"""
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime

from rag_api.contracts.qa import Answered, FallbackExcerpts, InsufficientEvidence
from rag_api.knowledge_engine.ranking import number, numbers
from rag_api.knowledge_engine.types import RetrievalResult, RetrievedChunk
from rag_api.qa.evidence import Judged, Piece
from rag_api.shared.embed_egress import widest
from rag_shared.current_version import KST
from rag_shared.version_name import NAME_MAX

RESULTS = {"answered": "answered", "insufficient_evidence": "insufficient", "fallback_excerpts": "fallback"}
FAILED = "failed"  # 근거가 LLM 으로 나간 뒤 예외로 끝나 응답이 없음
SHOWN_IN = {"answered": "evidence", "fallback_excerpts": "excerpts"}  # 문서의 글이 실리는 응답 칸. 근거 부족에는 없음


def name(value: str | None) -> str | None:
    """회사가 정하는 이름을 DB 가 받는 모양(공백 없는 1 ~ 200자)으로. 빈 글자(승인된 용어가 없는 회사의 사전 판)는 비움."""
    return "_".join((value or "").split())[:NAME_MAX] or None


@dataclass
class Attempt:
    """한 번 찾은 것과 그 판정."""
    query: str  # question(질문 그대로) · rewritten(다시 쓴 질문) · with_previous(앞 질문을 보탬)
    strategy: str
    found: RetrievalResult
    judged: Judged
    shadow: list[float] | None = None  # 그림자 모델이 후보마다 낸 점수(`shadow.measure`)

    def row(self, number_of: int, shown: tuple[Piece, ...] = ()) -> dict:
        """`shown` 은 응답에 싣는 근거로 한 번 더 센 것(`AnswerTrail.shown`)."""
        trace, status = self.found.trace, self.found.status
        return {
            "attempt_no": number_of, "query": self.query, "strategy": self.strategy,
            "is_fallback": status.is_fallback, "reason_codes": list(status.reason_codes),
            "hits": {"keyword": trace.keyword_hits, "vector": trace.vector_hits, "graph": trace.graph_hits},
            "ms": dict(trace.ms),
            # 여섯 자리: 네 자리면 0.39996 이 기준 0.4 와 같게 적혀 까닭이 보이지 않음
            "judged": {"lacking": self.judged.lacking or any(p.short for p in shown), "chunks": self.judged.chunks, "pieces": [
                {**asdict(p), "value": number(p.value, 6), "min": number(p.min, 6)} for p in (*self.judged.pieces, *shown)]},
            "candidates": self._candidates(),
        }

    def _candidates(self) -> list[dict]:
        rows = [candidate(chunk) for chunk in self.found.chunks]
        if self.shadow is not None:
            for row, score in zip(rows, self.shadow, strict=True):
                row["shadow_ranking"] = number(score, 6)
        return rows


def candidate(chunk: RetrievedChunk) -> dict:
    return {"chunk_id": chunk.chunk_id, "grade": chunk.doc.security_level, **numbers(chunk)}


@dataclass
class AnswerTrail:
    attempts: list[Attempt] = field(default_factory=list)
    evidence: list[RetrievedChunk] = field(default_factory=list)
    shown: tuple[Piece, ...] = ()  # 응답에 싣는 근거로 회사가 더한 조건을 다시 센 것. 마지막 찾기의 판정 뒤에 이어 적음
    denied: list[dict] = field(default_factory=list)  # 고른 문서 가운데 볼 수 없는 것의 거부 감사. 두 줄과 따로 `run_qa` 가 씀
    rewrite: str = "none"
    llm: str = "none"  # 답변 LLM 을 불렀으면 local(앱 서버 안) · remote(앱 서버 밖, 전송 정책이 허용한 주소). 회사 안인지는 모름
    sent: bool = False  # 근거가 LLM 으로 나갔는지(정책이 막음 · 자리 없음 · 접속 실패면 아님)
    embedding_sent: list[str] = field(default_factory=list)  # 원격 임베딩 전송 기록(검색 실패 시에도 유지)
    llm_error: str | None = None
    sentences: dict[str, int] | None = None  # LLM 이 쓴 문장 수와 인용 확인 뒤 남은 수
    ms: dict[str, int] = field(default_factory=dict)
    started: float = field(default_factory=time.monotonic)
    trace_id: str = ""  # 요청의 번호. 응답이 있으면 그것과 같음
    response: Answered | InsufficientEvidence | FallbackExcerpts | None = None  # None 이면 예외로 끝남
    answered_at: datetime | None = None
    shadow_version: int | None = None  # 점수를 낸 그림자 모델의 판

    @contextmanager
    def timed(self, step: str):
        """같은 이름이면 더함(두 번 찾은 시간)."""
        started = time.monotonic()
        try:
            yield
        finally:
            self.ms[step] = self.ms.get(step, 0) + _elapsed(started)

    def finish(self, trace_id: str, response: Answered | InsufficientEvidence | FallbackExcerpts | None) -> None:
        self.trace_id, self.response, self.answered_at = trace_id, response, datetime.now(KST)
        self.ms["total"] = _elapsed(self.started)

    def event(self) -> dict:
        ended = self.response.result if self.response else None
        shown = {item.doc_id for item in getattr(self.response, SHOWN_IN.get(ended, ""), ())}
        docs = {chunk.doc.doc_id: chunk.doc for chunk in self.evidence}
        return {
            "trace_id": self.trace_id, "answered_at": self.answered_at.isoformat(timespec="milliseconds"),
            "result": RESULTS[ended] if ended else FAILED, "llm": self.llm,
            "embedding": widest((
                *self.embedding_sent,
                *(what for attempt in self.attempts for what in attempt.found.trace.embedding),
            )),
            "docs": [{"doc_id": doc.doc_id, "version_id": str(doc.version_id), "security_level": doc.security_level,
                      "shown": doc.doc_id in shown, "sent": self.sent} for doc in docs.values()],
        }

    def models(self) -> dict[str, int]:
        """답을 정한 찾기에 쓴 모델의 판. 쓰지 않았거나 규칙으로 돌아간 것은 빠짐."""
        found = {"model_ranking_champion": self.attempts[-1].found.ranked_by if self.attempts else None, "model_ranking_shadow": self.shadow_version}
        return {name: version for name, version in found.items() if version is not None}

    def run(self, versions: dict) -> dict:
        """`versions` 는 앱이 아는 판(코드 · 지시문 · 임베딩 · LLM · 자료 · 정책). 사전 판은 찾을 때 쓴 것이고, LLM 은 답변에 부르려 했거나(막혀서
        못 불렀으면 `llm_error` 에 까닭) 질문을 다시 쓴 때만."""
        dictionary = self.attempts[-1].found.trace.dict_version if self.attempts else None
        used = self.llm != "none" or self.rewrite == "llm"
        return {
            "attempts": [attempt.row(i, self.shown if attempt is self.attempts[-1] else ()) for i, attempt in enumerate(self.attempts)],
            "evidence": [chunk.chunk_id for chunk in self.evidence],
            "rewrite": self.rewrite, "sentences": self.sentences, "llm_error": self.llm_error, "ms": self.ms,
            "versions": {"dictionary": name(dictionary), **versions, "llm": versions["llm"] if used else None},
        }


def _elapsed(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
