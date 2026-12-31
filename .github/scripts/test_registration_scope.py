"""Registration inputs must exercise both the browser contract and backend checks."""

from unittest import TestCase

from classify_changes import classify


class RegistrationScope(TestCase):
    def test_ad_worker_keeps_checks_without_publishing_app(self):
        for preview in (True, False):
            worker = ["apps/ad_worker/onboarding.py", "apps/ad_worker/lab_hire.py"]
            self.assertEqual(classify(worker, preview=preview), {"app_ci", "rag_ci", "pipe_ci", "web_ci"})
            self.assertIn("app_image", classify(worker + ["apps/rag_api/auth/hires.py"], preview=preview))

    def test_standalone_registration_changes(self):
        for path in ("apps/ui/account_gateway.py", "apps/ui/static/js/onboarding.js",
                     "apps/ui/static/js/onboarding-profile.js",
                     "apps/ui/static/js/people-center.js", "apps/ad_worker/login_id.py",
                     "apps/ad_worker/onboarding.py", "apps/rag_api/auth/hires.py",
                     "infra/database/proposals/local-auth/direct-hire.sql"):
            for preview in (True, False):
                with self.subTest(path=path, preview=preview):
                    selected = classify([path], preview=preview)
                    self.assertTrue({"app_ci", "web_ci", "pipe_ci", "rag_ci"} <= selected)
                    if path.endswith(".sql"):
                        self.assertFalse(any(job.endswith("_image") for job in selected))
