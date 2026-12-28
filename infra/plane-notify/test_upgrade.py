"""Exercise upgrade and rollback in a disposable tree with no system service access."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.app = self.root / "relay.py"
        self.app.write_text("old")
        self.stage = self.root / "candidate"
        self.stage.mkdir()
        (self.stage / "relay.py").write_text("new")
        (self.stage / "discord_cards.py").write_text("new cards")
        for name in ("relay.env", "recipients.env", "plane-notify.service.d/60-recipients.conf"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text("fixture")

        # Run only configure_routes, restricted to file tools and mock functions.
        source = Path(__file__).with_name("agent01.sh").read_text()
        function = source.split("configure_routes() {", 1)[1].split('\ncase "', 1)[0]
        tools = self.root / "bin"
        tools.mkdir()
        for command in ("flock", "mktemp", "install", "rm", "rmdir", "cp", "mv"):
            (tools / command).symlink_to(shutil.which(command))
        mock = tools / "systemctl"
        mock.write_text("""#!/bin/bash
echo "$*" >> "$ROOT/log"
case "$1" in
    is-active)
        [[ $SCENARIO != stopped ]] || exit 3
        [[ $SCENARIO != unknown ]] || exit 4
        [[ $SCENARIO != stopping || ! -e "$ROOT/validated" ]] ;;
    restart)
        version=$(<"$ROOT/relay.py")
        echo "$version" >> "$ROOT/starts"
        [[ $SCENARIO != failed || $version == old ]] ;;
    daemon-reload) : ;;
    *) exit 2 ;;
esac
""")
        mock.chmod(0o700)
        self.script = r"""
set -euo pipefail
etc=$ROOT
drop=$ROOT/plane-notify.service.d
app=$ROOT/relay.py
systemd-run() { : > "$ROOT/validated"; }
health() { [[ $SCENARIO != unhealthy ]]; }
sleep() { :; }
configure_routes() {""" + function + "\nconfigure_routes upgrade\n"

    def upgrade(self, scenario, success, starts):
        result = subprocess.run(["/bin/bash", "-c", self.script], cwd=self.stage, timeout=10,
                                env={"ROOT": str(self.root), "PATH": str(self.root / "bin"),
                                     "SCENARIO": scenario}, capture_output=True, text=True)
        log = self.root / "starts"
        self.assertEqual(log.read_text().splitlines() if log.exists() else [], starts)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertEqual(self.app.read_text(), "new" if success else "old")
        cards = self.root / "discord_cards.py"
        self.assertEqual(cards.read_text() if cards.exists() else None,
                         "new cards" if success else getattr(self, "previous_cards", None))
        self.assertEqual((self.root / "recipients.env").read_text(), "fixture")

    def test_stopped_service_not_started(self):
        self.upgrade("stopped", False, [])
        self.assertFalse(list(self.root.glob("previous.*")))

    def test_unknown_state_aborts_before_validation(self):
        self.upgrade("unknown", False, [])
        self.assertFalse((self.root / "validated").exists())

    def test_stopped_during_validation(self):
        self.upgrade("stopping", False, [])
        self.assertTrue((self.root / "validated").exists())
        self.assertFalse(list(self.root.glob("previous.*")))

    def test_running_service_updated(self):
        self.upgrade("active", True, ["new"])

    def test_failed_restart_restores_running_version(self):
        self.upgrade("failed", False, ["new", "old"])

    def test_failed_health_restores_running_version(self):
        self.upgrade("unhealthy", False, ["new", "old"])

    def test_existing_module_restored_on_failure(self):
        self.previous_cards = "old cards"
        (self.root / "discord_cards.py").write_text(self.previous_cards)
        self.upgrade("failed", False, ["new", "old"])

    def test_missing_module_aborts_before_restart(self):
        (self.stage / "discord_cards.py").unlink()
        self.upgrade("active", False, [])
        self.assertFalse((self.root / "validated").exists())
