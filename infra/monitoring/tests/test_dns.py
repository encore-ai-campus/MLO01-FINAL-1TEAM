"""DNS rendering contract. Run standalone or against test-pki.sh's rendered fixture."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import render  # noqa: E402

FIXTURE = None
RESOLVER = "192.0.2.53:53"
INTERNAL = "dc-dns-internal"
EXTERNAL = "dc-dns-external"
SETTINGS = {
    "targets": {INTERNAL: RESOLVER, EXTERNAL: RESOLVER},
    "dns": {"internal_name": "node.lab.test.", "internal_ipv4": "192.0.2.41",
            "external_name": "resolver.example."},
}


def load(directory):
    jobs = json.loads((directory / "prometheus.yml").read_bytes())["scrape_configs"]
    job, = [j for j in jobs if j["job_name"] == "dns"]
    return job, json.loads((directory / "blackbox.yml").read_bytes())["modules"]


class DNSContract(unittest.TestCase):
    def verify(self, job, modules):
        self.assertEqual(job["params"]["module"], ["site_dns"])
        routes = [r for r in job["relabel_configs"] if r.get("target_label") == "__param_module"]
        self.assertCountEqual(routes, [
            {"source_labels": ["check"], "regex": INTERNAL,
             "target_label": "__param_module", "replacement": "dns_internal_a"},
            {"source_labels": ["check"], "regex": EXTERNAL,
             "target_label": "__param_module", "replacement": "dns_external_a"},
        ])
        for key, name, pattern, rd in [
            ("dns_internal_a", "node.lab.test.",
             r"(?i)^node\.lab\.test\.\s+\d+\s+IN\s+A\s+192\.0\.2\.41$", False),
            ("dns_external_a", "resolver.example.",
             r"(?i)^resolver\.example\.\s+\d+\s+IN\s+A\s+(?:[0-9]{1,3}\.){3}[0-9]{1,3}$", True),
        ]:
            dns = modules[key]["dns"]
            self.assertEqual(dns["query_name"], name)
            self.assertEqual(dns["query_type"], "A")
            self.assertIs(dns["recursion_desired"], rd)
            self.assertEqual(dns["valid_rcodes"], ["NOERROR"])
            self.assertEqual(dns["validate_answer_rrs"], {"fail_if_none_matches_regexp": [pattern]})

    def test_mapping_and_answer_contract(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            render.render(path, SETTINGS)
            job, modules = load(path)
            self.verify(job, modules)
            if FIXTURE:
                combined, all_modules = load(FIXTURE)
                self.verify(combined, all_modules)
                self.assertEqual(all_modules["site_dns"]["dns"]["query_type"], "SRV")
            changed = deepcopy(job)
            a, b = [r for r in changed["relabel_configs"] if r.get("target_label") == "__param_module"]
            a["replacement"], b["replacement"] = b["replacement"], a["replacement"]
            with self.assertRaises(AssertionError):
                self.verify(changed, modules)
            for module in ("dns_internal_a", "dns_external_a"):
                for key, wrong in (("query_name", "wrong.test."), ("validate_answer_rrs", {})):
                    broken = deepcopy(modules)
                    broken[module]["dns"][key] = wrong
                    with self.assertRaises(AssertionError):
                        self.verify(job, broken)

    def test_invalid_settings_never_replace_working_config(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            render.render(path, SETTINGS)

            def snapshot():
                return {p: p.read_bytes() for p in path.rglob("*") if p.is_file()}

            before = snapshot()
            for key, values in {
                "internal_name": [None, "", "node", "x..test.", ".*.", "a" * 64 + ".test."],
                "internal_ipv4": [None, "", 1, "::1", "192.0.2.256", "192.0.2.41/24"],
                "external_name": [None, "missing-dot", "-a.test.", "host:53."],
            }.items():
                for value in values:
                    site = deepcopy(SETTINGS)
                    if value is None:
                        del site["dns"][key]
                    else:
                        site["dns"][key] = value
                    with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                        render.render(path, site)
                    self.assertEqual(snapshot(), before)

    def test_legacy_and_independent_checks(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            render.render(path, {"targets": {"dc-dns": RESOLVER},
                                 "dns": {"name": "_ldap._tcp.lab.test.", "answer_pattern": "srv"}})
            self.assertEqual(load(path)[1]["site_dns"]["dns"]["query_type"], "SRV")
            render.render(path, {"targets": {EXTERNAL: RESOLVER}, "dns": {"external_name": "check.test."}})
            self.assertNotIn("dns_internal_a", load(path)[1])
            render.render(path, {"targets": {INTERNAL: RESOLVER},
                                 "dns": {"internal_name": "moved.test.", "internal_ipv4": "203.0.113.12"}})
            dns = load(path)[1]["dns_internal_a"]["dns"]
            self.assertEqual(dns["query_name"], "moved.test.")
            self.assertIn(r"203\.0\.113\.12$", dns["validate_answer_rrs"]["fail_if_none_matches_regexp"][0])


if __name__ == "__main__":
    if len(sys.argv) >= 2 and Path(sys.argv[1]).is_dir():
        FIXTURE = Path(sys.argv.pop(1))
    unittest.main()
