"""법제처 연결(`LawSource` 구현). 인증키와 주소, 법령 · 행정규칙 API 의 차이는 이 모듈만 앎.

인증키는 주소 뒤 `OC=` 로 나감. 그래서 이 모듈 밖으로 나가는 오류에는 까닭의 이름과 법령 번호만 있고, 원래 예외(주소가 든 객체)는
이어 붙이지 않음. httpx 가 주소를 INFO 로 남기는 줄도 이 연결의 것은 버리고, httpcore 의 기록은 WARNING 부터 남김.
"""
import asyncio
import json
import logging
import os
import time
from datetime import date
from urllib.parse import quote, quote_plus, urlsplit

import httpx

from rag_pipeline.law.convert import LawFormatError, from_law_json, from_rule_xml, law_day, law_number, listed
from rag_pipeline.law.ports import Entry, LawBody, LawSourceError

DEFAULT_LAW_API_BASE_URL = "https://www.law.go.kr/DRF/"
REPEALS = frozenset({"폐지", "일괄폐지", "타법폐지"})  # `폐지제정` 은 새 법
STATES = {"현행": "current", "시행예정": "scheduled", "연혁": "past"}
PAGE = 100
LAST_DAY = "20991231"
NOT_AN_ANSWER = ("NOT_LAW_JSON", "NOT_RULE_XML")  # 멈췄거나 키가 틀리면 HTML 쪽이 옴
NO_RULE = "일치하는 행정규칙이 없습니다"
REQUEST_TIMEOUT_S = 60.0
INTERVAL_S = 1.0  # 법제처를 1초에 한 번만 부름


def _without_key(record: logging.LogRecord) -> bool:
    return "OC=" not in record.getMessage()


def _entry(row: dict) -> Entry:
    return Entry(law_day(row["시행일자"]), law_day(row["공포일자"]), int(law_number(row["법령일련번호"])),
                 STATES[row["현행연혁코드"]], row["제개정구분명"] in REPEALS, (row.get("법령약칭명") or "").strip() or None)


class LawGoKrSource:
    """국가법령정보 공동활용 API."""

    def __init__(self, key: str, base_url: str = DEFAULT_LAW_API_BASE_URL, *, interval_s: float = INTERVAL_S,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not key.strip():
            raise ValueError("LAW_API_OC 가 필요합니다")
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("LAW_API_BASE_URL 은 https 주소여야 합니다")
        self._key, self._base = key.strip(), base_url.rstrip("/") + "/"
        escaped = json.dumps(self._key)[1:-1]
        self._key_forms = {form.encode() for form in (self._key, quote(self._key, safe=""), quote_plus(self._key), escaped)}
        self._interval_s, self._next = interval_s, 0.0
        logging.getLogger("httpx").addFilter(_without_key)
        logging.getLogger("httpcore").setLevel(logging.WARNING)  # DEBUG 는 응답 머리를 남겨, 넘기는 답의 주소에 든 키가 보임
        self._client = httpx.AsyncClient(timeout=30.0, follow_redirects=False, transport=transport)

    @classmethod
    def from_env(cls) -> "LawGoKrSource":
        return cls(os.environ.get("LAW_API_OC", ""), os.environ.get("LAW_API_BASE_URL") or DEFAULT_LAW_API_BASE_URL)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def versions(self, number: str, since: date | None) -> list[Entry]:
        params = {"target": "eflaw", "type": "JSON", "LID": law_number(number), "nw": "1,2,3", "display": str(PAGE)}
        if since:
            params["efYd"] = f"{since:%Y%m%d}~{LAST_DAY}"
        rows, total, page = [], 1, 0
        while len(rows) < total:
            page += 1
            more, total = self._page(await self._get("lawSearch.do", number, {**params, "page": str(page)}), number)
            if not more and len(rows) < total:
                raise LawSourceError("INCOMPLETE_LIST", number)
            rows += more
        if len({row.key for row in rows}) != total:
            raise LawSourceError("INCOMPLETE_LIST", number)
        return rows

    def _page(self, raw: bytes, number: str) -> tuple[list[Entry], int]:
        """한 쪽의 (줄, 전체 수). 목록의 답에는 `…링크` 칸에 인증키가 늘 들어 있어 받자마자 버림."""
        rows = None
        try:
            top = json.loads(raw)["LawSearch"]
            rows = [{k: v for k, v in row.items() if not k.endswith("링크")} for row in listed(top.get("law"))]
            entries, total = [_entry(row) for row in rows], int(top["totalCnt"])
            others = any(law_number(row["법령ID"]).zfill(6) != number for row in rows)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):  # LawFormatError 도 ValueError
            rows = None
        if rows is None:  # except 밖에서 던짐: JSONDecodeError 는 키가 든 답 전체를 들고 있음
            raise LawSourceError("BAD_LIST", number, no_answer=True)
        self._refuse_key(json.dumps(rows, ensure_ascii=False).encode(), number)
        if others:
            raise LawSourceError("OTHER_LAW", number)
        return entries, total

    async def law(self, serial: int, effective: date) -> LawBody:
        params = {"target": "eflaw", "type": "JSON", "MST": str(serial), "efYd": f"{effective:%Y%m%d}"}
        return self._body(await self._get("lawService.do", str(serial), params), "json", str(serial))

    async def rule(self, number: str) -> LawBody | None:
        return await self._rule({"LID": law_number(number)}, number)

    async def rule_version(self, serial: int) -> LawBody | None:
        return await self._rule({"ID": str(serial)}, str(serial))

    async def _rule(self, asked: dict, label: str) -> LawBody | None:
        # XML 로 받음: JSON 은 줄바꿈이 사라짐
        raw = await self._get("lawService.do", label, {"target": "admrul", "type": "XML", **asked})
        return None if NO_RULE.encode() in raw[:500] else self._body(raw, "xml", label)

    def _body(self, raw: bytes, suffix: str, label: str) -> LawBody:
        self._refuse_key(raw, label)
        try:
            return LawBody(raw, suffix, (from_law_json if suffix == "json" else from_rule_xml)(raw))
        except LawFormatError as e:  # 틀린 요청에도 상태 200 과 HTML 쪽이 옴
            raise LawSourceError(str(e), label, no_answer=str(e) in NOT_AN_ANSWER) from None

    def _refuse_key(self, raw: bytes, label: str) -> None:
        if any(form in raw for form in self._key_forms):
            raise LawSourceError("KEY_IN_ANSWER", label)

    async def _get(self, path: str, label: str, params: dict) -> bytes:
        await asyncio.sleep(max(0.0, self._next - time.monotonic()))
        self._next = time.monotonic() + self._interval_s
        response, failure = None, ""
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_S):
                response = await self._client.get(self._base + path, params={"OC": self._key, **params})
        except Exception as e:  # 어떤 예외든 글이나 객체에 주소(키)가 있을 수 있어 종류만 남김
            failure = type(e).__name__
        if response is None:  # except 밖에서 던짐: 안에서 던지면 `__context__` 에 원래 예외가 남음
            raise LawSourceError(failure, label, no_answer=True)
        if response.status_code != 200:
            raise LawSourceError(f"HTTP_{response.status_code}", label, no_answer=True)
        return response.content
