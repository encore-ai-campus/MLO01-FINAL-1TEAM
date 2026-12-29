"""No actual HTTP, system service or credentials."""
import json
import os
import socket
import tempfile
import threading
import io
import struct
import relay
import test_card_policy as policy
from test_recipients import DESTS
from test_relay import ARCHIVE,PERSONAL
import time
import unittest
from uuid import UUID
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

    def push(self, batch=None, report=None):
        x=self.case
        return pub.publish_batch(self.batch if batch is None else batch,x.discord,x.plane,
                                 x.gen,root=self.root,owner=os.getuid(),report=report)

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

    def delayed(self,size,count):
        x=self.case
        x.q["kind"]=x.event["kind"]="comment"
        x.members[1]["roles"]=[fixture.R]
        x.readable.add(fixture.B)
        for i in range(3,size):
            d,p=str(10**17+i),str(UUID(int=100+i))
            x.members.append(dict(user=dict(id=d),roles=[fixture.R]))
            x.routing["bindings"].append(dict(discord=d,plane=p,active=True))
            x.directory["results"].append(dict(id=p,role=15,is_active=True))
            x.event["active_members"].append(p)
            x.readable.add(p)
        x.directory["total_results"]=x.routing["member_count"]=size
        if count==2:
            self.batch.append((dict(self.q,event=fixture.B),x.routing,dict(x.event,event=fixture.B)))
        self.calls=[]
        discord,plane=x.discord,x.plane
        def dg(path,params):
            self.calls.append(path)
            time.sleep(0.1)
            return discord(path,params)
        def pg(person,path):
            time.sleep(0.1)
            if path.endswith("/comments/"+fixture.B+"/"):
                return dict(x.comment,id=fixture.B)
            return plane(person,path)
        x.discord,x.plane=dg,pg

    def test_six_viewers_deadline(self):
        self.delayed(6,1)
        self.assertTrue(self.push())
        self.assertTrue(acl.decide(self.q,self.read))

    def on_demand(self,inputs):
        x=self.case
        path=self.root/"collector.sock"
        path.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen(1)
            listener.settimeout(3)
            failures=[]
            def collect():
                try:
                    with listener.accept()[0] as peer:
                        pub.serve_collection(peer,os.getuid(),inputs,x.discord,x.plane,x.gen)
                except Exception as e:
                    failures.append(e)
            task=threading.Thread(target=collect)
            task.start()
            server,client=socket.socketpair()
            with server,client:
                client.sendall(json.dumps(self.q).encode()+b"\n")
                worker.one(server,worker.bound_provider(890,lambda q:worker.request_proof(
                    q,path,os.getuid())),os.getuid())
                server.close()
                data=client.recv(8192)
            task.join(4)
            self.assertFalse(task.is_alive())
            self.assertFalse(failures)
            return json.loads(data)

    def test_live_request_recovers_and_rechecks_role(self):
        self.delayed(6,1)
        x=self.case
        def inputs(q):
            self.assertEqual(q,self.q)
            return dict(x.routing,observed=time.monotonic()),dict(x.event,observed=time.monotonic())
        self.assertEqual(self.on_demand(lambda q:(None,None)),dict(scope=self.q,pending=True))
        reply=self.on_demand(inputs)
        self.assertTrue(reply["all_viewers_can_read"])
        self.assertGreater(reply["valid_until"],time.monotonic())
        x.directory["results"][2]["role"]=5
        self.assertEqual(self.on_demand(inputs),{})

    def test_slow_source_returns_pending_in_budget(self):
        self.q["kind"]=self.case.event["kind"]="comment"
        gate=threading.Event()
        start=time.monotonic()
        try:
            result=self.on_demand(lambda q:(gate.wait(4),None))
            self.assertLess(time.monotonic()-start,2)
            self.assertEqual(result,dict(scope=self.q,pending=True))
        finally:
            gate.set()

    def test_failed_write_invalidates_before_allocation_and_removes_staging(self):
        self.assertTrue(self.push())
        temp=self.root/(".pending-"+"0"*24)
        temp.write_text("stale")
        status={}
        with patch.object(pub,"_atomic",side_effect=OSError()):
            self.assertFalse(self.push(report=status))
        self.assertEqual(status,{"status":"failed-write"})
        self.assertFalse(temp.exists())
        self.assertFalse(acl.decide(self.q,self.read))
        self.assertFalse(self.push([],report=status))
        self.assertEqual(status,{"status":"revoked"})

    def test_concurrent_writer_fails_closed(self):
        status={}
        fd=os.open(self.root,os.O_DIRECTORY)
        try:
            pub.fcntl.flock(fd,pub.fcntl.LOCK_EX)
            self.assertFalse(self.push(report=status))
            self.assertEqual(status,{"status":"failed-lock"})
        finally:
            os.close(fd)

    def test_partial_timeout_keeps_valid_proof(self):
        self.delayed(3,2)
        x=self.case
        original=x.plane
        def read(person,path):
            if path.endswith("/comments/"+fixture.B+"/"):
                raise TimeoutError()
            return original(person,path)
        x.plane=read
        report={}
        self.assertTrue(self.push(report=report))
        self.assertEqual(report,{0:"published",1:"pending","status":"published"})
        self.assertTrue(acl.decide(self.q,self.read))
        self.assertFalse(acl.decide(self.batch[1][0],self.read))

    def test_two_comments_share_discord_only_within_batch(self):
        self.delayed(3,2)
        self.assertTrue(self.push())
        self.assertEqual(len(self.calls),3)
        self.assertTrue(all(acl.decide(q,self.read) for q,_,_ in self.batch))

    def test_partial_denial_does_not_erase_valid_sibling(self):
        self.delayed(3,2)
        self.batch[1][2]["event_public"]=False
        self.assertTrue(self.push())
        self.assertTrue(acl.decide(self.q,self.read))
        self.assertFalse(acl.decide(self.batch[1][0],self.read))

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
        Mock.status=429
        self.assertRaises(TimeoutError,p,A,"/api/v1/users/me/")

    def test_personal_read_requires_own_identity(self):
        self.case.plane=lambda *_:{"id":A}
        self.assertFalse(self.push())
        self.assertFalse(acl.decide(self.q,self.read))


class RetryContract(unittest.TestCase):
    start=policy.CardPolicy.start
    read=policy.CardPolicy.read
    enqueue=policy.CardPolicy.enqueue
    drain=policy.CardPolicy.drain
    states=policy.CardPolicy.states

    def setUp(self):
        original=relay.audience_allowed
        policy.CardPolicy.setUp(self)
        self.mode="pending"
        def check(*args):
            with patch.object(relay.socket,"socket") as make:
                peer=make.return_value.__enter__.return_value
                peer.getsockopt.return_value=struct.pack("3i",10,0,0)
                def response(*_):
                    q=json.loads(peer.sendall.call_args.args[0])
                    result={}
                    if self.mode=="pending":
                        result=dict(scope=q,pending=True)
                    elif self.mode=="grant":
                        result=dict(scope=q,all_viewers_can_read=True,not_private=True,
                                    mapping_verified=True,valid_until=time.monotonic()+1)
                    return io.BytesIO(json.dumps(result).encode()+b"\n")
                peer.makefile.side_effect=response
                return original(*args)
        self.check.side_effect=check

    def first(self):
        with patch.object(relay.time,"time",return_value=100):
            ev=self.enqueue()
            self.drain()
        self.assertEqual(self.states(),{DESTS[ARCHIVE]:"SENT",DESTS[PERSONAL]:"RETRY"})
        self.assertEqual([h for h,_ in self.sent],[ARCHIVE])
        self.q=relay.Queue(self.q.path)
        self.assertFalse(self.q.enqueue(ev))

    def test_pending_then_grant_once(self):
        self.first()
        self.mode="grant"
        with patch.object(relay.time,"time",return_value=110):
            self.drain()
            self.drain()
        self.assertEqual([h for h,_ in self.sent],[ARCHIVE,PERSONAL])

    def test_pending_then_denied_never_posts(self):
        self.first()
        self.mode="deny"
        self.drain()
        self.assertEqual(self.states()[DESTS[PERSONAL]],"HELD")
        self.assertEqual([h for h,_ in self.sent],[ARCHIVE])

    def test_pending_exhaustion(self):
        self.first()
        for t in (110,130,220,310,400):
            with patch.object(relay.time,"time",return_value=t):
                self.drain()
        self.assertEqual(self.states()[DESTS[PERSONAL]],"HELD")
        self.assertEqual([h for h,_ in self.sent],[ARCHIVE])
