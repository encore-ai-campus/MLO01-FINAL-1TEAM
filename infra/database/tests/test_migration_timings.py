"""Offline tests of restore readiness and non-disruptive private timings."""

from io import BytesIO
from pathlib import Path
import sys
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import migrate_v21 as runner


class MigrationTimingTests(TestCase):
    def test_probe_uses_tcp_and_returns_as_soon_as_ready(self):
        with (patch.object(runner.subprocess, "run", side_effect=[Mock(returncode=1), Mock(returncode=0)]) as run,
              patch.object(runner.time, "sleep") as sleep):
            runner.wait_for_restore("test-scratch", BytesIO())
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][-7:],
                         ["exec", "test-scratch", "pg_isready", "-h", "127.0.0.1", "-U", "postgres"])
        sleep.assert_called_once_with(0.25)

    def test_never_ready_has_bounded_wait(self):
        clock = [0.0]

        def tick(delay):
            self.assertTrue(0 < delay <= 2)
            clock[0] += delay

        with (patch.object(runner.subprocess, "run", return_value=Mock(returncode=1)),
              patch.object(runner.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(runner.time, "sleep", side_effect=tick),
              self.assertRaisesRegex(RuntimeError, "not ready")):
            runner.wait_for_restore("test-scratch", BytesIO())
        self.assertEqual(clock[0], 90)

    def test_duration_has_no_sql_or_exception_body(self):
        log = BytesIO()
        with patch.object(runner.time, "monotonic_ns", side_effect=[0, 42_999_999, 60_000_000, 65_000_000]):
            with runner.measure(log, "backup"):
                pass
            with self.assertRaisesRegex(RuntimeError, "sample data"), runner.measure(log, "apply_sql"):
                raise RuntimeError("sample data")
        self.assertEqual(log.getvalue(), b"DB_TIMING stage=backup elapsed_ms=42 result=ok\n"
                                         b"DB_TIMING stage=apply_sql elapsed_ms=5 result=failed\n")

    def test_timing_write_error_preserves_original_result(self):
        log = Mock()
        log.write.side_effect = OSError("log full")
        with runner.measure(log, "backup"):
            pass
        with self.assertRaisesRegex(RuntimeError, "ambiguous commit"), runner.measure(log, "apply_sql"):
            raise RuntimeError("ambiguous commit")

    def test_ambiguous_commit_and_failed_history_keep_recovery_marker(self):
        for phase, replies in (("apply_sql", [RuntimeError("lost connection")]),
                               ("post_commit", ["", RuntimeError("history unavailable")])):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as folder:
                state = Path(folder)
                log = BytesIO()
                marker = state / "recovery-required"
                hook = Mock()
                with (patch.object(runner, "psql", side_effect=replies),
                      patch.object(runner, "batch_sql", return_value="fixture"),
                      self.assertRaises(RuntimeError)):
                    runner.apply_batch("fixture", "db", state, {}, {}, {}, [], "", "a"*40,
                                       state, marker, log, hook, None)
                self.assertTrue(marker.is_file())
                hook.assert_not_called()
                self.assertRegex(log.getvalue().decode(), f"stage={phase} elapsed_ms=[0-9]+ result=failed")
