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
        if uid and name and "@" not in name and not user.get("is_bot") and row.get("is_active") is not False:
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
    if not scoped(values, cfg, cfg.identifier):
        raise SystemExit("기존 명단과 프로젝트가 다릅니다.")
    aliases = dict(cfg.aliases or {})
    added = {}
    for arg in args:
        label, _, target = arg.partition("=")
        matches = [uid for uid, name in (cfg.names or {}).items() if name == target]
        if (not relay.valid_label(label) or len(matches) != 1 or matches[0] not in cfg.routes
                or aliases.get(label, matches[0]) != matches[0]):
            raise SystemExit("별칭=등록이름 형식, 이름 중복 및 기존 수신자 등록 여부를 확인하세요.")
        aliases[label] = added[label] = matches[0]
    _, directory = relay.mention_directory(replace(cfg, aliases=aliases))
    if any(directory.get(label) != uid for label, uid in added.items()):
        raise SystemExit("프로젝트에 없는 멤버이거나 다른 멤버와 별칭이 겹칩니다.")
    values["PLANE_TEXT_ALIASES"] = aliases
    print("별칭 확인", len(added), "건")
    return env_text(values)


def build():
    cfg = relay.Config.from_env()
    path = SETTINGS / "recipients.env"
    active = saved_values(path) if path.is_file() else {}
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
    names = members(relay.project_read(cfg, "members/"))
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
    settings = {"PLANE_API_KEY": key, "PLANE_NAMES": names, "PLANE_STATES": states,
                "PLANE_IDENTIFIER": identifier, "PLANE_PERSONAL_DETAILS": "1",
                "PLANE_ROUTE_PROJECT": cfg.project_id, "PLANE_ROUTE_WORKSPACE": cfg.workspace_id,
                "PLANE_TICKET_MODE": active.get("PLANE_TICKET_MODE", "full"),
                "PLANE_INCLUDE_SELF": active.get("PLANE_INCLUDE_SELF", "1")}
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
    content = env_text(settings)
    for k, v in settings.items():
        os.environ[k] = json.dumps(v) if isinstance(v, dict) else v
    relay.verified_destinations(relay.Config.from_env())
    print("최종 수신자", len(routes), "명 · 댓글 작성자 제외 · 티켓 등록자 본인 포함", settings["PLANE_INCLUDE_SELF"] == "1")
    if set(existing) - final:
        print("제외할 수신자", [names.get(uid, uid) for uid in set(existing) - final])
    for uid, route in routes.items():
        print(names[uid], "→", route["discord_id"], "채널", route["channel_id"])
    if input("대상과 열람 권한을 확인했고 기존 티켓 알림과 중복이 없으면 yes 입력 > ").strip() != "yes":
        raise SystemExit("취소했습니다.")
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
