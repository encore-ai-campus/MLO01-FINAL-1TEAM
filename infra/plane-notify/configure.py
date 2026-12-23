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


def build():
    cfg = relay.Config.from_env()
    print("기존 Plane 주소", clean(cfg.base_url))
    if input("현재 로그인한 팀 Plane 주소와 일치하면 yes 입력 > ").strip() != "yes":
        raise SystemExit("주소를 확인한 후 다시 실행하세요.")
    key = getpass.getpass("프로젝트 읽기용 Plane API 키 (화면에 표시되지 않음) > ").strip() or cfg.api_key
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
    settings = {"PLANE_API_KEY": key, "PLANE_NAMES": names, "PLANE_STATES": states,
                "PLANE_IDENTIFIER": clean(project.get("identifier")), "PLANE_PERSONAL_DETAILS": "1",
                "PLANE_TICKET_MODE": "full", "PLANE_INCLUDE_SELF": "1"}
    print("프로젝트", settings["PLANE_IDENTIFIER"], "· 번호를 공백으로 구분해 수신자를 선택하세요.")
    users = list(names)
    for n, uid in enumerate(users, 1):
        print(n, names[uid], uid)
    selected = [int(n) for n in input("수신자 번호 > ").split()]
    if not selected or len(set(selected)) != len(selected) or any(n < 1 or n > len(users) for n in selected):
        raise SystemExit("번호 선택 오류")
    routes = {}
    channels = {relay.discord_channel(cfg.archive)}
    discord_ids = set()
    print("Discord 개발자 모드에서 사용자 ID와 개인 채널 ID를 각각 복사하세요.")
    for n in selected:
        uid = users[n - 1]
        print("대상", names[uid])
        did = input("Discord 사용자 ID > ").strip()
        cid = input("해당 사용자 개인 채널 ID > ").strip()
        if not relay.SNOWFLAKE.fullmatch(did) or did in discord_ids or cid in channels:
            raise SystemExit("사용자 ID 형식 또는 중복된 계정·채널 확인 필요")
        hook = getpass.getpass("해당 개인 채널 웹후크 URL (화면에 표시되지 않음) > ").strip()
        if relay.discord_channel(hook) != cid:
            raise SystemExit("웹후크와 입력한 채널이 일치하지 않습니다.")
        var = f"PLANE_DISCORD_PERSON_{n}"
        settings[var] = hook
        routes[uid] = {"webhook_env": var, "discord_id": did, "channel_id": cid}
        channels.add(cid)
        discord_ids.add(did)
    settings["PLANE_MEMBER_ROUTES"] = routes
    content = env_text(settings)
    for k, v in settings.items():
        os.environ[k] = json.dumps(v) if isinstance(v, dict) else v
    relay.verified_destinations(relay.Config.from_env())
    print("공용은 요약 1건, 선택한 담당자는 본인 작성 건도 개인 채널에 제목·댓글·멘션을 받습니다.")
    for uid, route in routes.items():
        print(names[uid], "→", route["discord_id"], "채널", route["channel_id"])
    if input("대상과 열람 권한을 확인했고 기존 티켓 알림과 중복이 없으면 yes 입력 > ").strip() != "yes":
        raise SystemExit("취소했습니다.")
    return content


def main():
    if not sys.stdin.isatty():
        raise SystemExit("대화형 터미널이 필요합니다.")
    content = build()
    path = Path("/etc/plane-notify/recipients.env.next")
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
