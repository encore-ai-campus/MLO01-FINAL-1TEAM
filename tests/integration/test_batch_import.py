"""예전 공유 폴더의 문서를 옮기는 명령을 실제 계정 · 저장소로 끝까지: 확인 → 접수 → 워커 → 관리 화면, 그리고 다시 돌리기."""
import json
import os
import unicodedata
from pathlib import Path

import pytest
from convert_files import docx, p
from fakes import real_tokenizer_path
from job_logs import job_logs
from test_api_documents_admin import ADMIN_UID, _ctx
from test_api_rate_limits import FIN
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

    async def command(self, *args: str, by=ADMIN_UID) -> tuple[int, str, str]:
        self.capsys.readouterr()
        code = await batch_import.main([str(self.folder), "--by", str(by), *args])
        out, err = self.capsys.readouterr()
        return code, "\n".join(line for line in out.splitlines() if not line.startswith("{")), err

    async def apply(self, *, run=True) -> dict[str, list[str]]:
        """경로 → 결과와 그 뒤의 칸."""
        code, out, err = await self.command("--apply")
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
        value = {"min_confidence": 0.6, "sensitive_depts": ["HR", "FIN"], "sensitive_share": 0.2, "publish_clear": True, "hold_dept": "COMMON", "hold_words": []} | changes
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
            await c.owner.execute("DELETE FROM ontology_concept")
            await c.owner.executemany("INSERT INTO ontology_concept (concept_id, canonical_term, synonyms, dept_owner, description) VALUES ($1, $2, $3, $4, '시험')",
                                      [("T-1", "배포", ["릴리스"], "ENG"), ("T-2", "코드 리뷰", [], "ENG"), ("T-3", "연차", [], "HR"), ("T-4", "회의", [], "COMMON")])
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
        first, _, *rows, last = out.splitlines()
        assert code == 0 and first.startswith("보류 1개, 검수 대기 0개, 게시 1개, 건너뜀 0개, 못 넣음 0개") and "--apply" in last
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
        await b.apply()
        [doc] = await b.documents()
        version = await b.owner.fetchval("SELECT version_id FROM document_version")
        s, at = b.c.s, f"/{doc['doc_id']}"
        move = {"dept_owner": "HR", "allowed_depts": ["HR"], "security_level": "B", "reason": "인사팀 문서"}
        assert (await s.call("PATCH", f"{at}/acl", "admin", json=move)).status_code == 200  # 차례를 바꾸면 승인이 막힘
        assert (await s.call("POST", f"{at}/versions/{version}/approve", "admin")).status_code == 409
        back = {"dept_owner": "COMMON", "allowed_depts": ["COMMON"], "security_level": "B", "reason": "다시"}
        assert (await s.call("PATCH", f"{at}/acl", "admin", json=back)).status_code == 200
        res = await s.call("POST", f"{at}/versions/{version}/approve", "admin")
        assert res.status_code == 202, res.text
        await b.c.work()
        assert [(await s.call("GET", at, who)).status_code for who in ("hr", "admin")] == [404, 200]  # 승인만으로는 아직 아무 부서에도
        assert (await s.call("PATCH", f"{at}/acl", "admin", json=move)).status_code == 200
        assert (await s.call("GET", at, "hr")).json()["dept_owner"] == "HR"
        # 부서를 정한 뒤에도 같은 파일을 알아보고, 고친 파일은 그 부서의 문서로
        assert (await b.apply())["연차.md"] == ["건너뜀", "바뀌지 않음"]
        b.put("연차.md", SENSITIVE + "\n## 제2조\n고친 글이다.\n")
        assert (await b.apply())["연차.md"][0] == "검수 대기"
        first, second = await b.documents()
        assert second["version_status"] == "pending_review" and (second["dept_owner"], second["allowed_depts"]) == ("HR", ["HR"]) and second["doc_id"] == first["doc_id"]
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
        assert (await b.c.s.call("POST", f"/{waiting['doc_id']}/versions/{waiting['version_id']}/reject", "admin", json={"reason": "옮기지 않음"})).status_code == 200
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
def test_files_it_refuses(batch, tmp_path):
    async def go(b):
        b.put("머리말.md", "---\ntitle: 있음\n---\n" + CLEAR)
        b.put("옛 문서.doc", b"x")
        b.put("깨진 문서.docx", b"not a zip")
        b.put("다른 글자.md", "한글".encode("cp949"))
        b.put("빈 파일.md", " \n")
        b.put("번호.md", "# 담당자 900101-1234568 안내\n\n배포\n")
        b.put("연봉.md", "# 홍길동 과장 연봉 5,200만 원 조정 통보\n\n배포\n")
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
        assert set(got) == {"머리말.md", "옛 문서.doc", "깨진 문서.docx", "다른 글자.md", "빈 파일.md", "번호.md", "연봉.md", "큰 파일.md"}
        assert {row[0] for row in got.values()} == {"못 넣음"} and "1,048,576바이트" in got["큰 파일.md"][1]
        assert "업로드 화면" in got["머리말.md"][1] and "DOCX" in got["옛 문서.doc"][1] and got["번호.md"][1].startswith("DATA:PII_IN_HEADER:title")
        assert got["연봉.md"][1] == "DATA:PII_IN_HEADER:title:salary"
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
        await b.setting(hold_dept="NONE")
        code, _, err = await b.command("--apply")
        assert code == 1 and "hold_dept" in err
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
