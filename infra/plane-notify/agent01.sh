#!/usr/bin/env bash
# Install only the Plane relay and its dedicated quick tunnel. Never touch other tunnels.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
if (( EUID != 0 )); then echo "sudo bash agent01.sh routes|tunnel|upgrade|preview|url"; exit 1; fi
etc=/etc/plane-notify
unit=/etc/systemd/system
drop=$unit/plane-notify.service.d
app=/opt/plane-notify/relay.py
tunnel=plane-notify-tunnel.service
health() {
    curl --max-time 3 -fsS -o /dev/null http://127.0.0.1:8766/healthz
}
show_url() {
    local invocation url
    invocation=$(systemctl show "$tunnel" -p InvocationID --value)
    [[ "$invocation" =~ ^[a-f0-9]{32}$ ]] || return 1
    url=$(journalctl "_SYSTEMD_INVOCATION_ID=$invocation" -o cat --no-pager |
        grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1) || return 1
    [[ -n "$url" ]] || return 1
    if curl --max-time 6 -fsS -o /dev/null "$url/healthz" 2>/dev/null; then
        echo "Plane Payload URL  $url/webhooks/plane"
        echo "외부 연결 확인 완료. 기존 Plane 웹후크의 주소만 변경하고 댓글로 시험하세요."
        return 0
    fi
    return 1
}
start_tunnel() (
    command -v cloudflared >/dev/null
    health
    systemd-analyze verify ./plane-notify-tunnel.service
    local created=0 started=0 enabling=0 state fragment
    cleanup_tunnel() {
        if (( started )); then systemctl stop "$tunnel" || return 1; fi
        if (( enabling )); then systemctl disable "$tunnel" || return 1; fi
        if (( created )); then
            rm -f -- "$unit/$tunnel"
            systemctl daemon-reload
        fi
    }
    trap cleanup_tunnel EXIT
    if [[ -e "$unit/$tunnel" || -L "$unit/$tunnel" ]]; then
        cmp -s ./plane-notify-tunnel.service "$unit/$tunnel" || { echo "기존 터널 유닛과 다릅니다. 중지합니다."; exit 1; }
    else
        # Do not shadow a unit installed elsewhere.
        fragment=$(systemctl show "$tunnel" -p FragmentPath --value) || [[ $? == 4 ]]
        [[ -z "$fragment" ]] || exit 1
        install -m 0644 ./plane-notify-tunnel.service "$unit/$tunnel"
        created=1
        systemctl daemon-reload
    fi
    state=$(systemctl show "$tunnel" -p ActiveState --value)
    case "$state" in
        active) ;;
        inactive)
            started=1
            systemctl start "$tunnel" ;;
        *) echo "터널 상태를 확인하세요." >&2; exit 1 ;;
    esac
    for _ in {1..15}; do
        if show_url; then
            if (( created )); then
                enabling=1
                systemctl enable "$tunnel"
            fi
            trap - EXIT
            return 0
        fi
        sleep 2
    done
    echo "터널 연결 미확인. 기존 수신 주소를 유지하세요."
    return 1
)
configure_routes() {
    local mode=${1:-routes}
    test -f "$app" && test -f "$etc/relay.env" || { echo "기존 Plane Notify 설치를 확인하세요."; exit 1; }
    exec 9>"$etc/configure.lock"
    flock -n 9 || { echo "이미 다른 설정 작업이 실행 중입니다."; exit 1; }
    # Only an already running relay may be restarted by this operation or rollback.
    require_running() {
        systemctl is-active --quiet plane-notify || {
            echo "Plane Notify 실행 상태를 확인할 수 없어 교체하지 않습니다." >&2
            exit 1
        }
    }
    require_running
    local cards="${app%/*}/discord_cards.py"
    stage=$(mktemp -d "$etc/setup.XXXXXXXX")
    trap 'rm -f "$stage/configure.py" "$stage/relay.py" "$stage/discord_cards.py"; rmdir "$stage"' EXIT
    install -m 0600 relay.py discord_cards.py "$stage/"
    if [[ "$mode" == upgrade ]]; then
        test -s "$etc/recipients.env" && test -s "$drop/60-recipients.conf" || {
            echo "개인 알림 설정을 먼저 확인하세요."; exit 1;
        }
        systemd-run --quiet --wait --pipe --collect -p "EnvironmentFile=$etc/relay.env" \
            -p "EnvironmentFile=$etc/recipients.env" -p "WorkingDirectory=$stage" \
            /usr/bin/python3 -ESB -c 'import relay; c = relay.Config.from_env(); print("등록 인원", len(c.routes))'
        if (( $# > 1 )); then
            install -m 0600 configure.py "$stage/"
            rm -f "$etc/recipients.env.next"
            systemd-run --quiet --wait --pipe --collect -p "EnvironmentFile=$etc/relay.env" \
                -p "EnvironmentFile=$etc/recipients.env" -p "WorkingDirectory=$stage" \
                /usr/bin/python3 -ESB "$stage/configure.py" aliases "${@:2}"
            test -s "$etc/recipients.env.next"
        fi
    else
        install -m 0600 configure.py "$stage/"
        rm -f "$etc/recipients.env.next"
        systemd-run --quiet --wait --pty --collect -p "EnvironmentFile=$etc/relay.env" \
            -p "WorkingDirectory=$stage" /usr/bin/python3 -ESB "$stage/configure.py"
        test -s "$etc/recipients.env.next"
    fi
    # Interactive setup or validation may have taken long enough for an operator to stop it.
    require_running
    backup=$(mktemp -d "$etc/previous.XXXXXXXX")
    echo "이전 설정 백업  $backup"
    if [[ -f "$cards" ]]; then cp -p "$cards" "$backup/discord_cards.py"; fi
    cp -p "$app" "$backup/relay.py"
    install -d -m 0755 "$drop"
    if [[ -f "$drop/60-recipients.conf" ]]; then cp -p "$drop/60-recipients.conf" "$backup/"; fi
    if [[ -f "$etc/recipients.env" ]]; then cp -p "$etc/recipients.env" "$backup/"; fi
    rollback() {
        trap - ERR
        echo "새 버전 기동 실패. 이전 설정으로 복구합니다."
        rm -f "$cards.next" "$app.next"
        if [[ -f "$backup/discord_cards.py" ]]; then
            install -m 0644 "$backup/discord_cards.py" "$cards"
        else
            rm -f "$cards"
        fi
        install -m 0644 "$backup/relay.py" "$app"
        if [[ -f "$backup/60-recipients.conf" ]]; then cp -p "$backup/60-recipients.conf" "$drop/"
        else rm -f "$drop/60-recipients.conf"; fi
        if [[ -f "$backup/recipients.env" ]]; then cp -p "$backup/recipients.env" "$etc/"
        else rm -f "$etc/recipients.env"; fi
        systemctl daemon-reload
        systemctl restart plane-notify
        exit 1
    }
    trap rollback ERR
    install -m 0644 "$stage/discord_cards.py" "$cards.next"
    mv "$cards.next" "$cards"
    install -m 0644 "$stage/relay.py" "$app.next"
    mv "$app.next" "$app"
    if [[ "$mode" != upgrade ]] || (( $# > 1 )); then
        mv "$etc/recipients.env.next" "$etc/recipients.env"
    fi
    if [[ "$mode" != upgrade ]]; then
        printf '[Service]\nEnvironmentFile=%s/recipients.env\n' "$etc" > "$drop/60-recipients.conf"
        systemctl daemon-reload
        systemctl enable plane-notify
    fi
    systemctl restart plane-notify
    for _ in {1..50}; do
        if health 2>/dev/null; then
            trap - ERR
            echo "Plane Notify 기동 확인 완료. 새 댓글로 확인하세요."
            return 0
        fi
        sleep 1
    done
    rollback
}
case "${1:-}" in
    routes) configure_routes ;;
    upgrade) configure_routes "$@" ;;
    preview)
        [[ $# == 3 && "$2" =~ ^[0-9]+$ ]] || { echo "preview 번호 'YYYY-MM-DD HH:MM:SS' (KST)"; exit 2; }
        systemd-run --quiet --wait --pipe --collect -p "EnvironmentFile=$etc/relay.env" \
            -p "EnvironmentFile=$etc/recipients.env" -p "WorkingDirectory=/opt/plane-notify" \
            /usr/bin/python3 -ESB -c 'import relay, sys; relay.preview_comment(int(sys.argv[1]), sys.argv[2])' "$2" "$3" ;;
    tunnel) start_tunnel ;;
    url) show_url ;;
    *) echo "routes로 설정한 뒤 필요한 경우에만 tunnel을 별도로 실행하세요. routes | upgrade | preview | tunnel | url"; exit 2 ;;
esac
