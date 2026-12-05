from pathlib import Path
import re
from unittest import TestCase


class SearchProxyConfigTest(TestCase):
    def test_public_search_route_has_verified_app_tls(self):
        config = Path(__file__).resolve().parents[2] / "reverse-proxy" / "web01-ui-candidate.conf"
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
