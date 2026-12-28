"""Plane card rendering only. No transport, credentials loader, storage or authorization."""
from datetime import datetime, timezone, timedelta
import re
import unicodedata
from uuid import UUID


KST = timezone(timedelta(hours=9), "KST")

LABELS = {"ticket": "신규 업무", "comment": "신규 댓글", "page": "신규 페이지"}
COLORS = {"ticket": 0x2ECC71, "comment": 0x3498DB, "page": 0x2ECC71}

def uuid(value):
    if isinstance(value, dict):
        value = value.get("id")
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return ""



def parsed_time(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError
    return dt


def timestamp(value):
    try:
        return parsed_time(value).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST"), "발생 일시"
    except (AttributeError, TypeError, ValueError):
        return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"), "감지 일시"



def safe_text(value, limit=180):
    if not isinstance(value, str):
        return ""
    return clean_discord(" ".join(value.split()))[:limit]


# Suppress the entire field before clipping, including multiline and split HTML secrets.
SENSITIVE = re.compile(
    r"(?i)(?:api[\s_-]*key|(?:access|refresh|auth|bot|session|id)?[\s_-]*token(?!izer\b)|pass(?:word|wd)|"
    r"authorization|cookie|secret(?!ary\b)|private[\s_-]*key|webhook|비밀번호|암호(?!화)|인증키|토큰|개인키|웹후크|"
    r"(?<![a-z])(?:pw|pwd|credentials?|otp)(?![a-z])|"
    r"bearer\s+\S|basic\s+[a-z0-9+/=]{8,}|-----BEGIN|(?:gh[pousr]_|github_pat_|\bsk-|xox[baprs]-)|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|[a-z0-9+.-]{1,21}://[^/\s]*@|discord(?:app)?\.com/api/|"
    r"[\w-]{16,32}\.[\w-]{6,32}\.[\w-]{12,}|\b(?=[a-z0-9+/_=-]{0,64}[0-9])(?=[a-z0-9+/_=-]{0,64}[a-z])[a-z0-9+/_=-]{32,})", re.ASCII)


# Match labels on a comparison-only copy. Preserve the original paragraph layout.
LOCAL_CREDENTIAL = re.compile(
    r"비밀번호|패스워드|비밀키|인증키|인증헤더|개인키|토큰|웹후크|웹훅|"
    r"패스코드|엑세스키|암호(?!화)|인증번호|접속키|passphrase|pass[:=]|"
    r"암호화[^\w]*키|비번|시크릿|서비스키|액세스키|접근키|api키|accesskey|인증코드|"
    r"연결문자열|connectionstring|databaseurl|verificationcode|일회용코드|"
    r"(?:dsn|server|host)[:=](?:[^;]{201}|[^;]{1,200};(?:port|user|database|initialcatalog|uid)=)", re.IGNORECASE)


def clean_discord(value):
    value = "".join(c for c in unicodedata.normalize("NFKC", value)
                    if c == "\n" or unicodedata.category(c) not in {"Cf", "Cc", "Cs"})
    value = re.sub(r"(?i)(?:[a-z][a-z0-9+.-]{0,20}://|www\.|discord\.gg/)\S+", "〔링크〕", value)
    compact = re.sub(r"[\s_‐‑–—-]+", "", value)
    # Only the entire benign sentence is exempt. A suffix may contain a credential.
    if re.fullmatch(r"(?:토큰 사용량|webhook 재시도) (?:집계|문서|통계|정책|절차)(?:를|을)? "
                    r"(?:확인|검토|수정|고쳤습니다|수정했습니다)(?: 부탁(?:드립니다)?)?[.!]?", value, re.I):
        return value
    if (SENSITIVE.search(value) or LOCAL_CREDENTIAL.search(compact)
            or re.search(r"(?i)password|apikey|privatekey|authorization", compact)):
        return "〔민감정보 비공개〕"
    value = re.sub(r"(?m)^(\s*)[-+](?=\s)", r"\1•", value)
    value = re.sub(r"(?<=\w)\.(?=[a-zA-Z])", "．", value)
    value = value.translate(str.maketrans({"@": "＠", "<": "＜", ">": "＞", "[": "［", "]": "］",
                                          "*": "＊", "_": "＿", "~": "～", "`": "｀", "|": "｜",
                                          "\\": "＼", "#": "＃"}))
    return value


def comment_text(value):
    if not isinstance(value, str):
        return ""
    lines = [" ".join(line.split()) for line in value.splitlines()]
    return clean_discord(re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip())


def units(value):
    # Count non-BMP characters conservatively for Discord embed limits.
    return len(value.encode("utf-16-le", "replace")) // 2


def excerpt(value, limit):
    if units(value) <= limit:
        return value, False
    chunk = value.encode("utf-16-le", "replace")[:2 * (limit - 1)].decode("utf-16-le", "ignore")
    for separator in ("\n", ". ", " "):
        pos = chunk.rfind(separator)
        if pos > len(chunk) * 0.6:
            chunk = chunk[:pos + 1] if separator == ". " else chunk[:pos]
            break
    return chunk.rstrip() + "…", True



def preview_fields(body, label):
    # Discord field values are limited to 1024 units. Keep a single embed/message.
    fields = []
    while body:
        part = body.encode("utf-16-le")[:2048].decode("utf-16-le", "ignore")
        if len(part) < len(body):
            boundary = part.rfind("\n")
            if boundary > len(part) // 2:
                part = part[:boundary + 1]
        name = label if not fields else f"{label} · {len(fields) + 1}"
        fields.append({"name": name, "value": part, "inline": False})
        body = body[len(part):]
    return fields


def detail_embed(config, event, users, item, details, *, extra=()):
    msg = embed(config, event, users)
    card = msg["embeds"][0]
    fields = card["fields"]
    link = fields.pop()

    def protected(value):
        if not isinstance(value, str):
            return ""
        if any(key and key in value for key in (config.secret, config.api_key)):
            return "〔민감정보 비공개〕"
        return value

    title = safe_text(protected(item.get("name")), 1024)
    if title:
        heading = f"{card['title']} · {title}"
        if units(heading) <= 256:
            card["title"] = heading
        else:
            card["description"] = title
    names = config.names or {}
    owners = ", ".join(safe_text(protected(names.get(uid)), 60) for uid in event["assignees"] if names.get(uid))
    state = item.get("state")
    state_name = state.get("name") if isinstance(state, dict) else (config.states or {}).get(uuid(state))
    comment = event["kind"] == "comment"
    actor_label = "댓글 작성자" if comment else "이벤트 발생자"
    target = None
    if comment and users and event.get("mention_notice"):
        target = names.get(event.get("mention_target"))
    for label, value in ((actor_label, names.get(event["actor"])), ("업무 작성자", names.get(item.get("creator"))),
                         ("담당자", owners), ("프로젝트", config.project_name or config.identifier),
                         ("상태", state_name), ("우선순위", item.get("priority")),
                         ("시작일", item.get("start_date")), ("마감일", item.get("target_date")),
                         ("멘션 대상", target)):
        value = safe_text(protected(value), 400 if label == "담당자" else 80)
        if value:
            fields.append({"name": label, "value": value, "inline": True})
    for key, raw in extra:
        if key not in ("이전 담당자", "추가", "해제", "시작일", "마감일", "선행 업무", "관련 업무"):
            raise ValueError("Unknown assignment field")
        value = safe_text(protected(raw), 180)
        if value:
            fields.append({"name": key, "value": value, "inline": True})
    personal = bool(users) or event.get("verified_personal") is True
    if comment:
        limit = (min(3200 if config.long_comments else 400, config.personal_comment_limit)
                 if personal else config.archive_comment_limit)
    else:
        # Long comments never opt an existing recipient into longer work-item descriptions.
        limit = getattr(config, "ticket_body_limit", 0) or 200
    text = details.get("comment") if comment else item.get("body")
    # Leave space for the link, the footer, continuation labels and ellipsis.
    used = units(card["title"] + card.get("description", "") + card["footer"]["text"])
    used += sum(units(f["name"] + f["value"]) for f in [*fields, link])
    used += units(card.get("author", {}).get("name", ""))
    if used > 5920:
        raise ValueError("Card metadata exceeds budget")
    body, clipped = excerpt(comment_text(protected(text)), min(limit, 6000 - used - 64))
    fields.extend(preview_fields(body, "댓글" if comment else "본문"))
    if clipped:
        target = "댓글" if comment else "본문"
        link["value"] = f"[Plane에서 {target} 전체 확인]({card['url']})"
    fields.append(link)
    return msg



def embed(config, event, users=()):
    kind = event["kind"]
    link = original_link(config, event)
    if config.icon and not valid_icon(config.icon):
        raise ValueError("Invalid approved icon")
    if kind == "page":
        users = ()
        heading, target = "프로젝트 문서", "페이지"
    else:
        target = "댓글" if kind == "comment" else "티켓"
        seq = event.get("sequence")
        heading = f"{config.identifier}-{seq}" if config.identifier and seq else (f"#{seq}" if seq else "Plane")
    when, caption = event["time"]
    users = sorted(set(users))
    if len(users) > 1 or any(not re.fullmatch(r"[0-9]{17,20}", uid) for uid in users):
        raise ValueError("Single verified recipient required")
    label = "댓글 멘션" if kind == "comment" and users and event.get("mention_notice") else LABELS[kind]
    if kind == "ticket" and event.get("assignment_label") in ASSIGNMENT_LABELS:
        label = event["assignment_label"]
    fields = [{"name": "이벤트", "value": label, "inline": True},
              {"name": caption, "value": when, "inline": True},
              {"name": "원문", "value": f"[Plane에서 {target} 확인]({link})", "inline": False}]
    return _envelope(f"{heading} | {label}", link, EVENT_COLORS.get(label, COLORS[kind]), fields, users,
                     {"parse": [], "users": users, "roles": []}, config.icon)


def _envelope(heading, link, color, fields, users, mentions, icon=""):
    return {"username": "Plane Manager", **({"avatar_url": icon} if icon else {}),
            "content": " ".join(f"<@{uid}>" for uid in users),
            "allowed_mentions": mentions,
            "embeds": [{"title": heading, "url": link, "color": color, "fields": fields,
                        **({"author": {"name": "Plane", "icon_url": icon}} if icon else {}),
                        "footer": {"text": "TEAM1 Plane Notifications"}}]}


def notice_summary(number, label, at, occurred, link, mentions, pings):
    """Prevalidated inputs from notice_cutover. Never access a detailed profile or source body."""
    fields = [{"name": "이벤트", "value": label, "inline": True},
              {"name": "발생 일시" if occurred else "감지 일시", "value": at, "inline": True},
              {"name": "원문", "value": f"[Plane에서 업무 확인]({link})", "inline": False}]
    return _envelope(f"MLO01FINAL-{number} | {label}",link,EVENT_COLORS[label],fields,pings,mentions)


EVENT_GROUPS = {
    0x2ECC71: ("신규 업무", "신규·배정", "신규 배정", "업무 완료", "선행 업무 완료"),
    0x3498DB: ("신규 댓글", "일반 회신", "진행 복귀"),
    0xF1C40F: ("검토 요청", "마감 임박"),
    0xE67E22: ("담당자 변경", "담당자 해제", "재배정", "상태 변경", "우선순위 변경", "마감일 변경"),
    0x9B59B6: ("댓글 멘션",),
    0xE74C3C: ("수정 요청", "기한 초과"),
    0x992D22: ("발송 실패", "발송 장애"),
    0x95A5A6: ("업무 취소",),
}
EVENT_COLORS = {event: color for color, events in EVENT_GROUPS.items() for event in events}



def valid_icon(icon):
    return isinstance(icon, str) and bool(re.fullmatch(
        r"https://cdn\.discordapp\.com/(?:icons|avatars)/[0-9]{17,20}/[a-f0-9]{32}\.png", icon))


def original_link(config, event):
    """Only generate links under the configured, validated Plane origin."""
    from urllib.parse import urlsplit
    base = urlsplit(config.base_url)
    if (base.scheme != "https" or not base.hostname or base.username is not None
            or base.password is not None or base.path or base.query or base.fragment
            or not re.fullmatch(r"https://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?", config.base_url)
            or not all(re.fullmatch(r"[A-Za-z0-9_-]+", part)
                       for part in (config.slug, config.project_id, event["item"]))):
        raise ValueError("Invalid Plane link scope")
    section = "pages" if event["kind"] == "page" else "issues"
    link = f"{config.base_url}/{config.slug}/projects/{config.project_id}/{section}/{event['item']}/"
    if event["kind"] == "comment":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", event["id"]):
            raise ValueError("Invalid comment identity")
        link += f"#comment-{event['id']}"
    return link


ASSIGNMENT_LABELS = frozenset(("신규 업무","신규·배정","신규 배정","담당자 변경","담당자 해제","재배정"))


def valid_identifier(value):
    return isinstance(value, str) and bool(re.fullmatch("[A-Za-z0-9_-]{1,40}",value))


def assignment_embed(profile, event, users, label, item=None, extra=()):
    if label not in ASSIGNMENT_LABELS:
        raise ValueError("Unknown assignment event")
    event = dict(event, assignment_label=label)
    msg = (embed(profile,event,users) if item is None else
           detail_embed(profile,event,users,item,{},extra=extra))
    card = msg["embeds"][0]
    card["color"] = EVENT_COLORS[label]
    if item is None or not item.get("name") or "description" in card:
        card["title"] = card["title"].split(" | ", 1)[0] + " | " + label
    card["fields"][0]["value"] = label
    return msg
