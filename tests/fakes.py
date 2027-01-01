"""단위·통합 시험이 같이 쓰는 가짜(pytest.ini 의 pythonpath 에 tests 가 있어 `from fakes import …`)."""
import atexit
import functools
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tokenizers import Tokenizer, models, pre_tokenizers

from rag_api.qa.service import QASettings
from rag_api.settings.departments import QADepartments
from rag_shared.chunking import Cut
from rag_shared.llm import LLMFailed, _check_before_sending
from rag_shared.embed_check import load_reference
from rag_shared.policy_settings import DEFAULTS
from rag_shared.policy_settings.index_profile import Chunking
from rag_shared.policy_settings.search_tuning import SearchTuning


def settings_snapshot(**values) -> SimpleNamespace:
    """손으로 만든 설정 스냅샷: 정책 키는 모두 기본값이고 `values` 만 바꿈(정책 키를 더해도 시험을 고치지 않게)."""
    return SimpleNamespace(**{"active_pack": "it_service", "departments": {}, **DEFAULTS, **values})


def records_saved(monkeypatch) -> None:
    """DB 없이 답변 경로만 보는 시험: 답변 기록은 저장된 것으로(저장은 통합 `test_answer_record.py` 가 봄)."""
    monkeypatch.setattr("rag_api.qa.trail_store.save", AsyncMock(return_value=True))


def limited(**values) -> SimpleNamespace:
    """`request_limits` 의 몇 칸만 바꾼 스냅샷."""
    return settings_snapshot(departments={"FIN": "재무"}, request_limits=DEFAULTS["request_limits"].model_copy(update=values))


TUNING = DEFAULTS["search_tuning"]
SIZES = DEFAULTS["index_profile"].chunking


def cut_by(tok, max_tokens: int = 1024, **sizes) -> Cut:
    """쪼개는 한 벌: 규격의 숫자에서 `sizes` 만 바꿈."""
    return Cut(tok, max_tokens, Chunking(**SIZES.model_dump() | sizes))


def tuned(**values) -> SearchTuning:
    """기본값에서 `묶음__칸`(또는 `min_ms`)을 바꾼 검색 조정. 검사하지 않아 회사가 저장하지 못하는 값도 됨."""
    parts: dict[str, dict] = {}
    for path, value in values.items():
        part, _, name = path.partition("__")
        parts.setdefault(part, {})[name] = value
    return TUNING.model_copy(update={part: v[""] if "" in v else getattr(TUNING, part).model_copy(update=v) for part, v in parts.items()})


# `qa.service.answer` 가 요청의 설정에서 받는 값(기본값)
QA_SETTINGS = QASettings(departments={}, qa_departments=QADepartments({}, {}), pii_policy=DEFAULTS["input_pii_policy"],
                         max_question_chars=DEFAULTS["request_limits"].qa_question_max_chars, history=DEFAULTS["qa_history"],
                         review_cycle=DEFAULTS["document_review_cycle"], evidence=DEFAULTS["answer_evidence"], texts=DEFAULTS["answer_texts"],
                         tuning=TUNING)


@functools.cache
def tiny_tokenizer_path() -> str:
    """앱 시작 시험용 작은 `tokenizer.json`(실제 모델 파일 없이 `load_tokenizer` 를 통과). 길이 세기 시험은 실제 판(`kure`)을 씀."""
    d = tempfile.mkdtemp()
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    tok = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    path = Path(d) / "tokenizer.json"
    tok.save(str(path))
    return str(path)


def real_tokenizer_path() -> str:
    """실제 KURE-v3 `tokenizer.json` 의 경로(`EMBED_TOKENIZER_PATH`). 없으면 CI(환경 변수 `CI` 가 1·true·yes, 대소문자 무시. GitHub Actions 는 true)
    에서는 실패, 로컬(그 밖의 값, 예: false·0)에서는 건너뜀 —
    CI 가 경로를 주므로(rag-ci.yml) CI 에서는 실제 판이 필요한 시험이 조용히 건너뛰어지지 않음."""
    import os

    import pytest
    path = os.environ.get("EMBED_TOKENIZER_PATH")
    if not path:
        if os.environ.get("CI", "").strip().lower() in ("1", "true", "yes"):
            pytest.fail("CI 인데 EMBED_TOKENIZER_PATH 가 없음: 실제 토크나이저가 필요한 시험을 건너뛸 수 없음")
        pytest.skip("EMBED_TOKENIZER_PATH 가 없음(토크나이저가 필요한 시험)")
    return path


def tiny_tokenizer_sha256() -> str:
    """`tiny_tokenizer_path()` 파일의 SHA-256. 앱 시작 시험이 `EMBED_TOKENIZER_SHA256` 으로 넘김(기본값은 실제 KURE-v3 판의 값)."""
    return hashlib.sha256(Path(tiny_tokenizer_path()).read_bytes()).hexdigest()


def embed_reference(embed_query, folder) -> str:
    """`embed_query` 의 모델을 약속한 모델로 삼는 기준 파일(`EMBED_REFERENCE_PATH`)."""
    path = Path(folder) / "embed_reference.json"
    path.write_text(json.dumps({"items": [{"text": t, "vector": list(embed_query(t))} for t in load_reference().texts]}), encoding="utf-8")
    return str(path)


SENT_CHUNK = re.compile(r"^- chunk_id: (\S+) \|", re.M)  # 프롬프트에 넘긴 근거의 chunk_id(qa/service.py messages)


class FakeLLM:
    """답변 LLM 대신(실제 LLM 서버에 닿지 않게). 받은 messages 를 calls 에 남김.
    `reply(넘긴 chunk_id 목록)` → LLM 출력 dict(없으면 한 문장이 근거 모두를 인용), `error` 코드면 LLMFailed.
    멀티턴 Rewrite(`scope.purpose == "qa_rewrite"`) 호출은 `rewrite_calls` 에 별도 기록하며 `rewrite_reply`/`rewrite_error` 로 제어합니다.
    `cfg` 는 앱이 `LLMClient(cfg)` 처럼 만들 때 받는 자리."""
    def __init__(self, reply=None, error: str | None = None, cfg=None, *,
                 rewrite_reply=None, rewrite_error: str | None = None,
                 allow_fields: set[str] | frozenset[str] | None = None,
                 allow_rewrite: bool = True):
        self.reply, self.error, self.calls, self.warmed = reply, error, [], 0
        self.cfg = cfg
        self.rewrite_reply, self.rewrite_error = rewrite_reply, rewrite_error
        self.rewrite_calls, self.scopes, self.parse_kwargs = [], [], []
        self._allow_fields, self._allow_rewrite = allow_fields, allow_rewrite

    def policy_allows_field(self, purpose, pack, grades, field_name, *, fields=None) -> bool:
        if purpose == "qa_rewrite":
            return self._allow_rewrite
        if self._allow_fields is not None:
            return field_name in self._allow_fields
        return True

    async def warm_up(self):  # 앱 시작 때 미리 부르기(rag_api.main)
        self.warmed += 1

    async def parse(self, messages, schema, *, scope=None, **kwargs):
        await _check_before_sending(scope)  # 실제 `LLMClient` 처럼 보내기 바로 앞에서
        is_rewrite = (scope is not None and scope.purpose == "qa_rewrite") or schema.__name__ == "RewriteOutput"
        self.scopes.append(scope)
        self.parse_kwargs.append(kwargs)
        if is_rewrite:
            self.rewrite_calls.append(messages)
            err = self.rewrite_error or self.error
            if err:
                raise LLMFailed(err, "LLMFailed")
            if self.rewrite_reply is not None:
                data = self.rewrite_reply(messages) if callable(self.rewrite_reply) else self.rewrite_reply
                return schema.model_validate(data)
            match = re.search(r"<question>\s*(.*?)\s*</question>", messages[1]["content"], re.S)
            return schema.model_validate({"standalone_query": match.group(1) if match else "", "is_followup": False})
        self.calls.append(messages)
        if self.error:
            raise LLMFailed(self.error, "LLMFailed")
        ids = SENT_CHUNK.findall(messages[1]["content"])
        return schema.model_validate(self.reply(ids) if self.reply else
                                     {"status": "answered", "answer": [{"text": "답.", "citations": ids}]})

    async def close(self):
        pass
