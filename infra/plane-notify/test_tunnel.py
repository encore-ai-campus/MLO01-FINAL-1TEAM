"""Run the installer dispatch against a temporary tree and an isolated command path."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class TunnelTests(unittest.TestCase):
    def run_case(self, initial, command, failure):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = Path(__file__).parent
            unit = root / "plane-notify-tunnel.service"
            candidate = root / "candidate"
            candidate.mkdir()
            shutil.copyfile(src / unit.name, candidate / unit.name)
            if initial != "absent":
                shutil.copyfile(src / unit.name, unit)
            tools = root / "bin"
            tools.mkdir()
            for name in ("cmp", "install", "rm", "cat"):
                (tools / name).symlink_to(shutil.which(name))
            script = (src / "agent01.sh").read_text()
            # Omit the production path assignments, root check and real network probes.
            start = script[script.index("start_tunnel()"):script.index("configure_routes()")]
            dispatch = script[script.index('case "${1:-'):]
            mock = r"""
set -euo pipefail
unit=$ROOT
tunnel=plane-notify-tunnel.service
health() { :; }
sleep() { :; }
cloudflared() { :; }
systemd-analyze() { :; }
show_url() { [[ $FAILURE != url ]]; }
configure_routes() {
    echo routes >> "$ROOT/log"
    case "$FAILURE" in
        cancel) return 1 ;;
        install) return 2 ;;
    esac
}
systemctl() {
    echo "$*" >> "$ROOT/log"
    case "$1" in
        show) if [[ $* == *ActiveState* ]]; then cat "$ROOT/state"; else return 4; fi ;;
        daemon-reload) : ;;
        start) echo active > "$ROOT/state"; [[ $FAILURE != start ]] ;;
        stop) echo inactive > "$ROOT/state" ;;
        enable)
            echo enabled > "$ROOT/boot"
            [[ $FAILURE != enable ]] ;;
        disable) echo disabled > "$ROOT/boot" ;;
        *) return 2 ;;
    esac
}
"""
            state = root / "state"
            boot = root / "boot"
            state.write_text("active" if initial == "active" else "inactive")
            boot.write_text("enabled" if initial == "enabled" else "disabled")
            before = (state.read_text(), boot.read_text(), unit.exists())
            result = subprocess.run(["/bin/bash", "-c", mock + start + dispatch, "agent01.sh", *command],
                                    cwd=candidate, env={"ROOT": tmp, "PATH": str(tools), "FAILURE": failure},
                                    capture_output=True, text=True, timeout=5)
            log = root / "log"
            calls = log.read_text().splitlines() if log.exists() else []
            after = (state.read_text().strip(), boot.read_text().strip(), unit.exists())
            if failure:
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(after, before, calls)
                if command == ["routes"]:
                    self.assertEqual(calls, ["routes"])
                elif command == ["tunnel"]:
                    self.assertTrue(any("ActiveState" in call for call in calls), result.stderr)
                    if initial == "active":
                        self.assertFalse(any(call.startswith(("start ", "stop ", "enable ", "disable ")) for call in calls))
                    else:
                        self.assertIn("stop plane-notify-tunnel.service", calls)
                    if failure == "enable":
                        self.assertIn("disable plane-notify-tunnel.service", calls)
                else:
                    self.assertEqual(calls, [])
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(after, ("active", "enabled", True))

    def test_no_implicit_tunnel_on_cancel_or_failure(self):
        for initial in ("absent", "active", "enabled"):
            for command in ([], ["all"], ["routes"]):
                for failure in ("cancel", "install"):
                    with self.subTest(initial=initial, command=command, failure=failure):
                        self.run_case(initial, command, failure)

    def test_url_failure_preserves_tunnel(self):
        for initial in ("absent", "active", "enabled", "disabled"):
            with self.subTest(initial=initial):
                self.run_case(initial, ["tunnel"], "url")

    def test_explicit_success(self):
        self.run_case("absent", ["tunnel"], "")

    def test_explicit_start_failure(self):
        for initial in ("absent", "enabled", "disabled"):
            with self.subTest(initial=initial):
                self.run_case(initial, ["tunnel"], "start")

    def test_partial_enable_failure(self):
        self.run_case("absent", ["tunnel"], "enable")
