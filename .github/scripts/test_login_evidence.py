"""Guard against a zero exit from incomplete browser or proxy fixtures."""

from unittest import TestCase

from check_login_browser import verify_matrix, verify_tls


class LoginEvidenceTests(TestCase):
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
