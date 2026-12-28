import os
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
import access_authority as acl
import access_provider as ap
import access_worker as worker
from test_shared import W,P,I,E,A,B,C,H,U,V,SEL
from notice_adapter import scope_for

G,R,O,T = (str(i)*18 for i in range(5,9))


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.q=scope_for(SEL)
        self.routing=dict(enabled=True,complete=True,generation=7,workspace=W,project=P,channel=H,
                          audience="personal",guild=G,member_count=3,registered=[A,U],slug="team2",
                          bindings=[dict(active=True,discord=d,plane=p) for d,p in ((U,A),(V,B),(O,C))])
        self.event=dict(complete=True,generation=7,workspace=W,project=P,kind="assignment",item=I,event=E,
                        actor=C,owners=[A],active_members=[A,B,C],original_mentions=[],current_mentions=[],
                        item_public=True,event_public=True)
        self.guild=dict(id=G,owner_id=O,roles=[dict(id=G,permissions="0"),dict(id=R,permissions="1024"),
                                             dict(id=T,permissions="8")])
        self.channel=dict(id=H,type=0,guild_id=G,permission_overwrites=[])
        self.members=[{"user":{"id":d},"roles":rs} for d,rs in ((U,[R]),(V,[]),(O,[]))]
        self.readable={A,C}
        self.work=dict(id=I,project=P,workspace=W,archived_at=None,deleted_at=None,name="EXCLUDED_MARKER")
        self.comment=dict(id=E,issue=I,project=P,workspace=W,actor=C,deleted_at=None,access="PUBLIC")
        self.directory=dict(results=[dict(id=u,is_active=True,role=15) for u in (A,B,C)],total_results=3)
        self.gen=lambda:7
        self.routing["observed"]=self.event["observed"]=time.monotonic()

    def discord(self,path,params):
        if path=="/guilds/"+G:return self.guild
        if path=="/channels/"+H:return self.channel
        if path!="/guilds/"+G+"/members":raise ValueError
        return [row for row in self.members if int(row["user"]["id"])>int(params["after"])][:params["limit"]]

    def plane(self,p,path):
        if path=="/api/v1/users/me/":return dict(id=p)
        if p not in self.readable:raise PermissionError
        if path.endswith("/project-members-lite/"):return self.directory
        if path.endswith("/comments/"+E+"/"):return self.comment
        if path.endswith("/work-items/"+I+"/"):return self.work
        raise ValueError

    def fetch(self,q):
        return ap.collect(q,self.routing,self.event,self.discord,self.plane,self.gen)

    def allow(self):
        return acl.decide(self.q,self.fetch)

    def test_proof_and_redaction(self):
        self.assertTrue(self.allow())
        out=json.dumps(ap.snapshot(self.fetch(self.q),7))
        self.assertNotIn("EXCLUDED_MARKER",out)
        self.assertNotIn("team2",out)
        self.assertEqual(acl.viewers(ap.discord_channel(self.discord,G,H,3,page_size=1)),{U,O})

    def test_not_enough_to_check_owner_of_plane_token(self):
        original=self.plane
        self.plane=lambda _,path:original(A,path)
        self.assertFalse(self.allow())

    def test_guild_owner_and_admin_override(self):
        self.readable.remove(C)
        self.assertFalse(self.allow())
        self.readable.add(C)
        self.members[1]["roles"]=[T]
        self.channel["permission_overwrites"]=[dict(id=V,type=1,allow="0",deny="1024")]
        self.assertFalse(self.allow())
        self.readable.add(B)
        self.assertTrue(self.allow())

    def test_role_then_person_override(self):
        self.channel["permission_overwrites"]=[dict(id=R,type=0,allow="0",deny="1024")]
        self.assertFalse(self.allow())
        self.channel["permission_overwrites"].append(dict(id=U,type=1,allow="1024",deny="0"))
        self.assertTrue(self.allow())
        self.channel["permission_overwrites"].append(dict(id=V,type=1,allow="1024",deny="0"))
        self.assertFalse(self.allow())

    def test_everyone_and_duplicate_rule(self):
        rule=dict(id=G,type=0,allow="1024",deny="0")
        self.channel["permission_overwrites"]=[rule]
        self.assertFalse(self.allow())
        self.readable.add(B)
        self.assertTrue(self.allow())
        self.channel["permission_overwrites"].append(rule)
        self.assertFalse(self.allow())

    def test_incomplete_pages_and_scope(self):
        self.routing["member_count"]=5
        self.assertFalse(self.allow())
        self.routing["member_count"]=3
        self.channel["type"]=11
        self.assertFalse(self.allow())
        self.channel.update(type=0,guild_id=R)
        self.assertFalse(self.allow())

    def test_revoked_mapping(self):
        self.routing["bindings"][0]["active"]=False
        self.assertFalse(self.allow())
        self.routing["bindings"][0].update(active=True,plane=B)
        self.assertFalse(self.allow())

    def test_revoked_or_changed(self):
        for k,v in (("owners",[]),("active_members",[A]),("event_public",False),("item_public",False),
                    ("complete",False),("event",B),("item",C)):
            with self.subTest(k=k):
                old=self.event[k]
                self.event[k]=v
                self.assertFalse(self.allow())
                self.event[k]=old

    def test_comment_revoke(self):
        self.q.update(kind="comment")
        self.event.update(kind="comment",original_mentions=[A],current_mentions=[A],owners=[])
        self.assertTrue(self.allow())
        self.event["current_mentions"]=[]
        self.assertFalse(self.allow())
        self.event["owners"]=[A]
        self.comment["access"]="INTERNAL"
        self.assertTrue(self.allow())
        self.comment["actor"]=B
        self.assertFalse(self.allow())
        self.comment["actor"]=C
        self.readable.remove(C)
        self.assertFalse(self.allow())
        self.readable.add(C)
        self.comment.update(access="PUBLIC",issue=B)
        self.assertFalse(self.allow())

    def test_active_lite_authoritative_for_all_viewers(self):
        for change in (dict(is_active=False),dict(is_active=1),dict(is_bot=True),dict(id=A)):
            self.directory["results"][2]=dict(dict(id=C,is_active=True,role=15),**change)
            self.assertFalse(self.allow())
        self.directory["results"][2]=dict(id=C)
        self.assertFalse(self.allow())

    def test_role_required_even_when_subject_get_succeeds(self):
        self.q.update(kind="comment")
        self.event.update(kind="comment")
        self.comment["access"]="INTERNAL"
        for index in (0,2):  # recipient and guild owner
            row=self.directory["results"][index]
            for role in (15,20,5,10,21,15.0,"15",True,None):
                with self.subTest(index=index, role=role):
                    row["role"]=role
                    self.assertEqual(self.allow(),type(role) is int and role in (15,20))
            del row["role"]
            self.assertFalse(self.allow())
            row["role"]=15

    def test_visible_bot_and_orphan_override_deny(self):
        self.members[0]["user"]["bot"]=True
        self.assertFalse(self.allow())
        del self.members[0]["user"]["bot"]
        self.channel["permission_overwrites"]=[dict(id=T,type=1,allow="1024",deny="0")]
        self.assertFalse(self.allow())

    def test_incomplete_lite_page_denies(self):
        self.directory.update(next_page_results=True)
        self.assertFalse(self.allow())
        self.directory.update(next_page_results=False,total_results=4)
        self.assertFalse(self.allow())

    def test_wrong_subject_or_hidden(self):
        self.work["workspace"]=I
        self.assertFalse(self.allow())
        self.work.update(workspace=W,private=True)
        self.assertFalse(self.allow())

    def test_generation_changed_and_inventory_failure(self):
        self.gen=iter((7,8)).__next__
        self.assertFalse(self.allow())
        self.gen=lambda:7
        self.discord=lambda *_:(_ for _ in ()).throw(TimeoutError())
        self.assertFalse(self.allow())

    def test_partial_or_unknown_member(self):
        self.members[0]["roles"]=[H]
        self.assertFalse(self.allow())
        self.members[0]["roles"]=[R]
        self.members[1]=self.members[0]
        self.assertFalse(self.allow())

    def test_cached_inputs_and_ambiguous_grants(self):
        self.routing["observed"]-=3
        self.assertFalse(self.allow())
        self.routing["observed"]=time.monotonic()
        self.work["access"]=False
        self.assertFalse(self.allow())

    def test_readonly_archive_all_viewers(self):
        self.q.update(audience="archive",recipients={})
        self.routing.update(audience="archive",registered=[])
        self.assertTrue(self.allow())
        self.readable.remove(C)
        self.assertFalse(self.allow())


class WorkerTests(unittest.TestCase):
    def setUp(self):
        fixture=ProofTests()
        fixture.setUp()
        self.q=fixture.q
        self.proof=fixture.fetch(self.q)
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d=Path(self.tmp.name)
        self.rev=self.d/"generation.json"
        self.rev.write_text("7")
        self.rev.chmod(0o600)
        self.file=self.d/("-".join(self.q[k] for k in ("workspace","project","item","kind","event","channel"))+".json")
        self.file.write_text(json.dumps(ap.snapshot(self.proof,7)))
        self.file.chmod(0o600)

    def allow(self):
        return acl.decide(self.q,lambda q:worker.read_only_snapshot(q,self.d,os.getuid()))

    def test_store_revocation(self):
        self.assertTrue(self.allow())
        self.rev.write_text("8")
        self.assertFalse(self.allow())
        self.rev.unlink()
        self.assertFalse(self.allow())

    def test_store_permissions_and_symlink(self):
        self.file.chmod(0o644)
        self.assertFalse(self.allow())
        self.file.chmod(0o600)
        old=self.file.rename(self.d/"old")
        self.file.symlink_to(old)
        self.assertFalse(self.allow())

    def test_bad_data_and_stale(self):
        self.file.write_text('{"generation":7,"generation":7}')
        self.assertFalse(self.allow())
        s=ap.snapshot(self.proof,7)
        s["proof"]["revision_time"]-=10
        self.file.write_text(json.dumps(s))
        self.assertFalse(self.allow())

    def simulated(self,mode):
        # Accept=yes hands one connected fd to the process. No system manager is touched.
        child=r'''
import sys,os,time,socket
from pathlib import Path
import access_worker as worker
def get(q):
    if sys.argv[2]=="slow": time.sleep(3)
    if sys.argv[2]=="crash": os._exit(12)
    return worker.read_only_snapshot(q,Path(sys.argv[1]),os.getuid())
with socket.socket(fileno=0) as s:
    worker.one(s,get,os.getuid(),0.15)
'''
        self.path=self.d/"local.sock"
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener, socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as c:
            listener.bind(str(self.path))
            listener.listen(1)
            c.settimeout(1.5)
            c.connect(str(self.path))
            conn,_=listener.accept()
            with conn:
                proc=subprocess.Popen([sys.executable,"-ESB","-c",child,str(self.d),mode],stdin=conn,
                                      stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            with proc:
                try:
                    c.sendall(json.dumps(self.q).encode()+b"\n")
                    result=c.recv(8192)
                except (ConnectionResetError,BrokenPipeError):
                    result=b""
                proc.wait(2)
        self.path.unlink()
        return proc.returncode,result

    def test_start_stop_and_recover(self):
        rc,data=self.simulated("good")
        self.assertEqual(rc,0)
        self.assertEqual(json.loads(data)["scope"],self.q)
        self.assertFalse(acl.ask(str(self.path),self.q,server_uid=os.getuid()))
        self.assertEqual(self.simulated("crash"),(12,b""))
        self.assertTrue(json.loads(self.simulated("good")[1])["mapping_verified"])

    def test_deadline(self):
        start=time.monotonic()
        self.assertEqual(self.simulated("slow"),(0,b""))
        self.assertLess(time.monotonic()-start,1.5)
