"""법령 조회(`GET /api/v1/laws`, `GET /api/v1/laws/{law_id}`)의 입출력."""
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rag_api.contracts.common import Status, calendar_date
from rag_api.contracts.search import SearchQuery
from rag_shared.laws import LAW_ID
from rag_shared.request_limits import page_size

LawId = Annotated[str, Field(pattern=f"^{LAW_ID}$", description="법령은 숫자 여섯 자리(`001872`), 행정규칙은 `ADM-21828`. 개정돼도 바뀌지 않음",
                             examples=["001872", "ADM-21828"])]
FutureKnown = Annotated[bool, Field(description="`false` 면 앞으로 바뀔 판을 알 수 없음: 행정규칙이거나 법령 동기화를 끈 회사. 앞날 기준일이면 "
                                                "시행 전에 바뀌었는지 다시 확인해야 함")]


class LawDateQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    as_of_date: date | None = Field(default=None, description="기준일 `YYYY-MM-DD`. 앞날도 됨. 없으면 오늘(한국 날짜)")

    @field_validator("as_of_date", mode="before")
    @classmethod
    def parse_date(cls, value):
        return calendar_date(value, "as_of_date")


class LawSearchQuery(LawDateQuery):
    q: SearchQuery
    limit: page_size("search_limit")


class LawArticle(BaseModel):
    article: str = Field(description="`제60조` · `제10조의2`. 조문이 없는 행정규칙은 `Ⅱ`, 나눌 수 없으면 `본문`", examples=["제60조"])
    heading: str = Field(description="조문의 제목. 없으면 빈 글", examples=["연차 유급휴가"])
    text: str


class LawHit(LawArticle):
    law_id: LawId
    title: str
    effective_from: date
    effective_to: date | None
    source_url: str


class LawSearchResponse(BaseModel):
    laws: list[LawHit]
    as_of_date: date
    future_known: FutureKnown
    source: str
    status: Status
    trace_id: str


class LawPeriod(BaseModel):
    effective_from: date
    effective_to: date | None
    state: Literal["past", "in_force", "scheduled"] = Field(description="오늘 기준(기준일이 아님)")


class LawResponse(BaseModel):
    law_id: LawId
    title: str
    effective_from: date
    effective_to: date | None
    articles: list[LawArticle]
    versions: list[LawPeriod]
    future_known: FutureKnown
    source: str
    source_url: str
    trace_id: str
