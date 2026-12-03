# Installer regression tests for Issue #3503.
# Runs on a regular runner: no systemd, no PostgreSQL, no network.
set -euo pipefail

ROOT="${OPENACE_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)}"
INSTALL="$ROOT/scripts/install-central/package-method/install.sh"
PACKAGE="$ROOT/scripts/install-central/package-method/package.sh"
TMPD="$(mktemp -d)"
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*) ;;
    *) trap 'rm -rf "$TMPD"' EXIT ;;
esac

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok - $*"; }

# ---------------------------------------------------------------- static ----
bash -n "$INSTALL" || fail "install.sh syntax"
bash -n "$PACKAGE" || fail "package.sh syntax"
ok "shell syntax"

python3 - "$INSTALL" <<'PY' || fail "static assertions"
import io, sys
s = io.open(sys.argv[1], encoding="utf-8").read()
checks = {
    "dpkg direct-shell format": "dpkg-query -W -f='${Status}' python3-psycopg2" in s,
    "PYTHONPATH render in both web units": s.count("s|__PYTHONPATH__|$pg_pythonpath|g") == 2,
    "scheduler PYTHONPATH sync": "s|__PYTHONPATH__|$cs_pythonpath|g" in s
        and "cs_pythonpath=$(grep '^Environment=PYTHONPATH='" in s,
    "remote driver preparation in both flows": s.count('ensure_psycopg2_remote "$remote"') == 2,
    "compliant system package excludes binary wheel": s.count("PG_USE_SYSTEM_PACKAGE=1") >= 2
        and "psycopg2 already available for $py" in s
        and 'PG_USE_SYSTEM_PACKAGE=1\n        if ! verify_psycopg2_runtime' in s,
    "remote uses remote interpreter": 'do_fresh_install_remote() {' in s
        and "OPENACE_SERVICE_PYTHON" not in s[s.index('do_fresh_install_remote() {'):],
    "no broken remote pip command": "-m $OPENACE_REMOTE_PYTHON -m" not in s,
    "no unreachable elif pip branch": 'elif "$OPENACE_REMOTE_PYTHON" -m pip --version' not in s,
    "remote pip unified via heredoc": 'REMOTE_PY_DEPS' in s
        and s.count('install_python_deps_remote "$remote"') == 2
        and 'run_as_svc "$PY" -m pip install' in s,
    "remote pip runs as service account": s.count('run_as_svc "$PY" -m pip install') >= 6
        and s.count('run_as_svc "$py" -m pip install') >= 2
        and 'runuser -u "$user" --' in s,
    "remote config from remote home": "remote_cfg()" in s
        and 'ensure_psycopg2_remote "$remote" "$target_path" "$DEPLOY_USER" "$HOME' not in s,
    "remote binary wheel exclusion": "grep -v -e 'psycopg2-binary' -e 'psycogreen' requirements.txt" in s
        and 'OPENACE_PG_SYSTEM_OK=1' in s
        and 'remote_pg_ok' in s,
    "remote interpreter passed via quoted heredoc args": 'run_db_migrations_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON"' in s
        and 'PY="$4"' in s and 'PY="$3"' in s and 'run_as_svc "$PY"' in s,
    "portable shell escaping": 'shell_quote()' in s and "%q" not in s,
    "remote verification runs as service account": s.count('run_as_svc "$py" - <<\'PY\'') == 2
        and 'run_as_svc "$py" -c \'import sys; sys.exit(0 if sys.prefix' in s,
    "remote config via service account home": 'getent passwd "$user"' in s
        and 'remote_cfg() { printf' in s
        and 'db_type=$(run_as_svc "$py"' in s,
    "remote pip probe as service account": 'run_as_svc "$PY" -m pip --version' in s
        and 'current_minor="$(run_as_svc "$PY"' in s,
    "remote uninstall controlled": 'uninstall_conflicting_binary' in s
        and 'pip uninstall -y psycopg2-binary >/dev/null 2>&1 || true' not in s[
            s.index('ensure_psycopg2_remote() {'):s.index('install_python_deps_remote() {')],
    "remote DB chain runs as service account": s.count('init_db_schema_remote "$remote"') == 1
        and s.count('run_db_migrations_remote "$remote"') == 1
        and s.count('create_admin_user_remote "$remote"') == 2
        and 'run_as_svc "$PY" scripts/check_min_revision.py' in s
        and 'run_as_svc "$PY" -m alembic upgrade head' in s
        and 'run_as_svc "$PY" scripts/verify_schema_integrity.py' in s
        and 'export OPENACE_SYSTEM_ACCOUNT="$deploy_user"' in s
        and 'run_as_svc "$PY" scripts/init_db.py' in s,
    "no direct remote python DB execution": not [
        l for l in s[s.index('do_fresh_install_remote() {'):].splitlines()
        if 'OPENACE_REMOTE_PYTHON' in l
        and not any(f in l for f in ('init_db_schema_remote', 'run_db_migrations_remote', 'create_admin_user_remote'))
    ],
    "remote DB config via service account home": 'getent passwd "$user"' in s
        and 'db_type="$(run_as_svc "$PY"' in s
        and 'expanduser(\'~/.open-ace' not in s[s.index('init_db_schema_remote() {'):s.index('do_fresh_install_remote() {')],
    "no eval for remote db password": 'eval "$(run_as_svc' not in s
        and 'repr(u.password' not in s
        and "read -r -d '' db_part" in s
        and '"${#db_parts[@]}" -ne 5' in s,
    "DB chain uses service user helper": 'run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON"' in s,
    "no sqlite schema on bare python3": 'python3 -c "import sqlite3' not in s,
    "no bare which in ExecStart rewrite": "ExecStart=$(which python3)" not in s,
    "no broad pkill": "pkill -u \"$DEPLOY_USER\" -f" not in s,
    "NUL flag write": "printf '%s\\0' \"$1\" >> \"$PG_CLI_ARGS_FILE\"" in s,
    "replay function readonly": "readonly -f replay_pg_cli_flags" in s,
    "three-segment version regex": r'(\d+)\.(\d+)\.(\d+)' in s,
    "libpq link probe": "-lpq" in s,
    "source build fail-fast": "refusing to fall back to a binary wheel" in s,
    "local version check uses service account": s.count('run_py_as_service_user "$user" "$py" - <<\'PY\'') == 2
        and 'pg_driver_version_ok() {' in s
        and 'pg_driver_version_ok "$py" "$user"' in s,
    "rpm query pins C locale and queryformat": 'LC_ALL=C rpm -q --whatrequires' in s
        and r"--qf='%{NAME}\n'" in s,
    "apt query pins C locale": 'LC_ALL=C apt-get -s remove' in s,
    "apt awk prints all fields": 'for(i=1;i<=NF;i++) print $i' in s
        and 'f && /^[[:space:]]/{print $1}' not in s,
    "min revision check wrapped and classified": s.count('scripts/check_min_revision.py') == 6
        and s.count('run_min_revision_check') >= 6
        and 'print_error "Database revision is below the minimum supported starting point' not in s
        and "echo 'ERROR: database revision is below the minimum supported starting point" not in s,
    "local helper captures rc under set -e": 'if ( cd "$workdir" && "$@" ); then' in s,
    "heredoc helpers capture rc under set -e": s.count('if "$@"; then') == 2,
    "service account env prefix preserved": 'export OPENACE_SYSTEM_ACCOUNT="$install_user"; run_min_revision_check' in s,
}
for name, passed in checks.items():
    if not passed:
        print("missing: " + name, file=sys.stderr)
        sys.exit(1)
PY
ok "static assertions"

python3 - "$ROOT/scripts/open-ace.service" "$ROOT/scripts/openace-scheduler.service" <<'PY' || fail "service templates"
import io, sys
for path in sys.argv[1:]:
    if "Environment=PYTHONPATH=__PYTHONPATH__" not in io.open(path, encoding="utf-8").read():
        print("missing PYTHONPATH placeholder in " + path, file=sys.stderr)
        sys.exit(1)
PY
ok "service templates"

if command -v shellcheck >/dev/null 2>&1; then
    sed -n '/^replay_pg_cli_flags()/,/^}/p' "$INSTALL" > "$TMPD/funcs.sh"
    # SC2034 is expected: the extracted snippet defines opt-ins consumed by the
    # rest of install.sh, which is not part of this isolated file.
    shellcheck -e SC2034 -s bash "$TMPD/funcs.sh" || fail "shellcheck on extracted functions"
    ok "shellcheck (new functions only)"
else
    ok "shellcheck not installed (skipped)"
fi

# ------------------------------------------------ version parsing -----------
python3 - <<'PY' || fail "version parsing"
import re
def check(v, want):
    m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", v)
    if not m:
        got = False
    else:
        p = tuple(int(g) for g in m.groups())
        got = (2, 9, 12) <= p < (3, 0)
    assert got == want, (v, got, want)
check("2.9.12 (dt dec pq3 ext lo64)", True)
check("2.9.12.dev0", True)
check("2.9.11", False)
check("2.8.6", False)
check("3.0.0", False)
PY
ok "three-segment version parsing"

# --------------------------------------------- function-level replay -------
sed -n '/^replay_pg_cli_flags()/,/^}/p' "$INSTALL" > "$TMPD/funcs.sh"
cat > "$TMPD/pollution.conf" <<'EOF'
OPENACE_PG_CLI_ARGS=(--pg-driver-allow-binary-wheel --pg-driver-isolated-target)
OPENACE_PG_BINARY_OPT_IN=1
OPENACE_PG_ISOLATED_OPT_IN=1
OPENACE_PG_REMOVE_EXISTING_OPT_IN=1
OPENACE_PYTHON_PG_ALLOW_BINARY_WHEEL=yes
OPENACE_PYTHON_PG_ISOLATED_TARGET=yes
EOF
ARGS="$TMPD/cli.args"
: > "$ARGS"

make_runner() {
    cat > "$TMPD/runner.sh" <<EOF
set -e
source "$TMPD/funcs.sh"
PG_CLI_ARGS_FILE="$ARGS"
readonly PG_CLI_ARGS_FILE
source "$TMPD/pollution.conf"
replay_pg_cli_flags
printf '%s %s %s\n' "\$OPENACE_PG_BINARY_OPT_IN" "\$OPENACE_PG_ISOLATED_OPT_IN" "\$OPENACE_PG_REMOVE_EXISTING_OPT_IN"
EOF
}

make_runner
out="$(bash "$TMPD/runner.sh")" || fail "negative fixture exited non-zero"
[ "$out" = "0 0 0" ] || fail "negative fixture expected 0 0 0, got $out"
ok "config pollution negative case (exit 0, 0 0 0)"

printf '%s\0' '--pg-driver-allow-binary-wheel' > "$ARGS"
make_runner
out="$(bash "$TMPD/runner.sh")" || fail "positive fixture exited non-zero"
[ "$out" = "1 0 0" ] || fail "positive fixture expected 1 0 0, got $out"
ok "CLI flag positive case (exit 0, 1 0 0)"

# ------------------------------------------------------ fail-closed ---------
set +e
out="$(bash -c 'set -e; f="'"$TMPD"'/readonly"; : > "$f"; PG_CLI_ARGS_FILE="$f"; readonly PG_CLI_ARGS_FILE; PG_CLI_ARGS_FILE=/forged; echo SHOULD_NOT_REACH' 2>"$TMPD/ro.err")"
code=$?
set -e
[ "$code" -ne 0 ] || fail "readonly assignment should fail"
echo "$out" | grep -q 'SHOULD_NOT_REACH' && fail "readonly assignment reached following statement"
grep -qi 'readonly' "$TMPD/ro.err" || fail "readonly error message missing"
ok "readonly path assignment fail-closed (exit $code)"

set +e
out="$(bash -c 'set -e; f="'"$TMPD"'/fn"; : > "$f"; PG_CLI_ARGS_FILE="$f"; replay_pg_cli_flags() { :; }; readonly -f replay_pg_cli_flags; replay_pg_cli_flags() { :; }; echo SHOULD_NOT_REACH' 2>"$TMPD/fn.err")"
code=$?
set -e
[ "$code" -ne 0 ] || fail "readonly function redefinition should fail"
echo "$out" | grep -q 'SHOULD_NOT_REACH' && fail "readonly function redefinition reached following statement"
ok "readonly function redefinition fail-closed (exit $code)"

# -------------------------------------------------- NUL / spaces / trap ----
printf '%s\0' 'flag with spaces' > "$ARGS"
read_back=""
while IFS= read -r -d '' a; do read_back="$a"; done < "$ARGS"
[ "$read_back" = "flag with spaces" ] || fail "NUL read-back lost spaces"
ok "NUL separated read-back with spaces"

: > "$ARGS"
while IFS= read -r -d '' a; do fail "empty file yielded an argument"; done < "$ARGS"
ok "empty CLI args file"

grep -q 'chmod 600 "$PG_CLI_ARGS_FILE"' "$INSTALL" || fail "missing chmod 600 on CLI args file"
grep -q "trap 'rm -f \"\$PG_CLI_ARGS_FILE\"' EXIT" "$INSTALL" || fail "missing EXIT trap cleanup"
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*)
        ok "EXIT trap runtime check skipped on Windows host"
        ;;
    *)
        TRAPFILE="$TMPD/trapfile"
        : > "$TRAPFILE"
        bash -c 'f="$1"; trap "rm -f \"$f\"" EXIT; :' _ "$TRAPFILE"
        [ ! -e "$TRAPFILE" ] || fail "EXIT trap did not remove the temp file"
        ok "EXIT trap cleanup"
        ;;
esac
ok "CLI args file mode 0600 declaration"

# ------------------------------------------------ dpkg-query context -------
if command -v dpkg-query >/dev/null 2>&1; then
    status="$(dpkg-query -W -f='${Status}' bash 2>/dev/null || true)"
    echo "$status" | grep -q '^install ok installed$' || fail "dpkg-query format string not honored"
    ok "dpkg-query direct-shell format string"
else
    ok "dpkg-query unavailable (context assertion covered statically)"
fi

# ------------------------ remote db password round-trip (no eval) ----------
python3 - "$INSTALL" "$TMPD" <<'PY' || fail "remote db password parser extraction"
import io, os, sys
s = io.open(sys.argv[1], encoding="utf-8").read()
d = sys.argv[2]
marker = "done < <(run_as_svc \"$PY\" -c '\n"
a = s.index(marker) + len(marker)
b = s.index("\n' \"$db_url\")", a)
io.open(os.path.join(d, "dbparse.py"), "w", encoding="utf-8", newline="\n").write(s[a:b])
hm = "<<'REMOTE_DB_SCHEMA'\n"
a2 = s.index(hm) + len(hm)
b2 = s.index("\nREMOTE_DB_SCHEMA\n", a2)
io.open(os.path.join(d, "remote-schema.sh"), "w", encoding="utf-8", newline="\n").write(s[a2:b2])
PY
bash -n "$TMPD/remote-schema.sh" || fail "remote schema heredoc syntax"
ok "remote schema init heredoc is valid shell"

check_db_password() {
    local pw="$1" label="$2" url out=() part
    url="$(python3 -c 'import sys,urllib.parse; print("postgresql://service:" + urllib.parse.quote(sys.argv[1], safe="") + "@db:5432/app")' "$pw")"
    while IFS= read -r -d '' part; do out+=("$part"); done < <(python3 "$TMPD/dbparse.py" "$url")
    [ "${#out[@]}" -eq 5 ] || fail "$label: expected 5 fields, got ${#out[@]}"
    [ "${out[0]}" = "db" ] || fail "$label: host mismatch"
    [ "${out[1]}" = "5432" ] || fail "$label: port mismatch"
    [ "${out[2]}" = "app" ] || fail "$label: db name mismatch"
    [ "${out[3]}" = "service" ] || fail "$label: user mismatch"
    [ "${out[4]}" = "$pw" ] || fail "$label: password round-trip mismatch"
    ok "remote db password round-trip: $label"
}

check_db_password "plain" "plain"
check_db_password "only'single" "single quote"
check_db_password 'only"double' "double quote"
check_db_password "a'b\"c" "both quotes"
check_db_password "with space" "space"
check_db_password 'back\slash' "backslash"
check_db_password $'line\nbreak' "newline"
check_db_password $'mix\'e"d\\ \nline' "combined specials"

# ----------------------------------------- Issue #3506 regression ---------
sed -n '/^pg_driver_version_ok() {/,/^}/p' "$INSTALL" > "$TMPD/pg_driver_funcs.sh"
[ -s "$TMPD/pg_driver_funcs.sh" ] || fail "cannot extract pg_driver_version_ok"
source "$TMPD/pg_driver_funcs.sh"
sed -n '/^pg_pkg_remove_safe() {/,/^}/p' "$INSTALL" > "$TMPD/pg_pkg_funcs.sh"
[ -s "$TMPD/pg_pkg_funcs.sh" ] || fail "cannot extract pg_pkg_remove_safe"
source "$TMPD/pg_pkg_funcs.sh"

fake_py() {
    # Drain the heredoc, then report a compliant driver only when the helper
    # has injected the service-account marker (user site-packages visibility).
    cat >/dev/null 2>&1 || true
    [ "${OPENACE_TEST_SVC_MARK:-0}" = 1 ] && return 0
    return 1
}

run_py_as_service_user() {
    local user="$1" py="$2"; shift 2
    OPENACE_TEST_SVC_MARK=1 "$py" "$@"
}
if pg_driver_version_ok fake_py svc_account; then
    ok "version check sees driver only visible to service account"
else
    fail "version check must run as service account"
fi

run_py_as_service_user() {
    local user="$1" py="$2"; shift 2
    "$py" "$@"
}
if pg_driver_version_ok fake_py svc_account; then
    fail "negative control: direct execution must be detected as failure"
fi
ok "negative control detects direct-execution regression"

print_warning() { printf 'WARN:%s\n' "$*" >&2; }
unset LC_ALL

dnf() { :; }
rpm() {
    if [ "${LC_ALL:-}" = C ]; then
        case "${PGTEST_RPM_MODE:-none}" in
            dep) printf '%s\n' 'reverse-dep-package' ;;
            *)   printf '%s\n' 'no package requires python3-psycopg2' ;;
        esac
    else
        printf '%s\n' '没有软件包需要 python3-psycopg2'
    fi
}

PGTEST_RPM_MODE=none
if out="$(pg_pkg_remove_safe 2>&1)"; then
    case "$out" in *Refusing*) fail "rpm no-dependency case was refused: $out";; esac
    ok "rpm localized sentinel not treated as reverse dependency"
else
    fail "rpm no-dependency case must return 0, got: $out"
fi

PGTEST_RPM_MODE=dep
if out="$(pg_pkg_remove_safe 2>&1)"; then
    fail "rpm real reverse dependency must return 1"
else
    case "$out" in *reverse-dep-package*) ;; *) fail "missing rpm refusal warning: $out";; esac
    ok "rpm real reverse dependency returns 1"
fi

unset -f dnf rpm yum
apt-get() {
    if [ "${LC_ALL:-}" = C ]; then
        printf '%s\n' 'The following packages will be REMOVED:' "$PGTEST_APT_PAYLOAD" '' \
            '0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.'
    else
        printf '%s\n' '下列软件包将被移除：' "$PGTEST_APT_PAYLOAD" '' \
            '0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.'
    fi
}

PGTEST_APT_PAYLOAD='  python3-psycopg2 reverse-dep-package'
if out="$(pg_pkg_remove_safe 2>&1)"; then
    fail "apt single-line multi-package must return 1 (print \$1 would return 0)"
else
    case "$out" in *reverse-dep-package*) ;; *) fail "missing apt refusal warning: $out";; esac
    ok "apt single-line multi-package returns 1"
fi

PGTEST_APT_PAYLOAD='  python3-psycopg2'
if out="$(pg_pkg_remove_safe 2>&1)"; then
    case "$out" in *Refusing*) fail "apt single-package case was refused: $out";; esac
    ok "apt only system package returns 0"
else
    fail "apt single-package case must return 0, got: $out"
fi

# ------------------------ Issue #3508 error-classification stubs -----------
python3 - "$INSTALL" "$TMPD" <<'PY' || fail "extract min revision helpers"
import io, os, sys
s = io.open(sys.argv[1], encoding="utf-8").read()
d = sys.argv[2]
marker = "run_min_revision_check() {\n"
parts = s.split(marker)
if len(parts) < 4:
    sys.exit("expected local + two heredoc helpers")

def close(body):
    return body[:body.index("\n}\n") + 3]

io.open(os.path.join(d, "local_minrev_helper.sh"), "w", encoding="utf-8", newline="\n").write(
    marker + close(parts[1]))
io.open(os.path.join(d, "remote_minrev_helper.sh"), "w", encoding="utf-8", newline="\n").write(
    marker + close(parts[2]))
PY
bash -n "$TMPD/local_minrev_helper.sh" || fail "local helper syntax"
bash -n "$TMPD/remote_minrev_helper.sh" || fail "remote helper syntax"
ok "min revision helpers extracted"

cat > "$TMPD/local_runner.sh" <<EOF
set -e
print_error() { printf 'ERR:%s\\n' "\$*" >&2; }
print_info() { printf 'INFO:%s\\n' "\$*" >&2; }
source "$TMPD/local_minrev_helper.sh"
fake_check() {
    printf '%s\\n' 'STDOUT_MARK'
    printf '%s\\n' 'STDERR_MARK' >&2
    return "\$FAKE_RC"
}
run_min_revision_check "\$PWD" fake_check
EOF

cat > "$TMPD/remote_runner.sh" <<EOF
set -e
source "$TMPD/remote_minrev_helper.sh"
fake_check() {
    printf '%s\\n' 'STDOUT_MARK'
    printf '%s\\n' 'STDERR_MARK' >&2
    return "\$FAKE_RC"
}
run_min_revision_check fake_check
EOF

run_case() {
    local runner="$1" want_rc="$2"
    set +e
    HELPER_OUT="$(FAKE_RC="$want_rc" bash "$runner" 2>&1)"
    HELPER_RC=$?
    set -e
}

run_case "$TMPD/local_runner.sh" 1
[ "$HELPER_RC" -eq 1 ] || fail "rc=1 helper returned $HELPER_RC"
case "$HELPER_OUT" in *"Database schema is incompatible"*) ;; *) fail "rc=1 missing incompatibility message: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"Restore a known-healthy backup"*) ;; *) fail "rc=1 missing backup hint: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"STDOUT_MARK"*) ;; *) fail "rc=1 lost stdout: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"STDERR_MARK"*) ;; *) fail "rc=1 lost stderr: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"failed to execute"*) fail "rc=1 must not report execution failure: $HELPER_OUT";; esac
ok "rc=1 classified as schema incompatibility with output passthrough"

for want_rc in 2 127; do
    run_case "$TMPD/local_runner.sh" "$want_rc"
    [ "$HELPER_RC" -eq "$want_rc" ] || fail "rc=$want_rc helper returned $HELPER_RC"
    case "$HELPER_OUT" in *"failed to execute (exit $want_rc)"*) ;; *) fail "rc=$want_rc missing execution message: $HELPER_OUT";; esac
    case "$HELPER_OUT" in *"service account Python interpreter"*) ;; *) fail "rc=$want_rc missing dependency hint: $HELPER_OUT";; esac
    case "$HELPER_OUT" in *"STDOUT_MARK"*) ;; *) fail "rc=$want_rc lost stdout: $HELPER_OUT";; esac
    case "$HELPER_OUT" in *"STDERR_MARK"*) ;; *) fail "rc=$want_rc lost stderr: $HELPER_OUT";; esac
    case "$HELPER_OUT" in *"Restore a known-healthy backup"*) fail "rc=$want_rc must not suggest backup restore: $HELPER_OUT";; esac
    case "$HELPER_OUT" in *"below the minimum supported starting point"*) fail "rc=$want_rc must not claim below baseline: $HELPER_OUT";; esac
    ok "rc=$want_rc classified as execution failure with output passthrough"
done

run_case "$TMPD/remote_runner.sh" 2
[ "$HELPER_RC" -eq 2 ] || fail "remote helper returned $HELPER_RC"
case "$HELPER_OUT" in *"database revision check failed to execute"*) ;; *) fail "remote helper missing execution message: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"baseline lineage"*) fail "remote helper must not suggest backup restore: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"STDOUT_MARK"*) ;; *) fail "remote helper lost stdout: $HELPER_OUT";; esac
case "$HELPER_OUT" in *"STDERR_MARK"*) ;; *) fail "remote helper lost stderr: $HELPER_OUT";; esac
ok "remote heredoc helper classifies execution failure"

echo "ALL INSTALLER REGRESSION CHECKS PASSED"
