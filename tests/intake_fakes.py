"""업로드 접수의 가짜: DB 없이 접수 API 를 시험할 때 `app.state.intake` 에 둠."""
import contextlib
from typing import Any

from rag_pipeline.ingestion import FINAL
from rag_pipeline.intake_store import Job, Reservation, reservation_conflict


class MemoryIntake:
    """메모리의 접수 기록. 운영은 `PgIntake`. `doc_ids` 는 자동 채번이 피할 이미 있는 문서 ID."""

    def __init__(self, doc_ids=()) -> None:
        self.jobs: dict[str, Job] = {}  # 접수 확정된 작업
        self.reserved: dict[str, str] = {}  # job_id → 문서 ID
        self.reservations: dict[str, Reservation] = {}  # job_id → 예약 메타
        self.abandoned: dict[str, tuple[str, str]] = {}  # job_id → (문서 ID, 결과 코드)
        self.doc_ids = set(doc_ids)
        self.denied: list[dict[str, Any]] = []  # acl_denied 감사 detail

    @contextlib.asynccontextmanager
    async def upload_session(self, job_id: str):
        yield self

    async def prepare_put(self, job_id: str, sha256: str, size: int) -> None:
        pass

    async def confirmed(self, job: Job) -> bool:
        return self.jobs.get(job.job_id) == job

    async def reserve(self, job_id: str, doc_id: str, *, uploader: str, new_doc: bool, trace_id: str,
                      assign: str | None = None, reservation: Reservation | None = None) -> str:
        if assign:
            used = [*self.doc_ids, *self.reserved.values(), *(j.doc_id for j in self.jobs.values()),
                    *(d for d, _ in self.abandoned.values())]
            doc_id = f"{assign}{max((int(k[len(assign):]) for k in used if k.startswith(assign) and k[len(assign):].isascii() and k[len(assign):].isdigit()), default=0) + 1:03d}"
        if new_doc and (doc_id in self.reserved.values() or any(j.doc_id == doc_id and j.status not in FINAL for j in self.jobs.values())):
            raise reservation_conflict()
        self.reserved[job_id] = doc_id
        if reservation is not None:
            self.reservations[job_id] = reservation
        return doc_id

    async def abandon(self, job_id: str, doc_id: str, code: str, trace_id: str) -> None:
        self.abandoned[job_id] = (self.reserved.pop(job_id), code)

    async def record_intake(self, job: Job, *, source_type: str, detail: dict[str, Any], ip: str | None) -> None:
        del self.reserved[job.job_id]
        self.jobs[job.job_id] = job

    async def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    async def reject_reason(self, job: Job) -> str | None:
        return job.reject_reason if job.status == "rejected" else None

    async def acl_denied(self, actor, detail: dict[str, Any], ip: str | None, trace_id: str) -> None:
        self.denied.append(detail)
