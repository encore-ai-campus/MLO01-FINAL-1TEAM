"""Classify the complete Git diff for APP and RAG workflows."""

import argparse
import os
from pathlib import Path
import re
import subprocess


SCOPES = ("app_ci", "rag_ci", "app_image", "web_ci", "web_image", "pipe_ci", "pipe_image")
APP_SCOPES = {"app_ci", "rag_ci", "app_image"}
DOC_SUFFIXES = (".md", ".rst", ".adoc")

WEB_IMAGE_INPUTS = {
    "infra/web/Dockerfile", "infra/web/Dockerfile.dockerignore", "infra/web/requirements.txt",
}
PIPE_IMAGE_INPUTS = {
    "requirements.txt", "infra/pipeline/Dockerfile", "infra/pipeline/Dockerfile.dockerignore",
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


# WEB copies apps/ui. APP copies only rag_api, rag_shared and rag_pipeline.
# Limit this exception to previews: protected push publication stays unchanged.
WEB_ASSET = re.compile(r"^apps/ui/(static/(css|images)/.+\.(?:css|png|jpe?g|svg|webp|gif|ico)|static/js/embed-widget\.js|templates/.*\.html)$")
NOTIFY_ONLY = {".github/scripts/discord_channels.py", ".github/scripts/discord_deployment.py"}
AUTH_INPUTS = ("apps/rag_api/auth/", "apps/rag_shared/auth_context.py",
               "apps/rag_pipeline/auth.py", "apps/ui/static/login/",
               "apps/ui/templates/login", "apps/ui/templates/_local_login", "apps/ui/templates/session",
               "apps/ui/templates/account", "apps/ui/templates/_account", "apps/ui/static/js/ui.js",
               "apps/ui/api_client.py", "apps/rag_api/adapters/rest/public.py",
               "apps/rag_api/adapters/rest/deps.py")


def classify(paths, *, preview=None):
    if preview is None:
        preview = os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
    selected = set()
    for path in paths:
        if path.lower().endswith(DOC_SUFFIXES):
            continue
        if preview and path in NOTIFY_ONLY:
            # Dedicated notification workflows cover these two modules.
            continue
        if path.startswith(AUTH_INPUTS):
            selected.update(("app_ci", "rag_ci", "web_ci", "pipe_ci"))
        elif preview and WEB_ASSET.fullmatch(path):
            selected.update(("web_ci", "web_image"))
            continue
        if path.startswith(("infra/database/migrations/", "infra/database/tests/contracts/")):
            selected.update(("app_ci", "rag_ci", "pipe_ci"))
        if path.startswith(("infra/reverse-proxy/app01", "infra/reverse-proxy/web01-local-auth")):
            selected.add("app_ci")
        if path.startswith(("infra/reverse-proxy/pipe01", "infra/reverse-proxy/web01-pipe")):
            selected.add("pipe_ci")
        if path in {"tests/unit/test_package_boundary.py", "tests/unit/conftest.py", "pytest.ini"}:
            selected.add("pipe_ci")
        if path.startswith("infra/pipeline/Dockerfile"):
            # APP CI additionally builds PIPE for the upgrade rehearsal.
            selected.add("app_ci")
        if path in APP_INPUTS or path.startswith("apps/"):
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
        if path == ".github/workflows/container-publish.yml":
            selected.update(("web_ci", "pipe_ci"))
        if path == ".github/workflows/pipeline-ci.yml" or PIPE_CI_PATHS.match(path):
            selected.add("pipe_ci")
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
    if os.environ.get("CHECK_AUXILIARY_INPUTS") == "1":
        from verify_inputs import verify
        verify(paths)


if __name__ == "__main__":
    main()
