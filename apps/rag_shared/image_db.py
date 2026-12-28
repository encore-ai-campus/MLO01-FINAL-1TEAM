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
    selected, scope = [], False
    if service == "APP":
        documents = api / "contracts/documents_admin.py"
        if documents.is_file():
            selected.append("review-tasks")
            if "class RestoreJobAcceptedResponse(" in documents.read_text(encoding="utf-8"):
                selected.append("restore-results")
    else:
        intake, store = pipe / "ingestion.py", pipe / "intake_store.py"
        if store.is_file() or (
            intake.is_file() and "def acl_denied(" in intake.read_text(encoding="utf-8")
        ):
            selected.append("pipe-guards")
        scope = store.is_file() and "accepted_allowed_depts" in store.read_text(encoding="utf-8")  # 20261220_01 접수 범위 쓰기
    snapshot = api / "settings/snapshot.py" if service == "APP" else pipe / "settings_snapshot.py"
    if snapshot.is_file():
        selected.append("settings")
    if (apps / "rag_shared/workflow_policy.py").is_file():
        selected.append("document-review")
    if scope:
        selected.append("ingest_accepted_scope")
    return ",".join(selected)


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
