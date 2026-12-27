"""온라인 질의 임베딩의 원격 전송 경계(`PolicyCheckedEmbedder`, 계획 2.4절 계약 6).

`knowledge_engine` 바깥(`rag_api.shared`)에 두어 `test_static.py` 의 LLM 모듈 미import 경계를 유지합니다.
로컬(루프백) 임베딩은 기존대로 바로 호출하고, 비-루프백 원격 임베딩은 `TransferPolicy` 승인이 있을 때만 보냅니다.
"""
import logging

from rag_api.knowledge_engine.ports import Embedder
from rag_api.shared.config import Config
from rag_api.shared.llm_options import origin
from rag_api.shared.llm_policy import REWRITE_FIELDS, ApproveTransfer, InputScope, Transfer
from rag_shared.embed_check import EmbeddingModelMismatch

log = logging.getLogger(__name__)


class EmbeddingTransferBlocked(RuntimeError):
    """비-루프백 원격 임베딩이 TransferPolicy 에 의해 차단됨."""


class ClosedEmbedder:
    """임베딩 서버가 다른 모델의 값을 낼 때 엔진이 받는 것: 부를 때마다 실패해 키워드만으로 찾음(`is_fallback`)."""

    def embed_query(self, text: str) -> list[float]:
        raise EmbeddingModelMismatch


class PolicyCheckedEmbedder:
    """`Config.embed_is_local` 이 False 일 때 `TransferPolicy` 승인을 강제하는 Embedder 래퍼."""

    def __init__(self, inner: Embedder, cfg: Config, *, approve: ApproveTransfer | None):
        self.inner = inner
        self.cfg = cfg
        self._approve = approve
        self.closed: str | None = None  # 저장된 벡터가 이 모델의 것이 아닌 까닭(`stored_model`). 있으면 `ClosedEmbedder` 와 같음
        self._origin = origin(cfg.embed_base_url, env_name="EMBED_BASE_URL") if cfg.vector_channel_enabled else None

    def embed_query(self, text: str, *, pack: str | None = None, trace_id: str | None = None,
                    question_text: str | None = None) -> list[float]:
        """`question_text` 가 있으면 `text` 에 앞 대화가 섞임: 이력까지 승인되면 섞인 글, 아니면 이번 질문만 보냄."""
        if self.closed:
            raise EmbeddingModelMismatch
        if self.cfg.embed_is_local:
            return self.inner.embed_query(text)
        destination = self._origin or origin(self.cfg.embed_base_url, env_name="EMBED_BASE_URL")
        if not pack or self._approve is None:
            raise EmbeddingTransferBlocked("embed_egress_not_approved")
        if question_text:
            # 이력 선언은 재작성(rewrite.py)과 같은 B · 질문+이력: 같은 글이 목적지마다 등급이 달라지지 않게
            history = InputScope("embedding", trace_id or "", pack, ("B",), REWRITE_FIELDS)
            if self._approved(destination, history, text):
                return self.inner.embed_query(text)
            text = question_text
        scope = InputScope("embedding", trace_id or "", pack, ("D",), frozenset({"question"}))
        if not self._approved(destination, scope, text):
            raise EmbeddingTransferBlocked("embed_egress_not_approved")
        if question_text:
            log.info("원격 임베딩에 이력 미승인, 이번 질문만 보냄", extra={"event": "search.embed_history_stripped"})
        return self.inner.embed_query(text)

    def _approved(self, destination: tuple[str, str, int], scope: InputScope, text: str) -> bool:
        transfer = Transfer(destination, "compatible", self.cfg.embed_model, scope, (("user", text),))
        try:
            return self._approve(transfer) is True
        except Exception:
            raise EmbeddingTransferBlocked("embed_egress_approval_error") from None
