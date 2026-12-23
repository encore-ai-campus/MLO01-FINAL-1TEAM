"""Read trusted Actions metadata. No deployment, review or repository mutation."""
import json
import math
import os
import re
import socket
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

# The observer runs with -I. Import helpers only from the pinned trusted checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from discord_cards import Card, GREEN, RED, YELLOW, duration, names, public_source
finally:
    sys.path.pop(0)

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


# This cache lives only in one process and is never used for Discord POSTs.
_ETAGS = {}


def read(request):
    if request.get_method() == "POST":
        with build_opener(NoRedirect).open(request, timeout=12) as response:
            return json.load(response)
    url = request.full_url
    if url in _ETAGS:
        request.add_header("If-None-Match", _ETAGS[url][0])
    try:
        with build_opener(NoRedirect).open(request, timeout=5) as response:
            # Leave headroom for the release jobs sharing this repository token budget.
            if int(response.headers.get("X-RateLimit-Remaining", 1000)) < 150:
                raise RuntimeError("Low shared API budget")
            data = json.load(response)
            tag = response.headers.get("ETag")
            if tag:
                _ETAGS[url] = (tag, data)
            else:
                _ETAGS.pop(url, None)
            return data
    except HTTPError as error:
        if error.code == 304 and url in _ETAGS:
            error.close()
            return _ETAGS[url][1]
        raise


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


@dataclass(frozen=True)
class Delivery:
    state: str
    key: str
    ready: bool = False


def reservation(key):
    page = github("/actions/artifacts?name=" + key + "&per_page=100")
    if page["total_count"] > len(page["artifacts"]):
        raise RuntimeError("Incomplete delivery history")
    matches = []
    for marker in page["artifacts"]:
        if marker["name"] != key or marker["expired"]:
            continue
        owner = github(f"/actions/runs/{int(marker['workflow_run']['id'])}")
        if (owner["path"].split("@", 1)[0] == OBSERVER
                and owner["event"] in ("workflow_run", "schedule")
                and owner["head_branch"] == "main"):
            matches.append((marker, owner))
    if len(matches) != 1:
        return Delivery("UNKNOWN" if matches else "PENDING", key, not matches)

    marker, owner = matches[0]
    # A receipt must belong to this exact reservation in the same trusted run.
    # Never download artifact data or trust a receipt from another workflow.
    run_id = int(marker["workflow_run"]["id"])
    prefix = f"discord-receipt-{int(marker['id'])}-"
    page = github(f"/actions/runs/{run_id}/artifacts?per_page=100")
    receipts = [item["name"][len(prefix):] for item in page["artifacts"]
                if not item["expired"] and item["name"].startswith(prefix)]
    if page["total_count"] > len(page["artifacts"]) or len(receipts) > 1:
        return Delivery("UNKNOWN", key)
    if not receipts:
        # A crash after POST is indistinguishable from a crash just before POST.
        state = "PENDING" if owner.get("status") == "in_progress" else "UNKNOWN"
        return Delivery(state, key)
    if receipts[0] in ("SENT", "RESOLVED"):
        return Delivery(receipts[0], key)
    match = re.fullmatch(r"FAILED-([0-9]+)", receipts[0])
    if match:
        return Delivery("FAILED", key, time.time() >= int(match[1]))
    return Delivery("UNKNOWN", key)


def delivery(key):
    # A failed receipt, never the absence of a receipt, authorizes another POST.
    for attempt in range(1, 4):
        entry = reservation(key if attempt == 1 else f"{key}-retry{attempt}")
        if entry.state != "FAILED" or not entry.ready:
            return entry
    return Delivery("FAILED", entry.key)  # Three confirmed failures: operator review.


def current_pending(run_id):
    return next((p for p in github(f"/actions/runs/{run_id}/pending_deployments")
                 if p["environment"]["name"] == ENVIRONMENT), None)


def wait_for_review(run_id, deadline=None):
    deadline = deadline or time.monotonic() + WATCH_SECONDS
    next_status = 0
    while time.monotonic() < deadline:
        pending = current_pending(run_id)
        if pending:
            return pending
        if decision(run_id):
            return None
        if time.monotonic() >= next_status:
            if github(f"/actions/runs/{run_id}")["status"] == "completed":
                return None
            next_status = time.monotonic() + 60
        time.sleep(POLL_SECONDS)
    print("HANDOFF preflight not yet ready", run_id)
    return None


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


# The approval log has no attempt number. Only attempt 1 can reach the DB gate.
POLL_SECONDS = 15
WATCH_SECONDS = 5 * 60 * 60


def final_review(run_id):
    # A completion event can arrive slightly ahead of the review history.
    for pause in (0, 3, 6, 9):
        if pause:
            time.sleep(pause)
        review = decision(run_id)
        if review:
            return review
    return None


def watch_decision(run, deadline=None):
    run_id = int(run["id"])
    if run["status"] == "completed":
        return final_review(run_id)
    deadline = deadline or time.monotonic() + WATCH_SECONDS
    next_status = 0
    failures = 0
    while True:
        started = time.monotonic()
        try:
            review = decision(run_id)
            if review:
                return review
            if started >= next_status:
                current = github(f"/actions/runs/{run_id}")
                if current["status"] == "completed" or current["run_attempt"] != run["run_attempt"]:
                    return final_review(run_id)
                next_status = started + 60
            failures = 0
        except HTTPError as error:
            if error.code < 500 and error.code not in (408, 429):
                raise
            failures += 1
            print("Review API temporarily unavailable", error.code)
        except (URLError, TimeoutError, ConnectionError):
            failures += 1
            print("Review API temporarily unavailable")
        if failures >= 3:
            raise RuntimeError("Release the observer lock for recovery")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("HANDOFF waiting for scheduled observer", run_id)
            return None
        time.sleep(min(remaining, max(1, started + POLL_SECONDS - time.monotonic())))


def recovery_get(path):
    # A missing attempt must not suppress independent results in this scan.
    try:
        return github(path)
    except HTTPError as error:
        if error.code != 404 and error.code < 500:
            raise  # Preserve permissions and rate-limit safeguards.
    except (URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
        pass
    print("::warning::Deferred recovery for", path)
    return None


def recovery_runs(name, cfg):
    # Filtering by completed would hide previous attempts during a re-run.
    # Creation order is not completion order. Old runs can be re-run today.
    url = f"/actions/workflows/{name}/runs?branch={cfg.branch}&per_page=100"
    seen = set()
    for page in range(1, 11):
        data = recovery_get(f"{url}&page={page}")
        if data is None:
            return
        rows = data["workflow_runs"]
        for latest in rows:
            if latest["id"] not in seen:
                seen.add(latest["id"])
                yield latest
        if len(rows) < 100 or page * 100 >= data.get("total_count", 1001):
            return
    print("::warning::Workflow run search limit reached", name)


def completed_attempt(run_id, number):
    run = recovery_get(f"/actions/runs/{run_id}/attempts/{number}")
    if (not isinstance(run, dict) or run.get("id") != run_id
            or run.get("run_attempt") != number or run.get("status") != "completed"):
        return None
    try:
        if source(run):
            return run
    except (KeyError, TypeError, AttributeError):
        print("::warning::Incomplete attempt metadata", run_id, number)
    return None


def recovery_attempts(latest, cfg, cutoff):
    # Validate origin before following attempt URLs. Protected DB re-runs
    # cannot enter the gate, so only their first attempt is eligible.
    if (source(dict(latest, run_attempt=1)) != cfg
            or datetime.fromisoformat(latest["updated_at"]).timestamp() < cutoff):
        return
    number = int(latest["run_attempt"])
    if latest["status"] == "completed" and source(latest) == cfg:
        yield latest
    if number <= 1:
        return
    previous = (1,) if cfg.protected else range(number - 1, 0, -1)
    for attempt in previous:
        run = completed_attempt(int(latest["id"]), attempt)
        if not run or source(run) != cfg:
            continue
        try:
            updated = datetime.fromisoformat(run["updated_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if not updated.tzinfo:
            continue
        if updated.timestamp() < cutoff:
            break  # All earlier attempts finished before this one.
        yield run


def recent_unclaimed():
    # Discover both queues. Delivery jobs re-read metadata under their own lock.
    installed = github("/actions/workflows/discord-deployment.yml")["created_at"]
    cutoff = max(datetime.fromisoformat(installed).timestamp(), time.time() - 3600)
    reviews, results = set(), set()
    for name, cfg in SOURCES.items():
        for latest in recovery_runs(name, cfg):
            for run in recovery_attempts(latest, cfg, cutoff):
                run_id = int(run["id"])
                review = decision(run_id) if cfg.protected else None
                if review and delivery(claim_name(run, "decision")).ready:
                    reviews.add(run_id)
                if run["conclusion"] not in ("success", "failure", "timed_out"):
                    continue
                if review and review["state"] == "rejected":
                    continue
                if not delivery(claim_name(run, "completed")).ready:
                    continue
                if outcome(run, cfg, review, recovering=True):
                    results.add((run_id, int(run["run_attempt"])))
    return reviews, [{"id": rid, "attempt": attempt} for rid, attempt in sorted(results)]


def recovery_ids():
    # No idle runner between checks. An overlapping successor waits on the
    # same per-run lock during the last half hour of a five-hour watch.
    candidates = set()
    for status in ("waiting", "in_progress"):
        page = 1
        while True:
            rows = github(f"/actions/runs?branch=dev&status={status}&per_page=100&page={page}")["workflow_runs"]
            for run in rows:
                cfg = source(run)
                if cfg and cfg.protected:
                    candidates.add(int(run["id"]))
            if len(rows) < 100:
                break
            page += 1
    if not candidates:
        return []
    # This check only saves runner time. Claims and job concurrency provide
    # deduplication even if an active job is absent from this listing.
    path = "/actions/workflows/discord-deployment.yml/runs?status=in_progress&per_page=100"
    active = github(path)["workflow_runs"]
    for observer in active:
        if str(observer["id"]) == os.environ["GITHUB_RUN_ID"]:
            continue
        for job in github(f"/actions/runs/{int(observer['id'])}/jobs?per_page=100")["jobs"]:
            match = re.fullmatch(r"observe-([0-9]+)", job["name"])
            if match and job["status"] == "in_progress" and job.get("started_at"):
                age = time.time() - datetime.fromisoformat(job["started_at"]).timestamp()
                if age < WATCH_SECONDS - 1800:
                    candidates.discard(int(match[1]))
    return sorted(candidates)


def events(run, config, phase, deadline=None):
    run_id = int(run["id"])
    if phase == "requested":
        if not config.protected:
            return []
        pending = wait_for_review(run_id, deadline)
        if not pending:
            return []
        try:
            timestamp = waiting_time(run)
        except (OSError, ValueError, KeyError):
            timestamp = None
        return [dict(kind="pending", timestamp=timestamp, reviewers=reviewers(pending))]

    if phase == "decision":
        review = watch_decision(run, deadline) if config.protected else None
        if not review:
            return []
        return [dict(kind=review["state"], review=review, timestamp=review.get("submitted_at"))]

    if phase != "completed" or run["status"] != "completed":
        return []
    review = final_review(run_id) if config.protected else None
    return outcome(run, config, review)


def outcome(run, config, review, *, recovering=False):
    run_id = int(run["id"])
    lookup = recovery_get if recovering else github
    page = lookup(f"/actions/runs/{run_id}/attempts/{int(run['run_attempt'])}/jobs?per_page=100")
    if page is None:
        return []  # No reliable job evidence for this attempt. Try the next scan.
    jobs = page["jobs"]
    selected = [j for j in jobs if j["name"] in config.jobs and j["conclusion"] != "skipped"]
    if review and review["state"] == "rejected":
        return []  # A denied gate is not a failed deployment.
    result = run["conclusion"]
    if config.protected and not review:
        # A rejected gate may look like a failed/skipped job before /approvals
        # catches up. Only an independently failed preflight is conclusive.
        preflight_failed = any(j["name"] == "preflight" and j["conclusion"] in ("failure", "timed_out")
                               for j in jobs)
        if selected or not preflight_failed or result not in ("failure", "timed_out"):
            print("DEFERRED no verified gate outcome", run_id)
            return []
    if result in ("failure", "timed_out") or (result == "success" and selected):
        if result == "success" and not all(j["conclusion"] == "success" for j in selected):
            raise RuntimeError("Inconsistent job results")
        finished = [j["completed_at"] for j in (selected or jobs)
                    if j.get("completed_at") and j["conclusion"] in ("success", "failure", "timed_out")]
        return [dict(kind="success" if result == "success" else "failure",
                     review=review, timestamp=max(finished, default=None), preflight=not selected,
                     failed_job=next((j["name"] for j in jobs
                                      if j["conclusion"] in ("failure", "timed_out")), ""))]
    return []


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
        "pending": ("배포 승인 요청", YELLOW),
        "approved": ("배포 승인 완료", GREEN),
        "rejected": ("배포 승인 거부", RED),
        "success": ("실제 서버 배포 성공", GREEN),
        "failure": ("실제 서버 배포 실패", RED),
    }[kind]
    if kind in ("success", "failure"):
        if event.get("preflight"):
            title = "배포 사전 검사 실패"
        elif config.scope != "MON01 배포":
            title = config.scope + (" 성공" if kind == "success" else " 실패")

    review = event.get("review") or {}
    reviewer = (review.get("user") or {}).get("login")
    reviewers = event.get("reviewers", [])
    targets = []
    if kind == "pending":
        targets = reviewers
    elif os.environ.get("DISCORD_CHANNEL_ROUTING") == "enabled":
        manager = (os.environ.get("PR_MANAGER") or "gururr-lab").lower()
        requester = run.get("requester", "").lower()
        targets = [manager]
        if requester and requester != manager:
            if requester in users:
                targets.insert(0, requester)
            else:
                print("::warning::Requester has no Discord mapping")
    elif kind == "approved" and (reviewer or "").lower() == "rlaskaehd":
        targets = ["gururr-lab"]

    ids = []
    for login in targets:
        discord_id = users.get(login.lower(), {}).get("discord_id")
        if isinstance(discord_id, str) and re.fullmatch(r"[0-9]{17,20}", discord_id):
            if discord_id not in ids:
                ids.append(discord_id)
    if targets and len(ids) != len(set(targets)):
        if os.environ.get("DISCORD_CHANNEL_ROUTING") != "enabled":
            raise RuntimeError("Missing Discord mapping for required mention")
        print("::warning::Incomplete Discord mapping. Only mapped users can be mentioned.")

    requester = run.get("requester", "")
    fields = (("서비스 · 서버", "모니터링 · MON01" if config.scope == "MON01 배포" else config.scope),
              ("요청자", names([requester], users)),
              ("검토자" if kind == "rejected" else "승인자", names([reviewer], users)),
              ("알림 대상", names(targets, users)), ("상태", title),
              ("Environment", ENVIRONMENT if config.protected else ""),
              ("브랜치", run["head_branch"]), ("실행 시도", str(run["run_attempt"])),
              ("커밋", run.get("head_sha")), ("릴리스 버전", run.get("release_version")),
              ("실행 시간", duration(run.get("run_started_at"), event.get("timestamp"))
               if kind in ("failure", "success") else ""),
              ("실패 단계", event.get("failed_job")))
    url = f"{WEB}/{run['id']}/attempts/{run['run_attempt']}"
    return Card(REPO, public_source(run.get("repository", {})), f"Actions #{run['run_number']}",
                run["name"], url, title, color, when(event.get("timestamp"), event["detected"]),
                fields, review.get("comment") or "", tuple(ids), body_name="승인 코멘트")


def discord_request(message):
    hook = urlsplit(os.environ["DISCORD_WEBHOOK_URL"])
    if (hook.scheme != "https" or hook.netloc not in {"discord.com", "discordapp.com"}
            or not re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9._-]+/?", hook.path)):
        raise RuntimeError("Invalid Discord webhook")
    query = [(k, v) for k, v in parse_qsl(hook.query) if k.lower() != "wait"]
    query.append(("wait", "true"))
    request = Request(hook._replace(query=urlencode(query), fragment="").geturl(),
                      data=json.dumps(message).encode(), headers={
                          "Content-Type": "application/json", "User-Agent": "TEAM1-GitHub-Notifications/1.0"})
    return request


def post(message, request=None):
    request = request or discord_request(message)
    # A timeout can follow successful delivery. Never retry a POST automatically.
    response = read(request)
    message_id = response.get("id")
    if not isinstance(message_id, str) or not re.fullmatch(r"[0-9]{17,20}", message_id):
        raise RuntimeError("Delivery unconfirmed")
    expected = set(message["allowed_mentions"]["users"])
    confirmed = {user["id"] for user in response.get("mentions", [])}
    if expected != confirmed:
        raise MentionMismatch("Mention mismatch")
    return message_id, len(confirmed)


def inspect(run, config, phase, temp):
    entry = delivery(claim_name(run, phase))
    if not entry.ready:
        print("SKIPPED", entry.state, entry.key)
        return
    key = entry.key
    # Steps run on the same hosted VM. Preflight and review share a budget.
    clock = temp / "discord-watch-deadline"
    if not clock.exists():
        clock.write_text(str(time.monotonic() + WATCH_SECONDS), encoding="ascii")
    batch = events(run, config, phase, float(clock.read_text(encoding="ascii")))
    if not batch:
        print("SKIPPED no applicable event", key)
        return
    detected = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    for item in batch:
        item["detected"] = detected
        item["noticed"] = time.monotonic()
    print("PENDING", key)
    # Only non-sensitive delivery metadata is uploaded.
    (temp / "discord-batch.json").write_text(json.dumps(batch), encoding="utf-8")
    (temp / "discord-claim.txt").write_text(key, encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("claim=" + key, file=output)


class MentionMismatch(RuntimeError):
    """A message was created. Do not send another to fix mentions."""


def receipt(temp, key, state, retry_at=0):
    # No payload, credentials, comments or webhook URL in the artifact.
    suffix = f"FAILED-{retry_at}" if state == "FAILED" else state
    (temp / "discord-receipt.txt").write_text(f"{key} {suffix}", encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("receipt=" + suffix, file=output)


def send(run, config, temp):
    key = (temp / "discord-claim.txt").read_text(encoding="utf-8")
    context = f"run_id={run['id']} attempt={run['run_attempt']} key={key}"
    state, retry_at = "FAILED", 0  # Preparation errors precede any Discord POST.
    try:
        item, = json.loads((temp / "discord-batch.json").read_text(encoding="utf-8"))
        context += f" event={item['kind']}"
        users = {k.lower(): v for k, v in json.loads(os.environ["DISCORD_USER_MAP"]).items()}
        if item["kind"] == "pending":
            current = current_pending(int(run["id"]))
            if not current:
                receipt(temp, key, "RESOLVED")
                print("SKIPPED resolved", context)
                return
            item["reviewers"] = reviewers(current)
        message = payload(run, config, item, users)
        if os.environ.get("DISCORD_CHANNEL_ROUTING") == "enabled":
            # Isolated Python (-I) only loads the router from the trusted checkout.
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            try:
                from discord_channels import dispatch
            finally:
                sys.path.pop(0)
            state = "UNKNOWN"
            result = dispatch(message, users, context)
            state, retry_at = result.state, result.retry_at
            if state != "SENT":
                raise RuntimeError("Check the public and recipient delivery logs")
            receipt(temp, key, "SENT")
            elapsed = round((time.monotonic() - item["noticed"]) * 1000)
            print(f"ROUTED {context} detection_to_ack_ms={elapsed}")
            return
        message = message.render(None)
        request = discord_request(message)
        state = "UNKNOWN"
        try:
            message_id, count = post(message, request)
        except HTTPError as error:
            # Only explicit rejections prove Discord did not create a message.
            if error.code in (400, 401, 403, 404, 405, 413, 415, 422, 429):
                state = "FAILED"
                if error.code == 429:
                    retry_at = math.ceil(time.time() + 900)
                    try:
                        delay = float((error.headers or {}).get("Retry-After", 900))
                        if math.isfinite(delay) and delay > 0:
                            retry_at = math.ceil(time.time() + max(1, delay))
                    except (ValueError, TypeError, OverflowError):
                        pass  # Malformed response: wait at least one scan interval.
            raise
        except URLError as error:
            if isinstance(error.reason, (ConnectionRefusedError, socket.gaierror)):
                state = "FAILED"
            raise
        except MentionMismatch:
            state = "SENT"
            raise
    except Exception as error:
        receipt(temp, key, state, retry_at)
        reason = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
        print(f"{state} {context} {reason}")
        raise RuntimeError("Discord delivery requires review") from None
    receipt(temp, key, "SENT")
    elapsed = round((time.monotonic() - item["noticed"]) * 1000)
    print(f"SENT {context} discord_message_id={message_id} "
          f"requested_mentions={count} confirmed_mentions={count} detection_to_ack_ms={elapsed}")


def review_attempt(run):
    # The approvals API has no attempt number. A later attempt can only
    # recover the original decision, never acquire a review of its own.
    if run["run_attempt"] > 1:
        cfg = source(dict(run, run_attempt=1))
        if cfg and cfg.protected:
            first = completed_attempt(int(run["id"]), 1)
            return first if first and source(first) == cfg else None
    return run


def resolve(event, phase):
    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
        run_id = int(os.environ["SOURCE_ID"])
        if phase == "completed":
            attempt = int(os.environ["SOURCE_ATTEMPT"])
            return completed_attempt(run_id, attempt)
        else:
            run = github(f"/actions/runs/{run_id}")
            if run["id"] != run_id:
                return None
            if phase == "decision":
                run = review_attempt(run)
            config = source(run) if run else None
            if not config or not config.protected:
                return None
    else:
        run = event["workflow_run"]
        if phase == "decision":
            run = review_attempt(run)
        config = source(run) if run else None
        if not config or event["action"] not in ("requested", "in_progress", "completed"):
            return None
        if phase == "completed" and event["action"] != "completed":
            return None
        if phase == "requested" and event["action"] == "completed":
            return None
    if phase == "requested" and run["status"] == "completed":
        return None
    return run


def main():
    trigger = os.environ["GITHUB_EVENT_NAME"]
    if os.environ["GITHUB_REPOSITORY"] != REPO or trigger not in ("workflow_run", "schedule"):
        return
    command = sys.argv[1]
    if command == "scan" and trigger == "schedule":
        reviews, results = recent_unclaimed()
        ids = sorted(set(recovery_ids()).union(reviews))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print("ids=" + json.dumps(ids), file=output)
            print("results=" + json.dumps(results), file=output)
        return

    temp = Path(os.environ["RUNNER_TEMP"])
    phase = sys.argv[2]
    if phase not in ("requested", "decision", "completed"):
        raise ValueError("Unknown phase")
    snapshot = temp / f"discord-{phase}.json"
    if command == "inspect":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        run = resolve(event, phase)
        if not run:
            return
        metadata = {k: run[k] for k in ("id", "run_attempt", "run_number", "head_branch",
                                          "name", "event", "path")}
        actor = run.get("triggering_actor") or run.get("actor") or {}
        metadata["requester"] = actor.get("login") or (run.get("actor") or {}).get("login") or ""
        for key in ("head_sha", "run_started_at"):
            metadata[key] = run.get(key)
        version = (run.get("inputs") or {}).get("release_version") or (run.get("inputs") or {}).get("version")
        if isinstance(version, str) and re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-+][.\w-]+)?", version):
            metadata["release_version"] = version
        for repo in ("repository", "head_repository"):
            metadata[repo] = {k: run[repo].get(k) for k in ("full_name", "visibility", "private")}
        snapshot.write_text(json.dumps(metadata), encoding="utf-8")
        inspect(run, source(run), phase, temp)
    elif command == "send":
        run = json.loads(snapshot.read_text(encoding="utf-8"))
        send(run, source(run), temp)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # URLs and review content must not appear in Actions errors.
        print("Notification observer failed:", type(error).__name__)
        sys.exit(1)
