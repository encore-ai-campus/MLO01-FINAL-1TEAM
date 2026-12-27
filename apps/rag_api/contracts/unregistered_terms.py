"""사전에 없는 용어 목록의 요청과 응답."""
from pydantic import BaseModel, ConfigDict

from rag_shared.request_limits import page_size


class UnregisteredTermsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: page_size("concept_candidate_limit")  # 사전 후보 목록과 같은 회사 설정(request_limits)


class UnregisteredTerm(BaseModel):
    term: str
    documents: int  # 이 말을 용어로 적은 현행 문서의 수. 요청자가 볼 수 있는 것만
    doc_ids: list[str]  # 그 가운데 다섯까지


class UnregisteredTermsResponse(BaseModel):
    terms: list[UnregisteredTerm]  # 문서가 많은 순
    trace_id: str
