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
useradd() { echo "useradd:$*" >> "$CALL_LOG"; : > "$ACCOUNT_STATE"; return 0; }
id() {
    if [ "${1:-}" = "-u" ] && [ "${2:-}" = "openace-admin" ]; then
        if [ -f "$ACCOUNT_STATE" ]; then echo 1500; return 0; fi
        return 1
    fi
    return 1
}

# Four-path equivalence at the helper level: the same provision function is
# called by local fresh/upgrade; remote uses an explicit args helper.
for fn in do_fresh_install do_upgrade; do
    declare -f "$fn" | grep -q 'provision_os_user_admin "$config_dir"' || fail "$fn does not provision"
done
for fn in do_fresh_install_remote do_upgrade_remote; do
    declare -f "$fn" | grep -q 'remote_admin_provision_args' || fail "$fn does not provision"
done
ok "all four install paths call provisioning"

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
exit 0
EOS

set +e
bash "$TMPD/provision_test.sh" "$INSTALL" "$TMPD"
INNER_RC=$?
set -e
[ "$INNER_RC" -eq 0 ] || fail "behavioural provision test (rc=$INNER_RC)"
ok "installer provisioning behaviour"

echo "ALL OS_USER PROVISION TESTS PASSED"
