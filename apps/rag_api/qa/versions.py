"""답변 기록에 적는 앱의 판: 코드 · 지시문 · 임베딩 모델 · LLM. 앱이 뜰 때 한 번 셈(바뀌려면 다시 떠야 하는 것뿐)."""
import hashlib
import json
from pathlib import Path

from rag_api.qa.prompt import CITATION_RETRY, CONFLICT_SYSTEM_PROMPT, MULTITURN_SYSTEM_APPENDIX, SYSTEM_PROMPT
from rag_api.qa.trail import name
from rag_api.rules.values import DEFAULT_PATH
from rag_api.shared.config import Config
from rag_shared.version_name import with_fingerprint

APPS = Path(__file__).resolve().parents[2]
PACKAGES = ("rag_api", "rag_shared")
SUFFIXES = frozenset({".py", ".yaml", ".yml", ".json"})


def source_digest(rules_path: str = "", apps: Path = APPS) -> str:
    """앱 소스와 그 안의 규칙 파일, 그리고 지금 쓰는 규칙 파일(`RULES_PATH`)의 내용. 어느 폴더에 설치했는지 · 파일을 읽는 차례 ·
    `__pycache__` · 환경 변수는 들어가지 않아 같은 소스면 어디서 떠도 같음. 실행 중인 앱은 자기 커밋을 알 수 없어 커밋 대신 씀:
    커밋을 찾으려면 그 커밋을 받은 폴더의 `apps` 로 이 함수를 불러 견줌."""
    files = {path.relative_to(apps).as_posix(): path for package in PACKAGES for path in (apps / package).rglob("*")
             if path.suffix in SUFFIXES and path.is_file()}
    digest = hashlib.sha256()
    for label, path in (*sorted(files.items()), ("rules", Path(rules_path or DEFAULT_PATH))):
        content = path.read_bytes()
        digest.update(f"{label}\0{len(content)}\0".encode() + content)
    return digest.hexdigest()[:16]


def llm_version(cfg: Config) -> str | None:
    """같은 모델 이름이라도 접속한 서버나 보내는 옵션이 바뀌면 답이 달라지는데, `code` 에는 환경 변수가 없어 드러나지 않음.
    주소와 옵션의 글은 적지 않고, 열쇠는 해시에도 넣지 않음."""
    if not cfg.llm_url:
        return None
    asked = json.dumps([cfg.llm_url, dict(cfg.llm_request_options)], sort_keys=True)
    label = name(f"{cfg.llm_provider}/{cfg.llm_model}") or ""
    return with_fingerprint(label, hashlib.sha256(asked.encode()).hexdigest()[:16])


def app_versions(cfg: Config) -> dict[str, str | None]:
    prompt = hashlib.sha256(f"{SYSTEM_PROMPT}\0{CONFLICT_SYSTEM_PROMPT}\0{MULTITURN_SYSTEM_APPENDIX}\0{CITATION_RETRY}".encode()).hexdigest()[:16]
    return {"code": source_digest(cfg.rules_path), "prompt": prompt, "embedding": name(cfg.embed_model), "llm": llm_version(cfg)}
