"""이관의 확인 표: 파일마다 한 줄을 바로 내고, 수는 끝에."""
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from rag_pipeline.auto_classify import Classified

WHY = {"low_confidence": "부서를 확신하지 못함", "sensitive_dept": "민감한 부서의 문서로 보임", "manual_review": "사람이 보아야 하는 말이나 개인정보가 있음"}
MOVED = "문서의 부서나 등급이 이관할 때와 다름"
SCANNED = "그림에서 읽은 글이라 원본과 견줘야 함"
HELD, WAITS, PUBLISHED, SKIPPED, REFUSED = "보류", "검수 대기", "게시", "건너뜀", "못 넣음"


@dataclass(frozen=True)
class Line:
    path: str
    outcome: str
    reason: str = ""
    judged: Classified | None = None
    owner: str | None = None  # 새 판이면 그 문서의 지금 부서

    def __str__(self) -> str:
        judged = (self.judged.doc_type, self._dept(self.judged.dept or "-"), f"{self.judged.confidence:.2f}") if self.judged else ()
        return " | ".join((" ".join(self.path.split()), self.outcome, *judged, *([self.reason] if self.reason else [])))

    def _dept(self, judged: str) -> str:
        return judged if self.owner in (None, judged) else f"{judged}(문서는 {self.owner})"


def head(share: str, root: Path, only: str | None) -> str:
    """이름이나 맨 위 폴더가 앞의 이관과 다르면 같은 파일을 알아보지 못하므로 먼저 보여 줌."""
    part = f", 그 안의 {only} 만" if only else ""
    return f"공유 폴더 {share}, 맨 위 폴더 {root.absolute()}{part}\n경로 | 결과 | 종류 | 부서 | 신뢰도 | 까닭"


def total(lines: Sequence[Line], apply: bool) -> str:
    counts = Counter(line.outcome for line in lines)
    done = ", ".join(f"{name} {counts[name]}개" for name in (HELD, WAITS, PUBLISHED, SKIPPED, REFUSED))
    return f"{done}. 보류와 검수 대기는 사람이 하나씩 승인해야 열립니다" + ("" if apply else "\n확인만 했습니다. 넣으려면 --apply 를 더합니다")
