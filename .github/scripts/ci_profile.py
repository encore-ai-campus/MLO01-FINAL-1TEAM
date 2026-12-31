"""Aggregate timings and coverage without printing parameters or skip messages."""
import hashlib
import json
from collections import Counter

import pytest


def skip_kind(reason):
    text = str(reason).lower()
    for key, terms in (
        ("database", ("rag_test_database_url", "postgres", "rag_init_sql")),
        ("storage", ("rustfs", "s3")),
        ("mcp", ("mcp",)),
        ("tokenizer", ("tokenizer",)),
    ):
        if any(term in text for term in terms):
            return key
    return "other"


@pytest.hookimpl(trylast=True)
def pytest_terminal_summary(terminalreporter):
    modules, skips, buckets = Counter(), Counter(), Counter()
    outcomes = []
    for status, reports in terminalreporter.stats.items():
        for report in reports:
            if not hasattr(report, "nodeid"):
                continue
            elapsed = getattr(report, "duration", 0)
            modules[report.nodeid.partition("::")[0]] += elapsed
            if status == "skipped":
                skips[skip_kind(report.longrepr)] += 1
            if status:
                outcomes.append((report.nodeid, status))
            if getattr(report, "when", None) == "call":
                buckets[next((str(n) for n in (.01, .1, 1, 5) if elapsed < n), "5+")] += 1
    summary = {
        "outcomes": hashlib.sha256(json.dumps(sorted(outcomes)).encode()).hexdigest(),
        "skips": dict(skips), "call_seconds_lt": dict(buckets),
        "slow_modules": [(name, round(t, 2)) for name, t in modules.most_common(20)],
    }
    terminalreporter.write_line("CI_PROFILE " + json.dumps(summary, sort_keys=True))
