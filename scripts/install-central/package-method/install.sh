#!/bin/bash
#
# Open ACE - AI Computing Explorer - Installation Script
#
# This script installs or upgrades Open ACE.
# Supports both local installation and remote deployment via SSH.
#
# Usage:
#   ./install.sh                      # Interactive mode
#   ./install.sh --config install.conf  # Use config file
#   ./install.sh --help               # Show help
#

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# SOURCE_DIR should be the package root (where cli.py, server.py, etc. are located)
# Package structure: package_root/scripts/install-central/package-method/install.sh
# So we need to go up 3 levels from SCRIPT_DIR to reach package_root
# SCRIPT_DIR = scripts/install-central/package-method
# LEVEL 1 up = scripts/install-central
# LEVEL 2 up = scripts
# LEVEL 3 up = package_root (where server.py, cli.py are)
SOURCE_DIR="$(cd "$SCRIPT_DIR/../../.." && pwd)"

# Issue #3516: reliable installer-identity flag. OPENACE_INSTALL_METHOD is
# only written into the systemd unit at install time, so it is empty inside
# the installer process itself; never use it as an installer-side gate.
IS_PACKAGE_INSTALL=1
if [ "$(basename "$SCRIPT_DIR")" != "package-method" ]; then
    IS_PACKAGE_INSTALL=0
fi
# Export for child processes (preflight / init_db) while keeping the systemd
# unit's own OPENACE_INSTALL_METHOD writing logic unchanged.
export OPENACE_INSTALL_METHOD=package
# Default admin's dedicated regular (UID >= 1000) workspace account. Off by
# explicit opt-out only: a default package install must produce a usable
# workspace mapping under os_user isolation.
OPENACE_ADMIN_OS_USER_PROVISION="${OPENACE_ADMIN_OS_USER_PROVISION:-on}"
ADMIN_SYSTEM_ACCOUNT=""

# Validate SOURCE_DIR - must contain server.py or cli.py
validate_source_dir() {
    if [ ! -f "$SOURCE_DIR/server.py" ] && [ ! -f "$SOURCE_DIR/cli.py" ]; then
        print_error "SOURCE_DIR is invalid: $SOURCE_DIR"
        print_error "Expected to find server.py or cli.py in package root"
        print_info "Please ensure you're running install.sh from a valid Open ACE package"
        print_info "Current SCRIPT_DIR: $SCRIPT_DIR"
        exit 1
    fi
    print_info "Source directory validated: $SOURCE_DIR"
}

# Default values
CONFIG_FILE=""
INSTALL_MODE=""  # "local" or "deploy"
DO_UPGRADE="no"  # Set to "yes" when upgrade is detected and confirmed in interactive_config
EXISTING_CONFIG_PATH=""  # Path to existing installation's config.json (for database config reuse)

# Deployment settings (for both local and deploy modes)
DEPLOY_HOST=""        # Empty for local mode, required for deploy mode
DEPLOY_USER=""        # Will be set after checking for openace user
DEPLOY_PATH=""        # Will be set based on DEPLOY_USER

# ============================================================================
# Python Version Check
# ============================================================================

# Check Python version (Open ACE requires Python >= 3.10)
check_python_version() {
    if ! command -v python3 &>/dev/null; then
        print_error "Python 3 is not installed"
        print_info "Open ACE requires Python 3.10 or later"
        print_info ""
        print_info "On CentOS/RHEL 7, install Python 3.10 manually or use a newer OS release"
        print_info ""
        print_info "On Ubuntu/Debian:"
        print_info "  apt install python3.10 python3.10-venv python3.10-dev"
        exit 1
    fi

    local python_version=$(python3 -c "import sys; print(sys.version_info.major * 100 + sys.version_info.minor)")

    if [ "$python_version" -lt 310 ]; then
        local actual_version=$(python3 --version 2>&1 | head -1)
        print_error "Python version too old: $actual_version"
        print_error "Open ACE requires Python 3.10 or later"
        print_info ""
        print_info "On CentOS/RHEL 7, install Python 3.10 manually or use a newer OS release"
        print_info ""
        print_info "On Rocky Linux 8/9 or RHEL 8/9:"
        print_info "  dnf install python3.10 python3.10-pip"
        print_info "  alternatives --set python3 /usr/bin/python3.10"
        print_info ""
        print_info "On Ubuntu/Debian:"
        print_info "  apt install python3.10 python3.10-venv python3.10-dev"
        print_info "  update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.10 1"
        exit 1
    fi

    local actual_version=$(python3 --version 2>&1 | head -1)
    print_success "Python version: $actual_version (OK)"
}

# Check Python version compatibility for offline installation
# Warns if current Python version may not be in vendor wheels
check_python_version_for_offline() {
    # Only check when vendor directory exists (offline installation scenario)
    if [ ! -d "$SOURCE_DIR/vendor" ] || [ ! "$(ls -A "$SOURCE_DIR/vendor" 2>/dev/null)" ]; then
        return 0
    fi

    local current_minor=$(python3 -c "import sys; print(sys.version_info.minor)" 2>/dev/null)

    # Infer supported versions from vendor directory
    # Note: tr '\n' ' ' converts newlines to spaces for exact grep match
    local supported_versions=$(ls "$SOURCE_DIR/vendor"/*.whl 2>/dev/null \
        | grep -o 'cp3[0-9][0-9]*' \
        | sort -u \
        | sed 's/cp3/3./' \
        | tr '\n' ' ')

    # Exact match: add spaces around version string to avoid partial matches
    if [ -n "$supported_versions" ] && ! echo " $supported_versions " | grep -q " 3\.$current_minor "; then
        print_warning "当前 Python 版本 3.$current_minor 可能不在离线包支持范围内"
        print_info "离线包支持的版本: $supported_versions"
        print_info "安装时将从 PyPI 在线下载缺失的依赖包"
    fi
}

# Check Python version on remote system
check_python_version_remote() {
    local remote="$1"

    if ! ssh "$remote" "command -v python3 &>/dev/null"; then
        print_error "Python 3 is not installed on $remote"
        print_info "Open ACE requires Python 3.10 or later"
        return 1
    fi

    local python_version=$(ssh "$remote" "python3 -c \"import sys; print(sys.version_info.major * 100 + sys.version_info.minor)\"")

    if [ "$python_version" -lt 310 ]; then
        local actual_version=$(ssh "$remote" "python3 --version 2>&1 | head -1")
        print_error "Python version too old on $remote: $actual_version"
        print_error "Open ACE requires Python 3.10 or later"
        return 1
    fi

    local actual_version=$(ssh "$remote" "python3 --version 2>&1 | head -1")
    print_success "Python version on $remote: $actual_version (OK)"
    return 0
}



# ============================================================================
# Issue #3503: service interpreter resolution
# ============================================================================

# Resolve the exact interpreter that the systemd unit uses (or will use).
resolve_service_python() {
    if [ -n "$OPENACE_SERVICE_PYTHON" ]; then
        return 0
    fi
    local unit="" py=""
    if command -v systemctl >/dev/null 2>&1 && systemctl cat open-ace.service >/dev/null 2>&1; then
        unit=$(systemctl show open-ace.service -p FragmentPath --value 2>/dev/null)
        [ -n "$unit" ] && [ -f "$unit" ] || unit="/etc/systemd/system/open-ace.service"
    fi
    if [ -n "$unit" ] && [ -f "$unit" ]; then
        py=$(grep '^ExecStart=' "$unit" | tail -1 | sed -E 's/^ExecStart=([^ ]+) .*/\1/')
    fi
    if [ -z "$py" ]; then
        py=$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)
    fi
    if [ -z "$py" ] || [ ! -x "$py" ]; then
        print_error "Cannot resolve the service Python interpreter (Issue #3503)"
        exit 1
    fi
    local pyver
    pyver=$("$py" -c "import sys; print(sys.version_info.major * 100 + sys.version_info.minor)" 2>/dev/null || echo 0)
    if [ "$pyver" -lt 310 ]; then
        print_error "Service Python interpreter is older than 3.10: $py"
        exit 1
    fi
    OPENACE_SERVICE_PYTHON="$py"
    print_info "Service Python interpreter: $py"
}

# Same resolution on a remote host, derived from its installed unit when present.
resolve_service_python_remote() {
    local remote="$1" py
    py=$(ssh "$remote" 'f=$(systemctl show open-ace.service -p FragmentPath --value 2>/dev/null); if [ -n "$f" ] && [ -f "$f" ]; then grep "^ExecStart=" "$f" | tail -1 | sed -E "s/^ExecStart=([^ ]+) .*/\1/"; else command -v python3 || command -v python; fi' 2>/dev/null || true)
    [ -n "$py" ] || py=$(ssh "$remote" "command -v python3 || command -v python" 2>/dev/null || true)
    if [ -z "$py" ]; then
        print_error "Cannot resolve the service Python interpreter on remote (Issue #3503)"
        return 1
    fi
    OPENACE_REMOTE_PYTHON="$py"
}

# Portable single-quote escaping for /bin/sh.  Bash's ANSI-C quoting form is
# not understood by /bin/sh, so never use it for su -s /bin/sh commands.
shell_quote() {
    printf "'"
    printf '%s' "$1" | sed "s/'/'\\''/g"
    printf "'"
}

# Run a Python command as the service account with an explicit interpreter.
run_py_as_service_user() {
    local user="$1"; shift
    local py="$1"; shift
    if [ "$(id -u)" -eq 0 ] && [ -n "$user" ] && [ "$user" != "root" ] && id "$user" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$user" -- "$py" "$@"
        else
            local quoted="" a
            for a in "$py" "$@"; do quoted="$quoted $(shell_quote "$a")"; done
            su -s /bin/sh "$user" -c "$quoted"
        fi
    else
        "$py" "$@"
    fi
}

# Stop a no-systemd (nohup) server by PID file and listening port, never by a
# 'python3.*server.py' pattern (custom interpreters do not match).
stop_nohup_server() {
    local port="$1" user="$2" target="$3" pid_file="$3/logs/server.pid"
    local pids="" pid owner cmd d
    if [ -f "$pid_file" ]; then
        pid=$(cat "$pid_file" 2>/dev/null || true)
        case "$pid" in ''|*[!0-9]*) ;; *) pids="$pid";; esac
    fi
    if [ "$(id -u)" -eq 0 ]; then
        pids="$pids $(ss -tlnp 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u)"
    else
        for d in /proc/[0-9]*; do
            cmd=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null || true)
            case "$cmd" in *"$target/server.py"*) pids="$pids ${d##*/}";; esac
        done
    fi
    for pid in $(echo "$pids" | tr ' ' '\n' | sort -u); do
        [ -z "$pid" ] && continue
        owner=$(ps -o user= -p "$pid" 2>/dev/null | tr -d ' ' || true)
        [ "$owner" = "$user" ] || continue
        cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
        case "$cmd" in *"$target/server.py"*) kill "$pid" 2>/dev/null || true;; esac
    done
    sleep 2
    if ss -tln 2>/dev/null | grep -q ":$port "; then return 1; fi
    return 0
}

# --- psycopg2 driver helpers (Issue #3503) ---------------------------------
# Version check uses three numeric segments; psycopg2.__version__ looks like
# "2.9.12 (dt dec pq3 ext lo64)", so only the leading numbers are compared.
pg_driver_version_ok() {
    local py="$1" user="$2"
    run_py_as_service_user "$user" "$py" - <<'PY' >/dev/null 2>&1
import re, sys
try:
    import psycopg2
except Exception:
    sys.exit(1)
m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", psycopg2.__version__)
if not m:
    sys.exit(1)
parts = tuple(int(g) for g in m.groups())
sys.exit(0 if (2, 9, 12) <= parts < (3, 0) else 1)
PY
}

pg_driver_is_venv() {
    "$1" -c "import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)" >/dev/null 2>&1
}

pg_driver_is_distro_python() {
    "$1" -c "import sys; p = sys.prefix; sys.exit(0 if p == '/usr' or p.startswith('/usr/') else 1)" >/dev/null 2>&1
}

# Direct-shell context: ${Status} must not be escaped here.
pg_pkg_installed() {
    if command -v rpm >/dev/null 2>&1; then
        rpm -q python3-psycopg2 >/dev/null 2>&1
    elif command -v dpkg-query >/dev/null 2>&1; then
        dpkg-query -W -f='${Status}' python3-psycopg2 2>/dev/null | grep -q '^install ok installed$'
    else
        return 1
    fi
}

# Return 0 only when removing the system package will not cascade.
pg_pkg_remove_safe() {
    if command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
        local rev
        rev=$(LC_ALL=C rpm -q --whatrequires --qf='%{NAME}\n' python3-psycopg2 2>/dev/null \
            | grep -v '^no package requires' | sed '/^$/d' || true)
        if [ -n "$rev" ]; then
            print_warning "Refusing to remove python3-psycopg2; required by: $rev"
            return 1
        fi
        return 0
    elif command -v apt-get >/dev/null 2>&1; then
        local removed
        removed=$(LC_ALL=C apt-get -s remove python3-psycopg2 2>/dev/null \
            | awk '/^The following packages will be REMOVED:/{f=1;next} f && !/^[[:space:]]/{f=0} f && /^[[:space:]]/{for(i=1;i<=NF;i++) print $i}')
        if [ -n "$removed" ] && [ "$removed" != "python3-psycopg2" ]; then
            print_warning "Refusing to remove python3-psycopg2; apt would also remove: $removed"
            return 1
        fi
        return 0
    fi
    return 1
}

pg_pkg_remove_system() {
    if command -v dnf >/dev/null 2>&1; then
        dnf remove -y --setopt=clean_requirements_on_remove=False python3-psycopg2
    elif command -v yum >/dev/null 2>&1; then
        yum remove -y python3-psycopg2
    elif command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get remove -y --no-autoremove python3-psycopg2
    else
        return 1
    fi
}

# Detect a usable libpq build environment, including the linkable library.
detect_pg_build_env() {
    local pg_cfg inc libdir cc
    pg_cfg=$(command -v pg_config 2>/dev/null) || return 1
    inc=$("$pg_cfg" --includedir 2>/dev/null) || return 1
    [ -f "$inc/libpq-fe.h" ] || return 1
    libdir=$("$pg_cfg" --libdir 2>/dev/null) || return 1
    cc=$(command -v gcc 2>/dev/null || command -v cc 2>/dev/null) || return 1
    if ! printf 'int main(void){return 0;}\n' | "$cc" -x c - -L"$libdir" -lpq -o /dev/null 2>/dev/null; then
        # A runtime-only libpq.so.5 is NOT sufficient. Try pkg-config's own
        # flags and require an actual successful link before declaring success.
        if pkg-config --exists libpq 2>/dev/null; then
            local pc_cflags pc_libs
            pc_cflags=$(pkg-config --cflags libpq 2>/dev/null || true)
            pc_libs=$(pkg-config --libs libpq 2>/dev/null || true)
            printf 'int main(void){return 0;}\n' | "$cc" -x c - $pc_cflags -o /dev/null $pc_libs 2>/dev/null || return 1
        else
            return 1
        fi
    fi
    PG_DRIVER_PG_CONFIG="$pg_cfg"
    PG_DRIVER_LIBDIR="$libdir"
    return 0
}

pg_driver_install_binary_wheel() {
    local py="$1" vendor="$2" user="$3" abi user_opt="--user"
    abi=$("$py" -c "import sys; print('cp%d%d' % sys.version_info[:2])" 2>/dev/null || true)
    if pg_driver_is_venv "$py"; then user_opt=""; fi
    if [ -n "$vendor" ] && [ -n "$abi" ] && ls "$vendor"/psycopg2_binary-*"$abi"*.whl >/dev/null 2>&1; then
        run_py_as_service_user "$user" "$py" -m pip install $user_opt --no-warn-script-location \
            --no-index --find-links="$vendor" 'psycopg2-binary>=2.9.12,<3'
    else
        run_py_as_service_user "$user" "$py" -m pip install $user_opt --no-warn-script-location \
            'psycopg2-binary>=2.9.12,<3'
    fi
}

# Final acceptance, equivalent to server.py's startup chain.
verify_psycopg2_runtime() {
    local py="$1" user="$2"
    run_py_as_service_user "$user" "$py" - <<'PY'
from gevent import monkey
monkey.patch_all()
import re
import sys
import psycopg2
import psycogreen.gevent
m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", psycopg2.__version__)
if not m:
    sys.exit("psycopg2 version string is not parseable")
parts = tuple(int(g) for g in m.groups())
if not ((2, 9, 12) <= parts < (3, 0)):
    sys.exit("psycopg2 version out of required range: %s" % psycopg2.__version__)
psycogreen.gevent.patch_psycopg()
print("psycopg2", psycopg2.__version__, "libpq", psycopg2.extensions.libpq_version())
PY
}

# Prepare psycopg2 for the exact interpreter the service uses.
ensure_psycopg2() {
    local py="$1" config_dir="$2" user="$3" vendor="$4"
    local db_type="postgresql"
    if [ -f "$config_dir/config.json" ]; then
        db_type=$("$py" -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('database', {}).get('type', 'postgresql'))" 2>/dev/null || echo postgresql)
    fi
    [ "$db_type" = "postgresql" ] || return 0

    if pg_driver_version_ok "$py" "$user"; then
        print_success "psycopg2 already available for $py"
        # A compliant preinstalled driver must never be shadowed by the
        # binary wheel from requirements.txt (Issue #38 double-module crash).
        PG_USE_SYSTEM_PACKAGE=1
        if ! verify_psycopg2_runtime "$py" "$user"; then
            print_error "psycopg2 runtime verification failed for $py"
            exit 1
        fi
        return 0
    fi

    PG_USE_SYSTEM_PACKAGE=0
    if pg_driver_is_distro_python "$py" && pg_pkg_installed; then
        if pg_pkg_remove_safe; then
            pg_pkg_remove_system
        else
            print_error "An older system psycopg2 is installed and cannot be removed safely."
            print_info "Restore the pre-upgrade snapshot, or reinstall with --pg-driver-isolated-target."
            exit 1
        fi
    fi

    if detect_pg_build_env; then
        local user_opt="--user"
        if pg_driver_is_venv "$py"; then user_opt=""; fi
        if ! run_py_as_service_user "$user" "$py" -m pip install $user_opt --no-warn-script-location \
                --no-build-isolation --no-deps --no-binary=psycopg2 \
                'psycopg2>=2.9.12,<3'; then
            print_error "psycopg2 source build failed for $py; refusing to fall back to a binary wheel."
            print_info "Install libpq development headers and a compiler, then retry."
            exit 1
        fi
        # Source-built psycopg2 occupies the interpreter; skip the binary wheel.
        PG_USE_SYSTEM_PACKAGE=1
    else
        if [ "${OPENACE_PG_BINARY_OPT_IN:-0}" != "1" ]; then
            print_error "psycopg2 build prerequisites (pg_config, libpq headers/library, compiler) are unavailable."
            print_info "Install them, or pass --pg-driver-allow-binary-wheel to accept a bundled-libpq wheel."
            exit 1
        fi
        print_warning "Using an explicitly authorized binary psycopg2 wheel (bundled libpq)."
        if ! pg_driver_install_binary_wheel "$py" "$vendor" "$user"; then
            print_error "Failed to install psycopg2-binary into $py"
            exit 1
        fi
    fi

    # Clean up the other distribution only in this interpreter.
    if pg_driver_is_distro_python "$py"; then
        run_py_as_service_user "$user" "$py" -m pip uninstall -y psycopg2-binary >/dev/null 2>&1 || true
    fi

    if ! verify_psycopg2_runtime "$py" "$user"; then
        print_error "psycopg2 runtime verification failed for $py"
        exit 1
    fi
    print_success "psycopg2 driver verified for $py"
}


# Prepare psycopg2 on the remote host for its own service interpreter.
# Uses a single-quoted heredoc so no local shell expansion can touch it.
# The LAST stdout line is OPENACE_PG_SYSTEM_OK=<0|1>: 1 means the interpreter is
# already occupied by a compliant system/source driver (or needs no driver at
# all), so the binary wheel must be excluded from requirements; 0 means an
# explicitly authorized binary wheel was installed.
ensure_psycopg2_remote() {
    local remote="$1" target="$2" user="$3"
    ssh "$remote" bash -s -- "$target" "$user" "$OPENACE_REMOTE_PYTHON" \
        "${OPENACE_PG_BINARY_OPT_IN:-0}" <<'REMOTE_PG_DRIVER'
set -e
target="$1"; user="$2"; py="$3"; bin_opt="$4"

sq() { printf "'"; printf '%s' "$1" | sed "s/'/'\\''/g"; printf "'"; }
run_as_svc() {
    if [ "$(id -u)" -eq 0 ] && [ -n "$user" ] && [ "$user" != root ] && id "$user" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$user" -- "$@"
        else
            cmd=""
            for a in "$@"; do cmd="$cmd $(sq "$a")"; done
            su -s /bin/sh "$user" -c "$cmd"
        fi
    else
        "$@"
    fi
}

uninstall_conflicting_binary() {
    local out rc
    set +e
    out="$(run_as_svc "$py" -m pip uninstall -y psycopg2-binary 2>&1)"
    rc=$?
    set -e
    [ "$rc" -eq 0 ] && return 0
    case "$out" in
        *not\ installed*|*Not\ installed*|*Skipping*) return 0 ;;
    esac
    printf '%s\n' "$out" >&2
    return "$rc"
}

# Resolve the service account's HOME on the remote host.  getent is primary;
# the python fallback runs as the service account so its own HOME is used.
svc_home="$(getent passwd "$user" 2>/dev/null | cut -d: -f6)"
if [ -z "$svc_home" ]; then
    svc_home="$(run_as_svc "$py" -c 'import os; print(os.path.expanduser("~"))' 2>/dev/null)"
fi
remote_cfg() { printf '%s/.open-ace\n' "${svc_home:-$target}"; }

# Resolve the config directory ON THE REMOTE HOST (never from the local $HOME).
cfg=""
for c in "$(remote_cfg)" "$target/.open-ace"; do
    if [ -n "$c" ] && [ -f "$c/config.json" ]; then cfg="$c"; break; fi
done
[ -n "$cfg" ] || cfg="$(remote_cfg)"

db_type=postgresql
if [ -n "$cfg" ] && [ -f "$cfg/config.json" ]; then
    db_type=$(run_as_svc "$py" -c "import json;c=json.load(open('$cfg/config.json'));print(c.get('database',{}).get('type','postgresql'))" 2>/dev/null || echo postgresql)
fi
# Non-PostgreSQL deployments must never pull in a PostgreSQL driver.
if [ "$db_type" != postgresql ]; then
    printf 'OPENACE_PG_SYSTEM_OK=1\n'
    exit 0
fi

driver_version_ok() {
    run_as_svc "$py" - <<'PY' >/dev/null 2>&1
import re, sys
try:
    import psycopg2
except Exception:
    sys.exit(1)
m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", psycopg2.__version__)
if not m:
    sys.exit(1)
parts = tuple(int(g) for g in m.groups())
sys.exit(0 if (2, 9, 12) <= parts < (3, 0) else 1)
PY
}

driver_verify() {
    run_as_svc "$py" - <<'PY'
from gevent import monkey
monkey.patch_all()
import re, sys, psycopg2, psycogreen.gevent
m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", psycopg2.__version__)
if not m:
    sys.exit("psycopg2 version string is not parseable")
parts = tuple(int(g) for g in m.groups())
if not ((2, 9, 12) <= parts < (3, 0)):
    sys.exit("psycopg2 version out of range")
psycogreen.gevent.patch_psycopg()
print("psycopg2", psycopg2.__version__, "libpq", psycopg2.extensions.libpq_version())
PY
}

# --user is meaningless inside a virtualenv and would fail pip.
user_opt="--user"
if run_as_svc "$py" -c 'import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)' >/dev/null 2>&1; then
    user_opt=""
fi

if driver_version_ok; then
    driver_verify
    printf 'OPENACE_PG_SYSTEM_OK=1\n'
    exit 0
fi

build_ok=0
pg_cfg=$(command -v pg_config 2>/dev/null || true)
if [ -n "$pg_cfg" ]; then
    inc=$("$pg_cfg" --includedir 2>/dev/null || true)
    libdir=$("$pg_cfg" --libdir 2>/dev/null || true)
    cc=$(command -v gcc 2>/dev/null || command -v cc 2>/dev/null || true)
    if [ -n "$cc" ] && [ -f "$inc/libpq-fe.h" ] && [ -n "$libdir" ]; then
        if printf 'int main(void){return 0;}\n' | "$cc" -x c - -L"$libdir" -lpq -o /dev/null 2>/dev/null; then
            build_ok=1
        fi
    fi
fi

if [ "$build_ok" = 1 ]; then
    if ! run_as_svc "$py" -m pip install $user_opt --no-warn-script-location \
            --no-build-isolation --no-deps --no-binary=psycopg2 'psycopg2>=2.9.12,<3'; then
        echo "ERROR: psycopg2 source build failed; refusing wheel fallback (Issue #3503)" >&2
        exit 1
    fi
    # Clean up the other distribution only in this interpreter (Issue #38).
    # "not installed" is benign; any other failure is fatal.
    if ! uninstall_conflicting_binary; then
        echo "ERROR: failed to remove a conflicting psycopg2-binary from $py" >&2
        exit 1
    fi
    printf 'OPENACE_PG_SYSTEM_OK=1\n'
else
    if [ "$bin_opt" != 1 ]; then
        echo "ERROR: no libpq build environment; pass --pg-driver-allow-binary-wheel (Issue #3503)" >&2
        exit 1
    fi
    if ! run_as_svc "$py" -m pip install $user_opt --no-warn-script-location 'psycopg2-binary>=2.9.12,<3'; then
        echo "ERROR: failed to install psycopg2-binary into $py" >&2
        exit 1
    fi
    printf 'OPENACE_PG_SYSTEM_OK=0\n'
fi
driver_verify
REMOTE_PG_DRIVER
}

# Install Python dependencies on the remote host for the exact service
# interpreter.  Every value is passed positionally through a quoted heredoc,
# so paths containing spaces never break the remote command.
install_python_deps_remote() {
    local remote="$1" target="$2" user="$3" system_pkg_ok="$4"
    ssh "$remote" bash -s -- "$target" "$user" "$system_pkg_ok" "$OPENACE_REMOTE_PYTHON" <<'REMOTE_PY_DEPS'
set -e
target="$1"; user="$2"; system_pkg_ok="$3"; PY="$4"

sq() { printf "'"; printf '%s' "$1" | sed "s/'/'\\''/g"; printf "'"; }
run_as_svc() {
    if [ "$(id -u)" -eq 0 ] && [ -n "$user" ] && [ "$user" != root ] && id "$user" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$user" -- "$@"
        else
            cmd=""
            for a in "$@"; do cmd="$cmd $(sq "$a")"; done
            su -s /bin/sh "$user" -c "$cmd"
        fi
    else
        "$@"
    fi
}

cd "$target"

if ! run_as_svc "$PY" -m pip --version >/dev/null 2>&1; then
    echo 'ERROR: pip is not available for the remote service interpreter.' >&2
    echo "  $PY -m ensurepip" >&2
    exit 1
fi

# A compliant system/source driver (or a SQLite deployment) must never be
# shadowed by the binary wheel from requirements.txt (Issue #38).
TEMP_REQ="$(mktemp)"
if [ "$system_pkg_ok" = 1 ]; then
    grep -v -e 'psycopg2-binary' -e 'psycogreen' requirements.txt > "$TEMP_REQ" || true
else
    grep -v -e 'psycogreen' requirements.txt > "$TEMP_REQ" || true
fi
chmod 644 "$TEMP_REQ"

# --user targets the service account HOME; skip it inside a virtualenv.
user_opt="--user"
if run_as_svc "$PY" -c 'import sys; sys.exit(0 if sys.prefix != sys.base_prefix else 1)' >/dev/null 2>&1; then
    user_opt=""
fi

offline_install_failed=false
if [ -d vendor ] && [ -n "$(ls -A vendor 2>/dev/null)" ]; then
    echo 'Installing from vendor directory (offline mode)...'
    current_minor="$(run_as_svc "$PY" -c 'import sys; print(sys.version_info.minor)' 2>/dev/null)"
    supported_versions="$(ls vendor/*.whl 2>/dev/null | grep -o 'cp3[0-9][0-9]*' | sort -u | sed 's/cp3/3./' | tr '\n' ' ')"
    if [ -n "$supported_versions" ] && ! echo " $supported_versions " | grep -q " 3.$current_minor "; then
        echo "Warning: Python 3.$current_minor may not be in offline package support list"
        echo "Supported versions: $supported_versions"
        echo 'Attempting online download from PyPI...'
    fi
    if ls vendor/setuptools*.whl >/dev/null 2>&1 || ls vendor/wheel*.whl >/dev/null 2>&1; then
        echo 'Installing build tools (setuptools, wheel)...'
        run_as_svc "$PY" -m pip install $user_opt --no-warn-script-location --no-index --find-links=vendor setuptools >/dev/null 2>&1 || true
        if ls vendor/wheel*.whl >/dev/null 2>&1; then
            run_as_svc "$PY" -m pip install $user_opt --no-warn-script-location --no-index --find-links=vendor wheel >/dev/null 2>&1 || true
        fi
    fi
    if ! run_as_svc "$PY" -m pip install $user_opt --no-warn-script-location --no-index --find-links=vendor -r "$TEMP_REQ"; then
        offline_install_failed=true
        echo 'Warning: vendor installation failed; falling back to online installation...'
    fi
    if [ "$offline_install_failed" = false ]; then
        run_as_svc "$PY" -m pip install $user_opt --no-warn-script-location --no-build-isolation --no-index --find-links=vendor psycogreen >/dev/null 2>&1 || echo 'Warning: psycogreen install failed (non-critical)'
    fi
fi

if [ "$offline_install_failed" = true ] || [ ! -d vendor ] || [ -z "$(ls -A vendor 2>/dev/null)" ]; then
    echo 'Installing dependencies from network...'
    if ! run_as_svc "$PY" -m pip install $user_opt --no-warn-script-location -r "$TEMP_REQ"; then
        echo 'ERROR: Failed to install dependencies' >&2
        exit 1
    fi
    run_as_svc "$PY" -m pip install $user_opt --no-warn-script-location --no-build-isolation psycogreen >/dev/null 2>&1 || echo 'Warning: psycogreen install failed (non-critical)'
fi

rm -f "$TEMP_REQ"
REMOTE_PY_DEPS
}

# ============================================================================
# Build Dependencies Check
# ============================================================================

# Check and install build dependencies (gcc, python-dev) for packages like gevent, bcrypt
# These packages require C compilation and will fail without proper build tools
check_build_dependencies() {
    print_info "Checking build dependencies..."
    local missing_deps=()
    local python_dev_pkg=""
    local procps_pkg="procps"
    if command -v dnf &>/dev/null || command -v yum &>/dev/null; then
        procps_pkg="procps-ng"
    fi

    # Check gcc
    if ! command -v gcc &>/dev/null; then
        missing_deps+=("gcc")
    fi

    # Check make (required by gevent's libev configure)
    if ! command -v make &>/dev/null; then
        missing_deps+=("make")
    fi
    if ! command -v setfacl &>/dev/null; then
        missing_deps+=("acl")
    fi
    if ! command -v flock &>/dev/null; then
        missing_deps+=("util-linux")
    fi
    if ! command -v pkill &>/dev/null; then
        missing_deps+=("$procps_pkg")
    fi

    # Determine python-dev package name based on OS
    if command -v apt-get &>/dev/null; then
        python_dev_pkg="python3-dev"
    elif command -v dnf &>/dev/null || command -v yum &>/dev/null; then
        python_dev_pkg="python3-devel"
    fi

    # Check Python development headers
    local python_include=$(python3 -c "import sysconfig; print(sysconfig.get_config_var('INCLUDEPY'))" 2>/dev/null)
    if [ -n "$python_include" ] && [ ! -f "$python_include/Python.h" ]; then
        if [ -n "$python_dev_pkg" ]; then
            missing_deps+=("$python_dev_pkg")
        fi
    fi

    # All dependencies satisfied
    if [ ${#missing_deps[@]} -eq 0 ]; then
        print_success "Build dependencies already installed"
        return 0
    fi

    print_info "Missing build dependencies: ${missing_deps[*]}"

    # Check if running as root
    if [ "$EUID" -ne 0 ]; then
        print_error "Root privileges required to install: ${missing_deps[*]}"
        print_info "Please run as root, or install manually"
        return 1
    fi

    # Install missing dependencies
    print_info "Installing build dependencies..."
    if command -v apt-get &>/dev/null; then
        apt-get update -qq && apt-get install -y ${missing_deps[*]}
    elif command -v dnf &>/dev/null; then
        dnf install -y ${missing_deps[*]}
    elif command -v yum &>/dev/null; then
        yum install -y ${missing_deps[*]}
    else
        print_error "Unsupported package manager"
        return 1
    fi
    print_success "Build dependencies installed"
}


# Check and install build dependencies on remote system (for deploy mode)
check_build_dependencies_remote() {
    local remote="$1"
    print_info "Checking build dependencies on $remote..."

    local missing_deps=""
    local has_gcc=$(ssh "$remote" "command -v gcc >/dev/null 2>&1 && echo yes || echo no")
    local has_make=$(ssh "$remote" "command -v make >/dev/null 2>&1 && echo yes || echo no")
    local has_setfacl=$(ssh "$remote" "command -v setfacl >/dev/null 2>&1 && echo yes || echo no")
    local has_flock=$(ssh "$remote" "command -v flock >/dev/null 2>&1 && echo yes || echo no")
    local has_pkill=$(ssh "$remote" "command -v pkill >/dev/null 2>&1 && echo yes || echo no")

    # Determine remote package manager and python-dev package name
    local remote_pkg=$(ssh "$remote" "command -v apt-get >/dev/null 2>&1 && echo apt || (command -v dnf >/dev/null 2>&1 && echo dnf) || (command -v yum >/dev/null 2>&1 && echo yum) || echo unknown")
    local python_dev_pkg="python3-devel"
    local procps_pkg="procps-ng"
    [ "$remote_pkg" = "apt" ] && python_dev_pkg="python3-dev"
    [ "$remote_pkg" = "apt" ] && procps_pkg="procps"

    # Check Python.h existence on remote
    local has_python_h=$(ssh "$remote" 'python3 -c "import sysconfig,os; print(\"yes\" if os.path.exists(sysconfig.get_config_var(\"INCLUDEPY\")+\"/Python.h\") else \"no\")" 2>/dev/null || echo no')

    # Build missing deps list
    [ "$has_gcc" = "no" ] && missing_deps="$missing_deps gcc"
    [ "$has_make" = "no" ] && missing_deps="$missing_deps make"
    [ "$has_setfacl" = "no" ] && missing_deps="$missing_deps acl"
    [ "$has_flock" = "no" ] && missing_deps="$missing_deps util-linux"
    [ "$has_pkill" = "no" ] && missing_deps="$missing_deps $procps_pkg"
    [ "$has_python_h" = "no" ] && missing_deps="$missing_deps $python_dev_pkg"
    missing_deps=$(echo "$missing_deps" | sed 's/^ *//')

    if [ -z "$missing_deps" ]; then
        print_success "Build dependencies already installed on $remote"
        return 0
    fi

    print_info "Missing build dependencies on $remote: $missing_deps"
    print_info "Installing build dependencies on $remote..."

    ssh "$remote" "
        if [ '$remote_pkg' = 'apt' ]; then
            sudo apt-get update -qq && sudo apt-get install -y $missing_deps
        elif [ '$remote_pkg' = 'dnf' ]; then
            sudo dnf install -y $missing_deps
        elif [ '$remote_pkg' = 'yum' ]; then
            sudo yum install -y $missing_deps
        else
            echo 'ERROR: Unsupported package manager on remote'
            exit 1
        fi
    " || {
        print_error "Failed to install build dependencies on $remote"
        print_info "Please ensure sudo is available on remote, or install manually: $missing_deps"
        return 1
    }
    print_success "Build dependencies installed on $remote"
}
# ============================================================================

# Check and install PostgreSQL client (psql) for schema execution
check_psql_client() {
    print_info "Checking PostgreSQL client (psql)..."

    # Check if psql is available
    if command -v psql >/dev/null 2>&1; then
        print_success "psql client already installed"
        return 0
    fi

    print_info "psql client not found, installing..."

    # Check if running as root
    if [ "$EUID" -ne 0 ]; then
        print_error "Root privileges required to install PostgreSQL client"
        print_info "Please install manually:"
        print_info "  CentOS/RHEL/Rocky: yum install postgresql"
        print_info "  Ubuntu/Debian: apt install postgresql-client"
        return 1
    fi

    # Install PostgreSQL client based on OS
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update -qq && apt-get install -y postgresql-client
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y postgresql
    elif command -v yum >/dev/null 2>&1; then
        yum install -y postgresql
    else
        print_error "Unsupported package manager"
        return 1
    fi

    print_success "PostgreSQL client installed"
}

# Check and install PostgreSQL client on remote system (for deploy mode)
check_psql_client_remote() {
    local remote="$1"
    print_info "Checking PostgreSQL client on $remote..."

    # Check if psql is available on remote
    local has_psql=$(ssh "$remote" "command -v psql >/dev/null 2>&1 && echo yes || echo no")

    if [ "$has_psql" = "yes" ]; then
        print_success "psql client already installed on $remote"
        return 0
    fi

    print_info "psql client not found on $remote, installing..."

    # Determine remote package manager
    local remote_pkg=$(ssh "$remote" "command -v apt-get >/dev/null 2>&1 && echo apt || (command -v dnf >/dev/null 2>&1 && echo dnf) || (command -v yum >/dev/null 2>&1 && echo yum) || echo unknown")

    ssh "$remote" "
        if [ '$remote_pkg' = 'apt' ]; then
            sudo apt-get update -qq && sudo apt-get install -y postgresql-client
        elif [ '$remote_pkg' = 'dnf' ]; then
            sudo dnf install -y postgresql
        elif [ '$remote_pkg' = 'yum' ]; then
            sudo yum install -y postgresql
        else
            echo 'ERROR: Unsupported package manager on remote'
            exit 1
        fi
    " || {
        print_error "Failed to install PostgreSQL client on $remote"
        print_info "Please ensure sudo is available on remote, or install manually"
        return 1
    }

    print_success "PostgreSQL client installed on $remote"
}

# ============================================================================
# Schema Detection (Issue #1095)
# ============================================================================

# Check if Open ACE application schema already exists in database
# Detects 3 sentinel tables: users, agent_sessions, session_messages
# Returns 0 if schema exists, 1 if not
check_app_schema_exists() {
    local db_url="$1"
    local db_host db_port db_name db_user db_pass

    # Parse database URL using Python (more robust than sed)
    db_host=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.hostname or 'localhost')" 2>/dev/null)
    db_port=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.port or 5432)" 2>/dev/null)
    db_name=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print((u.path or '/').lstrip('/'))" 2>/dev/null)
    db_user=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.username or '')" 2>/dev/null)
    db_pass=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.password or '')" 2>/dev/null)

    if [ -z "$db_name" ]; then
        print_warning "Could not parse database name from URL"
        return 1
    fi

    # Check if all 3 sentinel tables exist
    local count=$(PGPASSWORD="$db_pass" psql -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" -tAc "
        SELECT COUNT(*) FROM information_schema.tables
        WHERE table_schema='public'
        AND table_name IN ('users', 'agent_sessions', 'session_messages')
    " 2>/dev/null || echo "0")

    if [ "$count" = "3" ]; then
        print_info "Existing Open ACE schema detected (3 sentinel tables found)"
        return 0
    fi

    return 1
}

# ============================================================================
# User Detection and Creation
# ============================================================================

# Check if openace user exists on the system
check_openace_user_exists() {
    if id "openace" &>/dev/null; then
        return 0  # User exists
    else
        return 1  # User does not exist
    fi
}

# Check if a user exists on the system (validates user name)
user_exists() {
    local user="$1"
    if [ -z "$user" ]; then
        return 1
    fi
    id "$user" &>/dev/null
}

# Check if openace user exists on remote system
check_openace_user_exists_remote() {
    local remote="$1"
    if ssh "$remote" "id openace &>/dev/null"; then
        return 0  # User exists
    else
        return 1  # User does not exist
    fi
}

# Create openace user on local system
create_openace_user() {
    print_info "Creating openace system user..."

    # Check if running as root
    if [ "$EUID" -ne 0 ]; then
        print_warning "Root privileges required to create openace user"
        print_info "Please run: sudo $0"
        return 1
    fi

    # Detect OS and create user accordingly
    if [[ "$OSTYPE" == "darwin"* ]]; then
        # macOS
        # Check if the user already exists in local directory
        if dscl . list /Users | grep -q "^openace"; then
            print_success "openace user already exists"
            return 0
        fi

        # Create user on macOS
        local last_uid=$(dscl . list /Users UniqueID | sort -nr | head -1 | awk '{print $2}')
        local new_uid=$((last_uid + 1))

        # Create the user
        dscl . -create /Users/openace
        dscl . -create /Users/openace UserShell /bin/bash
        dscl . -create /Users/openace RealName "Open ACE Service"
        dscl . -create /Users/openace UniqueID "$new_uid"
        dscl . -create /Users/openace PrimaryGroupID 20  # Staff group

        # Create home directory
        createhomedir -c -u openace > /dev/null 2>&1 || true

        print_success "Created openace user (UID: $new_uid)"
        print_info "Home directory: /Users/openace"

    elif [[ "$OSTYPE" == "linux-gnu"* ]]; then
        # Linux
        if command -v useradd &>/dev/null; then
            # Create system user with home directory
            useradd -r -m -s /bin/bash openace || {
                # If -r fails (some systems don't support it), try without
                useradd -m -s /bin/bash openace
            }
            print_success "Created openace system user"
            print_info "Home directory: /home/openace"
        elif command -v adduser &>/dev/null; then
            # Debian-style adduser
            adduser --system --home /home/openace --shell /bin/bash openace || {
                # If --system fails, try regular adduser
                adduser --disabled-password --gecos "Open ACE Service" openace
            }
            print_success "Created openace system user"
        else
            print_error "Cannot create user: useradd/adduser not found"
            return 1
        fi
    else
        print_error "Unsupported OS: $OSTYPE"
        print_info "Please create the openace user manually"
        return 1
    fi

    return 0
}

# Create openace user on remote system
create_openace_user_remote() {
    local remote="$1"

    print_info "Creating openace system user on remote..."

    # Detect remote OS and create user
    local os_type=$(ssh "$remote" "echo \$OSTYPE")

    ssh "$remote" "
        # Check if already exists
        if id openace &>/dev/null; then
            echo 'User openace already exists'
            exit 0
        fi

        # Check for sudo
        if ! sudo -n true 2>/dev/null; then
            echo 'SUDO_REQUIRED'
            exit 1
        fi

        # Create user based on OS
        if command -v useradd &>/dev/null; then
            sudo useradd -r -m -s /bin/bash openace 2>/dev/null || \
            sudo useradd -m -s /bin/bash openace
            echo 'USER_CREATED'
        elif command -v adduser &>/dev/null; then
            sudo adduser --system --home /home/openace --shell /bin/bash openace 2>/dev/null || \
            sudo adduser --disabled-password --gecos 'Open ACE Service' openace
            echo 'USER_CREATED'
        else
            echo 'USERADD_NOT_FOUND'
            exit 1
        fi
    "

    local result=$(ssh "$remote" "
        if id openace &>/dev/null; then
            echo 'USER_EXISTS'
        elif sudo -n true 2>/dev/null; then
            echo 'SUDO_OK'
        else
            echo 'SUDO_REQUIRED'
        fi
    ")

    case "$result" in
        USER_EXISTS)
            print_success "openace user exists on remote"
            return 0
            ;;
        SUDO_OK)
            # Try to create again
            ssh "$remote" "
                if ! id openace &>/dev/null && sudo -n true; then
                    if command -v useradd &>/dev/null; then
                        sudo useradd -r -m -s /bin/bash openace 2>/dev/null || sudo useradd -m -s /bin/bash openace
                    elif command -v adduser &>/dev/null; then
                        sudo adduser --system --home /home/openace --shell /bin/bash openace 2>/dev/null || sudo adduser --disabled-password --gecos 'Open ACE Service' openace
                    fi
                fi
            "
            if ssh "$remote" "id openace &>/dev/null"; then
                print_success "Created openace user on remote"
                return 0
            else
                print_error "Failed to create openace user on remote"
                return 1
            fi
            ;;
        SUDO_REQUIRED)
            print_warning "Sudo required on remote to create openace user"
            print_info "Please run on remote: sudo useradd -r -m -s /bin/bash openace"
            return 1
            ;;
    esac
}

# Initialize deployment user based on openace user availability
init_deploy_user() {
    local is_local="$1"  # "true" for local, "false" for remote

    # Determine default home directory based on OS
    local openace_home
    if [[ "$OSTYPE" == "darwin"* ]]; then
        openace_home="/Users/openace"
    else
        openace_home="/home/openace"
    fi

    if [ "$is_local" = "true" ]; then
        # Local installation
        if check_openace_user_exists; then
            DEPLOY_USER="openace"
            DEPLOY_PATH="$openace_home"
            print_info "Found openace user, using as deployment user"
        else
            # Check if running as root - can create user
            if [ "$EUID" -eq 0 ]; then
                print_info "Running as root, will create openace user"
                if create_openace_user; then
                    DEPLOY_USER="openace"
                    DEPLOY_PATH="$openace_home"
                else
                    print_warning "Failed to create openace user, using current user"
                    DEPLOY_USER="${USER}"
                    DEPLOY_PATH="$HOME/open-ace"
                fi
            else
                # Not root, use current user as default
                DEPLOY_USER="${USER}"
                DEPLOY_PATH="$HOME/open-ace"
            fi
        fi
    else
        # Remote deployment - will check later during SSH connection
        DEPLOY_USER="openace"
        DEPLOY_PATH="/home/openace"  # Most servers run Linux
    fi
}

# Check if DEPLOY_PATH is dangerously set to user's home directory.
# Returns 0 if safe (or user confirmed), 1 if cancelled.
check_deploy_path_safety() {
    # Validate that DEPLOY_PATH is a non-empty absolute path
    if [ -z "$DEPLOY_PATH" ]; then
        print_error "Deployment path cannot be empty"
        return 1
    fi

    if [[ "$DEPLOY_PATH" != /* ]]; then
        print_error "Deployment path must be an absolute path (starting with /): $DEPLOY_PATH"
        print_info "Example: /home/$DEPLOY_USER/open-ace"
        return 1
    fi

    local user_home
    user_home=$(eval echo "~$DEPLOY_USER")

    # Normalize both paths (remove trailing slash)
    local norm_deploy="${DEPLOY_PATH%/}"
    local norm_home="${user_home%/}"

    if [ "$norm_deploy" != "$norm_home" ]; then
        # Not the home directory — safe
        return 0
    fi

    echo ""
    echo -e "${RED}WARNING: Deployment path is set to the user's home directory: $DEPLOY_PATH${NC}"
    echo -e "${RED}During upgrades, ALL subdirectories (except logs, data, .open-ace) will be deleted.${NC}"
    echo -e "${RED}This may cause loss of user projects and files!${NC}"
    echo ""

    # List subdirectories in the home directory
    echo -e "${YELLOW}Current subdirectories in $DEPLOY_PATH:${NC}"
    local subdir_count=0
    for d in "$DEPLOY_PATH"/*/; do
        if [ -d "$d" ]; then
            local dir_name=$(basename "$d")
            echo "  - $dir_name/"
            subdir_count=$((subdir_count + 1))
        fi
    done
    if [ "$subdir_count" -eq 0 ]; then
        echo "  (empty)"
    fi
    echo ""

    echo -e "${YELLOW}It is recommended to use a subdirectory like: $user_home/open-ace${NC}"
    local auto_fix_path="$user_home/open-ace"
    prompt_yesno "Use recommended path: $auto_fix_path?" "y" use_safe_path
    if [ "$use_safe_path" = "yes" ]; then
        DEPLOY_PATH="$auto_fix_path"
        print_success "Deployment path set to: $DEPLOY_PATH"
        return 0
    fi

    prompt_yesno "Continue with home directory anyway? (NOT recommended)" "n" force_continue
    if [ "$force_continue" = "yes" ]; then
        print_warning "Proceeding with home directory. Use with caution!"
        return 0
    fi

    return 1
}

# ============================================================================
# PostgreSQL Detection and Installation
# ============================================================================

# Database settings
DB_TYPE="postgresql"
DB_HOST="localhost"
DB_PORT="5432"
DB_NAME="openace"
DB_USER="openace"
DB_PASSWORD=""
DB_INSTALL_METHOD=""  # "binary", "docker", or "existing"
OPENACE_SERVICE_PYTHON=""  # Issue #3503: single source of truth for the service interpreter
OPENACE_REMOTE_PYTHON=""

# Check if PostgreSQL is running as systemd service
check_postgresql_systemd() {
    local service_names=("postgresql" "postgres" "postgresql@14-main" "postgresql@15-main" "postgresql@16-main")

    for service in "${service_names[@]}"; do
        if systemctl is-active --quiet "$service" 2>/dev/null; then
            print_success "Found PostgreSQL systemd service: $service"
            return 0
        fi
    done
    return 1
}

# Check if PostgreSQL process is running (without systemd)
check_postgresql_process() {
    if pgrep -x "postgres" >/dev/null 2>&1; then
        # Check if the process is actually listening on a port
        if ss -tlnp 2>/dev/null | grep -q postgres; then
            print_success "Found PostgreSQL process running and listening"
            return 0
        else
            # Process exists but not listening - could be Docker container process
            print_warning "Found PostgreSQL process but NOT listening on any port"
            print_info "This may be a Docker container process, not host PostgreSQL"
            return 1
        fi
    fi
    return 1
}

# Check if PostgreSQL is running in Docker container with port mapped to host
check_postgresql_docker() {
    if ! command -v docker &>/dev/null; then
        return 1
    fi

    # Check for running PostgreSQL containers with port mapped to host
    # Format: 0.0.0.0:5432->5432/tcp or similar
    local containers=$(docker ps --filter "ancestor=postgres" --filter "ancestor=postgresql" --format "{{.Names}} {{.Ports}}" 2>/dev/null)
    if [ -n "$containers" ]; then
        # Check if port is mapped to host (contains 0.0.0.0: or [::]:)
        local port_mapped=$(echo "$containers" | grep -E '0\.0\.0\.0:[0-9]+->5432|:::[0-9]+->5432|\[::\]:[0-9]+->5432')
        if [ -n "$port_mapped" ]; then
            local container_name=$(echo "$containers" | head -1 | awk '{print $1}')
            print_success "Found PostgreSQL Docker container with port mapped: $container_name"
            return 0
        else
            # Container exists but no port mapping
            local container_name=$(echo "$containers" | head -1 | awk '{print $1}')
            print_warning "Found PostgreSQL Docker container but port NOT mapped to host: $container_name"
            print_info "Container has internal port only, cannot connect from host"
            return 1
        fi
    fi

    # Also check for containers with postgres in name
    containers=$(docker ps --filter "name=postgres" --format "{{.Names}} {{.Ports}}" 2>/dev/null)
    if [ -n "$containers" ]; then
        local port_mapped=$(echo "$containers" | grep -E '0\.0\.0\.0:[0-9]+->5432|:::[0-9]+->5432|\[::\]:[0-9]+->5432')
        if [ -n "$port_mapped" ]; then
            local container_name=$(echo "$containers" | head -1 | awk '{print $1}')
            print_success "Found PostgreSQL Docker container with port mapped: $container_name"
            return 0
        else
            local container_name=$(echo "$containers" | head -1 | awk '{print $1}')
            print_warning "Found PostgreSQL Docker container but port NOT mapped to host: $container_name"
            print_info "Container has internal port only, cannot connect from host"
            return 1
        fi
    fi

    return 1
}

# Check if Docker is available and running
check_docker_available() {
    if ! command -v docker &>/dev/null; then
        return 1
    fi

    # Check if Docker daemon is running
    if docker info >/dev/null 2>&1; then
        return 0
    fi

    return 1
}

# Check if PostgreSQL is installed (binary) but not running
check_postgresql_installed() {
    # Check for postgres command
    if command -v postgres &>/dev/null; then
        return 0
    fi

    # Check common installation paths
    local paths=(
        "/usr/bin/postgres"
        "/usr/lib/postgresql/*/bin/postgres"
        "/usr/pgsql-*/bin/postgres"
    )

    for path_pattern in "${paths[@]}"; do
        if ls $path_pattern >/dev/null 2>&1; then
            return 0
        fi
    done

    return 1
}

# Get PostgreSQL port from running instance
get_postgresql_port() {
    # Try to get port from postgres process
    local port=$(ss -tlnp | grep postgres | grep -oP ':\K\d+' | head -1)
    if [ -n "$port" ]; then
        echo "$port"
        return
    fi

    # Try Docker
    if command -v docker &>/dev/null; then
        port=$(docker ps --filter "ancestor=postgres" --format "{{.Ports}}" 2>/dev/null | grep -oP '0\.0\.0\.0:\K\d+' | head -1)
        if [ -n "$port" ]; then
            echo "$port"
            return
        fi
    fi

    # Default port
    echo "5432"
}

# Find existing installation's config.json dynamically
# Scans all user home directories and root's config
# Returns: config.json path if found, empty string otherwise
find_existing_config_file() {
    local config_file=""

    # Linux: scan /home/* for .open-ace/config.json
    for user_home in /home/*; do
        if [ -d "$user_home/.open-ace" ] && [ -f "$user_home/.open-ace/config.json" ]; then
            config_file="$user_home/.open-ace/config.json"
            break
        fi
    done

    # macOS: scan /Users/* for .open-ace/config.json
    if [[ "$OSTYPE" == "darwin"* ]]; then
        for user_home in /Users/*; do
            if [ -d "$user_home/.open-ace" ] && [ -f "$user_home/.open-ace/config.json" ]; then
                config_file="$user_home/.open-ace/config.json"
                break
            fi
        done
    fi

    # Check root's config
    if [ -z "$config_file" ] && [ -f "/root/.open-ace/config.json" ]; then
        config_file="/root/.open-ace/config.json"
    fi

    echo "$config_file"
}

# Install PostgreSQL as binary service
# Configure pg_hba.conf for password authentication
# Changes peer/ident authentication to md5 for local connections
configure_pg_hba_conf() {
    print_info "Configuring PostgreSQL authentication..."

    # Find pg_hba.conf location
    local pg_hba_conf=""

    # Common locations for pg_hba.conf
    local possible_locations=(
        "/var/lib/pgsql/data/pg_hba.conf"       # RHEL/CentOS/Fedora default
        "/var/lib/postgresql/data/pg_hba.conf"  # Debian/Ubuntu default
        "/etc/postgresql/*/main/pg_hba.conf"    # Debian/Ubuntu alternative
        "/usr/local/var/lib/postgresql/pg_hba.conf"  # macOS Homebrew
    )

    for loc in "${possible_locations[@]}"; do
        # Handle wildcard paths
        if [[ "$loc" == *"*"* ]]; then
            # Find the first matching file
            pg_hba_conf=$(ls $loc 2>/dev/null | head -1)
        else
            if [ -f "$loc" ]; then
                pg_hba_conf="$loc"
            fi
        fi
        if [ -n "$pg_hba_conf" ] && [ -f "$pg_hba_conf" ]; then
            break
        fi
    done

    # Try to get location from PostgreSQL itself
    if [ -z "$pg_hba_conf" ]; then
        pg_hba_conf=$(su - postgres -c "psql -t -P format=unaligned -c 'SHOW hba_file'" 2>/dev/null)
    fi

    if [ -z "$pg_hba_conf" ] || [ ! -f "$pg_hba_conf" ]; then
        print_warning "Could not find pg_hba.conf, skipping authentication configuration"
        print_info "You may need to manually configure PostgreSQL authentication"
        return 0
    fi

    print_info "Found pg_hba.conf at: $pg_hba_conf"

    # Backup original file
    cp "$pg_hba_conf" "${pg_hba_conf}.bak" 2>/dev/null

    # Change peer/ident to md5 for local connections
    # BUT keep peer authentication for postgres user (needed for admin commands via su)
    # CRITICAL: postgres user needs peer auth to create other users/databases

    # Always ensure postgres peer entry exists at the beginning of the file
    # (must be first rule so it matches before the general "local all all" rule)

    # First, remove any existing postgres-specific entries (we'll add a fresh one)
    sed -i '/^local[[:space:]]*postgres[[:space:]]*postgres/d' "$pg_hba_conf" 2>/dev/null

    # Add postgres peer entry at the beginning
    { echo "local   postgres        postgres                                peer"; cat "$pg_hba_conf"; } > "${pg_hba_conf}.tmp" && mv "${pg_hba_conf}.tmp" "$pg_hba_conf"
    print_info "Added postgres peer authentication rule at top"

    # Change all "local all" entries from peer/ident to md5 (using flexible pattern)
    sed -i -E 's/^local[[:space:]]+all[[:space:]]+all[[:space:]]+(peer|ident)[[:space:]]*$/local   all             all                                     md5/' "$pg_hba_conf" 2>/dev/null || true

    # Also change ident to md5 for host connections
    sed -i 's/ident$/md5/' "$pg_hba_conf" 2>/dev/null || true

    # Reload PostgreSQL to apply changes
    if systemctl is-active --quiet postgresql 2>/dev/null; then
        systemctl reload postgresql 2>/dev/null || systemctl restart postgresql 2>/dev/null
        print_success "PostgreSQL authentication configured (reloaded)"
    elif systemctl is-active --quiet postgres 2>/dev/null; then
        systemctl reload postgres 2>/dev/null || systemctl restart postgres 2>/dev/null
        print_success "PostgreSQL authentication configured (reloaded)"
    else
        print_warning "PostgreSQL not running, will apply changes on next start"
    fi

    return 0
}


install_postgresql_binary() {
    print_info "Installing PostgreSQL (binary)..."

    if [ "$EUID" -ne 0 ]; then
        print_error "Root privileges required to install PostgreSQL"
        return 1
    fi

    # Detect OS and install
    if command -v apt-get &>/dev/null; then
        print_info "Using apt to install PostgreSQL..."
        apt-get update -qq
        apt-get install -y postgresql postgresql-contrib
    elif command -v yum &>/dev/null; then
        print_info "Using yum to install PostgreSQL..."
        yum install -y postgresql-server postgresql-contrib
        # Initialize database on RHEL/CentOS
        postgresql-setup initdb 2>/dev/null || postgresql-setup --initdb 2>/dev/null || true
        systemctl start postgresql
        systemctl enable postgresql
    elif command -v dnf &>/dev/null; then
        print_info "Using dnf to install PostgreSQL..."
        dnf install -y postgresql-server postgresql-contrib
        postgresql-setup --initdb 2>/dev/null || postgresql-setup initdb 2>/dev/null || true
        systemctl start postgresql
        systemctl enable postgresql
    else
        print_error "Unsupported package manager. Please install PostgreSQL manually."
        return 1
    fi

    # Start service if not running
    if systemctl is-active --quiet postgresql 2>/dev/null; then
        print_success "PostgreSQL service started"
    else
        systemctl start postgresql 2>/dev/null || systemctl start postgres 2>/dev/null || {
            print_error "Failed to start PostgreSQL service"
            return 1
        }
    fi

    # Configure pg_hba.conf for password authentication
    configure_pg_hba_conf

    print_success "PostgreSQL installed successfully"
    return 0
}

# Install PostgreSQL as Docker container
install_postgresql_docker() {
    print_info "Installing PostgreSQL (Docker)..."

    if [ "$EUID" -ne 0 ]; then
        print_error "Root privileges required to install PostgreSQL with Docker"
        return 1
    fi

    # Check if Docker is available
    if ! check_docker_available; then
        print_error "Docker is not available or not running"
        return 1
    fi

    # Create data directory for PostgreSQL
    local pg_data_dir="/var/lib/openace-postgres"
    mkdir -p "$pg_data_dir"

    # Generate a random password
    local pg_password=$(openssl rand -hex 12 2>/dev/null || echo "$(date +%s)$$" | sha256sum | head -c 24)

    # Run PostgreSQL container
    docker run -d \
        --name openace-postgres \
        -e POSTGRES_USER="$DB_USER" \
        -e POSTGRES_PASSWORD="$pg_password" \
        -e POSTGRES_DB="$DB_NAME" \
        -p "$DB_PORT":5432 \
        -v "$pg_data_dir":/var/lib/postgresql/data \
        --restart unless-stopped \
        postgres:16

    if [ $? -eq 0 ]; then
        DB_PASSWORD="$pg_password"
        print_success "PostgreSQL Docker container started"
        print_info "Container name: openace-postgres"
        print_info "Data directory: $pg_data_dir"
        print_info "Database user: $DB_USER"
        print_info "Database password: $pg_password"
        print_warning "Please save the password for future reference!"
        return 0
    else
        print_error "Failed to start PostgreSQL Docker container"
        return 1
    fi
}

# Create database user and database
configure_postgresql() {
    print_info "Configuring PostgreSQL database..."

    # Generate password if not set
    if [ -z "$DB_PASSWORD" ]; then
        DB_PASSWORD=$(openssl rand -hex 12 2>/dev/null || echo "$(date +%s)$$" | sha256sum | head -c 24)
    fi

    # Create user and database
    if [ "$DB_INSTALL_METHOD" = "docker" ]; then
        # For Docker, user and database are created automatically via environment variables
        print_info "Database already created by Docker container"
    else
        # For binary installation, need to create user and database manually
        print_info "Creating database user and database..."

        # Check if user already exists
        local user_exists=$(su - postgres -c "psql -tAc \"SELECT 1 FROM pg_roles WHERE rolname='$DB_USER'\"" 2>/dev/null)

        if [ "$user_exists" = "1" ]; then
            print_info "Database user '$DB_USER' already exists"
        else
            su - postgres -c "psql -c \"CREATE USER $DB_USER WITH PASSWORD '$DB_PASSWORD';\"" 2>/dev/null && \
                print_success "Created database user: $DB_USER" || \
                print_warning "Failed to create user (may already exist)"
        fi

        # Check if database exists
        local db_exists=$(su - postgres -c "psql -lqt | cut -d \| -f 1 | grep -qw $DB_NAME" 2>/dev/null && echo "1")

        if [ "$db_exists" = "1" ]; then
            print_info "Database '$DB_NAME' already exists"
        else
            su - postgres -c "psql -c \"CREATE DATABASE $DB_NAME OWNER $DB_USER;\"" 2>/dev/null && \
                print_success "Created database: $DB_NAME" || \
                print_warning "Failed to create database (may already exist)"
        fi

        # Grant privileges
        su - postgres -c "psql -c \"GRANT ALL PRIVILEGES ON DATABASE $DB_NAME TO $DB_USER;\"" 2>/dev/null
    fi

    print_success "PostgreSQL configured"
    print_info "Database URL: postgresql://$DB_USER:****@$DB_HOST:$DB_PORT/$DB_NAME"
}

# Setup PostgreSQL - detect existing or install new
setup_postgresql() {
    print_header "Database Setup"

    # Check if database configuration is already set from config file
    # If DB_PASSWORD is set and DB_INSTALL_METHOD is specified, use those values
    if [ -n "$DB_PASSWORD" ] && [ -n "$DB_INSTALL_METHOD" ]; then
        print_info "Using database configuration from config file"
        print_success "Database host: $DB_HOST"
        print_success "Database port: $DB_PORT"
        print_success "Database name: $DB_NAME"
        print_success "Database user: $DB_USER"
        print_info "Database password: <configured>"
        print_info "Install method: $DB_INSTALL_METHOD"
        return 0
    fi

    # Check for existing PostgreSQL
    local has_systemd=false
    local has_process=false
    local has_docker=false

    if command -v systemctl &>/dev/null; then
        check_postgresql_systemd && has_systemd=true
    fi

    if ! $has_systemd; then
        check_postgresql_process && has_process=true
    fi

    check_postgresql_docker && has_docker=true

    # If DB_PASSWORD is set (from config file), skip interactive prompts
    if [ -n "$DB_PASSWORD" ]; then
        print_success "PostgreSQL is already running"
        DB_INSTALL_METHOD="existing"
        print_info "Using database configuration from config file"
        print_success "Database host: $DB_HOST"
        print_success "Database port: $DB_PORT"
        print_success "Database name: $DB_NAME"
        print_success "Database user: $DB_USER"
        return 0
    fi

    if $has_systemd || $has_process || $has_docker; then
        print_success "PostgreSQL is already running"
        DB_INSTALL_METHOD="existing"

        # Try to reuse existing database configuration
        local config_file="$EXISTING_CONFIG_PATH"

        # If no preserved path, dynamically find existing config
        if [ -z "$config_file" ]; then
            config_file=$(find_existing_config_file)
        fi

        if [ -n "$config_file" ] && [ -f "$config_file" ]; then
            local existing_db_url=$(python3 -c "import json; c=json.load(open('$config_file')); print(c.get('database', {}).get('url', ''))" 2>/dev/null)

            if [ -n "$existing_db_url" ]; then
                print_info "Found existing database configuration in: $config_file"
                prompt_yesno "Use existing database configuration?" "y" use_existing_db

                if [ "$use_existing_db" = "yes" ]; then
                    # Parse URL and fill database parameters
                    DB_HOST=$(echo "$existing_db_url" | python3 -c "import sys, urllib.parse; u=urllib.parse.urlparse(sys.stdin.read().strip()); print(u.hostname or 'localhost')")
                    DB_PORT=$(echo "$existing_db_url" | python3 -c "import sys, urllib.parse; u=urllib.parse.urlparse(sys.stdin.read().strip()); print(u.port or 5432)")
                    DB_NAME=$(echo "$existing_db_url" | python3 -c "import sys, urllib.parse; u=urllib.parse.urlparse(sys.stdin.read().strip()); print(u.path.lstrip('/') or 'openace')")
                    DB_USER=$(echo "$existing_db_url" | python3 -c "import sys, urllib.parse; u=urllib.parse.urlparse(sys.stdin.read().strip()); print(u.username or 'openace')")
                    DB_PASSWORD=$(echo "$existing_db_url" | python3 -c "import sys, urllib.parse; u=urllib.parse.urlparse(sys.stdin.read().strip()); print(u.password or '')")

                    print_success "Using existing database configuration"
                    print_info "  Host: $DB_HOST"
                    print_info "  Port: $DB_PORT"
                    print_info "  Name: $DB_NAME"
                    print_info "  User: $DB_USER"
                    return 0
                fi
            fi
        fi

        # No existing config found or user chose not to use it, proceed with manual input
        local detected_port=$(get_postgresql_port)
        prompt_input "Database host" "$DB_HOST" DB_HOST
        prompt_input "Database port" "$detected_port" DB_PORT
        prompt_input "Database name" "$DB_NAME" DB_NAME
        prompt_input "Database user" "$DB_USER" DB_USER
        prompt_input "Database password" "" DB_PASSWORD

        if [ -z "$DB_PASSWORD" ]; then
            print_warning "No password provided. Generating random password..."
            DB_PASSWORD=$(openssl rand -hex 12 2>/dev/null || echo "$(date +%s)$$" | sha256sum | head -c 24)
            print_info "Generated password: $DB_PASSWORD"
            print_warning "Please save this password for future reference!"
        fi

        return 0
    fi

    # No PostgreSQL running - need to install
    print_info "No PostgreSQL instance found running"

    # If DB_INSTALL_METHOD is set from config file, use it
    if [ -n "$DB_INSTALL_METHOD" ] && [ "$DB_INSTALL_METHOD" != "existing" ]; then
        print_info "Using install method from config file: $DB_INSTALL_METHOD"
    else
        # Check if Docker is available
        local docker_available=false
        check_docker_available && docker_available=true

        if $docker_available; then
            print_info "Docker is available. Choose installation method:"
            echo "  1) Install as binary service (Recommended for production)"
            echo "  2) Install as Docker container"
            echo ""
            prompt_input "Enter choice" "1" pg_method

            case $pg_method in
                1)
                    DB_INSTALL_METHOD="binary"
                    ;;
                2)
                    DB_INSTALL_METHOD="docker"
                    ;;
                *)
                    DB_INSTALL_METHOD="binary"
                    ;;
            esac
        else
            print_info "Docker not available. Installing as binary service."
            DB_INSTALL_METHOD="binary"
        fi
    fi

    # Install PostgreSQL
    case $DB_INSTALL_METHOD in
        binary)
            if install_postgresql_binary; then
                configure_postgresql
            else
                print_error "Failed to install PostgreSQL"
                print_info "Please install PostgreSQL manually and configure config.json"
                return 1
            fi
            ;;
        docker)
            if install_postgresql_docker; then
                print_success "PostgreSQL Docker container created user and database"
            else
                print_error "Failed to install PostgreSQL"
                print_info "Please install PostgreSQL manually and configure config.json"
                return 1
            fi
            ;;
    esac

    return 0
}

# Update config.json with database settings
update_config_database() {
    local config_file="$1"

    if [ ! -f "$config_file" ]; then
        print_warning "Config file not found: $config_file"
        return 1
    fi

    # Build database URL
    local db_url="postgresql://$DB_USER:$DB_PASSWORD@$DB_HOST:$DB_PORT/$DB_NAME"

    # Update config.json
    print_info "Updating database configuration in $config_file..."

    # Use Python to update JSON (more reliable than sed for JSON)
    if command -v python3 &>/dev/null; then
        python3 -c "
import json
with open('$config_file', 'r') as f:
    config = json.load(f)
config['database'] = {
    'type': '$DB_TYPE',
    'url': '$db_url'
}
with open('$config_file', 'w') as f:
    json.dump(config, f, indent=2)
" 2>/dev/null && print_success "Database configuration updated" || {
            # Fallback: use sed
            sed -i "s|postgresql://.*|$db_url|g" "$config_file" 2>/dev/null || true
            print_warning "Used fallback method to update config"
        }
    else
        # Fallback: use sed
        sed -i "s|postgresql://.*|$db_url|g" "$config_file" 2>/dev/null || true
        print_warning "Used sed to update config (may not work for all formats)"
    fi

    return 0
}

# Update config.json with SQLite database settings
update_config_database_sqlite() {
    local config_file="$1"
    local db_path="$2"

    if [ ! -f "$config_file" ]; then
        print_warning "Config file not found: $config_file"
        return 1
    fi

    print_info "Updating SQLite database configuration in $config_file..."

    # Use Python to update JSON
    if command -v python3 &>/dev/null; then
        python3 -c "
import json
with open('$config_file', 'r') as f:
    config = json.load(f)
config['database'] = {
    'type': 'sqlite',
    'path': '$db_path'
}
with open('$config_file', 'w') as f:
    json.dump(config, f, indent=2)
" 2>/dev/null && print_success "SQLite database configuration updated" || {
            print_warning "Failed to update SQLite configuration"
            return 1
        }
    else
        print_warning "Python3 not available, cannot update SQLite configuration"
        return 1
    fi

    return 0
}

# Issue #3446: convert config.json to workspace.isolation {level, backend}.
# The server refuses to start with the keys the block replaced, and
# configure_sudoers reads isolation.backend, so EVERY install and upgrade path
# runs this before the sudoers rules are written. Idempotent.
convert_workspace_isolation_config() {
    local config_file="$1"
    shift
    [ -f "$config_file" ] || return 0
    # The server finds sandbox-backends.json through OPENACE_SANDBOX_BACKENDS
    # in its unit; the converter must look at the same file.
    local sandbox_backends="${OPENACE_SANDBOX_BACKENDS:-}"
    if [ -z "$sandbox_backends" ] && command -v systemctl &>/dev/null; then
        # The unit's effective environment (drop-ins and quoting included).
        sandbox_backends=$(systemctl show -p Environment --value open-ace.service 2>/dev/null | tr ' ' '\n' | sed -n 's/^"\{0,1\}OPENACE_SANDBOX_BACKENDS=//p' | tr -d '"' | tail -1)
    fi
    if ! OPENACE_SANDBOX_BACKENDS="$sandbox_backends" \
        python3 "$SOURCE_DIR/scripts/convert_workspace_isolation.py" "$config_file" "$@"; then
        print_error "Could not convert $config_file to workspace.isolation (Issue #3446); fix it by hand, see docs/en/WORKSPACE_ISOLATION.md"
        return 1
    fi
}

# Same, for the remote install's ~/.open-ace/config.json (runs the copy just
# scp'd to the remote target, before the remote server starts).
convert_workspace_isolation_config_remote() {
    local remote="$1"
    local target_path="$2"
    if ! ssh "$remote" "if [ -f ~/.open-ace/config.json ]; then sb=\$(systemctl show -p Environment --value open-ace.service 2>/dev/null | tr ' ' '\\n' | sed -n 's/^OPENACE_SANDBOX_BACKENDS=//p' | tail -1); OPENACE_SANDBOX_BACKENDS=\"\$sb\" python3 '$target_path/scripts/convert_workspace_isolation.py' ~/.open-ace/config.json; fi"; then
        print_error "Could not convert the remote config.json to workspace.isolation (Issue #3446); fix it by hand, see docs/en/WORKSPACE_ISOLATION.md"
        exit 1
    fi
}

# Update config.json with workspace settings
update_config_workspace() {
    local config_file="$1"
    local webui_path="$2"

    if [ ! -f "$config_file" ]; then
        print_warning "Config file not found: $config_file"
        return 1
    fi

    print_info "Updating workspace configuration in $config_file..."

    # Issue #3446: workspace.isolation {level, backend}; converts the keys it
    # replaced, and applies the wizard's multi-user answer as plain / shared
    # (as the old installer wrote multi_user_mode) unless the config names
    # another backend (bwrap, local-*, opensandbox), which is kept.
    local multi_default="false"
    [ "$(echo "${WORKSPACE_MULTI_USER_MODE:-false}" | tr '[:upper:]' '[:lower:]')" = "true" ] && multi_default="true"
    convert_workspace_isolation_config "$config_file" --multi-user "$multi_default" || return 1

    # Use Python to update JSON
    # Convert bash "true"/"false" to Python True/False
    if command -v python3 &>/dev/null; then
        # Use environment variables to pass values safely (avoids special character issues in heredoc)
        export _CONFIG_FILE="$config_file"
        export _WS_ENABLED="$WORKSPACE_ENABLED"
        export _WS_PORT_START="$WORKSPACE_PORT_RANGE_START"
        export _WS_PORT_END="$WORKSPACE_PORT_RANGE_END"
        export _WS_MAX_INSTANCES="$WORKSPACE_MAX_INSTANCES"
        export _WS_IDLE_TIMEOUT="$WORKSPACE_IDLE_TIMEOUT"
        export _WS_WEBUI_PATH="$webui_path"

        python3 << 'EOF'
import json
import os
import secrets

with open(os.environ.get('_CONFIG_FILE', ''), 'r') as f:
    config = json.load(f)

if 'workspace' not in config:
    config['workspace'] = {}

# Convert bash string to Python bool
def bash_to_bool(val):
    return val.lower() == 'true'

config['workspace']['enabled'] = bash_to_bool(os.environ.get('_WS_ENABLED', 'false'))
config['workspace']['port_range_start'] = int(os.environ.get('_WS_PORT_START', '3100'))
config['workspace']['port_range_end'] = int(os.environ.get('_WS_PORT_END', '3200'))
config['workspace']['max_instances'] = int(os.environ.get('_WS_MAX_INSTANCES', '30'))
config['workspace']['idle_timeout_minutes'] = int(os.environ.get('_WS_IDLE_TIMEOUT', '30'))
config['workspace']['webui_path'] = os.environ.get('_WS_WEBUI_PATH', '')

# Generate token_secret if not already set (for multi-user mode security)
if not config['workspace'].get('token_secret'):
    config['workspace']['token_secret'] = secrets.token_hex(32)

# Set workspace URL - get server IP address
try:
    # Get local IP using hostname command
    import subprocess
    result = subprocess.run(['hostname', '-I'], capture_output=True, text=True)
    ips = result.stdout.strip().split()
    if ips:
        # Use first non-localhost IP
        for ip in ips:
            if not ip.startswith('127.') and not ip.startswith('169.254'):
                config['workspace']['url'] = 'http://' + ip
                break
        else:
            # All IPs are localhost/link-local, use first one
            config['workspace']['url'] = 'http://' + ips[0]
    else:
        # Fallback to hostname
        config['workspace']['url'] = 'http://localhost'
except:
    # Fallback to localhost
    config['workspace']['url'] = 'http://localhost'

with open(os.environ.get('_CONFIG_FILE', ''), 'w') as f:
    json.dump(config, f, indent=2)
print("Workspace configuration updated")
EOF
        if [ $? -eq 0 ]; then
            print_success "Workspace configuration updated"
        else
            print_warning "Failed to update workspace configuration"
            return 1
        fi
    else
        print_warning "Python3 not available, cannot update workspace config"
        return 1
    fi

    return 0
}

# Update config.json with secret_key for Flask session and API key encryption
update_config_secret_key() {
    local config_file="$1"
    local secret_key="$2"

    if [ ! -f "$config_file" ]; then
        print_warning "Config file not found: $config_file"
        return 1
    fi

    if [ -z "$secret_key" ]; then
        print_warning "No secret_key provided"
        return 1
    fi

    print_info "Updating secret_key in $config_file..."

    # Use Python to update JSON
    if command -v python3 &>/dev/null; then
        python3 -c "
import json
with open('$config_file', 'r') as f:
    config = json.load(f)
config['secret_key'] = '$secret_key'
with open('$config_file', 'w') as f:
    json.dump(config, f, indent=2)
" 2>/dev/null && print_success "secret_key configuration updated" || {
            print_warning "Failed to update secret_key in config"
            return 1
        }
    else
        print_warning "Python3 not available, cannot update secret_key config"
        return 1
    fi

    return 0
}

# Update config.json with server_url for OAuth callbacks
update_config_server_url() {
    local config_file="$1"
    local server_url="$2"

    if [ ! -f "$config_file" ]; then
        print_warning "Config file not found: $config_file"
        return 1
    fi

    print_info "Updating server_url in $config_file..."

    # Use Python to update JSON
    if command -v python3 &>/dev/null; then
        python3 -c "
import json
with open('$config_file', 'r') as f:
    config = json.load(f)
if 'server' not in config:
    config['server'] = {}
config['server']['server_url'] = '$server_url'
with open('$config_file', 'w') as f:
    json.dump(config, f, indent=2)
" 2>/dev/null && print_success "server_url configuration updated: $server_url" || {
            print_warning "Failed to update server_url in config"
            return 1
        }
    else
        print_warning "Python3 not available, cannot update server_url config"
        return 1
    fi

    return 0
}

# Systemd service settings
SERVICE_PORT=""       # Web server port (will be read from config or use default)
SERVICE_HOST="0.0.0.0" # Web server host

# Workspace configuration defaults
WORKSPACE_ENABLED="true"
WORKSPACE_MULTI_USER_MODE="true"
WORKSPACE_PORT_RANGE_START="3100"
WORKSPACE_PORT_RANGE_END="3200"
WORKSPACE_MAX_INSTANCES="30"
WORKSPACE_IDLE_TIMEOUT="30"
WORKSPACE_URL=""      # Workspace URL (will be set based on host_name or server_url)
WORKSPACE_BASE_DIR="/home"  # Default workspace base directory for Package version

# Upgrade systemd service switch decision (set in verify_upgrade_systemd_config)
UPGRADE_SWITCH_SERVICE="no"

# Data directories to preserve during upgrade
DATA_DIRS=(
    "data"
    "logs"
)

# Data files to preserve (in ~/.open-ace/)
DATA_FILES=(
    "usage.db"
    "config.json"
    "feishu_users.json"
    "dingtalk_users.json"
    "dingtalk_groups.json"
    "upload_marker.json"
)

# ============================================================================
# Helper Functions
# ============================================================================

print_header() {
    echo ""
    echo -e "${GREEN}========================================${NC}"
    echo -e "${GREEN}  $1${NC}"
    echo -e "${GREEN}========================================${NC}"
    echo ""
}

print_success() {
    echo -e "${GREEN}[OK] $1${NC}"
}

print_error() {
    echo -e "${RED}[FAIL] $1${NC}"
}

print_warning() {
    echo -e "${YELLOW}[WARN] $1${NC}"
}

print_info() {
    echo -e "${BLUE}[INFO] $1${NC}"
}

prompt_input() {
    local prompt="$1"
    local default="$2"
    local var_name="$3"

    # Output directly to terminal to avoid buffering issues
    if [ -n "$default" ]; then
        printf "${BLUE}%s [%s]: ${NC}" "$prompt" "$default" > /dev/tty
    else
        printf "${BLUE}%s: ${NC}" "$prompt" > /dev/tty
    fi

    # Read from terminal directly
    read -r value < /dev/tty

    if [ -z "$value" ] && [ -n "$default" ]; then
        value="$default"
    fi

    eval "$var_name='$value'"
}

prompt_yesno() {
    local prompt="$1"
    local default="$2"
    local var_name="$3"

    local options="[Y/n]"
    [ "$default" = "n" ] && options="[y/N]"

    # Output directly to terminal to avoid buffering issues
    printf "${BLUE}%s %s: ${NC}" "$prompt" "$options" > /dev/tty

    # Read from terminal directly
    read -r value < /dev/tty

    value=$(echo "$value" | tr '[:upper:]' '[:lower:]')

    if [ -z "$value" ]; then
        value="$default"
    fi

    if [ "$value" = "y" ] || [ "$value" = "yes" ]; then
        eval "$var_name='yes'"
    else
        eval "$var_name='no'"
    fi
}

# Prompt for deployment path with validation.
# Ensures the path is a non-empty absolute path, re-prompting on invalid input.
# Usage: prompt_deploy_path <prompt_text> <default_value>
prompt_deploy_path() {
    local prompt_text="$1"
    local default_value="$2"

    while true; do
        prompt_input "$prompt_text" "$default_value" DEPLOY_PATH
        # Remove trailing slash
        DEPLOY_PATH="${DEPLOY_PATH%/}"

        if [ -z "$DEPLOY_PATH" ]; then
            print_error "Deployment path cannot be empty. Please enter an absolute path."
            continue
        fi

        if [[ "$DEPLOY_PATH" != /* ]]; then
            print_error "Deployment path must be an absolute path (starting with /): $DEPLOY_PATH"
            print_info "Example: /home/$DEPLOY_USER/open-ace"
            # Use the suggested default for next iteration
            default_value="/home/$DEPLOY_USER/open-ace"
            continue
        fi

        # Valid absolute path
        break
    done
}

# ============================================================================
# Multi-User Workspace Sudo Configuration
# ============================================================================

# Stop and disable qwen-code-webui systemd service if it exists
# Open ACE will manage qwen-code-webui instances in multi-user mode
stop_webui_systemd_service() {
    # Check if systemd is available
    if ! command -v systemctl &>/dev/null; then
        return 0
    fi

    # Check if qwen-code-webui service exists
    local service_name="qwen-code-webui"
    # List all service unit files and check if our service exists
    if systemctl list-unit-files --type=service 2>/dev/null | grep -q "^${service_name}.service"; then
        print_warning "Detected existing qwen-code-webui systemd service"
        print_info "In multi-user mode, Open ACE automatically manages qwen-code-webui instances"
        print_info "Stopping and disabling standalone qwen-code-webui services..."

        # Stop the service (need sudo for system service)
        if sudo systemctl is-active --quiet "${service_name}.service" 2>/dev/null; then
            sudo systemctl stop "${service_name}.service"
            if [ $? -eq 0 ]; then
                print_success "Stopped ${service_name} service"
            else
                print_warning "Failed to stop ${service_name} service"
            fi
        fi

        # Disable the service (need sudo for system service)
        if sudo systemctl is-enabled --quiet "${service_name}.service" 2>/dev/null; then
            sudo systemctl disable "${service_name}.service"
            if [ $? -eq 0 ]; then
                print_success "Disabled ${service_name} service"
            else
                print_warning "Failed to disable ${service_name} service"
            fi
        fi

        print_info "Open ACE will automatically start qwen-code-webui instances when needed"
    fi

    return 0
}

# Canonical qwen stack versions for the package-method runtime. Keep in sync
# with the Dockerfile pair (qwen-code-webui@0.3.0 + @qwen-code/qwen-code@0.23.3).
QWEBUI_VERSION="0.3.0"
QWEN_CLI_VERSION="0.23.3"

# Node major version, 0 when node is absent (guarded: never aborts the script).
node_major_version() {
    if ! command -v node &>/dev/null; then
        echo 0
        return 0
    fi
    local version
    version="$(node --version 2>/dev/null | sed 's/^v//' | cut -d. -f1 || echo 0)"
    echo "${version:-0}"
}

# Ensure Node >= 22 (required by @qwen-code/qwen-code@0.23.3, engines.node >=22;
# npm only warns EBADENGINE and still exits 0). Upgrades in place via NodeSource
# when an older Node is present; fails explicitly when it cannot reach 22.
ensure_node_22() {
    local major
    major="$(node_major_version)"
    if [ "$major" -ge 22 ]; then
        return 0
    fi
    if [ "$major" -gt 0 ]; then
        print_info "Node ${major} < 22 (required by @qwen-code/qwen-code@${QWEN_CLI_VERSION}); upgrading Node.js..."
    else
        print_info "Node.js not found; installing Node.js 22.x..."
    fi
    if [ "$EUID" -ne 0 ]; then
        print_error "Root required to install/upgrade Node.js. Install Node >= 22 and re-run."
        return 1
    fi
    if command -v dnf &>/dev/null || command -v yum &>/dev/null; then
        curl -fsSL https://rpm.nodesource.com/setup_22.x | bash - \
            || { print_error "NodeSource setup failed."; return 1; }
        if command -v dnf &>/dev/null; then
            dnf install -y nodejs
        else
            yum install -y nodejs
        fi
    elif command -v apt-get &>/dev/null; then
        curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
            || { print_error "NodeSource setup failed."; return 1; }
        apt-get install -y nodejs
    else
        print_error "Cannot install/upgrade Node.js automatically on this system. Install Node >= 22 and re-run."
        return 1
    fi
    major="$(node_major_version)"
    if [ "$major" -lt 22 ]; then
        print_error "Node upgrade did not reach >= 22 (found: ${major}). Refusing to continue."
        return 1
    fi
    print_success "Node.js $(node --version) active"
    return 0
}

# Single gated, pinned install path for the qwen stack. EVERY deployment path
# (fresh install, existing-but-missing webui, and upgrades of existing
# webui/CLI) funnels through here: Node gate first, then explicit pinned
# versions, then verification. Never installs an unpinned/latest version.
install_qwen_stack() {
    ensure_node_22 || return 1
    if ! command -v npm &>/dev/null; then
        print_error "npm not available after Node setup; cannot install the qwen stack."
        return 1
    fi
    print_info "Installing qwen-code-webui@${QWEBUI_VERSION} + @qwen-code/qwen-code@${QWEN_CLI_VERSION}..."
    if ! npm install -g "qwen-code-webui@0.3.0"; then
        print_error "Failed to install qwen-code-webui@${QWEBUI_VERSION}"
        return 1
    fi
    if ! npm install -g "@qwen-code/qwen-code@0.23.3"; then
        print_error "Failed to install @qwen-code/qwen-code@${QWEN_CLI_VERSION}"
        return 1
    fi
    if ! command -v qwen-code-webui &>/dev/null; then
        print_error "qwen-code-webui not on PATH after install"
        return 1
    fi
    # Verify the webui that will actually be LAUNCHED (PR #3386 R15 review):
    # the version contract is the webui+CLI pair, but a stale binary at a
    # candidate location can shadow the fresh npm install (e.g. npm updates
    # /usr/bin while an old /usr/local/bin entry wins resolution). Resolve
    # with the same resolver the runtime/sudoers config uses and require an
    # exact version match there — never trust presence alone.
    local webui_exe webui_ver
    webui_exe="$(find_webui_executable 2>/dev/null)"
    if [ -z "$webui_exe" ]; then
        webui_exe="$(command -v qwen-code-webui)"
    fi
    if [ -z "$webui_exe" ]; then
        print_error "qwen-code-webui executable not found after install"
        return 1
    fi
    webui_ver="$("$webui_exe" --version 2>/dev/null | head -n 1 | tr -d '[:space:]')"
    if [ "${webui_ver#v}" != "${QWEBUI_VERSION}" ]; then
        print_error "qwen-code-webui version verification failed at ${webui_exe}"
        print_error "expected ${QWEBUI_VERSION}, got: ${webui_ver:-none} — a stale binary is shadowing the npm install; remove it or fix PATH order."
        return 1
    fi
    # Exact-match verification (plain grep -q would also accept 0.23.30 /
    # 10.23.3 / any surrounding text — PR #3386 review): normalize the first
    # output line and compare as a whole string.
    local installed_ver
    installed_ver="$(qwen --version 2>/dev/null | head -n 1 | tr -d '[:space:]')"
    if [ "${installed_ver#v}" != "${QWEN_CLI_VERSION}" ]; then
        print_error "qwen-code CLI version verification failed (expected ${QWEN_CLI_VERSION}, got: ${installed_ver:-none})"
        return 1
    fi
    print_success "qwen stack ready: webui@${QWEBUI_VERSION} + cli@${QWEN_CLI_VERSION}"
    return 0
}


# Create symlinks in /usr/bin for qwen-code-webui and qwen-code executables
# This ensures all users can access these commands regardless of npm global install location
# Install the qwen stack ONLY when this deployment actually uses it, and
# only AFTER the fresh/upgrade decision (PR #3386 review):
#  - workspace capabilities enabled (WORKSPACE_ENABLED / multi-user), or
#  - a managed stack already exists on this host (its upgrade must reach the
#    pinned versions).
# API-only deployments (--config WORKSPACE_ENABLED=false /
# WORKSPACE_MULTI_USER_MODE=false, no existing stack) skip Node/npm entirely,
# and a declined upgrade never mutates Node or global npm packages.
maybe_install_qwen_stack() {
    if [ "$WORKSPACE_ENABLED" != "true" ] \
        && [ "$WORKSPACE_MULTI_USER_MODE" != "true" ] \
        && ! command -v qwen-code-webui >/dev/null 2>&1 \
        && ! command -v qwen >/dev/null 2>&1; then
        print_info "Workspace disabled and no existing qwen stack found; skipping qwen stack installation (API-only deployment)."
        return 0
    fi
    if ! install_qwen_stack; then
        print_error "qwen stack installation/verification failed (Node >= 22 required by @qwen-code/qwen-code@${QWEN_CLI_VERSION})."
        print_error "Fix Node/npm and re-run."
        exit 1
    fi
}

# Deploy-mode variant of maybe_install_qwen_stack() (see its docstring).
maybe_install_qwen_stack_remote() {
    local remote="$1"
    # Existing remote deployments may be API-only, and interactive_config()
    # only reads the LOCAL config.json — for an interactively confirmed
    # remote upgrade WORKSPACE_ENABLED/WORKSPACE_MULTI_USER_MODE would still
    # hold their defaults. Load the flags from the remote config before
    # deciding (PR #3386 review); a missing/unreadable config keeps the
    # defaults (fresh install).
    # One-liner over ssh (single-quoted remote command, python uses only
    # double quotes): macOS bash 3.2 fails to parse a heredoc inside $( )
    # command substitution when the script arrives via `bash -c`, which is
    # exactly how the installer tests execute these functions.
    # Semantics: whole config absent (fresh install) -> "missing" (keep this
    # deployment's params); existing config -> per-key values with the
    # RUNTIME defaults (WorkspaceConfig false) for missing keys, so
    # pre-workspace API-only deployments are not forced onto the qwen stack
    # (PR #3386 review). An unreadable config also falls back to "missing".
    local flags
    flags="$(ssh "$remote" 'python3 -c "import json,os; p=os.path.expanduser(\"~/.open-ace/config.json\"); print(\"missing\") if not os.path.exists(p) else print(str(json.load(open(p)).get(\"workspace\",{}).get(\"enabled\",False)).lower(), str(((json.load(open(p)).get(\"workspace\",{}).get(\"isolation\") or {}).get(\"backend\",\"shared\") != \"shared\") or bool(json.load(open(p)).get(\"workspace\",{}).get(\"multi_user_mode\",False))).lower())"' 2>/dev/null || echo missing)"
    if [ "$flags" != "missing" ] && [ -n "$flags" ]; then
        WORKSPACE_ENABLED="${flags%% *}"
        WORKSPACE_MULTI_USER_MODE="${flags##* }"
        print_info "Remote config: WORKSPACE_ENABLED=$WORKSPACE_ENABLED WORKSPACE_MULTI_USER_MODE=$WORKSPACE_MULTI_USER_MODE"
    fi
    if [ "$WORKSPACE_ENABLED" != "true" ] \
        && [ "$WORKSPACE_MULTI_USER_MODE" != "true" ] \
        && ! ssh "$remote" "command -v qwen-code-webui >/dev/null 2>&1 || command -v qwen >/dev/null 2>&1"; then
        print_info "Workspace disabled and no existing qwen stack on ${remote}; skipping qwen stack installation (API-only deployment)."
        return 0
    fi
    if ! ensure_qwen_stack_remote "$remote"; then
        print_error "Remote qwen stack installation/verification failed."
        exit 1
    fi
}

# Ensure the qwen stack (Node >= 22 + pinned webui/CLI) on a REMOTE deploy
# target via ssh — the deploy-mode equivalent of install_qwen_stack(). Runs
# the same gate/versions/verification; sudo is used on the remote when the
# login user is not root. Fails hard so a remote deploy never finishes with
# app code updated but the old webui/CLI (and possibly Node 20) still active.
ensure_qwen_stack_remote() {
    local remote="$1"
    print_info "Ensuring qwen stack on ${remote} (Node >= 22 + webui@${QWEBUI_VERSION} + cli@${QWEN_CLI_VERSION})..."
    # sudo is chosen per-host, never unconditional (PR #3386 review): root
    # without sudo must work; a user-scoped npm (nvm / writable prefix) must
    # install directly; sudo is only used when non-root AND passwordless.
    if ssh "$remote" bash -s -- "$QWEBUI_VERSION" "$QWEN_CLI_VERSION" <<'REMOTE_QWEN_SCRIPT'
set -e
WEBUI_VER="$1"
CLI_VER="$2"
node_major() {
    if command -v node >/dev/null 2>&1; then
        node --version 2>/dev/null | sed 's/^v//' | cut -d. -f1
    else
        echo 0
    fi
}
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
        SUDO="sudo"
    fi
fi
if [ "$(node_major)" -lt 22 ]; then
    echo "Node < 22 on remote; installing/upgrading via NodeSource..."
    if [ "$(id -u)" -ne 0 ] && [ -z "$SUDO" ]; then
        echo "ERROR: non-root login without passwordless sudo cannot upgrade Node; install Node >= 22 manually and re-run." >&2
        exit 1
    fi
    if command -v apt-get >/dev/null 2>&1; then
        curl -fsSL https://deb.nodesource.com/setup_22.x | ${SUDO} bash -
        ${SUDO} apt-get install -y nodejs
    elif command -v dnf >/dev/null 2>&1; then
        curl -fsSL https://rpm.nodesource.com/setup_22.x | ${SUDO} bash -
        ${SUDO} dnf install -y nodejs
    elif command -v yum >/dev/null 2>&1; then
        curl -fsSL https://rpm.nodesource.com/setup_22.x | ${SUDO} bash -
        ${SUDO} yum install -y nodejs
    else
        echo "ERROR: cannot install Node.js on remote (no supported package manager); install Node >= 22 manually and re-run." >&2
        exit 1
    fi
fi
if [ "$(node_major)" -lt 22 ]; then
    echo "ERROR: Node >= 22 required on remote (found $(node_major))" >&2
    exit 1
fi
command -v npm >/dev/null 2>&1 || { echo "ERROR: npm not available on remote" >&2; exit 1; }
# npm strategy: install directly when the global prefix is writable by the
# login user (nvm / user-scoped installs); use sudo only for system prefixes.
NPM_PREFIX="$(npm config get prefix 2>/dev/null || true)"
NPM_CMD=(npm)
if [ -n "$NPM_PREFIX" ] && [ ! -w "$NPM_PREFIX" ]; then
    if [ -n "$SUDO" ]; then
        NPM_CMD=(sudo npm)
    else
        echo "ERROR: npm prefix ${NPM_PREFIX} is not writable and no sudo is available on the remote." >&2
        exit 1
    fi
fi
"${NPM_CMD[@]}" install -g "qwen-code-webui@0.3.0"
"${NPM_CMD[@]}" install -g "@qwen-code/qwen-code@0.23.3"
command -v qwen-code-webui >/dev/null 2>&1 || { echo "ERROR: qwen-code-webui not on PATH after install" >&2; exit 1; }
INSTALLED_VER="$(qwen --version 2>/dev/null | head -n 1 | tr -d '[:space:]')"
[ "${INSTALLED_VER#v}" = "${CLI_VER}" ] || { echo "ERROR: qwen CLI version mismatch on remote (expected ${CLI_VER}, got ${INSTALLED_VER:-none})" >&2; exit 1; }
echo "REMOTE_QWEN_STACK_OK"
REMOTE_QWEN_SCRIPT
    then
        print_success "qwen stack ready on ${remote}"
        return 0
    fi
    print_error "Failed to install/verify the qwen stack on ${remote}."
    print_error "Ensure Node >= 22 and a writable npm prefix (or sudo) work on the remote, then re-run."
    return 1
}

create_webui_symlinks() {
    # Check if running as root (required to write to /usr/bin)
    if [ "$EUID" -ne 0 ]; then
        print_warning "Not running as root, cannot create symlinks in /usr/bin"
        print_info "Symlinks will be created by the installer if run with sudo"
        return 0
    fi

    print_info "Creating symlinks in /usr/bin..."

    # Find npm global bin directory
    local npm_bin_dir=""
    if command -v npm &>/dev/null; then
        npm_bin_dir=$(npm bin -g 2>/dev/null || npm prefix -g 2>/dev/null | xargs -I{} echo "{}/bin")
    fi

    # Common npm global bin locations
    local candidates=(
        "$npm_bin_dir"
        "/usr/local/bin"
        "/usr/bin"
        "$HOME/.npm-global/bin"
    )

    # Find actual executable locations
    local webui_actual=""
    local qwen_actual=""

    for dir in "${candidates[@]}"; do
        if [ -n "$dir" ] && [ -d "$dir" ]; then
            if [ -x "$dir/qwen-code-webui" ] && [ -z "$webui_actual" ]; then
                webui_actual="$dir/qwen-code-webui"
            fi
            if [ -x "$dir/qwen" ] && [ -z "$qwen_actual" ]; then
                qwen_actual="$dir/qwen"
            fi
        fi
    done

    # Also check using which/command -v
    if [ -z "$webui_actual" ] && command -v qwen-code-webui &>/dev/null; then
        webui_actual=$(which qwen-code-webui 2>/dev/null || command -v qwen-code-webui)
    fi
    if [ -z "$qwen_actual" ] && command -v qwen &>/dev/null; then
        qwen_actual=$(which qwen 2>/dev/null || command -v qwen)
    fi

    # Create symlink for qwen-code-webui
    if [ -n "$webui_actual" ] && [ -x "$webui_actual" ]; then
        local webui_link="/usr/bin/qwen-code-webui"
        if [ "$webui_actual" != "$webui_link" ]; then
            # Remove existing symlink or file if it exists
            if [ -L "$webui_link" ] || [ -e "$webui_link" ]; then
                rm -f "$webui_link"
            fi
            # Create new symlink
            if ln -sf "$webui_actual" "$webui_link"; then
                print_success "Created symlink: $webui_link -> $webui_actual"
            else
                print_warning "Failed to create symlink for qwen-code-webui"
            fi
        else
            print_info "qwen-code-webui already in /usr/bin, no symlink needed"
        fi
    else
        print_warning "qwen-code-webui executable not found, cannot create symlink"
    fi

    # Create symlink for qwen-code (qwen CLI)
    if [ -n "$qwen_actual" ] && [ -x "$qwen_actual" ]; then
        local qwen_link="/usr/bin/qwen"
        if [ "$qwen_actual" != "$qwen_link" ]; then
            # Remove existing symlink or file if it exists
            if [ -L "$qwen_link" ] || [ -e "$qwen_link" ]; then
                rm -f "$qwen_link"
            fi
            # Create new symlink
            if ln -sf "$qwen_actual" "$qwen_link"; then
                print_success "Created symlink: $qwen_link -> $qwen_actual"
            else
                print_warning "Failed to create symlink for qwen"
            fi
        else
            print_info "qwen already in /usr/bin, no symlink needed"
        fi
    else
        print_warning "qwen executable not found, cannot create symlink"
    fi

    return 0
}

# Find qwen-code-webui executable
find_webui_executable() {
    local candidates=(
        "/usr/bin/qwen-code-webui"
        "/usr/local/bin/qwen-code-webui"
        "/opt/qwen-code-webui/bin/qwen-code-webui"
        "$HOME/.local/bin/qwen-code-webui"
        "$HOME/.npm-global/bin/qwen-code-webui"
    )

    # First, check if qwen-code-webui is already installed
    for candidate in "${candidates[@]}"; do
        if [ -x "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done

    # Try to find in PATH (command -v: POSIX builtin — `which` is absent on
    # minimal hosts and would silently yield an empty-but-successful resolve)
    if command -v qwen-code-webui &>/dev/null; then
        command -v qwen-code-webui
        return 0
    fi

    # Not found: EVERY install path (npm present or not) funnels through the
    # single gated, pinned installer — an unpinned `npm install -g <pkg>`
    # would follow npm's "latest" (currently engines.node >=22) past a mere
    # EBADENGINE warning and leave an unsupported Node/CLI combination.
    print_warning "qwen-code-webui not found" >&2
    if ! install_qwen_stack >&2; then
        print_error "Failed to install the qwen stack (Node >= 22 gate or pinned install failed)" >&2
        return 1
    fi
    create_webui_symlinks >&2
    # Try to find again after installation
    if command -v qwen-code-webui &>/dev/null; then
        which qwen-code-webui
        return 0
    fi
    for candidate in "${candidates[@]}"; do
        if [ -x "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done

    return 1
}

# Install the cross-user agent launcher wrapper (Issue #1395).
# The wrapper lets the openace service launch agent CLIs (claude-code/qwen-code/
# openclaw) with cwd=project_path under a user-private repo, by chdir'ing as
# root then dropping to the target user via runuser. Must run BEFORE
# configure_sudoers so the sudoers rule (which keys off -x $wrapper_path) sees it.
install_run_as_wrapper() {
    local install_dir="$1"
    local src="$install_dir/scripts/openace-run-as.sh"
    local dst="/usr/local/bin/openace-run-as"

    if [ ! -f "$src" ]; then
        print_warning "openace-run-as.sh not found at $src; skipping wrapper install"
        return 1
    fi
    if ! cp "$src" "$dst" 2>/dev/null; then
        print_warning "Failed to copy openace-run-as.sh to $dst (need root?)"
        return 1
    fi
    chown root:root "$dst" 2>/dev/null || true
    chmod 755 "$dst"

    local guard_src="$install_dir/app/modules/workspace/autonomous/agent_bin"
    local guard_dst="/usr/local/libexec/openace-agent-bin"
    if [ ! -d "$guard_src" ]; then
        print_warning "Autonomous agent command guards not found at $guard_src"
        return 1
    fi
    install -d -o root -g root -m 755 "$guard_dst" || return 1
    local guard_name
    for guard_name in _guard_exec.py git gh python python3 pytest; do
        if [ ! -f "$guard_src/$guard_name" ]; then
            print_warning "Missing autonomous agent command guard: $guard_name"
            return 1
        fi
        install -o root -g root -m 755 "$guard_src/$guard_name" "$guard_dst/$guard_name" \
            || return 1
    done

    # The AI process must never share the repository owner's GitHub/SSH
    # credentials.  Provision a locked, non-login principal used only by the
    # isolated run-as path; the wrapper grants per-worktree ACLs at launch.
    if ! id openace-agent >/dev/null 2>&1; then
        local nologin_shell
        nologin_shell="$(command -v nologin 2>/dev/null || echo /bin/false)"
        useradd --system --create-home --home-dir /var/lib/openace-agent \
            --shell "$nologin_shell" openace-agent || {
            print_warning "Failed to create credentialless openace-agent account"
            return 1
        }
    fi

    # Issue #2018: install the launch-validation helper (account pin + path
    # confinement) consumed by openace-run-as --isolated. Autonomous-dev only.
    local validate_src="$install_dir/scripts/openace-validate-launch"
    local validate_dst="/usr/local/libexec/openace-validate-launch"
    if [ ! -f "$validate_src" ]; then
        print_warning "openace-validate-launch not found at $validate_src"
        return 1
    fi
    install -d -o root -g root -m 755 "$(dirname "$validate_dst")" || return 1
    install -o root -g root -m 755 "$validate_src" "$validate_dst" || return 1

    # Single source of truth for the account pin + workspace roots, shared by
    # the wrapper and its sudoers provisioning. root:root 0644 so the openace
    # service account can read but not alter the constraints.
    local agent_account="${OPENACE_AUTONOMOUS_AGENT_ACCOUNT:-openace-agent}"
    install -d -o root -g root -m 755 /etc/openace || return 1
    cat > /etc/openace/agent-launcher.conf <<CONF_EOF
# Issue #2018: constraints for openace-run-as --isolated.
# root:root 0644 — the openace service account can read but not edit this file.
OPENACE_AUTONOMOUS_AGENT_ACCOUNT="${agent_account}"
ALLOWED_WORKSPACE_ROOTS="/home /workspace"
CONF_EOF
    chown root:root /etc/openace/agent-launcher.conf 2>/dev/null || true
    chmod 0644 /etc/openace/agent-launcher.conf
    print_success "Installed run-as wrapper to $dst"
    return 0
}

# Find visudo command with fallback and validation.
# Returns the visudo command path on success, or returns 1 on failure.
_find_visudo() {
    # Expand PATH to include standard sbin directories for fallback scenarios
    export PATH="/usr/sbin:/usr/local/sbin:$PATH"

    local visudo_cmd="/usr/sbin/visudo"
    if [ ! -x "$visudo_cmd" ]; then
        visudo_cmd="visudo"  # fallback to PATH lookup
    fi

    # Verify the command exists and is executable
    if ! command -v "$visudo_cmd" &>/dev/null; then
        print_error "visudo command not found. Please ensure sudo is properly installed."
        return 1
    fi

    echo "$visudo_cmd"
}

# Configure the minimal privilege required by every local autonomous workflow,
# including the default single-user install.  This is intentionally separate
# from the broad multi-user workspace sudoers file.
configure_autonomous_agent_sudoers() {
    local run_user="$1"
    local install_dir="$2"
    local wrapper_path="/usr/local/bin/openace-run-as"
    local sudoers_file="/etc/sudoers.d/open-ace-autonomous-agent"

    install_run_as_wrapper "$install_dir" || return 1
    cat > "$sudoers_file" << SUDOERS_EOF
# Credentialless autonomous agent launcher (generated by Open ACE installer)
$run_user ALL=(root) NOPASSWD: $wrapper_path --isolated *
SUDOERS_EOF
    chmod 440 "$sudoers_file"

    # Validate sudoers syntax
    local visudo_cmd
    if ! visudo_cmd="$(_find_visudo)"; then
        unlink "$sudoers_file" 2>/dev/null || true
        return 1
    fi
    if ! $visudo_cmd -c -f "$sudoers_file" >/dev/null 2>&1; then
        unlink "$sudoers_file" 2>/dev/null || true
        print_warning "Invalid autonomous agent sudoers configuration"
        return 1
    fi
    # Retire the standalone broad rule emitted by older/manual deployments.
    # The new file above is already validated and grants the same service user
    # only the isolated form, so leaving this file active would negate it.
    local legacy_sudoers_file="/etc/sudoers.d/openace-run-as"
    if [ -f "$legacy_sudoers_file" ] && grep -qF "$wrapper_path" "$legacy_sudoers_file"; then
        mv "$legacy_sudoers_file" "${legacy_sudoers_file}.disabled.$(date +%s)"
        print_warning "Disabled legacy broad autonomous-agent sudoers rule"
    fi
    print_success "Configured credentialless autonomous agent launcher for $run_user"
}

# Install the same credentialless-agent boundary on an SSH deployment target.
# Both fresh installs and upgrades call this after copying the current scripts.
configure_autonomous_agent_remote() {
    local remote="$1"
    local target_path="$2"
    local staged_wrapper
    local staged_validate

    staged_wrapper=$(ssh "$remote" "mktemp /tmp/openace-run-as.XXXXXX") || return 1
    if ! [[ "$staged_wrapper" =~ ^/tmp/openace-run-as\.[A-Za-z0-9]+$ ]]; then
        print_warning "Remote host returned an invalid wrapper staging path"
        return 1
    fi
    staged_validate=$(ssh "$remote" "mktemp /tmp/openace-validate-launch.XXXXXX") || {
        ssh "$remote" "rm -f '$staged_wrapper'" 2>/dev/null || true
        return 1
    }
    if ! [[ "$staged_validate" =~ ^/tmp/openace-validate-launch\.[A-Za-z0-9]+$ ]]; then
        print_warning "Remote host returned an invalid validate-launch staging path"
        ssh "$remote" "rm -f '$staged_wrapper' '$staged_validate'" 2>/dev/null || true
        return 1
    fi
    if ! scp "$SOURCE_DIR/scripts/openace-run-as.sh" "$remote:$staged_wrapper"; then
        ssh "$remote" "rm -f '$staged_wrapper' '$staged_validate'" 2>/dev/null || true
        return 1
    fi
    if ! scp "$SOURCE_DIR/scripts/openace-validate-launch" "$remote:$staged_validate"; then
        ssh "$remote" "rm -f '$staged_wrapper' '$staged_validate'" 2>/dev/null || true
        return 1
    fi
    if ! ssh "$remote" "bash -s -- '$staged_wrapper' '$staged_validate' '$DEPLOY_USER' '$target_path'" <<'REMOTE_AUTONOMOUS_SETUP'
set -euo pipefail
staged_wrapper="$1"
staged_validate="$2"
deploy_user="$3"
target_path="$4"
rule_tmp=""
conf_tmp=""
cleanup_remote_setup() {
    rm -f "$staged_wrapper" "$staged_validate" "$rule_tmp" "$conf_tmp"
}
trap cleanup_remote_setup EXIT HUP INT TERM
as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

as_root install -o root -g root -m 755 "$staged_wrapper" /usr/local/bin/openace-run-as
as_root install -d -o root -g root -m 755 /usr/local/libexec
as_root install -o root -g root -m 755 "$staged_validate" /usr/local/libexec/openace-validate-launch
guard_src="$target_path/app/modules/workspace/autonomous/agent_bin"
guard_dst="/usr/local/libexec/openace-agent-bin"
[ -d "$guard_src" ] || { echo "Missing autonomous agent command guards: $guard_src" >&2; exit 1; }
as_root install -d -o root -g root -m 755 "$guard_dst"
for guard_name in _guard_exec.py git gh python python3 pytest; do
    [ -f "$guard_src/$guard_name" ] || { echo "Missing agent guard: $guard_name" >&2; exit 1; }
    as_root install -o root -g root -m 755 "$guard_src/$guard_name" "$guard_dst/$guard_name"
done
if ! id openace-agent >/dev/null 2>&1; then
    nologin_shell="$(command -v nologin 2>/dev/null || echo /bin/false)"
    as_root useradd --system --create-home --home-dir /var/lib/openace-agent \
        --shell "$nologin_shell" openace-agent
fi

# Issue #2018: write the constraint conf (account pin + workspace roots) shared
# by the wrapper. Stage to a dot-file then rename atomically so interruption
# cannot leave a partial conf that fail-closes the launcher.
agent_account="${OPENACE_AUTONOMOUS_AGENT_ACCOUNT:-openace-agent}"
conf_tmp="$(mktemp)"
cat > "$conf_tmp" <<CONF_EOF
# Issue #2018: constraints for openace-run-as --isolated.
# root:root 0644 — the openace service account can read but not edit this file.
OPENACE_AUTONOMOUS_AGENT_ACCOUNT="${agent_account}"
ALLOWED_WORKSPACE_ROOTS="/home /workspace"
CONF_EOF
as_root install -d -o root -g root -m 755 /etc/openace
as_root install -o root -g root -m 644 "$conf_tmp" /etc/openace/.agent-launcher.conf.new
as_root mv /etc/openace/.agent-launcher.conf.new /etc/openace/agent-launcher.conf

service_user="$(systemctl show open-ace.service -p User --value 2>/dev/null || true)"
[ -n "$service_user" ] || service_user="$deploy_user"
if ! [[ "$service_user" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || ! id "$service_user" >/dev/null 2>&1; then
    echo "Invalid remote open-ace service user: $service_user" >&2
    exit 1
fi
rule_tmp="$(mktemp)"
printf '%s\n' \
    '# Credentialless autonomous agent launcher (generated by Open ACE installer)' \
    "$service_user ALL=(root) NOPASSWD: /usr/local/bin/openace-run-as --isolated *" \
    > "$rule_tmp"
# Validate before touching the active sudoers include. Install to an ignored
# dot-file first, then rename atomically so interruption cannot leave a partial
# rule that locks out subsequent sudo recovery.
local visudo_cmd
if ! visudo_cmd="$(_find_visudo)"; then
    rm -f "$rule_tmp"
    exit 1
fi
as_root "$visudo_cmd" -c -f "$rule_tmp" >/dev/null
as_root install -o root -g root -m 440 "$rule_tmp" \
    /etc/sudoers.d/.open-ace-autonomous-agent.new
as_root mv /etc/sudoers.d/.open-ace-autonomous-agent.new \
    /etc/sudoers.d/open-ace-autonomous-agent

if [ -f /etc/sudoers.d/openace-run-as ] && \
   grep -qF /usr/local/bin/openace-run-as /etc/sudoers.d/openace-run-as; then
    as_root mv /etc/sudoers.d/openace-run-as \
        "/etc/sudoers.d/openace-run-as.disabled.$(date +%s)"
fi

service_file="$(systemctl show open-ace.service -p FragmentPath --value 2>/dev/null || true)"
if [ -n "$service_file" ] && [ -f "$service_file" ]; then
    if grep -q '^NoNewPrivileges=' "$service_file"; then
        as_root sed -i 's/^NoNewPrivileges=.*/NoNewPrivileges=false/' "$service_file"
    else
        as_root sed -i '/^\[Service\]/a NoNewPrivileges=false' "$service_file"
    fi
    as_root systemctl daemon-reload
fi
REMOTE_AUTONOMOUS_SETUP
    then
        print_warning "Failed to configure credentialless autonomous agent on $remote"
        return 1
    fi
    print_success "Configured credentialless autonomous agent on $remote"
}

# Install the cross-user file write wrapper (Issue #1916).
# In Package non-root multi-user mode the service account cannot write to a
# user's 0700 home directory, and cp/tee/mv are NOT in the sudoers OPENACE_UTILS
# whitelist. This wrapper is invoked as root (via a dedicated sudoers rule) and
# drops to the target user via runuser to write uploaded file content. Must run
# BEFORE configure_sudoers so the sudoers rule (which keys off -x $wrapper_path)
# sees it.
install_write_as_wrapper() {
    local install_dir="$1"
    local src="$install_dir/scripts/openace-write-as.sh"
    local dst="/usr/local/bin/openace-write-as"

    if [ ! -f "$src" ]; then
        print_warning "openace-write-as.sh not found at $src; skipping wrapper install"
        return 1
    fi
    if ! cp "$src" "$dst" 2>/dev/null; then
        print_warning "Failed to copy openace-write-as.sh to $dst (need root?)"
        return 1
    fi
    chown root:root "$dst" 2>/dev/null || true
    chmod 755 "$dst"
    print_success "Installed write-as wrapper to $dst"
    return 0
}

# Install a generic wrapper script to /usr/local/bin/.
# Used by install_chown_wrapper, install_useradd_wrapper, etc.
_install_wrapper() {
    local name="$1"
    local install_dir="$2"
    local src="$install_dir/scripts/${name}.sh"
    local dst="/usr/local/bin/${name}"

    if [ ! -f "$src" ]; then
        print_warning "${name}.sh not found at $src; skipping wrapper install"
        return 1
    fi
    if ! cp "$src" "$dst" 2>/dev/null; then
        print_warning "Failed to copy ${name}.sh to $dst (need root?)"
        return 1
    fi
    chown root:root "$dst" 2>/dev/null || true
    chmod 755 "$dst"
    print_success "Installed $name wrapper to $dst"
    return 0
}

# Install the privileged data fetch wrapper (Issue #3145).
# This wrapper is required when FETCH_USE_SUDO=true in multi-user systemd deployments.
# It allows the scheduler to run fetch scripts with root privileges to read
# user home directories, then drops privileges to write to the database.
# Must run BEFORE configure_sudoers so the sudoers rule (which keys off -x $wrapper_path)
# sees it.
install_fetch_wrapper() {
    local install_dir="$1"
    local src="$install_dir/scripts/openace-fetch-wrapper"
    local dst="/usr/local/bin/openace-fetch-wrapper"

    if [ ! -f "$src" ]; then
        print_warning "openace-fetch-wrapper not found at $src; skipping wrapper install"
        return 1
    fi
    if ! cp "$src" "$dst" 2>/dev/null; then
        print_warning "Failed to copy openace-fetch-wrapper to $dst (need root?)"
        return 1
    fi
    chown root:root "$dst" 2>/dev/null || true
    chmod 755 "$dst"

    # Create audit log directory
    install -d -o root -g root -m 755 /var/log/openace 2>/dev/null || true

    print_success "Installed fetch wrapper to $dst"
    return 0
}

install_git_gh_wrappers() {
    local install_dir="$1"
    local config_src_dir="$install_dir/config/openace"

    if [ ! -f "$install_dir/scripts/openace-git.py" ] || [ ! -f "$install_dir/scripts/openace-gh.py" ]; then
        print_warning "openace git/gh wrappers not found under $install_dir/scripts; skipping"
        return 1
    fi
    if [ ! -f "$config_src_dir/git-wrapper.json" ] || [ ! -f "$config_src_dir/gh-wrapper.json" ]; then
        print_warning "openace git/gh wrapper config not found under $config_src_dir; skipping"
        return 1
    fi

    install -o root -g root -m 0755 "$install_dir/scripts/openace-git.py" /usr/local/bin/openace-git || return 1
    install -o root -g root -m 0755 "$install_dir/scripts/openace-gh.py" /usr/local/bin/openace-gh || return 1
    install -d -o root -g root -m 0755 /etc/openace || return 1
    install -o root -g root -m 0644 "$config_src_dir/git-wrapper.json" /etc/openace/git-wrapper.json || return 1
    install -o root -g root -m 0644 "$config_src_dir/gh-wrapper.json" /etc/openace/gh-wrapper.json || return 1

    print_success "Installed openace git/gh wrappers and config"
    return 0
}

# Install the chown wrapper BEFORE configure_sudoers (Issue #2349):
# the sudoers rule keys off `[ -x /usr/local/bin/openace-chown ]`.
install_chown_wrapper() {
    _install_wrapper "openace-chown" "$1"
}

# Install the useradd wrapper BEFORE configure_sudoers (Issue #2349):
# the sudoers rule keys off `[ -x /usr/local/bin/openace-useradd ]`.
install_useradd_wrapper() {
    _install_wrapper "openace-useradd" "$1"
}

# Install the cat wrapper BEFORE configure_sudoers (Issue #2349):
# the sudoers rule keys off `[ -x /usr/local/bin/openace-cat ]`.
install_cat_wrapper() {
    _install_wrapper "openace-cat" "$1"
}

# Install the mkdir wrapper BEFORE configure_sudoers (Issue #2349):
# the sudoers rule keys off `[ -x /usr/local/bin/openace-mkdir ]`.
install_mkdir_wrapper() {
    _install_wrapper "openace-mkdir" "$1"
}

# Install the rm wrapper BEFORE configure_sudoers (Issue #2349):
# the sudoers rule keys off `[ -x /usr/local/bin/openace-rm ]`.
install_rm_wrapper() {
    _install_wrapper "openace-rm" "$1"
}

# Install the webui-launch wrapper for secure inline env-var passthrough.
# This replaces the insecure /usr/bin/env * sudoers rule (Issue #2305 review).
# The wrapper must be installed BEFORE configure_sudoers so the sudoers rule
# (which keys off -x /usr/local/bin/openace-webui-launch) sees it.
install_webui_launch_wrapper() {
    local install_dir="$1"
    local src="$install_dir/scripts/openace-webui-launch.sh"
    local dst="/usr/local/bin/openace-webui-launch"

    if [ ! -f "$src" ]; then
        print_warning "openace-webui-launch.sh not found at $src; skipping"
        return 1
    fi
    if ! cp "$src" "$dst" 2>/dev/null; then
        print_warning "Failed to copy openace-webui-launch.sh to $dst (need root?)"
        return 1
    fi
    chown root:root "$dst" 2>/dev/null || true
    chmod 755 "$dst"
    print_success "Installed webui-launch wrapper to $dst"
    return 0
}

# Install the confined-launch wrapper + its root-owned policy file (Issue #3431,
# Option 1). Harmless until an operator sets workspace.isolation.backend to
# "bwrap", "local-gvisor" or "local-kata": the wrapper is only invoked then. The policy file pins which
# executables the root wrapper may start as a user and the PATH they see; an
# existing file keeps its entries and only gains the current webui path. Must
# run BEFORE configure_sudoers (the rule keys off -x on the wrapper).
install_webui_confine_wrapper() {
    local install_dir="$1"
    local src="$install_dir/scripts/openace-webui-confine.py"
    local dst="/usr/local/bin/openace-webui-confine"
    local policy="/etc/openace/webui-confine.json"

    if [ ! -f "$src" ]; then
        print_warning "openace-webui-confine.py not found at $src; skipping"
        return 1
    fi
    if ! install -o root -g root -m 0755 "$src" "$dst" 2>/dev/null; then
        print_warning "Failed to install $dst (need root?)"
        return 1
    fi

    local webui_path="/usr/bin/qwen-code-webui"
    if [ ! -x "$webui_path" ]; then
        webui_path=$(find_webui_executable 2>/dev/null)
    fi
    local node_dir=""
    if command -v node >/dev/null 2>&1; then
        node_dir=$(dirname "$(command -v node)")
    fi
    install -d -o root -g root -m 0755 /etc/openace
    # shellcheck disable=SC2016  # single-quoted Python, expanded by python3
    if ! POLICY="$policy" WEBUI="$webui_path" NODE_DIR="$node_dir" python3 -c '
import json, os
path, webui, node_dir = os.environ["POLICY"], os.environ["WEBUI"], os.environ["NODE_DIR"]
data = {}
if os.path.exists(path):
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
webuis = [w for w in data.get("webui", []) if isinstance(w, str)]
if webui and webui not in webuis:
    webuis.append(webui)
parts = [p for p in data.get("path", "/usr/local/bin:/usr/bin:/bin").split(":") if p]
if node_dir and node_dir not in parts:
    parts.insert(0, node_dir)
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    # keep every other key the operator set (bases, denied_groups, ...)
    json.dump(dict(data, webui=webuis, path=":".join(parts)), handle, indent=2)
    handle.write("\n")
os.replace(tmp, path)
'; then
        print_warning "Failed to write $policy"
        return 1
    fi
    chown root:root "$policy"
    chmod 0644 "$policy"
    print_success "Installed webui-confine wrapper to $dst (policy: $policy)"
    if ! command -v bwrap >/dev/null 2>&1; then
        print_info "Confined workspaces (workspace.isolation.backend=\"bwrap\") also need bubblewrap: apt-get install bubblewrap / dnf install bubblewrap"
    fi
    return 0
}

# Configure ACL for workspace users' transcript directories (Issue #2733).
# Grants the Open ACE service account read access to Qwen transcript directories
# so the fetch script can import session messages into PostgreSQL.
#
# The ACL configuration is:
#   1. Execute-only (x) on the user's home directory for traversal
#   2. Read+execute (r-X) on .qwen/projects directory recursively
#   3. Default ACL so newly created directories/files inherit access
#
# This follows the least-privilege principle: only transcript directories are
# accessible, not the user's entire home directory.
configure_transcript_acl() {
    local service_user="$1"  # Open ACE service account (e.g., openace, ivyent)
    local workspace_users="$2"  # Space-separated list of workspace users

    # Check if setfacl is available
    if ! command -v setfacl &>/dev/null; then
        print_warning "setfacl not found, cannot configure transcript ACL"
        print_info "Install the 'acl' package: apt install acl OR yum install acl"
        return 1
    fi

    # Check if running as root
    if [ "$(id -u)" -ne 0 ]; then
        print_warning "Root privileges required to configure ACL"
        return 1
    fi

    print_header "Configure Transcript ACL"

    local success_count=0
    local fail_count=0
    local skipped_count=0

    for ws_user in $workspace_users; do
        # Skip if user doesn't exist
        if ! id "$ws_user" &>/dev/null; then
            print_info "Skipping non-existent user: $ws_user"
            skipped_count=$((skipped_count + 1))
            continue
        fi

        # Determine transcript directory path
        local ws_home
        ws_home=$(getent passwd "$ws_user" | cut -d: -f6)
        if [ -z "$ws_home" ] || [ ! -d "$ws_home" ]; then
            print_warning "Cannot determine home directory for user: $ws_user"
            fail_count=$((fail_count + 1))
            continue
        fi

        local qwen_projects="$ws_home/.qwen/projects"

        # Check if .qwen/projects exists
        if [ ! -d "$qwen_projects" ]; then
            print_info "No .qwen/projects directory for user: $ws_user (skipping ACL)"
            skipped_count=$((skipped_count + 1))
            continue
        fi

        # Validate path to prevent symlink escape attacks
        # Resolve the real path and verify it's under the allowed transcript root
        local resolved_path
        resolved_path=$(readlink -f "$qwen_projects" 2>/dev/null)
        if [ -z "$resolved_path" ]; then
            print_warning "Cannot resolve path for $qwen_projects"
            fail_count=$((fail_count + 1))
            continue
        fi

        # Security check: resolved path must be under /home/*/.qwen/projects
        # This prevents symlink escape attacks
        case "$resolved_path" in
            /home/*/.qwen/projects*)
                : # Valid path
                ;;
            *)
                print_warning "Rejecting path outside allowed transcript root: $resolved_path"
                fail_count=$((fail_count + 1))
                continue
                ;;
        esac

        # Configure ACL for home directory (execute-only for traversal)
        # This allows the service account to traverse but not list the home directory
        if setfacl -m "u:${service_user}:x" "$ws_home" 2>/dev/null; then
            print_info "Granted traversal ACL on $ws_home for $service_user"
        else
            # setfacl may fail if the filesystem doesn't support ACL
            # This is not fatal - the user may need to enable ACL support
            print_warning "Failed to set ACL on $ws_home (filesystem may not support ACL)"
        fi

        # Configure ACL for .qwen/projects directory (read+execute, recursive)
        # This allows the service account to read transcript files
        if setfacl -R -m "u:${service_user}:r-X" "$qwen_projects" 2>/dev/null; then
            print_info "Granted read ACL on $qwen_projects for $service_user"
        else
            print_warning "Failed to set ACL on $qwen_projects"
            fail_count=$((fail_count + 1))
            continue
        fi

        # Set default ACL so newly created directories/files inherit access
        # This ensures new sessions are automatically accessible
        if setfacl -R -d -m "u:${service_user}:r-X" "$qwen_projects" 2>/dev/null; then
            print_info "Set default ACL inheritance on $qwen_projects"
        else
            print_warning "Failed to set default ACL on $qwen_projects"
        fi

        success_count=$((success_count + 1))
        print_success "Configured transcript ACL for user: $ws_user"
    done

    # Summary
    echo ""
    print_info "ACL configuration summary:"
    echo "  - Successful: $success_count"
    echo "  - Failed: $fail_count"
    echo "  - Skipped: $skipped_count"

    if [ "$success_count" -gt 0 ]; then
        print_success "Transcript ACL configured for $success_count user(s)"
    fi

    if [ "$fail_count" -gt 0 ]; then
        print_warning "ACL configuration failed for $fail_count user(s)"
        print_info "This may indicate:"
        print_info "  - The filesystem doesn't support ACL (enable with: mount -o remount,acl /home)"
        print_info "  - Insufficient privileges"
        return 1
    fi

    return 0
}

# SHARED_NAMESPACE_PROVISION_BEGIN
# Issue #3393: provision the multi-user shared-namespace root (the package
# twin of the Docker entrypoint's #3379 block). Package-method multi-user
# installs never created <base>/shared, so the FIRST shared-project creation
# (POST /api/projects with create_dir at <base>/shared/<name>) mkdir'd as
# the creating user against a root-owned 0755 parent and failed 403 — the
# #3376 first-class namespace could not bootstrap outside Docker.
#
# Semantics mirror docker-entrypoint.sh: per comma-separated WORKSPACE_BASE_DIR
# entry (Package default /home), the root is created root-owned, group
# openace-shared (groupadd -f, idempotent), mode 3770 — sticky (members of the
# GLOBAL creation group cannot rename/replace each other's project dirs) +
# setgid (group inheritance), no others bits. Guards: a REAL account named
# "shared" (its home root must not be group-opened) and an existing path that
# is not root-owned are skipped loudly; a root-owned existing root is
# idempotently re-converged (mkdir -p is a no-op, chgrp/chmod fix drift).
# Failures degrade to a WARNING — the app's on-demand provisioning
# (app.utils.workspace.ensure_shared_namespace_root) retries at request time.
provision_shared_namespace() {
    local _sn_group="openace-shared"
    local _sn_dir="${WORKSPACE_BASE_DIR:-/home}"
    local _sn_base
    local _sn_base_dirs
    IFS=',' read -r -a _sn_base_dirs <<< "$_sn_dir"
    for _sn_base in "${_sn_base_dirs[@]}"; do
        # trim leading/trailing whitespace and trailing slashes (pure bash; $()
        # aborts under set -e when a base dir contains a quote character — same
        # note as the entrypoint)
        _sn_base="${_sn_base#"${_sn_base%%[![:space:]]*}"}"
        _sn_base="${_sn_base%"${_sn_base##*[![:space:]]}"}"
        while [ "${_sn_base: -1:1}" = "/" ] && [ "$_sn_base" != "/" ]; do
            _sn_base="${_sn_base%/}"
        done
        [ -z "$_sn_base" ] && continue
        if id "shared" &>/dev/null || { [ -e "$_sn_base/shared" ] && [ "$(stat -c '%U' "$_sn_base/shared" 2>/dev/null)" != "root" ]; }; then
            print_warning "skipping shared-namespace provisioning for $_sn_base/shared — path collides with a real account or is not root-owned (administrator intervention required)"
            continue
        fi
        if ! as_root groupadd -f "$_sn_group"; then
            print_warning "could not ensure group $_sn_group — shared-project creation may fail until an administrator fixes it"
            continue
        fi
        if ! { as_root mkdir -p "$_sn_base/shared" && as_root chgrp "$_sn_group" "$_sn_base/shared" && as_root chmod 3770 "$_sn_base/shared"; }; then
            print_warning "could not provision $_sn_base/shared — shared-project creation may fail until an administrator fixes it"
        else
            print_success "provisioned shared namespace root: $_sn_base/shared (root:$_sn_group, mode 3770)"
        fi
    done
    unset _sn_base _sn_base_dirs _sn_dir _sn_group
}
# SHARED_NAMESPACE_PROVISION_END

# Configure sudoers for multi-user workspace mode
# Uses incremental update: only adds/modifies $run_user's rules, preserves other users' rules
configure_sudoers() {
    local run_user="$1"
    local install_dir="$2"  # Installation directory (e.g., /home/openace)

    print_header "Configure Sudo Permissions"

    # Check if running as root
    if [ "$(id -u)" -ne 0 ]; then
        print_error "Root privileges required to configure sudoers"
        print_info "Please run the installation script with sudo"
        return 1
    fi

    # Ensure symlinks are created first (if running as root)
    if [ "$EUID" -eq 0 ]; then
        create_webui_symlinks
    fi

    # Use /usr/bin/qwen-code-webui as preferred path (symlink created above)
    # Fallback to find_webui_executable if symlink doesn't exist
    local webui_path="/usr/bin/qwen-code-webui"
    if [ ! -x "$webui_path" ]; then
        webui_path=$(find_webui_executable 2>/dev/null)
    fi

    if [ -z "$webui_path" ]; then
        print_warning "qwen-code-webui executable not found"
        print_info "Please install qwen-code-webui first (pinned pair, Node >= 22):"
        print_info "  npm install -g qwen-code-webui@0.3.0 @qwen-code/qwen-code@0.23.3"
        print_info ""
        print_info "After installation, manually configure sudoers:"
        print_info "  sudo visudo -f /etc/sudoers.d/open-ace-webui"
        print_info "  Add: $run_user ALL=(ALL) NOPASSWD: /usr/bin/qwen-code-webui *"
        return 1
    fi

    print_success "Using qwen-code-webui path: $webui_path"

    # Create sudoers file
    local sudoers_file="/etc/sudoers.d/open-ace-webui"

    # Build fetch script rules (Issue #3145: use wrapper instead of direct Python paths)
    # The wrapper /usr/local/bin/openace-fetch-wrapper is installed by install_fetch_wrapper().
    # It validates parameters, logs audit trails, and drops privileges for database writes.
    local fetch_wrapper_rule=""
    local fetch_wrapper_path="/usr/local/bin/openace-fetch-wrapper"
    if [ -x "$fetch_wrapper_path" ]; then
        fetch_wrapper_rule="$run_user ALL=(root) NOPASSWD: FETCH_WRAPPER"
    else
        print_warning "openace-fetch-wrapper not found; privileged data collection will be disabled"
    fi

    # Add /usr/local/bin/qwen-code-webui rule if it exists (Node.js v20+ may be installed there)
    local webui_local_path="/usr/local/bin/qwen-code-webui"
    local webui_local_rule=""
    if [ -x "$webui_local_path" ] && [ "$webui_path" != "$webui_local_path" ]; then
        webui_local_rule="$run_user ALL=(ALL) NOPASSWD: $webui_local_path *"
    fi

    # 【安全加固 Issue #1262 + #2181】使用 Cmnd_Alias 引用
    # utility_rule 在用户规则中引用 OPENACE_UTILS Cmnd_Alias
    # 【Issue #2280】runas 必须保留 (ALL)：github_ops 的服务端 git/gh 以
    # `sudo -u <system_account>` 跨用户执行（#1395），无法改走
    # openace-run-as --isolated（reject owner==target / env -i 剥凭据 /
    # credentialless 账户模型）；fs.py/projects.py/autonomous.py 的跨用户
    # test/ls/stat 同理（跨用户 mkdir 由 MKDIR_SAFE 承接，Issue #2674）。
    # #2181 曾把这里从 (ALL) 收紧为 (root)，部署后
    # 所有 system_account≠openace 的工作流在 preparation `git fetch` 处全挂。
    # 仅还 runas 目标；#2181 的 agent CLI 隔离（run-as --isolated）、移除
    # cat/chown/useradd/rm、env_keep 收紧均保留。
    local utility_rule="$run_user ALL=(ALL) NOPASSWD: OPENACE_UTILS"

    # 【安全加固 Issue #2181】删除 AI CLI 通配规则
    # 原 cli_rule 已删除，所有 AI CLI 启动必须通过 openace-run-as --isolated
    # 不再需要 cli_rule 变量

    # 【修复 Issue #1395】跨用户启动 agent CLI 的 run-as wrapper 权限。
    # wrapper 以 root 身份 cd 到项目目录，再用 runuser 切换到目标用户 exec CLI，
    # 解决 Popen(cwd=用户私有目录) 的 [Errno 13]。只授权 wrapper 本身，不放开
    # bash/node/claude。wrapper 路径必须与 scripts/openace-run-as.sh 安装位置一致。
    # 【Issue #2181】保留此规则，openace-run-as 是特殊的需要 --isolated 参数
    local wrapper_path="/usr/local/bin/openace-run-as"
    local wrapper_rule=""
    if [ -x "$wrapper_path" ]; then
        wrapper_rule="$run_user ALL=(root) NOPASSWD: $wrapper_path --isolated *"
    fi

    # 【安全加固 Issue #2181】安全 wrapper 规则生成
    # 遍历所有安全 wrapper，为每个存在的 wrapper 生成规则
    # 注意：openace-write-as 已包含在此循环中，不再单独处理
    # Issue #3431: the confined-launch wrapper. Only its `launch` mode needs
    # root; every argument is validated by the wrapper, which also refuses any
    # executable not listed in the root-owned /etc/openace/webui-confine.json.
    local confine_rule=""
    if [ -x /usr/local/bin/openace-webui-confine ]; then
        confine_rule="$run_user ALL=(root) NOPASSWD: /usr/local/bin/openace-webui-confine launch *"
    fi
    # When confinement is configured, the plain launch rule would let the
    # service account start an UNCONFINED WebUI as any account; omit it.
    # (Re-run the installer after changing workspace.isolation.backend.)
    # A legacy os_user_confinement still counts (fail closed if a config
    # escaped conversion). Issue #3446: backend "opensandbox" never launches
    # an OS-account WebUI on this host, so it does not get the rule either
    # (a host confined before conversion must not regain it that way).
    # confine_configured means "omit the unconfined launch rules".
    local confine_configured=false
    local isolation_class=""
    if [ -f "${config_dir:-}/config.json" ]; then
        isolation_class=$(python3 -c 'import json,sys; w=json.load(open(sys.argv[1])).get("workspace") or {}; b=(w.get("isolation") or {}).get("backend",""); c=w.get("os_user_confinement"); print("confined" if b in ("bwrap","local-gvisor","local-kata") or (c is not None and str(c).strip().lower() not in ("","off")) else "remote" if b == "opensandbox" else "local")' \
            "${config_dir}/config.json" 2>/dev/null || echo "unreadable")
    fi
    # An unreadable config (the server refuses it too) fails closed.
    if { [ -n "$confine_rule" ] && [ "$isolation_class" = confined ]; } || \
       [ "$isolation_class" = remote ] || [ "$isolation_class" = unreadable ]; then
        confine_configured=true
    fi

    local security_wrapper_rules=""
    for wrapper in openace-chown openace-useradd openace-cat openace-mkdir openace-rm openace-write-as; do
        local wrapper_bin="/usr/local/bin/${wrapper}"
        if [ -x "$wrapper_bin" ]; then
            security_wrapper_rules="${security_wrapper_rules}
$run_user ALL=(root) NOPASSWD: $wrapper_bin *"
        fi
    done

    # Build current user's complete rule block (avoid empty lines from empty variables)
    local current_user_rules="# Rules for $run_user (updated on $(date '+%Y-%m-%d %H:%M:%S'))
# WebUI 启动规则：通过 openace-webui-launch wrapper 以任意用户运行
# Issue #2298: wrapper 内联传递 LLM 配置环境变量，绕过 sudo env_keep 过滤。
# Issue #2313: 允许环境变量参数（KEY=VAL）出现在 webui_path 之前。
# 安全性：wrapper 内部使用 exec /usr/bin/env，只设置环境变量并执行后续命令；
# 第二个 * 限制 webui_path 之后只能是合法的 WebUI 参数，防止权限提升。
$run_user ALL=(ALL) NOPASSWD: /usr/local/bin/openace-webui-launch * "$webui_path" *"
    if [ "$confine_configured" = true ]; then
        # Issue #3431: drop the unconfined launch rule (kept above verbatim
        # for the non-confined case) and leave a marker instead.
        current_user_rules=$(printf '%s\n' "$current_user_rules" | grep -v "NOPASSWD: /usr/local/bin/openace-webui-launch ")
        current_user_rules="${current_user_rules}
# openace-webui-launch rule omitted: workspace.isolation.backend is confined or opensandbox (Issues #3431, #3446)"
    fi

    # Only add webui_local_rule if not empty (and never under confinement:
    # it starts a WebUI as any account WITHOUT the sandbox — Issue #3431)
    if [ -n "$webui_local_rule" ] && [ "$confine_configured" != true ]; then
        current_user_rules="${current_user_rules}
${webui_local_rule}"
    fi

    # Issue #3431: confined WebUI launch (only when the wrapper is installed)
    if [ -n "$confine_rule" ]; then
        current_user_rules="${current_user_rules}
${confine_rule}"
    fi

    # Add utility rule (references Cmnd_Alias)
    current_user_rules="${current_user_rules}
${utility_rule}"

    # 【Issue #2334】添加 GIT_SAFE 和 GH_SAFE 规则（(ALL) runas）
    # 【Issue #2674】添加 MKDIR_SAFE 跨用户 mkdir 规则（(ALL) runas）
    current_user_rules="${current_user_rules}
$run_user ALL=(ALL) NOPASSWD: GIT_SAFE
$run_user ALL=(ALL) NOPASSWD: GH_SAFE
$run_user ALL=(ALL) NOPASSWD: MKDIR_SAFE"

    # Add security wrapper rules if any
    if [ -n "$security_wrapper_rules" ]; then
        current_user_rules="${current_user_rules}
${security_wrapper_rules}"
    fi

    # Add run-as wrapper rule if the wrapper is installed (Issue #1395)
    # 【Issue #2181】openace-run-as 是特殊的，需要 --isolated 参数
    if [ -n "$wrapper_rule" ]; then
        current_user_rules="${current_user_rules}
${wrapper_rule}"
    fi

    # Add fetch wrapper rule if the wrapper is installed (Issue #3145)
    if [ -n "$fetch_wrapper_rule" ]; then
        current_user_rules="${current_user_rules}
${fetch_wrapper_rule}"
    fi

    # Build header and defaults section
    local header="# Open ACE WebUI - Multi-user mode sudo configuration
# Generated by install.sh on $(date '+%Y-%m-%d %H:%M:%S')
# Allows the service account to run qwen-code-webui as other users
# and perform file system operations as other users"

    local defaults_section="# Preserve environment variables for sudo env_keep passing
# 【安全加固 Issue #2181】清理敏感变量
# Agent 进程通过 openace-run-as --isolated 使用 env -i，不继承 env_keep
# env_keep 主要用于 WebUI 启动（sudo -u），需要清理敏感凭据
# 移除：OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, OPENCLAW_TOKEN, GH_TOKEN
# 保留：非敏感变量（proxy_token, GIT_*签名变量）
# 【Issue #2298】OPENAI_API_KEY/OPENAI_BASE_URL 不再通过 env_keep，
# 改由 webui_manager 通过 sudo -u user /usr/bin/env KEY=val ... 内联传递
# 【Issue #2650】PATH 移除：secure_path 已覆盖命令查找，env_keep PATH 是死配置兼隐患
Defaults env_keep += \"OPENACE_PROXY_TOKEN OPENACE_PROXY_URL OPENACE_MODEL OPENACE_LOG_DIR\"
Defaults env_keep += \"GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL\"
Defaults env_keep += \"SESSION_TIMEOUT_MS KEEPALIVE_INTERVAL_MS\"

# Fix: Add /usr/local/bin to secure_path for Node.js v20+ compatibility
# qwen-code-webui requires Node.js >= 20, which may be installed in /usr/local/bin
# secure_path overrides PATH for sudo commands, so we must include /usr/local/bin here
# Order matters: /usr/local/bin first ensures newer Node.js is found before legacy versions
Defaults secure_path = /usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin"

    # 【修复 Issue #1262】Cmnd_Alias 独立定义，避免重复
    # 所有命令必须添加 * 后缀以允许任意参数（如 'test -r', 'chown user:group path'）
    # useradd 和 id 命令用于 Package 版 multi-user mode 创建系统用户（代码层面验证 uid >= 1000）
    # 【修复 Issue #1395】添加 autonomous 开发所需的 CLI 工具和 git/gh 命令
    # CLI 工具路径可能是 /usr/bin/qwen-code 或 /usr/local/bin/qwen-code（取决于 npm 安装方式）
    # 使用通配符覆盖所有可能的 CLI 工具路径
    # 【Issue #2334】使用统一的 generate-sudoers.sh 生成 sudoers
    # 此处定义与 Docker 保持一致的别名

    # Resolve git and gh paths
    local GIT_PATH=$(which git 2>/dev/null || echo "/usr/bin/git")
    local GH_PATH=$(which gh 2>/dev/null || echo "/usr/bin/gh")

    local cmnd_alias_section="# 【安全加固 Issue #2334】安全命令别名定义
# git/gh cross-user operations are validated by root-owned wrappers (#2650).
Cmnd_Alias GIT_SAFE = /usr/local/bin/openace-git *
Cmnd_Alias GH_SAFE = /usr/local/bin/openace-gh *

# 【安全加固 Issue #2334】OPENACE_UTILS 收紧
# 移除 git/gh 通配（改用 GIT_SAFE/GH_SAFE），消除 runas 漂移
# 移除 root-runas mkdir（改用 openace-mkdir wrapper）
# 保留低风险只读命令：test, ls, stat, id, find
# find 是只读操作，DAC 已保护敏感目录
# 【Issue #2334】runas 使用 (ALL) 以支持 github_ops 跨用户工具调用
Cmnd_Alias OPENACE_UTILS = /usr/bin/test *, /usr/bin/ls *, /usr/bin/stat *, /usr/bin/id *, /usr/bin/find *

# 【Issue #2674】跨用户 mkdir：github_ops.create_verification_worktree_dir 发
# 'sudo -u <account> mkdir -p -- <path>' / 'mkdir -m 700 -- <path>'（裸 mkdir，
# 非 openace-mkdir wrapper——wrapper 仅 (root) runas 且产生 root 属主目录，
# 而 verifier worktree 必须由执行 git 的身份持有）。sudo 按调用方 PATH 解析
# 裸 mkdir，/usr/bin 与 /bin 两种解析路径都必须匹配。
Cmnd_Alias MKDIR_SAFE = /usr/bin/mkdir *, /bin/mkdir *

# Fetch wrapper for privileged data collection (Issue #3145).
# Required for multi-user systemd deployments with FETCH_USE_SUDO=true.
Cmnd_Alias FETCH_WRAPPER = /usr/local/bin/openace-fetch-wrapper *

# 【安全加固 Issue #2181】安全 wrapper 规则
# 以下 wrapper 替代原通配命令，内部验证参数安全性
# openace-chown: 替代 chown *
# openace-useradd: 替代 useradd *
# openace-cat: 替代 cat *
# openace-mkdir: 安全目录创建
# openace-rm: 替代 rm *，验证路径/用户/owner
# openace-write-as: 跨用户文件写入
# openace-webui-launch: WebUI 进程启动，限定首参为 webui_path 防权限提升
# 注意：openace-webui-launch 不在 security_wrapper_rules 循环中，
# 因为它需要受限规则（首参必须为 webui_path），不能使用通配规则。
# 其受限规则在 current_user_rules 中动态生成（仅当 wrapper 存在时）。"

    # ===== Incremental update logic =====
    if [ -f "$sudoers_file" ]; then
        # 【修复 P0】Extract and preserve OTHER USERS' rules only.
        # The header, defaults, Cmnd_Alias definitions, and the current
        # $run_user's rules are all regenerated below, so they must NOT be
        # carried over — otherwise stale comments, duplicate Cmnd_Alias
        # definitions (visudo: "duplicate Cmnd_Alias"), or the current user's
        # own stale rule block leak into the rewritten file.
        #
        # Allow-list approach: keep only genuine user-spec lines belonging to
        # OTHER users, i.e. lines shaped "<user> ALL=...". A deny-list of
        # comment substrings is fragile (new comments silently slip through),
        # so match the structural pattern instead. This drops orphans
        # (comments, Cmnd_Alias, Defaults) and the current user's block.
        local other_user_rules=""
        while IFS= read -r line; do
            # Skip blank lines and comments outright.
            [[ -z "$line" || "$line" == \#* ]] && continue
            # Skip Defaults / Cmnd_Alias / host-alias etc. (regenerated below).
            [[ "$line" == Defaults* ]] && continue
            [[ "$line" == Cmnd_Alias* || "$line" == Host_Alias* || "$line" == User_Alias* || "$line" == Runas_Alias* ]] && continue
            # Skip the current user's rules (regenerated in current_user_rules).
            # A user-spec looks like "$run_user ALL=(...) NOPASSWD: ...".
            [[ "$line" == "$run_user "* ]] && continue
            # Anything else that isn't a "<token> ALL=" user-spec is structural
            # noise we don't know how to preserve safely — drop it rather than
            # risk a visudo failure.
            [[ "$line" =~ ^[A-Za-z_][A-Za-z0-9_-]*\ ALL= ]] || continue
            other_user_rules="${other_user_rules}
${line}"
        done < "$sudoers_file"

        # Trim leading empty line from other_user_rules
        other_user_rules=$(echo "$other_user_rules" | sed '/^$/d' | grep -v "^$" || true)

        # 【修复 P0】Verify fetch script paths match current install_dir (not just names)
        local need_update=false

        # Check webui rule for $run_user (match user+path on same line, not path
        # alone). On a service-user switch the sudoers file still holds the old
        # user's path rules, so a path-only grep would hit and skip the update,
        # leaving the new run_user without sudo permission (#1197 review).
        # Rule lines look like "$run_user ALL=(ALL) NOPASSWD: $webui_path *",
        # so we grep for lines starting with "$run_user " that also contain the path.
        if [ "$confine_configured" != true ] && \
           ! grep -E "^${run_user} .*(NOPASSWD: )?/usr/local/bin/openace-webui-launch * \"${webui_path}\"( |\*|$)" "$sudoers_file" 2>/dev/null && \
           ! grep -E "^${run_user} .*(NOPASSWD: )?${webui_path}( |\*|$)" "$sudoers_file" 2>/dev/null && \
           ! grep -E "^${run_user} .*(NOPASSWD: )?/usr/local/bin/qwen-code-webui( |\*|$)" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing webui rule for user '$run_user'"
            need_update=true
        fi

        # Issue #3431: under confinement, an existing unconfined launch rule
        # (openace-webui-launch or a direct webui rule) must be REMOVED —
        # every probe above only looks for missing rules, so check presence.
        if [ "$confine_configured" = true ] && \
           grep -qE "^${run_user} .*NOPASSWD: (/usr/local/bin/openace-webui-launch|${webui_path}|/usr/local/bin/qwen-code-webui)( |\*|$)" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers still grants an unconfined WebUI launch to '$run_user' while confinement is configured"
            need_update=true
        fi

        # Issue #3431: an installed confine wrapper without its rule means the
        # confined launch would fail at sudo; regenerate.
        if [ -n "$confine_rule" ] && \
           ! grep -qE "^${run_user} .*NOPASSWD: /usr/local/bin/openace-webui-confine launch \*" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing webui-confine rule for user '$run_user'"
            need_update=true
        fi

        # Verify fetch script paths (check user+full-path on same line)
        for script in "${fetch_scripts[@]}"; do
            local script_path="$install_dir/scripts/$script"
            if [ -f "$script_path" ]; then
                if ! grep -E "^${run_user} .*(NOPASSWD: )?${script_path}( |\*|$)" "$sudoers_file" 2>/dev/null; then
                    print_warning "Sudoers missing or misconfigured rule for: $script_path ($run_user)"
                    need_update=true
                    break
                fi
            fi
        done

        # 【修复 Issue #2674】Check cross-user mkdir rule (MKDIR_SAFE).
        # github_ops.create_verification_worktree_dir emits
        # 'sudo -u <account> mkdir ...' (bare mkdir), which the (root)-runas
        # openace-mkdir wrapper cannot cover. Without this probe an
        # incremental upgrade (all earlier checks pass) would keep the old
        # sudoers and every acceptance verifier checkout dies with
        # "sudo: a password is required" -> "merged-main checkout failed".
        if ! grep -q "Cmnd_Alias MKDIR_SAFE" "$sudoers_file" 2>/dev/null || \
           ! grep -E "^${run_user} ALL=\(ALL\) NOPASSWD: MKDIR_SAFE" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing MKDIR_SAFE cross-user mkdir rule for user '$run_user'"
            need_update=true
        fi

        # 【安全加固 Issue #2650】Check git/gh wrapper-only aliases on upgrade.
        # Existing package deployments may already satisfy the unrelated
        # webui/fetch/mkdir/secure_path probes while still carrying the old
        # direct wildcard sudoers boundary:
        #   git -c core.hooksPath=/dev/null *
        #   git --git-dir=*
        #   gh -R *
        #   gh api *
        # Those prefix wildcards are compatibility anchors, not validators.
        # Require exact wrapper-only aliases and current-user rules before the
        # "already correct" early return so upgrades rewrite stale sudoers.
        if ! grep -E '^Cmnd_Alias[[:space:]]+GIT_SAFE[[:space:]]*=[[:space:]]*/usr/local/bin/openace-git[[:space:]]+\*[[:space:]]*$' "$sudoers_file" 2>/dev/null || \
           ! grep -E "^${run_user} ALL=\(ALL\) NOPASSWD: GIT_SAFE([[:space:]]|$)" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing wrapper-only GIT_SAFE rule for user '$run_user'"
            need_update=true
        fi

        if ! grep -E '^Cmnd_Alias[[:space:]]+GH_SAFE[[:space:]]*=[[:space:]]*/usr/local/bin/openace-gh[[:space:]]+\*[[:space:]]*$' "$sudoers_file" 2>/dev/null || \
           ! grep -E "^${run_user} ALL=\(ALL\) NOPASSWD: GH_SAFE([[:space:]]|$)" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing wrapper-only GH_SAFE rule for user '$run_user'"
            need_update=true
        fi

        # Check secure_path
        if ! grep -q "secure_path.*usr/local/bin" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing secure_path configuration"
            need_update=true
        fi

        # 【修复 Issue #1395 (PR #1467 评论)】Check run-as wrapper rule.
        # The wrapper is installed just before configure_sudoers, but the
        # incremental update above only rewrites the file when an existing
        # check trips. A pre-#1467 sudoers file already has webui / utils /
        # secure_path, so without this check the wrapper rule never gets
        # added on upgrade — stock deployments stayed broken (the agent
        # launch failed with "sudo: a password is required").
        # Match user+path on the same line (like the webui/fetch checks above):
        # a file-global grep would false-pass when another user already has a
        # wrapper rule (other_user_rules are preserved), skipping the current
        # user's authorization.
        local wrapper_path="/usr/local/bin/openace-run-as"
        if [ -x "$wrapper_path" ] && \
           ! grep -E "^${run_user} .*(NOPASSWD: )?${wrapper_path} --isolated( |\*|$)" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing run-as wrapper rule for user '$run_user' (wrapper installed but not authorized)"
            need_update=true
        fi

        # 【修复 Issue #1916】Check write-as wrapper rule.
        # Mirrors the run-as probe above: the wrapper is installed before
        # configure_sudoers, but incremental upgrades skip the rewrite when
        # existing checks pass, leaving the new wrapper unauthorized. Match
        # user+path on the same line so a foreign user's rule doesn't false-pass.
        local write_as_wrapper_path="/usr/local/bin/openace-write-as"
        if [ -x "$write_as_wrapper_path" ] && \
           ! grep -E "^${run_user} .*(NOPASSWD: )?${write_as_wrapper_path}( |\*|$)" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing write-as wrapper rule for user '$run_user' (wrapper installed but not authorized)"
            need_update=true
        fi

        # 【安全加固 Issue #2181】检查安全 wrapper 规则完整性
        # 确保所有已安装的安全 wrapper 都有对应的 sudoers 规则
        for wrapper in openace-chown openace-useradd openace-cat openace-mkdir openace-rm; do
            local wrapper_bin="/usr/local/bin/${wrapper}"
            if [ -x "$wrapper_bin" ] && \
               ! grep -E "^${run_user} .*(NOPASSWD: )?${wrapper_bin}( |\*|$)" "$sudoers_file" 2>/dev/null; then
                print_warning "Sudoers missing $wrapper rule for user '$run_user'"
                need_update=true
                break
            fi
        done

        # 【Issue #3228】检查 fetch wrapper 规则
        # 存量部署升级场景：wrapper 已安装但 sudoers 未更新，导致 "sudo: a password is required"
        local fetch_wrapper_path="/usr/local/bin/openace-fetch-wrapper"
        if [ -x "$fetch_wrapper_path" ] && \
           ! grep -E "^${run_user} .*(NOPASSWD: )?${fetch_wrapper_path}( |\*|$)" "$sudoers_file" 2>/dev/null && \
           ! grep -E "Cmnd_Alias FETCH_WRAPPER.*${fetch_wrapper_path}" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers missing fetch wrapper rule for user '$run_user' (wrapper installed but not authorized)"
            need_update=true
        fi

        # 【安全加固 Issue #2181】检查是否存在已废弃的 OPENACE_CLI 规则
        # 如果存在，触发更新以删除这些规则
        if grep -q "Cmnd_Alias OPENACE_CLI" "$sudoers_file" 2>/dev/null; then
            print_warning "Sudoers contains deprecated OPENACE_CLI rule (removed in Issue #2181)"
            need_update=true
        fi

        # 【安全加固 Issue #2181】检查 env_keep 是否包含敏感变量
        # 如果包含 API_KEY 或 GH_TOKEN，触发更新以清理
        if grep -E "env_keep.*(OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|OPENCLAW_TOKEN|GH_TOKEN)" "$sudoers_file" 2>/dev/null | grep -q "."; then
            print_warning "Sudoers env_keep contains sensitive variables (triggering cleanup per Issue #2181)"
            need_update=true
        fi

        # Warn about sudoers vs systemd service user mismatch
        # Check if systemd unit exists (not is-enabled, which fails for disabled services)
        if command -v systemctl &>/dev/null && systemctl cat open-ace.service &>/dev/null 2>&1; then
            local svc_file=$(systemctl show open-ace.service -p FragmentPath 2>/dev/null | cut -d= -f2)
            if [ -z "$svc_file" ] || [ ! -f "$svc_file" ]; then
                svc_file="/etc/systemd/system/open-ace.service"
            fi
            local service_user=$(grep "^User=" "$svc_file" 2>/dev/null | cut -d= -f2)
            if [ -z "$service_user" ]; then
                service_user="root"
            fi
            if [ -n "$service_user" ] && [ "$service_user" != "$run_user" ]; then
                print_warning "Sudoers user '$run_user' does not match systemd service user '$service_user'"
                print_info "This may cause WebUI startup issues in multi-user workspace mode"
            fi
        fi

        if [ "$need_update" = false ]; then
            # All rules complete, no need to update
            print_success "Sudoers rules already exist with correct paths and secure_path"
            return 0
        fi

        print_info "Updating sudoers configuration for user '$run_user'..."
    fi

    # Combine final content: header + defaults + cmnd_alias + other users' rules + current user's rules
    # 【修复 Issue #1262】添加 cmnd_alias_section，确保 Cmnd_Alias 在用户规则之前定义
    local sudoers_content="${header}

${defaults_section}

${cmnd_alias_section}"

    if [ -n "$other_user_rules" ]; then
        sudoers_content="${sudoers_content}

${other_user_rules}"
    fi

    sudoers_content="${sudoers_content}

${current_user_rules}
"

    # Back up the existing sudoers file before overwriting so a visudo
    # failure restores the last-known-good state rather than deleting the
    # file and leaving the service with no sudoers at all (which took the
    # 159 deployment down — agent launches got "a password is required").
    local sudoers_backup=""
    if [ -f "$sudoers_file" ]; then
        sudoers_backup="${sudoers_file}.bak.$(date +%s)"
        if cp -p "$sudoers_file" "$sudoers_backup" 2>/dev/null; then
            print_info "Backed up existing sudoers to $sudoers_backup"
        else
            sudoers_backup=""  # couldn't back up; fall through to rm on failure
        fi
    fi

    # Write sudoers file
    echo "$sudoers_content" > "$sudoers_file"
    chmod 440 "$sudoers_file"

    # Validate sudoers syntax
    local visudo_cmd
    if ! visudo_cmd="$(_find_visudo)"; then
        # Restore backup on failure
        if [ -n "$sudoers_backup" ] && [ -f "$sudoers_backup" ]; then
            cp -p "$sudoers_backup" "$sudoers_file"
            chmod 440 "$sudoers_file"
            print_warning "Restored previous sudoers from $sudoers_backup"
        else
            rm -f "$sudoers_file"
        fi
        return 1
    fi
    if $visudo_cmd -c -f "$sudoers_file" &>/dev/null; then
        print_success "Sudoers configured successfully: $sudoers_file"
        print_info "Service account '$run_user' can execute:"
        print_info "  sudo -u <username> $webui_path --port <port>"
        print_info "  sudo python3 <fetch_script> --multi-user --config <config_path> (for multi-user data collection)"
    else
        print_error "Sudoers syntax error, rolling back..."
        # Restore the pre-write backup if we have one (keeps the service
        # functional on a botched rewrite). Only rm if there was no prior
        # file (fresh install where a bad file is worse than none).
        if [ -n "$sudoers_backup" ] && [ -f "$sudoers_backup" ]; then
            cp -p "$sudoers_backup" "$sudoers_file"
            chmod 440 "$sudoers_file"
            print_warning "Restored previous sudoers from $sudoers_backup (service keeps running)"
        else
            rm -f "$sudoers_file"
        fi
        return 1
    fi

    # Install system-level Python dependencies for fetch scripts
    # Fetch scripts run as root via sudo, so they need dependencies in system Python
    print_info "Installing system-level Python dependencies for fetch scripts..."
    local fetch_deps="requests websockets"
    if command -v pip3 &>/dev/null; then
        pip3 install $fetch_deps 2>/dev/null && print_success "System dependencies installed: $fetch_deps" || \
            print_warning "Failed to install some system dependencies, fetch scripts may need manual setup"
    elif command -v pip &>/dev/null; then
        pip install $fetch_deps 2>/dev/null && print_success "System dependencies installed: $fetch_deps" || \
            print_warning "Failed to install some system dependencies, fetch scripts may need manual setup"
    else
        print_warning "pip not found, skipping system dependencies installation"
        print_info "Fetch scripts may need: pip install requests websockets"
    fi

    return 0
}

# ============================================================================
# Systemd Service Functions
# ============================================================================

get_web_port_from_config() {
    local config_file="$HOME/.open-ace/config.json"
    local default_port="19888"

    if [ -f "$config_file" ]; then
        # Try to extract port from config.json
        local port=$(grep -o '"web_port"[[:space:]]*:[[:space:]]*[0-9]*' "$config_file" 2>/dev/null | grep -o '[0-9]*$')
        if [ -n "$port" ]; then
            echo "$port"
            return
        fi
    fi

    echo "$default_port"
}

# Run pip as a specific user (to avoid root warnings)
run_pip_as_user() {
    local user="$1"
    shift
    local pip_cmd="$@"

    if [ "$EUID" -eq 0 ] && [ -n "$user" ] && [ "$user" != "root" ]; then
        # Running as root but user specified - run pip as that user
        su - "$user" -c "$pip_cmd"
    else
        # Run pip directly
        $pip_cmd
    fi
}

# Install/upgrade the standalone scheduler worker service (openace-scheduler.service).
# Since the #2187 scheduler split, background schedulers run here — NOT in the web
# process. install.sh must manage this unit the same way it manages open-ace.service,
# else (a) a fresh install has no scheduler → no autonomous workflows, and (b) every
# upgrade redeployed scheduler_worker.py but never restarted the unit, so the scheduler
# kept running pre-deploy code (Python doesn't hot-reload). #2293.
#
# Self-contained: derives User/Group/WorkingDirectory/Python/HOME/SECRET_KEY/
# WORKSPACE_BASE_DIR from the installed open-ace.service unit so the same call works
# for fresh install (open-ace.service was just written) and upgrade (it pre-exists).
configure_scheduler_service() {
    local scheduler_template="$SOURCE_DIR/scripts/openace-scheduler.service"
    local scheduler_file="/etc/systemd/system/openace-scheduler.service"

    # Only where the template ships (post-#2187) and systemd is available.
    if [ ! -f "$scheduler_template" ]; then
        return 0
    fi
    if ! command -v systemctl >/dev/null 2>&1; then
        print_warning "systemctl not found; skipping scheduler service setup"
        return 0
    fi
    # The scheduler mirrors open-ace.service's identity. Derive from the web unit.
    if ! systemctl cat open-ace.service >/dev/null 2>&1; then
        print_warning "open-ace.service not installed; cannot derive scheduler identity"
        return 0
    fi
    local web_unit
    web_unit=$(systemctl show open-ace.service -p FragmentPath --value 2>/dev/null)
    [ -n "$web_unit" ] && [ -f "$web_unit" ] || web_unit="/etc/systemd/system/open-ace.service"

    local cs_user cs_group cs_path cs_python cs_home cs_secret cs_workspace cs_security_mode
    cs_user=$(grep '^User=' "$web_unit" | tail -1 | cut -d= -f2)
    cs_group=$(grep '^Group=' "$web_unit" | tail -1 | cut -d= -f2)
    cs_path=$(grep '^WorkingDirectory=' "$web_unit" | tail -1 | cut -d= -f2)
    # ExecStart is the python binary followed by server.py; take the first token.
    cs_python=$(grep '^ExecStart=' "$web_unit" | tail -1 | sed -E 's/^ExecStart=([^ ]+) .*/\1/')
    cs_pythonpath=$(grep '^Environment=PYTHONPATH=' "$web_unit" | tail -1 | cut -d= -f2-)
    # Environment=SECRET_KEY=<value> → 3rd '='-delimited field.
    cs_secret=$(grep '^Environment=SECRET_KEY=' "$web_unit" | tail -1 | cut -d= -f3)
    cs_workspace=$(grep '^Environment=WORKSPACE_BASE_DIR=' "$web_unit" | tail -1 | cut -d= -f3)
    cs_home=$(grep '^Environment=HOME=' "$web_unit" | tail -1 | cut -d= -f3)
    # Issue #2654: Inherit OPENACE_SECURITY_MODE from the web service unit
    cs_security_mode=$(grep '^Environment=OPENACE_SECURITY_MODE=' "$web_unit" | tail -1 | cut -d= -f3)
    [ -n "$cs_security_mode" ] || cs_security_mode="production"
    [ -n "$cs_group" ] || cs_group=$(id -gn "$cs_user" 2>/dev/null || echo "$cs_user")
    [ -n "$cs_home" ] || cs_home=$(getent passwd "$cs_user" | cut -d: -f6)
    [ -n "$cs_workspace" ] || cs_workspace="/home"

    print_info "Installing scheduler service (openace-scheduler.service)..."
    sed -e "s|__USER__|$cs_user|g" \
        -e "s|__GROUP__|$cs_group|g" \
        -e "s|__INSTALL_PATH__|$cs_path|g" \
        -e "s|__PYTHON__|$cs_python|g" \
        -e "s|__PYTHONPATH__|$cs_pythonpath|g" \
        -e "s|__HOME__|$cs_home|g" \
        -e "s|__SECRET_KEY__|$cs_secret|g" \
        -e "s|__WORKSPACE_BASE_DIR__|$cs_workspace|g" \
        -e "s|__SECURITY_MODE__|$cs_security_mode|g" \
        "$scheduler_template" > "$scheduler_file" || {
        print_warning "Failed to render $scheduler_file; scheduler service not updated"
        return 1
    }

    # The scheduler process runs the autonomous scheduler that launches agents via
    # openace-run-as (sudo) AND drives cross-user git/fs ops (sudo -u <account>).
    # Both need NoNewPrivileges=false regardless of multi-user mode — same as the
    # unconditional handling open-ace.service gets in the autonomous-isolation block.
    if grep -q '^NoNewPrivileges=' "$scheduler_file"; then
        sed -i 's/NoNewPrivileges=.*/NoNewPrivileges=false/' "$scheduler_file"
    else
        sed -i '/^\[Service\]/a NoNewPrivileges=false' "$scheduler_file"
    fi

    systemctl daemon-reload
    systemctl enable openace-scheduler.service >/dev/null 2>&1

    # restart picks up redeployed code on upgrade; start covers fresh install.
    if systemctl is-active --quiet openace-scheduler.service; then
        print_info "Restarting openace-scheduler service..."
        systemctl restart openace-scheduler.service
    else
        print_info "Starting openace-scheduler service..."
        systemctl start openace-scheduler.service
    fi
    sleep 3
    if systemctl is-active --quiet openace-scheduler.service; then
        print_success "Scheduler service active (background autonomous schedulers)"
    else
        print_warning "Scheduler service failed to start; background autonomous workflows won't run"
        print_info "Check: systemctl status openace-scheduler, journalctl -u openace-scheduler"
    fi
    return 0
}

install_systemd_service() {
    local target_path="$1"
    local user="$2"
    local port="${3:-19888}"
    local host="${4:-0.0.0.0}"

    local service_template="$SOURCE_DIR/scripts/open-ace.service"
    local service_file="/etc/systemd/system/open-ace.service"

    if [ ! -f "$service_template" ]; then
        print_error "Service template not found: $service_template"
        return 1
    fi

    # Check if systemd is available
    if ! command -v systemctl &>/dev/null; then
        print_warning "systemctl not found. Skipping systemd service installation."
        print_info "You can manually run the web server with: cd $target_path && python3 server.py"
        return 0
    fi

    # Check if running as root or with sudo
    if [ "$EUID" -ne 0 ]; then
        print_warning "Root privileges required to install systemd service."
        print_info "Please run: sudo $0 --config $CONFIG_FILE"
        print_info "Or manually install the service after installation."
        return 1
    fi

    # Get user's primary group
    local group=$(id -gn "$user")

    # Get user's HOME directory dynamically (handles non-standard paths like /var/lib/username)
    local home_dir=$(getent passwd "$user" | cut -d: -f6)
    if [ -z "$home_dir" ]; then
        # Fallback to standard path if getent fails
        home_dir="/home/$user"
        print_warning "Could not determine HOME directory for $user, using fallback: $home_dir"
    fi
    print_info "User HOME directory: $home_dir"

    # Issue #3503: use the single resolved interpreter, never a bare `which`.
    local python_path="${OPENACE_SERVICE_PYTHON:-}"
    if [ -z "$python_path" ]; then
        resolve_service_python
        python_path="$OPENACE_SERVICE_PYTHON"
    fi
    local pg_pythonpath=""
    if [ "${OPENACE_PG_ISOLATED_OPT_IN:-0}" = "1" ]; then
        pg_pythonpath="$target_path/.pgdriver"
    fi
    print_info "Using Python: $python_path"

    # Generate SECRET_KEY for Flask session
    local secret_key="${SECRET_KEY:-$(openssl rand -hex 32)}"
    print_info "Generated SECRET_KEY for Flask encryption"

    # Generate OPENACE_ENCRYPTION_KEY for API key and SMTP password encryption
    # This key is separate from SECRET_KEY per PR #1871 security hardening
    local enc_key="${OPENACE_ENCRYPTION_KEY:-$(openssl rand -hex 16)}"
    print_info "Generated OPENACE_ENCRYPTION_KEY for sensitive data encryption"

    # Issue #2654: OPENACE_SECURITY_MODE is required by create_app() in
    # production-capable paths (systemd, Docker, K8s). Default to production
    # for systemd deployments; can be overridden via environment variable.
    local security_mode="${OPENACE_SECURITY_MODE:-production}"

    # Create service file from template
    print_info "Creating systemd service file..."
    sed -e "s|__USER__|$user|g" \
        -e "s|__GROUP__|$group|g" \
        -e "s|__INSTALL_PATH__|$target_path|g" \
        -e "s|__PORT__|$port|g" \
        -e "s|__HOST__|$host|g" \
        -e "s|__PYTHON__|$python_path|g" \
        -e "s|__PYTHONPATH__|$pg_pythonpath|g" \
        -e "s|__HOME__|$home_dir|g" \
        -e "s|__SECRET_KEY__|$secret_key|g" \
        -e "s|__OPENACE_ENCRYPTION_KEY__|$enc_key|g" \
        -e "s|__WORKSPACE_BASE_DIR__|$WORKSPACE_BASE_DIR|g" \
        -e "s|__SECURITY_MODE__|$security_mode|g" \
        "$service_template" > "$service_file"

    if [ $? -ne 0 ]; then
        print_error "Failed to create service file"
        return 1
    fi

    # If multi-user workspace mode is enabled, allow sudo (set NoNewPrivileges=false)
    # This is needed for the service to run qwen-code-webui as other users via sudo
    if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
        print_info "Multi-user workspace enabled, allowing sudo in service..."
        sed -i 's/NoNewPrivileges=true/NoNewPrivileges=false/' "$service_file"
    fi

    # Reload systemd daemon
    print_info "Reloading systemd daemon..."
    systemctl daemon-reload

    # Enable the service
    print_info "Enabling open-ace service..."
    systemctl enable open-ace.service

    # Check if service is already running
    if systemctl is-active --quiet open-ace.service; then
        print_info "Restarting open-ace service..."
        systemctl restart open-ace.service
    else
        print_info "Starting open-ace service..."
        systemctl start open-ace.service
    fi

    # Check service status
    sleep 3
    if systemctl is-active --quiet open-ace.service; then
        print_success "Systemd service installed and started successfully"
        print_info "Service name: open-ace"
        print_info "Status: systemctl status open-ace"
        print_info "Logs: journalctl -u open-ace -f"
        print_info "Web interface: http://localhost:$port"
    else
        print_error "Service failed to start"
        print_info "Showing last 20 lines of logs:"
        journalctl -u open-ace -n 20 --no-pager
        print_info "For full logs: journalctl -u open-ace -n 50"
        return 1
    fi

    # Install/restart the standalone scheduler worker so background autonomous
    # schedulers run (#2293). Non-fatal: web is up; failure just means no
    # background autonomous workflows until the scheduler is started manually.
    configure_scheduler_service || print_warning "Scheduler service setup failed; run journalctl -u openace-scheduler"

    return 0
}

install_systemd_service_remote() {
    local remote="$1"
    local target_path="$2"
    local user="$3"
    local port="${4:-19888}"
    local host="${5:-0.0.0.0}"

    local service_template="$SOURCE_DIR/scripts/open-ace.service"

    # Check if template exists
    if [ ! -f "$service_template" ]; then
        print_error "Service template not found: $service_template"
        return 1
    fi

    # Check if systemd is available on remote
    if ! ssh "$remote" "command -v systemctl &>/dev/null"; then
        print_warning "systemctl not found on remote machine. Skipping systemd service installation."
        print_info "You can manually run the web server with: ssh $remote 'cd $target_path && python3 server.py'"
        return 0
    fi

    # Get user's primary group
    local group=$(id -gn "$user")

    # Get user's HOME directory dynamically from remote system
    print_info "Detecting HOME directory on remote system..."
    local home_dir=$(ssh "$remote" "getent passwd '$user' | cut -d: -f6")
    if [ -z "$home_dir" ]; then
        # Fallback to standard path if getent fails
        home_dir="/home/$user"
        print_warning "Could not determine HOME directory for $user on remote, using fallback: $home_dir"
    fi
    print_info "User HOME directory on remote: $home_dir"

    # Issue #3503: resolve the remote service interpreter from its unit.
    resolve_service_python_remote "$remote" || return 1
    local python_path="$OPENACE_REMOTE_PYTHON"
    local pg_pythonpath=""
    if [ "${OPENACE_PG_ISOLATED_OPT_IN:-0}" = "1" ]; then
        pg_pythonpath="$target_path/.pgdriver"
    fi
    print_info "Using Python on remote: $python_path"

    # Generate SECRET_KEY for Flask session
    local secret_key="${SECRET_KEY:-$(openssl rand -hex 32)}"
    print_info "Generated SECRET_KEY for Flask encryption"

    # Generate OPENACE_ENCRYPTION_KEY for API key and SMTP password encryption
    # This key is separate from SECRET_KEY per PR #1871 security hardening
    local enc_key="${OPENACE_ENCRYPTION_KEY:-$(openssl rand -hex 16)}"
    print_info "Generated OPENACE_ENCRYPTION_KEY for sensitive data encryption"

    # Issue #2654: OPENACE_SECURITY_MODE required by create_app()
    local security_mode="${OPENACE_SECURITY_MODE:-production}"

    # Generate service file content locally using sed
    local service_content=$(sed -e "s|__USER__|$user|g" \
        -e "s|__GROUP__|$group|g" \
        -e "s|__INSTALL_PATH__|$target_path|g" \
        -e "s|__PORT__|$port|g" \
        -e "s|__HOST__|$host|g" \
        -e "s|__PYTHON__|$python_path|g" \
        -e "s|__PYTHONPATH__|$pg_pythonpath|g" \
        -e "s|__HOME__|$home_dir|g" \
        -e "s|__SECRET_KEY__|$secret_key|g" \
        -e "s|__OPENACE_ENCRYPTION_KEY__|$enc_key|g" \
        -e "s|__WORKSPACE_BASE_DIR__|$WORKSPACE_BASE_DIR|g" \
        -e "s|__SECURITY_MODE__|$security_mode|g" \
        "$service_template")

    # If multi-user workspace mode is enabled, allow sudo (set NoNewPrivileges=false)
    # This is needed for the service to run qwen-code-webui as other users via sudo
    if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
        print_info "Multi-user workspace enabled, allowing sudo in service..."
        service_content=$(echo "$service_content" | sed 's/NoNewPrivileges=true/NoNewPrivileges=false/')
    fi

    # Create service file on remote
    print_info "Creating systemd service on remote machine..."

    # Check sudo access and create service file
    local ssh_result=$(ssh "$remote" "
        # Check if we have sudo access
        if ! sudo -n true 2>/dev/null; then
            echo 'SUDO_REQUIRED'
            exit 0
        fi
    ")

    if [ "$ssh_result" = "SUDO_REQUIRED" ]; then
        print_warning "Remote requires sudo password. Skipping systemd service installation."
        print_info "Please run: ssh $remote 'sudo $0 --config <config-file>'"
        return 1
    fi

    # Pipe service content directly to remote
    print_info "Copying service file to remote..."
    echo "$service_content" | ssh "$remote" "sudo tee /etc/systemd/system/open-ace.service > /dev/null"

    # Reload, enable and start service
    local result=$(ssh "$remote" "
        sudo systemctl daemon-reload
        sudo systemctl enable open-ace.service

        # Start or restart service
        if sudo systemctl is-active --quiet open-ace.service; then
            sudo systemctl restart open-ace.service
        else
            sudo systemctl start open-ace.service
        fi

        # Wait and check status
        sleep 2
        if sudo systemctl is-active --quiet open-ace.service; then
            echo 'SERVICE_STARTED'
        else
            echo 'SERVICE_FAILED'
        fi
    ")

    case "$result" in
        SERVICE_STARTED)
            print_success "Systemd service installed and started on remote machine"
            print_info "Service name: open-ace"
            print_info "Status: ssh $remote 'sudo systemctl status open-ace'"
            print_info "Logs: ssh $remote 'sudo journalctl -u open-ace -f'"
            print_info "Web interface: http://$remote:$port"
            ;;
        SERVICE_FAILED)
            print_error "Service failed to start on remote machine"
            print_info "Check logs with: ssh $remote 'sudo journalctl -u open-ace -n 50'"
            return 1
            ;;
    esac

    return 0
}

# ============================================================================
# Config File Parsing
# ============================================================================


# CLI authorization flags are replayed from a private file after any config
# file is sourced, so no config/env assignment can forge an opt-in.
replay_pg_cli_flags() {
    local a
    OPENACE_PG_BINARY_OPT_IN=0
    OPENACE_PG_ISOLATED_OPT_IN=0
    OPENACE_PG_REMOVE_EXISTING_OPT_IN=0
    while IFS= read -r -d '' a; do
        case "$a" in
            --pg-driver-allow-binary-wheel)  OPENACE_PG_BINARY_OPT_IN=1 ;;
            --pg-driver-isolated-target)     OPENACE_PG_ISOLATED_OPT_IN=1 ;;
            --pg-driver-remove-existing-pip) OPENACE_PG_REMOVE_EXISTING_OPT_IN=1 ;;
        esac
    done < "$PG_CLI_ARGS_FILE"
    unset OPENACE_PYTHON_PG_ALLOW_BINARY_WHEEL \
          OPENACE_PYTHON_PG_ISOLATED_TARGET \
          OPENACE_PYTHON_PG_ALLOW_DUAL
}
readonly -f replay_pg_cli_flags

parse_config_file() {
    if [ ! -f "$CONFIG_FILE" ]; then
        print_error "Config file not found: $CONFIG_FILE"
        exit 1
    fi

    print_info "Reading configuration from: $CONFIG_FILE"

    # Source the config file (it should be a shell script with variable assignments)
    source "$CONFIG_FILE"
    # Issue #3503: config may not forge CLI authorization.
    replay_pg_cli_flags

    # Validate source directory
    validate_source_dir

    # Determine install mode based on DEPLOY_HOST
    if [ -z "$DEPLOY_HOST" ]; then
        INSTALL_MODE="local"
    else
        INSTALL_MODE="deploy"
    fi

    # Set default service port if not specified
    if [ -z "$SERVICE_PORT" ]; then
        SERVICE_PORT=$(get_web_port_from_config)
    fi
}

# ============================================================================
# Interactive Configuration
# ============================================================================

# Verify systemd service configuration consistency before upgrade
# Called in interactive_config() after user confirms upgrade, before do_upgrade()
# Sets UPGRADE_SWITCH_SERVICE global variable
verify_upgrade_systemd_config() {
    # Only check in systemd environments
    if ! command -v systemctl &>/dev/null; then
        return 0
    fi

    # Check if systemd unit exists (not is-enabled, which fails for disabled services)
    if ! systemctl cat open-ace.service &>/dev/null 2>&1; then
        return 0
    fi

    # Get actual service file path (not hardcoded)
    local service_file=$(systemctl show open-ace.service -p FragmentPath 2>/dev/null | cut -d= -f2)
    if [ -z "$service_file" ] || [ ! -f "$service_file" ]; then
        service_file="/etc/systemd/system/open-ace.service"
    fi

    local current_path=$(grep "^WorkingDirectory=" "$service_file" 2>/dev/null | cut -d= -f2)
    # User= not present defaults to root
    local current_user=$(grep "^User=" "$service_file" 2>/dev/null | cut -d= -f2)
    if [ -z "$current_user" ]; then
        current_user="root"
    fi

    local need_update=false
    UPGRADE_SWITCH_SERVICE="no"

    # Check path mismatch
    if [ -n "$current_path" ] && [ "$current_path" != "$DEPLOY_PATH" ]; then
        print_warning "Systemd service path mismatch:"
        print_info "  Current systemd WorkingDirectory: $current_path"
        print_info "  Upgrade target path: $DEPLOY_PATH"
        need_update=true
    fi

    # Check user mismatch
    if [ "$current_user" != "$DEPLOY_USER" ]; then
        print_warning "Systemd service user mismatch:"
        print_info "  Current systemd User: $current_user"
        print_info "  Upgrade target user: $DEPLOY_USER"
        need_update=true
    fi

    if [ "$need_update" = true ]; then
        print_warning "Updating systemd service will restart the running service."
        prompt_yesno "Do you want to switch the default service to this installation?" "n" UPGRADE_SWITCH_SERVICE
        if [ "$UPGRADE_SWITCH_SERVICE" != "yes" ]; then
            print_warning "Service configuration will NOT be updated."
            print_warning "The systemd service will continue running from: $current_path (user: $current_user)"
            print_warning "After upgrade, code files at $DEPLOY_PATH will be updated but NOT served by systemd."
            print_info "To manually switch later: edit $service_file and restart the service."
            echo ""
            prompt_yesno "Continue upgrade anyway?" "n" continue_anyway
            if [ "$continue_anyway" != "yes" ]; then
                print_info "Upgrade cancelled."
                exit 0
            fi
        fi
    fi
}

# Detect existing local installation and load config from it
# Returns 0 if upgrade detected (config loaded), 1 if fresh install
detect_and_load_local_upgrade() {
    local candidate_paths=()

    # Priority 1: From systemd service file (highest priority - matches running service)
    # Use systemctl show to get actual service file path (not hardcoded)
    # Check unit existence (not is-enabled, which fails for disabled services)
    # Issue #2616: Use systemctl cat to detect unit file existence (not is-active)
    if command -v systemctl &>/dev/null && systemctl cat open-ace.service &>/dev/null 2>&1; then
        local service_file=$(systemctl show open-ace.service -p FragmentPath 2>/dev/null | cut -d= -f2)
        if [ -z "$service_file" ] || [ ! -f "$service_file" ]; then
            service_file="/etc/systemd/system/open-ace.service"
        fi

        # Use "^WorkingDirectory=" to avoid matching comment lines
        local systemd_path=$(grep "^WorkingDirectory=" "$service_file" 2>/dev/null | cut -d= -f2)
        if [ -n "$systemd_path" ] && [ -d "$systemd_path" ] && [ -f "$systemd_path/server.py" ]; then
            # Issue #2616: Correct misleading log - systemctl cat only proves unit file exists
            print_info "Found systemd unit file pointing to: $systemd_path"
            if [[ ! " ${candidate_paths[*]} " =~ " ${systemd_path} " ]]; then
                candidate_paths+=("$systemd_path")
            fi
        fi
    fi

    # Priority 2: Scan for users with .open-ace/config.json (most reliable indicator)
    # This finds existing installations even if they're in non-standard locations
    local config_based_paths=""
    if [[ "$OSTYPE" == "darwin"* ]]; then
        # macOS: check /Users/*/.open-ace/config.json
        for user_home in /Users/*; do
            if [ -d "$user_home/.open-ace" ] && [ -f "$user_home/.open-ace/config.json" ]; then
                local user_name=$(basename "$user_home")
                # Check if there's an installation in this user's home
                if [ -d "$user_home" ] && [ -f "$user_home/server.py" ]; then
                    config_based_paths="$user_home"
                    break
                fi
                # Also check for open-ace subdirectory
                if [ -d "$user_home/open-ace" ] && [ -f "$user_home/open-ace/server.py" ]; then
                    config_based_paths="$user_home/open-ace"
                    break
                fi
            fi
        done
    else
        # Linux: check /home/*/.open-ace/config.json
        for user_home in /home/*; do
            if [ -d "$user_home/.open-ace" ] && [ -f "$user_home/.open-ace/config.json" ]; then
                local user_name=$(basename "$user_home")
                # Check if there's an installation in this user's home
                if [ -d "$user_home" ] && [ -f "$user_home/server.py" ]; then
                    config_based_paths="$user_home"
                    break
                fi
                # Also check for open-ace subdirectory
                if [ -d "$user_home/open-ace" ] && [ -f "$user_home/open-ace/server.py" ]; then
                    config_based_paths="$user_home/open-ace"
                    break
                fi
            fi
        done
        # Also check root's config if running as root
        if [ -z "$config_based_paths" ] && [ -f "/root/.open-ace/config.json" ]; then
            if [ -d "/root" ] && [ -f "/root/server.py" ]; then
                config_based_paths="/root"
            elif [ -d "/root/open-ace" ] && [ -f "/root/open-ace/server.py" ]; then
                config_based_paths="/root/open-ace"
            fi
        fi
    fi

    # Add config-based path (avoid duplicate)
    if [ -n "$config_based_paths" ]; then
        if [[ ! " ${candidate_paths[*]} " =~ " ${config_based_paths} " ]]; then
            candidate_paths+=("$config_based_paths")
        fi
    fi

    # Priority 3: Check openace user's home (if exists)
    local openace_home
    if [[ "$OSTYPE" == "darwin"* ]]; then
        openace_home="/Users/openace"
    else
        openace_home="/home/openace"
    fi
    if check_openace_user_exists && [ -d "$openace_home" ]; then
        if [[ ! " ${candidate_paths[*]} " =~ " ${openace_home} " ]]; then
            candidate_paths+=("$openace_home")
        fi
    fi

    # Priority 4: Check current user's open-ace directory
    if [[ ! " ${candidate_paths[*]} " =~ " ${HOME}/open-ace " ]]; then
        candidate_paths+=("$HOME/open-ace")
    fi

    # Priority 5: Check root's open-ace (if running as root and has config)
    if [ "$EUID" -eq 0 ] && [ -d "/root/open-ace" ] && [ -f "/root/open-ace/server.py" ]; then
        if [[ ! " ${candidate_paths[*]} " =~ " /root/open-ace " ]]; then
            candidate_paths+=("/root/open-ace")
        fi
    fi

    # Refactored traversal: filter valid paths first, then select
    # This avoids the for-loop return-0 bypassing multi-install selection
    local valid_paths=()
    for path in "${candidate_paths[@]}"; do
        if [ -d "$path" ] && [ -f "$path/server.py" ]; then
            valid_paths+=("$path")
        fi
    done

    if [ ${#valid_paths[@]} -eq 0 ]; then
        # No valid installation found
        return 1
    fi

    # If multiple valid installations, let user select (use prompt_input for /dev/tty compatibility)
    local target_path=""
    if [ ${#valid_paths[@]} -gt 1 ]; then
        print_warning "Multiple installations detected:"
        for i in "${!valid_paths[@]}"; do
            local path_owner=""
            if [[ "$OSTYPE" == "darwin"* ]]; then
                path_owner=$(stat -f "%Su" "${valid_paths[$i]}" 2>/dev/null || echo "?")
            else
                path_owner=$(stat -c "%U" "${valid_paths[$i]}" 2>/dev/null || echo "?")
            fi
            print_info "  [$i] ${valid_paths[$i]} (owner: $path_owner)"
        done
        prompt_input "Select installation to upgrade [0-$(( ${#valid_paths[@]} - 1 ))]" "0" selection
        if [ -n "$selection" ] && [ "$selection" -ge 0 ] && [ "$selection" -lt ${#valid_paths[@]} ]; then
            target_path="${valid_paths[$selection]}"
        else
            target_path="${valid_paths[0]}"
        fi
    else
        target_path="${valid_paths[0]}"
    fi

    print_info "Existing installation found at: $target_path"

    # Get owner of the directory
    local detected_owner=""
    if [[ "$OSTYPE" == "darwin"* ]]; then
        detected_owner=$(stat -f "%Su" "$target_path" 2>/dev/null || echo "")
    else
        detected_owner=$(stat -c "%U" "$target_path" 2>/dev/null || echo "")
    fi

    # Handle UNKNOWN or invalid user
    if [ -z "$detected_owner" ] || [ "$detected_owner" = "UNKNOWN" ] || ! user_exists "$detected_owner"; then
        print_warning "Could not determine valid owner for: $target_path"
        print_info "Detected owner: '$detected_owner' (not a valid user)"
        print_info "Using current user: $USER"
        DEPLOY_USER="$USER"
    else
        DEPLOY_USER="$detected_owner"
    fi

    DEPLOY_PATH="$target_path"
    INSTALL_MODE="local"
    INSTALL_SERVICE="no"

    # Read port from existing config
    local config_file
    if [ "$DEPLOY_USER" = "root" ]; then
        config_file="/root/.open-ace/config.json"
    elif [ "$DEPLOY_USER" = "${USER}" ] && [ "$EUID" -ne 0 ]; then
        config_file="$HOME/.open-ace/config.json"
    else
        if [[ "$OSTYPE" == "darwin"* ]]; then
            config_file="/Users/$DEPLOY_USER/.open-ace/config.json"
        else
            config_file="/home/$DEPLOY_USER/.open-ace/config.json"
        fi
    fi

    if [ -f "$config_file" ]; then
        local port=$(grep -o '"web_port"[[:space:]]*:[[:space:]]*[0-9]*' "$config_file" 2>/dev/null | grep -o '[0-9]*$')
        if [ -n "$port" ]; then
            SERVICE_PORT="$port"
        fi
        # Preserve config path for database configuration reuse
        EXISTING_CONFIG_PATH="$config_file"

        # Read WORKSPACE_ENABLED from existing config (upgrade should respect original setting).
        # Python prints True/False (capitalized), but shell expects true/false (lowercase).
        # Missing keys follow the RUNTIME default (WorkspaceConfig: false) —
        # a pre-workspace-era API-only deployment must not suddenly require
        # the qwen stack (PR #3386 review).
        local enabled=$(python3 -c "import json; c=json.load(open('$config_file')); print(c.get('workspace', {}).get('enabled', 'false'))" 2>/dev/null | tr '[:upper:]' '[:lower:]')
        if [ -n "$enabled" ]; then
            WORKSPACE_ENABLED="$enabled"
            print_info "Read WORKSPACE_ENABLED=$WORKSPACE_ENABLED from existing config"
        fi

        # Read the multi-user setting from the existing config (upgrades respect it):
        # any isolation backend but "shared" (#3446), or the pre-#3446 multi_user_mode.
        local multi_user=$(python3 -c "import json; w=json.load(open('$config_file')).get('workspace', {}); i=w.get('isolation'); print(str(i.get('backend', 'shared') != 'shared' if isinstance(i, dict) else w.get('multi_user_mode', False)).lower())" 2>/dev/null)
        if [ -n "$multi_user" ]; then
            WORKSPACE_MULTI_USER_MODE="$multi_user"
            print_info "Read WORKSPACE_MULTI_USER_MODE=$WORKSPACE_MULTI_USER_MODE from existing config"
        fi
    fi

    return 0
}

interactive_config() {
    print_header "Open ACE - Installation Configuration"

    # Ask for installation mode first (needed to know where to look)
    echo -e "${BLUE}Select installation mode:${NC}"
    echo "  1) Local (install on this machine)"
    echo "  2) Deploy (deploy to a remote machine via SSH)"
    echo ""
    prompt_input "Enter choice" "1" mode_choice

    case $mode_choice in
        1)
            INSTALL_MODE="local"
            # Initialize deployment user based on openace user availability
            init_deploy_user "true"

            # Check for existing local installation
            if detect_and_load_local_upgrade; then
                echo ""
                print_warning "Existing installation detected!"
                print_info "  User: $DEPLOY_USER"
                print_info "  Path: $DEPLOY_PATH"
                if [ -n "$SERVICE_PORT" ]; then
                    print_info "  Port: $SERVICE_PORT"
                fi
                echo ""
                prompt_yesno "Upgrade existing installation?" "y" DO_UPGRADE
                if [ "$DO_UPGRADE" = "yes" ]; then
                    # Verify systemd configuration consistency before upgrade
                    # (before do_upgrade() to allow user to cancel before irreversible changes)
                    verify_upgrade_systemd_config
                    # Skip all parameter prompts, go straight to upgrade
                    return 0
                else
                    # User doesn't want to upgrade, fall through to normal config
                    print_info "Proceeding with fresh installation configuration..."
                    DEPLOY_USER=""
                    DEPLOY_PATH=""
                    init_deploy_user "true"
                fi
            fi

            configure_local
            ;;
        2)
            INSTALL_MODE="deploy"
            # Initialize deployment user (remote will be checked later)
            init_deploy_user "false"

            # For remote deploy, we need host info first to check for existing install
            echo ""
            echo -e "${YELLOW}Configuring remote deployment...${NC}"
            echo ""
            prompt_input "Remote host IP" "" DEPLOY_HOST
            if [ -z "$DEPLOY_HOST" ]; then
                print_error "Remote host is required"
                exit 1
            fi
            prompt_input "Remote user" "$DEPLOY_USER" DEPLOY_USER
            prompt_deploy_path "Deployment path" "/home/$DEPLOY_USER/open-ace"

            # Safety check: warn if deploying to home directory
            if ! check_deploy_path_safety; then
                print_error "Deployment cancelled"
                exit 1
            fi

            # Check for existing remote installation
            local remote="$DEPLOY_USER@$DEPLOY_HOST"
            if ssh -o ConnectTimeout=5 "$remote" "[ -d '$DEPLOY_PATH' ] && [ -f '$DEPLOY_PATH/server.py' ]" 2>/dev/null; then
                print_warning "Existing installation found at: $DEPLOY_HOST:$DEPLOY_PATH"
                prompt_yesno "Upgrade existing installation?" "y" DO_UPGRADE
                if [ "$DO_UPGRADE" = "yes" ]; then
                    # Skip remaining parameter prompts, go straight to upgrade
                    INSTALL_SERVICE="no"
                    DO_UPGRADE="yes"
                    return 0
                else
                    print_info "Proceeding with fresh installation configuration..."
                fi
            fi

            # Continue with remaining deploy config (service, workspace, etc.)
            configure_deploy_remaining
            ;;
        *)
            print_error "Invalid choice"
            exit 1
            ;;
    esac
}

configure_local() {
    echo ""
    echo -e "${YELLOW}Configuring deployment...${NC}"
    echo ""

    # Store original user for comparison
    local original_user="$DEPLOY_USER"
    local original_path="$DEPLOY_PATH"

    prompt_input "Deployment user" "$DEPLOY_USER" DEPLOY_USER

    # If user was changed, suggest updating the path
    if [ -n "$original_user" ] && [ "$DEPLOY_USER" != "$original_user" ]; then
        local user_home
        if [ "$DEPLOY_USER" = "root" ]; then
            user_home="/root"
        elif [[ "$OSTYPE" == "darwin"* ]]; then
            user_home="/Users/$DEPLOY_USER"
        else
            user_home="/home/$DEPLOY_USER"
        fi

        # Check if current path matches the old user's home
        if [[ "$original_path" == *"$original_user"* ]] && [[ "$original_path" != *"$DEPLOY_USER"* ]]; then
            # Path contains old username but not new username - suggest update
            local suggested_path="$user_home/open-ace"
            print_info "User changed from '$original_user' to '$DEPLOY_USER'"
            print_info "Current path ($original_path) does not match new user's home ($user_home)"
            prompt_deploy_path "Deployment path" "$suggested_path"
        else
            # Path might still be valid, just confirm it
            prompt_deploy_path "Deployment path" "$original_path"
        fi
    else
        prompt_deploy_path "Deployment path" "$DEPLOY_PATH"
    fi

    # Remove trailing slash from path to avoid double slashes
    DEPLOY_PATH="${DEPLOY_PATH%/}"

    # Safety check: warn if deploying to home directory
    if ! check_deploy_path_safety; then
        print_error "Deployment cancelled"
        exit 1
    fi

    # Ask about systemd service
    echo ""
    prompt_yesno "Install as systemd service?" "y" install_service
    if [ "$install_service" = "yes" ]; then
        # Get default port from config or use 19888
        local default_port=$(get_web_port_from_config)
        prompt_input "Web server port" "$default_port" SERVICE_PORT
        prompt_input "Web server host" "$SERVICE_HOST" SERVICE_HOST
    fi

    # Ask about multi-user workspace mode
    echo ""
    echo -e "${BLUE}=== Workspace Multi-user Mode Configuration ===${NC}"
    echo -e "${YELLOW}Multi-user mode starts a separate qwen-code-webui process for each user${NC}"
    prompt_yesno "Enable multi-user mode?" "y" enable_multi_user
    if [ "$enable_multi_user" = "yes" ]; then
        WORKSPACE_MULTI_USER_MODE="true"
        prompt_input "Port pool start" "$WORKSPACE_PORT_RANGE_START" WORKSPACE_PORT_RANGE_START
        prompt_input "Port pool end" "$WORKSPACE_PORT_RANGE_END" WORKSPACE_PORT_RANGE_END
        prompt_input "Max instances" "$WORKSPACE_MAX_INSTANCES" WORKSPACE_MAX_INSTANCES
        prompt_input "Idle timeout (minutes)" "$WORKSPACE_IDLE_TIMEOUT" WORKSPACE_IDLE_TIMEOUT
    fi

    echo ""
    print_info "Configuration Summary:"
    echo "  Mode: Local (this machine)"
    echo "  User: $DEPLOY_USER"
    echo "  Path: $DEPLOY_PATH"
    if [ "$install_service" = "yes" ]; then
        echo "  Systemd service: Yes"
        echo "  Web port: $SERVICE_PORT"
        echo "  Web host: $SERVICE_HOST"
    else
        echo "  Systemd service: No"
    fi
    if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
        echo "  Multi-user workspace: Enabled"
        echo "    - Port range: $WORKSPACE_PORT_RANGE_START - $WORKSPACE_PORT_RANGE_END"
        echo "    - Max instances: $WORKSPACE_MAX_INSTANCES"
        echo "    - Idle timeout: $WORKSPACE_IDLE_TIMEOUT min"
    fi
    echo ""

    prompt_yesno "Proceed with installation?" "y" confirm
    if [ "$confirm" != "yes" ]; then
        echo "Installation cancelled."
        exit 0
    fi

    # Store service installation preference
    INSTALL_SERVICE="$install_service"
}

configure_deploy() {
    echo ""
    echo -e "${YELLOW}Configuring remote deployment...${NC}"
    echo ""

    prompt_input "Remote host IP" "" DEPLOY_HOST
    if [ -z "$DEPLOY_HOST" ]; then
        print_error "Remote host is required"
        exit 1
    fi

    prompt_input "Remote user" "$DEPLOY_USER" DEPLOY_USER
    prompt_deploy_path "Deployment path" "/home/$DEPLOY_USER/open-ace"

    # Ask about systemd service
    echo ""
    prompt_yesno "Install as systemd service on remote?" "y" install_service
    if [ "$install_service" = "yes" ]; then
        prompt_input "Web server port" "19888" SERVICE_PORT
        prompt_input "Web server host" "$SERVICE_HOST" SERVICE_HOST
    fi

    # Ask about multi-user workspace mode
    echo ""
    echo -e "${BLUE}=== Workspace Multi-user Mode Configuration ===${NC}"
    echo -e "${YELLOW}Multi-user mode starts a separate qwen-code-webui process for each user${NC}"
    prompt_yesno "Enable multi-user mode?" "y" enable_multi_user
    if [ "$enable_multi_user" = "yes" ]; then
        WORKSPACE_MULTI_USER_MODE="true"
        prompt_input "Port pool start" "$WORKSPACE_PORT_RANGE_START" WORKSPACE_PORT_RANGE_START
        prompt_input "Port pool end" "$WORKSPACE_PORT_RANGE_END" WORKSPACE_PORT_RANGE_END
        prompt_input "Max instances" "$WORKSPACE_MAX_INSTANCES" WORKSPACE_MAX_INSTANCES
        prompt_input "Idle timeout (minutes)" "$WORKSPACE_IDLE_TIMEOUT" WORKSPACE_IDLE_TIMEOUT
    fi

    echo ""
    print_info "Configuration Summary:"
    echo "  Mode: Deploy (via SSH)"
    echo "  Host: $DEPLOY_HOST"
    echo "  User: $DEPLOY_USER"
    echo "  Path: $DEPLOY_PATH"
    if [ "$install_service" = "yes" ]; then
        echo "  Systemd service: Yes"
        echo "  Web port: $SERVICE_PORT"
        echo "  Web host: $SERVICE_HOST"
    else
        echo "  Systemd service: No"
    fi
    if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
        echo "  Multi-user workspace: Enabled"
        echo "    - Port range: $WORKSPACE_PORT_RANGE_START - $WORKSPACE_PORT_RANGE_END"
        echo "    - Max instances: $WORKSPACE_MAX_INSTANCES"
        echo "    - Idle timeout: $WORKSPACE_IDLE_TIMEOUT min"
    fi
    echo ""

    prompt_yesno "Proceed with installation?" "y" confirm
    if [ "$confirm" != "yes" ]; then
        echo "Installation cancelled."
        exit 0
    fi

    # Store service installation preference
    INSTALL_SERVICE="$install_service"
}

# Remaining deploy configuration (after host/user/path are already set)
# Used when upgrade was declined and we need to ask service/workspace questions
configure_deploy_remaining() {
    # Ask about systemd service
    echo ""
    prompt_yesno "Install as systemd service on remote?" "y" install_service
    if [ "$install_service" = "yes" ]; then
        prompt_input "Web server port" "19888" SERVICE_PORT
        prompt_input "Web server host" "$SERVICE_HOST" SERVICE_HOST
    fi

    # Ask about multi-user workspace mode
    echo ""
    echo -e "${BLUE}=== Workspace Multi-user Mode Configuration ===${NC}"
    echo -e "${YELLOW}Multi-user mode starts a separate qwen-code-webui process for each user${NC}"
    prompt_yesno "Enable multi-user mode?" "y" enable_multi_user
    if [ "$enable_multi_user" = "yes" ]; then
        WORKSPACE_MULTI_USER_MODE="true"
        prompt_input "Port pool start" "$WORKSPACE_PORT_RANGE_START" WORKSPACE_PORT_RANGE_START
        prompt_input "Port pool end" "$WORKSPACE_PORT_RANGE_END" WORKSPACE_PORT_RANGE_END
        prompt_input "Max instances" "$WORKSPACE_MAX_INSTANCES" WORKSPACE_MAX_INSTANCES
        prompt_input "Idle timeout (minutes)" "$WORKSPACE_IDLE_TIMEOUT" WORKSPACE_IDLE_TIMEOUT
    fi

    echo ""
    print_info "Configuration Summary:"
    echo "  Mode: Deploy (via SSH)"
    echo "  Host: $DEPLOY_HOST"
    echo "  User: $DEPLOY_USER"
    echo "  Path: $DEPLOY_PATH"
    if [ "$install_service" = "yes" ]; then
        echo "  Systemd service: Yes"
        echo "  Web port: $SERVICE_PORT"
        echo "  Web host: $SERVICE_HOST"
    else
        echo "  Systemd service: No"
    fi
    if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
        echo "  Multi-user workspace: Enabled"
        echo "    - Port range: $WORKSPACE_PORT_RANGE_START - $WORKSPACE_PORT_RANGE_END"
        echo "    - Max instances: $WORKSPACE_MAX_INSTANCES"
        echo "    - Idle timeout: $WORKSPACE_IDLE_TIMEOUT min"
    fi
    echo ""

    prompt_yesno "Proceed with installation?" "y" confirm
    if [ "$confirm" != "yes" ]; then
        echo "Installation cancelled."
        exit 0
    fi

    # Store service installation preference
    INSTALL_SERVICE="$install_service"
}

# Stop only the package installer's own non-systemd fallback process.  The PID
# file is untrusted/stale input: validate the PID, owner, cwd, and command before
# sending a signal so PID reuse can never terminate an unrelated process.
stop_legacy_package_server() {
    local target_path="$1"
    local deploy_user="$2"
    local pid_file="$target_path/logs/server.pid"

    [ -f "$pid_file" ] || return 0

    local legacy_pid
    legacy_pid=$(tr -d '[:space:]' < "$pid_file" 2>/dev/null || true)
    if ! [[ "$legacy_pid" =~ ^[1-9][0-9]*$ ]]; then
        print_warning "Removing malformed legacy server PID file"
        rm -f -- "$pid_file"
        return 0
    fi

    if ! kill -0 "$legacy_pid" 2>/dev/null; then
        print_info "Removing stale legacy server PID file"
        rm -f -- "$pid_file"
        return 0
    fi

    # A stale PID file can occasionally point at the current systemd process.
    # Let systemd stop its own MainPID instead of signaling it here.
    local service_pid
    service_pid=$(systemctl show open-ace.service -p MainPID --value 2>/dev/null || true)
    if [ "$legacy_pid" = "$service_pid" ] && [ "$service_pid" != "0" ]; then
        rm -f -- "$pid_file"
        return 0
    fi

    local process_user process_cwd process_cmd
    process_user=$(ps -o user= -p "$legacy_pid" 2>/dev/null | xargs || true)
    process_cwd=$(readlink -f "/proc/$legacy_pid/cwd" 2>/dev/null || true)
    process_cmd=$(tr '\0' ' ' < "/proc/$legacy_pid/cmdline" 2>/dev/null || true)

    if [ "$process_user" != "$deploy_user" ] || \
       [ "$process_cwd" != "$target_path" ] || \
       ! printf '%s\n' "$process_cmd" | grep -Eq '(^|[[:space:]])server\.py([[:space:]]|$)'; then
        print_warning "Legacy server PID file does not match the expected Open ACE process; removing it without signaling PID $legacy_pid"
        rm -f -- "$pid_file"
        return 0
    fi

    print_info "Stopping legacy non-systemd Open ACE server (PID: $legacy_pid)..."
    kill "$legacy_pid" 2>/dev/null || true
    local waited=0
    while kill -0 "$legacy_pid" 2>/dev/null && [ "$waited" -lt 10 ]; do
        sleep 1
        waited=$((waited + 1))
    done
    if kill -0 "$legacy_pid" 2>/dev/null; then
        print_error "Legacy Open ACE server did not stop after ${waited}s"
        return 1
    fi

    rm -f -- "$pid_file"
    print_success "Legacy non-systemd Open ACE server stopped"
}

# Confirm both that systemd considers the unit active and that its MainPID owns
# the configured web port.  This avoids treating a short-lived process in an
# auto-restart loop as a successful upgrade.
wait_for_openace_service() {
    local port="${1:-19888}"
    local timeout="${2:-15}"
    local waited=0 main_pid

    while [ "$waited" -lt "$timeout" ]; do
        main_pid=$(systemctl show open-ace.service -p MainPID --value 2>/dev/null || true)
        if systemctl is-active --quiet open-ace.service 2>/dev/null && \
           [[ "$main_pid" =~ ^[1-9][0-9]*$ ]] && \
           ss -ltnp 2>/dev/null | grep -E ":${port}[[:space:]]" | grep -q "pid=${main_pid},"; then
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
    return 1
}

# Build frontend if Node.js is available
# Issue #3277: Ensure frontend build artifacts are created for management platform
build_frontend() {
    local target_path="$1"
    local install_user="$2"

    print_header "Building Frontend"

    # Check if Node.js is available
    if ! command -v node &>/dev/null || ! command -v npm &>/dev/null; then
        print_warning "Node.js not found. Frontend build will be skipped."
        print_warning "The management platform UI will not be available."
        print_info ""
        print_info "To build the frontend manually:"
        print_info "  1. Install Node.js 20 or later"
        print_info "  2. cd $target_path/frontend && npm ci --legacy-peer-deps"
        print_info "  3. npm run build"
        print_info "  4. Restart the Open ACE service"
        print_info ""
        print_info "Alternative: Use Docker deployment, which builds the frontend automatically."
        return 0
    fi

    # Check Node.js version (require Node.js 20+)
    local node_version
    node_version=$(node --version 2>/dev/null | sed 's/^v//' || echo "0")
    local major_version
    major_version=$(echo "$node_version" | cut -d. -f1)

    if [ "$major_version" -lt 20 ]; then
        print_warning "Node.js version $node_version is too old. Need Node.js 20 or later (22 for the qwen CLI runtime)."
        print_warning "Frontend build will be skipped."
        print_info "To build the frontend manually, install Node.js 22+ and run: cd $target_path/frontend && npm run build"
        return 0
    fi

    print_success "Node.js $node_version detected"

    # Build frontend
    local frontend_dir="$target_path/frontend"

    if [ ! -d "$frontend_dir" ]; then
        print_warning "Frontend directory not found at $frontend_dir"
        print_warning "Skipping frontend build"
        return 0
    fi

    print_info "Installing frontend dependencies..."
    cd "$frontend_dir"

    # Run as install_user if running as root
    if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
        if su - "$install_user" -c "cd '$frontend_dir' && npm ci --legacy-peer-deps 2>&1"; then
            print_success "Frontend dependencies installed"
        else
            print_warning "Failed to install frontend dependencies (npm ci failed, trying npm install)"
            su - "$install_user" -c "cd '$frontend_dir' && npm install --legacy-peer-deps 2>&1" || {
                print_error "Failed to install frontend dependencies"
                cd - > /dev/null
                return 1
            }
        fi

        print_info "Building frontend..."
        if su - "$install_user" -c "cd '$frontend_dir' && npm run build 2>&1"; then
            print_success "Frontend build completed"
        else
            print_error "Frontend build failed"
            cd - > /dev/null
            return 1
        fi
    else
        # Running as the target user already
        if npm ci --legacy-peer-deps 2>&1; then
            print_success "Frontend dependencies installed"
        else
            print_warning "Failed to install frontend dependencies (npm ci failed, trying npm install)"
            npm install --legacy-peer-deps 2>&1 || {
                print_error "Failed to install frontend dependencies"
                cd - > /dev/null
                return 1
            }
        fi

        print_info "Building frontend..."
        if npm run build 2>&1; then
            print_success "Frontend build completed"
        else
            print_error "Frontend build failed"
            cd - > /dev/null
            return 1
        fi
    fi

    cd - > /dev/null

    # Verify build artifacts
    local dist_dir="$target_path/static/js/dist"

    if [ ! -f "$dist_dir/index.html" ]; then
        print_error "Frontend build verification failed: index.html not found at $dist_dir"
        print_info "The management platform UI may not work correctly"
        return 1
    fi

    if [ ! -f "$dist_dir/.vite/manifest.json" ]; then
        print_warning "Frontend build may be incomplete: manifest.json not found"
    fi

    print_success "Frontend build artifacts verified"
    print_info "Build output: $dist_dir"

    return 0
}

# ============================================================================
# Local Installation
# ============================================================================

install_local() {
    print_header "Installing on Local Machine"

    # Check Python version first (Open ACE requires Python >= 3.10)
    check_python_version
    check_python_version_for_offline

    # Validate source directory first
    validate_source_dir

    local target_path="$DEPLOY_PATH"
    # Config directory should be in the install user's home, not current user's home
    local config_dir
    if [ "$DEPLOY_USER" = "root" ]; then
        config_dir="/root/.open-ace"
    elif [ "$DEPLOY_USER" = "${USER}" ] && [ "$EUID" -ne 0 ]; then
        # Running as non-root, and deploying to current user
        config_dir="$HOME/.open-ace"
    else
        # Deploying to a different user (e.g., openace)
        # Determine user's home directory based on OS
        if [[ "$OSTYPE" == "darwin"* ]]; then
            config_dir="/Users/$DEPLOY_USER/.open-ace"
        else
            config_dir="/home/$DEPLOY_USER/.open-ace"
        fi
    fi

    # Setup PostgreSQL (detect or install) - skip for upgrade (DB config already exists)
    if [ "$DO_UPGRADE" != "yes" ]; then
        setup_postgresql
    fi

    # If upgrade was already confirmed in interactive_config, skip re-checking
    if [ "$DO_UPGRADE" = "yes" ]; then
        maybe_install_qwen_stack
        do_upgrade "$target_path" "$config_dir" "$DEPLOY_USER"
    elif [ -d "$target_path" ] && [ -f "$target_path/server.py" ]; then
        print_warning "Existing installation found at: $target_path"
        prompt_yesno "Upgrade existing installation?" "y" upgrade

        if [ "$upgrade" = "yes" ]; then
            maybe_install_qwen_stack
            do_upgrade "$target_path" "$config_dir" "$DEPLOY_USER"
        else
            print_info "Installation cancelled."
            exit 0
        fi
    elif [ -d "$target_path" ]; then
        # Directory exists but no valid installation
        print_warning "Directory exists at: $target_path but no valid installation found"
        print_info "Will perform fresh installation (existing directory contents will be preserved/merged)"
        maybe_install_qwen_stack
        do_fresh_install "$target_path" "$config_dir" "$DEPLOY_USER"
    else
        maybe_install_qwen_stack
        do_fresh_install "$target_path" "$config_dir" "$DEPLOY_USER"
    fi

    # Issue #3446: upgrades too (update_config_workspace runs on fresh
    # installs only), before configure_sudoers reads isolation.backend and
    # before the upgraded server refuses the replaced keys.
    convert_workspace_isolation_config "$config_dir/config.json" || exit 1

    # Install systemd service if requested
    if [ "$INSTALL_SERVICE" = "yes" ]; then
        print_header "Installing Systemd Service"
        install_systemd_service "$target_path" "$DEPLOY_USER" "$SERVICE_PORT" "$SERVICE_HOST"
    fi

    # For upgrade mode: handle systemd service configuration
    # This ensures new code takes effect after upgrade.
    #
    # Issue #2290: WORKSPACE_BASE_DIR and SECRET_KEY checks must run
    # regardless of service status (enabled/disabled/active/inactive).
    # Previously these checks were inside the is-enabled block, which
    # meant a disabled-but-active service never got its config fixed.
    # We now resolve the service file via `systemctl cat` (checks unit
    # file existence, not run-state) and run the fix-ups unconditionally.
    #
    # Issue #2283: use is-active (not is-enabled) so that a
    # disabled-but-running service still gets restarted after upgrade.
    # is-enabled only reflects the auto-start-at-boot setting, not the
    # current run-state.
    if [ "$DO_UPGRADE" = "yes" ] && command -v systemctl &>/dev/null; then
        # Resolve service file path via systemctl cat (detects unit file
        # existence regardless of enabled/disabled/active state)
        local service_file=""
        if systemctl cat open-ace.service &>/dev/null 2>&1; then
            service_file=$(systemctl show open-ace.service -p FragmentPath 2>/dev/null | cut -d= -f2)
            if [ -z "$service_file" ] || [ ! -f "$service_file" ]; then
                service_file="/etc/systemd/system/open-ace.service"
            fi
        fi

        # -- Phase 1: Fix missing config in service file (runs always) --
        if [ -n "$service_file" ] && [ -f "$service_file" ]; then
            # Check if systemd service is missing SECRET_KEY (upgrade from older version)
            local current_secret=$(sed -n 's/^Environment=SECRET_KEY=//p' "$service_file" 2>/dev/null | tail -1)
            if [ -z "$current_secret" ]; then
                print_warning "Adding missing SECRET_KEY to systemd service..."
                local secret_key="${SECRET_KEY:-$(openssl rand -hex 32)}"
                sed -i "/^Environment=HOME=/a Environment=SECRET_KEY=$secret_key" "$service_file"
                print_info "Generated SECRET_KEY for Flask encryption"
                current_secret="$secret_key"
            fi

            # Check and fix WORKSPACE_BASE_DIR (Issue #1217, #1308, #2290)
            # WORKSPACE_BASE_DIR should always be /home for Package version.
            # This ensures user paths are /home/{username} instead of
            # /home/{service_user}/{username}.  Without this env var, the
            # app falls back to str(Path.home()) which is the service user's
            # home (e.g. /home/ivyent), producing incorrect workspace paths.
            local current_workspace_base=$(grep "^Environment=WORKSPACE_BASE_DIR=" "$service_file" 2>/dev/null | cut -d'=' -f3)
            if [ -z "$current_workspace_base" ]; then
                print_warning "Adding missing WORKSPACE_BASE_DIR to systemd service..."
                sed -i "/^Environment=SECRET_KEY=/a Environment=WORKSPACE_BASE_DIR=/home" "$service_file"
                print_info "Set WORKSPACE_BASE_DIR=/home (Issue #1217, #1308, #2290)"
            elif [ "$current_workspace_base" != "/home" ]; then
                print_warning "Fixing incorrect WORKSPACE_BASE_DIR (was: $current_workspace_base)..."
                sed -i "s|^Environment=WORKSPACE_BASE_DIR=.*|Environment=WORKSPACE_BASE_DIR=/home|" "$service_file"
                print_info "Fixed WORKSPACE_BASE_DIR=/home (Issue #1308, #2290)"
            fi

            # Issue #3446: the app validates workspace.isolation against how it
            # was installed (the confined backends need the package install).
            if ! grep -q "^Environment=OPENACE_INSTALL_METHOD=" "$service_file" 2>/dev/null; then
                sed -i "/^Environment=WORKSPACE_BASE_DIR=/a Environment=OPENACE_INSTALL_METHOD=package" "$service_file"
                print_info "Set OPENACE_INSTALL_METHOD=package (Issue #3446)"
            fi

            # Check if OPENACE_ENCRYPTION_KEY is missing (PR #2275 follow-up, Issue #2359)
            # Only add if not already configured in service file AND not in secrets.env
            # This prevents overriding user's existing encryption key configuration
            local has_enc_key_in_service=$(grep -q "^Environment=OPENACE_ENCRYPTION_KEY=" "$service_file" 2>/dev/null && echo "yes" || echo "no")
            local has_secrets_env=""
            if [ -f /etc/openace/secrets.env ]; then
                has_secrets_env=$(grep -q "^OPENACE_ENCRYPTION_KEY=" /etc/openace/secrets.env 2>/dev/null && echo "yes" || echo "no")
            fi

            if [ "$has_enc_key_in_service" = "no" ] && [ "$has_secrets_env" != "yes" ]; then
                print_warning "Adding missing OPENACE_ENCRYPTION_KEY to systemd service..."
                # Before OPENACE_ENCRYPTION_KEY was introduced, persisted API keys,
                # SMTP passwords, and SSO secrets were encrypted with SECRET_KEY.
                # Reusing it here is required for upgrade compatibility. Generating
                # a new random key would leave every existing ciphertext unreadable.
                local enc_key="${OPENACE_ENCRYPTION_KEY:-$current_secret}"
                sed -i "/^Environment=SECRET_KEY=/a Environment=OPENACE_ENCRYPTION_KEY=$enc_key" "$service_file"
                print_info "Initialized OPENACE_ENCRYPTION_KEY from the existing encryption secret (Issue #2626)"
            fi

            # Issue #2654: Inject OPENACE_SECURITY_MODE if missing (PR #2446 follow-up)
            # create_app() requires this env var in production-capable paths (systemd).
            # Existing service files created before PR #2446 won't have it.
            local has_security_mode=$(grep -q "^Environment=OPENACE_SECURITY_MODE=" "$service_file" 2>/dev/null && echo "yes" || echo "no")
            if [ "$has_security_mode" = "no" ]; then
                local security_mode="${OPENACE_SECURITY_MODE:-production}"
                print_warning "Adding missing OPENACE_SECURITY_MODE to systemd service..."
                sed -i "/^Environment=WORKSPACE_BASE_DIR=/a Environment=OPENACE_SECURITY_MODE=$security_mode" "$service_file"
                print_info "Set OPENACE_SECURITY_MODE=$security_mode (Issue #2654)"
            fi
        fi

        # -- Phase 2: Update service config if user chose to switch --
        # Issue #2616: Use systemctl cat (unit file exists) instead of is-active
        # This ensures inactive services are also restarted after upgrade.
        # restart will start inactive services, so we just need unit file to exist.
        if [ -n "$service_file" ] && [ -f "$service_file" ]; then
            # Check if service was inactive (for user information)
            local was_inactive=false
            if ! systemctl is-active --quiet open-ace.service 2>/dev/null; then
                was_inactive=true
                print_info "Service was inactive, will start via systemd..."
            fi
            # If user chose to switch service to this installation, update service config via sed
            # (Preserves SECRET_KEY, avoids double restart, avoids overwriting custom modifications)
            if [ "$UPGRADE_SWITCH_SERVICE" = "yes" ]; then
                print_info "Updating systemd service configuration..."

                local new_group=$(id -gn "$DEPLOY_USER")
                local new_home=$(getent passwd "$DEPLOY_USER" | cut -d: -f6)
                if [ -z "$new_home" ]; then
                    new_home="/home/$DEPLOY_USER"
                fi

                # Use sed to directly modify: preserves SECRET_KEY and other custom fields
                sed -i -e "s|^User=.*|User=$DEPLOY_USER|" \
                       -e "s|^Group=.*|Group=$new_group|" \
                       -e "s|^WorkingDirectory=.*|WorkingDirectory=$target_path|" \
                       -e "s|^Environment=HOME=.*|Environment=HOME=$new_home|" \
                       "$service_file"

                # Issue #3503: use the resolved service interpreter, and
                # preserve the isolated driver PYTHONPATH written at unit render.
                local upgrade_python="${OPENACE_SERVICE_PYTHON:-}"
                [ -n "$upgrade_python" ] || upgrade_python="$(command -v python3)"
                sed -i "s|^ExecStart=.*server.py|ExecStart=$upgrade_python $target_path/server.py|" "$service_file"
                local upgrade_pythonpath=""
                if [ "${OPENACE_PG_ISOLATED_OPT_IN:-0}" = "1" ]; then
                    upgrade_pythonpath="$target_path/.pgdriver"
                fi
                sed -i "s|^Environment=PYTHONPATH=.*|Environment=PYTHONPATH=$upgrade_pythonpath|" "$service_file"
                if ! grep -q '^Environment=PYTHONPATH=' "$service_file"; then
                    sed -i "/^Environment=SECRET_KEY=/a Environment=PYTHONPATH=$upgrade_pythonpath" "$service_file"
                fi

                # Sync NoNewPrivileges setting based on WORKSPACE_MULTI_USER_MODE (read from config.json)
                if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
                    sed -i 's/NoNewPrivileges=true/NoNewPrivileges=false/' "$service_file"
                else
                    sed -i 's/NoNewPrivileges=false/NoNewPrivileges=true/' "$service_file"
                fi

                # Update or add WORKSPACE_BASE_DIR (Issue #1217)
                if grep -q "^Environment=WORKSPACE_BASE_DIR=" "$service_file" 2>/dev/null; then
                    sed -i "s|^Environment=WORKSPACE_BASE_DIR=.*|Environment=WORKSPACE_BASE_DIR=$WORKSPACE_BASE_DIR|" "$service_file"
                else
                    sed -i "/^Environment=SECRET_KEY=/a Environment=WORKSPACE_BASE_DIR=$WORKSPACE_BASE_DIR" "$service_file"
                fi

                print_success "Service configuration updated (SECRET_KEY preserved)"
            fi

            # A previous package install may have used the non-systemd fallback
            # and left a server.py process outside this unit's cgroup.  A plain
            # systemctl restart cannot stop that process, so it would retain the
            # web port and make the upgraded unit restart forever (#2624).
            if ! stop_legacy_package_server "$target_path" "$DEPLOY_USER"; then
                print_error "Unable to stop the legacy Open ACE server safely"
                return 1
            fi

            print_info "Restarting open-ace service..."
            systemctl daemon-reload
            if ! systemctl restart open-ace.service; then
                print_error "Failed to restart open-ace.service"
                return 1
            fi
            if wait_for_openace_service "$SERVICE_PORT" 15; then
                print_success "Service restarted successfully"
            else
                print_error "open-ace.service did not become ready on port ${SERVICE_PORT:-19888}"
                print_info "Check: systemctl status open-ace && journalctl -u open-ace -n 100"
                return 1
            fi
            INSTALL_SERVICE="yes"
        fi
    fi

    # Every local autonomous workflow uses the credentialless agent account,
    # even in default single-user mode. Resolve the real service identity and
    # install only the narrow isolated-launch rule unconditionally.
    local autonomous_run_user="$DEPLOY_USER"
    local autonomous_install_dir="$target_path"
    local autonomous_service_file=""
    # Check if systemd unit exists (not is-enabled, which fails for disabled services)
    if command -v systemctl &>/dev/null && systemctl cat open-ace.service &>/dev/null 2>&1; then
        autonomous_service_file=$(systemctl show open-ace.service -p FragmentPath 2>/dev/null | cut -d= -f2)
        [ -n "$autonomous_service_file" ] && [ -f "$autonomous_service_file" ] || autonomous_service_file="/etc/systemd/system/open-ace.service"
        local detected_service_user
        detected_service_user=$(grep "^User=" "$autonomous_service_file" 2>/dev/null | cut -d= -f2)
        [ -z "$detected_service_user" ] || autonomous_run_user="$detected_service_user"
        local detected_service_path
        detected_service_path=$(grep "^WorkingDirectory=" "$autonomous_service_file" 2>/dev/null | cut -d= -f2)
        [ -z "$detected_service_path" ] || autonomous_install_dir="$detected_service_path"
    fi
    if ! configure_autonomous_agent_sudoers "$autonomous_run_user" "$autonomous_install_dir"; then
        print_warning "Credentialless autonomous agent launcher setup failed; local autonomous workflows will fail closed"
    fi
    # The service must be allowed to invoke the single root-owned launcher.
    if [ -n "$autonomous_service_file" ] && [ -f "$autonomous_service_file" ]; then
        if grep -q '^NoNewPrivileges=' "$autonomous_service_file"; then
            sed -i 's/NoNewPrivileges=.*/NoNewPrivileges=false/' "$autonomous_service_file"
        else
            sed -i '/^\[Service\]/a NoNewPrivileges=false' "$autonomous_service_file"
        fi
        systemctl daemon-reload
        # Issue #2616: Use restart instead of try-restart to ensure inactive services are started
        systemctl restart open-ace.service || \
            print_warning "Restart open-ace manually to activate autonomous agent isolation"
    fi

    # Re-render + restart the scheduler so it picks up redeployed code (#2293).
    # Without this the scheduler keeps running pre-upgrade scheduler_worker.py.
    configure_scheduler_service || print_warning "Scheduler service upgrade failed; restart openace-scheduler manually"

    # Configure sudoers for multi-user workspace mode
    # sudoers run_user should match the systemd service's actual running user
    if [ "$WORKSPACE_MULTI_USER_MODE" = "true" ]; then
        # Stop existing qwen-code-webui systemd service first
        stop_webui_systemd_service

        # Issue #3393: provision <base>/shared (root:openace-shared 3770) —
        # runs on fresh installs AND upgrades (idempotent convergence), before
        # the service starts serving shared-project creations.
        provision_shared_namespace

        # Determine the correct sudoers user and install_dir
        # If user declined service switch, sudoers should configure for the systemd service's actual User=
        local sudoers_run_user="$DEPLOY_USER"
        local sudoers_install_dir="$target_path"

        # Check if systemd unit exists (not is-enabled, which fails for disabled services)
        if command -v systemctl &>/dev/null && systemctl cat open-ace.service &>/dev/null 2>&1; then
            local svc_file=$(systemctl show open-ace.service -p FragmentPath 2>/dev/null | cut -d= -f2)
            if [ -z "$svc_file" ] || [ ! -f "$svc_file" ]; then
                svc_file="/etc/systemd/system/open-ace.service"
            fi
            local service_user=$(grep "^User=" "$svc_file" 2>/dev/null | cut -d= -f2)
            if [ -z "$service_user" ]; then
                service_user="root"
            fi

            # If user declined service switch, sudoers must match systemd service user
            if [ "$UPGRADE_SWITCH_SERVICE" != "yes" ] && [ -n "$service_user" ] && [ "$service_user" != "$DEPLOY_USER" ]; then
                print_warning "Configuring sudoers for service user '$service_user' (not upgrade user '$DEPLOY_USER')"
                print_info "This ensures sudoers matches the systemd service configuration"
                sudoers_run_user="$service_user"
                local service_path=$(grep "^WorkingDirectory=" "$svc_file" 2>/dev/null | cut -d= -f2)
                if [ -n "$service_path" ]; then
                    sudoers_install_dir="$service_path"
                fi
            fi
        fi

        # Install the run-as wrapper BEFORE configure_sudoers (Issue #1395):
        # the sudoers rule keys off `[ -x /usr/local/bin/openace-run-as ]`.
        install_run_as_wrapper "$sudoers_install_dir"

        # Install the fetch wrapper BEFORE configure_sudoers (Issue #3145):
        # the sudoers rule keys off `[ -x /usr/local/bin/openace-fetch-wrapper ]`.
        install_fetch_wrapper "$sudoers_install_dir"

        # Install the write-as wrapper BEFORE configure_sudoers (Issue #1916):
        # the sudoers rule keys off `[ -x /usr/local/bin/openace-write-as ]`.
        install_write_as_wrapper "$sudoers_install_dir"

        # Install the webui-launch wrapper BEFORE configure_sudoers (Issue #2305):
        # the sudoers rule keys off `[ -x /usr/local/bin/openace-webui-launch ]`.
        install_webui_launch_wrapper "$sudoers_install_dir"

        # Issue #3431: confined-launch wrapper + policy, also BEFORE
        # configure_sudoers (its rule keys off -x on the wrapper).
        install_webui_confine_wrapper "$sudoers_install_dir"

        # Issue #3446: workspace.isolation.level is the floor. Without the
        # launch wrapper an os_user deployment refuses every workspace launch
        # (launch_path_degraded) rather than serving on the shared account.
        if [ ! -x /usr/local/bin/openace-webui-launch ]; then
            print_warning "openace-webui-launch wrapper not installed: per-user workspaces will be REFUSED until it is (re-run this installer as root)."
        fi

        # Install security wrappers BEFORE configure_sudoers (Issue #2349):
        # These wrappers provide secure alternatives to chown, useradd, cat, mkdir, and rm
        install_chown_wrapper "$sudoers_install_dir"
        install_useradd_wrapper "$sudoers_install_dir"
        install_cat_wrapper "$sudoers_install_dir"
        install_mkdir_wrapper "$sudoers_install_dir"
        install_rm_wrapper "$sudoers_install_dir"
        if ! install_git_gh_wrappers "$sudoers_install_dir"; then
            print_error "Failed to install git/gh wrappers; refusing to write wrapper-only sudoers"
            return 1
        fi

        configure_sudoers "$sudoers_run_user" "$sudoers_install_dir"
        if [ $? -ne 0 ]; then
            print_warning "Sudoers configuration failed, multi-user mode may not work properly"
            print_info "Please manually configure /etc/sudoers.d/open-ace-webui"
        fi

        # Configure ACL for workspace users' transcript directories (Issue #2733)
        # This grants the service account read access to .qwen/projects directories
        # so the fetch script can import session messages into PostgreSQL.
        # Get list of workspace users from config (users with system_account set)
        local workspace_user_list=""
        if [ -f "$config_dir/config.json" ]; then
            workspace_user_list=$(python3 -c "
import json
import sys
try:
    with open('$config_dir/config.json') as f:
        config = json.load(f)
    users = config.get('workspace', {}).get('users', [])
    accounts = [u.get('system_account') for u in users if u.get('system_account')]
    print(' '.join(accounts))
except Exception as e:
    print('', file=sys.stderr)
    sys.exit(0)
" 2>/dev/null || true)
        fi

        if [ -n "$workspace_user_list" ]; then
            configure_transcript_acl "$sudoers_run_user" "$workspace_user_list"
            if [ $? -ne 0 ]; then
                print_warning "ACL configuration failed for some users"
                print_info "The fetch script may not be able to import session messages"
                print_info "Manual ACL configuration: setfacl -R -m u:${sudoers_run_user}:r-X /home/<USER>/.qwen/projects"
            fi
        else
            print_info "No workspace users configured, skipping ACL setup"
        fi
    fi

    print_header "Local Installation Complete!"
    print_info "Installation path: $target_path"
    print_info "Config directory: $config_dir"
    echo ""

    # Auto-start the web server after installation
    if [ "$INSTALL_SERVICE" = "yes" ] && command -v systemctl &>/dev/null; then
        echo "Service management:"
        echo "  systemctl status open-ace"
        echo "  systemctl start open-ace"
        echo "  systemctl stop open-ace"
        echo "  systemctl restart open-ace"
        echo ""
        echo "View logs:"
        echo "  journalctl -u open-ace -f"
        echo ""

        # Service should already be running from install_systemd_service
        if systemctl is-active --quiet open-ace.service 2>/dev/null; then
            print_success "Web server is running on port ${SERVICE_PORT:-19888}"
        else
            print_warning "Service not running. Start with: systemctl start open-ace"
        fi
    else
        # No systemd service installed - start manually as the correct user
        # Safety check: ensure DEPLOY_USER is set
        if [ -z "$DEPLOY_USER" ]; then
            print_error "DEPLOY_USER is not set. Cannot start server."
            print_info "Please run the installer again or set DEPLOY_USER manually."
            echo ""
            return 1
        fi

        print_info "Starting web server as user '$DEPLOY_USER'..."

        local port="${SERVICE_PORT:-19888}"
        local host="${SERVICE_HOST:-0.0.0.0}"
        local pid_file="$target_path/logs/server.pid"

        # Check if port is already in use (use -tln instead of -tlnp to avoid root requirement)
        if ss -tln 2>/dev/null | grep -q ":$port "; then
            print_warning "Port $port is already in use"
            # Try to stop existing server using PID file or pkill
            if [ -f "$pid_file" ]; then
                local old_pid=$(cat "$pid_file" 2>/dev/null)
                if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
                    print_info "Stopping existing server (PID: $old_pid)..."
                    kill "$old_pid" 2>/dev/null || true
                    sleep 2
                    # Check if port is now free
                    if ! ss -tln 2>/dev/null | grep -q ":$port "; then
                        print_success "Existing server stopped"
                    else
                        print_warning "Port still in use, trying targeted stop..."
                        stop_nohup_server "$port" "$DEPLOY_USER" "$target_path" || true
                    fi
                else
                    # PID file exists but process not running, try targeted stop
                    print_info "Stopping existing server processes..."
                    stop_nohup_server "$port" "$DEPLOY_USER" "$target_path" || true
                fi
            else
                # No PID file, try targeted stop
                print_info "Stopping existing server processes..."
                stop_nohup_server "$port" "$DEPLOY_USER" "$target_path" || true
            fi

            # Final check if port is now free
            if ss -tln 2>/dev/null | grep -q ":$port "; then
                print_error "Port $port is still in use after stopping attempts"
                print_info "Please manually stop the process using this port"
                print_info "Commands to try:"
                echo "  ss -tlnp | grep ':$port'  # Find the process"
                echo "  pkill -f 'python3.*server.py'  # Stop all server.py instances"
                echo ""
                return 1
            fi
        fi

        # Ensure logs directory exists
        mkdir -p "$target_path/logs" 2>/dev/null || true
        chown "$DEPLOY_USER:$(id -gn "$DEPLOY_USER")" "$target_path/logs" 2>/dev/null || true

        # Use nohup to run in background and save PID
        print_info "Starting web server on $host:$port as user '$DEPLOY_USER'..."
        if ! su - "$DEPLOY_USER" -c "cd '$target_path' && { AI_TOKEN_WEB_PORT=$port AI_TOKEN_WEB_HOST=$host nohup python3 server.py > '$target_path/logs/server.log' 2>&1 & echo \$! > '$pid_file'; }"; then
            print_error "Failed to start server as user '$DEPLOY_USER'"
            print_info "Check if user exists: id $DEPLOY_USER"
            echo ""
            return 1
        fi

        # Wait for server to start with timeout (more reliable than fixed sleep)
        local wait_time=0
        local max_wait=10
        while [ $wait_time -lt $max_wait ]; do
            if ss -tln 2>/dev/null | grep -q ":$port "; then
                break
            fi
            sleep 1
            wait_time=$((wait_time + 1))
        done

        # Check if server is listening
        if ss -tln 2>/dev/null | grep -q ":$port "; then
            print_success "Web server is running on port $port"
            echo ""
            echo "Access the web interface:"
            echo "  http://localhost:$port"
            if [ -n "$host" ] && [ "$host" != "127.0.0.1" ] && [ "$host" != "localhost" ]; then
                local server_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
                [ -n "$server_ip" ] && echo "  http://$server_ip:$port"
            fi
            echo ""
            echo "Stop the server:"
            if [ -f "$pid_file" ]; then
                echo "  kill \$(cat $pid_file)  # Stop this instance"
            fi
            echo "  pkill -f 'python3.*server.py'  # Stop all instances"
            echo "  pkill -u $DEPLOY_USER -f 'python3.*server.py'  # Stop only user instances"
            echo ""
            echo "View logs:"
            echo "  tail -f $target_path/logs/server.log"
        else
            print_warning "Server may have failed to start after ${wait_time}s. Check logs:"
            print_info "  tail -f $target_path/logs/server.log"
        fi
    fi
    echo ""
}

# ============================================================================
# Remote Deployment
# ============================================================================

install_deploy() {
    print_header "Deploying to Remote Machine"

    # Validate source directory first
    validate_source_dir

    local remote="$DEPLOY_USER@$DEPLOY_HOST"
    local target_path="$DEPLOY_PATH"

    # Check Python version on remote system (Open ACE requires Python >= 3.10)
    check_python_version_remote "$remote" || exit 1

    # Test SSH connection
    print_info "Testing SSH connection..."
    if ! ssh -o ConnectTimeout=5 -o BatchMode=yes "$remote" "echo 'Connection OK'" 2>/dev/null; then
        print_warning "SSH connection requires password or key setup"
        ssh -o ConnectTimeout=10 "$remote" "echo 'Connection OK'" || {
            print_error "Cannot connect to $remote"
            exit 1
        }
    fi
    print_success "SSH connection OK"
    resolve_service_python_remote "$remote" || exit 1

    # If upgrade was already confirmed in interactive_config, skip re-checking
    if [ "$DO_UPGRADE" = "yes" ]; then
        maybe_install_qwen_stack_remote "$remote"
        do_upgrade_remote "$remote" "$target_path"
    elif ssh "$remote" "[ -d '$target_path' ] && [ -f '$target_path/server.py' ]"; then
        print_warning "Existing installation found at: $target_path"
        prompt_yesno "Upgrade existing installation?" "y" upgrade

        if [ "$upgrade" = "yes" ]; then
            maybe_install_qwen_stack_remote "$remote"
            do_upgrade_remote "$remote" "$target_path"
        else
            print_info "Installation cancelled."
            exit 0
        fi
    elif ssh "$remote" "[ -d '$target_path' ]"; then
        # Directory exists but no valid installation
        print_warning "Directory exists at: $target_path but no valid installation found"
        print_info "Will perform fresh installation (existing directory contents will be preserved/merged)"
        maybe_install_qwen_stack_remote "$remote"
        do_fresh_install_remote "$remote" "$target_path"
    else
        maybe_install_qwen_stack_remote "$remote"
        do_fresh_install_remote "$remote" "$target_path"
    fi

    # Install systemd service if requested
    if [ "$INSTALL_SERVICE" = "yes" ]; then
        print_header "Installing Systemd Service on Remote"
        install_systemd_service_remote "$remote" "$target_path" "$DEPLOY_USER" "$SERVICE_PORT" "$SERVICE_HOST"
    fi

    # Fresh and upgrade paths converge here, after the unit exists when one
    # was requested, so the helper can bind sudoers to its actual User= and
    # update NoNewPrivileges before the final restart.
    configure_autonomous_agent_remote "$remote" "$target_path" || exit 1
    if [ "$INSTALL_SERVICE" = "yes" ]; then
        ssh "$remote" "sudo systemctl restart open-ace.service"
    fi

    print_header "Remote Deployment Complete!"
    print_info "Remote host: $DEPLOY_HOST"
    print_info "Installation path: $target_path"
    echo ""
    if [ "$INSTALL_SERVICE" = "yes" ]; then
        echo "Service management on remote:"
        echo "  ssh $remote 'sudo systemctl status open-ace'"
        echo "  ssh $remote 'sudo systemctl start open-ace'"
        echo "  ssh $remote 'sudo systemctl stop open-ace'"
        echo "  ssh $remote 'sudo systemctl restart open-ace'"
        echo ""
        echo "View logs on remote:"
        echo "  ssh $remote 'sudo journalctl -u open-ace -f'"
    else
        # No systemd service installed - start manually on remote as the correct user
        print_info "Starting web server on remote host..."

        # Check if port is already in use on remote (use -tln to avoid root requirement)
        local port="${SERVICE_PORT:-19888}"
        local host="${SERVICE_HOST:-0.0.0.0}"

        if ssh "$remote" "ss -tln 2>/dev/null | grep -q ':$port '" 2>/dev/null; then
            print_warning "Port $port is already in use on remote"
            print_info "Stop existing process on remote or change port in config"
            echo ""
            echo "To manually start the web server on remote:"
            echo "  ssh $remote 'cd $target_path && python3 server.py'"
        else
            # Ensure logs directory exists on remote
            ssh "$remote" "mkdir -p '$target_path/logs' && chown '$DEPLOY_USER:\$(id -gn $DEPLOY_USER)' '$target_path/logs'" 2>/dev/null || true

            # Start the server in background as the correct user
            print_info "Starting web server on $host:$port as user '$DEPLOY_USER' on remote..."
            local pid_file="$target_path/logs/server.pid"
            if ! ssh "$remote" "su - '$DEPLOY_USER' -c \"cd '$target_path' && { AI_TOKEN_WEB_PORT=$port AI_TOKEN_WEB_HOST=$host nohup python3 server.py > '$target_path/logs/server.log' 2>&1 & echo \\\$! > '$pid_file'; }\""; then
                print_error "Failed to start server on remote as user '$DEPLOY_USER'"
                print_info "Check if user exists on remote: ssh $remote 'id $DEPLOY_USER'"
                echo ""
                echo "To manually start the web server on remote:"
                echo "  ssh $remote 'cd $target_path && python3 server.py'"
            else
                # Wait for server to start with timeout
                local wait_time=0
                local max_wait=10
                while [ $wait_time -lt $max_wait ]; do
                    if ssh "$remote" "ss -tln 2>/dev/null | grep -q ':$port '" 2>/dev/null; then
                        break
                    fi
                    sleep 1
                    wait_time=$((wait_time + 1))
                done

                # Check if server is listening
                if ssh "$remote" "ss -tln 2>/dev/null | grep -q ':$port '" 2>/dev/null; then
                    print_success "Web server is running on remote port $port"
                    echo ""
                    echo "Access the web interface:"
                    echo "  http://$DEPLOY_HOST:$port"
                    echo ""
                    echo "Stop the server on remote:"
                    echo "  ssh $remote 'kill \$(cat $pid_file)'"
                    echo "  ssh $remote 'pkill -f \"python3.*server.py\"'"
                    echo ""
                    echo "View logs on remote:"
                    echo "  ssh $remote 'tail -f $target_path/logs/server.log'"
                else
                    print_warning "Server may have failed to start on remote after ${wait_time}s"
                    print_info "Check logs: ssh $remote 'tail -f $target_path/logs/server.log'"
                fi
            fi
        fi
    fi
    echo ""
}

# ============================================================================
# Installation Functions
# ============================================================================

# Run the minimum-revision checker without swallowing its output. Exit code 1
# means a genuine schema incompatibility; any other non-zero code means the
# checker itself failed (missing driver, bad config, connection error, ...).
# The command runs in a subshell at workdir so the caller's cwd is unchanged.
run_min_revision_check() {
    local workdir="$1"
    shift
    local rc=0

    if ( cd "$workdir" && "$@" ); then
        rc=0
    else
        rc=$?
    fi

    if [ "$rc" -eq 0 ]; then
        return 0
    fi
    if [ "$rc" -eq 1 ]; then
        print_error "Database schema is incompatible with the minimum supported starting point (baseline_2026_06_23)."
        print_info "Restore a known-healthy backup already on the baseline lineage, then re-run the upgrade."
    else
        print_error "Database revision check failed to execute (exit $rc)."
        print_info "Check the service account Python interpreter and its dependencies, then re-run the check."
    fi
    return "$rc"
}

# Issue #3516: package installs under os_user must map the default admin to a
# dedicated REGULAR host account (UID >= 1000). The service account created by
# `useradd -r` is reserved and is rejected by the isolation gate. This helper
# never uses `-r`, never changes an existing account's UID, and is skipped by
# explicit opt-out or when isolation is not os_user.
provision_os_user_admin() {
    local config_dir="$1"
    ADMIN_SYSTEM_ACCOUNT=""

    if [ "$IS_PACKAGE_INSTALL" != "1" ]; then
        return 0
    fi
    case "${OPENACE_ADMIN_OS_USER_PROVISION:-on}" in
        off | 0 | false | no)
            print_info "Admin os_user account provisioning disabled by OPENACE_ADMIN_OS_USER_PROVISION; preflight will report the required mapping."
            return 0
            ;;
    esac

    # Reads the effective isolation level. Fresh installs default to os_user
    # (WORKSPACE_MULTI_USER_MODE=true); upgrades honour an existing config.
    local level="os_user"
    if [ -n "$config_dir" ] && [ -f "$config_dir/config.json" ]; then
        local detected=""
        if detected=$("$OPENACE_SERVICE_PYTHON" -c 'import json,sys; w=json.load(open(sys.argv[1])).get("workspace") or {}; i=w.get("isolation") or {}; print(i.get("level","") if isinstance(i,dict) else i)' "$config_dir/config.json" 2>/dev/null); then
            [ -n "$detected" ] && level="$detected"
        fi
    fi
    if [ "$level" != "os_user" ]; then
        return 0
    fi

    local account="${OPENACE_ADMIN_SYSTEM_ACCOUNT:-openace-admin}"
    if ! printf '%s' "$account" | grep -Eq '^[a-z_][a-z0-9_-]*$'; then
        print_error "Invalid OPENACE_ADMIN_SYSTEM_ACCOUNT name: $account"
        return 1
    fi
    if [ "$account" = "root" ] || [ "$account" = "openace" ]; then
        print_error "Admin workspace account must be a dedicated regular account, not '$account'."
        return 1
    fi

    mkdir -p "$config_dir"
    local lock_path="$config_dir/.openace-admin-os-user.lock"
    local lock_dir="${lock_path}.d"
    local lock_fd=0
    if command -v flock >/dev/null 2>&1; then
        exec 9>"$lock_path"
        flock 9
        lock_fd=9
    else
        local waited=0
        until mkdir "$lock_dir" 2>/dev/null; do
            waited=$((waited + 1))
            [ "$waited" -ge 50 ] && break
            sleep 0.2
        done
    fi

    local uid=""
    uid="$(id -u "$account" 2>/dev/null || true)"
    local rc=0
    if [ -z "$uid" ]; then
        if command -v useradd >/dev/null 2>&1; then
            useradd -m -s /bin/bash "$account" || rc=$?
        elif command -v adduser >/dev/null 2>&1; then
            adduser --disabled-password --gecos "Open ACE Workspace Admin" --shell /bin/bash "$account" || rc=$?
        else
            print_error "Cannot create admin workspace account: useradd/adduser not found."
            rc=1
        fi
        if [ "$rc" -ne 0 ]; then
            print_error "Failed to create admin workspace account '$account'. Create it manually (UID >= 1000, /bin/bash) or set OPENACE_ADMIN_SYSTEM_ACCOUNT."
        else
            print_success "Created admin workspace account '$account' (UID: $(id -u "$account"))"
        fi
    fi

    if [ "$rc" -eq 0 ]; then
        uid="$(id -u "$account" 2>/dev/null || true)"
        if [ -z "$uid" ] || [ "$uid" -lt 1000 ]; then
            print_error "Admin workspace account '$account' has reserved UID '$uid'. It must be a regular account (UID >= 1000)."
            rc=1
        else
            ADMIN_SYSTEM_ACCOUNT="$account"
        fi
    fi

    if [ "$lock_fd" -eq 9 ]; then
        flock -u 9 2>/dev/null || true
        exec 9>&-
    else
        rmdir "$lock_dir" 2>/dev/null || true
    fi
    return "$rc"
}

# Install-time read-only check: fail the install if os_user mappings are still
# invalid after init_db, instead of leaving a broken workspace behind.
run_os_user_mapping_preflight() {
    local target_path="$1"
    local config_dir="$2"
    if [ ! -f "$target_path/scripts/preflight_os_user_mapping.py" ]; then
        return 0
    fi
    local rc=0
    if [ -n "$config_dir" ]; then
        ( cd "$target_path" && "$OPENACE_SERVICE_PYTHON" scripts/preflight_os_user_mapping.py --config "$config_dir/config.json" ) || rc=$?
    else
        ( cd "$target_path" && "$OPENACE_SERVICE_PYTHON" scripts/preflight_os_user_mapping.py ) || rc=$?
    fi
    if [ "$rc" -ne 0 ]; then
        print_error "os_user workspace mapping preflight failed. Map each user to a regular host account (UID >= 1000) before starting the service."
        return 1
    fi
    return 0
}

do_fresh_install() {
    local target_path="$1"
    local config_dir="$2"
    local install_user="$3"

    print_info "Performing fresh installation..."

    # Check if source and target are the same directory
    local source_abs="$(cd "$SOURCE_DIR" 2>/dev/null && pwd)"
    local target_abs="$(cd "$target_path" 2>/dev/null && pwd 2>/dev/null || echo "$target_path")"

    if [ "$source_abs" = "$target_abs" ]; then
        print_warning "Source and target directories are the same: $target_path"
        print_info "Skipping file copy (running from installation directory)"
    else
        # Create directories
        mkdir -p "$target_path"
        mkdir -p "$target_path/logs"

        # Copy files
        print_info "Copying files..."
        cp -r "$SOURCE_DIR"/* "$target_path/"

        # Set permissions
        chmod +x "$target_path/scripts/"*.py 2>/dev/null || true
        chmod +x "$target_path/scripts/"*.sh 2>/dev/null || true
    fi

    # Ensure logs directory exists
    mkdir -p "$target_path/logs"
    mkdir -p "$config_dir"

    # Create default config if not exists
    if [ ! -f "$config_dir/config.json" ]; then
        if [ -f "$target_path/config/config.json.sample" ]; then
            cp "$target_path/config/config.json.sample" "$config_dir/config.json"
            print_info "Created config file: $config_dir/config.json"
            # Update database configuration based on whether PostgreSQL is configured
            if [ -n "$DB_PASSWORD" ] && [ "$DB_INSTALL_METHOD" != "" ]; then
                # PostgreSQL is configured
                update_config_database "$config_dir/config.json"
            else
                # No PostgreSQL configured, use SQLite as default
                update_config_database_sqlite "$config_dir/config.json" "$config_dir/ace.db"
            fi
            # Update workspace configuration with webui path
            # First ensure symlinks are created (if running as root)
            if [ "$EUID" -eq 0 ]; then
                create_webui_symlinks
            fi
            # Configure webui_path for config.json
            # Issue #2151: Leave webui_path empty for auto-detection.
            # The _find_webui_executable method in webui_manager.py will find
            # the executable from common paths (/usr/bin/qwen-code-webui, etc.)
            # sudoers configuration still uses the actual path for permission rules.
            update_config_workspace "$config_dir/config.json" ""

            # Generate and set secret_key for Flask session and API key encryption
            local secret_key="${SECRET_KEY:-$(openssl rand -hex 32)}"
            update_config_secret_key "$config_dir/config.json" "$secret_key"

            # Update server_url for OAuth callbacks
            # Get server IP address
            local server_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
            if [ -z "$server_ip" ]; then
                server_ip=$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo "localhost")
            fi
            # Get web_port from config or use default
            local web_port=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('server', {}).get('web_port', 19888))" 2>/dev/null || echo "19888")
            update_config_server_url "$config_dir/config.json" "http://${server_ip}:${web_port}"
        fi
    fi

    # Fix ownership if running as root and a different user is specified
    if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
        print_info "Setting ownership to $install_user..."
        chown -R "$install_user:$(id -gn "$install_user")" "$target_path"
        if [ -d "$config_dir" ]; then
            chown -R "$install_user:$(id -gn "$install_user")" "$config_dir"
        fi
    fi

    # Issue #3503: prepare the driver for the exact service interpreter.
    ensure_psycopg2 "$OPENACE_SERVICE_PYTHON" "$config_dir" "$install_user" "$target_path/vendor"

    # Check build dependencies before installing Python packages (gevent, bcrypt need gcc)
    check_build_dependencies

    # Install Python dependencies
    print_info "Installing Python dependencies..."

    if [ -f "$target_path/requirements.txt" ]; then
        # Check if pip is available
        if ! command -v pip3 &>/dev/null && ! command -v pip &>/dev/null; then
            print_error "pip is not installed."
            print_info "Please run the following command as root to install pip:"
            if command -v dnf &>/dev/null; then
                print_info "  dnf install python3-pip"
            elif command -v yum &>/dev/null; then
                print_info "  yum install python3-pip"
            elif command -v apt-get &>/dev/null; then
                print_info "  apt-get install python3-pip"
            else
                print_info "  (install python3-pip using your package manager)"
            fi
            print_info "Then run this script again."
            exit 1
        fi

        # Create temp requirements excluding:
        # - psycopg2-binary: use system package instead (avoids segfault, see Issue #38)
        # - psycogreen: only has source dist, installed separately after build tools
        TEMP_REQ=$(mktemp)
        if [ "${PG_USE_SYSTEM_PACKAGE:-0}" = "1" ]; then
            grep -v -e "psycopg2-binary" -e "psycogreen" "$target_path/requirements.txt" > "$TEMP_REQ" || true
        else
            grep -v -e "psycogreen" "$target_path/requirements.txt" > "$TEMP_REQ" || true
        fi
        chmod 644 "$TEMP_REQ"  # Make readable for non-root users

        # Install dependencies (prefer vendor directory for offline install, fallback to network)
        local _pip_cmd=""
        if command -v pip3 &>/dev/null; then _pip_cmd="$OPENACE_SERVICE_PYTHON -m pip"; elif [ -n "$OPENACE_SERVICE_PYTHON" ]; then _pip_cmd="$OPENACE_SERVICE_PYTHON -m pip"; fi
        local offline_install_failed=false

        if [ -d "$target_path/vendor" ] && [ "$(ls -A "$target_path/vendor" 2>/dev/null)" ]; then
            print_info "Installing from vendor directory (offline mode)..."
            # VERSION-CHECK-BEGIN: Check version compatibility before offline install
            local current_minor=$(python3 -c "import sys; print(sys.version_info.minor)" 2>/dev/null)
            local supported_versions=$(ls "$target_path/vendor"/*.whl 2>/dev/null | grep -o "cp3[0-9][0-9]*" | sort -u | sed "s/cp3/3./" | tr "\n" " ")
            if [ -n "$supported_versions" ] && ! echo " $supported_versions " | grep -q " 3\.$current_minor "; then
                print_warning "当前 Python 版本 3.$current_minor 可能不在离线包支持范围内"
                print_info "离线包支持的版本: $supported_versions"
                print_info "安装时将从 PyPI 在线下载缺失的依赖包"
            fi
            # VERSION-CHECK-END
            # Pre-install setuptools + wheel for building source distributions
            if ls "$target_path/vendor"/setuptools*.whl 1>/dev/null 2>&1 || ls "$target_path/vendor"/wheel*.whl 1>/dev/null 2>&1; then
                print_info "Installing build tools (setuptools, wheel)..."
                if [ -n "$_pip_cmd" ]; then
                    # Install setuptools first (needed for setup.py based packages)
                    run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-index --find-links="$target_path/vendor" setuptools 2>/dev/null || true
                    # Install wheel separately (needed for bdist_wheel command)
                    if ls "$target_path/vendor"/wheel*.whl 1>/dev/null 2>&1; then
                        run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-index --find-links="$target_path/vendor" wheel 2>/dev/null || true
                    fi
                fi
            fi
            # Try offline installation from vendor directory
            if [ -n "$_pip_cmd" ]; then
                if run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-index --find-links="$target_path/vendor" -r "$TEMP_REQ" 2>&1; then
                    print_success "Dependencies installed from vendor"
                else
                    offline_install_failed=true
                    print_warning "Vendor directory installation failed (wheels may be incompatible with Python $(python3 --version 2>&1 | awk '{print $2}'))"
                    print_info "Falling back to online installation..."
                fi
            fi
            # Install psycogreen separately (source dist, needs build tools) - only if offline succeeded
            if [ "$offline_install_failed" = false ] && [ "$DB_INSTALL_METHOD" != "sqlite" ]; then
                print_info "Installing psycogreen..."
                if [ -n "$_pip_cmd" ]; then
                    run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-build-isolation --no-index --find-links="$target_path/vendor" psycogreen 2>/dev/null || \
                        print_warning "psycogreen install failed (non-critical, PostgreSQL connection pooling may not work optimally)"
                fi
            fi
        fi

        # Fallback to online installation if vendor install failed or vendor directory doesn't exist
        if [ "$offline_install_failed" = true ] || [ ! -d "$target_path/vendor" ] || [ ! "$(ls -A "$target_path/vendor" 2>/dev/null)" ]; then
            if [ -n "$_pip_cmd" ]; then
                print_info "Installing dependencies from network..."
                if run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location -r "$TEMP_REQ" 2>&1; then
                    print_success "Dependencies installed from network"
                else
                    print_error "Failed to install dependencies. Please check network connectivity and requirements.txt"
                fi
                # Install psycogreen from network
                if [ "$DB_INSTALL_METHOD" != "sqlite" ]; then
                    print_info "Installing psycogreen..."
                    run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-build-isolation psycogreen 2>/dev/null || \
                        print_warning "psycogreen install failed (non-critical)"
                fi
            else
                print_error "pip not found. Cannot install dependencies."
            fi
        fi
        rm -f "$TEMP_REQ"
    fi

    # Initialize database schema (Issue #1095: detect existing schema)
    print_info "Initializing database schema..."

    # Determine database type
    local db_type="postgresql"
    if [ -f "$config_dir/config.json" ]; then
        db_type=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('database', {}).get('type', 'postgresql'))")
    fi

    local schema_file=""
    if [ "$db_type" = "postgresql" ]; then
        schema_file="$target_path/schema/schema-postgres.sql"
        check_psql_client
    else
        schema_file="$target_path/schema/schema-sqlite.sql"
    fi

    # PostgreSQL: Check for existing schema before execution (Issue #1095)
    if [ "$db_type" = "postgresql" ]; then
        local db_url=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('database', {}).get('url', ''))")
        if [ -n "$db_url" ]; then
            cd "$target_path"

            # Check if Open ACE schema already exists
            local schema_exists="no"
            if check_app_schema_exists "$db_url"; then
                schema_exists="yes"
            fi

            if [ "$schema_exists" = "yes" ]; then
                # Existing schema: verify minimum supported revision, then upgrade
                print_info "Existing Open ACE schema detected, verifying minimum supported revision..."
                if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
                    ( export OPENACE_SYSTEM_ACCOUNT="$install_user"; run_min_revision_check "$target_path" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" scripts/check_min_revision.py ) || exit 1
                else
                    run_min_revision_check "$target_path" "$OPENACE_SERVICE_PYTHON" scripts/check_min_revision.py || exit 1
                fi
                print_info "Running database migrations..."
                if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
                    if ( cd "$target_path" && OPENACE_SYSTEM_ACCOUNT="$install_user" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" -m alembic upgrade head ); then
                        print_success "Database upgraded to latest version"
                    else
                        print_error "Database migration failed. Installation aborted."
                        exit 1
                    fi
                    # Issue #2770: Verify physical schema after migration
                    print_info "Verifying database schema integrity..."
                    if ( cd "$target_path" && OPENACE_SYSTEM_ACCOUNT="$install_user" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" scripts/verify_schema_integrity.py ); then
                        print_success "Schema integrity verified"
                    else
                        print_error "Schema integrity check failed. Installation aborted."
                        exit 1
                    fi
                else
                    cd "$target_path"
                    if "$OPENACE_SERVICE_PYTHON" -m alembic upgrade head; then
                        print_success "Database upgraded to latest version"
                    else
                        print_error "Database migration failed. Installation aborted."
                        cd - > /dev/null
                        exit 1
                    fi
                    # Issue #2770: Verify physical schema after migration
                    print_info "Verifying database schema integrity..."
                    if "$OPENACE_SERVICE_PYTHON" scripts/verify_schema_integrity.py; then
                        print_success "Schema integrity verified"
                    else
                        print_error "Schema integrity check failed. Installation aborted."
                        cd - > /dev/null
                        exit 1
                    fi
                    cd - > /dev/null
                fi
            else
                # Fresh database: execute schema + stamp
                print_info "Executing full schema for fresh database..."
                local db_host=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.hostname or 'localhost')")
                local db_port=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.port or 5432)")
                local db_name=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print((u.path or '/').lstrip('/'))")
                local db_user=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.username or '')")
                local db_pass=$(python3 -c "from urllib.parse import urlparse; u=urlparse('$db_url'); print(u.password or '')")

                if [ -f "$schema_file" ]; then
                    if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
                        su - "$install_user" -c "cd '$target_path' && PGPASSWORD='$db_pass' psql -h '$db_host' -p '$db_port' -U '$db_user' -d '$db_name' -f '$schema_file'" && print_success "Database schema created" || print_warning "Failed to execute schema"
                    else
                        PGPASSWORD="$db_pass" psql -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" -f "$schema_file" && print_success "Database schema created" || print_warning "Failed to execute schema"
                    fi

                    # Mark alembic version as head
                    print_info "Marking database version..."
                    if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
                        ( cd "$target_path" && OPENACE_SYSTEM_ACCOUNT="$install_user" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" -m alembic stamp head ) && print_success "Database version marked" || print_warning "Failed to stamp version"
                    else
                        "$OPENACE_SERVICE_PYTHON" -m alembic stamp head && print_success "Database version marked" || print_warning "Failed to stamp version"
                    fi
                else
                    print_warning "Schema file not found: $schema_file"
                fi
            fi
            cd - > /dev/null
        else
            print_warning "Database URL not found in config, skipping schema execution"
        fi
    else
        # SQLite: always execute schema (no existing schema detection for SQLite)
        cd "$target_path"
        if [ -f "$schema_file" ]; then
            print_info "Executing SQLite schema..."
            "$OPENACE_SERVICE_PYTHON" -c "import sqlite3; c=sqlite3.connect('$config_dir/ace.db'); c.executescript(open('$schema_file').read())" && print_success "SQLite schema created" || print_warning "Failed to execute SQLite schema"
            print_info "Marking database version..."
            "$OPENACE_SERVICE_PYTHON" -m alembic stamp head && print_success "Database version marked" || print_warning "Failed to stamp version"
        else
            print_warning "Schema file not found: $schema_file"
        fi
        cd - > /dev/null
    fi

    # Issue #3516: supply a dedicated regular account for the default admin
    # before init_db writes the mapping (whole flag is installer-local).
    if ! provision_os_user_admin "$config_dir"; then
        exit 1
    fi

    # Create default admin user
    print_info "Creating default admin user..."
    if [ -f "$target_path/scripts/init_db.py" ]; then
        # Run init_db.py as the install user to ensure it can access installed packages.
        # OPENACE_SYSTEM_ACCOUNT stays the service account; the dedicated
        # workspace account is passed separately and only replaces reserved
        # mappings (Issue #3516).
        # Issue #3516: export the mapping variables in a subshell so both
        # runuser and su branches of run_py_as_service_user inherit them.
        export OPENACE_SYSTEM_ACCOUNT="$install_user"
        export OPENACE_ADMIN_MAPPING_REPLACE_RESERVED=1
        [ -n "$ADMIN_SYSTEM_ACCOUNT" ] && export OPENACE_ADMIN_SYSTEM_ACCOUNT="$ADMIN_SYSTEM_ACCOUNT"
        if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
            # Running as root, but need to run as install_user to access their pip packages
            cd "$target_path"
            if ( cd "$target_path" && run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" scripts/init_db.py ); then
                print_success "Default admin user created (system_account=${ADMIN_SYSTEM_ACCOUNT:-$install_user})"
            else
                print_warning "Failed to create default admin user. You may need to run scripts/init_db.py manually."
            fi
            cd - > /dev/null
        else
            # Running as the target user already
            cd "$target_path"
            if "$OPENACE_SERVICE_PYTHON" scripts/init_db.py; then
                print_success "Default admin user created (system_account=${ADMIN_SYSTEM_ACCOUNT:-$install_user})"
            else
                print_warning "Failed to create default admin user. You may need to run scripts/init_db.py manually."
            fi
            cd - > /dev/null
        fi
        run_os_user_mapping_preflight "$target_path" "$config_dir" || exit 1
    else
        print_warning "init_db.py not found, skipping default user creation"
    fi

    # Build frontend (Issue #3277)
    build_frontend "$target_path" "$install_user"

    print_success "Fresh installation completed"
}

do_upgrade() {
    local target_path="$1"
    local config_dir="$2"
    local install_user="$3"
    local backup_dir="/tmp/open-ace-backup-$(date +%Y%m%d%H%M%S)"

    print_info "Upgrading existing installation..."

    # Check if source and target are the same directory
    local source_abs="$(cd "$SOURCE_DIR" 2>/dev/null && pwd)"
    local target_abs="$(cd "$target_path" 2>/dev/null && pwd 2>/dev/null || echo "$target_path")"

    if [ "$source_abs" = "$target_abs" ]; then
        print_warning "Source and target directories are the same: $target_path"
        print_info "Skipping file copy (running from installation directory)"
    else
        # Backup data files
        mkdir -p "$backup_dir"

        # Backup config directory
        if [ -d "$config_dir" ]; then
            print_info "Backing up config directory..."
            cp -r "$config_dir" "$backup_dir/"

            # Migrate database file from openace.db to ace.db (Issue #2109)
            if [ -f "$config_dir/openace.db" ] && [ ! -f "$config_dir/ace.db" ]; then
                print_info "Migrating database file from openace.db to ace.db..."
                mv "$config_dir/openace.db" "$config_dir/ace.db"
                print_success "Database file migrated successfully"

                # Update config.json if database type is sqlite
                local db_type=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('database', {}).get('type', 'postgresql'))" 2>/dev/null || echo "postgresql")
                if [ "$db_type" != "postgresql" ]; then
                    update_config_database_sqlite "$config_dir/config.json" "$config_dir/ace.db"
                fi
            elif [ -f "$config_dir/openace.db" ] && [ -f "$config_dir/ace.db" ]; then
                print_warning "Both openace.db and ace.db exist. Keeping ace.db, please manually remove openace.db if not needed."
            fi
        fi

        # Backup database in target path (if any)
        if [ -f "$target_path/usage.db" ]; then
            print_info "Backing up database..."
            cp "$target_path/usage.db" "$backup_dir/"
        fi

        # Validate the new frontend and snapshot the deployment's current
        # release before any target files are removed (Issues #1943, #2875).
        # A package build may contain its build machine's previous release;
        # reconcile_install replaces that with the deployment's previous
        # release after the new package has been copied.
        local frontend_retention_helper="$SOURCE_DIR/scripts/frontend_asset_retention.py"
        local source_frontend_dist="$SOURCE_DIR/static/js/dist"
        local preserve_frontend=false
        local reconcile_frontend=false
        local retain_previous_frontend=false
        local frontend_snapshot_dir=""
        if [ -d "$source_frontend_dist" ]; then
            reconcile_frontend=true
            print_info "Validating frontend release metadata before upgrade..."
            python3 "$frontend_retention_helper" validate-source \
                --dist "$source_frontend_dist"

            if [ -d "$target_path/static/js/dist" ]; then
                frontend_snapshot_dir=$(mktemp -d /tmp/open-ace-frontend-assets.XXXXXX)
                chmod 700 "$frontend_snapshot_dir"
                print_info "Snapshotting the currently deployed frontend release..."
                python3 "$frontend_retention_helper" snapshot \
                    --dist "$target_path/static/js/dist" \
                    --output "$frontend_snapshot_dir"
                retain_previous_frontend=true
            fi
        elif [ -d "$target_path/static/js/dist" ]; then
            # static/js/dist is not tracked in git, so upgrading from a source
            # checkout without build artifacts must preserve the complete dist.
            print_info "Backing up frontend build artifacts (static/js/dist)..."
            mkdir -p "$backup_dir/static/js"
            cp -r "$target_path/static/js/dist" "$backup_dir/static/js/"
            preserve_frontend=true
        fi

        # Update files (preserve logs, data, and config)
        print_info "Updating files..."
        # Remove old files except logs, data, and config directory
        local config_basename=$(basename "$config_dir")

        # Check if SOURCE_DIR is inside target_path to prevent accidental deletion
        # Use normalized paths (source_abs/target_abs) for consistency
        local source_exclude=""
        if [[ "$source_abs" == "$target_abs"/* ]]; then
            local source_rel="${source_abs#$target_abs/}"
            local source_top=$(echo "$source_rel" | cut -d'/' -f1)
            source_exclude="$source_top"
            print_warning "Source directory is inside target path: $source_abs"
            print_info "Preserving '$source_top' directory during cleanup"
        fi

        # List directories that will be deleted and ask for confirmation
        local delete_list
        if [ -n "$source_exclude" ]; then
            delete_list=$(find "$target_path" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name "$config_basename" ! -name "$source_exclude" 2>/dev/null)
        else
            delete_list=$(find "$target_path" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name "$config_basename" 2>/dev/null)
        fi
        if [ -n "$delete_list" ]; then
            echo ""
            echo -e "${YELLOW}The following items will be deleted:${NC}"
            echo "$delete_list" | while read -r item; do
                echo "  - $(basename "$item")"
            done
            echo ""
            local skip_delete="no"
            prompt_yesno "Confirm deletion of the above items?" "y" confirm_delete
            if [ "$confirm_delete" != "yes" ]; then
                print_warning "Skipping directory cleanup, only overwriting files"
                skip_delete="yes"
            fi
            if [ "$skip_delete" = "no" ]; then
                if [ -n "$source_exclude" ]; then
                    find "$target_path" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name "$config_basename" ! -name "$source_exclude" -exec rm -rf {} +
                else
                    find "$target_path" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name "$config_basename" -exec rm -rf {} +
                fi
            fi
        else
            # No files to delete (shouldn't normally happen during upgrade)
            if [ -n "$source_exclude" ]; then
                find "$target_path" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name "$config_basename" ! -name "$source_exclude" -exec rm -rf {} +
            else
                find "$target_path" -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name "$config_basename" -exec rm -rf {} +
            fi
        fi
        # Copy new files
        cp -r "$SOURCE_DIR"/* "$target_path/"

        # Set permissions
        chmod +x "$target_path/scripts/"*.py 2>/dev/null || true
        chmod +x "$target_path/scripts/"*.sh 2>/dev/null || true

        # Restore frontend build artifacts if source didn't have them (Issue #1943)
        if [ "$preserve_frontend" = true ]; then
            print_info "Restoring frontend build artifacts (source directory lacks static/js/dist)..."
            mkdir -p "$target_path/static/js"
            cp -r "$backup_dir/static/js/dist" "$target_path/static/js/"
            print_warning "Preserved existing frontend build artifacts"
            print_warning "To rebuild frontend with latest code, run:"
            print_warning "  cd $target_path/frontend && npm install && npm run build"
        elif [ "$reconcile_frontend" = true ]; then
            print_info "Finalizing frontend release retention..."
            if [ "$retain_previous_frontend" = true ]; then
                python3 "$target_path/scripts/frontend_asset_retention.py" reconcile \
                    --target-dist "$target_path/static/js/dist" \
                    --snapshot "$frontend_snapshot_dir"
                case "$frontend_snapshot_dir" in
                    /tmp/open-ace-frontend-assets.*)
                        rm -rf -- "$frontend_snapshot_dir"
                        ;;
                    *)
                        print_error "Refusing to remove unexpected frontend snapshot path"
                        exit 1
                        ;;
                esac
            else
                python3 "$target_path/scripts/frontend_asset_retention.py" reconcile \
                    --target-dist "$target_path/static/js/dist"
            fi
        fi
    fi

    # Fix ownership if running as root and a different user is specified
    if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
        print_info "Setting ownership to $install_user..."
        chown -R "$install_user:$(id -gn "$install_user")" "$target_path"
        if [ -d "$config_dir" ]; then
            chown -R "$install_user:$(id -gn "$install_user")" "$config_dir"
        fi
    fi

    # Ensure config.json exists (upgrade may have lost it)
    if [ ! -f "$config_dir/config.json" ]; then
        print_warning "Config file not found: $config_dir/config.json"
        # Try to restore from backup
        if [ -d "$backup_dir" ] && [ -f "$backup_dir/.open-ace/config.json" ]; then
            print_info "Restoring config file from backup..."
            mkdir -p "$config_dir"
            cp "$backup_dir/.open-ace/config.json" "$config_dir/config.json"
        elif [ -f "$target_path/config/config.json.sample" ]; then
            print_info "Creating config file from sample..."
            mkdir -p "$config_dir"
            cp "$target_path/config/config.json.sample" "$config_dir/config.json"
            # Try to get database password from existing database URL in backup or environment
            if [ -n "$DB_TYPE" ] && [ -n "$DB_HOST" ] && [ -n "$DB_PASSWORD" ]; then
                update_config_database "$config_dir/config.json"
            elif [ -f "$backup_dir/.open-ace/config.json" ]; then
                # Extract password from backup config and use it
                local backup_db_url=$(python3 -c "import json; c=json.load(open('$backup_dir/.open-ace/config.json')); print(c.get('database', {}).get('url', ''))" 2>/dev/null)
                if [ -n "$backup_db_url" ]; then
                    # Update config with backup's database URL
                    python3 -c "
import json
with open('$config_dir/config.json', 'r') as f:
    config = json.load(f)
config['database'] = {'type': 'postgresql', 'url': '$backup_db_url'}
with open('$config_dir/config.json', 'w') as f:
    json.dump(config, f, indent=2)
"
                    print_info "Restored database URL from backup"
                fi
            fi
            # Update server_url for OAuth callbacks
            local server_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
            if [ -z "$server_ip" ]; then
                server_ip=$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo "localhost")
            fi
            local web_port=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('server', {}).get('web_port', 19888))" 2>/dev/null || echo "19888")
            update_config_server_url "$config_dir/config.json" "http://${server_ip}:${web_port}"
        else
            print_warning "Cannot create config file. Manual setup required."
        fi
        # Fix ownership
        if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ] && [ -f "$config_dir/config.json" ]; then
            chown "$install_user:$(id -gn "$install_user")" "$config_dir/config.json"
        fi
    fi

    # Update workspace configuration (only for fresh install, not upgrade)
    if [ "$DO_UPGRADE" != "yes" ] && [ -f "$config_dir/config.json" ]; then
        # First ensure symlinks are created (if running as root)
        if [ "$EUID" -eq 0 ]; then
            create_webui_symlinks
        fi
        # Configure webui_path for config.json
        # Issue #2151: Leave webui_path empty for auto-detection.
        # The _find_webui_executable method in webui_manager.py will find
        # the executable from common paths (/usr/bin/qwen-code-webui, etc.)
        update_config_workspace "$config_dir/config.json" ""

        # Check and set secret_key if missing (upgrade from older version)
        local current_secret=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('secret_key', ''))" 2>/dev/null)
        if [ -z "$current_secret" ] || [ "$current_secret" = "<SECRET_KEY>" ]; then
            print_warning "Adding missing secret_key to config.json..."
            local secret_key="${SECRET_KEY:-$(openssl rand -hex 32)}"
            update_config_secret_key "$config_dir/config.json" "$secret_key"
        fi
    fi

    # Check and update server_url if it's still localhost (for OAuth callbacks)
    # This check runs for both fresh install and upgrade scenarios
    if [ -f "$config_dir/config.json" ]; then
        local current_server_url=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('server', {}).get('server_url', ''))" 2>/dev/null)
        if [ -n "$current_server_url" ] && echo "$current_server_url" | grep -q "localhost"; then
            print_info "Updating server_url from localhost to server IP..."
            local server_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
            if [ -z "$server_ip" ]; then
                server_ip=$(hostname -f 2>/dev/null || hostname 2>/dev/null || echo "localhost")
            fi
            local web_port=$(python3 -c "import json; c=json.load(open('$config_dir/config.json')); print(c.get('server', {}).get('web_port', 19888))" 2>/dev/null || echo "19888")
            update_config_server_url "$config_dir/config.json" "http://${server_ip}:${web_port}"
        fi
    fi

    # Check build dependencies before installing Python packages (gevent, bcrypt need gcc)
    check_build_dependencies

    # Install Python dependencies
    print_info "Installing Python dependencies..."

    # Issue #3503: prepare the driver for the exact service interpreter.
    ensure_psycopg2 "$OPENACE_SERVICE_PYTHON" "$config_dir" "$install_user" "$target_path/vendor"

    if [ -f "$target_path/requirements.txt" ]; then
        # Check if pip is available
        if ! command -v pip3 &>/dev/null && ! command -v pip &>/dev/null; then
            print_error "pip is not installed."
            print_info "Please run the following command as root to install pip:"
            if command -v dnf &>/dev/null; then
                print_info "  dnf install python3-pip"
            elif command -v yum &>/dev/null; then
                print_info "  yum install python3-pip"
            elif command -v apt-get &>/dev/null; then
                print_info "  apt-get install python3-pip"
            else
                print_info "  (install python3-pip using your package manager)"
            fi
            print_info "Then run this script again."
            exit 1
        fi

        # Install dependencies (prefer vendor directory for offline install)
        # Exclude psycopg2-binary (use system package instead) and psycogreen (source dist, handled separately)
        TEMP_REQ=$(mktemp)
        if [ "${PG_USE_SYSTEM_PACKAGE:-0}" = "1" ]; then
            grep -v -e "psycopg2-binary" -e "psycogreen" "$target_path/requirements.txt" > "$TEMP_REQ" || true
        else
            grep -v -e "psycogreen" "$target_path/requirements.txt" > "$TEMP_REQ" || true
        fi
        chmod 644 "$TEMP_REQ"  # Make readable for non-root users

        local _pip_cmd=""
        if command -v pip3 &>/dev/null; then _pip_cmd="$OPENACE_SERVICE_PYTHON -m pip"; elif [ -n "$OPENACE_SERVICE_PYTHON" ]; then _pip_cmd="$OPENACE_SERVICE_PYTHON -m pip"; fi
        local offline_install_failed=false

        if [ -d "$target_path/vendor" ] && [ "$(ls -A "$target_path/vendor" 2>/dev/null)" ]; then
            print_info "Installing from vendor directory (offline mode)..."
            # VERSION-CHECK-BEGIN: Check version compatibility before offline install
            local current_minor=$(python3 -c "import sys; print(sys.version_info.minor)" 2>/dev/null)
            local supported_versions=$(ls "$target_path/vendor"/*.whl 2>/dev/null | grep -o "cp3[0-9][0-9]*" | sort -u | sed "s/cp3/3./" | tr "\n" " ")
            if [ -n "$supported_versions" ] && ! echo " $supported_versions " | grep -q " 3\.$current_minor "; then
                print_warning "当前 Python 版本 3.$current_minor 可能不在离线包支持范围内"
                print_info "离线包支持的版本: $supported_versions"
                print_info "安装时将从 PyPI 在线下载缺失的依赖包"
            fi
            # VERSION-CHECK-END
            # Pre-install setuptools + wheel for building source distributions
            if ls "$target_path/vendor"/setuptools*.whl 1>/dev/null 2>&1 || ls "$target_path/vendor"/wheel*.whl 1>/dev/null 2>&1; then
                print_info "Installing build tools (setuptools, wheel)..."
                if [ -n "$_pip_cmd" ]; then
                    # Install setuptools first (needed for setup.py based packages)
                    run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-index --find-links="$target_path/vendor" setuptools 2>/dev/null || true
                    # Install wheel separately (needed for bdist_wheel command)
                    if ls "$target_path/vendor"/wheel*.whl 1>/dev/null 2>&1; then
                        run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-index --find-links="$target_path/vendor" wheel 2>/dev/null || true
                    fi
                fi
            fi
            # Try offline installation from vendor directory
            if [ -n "$_pip_cmd" ]; then
                if run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-index --find-links="$target_path/vendor" -r "$TEMP_REQ" 2>&1; then
                    print_success "Dependencies installed from vendor"
                else
                    offline_install_failed=true
                    print_warning "Vendor directory installation failed (wheels may be incompatible with Python $(python3 --version 2>&1 | awk '{print $2}'))"
                    print_info "Falling back to online installation..."
                fi
            fi
            # Install psycogreen separately (source dist, needs build tools) - only if offline succeeded
            if [ "$offline_install_failed" = false ]; then
                print_info "Installing psycogreen..."
                if [ -n "$_pip_cmd" ]; then
                    run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-build-isolation --no-index --find-links="$target_path/vendor" psycogreen 2>/dev/null || \
                        print_warning "psycogreen install failed (non-critical)"
                fi
            fi
        fi

        # Fallback to online installation if vendor install failed or vendor directory doesn't exist
        if [ "$offline_install_failed" = true ] || [ ! -d "$target_path/vendor" ] || [ ! "$(ls -A "$target_path/vendor" 2>/dev/null)" ]; then
            if [ -n "$_pip_cmd" ]; then
                print_info "Installing dependencies from network..."
                if run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location -r "$TEMP_REQ" 2>&1; then
                    print_success "Dependencies installed from network"
                else
                    print_error "Failed to install dependencies. Please check network connectivity and requirements.txt"
                fi
                # Install psycogreen from network
                print_info "Installing psycogreen..."
                run_pip_as_user "$install_user" $_pip_cmd install --user --no-warn-script-location --no-build-isolation psycogreen 2>/dev/null || \
                    print_warning "psycogreen install failed (non-critical)"
            else
                print_error "pip not found. Cannot install dependencies."
            fi
        fi
        rm -f "$TEMP_REQ"
    fi

    # Run database migrations FIRST (init_db.py depends on tables created by migrations)
    print_info "Running database migrations..."
    if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
        ( export OPENACE_SYSTEM_ACCOUNT="$install_user"; run_min_revision_check "$target_path" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" scripts/check_min_revision.py ) || exit 1
    else
        run_min_revision_check "$target_path" "$OPENACE_SERVICE_PYTHON" scripts/check_min_revision.py || exit 1
    fi
    if [ -f "$target_path/alembic.ini" ] && [ -d "$target_path/migrations" ]; then
        if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
            if ( cd "$target_path" && OPENACE_SYSTEM_ACCOUNT="$install_user" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" -m alembic upgrade head ); then
                print_success "Database migrations applied"
            else
                print_error "Database migration failed. Service will not be restarted."
                print_info "Manual recovery: fix migration issues and re-run upgrade."
                exit 1
            fi
            # Issue #2770: Verify physical schema after migration
            print_info "Verifying database schema integrity..."
            if ( cd "$target_path" && OPENACE_SYSTEM_ACCOUNT="$install_user" run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" scripts/verify_schema_integrity.py ); then
                print_success "Schema integrity verified"
            else
                print_error "Schema integrity check failed. Service will not be restarted."
                print_info "Manual recovery: run '"$OPENACE_SERVICE_PYTHON" scripts/verify_schema_integrity.py' to diagnose."
                exit 1
            fi
        else
            cd "$target_path"
            if "$OPENACE_SERVICE_PYTHON" -m alembic upgrade head; then
                print_success "Database migrations applied"
            else
                print_error "Database migration failed. Service will not be restarted."
                print_info "Manual recovery: fix migration issues and re-run upgrade."
                cd - > /dev/null
                exit 1
            fi
            # Issue #2770: Verify physical schema after migration
            print_info "Verifying database schema integrity..."
            if "$OPENACE_SERVICE_PYTHON" scripts/verify_schema_integrity.py; then
                print_success "Schema integrity verified"
            else
                print_error "Schema integrity check failed. Service will not be restarted."
                print_info "Manual recovery: run '"$OPENACE_SERVICE_PYTHON" scripts/verify_schema_integrity.py' to diagnose."
                cd - > /dev/null
                exit 1
            fi
            cd - > /dev/null
        fi
    else
        print_warning "Alembic not found, skipping database migrations"
    fi

    # Issue #3516: supply a dedicated regular account before init_db so an
    # existing reserved service-account mapping can be safely replaced.
    if ! provision_os_user_admin "$config_dir"; then
        exit 1
    fi

    # Create default admin user AFTER migrations (init_db.py queries tables created by migrations)
    print_info "Ensuring default admin user exists..."
    if [ -f "$target_path/scripts/init_db.py" ]; then
        # Run init_db.py as the install user to ensure it can access installed packages.
        # OPENACE_SYSTEM_ACCOUNT stays the service account; the dedicated
        # workspace account is passed separately and only replaces reserved
        # mappings (Issue #3516).
        # Issue #3516: export the mapping variables in a subshell so both
        # runuser and su branches of run_py_as_service_user inherit them.
        export OPENACE_SYSTEM_ACCOUNT="$install_user"
        export OPENACE_ADMIN_MAPPING_REPLACE_RESERVED=1
        [ -n "$ADMIN_SYSTEM_ACCOUNT" ] && export OPENACE_ADMIN_SYSTEM_ACCOUNT="$ADMIN_SYSTEM_ACCOUNT"
        if [ "$EUID" -eq 0 ] && [ -n "$install_user" ] && [ "$install_user" != "root" ]; then
            # Running as root, but need to run as install_user to access their pip packages
            cd "$target_path"
            if ( cd "$target_path" && run_py_as_service_user "$install_user" "$OPENACE_SERVICE_PYTHON" scripts/init_db.py ); then
                print_success "Default admin user ready (system_account=${ADMIN_SYSTEM_ACCOUNT:-$install_user})"
            else
                print_warning "Failed to create default admin user. You may need to run scripts/init_db.py manually."
            fi
            cd - > /dev/null
        else
            # Running as the target user already
            cd "$target_path"
            if "$OPENACE_SERVICE_PYTHON" scripts/init_db.py; then
                print_success "Default admin user ready (system_account=${ADMIN_SYSTEM_ACCOUNT:-$install_user})"
            else
                print_warning "Failed to create default admin user. You may need to run scripts/init_db.py manually."
            fi
            cd - > /dev/null
        fi
        run_os_user_mapping_preflight "$target_path" "$config_dir" || exit 1
    else
        print_warning "init_db.py not found, skipping default user creation"
    fi

    print_success "Upgrade completed"
    print_info "Backup saved to: $backup_dir"
}

# Remote DB scripts must run as the service account: --user-installed modules
# (alembic, psycogreen, ...) live in that account's site-packages, not in the
# SSH login user's.  All three helpers pass the interpreter positionally and
# reuse the same run_as_svc / service-HOME resolution.
init_db_schema_remote() {
    local remote="$1" target="$2" user="$3" py="$4"
    ssh "$remote" bash -s -- "$target" "$user" "$py" <<'REMOTE_DB_SCHEMA'
set -e
target="$1"; user="$2"; PY="$3"

sq() { printf "'"; printf '%s' "$1" | sed "s/'/'\\''/g"; printf "'"; }
run_as_svc() {
    if [ "$(id -u)" -eq 0 ] && [ -n "$user" ] && [ "$user" != root ] && id "$user" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$user" -- "$@"
        else
            cmd=""
            for a in "$@"; do cmd="$cmd $(sq "$a")"; done
            su -s /bin/sh "$user" -c "$cmd"
        fi
    else
        "$@"
    fi
}

run_min_revision_check() {
    local rc=0
    if "$@"; then
        rc=0
    else
        rc=$?
    fi
    if [ "$rc" -eq 0 ]; then return 0; fi
    if [ "$rc" -eq 1 ]; then
        echo 'ERROR: database schema is incompatible with the minimum supported starting point (baseline_2026_06_23).'
        echo '       Restore a known-healthy backup already on the baseline lineage, then re-run the upgrade.'
    else
        echo "ERROR: database revision check failed to execute (exit $rc)."
        echo '       Inspect the check output above; verify the service account Python interpreter and dependencies.'
    fi
    return "$rc"
}

svc_home="$(getent passwd "$user" 2>/dev/null | cut -d: -f6)"
if [ -z "$svc_home" ]; then
    svc_home="$(run_as_svc "$PY" -c 'import os; print(os.path.expanduser("~"))' 2>/dev/null)"
fi
cfg="${svc_home:-$target}/.open-ace/config.json"
[ -f "$cfg" ] || cfg="$target/.open-ace/config.json"

cd "$target"
db_type=postgresql
if [ -f "$cfg" ]; then
    db_type="$(run_as_svc "$PY" -c 'import json,sys; c=json.load(open(sys.argv[1])); print(c.get("database",{}).get("type","postgresql"))' "$cfg" 2>/dev/null || echo postgresql)"
fi

if [ "$db_type" = postgresql ]; then
    schema_file='schema/schema-postgres.sql'
    db_url="$(run_as_svc "$PY" -c 'import json,sys; c=json.load(open(sys.argv[1])); print(c.get("database",{}).get("url",""))' "$cfg" 2>/dev/null)"
    if [ -n "$db_url" ] && [ -f "$schema_file" ]; then
        # Emit NUL-separated fields and read them with `read -r -d ''`.
        # No eval: passwords containing quotes, backslashes, spaces or newlines
        # are preserved byte-for-byte (shell quoting alone cannot do newlines).
        db_parts=()
        while IFS= read -r -d '' db_part; do db_parts+=("$db_part"); done < <(run_as_svc "$PY" -c '
from urllib.parse import urlparse, unquote
import sys
u = urlparse(sys.argv[1])
for value in (
    u.hostname or "localhost",
    str(u.port or 5432),
    (u.path or "/").lstrip("/"),
    unquote(u.username or ""),
    unquote(u.password or ""),
):
    sys.stdout.buffer.write(value.encode("utf-8") + b"\0")
' "$db_url")
        if [ "${#db_parts[@]}" -ne 5 ]; then
            echo 'ERROR: Could not parse database URL'
            exit 1
        fi
        db_host="${db_parts[0]}"
        db_port="${db_parts[1]}"
        db_name="${db_parts[2]}"
        db_user="${db_parts[3]}"
        db_pass="${db_parts[4]}"
        if [ -z "$db_name" ]; then
            echo 'ERROR: Could not parse database name from URL'
            exit 1
        fi
        schema_exists="$(PGPASSWORD="$db_pass" psql -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" -tAc "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('users', 'agent_sessions', 'session_messages')" 2>/dev/null || echo 0)"
        if [ "$schema_exists" = 3 ]; then
            echo 'Existing Open ACE schema detected (3 sentinel tables found)'
            if ! run_min_revision_check run_as_svc "$PY" scripts/check_min_revision.py; then exit 1; fi
            echo 'Running database migrations...'
            if run_as_svc "$PY" -m alembic upgrade head; then
                echo 'Database migrations applied'
                echo 'Verifying database schema integrity...'
                if run_as_svc "$PY" scripts/verify_schema_integrity.py; then
                    echo 'Schema integrity verified'
                else
                    echo 'ERROR: Schema integrity check failed.'
                    exit 1
                fi
            else
                echo 'ERROR: alembic upgrade failed'
                exit 1
            fi
        else
            echo 'Executing full schema for fresh database...'
            if PGPASSWORD="$db_pass" psql -h "$db_host" -p "$db_port" -U "$db_user" -d "$db_name" -f "$schema_file"; then
                echo 'Database schema created'
                if ! run_as_svc "$PY" -m alembic stamp head; then
                    echo 'ERROR: Failed to stamp version'
                    exit 1
                fi
            else
                echo 'ERROR: Failed to execute PostgreSQL schema.'
                exit 1
            fi
        fi
    else
        echo 'ERROR: Database URL not found or schema file missing'
        exit 1
    fi
elif [ -f 'schema/schema-sqlite.sql' ]; then
    db_path="${svc_home:-$target}/.open-ace/ace.db"
    if run_as_svc "$PY" -c '
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.executescript(open("schema/schema-sqlite.sql").read())
' "$db_path"; then
        echo 'SQLite schema created'
        if ! run_as_svc "$PY" -m alembic stamp head; then
            echo 'Warning: Failed to stamp SQLite version'
        fi
    else
        echo 'ERROR: Failed to execute SQLite schema.'
        exit 1
    fi
fi
REMOTE_DB_SCHEMA
}

run_db_migrations_remote() {
    local remote="$1" target="$2" user="$3" py="$4"
    ssh "$remote" bash -s -- "$target" "$user" "$py" <<'REMOTE_DB_MIGRATE'
set -e
target="$1"; user="$2"; PY="$3"

sq() { printf "'"; printf '%s' "$1" | sed "s/'/'\\''/g"; printf "'"; }
run_as_svc() {
    if [ "$(id -u)" -eq 0 ] && [ -n "$user" ] && [ "$user" != root ] && id "$user" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$user" -- "$@"
        else
            cmd=""
            for a in "$@"; do cmd="$cmd $(sq "$a")"; done
            su -s /bin/sh "$user" -c "$cmd"
        fi
    else
        "$@"
    fi
}

run_min_revision_check() {
    local rc=0
    if "$@"; then
        rc=0
    else
        rc=$?
    fi
    if [ "$rc" -eq 0 ]; then return 0; fi
    if [ "$rc" -eq 1 ]; then
        echo 'ERROR: database schema is incompatible with the minimum supported starting point (baseline_2026_06_23).'
        echo '       Restore a known-healthy backup already on the baseline lineage, then re-run the upgrade.'
    else
        echo "ERROR: database revision check failed to execute (exit $rc)."
        echo '       Inspect the check output above; verify the service account Python interpreter and dependencies.'
    fi
    return "$rc"
}

cd "$target"
if ! run_min_revision_check run_as_svc "$PY" scripts/check_min_revision.py; then exit 1; fi
if [ -f 'alembic.ini' ] && [ -d 'migrations' ]; then
    if run_as_svc "$PY" -m alembic upgrade head; then
        echo 'Database migrations applied'
        echo 'Verifying database schema integrity...'
        if run_as_svc "$PY" scripts/verify_schema_integrity.py; then
            echo 'Schema integrity verified'
        else
            echo 'ERROR: Schema integrity check failed. Service will not be restarted.'
            echo 'Manual recovery: fix the reported schema problem, then re-run the upgrade.'
            exit 1
        fi
    else
        echo 'ERROR: Database migration failed. Service will not be restarted.'
        exit 1
    fi
else
    echo 'Warning: Alembic not found, skipping database migrations'
fi
REMOTE_DB_MIGRATE
}

create_admin_user_remote() {
    local remote="$1" target="$2" user="$3" py="$4" deploy_user="$5"
    # Issue #3516: extra args are explicit — ssh heredoc does not inherit the
    # local installer's env (OPENACE_INSTALL_METHOD is empty on the remote).
    local admin_account="${6:-}" provision="${7:-0}"
    ssh "$remote" bash -s -- "$target" "$user" "$py" "$deploy_user" "$admin_account" "$provision" <<'REMOTE_INIT_DB'
set -e
target="$1"; user="$2"; PY="$3"; deploy_user="$4"; admin_account="$5"; provision="$6"

sq() { printf "'"; printf '%s' "$1" | sed "s/'/'\\''/g"; printf "'"; }
run_as_svc() {
    if [ "$(id -u)" -eq 0 ] && [ -n "$user" ] && [ "$user" != root ] && id "$user" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$user" -- "$@"
        else
            cmd=""
            for a in "$@"; do cmd="$cmd $(sq "$a")"; done
            su -s /bin/sh "$user" -c "$cmd"
        fi
    else
        "$@"
    fi
}

# Provision a dedicated regular account on the remote host (Issue #3516).
# flock + in-lock re-check prevents concurrent installs from racing.
if [ "$provision" = "1" ] && [ -n "$admin_account" ]; then
    lock_dir="$HOME/.open-ace/.openace-admin-os-user.lock.d"
    mkdir -p "$HOME/.open-ace"
    waited=0
    until mkdir "$lock_dir" 2>/dev/null; do
        waited=$((waited + 1)); [ "$waited" -ge 50 ] && break; sleep 0.2
    done
    uid="$(id -u "$admin_account" 2>/dev/null || true)"
    if [ -z "$uid" ]; then
        if command -v useradd >/dev/null 2>&1; then
            useradd -m -s /bin/bash "$admin_account"
        elif command -v adduser >/dev/null 2>&1; then
            adduser --disabled-password --gecos "Open ACE Workspace Admin" --shell /bin/bash "$admin_account"
        else
            echo 'Error: cannot create admin workspace account (useradd/adduser missing)' >&2
            exit 1
        fi
        echo "Created admin workspace account '$admin_account' (UID: $(id -u "$admin_account"))"
    fi
    uid="$(id -u "$admin_account" 2>/dev/null || true)"
    rmdir "$lock_dir" 2>/dev/null || true
    if [ -z "$uid" ] || [ "$uid" -lt 1000 ]; then
        echo "Error: admin workspace account '$admin_account' has reserved UID '$uid'; need UID >= 1000" >&2
        exit 1
    fi
fi

cd "$target"
if [ -f 'scripts/init_db.py' ]; then
    # `env` keeps all account variables intact in every run_as_svc branch.
    admin_env="OPENACE_SYSTEM_ACCOUNT=$deploy_user OPENACE_ADMIN_MAPPING_REPLACE_RESERVED=1"
    if [ -n "$admin_account" ]; then
        admin_env="$admin_env OPENACE_ADMIN_SYSTEM_ACCOUNT=$admin_account"
    fi
    if run_as_svc env $admin_env "$PY" scripts/init_db.py; then
        echo "Default admin user ready (system_account=${admin_account:-$deploy_user})"
    else
        echo 'Warning: Failed to create default admin user. You may need to run scripts/init_db.py manually.'
    fi
    # Install-time read-only gate: fail instead of leaving a broken workspace.
    if [ -f 'scripts/preflight_os_user_mapping.py' ]; then
        if ! run_as_svc "$PY" scripts/preflight_os_user_mapping.py; then
            echo 'Error: os_user mapping preflight failed on remote host' >&2
            exit 1
        fi
    fi
else
    echo 'Warning: init_db.py not found, skipping default user creation'
fi
REMOTE_INIT_DB
}

# Issue #3516: compute the two explicit args for create_admin_user_remote().
# Remote heredoc cannot inherit local env, so the account and provision flag
# are passed as positional parameters.
remote_admin_provision_args() {
    REMOTE_ADMIN_ACCOUNT=""
    REMOTE_ADMIN_PROVISION=0
    if [ "$IS_PACKAGE_INSTALL" = "1" ]; then
        case "${OPENACE_ADMIN_OS_USER_PROVISION:-on}" in
            off | 0 | false | no) ;;
            *)
                REMOTE_ADMIN_ACCOUNT="${OPENACE_ADMIN_SYSTEM_ACCOUNT:-openace-admin}"
                REMOTE_ADMIN_PROVISION=1
                ;;
        esac
    fi
}

do_fresh_install_remote() {
    local remote="$1"
    local target_path="$2"

    print_info "Performing fresh remote installation..."

    # Create directories
    ssh "$remote" "mkdir -p '$target_path' '$target_path/logs'"

    # Copy files
    print_info "Copying files to remote..."
    scp -r "$SOURCE_DIR"/* "$remote:$target_path/"

    # Set permissions
    ssh "$remote" "chmod +x '$target_path/scripts/'*.py '$target_path/scripts/'*.sh 2>/dev/null || true"

    # Create config directory
    ssh "$remote" "mkdir -p '~/.open-ace'"
    # Issue #3446: a config.json left by an earlier install (e.g. another
    # target path) still carries the replaced keys.
    convert_workspace_isolation_config_remote "$remote" "$target_path"

    # Check build dependencies before installing Python packages (gevent, bcrypt need gcc)
    check_build_dependencies_remote "$remote" || exit 1
    # Check PostgreSQL client for schema execution
    check_psql_client_remote "$remote"
    remote_pg_ok=0
    if pg_driver_out="$(ensure_psycopg2_remote "$remote" "$target_path" "$DEPLOY_USER" 2>&1)"; then
        printf '%s\n' "$pg_driver_out"
        case "$pg_driver_out" in
            *OPENACE_PG_SYSTEM_OK=1*) remote_pg_ok=1 ;;
        esac
    else
        printf '%s\n' "$pg_driver_out" >&2
        print_error "Remote psycopg2 preparation failed."
        exit 1
    fi

    # Install Python dependencies for the exact remote service interpreter.
    install_python_deps_remote "$remote" "$target_path" "$DEPLOY_USER" "$remote_pg_ok" || {
        print_error "Failed to install dependencies on remote."
        exit 1
    }

    init_db_schema_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON" || {
        print_error "Failed to initialize database schema on remote."
        exit 1
    }

    # Note: For PostgreSQL with existing schema, alembic upgrade was already done above
    # Only need to handle SQLite here (SQLite schema already stamped above)

    remote_admin_provision_args
    create_admin_user_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON" "$REMOTE_ADMIN_ACCOUNT" "$REMOTE_ADMIN_PROVISION"

    print_success "Fresh remote installation completed"
}

do_upgrade_remote() {
    local remote="$1"
    local target_path="$2"

    print_info "Upgrading remote installation..."

    # Backup data files
    local backup_dir="/tmp/open-ace-backup-$(date +%Y%m%d%H%M%S)"
    ssh "$remote" "mkdir -p '$backup_dir'"

    # Backup config directory
    ssh "$remote" "if [ -d '~/.open-ace' ]; then cp -r ~/.open-ace '$backup_dir/'; fi"

    # Backup database
    ssh "$remote" "if [ -f '$target_path/usage.db' ]; then cp '$target_path/usage.db' '$backup_dir/'; fi"

    # Update files (preserve logs, data, and config)
    print_info "Updating remote files..."

    # Note: For remote upgrade, SOURCE_DIR is local and target_path is remote.
    # They are on different machines, so SOURCE_DIR cannot be inside target_path.
    # No need to check for SOURCE_DIR containment - just proceed with normal cleanup.

    # List directories that will be deleted and ask for confirmation
    local remote_delete_list
    remote_delete_list=$(ssh "$remote" "cd '$target_path' && find . -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name '.open-ace' 2>/dev/null")
    if [ -n "$remote_delete_list" ]; then
        echo ""
        echo -e "${YELLOW}The following items will be deleted on remote:${NC}"
        echo "$remote_delete_list" | while read -r item; do
            echo "  - $(basename "$item")"
        done
        echo ""
        local remote_skip_delete="no"
        prompt_yesno "Confirm deletion of the above remote items?" "y" confirm_remote_delete
        if [ "$confirm_remote_delete" != "yes" ]; then
            print_warning "Skipping remote directory cleanup, only overwriting files"
            remote_skip_delete="yes"
        fi
        if [ "$remote_skip_delete" = "no" ]; then
            ssh "$remote" "cd '$target_path' && find . -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name '.open-ace' -exec rm -rf {} +"
        fi
    else
        ssh "$remote" "cd '$target_path' && find . -mindepth 1 -maxdepth 1 ! -name 'logs' ! -name 'data' ! -name '.open-ace' -exec rm -rf {} +"
    fi
    scp -r "$SOURCE_DIR"/* "$remote:$target_path/"

    # Issue #3446: convert the remote config.json to workspace.isolation
    # before the upgraded server (which refuses the replaced keys) restarts.
    convert_workspace_isolation_config_remote "$remote" "$target_path"

    # Upgrade did not historically run the remote dependency probe. The
    # credentialless launcher requires these runtime tools as well as the
    # existing native Python build dependencies.
    check_build_dependencies_remote "$remote" || exit 1
    remote_pg_ok=0
    if pg_driver_out="$(ensure_psycopg2_remote "$remote" "$target_path" "$DEPLOY_USER" 2>&1)"; then
        printf '%s\n' "$pg_driver_out"
        case "$pg_driver_out" in
            *OPENACE_PG_SYSTEM_OK=1*) remote_pg_ok=1 ;;
        esac
    else
        printf '%s\n' "$pg_driver_out" >&2
        print_error "Remote psycopg2 preparation failed."
        exit 1
    fi

    # Set permissions
    ssh "$remote" "chmod +x '$target_path/scripts/'*.py '$target_path/scripts/'*.sh 2>/dev/null || true"

    # Sync remote-agent directory to ~/.open-ace-agent (for agent service)
    print_info "Syncing remote-agent files to ~/.open-ace-agent..."
    ssh "$remote" "mkdir -p ~/.open-ace-agent ~/.open-ace-agent/cli_adapters"
    scp -r "$SOURCE_DIR/remote-agent/*.py" "$remote:~/.open-ace-agent/"
    scp -r "$SOURCE_DIR/remote-agent/cli_adapters/*.py" "$remote:~/.open-ace-agent/cli_adapters/"
    ssh "$remote" "chmod +x ~/.open-ace-agent/*.py ~/.open-ace-agent/cli_adapters/*.py 2>/dev/null || true"
    ssh "$remote" "systemctl restart open-ace-agent 2>/dev/null || echo 'Note: open-ace-agent service not found or not installed'"

    # Install Python dependencies for the exact remote service interpreter.
    install_python_deps_remote "$remote" "$target_path" "$DEPLOY_USER" "$remote_pg_ok" || {
        print_error "Failed to install dependencies on remote."
        exit 1
    }

    run_db_migrations_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON" || {
        print_error "Failed to run database migrations on remote."
        exit 1
    }

    remote_admin_provision_args
    create_admin_user_remote "$remote" "$target_path" "$DEPLOY_USER" "$OPENACE_REMOTE_PYTHON" "$REMOTE_ADMIN_ACCOUNT" "$REMOTE_ADMIN_PROVISION"

    print_success "Remote upgrade completed"
    print_info "Backup saved to: $backup_dir on $DEPLOY_HOST"

    # Check if systemd service exists on remote and update SECRET_KEY if missing.
    # Issue #2290: use `systemctl cat` instead of `is-enabled` so the check
    # passes for disabled-but-active services (same root cause as #2283).
    # Use systemctl cat to check unit existence, not is-enabled (which fails for
    # disabled services, skipping the restart entirely — same issue as local upgrade).
    if ssh "$remote" "command -v systemctl &>/dev/null && systemctl cat open-ace.service &>/dev/null 2>&1"; then
        print_info "Checking systemd service on remote..."
        local service_file="/etc/systemd/system/open-ace.service"
        # Issue #3446: the app checks the isolation backend against the install
        # method at startup; set it before the restart below.
        if ! ssh "$remote" "grep -q '^Environment=OPENACE_INSTALL_METHOD=' $service_file 2>/dev/null"; then
            ssh "$remote" "sudo sed -i '/^Environment=HOME=/a Environment=OPENACE_INSTALL_METHOD=package' $service_file" && \
                print_info "Set OPENACE_INSTALL_METHOD=package on remote (Issue #3446)"
        fi
        local current_secret=$(ssh "$remote" "grep '^Environment=SECRET_KEY=' $service_file 2>/dev/null | cut -d'=' -f3")
        if [ -z "$current_secret" ]; then
            print_warning "Adding missing SECRET_KEY to systemd service on remote..."
            local secret_key="${SECRET_KEY:-$(openssl rand -hex 32)}"
            ssh "$remote" "sudo sed -i '/^Environment=HOME=/a Environment=SECRET_KEY=$secret_key' $service_file && sudo systemctl daemon-reload && sudo systemctl restart open-ace.service"
            print_info "Generated SECRET_KEY for Flask encryption"
        else
            print_info "Restarting systemd service on remote..."
            ssh "$remote" "sudo systemctl daemon-reload && sudo systemctl restart open-ace.service"
        fi

        # Check if systemd service is missing WORKSPACE_BASE_DIR (Issue #1217)
        local current_workspace_base=$(ssh "$remote" "grep '^Environment=WORKSPACE_BASE_DIR=' $service_file 2>/dev/null | cut -d'=' -f3")
        if [ -z "$current_workspace_base" ]; then
            print_warning "Adding missing WORKSPACE_BASE_DIR to systemd service on remote..."
            ssh "$remote" "sudo sed -i '/^Environment=SECRET_KEY=/a Environment=WORKSPACE_BASE_DIR=$WORKSPACE_BASE_DIR' $service_file && sudo systemctl daemon-reload && sudo systemctl restart open-ace.service"
            print_info "Set WORKSPACE_BASE_DIR=$WORKSPACE_BASE_DIR"
        fi
    fi
}

# ============================================================================
# Main
# ============================================================================

show_help() {
    echo "Open ACE - Installation Script"
    echo ""
    echo "Usage: $0 [OPTIONS]"
    echo ""
    echo "Options:"
    echo "  --config FILE   Use configuration file"
    echo "  --help, -h      Show this help message"
    echo ""
    echo "Configuration File Format (shell script):"
    echo ""
    echo "  # Local installation (install on this machine)"
    echo "  DEPLOY_USER=\${USER}"
    echo "  DEPLOY_PATH=\$HOME/open-ace"
    echo ""
    echo "  # Remote deployment (deploy via SSH)"
    echo "  DEPLOY_HOST=192.168.1.100"
    echo "  DEPLOY_USER=openclaw"
    echo "  DEPLOY_PATH=/home/openclaw/open-ace"
    echo ""
    echo "  # Systemd service configuration (optional)"
    echo "  INSTALL_SERVICE=yes              # Install as systemd service"
    echo "  SERVICE_PORT=19888               # Web server port"
    echo "  SERVICE_HOST=0.0.0.0             # Web server host"
    echo ""
    echo "  # Database configuration (optional - auto-detected if not specified)"
    echo "  DB_HOST=localhost                 # Database host"
    echo "  DB_PORT=5432                      # Database port"
    echo "  DB_NAME=openace                   # Database name"
    echo "  DB_USER=openace                   # Database user"
    echo "  DB_PASSWORD=yourpassword          # Database password (required for existing DB)"
    echo "  DB_INSTALL_METHOD=existing        # 'existing', 'binary', or 'docker'"
    echo ""
    echo "  # Multi-user workspace mode (optional)"
    echo "  WORKSPACE_MULTI_USER_MODE=true   # Enable multi-user mode"
    echo "  WORKSPACE_PORT_RANGE_START=3100  # Port pool start"
    echo "  WORKSPACE_PORT_RANGE_END=3200    # Port pool end"
    echo "  WORKSPACE_MAX_INSTANCES=30       # Max concurrent instances"
    echo "  WORKSPACE_IDLE_TIMEOUT=30        # Idle timeout (minutes)"
    echo "  WORKSPACE_BASE_DIR=/home         # Workspace base directory (default: /home)"
    echo ""
    echo "Database Configuration:"
    echo "  If DB_HOST and DB_PASSWORD are set, the installer will use existing database."
    echo "  If DB_INSTALL_METHOD is 'binary' or 'docker', will install new PostgreSQL."
    echo ""
    echo "Multi-User Workspace Mode:"
    echo "  Requires qwen-code-webui installed (pinned pair, Node >= 22):"
    echo "    npm install -g qwen-code-webui@0.3.0 @qwen-code/qwen-code@0.23.3"
    echo ""
    echo "  The installer will auto-configure sudoers for user switching."
    echo "  Each user needs a system account and ~/.qwen/ directory."
    echo ""
    echo "Examples:"
    echo "  $0                              # Interactive mode"
    echo "  $0 --config install.conf        # Use config file"
    echo ""
    echo "After installation with systemd service:"
    echo "  systemctl status open-ace   # Check service status"
    echo "  systemctl start open-ace    # Start service"
    echo "  systemctl stop open-ace     # Stop service"
    echo "  systemctl restart open-ace  # Restart service"
    echo "  journalctl -u open-ace -f   # View logs"
    echo ""
    exit 0
}

# Issue #3503: record CLI authorization flags in a private file instead of a
# shell variable (a sourced config file could overwrite a variable).
PG_CLI_ARGS_FILE=$(mktemp "${TMPDIR:-/tmp}/openace-pg-cli.XXXXXX")
chmod 600 "$PG_CLI_ARGS_FILE"
: > "$PG_CLI_ARGS_FILE"
readonly PG_CLI_ARGS_FILE
trap 'rm -f "$PG_CLI_ARGS_FILE"' EXIT
trap 'rm -f "$PG_CLI_ARGS_FILE"; exit 130' HUP INT TERM

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --config|-c)
            CONFIG_FILE="$2"
            shift 2
            ;;
        --pg-driver-allow-binary-wheel)
            printf '%s\0' "$1" >> "$PG_CLI_ARGS_FILE"
            shift
            ;;
        --pg-driver-isolated-target)
            printf '%s\0' "$1" >> "$PG_CLI_ARGS_FILE"
            shift
            ;;
        --pg-driver-remove-existing-pip)
            printf '%s\0' "$1" >> "$PG_CLI_ARGS_FILE"
            shift
            ;;
        --help|-h)
            show_help
            ;;
        *)
            print_error "Unknown option: $1"
            echo "Run '$0 --help' for usage information."
            exit 1
            ;;
    esac
done

# Restore CLI authorization from the private file (covers interactive installs).
replay_pg_cli_flags

# Main execution
print_header "Open ACE - Installer"

if [ -n "$CONFIG_FILE" ]; then
    parse_config_file
else
    # Check if running in interactive terminal
    if [ ! -t 0 ] && [ ! -t 1 ]; then
        print_error "Not running in an interactive terminal."
        print_info "Please use --config option for non-interactive installation."
        print_info ""
        print_info "Example:"
        print_info "  $0 --config install.conf"
        print_info ""
        print_info "Or run with a terminal:"
        print_info "  bash -i $0"
        exit 1
    fi
    interactive_config
fi

# Perform installation
resolve_service_python
case $INSTALL_MODE in
    local)
        install_local
        ;;
    deploy)
        install_deploy
        ;;
    *)
        print_error "Invalid INSTALL_MODE: $INSTALL_MODE"
        exit 1
        ;;
esac
