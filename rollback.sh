#!/usr/bin/env bash
# PiTV auto-rollback.
#
# ┌──────────────────────────────────────────────────────────────────────┐
# │  THIS IS OFF BY DEFAULT.                                             │
# │                                                                      │
# │  Turn it on:   screen rollback on                                    │
# │  Turn it off:  screen rollback off                                   │
# │  Check it:     screen rollback status                                │
# └──────────────────────────────────────────────────────────────────────┘
#
# While it is on, deploy.sh:
#   1. saves the installed version before replacing it (`save`), but only if
#      that version is working, so a broken one never becomes the saved copy;
#   2. waits for the new menu to draw its first screen and keep running
#      (`check`);
#   3. puts the saved version back if it doesn't, or if the deployment fails
#      after files were replaced (`restore`), and says so on the TV.
#
# Covered: PiTV's program files, the `screen` command and PiTV's services.
# Not covered: system packages, Homebridge itself, saved PINs and settings, and
# faults that only show up later or stop the Raspberry Pi from booting.
#
# deploy.sh installs this as root in /usr/local/lib/pitv, outside /opt/pitv, so
# that restoring /opt/pitv cannot replace the script while it is running.
set -euo pipefail
umask 022

ROOT="${PITV_ROLLBACK_TEST_ROOT:-}"      # only used by the tests
APP="$ROOT/opt/pitv"
SCREEN="$ROOT/usr/local/bin/screen"
UNIT_DIR="$ROOT/etc/systemd/system"
STORE="$ROOT/var/lib/pitv/rollback"
SAVED="$STORE/current"
READY_FILE="$ROOT/tmp/pitv-menu-ready"
SERVICES=(pitv-menu.service pitv-guest.service pitv-admin.service)
START_TIMEOUT="${PITV_ROLLBACK_START_TIMEOUT:-180}"   # a Zero 2 W starts slowly
STABLE_SECONDS="${PITV_ROLLBACK_STABLE_SECONDS:-20}"  # then it must stay up

if [[ "$(id -u)" -ne 0 ]]; then
    echo "rollback.sh must run as root. Use: screen rollback now" >&2
    exit 1
fi

menu_pid() {
    systemctl show -p MainPID --value pitv-menu.service 2>/dev/null || echo 0
}

# The menu writes its process id once it has drawn a screen. "systemctl
# is-active" is not enough: a menu that starts and then crashes, or that only
# shows a blank screen, is "active" too.
menu_ready() {
    local pid="$1"
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
    # Versions without the marker can only be judged by staying up.
    grep -q 'pitv-menu-ready' "$APP/tv_menu.py" 2>/dev/null || return 0
    [[ "$(cat "$READY_FILE" 2>/dev/null || true)" == "$pid" ]]
}

wait_until_healthy() {
    local deadline=$((SECONDS + START_TIMEOUT)) pid since=0 stable=""
    while (( SECONDS < deadline )); do
        pid="$(menu_pid)"
        if menu_ready "$pid"; then
            if [[ "$pid" != "$stable" ]]; then
                stable="$pid"
                since=$SECONDS
            fi
            (( SECONDS - since >= STABLE_SECONDS )) && return 0
        else
            stable=""
        fi
        sleep 1
    done
    return 1
}

save() {
    [[ -f "$APP/tv_menu.py" ]] || { echo "Auto-rollback: nothing installed to save yet."; return 0; }
    if ! menu_ready "$(menu_pid)"; then
        echo "Auto-rollback: the installed menu isn't running properly, so it was not saved."
        [[ -d "$SAVED" ]] && echo "Auto-rollback: keeping the version saved earlier."
        return 0
    fi
    install -d -m 0755 "$STORE"
    rm -rf "$STORE/new"
    install -d -m 0755 "$STORE/new/units"
    cp -a "$APP" "$STORE/new/pitv"
    [[ ! -f "$SCREEN" ]] || cp -a "$SCREEN" "$STORE/new/screen"
    local unit
    for unit in "${SERVICES[@]}"; do
        [[ ! -f "$UNIT_DIR/$unit" ]] || cp -a "$UNIT_DIR/$unit" "$STORE/new/units/"
    done
    cp "$APP/VERSION" "$STORE/new/VERSION" 2>/dev/null || echo unknown > "$STORE/new/VERSION"
    # Swap only once the copy is complete, so there is always a whole one.
    rm -rf "$SAVED"
    mv "$STORE/new" "$SAVED"
    echo "Auto-rollback: saved $(cat "$SAVED/VERSION")."
}

# Leave a message for the menu to announce the next time the TV is on.
leave_notice() {
    local user home
    user="$(sed -n 's/^User=//p' "$UNIT_DIR/pitv-menu.service" | head -1)"
    home="$(getent passwd "$user" | cut -d: -f6)"
    [[ -n "$home" ]] || return 0
    runuser -u "$user" -- env HOME="$home" PYTHONPATH="$APP" python3 -c \
        'import sys, pitv_state; pitv_state.write_value("ROLLBACK_NOTICE", sys.argv[1])' "$1"
}

restore() {
    local reason="${1:-the update did not start properly}" version unit
    if [[ ! -f "$SAVED/pitv/tv_menu.py" ]]; then
        echo "Auto-rollback: there is no saved version to go back to." >&2
        return 1
    fi
    version="$(cat "$SAVED/VERSION")"
    echo "Going back to PiTV $version ($reason)..."
    # Copy first: the running files are untouched if the disk is full.
    rm -rf "$APP.restoring"
    cp -a "$SAVED/pitv" "$APP.restoring"
    systemctl stop "${SERVICES[@]}" 2>/dev/null || true
    # The failed version is kept for finding out what went wrong.
    rm -rf "$APP.failed"
    [[ ! -d "$APP" ]] || mv "$APP" "$APP.failed"
    mv "$APP.restoring" "$APP"
    [[ ! -f "$SAVED/screen" ]] || cp -a "$SAVED/screen" "$SCREEN"
    for unit in "$SAVED"/units/*.service; do
        [[ ! -f "$unit" ]] || cp -a "$unit" "$UNIT_DIR/"
    done
    rm -f "$READY_FILE"
    leave_notice "PiTV went back to $version: $reason." \
        || echo "Auto-rollback: could not leave a message for the TV."
    systemctl daemon-reload
    systemctl restart "${SERVICES[@]}" || true
    command -v hb-service >/dev/null 2>&1 && hb-service restart >/dev/null 2>&1 || true
    if wait_until_healthy; then
        echo "PiTV $version is running again. The failed version is in $APP.failed."
        return 0
    fi
    echo "PiTV $version was put back but its menu has not come up either." >&2
    echo "Check: journalctl -u pitv-menu.service -n 50" >&2
    return 1
}

case "${1:-}" in
    save)    save ;;
    check)
        echo "Auto-rollback: checking that the new menu comes up (up to ${START_TIMEOUT}s)..."
        if wait_until_healthy; then
            echo "Auto-rollback: the new version is working."
        else
            echo "Auto-rollback: the new menu did not come up." >&2
            exit 1
        fi
        ;;
    restore) shift; restore "$@" ;;
    *) echo "Usage: rollback.sh save|check|restore [reason]" >&2; exit 2 ;;
esac
