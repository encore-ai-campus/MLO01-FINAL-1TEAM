"""평가 결과에 적는 코드 · 규칙 · 자료의 판. eval_retrieval · eval_qa · eval_ragas 가 같이 씁니다.

eval_ragas 는 서비스 의존성이 없는 환경(requirements-eval.txt)에서 돌아서 표준 라이브러리만 씁니다.
"""
import hashlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"


def sha256(*paths: Path) -> str:
    h = hashlib.sha256()
    for p in map(Path.resolve, paths):
        h.update(str(p.relative_to(REPO) if p.is_relative_to(REPO) else p.name).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()[:16]


def file_sha256(path: Path) -> str:
    """이름과 관계없이 내용만의 해시(`shasum -a 256` 과 같은 값). 두 결과가 같은 파일을 썼는지 잇는 데 씁니다."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def code_files() -> list[Path]:
    """이어 돌리기 판단의 코드 판: 앱 전체와 평가 스크립트."""
    return [*sorted((REPO / "apps" / "rag_api").rglob("*.py")),
            *(SCRIPTS / name for name in ("eval_qa.py", "eval_retrieval.py", "eval_versions.py"))]


def source_versions(rules: Path, data: Path, golden: Path) -> dict[str, str]:
    """검색 · 답변 평가가 돈 코드 · 규칙 · 평가 문항 · 자료의 해시."""
    return {
        "code_sha": sha256(*code_files()),
        "shared_code_sha": sha256(*sorted((REPO / "apps" / "rag_shared").rglob("*.py"))),
        "rules_sha": sha256(rules),
        "golden_sha": sha256(golden),
        "data_sha": sha256(*sorted(path for path in data.iterdir() if path.is_file()
                                  and path.suffix in {".jsonl", ".yaml", ".json"})),
    }
