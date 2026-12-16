"""MCP 단계 판정(scripts/check_mcp.py)을 합성 JUnit 으로 확인. mcp 패키지 없이 돌아 일반 시험 단계에서 돎."""
from pathlib import Path
import re

import pytest

import check_mcp

ROOT = Path(__file__).resolve().parents[2]
REQUIRED = [name for names in check_mcp.CASES["contract"].values() for name in names]
FILES = ["tests/unit/test_mcp_transport.py", "tests/unit/test_mcp_extra.py"]
MODULE, EXTRA = "tests.unit.test_mcp_transport", "tests.unit.test_mcp_extra"


def junit(tmp_path, cases, **totals):
    """cases: (classname, name, 결과 태그 또는 None). 합계는 cases 로 세고 totals 로 덮어씀."""
    counts = {"tests": len(cases)} | {
        field: sum(outcome == tag for *_, outcome in cases)
        for field, tag in (("errors", "error"), ("failures", "failure"), ("skipped", "skipped"))
    } | totals
    body = "".join(f'<testcase classname="{classname}" name="{name}">{f"<{outcome} />" if outcome else ""}</testcase>'
                   for classname, name, outcome in cases)
    attributes = " ".join(f'{field}="{value}"' for field, value in counts.items())
    report = tmp_path / "pytest.xml"
    report.write_text(f'<testsuites><testsuite name="pytest" {attributes}>{body}</testsuite></testsuites>')
    return report


def passing(*extra):
    return [(MODULE, name, None) for name in REQUIRED] + list(extra)


def test_every_case_of_the_selected_files_counts(tmp_path):
    report = junit(tmp_path, passing((EXTRA, "test_new", None), (f"{EXTRA}.TestGroup", "test_in_class", None)))
    assert check_mcp.verify_results("contract", FILES, report, 0) == (len(REQUIRED), len(REQUIRED) + 2)


@pytest.mark.parametrize("cases, totals, status", [
    (passing()[1:], {}, 0),
    (passing((EXTRA, "test_new", "failure")), {}, 0),
    (passing((EXTRA, "test_new", "skipped")), {}, 0),
    (passing((MODULE, REQUIRED[0], None)), {}, 0),
    (passing(), {"tests": len(REQUIRED) + 1}, 0),
    (passing(), {}, 1),
    (passing(("tests.unit.test_processing", "test_other", None)), {}, 0),
], ids=["required-missing", "other-failed", "other-skipped", "duplicate", "totals", "exit-status", "outside-files"])
def test_verdict_rejects(tmp_path, cases, totals, status):
    with pytest.raises(ValueError):
        check_mcp.verify_results("contract", FILES, junit(tmp_path, cases, **totals), status)


def test_selection_is_never_empty_and_keeps_the_required_files(tmp_path, monkeypatch):
    for mode in check_mcp.CASES:
        assert set(check_mcp.CASES[mode]) <= set(check_mcp.selected_files(mode))
    monkeypatch.setattr(check_mcp, "ROOT", tmp_path)
    with pytest.raises(ValueError):  # pytest 에 빈 목록을 주면 testpaths(시험 전체)를 돌림
        check_mcp.selected_files("contract")
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "tests/unit/test_mcp_other.py").write_text("")
    with pytest.raises(ValueError):
        check_mcp.selected_files("contract")


def test_files_skipped_without_mcp_are_the_ones_the_mcp_step_runs():
    # 다른 이름이면 일반 단계(mcp 없음)는 건너뛰고 MCP 단계는 고르지 않아 어디서도 돌지 않음.
    uses = {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("*.py")
            if re.search(r"importorskip\(\s*['\"]mcp\b", path.read_text(encoding="utf-8"))}
    selected = {file for mode in check_mcp.FILES for file in check_mcp.selected_files(mode)}
    assert uses and uses <= selected, uses - selected
