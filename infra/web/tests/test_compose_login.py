"""Check entry protection and LOCAL activation as independent Compose inputs."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

from ui.main import create_app


WEB = Path(__file__).resolve().parents[1]


class ComposeLoginTest(unittest.TestCase):
    def test_ui_passes_independent_login_flags_through_base_and_tls(self):
        def ui_env(name):
            return yaml.safe_load((WEB / name).read_text(encoding="utf-8"))["services"]["ui"]["environment"]

        base = ui_env("compose.yml")
        tls = ui_env("compose.internal-tls.yml")
        for name in ("WEB_LOGIN_REQUIRED", "WEB_LOCAL_LOGIN_ENABLED"):
            with self.subTest(name=name):
                self.assertEqual(base[name], "${" + name + ":-false}")
                self.assertNotIn(name, tls)

    def test_login_requirement_does_not_enable_local_or_weaken_official_site(self):
        for host, flag, required in (
            ("web.test", "false", False),
            ("web.test", "true", True),
            ("officemanlab.com", "false", True),
        ):
            env = {"WEB_LOGIN_REQUIRED": flag, "WEB_LOCAL_LOGIN_ENABLED": "false"}
            with self.subTest(host=host, flag=flag), patch.dict(os.environ, env, clear=True):
                app = create_app(public_origin="https://" + host, api_origin="https://app.test")
                self.assertIs(app.state.login_required, required)
                self.assertFalse(app.state.local_login_enabled)
