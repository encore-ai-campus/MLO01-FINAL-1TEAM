"""온라인 질의 임베딩의 원격 전송 경계(`PolicyCheckedEmbedder`, 계획 2.4절 계약 6).

`knowledge_engine` 바깥(`rag_api.shared`)에 두어 `test_static.py` 의 LLM 모듈 미import 경계를 유지합니다.
로컬(루프백) 임베딩은 기존대로 바로 호출하고, 비-루프백 원격 임베딩은 `TransferPolicy` 승인이 있을 때만 보냅니다.
"""
from rag_api.knowledge_engine.ports import Embedder
from rag_api.shared.config import Config
from rag_api.shared.llm_options import origin
from rag_api.shared.llm_policy import ApproveTransfer, InputScope, Transfer


class EmbeddingTransferBlocked(RuntimeError):
    """비-루프백 원격 임베딩이 TransferPolicy 에 의해 차단됨."""


class PolicyCheckedEmbedder:
    """`Config.embed_is_local` 이 False 일 때 `TransferPolicy` 승인을 강제하는 Embedder 래퍼."""

    def __init__(self, inner: Embedder, cfg: Config, *, approve: ApproveTransfer | None):
        self.inner = inner
        self.cfg = cfg
        self._approve = approve
        self._origin = origin(cfg.embed_base_url, env_name="EMBED_BASE_URL") if cfg.vector_channel_enabled else None

    def embed_query(self, text: str, *, pack: str | None = None, trace_id: str | None = None) -> list[float]:
        if self.cfg.embed_is_local:
            return self.inner.embed_query(text)
        destination = self._origin or origin(self.cfg.embed_base_url, env_name="EMBED_BASE_URL")
        if not pack or self._approve is None:
            raise EmbeddingTransferBlocked("embed_egress_not_approved")
        scope = InputScope("embedding", trace_id or "", pack, ("D",), frozenset({"question"}))
        transfer = Transfer(destination, "compatible", self.cfg.embed_model, scope, (("user", text),))
        try:
            approved = self._approve(transfer) is True
        except Exception:
            raise EmbeddingTransferBlocked("embed_egress_approval_error") from None
        if not approved:
            raise EmbeddingTransferBlocked("embed_egress_not_approved")
        return self.inner.embed_query(text)
