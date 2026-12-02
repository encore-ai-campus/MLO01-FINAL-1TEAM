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
