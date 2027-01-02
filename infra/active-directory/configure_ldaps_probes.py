"""Extend an already rendered monitoring directory without replacing unrelated jobs."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import ssl


def configure(directory, fqdn, root, digest):
    if not re.fullmatch(r"(?=.{1,253}$)[a-z0-9][a-z0-9-]*(?:\.[a-z0-9][a-z0-9-]*)+", fqdn):
        raise ValueError("Expected the DNS name of the domain controller")
    pem = root.read_text(encoding="ascii").strip()
    if (pem.count("-----BEGIN") != 1 or "PRIVATE KEY" in pem or
            sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() != digest.lower()):
        raise ValueError("Only one pinned public root is allowed")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=pem)
    if ctx.cert_store_stats()["x509_ca"] != 1:
        raise ValueError("Not a CA certificate")
    bb = json.loads((directory / "blackbox.yml").read_text())
    prom = json.loads((directory / "prometheus.yml").read_text())
    job = "ad_ldaps"
    module = {"prober": "tcp", "timeout": "6s", "tcp": {
        "preferred_ip_protocol": "ip4", "tls": True,
        "tls_config": {"ca_file": "/etc/monitoring/ad-root-ca.crt", "server_name": fqdn,
                       "min_version": "TLS12", "insecure_skip_verify": False}}}
    if bb["modules"].setdefault(job, module) != module:
        raise ValueError("Conflicting TLS module")
    cfg = {"job_name": job, "metrics_path": "/probe", "params": {"module": [job]},
           "scrape_interval": "60s", "scrape_timeout": "8s", "static_configs": [],
           "relabel_configs": [
               {"source_labels": ["__address__"], "target_label": "__param_target"},
               {"source_labels": ["__address__"], "target_label": "instance"},
               {"target_label": "__address__", "replacement": "127.0.0.1:9115"}]}
    rules = []
    for port, check in [(636, "dc-ldaps"), (3269, "dc-gc-ldaps")]:
        labels = {"server": "DC01", "check": check}
        cfg["static_configs"].append({"targets": [f"{fqdn}:{port}"], "labels": labels})
        where = f'{{job="{job}",check="{check}"}}'
        ok = "probe_success" + where
        expiry = "probe_ssl_earliest_cert_expiry" + where
        for name, expr, severity in [
                ("DirectoryTLSUnavailable", f"({ok} == 0) or absent({ok}) or (up{where} == 0)", "critical"),
                ("DirectoryTLSExpiryMissing", f"({ok} == 1) unless on(job,check) {expiry}", "warning"),
                ("DirectoryTLSExpiring", f"{expiry} - time() < 30 * 86400", "warning")]:
            rules.append({"alert": name, "expr": expr, "for": "3m",
                          "labels": dict(labels, severity=severity),
                          "annotations": {"summary": f"DC01 {port} {name}"}})
    found = [c for c in prom["scrape_configs"] if c["job_name"] == job]
    if found and found != [cfg]:
        raise ValueError("Conflicting LDAPS scrape job")
    if not found:
        prom["scrape_configs"].append(cfg)
    if "ad-ldaps-rules.yml" not in prom["rule_files"]:
        prom["rule_files"].append("ad-ldaps-rules.yml")
    files = {"ad-root-ca.crt": pem + "\n"}
    for name, data in [("ad-ldaps-rules.yml", {"groups": [{"name": "directory-tls", "rules": rules}]}),
                       ("blackbox.yml", bb), ("prometheus.yml", prom)]:
        files[name] = json.dumps(data, indent=2) + "\n"
    for name, content in files.items():
        path = directory / name
        if path.is_symlink() or (name.startswith("ad-") and path.exists() and path.read_text() != content):
            raise ValueError(f"Conflicting file {name}")
    for name, content in files.items():
        path = directory / name
        if not path.exists() or path.read_text() != content:
            tmp = path.with_suffix(path.suffix + ".ad-new")
            with tmp.open("x", encoding="utf-8") as output:
                output.write(content)
            tmp.chmod(0o644)
            tmp.replace(path)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("fqdn")
    p.add_argument("public_root", type=Path)
    p.add_argument("der_sha256")
    args = p.parse_args()
    configure(args.directory, args.fqdn, args.public_root, args.der_sha256)
