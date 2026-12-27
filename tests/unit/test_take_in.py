"""접수를 마친 뒤 연결이 끊기면, 정말 들어갔는지 보고 답함: 들어간 문서를 실패라고 알려 두 번 올리게 하지 않음."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from rag_pipeline.intake_store import Reservation
from rag_pipeline.storage import VersionRef
from rag_pipeline.take_in import Arrival, take_in


class Intake:
    """접수를 적었지만 세션을 닫다가 끊긴 DB."""

    def __init__(self, is_in) -> None:
        self.is_in = is_in

    @asynccontextmanager
    async def upload_session(self, job_id):
        yield self
        raise OSError("끊김")

    async def reserve(self, job_id, doc_id, **kw):
        return doc_id

    async def prepare_put(self, *args):
        pass

    async def record_intake(self, *args, **kw):
        pass

    async def confirmed(self, job):
        if isinstance(self.is_in, Exception):
            raise self.is_in
        return self.is_in


@pytest.mark.parametrize("is_in", [True, False, OSError("또 끊김")])
def test_a_lost_answer_is_checked(is_in):
    async def put(doc_id, data, reservation):
        return VersionRef(f"store://original/{doc_id}.md", "v1")
    arrival = Arrival("IT-FIN-001", None, True, "u", "adm-1", Reservation("i", "ojt_guide", []), {})
    taking = take_in(Intake(is_in), put, arrival, lambda doc_id: b"x")
    if is_in is True:
        assert asyncio.run(taking).doc_id == "IT-FIN-001"
    else:
        with pytest.raises(OSError, match="^끊김$"):
            asyncio.run(taking)
