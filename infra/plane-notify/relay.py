"""Isolated Plane creation notifications. No Plane writes, no GitHub credentials."""
import hashlib
import fcntl
import hmac
import json
import logging
import math
import os
import re
import socket
import sqlite3
import struct
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from discord_cards import (KST, LABELS, COLORS, uuid, parsed_time, timestamp, safe_text, clean_discord,
                           comment_text, units, excerpt, preview_fields, detail_embed, embed, valid_icon)

LOG = logging.getLogger("plane-notify")
MAX_BODY = 1024 * 1024
EVENTS = {"issue": "ticket", "issue_comment": "comment",
          "workitem.created": "ticket", "workitem.comment.created": "comment",
          "page.created": "page"}
SNOWFLAKE = re.compile(r"[0-9]{17,20}")


def assignees(data):
    items = data.get("assignee_ids", data.get("assignees", []))
    if not isinstance(items, list):
        return []
    return sorted({uid for item in items if (uid := uuid(item))})


def signed(raw, signature, secret):
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return (isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature) is not None
            and hmac.compare_digest(expected, signature))


@dataclass(frozen=True)
class Config:
    workspace_id: str
    project_id: str
    slug: str
    base_url: str
    secret: str
    archive: str
    routes: dict
    api_key: str = ""
    item_resource: str = "work-items"
    page_poll: bool = False
    page_webhook: bool = False
    ticket_mode: str = "off"
    personal_details: bool = False
    include_self: bool = False
    identifier: str = ""
    names: dict | None = None
    states: dict | None = None
    expected_channels: dict | None = None
    aliases: dict | None = None
    long_comments: bool = False
    archive_details: bool = False
    icon: str = ""
    project_name: str = ""
    archive_channel: str = ""
    archive_comment_limit: int = 200
    personal_comment_limit: int = 3200
    ticket_body_limit: int = 0  # unset preserves the 200-unit ticket preview on both routes

    @classmethod
    def from_env(cls):
        get = os.environ.get
        workspace_id, project_id = uuid(get("PLANE_WORKSPACE_ID")), uuid(get("PLANE_PROJECT_ID"))
        slug, base = get("PLANE_WORKSPACE_SLUG", ""), get("PLANE_BASE_URL", "").rstrip("/")
        parsed = urlsplit(base)
        if (not workspace_id or not project_id or not re.fullmatch(r"[A-Za-z0-9_-]+", slug)
                or parsed.scheme != "https" or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path):
            raise ValueError("Invalid Plane scope or HTTPS origin")
        secret, archive = get("PLANE_WEBHOOK_SECRET", ""), get("PLANE_DISCORD_ARCHIVE", "")
        if not secret or not archive or get("PLANE_AUDIENCE_VERIFIED") != "yes":
            raise ValueError("Secret/channel or audience verification missing")
        routes = {}
        expected = {}
        raw_routes = json.loads(get("PLANE_MEMBER_ROUTES", "{}"))
        for plane_id, record in raw_routes.items():
            env = record["webhook_env"]
            uid = record["discord_id"]
            if (not uuid(plane_id) or not isinstance(uid, str) or not SNOWFLAKE.fullmatch(uid)
                    or not re.fullmatch(r"PLANE_DISCORD_[A-Z0-9_]+", env) or not get(env)):
                raise ValueError("Invalid member route")
            if any(existing_uid == uid and existing_url != get(env)
                   for existing_url, existing_uid in routes.values()):
                raise ValueError("Conflicting Discord user route")
            routes[uuid(plane_id)] = (get(env), uid)
            if "channel_id" in record:
                if not isinstance(record["channel_id"], str) or not SNOWFLAKE.fullmatch(record["channel_id"]):
                    raise ValueError("Invalid channel ID")
                expected[get(env)] = record["channel_id"]
        details = get("PLANE_PERSONAL_DETAILS") == "1"
        archive_details = get("PLANE_ARCHIVE_DETAILS", "0")
        if archive_details not in {"0", "1"}:
            raise ValueError("Invalid archive detail policy")
        archive_channel = get("PLANE_ARCHIVE_CHANNEL_ID", "")
        if archive_channel and not SNOWFLAKE.fullmatch(archive_channel):
            raise ValueError("Invalid archive channel binding")

        def cap(key, default, maximum):
            raw = get(key)
            if raw is None:
                return default
            if not re.fullmatch("[1-9][0-9]{0,3}", raw) or int(raw) > maximum:
                raise ValueError("Invalid preview limit")
            return int(raw)
        icon = get("PLANE_ICON_URL", "")
        if icon and not valid_icon(icon):
            raise ValueError("Invalid approved icon")
        identifier = get("PLANE_IDENTIFIER", "")
        names = json.loads(get("PLANE_NAMES", "{}"))
        states = json.loads(get("PLANE_STATES", "{}"))
        if not re.fullmatch(r"[A-Za-z0-9_-]{0,40}", identifier) or not all(
                isinstance(mapping, dict) and all(uuid(k) and isinstance(v, str) for k, v in mapping.items())
                for mapping in (names, states)):
            raise ValueError("Invalid display settings")
        if details and (not get("PLANE_API_KEY") or len(expected) != len(routes)
                        or len(set(x[1] for x in routes.values())) != len(routes)):
            raise ValueError("Detailed delivery requires API access and one channel per user")
        aliases = json.loads(get("PLANE_TEXT_ALIASES", "{}"))
        if not isinstance(aliases, dict) or any(not valid_label(k)
                                                or not isinstance(v, str) or not uuid(v)
                                                for k, v in aliases.items()):
            raise ValueError("Invalid mention aliases")
        resource = get("PLANE_ITEM_RESOURCE", "work-items")
        if resource not in ("work-items", "issues"):
            raise ValueError("Invalid item resource")
        ticket_mode = get("PLANE_TICKET_MODE", "off")
        if ticket_mode not in ("off", "archive", "full"):
            raise ValueError("Invalid ticket notification mode")
        page_poll = get("PLANE_PAGE_POLL", "0") == "1"
        key = get("PLANE_API_KEY", "")
        if page_poll and not key:
            raise ValueError("Page polling requires verified API access")
        return cls(workspace_id, project_id, slug, base, secret, archive, routes, key, resource,
                   page_poll=page_poll, page_webhook=get("PLANE_PAGE_WEBHOOK", "0") == "1",
                   ticket_mode=ticket_mode, personal_details=details, identifier=identifier,
                   names=names, states=states, expected_channels=expected, aliases=aliases,
                   long_comments=get("PLANE_LONG_COMMENTS") == "1",
                   include_self=get("PLANE_INCLUDE_SELF") == "1",
                   archive_details=archive_details == "1", icon=icon, project_name=get("PLANE_PROJECT_NAME", ""),
                   archive_channel=archive_channel,
                   archive_comment_limit=cap("PLANE_ARCHIVE_COMMENT_LIMIT", 200, 2000),
                   personal_comment_limit=cap("PLANE_PERSONAL_COMMENT_LIMIT", 3200, 3200),
                   ticket_body_limit=cap("PLANE_TICKET_BODY_LIMIT", 0, 1000))


def normalize(payload, config, *, source="webhook"):
    """Whitelist creation events, scope and identifiers; never retain content or raw payload."""
    if not isinstance(payload, dict) or uuid(payload.get("workspace_id")) != config.workspace_id:
        return None
    event = payload.get("event")
    if not isinstance(event, str) or event not in EVENTS:
        return None
    if payload.get("action", "" if event in ("issue", "issue_comment") else "created") not in ("create", "created"):
        return None
    kind = EVENTS[event]
    if kind == "ticket" and config.ticket_mode == "off":
        return None
    if kind == "page":
        enabled = {"webhook": config.page_webhook, "poll": config.page_poll}
        if not enabled.get(source, False):
            return None
    data = payload.get("data")
    if not isinstance(data, dict) or not uuid(data.get("id")):
        return None
    ident = uuid(data["id"])
    project = uuid(data.get("project_id") or data.get("project"))
    if kind == "page":
        # Explicit public project pages only; no guessing when access data is absent.
        if type(data.get("access")) is not int or data["access"] != 0:
            return None
        projects = data.get("project_ids") or []
        if not isinstance(projects, list) or config.project_id not in {project, *map(uuid, projects)}:
            return None
    elif project != config.project_id:
        return None
    item = uuid(data.get("issue_id") or data.get("issue") or data.get("work_item_id"))
    if kind == "comment" and not item:
        return None
    if kind == "page":
        try:
            created = parsed_time(data.get("created_at")).isoformat()
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None
    actor = event_author(data)
    comment = {}
    if kind == "comment":
        activity = payload.get("activity")
        actor = actor or (uuid(activity.get("actor")) if isinstance(activity, dict) else "")
        # Store only IDs, never comment text, even when the webhook contains HTML.
        if isinstance(data.get("comment_html"), str):
            parser = parse_comment(data["comment_html"])
            comment["mentions"] = sorted(parser.mentions)
    seq = data.get("sequence_id")
    if kind != "page" and restricted(data, comment=kind == "comment"):
        comment["existence_restricted"] = True
    return {"kind": kind, "id": ident, "item": item if kind == "comment" else ident,
            "actor": actor, "assignees": [] if kind == "page" else assignees(data),
            "sequence": seq if type(seq) is int and seq > 0 else None,
            "time": timestamp(data.get("created_at")), **comment,
            **({"created_at": created} if kind == "page" else {})}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def discord_url(value, send=False):
    p = urlsplit(value)
    if (p.scheme != "https" or p.netloc not in ("discord.com", "discordapp.com")
            or not re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9._-]+/?", p.path)
            or p.query or p.fragment):
        raise ValueError("Invalid Discord webhook URL")
    return value + ("?wait=true" if send else "")


def exchange(url, message=None, headers=None):
    data = None if message is None else json.dumps(message, ensure_ascii=False).encode()
    request = Request(url, data=data, headers={"Content-Type": "application/json",
                      "User-Agent": "Plane-Notification/0.1", **(headers or {})})
    with build_opener(NoRedirect).open(request, timeout=8) as result:
        return json.loads(result.read(MAX_BODY + 1))


def discord_channel(hook):
    result = exchange(discord_url(hook))
    cid = result.get("channel_id")
    expected = urlsplit(hook).path.rstrip("/").split("/")[-2]
    if (result.get("type") != 1 or result.get("id") != expected
            or not isinstance(cid, str) or not SNOWFLAKE.fullmatch(cid)):
        raise ValueError("Unverified Discord channel")
    return cid


def verified_destinations(config):
    """Reject duplicate physical Discord channels or unverified incoming webhooks."""
    hooks = {config.archive, *(value[0] for value in config.routes.values())}
    channels = {}
    for hook in hooks:
        cid = discord_channel(hook)
        if (config.expected_channels or {}).get(hook, cid) != cid:
            raise ValueError("Discord channel mismatch")
        if cid in channels:
            raise ValueError("Duplicate Discord channel")
        channels[cid] = hook
    if any(url == config.archive for url, _ in config.routes.values()):
        raise ValueError("Archive and personal routes must be separate")
    return {url: cid for cid, url in channels.items()}


# Restrict boundaries so email addresses, links, partial names and dotted handles
# never match an unrelated shorter name. Match Unicode in NFC, without fuzzy matching.
TOKEN_NAME = r"[\w-]+(?:\.[\w-]+)*"
TEXT_TOKEN = re.compile(r"(?:^|[\s(\[{,;:!?，、（])@(" + TOKEN_NAME +
                        r")(?=$|[\s)\]},;:!?，、）。…]|\.(?![\w.-]))")


def valid_label(label):
    return (len(label) <= 80 and label.casefold() not in {"everyone", "here"}
            and unicodedata.normalize("NFC", label) == label and bool(re.fullmatch(TOKEN_NAME, label)))


def text_tokens(text):
    # Pasted Markdown can contain code delimiters even in ordinary HTML text.
    text = re.sub(r"(?:https?://|www\.)\S+", " ", text, flags=re.I)
    chunks = re.split(r"`+|~~~+", unicodedata.normalize("NFC", text))
    return {s for chunk in chunks[::2] for s in TEXT_TOKEN.findall(chunk) if valid_label(s)}


class CommentText(HTMLParser):
    """Separate real mention nodes from visible plain text and preview formatting."""
    excluded = {"script", "style", "pre", "code", "blockquote", "a", "template"}
    breaks = {"br", "p", "li", "div", "td", "tr", "hr"}

    def __init__(self, names=None):
        super().__init__()
        self.hidden = 0
        self.excluded_depth = 0
        self.names = names or {}
        self.parts = []
        self.lists = []
        self.mention_depth = 0
        self.visible = []
        self.mentions = set()

    def handle_starttag(self, tag, attrs):
        if tag in self.excluded:
            self.excluded_depth += 1
            self.visible.append(" ")
        if tag in ("script", "style", "template"):
            self.hidden += 1
        if tag == "mention-component" and not self.excluded_depth:
            attrs = dict(attrs)
            member = uuid(attrs.get("entity_identifier"))
            if attrs.get("entity_name") == "user_mention" and member:
                self.mentions.add(member)
                self.parts.append(" @" + self.names.get(member, "사용자") + " ")
            self.visible.append(" ")
        if tag == "mention-component":
            self.excluded_depth += 1
            self.mention_depth += 1
        if tag in self.breaks:
            self.visible.append(" ")
        if self.hidden:
            return
        if tag in ("ol", "ul"):
            start = dict(attrs).get("start") or "1"
            first = int(start) if re.fullmatch(r"[0-9]{1,6}", start) else 1
            self.lists.append(first if tag == "ol" else None)
        if tag == "li":
            marker = "• "
            if self.lists and self.lists[-1] is not None:
                marker = f"{self.lists[-1]}. "
                self.lists[-1] += 1
            self.parts.append("\n" + marker)
        elif tag == "p" and not self.lists:
            self.parts.append("\n\n")
        elif tag in ("br", "div", "td", "tr", "hr", "pre", "blockquote", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template"):
            self.hidden = max(0, self.hidden - 1)
        if tag == "mention-component":
            self.mention_depth = max(0, self.mention_depth - 1)
        if tag in ("ol", "ul") and self.lists and not self.hidden:
            self.lists.pop()
        if tag in ("p", "div", "pre", "blockquote", "h1", "h2", "h3", "h4") and not self.hidden and not self.lists:
            self.parts.append("\n")
        if tag in self.excluded or tag == "mention-component":
            self.excluded_depth = max(0, self.excluded_depth - 1)
            self.visible.append(" ")
        if tag in self.breaks:
            self.visible.append(" ")

    def handle_data(self, data):
        if not self.hidden and not self.mention_depth:
            self.parts.append(data)
        if not self.excluded_depth:
            self.visible.append(data)

    @property
    def tokens(self):
        return text_tokens("".join(self.visible))


def parse_comment(html, names=None):
    parser = CommentText(names)
    parser.feed(html)
    parser.close()
    return parser


def event_author(data):
    return (uuid(data.get("actor")) or uuid(data.get("actor_id"))
            or uuid(data.get("created_by_id")) or uuid(data.get("created_by")))


def project_read(config, resource):
    path = f"/api/v1/workspaces/{config.slug}/projects/{config.project_id}/"
    try:
        return exchange(config.base_url + path + resource, headers={"X-API-Key": config.api_key})
    except HTTPError as error:
        if error.code == 401:
            LOG.error("Plane GET 401: check API authentication; no automatic replay")
        raise


class ReadDeferred(Exception):
    """Only a read failed. The Discord POST has not begun."""


READ_BACKOFF = (5, 10, 20, 90)


def read_retry_at(error, attempts):
    if attempts >= len(READ_BACKOFF):
        return None
    now = time.time()
    raw = error.args[0]
    try:
        if isinstance(raw, str) and "," in raw:
            deadline = parsedate_to_datetime(raw)
            if deadline.tzinfo is None:
                raise ValueError
            delay = deadline.timestamp() - now
        else:
            delay = float(raw)
        delay = max(1, math.ceil(delay))
    except (ValueError, TypeError, OverflowError, OSError):
        delay = READ_BACKOFF[attempts]
    return now + delay if delay <= 3600 else None


def defer_transient(error):
    if isinstance(error, HTTPError):
        if error.code == 429 or error.code == 408 or 500 <= error.code < 600:
            raise ReadDeferred(error.headers.get("Retry-After") if error.headers else None) from None
    elif isinstance(error, (URLError, TimeoutError, ConnectionError)):
        raise ReadDeferred(None) from None


def private_details(config, event, *, sending=False):
    """Return ephemeral metadata for a comment within this project and ticket."""
    if event["kind"] != "comment" or not config.api_key:
        return {}
    try:
        path = f"{config.item_resource}/{event['item']}/comments/{event['id']}/"
        data = project_read(config, path)
        if sending and data.get("deleted_at"):
            return {"restricted": True}
        if (uuid(data.get("id")) != event["id"] or uuid(data.get("issue") or data.get("issue_id")) != event["item"]
                or uuid(data.get("project") or data.get("project_id")) != config.project_id
                or uuid(data.get("workspace") or data.get("workspace_id")) != config.workspace_id
                or data.get("deleted_at")):
            return {}
        parser = parse_comment(data.get("comment_html") or "", config.names)
        return {"comment": comment_text("".join(parser.parts).strip() or data.get("comment_stripped")),
                "tokens": parser.tokens,
                "mentions": sorted(parser.mentions), "actor": event_author(data),
                "edited": bool(data.get("edited_at")), "restricted": restricted(data, comment=True)}
    except Exception as error:
        if sending:
            defer_transient(error)
            if isinstance(error, HTTPError) and error.code in (401, 403, 404, 410):
                return {"restricted": True}
        LOG.warning("Comment preview unavailable")
        return {}


def lookup_item(config, event, *, required=False, display=None, routing=False):
    if not config.api_key or event["kind"] == "page":
        return None if required else event
    try:
        result = project_read(config, f"{config.item_resource}/{event['item']}/")
        if display is not None and (restricted(result) or result.get("deleted_at")):
            display["restricted"] = True
            return None
        if uuid(result.get("id")) != event["item"]:
            raise ValueError("Item mismatch")
        for name, expected in (("project", config.project_id), ("workspace", config.workspace_id)):
            for field in (name, name + "_id"):
                if field in result and uuid(result[field]) != expected:
                    raise ValueError("Item scope mismatch")
        if result.get("deleted_at"):
            raise ValueError("Item deleted")
        owners = result.get("assignee_ids", result.get("assignees"))
        if not isinstance(owners, list) or any(not uuid(owner) for owner in owners):
            raise ValueError("Incomplete assignee metadata")
        if display is not None:
            display.update({key: result.get(key) for key in ("name", "state", "priority", "start_date", "target_date")})
            display["creator"] = uuid(result.get("created_by_id") or result.get("created_by"))
            display["scope_verified"] = (uuid(result.get("workspace_id") or result.get("workspace")) == config.workspace_id
                                         and uuid(result.get("project_id") or result.get("project")) == config.project_id)
            display["restricted"] = restricted(result)
            if event["kind"] == "ticket":
                html = result.get("description_html") or ""
                display["body"] = comment_text("".join(parse_comment(html, config.names).parts)
                                               or result.get("description_stripped"))
        seq = result.get("sequence_id")
        if event["kind"] == "ticket" and not event["actor"]:
            event = {**event, "actor": uuid(result.get("created_by_id") or result.get("created_by"))}
        return {**event, "assignees": assignees(result),
                "sequence": seq if type(seq) is int and seq > 0 else event["sequence"]}
    except Exception as error:
        if routing or display is not None:
            defer_transient(error)
        if display is not None:
            if isinstance(error, HTTPError) and error.code in (401, 403, 404, 410):
                display["restricted"] = True
        LOG.warning("Work-item metadata lookup failed")
        return None if required else event


def active_member(row, user):
    return (row.get("is_active") is True and user.get("is_active", True) is True
            and not user.get("is_bot") and not row.get("is_bot")
            and not row.get("deleted_at") and not user.get("deleted_at"))


def project_members(config):
    # Plane 1.4.3: the lite row's id is the user ID, is_active is the PROJECT
    # membership flag. The ordinary members endpoint omits this flag.
    data = project_read(config, "project-members-lite/")
    if isinstance(data, dict):
        if (data.get("next_page_results") or data.get("prev_page_results") or data.get("next")
                or data.get("total_pages", 1) != 1):
            raise ValueError("Incomplete member directory")
        rows = data.get("results")
        if not isinstance(rows, list) or data.get("total_results", len(rows)) != len(rows):
            raise ValueError("Inconsistent member page")
        data = rows
    if not isinstance(data, list):
        raise ValueError("Invalid member response")
    return data


def mention_directory(config, *, registered_labels=None):
    """Index the current project, including name conflicts with unmapped users."""
    data = project_members(config)
    active, owners, seen = set(), {}, set()

    def index(value, uid):
        label = unicodedata.normalize("NFC", value.strip())
        if label:
            owners.setdefault(label, set()).add(uid)

    for row in data:
        if not isinstance(row, dict):
            raise ValueError("Invalid member")
        user = row["member"] if isinstance(row.get("member"), dict) else row
        uid = uuid(row.get("member") or row.get("id"))
        if not uid or uid in seen:
            raise ValueError("Ambiguous member")
        seen.add(uid)
        # A nested user's account flag alone cannot prove project membership.
        if active_member(row, user):
            active.add(uid)
        index((user.get("last_name") or "").strip() + (user.get("first_name") or "").strip(), uid)
        index(user.get("display_name") or "", uid)
    for name, uid in (config.aliases or {}).items():
        index(name, uid)
    if registered_labels is not None:
        registered_labels.update(name for name, ids in owners.items() if ids.intersection(config.routes))
    unique = {name: next(iter(ids)) for name, ids in owners.items() if len(ids) == 1}
    return active, {name: uid for name, uid in unique.items() if uid in active and uid in config.routes}


def validated_mentions(config, details, *, strict=False, directory_snapshot=None):
    """A text match is always checked against current membership, including on retry."""
    try:
        active, directory = directory_snapshot if directory_snapshot is not None else mention_directory(config)
    except Exception:
        if strict:
            raise SystemExit("프로젝트 멤버를 확인할 수 없습니다.") from None
        LOG.warning("Project membership unavailable")
        return set()
    official = active.intersection(details.get("mentions", []))
    typed = {directory[label] for label in details.get("tokens", ()) if label in directory}
    return official | typed


def personal_routes(config, event, destinations):
    """Bind each Discord ID to the Plane member and physical channel at routing time."""
    groups = {}
    if event["kind"] == "comment" or (event["kind"] == "ticket" and config.ticket_mode == "full"):
        targets = set(event["assignees"])
        if event["kind"] == "comment":
            if not event["actor"]:
                return {}
            targets.update(event.get("mentions", []))
            targets.discard(event["actor"])
        elif not config.include_self:
            targets.discard(event["actor"])
        for member in sorted(targets):
            if member not in config.routes:
                continue
            hook, uid = config.routes[member]
            channel = destinations.get(hook)
            if channel and channel != destinations[config.archive]:
                groups.setdefault(channel, {})[member] = uid
    return groups


def preview_comment(sequence, when):
    """Read one saved event and live Plane metadata. Never open a worker or send."""
    config = Config.from_env()
    path = Path(os.environ.get("PLANE_STATE_DB", "/var/lib/plane-notify/state.sqlite3"))
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        rows = db.execute(
            """SELECT payload FROM events WHERE key LIKE 'comment:%'
               AND CAST(json_extract(payload,'$.sequence') AS INTEGER)=?
               AND json_extract(payload,'$.time[0]')=? LIMIT 2""",
            (sequence, when + " KST")).fetchall()
    finally:
        db.close()
    if len(rows) != 1:
        raise SystemExit("해당 시각에 일치하는 댓글이 하나인지 확인하세요. KST 기준입니다.")
    event = json.loads(rows[0][0])
    item = lookup_item(config, event, required=True)
    details = private_details(config, event)
    if (not item or not details.get("actor") or details["actor"] != event.get("actor")
            or details["edited"]):
        raise SystemExit("원본 댓글과 작성자를 확인할 수 없거나 댓글이 수정되었습니다.")
    item["mentions"] = sorted(validated_mentions(config, details, strict=True))
    destinations = {**(config.expected_channels or {}), config.archive: "archive"}
    groups = personal_routes(config, item, destinations)

    def names(ids):
        return ", ".join(sorted((config.names or {}).get(uid, "이름 미확인") for uid in ids)) or "없음"

    print("미리보기 · 발송 없음 · 현재 설정 기준")
    print("멘션 인식", names(item["mentions"]))
    print("개인 수신 예정", names(uid for group in groups.values() for uid in group))


def audience_allowed(config, event, channel, recipients):
    """Ask the local ACL authority for this exact delivery. No cached grants."""
    scope = {"v": 1, "workspace": config.workspace_id, "project": config.project_id,
             "item": event["item"], "kind": event["kind"], "event": event["id"],
             "channel": channel, "recipients": recipients,
             "audience": "personal" if recipients else "archive"}
    try:
        # One bounded read per attempt. Trust only a root-owned local peer.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect("/run/plane-notify-access/check.sock")
            peer = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            if struct.unpack("3i", peer)[1] != 0:
                return False
            client.sendall(json.dumps(scope).encode() + b"\n")
            with client.makefile("rb") as stream:
                line = stream.readline(8192)
                if not line:
                    raise ReadDeferred(None)
                response = json.loads(line)
        if response == {"scope":scope,"pending":True}:
            raise ReadDeferred(None)
        until = response.get("valid_until") if isinstance(response,dict) else None
        if type(until) not in (int,float) or not 0 < until-time.monotonic() <= 2:
            return False
        return (isinstance(response, dict) and response.get("scope") == scope
                and response.get("all_viewers_can_read") is True
                and response.get("not_private") is True
                and response.get("mapping_verified") is True)
    except (TimeoutError,ConnectionError,FileNotFoundError):
        raise ReadDeferred(None) from None
    except (OSError, ValueError, AttributeError, RecursionError):
        return False


def detail_allowed(config, event, channel, recipients, item, details):
    if not item.get("scope_verified") or item.get("restricted") or not SNOWFLAKE.fullmatch(channel):
        return False
    if event["kind"] == "comment" and (not event["actor"] or details.get("actor") != event["actor"]
                                       or details.get("restricted")):
        return False
    if recipients and len(recipients) != 1:
        return False
    return audience_allowed(config, event, channel, recipients)


def restricted(data, *, comment=False):
    # INTERNAL is a normal 1.4.3 project comment. It never grants audience access.
    access = data.get("access")
    return (any(data.get(k) not in (None, False) for k in ("is_private", "private", "archived_at"))
            or isinstance(access, bool)
            or (access not in (None, 0, "public") and not (comment and access == "INTERNAL"))
            or data.get("visibility") not in (None, "public"))


def archive_message(config, event, channel):
    # A webhook may be moved after startup, including between 429 attempts.
    if (event.get("existence_restricted")
            or (config.archive_channel and config.archive_channel != channel)):
        return None
    try:
        if discord_channel(config.archive) != channel:
            return None
    except Exception as error:
        defer_transient(error)
        return None
    summary = embed(config, event)
    if not config.api_key or event["kind"] == "page":
        return summary
    display = {}
    current = lookup_item(config, event, required=True, display=display)
    if display.get("restricted"):
        return None
    if current is None:
        return summary
    details = private_details(config, current, sending=True)
    if details.get("restricted"):
        return None
    if not config.archive_details or not config.archive_channel:
        return summary
    try:
        if detail_allowed(config, current, channel, {}, display, details):
            return detail_embed(config, current, (), display, details)
    except ReadDeferred:
        # Public summary is already safe. Never send an extra public copy on retry.
        return summary
    return summary


def personal_message(config, event, destinations, hook, channel, users):
    # No inference from stored Discord IDs alone, including legacy queued records.
    if event.get("existence_restricted"):
        return None
    original = event.get("recipients", {}).get(channel)
    if not original or sorted(set(original.values())) != users or not config.api_key:
        return None
    if not hook or hook == config.archive or personal_routes(config, event, destinations).get(channel) != original:
        return None
    try:
        if discord_channel(hook) != channel:
            return None
    except Exception as error:
        defer_transient(error)
        return None
    details = {}
    if event["kind"] == "comment":
        details = private_details(config, event, sending=True)
        if details.get("actor") and details["actor"] != event["actor"]:
            return None
    display = {}
    current = lookup_item(config, event, required=True, display=display)
    if current is None or display.get("restricted") or details.get("restricted"):
        return None
    # Stale assignee IDs can outlive active membership. Recheck even for summary-only routes.
    try:
        snapshot = mention_directory(config)
    except Exception as error:
        defer_transient(error)
        return None
    if not set(original).issubset(snapshot[0]):
        return None
    if event["kind"] == "ticket" and not config.include_self:
        creator = display.get("creator")
        if not creator or creator in original:
            return None
    if event["kind"] == "comment":
        # Only still-present mentions count. Never expand a delivery from an edited comment.
        present = set(event.get("mentions", []))
        if present:
            present.intersection_update(validated_mentions(config, details, directory_snapshot=snapshot))
        else:
            present.clear()
        current["mentions"] = sorted(present)
    if personal_routes(config, current, destinations).get(channel) != original:
        return None
    if event["kind"] == "comment" and set(original).intersection(current["mentions"]):
        current["mention_notice"] = True
        current["mention_target"] = next(iter(original))
    if config.personal_details:
        if not detail_allowed(config, current, channel, original, display, details):
            return None
        return detail_embed(config, current, users, display, details)
    return embed(config, current, users)


def post_discord(url, payload):
    try:
        response = exchange(discord_url(url, True), payload)
        mid = response.get("id")
        if isinstance(mid, str) and SNOWFLAKE.fullmatch(mid):
            actual = {user.get("id") for user in response.get("mentions", [])}
            if actual == set(payload["allowed_mentions"]["users"]):
                return "SENT", mid, 0
        return "UNKNOWN", "", 0
    except HTTPError as exc:
        if exc.code == 429:
            try:
                delay = max(1, min(86400, float(exc.headers.get("Retry-After", 60))))
            except (ValueError, TypeError):
                delay = 60
            return "RETRY", "", time.time() + delay
        if exc.code in (400, 401, 403, 404, 405, 413, 415, 422):
            return "FAILED", "", 0
    except (ValueError, URLError, OSError, TypeError, AttributeError):
        pass
    # Timeout, 5xx, lost ack and unexpected response: never blindly replay.
    return "UNKNOWN", "", 0


class Queue:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS events
              (key TEXT PRIMARY KEY, payload TEXT NOT NULL, routed INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS route_retry
              (event TEXT PRIMARY KEY, attempts INTEGER NOT NULL, next_try REAL NOT NULL,
               binding TEXT NOT NULL, owners TEXT);
            CREATE TABLE IF NOT EXISTS deliveries
              (event TEXT NOT NULL, channel TEXT NOT NULL, users TEXT NOT NULL,
               state TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
               next_try REAL NOT NULL DEFAULT 0, receipt TEXT NOT NULL DEFAULT '',
               PRIMARY KEY(event, channel));
            CREATE TABLE IF NOT EXISTS page_baseline (id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS flags (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            UPDATE deliveries SET state='UNKNOWN' WHERE state='SENDING';
            """)

    @contextmanager
    def db(self, *, fallback=False, timeout=10):
        db = sqlite3.connect(str(self.path) + (".pending" if fallback else ""), timeout=timeout)
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, event, db=None):
        if db is None:
            with self.db() as conn:
                return self.enqueue(event, conn)
        if event["kind"] == "page":
            cutoff = db.execute("SELECT value FROM flags WHERE key='page_baseline'").fetchone()
            if cutoff and parsed_time(event["created_at"]) <= parsed_time(cutoff[0]):
                return False
        key = f"{event['kind']}:{event['id']}"
        return bool(db.execute("INSERT OR IGNORE INTO events(key,payload) VALUES (?,?)",
                               (key, json.dumps(event))).rowcount)

    def accept(self, event):
        # Commit before acknowledging. Never persist the original request.
        try:
            with self.db(timeout=1) as db:
                self.enqueue(event, db)
        except sqlite3.Error:
            LOG.error("Ingress database unavailable; attempting durable fallback")
            try:
                with self.db(fallback=True, timeout=1) as db:
                    db.execute("CREATE TABLE IF NOT EXISTS pending (key TEXT PRIMARY KEY, normalized TEXT NOT NULL)")
                    db.execute("INSERT OR IGNORE INTO pending VALUES (?,?)",
                               (event["kind"] + ":" + event["id"], json.dumps(event)))
            except sqlite3.Error:
                LOG.critical("Ingress unavailable in both stores; reconcile with Plane")
                raise

    def recover_one(self):
        if not Path(str(self.path) + ".pending").is_file():
            return
        with self.db(fallback=True, timeout=1) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone():
                return
            row = db.execute("SELECT key,normalized FROM pending ORDER BY rowid LIMIT 1").fetchone()
            if row:
                # A crash after the main commit is safe thanks to the original unique key.
                self.enqueue(json.loads(row[1]))
                db.execute("DELETE FROM pending WHERE key=?", (row[0],))

    @staticmethod
    def route_binding(config, destinations):
        # Bind retries to identities and physical destinations, never webhook strings.
        routes = sorted((member, uid, destinations.get(url))
                        for member, (url, uid) in config.routes.items())
        policy = (config.workspace_id, config.project_id, destinations[config.archive], routes,
                  config.aliases, config.ticket_mode, config.include_self, config.personal_details)
        return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def comment_targets(config, event, *, retrying=False):
        # An edit may remove a recipient, but must never add one. A transient
        # read is distinct from a completed read with an unverifiable author.
        details = private_details(config, event, sending=True)
        actor = details.get("actor")
        event["actor"] = event["actor"] or actor or ""
        if not actor or actor != event["actor"] or details.get("restricted"):
            return False, False
        if details.get("edited"):
            # After a deferred lookup the original mention set cannot be reconstructed.
            # Keep verified routes, but audit the gap without adding recipients from the edit.
            return True, retrying
        targets = set(event.get("mentions", [])) | set(details["mentions"])
        unresolved = False
        if details["tokens"]:
            registered = set()
            try:
                snapshot = mention_directory(config, registered_labels=registered)
            except Exception as error:
                defer_transient(error)
                return False, False
            targets.update(validated_mentions(config, details, directory_snapshot=snapshot))
            unresolved = any(t in registered and t not in snapshot[1] for t in details["tokens"])
        event["mentions"] = sorted(targets)
        return True, unresolved

    def route_one(self, config, destinations):
        with self.db() as db:
            row = db.execute("""SELECT e.key,e.payload,r.attempts,r.binding,r.owners FROM events e
                LEFT JOIN route_retry r ON r.event=e.key
                WHERE e.routed=0 AND (r.next_try IS NULL OR r.next_try<=?)
                ORDER BY e.rowid LIMIT 1""", (time.time(),)).fetchone()
        if not row:
            return False
        key, data, attempts, prior_binding, owners = row
        event = json.loads(data)
        groups = {}
        lookup_held = directory_held = False
        due = None
        binding = self.route_binding(config, destinations)
        if prior_binding is not None and binding != prior_binding:
            # Do not redirect an old event to new recipients on restart.
            lookup_held = True
        elif event["kind"] != "ticket" or config.ticket_mode != "off":
            needs_owners = bool(config.routes) and (event["kind"] == "comment" or
                                                      (event["kind"] == "ticket" and config.ticket_mode == "full"))
            groups[destinations[config.archive]] = set()
            try:
                current = lookup_item(config, event, required=needs_owners, routing=needs_owners)
                lookup_held = current is None
                if current is not None:
                    event = current
                    if owners is None:
                        owners = json.dumps(event["assignees"])
                    else:
                        # Never expand a partial lookup to a replacement assignee.
                        original = set(json.loads(owners))
                        directory_held = original != set(event["assignees"])
                        event["assignees"] = sorted(original.intersection(event["assignees"]))
                if (event["kind"] == "ticket" and needs_owners and not config.include_self
                        and not event["actor"] and not event["assignees"]):
                    lookup_held = True
                if event["kind"] == "comment" and config.routes and not lookup_held:
                    verified, unresolved = self.comment_targets(config, event, retrying=attempts is not None)
                    lookup_held = not verified
                    directory_held |= unresolved
            except ReadDeferred as error:
                due = read_retry_at(error, attempts or 0)
                if owners is None and event["assignees"]:
                    owners = json.dumps(event["assignees"])
                lookup_held = True
            event["recipients"] = {} if lookup_held else personal_routes(config, event, destinations)
            for channel, recipients in event["recipients"].items():
                groups[channel] = set(recipients.values())
        with self.db() as db:
            # Archive and lookup progress commit together. A sent or uncertain public
            # receipt cannot be reset by a lookup retry, restart or duplicate webhook.
            for channel, users in groups.items():
                db.execute("INSERT OR IGNORE INTO deliveries(event,channel,users) VALUES (?,?,?)",
                           (key, channel, json.dumps(sorted(users))))
            if due is not None:
                db.execute("""INSERT OR REPLACE INTO route_retry(event,attempts,next_try,binding,owners)
                              VALUES (?,?,?,?,?)""", (key, (attempts or 0)+1, due, binding, owners))
                return True  # Keep routed=0 and the original normalized event.
            db.execute("DELETE FROM route_retry WHERE event=?", (key,))
            if lookup_held or directory_held:
                db.execute("""INSERT OR IGNORE INTO deliveries(event,channel,users,state)
                              VALUES (?, 'assignee-lookup', '[]', 'HELD')""", (key,))
            db.execute("UPDATE events SET routed=1,payload=? WHERE key=?", (json.dumps(event), key))
        return True

    def send_one(self, config, destinations, post=post_discord):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT d.event,d.channel,d.users,d.attempts,e.payload FROM deliveries d
                JOIN events e ON d.event=e.key WHERE state IN ('PENDING','RETRY') AND next_try<=?
                ORDER BY d.rowid LIMIT 1""", (time.time(),)).fetchone()
            if not row:
                return False
            key, channel, users, attempts, payload = row
            db.execute("UPDATE deliveries SET state='SENDING',attempts=attempts+1 WHERE event=? AND channel=?",
                       (key, channel))
        hook = next((url for url, cid in destinations.items() if cid == channel), None)
        state, receipt, next_try = ("FAILED", "", 0)
        event = json.loads(payload)
        users = json.loads(users)
        kind = event["kind"]
        if kind == "page" and (hook != config.archive or not (config.page_poll or config.page_webhook)):
            state = "SKIPPED"
        elif kind == "ticket" and (config.ticket_mode == "off" or (users and config.ticket_mode != "full")):
            state = "SKIPPED"
        else:
            # No transport has run at this point. A rejected render is a hold, never a lost ACK.
            try:
                if hook == config.archive and (not users or kind == "page"):
                    message = archive_message(config, event, channel)
                else:
                    message = personal_message(config, event, destinations, hook, channel, users)
            except ReadDeferred as error:
                due = read_retry_at(error, attempts)
                message = None
                if due is not None:
                    state, next_try = "RETRY", due
                else:
                    state = "HELD"
            except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
                message = None
            if message is None and state != "RETRY":
                state = "HELD"
            elif message is not None:
                state, receipt, next_try = post(hook, message)
        if state == "RETRY" and attempts >= 4:
            state = "FAILED"
        with self.db() as db:
            db.execute("""UPDATE deliveries SET state=?,receipt=?,next_try=? WHERE event=? AND channel=?""",
                       (state, receipt, next_try, key, channel))
        LOG.info("Discord delivery %s", state)
        return True

    def start_page_scan(self, started):
        """Persist the first scan boundary before accepting concurrent webhooks."""
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO flags(key,value) VALUES ('page_baseline',?)",
                       (started.isoformat(),))

    def pages(self, pages, config, scan_started=None):
        """Use the original scan start even on the first response and across retries."""
        if not config.page_poll:
            return
        self.start_page_scan(scan_started or datetime.now(timezone.utc))
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for page in pages:
                ident = uuid(page.get("id"))
                if not ident:
                    raise ValueError("Invalid page ID")
                seen = db.execute("INSERT OR IGNORE INTO page_baseline(id) VALUES (?)", (ident,)).rowcount
                if not seen:
                    continue
                # The GET is project-scoped. Never override a contradictory project in its response.
                data = dict(page)
                if not any(key in data for key in ("project_id", "project", "project_ids")):
                    data["project_id"] = config.project_id
                event = normalize({"workspace_id": config.workspace_id, "event": "page.created",
                                   "data": data}, config, source="poll")
                if event:
                    self.enqueue(event, db)


def fetch_pages(config):
    """Optional documented v2 API; unsupported responses must not advance baseline."""
    base = f"{config.base_url}/api/v2/workspaces/{config.slug}/projects/{config.project_id}/pages/"
    offset, pages = 0, []
    while True:
        query = urlencode({"offset": offset, "per_page": 100, "order_by": "created_at",
                           "fields": "id,access,created_at,created_by_id,project_ids"})
        result = exchange(base + "?" + query, headers={"X-API-Key": config.api_key})
        rows, total = result.get("data"), result.get("total_count")
        if not isinstance(rows, list) or type(total) is not int or total < 0:
            raise ValueError("Unsupported page API envelope")
        if any(not isinstance(row, dict) or not uuid(row.get("id")) for row in rows):
            raise ValueError("Invalid page response")
        pages.extend(rows)
        offset += len(rows)
        if offset >= total:
            if len(pages) != total or len({uuid(row["id"]) for row in pages}) != len(pages):
                raise ValueError("Inconsistent page list")
            return pages
        if not rows or offset > 10000:
            raise ValueError("Incomplete page scan")


class Ingress(ThreadingHTTPServer):
    max_clients = 12
    deadline = 8
    daemon_threads = False

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(self.max_clients)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            LOG.warning("Ingress capacity reached")
            try:
                request.settimeout(0.1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 8\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        def expire():
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        timer = threading.Timer(self.deadline, expire)
        try:
            timer.start()
            super().process_request_thread(request, client_address)
        finally:
            timer.cancel()
            self.slots.release()

    def handle_error(self, request, client_address):
        LOG.warning("Ingress request interrupted")


def handler(config, queue):
    class Handler(BaseHTTPRequestHandler):
        timeout = 8

        def log_message(self, *_):
            pass  # No path, raw payload, token or source IP in application logs.

        def reply(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            self.reply(200 if self.path == "/healthz" else 404)

        def do_POST(self):
            if self.path != "/webhooks/plane":
                return self.reply(404)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_BODY or self.headers.get("Transfer-Encoding"):
                    return self.reply(413)
                raw = self.rfile.read(size)
                if len(raw) != size:
                    return self.reply(400)
                if not signed(raw, self.headers.get("X-Plane-Signature"), config.secret):
                    return self.reply(401)
                event = normalize(json.loads(raw), config)
                if event:
                    queue.accept(event)
                return self.reply(202)
            except (ValueError, TypeError, KeyError, AttributeError):
                return self.reply(400)
            except sqlite3.Error:
                return self.reply(503)
    return Handler


def worker(config, queue, destinations, stop):
    next_poll = 0
    while not stop.is_set():
        try:
            if config.page_poll and time.monotonic() >= next_poll:
                next_poll = time.monotonic() + 120
                try:
                    scan_started = datetime.now(timezone.utc)
                    queue.pages(fetch_pages(config), config, scan_started)
                except Exception:
                    LOG.warning("Page scan failed; existing checkpoint retained")
            try:
                queue.recover_one()
            except (sqlite3.Error, ValueError, KeyError, TypeError):
                LOG.error("Pending ingress recovery blocked; inspect both stores")
            queue.route_one(config, destinations)
            if not queue.send_one(config, destinations):
                stop.wait(1)
        except Exception:
            LOG.error("Queue processing failed; inspect local state")
            stop.wait(5)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    try:
        config = Config.from_env()
        destinations = verified_destinations(config)
    except Exception:
        LOG.error("Startup blocked: configuration or Discord verification failed")
        raise SystemExit(1) from None
    state = Path(os.environ.get("PLANE_STATE_DB", "/var/lib/plane-notify/state.sqlite3"))
    state.parent.mkdir(parents=True, exist_ok=True)
    # A single instance/worker is required; acquire lock before recovery.
    lock = open(str(state) + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        LOG.error("Another relay instance is active")
        raise SystemExit(1) from None
    queue = Queue(str(state))
    if config.page_poll:
        queue.start_page_scan(datetime.now(timezone.utc))
    server = Ingress(("127.0.0.1", int(os.environ.get("PLANE_NOTIFY_PORT", "8766"))), handler(config, queue))
    stop = threading.Event()
    thread = threading.Thread(target=worker, args=(config, queue, destinations, stop), daemon=True)
    thread.start()
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        thread.join(timeout=10)


if __name__ == "__main__":
    main()
