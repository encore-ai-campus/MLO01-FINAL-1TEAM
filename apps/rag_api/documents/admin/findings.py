"""검수 대기 판에서 걸린 개인정보의 자리(표 `document_pii_finding`)를 화면이 보여 줄 줄로."""
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import Any

from rag_api.contracts.documents_admin import PiiFinding
from rag_shared.version_header import body_of

AROUND = 200  # 아주 긴 줄은 걸린 자리의 앞뒤를 이만큼만: 한 줄에 수천 건이면 줄 전체를 건마다 실을 수 없음
FINDINGS_SQL = "SELECT kind, start_at, end_at, score::float8 AS score FROM document_pii_finding WHERE version_id = $1 ORDER BY start_at, end_at, kind"
# 점수를 두기 전에 찾은 것(null)은 사유를 묻는 쪽으로
HAS_SALARY_SQL = "SELECT EXISTS (SELECT FROM document_pii_finding WHERE version_id = $1 AND kind = 'salary' AND coalesce(score, 1) >= $2::float8::numeric)"


def in_lines(raw: str, rows: Sequence[Mapping[str, Any]]) -> list[PiiFinding]:
    """`rows` 의 자리는 `raw` 의 글자 자리. 줄은 머리말을 뗀 본문에서 1부터, 머리말의 것은 null."""
    if not rows:
        return []
    starts = [0, *(at + 1 for at, letter in enumerate(raw) if letter == "\n")]
    above = bisect_right(starts, len(raw) - len(body_of(raw))) - 1  # 본문 앞의 줄 수
    found = []
    for kind, start, end, score in rows:
        line = bisect_right(starts, start)
        left = max(starts[line - 1], start - AROUND)
        line_end = raw.find("\n", end)
        right = min(line_end if line_end >= 0 else len(raw), end + AROUND)
        found.append(PiiFinding(kind=kind, line=line - above if line > above else None, text=raw[left:right], start=start - left, end=end - left, score=score))
    return found
