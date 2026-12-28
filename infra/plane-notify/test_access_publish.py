"""No actual HTTP, system service or credentials."""
import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import access_authority as acl
import access_publish as pub
import access_worker as worker
import test_access_provider as fixture
from test_shared import A,H,U,I,E


class Published(unittest.TestCase):
    def setUp(self):
        case = self.case = fixture.ProofTests()
        case.setUp()
        self.q = case.q
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o750)
        self.batch = [(self.q,case.routing,case.event)]

    def push(self, batch=None):
        x=self.case
        return pub.publish_batch(self.batch if batch is None else batch,x.discord,x.plane,
                                 x.gen,root=self.root,owner=os.getuid())

    def read(self,q):
        return worker.read_only_snapshot(q,self.root,os.getuid())

    def test_complete_proof_and_receipt(self):
        self.assertTrue(self.push())
        self.assertTrue(acl.decide(self.q,self.read))
        self.assertTrue(all(f.stat().st_mode & 0o777==0o640 for f in self.root.iterdir()))
        self.assertFalse(any("EXCLUDED_MARKER" in f.read_text() for f in self.root.iterdir()))
        server, client = socket.socketpair()
        with server, client:
            client.sendall(json.dumps(self.q).encode()+b"\n")
            worker.one(server,worker.bound_provider(0,self.read),os.getuid())
            self.assertEqual(json.loads(client.recv(8192))["scope"],self.q)

    def test_revocation_and_offline(self):
        self.assertTrue(self.push())
        self.case.plane=lambda *_: (_ for _ in ()).throw(TimeoutError())
        self.assertFalse(self.push())
        self.assertFalse(acl.decide(self.q,self.read))

    def test_empty_batch_revoke(self):
        self.assertTrue(self.push())
        self.assertFalse(self.push([]))
        self.assertFalse(acl.decide(self.q,self.read))

    def test_cannot_reuse_older_epoch(self):
        self.assertTrue(self.push())
        f=next(self.root.glob("*-*.json"))
        old=f.read_bytes()
        self.assertTrue(self.push())
        f.write_bytes(old)
        self.assertFalse(acl.decide(self.q,self.read))

    def test_late_change(self):
        self.case.gen=iter([7,7,7,8]).__next__
        self.assertFalse(self.push())
        self.assertFalse(acl.decide(self.q,self.read))

    def test_incomplete_or_duplicate_set(self):
        self.assertFalse(self.push(self.batch*2))
        self.assertFalse(acl.decide(self.q,self.read))

    def test_expiry(self):
        self.assertTrue(self.push())
        self.assertFalse(acl.decide(self.q,self.read,now=lambda:time.monotonic()+3))
        self.case.event["observed"]-=3
        self.assertFalse(self.push())

    def test_root_assignment_and_relay_fence(self):
        self.assertTrue(self.push())
        self.assertTrue(acl.decide(self.q,worker.bound_provider(0,self.read)))
        self.assertFalse(acl.decide(self.q,worker.bound_provider(890,self.read)))
        ticket=dict(self.q,kind="ticket",event=I)
        self.assertRaises(ValueError,worker.bound_provider(0,lambda q:q),ticket)
        self.assertEqual(worker.bound_provider(890,lambda q:q)(ticket),ticket)

    def test_unknown_peer(self):
        server, client = socket.socketpair()
        with server, client:
            with self.assertRaises(ValueError):
                worker.dispatch(server,self.read,lambda _:SimpleNamespace(pw_uid=os.getuid()+1))

    def test_dynamic_relay(self):
        self.q["kind"]=self.case.event["kind"]="comment"
        self.assertTrue(self.push())
        server, client = socket.socketpair()
        with server, client:
            client.sendall(json.dumps(self.q).encode()+b"\n")
            worker.dispatch(server,self.read,lambda _:SimpleNamespace(pw_uid=os.getuid()))
            self.assertTrue(json.loads(client.recv(8192))["all_viewers_can_read"])

    def test_get_only_and_no_redirect(self):
        calls=[]
        class Mock:
            status=200
            def __init__(s,host,**kwargs):s.host=host
            def request(s,verb,path,headers):calls.append((s.host,verb,path))
            def getresponse(s):return s
            def read(s,limit):return b"{}"
            def close(s):pass
        d,p=pub.readers("https://plane.invalid",lambda:{"Authorization":"Bot synthetic"},
                        lambda k:{"X-API-Key":"synthetic"},Mock)
        d("/channels/"+H,{})
        p(A,"/api/v1/users/me/")
        self.assertEqual(calls,[("discord.com","GET","/api/v10/channels/"+H),
                                ("plane.invalid","GET","/api/v1/users/me/")])
        self.assertRaises(ValueError,d,"/webhooks/1",{})
        self.assertRaises(ValueError,p,A,"https://other.invalid/")
        Mock.status=302
        self.assertRaises(ValueError,p,A,"/api/v1/users/me/")
        self.assertEqual(len(calls),3)

    def test_personal_read_requires_own_identity(self):
        self.case.plane=lambda *_:{"id":A}
        self.assertFalse(self.push())
        self.assertFalse(acl.decide(self.q,self.read))
