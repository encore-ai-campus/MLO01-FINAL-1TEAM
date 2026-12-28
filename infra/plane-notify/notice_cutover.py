"""Notice cutover seam. Pure rendering and receipt comparisons, no HTTP, disk or registration."""
from dataclasses import dataclass
import hashlib
import json
import re
from urllib.parse import urlsplit
import discord_cards as cards


@dataclass(frozen=True)
class Delivery:
    key: str             # existing immutable outbox key, not the displayed number or card hash
    channel: str         # original physical destination
    hook_id: str         # verified existing webhook identifier, never the URL or credential
    audience: str        # archive or personal
    number: int
    label: str           # exact classification provided by the source
    origin: str          # trusted, existing Plane HTTPS origin
    original_link: str   # existing URL for this item
    member: str = ""     # existing Discord ID, only for a personal selection
    occurred: str = ""
    observed: str = ""
    source_event: str = ""   # immutable source facts for the optional detail adapter
    source_item: str = ""
    plane_member: str = ""


@dataclass(frozen=True)
class Approval:
    key: str
    channel: str
    hook_id: str
    audience: str
    member: str
    enabled: bool
    fresh: bool
    permitted: bool


def verified(row, check):
    """Facts must come from the existing destination/current/fresh/permitted checks on each attempt."""
    snow=lambda x: isinstance(x,str) and bool(re.fullmatch("[1-9][0-9]{16,19}",x))
    return (isinstance(row,Delivery) and isinstance(check,Approval)
            and isinstance(row.key,str) and bool(row.key)
            and snow(row.channel) and snow(row.hook_id)
            and ((row.audience=="archive" and row.member=="") or
                 (row.audience=="personal" and snow(row.member)))
            and check.enabled is True and check.fresh is True and check.permitted is True
            and all(getattr(row,k)==getattr(check,k) for k in ("key","channel","hook_id","audience","member")))


def policy(row, old):
    """Copy only existing safe mention settings. Never promote an allowlist into an actual ping."""
    m=old.get("allowed_mentions")
    if (type(m) is not dict or set(m)-{"parse","roles","users","replied_user"}
            or m.get("parse")!=[] or m.get("roles",[])!=[] or m.get("replied_user",False) is not False):
        raise ValueError("unsupported mention policy")
    users=m.get("users",[])
    if users!=[] and (row.audience!="personal" or users!=[row.member]):
        raise ValueError("wrong recipient")
    content=old.get("content")
    if not isinstance(content,str) or re.findall(r"https?://[^\s<>]+",content,re.I)!=[row.original_link]:
        raise ValueError("missing source link")
    if re.search(r"@(?:here|everyone)|<@&",content,re.I):
        raise ValueError("unexpected ping")
    pings=re.findall(r"<@!?([0-9]+)>",content)
    if pings and pings!=users:
        raise ValueError("changed ping")
    return json.loads(json.dumps(m)),pings


def summary(row, old_payload, approval):
    """One minimal message for a preselected existing route. None means hold, not a send."""
    if not verified(row,approval):
        return None
    try:
        if (type(row.number) is not int or not 0<row.number<10**10
                or row.label not in cards.ASSIGNMENT_LABELS
                or not re.fullmatch(r"https://[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?",row.origin)
                or not urlsplit(row.origin).hostname):
            return None
        link=f"{row.origin}/team2/browse/MLO01FINAL-{row.number}/"
        if row.original_link!=link:
            return None
        mentions,pings=policy(row,old_payload)
        stamp=row.occurred or row.observed
        at=cards.parsed_time(stamp).astimezone(cards.KST).strftime("%Y-%m-%d %H:%M:%S KST")
        return cards.notice_summary(row.number,row.label,at,bool(row.occurred),link,mentions,pings)
    except (TypeError,ValueError,KeyError,AttributeError,OverflowError):
        return None


def fingerprint(payload):
    """V1 representation only. Never replace the event key or recompute a legacy digest with this."""
    data=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def matches(row, expected, response, receipt_id):
    """Check the existing verified webhook/channel and message ID before accepting a v1 receipt."""
    try:
        if (not isinstance(receipt_id,str) or not re.fullmatch("[1-9][0-9]{16,19}",receipt_id)
                or response["id"]!=receipt_id or response["channel_id"]!=row.channel
                or response["webhook_id"]!=row.hook_id or response["content"]!=expected["content"]
                or response.get("mention_everyone") is not False or response["mention_roles"]!=[]
                or [x["id"] for x in response["mentions"]]!=re.findall(r"<@([0-9]+)>",expected["content"])
                or len(response["embeds"])!=1 or response.get("attachments") or response.get("components")):
            return False
        card=response["embeds"][0]
        wanted=expected["embeds"][0]
        if (any(card.get(k)!=wanted.get(k) for k in ("title","url","color","description","author",
                                                     "image","thumbnail","video","timestamp"))
                or card["footer"]["text"]!=wanted["footer"]["text"] or len(card["fields"])!=len(wanted["fields"])):
            return False
        return all(f["name"]==w["name"] and f["value"]==w["value"]
                   and f.get("inline",False)==w["inline"] for f,w in zip(card["fields"],wanted["fields"]))
    except (KeyError,IndexError,TypeError,AttributeError):
        return False


@dataclass(frozen=True)
class Record:
    key: str
    channel: str
    hook_id: str
    version: str       # legacy, embed-v1, or unclassified
    state: str
    digest: str = ""
    receipt: str = ""


def reconcile(row, record, *, legacy_match=None, response=None, expected=None):
    """No transport or fallback resend. Old rows retain their original match and digest semantics."""
    if not isinstance(record,Record) or (record.key,record.channel,record.hook_id)!=(row.key,row.channel,row.hook_id):
        return "HELD"
    if record.state in ("SENT","DONE","DELIVERED"):
        return "ALREADY_SENT"
    if record.version not in ("legacy","embed-v1"):
        return "HELD"
    if record.state=="PENDING":
        return "ORIGINAL_QUEUE" if record.version=="legacy" else "HELD"
    if record.state not in ("SENDING","UNKNOWN") or not record.receipt or not record.digest:
        return "HELD"
    try:
        if (response["id"]!=record.receipt or response["channel_id"]!=row.channel
                or response["webhook_id"]!=row.hook_id):
            return "HELD"
        if record.version=="legacy":
            ok=legacy_match is not None and legacy_match(record,response) is True
        else:
            ok=(expected is not None and record.digest==fingerprint(expected)
                and matches(row,expected,response,record.receipt))
        return "CONFIRMED" if ok else "HELD"
    except Exception:
        return "HELD"


def personal_removal(row):
    return row.audience == "personal" and row.label == "담당자 해제"


def prepare(row, old_payload, current, claim_new, *, new_after_cutover=False,
            detail=None):
    """Only a fresh event may win the original dispatcher's single atomic reservation.

    claim_new must atomically check all original states/receipts and reserve by existing key + channel.
    Its True result means a durable SENDING reservation already exists. Never call a second sender.
    """
    if new_after_cutover is not True:
        return None
    try:
        # A destination approval alone never proves a former owner's eligibility.
        if personal_removal(row) and detail is None:
            return None
        msg=summary(row,old_payload,current(row))
        if msg and detail is not None:
            if row.audience != "personal":
                return None
            # A requested detail that cannot be verified is never downgraded and resent.
            msg=detail(row,msg)
            if not msg or not verified(row,current(row)):
                return None
        if msg and claim_new(row,"embed-v1",fingerprint(msg)) is True:
            return msg
    except Exception:
        pass
    return None
