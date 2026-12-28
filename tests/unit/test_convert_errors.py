"""경고와 실패의 이름, 경고의 꼴. 접수 화면과 DB 가 이 목록을 봄."""
import ast
from pathlib import Path

import pytest

from rag_pipeline.convert.errors import FAILURES, NOTICE, NOTICES, Notices
from rag_pipeline.convert.scans import NUMBERS

TREES = [ast.parse(path.read_text()) for path in (Path(__file__).parents[2] / "apps/rag_pipeline/convert").glob("*.py") if path.name != "errors.py"]
WARNS = {"add", "drop", "leave", "other_parts", "_object", "_left_out", "_attribute"}


def names(tree):
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.isupper() and ":" not in node.value}


def called(tree, wanted):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in wanted:
            yield from (name for argument in node.args if isinstance(argument, (ast.Constant, ast.IfExp)) for name in names(argument))


def test_every_name_in_the_code_is_in_the_lists():
    left_out = {name for tree in TREES for node in ast.walk(tree) if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "").endswith("LEFT_OUT") for name in names(node)}
    assert {name for tree in TREES for name in called(tree, WARNS)} | left_out | {f"PII_{kind.upper()}" for kind in NUMBERS} == NOTICES
    failures = {f"DATA:CONVERT_{name}" for tree in TREES for name in called(tree, {"ConvertError"})}
    assert failures == FAILURES


@pytest.mark.parametrize("pages, shown", [([7], "p7"), ([3, 5, 6, 7], "p3,p5-7"), (range(1, 301), "p1-300"), ([2, 1], "p1-2")])
def test_pages_in_a_row_are_written_as_a_range(pages, shown):
    notices = Notices()
    for page in pages:
        notices.add("IMAGE", 1, page)
    notices.add("TOC", 3)
    notices.add("RUBY", 0)
    assert notices.codes() == (f"WARN:CONVERT_IMAGE:{len(pages)}:{shown}", "WARN:CONVERT_TOC:3")
    assert all(NOTICE.fullmatch(code) for code in notices.codes())


@pytest.mark.parametrize("code", ["WARN:CONVERT_IMAGE", "WARN:CONVERT_IMAGE:0", "WARN:CONVERT_NOBODY:1", "WARN:CONVERT_IMAGE:1:p3,", "WARN:CONVERT_IMAGE:1:p3 홍길동"])
def test_other_forms_are_not_warnings(code):
    assert not NOTICE.fullmatch(code)
