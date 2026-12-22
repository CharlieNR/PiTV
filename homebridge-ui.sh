#!/usr/bin/env bash
# homebridge-ui.sh — put the Homebridge UI this branch chooses in place.
#
# "source" in homebridge-ui.json picks it: "official" is the normal npm release,
# "fork" is CharlieNR's fork of homebridge-config-ui-x. The fork is built by
# the "Build Homebridge UI" GitHub workflow (a Pi Zero 2 W cannot build the
# Angular UI), published as a PiTV release, and installed here into whichever
# copy of the UI Homebridge actually runs, the same way the UI updates itself:
# `npm install -g --omit=dev` with that installation's own npm and prefix.
#
#   homebridge-ui.sh status              what is installed and what is pinned
#   homebridge-ui.sh install [--force]   install the chosen UI (no-op if present)
#                            [--no-restart]
#   homebridge-ui.sh restore-official    put the official npm release back
#
# The fork carries the same version number as the upstream release it is
# based on, so the UI would otherwise offer the next official release as an
# update and "Update all" would replace the fork with it. install therefore
# sets the UI's own homebridgeUiUpdatePolicy to "none" (backing up
# config.json first); restore-official sets it back to "all".
#
# Nothing is changed unless every check passes, so a failed download or an
# unsupported Node.js leaves the current UI running.

set -euo pipefail

# npm runs as the Homebridge user but this script reads the result as the PiTV
# user, so installed files must stay readable whatever umask the caller had.
umask 022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="${PITV_HB_UI_MANIFEST:-$SCRIPT_DIR/homebridge-ui.json}"
UI_PACKAGE="homebridge-config-ui-x"
MIN_NODE="22.12.0"

say()  { printf 'Homebridge UI: %s\n' "$*"; }
fail() { printf 'Homebridge UI: ERROR: %s\n' "$*" >&2; exit 1; }

# ── Pinned build ─────────────────────────────────────────────────────
manifest_value() {
    python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' \
        "$MANIFEST" "$1"
}

load_manifest() {
    [ -f "$MANIFEST" ] || fail "pin file not found: $MANIFEST"
    UI_SOURCE="$(manifest_value source)"
    [[ "$UI_SOURCE" == official || "$UI_SOURCE" == fork ]] \
        || fail "source must be 'official' or 'fork', not: $UI_SOURCE"
    PIN_REPO="$(manifest_value repository)"
    PIN_COMMIT="$(manifest_value commit | tr 'A-F' 'a-f')"
    RELEASE_REPO="$(manifest_value release_repository)"
    ASSET="$(manifest_value asset)"
    [[ "$PIN_COMMIT" =~ ^[0-9a-f]{40}$ ]] || fail "pinned commit is not a full SHA: $PIN_COMMIT"
    [[ "$ASSET" =~ ^[A-Za-z0-9_.-]+\.tgz$ ]] || fail "invalid asset name: $ASSET"
    [[ "$RELEASE_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "invalid release repository"
    RELEASE_TAG="homebridge-ui-${PIN_COMMIT:0:12}"
    BASE_URL="${PITV_HB_UI_BASE_URL:-https://github.com/$RELEASE_REPO/releases/download/$RELEASE_TAG}"
}

# ── The UI installation Homebridge runs ──────────────────────────────
# Sets UI_MODULES (the node_modules folder holding the UI), UI_PREFIX (npm's
# global prefix for it), NPM_BIN, NODE_BIN and UI_OWNER.
find_installation() {
    local roots=() root
    if [ -n "${PITV_HB_UI_MODULES:-}" ]; then
        roots+=("$PITV_HB_UI_MODULES")
    fi
    # The official apt package / Homebridge Pi image, then npm global installs.
    roots+=(/opt/homebridge/lib/node_modules /usr/local/lib/node_modules /usr/lib/node_modules)
    if command -v npm >/dev/null 2>&1; then
        roots+=("$(npm root -g 2>/dev/null || true)")
    fi
    UI_MODULES=""
    for root in "${roots[@]}"; do
        if [ -n "$root" ] && [ -f "$root/$UI_PACKAGE/package.json" ]; then
            UI_MODULES="$root"
            break
        fi
    done
    [ -n "$UI_MODULES" ] || return 1

    UI_PREFIX="$(dirname "$(dirname "$UI_MODULES")")"
    NODE_BIN="$UI_PREFIX/bin/node"
    NPM_BIN="$UI_PREFIX/bin/npm"
    [ -x "$NODE_BIN" ] || NODE_BIN="$(command -v node || true)"
    [ -x "$NPM_BIN" ] || NPM_BIN="$(command -v npm || true)"
    [ -n "$NODE_BIN" ] && [ -n "$NPM_BIN" ] || fail "found the UI in $UI_MODULES but not node/npm"
    UI_OWNER="$(stat -c %U "$UI_MODULES")"
}

package_field() {   # package_field <package.json> <dotted.field>
    python3 -I -c '
import json, sys
value = json.load(open(sys.argv[1]))
for part in sys.argv[2].split("."):
    value = value.get(part, "") if isinstance(value, dict) else ""
print(value)' "$1" "$2" 2>/dev/null || true
}

installed_version() { package_field "$UI_MODULES/$UI_PACKAGE/package.json" version; }
installed_commit()  { package_field "$UI_MODULES/$UI_PACKAGE/package.json" pitvBuild.commit; }

node_is_supported() {
    local version
    version="$("$NODE_BIN" -p 'process.versions.node' 2>/dev/null || true)"
    NODE_VERSION="$version"
    [ -n "$version" ] || return 1
    python3 -I -c '
import sys
have = tuple(int(x) for x in sys.argv[1].split("."))
need = tuple(int(x) for x in sys.argv[2].split("."))
sys.exit(0 if have >= need else 1)' "$version" "$MIN_NODE"
}

# Run npm as the owner of the installation, with that installation's node first
# on PATH and its prefix as npm's global prefix — exactly as the UI does.
run_npm() {
    local -a env_args=(
        "PATH=$UI_PREFIX/bin:/usr/local/bin:/usr/bin:/bin"
        "npm_config_prefix=$UI_PREFIX"
        "npm_config_update_notifier=false"
        "npm_config_fund=false"
        "npm_config_audit=false"
        "npm_config_loglevel=error"
    )
    if [ "$(id -un)" = "$UI_OWNER" ]; then
        env "${env_args[@]}" "$NPM_BIN" "$@"
    else
        sudo -u "$UI_OWNER" -H env "${env_args[@]}" "$NPM_BIN" "$@"
    fi
}

# Newer npm releases only run dependency install scripts that are allowed.
# The UI's terminal needs node-pty's prebuilt binary, as the UI itself allows.
allow_scripts_flag() {
    if run_npm install --help 2>/dev/null | grep -q -- '--allow-scripts'; then
        echo "--allow-scripts=@homebridge/node-pty-prebuilt-multiarch"
    fi
}

restart_homebridge() {
    if command -v hb-service >/dev/null 2>&1; then
        say "restarting Homebridge..."
        sudo hb-service restart >/dev/null 2>&1 || sudo systemctl restart homebridge 2>/dev/null || true
    elif systemctl list-unit-files homebridge.service >/dev/null 2>&1; then
        sudo systemctl restart homebridge || true
    fi
}

# ── The UI's own update check ────────────────────────────────────────
# Homebridge's config.json: the apt package / Pi image keep it in
# /var/lib/homebridge, an npm install in the owner's ~/.homebridge.
find_config() {
    local candidate home
    home="$(getent passwd "$UI_OWNER" | cut -d: -f6)"
    CONFIG_JSON=""
    for candidate in ${PITV_HB_CONFIG:+"$PITV_HB_CONFIG"} \
            /var/lib/homebridge/config.json "${home:-/nonexistent}/.homebridge/config.json"; do
        if [ -f "$candidate" ]; then
            CONFIG_JSON="$candidate"
            return 0
        fi
    done
    return 1
}

# Prints the policy in config.json ("all" when unset).
update_policy() {
    python3 -I -c '
import json, sys
for p in json.load(open(sys.argv[1])).get("platforms", []):
    if isinstance(p, dict) and p.get("platform") == "config":
        print(p.get("homebridgeUiUpdatePolicy", "all")); break
else:
    print("all")' "$CONFIG_JSON" 2>/dev/null || echo "unknown"
}

# set_update_policy <all|none> — edits only the UI's own platform entry, as
# the file's owner, after copying the original to config.json.pitv-backup.
set_update_policy() {
    local policy="$1" owner
    find_config || { say "config.json not found; set Homebridge UI > Settings > update policy to 'none' by hand."; return 0; }
    [ "$(update_policy)" = "$policy" ] && return 0
    owner="$(stat -c %U "$CONFIG_JSON")"
    local -a as_owner=()
    [ "$(id -un)" = "$owner" ] || as_owner=(sudo -u "$owner")
    "${as_owner[@]}" python3 -I -c '
import json, os, shutil, sys, tempfile
path, policy = sys.argv[1], sys.argv[2]
with open(path) as f:
    config = json.load(f)
ui = next((p for p in config.get("platforms", [])
           if isinstance(p, dict) and p.get("platform") == "config"), None)
if ui is None:
    sys.exit("no Homebridge UI platform entry in " + path)
ui["homebridgeUiUpdatePolicy"] = policy
shutil.copy2(path, path + ".pitv-backup")
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".config.json.")
with os.fdopen(fd, "w") as f:
    json.dump(config, f, indent=4)
    f.write("\n")
shutil.copymode(path, tmp)
os.replace(tmp, path)' "$CONFIG_JSON" "$policy" \
        && say "set homebridgeUiUpdatePolicy to '$policy' in $CONFIG_JSON (backup: config.json.pitv-backup)" \
        || say "WARNING: could not set homebridgeUiUpdatePolicy in $CONFIG_JSON"
}

# ── Commands ─────────────────────────────────────────────────────────
cmd_status() {
    load_manifest
    if [ "$UI_SOURCE" = fork ]; then
        echo "Chosen UI    : $PIN_REPO@${PIN_COMMIT:0:12}"
        echo "Release      : https://github.com/$RELEASE_REPO/releases/tag/$RELEASE_TAG"
    else
        echo "Chosen UI    : official npm release"
    fi
    if ! find_installation; then
        echo "Installed    : Homebridge UI not found (is Homebridge installed?)"
        return 0
    fi
    local commit
    commit="$(installed_commit)"
    echo "Installed    : $UI_PACKAGE $(installed_version) in $UI_MODULES (owner $UI_OWNER)"
    if [ -z "$commit" ]; then
        echo "Source       : official npm release (not the PiTV build)"
    elif [ "$UI_SOURCE" = official ]; then
        echo "Source       : PiTV build of ${commit:0:12} (run 'screen homebridge install' for the official UI)"
    elif [ "$commit" = "$PIN_COMMIT" ]; then
        echo "Source       : PiTV build of $PIN_REPO@${commit:0:12} (up to date)"
    else
        echo "Source       : PiTV build of ${commit:0:12} (pinned build is ${PIN_COMMIT:0:12}; run 'screen homebridge install')"
    fi
    if find_config; then
        echo "UI updates   : homebridgeUiUpdatePolicy=$(update_policy) in $CONFIG_JSON"
    fi
}

cmd_install() {
    local force=0 restart=1 arg
    for arg in "$@"; do
        case "$arg" in
            --force) force=1 ;;
            --no-restart) restart=0 ;;
            *) fail "unknown option: $arg" ;;
        esac
    done
    load_manifest
    find_installation || { say "Homebridge UI not found; nothing to do (install Homebridge first)."; return 0; }

    if [ "$UI_SOURCE" = official ]; then
        # Leave an official UI alone; only undo a fork from another branch.
        if [ "$force" -eq 0 ] && [ -z "$(installed_commit)" ]; then
            say "the official UI $(installed_version) is installed."
        else
            cmd_restore_official "$restart"
        fi
        return 0
    fi

    if [ "$force" -eq 0 ] && [ "$(installed_commit)" = "$PIN_COMMIT" ]; then
        say "PiTV build ${PIN_COMMIT:0:12} is already installed."
        set_update_policy none
        return 0
    fi
    node_is_supported || fail "Node.js ${NODE_VERSION:-unknown} at $NODE_BIN is older than $MIN_NODE, which this UI needs; leaving the current UI in place."

    WORK_DIR="$(mktemp -d /tmp/pitv-homebridge-ui.XXXXXX)"
    trap 'rm -rf "$WORK_DIR"' EXIT
    chmod 755 "$WORK_DIR"   # npm may run as the Homebridge user and must read it
    local work="$WORK_DIR"

    say "downloading build ${PIN_COMMIT:0:12}..."
    curl -fsSL --retry 3 -o "$work/$ASSET" "$BASE_URL/$ASSET" \
        || fail "could not download $BASE_URL/$ASSET (has the 'Build Homebridge UI' workflow finished?)"
    curl -fsSL --retry 3 -o "$work/$ASSET.sha256" "$BASE_URL/$ASSET.sha256" \
        || fail "could not download the checksum for $ASSET"
    (cd "$work" && sha256sum --quiet -c "$ASSET.sha256") || fail "checksum mismatch; download discarded"

    tar -xzOf "$work/$ASSET" package/package.json > "$work/package.json" \
        || fail "downloaded file is not an npm package"
    [ "$(package_field "$work/package.json" name)" = "$UI_PACKAGE" ] \
        || fail "downloaded package is not $UI_PACKAGE"
    [ "$(package_field "$work/package.json" pitvBuild.commit)" = "$PIN_COMMIT" ] \
        || fail "downloaded build does not come from the pinned commit"
    chmod 644 "$work/$ASSET"

    say "installing into $UI_PREFIX as $UI_OWNER (this can take several minutes on a Pi Zero)..."
    local allow
    allow="$(allow_scripts_flag)"
    # shellcheck disable=SC2086 # $allow is empty or a single flag
    run_npm install -g --omit=dev $allow "$work/$ASSET" \
        || fail "npm install failed; the previous UI is still installed"

    [ "$(installed_commit)" = "$PIN_COMMIT" ] || fail "install finished but the pinned build is not the one in place"
    say "installed $UI_PACKAGE $(installed_version) from $PIN_REPO@${PIN_COMMIT:0:12}."
    set_update_policy none
    if [ "$restart" -eq 1 ]; then
        restart_homebridge
    fi
}

cmd_restore_official() {   # cmd_restore_official [restart: 1|0]
    local restart="${1:-1}"
    find_installation || fail "Homebridge UI not found"
    say "installing the official $UI_PACKAGE release from npm into $UI_PREFIX..."
    local allow
    allow="$(allow_scripts_flag)"
    # shellcheck disable=SC2086
    run_npm install -g --omit=dev $allow "$UI_PACKAGE@latest" || fail "npm install failed"
    [ -z "$(installed_commit)" ] || fail "install finished but the fork is still in place"
    say "installed official $UI_PACKAGE $(installed_version)."
    set_update_policy all
    if [ "$restart" -eq 1 ]; then
        restart_homebridge
    fi
}

case "${1:-status}" in
    status)           cmd_status ;;
    install)          shift; cmd_install "$@" ;;
    restore-official) cmd_restore_official ;;
    *) echo "Usage: homebridge-ui.sh status | install [--force] [--no-restart] | restore-official" >&2; exit 2 ;;
esac
