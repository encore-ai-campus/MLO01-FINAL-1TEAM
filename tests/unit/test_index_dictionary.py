"""Unit tests for combined_version() 32-char applied_dict_version formatting."""
import hashlib

import pytest

from rag_pipeline.index_dictionary import APPLIED_DICT_VERSION_MAX, combined_version


def _rows(*versions: str) -> list[dict[str, str]]:
    return [{"dict_version": v} for v in versions]


def test_combined_version_preserves_short_sets_and_compacts_overflow_with_fingerprint():
    assert combined_version([]) == ""
    assert combined_version(_rows("v2.3", "v2.1", "v2.3")) == "v2.1,v2.3"

    # 팀 v2.4 DB 시드(v2.1, v2.3) + 팩 4종이 합쳐져 34자가 되는 실제 재현 사례
    versions = ("rv1", "rv2", "v-private", "v-test", "v2.1", "v2.3")
    full = ",".join(sorted(versions))
    assert len(full) == 34 > APPLIED_DICT_VERSION_MAX

    compacted = combined_version(_rows(*versions))
    expected_hash = hashlib.sha256(full.encode("utf-8")).hexdigest()[:8]
    assert len(compacted) <= APPLIED_DICT_VERSION_MAX
    assert compacted == f"+3,v-test,v2.1,v2.3#{expected_hash}"

    # 생략된 앞쪽 판 하나만 바뀌어도 해시가 달라져 태깅 판 추적이 유지됨
    changed = combined_version(_rows("rv1b", *versions[1:]))
    assert len(changed) <= APPLIED_DICT_VERSION_MAX
    assert changed != compacted and changed.startswith("+3,v-test,v2.1,v2.3#")

    # 32자 단일 판과 기존 판이 함께 있어도 32자 안에 들어감
    long_single = combined_version(_rows("v2.1", "v" * 32))
    assert len(long_single) <= APPLIED_DICT_VERSION_MAX
    assert long_single.startswith("+1,") and "#" in long_single

    # 개별 dict_version 자체가 32자를 넘으면 여전히 거부
    with pytest.raises(ValueError, match="applied_dict_version"):
        combined_version(_rows("v" * 33))
