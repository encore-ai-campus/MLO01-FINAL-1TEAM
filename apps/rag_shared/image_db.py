"""Build and validate the DB requirements of the service code copied into an image."""

import argparse
import os
from pathlib import Path

APPS = Path(__file__).resolve().parents[1]


def features(service, apps=APPS):
    """Use service inputs, not the DB available on the builder or the deployment host."""
    if service not in ("APP", "PIPE"):
        raise ValueError("Expected APP or PIPE")
    api = apps / "rag_api"
    pipe = apps / "rag_pipeline"
    if not ((api if service == "APP" else pipe) / "main.py").is_file():
        raise ValueError(f"Missing {service} source")
    selected = _app_features(api) if service == "APP" else _pipe_features(pipe)
    scope = service == "PIPE" and _writes_accepted_scope(pipe / "intake_store.py")
    snapshot = api / "settings/snapshot.py" if service == "APP" else pipe / "settings_snapshot.py"
    if snapshot.is_file():
        selected.append("settings")
    if (apps / "rag_shared/workflow_policy.py").is_file():
        selected.append("document-review")
    if scope:
        selected.append("ingest_accepted_scope")
    if _keeps_upload_format(api / "documents/admin/common.py" if service == "APP" else pipe / "intake_store.py"):
        selected.append("upload-formats")
    if service == "PIPE" and _writes_accepted_basis(pipe / "intake_store.py"):
        selected.append("ingest_accepted_basis")
    return ",".join(selected)


def _app_features(api):
    documents = api / "contracts/documents_admin.py"
    if not documents.is_file():
        return []
    if "class RestoreJobAcceptedResponse(" in documents.read_text(encoding="utf-8"):
        return ["review-tasks", "restore-results"]
    return ["review-tasks"]


def _has_acl_denied(intake):
    return intake.is_file() and "def acl_denied(" in intake.read_text(encoding="utf-8")


def _writes_accepted_scope(store):
    return store.is_file() and "accepted_allowed_depts" in store.read_text(encoding="utf-8")  # 20261220_01 접수 범위 쓰기


def _writes_accepted_basis(store):
    return store.is_file() and "accepted_role" in store.read_text(encoding="utf-8")  # 20261227_06 접수 때의 역할 · 문서 종류 쓰기


def _keeps_upload_format(source):
    return source.is_file() and "source_format" in source.read_text(encoding="utf-8")  # 20261226_01 올린 형식 · 변환 경고


def _pipe_features(pipe):
    if (pipe / "intake_store.py").is_file() or _has_acl_denied(pipe / "ingestion.py"):
        return ["pipe-guards"]
    return []


def check_image(service):
    if (os.environ.get(f"{service}_IMAGE_DB_CONTRACT") != "v2.4"
            or os.environ.get(f"{service}_IMAGE_DB_FEATURES") != features(service)):
        raise RuntimeError(f"{service} DB declaration does not match the packaged code")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=("APP", "PIPE"))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        check_image(args.service)
    else:
        print(features(args.service))
