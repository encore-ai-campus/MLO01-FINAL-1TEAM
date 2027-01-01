"""코드가 답변 기록에 적는 낱말 · 번호의 모양과 DB 가 받는 것(증분 20261231_07 · 11)이 같은지. 한쪽만 바꾸면 그 답변의 기록이 모두 빠짐."""
import ast
import re
from datetime import datetime
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

from rag_api.contracts.qa import Answered, FallbackExcerpts, InsufficientEvidence
from rag_api.documents.service import CHUNK_ID
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.qa import service
from rag_api.qa.rewrite import RewriteResult
from rag_api.qa.trail import FAILED, NAME_MAX, RESULTS, AnswerTrail, name
from rag_api.qa.versions import app_versions, llm_version
from rag_api.shared.config import Config
from rag_api.shared.embed_egress import SENT
from rag_shared.current_version import KST
from rag_shared.source_check import DOC_ID, DOC_ID_MAX

MIGRATIONS = Path(__file__).parents[2] / "infra/database/migrations/v2.1"
INDEX_PROFILE_SQL = (MIGRATIONS / "20261231_11_index_profile.sql").read_text(encoding="utf-8")
SQL = (MIGRATIONS / "20261231_07_answer_llm_version.sql").read_text(encoding="utf-8") + INDEX_PROFILE_SQL
FLOW = ast.parse(Path(service.__file__).read_text(encoding="utf-8"))


def assigned(target: str) -> set[str]:
    """`service.py` 가 `target` 에 넣는 글자 값."""
    values = [node.value for node in ast.walk(FLOW) if isinstance(node, ast.Assign) and target in map(ast.unparse, node.targets)]
    assert values, target
    return {leaf.value for value in values for leaf in ast.walk(value) if isinstance(leaf, ast.Constant) and isinstance(leaf.value, str)}


def looked() -> set[str]:
    """찾기 `look(...)` 의 첫 인자."""
    return {ast.literal_eval(node.args[0]) for node in ast.walk(FLOW) if isinstance(node, ast.Call) and ast.unparse(node.func) == "look"}


WRITES = {
    "strategy": set(get_args(get_type_hints(RetrievalQuery)["strategy"])),
    "query": looked(),
    "rewrite": {AnswerTrail().rewrite, *get_args(get_type_hints(RewriteResult)["source"])},
    "result": {*RESULTS.values(), FAILED},
    "llm": {AnswerTrail().llm, *assigned("trail.llm")},
    "embedding": set(SENT),
}


@pytest.mark.parametrize("item", WRITES)
def test_the_database_takes_exactly_the_words_the_code_writes(item):
    *_, words = re.findall(rf"fn_setting_is_choice\([a-z_.]+ -> '{item}', ARRAY\[([^\]]+)\]", SQL)  # 나중 증분의 것
    assert set(re.findall("'([^']+)'", words)) == WRITES[item]


def test_every_response_has_a_word_and_every_strategy_is_declared():
    kinds = {kind for model in (Answered, InsufficientEvidence, FallbackExcerpts) for kind in get_args(model.model_fields["result"].annotation)}
    assert set(RESULTS) == kinds and assigned("strategy") <= WRITES["strategy"]


def shapes(before: str, text: str = SQL) -> list[str]:
    """DB 검사에서 `before` 바로 뒤에 적힌 정규식."""
    return re.findall(rf"{re.escape(before)} !?~ '([^']+)'", text)


def test_chunk_and_document_numbers_have_one_shape():
    chunk = f"^{re.sub('[()]', '', CHUNK_ID.pattern)}$"
    doc_id = f"^{DOC_ID.pattern}$"
    assert shapes("chunk_id #>> '{}'") == shapes("->> 'chunk_id'") == [chunk]
    assert shapes("->> 'doc_id'") == [doc_id, doc_id]
    assert shapes("->> 'doc_id'", INDEX_PROFILE_SQL) == [doc_id]
    assert f"length(d.doc ->> 'doc_id') <= {DOC_ID_MAX}" in INDEX_PROFILE_SQL


def test_the_versions_the_code_makes_fit_the_database():
    taken = {key: (null == "true", shape) for key, null, shape in re.findall(r"\('([a-z]+)', (true|false), '([^']+)'\)", SQL)}
    now = datetime(2026, 12, 30, 9, tzinfo=KST)
    names = ["v2.3", "nlpai-lab/KURE-v3", "회사가 고친\u3000모델 " + "x" * 500, " a ", "", " ", None]
    llm_models = ["gpt-4o-mini", "회사가 고친\u3000모델 " + "x" * 500, " a "]
    llms = [
        None,
        *(llm_version(Config(database_url="", llm_base_url="http://127.0.0.1:8000/v1", llm_provider="compatible", llm_model=m)) for m in llm_models),
    ]
    made = {**{key: [value] for key, value in app_versions(Config(database_url="")).items()}, "dictionary": [name(n) for n in names],
            "embedding": [name(n) for n in names], "llm": llms, "data": [now.isoformat(), now.replace(microsecond=1).isoformat(), None]}
    assert set(taken) == set(made) and taken["embedding"][1] == taken["llm"][1] == rf"^\S{{1,{NAME_MAX}}}$"
    for key, values in made.items():
        for value in values:
            assert taken[key][0] if value is None else re.fullmatch(taken[key][1], value), (key, value)
    assert made["dictionary"][3:] == ["a", None, None, None]
