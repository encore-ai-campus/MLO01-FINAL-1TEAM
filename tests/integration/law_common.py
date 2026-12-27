"""법령 동기화 시험의 가짜 법제처(`LawSource` 포트)와 도우미. 세상은 날마다의 목록 [(시행일, 공포일, 일련번호, 구분)] 이고,
본문은 그 시행일까지 들어간 개정의 모음: 번호가 그대로여도 앞에 개정이 끼어들면 글이 달라짐."""
from datetime import date

from integration_common import fake_vec
from rag_api.knowledge_engine.pg_backend import law_current
from rag_pipeline.law.ports import Entry, LawBody, LawSourceError, LawText
from rag_pipeline.law.source import REPEALS
from rag_shared.sql import render

REPEAL = "폐지"


def day(text):
    return date.fromisoformat(text)


def body_text(items, until):
    """그 시행일의 글에 들어 있어야 할 개정 표시. 폐지 뒤의 새 법은 처음부터."""
    marks = []
    for effective, _, serial, kind in sorted(items):
        if effective <= until:
            marks = [] if kind in REPEALS else [*marks, f"개정{serial}"]
    return " ".join(marks)


def law_body(number, title, effective, marks, serial=None, *, articles=4, in_force=True):
    texts = [f"제1조(목적) {marks} 을 담은 조문.", *(f"제{n}조(조문{n}) 바뀌지 않는 {n}번째 조문이다. " + "가나다라 " * 60 for n in range(2, articles + 1))]
    markdown = "\n\n".join([f"# {title}", *(f"### 제{n}조 (이름{n})\n{text}" for n, text in enumerate(texts[:articles], 1))]) + "\n"
    return LawBody(f"{number}:{markdown}".encode(), "json", LawText(number, serial, title, "시험부", effective, effective, in_force, articles, markdown))


class World:
    """법 하나(`number`)의 법제처. `fail` 은 {일련번호: 예외나 바꿔치기 함수}."""

    def __init__(self, number, items, today, title="시험법"):
        self.number, self.title = number, title
        self.fail, self.asked, self.alias = {}, [], None
        self.on(today, items)

    def on(self, today, items):
        self.today, self.items = today, items
        return self

    def _state(self, item):
        if item[0] > self.today:
            return "scheduled"
        last = max(i for i in self.items if i[0] <= self.today)
        return "current" if item == last and item[3] not in REPEALS else "past"

    async def versions(self, number, since):
        found = [Entry(day(i[0]), day(i[1]), i[2], self._state(i), i[3] in REPEALS, self.alias) for i in self.items]
        return [e for e in found if since is None or e.effective >= since]

    async def law(self, serial, effective):
        self.asked.append((effective.isoformat(), serial))
        body = law_body(self.number, self.title, effective, body_text(self.items, effective.isoformat()))
        change = self.fail.get(serial)
        if isinstance(change, Exception):
            raise change
        return change(body) if change else body


class RuleWorld:
    """행정규칙 하나. `now` 는 지금 판(시행일, 일련번호), None 이면 "없음"이라는 답."""

    def __init__(self, number, now):
        self.number, self.now, self.repealed, self.still_in_force = number, now, {}, False

    def _body(self, version, in_force=True):
        return law_body(self.number, "시험고시", day(version[0]), f"개정{version[1]}", version[1], in_force=in_force)

    async def rule(self, number):
        return self._body(self.now) if self.now else None

    async def rule_version(self, serial):
        return self._body((self.repealed[serial], serial), in_force=self.still_in_force) if serial in self.repealed else None


class CountingEmbedder:
    def __init__(self):
        self.texts, self.fail = [], False

    def embed_passages(self, texts):
        if self.fail:
            raise LawSourceError("DOWN", "embedding")
        self.texts += texts
        return [fake_vec(t) for t in texts]


class LawGoKr:
    """여러 법의 법제처. `worlds` 는 {번호: World · RuleWorld}. 부른 것을 `calls` 에 적고, `down` 이면 답하지 않음."""

    def __init__(self, *worlds):
        self.worlds, self.calls, self.down = {w.number: w for w in worlds}, [], False

    def _ask(self, kind, number, picked):
        self.calls.append(f"{kind} {number}")
        if self.down:
            raise LawSourceError("ReadTimeout", str(number), no_answer=True)
        return next(iter(picked), None)

    async def versions(self, number, since):
        return await self._ask("versions", number, [w for w in self.worlds.values() if w.number == number]).versions(number, since)

    async def law(self, serial, effective):
        world = self._ask("law", serial, [w for w in self.worlds.values() if serial in [i[2] for i in getattr(w, "items", ())]])
        return await world.law(serial, effective)

    async def rule(self, number):
        return await self._ask("rule", number, [w for w in self.worlds.values() if w.number == number]).rule(number)

    async def rule_version(self, serial):
        rules = [w for w in self.worlds.values() if isinstance(w, RuleWorld)]
        world = self._ask("rule_version", serial, [w for w in rules if serial in w.repealed or w.now and w.now[1] == serial])
        if world and world.now and world.now[1] == serial:
            return await world.rule(world.number)
        return await world.rule_version(serial) if world else None

    async def aclose(self): ...


async def in_force(conn, doc_codes, on):
    """그날 시행 중인 줄(검색과 같은 조건 `law_current`)."""
    where = law_current(day(on))
    sql, args = render("SELECT doc_code, law_version, content_markdown FROM law_reference lr WHERE {where} AND doc_code = ANY({codes}::text[])",
                       where=where, codes=list(doc_codes))
    return await conn.fetch(sql, *args)


async def most_versions_on_a_day(conn, doc_code):
    return await conn.fetchval("""
        SELECT max(n) FROM (SELECT count(r.*) AS n FROM generate_series(date '2026-10-01', date '2030-12-31', interval '1 day') d
            LEFT JOIN law_reference r ON r.doc_code = $1 AND r.status = 'active' AND r.effective_from <= d
                 AND (r.effective_to IS NULL OR r.effective_to >= d) GROUP BY d) counted
    """, doc_code)


async def snapshot(conn):
    return [await conn.fetch(f"SELECT * FROM {table} ORDER BY 1") for table in ("law_reference", "law_chunk", "data_sync_log")]
