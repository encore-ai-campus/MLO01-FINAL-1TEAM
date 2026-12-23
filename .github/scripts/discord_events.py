"""GitHub event selection. Only workflow payloads and fixed, read-only API paths are used."""
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
# -I excludes the working directory and PYTHONPATH.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from discord_cards import (Card, BLUE, GREEN, GREY, ORANGE, PURPLE, RED, YELLOW,
                           audience, clock, duration, login, names, public_source)
from discord_channels import dispatch, NoRedirect

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
MENTION = re.compile(r"(?<![\w@.-])@([A-Za-z0-9-]+)(?![\w/-])")
CI = {"app-ci.yml": "APP", "web-ci.yml": "WEB", "pipeline-ci.yml": "PIPE",
      "rag-ci.yml": "RAG", "database-ci.yml": "DB", "monitoring-ci.yml": "MON"}
PUBLISH = {"WEB": "Publish reviewed WEB image", "PIPE": "Publish reviewed PIPE image",
           "RAG": "Publish tested RAG image"}


def github(path):
    req = urllib.request.Request("https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + path,
                                 headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as response:
        return json.load(response)


def pages(path, key=None):
    for page in range(1, 21):
        result = github(f"{path}?per_page=100&page={page}")
        rows = result[key] if key else result
        yield from rows
        if len(rows) < 100:
            return
    raise ValueError("Pagination limit exceeded")


def comment_targets(comment, issue, sender, users, manager, number, is_pr):
    # Explicit member mentions take precedence, including the self-only case.
    # Quoted text, code and URLs do not constitute a new handoff.
    text = re.sub(r"~~~.*?(?:~~~|\Z)|```.*?(?:```|\Z)|`[^`\n]*`|^>[^\n]*|https?://\S+",
                  "", comment["body"] or "", flags=re.S | re.M)
    mentions = MENTION.findall(text)
    if mentions:
        return [name.lower() for name in mentions if name.lower() in users
                and name.lower() not in ("everyone", "here")]
    author = login(issue.get("user"))
    if sender == author:
        return [manager]
    if sender == manager or not is_pr:
        return [author]
    if any(login(r) == sender for r in issue.get("requested_reviewers", [])):
        return [author]
    return [author] if any(login(r.get("user")) == sender for r in pages(f"/pulls/{number}/reviews")) else []


def event_card(event, kind, users, manager):
    repo = event["repository"]
    if kind == "workflow_run":
        return result_card(event["workflow_run"], repo, users, manager)
    is_pr = kind not in ("issues", "issue_comment") or "pull_request" in event["issue"]
    obj = event.get("pull_request") or event.get("issue") or {}
    number = int(obj["number"])
    comment = event.get("comment") or {}
    action = event["action"]
    if kind in ("issue_comment", "pull_request_review_comment"):
        sender = login(comment.get("user"))
        if (action != "created" or comment["user"].get("type") != "User"
                or comment.get("author_association") not in TRUSTED or sender not in users):
            return
        if kind == "issue_comment" and is_pr:
            obj = github(f"/pulls/{number}")
    if is_pr and (obj["head"].get("repo") or {}).get("full_name") != repo["full_name"]:
        return
    base = obj.get("base", {}).get("ref")
    if kind == "pull_request_review_comment" and base not in ("main", "dev"):
        return
    if kind == "pull_request" and base != "dev":
        return
    subject = f"{'PR' if is_pr else 'Issue'} #{number}"
    context = subject + ", action=" + action
    actor = login(event.get("sender"))
    author = login(obj.get("user"))
    targets, message, stamp = [], "", None
    body, url = obj.get("body"), obj["html_url"]
    assignees = [login(a) for a in obj.get("assignees", [])]
    reviewers = [login(r) for r in obj.get("requested_reviewers", [])]
    reviewers += [t["slug"] for t in obj.get("requested_teams", [])]
    state = "병합" if obj.get("merged") or obj.get("merged_at") else (
        "종료" if obj.get("state") == "closed" else "Draft" if obj.get("draft") else "열림")
    exclude = ""
    if comment:
        actor = sender
        exclude = actor
        targets = comment_targets(comment, obj, actor, users, manager, number, is_pr)
        body, url, stamp = comment.get("body"), comment["html_url"], comment.get("created_at")
        label = "인라인 리뷰 댓글" if kind == "pull_request_review_comment" else (
            "PR 일반 댓글" if is_pr else "Issue 댓글")
        color = BLUE
        message = "PR에 새로운 댓글이 등록되었습니다." if is_pr else "Issue에 새로운 댓글이 등록되었습니다."
        context = f"{subject}, comment_id={int(comment['id'])}"
    elif kind == "pull_request_review" and action == "submitted":
        review = event["review"]
        actor = login(review.get("user")) or actor
        status = review["state"].lower()
        if status not in ("commented", "approved", "changes_requested"):
            return
        if base != "dev" and not (base == "main" and status == "approved"):
            return
        if status == "commented" and not (review.get("body") or "").strip():
            return  # An inline-only review is handled by the comment event.
        label, color, message = {
            "approved": ("리뷰 승인", GREEN, "PR 리뷰가 승인되었습니다."),
            "changes_requested": ("수정 요청", ORANGE, "PR 수정이 요청되었습니다."),
            "commented": ("리뷰 코멘트", BLUE, "PR 리뷰 코멘트가 등록되었습니다."),
        }[status]
        targets, exclude = [author], actor
        body = review.get("body") or "별도의 리뷰 내용이 없습니다."
        url, stamp = review.get("html_url") or url, review.get("submitted_at")
        context = f"{subject}, review_id={int(review['id'])}"
    elif action == "opened":
        label, color = ("신규 PR" if is_pr else "신규 Issue"), GREEN
        targets, stamp = [manager], obj.get("created_at")
        message = "새로운 PR이 등록되었습니다." if is_pr else "새로운 Issue가 등록되었습니다."
    elif action == "converted_to_draft":
        label, color, targets, state = "Draft 전환", ORANGE, [manager], "Draft"
    elif action == "ready_for_review":
        label, color, targets, state = "검토 준비 완료", YELLOW, [manager], "열림"
        message = "PR 검토가 필요합니다."
    elif action == "assigned":
        label, color = "담당자 배정", YELLOW
        targets = [login(event.get("assignee"))]
        assignees.extend(targets)
        message = "PR 담당자로 배정되었습니다." if is_pr else "Issue 담당자로 배정되었습니다."
    elif action == "review_requested":
        label, color, targets = "리뷰 요청", YELLOW, [login(event.get("requested_reviewer"))]
        reviewers.extend(targets)
        message = "PR 코드 리뷰가 요청되었습니다."
    elif action == "closed":
        targets = [author]
        if obj.get("merged"):
            label, color, stamp = "병합 완료", PURPLE, obj.get("merged_at")
            message = "PR이 정상적으로 병합되었습니다."
        else:
            label, color, stamp, state = ("PR 종료" if is_pr else "Issue 종료"), GREY, obj.get("closed_at"), "종료"
    else:
        return
    # GitHub automation and the operator can share an account. Keep explicit assignments
    # and manager handoffs even when the sender owns that role.
    fields = (("작성자", names([author], users)), ("이벤트 발생자", names([actor], users)),
              ("담당자", names(assignees, users)), ("리뷰 요청 대상", names(reviewers, users)),
              ("알림 대상", names([t for t in targets if t != exclude], users)), ("현재 상태", state),
              ("소스 브랜치", obj.get("head", {}).get("ref")), ("대상 브랜치", base))
    return Card(repo["full_name"], public_source(repo), subject, obj["title"], url, label, color,
                clock(stamp), fields, body, audience(targets, users, exclude), message,
                "댓글" if comment else "본문"), context


def result_card(run, repo, users, manager):
    path = run.get("path", "").split("@", 1)[0]
    service = CI.get(path.removeprefix(".github/workflows/"))
    if (not service or not path.startswith(".github/workflows/") or run.get("status") != "completed"
            or run.get("event") not in ("push", "pull_request", "workflow_dispatch", "merge_group")
            or (run.get("head_repository") or {}).get("full_name") != repo["full_name"]
            or run["repository"]["full_name"] != repo["full_name"]):
        return
    status = run.get("conclusion")
    if status not in ("success", "failure", "timed_out", "cancelled"):
        return
    number, attempt = int(run["id"]), int(run["run_attempt"])
    jobs = list(pages(f"/actions/runs/{number}/attempts/{attempt}/jobs", "jobs"))
    published = (run.get("head_branch") == "dev" and run["event"] in ("push", "workflow_dispatch")
                 and any(j.get("conclusion") == "success" and j["name"].split(" / ")[0] == PUBLISH.get(service)
                         for j in jobs))
    label, color = ("CI 성공", GREEN) if status == "success" else (
        ("CI 취소", GREY) if status == "cancelled" else ("CI 실패", RED))
    if published and status == "success":
        label = "이미지 발행 완료"
    failed = next((j["name"] for j in jobs if j.get("conclusion") in ("failure", "timed_out")), "")
    requester = login(run.get("triggering_actor")) or login(run.get("actor"))
    finished = max((j["completed_at"] for j in jobs if j.get("completed_at") and
                    j.get("conclusion") != "skipped"), default=None)
    pr = next(iter(run.get("pull_requests") or []), {})
    url = f"https://github.com/{repo['full_name']}/actions/runs/{number}/attempts/{attempt}"
    targets = [requester] if requester in users else [manager]
    fields = (("서비스", service), ("연결 PR", f"#{pr['number']}" if pr.get("number") else ""),
              ("실행 요청자", names([requester], users)),
              ("상태", label), ("이미지", "발행 완료" if published else ""),
              ("소스 브랜치", run.get("head_branch")), ("대상 브랜치", pr.get("base", {}).get("ref")),
              ("커밋", run.get("head_sha")), ("실행 시간", duration(run.get("run_started_at"), finished)),
              ("실패 단계", failed), ("실행 시도", str(attempt)))
    return Card(repo["full_name"], public_source(repo), f"Actions #{run['run_number']}", run["name"],
                url, label, color, clock(finished), fields, "", audience(targets, users)), f"run_id={number} attempt={attempt}"


def main():
    if os.getenv("GITHUB_RUN_ATTEMPT", "1") != "1":
        raise SystemExit("Automatic replay of routed notifications is disabled")
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        event = json.load(stream)
    if event["repository"]["full_name"] != os.environ["GITHUB_REPOSITORY"]:
        return
    users = {k.lower(): v for k, v in json.loads(os.environ["DISCORD_USER_MAP"]).items()}
    selected = event_card(event, os.environ["GITHUB_EVENT_NAME"], users,
                          (os.getenv("PR_MANAGER") or "gururr-lab").lower())
    if selected:
        card, context = selected
        result = dispatch(card, users, context)
        if result.state != "SENT":
            raise SystemExit("Discord delivery requires verification")
    else:
        print("SKIPPED filtered event")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit("Notification failed: " + type(exc).__name__) from None
