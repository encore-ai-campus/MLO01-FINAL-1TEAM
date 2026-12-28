from pathlib import Path
import re
from unittest import TestCase


PROXY = Path(__file__).resolve().parents[2] / "reverse-proxy"


class SearchProxyConfigTest(TestCase):
    def test_public_search_route_has_verified_app_tls(self):
        config = PROXY / "web01-ui-candidate.conf"
        search = re.search(r"location = /api/v1/search/documents\s*\{([^{}]+)\}", config.read_text())
        self.assertIsNotNone(search)
        directives = {line.strip() for line in search[1].splitlines()}
        for expected in (
            "proxy_pass https://APP01_TLS_FQDN:APP01_TLS_PORT;",
            "proxy_ssl_server_name on;",
            "proxy_ssl_name APP01_TLS_FQDN;",
            "proxy_ssl_verify on;",
            "proxy_ssl_trusted_certificate /usr/local/share/ca-certificates/officemanlab-internal-root-ca.crt;",
            'proxy_set_header Forwarded "";',
            'proxy_set_header X-Forwarded-Host "";',
            "proxy_set_header X-Forwarded-For $remote_addr;",
        ):
            with self.subTest(directive=expected):
                self.assertIn(expected, directives)

    def test_web01_preserves_entry_uri_and_fails_closed(self):
        edge = (PROXY / "web01-local-auth.conf.example").read_text()
        for path in ("/", "/login"):
            location = edge.split("location = " + path + " {", 1)[1].split("}", 1)[0]
            self.assertIn("include /etc/nginx/snippets/upmutok-web-ui-proxy.conf;", location)
            self.assertIn("error_page 500 502 503 504 =503 @entry_unavailable;", location)
            self.assertIn("deny all;", location)
            self.assertNotIn("rewrite", location)
        self.assertIn('add_header Cache-Control "private, no-store" always;', edge)
        self.assertNotIn("$http_cookie", edge)
        self.assertNotIn("return 302", edge)
        outage = edge.split("location @entry_unavailable {", 1)[1].split("}", 1)[0]
        self.assertIn('return 503', outage)
        self.assertIn('<meta name="viewport" content="width=device-width,initial-scale=1">', outage)

    def test_auth_chain_replaces_external_forwarding_headers(self):
        edge = (PROXY / "web01-local-auth.conf.example").read_text()
        app = (PROXY / "app01-internal-tls.conf.example").read_text()
        legacy = (PROXY / "app01.conf").read_text()
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", edge)
        self.assertIn("default $remote_addr;", app)
        self.assertIn("192.168.0.151 $http_x_forwarded_for;", app)
        self.assertIn("proxy_set_header X-Forwarded-For $upmutok_app_client_ip;", app)
        self.assertNotIn("$proxy_add_x_forwarded_for", legacy)

    def test_both_edges_only_publish_session_endpoints_by_default(self):
        for name in ("web01", "web02"):
            with self.subTest(name=name):
                edge = (PROXY / f"{name}-local-auth.conf.example").read_text()
                routes = [line.strip() for line in edge.splitlines()
                          if line.strip().startswith("location ") and "/api/" in line]
                self.assertEqual(routes, ["location ~ ^/api/v1/auth/(login|logout|me)$ {"])
                for directive in ('proxy_set_header Forwarded "";', 'proxy_set_header X-Real-IP "";',
                                  'proxy_set_header X-Forwarded-For $remote_addr;', 'proxy_ssl_verify on;'):
                    self.assertIn(directive, edge)

    def test_pipe_path_is_scoped_and_streams_through_both_proxies(self):
        edge = (PROXY / "web01-pipe-intake.conf.example").read_text()
        pipe = (PROXY / "pipe01-internal-tls.conf.example").read_text()
        web = (PROXY / "web01-ui-candidate.conf").read_text()
        self.assertIn("include /etc/nginx/snippets/upmutok-pipe/*.conf;", web)
        self.assertIn("proxy_ssl_verify on;", edge)
        self.assertIn("allow 192.168.0.151;", pipe)
        self.assertIn("deny all;", pipe)
        self.assertIn("proxy_pass http://127.0.0.1:8021;", pipe)
        self.assertIn("location = /healthz", pipe)
        self.assertIn("proxy_pass_request_headers off;", pipe)
        self.assertNotIn("/healthz", edge)
        for config in (edge, pipe):
            self.assertIn("/admin/v1/ingestion/uploads", config)
            self.assertIn("proxy_buffering off;", config)
            self.assertIn("proxy_cache off;", config)
