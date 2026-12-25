"""Database preflight and add-only writes shared by the installer steps."""
from collections.abc import Mapping


class InstallError(ValueError):
    pass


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
