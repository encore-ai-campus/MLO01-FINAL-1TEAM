import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_pull_deploy import cd


class AuthenticationTest(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = Path(self.temp.name)
        self.runtime = cd.Runtime(self.app)
        self.token = self.app / "cd" / "gh-token"
        self.token.parent.mkdir()
        self.token.write_text("test-token\n")
        self.token.chmod(0o600)

    def test_credential_links_and_wrong_owner_rejected(self):
        alias = self.app / "alias"
        alias.hardlink_to(self.token)
        with self.assertRaises(RuntimeError):
            cd.deployment_token(self.app)
        self.token.unlink()
        self.token.symlink_to(alias)
        with self.assertRaises(RuntimeError):
            cd.deployment_token(self.app, optional=True)
        self.token.unlink()
        alias.rename(self.token)
        with patch.object(cd.os, "geteuid", return_value=self.token.stat().st_uid + 1):
            with self.assertRaises(RuntimeError):
                cd.deployment_token(self.app)

    @patch.object(cd, "command")
    def test_gh_receives_token(self, command):
        self.runtime.run(["gh", "attestation", "verify"])
        env = command.call_args.kwargs["env"]
        self.assertEqual(env["GH_TOKEN"], "test-token")
        self.assertNotIn("GH_TOKEN", self.runtime.env)

    @patch.object(cd, "command")
    def test_docker_does_not_receive_token(self, command):
        self.runtime.run(["docker", "pull"])
        env = command.call_args.kwargs["env"]
        self.assertNotIn("GH_TOKEN", env)

    @patch.object(cd, "command")
    def test_missing_token_blocks_gh(self, command):
        self.token.unlink()
        with self.assertRaises(FileNotFoundError):
            self.runtime.run(["gh", "attestation", "verify"])
        command.assert_not_called()

    @patch.object(cd, "urlopen")
    def test_actions_uses_private_credential_without_redirect_forwarding(self, open_url):
        open_url.return_value = io.BytesIO(b'{"workflow_runs":[]}')
        with self.assertRaisesRegex(RuntimeError, "No successful"):
            self.runtime.candidate({"sha": "1" * 40, "digest": "sha256:" + "a" * 64})
        request = open_url.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertNotIn("Authorization", request.headers)
        self.assertNotIn("test-token", request.full_url)
        self.assertNotIn("GH_TOKEN", self.runtime.env)

    @patch.object(cd, "urlopen", side_effect=OSError("denied"))
    def test_api_denial_does_not_retry_anonymously(self, open_url):
        with self.assertRaises(OSError):
            self.runtime.candidate({"sha": "1" * 40, "digest": "sha256:" + "a" * 64})
        open_url.assert_called_once()

    @patch.object(cd, "urlopen")
    def test_private_file_required_if_present(self, open_url):
        self.token.chmod(0o640)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            self.runtime.candidate({"sha": "1" * 40, "digest": "sha256:" + "a" * 64})
        open_url.assert_not_called()

    @patch.object(cd, "urlopen")
    def test_public_lookup_without_file_does_not_authorize_attestation(self, open_url):
        self.token.unlink()
        open_url.return_value = io.BytesIO(b'{"workflow_runs":[]}')
        with self.assertRaisesRegex(RuntimeError, "No successful"):
            self.runtime.candidate({"sha": "1" * 40, "digest": "sha256:" + "a" * 64})
        self.assertIsNone(open_url.call_args.args[0].get_header("Authorization"))

    @patch.object(cd, "command")
    def test_registry_store_is_scoped_and_not_retried(self, command):
        folder = self.token.parent / "ghcr"
        folder.mkdir(mode=0o700)
        config = folder / "config.json"
        config.write_text("{}")
        config.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "Missing GHCR"):
            self.runtime.run(["docker", "pull"])
        command.assert_not_called()
        config.write_text('{"auths":{"ghcr.io":{"auth":"fixture"}}}')
        for args in (["docker", "buildx"], ["docker", "pull"], ["gh", "attestation"]):
            self.runtime.run(args)
            env = command.call_args.kwargs["env"]
            self.assertEqual(env["DOCKER_CONFIG"], str(folder))
            self.assertEqual("GH_TOKEN" in env, args[0] == "gh")
        self.runtime.run(["docker", "inspect"])
        self.assertNotIn("DOCKER_CONFIG", command.call_args.kwargs["env"])
        self.assertNotIn("DOCKER_CONFIG", self.runtime.env)
        command.reset_mock()
        command.side_effect = RuntimeError("denied")
        with self.assertRaisesRegex(RuntimeError, "denied"):
            self.runtime.run(["docker", "pull"])
        command.assert_called_once()

    @patch.object(cd, "command")
    def test_incomplete_registry_store_blocks_default_fallback(self, command):
        folder = self.token.parent / "ghcr"
        folder.mkdir(mode=0o700)
        with self.assertRaises(FileNotFoundError):
            self.runtime.run(["docker", "pull"])
        config = folder / "config.json"
        config.write_text("{}")
        config.chmod(0o644)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            self.runtime.run(["gh", "attestation"])
        command.assert_not_called()
