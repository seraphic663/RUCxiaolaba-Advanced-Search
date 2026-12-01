"""Subprocess command assembly, quota preparation, and crawler job execution."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from crawler.automatic_quota import AUTOMATIC_QUOTA_DATE_ENV, AUTOMATIC_QUOTA_KIND_ENV
from crawler.lock import database_write_lock
from crawler.manual_quota import exclusive_control_lock
from crawler.task_routing import LIST1_DUE_EXIT, LIST_SCAN_ERROR_EXIT
from storage.post_writer import SQLitePostStore

if TYPE_CHECKING:
    from jobs.scheduler import ActiveListRound, JobResult


def _sched():
    from jobs import scheduler

    return scheduler


def monitoring_since(
    name: str,
    *,
    at: datetime | None = None,
) -> str:
    """Return a rolling source-time boundary for a monitoring list job.

    ``CRAWLER_TRICKLE_SINCE`` was a historical bootstrap cutoff.  Reusing it
    for daily monitoring made every page since June look fresh and defeated
    the old-page stop.  Monitoring now uses a small rolling window instead:
    new-post discovery covers one day, while the active feed keeps three days
    because its update stream is less stable.
    """
    s = _sched()

    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    hours = (
        s.TRICKLE_NEW_LOOKBACK_HOURS
        if name == "discover_new"
        else s.TRICKLE_FRESH_COVERAGE_HOURS
    )
    return (at - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def monitoring_list_args(
    name: str,
    *,
    at: datetime | None = None,
) -> list[str]:
    """Apply the rolling cutoff and per-feed bounds to monitoring scans."""
    s = _sched()

    if name not in s.TRICKLE_JOBS:
        return s.job_args(name)
    args = s.job_args(name)
    if name not in {"discover_new", "discover_active"}:
        return args
    if not all(
        flag in args
        for flag in ("--max-pages", "--min-pages", "--no-action-page-threshold")
    ):
        return args

    if name == "discover_new":
        max_pages = s.DISCOVER_LATEST_REGULAR_PAGES
        min_pages = 1
    else:
        max_pages = s.DISCOVER_ACTIVE_REGULAR_PAGES
        min_pages = min(3, max_pages)
    args = s.replace_arg(args, "--since", s.monitoring_since(name, at=at))
    args = s.replace_arg(args, "--max-pages", max_pages)
    args = s.replace_arg(args, "--min-pages", min_pages)
    args = s.replace_arg(args, "--old-page-threshold", s.LIST_OLD_PAGE_THRESHOLD)
    return s.replace_arg(args, "--no-action-page-threshold", 1)


def record_failed_crawler_run(
    *,
    name: str,
    started_at: str,
    source_calls: int,
    returncode: int,
    error_kind: str,
    stderr: str,
    lane_id: str = "",
    db_path: str | Path | None = None,
) -> None:
    s = _sched()
    command = {
        "bootstrap_new": "discover-latest",
        "discover_new": "discover-latest",
        "discover_active": "discover-active",
        "trickle_fill": "trickle-fill",
        "trickle_fill_history": "trickle-fill:history_detail",
        "phase1": "scan-id-range:history_detail",
    }.get(name, name.replace("_", "-"))
    stats = {
        "source_calls": max(0, int(source_calls)),
        "source_calls_source": "quota_counter_delta",
        "lane_id": str(lane_id or ""),
        "cookie_lane_requests": (
            {str(lane_id): max(0, int(source_calls))} if lane_id else {}
        ),
        "errors": 1,
        "rate_limited": error_kind == "rate_limited",
        "scheduler_failed": True,
        "scheduler_job": name,
        "returncode": int(returncode),
        "error_kind": str(error_kind or "process_error"),
        "stderr_tail": str(stderr or "")[-2000:],
    }
    target_db = str(db_path or s.DB_PATH)
    try:
        with database_write_lock(target_db, 30):
            with SQLitePostStore(target_db) as store:
                store.record_crawler_run(
                    command=command,
                    stats=stats,
                    started_at=started_at,
                    commit=True,
                )
    except Exception as exc:
        print(
            f"[scheduler] failed to record job history name={name}: {exc}",
            file=sys.stderr,
            flush=True,
        )


def prepare_job(name: str, *, lane_id: str | None = None) -> tuple[list[str] | None, str]:
    s = _sched()
    lock_path = s.QUOTA_PATH.with_name(s.QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(lock_path):
        args = s.monitoring_list_args(name, at=s.beijing_now())
        kind = s.job_budget_kind(name)
        if not kind:
            return args, ""
        if not s.pool_supports_job(name):
            return None, f"cookie_pool_no_lane_for_task={s.job_task_type(name)}"
        if kind in s.UNMETERED_LIST_KINDS:
            planned = s.planned_job_calls(name, args)
            if lane_id is None:
                lane_id = s.job_lane_id(name)
            if lane_id and s.cookie_pool_budget("total", lane_id):
                remaining = s.remaining_budget(kind, s.load_quota(), lane_id=lane_id)
                if remaining <= 0:
                    return None, "lane_total_budget_exhausted"
                return args, f"{kind} lane={lane_id} total_remaining={remaining} planned_max={planned}"
            lane_note = f" lane={lane_id}" if lane_id else ""
            return args, (
                f"{kind}_observation_unmetered{lane_note} planned_max={planned}"
            )
        quota = s.load_quota()
        if lane_id is None:
            lane_id = s.job_lane_id(name)
        if name == "trickle_fill" and lane_id and s.cookie_pool_specs():
            window = s.active_detail_window()
            if window is None:
                return None, (
                    "quota_window_locked_until="
                    f"{s.next_detail_window_start().isoformat()}"
                )
        remaining = s.remaining_budget(kind, quota, lane_id=lane_id)
        if remaining <= 0:
            if name == "trickle_fill" and lane_id and s.cookie_pool_specs():
                if not s.any_detail_window_remaining(quota):
                    return None, (
                        "quota_window_locked_until="
                        f"{s.next_detail_window_start().isoformat()}"
                    )
            if s.quota_release_fraction_for_kind(kind, lane_id=lane_id) <= 0:
                return None, (
                    f"{kind}_quota_window_locked_until="
                    f"{s.next_quota_release_for_kind(kind, lane_id=lane_id).isoformat()}"
                )
            return None, f"{kind}_budget_exhausted"
        if name in {"discover_new", "discover_active"}:
            max_pages = max(
                1,
                min(int(args[args.index("--max-pages") + 1]), remaining),
            )
            args = s.replace_arg(args, "--max-pages", max_pages)
        elif name in {"trickle_fill", "trickle_fill_history"}:
            fixed_detail_window = (
                name == "trickle_fill" and lane_id and s.cookie_pool_specs()
            )
            if fixed_detail_window:
                remaining = min(remaining, s.DETAIL_WINDOW_BATCH_LIMIT)
            requested_limit = (
                s.DETAIL_WINDOW_BATCH_LIMIT
                if fixed_detail_window
                else int(args[args.index("--limit") + 1])
            )
            args = s.replace_arg(
                args,
                "--limit",
                max(1, min(requested_limit, remaining)),
            )
        planned = s.planned_job_calls(name, args)
        lane_note = f" lane={lane_id}" if lane_id else ""
        if name == "trickle_fill" and lane_id and s.cookie_pool_specs():
            window = s.active_detail_window()
            window_name = window[0] if window else "none"
            return args, (
                f"detail_window={window_name} calls_remaining={remaining}"
                f"{lane_note} planned_max={planned}"
            )
        return args, (
            f"{kind}_calls_available={remaining}{lane_note} planned_max={planned}"
        )


def job_args(name: str) -> list[str]:
    s = _sched()
    if name in s.TRICKLE_JOBS:
        return list(s.TRICKLE_JOBS[name])
    if name == "phase1":
        from_date = (datetime.now(s.CHINA_TZ).date() - timedelta(days=7)).isoformat()
        return [
            "scan-id-range",
            "--from-date",
            from_date,
            "--workers",
            "10",
            "--chunk-size",
            "500",
            "--lock-timeout",
            "21600",
        ]
    return s.JOBS[name]


def run_job(
    name: str,
    *,
    active_round: ActiveListRound | None = None,
    list1_due_at: float | None = None,
    list1_coverage: bool = False,
) -> JobResult:
    s = _sched()
    task_date = active_round.task_date if active_round else s.quota_date()
    lane_id = active_round.lane_id if active_round else s.job_lane_id(name)
    args, quota_note = s.prepare_job(name, lane_id=lane_id)
    if args is None:
        print(f"[scheduler] skip {name} reason={quota_note}", flush=True)
        deferred_until = 0.0
        if "_quota_window_locked_until=" in quota_note or quota_note.startswith(
            "quota_window_locked_until="
        ):
            try:
                release_at = datetime.fromisoformat(
                    quota_note.rsplit("=", 1)[1]
                )
                deferred_until = release_at.timestamp()
            except (TypeError, ValueError):
                deferred_until = 0.0
        return s.JobResult(
            succeeded=True,
            error_kind="quota_window_locked" if deferred_until else "",
            stderr=quota_note,
            deferred_until=deferred_until,
            lane_id=lane_id,
        )
    if quota_note:
        print(f"[scheduler] quota {name} {quota_note}", flush=True)
    if list1_coverage:
        args = [*args, "--list1-coverage"]
    if active_round is not None:
        args = s.replace_arg(args, "--since", active_round.since)
        args.extend(["--active-round-id", active_round.round_id])
        if list1_due_at is not None:
            args.extend(["--yield-at-monotonic", str(list1_due_at)])
    command = [
        sys.executable,
        str(s.ROOT / "crawler_db.py"),
        *args,
        "--db-path",
        s.DB_PATH,
        "--config",
        s.CONFIG_PATH,
    ]
    if str(s.COOKIE_POOL_PATH or "").strip():
        command.extend(["--cookie-pool", s.COOKIE_POOL_PATH])
    child_env = os.environ.copy()
    child_env["CRAWLER_EVENING_LIST_RESERVE"] = str(s.EVENING_LIST_RESERVE)
    child_env["SQLITE_DB"] = s.DB_PATH
    child_env["CRAWLER_QUOTA_FILE"] = str(s.QUOTA_PATH)
    child_env["CRAWLER_QUOTA_HISTORY_FILE"] = str(s.QUOTA_HISTORY_PATH)
    child_env["CRAWLER_PAUSE_FILE"] = str(s.PAUSE_PATH)
    if str(s.COOKIE_POOL_PATH or "").strip():
        child_env["CRAWLER_COOKIE_POOL"] = s.COOKIE_POOL_PATH
        if lane_id:
            # The scheduler's lane choice must survive the process boundary.
            # Without this pin, a fresh CookiePoolClient would reset its local
            # counters and route one task across both cookies again.
            child_env["CRAWLER_COOKIE_POOL_LANE"] = lane_id
        else:
            child_env.pop("CRAWLER_COOKIE_POOL_LANE", None)
    kind = s.job_budget_kind(name)
    if kind:
        child_env[AUTOMATIC_QUOTA_KIND_ENV] = kind
    else:
        child_env.pop(AUTOMATIC_QUOTA_KIND_ENV, None)
        child_env.pop(AUTOMATIC_QUOTA_DATE_ENV, None)
    run_started_at = s.beijing_now().isoformat()
    before_date, before_calls = s.quota_counter_snapshot(kind, lane_id=lane_id)
    if kind:
        # A delayed or long-running child must not spend the next day's quota,
        # even if it survives until the next open detail window.
        child_env[AUTOMATIC_QUOTA_DATE_ENV] = task_date
    route = s.job_task_type(name)
    route_note = f" task={route}" if route else ""
    if lane_id:
        route_note += f" lane={lane_id}"
    print(f"[scheduler] start {name}{route_note}", flush=True)
    try:
        result = subprocess.run(
            command,
            cwd=s.ROOT,
            env=child_env,
            check=False,
            text=True,
            stderr=subprocess.PIPE,
        )
    except Exception as exc:
        after_date, after_calls = s.quota_counter_snapshot(kind, lane_id=lane_id)
        source_calls = (
            max(0, after_calls - before_calls)
            if before_date == after_date
            else max(0, after_calls)
        )
        s.record_failed_crawler_run(
            name=name,
            started_at=run_started_at,
            source_calls=source_calls,
            returncode=-1,
            error_kind=type(exc).__name__,
            stderr=str(exc),
            lane_id=lane_id,
        )
        raise
    stderr = result.stderr or ""
    if stderr:
        print(stderr, file=sys.stderr, end="" if stderr.endswith("\n") else "\n")
    print(f"[scheduler] done {name} exit={result.returncode}", flush=True)
    after_date, after_calls = s.quota_counter_snapshot(kind, lane_id=lane_id)
    source_calls = (
        max(0, after_calls - before_calls)
        if before_date == after_date
        else max(0, after_calls)
    )
    yielded = active_round is not None and result.returncode == LIST1_DUE_EXIT
    scan_error_recorded = name in {"discover_new", "discover_active"} and result.returncode == LIST_SCAN_ERROR_EXIT
    error_kind = s.classify_error(stderr)
    if yielded:
        error_kind = "list1_due"
    elif scan_error_recorded:
        error_kind = "list_scan_error"
    job_result = s.JobResult(
        succeeded=result.returncode == 0 or yielded,
        error_kind=error_kind,
        stderr=stderr,
        returncode=result.returncode,
        source_calls=source_calls,
        lane_id=lane_id,
    )
    if not job_result.succeeded and not scan_error_recorded:
        s.record_failed_crawler_run(
            name=name,
            started_at=run_started_at,
            source_calls=source_calls,
            returncode=job_result.returncode,
            error_kind=job_result.error_kind,
            stderr=job_result.stderr,
            lane_id=lane_id,
        )
    return job_result


def phase1_delay() -> float:
    s = _sched()
    if not s.PHASE1_MARKER.exists():
        s.PHASE1_MARKER.touch()
    elapsed = max(0.0, time.time() - s.PHASE1_MARKER.stat().st_mtime)
    return max(60.0, s.PHASE1_INTERVAL - elapsed)
