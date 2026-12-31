"""Classify the complete Git diff for APP and RAG workflows."""

import argparse
import os
from pathlib import Path
import re

from ci_diff import changed_paths, comparison_base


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
    r"\.github/scripts/(classify_changes|test_classify_changes|ci_diff|test_ci_diff)\.py$)"
)
APP_INPUTS = {
    ".dockerignore",
    "requirements.txt",
    "infra/app/Dockerfile",
    "infra/app/Dockerfile.dockerignore",
}
DB_FIXTURES = {
    "infra/database/migrate_v21.py",
    "infra/database/migration-verify.sql",
    "infra/database/v23-cutover-readiness.sql",
    "infra/database/tests/rehearse-versioned.sh",
    "infra/database/tests/start-fixture.sh",
    "infra/database/tests/rehearse-app-grants.py",
    "infra/database/tests/rehearse-local-auth.py",
    "infra/database/tests/verify-v24-app-container.sh",
    "infra/database/tests/verify-v24-image-contracts.py",
    "infra/database/tests/verify_deployment_safety.py",
    "db/init.sql",
    "db/legacy/init-v1.12.sql",
    "infra/database/compose.yml",
    "infra/database/schema-v2.1-roles.sql",
    "infra/database/v2.2/login.sql",
}

# MCP test files and their dependencies. CI runs contract mode only, so app code used only by
# integration (apps/rag_pipeline) is not listed.
MCP_INPUTS = {
    ".github/scripts/ci_diff.py", ".github/scripts/test_ci_diff.py",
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
# Keep cross-service validation separate from image publication.
WEB_ASSET = re.compile(r"^apps/ui/(static/(css|images)/.+\.(?:css|png|jpe?g|svg|webp|gif|ico)|static/js/embed-widget\.js)$")
NOTIFY_ONLY = re.compile(r"\.github/scripts/discord_[^/]+\.py")
# Changes to registration can cross the WEB gateway, APP, DB and identity worker.
# These are test inputs only. Packaging still follows the Docker inputs below.
REGISTRATION_INPUTS = (
    "apps/ui/account_gateway.py", "apps/ui/enrollment_entry.py", "apps/ui/password_setup.py",
    "apps/ui/static/js/people-request.js", "apps/ui/static/js/password-setup.js",
    "apps/ui/static/js/people-center.js", "apps/ui/static/js/onboarding.js",
    "apps/ui/static/js/onboarding-profile.js",
    "apps/ad_worker/login_id.py", "apps/ad_worker/onboarding.py",
)
AUTH_INPUTS = ("apps/rag_api/auth/", "apps/rag_shared/auth_context.py",
               *REGISTRATION_INPUTS, "infra/database/proposals/local-auth/",
               "infra/reverse-proxy/web01-local-auth", "infra/reverse-proxy/web02-local-auth",
               "infra/reverse-proxy/app01-web02-local-auth",
               "apps/rag_pipeline/auth.py", "apps/ui/static/login/",
               # Templates share layouts, account state, role checks and session cookies.
               "apps/ui/templates/", "apps/ui/static/js/ui.js",
               "apps/ui/api_client.py", "apps/ui/main.py", "apps/rag_api/adapters/rest/public.py",
               "apps/rag_api/adapters/rest/deps.py")


def settings_contract(paths):
    """The current settings API imports APP, shared and PIPE code, not the frozen backends."""
    return any(
        not path.lower().endswith(DOC_SUFFIXES) and (
            path.startswith(("apps/rag_api/", "apps/rag_pipeline/", "apps/rag_shared/",
                             "infra/database/migrations/v2.1/", "infra/database/proposals/local-auth/",
                             "tests/integration/",
                             ".github/scripts/", "infra/rehearsal/fixtures/"))
            or path in {"db/init.sql", "requirements.txt", "pytest.ini", "tests/conftest.py",
                        "tests/fakes.py", "tests/openapi_check.py", "tests/integration_accounts.py",
                        "infra/database/releases/rag-v2.4.prepare.sql",
                        "infra/database/tests/start-fixture.sh", "infra/database/compose.yml",
                        "infra/database/schema-v2.1-roles.sql", ".github/workflows/rag-ci.yml",
                        "apps/ui/static/js/pack-switch.js", "apps/ui/templates/admin_settings.html"}
        ) for path in paths if not NOTIFY_ONLY.fullmatch(path)
    )


def classify(paths, *, preview=None):
    if preview is None:
        preview = os.environ.get("GITHUB_EVENT_NAME") == "pull_request"
    selected = set()
    for path in paths:
        if path.lower().endswith(DOC_SUFFIXES):
            continue
        if preview and NOTIFY_ONLY.fullmatch(path):
            # Both notification contracts cover the shared Discord modules.
            continue
        if path.startswith(AUTH_INPUTS) or path in {
            ".env.example", "infra/app/.env.example", "infra/database/.env.example",
        }:
            selected.update(("app_ci", "rag_ci", "web_ci", "pipe_ci"))
        elif WEB_ASSET.fullmatch(path):
            selected.update(("web_ci", "web_image"))
            continue
        if path.startswith(("infra/database/migrations/", "infra/database/tests/contracts/")):
            selected.update(("app_ci", "rag_ci", "pipe_ci"))
        if path.startswith(("infra/reverse-proxy/app01", "infra/reverse-proxy/web01-local-auth")):
            selected.add("app_ci")
        if path.startswith(("infra/reverse-proxy/pipe01", "infra/reverse-proxy/web01-pipe")):
            selected.add("pipe_ci")
        if path in {"tests/unit/test_package_boundary.py", "tests/unit/conftest.py", "pytest.ini",
                    "tests/fakes.py", "tests/unit/asgi_client.py"}:
            selected.add("pipe_ci")
        if path.startswith("infra/pipeline/Dockerfile"):
            # APP CI additionally builds PIPE for the upgrade rehearsal.
            selected.add("app_ci")
        if path.startswith(("apps/ui/", "apps/ad_worker/")):
            # WEB and AD can require APP tests but neither is in the APP image context.
            selected.update(("app_ci", "rag_ci"))
        elif path in APP_INPUTS or path.startswith("apps/"):
            selected.update(APP_SCOPES)
        if path in {"requirements.txt", ".github/workflows/web-ci.yml", "infra/app/compose.yml",
                    "infra/database/migrations/v2.1/20261223_04_local_auth.sql"} or path.startswith(
            ("apps/ui/", "infra/web/", "infra/reverse-proxy/", "apps/rag_api/",
             "apps/rag_shared/", ".github/scripts/")
        ) or path in {"apps/rag_pipeline/main.py", "apps/rag_pipeline/ingestion.py",
                      "apps/rag_pipeline/intake_store.py"}:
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


CONTRACT_JOBS = ("monitoring", "release_contract", "discord", "deployment_contract")


def skip_legacy_app(paths):
    """Legacy images use archived code, not the current apps or test suite.

    Keep all rehearsals on pushes, unknown paths and mixed changes involving
    the deployer, build recipes, DB bootstrap or legacy SQL fixtures.
    """
    independent = (
        "apps/ui/", "apps/rag_api/", "apps/rag_shared/", "apps/rag_pipeline/",
        "tests/", "infra/web/", "infra/database/migrations/v2.1/",
        "infra/database/releases/", "infra/database/tests/contracts/",
    )
    files = {
        # The archived consumers use infra/app/compose.yml and the DB fixtures.
        # WEB02 overlays and reverse proxy examples are checked by WEB CI.
        "infra/app/compose.web02-local.yml", "infra/reverse-proxy/README.md",
        "infra/reverse-proxy/app01-internal-tls.conf.example",
        "infra/reverse-proxy/app01-web02-local-auth.conf.example",
        "infra/reverse-proxy/web01-local-auth.conf.example",
        "infra/reverse-proxy/web02-local-auth.conf.example",
        "infra/database/README.md", "infra/database/migration-verify.sql",
        "infra/database/tests/rehearse-local-auth.py",
        "infra/database/tests/rehearse-successors.py",
        "infra/database/tests/rehearse-versioned.sh",
    }
    return os.environ.get("GITHUB_EVENT_NAME") == "pull_request" and bool(paths) and all(
        path.startswith(independent) or path in files
        or (path.startswith(("doc/", "docs/")) and path.lower().endswith(DOC_SUFFIXES))
        for path in paths
    )


def contract_jobs(paths):
    """Select read-only PR checks, including both sides of moves beyond any API page."""
    selected = set()
    for path in paths:
        if path in {".github/scripts/classify_changes.py", ".github/scripts/test_classify_changes.py",
                    ".github/scripts/ci_diff.py", ".github/scripts/test_ci_diff.py",
                    ".github/workflows/app-ci.yml"}:
            return set(CONTRACT_JOBS)
        if path.startswith(("infra/monitoring/", "infra/dns/")) or path == ".github/workflows/monitoring-ci.yml":
            selected.add("monitoring")
        if path.startswith(("infra/release/", "infra/database/releases/", "infra/database/migrations/")) or path in {
            "infra/database/release_policy.py", "infra/database/apply-db-release.py",
            "requirements.txt", ".gitattributes",
            "infra/database/tests/check_migration_plan.py", "infra/database/tests/test_v23_increment.py",
            ".github/workflows/release-contract-ci.yml",
        }:
            selected.add("release_contract")
        if NOTIFY_ONLY.fullmatch(path):
            selected.update(("discord", "deployment_contract"))
        if path.startswith((".github/workflows/discord-", ".github/tests/test_discord_")):
            selected.add("discord")
        if path in {".github/workflows/release.yml", ".github/workflows/release-approval.yml",
                    ".github/workflows/release-receipts.yml"}:
            selected.update(("release_contract", "deployment_contract"))
        if path in {".github/workflows/deployment-notification-ci.yml",
                    ".github/workflows/discord-deployment.yml", ".github/tests/test_discord_deployment.py",
                    ".github/workflows/database-cd.yml", ".github/workflows/monitoring-cd.yml"}:
            selected.add("deployment_contract")
    return selected


def plane_cards(paths):
    return any(path.startswith("infra/plane-notify/") or
               path in {".github/workflows/plane-notify-ci.yml", ".github/scripts/check_plane_cards.sh"}
               for path in paths)


def classify_mcp(paths):
    return any(
        path in MCP_INPUTS or path.startswith(("apps/rag_api/", "apps/rag_shared/", "tests/unit/test_mcp_",
                                              "tests/integration/test_mcp_"))
        for path in paths if not path.lower().endswith(DOC_SUFFIXES)
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("base")
    parser.add_argument("head")
    args = parser.parse_args()
    base = comparison_base(args.base, args.head)
    paths = changed_paths(base, args.head)
    selected = classify(paths)
    auxiliary = os.environ.get("CHECK_AUXILIARY_INPUTS") == "1"
    settings = auxiliary and settings_contract(paths)
    if settings:
        selected.add("rag_ci")
    results = [f"{scope}={'true' if scope in selected else 'false'}" for scope in SCOPES]
    results.append(f"mcp_ci={str(classify_mcp(paths)).lower()}")
    print(f"{base}..{args.head} Classified {len(paths)} changed path(s): {', '.join(results)}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as stream:
            if auxiliary:
                results.append(f"settings_ci={str(settings).lower()}")
                deploy = any(p.startswith("infra/app/") and not p.endswith(DOC_SUFFIXES)
                             and p != "infra/app/compose.web02-local.yml" for p in paths)
                results.append(f"deploy_tests={str(deploy).lower()}")
                results.append(f"plane_cards={str(plane_cards(paths)).lower()}")
            if os.environ.get("CHECK_CONTRACT_INPUTS") == "1":
                results.append(f"skip_legacy_app={str(skip_legacy_app(paths)).lower()}")
                jobs = contract_jobs(paths)
                for name in CONTRACT_JOBS:
                    results.append(f"{name}={str(name in jobs).lower()}")
                print("PR contract jobs:", sorted(jobs))
            stream.write("\n".join(results) + "\n")
    if os.environ.get("CHECK_AUXILIARY_INPUTS") == "1":
        from verify_inputs import verify
        verify(paths)


if __name__ == "__main__":
    main()
