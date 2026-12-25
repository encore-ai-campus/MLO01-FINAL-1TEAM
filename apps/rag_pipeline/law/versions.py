"""받은 목록에 저장된 판을 맞추는 규칙. DB 도 바깥 호출도 없는 순수 함수. 어느 줄을 켤지는 오늘 날짜를 보지 않고,
오늘은 어디서부터 다시 받을지(`refetch_from`)에만 씀.

판 하나의 이름은 `<시행일>-<일련번호>`. 번호가 그대로인데 시행 전에 글이 바뀐 판은 `.2`, `.3` 으로 새로 넣음.
쓰는 판은 모두 켜 두고 끝을 미리 적으므로 시행일이 되면 저절로 바뀜.
"""
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from rag_pipeline.law.ports import Entry

Key = tuple[date, int]  # (시행일, 일련번호)


class LawRejected(Exception):
    """받은 답이 확인에 걸림: 그 법은 아무것도 바꾸지 않음. `code` 는 까닭의 이름."""

    def __init__(self, code: str, what: str) -> None:
        super().__init__(f"{what}: {code}")
        self.code, self.what = code, what


@dataclass(frozen=True)
class Stored:
    law_version_id: UUID
    entry: Entry
    revision: int
    on: bool
    end: date | None
    digest: str  # 글의 SHA-256
    searchable: bool  # 청크가 있음. 지워진 줄은 다시 켜지 않고 새로 넣음


@dataclass(frozen=True)
class Slot:
    """켜 둘 판 하나. `stored` 가 없으면 새로 넣음."""
    entry: Entry
    end: date | None
    stored: Stored | None
    revision: int


def version_name(entry: Entry, revision: int = 1) -> str:
    return f"{entry.effective:%Y%m%d}-{entry.serial}" + (f".{revision}" if revision > 1 else "")


def text_digest(markdown: str) -> str:
    return hashlib.sha256(markdown.encode()).hexdigest()


def timeline(entries: Sequence[Entry], since: date | None) -> list[Entry]:
    """온전한 목록인지 보고, 날짜마다 나중에 공포된 하나만 남겨 시행일 순으로. 폐지는 경계로 남김.
    `since` 가 없으면(처음) 현행 판부터, 현행 판이 없는 폐지된 법은 폐지 전 마지막 판부터."""
    ordered = sorted(entries, key=lambda e: (e.effective, e.promulgated, e.serial))
    current = [e.effective for e in ordered if e.state == "current"]
    started = [e for e in ordered if e.state != "scheduled"]
    repealed = bool(started) and started[-1].repeals  # 폐지됐으면 뒤에 시행 예정인 새 법이 있어도 현행이 없음
    if not ordered:
        raise LawRejected("EMPTY_LIST", "목록")
    if started and not (current or repealed):
        raise LawRejected("INCOMPLETE_LIST", "목록")
    if since is None and current:
        since = min(current)
    elif since is None and repealed:
        since = max((e.effective for e in started if not e.repeals), default=None)
    by_day = {e.effective: e for e in ordered}
    return [e for day, e in by_day.items() if since is None or day >= since]


def refetch_from(line: Sequence[Entry], rows: Sequence[Stored], today: date) -> date | None:
    """본문을 받기 시작할 시행일. 여기부터 뒤는 번호가 그대로여도 글이 달라졌을 수 있음. 받을 것이 없으면 None.
    생긴 판과 사라진 판 가운데 가장 이른 날과, 오늘이나 그 뒤에 시행되는 첫 판의 날 가운데 이른 쪽. 앞날 판은 날마다 다시 받음: 같은 날의
    다른 판에 가려진 판이 미뤄지거나 끼어들면 목록에 남는 번호는 그대로인데 글이 바뀜. 오늘 시행되는 판도 어제 새벽 뒤에 바뀌었을 수 있음."""
    live = [e for e in line if not e.repeals]
    changed = {e.key for e in live} ^ {r.entry.key for r in rows if r.on}
    days = [day for day, _ in changed] + [e.effective for e in live if e.effective >= today]
    return min(days, default=None)


def last_used(rows: Sequence[Stored]) -> list[Stored]:
    """모두 꺼진 법에서 끄기 전에 쓰던 판. 끌 때 끝은 그대로 두므로 저장된 기간을 잇달아 따라감: 앞 판의 기간 안에서 시작하는 줄은 밀려났던
    판이고, 같은 날의 줄은 뒤의 것. 청크가 지워진 줄도 밀려났던 판."""
    line: list[Stored] = []
    for row in sorted((r for r in rows if r.searchable), key=lambda r: (r.entry.effective, r.entry.promulgated, r.entry.serial, r.revision)):
        if line and line[-1].entry.effective == row.entry.effective:
            line[-1] = row
        elif not line or line[-1].end and line[-1].end < row.entry.effective:
            line.append(row)
    return line


def _pick(entry: Entry, rows: Sequence[Stored], digest: str | None) -> tuple[Stored | None, int]:
    same = sorted((r for r in rows if r.entry.key == entry.key), key=lambda r: (r.on, r.revision), reverse=True)
    if digest is None:  # 다시 받지 않은 판: 켜져 있는 줄 그대로
        return same[0], same[0].revision
    for row in same:
        if row.digest == digest and row.searchable:
            return row, row.revision
    return None, 1 + max((r.revision for r in same), default=0)


def settle(line: Sequence[Entry], rows: Sequence[Stored], digests: dict[Key, str], last_end: date | None = None) -> list[Slot]:
    """남은 항목마다 켜 둘 줄 하나와 그 끝(다음 항목의 하루 전). 여기에 없는 줄은 모두 끔. `digests` 는 이번에 받은 글."""
    slots = []
    for entry, after in zip(line, [*line[1:], None]):
        if not entry.repeals:
            end = after.effective - timedelta(days=1) if after else last_end
            slots.append(Slot(entry, end, *_pick(entry, rows, digests.get(entry.key))))
    return slots
