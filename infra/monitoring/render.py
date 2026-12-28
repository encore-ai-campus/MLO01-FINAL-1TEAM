"""Build MON01 configuration from tracked inventory and site-local overrides."""
import argparse
from hashlib import sha256
from ipaddress import IPv4Address
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
PROBES = {"http": "http_health", "tcp": "tcp_connect", "dns": "site_dns"}

DNS_PROFILES = {
    "dc-dns-internal": ("dns_internal_a", "internal_name", False),
    "dc-dns-external": ("dns_external_a", "external_name", True),
}
KEEP = {
    "linux": r"node_cpu_seconds_total|node_memory_(MemTotal|MemAvailable)_bytes|node_filesystem_(size_bytes|avail_bytes|device_error)|node_network_(receive|transmit)_bytes_total|node_boot_time_seconds|process_resident_memory_bytes",
    "windows": r"windows_cpu_time_seconds_total|windows_memory_physical_(total|free)_bytes|windows_logical_disk_(size|free)_bytes|windows_net_bytes_(received|sent)_total|windows_system_boot_time_timestamp|windows_service_state",
    "fw-system": r"node_boot_time_seconds|node_load1|node_cpu_seconds_total",
    "snmp": r"ifOperStatus|ifHCInOctets|ifHCOutOctets|ifInErrors|ifOutErrors",
    "app": r"http_requests_total|http_request_duration_seconds_(bucket|count|sum)|pipeline_documents_total|pipeline_last_success_timestamp_seconds",
    "postgres": r"pg_up|pg_stat_database_numbackends",
    "minio": r"minio_cluster_usage_objects_(total_bytes|count)",
}
SELF_METRICS = r"prometheus_tsdb_head_series|prometheus_tsdb_storage_blocks_bytes|process_(resident_memory_bytes|start_time_seconds)"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(directory, name, data):
    path = directory / name
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def endpoint(value, http=False):
    if not isinstance(value, str) or not value or re.search(r"\s", value):
        raise ValueError("target must be a nonempty address without whitespace")
    parsed = urlsplit(value if http else "//" + value)
    if not parsed.hostname or not re.fullmatch(r"[A-Za-z0-9._-]+|[0-9a-fA-F:]+", parsed.hostname):
        raise ValueError("invalid target host")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("credentials, query parameters and fragments are forbidden in targets")
    if http:
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("expected an HTTP(S) URL")
    elif parsed.path or not parsed.port:
        raise ValueError("expected host:port")
    if parsed.port == 0:
        raise ValueError("port must be nonzero")
    return value


def labels(entry):
    result = {"server": entry["server"], "check": entry["check"]}
    if entry["target"] is not None:
        result["target_id"] = sha256(entry["target"].encode()).hexdigest()[:16]
    return result


def expected(entries):
    # These constants encode explicit configuration intent only.
    return [{
        "record": "monitoring:expected",
        "labels": labels(entry),
        "expr": f'vector({int(entry["target"] is not None)})',
    } for entry in entries]


def keep(pattern):
    return {"source_labels": ["__name__"], "regex": pattern, "action": "keep"}


def scrape(job):
    config = {
        "job_name": job,
        "file_sd_configs": [{"files": [f"targets/{job}.json"], "refresh_interval": "30s"}],
        "sample_limit": 1200 if job == "windows" else 700,
        "target_limit": 20,
        "body_size_limit": "4MB",
        "label_limit": 24,
    }
    if job in PROBES or job == "snmp":
        exporter = "127.0.0.1:9116" if job == "snmp" else "127.0.0.1:9115"
        config["metrics_path"] = "/snmp" if job == "snmp" else "/probe"
        config["params"] = ({"module": ["if_mib"], "auth": ["fw01"]} if job == "snmp"
                            else {"module": [PROBES[job]]})
        config["relabel_configs"] = [
            {"source_labels": ["__address__"], "target_label": "__param_target"},
            {"source_labels": ["__address__"], "target_label": "instance"},
            {"target_label": "__address__", "replacement": exporter},
        ]
    if job == "snmp":
        config.update(scrape_interval="120s", scrape_timeout="15s")
    if job == "internal":
        config["metric_relabel_configs"] = [keep(SELF_METRICS)]
    if job in KEEP:
        config["metric_relabel_configs"] = [keep(KEEP[job])]
    if job == "windows":
        config["metric_relabel_configs"].append({
            "source_labels": ["__name__", "name", "state"],
            "regex": r"(windows_service_state;(?i:NTDS|DNS|Netlogon|Kdc);running|[^;]+;;)",
            "action": "keep",
        })
    if job in {"app", "minio", "postgres", "linux", "windows", "fw-system"}:
        config["relabel_configs"] = [
            {"source_labels": ["site_scheme"], "target_label": "__scheme__"},
            {"source_labels": ["site_path"], "target_label": "__metrics_path__"},
            {"regex": "site_scheme|site_path", "action": "labeldrop"},
        ]
    if job == "minio":
        config["authorization"] = {"credentials_file": "/run/site-secrets/minio-token"}
        config["scrape_interval"] = "120s"
    return config


def target_group(entry):
    target = entry["target"]
    target_labels = labels(entry)
    if entry["job"] in {"app", "minio", "postgres", "linux", "windows", "fw-system"}:
        url = urlsplit(target if "://" in target else "http://" + target)
        target = url.netloc
        target_labels.update(site_scheme=url.scheme, site_path=url.path or "/metrics")
    return {"targets": [target], "labels": target_labels}


def dns_a_module(settings, name_key, recursion):
    name = settings.get(name_key)
    if (not isinstance(name, str) or len(name) > 254 or not name.endswith(".")
            or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                   for part in name[:-1].split("."))):
        raise ValueError(f"dns.{name_key} must be an absolute host name")

    if recursion:
        # Use a direct A record as the recursion canary, independent of its current IP.
        address = r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}"
    else:
        expected = settings.get("internal_ipv4")
        if not isinstance(expected, str):
            raise ValueError("dns.internal_ipv4 is required for dc-dns-internal")
        address = re.escape(str(IPv4Address(expected)))

    pattern = rf"(?i)^{re.escape(name)}\s+\d+\s+IN\s+A\s+{address}$"
    return {
        "prober": "dns", "timeout": "5s",
        "dns": {
            "preferred_ip_protocol": "ip4", "transport_protocol": "udp",
            "query_name": name, "query_type": "A", "recursion_desired": recursion,
            "valid_rcodes": ["NOERROR"],
            "validate_answer_rrs": {"fail_if_none_matches_regexp": [pattern]},
        },
    }


def render(output, site):
    defaults = read_json(ROOT / "inventory.json")
    entries = defaults["checks"]
    overrides = site.get("targets", {})
    known = {entry["check"] for entry in entries}
    if set(overrides) - known or set(site) - {"targets", "dns", "pki"}:
        raise ValueError("unknown site setting or check")
    pki = site.get("pki", False)
    if not isinstance(pki, bool):
        raise ValueError("pki must be a boolean")
    for entry in entries:
        job = entry["job"]
        target = overrides.get(entry["check"], entry["target"])
        if target is not None:
            target = endpoint(target, job == "http" or (
                job not in {"tcp", "dns", "snmp", "internal"} and isinstance(target, str) and "://" in target
            ))
        entry["target"] = target
    pki_targets = {entry["check"]: entry["target"] for entry in entries
                   if entry["check"] in {"web-https", "pki-crl"}}
    if any(pki_targets.values()) and not pki:
        raise ValueError("PKI targets require pki=true")
    ui_probes = {"web-ui-health", "web-ui-ready"}
    if any(e["target"] and (not pki or not e["target"].startswith("https://"))
           for e in entries if e["check"] in ui_probes):
        raise ValueError("WEB UI probes require HTTPS and pki=true")
    if pki and (not (pki_targets["web-https"] or "").startswith("https://")
                or not pki_targets["pki-crl"]
                or not any(e["check"] == "mon-system" and e["target"] for e in entries)):
        raise ValueError("PKI requires HTTPS, CRL and MON01 textfile targets")

    modules = {
        "http_health": {"prober": "http", "timeout": "5s",
                        "http": {"preferred_ip_protocol": "ip4", "follow_redirects": False, "body_size_limit": "1MB"}},
        "tcp_connect": {"prober": "tcp", "timeout": "5s",
                        "tcp": {"preferred_ip_protocol": "ip4"}},
    }
    if pki:
        modules["office_https"] = {
            "prober": "http", "timeout": "5s",
            "http": {"preferred_ip_protocol": "ip4", "follow_redirects": False,
                     "body_size_limit": "1MB", "valid_status_codes": [200, 404],
                     "fail_if_not_ssl": True,
                     "tls_config": {"ca_file": "/etc/pki/office-manlab/root-ca.crt",
                                    "insecure_skip_verify": False}},
        }
        modules["web_ui_https"] = {
            **modules["office_https"],
            "http": {**modules["office_https"]["http"], "valid_status_codes": [200]},
        }
    dns = site.get("dns", {})
    if not isinstance(dns, dict) or set(dns) - set(defaults["dns"]) - {
        "internal_name", "internal_ipv4", "external_name"
    }:
        raise ValueError("invalid DNS settings")
    if any(entry["target"] and entry["check"] == "dc-dns" for entry in entries):
        dns = defaults["dns"] | dns
        name = dns["name"]
        pattern = dns["answer_pattern"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.", name) or not pattern:
            raise ValueError("DNS requires an absolute query name and an expected answer pattern")
        if dns["type"] not in {"A", "AAAA", "SRV", "CNAME"}:
            raise ValueError("unsupported DNS record type")
        modules["site_dns"] = {
            "prober": "dns", "timeout": "5s",
            "dns": {
                "preferred_ip_protocol": "ip4",
                "transport_protocol": "udp",
                "query_name": name,
                "query_type": dns["type"],
                "recursion_desired": False,
                "valid_rcodes": ["NOERROR"],
                "validate_answer_rrs": {"fail_if_none_matches_regexp": [pattern]},
            },
        }

    for entry in entries:
        if entry["target"] and entry["check"] in DNS_PROFILES:
            module, key, recursion = DNS_PROFILES[entry["check"]]
            modules[module] = dns_a_module(dns, key, recursion)

    (output / "targets").mkdir(parents=True, exist_ok=True)
    jobs = []
    for job in sorted({entry["job"] for entry in entries}):
        active = [entry for entry in entries if entry["job"] == job and entry["target"]]
        write_json(output / "targets", f"{job}.json", [target_group(entry) for entry in active])
        if active:
            scrape_config = scrape(job)
            if job == "dns":
                for entry in active:
                    if entry["check"] in DNS_PROFILES:
                        scrape_config["relabel_configs"].append({
                            "source_labels": ["check"], "regex": entry["check"],
                            "target_label": "__param_module", "replacement": DNS_PROFILES[entry["check"]][0],
                        })
            if pki and job == "http":
                scrape_config["relabel_configs"].append({
                    "source_labels": ["check"], "regex": "web-https",
                    "target_label": "__param_module", "replacement": "office_https",
                })
                scrape_config["relabel_configs"].append({
                    "source_labels": ["check"], "regex": "web-ui-(health|ready)",
                    "target_label": "__param_module", "replacement": "web_ui_https",
                })
            if pki and job == "linux":
                scrape_config["metric_relabel_configs"][0]["regex"] += (
                    "|pki_crl_(valid|expiry_timestamp_seconds)|pki_root_ca_expiry_timestamp_seconds"
                    "|pki_last_check_timestamp_seconds|node_textfile_scrape_error"
                    "|teamdev_db_schema_info|teamdev_db_migration_(pending|last_success|failed|blocked|recovery_required)"
                )
            jobs.append(scrape_config)
    config = {
        "global": {"scrape_interval": "60s", "scrape_timeout": "8s", "evaluation_interval": "30s"},
        "rule_files": ["expected.yml", "rules.yml"] + (["pki-rules.yml"] if pki else []),
        "alerting": {"alertmanagers": [{"static_configs": [{"targets": ["127.0.0.1:9093"]}]}]},
        "scrape_configs": jobs,
    }
    write_json(output, "prometheus.yml", config)
    write_json(output, "expected.yml", {"groups": [{"name": "inventory", "rules": expected(entries)}]})
    write_json(output, "blackbox.yml", {"modules": modules})
    shutil.copyfile(ROOT / "rules.yml", output / "rules.yml")
    if pki:
        shutil.copyfile(ROOT / "pki-rules.yml", output / "pki-rules.yml")

    if (ROOT / "secrets" / "alert-webhook-url").is_file():
        write_json(output, "alertmanager.yml", {
            "route": {
                "receiver": "webhook", "group_by": ["alertname", "server"],
                "group_wait": "30s", "group_interval": "5m", "repeat_interval": "4h",
            },
            "receivers": [{
                "name": "webhook", "webhook_configs": [{
                    "url_file": "/run/site-secrets/alert-webhook-url", "send_resolved": True,
                }],
            }],
        })
    else:
        shutil.copyfile(ROOT / "alertmanager.yml", output / "alertmanager.yml")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, default=ROOT / "site.json")
    parser.add_argument("--output", type=Path, default=ROOT / "runtime")
    args = parser.parse_args()
    render(args.output, read_json(args.site) if args.site.is_file() else {})
