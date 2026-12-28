"""Synthetic inputs only. No service access. SQLite layout is a contract model, never production."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import notice_cutover as n
import notice_adapter as adapter

CH,HOOK,UID,MID = (str(i)*18 for i in range(1,5))
BASE="https://plane.invalid"
LINK=BASE+"/team2/browse/MLO01FINAL-206/"
ROW=n.Delivery("change-001",CH,HOOK,"personal",206,"신규·배정",BASE,LINK,UID,"2026-12-24T04:51:49Z")
OLD={"content":"[신규·배정] MLO01FINAL-206 · 배정 내역을 확인해 주세요.\n"+LINK,
     "allowed_mentions":{"parse":[]}}


def current(r):
    return n.Approval(r.key,r.channel,r.hook_id,r.audience,r.member,True,True,True)


def make(r=ROW,old=OLD):
    return n.summary(r,old,current(r))


def receipt(msg):
    return {"id":MID,"webhook_id":HOOK,"channel_id":CH,"content":msg["content"],
            "mentions":[],"mention_roles":[],"mention_everyone":False,
            "embeds":deepcopy(msg.get("embeds",[]))}


class Visibility(unittest.TestCase):
    def test_actual_minimum(self):
        for row in (ROW,replace(ROW,audience="archive",member="")):
            m=make(row,dict(OLD,content="SECRET_SAMPLE @person\n"+LINK))
            self.assertEqual(set(m),{"username","allowed_mentions","embeds","content"})
            self.assertEqual(m["username"],"Plane Manager")
            self.assertEqual(m["content"],"")
            self.assertEqual(m["allowed_mentions"],OLD["allowed_mentions"])
            self.assertNotIn("SECRET_SAMPLE",json.dumps(m))
            card=m["embeds"][0]
            self.assertEqual(card["title"],"MLO01FINAL-206 | 신규·배정")
            self.assertEqual(card["url"],LINK)
            self.assertEqual(card["footer"]["text"],"TEAM1 Plane Notifications")
            self.assertEqual([f["value"] for f in card["fields"]],
                             ["신규·배정","2026-12-24 13:51:49 KST",f"[Plane에서 업무 확인]({LINK})"])
            self.assertEqual(set(card),{"title","url","color","fields","footer"})

    def test_allowed_does_not_mean_ping(self):
        m=dict(OLD,allowed_mentions={"parse":[],"roles":[],"users":[UID],"replied_user":False})
        self.assertEqual(make(old=m)["content"],"")
        m["content"]=f"<@{UID}> "+m["content"]
        self.assertEqual(make(old=m)["content"],f"<@{UID}>")
        self.assertEqual(make(old=m)["allowed_mentions"],m["allowed_mentions"])
        self.assertIsNone(make(replace(ROW,audience="archive",member=""),m))

    def test_no_inferred_policy(self):
        for policy in (None,{},{"parse":["everyone"]},{"parse":[],"roles":[CH]},{"parse":[],"users":[MID]}):
            self.assertIsNone(make(old=dict(OLD,allowed_mentions=policy)))
        for v in ("<@"+MID+">","<@&"+UID+">","@everyone","@here"):
            self.assertIsNone(make(old=dict(OLD,content=v+" "+OLD["content"])))

    def test_time_and_type(self):
        for k in ("신규 업무","신규 배정","신규·배정","담당자 변경","담당자 해제","재배정"):
            m=make(replace(ROW,label=k,occurred="",observed="2026-12-24T01:00:00+09:00"))
            c=m["embeds"][0]
            self.assertEqual(c["fields"][0]["value"],k)
            self.assertEqual(c["fields"][1]["name"],"감지 일시")
            self.assertEqual(c["color"],0x2ECC71 if k.startswith("신규") else 0xE67E22)
        for t in ("","2026-12-24","2026-12-24T12:00:00"):
            self.assertIsNone(make(replace(ROW,occurred=t)))

    def test_unverified_and_untrusted_links(self):
        for k,v in (("key","other"),("channel",UID),("hook_id",UID),("member",CH),
                    ("enabled",False),("permitted",False),("fresh",False),("audience","archive")):
            self.assertIsNone(n.summary(ROW,OLD,replace(current(ROW),**{k:v})))
        for v in (LINK+"?s=untrusted",LINK.replace("206","205"),LINK.replace("plane.","other.")):
            self.assertIsNone(make(replace(ROW,original_link=v)))
        self.assertIsNone(make(old=dict(OLD,content="no link")))
        for v in (LINK+"?query",LINK+"#anchor",LINK+"more",LINK+" "+LINK):
            self.assertIsNone(make(old=dict(OLD,content=v)))

    def test_private_details_held_not_resent_as_summary(self):
        from uuid import UUID
        w,p,i,e,a,b=[str(UUID(int=j)) for j in range(1,7)]
        profile=adapter.Profile(w,p,"team2",BASE,"MLO01FINAL",names={a:"가",b:"나"},personal_details=True)
        s=adapter.Selected(w,p,i,e,206,"담당자 변경",CH,"personal",a,UID,ROW.occurred,actor=b,previous=(b,))
        x=adapter.Current(w,p,i,e,206,CH,"personal",(a,),(a,UID),True,True,True,True,True,
                          "모의 제목",b,"Check","높음","2026-12-24","2026-12-31","모의 본문",(201,),(202,))
        for proof in (lambda _:False,lambda _:None,lambda _:(_ for _ in ()).throw(TimeoutError())):
            self.assertEqual(adapter.render(profile,s,lambda _:x,proof),adapter.HELD)
        detail=adapter.render(profile,s,lambda _:x,lambda _:True,lambda _,k:k==201)
        text=json.dumps(detail.payload,ensure_ascii=False)
        for value in ("모의 제목","업무 작성자","담당자","이전 담당자","Check","높음","시작일","마감일","모의 본문","MLO01FINAL-201"):
            self.assertIn(value,text)
        self.assertNotIn("MLO01FINAL-202",text)
        self.assertIsNone(adapter.render(profile,s,lambda _:replace(x,owners=()),lambda _:True).payload)


class AdapterBridge(unittest.TestCase):
    def setUp(self):
        from uuid import UUID
        w,p,i,e,a,b=[str(UUID(int=j)) for j in range(1,7)]
        self.r=replace(ROW,source_event=e,source_item=i,plane_member=a)
        self.s=adapter.Selected(w,p,i,e,206,ROW.label,CH,"personal",a,UID,ROW.occurred,actor=b)
        self.cfg=adapter.Profile(w,p,"team2",BASE,"MLO01FINAL",personal_details=True,
                                 mention_recipient=True, names={a:"가",b:"나"})
        self.x=adapter.Current(w,p,i,e,206,CH,"personal",(a,),(a,UID),True,True,True,True,True,
                               title="점검",body="긴 본문"*101)
        self.calls=[]

    def build(self, old=OLD, check=current, **changes):
        def claim(r,version,digest):
            self.calls.append((version,digest))
            return True
        opts=dict(profile=self.cfg,selected=self.s,current=lambda _:self.x,
                  authority=lambda q:True,new_after_cutover=True)
        return adapter.prepare_notice(self.r,old,check,claim,**{**opts,**changes})

    def test_minimum_without_provider_and_closed_archive(self):
        self.assertEqual(self.build(profile=None,authority=None,current=None),make())
        self.r=replace(ROW,audience="archive",member="")
        self.assertEqual(self.build(profile=replace(self.cfg,archive_details=True)),make(self.r))

    def removal(self):
        self.r = replace(self.r, label="담당자 해제")
        self.s = replace(self.s, label=self.r.label, previous=(self.s.member,))
        self.x = replace(self.x, owners=())

    def test_unassignment_without_evidence_never_claims(self):
        self.removal()
        for cfg in (None, replace(self.cfg, personal_details=False), self.cfg):
            for changes in (dict(current=None), dict(selected=None),
                            dict(selected=replace(self.s, previous=None)),
                            dict(selected=replace(self.s, previous=(self.s.actor,))),
                            dict(selected=replace(self.s, event=self.s.item)),
                            dict(current=lambda _: replace(self.x, owners=(self.s.member,))),
                            dict(current=lambda _: replace(self.x, personal_read=False)),
                            dict(current=lambda _: replace(self.x, recipient_verified=False)),
                            dict(current=lambda _: replace(self.x, registration=()))):
                with self.subTest(profile=cfg is not None, field=next(iter(changes))):
                    self.assertIsNone(self.build(profile=cfg, **changes))
        self.assertEqual(self.calls, [])

    def test_unassignment_requires_bound_profile_and_guard(self):
        self.removal()
        self.assertIsNone(self.build(profile=None))
        self.assertIsNone(n.prepare(self.r, OLD, current, lambda *args: self.calls.append(args) or True,
                                    new_after_cutover=True))
        self.assertEqual(self.calls, [])

    def test_unassignment_only_one_original_minimum(self):
        self.removal()
        for details in (False, True):
            claims, sent = set(), []
            def reserve(row, version, digest):
                key = (row.key, row.channel)
                if key in claims:
                    return False
                claims.add(key)
                self.assertEqual(digest, n.fingerprint(make(self.r)))
                return True
            for _ in range(2):
                message = adapter.prepare_notice(
                    self.r, OLD, current, reserve, new_after_cutover=True,
                    profile=replace(self.cfg, personal_details=details), selected=self.s,
                    current=lambda _: self.x)
                if message:
                    sent.append(message)
            self.assertEqual(sent, [make(self.r)])
            self.assertEqual(len(claims), 1)

    def test_unassignment_destination_changed_after_read(self):
        self.removal()
        checks = iter([current(self.r), replace(current(self.r), permitted=False)])
        self.assertIsNone(self.build(profile=replace(self.cfg, personal_details=False),
                                     check=lambda _: next(checks)))
        self.assertEqual(self.calls, [])

    def test_no_scope_expansion_on_detail(self):
        msg=self.build()
        self.assertEqual(msg["allowed_mentions"],OLD["allowed_mentions"])
        self.assertEqual(msg["content"],"")
        self.assertNotIn("avatar_url",msg)
        self.assertIn("점검",msg["embeds"][0]["title"])
        self.assertEqual(msg["embeds"][0]["url"],LINK)
        self.assertIn("전체 확인",msg["embeds"][0]["fields"][-1]["value"])
        self.assertIn(LINK,msg["embeds"][0]["fields"][-1]["value"])
        self.assertEqual(self.calls,[("embed-v1",n.fingerprint(msg))])
        self.assertTrue(n.matches(self.r,msg,receipt(msg),MID))

    def test_detail_failure_never_claims_minimum(self):
        for overrides in (dict(authority=None),dict(authority=lambda _:False),
                          dict(profile=replace(self.cfg,personal_details=1)),
                          dict(current=lambda _:replace(self.x,owners=())),
                          dict(new_after_cutover=False)):
            self.assertIsNone(self.build(**overrides))
        self.assertEqual(self.calls,[])

    def test_wrong_binding_held(self):
        for key in ("event","item","member","discord","number","channel","label","at"):
            self.assertIsNone(self.build(selected=replace(self.s,**{key:"other"})))
        self.assertEqual(self.calls,[])

    def test_destination_changed_during_lookup(self):
        checks=iter([current(self.r),replace(current(self.r),channel=UID)])
        self.assertIsNone(self.build(check=lambda _:next(checks)))
        self.assertEqual(self.calls,[])


class Handover(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name)
        self.state=sqlite3.connect(self.folder/"state.sqlite")
        self.db=sqlite3.connect(self.folder/"outbox.sqlite")
        self.addCleanup(self.state.close)
        self.addCleanup(self.db.close)
        with self.state:
            self.state.execute("CREATE TABLE scan(checkpoint INTEGER)")
            self.state.execute("INSERT INTO scan VALUES(47)")
        with self.db:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("""CREATE TABLE deliveries(k TEXT,ch TEXT,hook TEXT,fmt TEXT,state TEXT,
                             digest TEXT,mid TEXT,PRIMARY KEY(k,ch))""")

    def claim(self,r,fmt,digest):
        with self.db:
            return self.db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?,?,?)",
                       (r.key,r.channel,r.hook_id,fmt,"SENDING",digest,"")).rowcount==1

    def old(self,state="UNKNOWN"):
        with self.db:
            self.db.execute("INSERT INTO deliveries VALUES(?,?,?,?,?,?,?)",
                          (ROW.key,CH,HOOK,"legacy",state,"old_digest",MID))
        return n.Record(*self.db.execute("SELECT * FROM deliveries").fetchone())

    def send(self,r=ROW):
        return n.prepare(r,OLD,current,self.claim,new_after_cutover=True)

    def test_pending_preserved(self):
        row=self.old("PENDING")
        self.assertEqual(n.reconcile(ROW,row),"ORIGINAL_QUEUE")
        self.assertIsNone(self.send())
        self.assertEqual(n.Record(*self.db.execute("SELECT * FROM deliveries").fetchone()),row)

    def test_preexisting_without_cutover_proof(self):
        self.assertIsNone(n.prepare(ROW,OLD,current,self.claim))
        self.assertFalse(self.db.execute("SELECT 1 FROM deliveries").fetchall())

    def test_no_blind_retry_even_unknown(self):
        row=self.old()
        for state in ("UNKNOWN","SENDING","HELD","RETRY","FAILED"):
            self.assertEqual(n.reconcile(ROW,replace(row,state=state)),"HELD")
        self.assertIsNone(self.send())
        self.assertEqual(n.reconcile(ROW,replace(row,state="SENT")),"ALREADY_SENT")

    def test_legacy_match_not_embed_match(self):
        row=self.old()
        compare=lambda rec,resp:rec.digest=="old_digest" and resp["content"]==OLD["content"]
        self.assertEqual(n.reconcile(ROW,row,legacy_match=compare,response=receipt(OLD)),"CONFIRMED")
        self.assertEqual(n.reconcile(ROW,row,legacy_match=compare,response=receipt(make())),"HELD")
        self.assertEqual(n.reconcile(ROW,row,response=receipt(OLD)),"HELD")
        self.assertIsNone(self.send())

    def test_v1_match_and_stale_receipts(self):
        msg=self.send()
        rec=n.Record(ROW.key,CH,HOOK,"embed-v1","UNKNOWN",n.fingerprint(msg),MID)
        resp=receipt(msg)
        resp["embeds"][0]["type"]="rich"
        self.assertEqual(n.reconcile(ROW,rec,expected=msg,response=resp),"CONFIRMED")
        for k,v in (("channel_id",UID),("webhook_id",MID),("id",UID),("mention_everyone",True),
                    ("mentions",[{"id":MID}]),("embeds",[]),("attachments",[{}]),("components",[{}])):
            self.assertEqual(n.reconcile(ROW,rec,expected=msg,response=dict(resp,**{k:v})),"HELD")
        resp["embeds"][0]["title"]="changed"
        self.assertEqual(n.reconcile(ROW,rec,expected=msg,response=resp),"HELD")
        self.assertEqual(n.reconcile(ROW,rec,expected=msg,response=receipt(OLD)),"HELD")

    def test_same_ticket_different_change(self):
        self.assertIsNotNone(self.send())
        for _ in range(100):
            self.assertIsNone(self.send())
        self.assertIsNotNone(self.send(replace(ROW,key="change-002",label="담당자 변경")))
        self.assertEqual(self.db.execute("SELECT count(*) FROM deliveries").fetchone()[0],2)

    def test_reopened_db_and_rollback(self):
        self.assertIsNotNone(self.send())
        self.db.close()
        self.db=sqlite3.connect(self.folder/"outbox.sqlite")
        self.addCleanup(self.db.close)
        self.assertIsNone(self.send())
        self.assertFalse(self.claim(ROW,"legacy","old_digest"))

    def test_two_workers_one_reservation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        gate=Barrier(2)
        def worker():
            db=sqlite3.connect(self.folder/"outbox.sqlite",timeout=5)
            try:
                def reserve(r,fmt,digest):
                    gate.wait(timeout=3)
                    with db:
                        return db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?,?,?,?,?,?)",
                            (r.key,r.channel,r.hook_id,fmt,"SENDING",digest,"")).rowcount==1
                return n.prepare(ROW,OLD,current,reserve,new_after_cutover=True)
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            workers=[pool.submit(worker) for _ in range(2)]
            self.assertEqual(sum(f.result() is not None for f in workers),1)
        self.assertIsNone(self.send())
        self.assertEqual(self.db.execute("SELECT state FROM deliveries").fetchall(),[("SENDING",)])

    def test_claim_fault_no_post(self):
        def fail(*args):
            raise sqlite3.OperationalError
        self.assertIsNone(n.prepare(ROW,OLD,current,fail,new_after_cutover=True))

    def test_consistent_backup_and_post_backup_receipt_fence(self):
        self.old("PENDING")
        # Quiesced two-store fixture. A stale backup alone cannot authorize replay.
        for db,name in [(self.state,"state"),(self.db,"outbox")]:
            snapshot=sqlite3.connect(self.folder/(name+".backup"))
            db.backup(snapshot)
            copy=sqlite3.connect(":memory:")
            snapshot.backup(copy)
            snapshot.close()
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone(),("ok",))
            self.assertEqual(list(db.iterdump()),list(copy.iterdump()))
            if name=="state":
                self.assertEqual(copy.execute("SELECT checkpoint FROM scan").fetchone(),(47,))
                copy.close()
        with self.db:
            self.db.execute("UPDATE deliveries SET state='SENT'")
        self.assertEqual(copy.execute("SELECT state FROM deliveries").fetchone(),("PENDING",))
        live=n.Record(*self.db.execute("SELECT * FROM deliveries").fetchone())
        self.assertEqual(n.reconcile(ROW,live),"ALREADY_SENT")
        self.assertIsNone(self.send())
        copy.close()
