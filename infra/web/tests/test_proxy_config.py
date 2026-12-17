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

    def test_setup_links_use_only_web_pages_and_allowlisted_actions(self):
        edge = (PROXY / "web01-local-auth.conf.example").read_text()
        routes = re.findall(r"location ~ (\S+) \{([^{}]*)\}", edge)
        for path in ("/password-setup", "/password-setup/verify", "/password-setup/complete",
                     "/account-registration/password-setup", "/account-registration/password-setup/abc/reissue"):
            blocks = [block for regex, block in routes if re.fullmatch(regex, path)]
            self.assertEqual(len(blocks), 1)
            self.assertIn("upmutok-web-ui-proxy.conf", blocks[0])
            self.assertIn("access_log off;", blocks[0])
        for path in ("/api/v1/auth/applications/password-setup/complete",
                     "/api/v1/auth/applications/abc/password-setup", "/password-setup/unknown"):
            self.assertFalse(any(re.fullmatch(regex, path) for regex, _ in routes))

    def test_auth_chain_replaces_external_forwarding_headers(self):
        edge = (PROXY / "web01-local-auth.conf.example").read_text()
        app = (PROXY / "app01-internal-tls.conf.example").read_text()
        legacy = (PROXY / "app01.conf").read_text()
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", edge)
        self.assertIn("default $remote_addr;", app)
        self.assertIn("192.168.0.151 $http_x_forwarded_for;", app)
        self.assertIn("proxy_set_header X-Forwarded-For $upmutok_app_client_ip;", app)
        self.assertNotIn("$proxy_add_x_forwarded_for", legacy)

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
