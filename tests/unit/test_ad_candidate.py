"""Synthetic transport errors, manifest validation and activation boundaries."""
import hashlib
import json
import os
import socket
import ssl
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from ad_worker import candidate, transport
from ad_worker.lab_policy import ROLES
from ad_worker.policy import DEPARTMENTS


def inventory():
    return {
        "department_ous": {code: str(uuid4()) for code in DEPARTMENTS},
        "department_groups": {code: str(uuid4()) for code in DEPARTMENTS},
        "role_groups": {role: str(uuid4()) for role in ROLES},
        "retired_ou": {"retired": str(uuid4())},
    }


def verify(data):
    raw = json.dumps(data).encode()
    return candidate.check_inventory(raw, hashlib.sha256(raw).hexdigest())


class CandidateTests(unittest.TestCase):
    def test_role_gaps_or_extra_admin_stop(self):
        data = inventory()
        self.assertEqual(verify(data), 21)
        for roles in ({}, {"employee": str(uuid4())}, dict(data["role_groups"], admin=str(uuid4()))):
            with self.subTest(roles=len(roles)), self.assertRaisesRegex(ValueError, "role_groups"):
                verify(dict(data, role_groups=roles))

    def test_duplicate_or_unreviewed_inventory(self):
        data = inventory()
        data["retired_ou"]["retired"] = data["department_ous"]["ENG"]
        with self.assertRaises(ValueError):
            verify(data)
        with self.assertRaises(ValueError):
            candidate.check_inventory(b"{}", "0" * 64)
        duplicate = b'{"role_groups": {}, "role_groups": {}}'
        with self.assertRaisesRegex(ValueError, "duplicate"):
            candidate.check_inventory(duplicate, hashlib.sha256(duplicate).hexdigest())

    def test_local_or_cross_role_never_starts(self):
        with patch.object(candidate.probe, "check_container"), patch.object(candidate.probe, "main") as probe:
            for provider, role in (("local", "worker"), ("ad", "auth"), ("both", "worker")):
                with patch.dict(os.environ, {"COMPANY_AUTH_MODE": provider,
                                             "AD_CANDIDATE": "preflight", "PROBE_ROLE": role}):
                    with self.assertRaises(RuntimeError):
                        candidate.main()
            probe.assert_not_called()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.ctx = Mock(check_hostname=True, verify_mode=ssl.CERT_REQUIRED,
                        verify_flags=ssl.VERIFY_CRL_CHECK_LEAF)
        self.host = "directory.fixture.invalid"

    def test_dns_failure_does_not_retry_ip_or_alternate_port(self):
        with patch.object(socket, "create_connection", side_effect=socket.gaierror(socket.EAI_AGAIN, "DNS")) as dial:
            with self.assertRaises(socket.gaierror):
                transport.connect(self.ctx, self.host, 636)
            dial.assert_called_once_with((self.host, 636), timeout=7)
            self.ctx.wrap_socket.assert_not_called()

    def test_ldaps_refusal_or_timeout_no_clear_ldap(self):
        for exc in (ConnectionRefusedError(), TimeoutError()):
            with patch.object(socket, "create_connection", side_effect=exc) as dial:
                with self.assertRaises(type(exc)):
                    transport.connect(self.ctx, self.host, 636)
                dial.assert_called_once_with((self.host, 636), timeout=7)

    def test_tls_failure_closes_every_path(self):
        self.ctx.wrap_socket.side_effect = ssl.SSLCertVerificationError("untrusted fixture")
        for port in (636, 3269, 389, 3268):
            raw = Mock()
            with patch.object(socket, "create_connection", return_value=raw), \
                    patch.object(transport, "_upgrade") as upgrade:
                with self.assertRaises(ssl.SSLCertVerificationError):
                    transport.connect(self.ctx, self.host, port)
                self.assertEqual(upgrade.call_count, int(port in (389, 3268)))
                raw.close.assert_called_once()
                self.ctx.wrap_socket.assert_called_with(raw, server_hostname=self.host)

    def test_no_upgrade_no_credentials(self):
        for port in (389, 3268):
            raw = Mock()
            raw.recv.return_value = b""
            with patch.object(socket, "create_connection", return_value=raw):
                with self.assertRaises(EOFError):
                    transport.connect(self.ctx, self.host, port)
                raw.close.assert_called_once()
                raw.sendall.assert_called_once()
                self.assertIn(transport.START_TLS, raw.sendall.call_args.args[0])
                self.ctx.wrap_socket.assert_not_called()

    def test_revocation_and_name_check_are_mandatory(self):
        with patch.object(socket, "create_connection") as dial:
            for field, value in (("verify_flags", 0), ("check_hostname", False),
                                 ("verify_mode", ssl.CERT_NONE)):
                with patch.object(self.ctx, field, value), self.assertRaises(ValueError):
                    transport.connect(self.ctx, self.host, 3268)
            dial.assert_not_called()
