"""평가 결과에 적는 코드 · 규칙 · 자료의 판. eval_retrieval · eval_qa · eval_ragas 가 같이 씁니다.

eval_ragas 는 서비스 의존성이 없는 환경(requirements-eval.txt)에서 돌아서 표준 라이브러리만 씁니다.
"""
import hashlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
KOREAN_TOKENS = 2.1  # 답변 한 번의 실제 입력 5,709(claude-haiku-5-5, 2026-12-11)에 맞춘 한글 한 글자의 토큰. 모델이 다르면 어긋남


def sha256(*paths: Path) -> str:
    h = hashlib.sha256()
    for p in map(Path.resolve, paths):
        h.update(str(p.relative_to(REPO) if p.is_relative_to(REPO) else p.name).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()[:16]


def file_sha256(path: Path) -> str:
    """이름과 관계없이 내용만의 해시(`shasum -a 256` 과 같은 값). 두 결과가 같은 파일을 썼는지 잇는 데 씁니다."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def numbered(path: Path | None, repeat: int | None) -> Path | None:
    """되풀이마다 따로 두는 파일: `off.answers.jsonl` 의 둘째는 `off.answers.r2.jsonl`."""
    return path.with_name(f"{path.stem}.r{repeat}{path.suffix}") if path and repeat else path


def rough_tokens(text: str) -> int:
    """입력 토큰 어림(부르기 전에 크기만 봄). 영문과 숫자는 네 글자에 하나, 한글은 `KOREAN_TOKENS`."""
    plain = sum(c < "\x80" for c in text)
    return round(plain / 4 + (len(text) - plain) * KOREAN_TOKENS)


def code_files() -> list[Path]:
    """이어 돌리기 판단의 코드 판: 앱 전체와 평가 스크립트."""
    return [*sorted((REPO / "apps" / "rag_api").rglob("*.py")),
            *(SCRIPTS / name for name in ("eval_qa.py", "eval_retrieval.py", "eval_model.py", "eval_versions.py"))]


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
