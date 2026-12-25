"""Database preflight and add-only writes shared by the installer steps."""
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rag_pipeline.graph_sync import GraphSync
from rag_pipeline.pack_model import Pack


class InstallError(ValueError):
    pass


@dataclass(frozen=True)
class Run:
    """설치 한 번이 들고 다니는 것."""
    conn: Any
    pack: Pack
    state: dict  # `pipeline_checkpoint` 에 적는 값
    others: set[str]  # 번호만 같은 회사의 다른 문서(먼저 설치한 팩이 알아낸 것까지). 이리로 가는 연결은 만들지 않음
    missing_terms: frozenset[str]  # 먼저 설치한 팩에서 표기가 겹쳐 건너뛴 용어
    graph_sync: GraphSync


@dataclass(frozen=True)
class Kind:
    """한 종류의 팩을 넣는 법. 단위 하나가 트랜잭션 하나이고 차례는 `units` 가 정함."""
    units: Callable[[Pack], dict[str, Any]]  # 단위의 이름 → 그 단위의 내용
    privileges: Callable[[Pack], Mapping[tuple[str, str], tuple[str, ...]]]
    check: Callable[[Run], Awaitable[set[str]]]  # 쓰기 전에 충돌을 모두 보고, 새로 넣을 단위의 이름을 돌려줌
    texts: Callable[[Pack, Any], list[str]]  # 그 단위의 임베딩 입력 글
    write: Callable[[Run, Any, Sequence], Awaitable[int]]  # (실행, 내용, 글마다의 벡터) → 넣은 줄 수. 트랜잭션 안에서 부름


def column_list(columns):
    return ", ".join(columns)


async def insert_rows(conn, table: str, columns, rows) -> None:
    names = tuple(columns)
    if rows:
        args = [tuple(row[name] for name in names) for row in rows]
        await conn.executemany(
            f"INSERT INTO {table} ({column_list(names)}) VALUES ({column_list(f'${i}' for i in range(1, len(names) + 1))})",
            args,
        )


async def check_permissions(conn, privileges: Mapping[tuple[str, str], tuple[str, ...]]) -> None:
    # Each requested column must exist. Table-wide, inherited and PUBLIC grants
    # are included in has_column_privilege.
    missing = []
    for (table, action), columns in privileges.items():
        absent = await conn.fetch("""
            SELECT name FROM unnest($2::text[]) AS names(name)
            WHERE NOT COALESCE(has_column_privilege(to_regclass('public.' || $1::text), name, $3), false)
        """, table, list(columns), action)
        missing.extend(f"{table}.{r['name']} {action}" for r in absent)
    if missing:
        raise InstallError("v2.3 columns or effective grants missing: " + ", ".join(missing))
