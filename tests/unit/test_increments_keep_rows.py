"""증분은 있던 행을 바꾸지 않음: 배포 도구(`migrate_v21.py`)가 있던 표의 행을 앞뒤로 견줘, 하나라도 다르면 묶음을 되돌림(`infra/database/db-cicd.md`).
자료가 있는 서버에서만 걸려 빈 DB 의 계약 시험은 못 봄. 자료를 고치는 SQL 은 `infra/database/proposals/v2.4/<이름>.data.sql` 로 두고 DBA 가 따로 돌림."""
import re
from pathlib import Path

import pytest

INCREMENTS = sorted((Path(__file__).parents[2] / "infra" / "database" / "migrations" / "v2.1").glob("*.sql"))
TABLE = r"(?!ON\b)(?:ONLY\s+)?(?:public\.)?([\w%]+)"  # `REVOKE … TRUNCATE ON` 은 권한
NOTES = re.compile(r"--[^\n]*|\bRAISE\s+\w+\s+'(?:[^']|'')*'", re.I)
# 넣을 때가 아니라 부를 때 도는 글. DO 블록은 바로 돌므로 남김
FUNCTION = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\b.*?\bAS\s+(\$\w*\$).*?\1", re.I | re.S)
# 지운 줄을 그 문장에서 그대로 다시 넣는 옮기기(분기 사이): 부모 표로 보면 같은 행
MOVE = re.compile(r"\bWITH\s+moved\s+AS\s*\(\s*DELETE\s+FROM\b.*?\bRETURNING\s+\*\s*\)\s*INSERT\s+INTO\b.*?\bFROM\s+moved\b", re.I | re.S)
UPDATE = re.compile(rf"\bUPDATE\s+{TABLE}(?:\s+(?:AS\s+)?(?!SET\b)\w+)?\s+SET\b(.*?)(?=\bFROM\b|\bWHERE\b|;|\Z)", re.I | re.S)
ADDED = re.compile(r"\bADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", re.I)
MADE = re.compile(rf"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{TABLE}", re.I)
OTHERS = re.compile(rf"\b(?:INSERT\s+INTO|DELETE\s+FROM|MERGE\s+INTO|TRUNCATE(?:\s+TABLE)?)\s+{TABLE}", re.I)


def changed_tables(sql: str) -> list[str]:
    """함수 밖의 문장이 행을 바꾸는 있던 표. 이 파일이 만든 표와, 이 파일이 더한 칸만 채우는 UPDATE 는 뺌."""
    sql = MOVE.sub("", FUNCTION.sub("", NOTES.sub("", sql)))
    made, added = set(MADE.findall(sql)), set(ADDED.findall(sql))
    found = [table for table, columns in UPDATE.findall(sql) if not (names := set(re.findall(r"(?:^|,)\s*(\w+)\s*=", columns))) or names - added]
    return [table for table in (*found, *OTHERS.findall(sql)) if table not in made]


@pytest.mark.parametrize("path", INCREMENTS, ids=lambda path: path.name[:11])
def test_an_increment_changes_no_row_that_exists(path):
    assert changed_tables(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("sql, tables", [
    ("UPDATE public.document SET title = '';", ["document"]),
    ("UPDATE document AS d SET title = t.x FROM t;", ["document"]),
    ("UPDATE public.document SET (title, doc_type) = (SELECT 'a', 'b');", ["document"]),
    ("INSERT INTO public.review_task (task_type) SELECT 'x';", ["review_task"]),
    ("DO $x$ BEGIN DELETE FROM public.chunk; END; $x$;", ["chunk"]),
    ("DO $x$ BEGIN EXECUTE format('UPDATE public.%I SET a = 1', t); END; $x$;", ["%I"]),
    ("TRUNCATE public.chunk;", ["chunk"]),
    ("ALTER TABLE t ADD COLUMN a INT; UPDATE t SET a = 1, b = 2;", ["t"]),
    ("ALTER TABLE t ADD COLUMN a INT; UPDATE t SET a = 1 WHERE b = 2;", []),
    ("CREATE TABLE IF NOT EXISTS public.t (a INT); INSERT INTO public.t VALUES (1);", []),
    ("CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ UPDATE document SET title = '' $$;", []),
    ("CREATE FUNCTION f() RETURNS void LANGUAGE sql AS $$ SELECT 1 $$; UPDATE document SET title = '';", ["document"]),
    ("GRANT SELECT, INSERT, UPDATE ON public.document TO rag_app; CREATE TRIGGER x BEFORE INSERT OR UPDATE OF title ON document EXECUTE FUNCTION f();", []),
    ("EXECUTE format('WITH moved AS (DELETE FROM public.%I WHERE a < %L RETURNING *) INSERT INTO public.%I (%s) SELECT %s FROM moved', t);", []),
    ("REVOKE UPDATE, DELETE, TRUNCATE ON public.document FROM rag_app;", []),
    ("DO $x$ BEGIN RAISE EXCEPTION 'may not delete from public.document'; END; $x$; -- UPDATE document SET title = ''", []),
])
def test_what_counts_as_a_change(sql, tables):
    assert changed_tables(sql) == tables
