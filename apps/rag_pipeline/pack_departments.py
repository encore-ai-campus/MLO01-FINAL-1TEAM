"""부서 코드가 다른 회사: 설치할 때 받은 대응표(`{"ENG": "DEV"}`)를 문서와 용어의 소관 부서 · 열람 부서에 함께 적용.

파일의 해시를 모두 확인한 뒤에 적용함. 부서는 내용 해시에 들어가므로 해시와 판 ID 를 다시 계산하고, 임베딩 입력에는 없어 벡터는 그대로 씀.
"""
import json
import uuid
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from rag_pipeline.pack_checkpoint import CHECKPOINT_PREFIX
from rag_pipeline.pack_database import InstallError
from rag_pipeline.pack_model import Pack, PackDocument
from rag_shared.source_check import DEPT_CODE_MAX, WHOLE
from rag_shared.version_header import content_hash, version_id


def _is_code(value: Any) -> bool:
    if not isinstance(value, str) or value in WHOLE:
        return False
    return value == value.strip() and 0 < len(value) <= DEPT_CODE_MAX


def parse_map(raw: str) -> dict[str, str]:
    try:
        found = json.loads(raw) if raw else {}
    except ValueError:
        found = None
    if not isinstance(found, dict) or not all(_is_code(code) for pair in found.items() for code in pair):
        raise InstallError('RAG_PACK_DEPT_MAP must be a JSON object of department codes, for example {"ENG": "DEV"}')
    return found


def _mapped(row: Mapping[str, Any], codes: Mapping[str, str]) -> dict[str, Any]:
    return {**row, "dept_owner": codes.get(row["dept_owner"], row["dept_owner"]),
            "allowed_depts": list(dict.fromkeys(codes.get(d, d) for d in row["allowed_depts"]))}


def _document(doc: PackDocument, codes: Mapping[str, str]) -> PackDocument:
    meta = _mapped(doc.meta, codes)
    digest = content_hash(meta, doc.body)
    return replace(doc, meta=meta, content_hash=digest, version_id=uuid.UUID(version_id(doc.doc_id, doc.doc_version, digest)))


def map_departments(pack: Pack, codes: Mapping[str, str]) -> Pack:
    return replace(pack, dept_map=dict(codes), docs=tuple(_document(doc, codes) for doc in pack.docs),
                   concepts=tuple(_mapped(concept, codes) for concept in pack.concepts))


async def check_same_map(conn, pack: Pack) -> None:
    """앞서 넣은 것(이 팩의 끊긴 설치도)과 다른 대응표면 멈춤: 한 회사의 부서가 문서마다 다른 코드로 적히지 않게."""
    for row in await conn.fetch(f"SELECT metadata_json->'dept_map' AS codes FROM pipeline_checkpoint"
                                f" WHERE pipeline_name LIKE '{CHECKPOINT_PREFIX}%' AND metadata_json ? 'dept_map'"):
        if (used := json.loads(row["codes"])) != pack.dept_map:
            raise InstallError(f"an earlier install used another department map: {json.dumps(used, ensure_ascii=False)}")
