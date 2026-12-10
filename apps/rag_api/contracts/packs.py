"""업무 팩 조회 응답."""
from pydantic import BaseModel


class PackListResponse(BaseModel):
    active_pack: str
    available_packs: list[str]
    trace_id: str
