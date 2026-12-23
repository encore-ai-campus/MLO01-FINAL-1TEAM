"""현행 판 조건(경계 계약 4.1). 검색·직접 열기 거부 판정·통계·대표 조각·문서 목록·원문 보기가 모두 이 조건으로 현행 판을 고릅니다.

"오늘"은 앱이 요청마다 한국 날짜로 한 번 계산해 넘깁니다(같은 요청의 배지도 같은 값). DB 의 CURRENT_DATE 는 쓰지 않습니다(DB 시간대에 따라 하루 어긋남).
"""
from datetime import UTC, date, datetime, time, timedelta, timezone

from rag_shared.sql import Sql

# 한국은 1988년 이후 서머타임 없음. "오늘"은 서버 시간대와 관계없이 한국 날짜(검색 API 계획 6절)
KST = timezone(timedelta(hours=9))


def today_kst() -> date:
    return datetime.now(KST).date()


def quarter(now: datetime) -> str:
    """접수 기록의 `sync_quarter`: 한국 시각 기준 `YYYY-Qn`(16차 3절 #7)."""
    now = now.astimezone(KST)
    return f"{now.year}-Q{(now.month - 1) // 3 + 1}"


def kst_date_range(start: date, end: date) -> tuple[datetime, datetime]:
    """한국 날짜 `start`·`end`(양끝 포함) → UTC `[시작, 끝)`: 시작일 KST 자정부터 종료일 다음 날 KST 자정 전까지."""
    return (datetime.combine(start, time(), KST).astimezone(UTC),
            datetime.combine(end + timedelta(days=1), time(), KST).astimezone(UTC))


def kst_range_unconvertible(start: date | None, end: date | None) -> str | None:
    """`kst_date_range` 가 UTC 로 바꿀 수 없는 쪽: 시작이 `date.min`(KST 자정의 UTC 가 그 전날)이면 `"start"`,
    끝이 `date.max`(다음 날이 없음)이면 `"end"`, 아니면 `None`. 없는 쪽(`None`)은 보지 않음."""
    if start == date.min:
        return "start"
    if end == date.max:
        return "end"
    return None


def quarter_start(index: int) -> datetime:
    """UTC 분기 시작 시각. `index` 는 `year * 4 + (month - 1) // 3`(신고 파티션 경계와 같은 UTC 분기)."""
    year, quarter = divmod(index, 4)
    return datetime(year, quarter * 3 + 1, 1, tzinfo=UTC)


def current_predicate(today: date, d: str = "d", v: str = "v") -> Sql:
    """문서 `d`·그 현행 버전 `v`: 포인터가 가리키는 active 판이고, 종료일이 없거나 오늘 이후(종료일 당일까지 현행)."""
    return Sql(f"{d}.current_version_id = {v}.version_id AND {v}.version_status = 'active'"
               f" AND ({v}.effective_to IS NULL OR {v}.effective_to >= $?)", (today,))
