"""Read-only shapes for an authorized collector. No transport, secret lookup or implicit grants."""
import time
import re
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict
import access_authority as acl

ADMIN, VIEW = 1 << 3, 1 << 10
READS = ThreadPoolExecutor(max_workers=12)


def remaining(deadline):
    delay = deadline - time.monotonic()
    if delay <= 0:
        raise TimeoutError()
    return delay


def require(condition):
    if not condition:
        raise ValueError("incomplete or inconsistent proof")


def bits(value):
    require(isinstance(value,str) and re.fullmatch("[0-9]{1,32}",value))
    return int(value)


def ids(values, predicate):
    require(type(values) is list and all(predicate(v) for v in values) and len(set(values)) == len(values))
    return frozenset(values)


def discord_channel(get, guild_id, channel_id, expected_members, *, page_size=1000):
    """get accepts only a relative read path and query. expected_members is an independent exact count."""
    require(acl.snow(guild_id) and acl.snow(channel_id) and 1<=page_size<=1000)
    require(type(expected_members) is int and 0<expected_members<=100000)
    guild = get(f"/guilds/{guild_id}",{})
    channel = get(f"/channels/{channel_id}",{})
    require(guild["id"]==guild_id and acl.snow(guild["owner_id"]) and channel["id"]==channel_id
            and channel["guild_id"]==guild_id and type(channel["type"]) is int and channel["type"]==0)
    roles={}
    require(type(guild["roles"]) is list and type(channel["permission_overwrites"]) is list)
    for r in guild["roles"]:
        rid=r["id"]
        require(acl.snow(rid) and rid not in roles)
        roles[rid]=bits(r["permissions"])
    require(guild_id in roles)
    base=frozenset("everyone" if r==guild_id else r for r,v in roles.items() if v & VIEW)
    ro,uo={},{}
    for rule in channel["permission_overwrites"]:
        k=rule["id"]
        require(type(rule["type"]) is int and rule["type"] in (0,1) and acl.snow(k))
        target=ro if rule["type"]==0 else uo
        allow,deny=bits(rule["allow"]),bits(rule["deny"])
        require(k not in target and (target is uo or k in roles) and not (allow & deny))
        target[k]=1 if allow & VIEW else -1 if deny & VIEW else 0
    seen=set()
    bots=set()
    members=[]
    cursor=0
    while True:
        page=get(f"/guilds/{guild_id}/members",{"limit":page_size,"after":str(cursor)})
        require(type(page) is list and len(page)<=page_size)
        for row in page:
            uid=row["user"]["id"]
            if row["user"].get("bot",False) is not False:
                bots.add(uid)
            require(acl.snow(uid) and int(uid)>cursor and uid not in seen)
            member_roles=ids(row["roles"],acl.snow)
            require(member_roles<=roles.keys() and guild_id not in member_roles)
            admin=uid==guild["owner_id"] or any(roles[r]&ADMIN for r in member_roles|{guild_id})
            seen.add(uid)
            members.append(acl.Member(uid,member_roles,admin))
        require(len(seen)<=expected_members)
        if len(page)<page_size:
            break
        cursor=max(int(r["user"]["id"]) for r in page)
    require(len(seen)==expected_members and guild["owner_id"] in seen)
    inventory=acl.Channel(tuple(members),base,ro.pop(guild_id,0),ro,uo,True)
    require(not bots.intersection(acl.viewers(inventory)))
    return inventory


def active_directory(data):
    if isinstance(data,dict):
        rows=data["results"]
        require(not any(data.get(k) for k in ("next_page_results","next","prev_page_results"))
                and data.get("total_pages",1)==1 and data.get("total_results",len(rows))==len(rows))
    else:
        rows=data
    require(type(rows) is list)
    directory={}
    for row in rows:
        user=row["id"]
        require(acl.valid_uuid(user) and user not in directory and type(row["is_active"]) is bool)
        # The public API may return 200 for a guest whose UI denies the item.
        role=row.get("role")
        directory[user]=(row["is_active"] and type(role) is int and role in (15,20)
                         and not row.get("deleted_at") and not row.get("is_bot"))
    return frozenset(k for k,v in directory.items() if v)


def subject_read(get_as, person, slug, scope, actor):
    """Dedicated user-bound GET or approved effective-access proxy. Never use a shared admin identity."""
    require(acl.valid_scope(scope) and acl.valid_uuid(person) and re.fullmatch("[A-Za-z0-9_-]{1,64}",slug))
    require(get_as(person,"/api/v1/users/me/")["id"]==person)
    base=f"/api/v1/workspaces/{slug}/projects/{scope['project']}/work-items/{scope['item']}/"
    work=get_as(person,base)
    require(work["id"]==scope["item"] and work["workspace"]==scope["workspace"]
            and work["project"]==scope["project"] and work["deleted_at"] is None and work["archived_at"] is None)
    require(all(work.get(key) is None or work[key] is False for key in ("private","is_private"))
            and type(work.get("access")) is not bool and work.get("access") in (None,0,"public")
            and work.get("visibility") in (None,"public"))
    if scope["kind"]=="comment":
        comment=get_as(person,base+"comments/"+scope["event"]+"/")
        require(comment["id"]==scope["event"] and comment["workspace"]==scope["workspace"]
                and comment["project"]==scope["project"] and comment["issue"]==scope["item"]
                and acl.valid_uuid(actor) and (comment.get("actor") or comment.get("actor_id"))==actor
                and comment["deleted_at"] is None and comment["access"] in ("public","PUBLIC",0,"INTERNAL")
                and type(comment["access"]) is not bool and not comment.get("is_private")
                and not comment.get("private") and comment.get("visibility") in (None,"public"))
    # Return no Plane content. Separate event policy must also explicitly rule out restrictions.
    return person


def collect(q, routing, event, discord_get, plane_get_as, current_generation, *, deadline=None):
    """Trusted collector seam. The generation must cover routing, membership, channel and item ACL changes."""
    started=time.monotonic()
    require(acl.valid_scope(q))
    rev=current_generation()
    require(type(rev) is int and rev>0 and type(routing["generation"]) is type(event["generation"]) is int
            and routing["generation"]==event["generation"]==rev)
    for record in (routing,event):
        require(type(record["observed"]) in (int,float) and 0<=started-record["observed"]<=2)
    started=min(started,routing["observed"],event["observed"])
    end=min(started+2,deadline) if deadline is not None else started+2
    def checked(get):
        def read(*args):
            remaining(end)
            result=get(*args)
            remaining(end)
            return result
        return read
    require(routing["complete"] is True and event["complete"] is True and routing["enabled"] is True)
    require(all(routing[k]==q[k] for k in ("workspace","project","channel","audience")))
    require(all(event[k]==q[k] for k in ("workspace","project","kind","item","event")))
    require(event["item_public"] is True and event["event_public"] is True)
    registered=tuple(routing["registered"])
    require(registered==(next(iter(q["recipients"].items())) if q["recipients"] else ()))
    mapping={}
    for row in routing["bindings"]:
        if row["active"] is not True:
            continue
        d,p=row["discord"],row["plane"]
        require(acl.snow(d) and acl.valid_uuid(p) and d not in mapping and p not in mapping.values())
        mapping[d]=p
    ch=discord_channel(checked(discord_get),routing["guild"],routing["channel"],routing["member_count"])
    active=ids(event["active_members"],acl.valid_uuid)
    owners=ids(event["owners"],acl.valid_uuid)
    mentions=ids(event["original_mentions"],acl.valid_uuid) & ids(event["current_mentions"],acl.valid_uuid)
    actor=event["actor"]
    require(not actor or acl.valid_uuid(actor))
    people=[mapping[d] for d in sorted(acl.viewers(ch))]
    require(people and set(people)<=active and re.fullmatch("[A-Za-z0-9_-]{1,64}",routing["slug"]))
    path=f"/api/v1/workspaces/{routing['slug']}/projects/{q['project']}/project-members-lite/"
    read=checked(plane_get_as)
    active=active & active_directory(read(people[0],path))
    require(set(people)<=active)
    scope=event_scope(event,routing)
    readers=set()
    # Bound pending work too. Late readers cannot publish or extend the proof lifetime.
    for offset in range(0,len(people),12):
        jobs=[READS.submit(subject_read,read,p,routing["slug"],scope,actor)
              for p in people[offset:offset+12]]
        try:
            done,pending=wait(jobs,timeout=remaining(end))
            if pending:
                raise TimeoutError()
            readers.update(job.result() for job in done)
        finally:
            for job in jobs:
                job.cancel()
    end_rev=current_generation()
    remaining(end)
    require(type(end_rev) is int and end_rev==rev and 0<=time.monotonic()-started<=2)
    return acl.Evidence(event["workspace"],event["project"],event["item"],event["kind"],event["event"],
                        routing["channel"],routing["audience"],ch,mapping,active,frozenset(readers),owners,
                        registered,started,True,True,True,actor,mentions)


def event_scope(event,routing):
    return dict(v=1,workspace=event["workspace"],project=event["project"],item=event["item"],
                kind=event["kind"],event=event["event"],channel=routing["channel"],
                audience=routing["audience"],recipients=dict([routing["registered"]]) if routing["registered"] else {})


def snapshot(proof, generation):
    """Serializable minimal data only. A separate trusted collector must publish atomically."""
    data=asdict(proof)
    for field in ("active","readers","owners","mentions"):
        data[field]=sorted(data[field])
    inv=data["inventory"]
    inv["base_view_roles"]=sorted(inv["base_view_roles"])
    for member in inv["members"]:
        member["roles"]=sorted(member["roles"])
    return {"generation":generation,"proof":data}


def decode(raw):
    obj=raw.copy()
    inv=obj.pop("inventory").copy()
    members=[]
    require(type(inv["members"]) is list)
    for member in inv.pop("members"):
        members.append(acl.Member(member["discord"],ids(member["roles"],acl.snow),member["admin_or_owner"]))
    base=ids(inv.pop("base_view_roles"),lambda r:r=="everyone" or acl.snow(r))
    require(all(acl.snow(i) for i in (*inv["role_overrides"],*inv["user_overrides"])))
    for key in ("owners","active","readers","mentions"):
        obj[key]=ids(obj[key],acl.valid_uuid)
    require(type(obj["registered"]) is list)
    obj["registered"]=tuple(obj["registered"])
    return acl.Evidence(inventory=acl.Channel(tuple(members),base,**inv),**obj)
