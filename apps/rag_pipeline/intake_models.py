"""업로드 접수 예약 · 작업 모델."""
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from rag_pipeline.warning_codes import normalize_warning_codes
from rag_shared.current_version import KST
from rag_shared.policy.document_view import Viewer
from rag_shared.upload_formats import MARKDOWN


@dataclass(frozen=True)
class Reservation:
    intake_id: str
    source_type: str
    warnings: list[str]
    requires_review: bool = False
    accepted_scope: dict[str, Any] | None = None  # 접수 때 확정한 열람 범위 `{security_level, allowed_depts}`. 작업 행에 남아 재시도 · 복구에도 그대로
    source_format: str = MARKDOWN
    uploader_view: Viewer | None = None  # 올린 사람이 이때 볼 수 있던 문서의 범위(한시로 열린 부서도). 부딪치는 규정 때문에 검수로 돌릴지 워커가 봄
    stated: Mapping[str, Any] = field(default_factory=dict)  # 접수할 때 정해 감사에 적을 칸(모드, 빌더의 근거 · 양식 · 수치 확인). 끊긴 접수를 대조가 확정해도 같게 적음. 사유 글은 두지 않음
    accepted_role: str | None = None  # 접수 때 올린 사람의 역할(`user_account.role` 의 값). 게시 직전에 견줌(20261227_06)
    accepted_doc_type: str | None = None  # 새 판이면 접수 때 문서의 종류. 새 문서는 None


@dataclass
class Job:
    job_id: str
    uploader: str | None  # 접수 기록이 없는 작업 결과(abandoned)는 모름 → 모두에게 남의 작업
    doc_id: str
    object_uri: str | None  # 접수 기록의 object_uri: `store://original/{doc_id}.md`(앞서 적은 것은 `s3://<원천 버킷>/…`)
    object_version: str | None  # 원천 버킷의 객체 버전(versionId). 버전 관리를 끈 저장소면 None
    sha256: str | None
    intake_id: str | None = None
    status: str = "accepted"
    doc_version: str | None = None
    version_id: str | None = None
    queue_position: int | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    accepted_at: str = field(default_factory=lambda: datetime.now(KST).isoformat())  # 밖으로 내는 시각은 한국 시간 +09:00(api/common.md 5절)
    finished_at: str | None = None
    trace_id: str | None = None
    requires_review: bool = False
    source_format: str | None = MARKDOWN  # 접수 기록이 없는 작업 결과(abandoned)는 모름
    reject_reason: str | None = None
    replaces_doc_id: str | None = None  # 빌더가 발행한 판이 대신하려던 표준 양식
    version_head: str | None = None  # 판 머리말(반려 사유 열람 판정용, view 응답에는 내지 않음)

    def __post_init__(self) -> None:
        self.warnings = normalize_warning_codes(self.warnings)

    def view(self, viewer: str | None = None) -> dict[str, Any]:
        """약속서 03E 4.1 의 필드. 원천 위치·체크섬·올린 사람·접수 기록 ID·내부 검수 플래그는 내보내지 않음.
        반려 사유는 올린 본인에게만: 남의 작업을 보는 시스템 관리자에게 소속 밖 A급의 사유가 새지 않게."""
        out = asdict(self)
        for k in ("uploader", "object_uri", "object_version", "sha256", "intake_id", "requires_review", "replaces_doc_id", "version_head"):
            del out[k]
        if viewer is None or viewer != self.uploader:
            out["reject_reason"] = None
        return out
