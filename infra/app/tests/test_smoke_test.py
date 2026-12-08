"""Check the search smoke gate with both supported API response contracts."""
import unittest
from unittest.mock import patch

from infra.app import smoke_test


class SearchSmokeTest(unittest.TestCase):
    def check_response(self, search_status):
        responses = [
            (200, {}, {"paths": {smoke_test.SEARCH: {}, smoke_test.QA: {}}}),
            (200, {}, {"total": 0, "status": search_status}),
            (401, {"WWW-Authenticate": "Bearer"}, None),
        ]
        with patch.object(smoke_test, "request", side_effect=responses):
            smoke_test.smoke()

    def test_accepts_healthy_and_expected_vector_disabled_response(self):
        for key in ("is_fallback", "degraded"):
            with self.subTest(key=key):
                self.check_response({key: False})
                self.check_response({key: True, "reason_codes": ["EMBEDDING_UNAVAILABLE"]})

    def test_blocks_unexpected_fallback(self):
        for key in ("is_fallback", "degraded"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(RuntimeError, "unexpected fallback"):
                    self.check_response({key: True, "reason_codes": ["DB_ERROR"]})

    def test_blocks_missing_malformed_or_conflicting_flags(self):
        for status in ({}, {"is_fallback": "false"}, {"is_fallback": True, "degraded": False}):
            with self.subTest(status=status):
                with self.assertRaisesRegex(RuntimeError, "fallback status"):
                    self.check_response(status)

    def test_login_keeps_public_search_and_checks_anonymous_session_and_qa(self):
        paths = {path: {} for path in (smoke_test.SEARCH, smoke_test.QA, smoke_test.AUTH_LOGIN, smoke_test.AUTH_ME)}
        challenge = (401, {"WWW-Authenticate": "Bearer"}, None)
        search = (200, {}, {"total": 0, "status": {"is_fallback": False}})
        responses = [(200, {}, {"paths": paths}), search, challenge, challenge]
        with patch.object(smoke_test, "request", side_effect=responses) as request:
            smoke_test.smoke()
            self.assertEqual([call.args[0] for call in request.call_args_list],
                             ["/openapi.json", smoke_test.SEARCH, smoke_test.AUTH_ME, smoke_test.QA])

        for index, check in ((2, "Anonymous session"), (3, "Anonymous QA")):
            with self.subTest(check=check):
                allowed = responses.copy()
                allowed[index] = (200, {}, {})
                with patch.object(smoke_test, "request", side_effect=allowed):
                    with self.assertRaisesRegex(smoke_test.SmokeCheckError, check):
                        smoke_test.smoke()

    def test_logout_accepts_no_content(self):
        with patch.object(smoke_test, "urlopen") as urlopen:
            response = urlopen.return_value.__enter__.return_value
            response.status = 204
            status, _, body = smoke_test.request("/api/v1/auth/logout", {})
        self.assertEqual(urlopen.call_args.args[0].get_method(), "POST")
        self.assertEqual(status, 204)
        self.assertIsNone(body)

    def test_timeout_reports_safe_check_details(self):
        for error, expected in (
            (smoke_test.SmokeCheckError("Search verification failed (HTTP 503)"), "HTTP 503"),
            (RuntimeError("private details"), "RuntimeError"),
        ):
            with self.subTest(expected=expected), patch.object(
                smoke_test.time, "monotonic", side_effect=[0, 0, 2]
            ), patch.object(smoke_test.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, expected) as caught:
                    smoke_test.wait_healthy(lambda: (_ for _ in ()).throw(error), timeout=1)
                self.assertNotIn("private details", str(caught.exception))
