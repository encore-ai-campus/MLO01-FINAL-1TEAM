"""워커의 배경 루프 다섯이 한 함수로 돎: 주기 · 운영 로그가 저마다의 값이고, 실패한 바퀴 다음에도 돎."""
import asyncio
import logging

import pytest

from rag_pipeline import chunk_history, dictionary_watch, document_archive, original_reconcile, periodic, reconcile
from rag_pipeline.storage import StorageTransientError


class Stopped(BaseException):
    pass


@pytest.mark.parametrize("module, cycle, watch, period, event", [
    (reconcile, "reconcile_reservations", lambda: reconcile.watch_reservations("pool", "store", period_s=7.0), 7.0, "ingest.reconcile_cycle_failed"),
    (reconcile, "reconcile_reservations", lambda: reconcile.watch_reservations("pool", "store"), 300.0, "ingest.reconcile_cycle_failed"),
    (chunk_history, "reconcile_noncurrent_chunks", lambda: chunk_history.watch_noncurrent_chunks("pool", period_s=7.0), 7.0, "chunk_history.demote_reconcile_failed"),
    (document_archive, "reconcile_archives", lambda: document_archive.watch_archives("pool", "store", period_s=7.0), 7.0, "archive.json_failed"),
    (original_reconcile, "reconcile_originals", lambda: original_reconcile.watch_originals("pool", "store", period_s=7.0, timeout_s=1.0), 7.0, "original.cycle_failed"),
    (dictionary_watch, "follow_dictionary", lambda: dictionary_watch.watch_dictionary("pool"), 5.0, "dictionary.follow_failed"),
])
def test_every_loop_waits_then_runs_and_survives_a_failure(monkeypatch, caplog, module, cycle, watch, period, event):
    steps = []

    async def sleep(seconds):
        steps.append(seconds)
        if len(steps) == 5:
            raise Stopped

    async def fails_once(*_, **__):
        steps.append("cycle")
        if len(steps) == 2:
            raise StorageTransientError("끊김")
    monkeypatch.setattr(periodic.asyncio, "sleep", sleep)
    monkeypatch.setattr(module, cycle, fails_once)
    with caplog.at_level(logging.WARNING), pytest.raises(Stopped):
        asyncio.run(watch())
    assert steps == [period, "cycle", period, "cycle", period]
    [record] = caplog.records
    assert (record.name, record.event, record.code) == (module.log.name, event, "StorageTransientError") and record.exc_info is None
