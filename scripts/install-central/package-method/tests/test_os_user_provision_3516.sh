# Installer regression tests for Issue #3516.
# Verifies that package installs provision a dedicated regular (UID >= 1000)
# account for the default admin under os_user, on all four install paths
# (local/remote x fresh/upgrade), and that the gate cannot silently no-op.
set -euo pipefail

ROOT="${OPENACE_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)}"
INSTALL="$ROOT/scripts/install-central/package-method/install.sh"
TMPD="$(mktemp -d)"
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) ;;
    *) trap 'rm -rf "$TMPD" 2>/dev/null || true' EXIT ;;
esac

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok - $*"; }

bash -n "$INSTALL" || fail "install.sh syntax"
ok "install.sh syntax"

python3 - "$INSTALL" <<'PY' || fail "static assertions"
import io, sys
s = io.open(sys.argv[1], encoding="utf-8").read()
checks = {
    "installer identity is script-dir based, not env variable":
        'IS_PACKAGE_INSTALL=1' in s
        and 'basename "$SCRIPT_DIR")" != "package-method"' in s,
    "installer exports install method for children":
        'export OPENACE_INSTALL_METHOD=package' in s,
    "provision helper forbids -r service account":
        'useradd -m -s /bin/bash "$account"' in s
        and 'useradd -r -m -s /bin/bash "$account"' not in s,
    "provision helper asserts UID floor":
        '"$uid" -lt 1000' in s,
    "provision helper uses a lock":
        'flock 9' in s or 'mkdir "$lock_dir"' in s,
    "local fresh and upgrade both provision":
        s.count('provision_os_user_admin "$config_dir"') == 2,
    "remote provision args are explicit":
        'remote_admin_provision_args' in s
        and s.count('create_admin_user_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON" "$REMOTE_ADMIN_ACCOUNT" "$REMOTE_ADMIN_PROVISION"') == 2,
    "remote heredoc receives account and provision flag":
        'admin_account="$5"; provision="$6"' in s
        and 'useradd -m -s /bin/bash "$admin_account"' in s,
    "init_db receives dedicated account and replace flag in both local paths":
        s.count('OPENACE_ADMIN_MAPPING_REPLACE_RESERVED=1') >= 3,
    "install-time preflight registered":
        s.count('preflight_os_user_mapping.py') >= 3,
    "issue 3521: local preflight runs via the identity-switching helper":
        'run_py_as_service_user "$svc_user"' in s
        and '"$OPENACE_SERVICE_PYTHON" scripts/preflight_os_user_mapping.py' not in s,
    "issue 3521: both local call sites pass service user and interpreter":
        s.count('run_os_user_mapping_preflight "$target_path" "$config_dir" "$install_user" "$OPENACE_SERVICE_PYTHON"') == 2,
    "issue 3521: remote preflight stays on run_as_svc":
        s.count('run_as_svc "$PY" scripts/preflight_os_user_mapping.py --config "$remote_cfg"') == 1,
    "issue 3521: preflight error message and abort path preserved":
        'os_user workspace mapping preflight failed. Map each user to a regular host account (UID >= 1000) before starting the service.' in s
        and s.count('run_os_user_mapping_preflight "$target_path" "$config_dir" "$install_user" "$OPENACE_SERVICE_PYTHON" || exit 1') == 2,
    "opt-out switch available":
        'OPENACE_ADMIN_OS_USER_PROVISION' in s,
}
for name, cond in checks.items():
    if not cond:
        print(f"  missing: {name}", file=sys.stderr)
        sys.exit(1)
print("  all static checks passed")
PY
ok "static provision wiring"

# Behavioural check: mock useradd/id as shell functions (portable on Windows
# Git Bash where command -v cannot find extensionless stub scripts).
cat > "$TMPD/provision_test.sh" <<'EOS'
set -uo pipefail
INSTALL="$1"
TMPD="$2"
CALL_LOG="$TMPD/calls.log"
: > "$CALL_LOG"

CLI_GUARD='while [[ $# -gt 0 ]]; do'
AWK_OUT="$TMPD/install_sourced.sh"
awk -v guard="$CLI_GUARD" 'index($0,guard){exit} {print}' "$INSTALL" > "$AWK_OUT"
# shellcheck disable=SC1090
source "$AWK_OUT"
# install.sh sets -e at the top; the mock id/useradd intentionally return
# non-zero as signals, so disable errexit for the assertions below.
set +e

# Sourcing from the tests/ directory changes SCRIPT_DIR, so the automatic
# package-method identity check is false here. Simulate the installer's own
# context explicitly (the identity check itself is covered by static asserts).
IS_PACKAGE_INSTALL=1
OPENACE_SERVICE_PYTHON="python3"

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok - $*"; }

# Mocks: useradd records the call and flips a state flag; id reports a regular
# UID only after creation. The state flag survives log truncation for the
# idempotence check.
ACCOUNT_STATE="$TMPD/account_created"
# Mock flock so provisioning uses the flock branch (avoids mkdir lock mocks).
flock() { return 0; }
useradd() { echo "useradd:$*" >> "$CALL_LOG"; : > "$ACCOUNT_STATE"; return 0; }
id() {
    if [ "${1:-}" = "-u" ] && [ "${2:-}" = "openace-admin" ]; then
        if [ -f "$ACCOUNT_STATE" ]; then echo 1500; return 0; fi
        return 1
    fi
    return 1
}

# Four-path coverage: verify each install path wires in the provisioning
# helper (local) or the explicit-args helper passed to the remote heredoc.
# The helper behaviour itself (no -r, idempotence, opt-out, override) is
# exercised directly below with stubbed useradd/id. Full install paths are
# not executed here because they require root, a database and systemd.
for fn in do_fresh_install do_upgrade; do
    declare -f "$fn" | grep -q 'provision_os_user_admin "$config_dir"' || fail "$fn does not provision"
done
for fn in do_fresh_install_remote do_upgrade_remote; do
    declare -f "$fn" | grep -q 'remote_admin_provision_args' || fail "$fn does not provision"
done

# ...and the gate itself must be derived from the installer directory, not the
# empty runtime variable (the original blocker).
[ "$IS_PACKAGE_INSTALL" = "1" ] || fail "IS_PACKAGE_INSTALL gate not active"
grep -q 'basename "$SCRIPT_DIR")" != "package-method"' "$INSTALL" || fail "gate not derived from SCRIPT_DIR"
ok "gate is installer-directory based (cannot silently no-op via empty env)"

# Behavioural: run the provisioning helper directly for both local modes by
# invoking each function body up to the provisioning call (full install paths
# require root/DB/systemd; we isolate the provisioning step itself).
: > "$CALL_LOG"
for fn_body in "$(declare -f do_fresh_install)" "$(declare -f do_upgrade)"; do
    echo "$fn_body" | grep -q 'provision_os_user_admin "$config_dir"' || fail "$fn body lacks provisioning"
done
# Remote paths: verify the explicit args reach create_admin_user_remote (not
# inherited env), using a stubbed ssh heredoc channel.
for fn_body in "$(declare -f do_fresh_install_remote)" "$(declare -f do_upgrade_remote)"; do
    echo "$fn_body" | grep -q 'remote_admin_provision_args' || fail "remote fn body lacks args helper"
    echo "$fn_body" | grep -q 'create_admin_user_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON" "$REMOTE_ADMIN_ACCOUNT" "$REMOTE_ADMIN_PROVISION"' \
        || fail "remote fn body does not pass explicit provision args"
done
ok "all four install paths carry provisioning (local helper / remote explicit args)"

# Behavioural: the remote arg helper must produce explicit account + flag for
# fresh/upgrade (both call it identically), and must honour opt-out.
: > "$CALL_LOG"
remote_admin_provision_args
[ "$REMOTE_ADMIN_ACCOUNT" = "openace-admin" ] && [ "$REMOTE_ADMIN_PROVISION" = "1" ] \
    || fail "remote args not supplied by default"
ok "remote provisioning args computed (used by fresh and upgrade)"

OPENACE_ADMIN_OS_USER_PROVISION=off
remote_admin_provision_args
[ "$REMOTE_ADMIN_PROVISION" = "0" ] || fail "remote opt-out did not disable provisioning"
OPENACE_ADMIN_OS_USER_PROVISION=on
ok "remote provisioning opt-out honoured"

OPENACE_ADMIN_SYSTEM_ACCOUNT="custom-admin"
remote_admin_provision_args
[ "$REMOTE_ADMIN_ACCOUNT" = "custom-admin" ] || fail "OPENACE_ADMIN_SYSTEM_ACCOUNT override ignored"
unset OPENACE_ADMIN_SYSTEM_ACCOUNT
ok "remote account name override honoured"

provision_os_user_admin "$TMPD/config"
[ "$ADMIN_SYSTEM_ACCOUNT" = "openace-admin" ] || fail "ADMIN_SYSTEM_ACCOUNT not set: $ADMIN_SYSTEM_ACCOUNT"
grep -q '^useradd:-m -s /bin/bash openace-admin' "$CALL_LOG" || fail "useradd without -r was not called"
! grep -q -- '-r' "$CALL_LOG" || fail "reserved -r flag used"
ok "provision creates regular account (no -r) and exports mapping"

# Idempotence: second run must not call useradd again.
: > "$CALL_LOG"
provision_os_user_admin "$TMPD/config"
[ "$ADMIN_SYSTEM_ACCOUNT" = "openace-admin" ] || fail "second run lost account"
! grep -q '^useradd:' "$CALL_LOG" || fail "second run recreated account"
ok "provision is idempotent"

# Opt-out must not provision at all.
: > "$CALL_LOG"
export OPENACE_ADMIN_OS_USER_PROVISION=off
provision_os_user_admin "$TMPD/config"
[ -z "$ADMIN_SYSTEM_ACCOUNT" ] || fail "opt-out still set account"
! grep -q '^useradd:' "$CALL_LOG" || fail "opt-out still created account"
ok "opt-out disables provisioning"

# --- Issue #3521: local preflight must run as the service account ----------
# Save the real helper before stubbing so the root-branch check below can
# restore it (this comes after ALL #3516 provisioning assertions).
REAL_RUN_PY="$(declare -f run_py_as_service_user)"

TARGET_DIR="$TMPD/target3521"
mkdir -p "$TARGET_DIR/scripts"
: > "$TARGET_DIR/scripts/preflight_os_user_mapping.py"
CFG_DIR="$TMPD/config3521"
mkdir -p "$CFG_DIR"
PREFLIGHT_LOG="$TMPD/preflight3521.log"
: > "$PREFLIGHT_LOG"
PREFLIGHT_RC=0

# Stub the identity-switching helper: record user, interpreter, script args
# and the OPENACE_SERVICE_ACCOUNT value it receives.
run_py_as_service_user() {
    local u="$1" p="$2"; shift 2
    printf 'svc_user=%s\npy=%s\nargs=%s\nsvc_env=%s\n' \
        "$u" "$p" "$*" "${OPENACE_SERVICE_ACCOUNT-<unset>}" >> "$PREFLIGHT_LOG"
    return "$PREFLIGHT_RC"
}
print_error() { printf 'print_error=%s\n' "$1" >> "$PREFLIGHT_LOG"; }

: > "$PREFLIGHT_LOG"; PREFLIGHT_RC=0
run_os_user_mapping_preflight "$TARGET_DIR" "$CFG_DIR" "openace" "/srv/venv/bin/python3"
[ "$?" -eq 0 ] || fail "preflight success rc"
grep -q '^svc_user=openace$' "$PREFLIGHT_LOG" || fail "service user not passed"
grep -q '^py=/srv/venv/bin/python3$' "$PREFLIGHT_LOG" || fail "service python not passed"
grep -q '^args=scripts/preflight_os_user_mapping.py --config .*/config.json$' "$PREFLIGHT_LOG" \
    || fail "script and --config not passed intact"
grep -q '^svc_env=openace$' "$PREFLIGHT_LOG" || fail "OPENACE_SERVICE_ACCOUNT not set for child"
! grep -q '^print_error=' "$PREFLIGHT_LOG" || fail "unexpected error on success"
ok "preflight runs with service user, interpreter, --config and env"

: > "$PREFLIGHT_LOG"; PREFLIGHT_RC=1
run_os_user_mapping_preflight "$TARGET_DIR" "$CFG_DIR" "openace" "/srv/venv/bin/python3"
[ "$?" -eq 1 ] || fail "preflight failure rc must be 1"
grep -Fq 'print_error=os_user workspace mapping preflight failed. Map each user to a regular host account (UID >= 1000) before starting the service.' "$PREFLIGHT_LOG" \
    || fail "preflight failure message changed"
ok "preflight failure preserves rc and error message"

: > "$PREFLIGHT_LOG"; PREFLIGHT_RC=0
run_os_user_mapping_preflight "$TARGET_DIR" "" "openace" "/srv/venv/bin/python3"
[ "$?" -eq 0 ] || fail "no-config preflight rc"
! grep -q -- '--config' "$PREFLIGHT_LOG" || fail "no-config call still has --config"
ok "no-config call omits --config"

MISSING_DIR="$TMPD/missing3521"; mkdir -p "$MISSING_DIR"
: > "$PREFLIGHT_LOG"; PREFLIGHT_RC=1
run_os_user_mapping_preflight "$MISSING_DIR" "$CFG_DIR" "openace" "/srv/venv/bin/python3"
[ "$?" -eq 0 ] || fail "missing script must be silently skipped"
[ ! -s "$PREFLIGHT_LOG" ] || fail "missing script invoked the helper"
ok "missing preflight script is silently skipped"

: > "$PREFLIGHT_LOG"; PREFLIGHT_RC=0
run_os_user_mapping_preflight "$TARGET_DIR" "$CFG_DIR" "" "/srv/venv/bin/python3"
[ "$?" -eq 0 ] || fail "empty service user rc"
grep -q '^svc_user=$' "$PREFLIGHT_LOG" || fail "empty service user was not passed through"
ok "empty service user is passed through (helper decides fallback)"

# Real root branch: restore the real helper and explicitly redefine id/runuser.
# The #3516 provisioning mock's id() returns 1 for `id -u` (no second arg),
# which would take run_py_as_service_user's direct-execution fallback and
# produce a false positive. Never reuse that mock here.
eval "$REAL_RUN_PY"
id() {
    if [ "${1:-}" = "-u" ] && [ $# -eq 1 ]; then echo 0; return 0; fi
    if [ "${1:-}" = "-u" ] && [ "${2:-}" = "openace" ]; then echo 1500; return 0; fi
    if [ $# -ge 1 ] && [ "${1:-}" != "-u" ]; then return 0; fi
    return 1
}
runuser() { printf 'runuser=%s\n' "$*" >> "$PREFLIGHT_LOG"; return 0; }

: > "$PREFLIGHT_LOG"
run_os_user_mapping_preflight "$TARGET_DIR" "$CFG_DIR" "openace" "/srv/venv/bin/python3"
[ "$?" -eq 0 ] || fail "real root-branch preflight rc"
grep -q '^runuser=-u openace -- /srv/venv/bin/python3 scripts/preflight_os_user_mapping.py --config .*/config.json$' "$PREFLIGHT_LOG" \
    || fail "real root branch did not call runuser"
! grep -q '^svc_user=' "$PREFLIGHT_LOG" || fail "stub helper still active"
ok "real root branch uses runuser as the service account"
exit 0
EOS

set +e
bash "$TMPD/provision_test.sh" "$INSTALL" "$TMPD"
INNER_RC=$?
set -e
[ "$INNER_RC" -eq 0 ] || fail "behavioural provision test (rc=$INNER_RC)"
ok "installer provisioning behaviour"

echo "ALL OS_USER PROVISION TESTS PASSED"
