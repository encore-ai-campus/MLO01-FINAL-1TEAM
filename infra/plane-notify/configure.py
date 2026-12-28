"""Interactive local provisioning. Run with the installed EnvironmentFile via agent01.sh."""
import getpass
import json
import os
import re
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.error import HTTPError

import relay


def rows(data):
    if isinstance(data, dict):
        data = data.get("results", data.get("data"))
    if not isinstance(data, list):
        raise ValueError("Invalid project response")
    return data


def clean(text):
    return "".join(c for c in str(text or "") if c.isprintable())[:80].strip()


def members(data):
    result = {}
    for row in rows(data):
        user = row.get("member") if isinstance(row.get("member"), dict) else row
        uid = relay.uuid(user.get("id"))
        name = clean(user.get("last_name")) + clean(user.get("first_name"))
        name = name or clean(user.get("display_name"))
        if uid and name and "@" not in name and relay.active_member(row, user):
            result[uid] = name
    if not result:
        raise ValueError("No members")
    return result


def env_text(values):
    lines = []
    for name, value in values.items():
        if isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("'", r"\u0027")
        if not re.fullmatch("[A-Z0-9_]+", name) or any(c in value for c in "'\n\r\0"):
            raise ValueError("Invalid setting")
        lines.append(f"{name}='{value}'\n")
    return "".join(lines)


SETTINGS = Path("/etc/plane-notify")


def saved_values(path):
    """Only parse the literal single-quoted format written by env_text. Never source a backup."""
    data = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([A-Z0-9_]+)='([^']*)'", line)
        if not match or match[1] in data:
            raise ValueError("Invalid recipients file")
        data[match[1]] = match[2]
    return data


def scoped(values, cfg, identifier):
    # Original deployments have no recorded project UUID. Check their project identifier.
    return (values.get("PLANE_IDENTIFIER") == identifier and bool(identifier)
            and values.get("PLANE_ROUTE_PROJECT", cfg.project_id) == cfg.project_id
            and values.get("PLANE_ROUTE_WORKSPACE", cfg.workspace_id) == cfg.workspace_id)


def stored_route(values, uid):
    entry = json.loads(values["PLANE_MEMBER_ROUTES"])[uid]
    var = entry["webhook_env"]
    if not re.fullmatch("PLANE_DISCORD_PERSON_[0-9]+", var):
        raise ValueError("Invalid stored channel")
    return entry["discord_id"], entry["channel_id"], values[var]


def recover(cfg, identifier, wanted):
    """Only recover explicitly selected members and never revive a previous API key."""
    choices = {}
    for directory in SETTINGS.glob("previous.*"):
        path = directory / "recipients.env"
        if directory.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        try:
            values = saved_values(path)
            if not scoped(values, cfg, identifier):
                continue
            for uid in wanted.intersection(json.loads(values["PLANE_MEMBER_ROUTES"])):
                choices.setdefault(uid, set()).add(stored_route(values, uid))
        except (ValueError, KeyError, TypeError):
            continue
    return {uid: next(iter(records)) for uid, records in choices.items() if len(records) == 1}


def upgrade_aliases(args):
    cfg = relay.Config.from_env()
    values = saved_values(SETTINGS / "recipients.env")
    delivery_policy(values)
    if not scoped(values, cfg, cfg.identifier):
        raise SystemExit("기존 명단과 프로젝트가 다릅니다.")
    aliases = dict(cfg.aliases or {})
    added = {}
    sizes = {"--long-comments": "1", "--short-comments": "0"}
    if sum(arg in sizes for arg in args) > 1:
        raise SystemExit("댓글 길이 옵션은 하나만 지정하세요.")
    for arg in args:
        if arg in sizes:
            if sizes[arg] == "1" and not cfg.personal_details:
                raise SystemExit("먼저 routes에서 개인 상세 알림을 명시적으로 설정하세요.")
            values["PLANE_LONG_COMMENTS"] = sizes[arg]
            print("개인 상세 채널 전체의 댓글 최대 길이", 3200 if sizes[arg] == "1" else 400)
            continue
        label, _, target = arg.partition("=")
        matches = [uid for uid, name in (cfg.names or {}).items() if name == target]
        if (not relay.valid_label(label) or len(matches) != 1 or matches[0] not in cfg.routes
                or aliases.get(label, matches[0]) != matches[0]):
            raise SystemExit("별칭=등록이름 형식, 이름 중복 및 기존 수신자 등록 여부를 확인하세요.")
        aliases[label] = added[label] = matches[0]
    if not added:
        return env_text(values)
    _, directory = relay.mention_directory(replace(cfg, aliases=aliases))
    if any(directory.get(label) != uid for label, uid in added.items()):
        raise SystemExit("프로젝트에 없는 멤버이거나 다른 멤버와 별칭이 겹칩니다.")
    values["PLANE_TEXT_ALIASES"] = aliases
    print("별칭 확인", len(added), "건")
    return env_text(values)


TICKET_SCOPE = {"off": "신규 티켓 발송 안 함", "archive": "신규 티켓 공용만",
                "full": "신규 티켓 공용 및 등록된 담당자 개인 채널"}


def delivery_policy(active):
    """routes receives relay.env via systemd. Preserve each recipients.env override independently."""
    policy = {}
    for key, allowed, default in (
        ("PLANE_TICKET_MODE", TICKET_SCOPE, "off"),
        ("PLANE_ARCHIVE_DETAILS", ("0", "1"), "0"),
        ("PLANE_INCLUDE_SELF", ("0", "1"), "0"),
        ("PLANE_PERSONAL_DETAILS", ("0", "1"), "0"),
        ("PLANE_LONG_COMMENTS", ("0", "1"), "0"),
    ):
        for source in (os.environ, active):
            if key in source and source[key] not in allowed:
                raise SystemExit(f"{key} 설정을 확인하세요. 허용값 {', '.join(allowed)}")
        policy[key] = active.get(key, os.environ.get(key, default))
    for key, maximum in (("PLANE_ARCHIVE_COMMENT_LIMIT", 2000), ("PLANE_PERSONAL_COMMENT_LIMIT", 3200),
                         ("PLANE_TICKET_BODY_LIMIT", 1000)):
        if key in active:
            if not re.fullmatch("[1-9][0-9]{0,3}", active[key]) or int(active[key]) > maximum:
                raise SystemExit(f"{key} 설정을 확인하세요.")
            policy[key] = active[key]
    if "PLANE_ARCHIVE_CHANNEL_ID" in active:
        channel = active["PLANE_ARCHIVE_CHANNEL_ID"]
        if channel and not relay.SNOWFLAKE.fullmatch(channel):
            raise SystemExit("공용 채널 ID 설정을 확인하세요.")
        policy["PLANE_ARCHIVE_CHANNEL_ID"] = channel
    return policy


def build():
    path = SETTINGS / "recipients.env"
    active = saved_values(path) if path.is_file() else {}
    policy = delivery_policy(active)
    cfg = relay.Config.from_env()
    print("기존 Plane 주소", clean(cfg.base_url))
    if input("현재 로그인한 팀 Plane 주소와 일치하면 yes 입력 > ").strip() != "yes":
        raise SystemExit("주소를 확인한 후 다시 실행하세요.")
    key = getpass.getpass("Plane API 키 (기존 키 유지 시 Enter) > ").strip() or active.get("PLANE_API_KEY") or cfg.api_key
    if not key:
        raise SystemExit("Plane API 키가 필요합니다.")
    cfg = replace(cfg, api_key=key)
    project = relay.project_read(cfg, "")
    if relay.uuid(project.get("id")) != cfg.project_id or relay.uuid(project.get("workspace")) != cfg.workspace_id:
        raise SystemExit("프로젝트 또는 워크스페이스 불일치")
    names = members(relay.project_members(cfg))
    rows(relay.project_read(cfg, f"{cfg.item_resource}/?per_page=1&fields=id"))
    try:
        states = {relay.uuid(s["id"]): clean(s["name"]) for s in rows(relay.project_read(cfg, "states/"))
                  if relay.uuid(s.get("id"))}
    except Exception:
        print("상태명 조회 실패. 상태는 생략합니다.")
        states = {}
    identifier = clean(project.get("identifier"))
    if active and not scoped(active, cfg, identifier):
        raise SystemExit("기존 명단의 프로젝트가 다릅니다. 설정을 확인하세요.")
    existing = json.loads(active.get("PLANE_MEMBER_ROUTES", "{}"))
    archive_details = policy["PLANE_ARCHIVE_DETAILS"]
    if "PLANE_ARCHIVE_DETAILS" not in active:
        del policy["PLANE_ARCHIVE_DETAILS"]  # Keep following relay.env, never opt in via the wizard.
    settings = {**policy, "PLANE_API_KEY": key, "PLANE_NAMES": names, "PLANE_STATES": states,
                "PLANE_IDENTIFIER": identifier, "PLANE_ROUTE_PROJECT": cfg.project_id,
                "PLANE_ROUTE_WORKSPACE": cfg.workspace_id}
    users = list(names)
    print("프로젝트", identifier)
    for n, uid in enumerate(users, 1):
        print(n, names[uid], uid, "[등록됨]" if uid in existing else "")
    print("번호만 입력하면 추가·수정, restore 번호는 백업 복구, replace 번호는 전체 교체입니다.")
    fields = input("수신자 번호 > ").split()
    mode = fields.pop(0) if fields and fields[0] in ("restore", "replace") else "add"
    selected = [int(n) for n in fields]
    if not selected or len(set(selected)) != len(selected) or any(n < 1 or n > len(users) for n in selected):
        raise SystemExit("번호 선택 오류")
    target = {users[n - 1] for n in selected}
    if mode != "replace" and not set(existing).issubset(names):
        raise SystemExit("프로젝트를 떠난 기존 수신자가 있습니다. replace로 전체 명단을 지정하세요.")
    final = target if mode == "replace" else target.union(existing)
    restored = recover(cfg, identifier, target.difference(existing)) if mode == "restore" else {}
    routes = {}
    channels = {relay.discord_channel(cfg.archive)}
    discord_ids = set()
    print("Discord 개발자 모드에서 사용자 ID와 개인 채널 ID를 각각 복사하세요.")
    retained = [i for i, uid in enumerate(users, 1) if uid in final - target]
    for n in selected + retained:
        uid = users[n - 1]
        if uid in existing and (uid not in target or mode == "restore"):
            did, cid, hook = stored_route(active, uid)
            print("기존 유지", names[uid])
        elif uid in restored:
            did, cid, hook = restored[uid]
            print("백업 복구 후보", names[uid])
        else:
            if mode == "restore":
                print("일치하는 백업이 없거나 여러 설정이 있어 직접 입력이 필요합니다.")
            print("대상", names[uid])
            did = input("Discord 사용자 ID > ").strip()
            cid = input("해당 사용자 개인 채널 ID > ").strip()
            hook = getpass.getpass("해당 개인 채널 웹후크 URL (화면에 표시되지 않음) > ").strip()
        if not relay.SNOWFLAKE.fullmatch(did) or did in discord_ids or cid in channels:
            raise SystemExit("사용자 ID 형식 또는 중복된 계정·채널 확인 필요")
        if relay.discord_channel(hook) != cid:
            raise SystemExit("웹후크와 입력한 채널이 일치하지 않습니다.")
        var = f"PLANE_DISCORD_PERSON_{n}"
        settings[var] = hook
        routes[uid] = {"webhook_env": var, "discord_id": did, "channel_id": cid}
        channels.add(cid)
        discord_ids.add(did)
    settings["PLANE_MEMBER_ROUTES"] = routes
    settings["PLANE_TEXT_ALIASES"] = {
        label: uid for label, uid in json.loads(active.get("PLANE_TEXT_ALIASES", "{}")).items()
        if uid in routes
    }
    print("최종 수신자", len(routes), "명 · 댓글은 공용 1건 및 등록된 담당자·멘션 대상 · 댓글 작성자 제외")
    if set(existing) - final:
        print("제외할 수신자", [names.get(uid, uid) for uid in set(existing) - final])
    expanded = False
    for uid, route in routes.items():
        previous = existing.get(uid, {})
        changed = any(previous.get(k) != route[k] for k in ("discord_id", "channel_id"))
        expanded |= changed
        print(names[uid], "→", route["discord_id"], "채널", route["channel_id"], "[추가·변경]" if changed else "")
    ticket_mode = settings["PLANE_TICKET_MODE"]
    include_self = settings["PLANE_INCLUDE_SELF"]
    detail_mode = settings["PLANE_PERSONAL_DETAILS"]
    print(f"PLANE_TICKET_MODE={ticket_mode} · {TICKET_SCOPE[ticket_mode]}")
    print(f"PLANE_INCLUDE_SELF={include_self} · 신규 티켓 등록자 본인",
          "포함" if include_self == "1" else "제외", "(full에서만 적용)")
    print(f"PLANE_PERSONAL_DETAILS={detail_mode} · 위 명단 전체 개인 채널 상세 알림",
          "켜짐" if detail_mode == "1" else "꺼짐")
    limit = min(int(policy.get("PLANE_PERSONAL_COMMENT_LIMIT", cfg.personal_comment_limit)),
                3200 if settings["PLANE_LONG_COMMENTS"] == "1" else 400)
    archive_limit = policy.get("PLANE_ARCHIVE_COMMENT_LIMIT", cfg.archive_comment_limit)
    ticket_limit = policy.get("PLANE_TICKET_BODY_LIMIT", cfg.ticket_body_limit)
    print("신규 업무 설명 최대 UTF-16", ticket_limit or "기존 채널별 한도")
    print(f"PLANE_LONG_COMMENTS={settings['PLANE_LONG_COMMENTS']} · 상세 활성 시 댓글 최대 {limit}자(UTF-16)")
    print("상세 활성 시 제목·작성자·댓글 미리 보기, 신규 티켓은 담당자·상태·우선순위 포함")
    print(f"PLANE_ARCHIVE_DETAILS={archive_details} · 공용 개인 멘션 없음",
          f"채널 ID·권한 확인 시 댓글 최대 {archive_limit} UTF-16, 미확인 시 요약" if archive_details == "1" else "최소 요약")
    print("개인 상세 권한 미확인 시 발송 보류")
    print("대상·전송 내용·열람 권한과 기존 티켓 알림 중복 여부를 확인하세요.")
    prompt = "표시된 발송 정책으로 명단 적용 yes" + (", 전체 개인 채널 상세 켜기 details" if detail_mode == "0" else "")
    choice = input(prompt + ", 그 외 취소 > ").strip()
    if choice == "details" and detail_mode == "0":
        settings["PLANE_PERSONAL_DETAILS"] = "1"
    elif choice != "yes":
        raise SystemExit("취소했습니다.")
    if expanded:
        print(f"추가·변경 대상 포함 · {TICKET_SCOPE[ticket_mode]} · 개인 상세 {settings['PLANE_PERSONAL_DETAILS']}")
        if input("추가·변경 대상에 대한 발송 범위 확대를 승인하면 expand 입력 > ").strip() != "expand":
            raise SystemExit("발송 범위 변경을 취소했습니다.")
    content = env_text(settings)
    for k, v in settings.items():
        os.environ[k] = json.dumps(v) if isinstance(v, dict) else v
    relay.verified_destinations(relay.Config.from_env())
    return content


def main():
    if sys.argv[1:2] == ["aliases"]:
        content = upgrade_aliases(sys.argv[2:])
    elif not sys.stdin.isatty():
        raise SystemExit("대화형 터미널이 필요합니다.")
    else:
        content = build()
    path = SETTINGS / "recipients.env.next"
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        stream.write(content)
    os.replace(stream.name, path)


if __name__ == "__main__":
    try:
        main()
    except HTTPError as exc:
        raise SystemExit(f"연결 확인 실패 HTTP {exc.code}. API 키 권한과 웹후크를 확인하세요.") from None
    except Exception as exc:
        raise SystemExit(f"설정 확인 실패 ({type(exc).__name__}). 기존 설정은 유지됩니다.") from None
