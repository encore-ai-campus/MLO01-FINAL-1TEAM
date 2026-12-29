"""캡처로 묻기: 그림의 확인, 글과 표를 줄로 다듬고 가리고 코드를 찾는 규칙, 경로가 본문보다 먼저 보는 것."""
import asyncio
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import UUID

import httpx
import pytest
from asgi_client import request
from fakes import settings_snapshot
from reading_server import jpeg, png

from rag_api import main
from rag_api.capture.image import JPEG, PIXELS_MAX, PNG, SEGMENTS_MAX, NotAnImage, check_image
from rag_api.capture.words import as_lines, error_codes, shown_lines
from rag_shared import metrics, rate_limits
from rag_shared.auth_context import AuthContext, get_auth_context
from rag_shared.policy_settings import DEFAULTS, parse_setting
from rag_shared.text_reading import BUSY, FAILURES, Cell, ReadFailed, Table, Text

URL = "/api/v1/capture/text"


# --- 그림 ---
@pytest.mark.parametrize("data, kind", [
    (png(), PNG), (png(5000, 5000), PNG), (jpeg(), JPEG), (jpeg(sof=0xC2), JPEG), (jpeg(6000, 4000), JPEG),
    (jpeg(before=b"\xff\xff\xe1\x00\x04ab\xff\xdb\x00\x03x\xff\xc4\x00\x03x"), JPEG)])  # 채움 · 여러 구간 · DHT(크기가 아님)
def test_pictures_we_take(data, kind):
    check_image(data, kind)


@pytest.mark.parametrize("data, kind", [
    (b"", PNG), (b"", JPEG), (b"GIF89a" + b"\0" * 40, PNG), (png(), JPEG), (jpeg(), PNG), (png()[:24], PNG), (png(0, 5), PNG), (png(5, 0), PNG),
    (b"%PDF-1.7" + b"\0" * 40, JPEG), (jpeg(0, 5), JPEG), (jpeg(5, 0), JPEG), (jpeg()[:12], JPEG), (b"\xff\xd8", JPEG),
    (jpeg(sof=0xC4), JPEG),  # 크기가 없음
    (jpeg(before=b"junk"), JPEG), (jpeg(before=b"\xff\xda\x00\x02"), JPEG),  # 크기보다 그림이 먼저
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 40, PNG)])
def test_not_a_picture(data, kind):
    with pytest.raises(NotAnImage, match="그림이 아닙니다"):
        check_image(data, kind)


@pytest.mark.parametrize("make, kind", [(png, PNG), (jpeg, JPEG)])
def test_a_small_file_that_unfolds_too_large(make, kind):
    check_image(make(5000, PIXELS_MAX // 5000), kind)
    with pytest.raises(NotAnImage, match="가로 × 세로"):
        check_image(make(5000, PIXELS_MAX // 5000 + 1), kind)


class Counted(bytes):
    """몇 번 들여다봤는지 셈."""
    looks = 0

    def __getitem__(self, at):
        self.looks += 1
        return bytes.__getitem__(self, at)


@pytest.mark.parametrize("before", [b"\xff" * 5_000_000, b"\xff\xe0\x00\x02" * 1_000_000], ids=["채움", "빈 구간"])
def test_looking_for_the_size_ends(before):
    data = Counted(jpeg(before=before))
    with pytest.raises(NotAnImage):
        check_image(data, JPEG)
    assert 0 < data.looks <= 3 * SEGMENTS_MAX
    check_image(jpeg(before=before[:400]), JPEG)


# --- 글 ---
OFF, MASK = DEFAULTS["input_pii_policy"], parse_setting("input_pii_policy", {"questions": "mask"})


def shown(read, policy=MASK):
    return shown_lines(read, policy, "t")


def test_a_row_of_a_table_is_one_line():
    table = Table((Cell(0, 0, 2, 1, "연락처"), Cell(0, 1, 1, 1, "010-1234-5678"), Cell(1, 1, 1, 1, "ERR-1"), Cell(1, 2, 1, 1, ""), Cell(2, 0, 1, 2, "")))
    assert shown(as_lines([Text("알림"), table, Text("끝")])) == ["알림", "연락처 | ●●●-●●●●-●●●●", "ERR-1", "끝"]
    assert shown(as_lines([Table((Cell(0, 0, 1, 1, "강 대리 연봉"), Cell(0, 1, 1, 1, "4,000만원")))])) == ["강 대리 연봉 | ●●●●●●●"]


def test_numbers_are_hidden_even_across_lines():
    assert shown(["신청자 900101-1234567 님", "계좌번호", "110-123-456789"]) == ["신청자 ●●●●●●-●●●●●●● 님", "계좌번호", "●●●-●●●-●●●●●●"]
    assert shown(["９００１０１－１２３４５６７"]) == ["●●●●●●-●●●●●●●"]
    assert shown(["900101\u200b-1234567"]) == ["●●●●●●-●●●●●●●"]


def test_every_kind_the_setting_knows_is_hidden():
    """막을 종류와 가릴 종류 모두: 뽑은 글은 그대로 질문이 됨."""
    assert shown(["담당 010-1234-5678", "강 대리 연봉 4,000만원"]) == ["담당 ●●●-●●●●-●●●●", "강 대리 연봉 ●●●●●●●"]


def test_by_default_the_lines_stay_as_they_were_read():
    """질문과 같은 값을 따름. 글자를 다듬는 것은 그대로."""
    assert shown(["신청자 900101-1234567 님", " 담당  ０１０－１２３４－５６７８", "강 대리 연봉 4,000만원"], OFF) == ["신청자 900101-1234567 님", "담당 010-1234-5678", "강 대리 연봉 4,000만원"]


def test_the_titles_a_company_added_are_known_here_too():
    lines = ["탁봄 매니저 연봉 4,000만원"]
    assert shown(lines) == lines
    assert shown(lines, parse_setting("input_pii_policy", {"questions": "mask", "person_titles": ["매니저"]})) == ["탁봄 매니저 연봉 ●●●●●●●"]


def test_what_was_read_right_stays_as_it_is():
    lines = ["ㅇ 신청ㆍ승인 10²", "① 취득ㆍ처분 ㎡ ㈜ ½"]
    assert shown(lines) == shown(lines, OFF) == lines


def test_lines_are_tidied_so_they_can_be_asked_again():
    assert shown(["  결재   차단\t알림 ", "", "a\x00b\ud800", "위\n아래", " \u200b "]) == ["결재 차단 알림", "ab", "위", "아래"]
    assert shown([]) == []


@pytest.mark.parametrize("line, codes", [
    ("오류 코드: ERR-403 입니다", ["ERR-403"]), ("코드ERR-403이 나왔습니다.", ["ERR-403"]), ("[ERR-BUDGET-OVER]", ["ERR-BUDGET-OVER"]),
    ("ERR-403, ERR-404", ["ERR-403", "ERR-404"]), ("ERR-403-", ["ERR-403"]), ("ERR- 403", []), ("MYERR-403", []), ("ERR.403", []), ("", [])])
def test_error_codes(line, codes):
    assert [found.code for found in error_codes([line], ["ERR-"])] == codes


def test_a_code_is_told_once_with_its_first_line():
    found = error_codes(["알림", "ERR-1", "ERR-2 ERR-1"], ["ERR-"])
    assert [(f.code, f.line) for f in found] == [("ERR-1", 1), ("ERR-2", 2)]


def test_prefixes_are_the_company_s():
    line = "E1024 Employee HR_7 ERR-403"
    assert [f.code for f in error_codes([line], ["E", "HR_"])] == ["E1024", "HR_7"]
    assert error_codes([line], []) == []
    assert [f.code for f in error_codes(["AB-CD-1"], ["AB-", "AB-CD-"])] == ["AB-CD-1"]


@pytest.mark.parametrize("prefix, line, codes", [
    ("SYS-", "5YS-403 SYS-404 sYS-1", ["5YS-403", "SYS-404"]), ("BIZ_", "8lZ_7", ["8lZ_7"]), ("HR0", "HRO12", ["HRO12"]), ("ERR-", "ERR-0S0B-B8", ["ERR-0S0B-B8"]),
    ("E", "EI024 EO1 E1O", ["EI024", "EO1", "E1O"]), ("E", "EBS EIS-2025 ESG Employee1", []),
    ("S", "51,000원 5-1 S51", ["S51"]), ("SB-", "58-1234 S8-1", ["S8-1"])])
def test_letters_that_are_read_as_each_other(prefix, line, codes):
    """읽은 글은 그대로 두고, 앞글자와 첫 숫자를 찾을 때만 같게 봄. 숫자만 남은 것은 금액 · 날짜일 수 있어 코드가 아님."""
    assert [f.code for f in error_codes([line], [prefix])] == codes


@pytest.mark.parametrize("dash", "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d")
def test_codes_with_another_dash(dash):
    assert [f.code for f in error_codes(shown([f"ERR{dash}403"]), ["ERR-"])] == ["ERR-403"]


def test_full_width_codes_are_found_and_hidden_numbers_are_not_codes():
    assert [f.code for f in error_codes(shown(["ＥＲＲ－４０３"]), ["ERR-"])] == ["ERR-403"]
    assert error_codes(shown(["ERR-900101-1234567"]), ["ERR-"]) == []


# --- 경로 ---
class Reader:
    timeout_s = 0.2

    def __init__(self, error: str | None = None, busy=False, lines=("ERR-403",)):  # 줄마다 글 하나
        self.error, self.busy, self.lines, self.taken, self.images = error, busy, lines, 0, []

    def slot(self):
        return self

    async def __aenter__(self):
        if self.busy:
            raise ReadFailed(BUSY)
        self.taken += 1

    async def __aexit__(self, *exc):
        self.taken -= 1

    async def read(self, image):
        assert self.taken == 1
        self.images.append(image)
        if self.error:
            raise ReadFailed(self.error)
        return [Text(line) for line in self.lines]


def app_for(status="ACTIVE", reader=None, user=1, pii=OFF, **settings):
    async def who():
        if status is None:
            return AuthContext(principal_type="anonymous", active_pack="it_service", snapshot_at=datetime.now(UTC))
        return AuthContext(principal_type="user", user_id=UUID(int=user), status=status, dept_code="FIN", extra_depts=[], role="EMPLOYEE",
                           active_pack="it_service", snapshot_at=datetime.now(UTC))
    app = main.create_app()
    app.dependency_overrides[get_auth_context] = who
    app.state.settings_snapshot = settings_snapshot(capture=DEFAULTS["capture"].model_copy(update=settings), input_pii_policy=pii)
    app.state.text_reader = reader
    return app


def send(app, body=png(), kind="image/png"):
    return request(app, "POST", URL, content=body, headers={"content-type": kind})


def ended() -> dict[str, float]:
    return {s.labels["outcome"]: s.value for family in metrics.CAPTURES.collect() for s in family.samples if s.value}


def test_what_comes_back():
    reader = Reader(lines=["전결 한도 초과", "오류 ERR-403", "문의 900101-1234567"])
    app = app_for(reader=reader)
    for policy, number in ((OFF, "900101-1234567"), (MASK, "●●●●●●-●●●●●●●"), (OFF, "900101-1234567")):  # 떠 있는 앱이 바꾼 설정을 다음 요청부터
        app.state.settings_snapshot.input_pii_policy = policy
        response = send(app, kind="Image/PNG; x=1")
        body = response.json()
        assert (response.status_code, body.pop("trace_id")[:4], response.headers["cache-control"]) == (200, "cap-", "private, no-store")
        assert body == {"lines": ["전결 한도 초과", "오류 ERR-403", f"문의 {number}"], "error_codes": [{"code": "ERR-403", "line": 1}]}
    assert reader.images == [png()] * 3 and reader.taken == 0


def test_codes_are_looked_for_in_the_lines_that_go_out():
    body = send(app_for(reader=Reader(lines=["", "ERR-900101-1234567", "ERR-1"]), pii=MASK)).json()
    assert body["lines"] == ["ERR-●●●●●●-●●●●●●●", "ERR-1"] and body["error_codes"] == [{"code": "ERR-1", "line": 1}]


@pytest.mark.parametrize("app, status, code", [
    (lambda r: app_for(None, r), 401, "UNAUTHENTICATED"), (lambda r: app_for("PENDING", r), 403, "ACCOUNT_PENDING"),
    (lambda r: app_for("REJECTED", r), 403, "ACCOUNT_REJECTED"), (lambda r: app_for(reader=None), 404, "NOT_FOUND"),
    (lambda r: app_for(reader=r, enabled=False), 404, "NOT_FOUND"), (lambda r: app_for(reader=Reader(busy=True)), 503, "SERVICE_UNAVAILABLE")],
    ids=["비로그인", "승인 전", "거절", "주소 없음", "끔", "자리 없음"])
def test_the_answer_comes_before_the_body(app, status, code):
    async def body():
        raise AssertionError("본문을 읽음")
        yield b""

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app(Reader())), base_url="http://test") as client:
            return await client.post(URL, content=body(), headers={"content-type": "image/png"})
    response = asyncio.run(go())
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)


@pytest.mark.parametrize("body, kind", [(b"not a picture", "image/png"), (jpeg(), "image/png"), (png(9000, 9000), "image/png"), (b"", "image/png"),
                                        (png(), "image/webp"), (png(), "multipart/form-data"), (png(), "")])
def test_what_is_not_a_picture_is_refused_and_not_sent_on(body, kind):
    reader = Reader()
    response = send(app_for(reader=reader), body, kind)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "VALIDATION_FAILED")
    assert reader.images == [] and reader.taken == 0


def test_the_size_is_the_company_s():
    picture = png(body=b"x" * 100_000)  # 다른 경로의 본문 상한 64KB 보다 큼
    reader = Reader()
    assert send(app_for(reader=reader, max_bytes=len(picture)), picture).status_code == 200
    assert send(app_for(reader=reader, max_bytes=len(picture) - 1), picture).status_code == 413
    assert len(reader.images) == 1

    async def parts():  # 길이를 알리지 않고 보내도 받는 도중에 끊음
        yield picture[:50_000]
        yield picture[50_000:]
    response = send(app_for(reader=reader, max_bytes=60_000), parts())
    assert (response.status_code, len(reader.images)) == (413, 1)
    other = request(app_for(reader=reader, max_bytes=len(picture)), "POST", "/api/v1/search/documents", content=picture, headers={"content-type": "application/json"})
    assert other.status_code == 413


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failed_reading_is_503_with_a_code_in_log_and_metric_only(failure, caplog):
    before = ended()
    response = send(app_for(reader=Reader(error=failure)))
    assert (response.status_code, response.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE") and failure not in response.text
    [record] = [r for r in caplog.records if getattr(r, "event", None) == "capture.failed"]
    assert record.code == failure and record.duration_ms >= 0
    assert ended() == before | {failure: before.get(failure, 0) + 1}


def test_a_slow_sender_does_not_hold_the_slot():
    async def slowly():
        yield png()[:10]
        await asyncio.sleep(5)
        yield png()[10:]
    reader, before = Reader(), ended()
    assert send(app_for(reader=reader), slowly()).status_code == 503
    assert reader.taken == 0 and reader.images == []
    assert ended()["NOT_RECEIVED"] == before.get("NOT_RECEIVED", 0) + 1


def test_one_person_reads_one_at_a_time():
    """둘째는 본문을 읽기 전에, 한도를 세기 전에 거절. 다른 사람은 됨. 끝나면(실패해도) 풀림."""
    async def run():
        first, second, other = Reader(), Reader(), Reader()
        started, go = asyncio.Event(), asyncio.Event()

        async def wait(image):
            started.set()
            await go.wait()
            raise ReadFailed(BUSY)
        first.read = wait

        async def unread():
            raise AssertionError("본문을 읽음")
            yield b""

        def client(app):
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"content-type": "image/png"})
        async with client(app_for(reader=first)) as one, client(app_for(reader=second)) as same, client(app_for(reader=other, user=2)) as another:
            reading = asyncio.create_task(one.post(URL, content=png()))
            await started.wait()
            with patch.object(rate_limits, "enforce", side_effect=AssertionError("한도를 셈")):
                refused = await same.post(URL, content=unread())
            assert (refused.status_code, refused.json()["error"]["code"], refused.headers["retry-after"]) == (429, "RATE_LIMITED", "1")
            assert (await another.post(URL, content=png())).status_code == 200
            go.set()
            assert (await reading).status_code == 503
            assert (await same.post(URL, content=png())).status_code == 200
            assert (await same.post(URL, content=b"not a picture")).status_code == 422
            assert (await same.post(URL, content=png())).status_code == 200
    before = ended()
    asyncio.run(run())
    assert ended()["ALREADY_READING"] == before.get("ALREADY_READING", 0) + 1


def test_reading_and_wrong_pictures_are_counted():
    before = ended()
    send(app_for(reader=Reader()))
    send(app_for(reader=Reader()), b"not a picture")
    assert {name: count - before.get(name, 0) for name, count in ended().items() if count != before.get(name, 0)} == {"read": 1, "NOT_AN_IMAGE": 1}


@pytest.mark.parametrize("app, available", [
    (lambda: app_for(reader=Reader()), True), (lambda: app_for(reader=None), False), (lambda: app_for(reader=Reader(), enabled=False), False),
    (lambda: app_for(None, Reader()), False), (lambda: app_for("PENDING", Reader()), False)], ids=["됨", "주소 없음", "끔", "비로그인", "승인 전"])
def test_the_screen_is_told_whether_it_may_offer_it(app, available):
    assert request(app(), "GET", "/api/v1/ui/context").json()["capture"] == {"available": available, "max_bytes": 5_242_880}
