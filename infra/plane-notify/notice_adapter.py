"""Render only one already-selected Notice delivery. No polling, routing expansion, ledger, or POST."""
from dataclasses import dataclass, field
from datetime import date
import access_authority as access
import discord_cards as cards
import notice_cutover as cutover


@dataclass(frozen=True)
class Profile:
    workspace_id: str
    project_id: str
    slug: str
    base_url: str
    identifier: str
    project_name: str = ""
    icon: str = ""
    names: dict = field(default_factory=dict)
    states: dict = field(default_factory=dict)
    # Keep separate from relay.env. The existing Notice policy must explicitly permit details.
    personal_details: bool = False
    archive_details: bool = False
    long_comments: bool = False
    mention_recipient: bool = False
    ticket_body_limit: int = 0
    secret: str = field(default="", init=False, repr=False)
    api_key: str = field(default="", init=False, repr=False)


@dataclass(frozen=True)
class Selected:
    workspace: str
    project: str
    item: str
    event: str                  # stable source change ID, not delivery ID
    number: int
    label: str                  # upstream classification, never derived from channel or message text
    channel: str
    audience: str
    member: str = ""
    discord: str = ""
    at: str = ""
    observed_at: str = ""
    actor: str = ""
    previous: tuple | None = None


@dataclass(frozen=True)
class Current:
    workspace: str
    project: str
    item: str
    event: str
    number: int
    actual_channel: str
    audience: str
    owners: tuple
    registration: tuple         # () for archive
    destination_verified: bool = False
    recipient_verified: bool = False
    personal_read: bool = False
    scope_verified: bool = False
    public: bool = False
    title: str = ""
    creator: str = ""
    state: str = ""
    priority: str = ""
    start: str = ""
    due: str = ""
    body: str = ""               # source plain text, not HTML or a model's summary
    dependencies: tuple = ()
    related: tuple = ()


@dataclass(frozen=True)
class Result:
    state: str
    payload: dict | None = None


HELD = Result("HELD")


def scope_for(s):
    return dict(v=1,workspace=s.workspace,project=s.project,item=s.item,event=s.event,kind="assignment",
                channel=s.channel,audience=s.audience,
                recipients={} if s.audience=="archive" else {s.member:s.discord})


def render(profile, selected, current, authority, readable_ref=None):
    """Existing dispatcher calls again before every attempt, including 429. Never mark READY as sent."""
    try:
        s = selected
        q = scope_for(s)
        if (not access.valid_scope(q) or s.workspace != profile.workspace_id or s.project != profile.project_id
                or (s.actor and not access.valid_uuid(s.actor))
                or s.label not in cards.ASSIGNMENT_LABELS or type(s.number) is not int or not 0<s.number<10**10
                or not cards.valid_identifier(profile.identifier)):
            return HELD
        t = s.at or s.observed_at
        cards.parsed_time(t)
        when = (cards.timestamp(t)[0], "발생 일시" if s.at else "감지 일시")
        x = current(s)
        if (not isinstance(x, Current) or x.destination_verified is not True or type(x.number) is not int
                or x.actual_channel != s.channel or x.audience != s.audience
                or (x.workspace,x.project,x.item,x.event,x.number) != (s.workspace,s.project,s.item,s.event,s.number)
                or type(x.owners) is not tuple or any(not access.valid_uuid(p) for p in x.owners)):
            return HELD
        personal = s.audience=="personal"
        removal = s.label == "담당자 해제"
        if personal:
            if (x.registration != (s.member,s.discord) or x.recipient_verified is not True
                    or x.personal_read is not True):
                return HELD
            if removal:
                if (type(s.previous) is not tuple or s.member not in s.previous or s.member in x.owners
                        or not all(access.valid_uuid(p) for p in s.previous)):
                    return HELD
            elif s.member not in x.owners:
                return HELD
        elif s.member or s.discord or x.registration != ():
            return HELD
        users = (s.discord,) if personal and profile.mention_recipient is True else ()
        event = dict(kind="ticket",item=s.item,id=s.event,sequence=s.number,time=when,
                     actor=s.actor,assignees=sorted(set(x.owners)),verified_personal=personal)
        # A former assignee can receive the existing minimum only, never new owner details.
        if personal and removal:
            return Result("SUMMARY", cards.assignment_embed(profile,event,users,s.label))
        requested = profile.personal_details if personal else profile.archive_details
        if type(requested) is not bool:
            return HELD
        details = False
        if requested and x.public is True and x.scope_verified is True:
            try:
                details = authority(q) is True
            except Exception:
                details = False
        if personal and requested and not details:
            return HELD
        if not details:
            return Result("SUMMARY", cards.assignment_embed(profile,event,users,s.label))
        extra = []
        if personal and s.previous is not None:
            if type(s.previous) is not tuple or any(not access.valid_uuid(v) for v in s.previous):
                return HELD
            old, new = set(s.previous), set(x.owners)
            if old != new:
                for key, group in (("이전 담당자",old),("추가",new-old),("해제",old-new)):
                    extra.append((key,", ".join(profile.names[p] for p in sorted(group) if profile.names.get(p))))
        for label, day in (("시작일",x.start),("마감일",x.due)):
            if day:
                extra.append((label,date.fromisoformat(day).isoformat()))
        if personal and readable_ref:
            for label, refs in (("선행 업무",x.dependencies),("관련 업무",x.related)):
                visible=[]
                for n in refs[:10]:
                    if type(n) is int and 0<n<10**10 and readable_ref(scope_for(s),n) is True:
                        visible.append(f"{profile.identifier}-{n}")
                extra.append((label,", ".join(visible)))
        data = dict(name=x.title,creator=x.creator,state={"name":x.state},priority=x.priority,body=x.body)
        return Result("DETAIL",cards.assignment_embed(profile,event,users,s.label,data,extra))
    except Exception:
        # The caller retains the original ledger entry. No exception text contains a delivery payload.
        return HELD


def prepare_notice(row, old_payload, destination, claim_new, *, new_after_cutover=False,
                   profile=None, selected=None, current=None, authority=None, readable_ref=None):
    """One preselected delivery. The central dispatcher owns the queue, retry and transport.

    Personal removals require the same bound profile and fresh source checks
    even when details are disabled. Other minimum messages may omit the profile.
    Neither the adapter nor a caller-supplied profile may add pings or routes.
    """
    def checked_personal(delivery, minimum):
        if (not isinstance(selected, Selected)
                or (profile.slug, profile.identifier, profile.base_url)
                != ("team2", "MLO01FINAL", delivery.origin)
                or (selected.event, selected.item, selected.member, selected.discord,
                    selected.number, selected.label, selected.channel, selected.audience,
                    selected.at, selected.observed_at)
                != (delivery.source_event, delivery.source_item, delivery.plane_member,
                    delivery.member, delivery.number, delivery.label, delivery.channel,
                    delivery.audience, delivery.occurred, delivery.observed)):
            return None
        result = render(profile, selected, current, authority, readable_ref)
        if selected.label == "담당자 해제":
            return minimum if result.state == "SUMMARY" else None
        if result.state != "DETAIL":
            return None
        card = result.payload["embeds"][0]
        # Preserve the old browse URL even for a clipped description. Keep the
        # original mention envelope and webhook icon, not the profile's defaults.
        link = card["fields"][-1]
        if link["name"] != "원문" or not link["value"].endswith(f"({card['url']})"):
            return None
        link["value"] = link["value"].replace(card["url"], delivery.original_link)
        card["url"] = delivery.original_link
        card.pop("author", None)
        size = cards.units(card["title"] + card.get("description", "") + card["footer"]["text"])
        if size + sum(cards.units(f["name"] + f["value"]) for f in card["fields"]) > 6000:
            return None
        return {**minimum, "embeds": [card]}

    if profile is not None and (not isinstance(profile, Profile)
                                or type(profile.personal_details) is not bool):
        return None
    if not isinstance(row, cutover.Delivery):
        return None
    removal = cutover.personal_removal(row)
    if removal and profile is None:
        return None
    check = removal or (row.audience == "personal" and profile is not None and profile.personal_details)
    return cutover.prepare(row, old_payload, destination, claim_new,
                           new_after_cutover=new_after_cutover,
                           detail=checked_personal if check else None)
