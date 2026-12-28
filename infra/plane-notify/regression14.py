from pathlib import Path
import tempfile,os,sys
source=Path(__file__).resolve().parent
tmp=tempfile.TemporaryDirectory()
root=Path(tmp.name)
for f in source.iterdir():
    if f.suffix in (".py",".sh",".service",".example"):
        (root/f.name).write_bytes(f.read_bytes().replace(b"\r\n",b"\n"))
os.chdir(root)
sys.path.insert(0,str(root))

import base64, json, hashlib, contextlib, os, sys, tempfile, io
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

def offline(event, args):
    if event.startswith(("socket.", "subprocess.")):
        raise AssertionError("external operation blocked")
sys.addaudithook(offline)
import test_recipients as t
import configure, relay
configure.SETTINGS = root
ws, issue, project, comment, author = t.WS, t.ISSUE, t.PROJECT, t.COMMENT, t.WS
actor_hook = "https://discord.com/api/webhooks/4000/synthetic"
destinations = {**t.DESTS, actor_hook:"100000000000000004"}
users = {**t.CFG.routes, author:(actor_hook, "123456789012345680")}
routes = {}
settings = {"PLANE_IDENTIFIER":"TEST", "PLANE_API_KEY":"fixture", "PLANE_PERSONAL_DETAILS":"1",
            "PLANE_NAMES":t.CFG.names, "PLANE_MEMBER_ROUTES":routes}
for i,(uid,(url,did)) in enumerate(users.items(),1):
    var = f"PLANE_DISCORD_PERSON_{i}"
    routes[uid] = {"webhook_env":var, "discord_id":did,"channel_id":destinations[url]}
    settings[var] = url

def cfg(values):
    with patch.dict(os.environ,{**t.ENV,**values},clear=True):
        return relay.Config.from_env()

def length_option(values, flag):
    path = root / "recipients.env"
    path.write_text(configure.env_text(values))
    before = path.read_bytes()
    with patch.dict(os.environ,{**t.ENV,**configure.saved_values(path)},clear=True), contextlib.redirect_stdout(io.StringIO()):
        changed = configure.upgrade_aliases([flag])
    assert path.read_bytes() == before
    candidate = root / "candidate"
    candidate.write_text(changed)
    out = configure.saved_values(candidate)
    assert out["PLANE_MEMBER_ROUTES"] == configure.saved_values(path)["PLANE_MEMBER_ROUTES"]
    assert out["PLANE_PERSONAL_DETAILS"] == values["PLANE_PERSONAL_DETAILS"]
    return out

long = length_option(settings,"--long-comments")
short = length_option(long,"--short-comments")
base = {k:v for k,v in short.items() if k!="PLANE_LONG_COMMENTS"}
assert not cfg(base).long_comments and cfg(long).long_comments and not cfg(short).long_comments
print("length flags: default -> long -> short, 3 routes and detail flag preserved PASS")
def count(s):
    return len(s.encode("utf-16-le"))//2

def exercise(name, options, html, expected, clipped, rich=False):
    c = cfg(options)
    q = relay.Queue(str(root / (name + ".db")))
    def read(config,path):
        if path == f"work-items/{issue}/":
            return dict(id=issue, workspace=ws,project=project,assignees=[author,t.USER],
                        name="비공개제목",sequence_id=204)
        if path == f"work-items/{issue}/comments/{comment}/":
            return dict(id=comment,issue=issue,workspace=ws,project=project,actor=author,comment_html=html)
        if path == "project-members-lite/":
            return [{"id":uid, "is_active":True, "display_name":c.names[uid]} for uid in users]
        raise AssertionError("unexpected resource")
    raw = t.event("issue_comment",id=comment,issue=issue,actor=author,created_by=author,assignees=[],
                  comment_html=t.mention(t.USER) if rich else html)
    event = relay.normalize(raw,c)
    sent = {}
    def post(url,msg):
        assert url not in sent
        sent[url] = msg
        return "SENT",t.U,0
    with patch.object(relay,"audience_allowed",return_value=True),patch.object(relay,"project_read",read),patch.object(relay,"discord_channel",side_effect=destinations.__getitem__):
        assert q.enqueue(event) and not q.enqueue(event)
        assert q.route_one(c,destinations)
        while q.send_one(c,destinations,post):
            pass
        q = relay.Queue(q.path)
        assert not q.enqueue(event) and not q.route_one(c,destinations) and not q.send_one(c,destinations,post)
    with q.db() as db:
        saved = db.execute("SELECT payload FROM events").fetchone()[0]
        raw_saved = str(json.loads(saved))
        assert not any(w in raw_saved for w in ["비공개제목","첫문단","가가가","🌕","comment_html"])
    assert set(sent) == ({t.ARCHIVE,t.PERSONAL,t.SECOND} if rich else {t.ARCHIVE,t.PERSONAL})
    for url,msg in sent.items():
        uid = {t.PERSONAL:t.U,t.SECOND:t.SECOND_ID}.get(url)
        assert msg["content"] == (f"<@{uid}>" if uid else "")
        assert msg["allowed_mentions"] == {"parse":[],"users":[uid] if uid else [],"roles":[]}
        assert msg["username"]=="Plane Manager" and "avatar_url" not in msg
        assert len(msg["embeds"]) == 1
        card = msg["embeds"][0]
        assert "KST" in card["fields"][1]["value"]
        assert card["footer"]["text"]=="TEAM1 Plane Notifications"
        d=card["fields"][-1]["value"]
        if not uid or not c.personal_details:
            public = json.dumps(msg,ensure_ascii=False)
            assert all(x not in public for x in ["비공개제목","첫문단","가가가","🌕","작성자","@everyone","＠둘"])
            assert "@" not in public if not uid else True
            continue
        target = f"{c.base_url}/{c.slug}/projects/{project}/issues/{issue}/#comment-{comment}"
        assert card["url"]==target and count(d)<=4096
        assert d.endswith(("[Plane에서 댓글 전체 확인]" if clipped else "[Plane에서 댓글 확인]")+f"({target})")
        body = "".join(f["value"] for f in card["fields"] if (f["name"] == "댓글" or f["name"].startswith("댓글 · ")))
        assert "비공개제목" in card["title"] and any(f["name"]=="댓글 작성자" and f["value"]=="셋" for f in card["fields"])
        assert body.endswith("…") == clipped and "�" not in body and "@everyone" not in body
        if expected is not None:
            assert count(body)==expected, (name,count(body))
        if rich:
            assert "첫문단 🌕\n다음줄\n\n둘째문단" in body
            assert "3. 가\n4. 나" in body and "• 항목" in body
            assert "＠둘" in body and "＠everyone" in body
    print(name,"archive=1 private="+str(len(sent)-1),"author=0", "PASS")

for opt,limit in [(base,400),(long,3200)]:
    for n in (limit-1,limit,limit+1):
        exercise(f"limit{limit}_input{n}",opt,"<p>"+"가"*n+"</p>",min(n,limit),n>limit)
    exercise(f"emoji{limit}",opt,"가"*(limit-2)+"🌕끝",limit-1,True)
rich = ('<p>첫문단 🌕<br>다음줄</p><p>둘째문단</p><ol start="3"><li>가</li><li>나</li></ol>'
        '<ul><li>항목</li></ul><p>'+t.mention(t.USER)+t.mention(author)+' @둘 @둘 @everyone</p><p>'+"가"*3350+"</p>")
for label,opt in [("long_mixed",long),("short_again_mixed",short),("detail_off_long_flag",{**long,"PLANE_PERSONAL_DETAILS":"0"})]:
    exercise(label,opt,rich,None,True,True)

for enabled in ("0","1"):
    case=t.RestoreTests()
    case.setUp()
    try:
        with case.active.open("a") as fp:
            fp.write(configure.env_text({"PLANE_LONG_COMMENTS":"1","PLANE_PERSONAL_DETAILS":enabled}))
        case.save(case.base/"previous.a/recipients.env",t.OTHER,t.SECOND,t.SECOND_ID)
        for c in (case.wizard("3",[t.U,t.DESTS[t.PERSONAL]],[t.PERSONAL]), case.wizard("restore 1")):
            assert c.long_comments and c.personal_details==(enabled=="1")
        print("add + restore with long=1 and detail="+enabled,"PASS")
    finally:
        case.doCleanups()
tmp.cleanup()
