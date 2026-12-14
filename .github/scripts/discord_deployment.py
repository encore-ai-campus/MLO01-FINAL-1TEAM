"""Read trusted Actions metadata. No deployment, review or repository mutation."""
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

REPO = "encore-ai-campus/MLO01-FINAL-1TEAM"
WEB = f"https://github.com/{REPO}/actions/runs"
API = f"https://api.github.com/repos/{REPO}"
ENVIRONMENT = "teamdev-db-v22-execution"
OBSERVER = ".github/workflows/discord-deployment.yml"
KST = ZoneInfo("Asia/Seoul")


@dataclass(frozen=True)
class Config:
    branch: str
    triggers: tuple
    jobs: tuple
    scope: str
    protected: bool = False


SOURCES = {
    "release-approval.yml": Config("dev", ("workflow_dispatch",), ("authorize",),
                                   "DB01 실행 승인서 발행", True),
    "release-receipts.yml": Config("dev", ("workflow_dispatch", "push"), ("issue",),
                                   "DB01 결과 영수증 서명", True),
    "release.yml": Config("dev", ("workflow_dispatch",), ("publish",), "DB01 매니페스트 발행"),
    "database-cd.yml": Config("dev", ("push",), ("Verify development migration release",
                              "Revalidate the previously merged v2.2 and v2.3 batch"), "DB01 배포 검증"),
    "monitoring-cd.yml": Config("main", ("workflow_dispatch",), ("MON01 실제 배포",), "MON01 배포"),
}


def source(run):
    path = run["path"].split("@", 1)[0]
    config = SOURCES.get(path.removeprefix(".github/workflows/"))
    if (not config or not path.startswith(".github/workflows/")
            or run["head_branch"] != config.branch or run["event"] not in config.triggers
            or (run.get("head_repository") or {}).get("full_name") != REPO
            or run["repository"]["full_name"] != REPO):
        return None
    # The protected DB workflows permit attempt 1 only. Review history is run-wide.
    if config.protected and run["run_attempt"] != 1:
        return None
    return config


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read(request):
    with build_opener(NoRedirect).open(request, timeout=12) as response:
        return json.load(response)


def github(path):
    request = Request(API + path, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    for attempt in range(3):
        try:
            return read(request)
        except HTTPError as error:
            if error.code < 500 or attempt == 2:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


def claim_name(run, phase):
    return f"discord-deploy-{int(run['id'])}-{int(run['run_attempt'])}-{phase}"


def already_claimed(key):
    # Trust the producing workflow, never download or execute artifact content.
    result = github("/actions/artifacts?name=" + key + "&per_page=100")
    for artifact in result["artifacts"]:
        if artifact["name"] != key or artifact["expired"]:
            continue
        owner = github(f"/actions/runs/{int(artifact['workflow_run']['id'])}")
        if (owner["path"].split("@", 1)[0] == OBSERVER and owner["event"] == "workflow_run"
                and owner["head_branch"] == "main"):
            return True
    if result["total_count"] > len(result["artifacts"]):
        raise RuntimeError("Incomplete claim history")
    return False


def current_pending(run_id):
    return next((p for p in github(f"/actions/runs/{run_id}/pending_deployments")
                 if p["environment"]["name"] == ENVIRONMENT), None)


def wait_for_review(run_id):
    # Long human waits do not hold a runner. Stop as soon as the gate opens.
    deadline = time.monotonic() + 22 * 60
    while time.monotonic() < deadline:
        pending = current_pending(run_id)
        if pending:
            return pending
        if github(f"/actions/runs/{run_id}")["status"] == "completed":
            return None
        if github(f"/actions/runs/{run_id}/approvals"):
            return None
        time.sleep(15)
    raise RuntimeError("Preflight exceeded observation window")


def waiting_time(run):
    # Repeated waiting states and other deployments of the same SHA are common.
    query = urlencode({"sha": run["head_sha"], "environment": ENVIRONMENT, "per_page": 10})
    prefix = f"{WEB}/{run['id']}/job/"
    for deployment in github("/deployments?" + query):
        if deployment["ref"] != run["head_branch"] or deployment["environment"] != ENVIRONMENT:
            continue
        statuses = github(f"/deployments/{int(deployment['id'])}/statuses?per_page=100")
        times = [s["created_at"] for s in statuses if s["state"] == "waiting"
                 and (s.get("log_url") or "").startswith(prefix) and s.get("created_at")]
        if times:
            return min(times)
    return None


def decision(run_id):
    reviews = github(f"/actions/runs/{run_id}/approvals")
    matches = [r for r in reviews if r["state"].lower() in ("approved", "rejected")
               and any(e["name"] == ENVIRONMENT for e in r["environments"])]
    if len(matches) > 1:
        raise RuntimeError("Ambiguous deployment reviews")
    if not matches:
        return None
    review = matches[0]
    return {"user": {"login": review["user"]["login"]}, "state": review["state"].lower(),
            "comment": review.get("comment"), "submitted_at": review.get("submitted_at")}


def reviewers(pending):
    return [r["reviewer"]["login"] for r in pending.get("reviewers", []) if r["type"] == "User"]


def events(run, config, phase):
    run_id = int(run["id"])
    if phase == "requested":
        if not config.protected:
            return []
        pending = wait_for_review(run_id)
        if not pending:
            return []
        try:
            timestamp = waiting_time(run)
        except (OSError, ValueError, KeyError):
            timestamp = None
        return [dict(kind="pending", timestamp=timestamp, reviewers=reviewers(pending))]

    if phase != "completed" or run["status"] != "completed":
        return []
    jobs = github(f"/actions/runs/{run_id}/attempts/{int(run['run_attempt'])}/jobs?per_page=100")["jobs"]
    selected = [j for j in jobs if j["name"] in config.jobs and j["conclusion"] != "skipped"]
    review = None
    notifications = []
    if config.protected:
        for attempt in range(3):
            review = decision(run_id)
            if review or not selected:
                break
            if attempt < 2:
                time.sleep(3)
        if review:
            kind = review["state"].lower()
            notifications.append(dict(kind=kind, review=review, timestamp=review.get("submitted_at")))
            if kind == "rejected":
                return notifications  # A denied gate is not a failed deployment.
    result = run["conclusion"]
    if config.protected and selected and result == "success" and not review:
        raise RuntimeError("Missing decision on a successful protected job")
    if result in ("failure", "timed_out") or (result == "success" and selected):
        if result == "success" and not all(j["conclusion"] == "success" for j in selected):
            raise RuntimeError("Inconsistent job results")
        finished = [j["completed_at"] for j in (selected or jobs)
                    if j.get("completed_at") and j["conclusion"] in ("success", "failure", "timed_out")]
        notifications.append(dict(kind="success" if result == "success" else "failure",
                                  review=review, timestamp=max(finished, default=None),
                                  preflight=not selected))
    return notifications


def when(timestamp, detected):
    try:
        instant = datetime.fromisoformat(timestamp)
        if instant.tzinfo:
            return "발생 일시", instant.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    except (TypeError, ValueError, OverflowError):
        pass
    return "감지 시각", detected


def payload(run, config, event, users):
    kind = event["kind"]
    title, color = {
        "pending": ("배포 승인 요청", 3447003),
        "approved": ("배포 승인 완료", 3066993),
        "rejected": ("배포 승인 거부", 15158332),
        "success": ("배포 성공", 3066993),
        "failure": ("배포 실패", 15158332),
    }[kind]
    if kind in ("success", "failure"):
        if event.get("preflight"):
            title = "배포 사전 검사 실패"
        elif config.scope != "MON01 배포":
            title = config.scope + (" 성공" if kind == "success" else " 실패")

    def display(login):
        name = users.get(login.lower(), {}).get("name")
        return f"{name} ({login})" if name else login

    review = event.get("review") or {}
    reviewer = (review.get("user") or {}).get("login")
    reviewers = event.get("reviewers", [])
    targets = []
    if kind == "pending":
        targets = reviewers
    elif kind == "approved" and (reviewer or "").lower() == "rlaskaehd":
        targets = ["gururr-lab"]

    ids = []
    for login in targets:
        discord_id = users.get(login.lower(), {}).get("discord_id")
        if isinstance(discord_id, str) and re.fullmatch(r"[0-9]{17,20}", discord_id):
            if discord_id not in ids:
                ids.append(discord_id)
    if targets and len(ids) != len(set(targets)):
        raise RuntimeError("Missing Discord mapping for required mention")

    def field(name, value, inline=True):
        return {"name": name, "value": value[:1000], "inline": inline}

    url = f"{WEB}/{run['id']}"
    comment = (review.get("comment") or "").strip() or "별도의 승인 코멘트가 없습니다."
    fields = [
        field("이벤트", title),
        field(*when(event.get("timestamp"), event["detected"])),
        field("Environment", ENVIRONMENT if config.protected else "사용하지 않음"),
        field("검토자" if kind == "rejected" else "승인자",
              display(reviewer) if reviewer else ("승인 대기 중" if kind == "pending" else "해당 없음")),
        field("알림 대상", ", ".join(display(t) for t in targets) or "채널"),
        field("브랜치", run["head_branch"]),
        field("워크플로", run["name"]),
        field("실행 번호", f"#{run['run_number']} · 시도 {run['run_attempt']}"),
        field("Actions", f"[실행 보기]({url})"),
        field("승인 코멘트", comment if len(comment) <= 1000 else comment[:970] + "\n… (Actions에서 확인)", False),
    ]
    return {
        "content": " ".join([*(f"<@{uid}>" for uid in ids), title if title.startswith(config.scope)
                             else f"{title} · {config.scope}"]),
        "allowed_mentions": {"parse": [], "users": ids},
        "embeds": [{
            "title": f"#{run['run_number']} | {run['name']}"[:256],
            "url": url, "color": color, "fields": fields,
            "footer": {"text": "TEAM1 GitHub Notifications"},
        }],
    }


def post(message):
    hook = urlsplit(os.environ["DISCORD_WEBHOOK_URL"])
    if (hook.scheme != "https" or hook.netloc not in {"discord.com", "discordapp.com"}
            or not re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9._-]+/?", hook.path)):
        raise RuntimeError("Invalid Discord webhook")
    query = [(k, v) for k, v in parse_qsl(hook.query) if k.lower() != "wait"]
    query.append(("wait", "true"))
    request = Request(hook._replace(query=urlencode(query), fragment="").geturl(),
                      data=json.dumps(message).encode(), headers={
                          "Content-Type": "application/json", "User-Agent": "TEAM1-GitHub-Notifications/1.0"})
    # A timeout can follow successful delivery. Never retry a POST automatically.
    response = read(request)
    message_id = response.get("id")
    if not isinstance(message_id, str) or not re.fullmatch(r"[0-9]{17,20}", message_id):
        raise RuntimeError("Delivery unconfirmed")
    expected = set(message["allowed_mentions"]["users"])
    confirmed = {user["id"] for user in response.get("mentions", [])}
    if expected != confirmed:
        raise RuntimeError("Mention mismatch")
    return message_id, len(confirmed)


def inspect(run, config, phase, temp):
    key = claim_name(run, phase)
    if already_claimed(key):
        print("SKIPPED duplicate", key)
        return
    batch = events(run, config, phase)
    if not batch:
        print("SKIPPED no applicable event", key)
        return
    detected = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    for item in batch:
        item["detected"] = detected
    # Only the key is uploaded. Review comments stay on the ephemeral runner.
    (temp / "discord-batch.json").write_text(json.dumps(batch), encoding="utf-8")
    (temp / "discord-claim.txt").write_text(key, encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("claim=" + key, file=output)


def send(run, config, temp):
    batch = json.loads((temp / "discord-batch.json").read_text(encoding="utf-8"))
    users = {k.lower(): v for k, v in json.loads(os.environ["DISCORD_USER_MAP"]).items()}
    failed = False
    for item in batch:
        context = f"run_id={run['id']} attempt={run['run_attempt']} event={item['kind']}"
        if item["kind"] == "pending":
            current = current_pending(int(run["id"]))
            if not current:
                print("SKIPPED resolved", context)
                continue
            item["reviewers"] = reviewers(current)
        try:
            message_id, count = post(payload(run, config, item, users))
            print(f"SENT {context} discord_message_id={message_id} "
                  f"requested_mentions={count} confirmed_mentions={count}")
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            reason = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
            print(f"FAILED {context} {reason}")
            failed = True
    if failed:
        raise RuntimeError("Notification delivery failed")


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    run = event["workflow_run"]
    config = source(run)
    if (not config or os.environ["GITHUB_REPOSITORY"] != REPO
            or os.environ["GITHUB_EVENT_NAME"] != "workflow_run"
            or event["action"] not in ("requested", "completed")):
        print("SKIPPED unrelated source")
        return
    temp = Path(os.environ["RUNNER_TEMP"])
    if sys.argv[1] == "inspect":
        inspect(run, config, event["action"], temp)
    elif sys.argv[1] == "send":
        send(run, config, temp)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # URLs and review content must not appear in Actions errors.
        print("Notification observer failed:", type(error).__name__)
        sys.exit(1)
