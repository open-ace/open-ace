#!/usr/bin/env python3
"""
Open ACE - Scheduler Worker Entry Point

Standalone worker process for running background schedulers.
Used in production deployments (Kubernetes, Docker Compose, systemd).

Issue #2187: Decouples scheduler from web application lifecycle.

Usage:
    python -m app.scheduler_worker

Environment Variables:
    SCHEDULER_MODE: Must be set to "scheduler"
    SCHEDULER_HEARTBEAT_INTERVAL: Heartbeat update interval (default: 10s)
    SCHEDULER_HEARTBEAT_TIMEOUT: Heartbeat timeout (default: 60s)
    SCHEDULER_LOCK_TIMEOUT: Lock expiration time (default: 1800s)
    SCHEDULER_METRICS_PORT: Prometheus metrics port (default: 9090 in containers;
        package installs inject a host-friendly default via systemd)
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
from datetime import timezone

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Validate SCHEDULER_MODE
if os.environ.get("SCHEDULER_MODE") != "scheduler":
    logger.error("ERROR: SCHEDULER_MODE must be set to 'scheduler' to run scheduler worker")
    logger.error("Current value: %s", os.environ.get("SCHEDULER_MODE", "(not set)"))
    sys.exit(1)

# Set scheduler implementation to APScheduler (Issue #1481)
os.environ.setdefault("SCHEDULER_IMPLEMENTATION", "apscheduler")

# Apply gevent monkey patch early (before any other imports)
try:
    from gevent import monkey

    monkey.patch_all()
    logger.info("gevent monkey patch applied")
except ImportError:
    logger.warning("gevent not available, using standard threading")
except Exception as e:
    logger.error(f"Failed to apply gevent patch: {e}")
    sys.exit(1)

# Apply psycogreen patch for psycopg2 gevent compatibility (Issue #2187)
try:
    import psycogreen.gevent

    psycogreen.gevent.patch_psycopg()
    logger.info("psycogreen patch applied successfully")
except ImportError:
    logger.warning(
        "psycogreen not available - psycopg2 connections may block gevent. "
        "Install with: pip install psycogreen"
    )
except Exception as e:
    logger.error(f"Failed to apply psycogreen patch: {e}")
    sys.exit(1)

# Add scripts/shared to path for config import
scripts_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "shared")
if scripts_path not in sys.path:
    sys.path.insert(0, scripts_path)

# Now import application modules
try:
    from app.repositories.database import Database
    from app.services.leader_election import check_scheduler_tables_exist
except ImportError as e:
    logger.error(f"Failed to import application modules: {e}")
    sys.exit(1)


class SchedulerWorker:
    """Main scheduler worker process.

    Manages all background schedulers with distributed leader election.
    """

    def __init__(self):
        self._stop_event = threading.Event()
        self._db: Database | None = None
        self._schedulers_started = False
        self._metrics_server = None
        self._metrics_port = int(os.environ.get("SCHEDULER_METRICS_PORT", "9090"))

    def start(self) -> None:
        """Start scheduler worker."""
        logger.info("=" * 60)
        logger.info("Open ACE Scheduler Worker Starting...")
        logger.info("=" * 60)
        logger.info(f"Hostname: {socket.gethostname()}")
        logger.info(f"PID: {os.getpid()}")
        logger.info(f"Python: {sys.version}")

        # Issue #2331: Require explicit security mode before any operations
        # Must run BEFORE database connection to fail fast
        try:
            from app.utils.security_mode import require_explicit_mode

            require_explicit_mode()
        except RuntimeError as e:
            logger.error(f"Security mode validation failed: {e}")
            logger.error(
                "Scheduler worker requires explicit OPENACE_SECURITY_MODE in production. "
                "Set OPENACE_SECURITY_MODE=production|pilot|development"
            )
            sys.exit(1)

        # Check database type
        from app.repositories.database import is_postgresql

        logger.info(f"Database: {'PostgreSQL' if is_postgresql() else 'SQLite'}")

        # Check database schema version
        self._check_schema_version()

        # 【Issue #2543】检查配置漂移
        self._check_fetch_config_drift()

        # Check scheduler tables exist
        self._db = Database()
        if not check_scheduler_tables_exist(self._db):
            logger.error(
                "Scheduler tables (scheduler_leaders, scheduler_runs) do not exist. "
                "Run database migration first: alembic upgrade head"
            )
            sys.exit(1)
        logger.info("Scheduler tables verified")

        # Start Prometheus metrics server (optional)
        self._start_metrics_server()

        # Start all schedulers
        self._start_schedulers()

        # Register signal handlers
        self._register_signal_handlers()

        logger.info("Scheduler worker started successfully")
        self._log_scheduler_status()

        # Main loop - just wait for stop signal
        self._run_loop()

    def _check_schema_version(self) -> None:
        """Check database schema is compatible using SchemaCompatibilityService.

        Issue #2330: Uses Alembic revision graph validation
        """
        try:
            import sqlalchemy as sa

            from app.services.schema_compatibility_service import get_schema_compatibility_service
            from app.services.schema_compatibility_types import (
                CompatibilityPolicy,
                SchemaErrorCategory,
            )
            from scripts.shared.db import _get_db_url, normalize_sqlalchemy_url

            # Get database URL and create SQLAlchemy engine. Only the engine
            # gets the driver-pinned URL; psycopg2 callers keep the raw URL.
            database_url = _get_db_url()
            engine = sa.create_engine(normalize_sqlalchemy_url(database_url))
            try:
                with engine.connect() as conn:
                    # Use SchemaCompatibilityService
                    service = get_schema_compatibility_service()
                    result = service.check_database_compatibility(
                        conn, CompatibilityPolicy.REQUIRE_HEAD
                    )

                    if not result.is_compatible:
                        if result.bypass_active:
                            logger.warning(
                                f"Schema compatibility BYPASSED for emergency: {result.bypass_reason}. "
                                "Scheduler continuing with potentially incompatible database."
                            )
                        else:
                            # Format error message based on category
                            error_msg = (
                                result.diagnostic_message or "Schema compatibility check failed"
                            )

                            if result.error_category == SchemaErrorCategory.FRESH_DATABASE:
                                logger.error(
                                    "Fresh database detected in production. "
                                    "Scheduler workers must not start on uninitialized database. "
                                    "Run migration job first: alembic upgrade head"
                                )
                            elif result.error_category == SchemaErrorCategory.BEHIND_HEAD:
                                logger.error(
                                    f"Database schema is behind head revision. "
                                    f"Missing {len(result.missing_migrations)} migrations. "
                                    f"Run: alembic upgrade head"
                                )
                            else:
                                logger.error(f"Database schema version check failed: {error_msg}")

                            sys.exit(1)

                    logger.info("Database schema version check passed")
            finally:
                engine.dispose()

        except Exception as e:
            logger.error(f"Failed to check schema version: {e}")
            sys.exit(1)

    def _check_fetch_config_drift(self) -> None:
        """检查数据采集配置是否存在漂移。

        【Issue #2543】确保 scheduler 和 web 服务的 FETCH_USE_SUDO 配置一致，
        检查 wrapper 是否存在，sudoers 规则是否正确。

        【Issue #3145】当 FETCH_USE_SUDO=true 且 wrapper 缺失时，设置 degraded 状态，
        阻止 scheduler 执行注定失败的采集任务。

        漂移级别：
        - 警告级：记录日志，标记 degraded，继续运行
        - 错误级：记录日志，标记 failed，可能影响功能
        """
        import stat

        # 获取当前环境的 FETCH_USE_SUDO
        scheduler_fetch_sudo = os.environ.get("FETCH_USE_SUDO", "false").lower() == "true"

        # 检查结果
        issues = []
        warnings = []

        # 1. 检查 wrapper 存在性
        wrapper_path = "/usr/local/bin/openace-fetch-wrapper"
        if scheduler_fetch_sudo:
            if not os.path.exists(wrapper_path):
                issues.append(f"Wrapper not found: {wrapper_path}")
            else:
                # 检查权限
                try:
                    st = os.stat(wrapper_path)
                    if st.st_uid != 0:  # root
                        warnings.append(f"Wrapper not owned by root: {wrapper_path}")
                    if not (st.st_mode & stat.S_IXOTH):  # others execute
                        warnings.append(f"Wrapper not executable by others: {wrapper_path}")
                except Exception as e:
                    warnings.append(f"Failed to check wrapper permissions: {e}")

        # 2. 检查 sudoers 规则
        sudoers_path = "/etc/sudoers.d/open-ace"
        if scheduler_fetch_sudo:
            if not os.path.exists(sudoers_path):
                # 也检查其他可能的路径
                alt_paths = ["/etc/sudoers.d/openace", "/etc/sudoers.d/10-open-ace"]
                found = False
                for alt in alt_paths:
                    if os.path.exists(alt):
                        found = True
                        break
                if not found:
                    warnings.append(
                        "Sudoers file not found. Data collection may fail. "
                        "Run generate-sudoers.sh to create it."
                    )
            else:
                # 检查 sudoers 是否包含 FETCH_WRAPPER
                try:
                    with open(sudoers_path) as f:
                        content = f.read()
                        if (
                            "FETCH_WRAPPER" not in content
                            and "openace-fetch-wrapper" not in content
                        ):
                            warnings.append(
                                "Sudoers file does not contain FETCH_WRAPPER rule. "
                                "Data collection may fail."
                            )
                except Exception as e:
                    warnings.append(f"Failed to check sudoers content: {e}")

        # 3. 检查审计日志目录
        audit_log_dir = "/var/log/openace"
        if scheduler_fetch_sudo:
            if not os.path.exists(audit_log_dir):
                warnings.append(
                    f"Audit log directory not found: {audit_log_dir}. "
                    "It will be created on first run."
                )

        # 输出结果
        if issues:
            logger.error("=" * 60)
            logger.error("FETCH CONFIGURATION ISSUES DETECTED (Issue #2543)")
            logger.error("=" * 60)
            for issue in issues:
                logger.error(f"  ERROR: {issue}")
            logger.error(
                "Data collection may fail. Please install openace-fetch-wrapper "
                "and configure sudoers."
            )
            logger.error("=" * 60)

        if warnings:
            logger.warning("=" * 60)
            logger.warning("FETCH CONFIGURATION WARNINGS (Issue #2543)")
            logger.warning("=" * 60)
            for warning in warnings:
                logger.warning(f"  WARNING: {warning}")
            logger.warning("=" * 60)

        # Issue #3145: 设置 degraded 状态
        # 当 FETCH_USE_SUDO=true 但有 critical issues 时，阻止采集任务运行
        if scheduler_fetch_sudo and issues:
            from app.routes.fetch import set_fetch_degraded

            degraded_reason = "; ".join(issues)
            set_fetch_degraded(degraded_reason)
            logger.error(
                "Fetch set to degraded mode due to critical issues. "
                "Scheduler will not run data collection jobs until fixed."
            )
        elif scheduler_fetch_sudo and warnings:
            # 警告级别不影响运行，但记录状态
            logger.warning("Fetch has warnings but will continue to run")

        # 总结
        if not issues and not warnings:
            if scheduler_fetch_sudo:
                logger.info("FETCH configuration check passed (FETCH_USE_SUDO=true)")
            else:
                logger.info("FETCH configuration: using non-sudo mode")
        elif warnings and not issues:
            logger.warning("FETCH configuration: degraded mode - some checks failed")
        else:
            logger.error("FETCH configuration: failed - critical issues detected")

    def _start_metrics_server(self) -> None:
        """Start Prometheus metrics HTTP server with custom endpoints.

        Issue #2186: Added /livez and /health endpoints for Kubernetes probes.
        """
        try:
            from prometheus_client import REGISTRY, make_wsgi_app
            from werkzeug.serving import make_server

            # Create the base metrics WSGI app
            metrics_app = make_wsgi_app(REGISTRY)

            # Create custom WSGI app with additional endpoints
            def scheduler_metrics_app(environ, start_response):
                """Custom WSGI app with /livez and /health endpoints."""
                path = environ.get("PATH_INFO", "/")

                if path == "/livez":
                    # Liveness probe - minimal check
                    from datetime import datetime

                    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    response_body = f'{{"status": "alive", "timestamp": "{timestamp}"}}'
                    start_response("200 OK", [("Content-Type", "application/json")])
                    return [response_body.encode("utf-8")]

                elif path == "/health":
                    # Health check - includes leader status
                    try:
                        from app.services.leader_election import is_leader

                        is_leader_now = is_leader()
                        response_body = (
                            f'{{"status": "healthy", "is_leader": {str(is_leader_now).lower()}}}'
                        )
                        start_response("200 OK", [("Content-Type", "application/json")])
                        return [response_body.encode("utf-8")]
                    except Exception:
                        # If leader election check fails, still return healthy for liveness
                        start_response("200 OK", [("Content-Type", "application/json")])
                        return [b'{"status": "healthy", "is_leader": "unknown"}']

                elif path == "/metrics":
                    # Prometheus metrics endpoint
                    return metrics_app(environ, start_response)

                else:
                    # Unknown path
                    start_response("404 Not Found", [("Content-Type", "application/json")])
                    return [b'{"error": "not_found"}']

            # Start the server
            self._metrics_server = make_server("0.0.0.0", self._metrics_port, scheduler_metrics_app)
            server_thread = threading.Thread(target=self._metrics_server.serve_forever, daemon=True)
            server_thread.start()
            logger.info(f"Metrics server started on port {self._metrics_port}")
            logger.info(
                "Endpoints: /livez (liveness), /health (health+leader), /metrics (prometheus)"
            )

        except ImportError as e:
            logger.warning(
                f"prometheus_client or werkzeug not available - metrics server not started: {e}"
            )
        except SystemExit as e:
            # werkzeug calls sys.exit() on EADDRINUSE. Metrics are optional:
            # log a warning and keep the scheduler alive (#3529).
            logger.warning(
                "Metrics server failed on port %s (werkzeug exit code %r); "
                "scheduler continues without metrics/health endpoints",
                self._metrics_port,
                e.code,
            )
        except Exception as e:
            logger.warning(f"Failed to start metrics server: {e}")

    def _sync_system_users(self) -> None:
        """同步数据库中的系统用户到容器。

        Issue #2742: 在 Docker 多用户模式下，scheduler 容器需要拥有与
        open-ace 容器相同的系统用户，才能通过 sudo -u <account> 执行命令。

        每个容器有独立的 /etc/passwd，数据库中创建的系统用户不会自动同步。
        此函数在 scheduler 启动时查询数据库中所有有 system_account 的用户，
        并调用 ensure_system_user() 确保它们存在于当前容器中。
        """
        try:
            from app.utils.workspace import _is_docker_multi_user_mode, ensure_system_user

            # 只在 Docker 多用户模式下执行同步
            if not _is_docker_multi_user_mode():
                logger.info("Not in Docker multi-user mode, skipping system user sync")
                return

            logger.info("Syncing system users for Docker multi-user mode...")

            # 查询所有有 system_account 的在役用户（Issue #3396: 同时取
            # tenant_id 以便加入租户维度的共享内容组；同一 system_account
            # 理论上跨多行时每行各 enroll 一次，幂等无害）。
            if not self._db:
                logger.warning("Database not initialized, cannot sync system users")
                return

            # Review on #3390: 只同步在役用户（镜像 entrypoint 的分类逻辑）。
            # 停用/软删用户的 uid 由 entrypoint 的 nologin 占位账号保留；
            # 若此处不过滤，ensure_system_user 的 exists-path 会经
            # _ensure_login_shell 把占位账号 usermod 回 /bin/bash —— 每次
            # scheduler 启动都悄悄撤销占位保护（多用户 compose 的 scheduler
            # 以 root 运行，usermod 会成功）。
            users = self._db.fetch_all(
                "SELECT system_account, tenant_id FROM users "
                "WHERE system_account IS NOT NULL AND system_account != '' "
                "AND deleted_at IS NULL AND is_active = true"
            )

            if not users:
                logger.info("No system_account users found in database")
                return

            sync_count = 0
            for user in users:
                system_account = user.get("system_account")
                if system_account:
                    try:
                        if ensure_system_user(system_account, tenant_id=user.get("tenant_id")):
                            sync_count += 1
                            logger.info(f"System user synced: {system_account}")
                        else:
                            logger.warning(f"Failed to sync system user: {system_account}")
                    except Exception as e:
                        logger.error(f"Error syncing system user {system_account}: {e}")

            logger.info(f"System user sync complete: {sync_count} users processed")

        except Exception as e:
            # 同步失败不应阻止 scheduler 启动，但需要记录错误
            logger.error(f"Failed to sync system users: {e}")

    def _validate_schedulers_started(self) -> None:
        """Validate that schedulers actually started.

        Issue #2820: Self-check to ensure scheduler process role is correct.
        """
        from app.utils.process_role import validate_process_role

        is_valid, message = validate_process_role()
        if not is_valid:
            logger.error(f"Scheduler process validation failed: {message}")
            # Log warning but don't exit - allow graceful degradation
        else:
            logger.info("Scheduler process validation passed")

        # Check critical schedulers are running
        try:
            from app.services.data_fetch_scheduler import scheduler

            if not scheduler._running:
                logger.error(
                    "SCHEDULER_MODE=scheduler but data_fetch scheduler is not running. "
                    "This may indicate a configuration or initialization error."
                )
        except Exception as e:
            logger.warning(f"Could not validate data_fetch scheduler: {e}")

    def _start_schedulers(self) -> None:
        """Start all background schedulers."""
        logger.info("Starting background schedulers...")

        # Issue #2742: 同步系统用户到容器（必须在 scheduler 启动前执行）
        self._sync_system_users()

        # Import scheduler modules
        # Note: These will use leader election internally (Issue #2187)

        # 1. Data Fetch Scheduler
        try:
            from app.services.data_fetch_scheduler import init_scheduler as init_data_fetch

            init_data_fetch()
            logger.info("Data fetch scheduler initialized")
        except Exception as e:
            logger.error(f"Failed to initialize data fetch scheduler: {e}")

        # 2. Quota Enforcement Scheduler
        try:
            from app.services.quota_enforcement_scheduler import init_quota_enforcement

            init_quota_enforcement()
            logger.info("Quota enforcement scheduler initialized")
        except Exception as e:
            logger.error(f"Failed to initialize quota enforcement scheduler: {e}")

        # 3. Autonomous Scheduler
        try:
            from app.utils.config import is_autonomous_enabled

            if is_autonomous_enabled():
                from app.services.autonomous_scheduler import init_autonomous_scheduler

                init_autonomous_scheduler()
                logger.info("Autonomous scheduler initialized")

                # Cross-process SSE forwarding (scheduler → web ingest). The
                # emitter is an in-process singleton (#2187 split), so without
                # this the web process's SSE subscribers never see scheduler
                # events and the AI activity panel stays in "waiting". Enabled
                # HERE ONLY — never from an env check inside the emitter or
                # create_app: a combined process (SCHEDULER_MODE=scheduler
                # serving web too) would loop ingest → emit → forward → ingest.
                from app.modules.workspace.autonomous.event_emitter import AutonomousEventEmitter
                from app.modules.workspace.autonomous.events_ingest import (
                    resolve_ingest_secret,
                    resolve_ingest_url,
                )

                ingest_url = resolve_ingest_url()
                ingest_secret = resolve_ingest_secret()
                if ingest_url and ingest_secret:
                    if AutonomousEventEmitter.instance().enable_remote_forwarding(
                        ingest_url, ingest_secret
                    ):
                        logger.info("SSE event forwarding enabled → %s", ingest_url)
                else:
                    logger.error(
                        "SSE event forwarding disabled (url=%s, secret=%s); "
                        "AI activity SSE will stay in waiting state",
                        "resolved" if ingest_url else "missing",
                        "resolved" if ingest_secret else "missing",
                    )
            else:
                logger.info("Autonomous scheduler disabled by configuration")
        except Exception as e:
            logger.error(f"Failed to initialize autonomous scheduler: {e}")

        # 4. Alert Compensation Worker
        try:
            from app.services.alert_compensation_worker import init_alert_compensation

            init_alert_compensation()
            logger.info("Alert compensation worker initialized")
        except Exception as e:
            logger.error(f"Failed to initialize alert compensation worker: {e}")

        # 5. Scheduler Health Monitor
        try:
            from app.services.scheduler_health_monitor import init_scheduler_health_monitor

            init_scheduler_health_monitor()
            logger.info("Scheduler health monitor initialized")
        except Exception as e:
            logger.error(f"Failed to initialize scheduler health monitor: {e}")

        # 6. SSO Cleanup
        try:
            from app.modules.sso.manager import init_sso_cleanup

            init_sso_cleanup()
            logger.info("SSO cleanup initialized")
        except Exception as e:
            logger.error(f"Failed to initialize SSO cleanup: {e}")

        self._schedulers_started = True
        logger.info("All background schedulers started")

        # Issue #2820: Validate that critical schedulers are running
        self._validate_schedulers_started()

    def _register_signal_handlers(self) -> None:
        """Register graceful shutdown handlers."""

        def handle_shutdown(signum, frame):
            logger.info(f"Received signal {signum}, initiating graceful shutdown...")
            self._stop_event.set()

        signal.signal(signal.SIGTERM, handle_shutdown)
        signal.signal(signal.SIGINT, handle_shutdown)
        logger.info("Signal handlers registered (SIGTERM, SIGINT)")

    def _log_scheduler_status(self) -> None:
        """Log status of all schedulers."""
        logger.info("Scheduler status:")

        # Data Fetch Scheduler
        try:
            from app.services.data_fetch_scheduler import scheduler

            status = scheduler.get_status()
            logger.info(
                f"  Data Fetch: running={status.get('running')}, interval={status.get('interval')}s"
            )
        except Exception:
            logger.warning("  Data Fetch: status unavailable")

        # Quota Enforcement Scheduler
        try:
            from app.services.quota_enforcement_scheduler import enforcement_scheduler

            status = enforcement_scheduler.get_status()
            logger.info(
                f"  Quota Enforcement: running={status.get('running')}, interval={status.get('interval')}s"
            )
        except Exception:
            logger.warning("  Quota Enforcement: status unavailable")

        # Autonomous Scheduler
        try:
            from app.services.autonomous_scheduler import AutonomousScheduler

            inst = AutonomousScheduler.instance()
            logger.info(
                f"  Autonomous: running={inst._thread.is_alive() if inst._thread else False}"
            )
        except Exception:
            logger.warning("  Autonomous: status unavailable")

        # Alert Compensation Worker
        try:
            from app.services.alert_compensation_worker import compensation_worker

            logger.info(f"  Alert Compensation: running={compensation_worker.is_running()}")
        except Exception:
            logger.warning("  Alert Compensation: status unavailable")

        # Scheduler Health Monitor
        try:
            from app.services.scheduler_health_monitor import health_monitor

            logger.info(f"  Health Monitor: running={health_monitor.is_running()}")
        except Exception:
            logger.warning("  Health Monitor: status unavailable")

    def _run_loop(self) -> None:
        """Main run loop."""
        logger.info("Entering main loop - waiting for shutdown signal")

        while not self._stop_event.is_set():
            # Periodic health check (every 60 seconds)
            self._stop_event.wait(60)

            if not self._stop_event.is_set():
                # Log health status
                self._log_health_status()

        # Graceful shutdown
        self._shutdown()

    def _log_health_status(self) -> None:
        """Log periodic health status."""
        try:
            # Check if schedulers are still running
            # This is a lightweight check without full status dump
            pass  # Intentionally minimal - detailed status logged on startup/shutdown
        except Exception as e:
            logger.warning(f"Health status check failed: {e}")

    def _shutdown(self) -> None:
        """Perform graceful shutdown."""
        logger.info("=" * 60)
        logger.info("Initiating graceful shutdown...")
        logger.info("=" * 60)

        # Stop autonomous scheduler first (it may have active workflows)
        try:
            from app.services.autonomous_scheduler import AutonomousScheduler

            inst = AutonomousScheduler.instance()
            logger.info("Stopping autonomous scheduler...")
            inst.stop()
            logger.info("Autonomous scheduler stopped")
        except Exception as e:
            logger.warning(f"Error stopping autonomous scheduler: {e}")

        # Stop other schedulers
        # Note: Most schedulers use daemon threads and will be terminated automatically
        # but we try to stop them gracefully

        # Data Fetch Scheduler
        try:
            from app.services.data_fetch_scheduler import scheduler

            if scheduler.is_running():
                logger.info("Stopping data fetch scheduler...")
                scheduler.stop()
                logger.info("Data fetch scheduler stopped")
        except Exception as e:
            logger.warning(f"Error stopping data fetch scheduler: {e}")

        # Quota Enforcement Scheduler
        try:
            from app.services.quota_enforcement_scheduler import enforcement_scheduler

            if enforcement_scheduler.is_running():
                logger.info("Stopping quota enforcement scheduler...")
                enforcement_scheduler.stop()
                logger.info("Quota enforcement scheduler stopped")
        except Exception as e:
            logger.warning(f"Error stopping quota enforcement scheduler: {e}")

        # Alert Compensation Worker
        try:
            from app.services.alert_compensation_worker import compensation_worker

            if compensation_worker.is_running():
                logger.info("Stopping alert compensation worker...")
                compensation_worker.stop()
                logger.info("Alert compensation worker stopped")
        except Exception as e:
            logger.warning(f"Error stopping alert compensation worker: {e}")

        # Scheduler Health Monitor
        try:
            from app.services.scheduler_health_monitor import health_monitor

            if health_monitor.is_running():
                logger.info("Stopping scheduler health monitor...")
                health_monitor.stop()
                logger.info("Scheduler health monitor stopped")
        except Exception as e:
            logger.warning(f"Error stopping scheduler health monitor: {e}")

        logger.info("Graceful shutdown complete")
        logger.info("=" * 60)


def main() -> None:
    """Main entry point."""
    worker = SchedulerWorker()
    worker.start()


if __name__ == "__main__":
    main()
