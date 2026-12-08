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

pytestmark = [pytest.mark.regression, pytest.mark.issue(2293), pytest.mark.issue(3557)]


ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = ROOT / "scripts" / "install-central" / "package-method" / "install.sh"
WEB_TEMPLATE = ROOT / "scripts" / "open-ace.service"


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


def _run_bash_script(tmp_path: Path, name: str, script: str, env=None):
    """Execute a bash script from disk.

    Writing to a file (instead of ``bash -c``) keeps backslash escapes intact
    on Windows, where Python's argv encoding can collapse them before bash
    sees the command string.
    """
    script_path = tmp_path / name
    with open(script_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(script)
    return subprocess.run(
        [_bash_executable(), str(script_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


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


DEFAULT_SERVICE_PATH = (
    "/usr/local/node/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)
WEB_START = "# Create service file from template"
WEB_END = '"$service_template" > "$service_file"'
UPGRADE_START = "# Issue #3557: backfill web unit PATH before scheduler re-render"
UPGRADE_END = "# END Issue #3557 PATH backfill"
RESOLVER_START = "# BEGIN Issue #3557 service PATH resolver"
RESOLVER_END = "# END Issue #3557 service PATH resolver"


def _resolver_block() -> str:
    """Return the production PATH-resolver block from install.sh."""
    return _extract_block(INSTALL_SH.read_text(encoding="utf-8"), RESOLVER_START, RESOLVER_END)


def _extract_block(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    finish = text.index(end, begin) + len(end)
    return text[begin:finish]


_WEB_HARNESS = r"""
set -e
print_info() { :; }
target_path="/opt/openace-test"
user="svc"
group="svc"
port="19888"
host="localhost"
python_path="/usr/bin/python3"
pg_pythonpath=""
home_dir="/home/svc"
secret_key="synthetic-secret"
enc_key="synthetic-enc"
WORKSPACE_BASE_DIR="/home"
security_mode="production"
"""

_UPGRADE_HARNESS = r"""
set -e
autonomous_service_file="$TEST_TMP/open-ace.service"
"""


def _render_web_unit(tmp_path: Path) -> str:
    """Render open-ace.service using the real install.sh sed block."""
    src = tmp_path / "web-src"
    (src / "scripts").mkdir(parents=True)
    shutil.copyfile(WEB_TEMPLATE, src / "scripts" / "open-ace.service")
    service_file = tmp_path / "open-ace.rendered.service"
    harness = _resolver_block() + "\nresolve_service_path\n" + _WEB_HARNESS
    harness += f'\nservice_template="{src}/scripts/open-ace.service"\n'
    harness += f'service_file="{service_file}"\n'
    block = _extract_block(INSTALL_SH.read_text(encoding="utf-8"), WEB_START, WEB_END)
    env = os.environ.copy()
    env.pop("OPENACE_SERVICE_PATH", None)
    proc = _run_bash_script(tmp_path, "render_web.sh", harness + block + "\n", env=env)
    assert proc.returncode == 0, proc.stderr
    return service_file.read_text(encoding="utf-8")


def _apply_upgrade_path_block(
    tmp_path: Path, web_unit_text: str, service_path_override: str | None = None
) -> str:
    """Run the real upgrade PATH-backfill block against a temporary unit."""
    service_file = tmp_path / "open-ace.service"
    service_file.write_text(web_unit_text, encoding="utf-8")
    block = _extract_block(INSTALL_SH.read_text(encoding="utf-8"), UPGRADE_START, UPGRADE_END)
    script = _resolver_block() + "\nresolve_service_path\n" + _UPGRADE_HARNESS + block + "\n"
    env = os.environ.copy()
    env["TEST_TMP"] = str(tmp_path)
    env.pop("OPENACE_SERVICE_PATH", None)
    if service_path_override is not None:
        env["OPENACE_SERVICE_PATH"] = service_path_override
    proc = _run_bash_script(tmp_path, "upgrade_path.sh", script, env=env)
    assert proc.returncode == 0, proc.stderr
    return service_file.read_text(encoding="utf-8")


def _render_scheduler_unit(
    tmp_path: Path,
    metrics_port: str | None = None,
    web_path: str | None = None,
    dropin_paths: dict[str, str] | None = None,
):
    """Run the real configure_scheduler_service body against temporary paths."""
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    shutil.copyfile(TEMPLATE, src / "scripts" / "openace-scheduler.service")
    web_unit = tmp_path / "open-ace.service"
    unit_lines = [
        "[Service]",
        "User=svc",
        "Group=svc",
        "WorkingDirectory=/opt/openace",
        "ExecStart=/usr/bin/python3 /opt/openace/server.py",
        "Environment=PYTHONPATH=/opt/openace",
        "Environment=SECRET_KEY=synthetic",
        "Environment=WORKSPACE_BASE_DIR=/home",
        "Environment=HOME=/home/svc",
        "Environment=OPENACE_SECURITY_MODE=production",
    ]
    if web_path is not None:
        unit_lines.append(f"Environment=PATH={web_path}")
    web_unit.write_text("\n".join(unit_lines) + "\n", encoding="utf-8")
    if dropin_paths:
        dropin_dir = tmp_path / "open-ace.service.d"
        dropin_dir.mkdir(parents=True, exist_ok=True)
        for name, content in dropin_paths.items():
            (dropin_dir / name).write_text(content, encoding="utf-8")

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
    env.pop("OPENACE_SERVICE_PATH", None)
    if metrics_port is not None:
        env["SCHEDULER_METRICS_PORT"] = metrics_port
    env.update({"TEST_TMP": str(tmp_path), "SRC_DIR": str(src), "WEB_UNIT": str(web_unit)})

    proc = _run_bash_script(
        tmp_path,
        "render_scheduler.sh",
        _resolver_block()
        + "\nresolve_service_path\n"
        + _HARNESS
        + block
        + "\nconfigure_scheduler_service\n",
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


# --- Issue #3557: PATH parity between web and scheduler units ---


def test_scheduler_template_declares_path_placeholder():
    assert "Environment=PATH=__OPENACE_PATH__" in TEMPLATE.read_text(encoding="utf-8")


def test_web_template_declares_path_placeholder():
    assert "Environment=PATH=__OPENACE_PATH__" in WEB_TEMPLATE.read_text(encoding="utf-8")


def test_install_sh_defines_service_path_default():
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert f'OPENACE_SERVICE_PATH_DEFAULT="{DEFAULT_SERVICE_PATH}"' in text
    assert "/sbin" in DEFAULT_SERVICE_PATH
    assert ":/bin" in DEFAULT_SERVICE_PATH


def test_web_render_injects_path_no_placeholder(tmp_path):
    rendered = _render_web_unit(tmp_path)
    assert f"Environment=PATH={DEFAULT_SERVICE_PATH}" in rendered
    assert "__OPENACE_PATH__" not in rendered


def test_scheduler_render_injects_path_no_placeholder(tmp_path):
    proc, rendered, _ = _render_scheduler_unit(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert f"Environment=PATH={DEFAULT_SERVICE_PATH}" in rendered
    assert "__OPENACE_PATH__" not in rendered


def test_scheduler_inherits_web_path(tmp_path):
    web_path = "/usr/local/node/bin:/custom/bin:/usr/bin"
    proc, rendered, _ = _render_scheduler_unit(tmp_path, web_path=web_path)
    assert proc.returncode == 0, proc.stderr
    assert f"Environment=PATH={web_path}" in rendered
    assert "__OPENACE_PATH__" not in rendered


def test_scheduler_dropin_last_nonempty_wins(tmp_path):
    dropins = {
        "10-override.conf": "Environment=PATH=/dropin/ten:/usr/bin\n",
        "50-empty.conf": "Environment=PATH=\n",
        "99-override.conf": "Environment=PATH=/dropin/ninety-nine:/usr/bin\n",
    }
    proc, rendered, _ = _render_scheduler_unit(
        tmp_path, web_path="/from/main:/usr/bin", dropin_paths=dropins
    )
    assert proc.returncode == 0, proc.stderr
    assert "Environment=PATH=/dropin/ninety-nine:/usr/bin" in rendered
    assert "/from/main" not in rendered


def test_scheduler_path_no_dropin_dir(tmp_path):
    proc, rendered, _ = _render_scheduler_unit(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert f"Environment=PATH={DEFAULT_SERVICE_PATH}" in rendered


def test_scheduler_path_accepts_quoted_dropin(tmp_path):
    dropins = {"10-override.conf": 'Environment="PATH=/quoted/bin:/usr/bin"\n'}
    proc, rendered, _ = _render_scheduler_unit(tmp_path, dropin_paths=dropins)
    assert proc.returncode == 0, proc.stderr
    path_line = next(line for line in rendered.splitlines() if line.startswith("Environment=PATH="))
    assert path_line == "Environment=PATH=/quoted/bin:/usr/bin"
    assert '"' not in path_line


def test_scheduler_path_uses_f3_so_value_not_truncated(tmp_path):
    web_path = "/a=b:/c"
    proc, rendered, _ = _render_scheduler_unit(tmp_path, web_path=web_path)
    assert proc.returncode == 0, proc.stderr
    assert f"Environment=PATH={web_path}" in rendered


def test_scheduler_path_sed_escaping(tmp_path):
    web_path = "/weird&path|seg:/usr/bin"
    proc, rendered, _ = _render_scheduler_unit(tmp_path, web_path=web_path)
    assert proc.returncode == 0, proc.stderr
    assert f"Environment=PATH={web_path}" in rendered


def test_upgrade_backfills_web_path_after_secret_key(tmp_path):
    unit = "[Service]\nEnvironment=SECRET_KEY=synthetic\nNoNewPrivileges=true\n"
    rendered = _apply_upgrade_path_block(tmp_path, unit)
    assert rendered.count("Environment=PATH=") == 1
    lines = rendered.splitlines()
    secret_index = lines.index("Environment=SECRET_KEY=synthetic")
    path_index = next(i for i, line in enumerate(lines) if line.startswith("Environment=PATH="))
    assert path_index == secret_index + 1


def test_upgrade_backfill_falls_back_to_service_section(tmp_path):
    unit = "[Service]\nNoNewPrivileges=true\n"
    rendered = _apply_upgrade_path_block(tmp_path, unit)
    lines = rendered.splitlines()
    assert lines[0] == "[Service]"
    assert lines[1].startswith("Environment=PATH=")


def test_upgrade_preserves_existing_web_path(tmp_path):
    unit = f"[Service]\nEnvironment=PATH={DEFAULT_SERVICE_PATH}\nEnvironment=SECRET_KEY=synthetic\n"
    rendered = _apply_upgrade_path_block(tmp_path, unit)
    assert rendered == unit


def test_upgrade_anchor_precedes_scheduler_render():
    text = INSTALL_SH.read_text(encoding="utf-8")
    anchor = text.index(UPGRADE_START)
    scheduler_render = text.index(
        'configure_scheduler_service || print_warning "Scheduler service upgrade failed', anchor
    )
    assert anchor < scheduler_render
    between = text[anchor:scheduler_render]
    assert "systemctl daemon-reload" in between
    assert "systemctl restart open-ace.service" in between


def test_install_sh_resolves_path_after_config_file_is_sourced():
    text = INSTALL_SH.read_text(encoding="utf-8")
    source_index = text.index('source "$CONFIG_FILE"')
    call_index = text.index("\nresolve_service_path\n", source_index)
    assert call_index > source_index


def test_install_sh_path_resolver_escapes_special_chars(tmp_path):
    script = _resolver_block() + "\nresolve_service_path\nprintf '%s\\n' \"$service_path_sed\"\n"
    env = os.environ.copy()
    env["OPENACE_SERVICE_PATH"] = "/a&b|c"
    proc = _run_bash_script(tmp_path, "resolver.sh", script, env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "/a\\&b\\|c"
