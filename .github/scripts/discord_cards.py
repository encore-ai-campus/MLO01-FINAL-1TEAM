"""GitHub card v1. Rendering has no network access. Never infer recipients from a card."""
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

SENDER = "GitHub Notification"
FOOTER = "업무톡 | GitHub Notifications"
ICON = "https://github.githubassets.com/favicons/favicon.png"
GREEN, BLUE, YELLOW, ORANGE, PURPLE, RED, GREY = (
    0x2ECC71, 0x3498DB, 0xF1C40F, 0xE67E22, 0x9B59B6, 0xE74C3C, 0x95A5A6)
# Reviewed (repository, Discord channel ID) pairs only. Fail closed until ACL review.
VERIFIED_ARCHIVES = frozenset()
KST = ZoneInfo("Asia/Seoul")


def clock(timestamp):
    try:
        instant = datetime.fromisoformat(timestamp)
        if instant.tzinfo:
            return "발생 일시", instant.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    except (TypeError, ValueError, OverflowError):
        pass
    return "알림 전송 시각", datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def duration(start, finish):
    try:
        seconds = int((datetime.fromisoformat(finish) - datetime.fromisoformat(start)).total_seconds())
        if seconds >= 0:
            return f"{seconds // 60}분 {seconds % 60}초"
    except (TypeError, ValueError, OverflowError):
        pass
    return ""


def units(value):
    return len(value.encode("utf-16-le")) // 2


def clip(value, limit):
    if units(value) <= limit:
        return value
    prefix = value.encode("utf-16-le")[:2 * (limit - 1)].decode("utf-16-le", "ignore")
    while prefix and (prefix.endswith(("\u200d", "\ufe0f")) or unicodedata.combining(prefix[-1])):
        prefix = prefix[:-1]
    return prefix.rstrip() + "…"


# Strip credentials before truncation. Do not echo user-provided link targets.
CREDENTIAL = re.compile(
    r"(?i)(?:authorization|bearer|password|passwd|secret|api[_-]?key|access[_-]?key|token|"
    r"cookie|private[_-]?key|webhook(?:_url)?)\b[\"']?\s*(?:[:=]|\s)\s*[^\n]*"
    r"|(?:gh[pousr]_|github_pat_|xox[baprs]-|sk-|AKIA|ASIA)[\w-]{8,}"
    r"|\b[\w-]{23,28}\.[\w-]{6}\.[\w-]{27,}|\beyJ[\w-]+\.[\w-]+\.[\w-]+")
# Mask assignments before Markdown escaping, UTF-16 clipping or field splitting.
# Without a delimiter, distinguish token-like values from prose such as "토큰 갱신".
KO_CREDENTIAL = re.compile(
    r"(?:비[\s_-]*밀[\s_-]*번[\s_-]*호|토[\s_-]*큰|인[\s_-]*증[\s_-]*키)"
    r"(?:[ \t]*값)?[\"'”’\x60*]*"
    r"(?:\s*[:=：＝|｜→-]\s*"
    # A quantity with a Korean counter or a short acronym modifying a Korean noun.
    r"|\s+(?!(?:[0-9]+|[A-Z]{2,4}[ \t]+)[가-힣])(?=[\"'\x60]*[a-zA-Z0-9_./+~-]))"
    r"[^\n]*"
)
PRIVATE = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----.*?(?:-----END [^-\n]*PRIVATE KEY-----|\Z)", re.S)
LINK = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]{1,15}://|www\.)[^\s<>]+")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b\u200c\u200e\u200f\ud800-\udfff\u202a-\u202e\u2066-\u2069]")


def safe(value):
    value = CONTROL.sub("", str(value or "").replace("\r\n", "\n").replace("\r", "\n"))
    value = PRIVATE.sub("[비공개]", value)
    value = LINK.sub("[링크]", value)
    value = KO_CREDENTIAL.sub("[비공개]", value)
    value = CREDENTIAL.sub("[비공개]", value)
    value = re.sub(r"([\\*~|\x60]|\b_\b|(?<!\w)_|_(?!\w)|^[>#])", r"\\\1", value, flags=re.M)
    value = re.sub(r"(?i)\b(?:discord\.gg/|discord(?:app)?\.com/(?:invite|api)/)\S+", "[링크]", value)
    value = re.sub(r"(?i)\]\s*\([^)\n]*\)", "] [링크]", value)
    return re.sub(r"<(?:@!?\d+|@&\d+|#\d+)>", "[멘션]", value).replace("@", "＠").strip()


def login(record):
    return ((record or {}).get("login") or "").lower()


def names(logins, users):
    out = []
    for key in dict.fromkeys(x.lower() for x in logins if x):
        label = users.get(key, {}).get("name")
        out.append(f"{label} ({key})" if label and label != key else key)
    return ", ".join(out)


def audience(targets, users, exclude=""):
    ids = []
    for target in targets:
        uid = users.get(target.lower(), {}).get("discord_id") if target else None
        if (isinstance(uid, str) and re.fullmatch(r"\d{17,20}", uid, re.ASCII)
                and uid not in ids and uid != users.get(exclude.lower(), {}).get("discord_id")):
            ids.append(uid)
    return tuple(ids)


def public_source(repository):
    return repository.get("visibility") == "public" and repository.get("private") is False


@dataclass(frozen=True)
class Card:
    repo: str
    public: bool
    subject: str
    title: str
    url: str
    event: str
    color: int
    when: tuple
    fields: tuple
    body: str
    targets: tuple
    message: str = ""
    body_name: str = "본문"

    def render(self, channel, mentions=()):
        personal = bool(mentions)
        detailed = self.public and (personal or (self.repo, channel) in VERIFIED_ARCHIVES)
        title = self.subject
        if detailed and self.title:
            title += " | " + safe(self.title).replace("\n", " ")
        head = self.subject if units(title) > 256 else title
        fields = []
        embed = {"author": {"name": "GitHub", "icon_url": ICON},
                 "title": head, "color": self.color, "fields": fields}
        link = ""
        if self.public and len(self.url) <= 950 and re.fullmatch(
                r"https://github\.com/" + re.escape(self.repo) +
                r"/(?:pull|issues|actions/runs)/[0-9]+(?:/attempts/[0-9]+)?(?:#(?:issuecomment-|pullrequestreview-|discussion_r|issue-)[0-9]+)?", self.url):
            embed["url"] = self.url
            link = f"[GitHub에서 원문 보기]({self.url})"

        def add(key, value, inline=True):
            if value:
                fields.append({"name": key, "value": value, "inline": inline})

        if detailed and head != title:
            embed["description"] = clip(safe(self.title).replace("\n", " "), 1024)

        add("이벤트", self.event)
        add(*self.when)
        if detailed:
            add("저장소", self.repo)
            for name, value in self.fields:
                if value:
                    add(name, clip(safe(value).replace("\n", " "), 128))
        # Discord counts UTF-16 units across all embed titles, fields and footers.
        used = units(head + embed["author"]["name"] + FOOTER + link + self.body_name) + 64
        used += units(embed.get("description", ""))
        used += sum(units(f["name"] + f["value"]) for f in fields)
        limit = min(3200 if personal else 200, max(0, 6000 - used))
        body = safe(self.body) if detailed else ""
        if body and limit:
            preview = clip(body, limit)
            if preview != body:
                link = link.replace("원문 보기", "전체 글 확인")
            # Preserve newlines and list items where possible, never split a surrogate.
            part = 1
            while preview:
                cut = len(preview.encode("utf-16-le")[:2048].decode("utf-16-le", "ignore"))
                if cut < len(preview):
                    boundary = preview.rfind("\n", cut // 2, cut)
                    if boundary >= 0:
                        cut = boundary + 1
                add(self.body_name if part == 1 else f"{self.body_name} · {part}", preview[:cut], False)
                preview = preview[cut:]
                part += 1
        add("원문", link, False)
        embed["footer"] = {"text": FOOTER}
        return {"username": SENDER, "avatar_url": ICON,
                "content": " ".join([*(f"<@{uid}>" for uid in mentions), self.message or self.event]),
                "allowed_mentions": {"parse": [], "users": list(mentions)}, "embeds": [embed]}
