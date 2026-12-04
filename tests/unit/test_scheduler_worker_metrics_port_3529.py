"""Issue #3529: optional metrics server must not kill the scheduler worker.

werkzeug's ``make_server`` raises ``SystemExit`` on EADDRINUSE. The metrics
endpoint is optional, so that exception must degrade to a warning instead of
escaping ``_start_metrics_server`` before schedulers are started.
"""

from __future__ import annotations

import logging
import sys
from unittest.mock import MagicMock, patch

import pytest

pytestmark = [pytest.mark.regression, pytest.mark.issue(3529)]


@pytest.fixture(autouse=True)
def _scheduler_mode(monkeypatch):
    monkeypatch.setenv("SCHEDULER_MODE", "scheduler")


def _load_worker():
    """Import scheduler_worker with gevent/psycogreen side effects stubbed."""
    with patch.dict(
        sys.modules,
        {
            "gevent": MagicMock(),
            "gevent.monkey": MagicMock(),
            "psycogreen": MagicMock(),
            "psycogreen.gevent": MagicMock(),
        },
    ):
        import app.scheduler_worker as worker

    return worker


def _new_worker(module, port=9090):
    instance = module.SchedulerWorker.__new__(module.SchedulerWorker)
    instance._metrics_port = port
    instance._metrics_server = None
    return instance


def _metrics_modules(serving: MagicMock):
    prometheus = MagicMock()
    prometheus.REGISTRY = object()
    prometheus.make_wsgi_app.return_value = MagicMock()
    werkzeug = MagicMock()
    werkzeug.serving = serving
    return {
        "prometheus_client": prometheus,
        "werkzeug": werkzeug,
        "werkzeug.serving": serving,
    }


def test_metrics_system_exit_degrades_without_killing_worker(caplog):
    module = _load_worker()
    instance = _new_worker(module, port=9090)
    serving = MagicMock()
    serving.make_server.side_effect = SystemExit(1)

    with patch.dict(sys.modules, _metrics_modules(serving)):
        assert module.SchedulerWorker._start_metrics_server(instance) is None

    assert instance._metrics_server is None
    assert "Metrics server failed on port 9090" in caplog.text
    assert "continues without metrics/health endpoints" in caplog.text
    assert "ERROR" not in caplog.text


def test_metrics_server_success_starts_daemon_thread(caplog):
    caplog.set_level(logging.INFO)
    module = _load_worker()
    instance = _new_worker(module, port=9091)
    serving = MagicMock()
    server = MagicMock()
    serving.make_server.return_value = server

    with (
        patch.dict(sys.modules, _metrics_modules(serving)),
        patch.object(module.threading, "Thread") as thread_cls,
    ):
        module.SchedulerWorker._start_metrics_server(instance)

    serving.make_server.assert_called_once()
    assert instance._metrics_server is server
    thread_cls.assert_called_once_with(target=server.serve_forever, daemon=True)
    thread_cls.return_value.start.assert_called_once_with()
    assert "Metrics server started on port 9091" in caplog.text


def test_metrics_import_error_still_warns(caplog):
    module = _load_worker()
    instance = _new_worker(module)

    with patch.dict(sys.modules, {"prometheus_client": None}):
        assert module.SchedulerWorker._start_metrics_server(instance) is None

    assert "metrics server not started" in caplog.text
    assert instance._metrics_server is None


def test_metrics_generic_exception_still_warns(caplog):
    module = _load_worker()
    instance = _new_worker(module)
    serving = MagicMock()
    serving.make_server.side_effect = OSError("bind failed")

    with patch.dict(sys.modules, _metrics_modules(serving)):
        assert module.SchedulerWorker._start_metrics_server(instance) is None

    assert "Failed to start metrics server: bind failed" in caplog.text
    assert instance._metrics_server is None


def test_metrics_port_from_environment(monkeypatch):
    module = _load_worker()

    monkeypatch.setenv("SCHEDULER_METRICS_PORT", "9191")
    instance = module.SchedulerWorker()
    assert instance._metrics_port == 9191
    assert instance._metrics_server is None

    monkeypatch.delenv("SCHEDULER_METRICS_PORT", raising=False)
    assert module.SchedulerWorker()._metrics_port == 9090


def test_start_continues_to_schedulers_after_metrics_system_exit(caplog):
    """The SystemExit must not skip scheduler startup (#3529)."""
    caplog.set_level(logging.WARNING)
    module = _load_worker()
    instance = _new_worker(module)
    serving = MagicMock()
    serving.make_server.side_effect = SystemExit(1)

    with (
        patch.object(module, "Database", return_value=MagicMock()),
        patch.object(module, "check_scheduler_tables_exist", return_value=True),
        patch("app.repositories.database.is_postgresql", return_value=False),
        patch("app.utils.security_mode.require_explicit_mode"),
        patch.object(module.SchedulerWorker, "_check_schema_version"),
        patch.object(module.SchedulerWorker, "_check_fetch_config_drift"),
        patch.object(module.SchedulerWorker, "_start_schedulers") as start_schedulers,
        patch.object(module.SchedulerWorker, "_register_signal_handlers"),
        patch.object(module.SchedulerWorker, "_log_scheduler_status"),
        patch.object(module.SchedulerWorker, "_run_loop"),
        patch.dict(sys.modules, _metrics_modules(serving)),
    ):
        assert module.SchedulerWorker.start(instance) is None

    start_schedulers.assert_called_once_with()
    assert "Metrics server failed on port 9090" in caplog.text
