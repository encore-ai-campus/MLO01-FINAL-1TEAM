"""A green pytest exit code can include an entirely skipped PostgreSQL suite."""

from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def check(report, *, reauth=False):
    cases = ET.parse(report).findall(".//testcase")
    if len(cases) < 4 or any(
        case.find(status) is not None for case in cases for status in ("failure", "error", "skipped")
    ):
        raise ValueError("Incomplete current-checkout settings integration tests")
    if reauth and not any(case.get("name") == "test_local_pack_reauthentication_and_audit" for case in cases):
        raise ValueError("Missing LOCAL reauthentication and audit contract")
    print(f"Current settings API: {len(cases)} passed, none skipped")


if __name__ == "__main__":
    check(Path(sys.argv[1]), reauth=Path("apps/rag_api/auth/pack_reauth.py").is_file())
