"""A green pytest exit code can include an entirely skipped PostgreSQL suite."""

from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def check(report, *, reauth=False, hires=False):
    cases = ET.parse(report).findall(".//testcase")
    locks = [case for case in cases if case.get("classname", "").split(".")[-1] == "test_hire_locks"]
    settings = [case for case in cases if case not in locks]
    if hires and sum(case.get("name") == "test_registration_waits_for_password_writer"
                     for case in locks) != 1:
        raise ValueError("Missing or duplicate registration lock test")
    if len(settings) < 4 or any(
        case.find(status) is not None for case in cases for status in ("failure", "error", "skipped")
    ):
        raise ValueError("Incomplete current-checkout settings integration tests")
    if reauth and not any(case.get("name") == "test_local_pack_reauthentication_and_audit" for case in settings):
        raise ValueError("Missing LOCAL reauthentication and audit contract")
    print(f"Current settings API: {len(settings)} passed, none skipped")
    if locks:
        print(f"Registration locks: {len(locks)} passed, none skipped")


if __name__ == "__main__":
    check(Path(sys.argv[1]), reauth=Path("apps/rag_api/auth/pack_reauth.py").is_file(),
          hires=Path("apps/rag_api/auth/hires.py").exists() or Path("tests/integration/test_hire_locks.py").exists())
