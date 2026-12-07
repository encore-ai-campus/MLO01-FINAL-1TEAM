"""Exercise HTTP intake, versioned fixture storage and the separate worker."""
import asyncio
import json
import os
import ssl
from time import monotonic, sleep

import asyncpg
import boto3
import httpx

BUCKET = "phase2-pipe-originals"
DOC_ID = os.getenv("PHASE2_PIPE_DOC_ID", "IT-FIN-842")
DOCUMENT = f"""---
doc_id: {DOC_ID}
title: "외주 대금 정산 안내"
doc_type: official_policy
source_tier: 1
knowledge_pack: it_service
dept_owner: FIN
allowed_depts: [FIN]
effective_from: "2026-12-01"
---
# 외주 대금 정산 안내

## 제1조 (목적)
외주 대금 정산 절차를 정한다.

## 제2조 (기한)
대금은 검수 후 30일 안에 정산한다.
"""


def create_bucket():
    s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:29000")
    s3.create_bucket(Bucket=BUCKET)
    s3.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
    assert s3.get_bucket_versioning(Bucket=BUCKET)["Status"] == "Enabled"


def submit():
    with httpx.Client(base_url="http://127.0.0.1:28021", trust_env=False, timeout=8) as client:
        files = {"file": ("test.md", DOCUMENT.encode(), "text/markdown")}
        path = "/admin/v1/ingestion/uploads"
        response = client.post(path, files=files, data={"mode": "new"})
        assert response.status_code == 202, (response.status_code, response.text)
        status_url = response.json()["status_url"]
        deadline = monotonic() + 40
        while monotonic() < deadline:
            status = client.get(status_url)
            status.raise_for_status()
            result = status.json()
            if result["status"] == "published":
                break
            assert result["status"] in {"accepted", "reserved", "processing"}, result
            sleep(0.5)
        else:
            raise AssertionError("Worker did not publish the fixture")
        again = client.post(path, files=files, data={"mode": "new"})
        assert again.status_code == 409, again.status_code
    s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:29000")
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix=f"{DOC_ID}.md")["Versions"]
    assert len(versions) == 1
    print("PASS: HTTP intake, versioned original, separate worker publication and duplicate rejection")


def submit_local():
    origin = "https://127.0.0.1:28443"
    tls = ssl.create_default_context(cafile="/fixture/tls.crt")
    files = {"file": ("test.md", DOCUMENT.encode(), "text/markdown")}
    path = "/admin/v1/ingestion/uploads"
    with httpx.Client(base_url=origin, verify=tls, trust_env=False, timeout=10,
                      headers={"Origin": origin}) as client:
        def upload(**kwargs):
            return client.post(path, files=files, data={"mode": "new"}, **kwargs)

        def login(identifier):
            assert client.post("/api/v1/auth/login", json={
                "identifier": identifier, "password": "phase2-only-password",
            }).status_code == 200

        assert upload().status_code == 401
        login("phase2employee")
        assert upload().status_code == 403
        login("phase2manager")
        assert upload(headers={"Origin": "https://other.invalid"}).status_code == 403
        response = upload()
        assert response.status_code == 202, (response.status_code, response.text)
        job = response.json()
        assert client.get(job["status_url"]).json()["job_id"] == job["job_id"]
        with client.stream("GET", job["events_url"]) as stream:
            assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
            lines = stream.iter_lines()
            assert next(lines) == "event: status"
            event = json.loads(next(lines).removeprefix("data: "))
            assert event["job_id"] == job["job_id"]
        deadline = monotonic() + 40
        while monotonic() < deadline:
            status = client.get(job["status_url"]).json()["status"]
            if status == "published":
                break
            assert status in {"accepted", "reserved", "processing"}, status
            sleep(0.5)
        else:
            raise AssertionError("Worker did not publish the fixture")
        assert upload().status_code == 409
        asyncio.run(expire_manager_session())
        assert client.cookies.get("__Host-upmutok_session")
        assert upload().status_code == 401
        assert client.get(job["status_url"]).status_code == 401
        assert client.get(job["events_url"]).status_code == 401
        assert client.post("/api/v1/auth/logout").status_code == 204
        assert client.get(job["status_url"]).status_code == 401
        assert client.get(job["events_url"]).status_code == 401
        assert client.get("/admin/v1/other").status_code == 404
    s3 = boto3.client("s3", endpoint_url="http://127.0.0.1:29000")
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix=f"{DOC_ID}.md")["Versions"]
    assert len(versions) == 1
    print("PASS: same-origin LOCAL login, role/CSRF gates, intake 202, status/SSE, publication and duplicate rejection")


async def expire_manager_session():
    conn = await asyncpg.connect("postgresql://postgres:phase2-fixture@127.0.0.1:25432/rag_v21_teamdev")
    try:
        await conn.execute("""
            UPDATE upmutok_auth.session SET created_at=created_at-interval '1 day',
                last_seen=last_seen-interval '1 day', expires_at=expires_at-interval '1 day'
            WHERE revoked_at IS NULL AND user_id=(
                SELECT user_id FROM public.user_account WHERE login_id='phase2manager')
        """)
    finally:
        await conn.close()
