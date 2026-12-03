"""
Open ACE - Data Fetch Scheduler

Background scheduler for automatic data fetching at configurable intervals.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Configuration - can be overridden via environment variables
SCHEDULER_IMPLEMENTATION = os.environ.get(
    "SCHEDULER_IMPLEMENTATION", "threading"
).lower()  # threading, gevent, apscheduler

# Try to import APScheduler
try:
    from apscheduler.schedulers.background import BackgroundScheduler  # noqa: F401
    from apscheduler.triggers.interval import IntervalTrigger  # noqa: F401

    APSCHEDULER_AVAILABLE = True
except ImportError:
    APSCHEDULER_AVAILABLE = False
    logger.warning("APScheduler not available, falling back to threading")


class DataFetchScheduler:
    """
    Background scheduler for automatic data fetching.

    Runs data fetch scripts at configurable intervals.
    """

    _instance: DataFetchScheduler | None = None
    _lock = threading.Lock()
    _initialized: bool

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._thread = None
        self._stop_event = threading.Event()
        self._interval = 300  # Default: 5 minutes
        self._enabled = True
        self._running = False
        self._last_run = None
        self._next_run = None
        self._heartbeat = None
        self._last_result_summary = None  # Summary of last fetch results for get_status()
        self._initialized = True
        self._implementation = SCHEDULER_IMPLEMENTATION
        if self._implementation == "apscheduler" and not APSCHEDULER_AVAILABLE:
            # Normalize to the backend that will actually start: start()
            # already falls back to threading, but is_running()/get_status()
            # branch on _implementation and would otherwise report a started
            # threading scheduler as not running (self._scheduler is None).
            self._implementation = "threading"
        self._scheduler = None  # APScheduler instance
        logger.info(f"DataFetchScheduler initialized (implementation: {self._implementation})")

    def configure(self, interval: int | None = None, enabled: bool | None = None):
        """
        Configure the scheduler.

        Args:
            interval: Fetch interval in seconds.
            enabled: Whether auto fetch is enabled.
        """
        if interval is not None:
            self._interval = max(60, interval)  # Minimum 1 minute
            logger.info(f"Data fetch interval set to {self._interval} seconds")

        if enabled is not None:
            self._enabled = enabled
            logger.info(f"Data fetch enabled: {self._enabled}")

    def start(self):
        """Start the scheduler."""
        if self._running:
            logger.warning("DataFetchScheduler is already running")
            return

        if not self._enabled:
            logger.info("DataFetchScheduler is disabled, not starting")
            return

        self._stop_event.clear()

        if self._implementation == "apscheduler" and APSCHEDULER_AVAILABLE:
            self._start_apscheduler()
        elif self._implementation == "gevent":
            self._start_gevent()
        else:
            self._start_threading()

        self._running = True
        logger.info(
            f"DataFetchScheduler started (implementation: {self._implementation}, interval: {self._interval}s)"
        )

        # Issue #2820: Clear cache to ensure immediate status visibility
        try:
            from app.services.scheduler_status_reader import clear_cache

            clear_cache("data_fetch")
        except Exception as e:
            logger.warning(f"Failed to clear cache after start: {e}")

    def _start_threading(self):
        """Start using threading backend."""
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _start_gevent(self):
        """Start using gevent greenlets."""
        try:
            import gevent
            import gevent.event

            self._gevent_stop_event = gevent.event.Event()

            def gevent_loop():

                self._next_run = datetime.now().timestamp() + self._interval
                while not self._gevent_stop_event.is_set():
                    gevent.sleep(self._interval)
                    self._run_fetch()
                    self._heartbeat = datetime.now(timezone.utc).replace(tzinfo=None)
                    self._next_run = datetime.now().timestamp() + self._interval

            self._greenlet = gevent.spawn(gevent_loop)
            logger.info("Started gevent-based scheduler")

        except ImportError:
            logger.warning("gevent not available, falling back to threading")
            self._implementation = "threading"  # keep is_running() consistent
            self._start_threading()

    def _start_apscheduler(self):
        """Start using APScheduler backend."""
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.interval import IntervalTrigger

        self._scheduler = BackgroundScheduler()
        self._scheduler.add_job(
            self._run_fetch_with_heartbeat,
            IntervalTrigger(seconds=self._interval),
            id="data_fetch",
            name="Data Fetch",
            replace_existing=True,
        )
        self._scheduler.start()

    def _run_fetch_with_heartbeat(self):
        """Run fetch and update heartbeat."""
        self._run_fetch()

        self._heartbeat = datetime.now(timezone.utc).replace(tzinfo=None)

    def stop(self):
        """Stop the scheduler."""
        if self._implementation == "apscheduler" and self._scheduler:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
        elif self._implementation == "gevent" and hasattr(self, "_greenlet"):
            self._gevent_stop_event.set()
            self._greenlet.kill()
        elif self._thread is not None:
            self._stop_event.set()
            self._thread.join(timeout=5)

        self._running = False
        logger.info("DataFetchScheduler stopped")

        # Issue #2820: Clear cache to ensure immediate status visibility
        try:
            from app.services.scheduler_status_reader import clear_cache

            clear_cache("data_fetch")
        except Exception as e:
            logger.warning(f"Failed to clear cache after stop: {e}")

    def is_running(self) -> bool:
        """Check if the scheduler is running."""
        if self._implementation == "apscheduler":
            return bool(self._running and self._scheduler and self._scheduler.running)
        elif self._implementation == "gevent":
            return self._running and hasattr(self, "_greenlet") and not self._greenlet.dead
        return self._running and self._thread is not None and self._thread.is_alive()

    def get_status(self) -> dict:
        """Get scheduler status.

        Issue #2820: Returns cross-process status when local scheduler is not running.
        """
        # If local scheduler is running, return local status (real-time, accurate)
        if self._running:
            return self._get_local_status()

        # Local scheduler not running: read from shared storage (cross-process)
        return self._get_shared_status()

    def _get_local_status(self) -> dict:
        """Get local process status (when scheduler is running in this process)."""
        from datetime import datetime as dt

        next_run_str = None
        if self._next_run:
            try:
                next_run_dt = dt.fromtimestamp(self._next_run)
                next_run_str = next_run_dt.isoformat()
            except (TypeError, ValueError):
                pass

        # Check heartbeat freshness
        heartbeat_age = None
        if self._heartbeat:
            heartbeat_age = (
                dt.now(timezone.utc).replace(tzinfo=None) - self._heartbeat
            ).total_seconds()

        heartbeat_ok = heartbeat_age is not None and heartbeat_age < self._interval + 60

        return {
            "running": self.is_running(),
            "enabled": self._enabled,
            "interval": self._interval,
            "implementation": self._implementation,
            "last_run": self._last_run.isoformat() if self._last_run else None,
            "next_run": next_run_str,
            "heartbeat": self._heartbeat.isoformat() if self._heartbeat else None,
            "heartbeat_age_seconds": heartbeat_age,
            "heartbeat_ok": heartbeat_ok,
            "last_result_summary": self._last_result_summary,
            "worker_id": None,  # Not available in local status
            "health_status": "healthy" if heartbeat_ok else "stale",
            "cache_age_seconds": None,
            "cache_hit": None,
        }

    def _get_shared_status(self) -> dict:
        """Get shared status from database (when scheduler is running in another process).

        Issue #2820: Read from scheduler_leaders table for cross-process visibility.
        """
        try:
            from app.services.scheduler_status_reader import get_scheduler_status

            status = get_scheduler_status("data_fetch", self._interval)

            # Merge with local configuration
            status["enabled"] = self._enabled
            status["interval"] = self._interval
            status["implementation"] = self._implementation
            status["last_result_summary"] = None  # Not available cross-process

            return status

        except Exception as e:
            logger.error(f"Failed to get shared scheduler status: {e}")
            return {
                "running": "unknown",
                "enabled": self._enabled,
                "interval": self._interval,
                "implementation": self._implementation,
                "last_run": None,
                "next_run": None,
                "heartbeat": None,
                "heartbeat_age_seconds": None,
                "heartbeat_ok": None,
                "last_result_summary": None,
                "worker_id": None,
                "health_status": "unknown",
                "cache_age_seconds": None,
                "cache_hit": None,
                "error": "database_unavailable",
            }

    def _run_loop(self):
        """Main scheduler loop."""

        # Calculate next run time
        self._next_run = datetime.now().timestamp() + self._interval

        while not self._stop_event.is_set():
            # Wait for the interval or stop event
            if self._stop_event.wait(timeout=self._interval):
                break

            # Run fetch
            self._run_fetch()

            # Update heartbeat
            self._heartbeat = datetime.now(timezone.utc).replace(tzinfo=None)

            # Update next run time
            self._next_run = datetime.now().timestamp() + self._interval

    def _run_fetch(self):
        """Run the data fetch scripts with distributed lock (Issue #2187)."""
        import time

        from app.repositories.database import Database
        from app.routes.fetch import run_fetch_scripts
        from app.services.leader_election import LeaderElectionClient
        from app.services.scheduler_run_status import compute_data_fetch_status

        # Acquire distributed lock for this job
        db = Database()
        client = LeaderElectionClient("data_fetch", db, strategy="heartbeat", lock_timeout=1800)

        if not client.try_acquire_leadership():
            logger.info("Data fetch skipped - not leader")
            client.record_run("skipped")
            return

        start_time = time.time()
        status = "completed"
        error_message = None

        logger.info("Starting scheduled data fetch...")
        self._last_run = datetime.now(timezone.utc).replace(tzinfo=None)

        try:
            results = run_fetch_scripts()

            # Compute status using unified logic (Issue #2822)
            status, error_message, result_summary = compute_data_fetch_status(results)
            self._last_result_summary = result_summary

            # Log the result
            log_status = result_summary.get("status", status)
            logger.info(f"Scheduled data fetch finished: {log_status}")

        except Exception as e:
            status = "failed"
            error_message = str(e)
            self._last_result_summary = {"status": "failed", "error": "exception"}
            logger.exception(f"Error in scheduled data fetch: {e}")

        # Refresh materialized views for PostgreSQL
        try:
            self._refresh_materialized_views()
        except Exception as e:
            logger.warning(f"Materialized views refresh failed: {e}")

        # Safety net: aggregate user_daily_stats periodically
        try:
            self._aggregate_user_stats()
        except Exception as e:
            logger.warning(f"User stats aggregation failed: {e}")

        # Refresh daily_stats table (aggregate from daily_messages)
        try:
            self._refresh_daily_stats()
        except Exception as e:
            logger.warning(f"Daily stats refresh failed: {e}")

        # Refresh usage_summary table
        try:
            self._refresh_usage_summary()
        except Exception as e:
            logger.warning(f"Usage summary refresh failed: {e}")

        # Check quotas after data is fresh
        try:
            self._check_quotas()
        except Exception as e:
            logger.warning(f"Quota check failed: {e}")

        # Optionally synchronize Feishu org structure.
        try:
            self._maybe_sync_feishu_org()
        except Exception as e:
            logger.warning(f"Feishu org sync failed: {e}")

        # Optionally synchronize DingTalk org structure.
        try:
            self._maybe_sync_dingtalk_org()
        except Exception as e:
            logger.warning(f"DingTalk org sync failed: {e}")

        # Optionally synchronize LDAP/AD org structure.
        try:
            self._maybe_sync_ldap_org()
        except Exception as e:
            logger.warning(f"LDAP org sync failed: {e}")

        # Record execution
        duration_ms = int((time.time() - start_time) * 1000)
        client.record_run(status, duration_ms, error_message)
        client.release_leadership()

    def _refresh_materialized_views(self):
        """Refresh materialized views for PostgreSQL performance optimization."""
        from app.repositories.database import Database, is_postgresql

        if not is_postgresql():
            return

        try:
            db = Database()
            # Check if session_stats materialized view exists
            mv_check = db.fetch_one(
                "SELECT EXISTS (SELECT FROM pg_matviews WHERE matviewname = 'session_stats')"
            )
            if mv_check and mv_check.get("exists", False):
                db.execute("REFRESH MATERIALIZED VIEW session_stats")
                logger.info("Refreshed session_stats materialized view")
        except Exception as e:
            logger.warning(f"Error refreshing materialized views: {e}")

    def _aggregate_user_stats(self):
        """Safety net: aggregate user_daily_stats periodically."""
        try:
            from app.services.user_stats_aggregator import aggregate_user_stats_background

            aggregate_user_stats_background()
        except Exception as e:
            logger.warning(f"Scheduled user stats aggregation failed: {e}")

    def _refresh_daily_stats(self):
        """Refresh daily_stats table by aggregating from daily_messages."""
        from app.repositories.daily_stats_repo import DailyStatsRepository

        try:
            daily_stats_repo = DailyStatsRepository()
            daily_stats_repo.refresh_stats()
            logger.info("Daily stats refreshed")
        except Exception as e:
            logger.warning(f"Daily stats refresh failed: {e}")

    def _refresh_usage_summary(self):
        """Refresh usage_summary table after new data is fetched."""
        from app.services.summary_service import SummaryService

        try:
            summary_service = SummaryService()
            summary_service.refresh_summary()
            logger.info("Usage summary refreshed")
        except Exception as e:
            logger.warning(f"Usage summary refresh failed: {e}")

    def _check_quotas(self):
        """Check all users' quotas and enforce limits after data refresh."""
        from datetime import datetime as dt

        from app.repositories.database import (
            Database,
            adapt_boolean_condition,
            adapt_sql,
            is_postgresql,
        )

        bigint_cast = "::bigint" if is_postgresql() else ""
        today = dt.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d")
        month_start = dt.now(timezone.utc).replace(tzinfo=None).replace(day=1).strftime("%Y-%m-%d")
        db = Database()

        exceeded_users = set()

        try:
            # Find users who exceeded their daily quota
            daily_rows = db.fetch_all(
                adapt_sql(f"""
                    SELECT uds.user_id, uds.requests AS today_requests,
                           uds.tokens AS today_tokens, u.username,
                           u.daily_request_quota, u.daily_token_quota
                    FROM user_daily_stats uds
                    JOIN users u ON uds.user_id = u.id
                    WHERE uds.date = ?
                      AND {adapt_boolean_condition("u.is_active", True)}
                      AND (
                        uds.requests >= COALESCE(u.daily_request_quota, 999999)
                        OR uds.tokens >= COALESCE(u.daily_token_quota, 999999){bigint_cast} * 1000000
                      )
                """),
                (today,),
            )

            for row in daily_rows:
                exceeded_users.add(row["user_id"])
                self._enforce_user_quota(row, today, "daily")

            # Find users who exceeded their monthly quota
            monthly_rows = db.fetch_all(
                adapt_sql(f"""
                    SELECT u.id AS user_id, SUM(uds.requests) AS month_requests,
                           SUM(uds.tokens) AS month_tokens, u.username,
                           u.monthly_request_quota, u.monthly_token_quota
                    FROM user_daily_stats uds
                    JOIN users u ON uds.user_id = u.id
                    WHERE uds.date >= ? AND uds.date <= ?
                      AND {adapt_boolean_condition("u.is_active", True)}
                      AND u.monthly_token_quota IS NOT NULL
                    GROUP BY u.id, u.username, u.monthly_request_quota, u.monthly_token_quota
                    HAVING SUM(uds.requests) >= COALESCE(u.monthly_request_quota, 999999)
                        OR SUM(uds.tokens) >= COALESCE(u.monthly_token_quota, 999999){bigint_cast} * 1000000
                """),
                (month_start, today),
            )

            for row in monthly_rows:
                if row["user_id"] not in exceeded_users:
                    self._enforce_user_quota(row, today, "monthly", month_prefix="month_")

        except Exception as e:
            logger.error(f"Quota enforcement check failed: {e}")

    def _enforce_user_quota(self, row, today, period, month_prefix=""):
        """Enforce quota for a single exceeded user."""
        user_id = row["user_id"]
        username = row.get("username", "")
        action_key = f"{user_id}:quota_exceeded:{today}:{period}"

        if not hasattr(self, "_enforced_users"):
            self._enforced_users: set[str] = set()
        if action_key in self._enforced_users:
            return

        # Create alert using transactional dual-write
        try:
            req_key = f"{month_prefix}requests" if month_prefix else "today_requests"
            tok_key = f"{month_prefix}tokens" if month_prefix else "today_tokens"
            req_quota_key = (
                f"{month_prefix}request_quota" if month_prefix else "daily_request_quota"
            )
            tok_quota_key = f"{month_prefix}token_quota" if month_prefix else "daily_token_quota"

            tokens_pct = (
                row[tok_key] / (row[tok_quota_key] * 1_000_000) * 100
                if row.get(tok_quota_key)
                else 0
            )
            requests_pct = row[req_key] / row[req_quota_key] * 100 if row.get(req_quota_key) else 0
            max_pct = max(tokens_pct, requests_pct)

            # Use transactional alert creation
            from app.modules.governance.alert_transaction_manager import (
                create_quota_alert_transactional,
            )

            success, alert_id = create_quota_alert_transactional(
                user_id=user_id,
                username=username,
                usage_percent=max_pct,
                quota_type=(
                    f"{period}_requests" if requests_pct >= tokens_pct else f"{period}_tokens"
                ),
            )

            if success:
                logger.info(
                    f"Created quota alert for user {user_id} "
                    f"({period}, {max_pct:.1f}%, alert_id={alert_id})"
                )
            else:
                logger.warning(f"Failed to create quota alert for user {user_id}")

        except Exception as e:
            logger.warning(f"Failed to create quota alert for user {user_id}: {e}")

        # Terminate active sessions
        try:
            from app.modules.workspace.session_manager import (
                SessionManager,
                is_autonomous_workflow_session,
            )

            sm = SessionManager()
            active_sessions = sm.get_active_sessions(user_id)
            for session in active_sessions:
                if is_autonomous_workflow_session(session):
                    logger.info(
                        "Deferring quota enforcement for autonomous workflow session %s "
                        "to AutonomousScheduler",
                        session.session_id[:8],
                    )
                    continue
                try:
                    sm.complete_session(session.session_id)
                    logger.info(
                        f"Completed session {session.session_id[:8]} for user {user_id} ({period} quota exceeded)"
                    )
                except Exception as e:
                    logger.warning(f"Failed to complete session {session.session_id[:8]}: {e}")
        except Exception as e:
            logger.warning(f"Failed to terminate sessions for user {user_id}: {e}")

        self._enforced_users.add(action_key)
        self._enforced_users = {k for k in self._enforced_users if today in k}

        req_key = f"{month_prefix}requests" if month_prefix else "today_requests"
        tok_key = f"{month_prefix}tokens" if month_prefix else "today_tokens"
        logger.warning(
            f"Quota enforced ({period}): user={username}({user_id}), "
            f"requests={row[req_key]}/{row.get('daily_request_quota' if not month_prefix else 'monthly_request_quota')}, "
            f"tokens={row[tok_key]}/{row.get('daily_token_quota' if not month_prefix else 'monthly_token_quota', 0) * 1_000_000}"
        )

    def _maybe_sync_feishu_org(self):
        """Synchronize Feishu org data when auto-sync is enabled."""
        try:
            from app.services.feishu_org_sync import FeishuOrgSyncService

            result = FeishuOrgSyncService().maybe_sync_from_scheduler()
            if result:
                logger.info(
                    "Scheduled Feishu org sync completed: tenant=%s departments=%s users=%s",
                    result.tenant_id,
                    result.departments_seen,
                    result.users_seen,
                )
        except Exception:
            logger.exception("Scheduled Feishu org sync failed")

    def _maybe_sync_dingtalk_org(self):
        """Synchronize DingTalk org data when auto-sync is enabled."""
        try:
            from app.services.dingtalk_org_sync import DingTalkOrgSyncService

            result = DingTalkOrgSyncService().maybe_sync_from_scheduler()
            if result:
                logger.info(
                    "Scheduled DingTalk org sync completed: tenant=%s departments=%s users=%s",
                    result.tenant_id,
                    result.departments_seen,
                    result.users_seen,
                )
        except Exception:
            logger.exception("Scheduled DingTalk org sync failed")

    def _maybe_sync_ldap_org(self):
        """Synchronize LDAP/AD org data when auto-sync is enabled."""
        try:
            from app.services.ldap_org_sync import LdapOrgSyncService

            result = LdapOrgSyncService().maybe_sync_from_scheduler()
            if result:
                logger.info(
                    "Scheduled LDAP org sync completed: provider=%s tenant=%s groups=%s users=%s",
                    result.provider_name,
                    result.tenant_id,
                    result.groups_seen,
                    result.users_seen,
                )
        except Exception:
            logger.exception("Scheduled LDAP org sync failed")


# Global scheduler instance
scheduler = DataFetchScheduler()


def init_scheduler():
    """Initialize and start the data fetch scheduler."""
    import os
    import sys

    # Add scripts/shared to path for config import
    scripts_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "scripts", "shared"
    )
    if scripts_path not in sys.path:
        sys.path.insert(0, scripts_path)

    from config import get_data_fetch_interval, is_data_fetch_enabled  # type: ignore[attr-defined]

    interval = get_data_fetch_interval()
    enabled = is_data_fetch_enabled()

    scheduler.configure(interval=interval, enabled=enabled)

    if enabled:
        scheduler.start()
        logger.info(f"Data fetch scheduler started with interval {interval} seconds")
    else:
        logger.info("Data fetch scheduler is disabled")
