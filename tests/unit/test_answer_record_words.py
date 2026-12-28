"""코드가 답변 기록에 적는 낱말과 DB 가 받는 낱말(증분 20261226_04 와 그 함수를 고친 20261231_07 · 11)이 같은지. 한쪽만 늘리면 그 답변의 기록이 모두 빠짐."""
import ast
import re
from pathlib import Path
from typing import get_args, get_type_hints

import pytest

from rag_api.contracts.qa import Answered, FallbackExcerpts, InsufficientEvidence
from rag_api.knowledge_engine.types import RetrievalQuery
from rag_api.qa import service
from rag_api.qa.rewrite import RewriteResult
from rag_api.qa.trail import FAILED, RESULTS, AnswerTrail
from rag_api.shared.embed_egress import SENT

MIGRATIONS = Path(__file__).parents[2] / "infra/database/migrations/v2.1"
SQL = "".join((MIGRATIONS / f"{name}.sql").read_text(encoding="utf-8") for name in ("20261226_04_answer_record", "20261231_07_answer_llm_version", "20261231_11_index_profile"))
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
