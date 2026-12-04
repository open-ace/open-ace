"""install.sh must manage openace-scheduler.service (#2293, #2187 follow-up).

Since the scheduler split (#2187), background schedulers run in a separate
``openace-scheduler.service`` systemd unit. install.sh was never updated to
manage it, so every deploy redeployed the code + restarted ``open-ace.service``
(web) but left the scheduler running OLD code (Python doesn't hot-reload), and
a fresh install never installed/enabled the scheduler unit at all.

These tests pin that install.sh manages the scheduler unit the same way it
manages ``open-ace.service``: install from template, enable, restart on both
fresh install and upgrade.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.regression, pytest.mark.issue(2293)]


INSTALL_SH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "install-central"
    / "package-method"
    / "install.sh"
)


def test_install_sh_manages_scheduler_service_unit():
    """install.sh must reference openace-scheduler.service (install/enable/restart)."""
    text = INSTALL_SH.read_text()
    # The unit name must appear (not zero references as before #2293).
    assert "openace-scheduler.service" in text, (
        "install.sh has no references to openace-scheduler.service — the "
        "scheduler unit is unmanaged (no install/enable/restart). #2293"
    )


def test_install_sh_installs_scheduler_from_template():
    """Scheduler unit is written from scripts/openace-scheduler.service template."""
    text = INSTALL_SH.read_text()
    assert "scripts/openace-scheduler.service" in text, (
        "install.sh must install the scheduler unit from its template "
        "(scripts/openace-scheduler.service)."
    )
    # And it writes the rendered unit to the systemd location.
    assert re.search(
        r"/etc/systemd/system/openace-scheduler\.service", text
    ), "install.sh must render the scheduler unit to /etc/systemd/system/"


def test_install_sh_restarts_scheduler_on_deploy():
    """A deploy/upgrade must restart openace-scheduler.service to load new code.

    This is the core fix: without it the scheduler keeps running pre-deploy
    code after every install.sh run (#2293 root cause).
    """
    text = INSTALL_SH.read_text()
    # systemctl restart OR try-restart of the scheduler unit.
    assert re.search(
        r"systemctl\s+(restart|try-restart)\s+openace-scheduler\.service", text
    ), "install.sh must restart openace-scheduler.service on install/upgrade"


def test_install_sh_enables_scheduler_service():
    """The scheduler unit must be enabled (start on boot) like open-ace.service."""
    text = INSTALL_SH.read_text()
    assert re.search(
        r"systemctl\s+enable\s+openace-scheduler\.service", text
    ), "install.sh must enable openace-scheduler.service"


TEMPLATE = Path(__file__).resolve().parents[2] / "scripts" / "openace-scheduler.service"
INSTALLER_README = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "install-central"
    / "package-method"
    / "README.md"
)

_HARNESS = r"""
set -e
CALLS_FILE="$TEST_TMP/calls"
: > "$CALLS_FILE"
print_warning() { echo "WARN:$*" >> "$CALLS_FILE"; }
print_info() { :; }
print_success() { :; }
sleep() { :; }
systemctl() {
    case "$1" in
        cat) return 0 ;;
        show) echo "$WEB_UNIT" ;;
        *) echo "systemctl $*" >> "$CALLS_FILE"; return 0 ;;
    esac
}
SOURCE_DIR="$SRC_DIR"
"""


def _bash_executable() -> str:
    """Prefer Git Bash on Windows; plain ``bash`` can resolve to WSL there."""
    if os.name != "nt":
        return shutil.which("bash") or "bash"
    for candidate in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return shutil.which("bash") or "bash"


def _render_scheduler_unit(tmp_path: Path, metrics_port: str | None = None):
    """Run the real configure_scheduler_service body against temporary paths."""
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    shutil.copyfile(TEMPLATE, src / "scripts" / "openace-scheduler.service")
    web_unit = tmp_path / "open-ace.service"
    web_unit.write_text(
        "[Service]\n"
        "User=svc\n"
        "Group=svc\n"
        "WorkingDirectory=/opt/openace\n"
        "ExecStart=/usr/bin/python3 /opt/openace/server.py\n"
        "Environment=PYTHONPATH=/opt/openace\n"
        "Environment=SECRET_KEY=synthetic\n"
        "Environment=WORKSPACE_BASE_DIR=/home\n"
        "Environment=HOME=/home/svc\n"
        "Environment=OPENACE_SECURITY_MODE=production\n",
        encoding="utf-8",
    )

    text = INSTALL_SH.read_text(encoding="utf-8")
    start = text.index("configure_scheduler_service() {")
    end = text.index("\n}\n", start) + len("\n}\n")
    block = text[start:end]
    block = block.replace(
        "/etc/systemd/system/openace-scheduler.service", "$TEST_TMP/scheduler.service"
    )
    block = block.replace("/etc/systemd/system/open-ace.service", "$WEB_UNIT")

    env = os.environ.copy()
    env.pop("SCHEDULER_METRICS_PORT", None)
    if metrics_port is not None:
        env["SCHEDULER_METRICS_PORT"] = metrics_port
    env.update({"TEST_TMP": str(tmp_path), "SRC_DIR": str(src), "WEB_UNIT": str(web_unit)})

    proc = subprocess.run(
        [_bash_executable(), "-c", _HARNESS + block + "\nconfigure_scheduler_service\n"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    rendered_path = tmp_path / "scheduler.service"
    rendered = rendered_path.read_text(encoding="utf-8") if rendered_path.exists() else ""
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    return proc, rendered, calls


def test_scheduler_template_declares_metrics_port_placeholder():
    assert "Environment=SCHEDULER_METRICS_PORT=__SCHEDULER_METRICS_PORT__" in (
        TEMPLATE.read_text(encoding="utf-8")
    )


def test_install_sh_renders_metrics_port_placeholder():
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "__SCHEDULER_METRICS_PORT__" in text
    assert 'cs_metrics_port="9091"' in text
    assert "SCHEDULER_METRICS_PORT" in text
    assert "SCHEDULER_METRICS_PORT=9091" in INSTALLER_README.read_text(encoding="utf-8")


def test_scheduler_metrics_port_defaults_to_host_friendly_9091(tmp_path):
    proc, rendered, _ = _render_scheduler_unit(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "Environment=SCHEDULER_METRICS_PORT=9091" in rendered
    assert "__SCHEDULER_METRICS_PORT__" not in rendered


def test_scheduler_metrics_port_config_overrides_default(tmp_path):
    proc, rendered, _ = _render_scheduler_unit(tmp_path, metrics_port="9095")
    assert proc.returncode == 0, proc.stderr
    assert "Environment=SCHEDULER_METRICS_PORT=9095" in rendered


@pytest.mark.parametrize("valid_port", ["1024", "65535"])
def test_scheduler_metrics_port_accepts_boundaries(tmp_path, valid_port):
    proc, rendered, calls = _render_scheduler_unit(tmp_path, metrics_port=valid_port)
    assert proc.returncode == 0, proc.stderr
    assert f"Environment=SCHEDULER_METRICS_PORT={valid_port}" in rendered
    assert "WARN:Invalid SCHEDULER_METRICS_PORT" not in calls


@pytest.mark.parametrize("invalid_port", ["abc", "80", "70000", "0"])
def test_scheduler_metrics_port_invalid_value_falls_back_with_warning(tmp_path, invalid_port):
    proc, rendered, calls = _render_scheduler_unit(tmp_path, metrics_port=invalid_port)
    assert proc.returncode == 0, proc.stderr
    assert "Environment=SCHEDULER_METRICS_PORT=9091" in rendered
    assert "WARN:Invalid SCHEDULER_METRICS_PORT" in calls
