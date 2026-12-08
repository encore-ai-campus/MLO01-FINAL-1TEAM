"""Classify the complete Git diff for APP and RAG workflows."""

import argparse
import os
from pathlib import Path
import re
import subprocess


SCOPES = ("app_ci", "rag_ci", "app_image", "web_ci", "web_image", "pipe_ci", "pipe_image")
APP_SCOPES = {"app_ci", "rag_ci", "app_image"}
WEB_IMAGE_INPUTS = {
    "infra/web/Dockerfile", "infra/web/Dockerfile.dockerignore", "infra/web/requirements.txt",
    ".github/workflows/web-ci.yml", ".github/workflows/container-publish.yml",
}
PIPE_IMAGE_INPUTS = {
    "requirements.txt", "infra/pipeline/Dockerfile", "infra/pipeline/Dockerfile.dockerignore",
    ".github/workflows/pipeline-ci.yml", ".github/workflows/container-publish.yml",
}
PIPE_CI_PATHS = re.compile(
    r"^(apps/(rag_pipeline|rag_shared)/|infra/(pipeline|database)/|db/|tests/integration/|"
    r"tests/unit/test_(ingestion|reconcile|pipeline_auth)|infra/reverse-proxy/app01-internal-tls\.conf\.example$|"
    r"\.github/scripts/(classify_changes|test_classify_changes)\.py$)"
)
APP_INPUTS = {
    ".dockerignore",
    "requirements.txt",
    "infra/app/Dockerfile",
    "infra/app/Dockerfile.dockerignore",
}
DB_FIXTURES = {
    "db/init.sql",
    "db/legacy/init-v1.12.sql",
    "infra/database/compose.yml",
    "infra/database/schema-v2.1-roles.sql",
    "infra/database/v2.2/login.sql",
}


def classify(paths):
    selected = set()
    for path in paths:
        if path.lower().endswith((".md", ".rst", ".adoc")):
            continue
        if path in APP_INPUTS or path.startswith(("apps/rag_api/", "apps/rag_shared/")):
            selected.update(APP_SCOPES)
        if path in {"requirements.txt", ".github/workflows/web-ci.yml"} or path.startswith(
            ("apps/ui/", "infra/web/", "infra/reverse-proxy/", "apps/rag_api/adapters/rest/", "apps/rag_api/auth/",
             "apps/rag_api/contracts/", "apps/rag_shared/", ".github/scripts/")
        ) or path == "apps/rag_api/main.py":
            selected.add("web_ci")
        if path in WEB_IMAGE_INPUTS or path.startswith("apps/ui/"):
            selected.update(("web_ci", "web_image"))
        if path in PIPE_IMAGE_INPUTS or path.startswith(("apps/rag_pipeline/", "apps/rag_shared/")):
            selected.update(("pipe_ci", "pipe_image"))
        if PIPE_CI_PATHS.match(path):
            selected.add("pipe_ci")
        if path in DB_FIXTURES:
            selected.update(("app_ci", "rag_ci"))
        if path.startswith(("infra/app/", "infra/rehearsal/fixtures/", ".github/scripts/")) or path == ".github/workflows/app-ci.yml":
            selected.add("app_ci")
        if path.startswith(("tests/", "scripts/", "apps/pipeline/", "apps/rag_pipeline/", ".github/scripts/")) or path in {
            "pytest.ini", ".github/workflows/rag-ci.yml",
        }:
            selected.add("rag_ci")
    return selected


def changed_paths(base, head):
    for commit in (base, head):
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or commit == "0" * 40:
            raise ValueError("Cannot classify changes without both Git commits")
    # Include both sides of a rename, so moving a runtime file outside its
    # previous path still validates the service that lost it.
    paths = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"])
    return os.fsdecode(paths).split("\0")[:-1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    args = parser.parse_args()
    paths = changed_paths(args.base, args.head)
    selected = classify(paths)
    results = [f"{scope}={'true' if scope in selected else 'false'}" for scope in SCOPES]
    print(f"Classified {len(paths)} changed path(s): {', '.join(results)}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write("\n".join(results) + "\n")


if __name__ == "__main__":
    main()
