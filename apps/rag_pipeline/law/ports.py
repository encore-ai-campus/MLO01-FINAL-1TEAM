"""법령을 주는 곳의 포트 `LawSource` 와 주고받는 자료형. 공급처(법제처)의 이름과 형식은 여기에 없음."""
from dataclasses import dataclass
from datetime import date
from typing import Protocol


class LawSourceError(Exception):
    """받지 못했거나 믿을 수 없는 답. `code` 는 까닭의 이름, `no_answer` 는 공급처가 멈춘 것으로 볼 실패(연결 · 상태 코드 · 답이 아닌 글)."""

    def __init__(self, code: str, number: str, *, no_answer: bool = False) -> None:
        super().__init__(f"{number}: {code}")
        self.code, self.no_answer = code, no_answer


@dataclass(frozen=True)
class LawText:
    number: str  # 법령ID 여섯 자리, 행정규칙ID
    serial: int | None  # 행정규칙만. 법령의 본문에는 일련번호가 없음
    title: str
    source_org: str  # 주는 곳과 소관 부처. 화면에 보일 출처
    effective: date
    promulgated: date
    in_force: bool  # 행정규칙의 `현행여부`. 법령은 목록이 알려 주므로 늘 True
    articles: int
    markdown: str


@dataclass(frozen=True)
class Entry:
    """법령 목록의 한 줄. 판은 (시행일, 일련번호) 짝."""
    effective: date
    promulgated: date
    serial: int
    state: str = "past"
    repeals: bool = False
    alias: str | None = None  # 공식 약칭(`청탁금지법`). 행정규칙에는 없음

    @property
    def key(self) -> tuple[date, int]:
        return self.effective, self.serial


@dataclass(frozen=True)
class LawBody:
    raw: bytes
    suffix: str  # 원본의 형식: json · xml
    text: LawText


class LawSource(Protocol):
    async def versions(self, number: str, since: date | None) -> list[Entry]:
        """법령의 판 목록(폐지 포함). `since` 가 있으면 시행일이 그날부터인 것만. 받은 수가 모자라면 오류."""
        ...

    async def law(self, serial: int, effective: date) -> LawBody: ...

    async def rule(self, number: str) -> LawBody | None:
        """행정규칙의 지금 판. "없음"이라는 답이면 None."""
        ...

    async def rule_version(self, serial: int) -> LawBody | None: ...
