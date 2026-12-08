"""Classify the complete Git diff for APP and RAG workflows."""

import argparse
import os
from pathlib import Path
import re
import subprocess


SCOPES = ("app_ci", "rag_ci", "app_image", "web_ci")
APP_SCOPES = {"app_ci", "rag_ci", "app_image"}
DOC_SUFFIXES = (".md", ".rst", ".adoc")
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

# MCP test files and their dependencies. CI runs contract mode only, so app code used only by
# integration (apps/rag_pipeline) is not listed.
MCP_INPUTS = {
    ".github/scripts/classify_changes.py",
    ".github/scripts/test_classify_changes.py",
    ".github/workflows/rag-ci.yml",
    "infra/database/tests/rag_v23_smoke_runtime.py",
    "pytest.ini",
    "requirements.txt",
    "requirements-mcp.txt",
    "scripts/check_mcp.py",
    "tests/fakes.py",
    "tests/fixtures/retrieval_docs.json",
    "tests/integration/conftest.py",
    "tests/integration/integration_common.py",
    "tests/integration/test_api_rate_limits.py",
    "tests/mcp_fixture.py",
    "tests/openapi_check.py",
    "tests/unit/conftest.py",
}


def classify(paths):
    selected = set()
    for path in paths:
        if path.lower().endswith(DOC_SUFFIXES):
            continue
        # Dockerfile.dockerignore re-includes all of apps/ (`!apps/`), so every app folder is in the build context.
        if path in APP_INPUTS or path.startswith("apps/"):
            selected.update(APP_SCOPES)
        if path in {"requirements.txt", ".github/workflows/web-ci.yml"} or path.startswith(
            ("apps/ui/", "infra/web/", "infra/reverse-proxy/", "apps/rag_api/adapters/rest/", "apps/rag_api/auth/",
             "apps/rag_api/contracts/", "apps/rag_shared/", ".github/scripts/")
        ) or path == "apps/rag_api/main.py":
            selected.add("web_ci")
        if path in DB_FIXTURES:
            selected.update(("app_ci", "rag_ci"))
        if path.startswith(("infra/app/", "infra/rehearsal/fixtures/", ".github/scripts/")) or path == ".github/workflows/app-ci.yml":
            selected.add("app_ci")
        if path.startswith(("tests/", "scripts/", ".github/scripts/")) or path in {
            "pytest.ini", ".github/workflows/rag-ci.yml",
        }:
            selected.add("rag_ci")
    return selected


def classify_mcp(paths):
    return any(
        path in MCP_INPUTS or path.startswith(("apps/rag_api/", "apps/rag_shared/", "tests/unit/test_mcp_",
                                              "tests/integration/test_mcp_"))
        for path in paths if not path.lower().endswith(DOC_SUFFIXES)
    )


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
    results.append(f"mcp_ci={str(classify_mcp(paths)).lower()}")
    print(f"Classified {len(paths)} changed path(s): {', '.join(results)}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write("\n".join(results) + "\n")


if __name__ == "__main__":
    main()
