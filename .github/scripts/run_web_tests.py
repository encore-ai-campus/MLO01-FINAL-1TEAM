"""Collect the WEB suite once and exercise the WEB01 entry contract when present."""

from pathlib import Path
import subprocess
import unittest


def web01():
    js = Path("apps/ui/static/login/local-auth.js")
    session = Path("infra/web/tests/test_web01_session.py")
    if not (js.exists() or session.exists() or
            "WEB_LOGIN_REQUIRED" in Path("apps/ui/main.py").read_text(encoding="utf-8")):
        return False
    if not (js.is_file() and session.is_file()):
        raise ValueError("WEB01 requires both the login client and session tests")
    return True


def main():
    required = web01()
    suite = unittest.defaultTestLoader.discover("infra/web/tests")
    if required:
        from web_session_contract import NewHireSession
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(NewHireSession))
    passed = set()

    class Result(unittest.TextTestResult):
        def addSuccess(self, test):
            passed.add(test.id().split(".")[0])
            super().addSuccess(test)

    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    if not result.testsRun or not result.wasSuccessful():
        raise SystemExit(1)
    if required:
        expected = {"test_web01_session", "web_session_contract"}
        if not expected <= passed or any(t.id().split(".")[0] in expected for t, _ in result.skipped):
            raise SystemExit("Incomplete WEB01 session coverage")
        subprocess.run(["node", ".github/scripts/web_session_contract.mjs"], check=True)


if __name__ == "__main__":
    main()
