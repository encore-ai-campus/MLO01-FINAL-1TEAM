"""표에 칸이 새로 생기면 실패: 스트리밍으로 보낼지 정해 apps/rag_stream/activate.sql 의 발행이나 "보내지 않음" 에 적음."""
import asyncio

from test_api_rate_limits import isolated_db

from rag_stream import connector

SQL = (connector.HERE / "activate.sql").read_text(encoding="utf-8")


def test_every_column_is_either_sent_or_withheld():
    async def go():
        async with isolated_db() as db:
            rows = await db.owner.fetch("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ANY($1)",
                                        list(connector.TOPICS))
            return {(row["table_name"], row["column_name"]) for row in rows}

    sent, withheld = connector.published(SQL), connector.withheld(SQL)
    decided = [(table, column) for listed in (sent, withheld) for table, columns in listed.items() for column in columns]
    assert len(decided) == len(set(decided))
    assert asyncio.run(go()) == set(decided)
