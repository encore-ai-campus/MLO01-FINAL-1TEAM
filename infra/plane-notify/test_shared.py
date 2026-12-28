"""Integration checks use local Unix sockets, synthetic facts and no real recipients."""
import json
import os
from dataclasses import replace
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from uuid import UUID
from unittest.mock import patch

import access_authority as ac
import discord_cards as cd
import notice_adapter as na
import relay


W,P,I,E,A,B,C = [str(UUID(int=n)) for n in range(1,8)]
U,V,H,J = [str(n)*18 for n in range(1,5)]
PROFILE = na.Profile(W,P,"team2","https://plane.invalid","MLO01FINAL","합성 프로젝트",
                     names={A:"담당 가",B:"이전 나",C:"기획 다"},personal_details=True,
                     mention_recipient=True)
SEL = na.Selected(W,P,I,E,206,"담당자 변경",H,"personal",A,U,"2026-12-24T04:51:49Z",actor=C,previous=(B,))
CUR = na.Current(W,P,I,E,206,H,"personal",(A,),(A,U),True,True,True,True,True,
                 "점검",C,"Check","높음","2026-12-01","2026-12-31",
                 "문단\n\n1. 확인\n- 목록",(901,),(902,))
CH = ac.Channel((ac.Member(U,frozenset({"team"})),ac.Member(V,frozenset())),
                frozenset(),-1,{"team":1},{},True)
ARCH = replace(SEL,channel=J,audience="archive",member="",discord="")
ACUR = replace(CUR,actual_channel=J,audience="archive",registration=())


def facts(**kw):
    return replace(ac.Evidence(W,P,I,"assignment",E,H,"personal",CH,{U:A,V:B},
                               frozenset({A,B}),frozenset({A}),frozenset({A}),(A,U),
                               time.monotonic(),True,True,True),**kw)


def build(s=SEL,x=CUR,profile=PROFILE,authority=None,refs=None):
    return na.render(profile,s,lambda _:x,authority or (lambda q:ac.decide(q,lambda _:facts())),refs)


def body(m):
    return json.dumps(m.payload,ensure_ascii=False)


class Contracts(unittest.TestCase):
    def test_invalid_card_held_before_transport(self):
        cfg = relay.Config(W,P,"team2","https://plane.invalid","","archive",{},ticket_mode="archive")
        e = relay.normalize(dict(workspace_id=W,event="issue",action="created",
                                 data=dict(id=I,project_id=P,sequence_id=206)),cfg)
        with tempfile.TemporaryDirectory() as tmp:
            q=relay.Queue(str(Path(tmp)/"synthetic.sqlite"))
            self.assertTrue(q.enqueue(e))
            self.assertTrue(q.route_one(cfg,{"archive":J}))
            with patch.object(relay,"discord_channel",return_value=J):
                q.send_one(replace(cfg,icon="bad"),{"archive":J},lambda *_:self.fail("unexpected post"))
            with q.db() as db:
                self.assertEqual(db.execute("SELECT state FROM deliveries").fetchall(),[("HELD",)])

    def test_shared_render_functions(self):
        for name in ("timestamp","embed","detail_embed","clean_discord","preview_fields","excerpt"):
            self.assertIs(getattr(relay,name),getattr(cd,name))
        self.assertIs(na.cards,cd)
        self.assertNotIn("relay",vars(na))

    def test_notice_before_after(self):
        r=build(refs=lambda _,n:n==901)
        self.assertEqual(r.state,"DETAIL")
        m=r.payload
        self.assertEqual(m["allowed_mentions"],dict(users=[U],roles=[],parse=[]))
        for value in ("점검","업무 작성자","담당자","이전 나","추가","해제",
                      "MLO01FINAL-901","13:51:49 KST","시작일","마감일","Check","기획 다","• 목록"):
            self.assertIn(value,body(r))
        self.assertNotIn("MLO01FINAL-902",body(r))
        self.assertEqual(m["username"],"Plane Notification")
        self.assertEqual(m["embeds"][0]["color"],0xF1C40F)
        self.assertNotIn("avatar_url",m)

    def test_created_assigned_and_reassigned_are_distinct(self):
        for label in ("신규 업무","신규·배정","신규 배정","재배정"):
            result=build(replace(SEL,label=label,previous=None))
            self.assertEqual(result.payload["embeds"][0]["fields"][0]["value"],label)
            self.assertNotIn("이전 담당자",body(result))
        self.assertEqual(build(replace(SEL,label="발송 실패")),na.HELD)

    def test_no_invented_values(self):
        empty=replace(CUR,title="",creator="",state="",start="",due="",body="",priority="")
        m=build(replace(SEL,at="",observed_at=SEL.at,actor="",previous=None),empty)
        self.assertIn("감지 일시",body(m))
        for k in ("발생 일시","업무 작성자","마감일","시작일","본문","이벤트 발생자","이전 담당자"):
            self.assertNotIn(k,body(m))
        self.assertEqual(build(replace(SEL,at="")),na.HELD)

    def test_mapping_and_current_owner_fence(self):
        for k,v in [("actual_channel",J),("audience","archive"),("registration",(B,V)),("event",C),
                    ("number",900),("item",C),("recipient_verified",False),("owners",(B,)),("personal_read",False)]:
            self.assertEqual(build(x=replace(CUR,**{k:v})),na.HELD)
        self.assertEqual(build(x=replace(CUR,owners=()),profile=replace(PROFILE,personal_details=False)),na.HELD)

    def test_action_does_not_enlarge_scope(self):
        defaults=na.Profile(W,P,"team2","https://plane.invalid","MLO01FINAL")
        original=build(profile=defaults)
        self.assertEqual(original.state,"SUMMARY")
        self.assertEqual(original.payload["content"],"")
        self.assertEqual(original.payload["allowed_mentions"]["users"],[])
        p=replace(PROFILE,personal_details=False,long_comments=True)
        msg=build(profile=p,authority=lambda _:self.fail("not needed"))
        self.assertEqual(msg.state,"SUMMARY")
        self.assertNotIn(CUR.title,body(msg))
        self.assertTrue(p.long_comments)
        self.assertFalse(p.personal_details)

    def test_archive_fallback(self):
        p=replace(PROFILE,archive_details=True)
        for proof in (lambda q:False,lambda q:1,lambda q:(_ for _ in ()).throw(TimeoutError())):
            m=build(ARCH,ACUR,p,proof)
            self.assertEqual(m.state,"SUMMARY")
            self.assertEqual(m.payload["content"],"")
            self.assertNotIn(CUR.title,body(m))
            self.assertEqual(build(authority=proof),na.HELD)
        self.assertEqual(build(ARCH,replace(ACUR,actual_channel=H)),na.HELD)
        self.assertEqual(build(x=replace(CUR,public=False)),na.HELD)

    def test_archive_authorized(self):
        proof=lambda q:ac.decide(q,lambda _:facts(channel=J,audience="archive",registered=()))
        m=build(ARCH,ACUR,replace(PROFILE,archive_details=True),proof,lambda *_:True)
        self.assertEqual(m.state,"DETAIL")
        self.assertIn(CUR.title,body(m))
        self.assertEqual(m.payload["allowed_mentions"]["users"],[])
        for v in ("이전 나","선행 업무","관련 업무"):
            self.assertNotIn(v,body(m))

    def test_non_disclosure(self):
        for value in ("토 큰 = SIM_ONLY","Authorization: SIM_ONLY","Private Key = SIM_ONLY",
                      "비밀번호 SIM_ONLY","https://invalid.invalid/SIM_ONLY"):
            m=build(x=replace(CUR,title=value,body=value,priority=value))
            self.assertEqual(m.state,"DETAIL")
            self.assertNotIn("SIM_ONLY",body(m))
        self.assertEqual(build(profile=replace(PROFILE,icon="https://unsafe.invalid/a")),na.HELD)
        self.assertEqual(build(profile=replace(PROFILE,slug="a/../b")),na.HELD)
        self.assertEqual(build(profile=replace(PROFILE,base_url="https://safe.invalid/extra")),na.HELD)

    def test_long_body_and_icon(self):
        icon="https://cdn.discordapp.com/icons/"+"1"*18+"/"+"a"*32+".png"
        m=build(x=replace(CUR,body="한🌿"*210),profile=replace(PROFILE,icon=icon)).payload
        self.assertEqual(m["avatar_url"],icon)
        embed=m["embeds"][0]
        self.assertEqual(embed["author"]["icon_url"],icon)
        self.assertLessEqual(cd.units(embed["fields"][-2]["value"]),200)
        self.assertIn("본문 전체 확인",embed["fields"][-1]["value"])

    def test_strict_ping(self):
        e=dict(kind="ticket",item=I,sequence=206,time=cd.timestamp(SEL.at))
        for ids in ((U,V),("everyone",)):
            with self.assertRaises(ValueError):
                cd.embed(PROFILE,e,ids)


class Authority(unittest.TestCase):
    def grant(self,**kw):
        return ac.decide(na.scope_for(SEL),lambda _:facts(**kw))

    def test_binding(self):
        self.assertTrue(self.grant())
        for k,v in [("channel",J),("workspace",I),("item",E),("project",W),("event",I),
                    ("kind","comment"),("audience","archive"),("registered",(A,V))]:
            self.assertFalse(self.grant(**{k:v}))

    def test_hidden_viewer_and_admin(self):
        self.assertTrue(self.grant())
        admin=replace(CH.members[1],admin_or_owner=True)
        channel=replace(CH,members=(CH.members[0],admin),user_overrides={V:-1})
        self.assertFalse(self.grant(inventory=channel))
        self.assertTrue(self.grant(inventory=channel,readers=frozenset({A,B})))
        self.assertFalse(self.grant(inventory=channel,readers=frozenset({A,B}),mapping={U:A}))

    def test_override_order(self):
        self.assertFalse(self.grant(inventory=replace(CH,user_overrides={U:-1})))
        self.assertFalse(self.grant(inventory=replace(CH,user_overrides={V:1})))
        self.assertTrue(self.grant(inventory=replace(CH,everyone=1,user_overrides={V:-1})))
        self.assertFalse(self.grant(inventory=replace(CH,complete=False)))
        self.assertFalse(self.grant(inventory=replace(CH,role_overrides={"team":True})))

    def test_no_cache_and_deactivation(self):
        q=na.scope_for(SEL)
        stream=iter([facts(),facts(active=frozenset()),facts(owners=frozenset()),facts(readers=frozenset())])
        self.assertEqual([ac.decide(q,lambda _:next(stream)) for _ in range(4)],[True,False,False,False])
        self.assertFalse(self.grant(mapping={U:B,V:A}))
        self.assertFalse(self.grant(mapping={U:A,V:A}))

    def test_incomplete_stale_private(self):
        for kw in [dict(complete=False),dict(revision_time=time.monotonic()-3),
                   dict(revision_time=float("nan")),dict(event_public=False),dict(item_public=False)]:
            self.assertFalse(self.grant(**kw))

    def test_comment_mentions_and_ticket(self):
        q=dict(na.scope_for(SEL),kind="comment")
        for actor,mentioned,allow in [(C,True,True),(A,True,False),(C,False,False),("",True,False)]:
            x=facts(kind="comment",actor=actor,owners=frozenset(),mentions=frozenset({A} if mentioned else ()))
            self.assertEqual(ac.decide(q,lambda _:x),allow)
        self.assertTrue(ac.decide(dict(q,kind="ticket",event=I),lambda _:facts(kind="ticket",event=I)))

    def test_malformed(self):
        for delta in [dict(v=True),dict(channel=""),dict(recipients={}),dict(event="invalid"),
                      dict(audience="archive"),dict(recipients={A:U,B:V}),dict(text="extra")]:
            self.assertFalse(ac.decide(dict(na.scope_for(SEL),**delta),lambda _:facts()))

    def test_provider_failure(self):
        self.assertFalse(ac.decide(na.scope_for(SEL),lambda _:1/0))


class LocalSocket(unittest.TestCase):
    def test_relay_v1_wire_against_authority(self):
        # Connect the unmodified client to a test peer. Only an actual UID 0 is trusted.
        cfg = relay.Config(W,P,"team2","https://plane.invalid","","archive",{})
        event = dict(item=I,kind="comment",id=E)
        seen=[]
        def invoke(path):
            class Local(socket.socket):
                def connect(self,requested):
                    seen.append(requested)
                    return super().connect(path)
            with patch.object(relay.socket,"socket",Local):
                return relay.audience_allowed(cfg,event,H,{A:U})
        answer=self.request(lambda _:facts(kind="comment",actor=C),invoke)
        self.assertEqual(answer,os.getuid()==0)
        self.assertEqual(seen,["/run/plane-notify-access/check.sock"])

    def test_comment_and_ticket_over_socket(self):
        for kind,event in [("comment",E),("ticket",I)]:
            query=dict(na.scope_for(SEL),kind=kind,event=event)
            for accepted in [True,False]:
                def provide(q):
                    return facts(kind=kind,event=event,actor=C,event_public=accepted)
                self.assertEqual(self.request(provide,lambda path:ac.ask(path,query,server_uid=os.getuid())),accepted)

    def request(self,provider,callback,uid=None):
        with tempfile.TemporaryDirectory() as tmp,socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
            path=str(Path(tmp)/"test.sock")
            server.bind(path)
            server.listen(1)
            server.settimeout(2)
            thread=threading.Thread(target=ac.serve_once,args=(server,provider,os.getuid() if uid is None else uid))
            thread.start()
            try:
                return callback(path)
            finally:
                thread.join(3)
                self.assertFalse(thread.is_alive())

    def test_real_socket_and_revoked_retry(self):
        def invoke(path):
            return build(authority=lambda q:ac.ask(path,q,server_uid=os.getuid()))
        self.assertEqual(self.request(lambda _:facts(),invoke).state,"DETAIL")
        self.assertEqual(self.request(lambda _:facts(owners=frozenset()),invoke),na.HELD)
        self.assertEqual(self.request(lambda _:facts(),invoke,os.getuid()+1),na.HELD)
        self.assertEqual(self.request(lambda _:1/0,invoke),na.HELD)

    def test_unavailable_and_peer(self):
        q=na.scope_for(SEL)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(ac.ask(str(Path(tmp)/"missing.sock"),q))
        self.assertFalse(self.request(lambda _:facts(),lambda p:ac.ask(p,q,server_uid=os.getuid()+1)))

    def test_malformed_frames(self):
        def exchange(path,line):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(2)
                client.connect(path)
                client.sendall(line)
                client.shutdown(socket.SHUT_WR)
                try:return client.recv(8192)
                except ConnectionResetError:return b""
        for line in (b'{"v":1,"v":1}\n',b'x'*8192+b'\n',b'{}',b'\xff\n',b'{}\n'):
            result=self.request(lambda _:facts(),lambda p:exchange(p,line))
            self.assertNotIn(b"true",result)
