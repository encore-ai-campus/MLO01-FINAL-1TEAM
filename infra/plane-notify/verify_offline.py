"""No outbound connections. Run inside the existing non-root network-none container."""
import os
from pathlib import Path
import unittest
from collections import Counter

BASE = ("test_relay", "test_recipients", "test_upgrade", "test_tunnel", "test_card_policy",
        "test_manager", "test_notice_cutover", "test_shared")
ACCESS = ("access_provider.py", "access_publish.py", "access_worker.py",
          "plane-notify-access.socket", "plane-notify-access@.service",
          "test_access_provider.py", "test_access_publish.py")


def regular(name):
    path = Path(name)
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise SystemExit("Missing ordinary nonempty file: " + name)


def main():
    if os.geteuid() == 0 or not __debug__:
        raise SystemExit("Non-root Python without optimization required")
    required = {name: 1 for name in BASE}
    for name in (*BASE, "discord_cards", "notice_adapter", "notice_cutover", "access_authority"):
        regular(name + ".py")
    for name in ("agent01.sh", "plane-notify.service", "plane-notify-tunnel.service"):
        regular(name)
    if any(os.path.lexists(name) for name in ACCESS):
        for name in ACCESS:
            regular(name)
        required.update(test_access_provider=23, test_access_publish=23)
    else:
        print("Access provider bundle absent; not verified")
    passed = Counter()

    class Count(unittest.TextTestResult):
        def addSuccess(self, test):
            passed[test.id().split(".")[0]] += 1
            super().addSuccess(test)

    result = unittest.TextTestRunner(resultclass=Count, verbosity=2).run(
        unittest.defaultTestLoader.discover(".", pattern="test_*.py")
    )
    print(dict(sorted(passed.items())))
    if not result.wasSuccessful() or result.skipped or result.expectedFailures:
        raise SystemExit("Failed, skipped or expected-failure test in offline suite")
    for name, minimum in required.items():
        if passed[name] < minimum:
            raise SystemExit("Missing required coverage: " + name)


if __name__ == "__main__":
    main()
