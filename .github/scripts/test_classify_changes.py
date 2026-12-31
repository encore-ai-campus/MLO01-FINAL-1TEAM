from contextlib import chdir
from functools import partial
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import patch

from classify_changes import SCOPES, changed_paths, classify, main


class ChangeScopeTests(TestCase):
    root = Path(__file__).resolve().parents[2]

    def test_login_contract_inputs_do_not_publish(self):
        for path in ("infra/app/compose.yml", "infra/web/compose.yml",
                     "infra/web/verify_web01_tls.py", "infra/web/verify_local_login.py",
                     "infra/web/verify_pack_lock.py",
                     "infra/database/migrations/v2.1/20261223_04_local_auth.sql",
                     ".github/scripts/check_login.py", ".github/scripts/check_login_browser.py"):
            for preview in (True, False):
                scopes = classify([path], preview=preview)
                self.assertIn("web_ci", scopes, path)
                self.assertFalse(any(scope.endswith("_image") for scope in scopes), path)

    def test_management_gateway_and_setup_invalidate_auth_contracts(self):
        for name in ("account_gateway.py", "enrollment_entry.py", "password_setup.py",
                     "static/js/people-request.js", "static/js/password-setup.js"):
            result = classify(["apps/ui/" + name], preview=True)
            self.assertLessEqual({"app_ci", "rag_ci", "web_ci", "web_image", "pipe_ci"}, result)
            self.assertFalse({"app_image", "pipe_image"} & result)

    def test_legacy_app_opt_out_is_narrow_and_pr_only(self):
        from classify_changes import skip_legacy_app
        ui = ["apps/ui/templates/_sidebar.html", "infra/web/tests/test_controls.py"]
        migration = ["infra/database/migrations/v2.1/new.sql", "infra/database/releases/new.json",
                     "infra/database/tests/rehearse-versioned.sh", "infra/database/tests/contracts/new.sh"]
        with patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request"):
            self.assertTrue(skip_legacy_app(ui))
            self.assertTrue(skip_legacy_app(migration))
            current = ["apps/rag_api/main.py", "apps/rag_shared/db_contract_v24.py", "tests/unit/test_api.py"]
            self.assertTrue(skip_legacy_app(current + migration))
            self.assertLessEqual({"app_ci", "app_image", "pipe_ci", "pipe_image", "web_ci", "rag_ci"},
                                 classify(current + migration))
            self.assertFalse(skip_legacy_app([]))
            for other in ("infra/app/pull-deploy.py", "infra/app/tests/rehearse-deploy.sh",
                          "infra/database/compose.yml", "infra/database/schema-v2.1-roles.sql",
                          "infra/rehearsal/fixtures/prepare-local-auth.sql", "db/init.sql",
                          "db/legacy/init-v1.12.sql", "infra/app/Dockerfile", "requirements.txt",
                          ".github/workflows/app-ci.yml", "unknown"):
                self.assertFalse(skip_legacy_app(ui + migration + [other]), other)
        for event in ("push", "merge_group", "workflow_dispatch"):
            with patch.dict(os.environ, GITHUB_EVENT_NAME=event):
                self.assertFalse(skip_legacy_app(ui + migration))
        workflow = (self.root / ".github/workflows/app-ci.yml").read_text(encoding="utf-8")
        gated = [step.splitlines()[0] for step in workflow.split("- name: ")[1:]
                 if "if: needs.scope.outputs.skip_legacy_app != 'true'" in step]
        self.assertEqual(len(gated), 3)
        for version, name in zip(("v1.12", "v2.2", "v2.1"), gated):
            self.assertIn(version, name)

    def test_environment_and_auth_routes_do_not_publish(self):
        for path in (".env.example", "infra/app/.env.example", "infra/database/.env.example",
                     "infra/reverse-proxy/web02-local-auth.conf.example",
                     "infra/reverse-proxy/app01-web02-local-auth.conf.example"):
            self.assertEqual(classify([path]), {"app_ci", "web_ci", "rag_ci", "pipe_ci"}, path)

    def test_first_admin_is_compiled_without_execution(self):
        from verify_inputs import verify
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            path = Path("infra/rehearsal/first_admin/candidate.py")
            path.parent.mkdir(parents=True)
            path.write_text("raise AssertionError", encoding="utf-8")
            verify([path.as_posix()])
            path.write_text("def (", encoding="utf-8")
            with self.assertRaises(SyntaxError):
                verify([path.as_posix()])

    def test_docs_discord_database_policy_and_monitoring_do_not_publish(self):
        for path in ("README.md", "apps/rag_api/README.md", "infra/app/README.md",
                     ".github/workflows/discord-notify.yml",
                     "infra/monitoring/compose.yml"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), set())

    def test_api_shared_and_dependency_changes_validate_both_services(self):
        app_and_web = {"app_ci", "rag_ci", "app_image", "web_ci"}
        self.assertEqual(classify(["apps/rag_api/main.py"]), app_and_web)
        for path in ("apps/rag_shared/processing.py", "requirements.txt"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), app_and_web | {"pipe_ci", "pipe_image"})
        for path in ("apps/pipeline/x.py", "apps/new_app/x.py", "infra/app/Dockerfile", ".dockerignore", "infra/app/Dockerfile.dockerignore"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), {"app_ci", "rag_ci", "app_image"})
        self.assertEqual(classify(["apps/ui/static/ui.js"]), (app_and_web - {"app_image"}) | {"web_image"})
        for path in ("infra/web/Dockerfile", "infra/web/requirements.txt"):
            with self.subTest(path=path):
                self.assertEqual(classify([path]), {"web_ci", "web_image"})
        self.assertEqual(classify(["infra/reverse-proxy/web01.conf"]), {"web_ci"})
        self.assertEqual(classify(["infra/pipeline/Dockerfile.dockerignore"]), {"app_ci", "pipe_ci", "pipe_image"})
        self.assertEqual(classify(["infra/database/migrations/v2.1/20261203_01_rag_v23.sql"]), {"app_ci", "rag_ci", "pipe_ci"})

    def test_web_presentation_preview_preserves_mixed_inputs_and_push(self):
        for path in ("apps/ui/static/css/upmutok.css", "apps/ui/static/js/embed-widget.js",
                     "apps/ui/static/images/a.png"):
            self.assertEqual(classify([path], preview=True), {"web_ci", "web_image"})
            self.assertEqual(classify([path], preview=False), {"web_ci", "web_image"})
            for other in ("apps/rag_api/main.py", "apps/rag_pipeline/main.py", "apps/rag_shared/model.py"):
                self.assertLessEqual(classify([other]), classify([path, other], preview=True))

    def test_ui_push_does_not_publish_app_or_hide_mixed_image_inputs(self):
        for path in ("apps/ui/main.py", "apps/ui/templates/layout.html", "apps/ui/static/js/ui.js"):
            with self.subTest(path=path):
                self.assertEqual(classify([path], preview=False),
                                 {"web_ci", "web_image", "app_ci", "rag_ci", "pipe_ci"})
                for other in ("apps/rag_api/main.py", "apps/rag_pipeline/worker.py",
                              "requirements.txt", "infra/app/Dockerfile"):
                    for pair in ([path, other], [other, path]):
                        self.assertLessEqual({"app_image", "web_image"}, classify(pair, preview=False))

    def test_template_session_contracts_do_not_depend_on_neighbor_changes(self):
        for name in ("layout.html", "_sidebar.html", "groupware.html", "live.html",
                     "partials/document.html", "partials/search.html", "future.html"):
            path = "apps/ui/templates/" + name
            with self.subTest(path=path):
                self.assertLessEqual({"app_ci", "rag_ci", "web_ci", "pipe_ci", "web_image"},
                                     classify([path], preview=True))

    def test_cross_service_contracts(self):
        for path in ("apps/rag_api/auth/login.py", "apps/rag_pipeline/auth.py",
                     "apps/ui/api_client.py", "apps/ui/templates/login.html", "apps/rag_shared/auth_context.py",
                     "apps/ui/templates/_local_login.html", "apps/ui/templates/login_entry.html",
                     "apps/ui/templates/session_unavailable.html", "apps/ui/static/js/ui.js",
                     "apps/ui/templates/account-registration.html", "apps/rag_api/adapters/rest/public.py"):
            self.assertLessEqual({"app_ci", "rag_ci", "web_ci", "pipe_ci"}, classify([path], preview=True))
        self.assertIn("pipe_ci", classify(["tests/unit/test_package_boundary.py"]))
        self.assertIn("pipe_ci", classify(["infra/reverse-proxy/web01-pipe-intake.conf.example"]))
        self.assertIn("app_ci", classify(["infra/reverse-proxy/app01.conf"]))
        self.assertEqual(classify([".github/scripts/discord_channels.py"], preview=True), set())
        self.assertIn("app_ci", classify([".github/scripts/unknown.py"], preview=True))

    def test_publication_workflow_changes_only_validate_images(self):
        self.assertEqual(classify([".github/workflows/container-publish.yml"]), {"web_ci", "pipe_ci"})
        self.assertEqual(classify([".github/workflows/web-ci.yml"]), {"web_ci"})
        self.assertEqual(classify([".github/workflows/pipeline-ci.yml"]), {"pipe_ci"})

    def test_changes_outside_the_image_run_only_relevant_checks(self):
        self.assertEqual(classify(["infra/app/pull-deploy.py"]), {"app_ci"})
        self.assertEqual(classify(["tests/unit/test_processing.py"]), {"rag_ci"})
        self.assertEqual(classify(["apps/rag_pipeline/worker.py"]), {"app_ci", "rag_ci", "app_image", "pipe_ci", "pipe_image"})
        self.assertEqual(classify(["db/legacy/init-v1.12.sql"]), {"app_ci", "rag_ci", "pipe_ci"})
        self.assertEqual(classify([".github/workflows/app-ci.yml", ".github/workflows/rag-ci.yml"]),
                         {"app_ci", "rag_ci"})

    def test_retargeted_pr_rechecks_the_merge_without_path_filters(self):
        for service in ("app", "rag", "web", "pipeline", "database"):
            workflow = (self.root / f".github/workflows/{service}-ci.yml").read_text(encoding="utf-8")
            trigger = workflow.split("  pull_request:\n", 1)[1].split("\n  push:", 1)[0]
            with self.subTest(service=service):
                self.assertIn("types: [opened, synchronize, reopened, edited]", trigger)
                self.assertNotIn("paths:", trigger)
                self.assertNotIn("paths-ignore:", trigger)
                self.assertIn("merge_group:", workflow)

    def test_app_workflow_starts_for_db_fixture_and_classifier_pushes(self):
        workflow = (self.root / ".github/workflows/app-ci.yml").read_text(encoding="utf-8")
        push = workflow.split("  push:\n", 1)[1].split("  merge_group:", 1)[0]
        self.assertIn("- '**'", push)
        self.assertNotIn("paths-ignore:", push)
        for path in ("db/init.sql", "db/legacy/init-v1.12.sql", "infra/database/compose.yml",
                     "infra/database/schema-v2.1-roles.sql", "infra/database/v2.2/login.sql",
                     ".github/scripts/classify_changes.py", ".github/scripts/test_classify_changes.py"):
            with self.subTest(path=path):
                expected = {"app_ci", "rag_ci", "pipe_ci"}
                if path.startswith(".github/"):
                    expected.add("web_ci")
                self.assertEqual(classify([path]), expected)

    def test_dockerfile_copy_and_context_allowlist_are_covered(self):
        app_dir = self.root / "infra/app"
        dockerfile = (app_dir / "Dockerfile").read_text(encoding="utf-8")
        self.assertEqual([line for line in dockerfile.splitlines() if line.startswith("COPY ")],
                         ["COPY requirements.txt .", "COPY apps/rag_api ./apps/rag_api",
                          "COPY apps/rag_shared ./apps/rag_shared",
                          "COPY apps/rag_pipeline ./apps/rag_pipeline"])
        assets = [line.split() for line in dockerfile.splitlines() if line.startswith("ADD ")]
        allowed_assets = {"tokenizer.json", "LICENSE", "LICENSE-OpenMDW-1.1", "NOTICE", "THIRD_PARTY_NOTICES.md"}
        source = "https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/"
        self.assertEqual(len(assets), len(allowed_assets))
        self.assertEqual({url.rsplit("/", 1)[-1] for _, _, url, _ in assets}, allowed_assets)
        for _, checksum, url, destination in assets:
            with self.subTest(asset=url):
                self.assertRegex(checksum, r"^--checksum=sha256:[a-f0-9]{64}$")
                filename = url.rsplit("/", 1)[-1]
                self.assertEqual(url, source + filename)
                self.assertEqual(destination, "/app/model/" + filename)
        allow = {line.removeprefix("!") for line in
                 (app_dir / "Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
                 if line.startswith("!")}
        self.assertEqual(allow, {"requirements.txt", "apps/", "apps/rag_api/", "apps/rag_api/**",
                                 "apps/rag_shared/", "apps/rag_shared/**", "apps/rag_pipeline/", "apps/rag_pipeline/**"})

    def test_contract_jobs_use_complete_diff_and_reuse_scope(self):
        from classify_changes import contract_jobs, CONTRACT_JOBS
        cases = {
            "infra/monitoring/render.py": {"monitoring"},
            "infra/dns/README.md": {"monitoring"},
            "infra/database/migrations/v2.1/001.sql": {"release_contract"},
            "infra/database/release_policy.py": {"release_contract"},
            ".github/workflows/release.yml": {"release_contract", "deployment_contract"},
            ".github/scripts/discord_channels.py": {"discord", "deployment_contract"},
            ".github/scripts/discord_deployment.py": {"discord", "deployment_contract"},
            ".github/workflows/discord-notify.yml": {"discord"},
            ".github/workflows/database-cd.yml": {"deployment_contract"},
            ".github/workflows/discord-deployment.yml": {"discord", "deployment_contract"},
            ".github/tests/test_discord_deployment.py": {"discord", "deployment_contract"},
            "requirements.txt": {"release_contract"},
            ".github/tests/test_discord_comment.py": {"discord"},
            ".github/scripts/ci_diff.py": set(CONTRACT_JOBS),
            "infra/plane-notify/relay.py": set(),
        }
        for path, jobs in cases.items():
            with self.subTest(path=path):
                self.assertEqual(contract_jobs([path]), jobs)
        self.assertEqual(contract_jobs([f"docs/{i}.md" for i in range(3100)] + list(cases)[:6]),
                         set(CONTRACT_JOBS))
        workflow = (self.root / ".github/workflows/app-ci.yml").read_text(encoding="utf-8")
        self.assertIn("CHECK_CONTRACT_INPUTS: '1'", workflow)
        for name in CONTRACT_JOBS:
            self.assertIn(f"needs.scope.outputs.{name} == 'true'", workflow)
            self.assertIn(f"steps.scope.outputs.{name}", workflow)

    def test_discord_card_only_and_mixed_pr(self):
        from classify_changes import contract_jobs
        for name in ("discord_cards.py", "discord_events.py", "discord_channels.py", "discord_deployment.py"):
            path = ".github/scripts/" + name
            self.assertEqual(contract_jobs([path]), {"discord", "deployment_contract"})
            self.assertEqual(classify([path], preview=True), set())
            self.assertIn("app_ci", classify([path, "apps/rag_api/main.py"], preview=True))
            self.assertIn("app_ci", classify([path], preview=False))

    def test_runtime_dependencies_reach_consumers(self):
        for path in ("apps/rag_api/documents/service.py", "apps/rag_pipeline/ingestion.py",
                     "apps/rag_pipeline/main.py", "apps/rag_pipeline/intake_store.py"):
            self.assertIn("web_ci", classify([path], preview=True))
        for path in ("tests/fakes.py", "tests/unit/asgi_client.py"):
            self.assertIn("pipe_ci", classify([path]))
        for path in ("infra/database/tests/verify-v24-image-contracts.py",
                     "infra/database/tests/rehearse-versioned.sh", "infra/database/migrate_v21.py"):
            self.assertEqual(classify([path]), {"app_ci", "rag_ci", "pipe_ci"})
        self.assertLessEqual({"web_ci", "app_ci", "pipe_ci", "rag_ci"},
                             classify(["apps/ui/main.py"], preview=True))

    def test_input_checks_only_parse_static_files(self):
        from verify_inputs import kind, verify
        self.assertEqual(kind("infra/terraform/web.tf"), "terraform")
        self.assertEqual(kind("infra/ansible/roles/web/tasks/main.yml"), "ansible")
        self.assertEqual(kind("infra/iac/ansible-vm/tasks/verify.yml"), "ansible")
        self.assertIsNone(kind(".github/workflows/web-ci.yml"))
        self.assertEqual(kind("docs/cicd/README.md"), "docs")
        with patch("verify_inputs.subprocess.run") as run, patch.object(Path, "exists", return_value=True), \
                patch.object(Path, "read_bytes", return_value=b"---"):
            verify(["infra/ansible/site.yml", "infra/terraform/web.tf"])
            self.assertEqual([c.args[0][0] for c in run.call_args_list], ["ruby", "terraform"])
            self.assertTrue(all(c.kwargs["check"] for c in run.call_args_list))
        with patch.object(Path, "read_bytes", return_value=b"<<<<<<< main"):
            with self.assertRaises(ValueError):
                verify(["README.md"])

    def test_mixed_change_still_builds_the_image(self):
        self.assertEqual(classify(["README.md", "apps/rag_api/main.py",
                                   ".github/workflows/discord-notify.yml"]), {"app_ci", "rag_ci", "app_image", "web_ci"})

    def test_missing_base_does_not_silently_skip_checks(self):
        with self.assertRaises(ValueError):
            changed_paths("0" * 40, "a" * 40)


    def test_mcp_is_an_independent_ci_output(self):
        cases = {
            "apps/ui/static/ui.js": (True, True, False, True, True, False, False, False),
            "requirements-mcp.txt": (False, False, False, False, False, False, False, True),
            "requirements.txt": (True, True, True, True, False, True, True, True),
            "apps/rag_api/README.md": (False, False, False, False, False, False, False, False),
            "docs/api/mcp.md": (False, False, False, False, False, False, False, False),
            "apps/rag_api/main.py": (True, True, True, True, False, False, False, True),
            "apps/rag_shared/auth_context.py": (True, True, True, True, False, True, True, True),
            "apps/rag_pipeline/pack_store.py": (True, True, True, False, False, True, True, False),
            "tests/unit/test_mcp_transport.py": (False, True, False, False, False, False, False, True),
            "tests/integration/conftest.py": (False, True, False, False, False, True, False, True),
            "tests/unit/conftest.py": (False, True, False, False, False, True, False, True),
            "tests/mcp_fixture.py": (False, True, False, False, False, False, False, True),
            "pytest.ini": (False, True, False, False, False, True, False, True),
            "scripts/check_mcp.py": (False, True, False, False, False, False, False, True),
            ".github/workflows/rag-ci.yml": (False, True, False, False, False, False, False, True),
            "infra/monitoring/compose.yml": (False, False, False, False, False, False, False, False),
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "scope"
            for changed, expected in cases.items():
                with (
                    self.subTest(changed=changed),
                    patch("sys.argv", ["classify_changes.py", "base", "head"]),
                    patch("classify_changes.changed_paths", return_value=[changed]),
                    patch("classify_changes.comparison_base", return_value="base"),
                    patch.dict(os.environ, GITHUB_OUTPUT=str(output)),
                ):
                    output.write_text("")
                    main()
                    self.assertEqual(
                        output.read_text().splitlines(),
                        [f"{scope}={str(value).lower()}" for scope, value in zip((*SCOPES, "mcp_ci"), expected)],
                    )


class IntegrationHistoryTests(TestCase):
    """Build real local histories. No fetch, credentials or live branch required."""

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
             "-c", "commit.gpgsign=false", *args], text=True,
        ).strip()

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(directory))
        self.git("init", "-q", "-b", "dev")
        for name in ("apps/rag_pipeline/worker.py", "apps/rag_api/main.py"):
            path = Path(name)
            path.parent.mkdir(parents=True)
            path.write_text(name, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "topic")
        self.git("mv", "apps/rag_pipeline/worker.py", "outside.py")
        self.git("rm", "-q", "apps/rag_api/main.py")
        Path("requirements.txt").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "move, delete and add")
        self.git("switch", "-q", "dev")
        Path("apps/ui").mkdir()
        Path("apps/ui/main.py").touch()
        self.git("add", ".")
        self.git("commit", "-qm", "target advanced")
        self.base = self.git("rev-parse", "HEAD")

    def assert_push_scope(self):
        paths = changed_paths(self.base, self.git("rev-parse", "HEAD"))
        self.assertCountEqual(paths, ["apps/rag_pipeline/worker.py", "outside.py",
                                      "apps/rag_api/main.py", "requirements.txt"])
        self.assertEqual(classify(paths, preview=False), set(SCOPES) - {"web_image"})

    def test_merge_after_updating_topic_with_dev(self):
        self.git("switch", "-q", "topic")
        self.git("merge", "-q", "--no-edit", "dev")
        self.git("switch", "-q", "dev")
        self.git("merge", "-q", "--no-ff", "--no-edit", "topic")
        self.assert_push_scope()

    def test_rebased_push(self):
        self.git("rebase", "-q", "dev", "topic")
        self.git("switch", "-q", "dev")
        self.git("merge", "-q", "--ff-only", "topic")
        self.assert_push_scope()

    def test_squashed_push(self):
        self.git("merge", "-q", "--squash", "topic")
        self.git("commit", "-qm", "squash")
        self.assert_push_scope()

    def test_unavailable_commit_is_not_an_empty_diff(self):
        capture = partial(subprocess.check_output, stderr=subprocess.PIPE)
        with patch("subprocess.check_output", capture), self.assertRaises(subprocess.CalledProcessError):
            changed_paths("e" * 40, self.base)
