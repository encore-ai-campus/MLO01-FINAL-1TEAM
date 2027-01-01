"""예전 공유 폴더의 문서를 옮기는 명령을 실제 계정 · 저장소로 끝까지: 확인 → 접수 → 워커 → 관리 화면, 그리고 다시 돌리기."""
import json
import os
import unicodedata
from pathlib import Path

import pytest
from convert_files import docx, p, pdf
from fakes import real_tokenizer_path
from formats_common import FORM, check_number
from job_logs import job_logs
from reading_server import reading_server
from test_api_documents_admin import ADMIN_UID, _ctx
from test_api_rate_limits import FIN
from test_document_workflow_e2e import DESIGNATED_UID
from test_original_reconcile import UNDO, _run
from test_pipeline_worker import CountingEmbedder

from rag_pipeline import batch_import, worker
from rag_pipeline.intake_store import PgIntake
from rag_pipeline.reconcile import reconcile_reservations
from rag_pipeline.storage import StorageTransientError
from rag_shared.current_version import today_kst
from rag_shared.embed_tokens import load_tokenizer
from rag_shared.policy_settings import DEFAULTS

__all__ = ["job_logs"]
CLEAR = "# 배포 절차와 코드 리뷰\n\n## 제1조 (목적)\n배포 절차를 정한다.\n"  # 개발 용어 둘이 제목에
UNSURE = "# 사내 안내\n\n안내 글이다.\n"
SUPPLIES = "# 비품과 청사 관리\n\n## 제1조 (목적)\n비품을 정한다.\n"
SENSITIVE = "# 연차 규정\n\n## 제1조 (목적)\n연차를 정한다.\n"
SHOWN = "SELECT d.*, v.version_status, v.raw_markdown, v.uploaded_by, v.effective_from FROM document d JOIN document_version v USING (doc_id) ORDER BY v.created_at, d.doc_id"


class Batch:
    def __init__(self, company, folder: Path, capsys) -> None:
        self.c, self.folder, self.capsys = company, folder, capsys
        self.c.s.contexts["eng"] = _ctx(FIN, "DEPT_MANAGER", "ENG")

    @property
    def owner(self):
        return self.c.owner

    def put(self, path: str, text: str | bytes) -> Path:
        file = self.folder / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text if isinstance(text, bytes) else text.encode())
        return file

    async def command(self, *args: str, by=ADMIN_UID, share="자료실") -> tuple[int, str, str]:
        self.capsys.readouterr()
        code = await batch_import.main([str(self.folder), "--share", share, "--by", str(by), *args])
        out, err = self.capsys.readouterr()
        return code, "\n".join(line for line in out.splitlines() if not line.startswith("{")), err

    async def apply(self, *args: str, run=True, **kw) -> dict[str, list[str]]:
        """경로 → 결과와 그 뒤의 칸."""
        code, out, err = await self.command("--apply", *args, **kw)
        assert err == "", err
        if run:
            await self.c.work()
        rows = [line.split(" | ") for line in out.splitlines()[2:] if " | " in line]
        assert code == int(any(row[1] == "못 넣음" for row in rows)), out
        return {row[0]: row[1:] for row in rows}

    async def documents(self) -> list:
        return await self.owner.fetch(SHOWN)

    async def audits(self) -> list:
        rows = await self.owner.fetch("SELECT actor_user_id, detail_json::text AS d FROM auth_audit_log WHERE action = 'doc_upload' ORDER BY created_at")
        return [(r["actor_user_id"], json.loads(r["d"])) for r in rows]

    async def setting(self, **changes) -> None:
        value = {"min_confidence": 0.6, "sensitive_depts": ["HR", "FIN"], "sensitive_share": 0.2, "publish_clear": True, "hold_dept": "COMMON", "hold_words": [],
                 "rule_title_words": ["규정"], "form_title_words": ["양식"]} | changes
        await self.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('auto_classify', $1::jsonb)"
                                 " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(value))


@pytest.fixture(scope="module")
def tokenizer():
    return load_tokenizer(real_tokenizer_path())


@pytest.fixture(params=["folder", "s3"])
def batch(request, tokenizer, tmp_path, capsys, monkeypatch, job_logs):
    def run(fn):
        async def go(c):
            await c.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('active_packs', '{\"active_pack\": \"it_service\", \"active_packs\": [\"base\", \"it_service\"]}')"
                                  " ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value")
            await c.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('auto_classify', $1::jsonb)", DEFAULTS["auto_classify"].model_dump_json())
            await c.owner.execute("DELETE FROM ontology_concept")
            await c.owner.executemany("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, dept_owner, description) VALUES ($1, $2, $3, $4, '시험')",
                                      [("T-1", "배포", ["릴리스"], "ENG"), ("T-2", "코드 리뷰", [], "ENG"), ("T-3", "연차", [], "HR"), ("T-4", "회의", [], "COMMON"),
                                       ("T-5", "비품", [], "OPS"), ("T-6", "청사 관리", [], "OPS")])
            monkeypatch.setenv("DATABASE_URL", c.s.pipe_pool._connect_args[0])
            if c.root:
                monkeypatch.setenv("ORIGINAL_STORE", c.store.storage.url)
            else:
                monkeypatch.setenv("RAW_BUCKET", c.s.raw)
                monkeypatch.setenv("S3_ENDPOINT_URL", c.s.s3.meta.endpoint_url)
            folder = tmp_path / "예전 문서"
            folder.mkdir()
            await fn(Batch(c, folder, capsys))
        _run(go, tokenizer, tmp_path / "original" if request.param == "folder" else None)
    return run


in_folder = pytest.mark.parametrize("batch", ["folder"], indirect=True)


def test_looking_writes_nothing_and_says_what_waits_first(batch):
    async def go(b):
        b.put("개발/배포.md", CLEAR)
        b.put("안내.md", UNSURE)
        before = await b.owner.fetchval("SELECT count(*) FROM auth_audit_log")
        code, out, _ = await b.command()
        first, _, *rows, counts, last = out.splitlines()
        assert code == 0 and first == f"공유 폴더 자료실, 맨 위 폴더 {b.folder}" and counts.startswith("보류 1개, 검수 대기 0개, 게시 1개, 건너뜀 0개, 못 넣음 0개") and "--apply" in last
        assert rows == ["개발/배포.md | 게시 | official_policy | ENG | 0.75", "안내.md | 보류 | ojt_guide | - | 0.00 | 부서를 확신하지 못함"]
        assert await b.c.receipts() == 0 and await b.owner.fetchval("SELECT count(*) FROM pipeline_job") == 0
        assert await b.owner.fetchval("SELECT count(*) FROM auth_audit_log") == before and list(b.c.store.live()) == []
    batch(go)


def test_a_clear_document_opens_to_its_department_and_the_rest_waits_out_of_sight(batch):
    async def go(b):
        b.put("홍길동/배포.md", CLEAR)
        b.put("홍길동/연차.md", SENSITIVE)
        b.put("극비.md", "# 인수 안내\n\n이 글은 극비이다.\n")
        got = await b.apply()
        assert [got[name][0] for name in ("홍길동/배포.md", "홍길동/연차.md", "극비.md")] == ["게시", "보류", "못 넣음"]
        assert got["극비.md"][1] == "극비로 보임. 등급을 정해 직접 올릴 것"
        for doc in await b.documents():
            await check_number(b.owner, b.c.store, doc["doc_id"])
        clear, held = sorted(await b.documents(), key=lambda d: d["title"] == "연차 규정")
        assert (clear["doc_id"], clear["dept_owner"], clear["security_level"], clear["allowed_depts"], clear["version_status"]) == ("IT-ENG-001", "ENG", "B", ["ENG"], "active")
        assert (clear["classification_method"], clear["is_admin_review_needed"], clear["effective_from"], clear["uploaded_by"]) == ("auto_dict_rule", False, today_kst(), ADMIN_UID)
        assert "confidence_score: 0.6667" in clear["raw_markdown"]
        assert (held["dept_owner"], held["security_level"], held["allowed_depts"], held["version_status"], held["review_reason"]) == ("COMMON", "B", ["COMMON"], "pending_review", "sensitive_dept")
        # 누가 보는지: 분명한 것은 그 부서, 보류는 시스템 관리자
        s = b.c.s
        assert [(await s.call("GET", f"/{clear['doc_id']}", who)).status_code for who in ("eng", "hr", "fin")] == [200, 404, 404]
        assert [(await s.call("GET", f"/{held['doc_id']}", who)).status_code for who in ("eng", "hr", "fin", "admin")] == [404, 404, 404, 200]
        assert (await s.call("GET", f"/{held['doc_id']}", "admin")).json()["pending"]["recommended_dept_owner"] == "HR"
        # 감사는 파일마다 한 줄, 올린 사람 이름으로. 경로(사람 이름이 있을 수 있음)는 DB 어디에도 없음
        audits = await b.audits()
        assert len(audits) == 2 and {actor for actor, _ in audits} == {ADMIN_UID} and {d["via"] for _, d in audits} == {"batch_import"}
        for table in ("document_intake", "pipeline_job_result", "auth_audit_log", "document", "document_version"):
            assert await b.owner.fetchval(f"SELECT count(*) FROM {table} t WHERE t::text LIKE '%홍길동%'") == 0
        assert {r["via"] for r in await b.owner.fetch("SELECT via FROM document_intake")} == {"batch_import"}
    batch(go)


@in_folder
def test_a_held_document_opens_after_it_is_approved_and_then_moved(batch):
    async def go(b):
        b.put("연차.md", SENSITIVE)
        await b.apply(by=DESIGNATED_UID)
        [doc] = await b.documents()
        version = await b.owner.fetchval("SELECT version_id FROM document_version")
        s, at = b.c.s, f"/{doc['doc_id']}"
        move = {"dept_owner": "HR", "allowed_depts": ["HR"], "security_level": "B", "reason": "인사팀 문서"}
        assert (await s.call("PATCH", f"{at}/acl", "company_admin", json=move)).status_code == 200  # 차례를 바꾸면 승인이 막힘
        assert (await s.call("POST", f"{at}/versions/{version}/approve", "company_admin")).status_code == 409
        back = {"dept_owner": "COMMON", "allowed_depts": ["COMMON"], "security_level": "B", "reason": "다시"}
        assert (await s.call("PATCH", f"{at}/acl", "company_admin", json=back)).status_code == 200
        # 명령을 돌린 사람이 쓴 글이 아니라, 자기가 올린 것의 승인 금지를 묻지 않음. 목록 · 상세의 버튼도 같음
        [shown] = [d for d in (await s.call("GET", "?view=review", "company_admin")).json()["documents"] if d["doc_id"] == doc["doc_id"]]
        detail = (await s.call("GET", at, "company_admin")).json()
        assert shown["pending"]["can_approve"] is detail["pending"]["can_approve"] is True
        res = await s.call("POST", f"{at}/versions/{version}/approve", "company_admin")
        assert res.status_code == 202, res.text
        await b.c.work()
        assert [(await s.call("GET", at, who)).status_code for who in ("hr", "company_admin")] == [404, 200]  # 승인만으로는 아직 아무 부서에도
        assert (await s.call("PATCH", f"{at}/acl", "company_admin", json=move)).status_code == 200
        assert (await s.call("GET", at, "hr")).json()["dept_owner"] == "HR"
        # 부서를 정한 뒤에도 같은 파일을 알아보고, 고친 파일은 그 부서의 문서로
        assert (await b.apply(by=DESIGNATED_UID))["연차.md"] == ["건너뜀", "바뀌지 않음"]
        b.put("연차.md", SENSITIVE + "\n## 제2조\n고친 글이다.\n")
        assert (await b.apply(by=DESIGNATED_UID))["연차.md"][0] == "검수 대기"
        first, second = await b.documents()
        assert second["version_status"] == "pending_review" and (second["dept_owner"], second["allowed_depts"]) == ("HR", ["HR"]) and second["doc_id"] == first["doc_id"]
    batch(go)


@in_folder
def test_a_clear_scan_waits_for_a_person(batch, monkeypatch):
    """분명한 문서는 바로 게시하는 설정이어도 그림에서 읽은 글은 검수로. 읽는 서버가 없거나 멈추면 넣지 않고, 다음에 다시."""
    async def go(b):
        b.put("개발/배포.pdf", pdf(("", (595, 842), [])))
        assert (await b.apply())["개발/배포.pdf"][:2] == ["못 넣음", "글자가 없는 PDF(스캔본)입니다. 원본 문서나 글자를 고를 수 있는 PDF 로 올려 주세요."]
        with reading_server() as reader:
            monkeypatch.setenv("TEXT_READING_ORIGIN", reader.url)
            reader.status = 500
            assert "읽지 못했습니다(SERVER_ERROR)" in (await b.apply())["개발/배포.pdf"][1] and await b.c.receipts() == 0
            reader.status = 200
            reader.says("제1조(배포 절차와 코드 리뷰) 배포 절차를 정한다.", top=600)
            row = (await b.apply(run=False))["개발/배포.pdf"]
            assert row[0] == "검수 대기" and row[-1] == "그림에서 읽은 글이라 원본과 견줘야 함"
            assert await b.owner.fetchval("SELECT requires_review FROM document_intake")
    batch(go)


def test_running_it_again(batch):
    async def go(b):
        file = b.put("개발/배포.md", CLEAR)
        b.put("안내.md", UNSURE)
        await b.apply()
        receipts = await b.c.receipts()
        assert {row[1] for row in (await b.apply()).values()} == {"바뀌지 않음"} and await b.c.receipts() == receipts
        file.rename(file.with_name(unicodedata.normalize("NFD", "배포.md")))  # 맥에서 옮긴 이름
        assert (await b.apply())["개발/배포.md"] == ["건너뜀", "바뀌지 않음"]
        b.put("개발/배포.md", CLEAR + "\n## 제2조\n고친 글이다.\n")
        b.put("안내.md", UNSURE + "고친 안내\n")
        got = await b.apply()
        assert got["개발/배포.md"][0] == "게시" and got["개발/배포.md"][-1] == "(새 판)" and got["안내.md"] == ["건너뜀", "앞의 판이 검수를 기다림"]
        assert await b.owner.fetchval("SELECT count(*) FROM document") == 2
        assert [r[0] for r in await b.owner.fetch("SELECT doc_version FROM document_version WHERE doc_id = 'IT-ENG-001' ORDER BY 1")] == ["v1.0", "v1.1"]
        b.put("개발/배포.md", CLEAR + "\n극비로 바뀐 글이다.\n")  # 있는 문서의 새 판도
        assert (await b.apply())["개발/배포.md"][0] == "못 넣음"
        # 사람이 새 판을 올린 뒤에는 건드리지 않음
        await b.c.publish("사람이 고쳤다.", "IT-ENG-001")
        b.put("개발/배포.md", CLEAR + "\n또 고친 글이다.\n")
        assert (await b.apply())["개발/배포.md"] == ["건너뜀", "사람이 새 판을 올린 문서"]
    batch(go)


@in_folder
def test_a_document_a_person_took_down_stays_down(batch):
    async def go(b):
        b.put("배포.md", CLEAR)
        b.put("안내.md", UNSURE)
        await b.apply()
        assert (await b.c.s.call("POST", "/IT-ENG-001/unpublish", "admin", json={"reason": "틀린 글"})).status_code == 200
        waiting = await b.owner.fetchrow("SELECT doc_id, version_id FROM document_version WHERE version_status = 'pending_review'")
        assert (await b.c.s.call("POST", f"/{waiting['doc_id']}/versions/{waiting['version_id']}/reject", "company_admin", json={"reason": "옮기지 않음"})).status_code == 200
        b.put("배포.md", CLEAR + "고친 글\n")
        b.put("안내.md", UNSURE + "고친 글\n")
        assert {row[1] for row in (await b.apply()).values()} == {"반려됐거나 내려간 문서"}
        assert await b.owner.fetchval("SELECT count(*) FROM document_version") == 2
    batch(go)


def test_an_import_cut_off_before_the_receipt_is_finished_by_the_cycle(batch, monkeypatch):
    async def go(b):
        b.put("배포.md", CLEAR)

        async def dies(*args, **kw):
            raise RuntimeError("명령이 죽음")
        with monkeypatch.context() as m:
            m.setattr(PgIntake, "record_intake", dies)
            assert (await b.command("--apply"))[0] == 1
        assert (await b.apply())["배포.md"][1].startswith("앞에서 끊긴 접수")
        await b.owner.execute("UPDATE pipeline_job SET created_at = now() - interval '1 hour', reservation_put_started_at = now() - interval '1 hour'")
        await reconcile_reservations(b.c.s.pipe_pool, b.c.store)
        await b.c.work()
        [doc] = await b.documents()
        assert (doc["dept_owner"], doc["classification_method"], doc["version_status"]) == ("ENG", "auto_dict_rule", "active")
        [(actor, detail)] = await b.audits()
        assert actor == ADMIN_UID and (detail["via"], detail["intake_via"]) == ("reconcile", "batch_import")
        assert (await b.apply())["배포.md"] == ["건너뜀", "바뀌지 않음"] and await b.owner.fetchval("SELECT count(*) FROM document") == 1
    batch(go)


@in_folder
def test_what_failed_is_tried_again_under_the_same_number(batch, monkeypatch):
    async def go(b):
        b.put("배포.md", CLEAR)
        b.put("빈 글.md", "# 배포와 코드 리뷰\n")
        await b.apply(run=False)

        def fails(*_):
            raise StorageTransientError("끊김")
        await b.owner.execute("UPDATE pipeline_job SET attempt_count = 9")
        with monkeypatch.context() as m:
            m.setattr(type(b.c.store), "read_version", fails)
            await b.c.work()
        assert await b.owner.fetchval("SELECT count(*) FROM document") == 0
        await b.apply()
        assert await b.owner.fetchval("SELECT count(*) FROM document WHERE current_version_id IS NOT NULL") == 1
        assert await b.owner.fetchval("SELECT count(DISTINCT doc_lineage_key) FROM document_intake") == 2
        got = await b.apply()
        assert got["배포.md"] == ["건너뜀", "바뀌지 않음"] and got["빈 글.md"] == ["건너뜀", "바뀌지 않음(DATA:EMPTY_BODY)"]
    batch(go)


@in_folder
def test_a_failure_outside_the_file_is_tried_again(batch):
    async def go(b):
        b.put("배포.md", CLEAR)
        await b.apply(run=False)
        await b.owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code = 'ENG'")
        await b.c.work()
        assert await b.owner.fetchval("SELECT result_code FROM pipeline_job_result") == "DATA:UNKNOWN_DEPT"
        await b.owner.execute("UPDATE department SET is_active = TRUE WHERE dept_code = 'ENG'")
        assert (await b.apply())["배포.md"][0] == "게시"
        assert [d["version_status"] for d in await b.documents()] == ["active"]
    batch(go)


@in_folder
def test_a_store_that_does_not_answer_costs_one_line(batch, monkeypatch):
    async def go(b):
        b.put("가.md", CLEAR)
        await b.apply()
        b.put("나.md", CLEAR + "둘\n")

        def slow(*_):
            raise TimeoutError
        with monkeypatch.context() as m:
            m.setattr(type(b.c.store), "read_version", slow)
            got = await b.apply(run=False)
        assert got["가.md"] == ["못 넣음", "TEMP:STORE_READ"] and got["나.md"][0] == "게시"
        # 도중에 멈춰도 거기까지의 줄은 이미 나와 있음
        b.put("다.md", CLEAR + "셋\n")

        async def dies(*_, **__):
            raise RuntimeError("끊김")
        monkeypatch.setattr(PgIntake, "record_intake", dies)
        code, out, err = await b.command("--apply")
        assert code == 1 and "끊김" in err and "가.md | 건너뜀" in out
    batch(go)


@in_folder
def test_files_of_the_same_name_in_two_folders_stay_two_documents(batch, tmp_path):
    """부서 폴더를 하나씩 옮겨도, 다른 공유 폴더의 같은 경로여도 남남의 파일."""
    async def go(b):
        b.put("개발팀/안내.md", CLEAR)
        b.put("총무팀/안내.md", SUPPLIES)
        code, out, _ = await b.command("--only", "개발팀")
        assert code == 0 and out.splitlines()[0].endswith(", 그 안의 개발팀 만") and "총무팀" not in out
        assert set(await b.apply("--only", "개발팀")) == {"개발팀/안내.md"}
        assert set(await b.apply("--only", unicodedata.normalize("NFD", "총무팀/"))) == {"총무팀/안내.md"}
        assert {(d["dept_owner"], *d["allowed_depts"], d["version_status"]) for d in await b.documents()} == {("ENG", "ENG", "active"), ("OPS", "OPS", "active")}
        assert {row[1] for row in (await b.apply()).values()} == {"바뀌지 않음"}  # 전체를 옮길 때도 같은 파일
        assert {row[1] for row in (await b.apply(share=unicodedata.normalize("NFD", " 자료실 "))).values()} == {"바뀌지 않음"}
        assert {row[0] for row in (await b.apply(share="옛 자료실")).values()} == {"게시"} and await b.owner.fetchval("SELECT count(*) FROM document") == 4
        (b.folder / "링크").symlink_to(tmp_path, target_is_directory=True)
        (b.folder / ".숨김").mkdir()
        for only in ("없음", "..", "개발팀/../총무팀", str(b.folder), "링크", ".숨김", "개발팀/안내.md"):
            code, out, err = await b.command("--only", only)
            assert code == 2 and "그 폴더가 없습니다" in err and out == "", only
        for share in ("", " ", "가/나"):
            with pytest.raises(SystemExit):
                await b.command(share=share)
    batch(go)


@in_folder
def test_marks_of_secrecy_in_names_and_headers(batch):
    def word(*lines, **parts):
        return docx(*(p(f"<w:r><w:t>{text}</w:t></w:r>") for text in lines), **parts)

    def stamp(text):
        return p("".join(f"<w:r><w:t>{letter}</w:t></w:r>" for letter in text))

    async def go(b):
        rule = "제1조(목적) 배포와 코드 리뷰를 정한다.", "제2조(기한) 하루 안에 한다."
        for path in ("개발팀/극비/계획.md", "개발팀/극비_인수합병_배포.md", "개발팀/대외비/단가.md", "개발팀/배포(대외비).md"):
            b.put(path, CLEAR + path)
        b.put("개발팀/머리글 규정.docx", word(*rule, header1=stamp("극비")))
        b.put("개발팀/바닥글 규정.docx", word(*rule, footer1=stamp("대외비")))
        b.put("개발팀/로고 규정.docx", word(*rule, header1=p("<w:r><w:drawing><pic:pic/></w:drawing></w:r>")))
        b.put("개발팀/보통 규정.docx", word(*rule, header1=stamp("사규집")))
        got = {path.removeprefix("개발팀/"): row[0] for path, row in (await b.apply()).items()}
        assert got == {"극비/계획.md": "못 넣음", "극비_인수합병_배포.md": "못 넣음", "머리글 규정.docx": "못 넣음", "대외비/단가.md": "보류", "배포(대외비).md": "보류",
                       "바닥글 규정.docx": "보류", "로고 규정.docx": "보류", "보통 규정.docx": "게시"}
        assert {d["title"]: d["allowed_depts"] for d in await b.documents()} == {"배포 절차와 코드 리뷰": ["COMMON"], "바닥글 규정": ["COMMON"], "로고 규정": ["COMMON"], "보통 규정": ["ENG"]}
        assert await b.owner.fetchval("SELECT count(*) FROM document_version v WHERE v::text LIKE '%사규집%'") == 0  # 뺀 글은 저장하지 않음
    batch(go)


@in_folder
def test_a_new_version_is_published_only_while_the_document_is_as_it_was_imported(batch):
    async def go(b):
        names = ("그대로", "넓힘", "등급을 올림", "부서가 바뀐 글", "되돌림", "소관만 바꿈")
        for name in names:
            b.put(f"{name}.md", CLEAR + f"{name[:2]}\n")
        assert {row[0] for row in (await b.apply()).values()} == {"게시"}
        ids = {name: next(d["doc_id"] for d in await b.documents() if d["raw_markdown"].rstrip().endswith(name[:2])) for name in names}

        async def acl(name, **values):
            await b.owner.execute(f"UPDATE document SET {', '.join(f'{key} = ${n}' for n, key in enumerate(values, 2))} WHERE doc_id = $1", ids[name], *values.values())
        await acl("넓힘", allowed_depts=["ALL_EMP"], security_level="C")
        await acl("등급을 올림", security_level="A")
        await acl("소관만 바꿈", dept_owner="OPS")
        b.put("되돌림.md", CLEAR + "되돌\n둘째 판\n")
        assert (await b.apply())["되돌림.md"][0] == "게시"
        await b.owner.execute("UPDATE document_version SET version_status = 'archived' WHERE doc_id = $1 AND doc_version = 'v1.1'", ids["되돌림"])
        await b.owner.execute("UPDATE document_version SET version_status = 'active' WHERE doc_id = $1 AND doc_version = 'v1.0'", ids["되돌림"])
        await b.owner.execute("UPDATE document SET current_version_id = (SELECT version_id FROM document_version WHERE doc_id = $1 AND doc_version = 'v1.0') WHERE doc_id = $1", ids["되돌림"])

        for name in names:
            b.put(f"{name}.md", SUPPLIES if name == "부서가 바뀐 글" else CLEAR + f"{name[:2]}\n접속 정보를 더한 판\n")
        got = await b.apply()
        assert {name: got[f"{name}.md"][0] for name in names} == dict.fromkeys(names, "검수 대기") | {"그대로": "게시"}
        assert got["부서가 바뀐 글.md"][2] == "OPS(문서는 ENG)" and got["그대로.md"][2] == "ENG"
        rows = {r["doc_id"]: r for r in await b.owner.fetch(
            "SELECT d.doc_id, d.dept_owner, d.allowed_depts, d.security_level, v.version_status, v.convert_warnings AS told, i.warnings, i.intake_id FROM document d JOIN LATERAL"
            " (SELECT * FROM document_version WHERE doc_id = d.doc_id ORDER BY created_at DESC LIMIT 1) v ON TRUE JOIN document_intake i ON i.intake_id = v.source_intake_id")}
        assert {name for name in names if rows[ids[name]]["version_status"] == "active"} == {"그대로"}
        differs, changed = "WARN:DEPT_OWNER_DIFF", "WARN:CHANGED_SINCE_IMPORT"
        why = {name: rows[ids[name]]["told"] for name in names}  # 검수 화면이 읽는 판의 경고
        assert why == {"그대로": [], "넓힘": [changed], "등급을 올림": [changed], "부서가 바뀐 글": [differs], "되돌림": [changed], "소관만 바꿈": [differs, changed]}
        assert {name: rows[ids[name]]["warnings"] for name in names} == why
        job = await b.owner.fetchval("SELECT job_id FROM pipeline_job_result WHERE intake_id = $1", rows[ids["소관만 바꿈"]]["intake_id"])
        assert (await PgIntake(b.c.s.pipe_pool).get(str(job))).warnings == [differs, changed]  # 접수와 판에 같은 코드가 있어도 한 번
        kept = {name: (rows[ids[name]]["dept_owner"], rows[ids[name]]["allowed_depts"], rows[ids[name]]["security_level"]) for name in names}  # 문서의 값은 그대로
        # 끈 부서가 이미 든 문서의 새 판은 그대로 들어감
        await b.owner.execute("UPDATE document SET allowed_depts = ARRAY['ENG', 'OPS'] WHERE doc_id = $1", ids["그대로"])
        await b.owner.execute("UPDATE department SET is_active = FALSE WHERE dept_code = 'OPS'")
        b.put("그대로.md", CLEAR + "그대\n끈 뒤의 판\n")
        assert (await b.apply())["그대로.md"][0] in ("게시", "검수 대기")
        assert (kept["부서가 바뀐 글"], kept["넓힘"], kept["등급을 올림"]) == (("ENG", ["ENG"], "B"), ("ENG", ["ALL_EMP"], "C"), ("ENG", ["ENG"], "A"))
    batch(go)


@in_folder
def test_pay_that_is_left_is_told_before_and_after(batch):
    """가리지 않지만 워커가 게시하지 않음: 확인 표에도 보류로."""
    async def go(b):
        b.put("개발/배포.md", CLEAR + "\n| 성명 | 연봉 |\n|---|---|\n| 홍길동 | 52,000,000원 |\n")
        b.put("개발/둘.md", CLEAR + "둘\n")
        assert "개발/배포.md | 보류" in (await b.command())[1]
        assert (await b.apply())["개발/배포.md"][0] == "보류"
        b.put("개발/둘.md", CLEAR + "\n| 성명 | 연봉 |\n|---|---|\n| 홍길동 | 53,000,000원 |\n")
        assert (await b.apply())["개발/둘.md"][0] == "검수 대기"
        rows = await b.owner.fetch("SELECT allowed_depts, version_status, convert_warnings FROM document_version JOIN document USING (doc_id) ORDER BY document_version.created_at, doc_id")
        assert sorted((r["allowed_depts"][0], r["version_status"], len(r["convert_warnings"] or ())) for r in rows) == [("COMMON", "pending_review", 1), ("ENG", "active", 0), ("ENG", "pending_review", 1)]
        assert all(w.startswith("WARN:SALARY_HIDDEN:") for r in rows for w in r["convert_warnings"] or ())
    batch(go)


@in_folder
def test_files_it_refuses(batch, tmp_path):
    async def go(b):
        b.put("머리말.md", "---\ntitle: 있음\n---\n" + CLEAR)
        b.put("옛 문서.doc", b"x")
        b.put("깨진 문서.docx", b"not a zip")
        b.put("다른 글자.md", "한글".encode("cp949"))
        b.put("빈 파일.md", " \n")
        b.put("큰 파일.md", "가" * 400_000)
        b.put("~$잠금.docx", b"x")
        b.put(".숨김/글.md", CLEAR)
        outside = tmp_path / "밖.md"
        outside.write_text(CLEAR, encoding="utf-8")
        (b.folder / "링크.md").symlink_to(outside)
        (b.folder / "링크 폴더").symlink_to(tmp_path, target_is_directory=True)
        limits = DEFAULTS["request_limits"].model_dump(mode="json") | {"upload_max_bytes": 1_048_576}
        await b.owner.execute("INSERT INTO system_setting (setting_key, setting_value) VALUES ('request_limits', $1::jsonb) ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value", json.dumps(limits))
        got = await b.apply()
        assert set(got) == {"머리말.md", "옛 문서.doc", "깨진 문서.docx", "다른 글자.md", "빈 파일.md", "큰 파일.md"}
        assert {row[0] for row in got.values()} == {"못 넣음"} and "1,048,576바이트" in got["큰 파일.md"][1]
        assert "업로드 화면" in got["머리말.md"][1] and "DOCX" in got["옛 문서.doc"][1]
        assert await b.owner.fetchval("SELECT count(*) FROM document_intake") == 0
    batch(go)


@in_folder
def test_word_files_and_the_settings_of_the_company(batch):
    async def go(b):
        word = docx(*(p(f"<w:r><w:t>{text}</w:t></w:r>") for text in ("제1조(목적) 배포와 코드 리뷰를 정한다.", "제2조(기한) 하루 안에 한다.")))
        b.put("개발/배포 규정.docx", word)
        b.put("개발/절차.md", CLEAR)
        await b.setting(publish_clear=False)
        got = await b.apply()
        assert {row[0] for row in got.values()} == {"검수 대기"}
        rows = {d["title"]: d for d in await b.documents()}
        assert set(rows) == {"배포 규정", "배포 절차와 코드 리뷰"} and {(d["dept_owner"], d["review_reason"], d["version_status"]) for d in rows.values()} == {("ENG", "manual_review", "pending_review")}
        assert (await b.apply())["개발/배포 규정.docx"] == ["건너뜀", "바뀌지 않음"]
        await b.owner.execute("DELETE FROM system_setting WHERE setting_key = 'auto_classify'")
        code, _, err = await b.command("--apply")
        assert code == 1 and "auto_classify 를 저장한 적이 없습니다" in err and "hold_dept" in err and (await b.command())[0] == 0  # 확인만은 됨
        await b.setting(hold_dept="NONE")
        code, _, err = await b.command("--apply")
        assert code == 1 and "hold_dept" in err
    batch(go)


@in_folder
def test_an_import_publishes_clear_documents_of_every_format(batch):
    """설정은 기본값. Word 도 Markdown 처럼 바로 게시. 가린 뒤에 번호가 남은 것은 Markdown 이어도 확인 표에 보류로 나오고 게시되지 않음."""
    def word(*texts):
        return docx(*(p(f"<w:r><w:t>{text}</w:t></w:r>") for text in ("제1조(목적) 배포와 코드 리뷰를 정한다.", *texts)))

    async def go(b):
        b.put("개발/배포 규정.docx", word("제2조(기한) 하루 안에 한다."))
        b.put("개발/배포 담당 규정.docx", word("담당 900101 1234567"))
        b.put("개발/절차.md", CLEAR)
        b.put("개발/연락망.md", "# 배포 연락망과 코드 리뷰\n\n| 담당 | 900101 | 1234567 |\n")
        b.put("개발/제목.md", "# 배포 담당 010-2345-6789 코드 리뷰\n\n배포와 코드 리뷰를 정한다.\n")
        want = {"개발/제목.md": "보류", "개발/배포 규정.docx": "게시", "개발/배포 담당 규정.docx": "보류", "개발/절차.md": "게시", "개발/연락망.md": "보류"}
        _, out, _ = await b.command()
        assert {name: row.split(" | ")[1] for name in want for row in out.splitlines() if row.startswith(name)} == want
        assert {name: row[0] for name, row in (await b.apply()).items()} == want
        assert {d["title"]: d["version_status"] for d in await b.documents()} == {"배포 규정": "active", "배포 담당 규정": "pending_review", "배포 절차와 코드 리뷰": "active",
                                                                             "배포 연락망과 코드 리뷰": "pending_review", "배포 담당 010-2345-6789 코드 리뷰": "pending_review"}
    batch(go)


@in_folder
def test_what_the_same_person_uploads_by_hand_is_still_theirs(batch):
    """이관 명령을 돌린 사람이 화면에서 올린 것과, 이관한 문서에 손으로 올린 새 판은 스스로 승인하지 못함."""
    async def go(b):
        b.put("개발/배포.md", CLEAR)
        await b.apply()
        s = b.c.s
        assert (await s.call("PATCH", "/IT-ENG-001/acl", "company_admin", json={"security_level": "C", "allowed_depts": ["ALL_EMP"], "reason": "전사 공개"})).status_code == 200
        new = await s.upload("글.md", "## 제1조\n글이다.\n".encode(), "admin", **FORM)
        again = await s.upload("글.md", "## 제1조\n고친 글이다.\n".encode(), "admin", mode="new_version", doc_id="IT-ENG-001", effective_from="2026-12-01")
        assert (new.status_code, again.status_code) == (202, 202), again.text
        await b.c.work()
        for doc_id in (new.json()["doc_id"], "IT-ENG-001"):
            version = await b.owner.fetchval("SELECT version_id FROM document_version WHERE doc_id = $1 AND version_status = 'pending_review'", doc_id)
            assert (await s.call("GET", f"/{doc_id}", "admin")).json()["pending"]["can_approve"] is False
            res = await s.call("POST", f"/{doc_id}/versions/{version}/approve", "admin")
            assert (res.status_code, res.json()["error"]["message"]) == (403, "본인이 올린 문서는 직접 승인할 수 없습니다.")
    batch(go)


@in_folder
def test_a_file_somebody_uploads_cannot_classify_itself(batch):
    async def go(b):
        text = ('---\ndoc_id: IT-FIN-700\ntitle: "여비"\ndoc_type: ojt_guide\nsource_tier: 1\nknowledge_pack: it_service\ndept_owner: FIN\nallowed_depts: [FIN]\n'
                'effective_from: "2026-12-01"\nclassification_method: "auto_dict_rule"\nconfidence_score: "0.99"\nreview_reason: "low_confidence"\n---\n## 제1조\n글이다.\n')
        res = await b.c.s.upload("글.md", text.encode(), "emp")
        assert res.status_code == 202, res.text
        await b.c.work()
        [doc] = await b.documents()
        assert (doc["classification_method"], doc["review_reason"]) == ("manual_frontmatter", "manual_review") and "confidence_score: 1.0" in doc["raw_markdown"]
    batch(go)


@in_folder
def test_an_upload_does_not_wait_behind_the_import(batch):
    async def go(b):
        for n in range(5):
            b.put(f"글 {n}.md", CLEAR + f"{n}\n")
        await b.apply(run=False)
        assert {row[1] for row in (await b.apply(run=False)).values()} == {"앞에서 넣은 것을 처리하는 중"}
        _, job_id = await b.c.publish("먼저 볼 글이다.", run=False)
        s = b.c.s
        assert (await s.status(job_id, "admin"))["queue_position"] == 0
        batch_job = await b.owner.fetchval("SELECT job_id FROM pipeline_job ORDER BY created_at LIMIT 1")
        assert (await s.status(str(batch_job), "admin"))["queue_position"] == 1
        await s.run(w=worker.Worker(s.pipe_pool, b.c.store, CountingEmbedder(), s.tokenizer))
        assert (await s.result(job_id))["outcome"] == "done" and await b.owner.fetchval("SELECT count(*) FROM pipeline_job") == 5
    batch(go)


@in_folder
def test_it_does_not_start_when_it_could_not_finish(batch):
    async def go(b):
        b.put("배포.md", CLEAR)
        code, _, err = await b.command("--apply", by=os.urandom(16).hex())
        assert code == 1 and "활성 계정" in err
        await b.owner.execute(UNDO.read_text(encoding="utf-8"))
        code, _, err = await b.command("--apply")
        assert code == 1 and "20261231_06" in err and list(b.c.store.live()) == [] and await b.owner.fetchval("SELECT count(*) FROM pipeline_job") == 0
    batch(go)
