"""Guard against a zero exit from incomplete browser or proxy fixtures."""

from unittest import TestCase

from check_login_browser import verify_matrix, verify_pack_lock, verify_tls


class LoginEvidenceTests(TestCase):
    def test_require_every_pack_lock_scenario_exactly_once(self):
        complete = "retry PASS\nidle PASS\nexpired PASS\n"
        verify_pack_lock(complete)
        for broken in ("", complete * 2, complete.replace("idle PASS\n", ""),
                       complete.replace("retry", "idle"), complete.replace("expired PASS", "expired FAIL")):
            with self.assertRaises(ValueError):
                verify_pack_lock(broken)

    def test_matrix_requires_success_for_each_role_and_viewport(self):
        rows = [dict(role=r, width=w, passed=True)
                for r in ("new_hire", "employee", "dept_manager", "admin") for w in (390, 1440)]
        verify_matrix(dict(chrome="fixture", roles=rows))
        for broken in (rows[1:], rows[1:] + [rows[1]], rows + rows,
                       [dict(rows[0], passed=False)] + rows[1:]):
            with self.assertRaises(ValueError):
                verify_matrix(dict(chrome="fixture", roles=broken))
        with self.assertRaises(ValueError):
            verify_matrix(dict(chrome="", roles=rows))

    def test_tls_rejects_empty_duplicate_or_unrelated_output(self):
        with self.assertRaises(ValueError):
            verify_tls("")
        rows = [f"127.0.0.1 GET /{i} {status}"
                for status, count in ((200, 15), (403, 17), (404, 4))
                for i in range(count)]
        rows[-2:] = rows[-4:-2]
        for broken in (rows, rows[:1] * 36):
            with self.assertRaises(ValueError):
                verify_tls("\n".join(broken))

    def test_tls_requires_direct_registration_denial_at_both_listeners(self):
        rows = [f"127.0.0.1 GET /{i} {status}"
                for status, count in ((200, 15), (403, 17), (404, 4)) for i in range(count)]
        for start, verb in ((0, "POST"), (15, "GET")):
            other = "GET" if verb == "POST" else "POST"
            code = 200 if start == 0 else 403
            for i, path in enumerate(("login", "logout", "me")):
                rows[start + i] = f"127.0.0.1 {verb if i < 2 else other} /api/v1/auth/{path} {code}"
        rows[13:15] = rows[11:13]
        for i in (1, 2):
            rows[-i] = f"127.0.0.{i} POST /api/v1/auth/applications 404"
        verify_tls("\n".join(rows))
        rows[-1] = "127.0.0.1 POST /unrelated 404"
        with self.assertRaisesRegex(ValueError, "registration"):
            verify_tls("\n".join(rows))
