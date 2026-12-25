"""법 하나의 목록과 본문을 받고 확인함. 법령(판 목록이 있음)과 행정규칙(지금 판만 줌)의 차이는 이 모듈까지."""
from bisect import bisect_left
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from rag_pipeline.law.ports import Entry, LawBody, LawSource, LawSourceError
from rag_pipeline.law.store import OldLaw, old_articles, stored_text
from rag_pipeline.law.versions import Key, LawRejected, Slot, Stored, refetch_from, timeline, version_name
from rag_shared.laws import split_articles


@dataclass(frozen=True)
class Law:
    """맞추는 법 하나: 저장된 줄과 옛 번호의 줄."""
    number: str
    is_rule: bool
    doc_code: str
    rows: list[Stored]
    old: Sequence[OldLaw]


@dataclass(frozen=True)
class Received:
    """한 법에서 받은 것. `line` 은 시행일 순의 판(폐지 포함), `bodies` 는 이번에 받은 본문."""
    law: Law
    line: list[Entry]
    bodies: dict[Key, LawBody] = field(default_factory=dict)
    last_end: date | None = None
    ended: bool = False


async def receive(law: Law, source: LawSource, today: date) -> Received:
    """목록을 받아 어느 판을 쓸지 정하고 필요한 본문을 모두 받음. 하나라도 받지 못하면 예외."""
    return await (_receive_rule(law, source, today) if law.is_rule else _receive_law(law, source, today))


async def _entries(source: LawSource, number: str, since: date | None) -> tuple[list[Entry], date | None]:
    """(목록, 어느 시행일부터 볼지). 저장된 판이 있으면 그 첫 시행일부터 물음."""
    entries = await source.versions(number, since)
    if since is None or any(e.state == "current" for e in entries):
        return entries, since
    entries = await source.versions(number, None)  # 폐지됐거나, 저장된 판보다 이른 개정이 끼어들었을 수 있음
    return entries, min([since, *(e.effective for e in entries if e.state != "past")])


async def _receive_law(law: Law, source: LawSource, today: date) -> Received:
    line = timeline(*await _entries(source, law.number, min((r.entry.effective for r in law.rows), default=None)))
    first = refetch_from(line, law.rows, today)
    live = [e for e in line if not e.repeals]
    bodies = {}
    for entry in live[bisect_left(live, first, key=lambda e: e.effective):] if first else ():
        body = await source.law(entry.serial, entry.effective)
        if (body.text.number, body.text.effective) != (law.number, entry.effective):
            raise LawRejected("OTHER_LAW", version_name(entry))
        bodies[entry.key] = body
    return Received(law, line, bodies)


def _kept(rows: Sequence[Stored]) -> list[Stored]:
    """규칙의 쓰는 판들. 모두 꺼져 있으면 회사가 뺐던 법이라 날마다 마지막 것: 규칙은 지난 판을 다시 받을 길이 없음."""
    return [r for r in rows if r.on] or list({r.entry.effective: r for r in rows}.values())


async def _repealed_rule(law: Law, source: LawSource) -> LawBody:
    """"없음"이라는 답이 온 규칙을 마지막 일련번호로 한 번 더 물음. 없어졌다고 확인되지 않으면 장애로 봄."""
    last = max((r.entry for r in _kept(law.rows)), key=lambda e: e.effective, default=None) or max(law.old, key=lambda o: o.effective, default=None)
    body = await source.rule_version(last.serial) if last else None
    if body is None or body.text.in_force:
        raise LawSourceError("NO_SUCH_RULE", law.number)
    return body


def _rule_line(before: Sequence[Stored], now: Entry) -> list[Entry]:
    """저장된 판들 뒤에 지금 판. 끝이 다음 판의 전날보다 앞인 판은 그때 없어졌던 것이라, 그 빈 기간을 폐지처럼 경계로 남김."""
    line = []
    for row, after in zip(before, [*(r.entry for r in before[1:]), now]):
        line.append(row.entry)
        if row.end and (gone := row.end + timedelta(days=1)) < after.effective:
            line.append(Entry(gone, gone, 0, repeals=True))
    return [*line, now]


async def _receive_rule(law: Law, source: LawSource, today: date) -> Received:
    """행정규칙은 목록이 없어 저장된 판 뒤에 지금 판을 이음. 시행 예정과 멈춘 사이의 판은 받을 길이 없음."""
    now = await source.rule(law.number)
    body = now or await _repealed_rule(law, source)
    if body.text.number != law.number:
        raise LawRejected("OTHER_LAW", law.number)
    entry = Entry(body.text.effective, body.text.promulgated, body.text.serial)
    kept = _kept(law.rows)
    line = _rule_line([r for r in kept if r.entry.effective < entry.effective], entry)
    held = next((r for r in kept if r.entry.key == entry.key), None)
    bodies = {} if held else {entry.key: body}
    if now:
        return Received(law, line, bodies)
    if held and held.end:  # 이미 적은 끝은 그대로: 날마다 다시 적으면 하루씩 밀림
        return Received(law, line, bodies, held.end)
    return Received(law, line, bodies, today - timedelta(days=1), True)


# ---- 확인

async def check(conn, got: Received, slots: Sequence[Slot], accept: Collection[str]) -> dict[Key, str]:
    """새로 넣을 판마다 조문이 하나 이상이고 앞 판의 절반 아래로 줄지 않았는지. 견줄 때 읽은 앞 판의 글을 돌려줌(없으면 빈 글).
    저장된 줄과 글이 같은 판은 넣을 때 확인을 지났으므로 보지 않음: `accept` 로 받은 짧은 판이 다시 받을 때마다 걸리지 않게."""
    previous = {}
    for entry in (slot.entry for slot in slots if slot.stored is None):
        count, name = got.bodies[entry.key].text.articles, version_name(entry)
        if not count:
            raise LawRejected("NO_ARTICLE", name)
        before = previous[entry.key] = await _before(conn, got, entry)
        least = await old_articles(conn, got.law.old) if entry is got.line[0] else len(split_articles(before))
        if count * 2 < least and name not in accept:
            raise LawRejected("SHRUNK", f"{got.law.doc_code}@{name}")
    return previous


async def _before(conn, got: Received, entry: Entry) -> str:
    """시행일 순으로 앞 판의 글. 처음이거나 앞이 폐지면 견줄 것이 없음."""
    at = got.line.index(entry)
    if not at:
        return ""
    last = got.line[at - 1]
    if last.key in got.bodies:
        return got.bodies[last.key].text.markdown
    stored = next((r for r in got.law.rows if r.on and r.entry.key == last.key), None)
    return await stored_text(conn, stored) if stored else ""
