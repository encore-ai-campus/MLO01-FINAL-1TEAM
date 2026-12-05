"""Exercise HTTP intake, versioned fixture storage and the separate worker."""
import os
from time import monotonic, sleep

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
