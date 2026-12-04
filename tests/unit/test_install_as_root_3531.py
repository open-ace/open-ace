"""Issue #3531: the local installer needs a top-level ``as_root`` helper.

The function used by ``provision_shared_namespace`` used to exist only inside
an SSH here-doc (a separate shell), so local installs logged
``as_root: command not found`` and never created the shared group/root.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.regression, pytest.mark.issue(3531)]

INSTALL_SH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "install-central"
    / "package-method"
    / "install.sh"
)

GLOBAL_BEGIN = "# GLOBAL_AS_ROOT_BEGIN"
GLOBAL_END = "# GLOBAL_AS_ROOT_END"
PROVISION_BEGIN = "# SHARED_NAMESPACE_PROVISION_BEGIN"
PROVISION_END = "# SHARED_NAMESPACE_PROVISION_END"
REMOTE_HEREDOC = "REMOTE_AUTONOMOUS_SETUP"


def _bash_executable() -> str:
    """Prefer Git Bash on Windows; plain ``bash`` can resolve to WSL there."""
    override = os.environ.get("OPENACE_TEST_BASH", "")
    if override and Path(override).exists():
        return override
    if os.name != "nt":
        return shutil.which("bash") or "bash"
    for candidate in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files\Git\mingw64\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ):
        if Path(candidate).exists():
            return candidate
    found = shutil.which("bash") or "bash"
    if "WindowsApps" in found or "System32" in found:
        pytest.skip("Git Bash is not available; set OPENACE_TEST_BASH")
    return found


def _lines() -> list[str]:
    return INSTALL_SH.read_text(encoding="utf-8").splitlines()


def _remote_region(lines: list[str]) -> tuple[int, int]:
    start = next(i for i, line in enumerate(lines) if REMOTE_HEREDOC in line and "<<" in line)
    end = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == REMOTE_HEREDOC)
    return start, end


def _global_region(lines: list[str]) -> tuple[int, int]:
    start = next(i for i, line in enumerate(lines) if GLOBAL_BEGIN in line)
    end = next(i for i in range(start + 1, len(lines)) if GLOBAL_END in lines[i])
    return start, end


def _extract_block(begin: str, end: str) -> str:
    content = INSTALL_SH.read_text(encoding="utf-8")
    start = content.index(begin)
    stop = content.index(end, start) + len(end)
    return content[start:stop]


def test_global_as_root_is_outside_remote_heredoc():
    lines = _lines()
    g_start, g_end = _global_region(lines)
    r_start, r_end = _remote_region(lines)

    assert g_end < r_start, "global helper must be defined before any here-doc"
    assert not (r_start <= g_start <= r_end)

    block = "\n".join(lines[g_start : g_end + 1])
    assert re.search(r"^as_root\(\) \{", block, re.MULTILINE)
    assert "sudo -n true" in block
    assert 'sudo -n "$@"' in block

    call_sites = [i for i, line in enumerate(lines) if "as_root groupadd -f" in line]
    assert call_sites, "provision_shared_namespace must still call as_root"
    assert all(site > g_end for site in call_sites)
    assert all(not (r_start <= site <= r_end) for site in call_sites)


def test_remote_heredoc_keeps_its_own_as_root():
    lines = _lines()
    r_start, r_end = _remote_region(lines)
    remote = "\n".join(lines[r_start : r_end + 1])
    assert re.search(r"^as_root\(\) \{", remote, re.MULTILINE)
    assert 'sudo "$@"' in remote, "SSH target semantics must remain unchanged"

    definitions = [i for i, line in enumerate(lines) if re.match(r"^as_root\(\) \{", line)]
    assert len(definitions) == 2, "exactly one local and one remote definition"


def _run_helper(
    tmp_path: Path, *, uid: str, sudo_mode: str, cmd_mode: str = "ok", include_sudo: bool = True
):
    """Execute the real global helper with stubbed id/sudo/groupadd."""
    harness = [
        'CALLS_FILE="$TEST_TMP/calls"',
        ': > "$CALLS_FILE"',
        'print_error() { echo "ERROR:$*" >> "$CALLS_FILE"; }',
        'id() { echo "$FAKE_UID"; }',
        'groupadd() { echo "groupadd $*" >> "$CALLS_FILE"; [ "$CMD_MODE" = ok ]; }',
    ]
    if include_sudo:
        harness.append(
            "sudo() {"
            ' echo "sudo $*" >> "$CALLS_FILE";'
            ' if [ "$1" = "-n" ] && [ "$2" = "true" ]; then [ "$SUDO_MODE" = ok ]; return $?; fi;'
            ' shift; [ "$SUDO_MODE" = ok ] || return 1; "$@";'
            " }"
        )
    harness.append(_extract_block(GLOBAL_BEGIN, GLOBAL_END))
    harness.append('as_root groupadd -f openace-shared; echo "rc=$?"')
    env = os.environ.copy()
    env.update(
        {
            "TEST_TMP": str(tmp_path),
            "FAKE_UID": uid,
            "SUDO_MODE": sudo_mode,
            "CMD_MODE": cmd_mode,
        }
    )
    if not include_sudo:
        env["PATH"] = str(tmp_path / "empty-bin")
        (tmp_path / "empty-bin").mkdir(exist_ok=True)

    proc = subprocess.run(
        [_bash_executable(), "-c", "\n".join(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    return proc, calls


def test_root_executes_directly_without_sudo(tmp_path):
    proc, calls = _run_helper(tmp_path, uid="0", sudo_mode="fail")
    assert proc.returncode == 0, proc.stderr
    assert "rc=0" in proc.stdout
    assert "groupadd -f openace-shared" in calls
    assert "sudo " not in calls
    assert "ERROR:" not in calls


def test_non_root_uses_passwordless_sudo(tmp_path):
    proc, calls = _run_helper(tmp_path, uid="1000", sudo_mode="ok")
    assert proc.returncode == 0, proc.stderr
    assert "rc=0" in proc.stdout
    assert "sudo -n true" in calls
    assert "sudo -n groupadd -f openace-shared" in calls
    assert "ERROR:" not in calls


def test_missing_sudo_is_reported(tmp_path):
    proc, calls = _run_helper(tmp_path, uid="1000", sudo_mode="ok", include_sudo=False)
    assert proc.returncode == 0, proc.stderr
    assert "rc=1" in proc.stdout
    assert "sudo is not installed" in calls
    assert not any(line.startswith("groupadd ") for line in calls.splitlines())


def test_missing_passwordless_sudo_is_reported(tmp_path):
    proc, calls = _run_helper(tmp_path, uid="1000", sudo_mode="fail")
    assert proc.returncode == 0, proc.stderr
    assert "rc=1" in proc.stdout
    assert "enable passwordless sudo" in calls
    assert not any(line.startswith("groupadd ") for line in calls.splitlines())


def test_wrapped_command_failure_is_propagated(tmp_path):
    proc, calls = _run_helper(tmp_path, uid="1000", sudo_mode="ok", cmd_mode="fail")
    assert proc.returncode == 0, proc.stderr
    assert "rc=1" in proc.stdout
    assert "sudo -n groupadd -f openace-shared" in calls
    assert "ERROR:" not in calls, "command failure must not be misreported as sudo"


def test_root_command_failure_is_propagated(tmp_path):
    proc, calls = _run_helper(tmp_path, uid="0", sudo_mode="fail", cmd_mode="fail")
    assert proc.returncode == 0, proc.stderr
    assert "rc=1" in proc.stdout
    assert "groupadd -f openace-shared" in calls
    assert "sudo " not in calls
    assert "ERROR:" not in calls


def test_global_helper_drives_shared_namespace_provisioning(tmp_path):
    """End-to-end: real helper + real provisioning function, stubbed OS calls."""
    harness = [
        "set -e",
        'CALLS_FILE="$TEST_TMP/calls"',
        ': > "$CALLS_FILE"',
        'print_warning() { echo "WARN:$*" >> "$CALLS_FILE"; }',
        'print_success() { echo "OK:$*" >> "$CALLS_FILE"; }',
        'print_error() { echo "ERROR:$*" >> "$CALLS_FILE"; }',
        'id() { echo "id $*" >> "$CALLS_FILE"; if [ "$1" = "-u" ]; then echo 0; return 0; fi; [ "$ID_SHARED_OK" = 1 ] && [ "$1" = shared ]; }',
        'stat() { echo "root"; }',
        'groupadd() { echo "groupadd $*" >> "$CALLS_FILE"; }',
        'mkdir() { echo "mkdir $*" >> "$CALLS_FILE"; }',
        'chgrp() { echo "chgrp $*" >> "$CALLS_FILE"; }',
        'chmod() { echo "chmod $*" >> "$CALLS_FILE"; }',
        _extract_block(GLOBAL_BEGIN, GLOBAL_END),
        _extract_block(PROVISION_BEGIN, PROVISION_END),
        "provision_shared_namespace",
    ]
    env = os.environ.copy()
    env.update({"TEST_TMP": str(tmp_path), "WORKSPACE_BASE_DIR": "/home"})
    env.pop("ID_SHARED_OK", None)

    proc = subprocess.run(
        [_bash_executable(), "-c", "\n".join(harness)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    assert "groupadd -f openace-shared" in calls
    assert "mkdir -p /home/shared" in calls
    assert "chgrp openace-shared /home/shared" in calls
    assert "chmod 3770 /home/shared" in calls
    assert "OK:provisioned shared namespace root" in calls
