"""예전 공유 폴더의 문서를 한꺼번에 옮김(04 ERD v2.5 74줄, 16차 106줄). 부서 · 종류 · 등급은 용어 사전으로 정함(`auto_classify`).

    python -m rag_pipeline.batch_import <맨 위 폴더> --share <이름> --by <사용자 ID>            파일마다 어떻게 될지만 보여 줌
    python -m rag_pipeline.batch_import <맨 위 폴더> --share <이름> --by <사용자 ID> --apply    넣음

- 분명한 문서는 정한 부서에만 게시됨. 애매한 것 · 민감한 것은 직원이 없는 부서(설정 `auto_classify.hold_dept`)에서 검수를 기다림.
- 몇 번을 돌려도 됨. 같은 파일인지는 공유 폴더의 이름과 맨 위부터의 경로로 앎. 바뀐 파일은 그 문서의 새 판이 되고, 사람이 손댄 문서는 게시하지 않음.
- 쓰는 차례와 조심할 것은 `batch_import.md`.
"""
import asyncio
import logging
import sys
import uuid
import unicodedata
from argparse import ArgumentParser, ArgumentTypeError
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg

from rag_pipeline.auto_classify import Classified, Company, Term, classify, looks_top_secret
from rag_pipeline.batch_files import CannotImport, ImportedText, SourceFile, find_files, folder_under, read_file, same_name_twice
from rag_pipeline.batch_report import HELD, MOVED, PUBLISHED, REFUSED, SCANNED, SKIPPED, WAITS, WHY, Line, head, total
from rag_pipeline.config import Config
from rag_pipeline.convert.errors import CHANGED_SINCE_IMPORT, DEPT_OWNER_DIFF
from rag_pipeline.convert.process import Reading
from rag_pipeline.document_lookup import pg_previous
from rag_pipeline.document_pii import staff_of
from rag_pipeline.intake_store import BATCH, PgIntake, Reservation
from rag_pipeline.offboarding.accounts import account_number
from rag_pipeline.publish import AUTO
from rag_pipeline.reservation_locks import LOCK_SESSION, RECONCILE_LOCK, advisory_lock
from rag_pipeline.storage import OriginalStore, StorageError, StorageNotFoundError, VersionRef, build_original_store, check_store, store_error_code
from rag_pipeline.take_in import Arrival, take_in
from rag_pipeline.warning_codes import normalize_warning_codes
from rag_shared import logs
from rag_shared.account_state import usable
from rag_shared.current_version import today_kst
from rag_shared.errors import ApiError
from rag_shared.packs import parse_active_packs_setting
from rag_shared.policy_settings import read_policy
from rag_shared.policy_settings.auto_classify import DEFAULT_AUTO_CLASSIFY, AutoClassifyPolicy
from rag_shared.policy_settings.upload_formats import UploadFormatsPolicy
from rag_shared.processing import read_source
from rag_shared.source_check import security_level, validate_source
from rag_shared.source_header import number_prefix, trial_number, with_header
from rag_shared.text_reading.client import scan_reader

log = logging.getLogger(__name__)
TAKES_BATCH_SQL = "SELECT prosrc LIKE '%batch_import%' FROM pg_proc WHERE oid = 'public.fn_guard_pipeline_intake_link()'::regprocedure"
TERMS_SQL = """
SELECT dept_owner, array_prepend(canonical_term, synonyms) AS words FROM ontology_concept
WHERE status = 'approved' AND is_active AND dept_owner IS NOT NULL AND knowledge_pack IN ('base', $1)
"""
RECEIPT_SQL = """
SELECT i.doc_lineage_key AS doc_id, i.object_uri, i.object_version_id, i.file_hash,
       (SELECT r.result_code FROM pipeline_job_result r WHERE r.intake_id = i.intake_id ORDER BY r.finished_at DESC LIMIT 1) AS result_code
FROM document_intake i WHERE i.intake_id = $1
"""
RESERVED_SQL = "SELECT EXISTS (SELECT FROM pipeline_job WHERE reservation_intake_id = $1)"
STATE_SQL = """
SELECT EXISTS (SELECT FROM pipeline_job WHERE doc_lineage_key = $1) AS is_busy, d.doc_id, d.doc_type, d.security_level, d.dept_owner, d.allowed_depts,
       d.current_version_id IS NOT NULL AS is_published, d.current_version_id = newest.version_id AS is_newest, newest.via IS DISTINCT FROM $2 AS is_touched,
       EXISTS (SELECT FROM document_version v WHERE v.doc_id = $1 AND v.version_status = 'pending_review') AS is_waiting
FROM (SELECT) AS one LEFT JOIN document d ON d.doc_id = $1
LEFT JOIN LATERAL (SELECT v.version_id, i.via FROM document_version v LEFT JOIN document_intake i ON i.intake_id = v.source_intake_id
                   WHERE v.doc_id = $1 ORDER BY v.created_at DESC LIMIT 1) AS newest ON TRUE
"""
BY_ROLE_SQL = f"SELECT role FROM user_account u WHERE u.user_id = $1 AND {usable('u')}"
SAVED_SQL = "SELECT EXISTS (SELECT FROM system_setting WHERE setting_key = 'auto_classify')"
FROM_TEXT = {"DATA:EMPTY_BODY", "DATA:TOO_MANY_CHUNKS", "DATA:EMBED_TOKEN_LIMIT"}  # 같은 글이면 다시 해도 같은 실패. 다른 것은 파일 밖의 까닭일 수 있음


class Skip(Exception):
    """넣을 것이 없음. 까닭은 부른 사람에게 보임."""


@dataclass(frozen=True)
class Rules:
    """이번에 쓰는 회사의 설정과 사전. 도는 동안 바뀌지 않음."""
    policy: AutoClassifyPolicy
    formats: UploadFormatsPolicy
    max_bytes: int
    pack: str
    company: Company
    departments: Mapping[str, bool]


@dataclass(frozen=True)
class Header:
    """머리말에 쓸 값. `fallback` 은 화면에서 받지 않는 칸도 쓸 수 있음(`with_header`)."""
    is_new: bool
    values: dict[str, Any]
    fallback: dict[str, Any]
    warnings: tuple[str, ...] = ()
    accepted_doc_type: str | None = None


@dataclass(frozen=True)
class Earlier:
    """앞서 이 경로로 넣은 것."""
    intake_id: uuid.UUID  # 이번 접수에 쓸 번호
    receipt: Mapping[str, Any] | None  # 마지막 접수


async def load_rules(conn) -> Rules:
    departments = await conn.fetch("SELECT dept_code, default_name, is_active FROM department")
    pack = parse_active_packs_setting(await conn.fetchval("SELECT setting_value::text FROM system_setting WHERE setting_key = 'active_packs'"))
    terms = [Term(row["dept_owner"], tuple(row["words"])) for row in await conn.fetch(TERMS_SQL, pack)]
    active = {row["dept_code"]: row["is_active"] for row in departments}
    pii = await read_policy(conn, "input_pii_policy")
    company = Company(terms, {row["dept_code"]: row["default_name"] for row in departments}, frozenset(code for code, on in active.items() if on), pii, await staff_of(conn))
    policy = await read_policy(conn, "auto_classify")
    if policy.hold_dept not in company.active:
        raise RuntimeError("보류한 문서를 둘 부서(설정 auto_classify.hold_dept)가 없거나 폐지됐습니다")
    return Rules(policy, await read_policy(conn, "upload_formats"), (await read_policy(conn, "request_limits")).upload_max_bytes,
                 pack, company, active)


def receipt_number(share: str, path: str, nth: int) -> uuid.UUID:
    """그 파일의 몇 번째 접수. 정해져 있어 다시 돌려도 앞의 것을 알아보고, 원장에 경로를 남기지 않아도 됨(파일 이름에 사람 이름이 있을 수 있음)."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"batch/{share}/{path}#{nth}")


def _why_review(document: Mapping[str, Any], dept: str | None) -> tuple[str, ...]:
    """새 판을 바로 게시하지 않고 사람이 볼 까닭(판의 경고). 이관해 게시한 그대로이고 다시 분류해도 그 부서면 빔.
    부서를 정하지 못한 것은 검수 사유(`judged.hold`)가 말하므로 넣지 않음."""
    owner, depts = document["dept_owner"], [document["dept_owner"]]
    is_kept = document["is_newest"] and (document["allowed_depts"], document["security_level"]) == (depts, security_level({"allowed_depts": depts}))
    return (() if dept in (None, owner) else (DEPT_OWNER_DIFF,)) + (() if is_kept else (CHANGED_SINCE_IMPORT,))


@dataclass
class Importer:
    pool: Any
    store: OriginalStore
    rules: Rules
    share: str
    by: uuid.UUID
    apply: bool
    timeout_s: float
    reading: Reading | None = None  # 스캔본을 읽는 법
    by_role: str | None = None

    async def line(self, source: SourceFile) -> Line:
        try:
            return await self._one(source)
        except Skip as exc:
            return Line(source.path, SKIPPED, str(exc))
        except CannotImport as exc:
            return Line(source.path, REFUSED, str(exc))
        except (StorageError, TimeoutError) as exc:
            return Line(source.path, REFUSED, store_error_code(exc))
        except ApiError as exc:
            return Line(source.path, REFUSED, " ".join(exc.extra.get("issues", ())) or exc.message)

    async def _one(self, source: SourceFile) -> Line:
        text = await read_file(source, self.rules.formats, self.rules.max_bytes, self.reading)
        earlier = await self._earlier(source.path)
        document = await self._document(earlier.receipt, text) if earlier.receipt else None
        if looks_top_secret(text.paper):
            raise CannotImport("극비로 보임. 등급을 정해 직접 올릴 것")
        judged = classify(text.paper, self.rules.company, self.rules.policy)
        why = _why_review(document, judged.dept) if document else ()
        needs_review = any((judged.hold, why, text.from_picture, not self.rules.policy.publish_clear))
        await self._take(text, earlier, await self._header(text, judged, document, why), needs_review)
        outcome = PUBLISHED if not needs_review else HELD if judged.hold and document is None else WAITS
        reason = " ".join(filter(None, (WHY.get(judged.hold), why and MOVED, text.from_picture and SCANNED, document and "(새 판)")))
        return Line(source.path, outcome, reason, judged, document and document["dept_owner"])

    async def _header(self, text: ImportedText, judged: Classified, document: Mapping[str, Any] | None, why: tuple[str, ...]) -> Header:
        """새 문서는 분류한 값, 있는 문서의 새 판은 그 문서의 지금 값(사람이 정한 부서와 등급이 그대로 감)."""
        marks = {"classification_method": AUTO, "confidence_score": str(judged.confidence), "review_reason": judged.hold}
        today = {"effective_from": today_kst().isoformat()}  # 적재일(경계 계약 4.4)
        if document is None:
            return Header(True, self._new_document(text, judged) | today, marks)
        kept = await pg_previous(self.pool)(document["doc_id"])
        return Header(False, today, {**kept, "security_level": document["security_level"], **marks}, why, document["doc_type"])

    async def _take(self, text: ImportedText, earlier: Earlier, header: Header, needs_review: bool) -> None:
        """업로드와 같은 검사를 지난 것만 접수함. 확인만 하는 때는 검사까지."""
        def written(doc_id: str) -> str:
            return with_header(text.uploaded.text, header.values, doc_id, fallback=header.fallback)[0]
        prefix = None if earlier.receipt else number_prefix(header.values | {"dept_owner": header.values["allowed_depts"][0]})
        doc_id = trial_number(prefix) if prefix else earlier.receipt["doc_id"]
        meta, warnings = self._checked(written(doc_id), header)
        if not self.apply:
            return
        scope = {"security_level": security_level(meta), "allowed_depts": meta["allowed_depts"]}
        await take_in(PgIntake(self.pool), self._put, Arrival(
            doc_id, prefix, header.is_new, str(self.by), f"batch-{uuid.uuid4().hex}",
            Reservation(str(earlier.intake_id), meta["doc_type"], warnings, needs_review, scope, text.uploaded.source_format,
                        stated={"mode": "new" if header.is_new else "new_version"},
                        accepted_role=self.by_role, accepted_doc_type=header.accepted_doc_type),
            {"via": BATCH, "reason": ""}), lambda number: text.uploaded.stored(written(number), rewritten=True))

    async def _earlier(self, path: str) -> Earlier:
        nth, receipt = 1, None
        while row := await self.pool.fetchrow(RECEIPT_SQL, receipt_number(self.share, path, nth)):
            nth, receipt = nth + 1, row
        if await self.pool.fetchval(RESERVED_SQL, receipt_number(self.share, path, nth)):
            raise Skip("앞에서 끊긴 접수를 대조가 확정하는 중입니다. 15분 뒤에 다시 돌립니다")
        return Earlier(receipt_number(self.share, path, nth), receipt)

    async def _document(self, receipt: Mapping[str, Any], text: ImportedText) -> Mapping[str, Any] | None:
        """새 판을 받을 문서. 앞의 접수가 문서가 되지 못했으면 None(같은 번호로 다시 넣음)."""
        state = await self.pool.fetchrow(STATE_SQL, receipt["doc_id"], BATCH)
        if state["is_busy"]:
            raise Skip("앞에서 넣은 것을 처리하는 중")
        exists = state["doc_id"] is not None
        code = "" if exists else receipt["result_code"] or ""
        worth_comparing = exists or code in FROM_TEXT
        if worth_comparing and await self._is_same(receipt, text):
            raise Skip(f"바뀌지 않음{code and f'({code})'}")
        if not exists:
            return None
        if state["is_touched"]:
            raise Skip("사람이 새 판을 올린 문서")
        if state["is_waiting"]:
            raise Skip("앞의 판이 검수를 기다림")
        if not state["is_published"]:
            raise Skip("반려됐거나 내려간 문서")
        return state

    async def _is_same(self, receipt: Mapping[str, Any], text: ImportedText) -> bool:
        try:
            async with asyncio.timeout(self.timeout_s):
                stored = await asyncio.to_thread(self.store.read_version, VersionRef(receipt["object_uri"], receipt["object_version_id"]), receipt["file_hash"])
        except StorageNotFoundError:
            return False
        return text.is_in(stored)

    def _new_document(self, text: ImportedText, judged: Classified) -> dict[str, Any]:
        """보류한 문서는 보류 부서에만 열리고, 머리말의 소관에는 추천을 남김(관리 상세의 `recommended_dept_owner`)."""
        hold = self.rules.policy.hold_dept
        guess = judged.dept if judged.dept in self.rules.company.active else hold
        return {"title": text.paper.title, "doc_type": judged.doc_type, "source_tier": "1", "knowledge_pack": self.rules.pack, "dept_owner": guess,
                "allowed_depts": [guess if judged.hold is None else hold]}  # 등급을 적지 않으면 부서 하나의 등급 B

    def _checked(self, text: str, header: Header) -> tuple[dict[str, Any], list[str]]:
        """업로드와 같은 머리말 검사."""
        meta = read_source(text).meta
        errors, found = validate_source(meta, departments=self.rules.departments, had=header.fallback.get("allowed_depts", ()))
        if errors:
            raise CannotImport(" ".join(errors))
        return meta, normalize_warning_codes([*found, *header.warnings])

    async def _put(self, doc_id: str, data: bytes, reservation) -> VersionRef:
        async with asyncio.timeout(self.timeout_s):
            return await asyncio.to_thread(self.store.put_version, doc_id, reservation, data, reservation.sha256)


async def import_files(importer: Importer, files: Sequence[SourceFile], unread: Sequence[str]) -> AsyncIterator[Line]:
    twice = same_name_twice(files)
    for path in unread:
        yield Line(path, REFUSED, "폴더를 읽지 못했습니다")
    for source in files:
        yield Line(source.path, REFUSED, "같은 이름의 파일이 둘입니다") if source.path in twice else await importer.line(source)


def share_name(value: str) -> str:
    name = unicodedata.normalize("NFC", value).strip()
    if not name or "/" in name:  # 이름과 경로의 경계가 흐려지면 다른 파일이 같은 접수가 됨
        raise ArgumentTypeError("빈 이름이나 / 가 든 이름은 받지 않습니다")
    return name


async def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(description="예전 공유 폴더의 문서를 옮김")
    parser.add_argument("folder", type=Path, help="공유 폴더의 맨 위. 일부만 옮길 때도 맨 위를 적음")
    parser.add_argument("--share", type=share_name, required=True, metavar="<이름>", help="공유 폴더를 가리키는 이름. 같은 폴더는 다음에도 같은 이름으로")
    parser.add_argument("--only", metavar="<하위 폴더>", help="맨 위부터의 경로. 이 폴더만 옮김")
    parser.add_argument("--by", type=account_number, required=True, metavar="<계정 번호>", help="올린 사람으로 남을 활성 계정의 user_id")
    parser.add_argument("--apply", action="store_true", help="실제로 넣음")
    args = parser.parse_args(argv)
    logs.setup("rag_pipeline_batch_import")
    if not args.folder.is_dir():
        print("폴더가 아닙니다", file=sys.stderr)
        return 2
    try:
        files, unread = await asyncio.to_thread(lambda: find_files(args.folder, folder_under(args.folder, args.only)))
    except (CannotImport, OSError) as exc:
        print(f"폴더를 읽지 못함: {exc}", file=sys.stderr)
        return 2
    try:
        cfg = Config.from_env()
        async with asyncpg.create_pool(cfg.database_url, min_size=1, max_size=3, server_settings=LOCK_SESSION) as pool:
            lines = await _import(pool, cfg, args, (files, unread))
    except (RuntimeError, StorageError, ValueError, TimeoutError) as exc:
        print(f"옮기지 못함: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return 1
    print(total(lines, args.apply))
    return 1 if any(line.outcome == REFUSED for line in lines) else 0


async def _import(pool, cfg: Config, args, found: tuple[list[SourceFile], list[str]]) -> list[Line]:
    async with AsyncExitStack() as opened:
        store = opened.enter_context(closing(build_original_store(cfg)))
        conn = await opened.enter_async_context(pool.acquire())
        if not await opened.enter_async_context(advisory_lock(conn, RECONCILE_LOCK, "batch-import")):
            raise RuntimeError("다른 이관이 도는 중입니다")
        if not await conn.fetchval(TAKES_BATCH_SQL):
            raise RuntimeError("이관한 문서를 DB 가 받지 않습니다. 증분 20261231_06 을 먼저 넣습니다")
        role = await conn.fetchval(BY_ROLE_SQL, args.by)
        if role is None:
            raise RuntimeError("--by 는 활성 계정이고 이용 종료일이 지나지 않아야 합니다")
        if args.apply and not await conn.fetchval(SAVED_SQL):
            raise RuntimeError(f"설정 auto_classify 를 저장한 적이 없습니다. 보류한 문서를 둘 부서(hold_dept, 지금은 {DEFAULT_AUTO_CLASSIFY.hold_dept})에 직원이 없는지 보고,"
                               " 늘 보류할 부서(sensitive_depts)와 함께 정책 화면에서 저장한 뒤 다시 돌립니다")
        await check_store(store, timeout_s=cfg.s3_io_timeout_s)
        rules = await load_rules(conn)
        reading = Reading.of(await opened.enter_async_context(scan_reader()), await read_policy(conn, "scan"))
        run = f"batch-{uuid.uuid4().hex}"
        log.info("이관을 시작함", extra={"event": "batch_import.started", "trace_id": run})
        print(head(args.share, args.folder, args.only))
        lines = []
        async for line in import_files(Importer(pool, store, rules, args.share, args.by, args.apply, cfg.s3_io_timeout_s, reading, by_role=role), *found):
            print(line, flush=True)  # 중간에 멈춰도 어디까지 했는지 보이게
            lines.append(line)
        log.info("이관을 마침: %s", dict(Counter(line.outcome for line in lines)), extra={"event": "batch_import.ended", "trace_id": run})
        return lines


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
