"""긴 숫자 · 공백 · 하이픈처럼 한 글자가 길게 이어진 글에서도 정제 · 가리기 · 머리말 읽기가 글 길이만큼만 걸림(워커 하나를 붙잡지 않게)."""
import signal
import time

import pytest
from masking import mask_kinds
from fakes import SIZES

from rag_shared.chunk_split import merge_sections, split_block
from rag_shared.cleanse import Bars, cleanse, mask_pii, protect_pii
from rag_shared.version_header import parse_source

N = 100_000
SHAPES = {
    "긴 숫자": "연봉 홍길동 과장 " + "1" * N, "쉼표 숫자": "연봉 홍길동 과장 " + "1," * (N // 2), "점 숫자": "연봉 홍길동 과장 " + "1." * (N // 2),
    "소수": "연봉 홍길동 과장 1." + "1" * N, "숫자 뒤 공백": "연봉 홍길동 과장 1" + " " * N + "끝", "단위 뒤 공백": "연봉 홍길동 과장 1만" + " " * N + "끝",
    "이름 뒤 공백": "연봉 홍길동" + " " * N + "끝 1원", "직함 뒤 공백": "연봉 과장" + " " * N + "끝 1원", "탭": "가" + "\t" * N + "끝", "줄바꿈": "가" + "\n" * N + "끝",
    "긴 하이픈": "계좌 " + "-" * N, "숫자와 하이픈": "계좌 " + "1-" * (N // 2), "하이픈 뒤 숫자": "계좌 1-" + "1" * N, "주민번호 앞 공백": "900101" + " " * N + "-",
    "긴 한글": "연봉 " + "가" * N, "이어진 직함": "연봉 " + "과장 " * (N // 3), "연 주석": "<!--" * (N // 4), "문장": "연봉 1원. " * (N // 7)}


@pytest.fixture
def cpu_limit():
    """느리면 끝까지 기다리지 않고 멈춤. 다른 일로 바쁜 기계에서 흔들리지 않게 쓴 CPU 시간으로 잼."""
    def stop(*_):
        raise AssertionError("CPU 3초를 넘음")
    before = signal.signal(signal.SIGVTALRM, stop)
    signal.setitimer(signal.ITIMER_VIRTUAL, 3)
    start = time.process_time()
    yield
    signal.setitimer(signal.ITIMER_VIRTUAL, 0)
    signal.signal(signal.SIGVTALRM, before)
    assert time.process_time() - start < 1


@pytest.mark.parametrize("name", SHAPES)
def test_cleansing_and_masking_grow_with_the_length_only(cpu_limit, name):
    mask_pii(cleanse(SHAPES[name]))


@pytest.mark.parametrize("name", SHAPES)
def test_splitting_grows_with_the_length_only(cpu_limit, name):
    for _, text in merge_sections(SHAPES[name], SIZES):
        split_block(text, SIZES)


@pytest.mark.parametrize("name", ["숫자 뒤 공백", "연 주석", "긴 숫자"])
def test_protecting_a_message_grows_with_the_length_only(cpu_limit, name):
    protect_pii(SHAPES[name][:N // 4], [], Bars())


@pytest.mark.parametrize("value", ["가" + " " * N + "끝", "가" + "\t" * N + "끝", "# " * (N // 2)])
def test_reading_a_header_grows_with_the_length_only(cpu_limit, value):
    parse_source(f"---\ntitle: {value}\n---\n본문")


@pytest.mark.parametrize("text, want", [
    ("연봉 홍길동 과장 ,1000원", "연봉 홍길동 과장 ,[급여]"), ("연봉 홍길동 과장 1.25.3만 원", "연봉 홍길동 과장 [급여]"),
    ("연봉 홍길동 과장 1,000,만원", "연봉 홍길동 과장 [급여]"), ("연봉 홍길동 과장 12 345 억  원", "연봉 홍길동 과장 12 [급여]")])
def test_the_amount_is_the_same_as_before(text, want):
    assert mask_kinds(text, ["salary"])[0] == want


def test_comments_and_trailing_blanks_are_the_same_as_before():
    assert cleanse("가 <!-->나--> 다 <!-- 라 <!-- 마 --> 바 <!-- 사") == "가  다  바 <!-- 사"
    assert cleanse("가  나 \t \n \t\n다\t") == "가  나\n\n다"
    assert parse_source("---\ntitle: 가 # 나 # 다\nsource_org: 라#마  # 바\n---\n본문")[0]["title"] == "가"
    assert parse_source("---\ntitle: 가 # 나 # 다\nsource_org: 라#마  # 바\n---\n본문")[0]["source_org"] == "라#마"
