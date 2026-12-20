#!/usr/bin/env python3
"""Run conservative DB crawler updates inside the Railway web service."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from crawler.automatic_quota import AUTOMATIC_QUOTA_DATE_ENV, AUTOMATIC_QUOTA_KIND_ENV
from crawler.config import default_cookie_config
from crawler.cookie_pool import COOKIE_KINDS, CookieLaneSpec, load_cookie_pool_specs
from crawler.id_ledger import ledger_state, set_ledger_state
from crawler.lock import database_write_lock
from crawler.manual_quota import exclusive_control_lock
from jobs.notifier import (
    check_silent_outage,
    notify_cookie_expired,
    notify_recovered_if_needed,
)
from jobs.scheduler_lanes import (
    _has_healthy_budget_for_job,
    _lane_counter,
    _lane_detail_calls,
    _lane_is_paused,
    any_detail_window_remaining,
    cookie_pool_budget,
    cookie_pool_specs,
    ensure_cookie_lane_quota,
    job_lane_id,
    job_task_type,
    pool_supports_job,
    sync_cookie_lane_quotas,
)
from jobs.scheduler_pause import (
    _normalize_pause_entry,
    _write_pause_document,
    active_pause,
    clear_pause,
    handle_rate_limit,
    load_pause,
    normalize_pause,
    save_pause,
    save_pause_until,
)
from jobs.scheduler_quota import (
    now_wall,
    beijing_now,
    quota_date,
    next_beijing_reset,
    quota_release_steps,
    detail_quota_release_steps,
    quota_release_fraction,
    release_fraction_for_steps,
    detail_quota_release_fraction,
    next_detail_quota_release,
    quota_release_fraction_for_kind,
    next_quota_release_for_kind,
    quota_record_release_steps,
    estimated_released_capacity,
    next_quota_release,
    next_quota_release_from_steps,
    quota_source_calls,
    lane_source_calls,
    configured_source_budget,
    configured_admin_budget,
    clamp_detail_budget,
    detail_budget_target,
    next_detail_budget_target,
    append_quota_history,
    rate_limit_pacing_anchor,
    adaptive_source_budget,
    adaptive_scale,
    daily_budget,
    current_source_budget,
    source_pacing_allowance,
    load_quota,
    save_quota,
    refresh_runtime_state,
    detail_night_bounds,
    detail_night_active,
    active_detail_window,
    next_detail_window_start,
    detail_window_remaining,
    pending_list_reserve,
    detail_trickle_interval,
    next_detail_trickle_run,
    initial_detail_window_delay,
    next_detail_window_after_no_work,
    remaining_budget,
    quota_counter_snapshot,
)
from jobs.scheduler_pipeline import (
    save_heartbeat,
    record_scheduler_metrics_snapshot,
    bootstrap_is_complete,
    pipeline_phase,
    set_pipeline_phase,
    ensure_pipeline_phase,
    bootstrap_details_are_complete,
    detail_backfill_is_complete,
    prepare_monitor_cutover,
    monitor_list1_seed_is_complete,
    mark_monitor_list1_seed_complete,
    enable_monitor_jobs,
    enable_remaining_monitor_jobs,
    sync_pipeline_jobs,
    running_heartbeat,
)
from jobs.scheduler_runner import (
    monitoring_since,
    monitoring_list_args,
    record_failed_crawler_run,
    prepare_job,
    job_args,
    run_job,
    phase1_delay,
)
from jobs.scheduler_runtime_config import apply_runtime_config_overrides
from jobs.scheduler_utils import (
    OVERDUE_JOB_PRIORITY,
    _clock_minute,
    _clock_window_minute,
    classify_error,
    env_float,
    env_int,
    env_iso_dates,
    env_nonnegative_int,
    job_budget_kind,
    next_job_run,
    parse_release_steps,
    planned_job_calls,
    quota_key,
    replace_arg,
    select_next_job,
)
from storage.crawler_metrics import (
    format_crawler_pool_snapshot_log,
    metrics_path_for_db,
    record_crawler_pool_snapshot,
)
from storage.post_writer import SQLitePostStore
from crawler.task_routing import (
    LIST1_DUE_EXIT,
    LIST_SCAN_ERROR_EXIT,
    TASK_HISTORY_DETAIL,
    TASK_ID_FOLLOWUP,
    TASK_LIST_ACTIVE,
    TASK_LIST_NEW,
)

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = os.environ.get("SQLITE_DB", "/app/data/posts.db")
CONFIG_PATH = os.environ.get(
    "CRAWLER_CONFIG", str(default_cookie_config(Path(DB_PATH).parent))
)
COOKIE_POOL_PATH = os.environ.get("CRAWLER_COOKIE_POOL", "")
PAUSE_PATH = Path(
    os.environ.get(
        "CRAWLER_PAUSE_FILE",
        str(Path(DB_PATH).with_name(".crawler_pause.json")),
    )
)
QUOTA_PATH = Path(
    os.environ.get(
        "CRAWLER_QUOTA_FILE",
        str(Path(DB_PATH).with_name(".crawler_quota.json")),
    )
)
QUOTA_HISTORY_PATH = Path(
    os.environ.get(
        "CRAWLER_QUOTA_HISTORY_FILE",
        str(Path(DB_PATH).with_name(".crawler_quota_history.jsonl")),
    )
)
HEARTBEAT_PATH = Path(
    os.environ.get(
        "CRAWLER_SCHEDULER_HEARTBEAT_FILE",
        str(Path(DB_PATH).with_name(".crawler_scheduler_heartbeat.json")),
    )
)


NEW_INTERVAL = env_int("CRAWLER_NEW_INTERVAL", 8 * 60 * 60)
REFRESH_INTERVAL = env_int("CRAWLER_REFRESH_INTERVAL", 8 * 60 * 60)
BACKFILL_INTERVAL = env_int("CRAWLER_BACKFILL_INTERVAL", 24 * 60 * 60)
PHASE1_INTERVAL = env_int("CRAWLER_PHASE1_INTERVAL", 7 * 24 * 60 * 60)
PHASE1_MARKER = Path(DB_PATH).with_name(".phase1_weekly_last")
CHINA_TZ = timezone(timedelta(hours=8))
TRICKLE_ENABLED = os.environ.get("CRAWLER_TRICKLE_ENABLED", "0") == "1"
PARALLEL_LANES_ENABLED = os.environ.get("CRAWLER_PARALLEL_LANES", "0") == "1"
LANE_WORKER_MODE = os.environ.get("CRAWLER_LANE_WORKER_MODE", "").strip().lower()
COOKIE_POOL_LANE = os.environ.get("CRAWLER_COOKIE_POOL_LANE", "").strip().lower()
TRICKLE_SINCE = os.environ.get("CRAWLER_TRICKLE_SINCE", "2026-06-25 00:00:00")
DISCOVER_INTERVAL = env_int("CRAWLER_DISCOVER_INTERVAL", 3 * 60 * 60)
NEW_DISCOVER_INTERVAL = env_int(
    "CRAWLER_NEW_DISCOVER_INTERVAL",
    60 * 60,
)
ACTIVE_DISCOVER_INTERVAL = env_int(
    "CRAWLER_ACTIVE_DISCOVER_INTERVAL",
    DISCOVER_INTERVAL,
)
ACTIVE_DISCOVER_OFFSET = env_int(
    "CRAWLER_ACTIVE_DISCOVER_OFFSET",
    30 * 60,
)
BOOTSTRAP_PAGES = env_int("CRAWLER_BOOTSTRAP_PAGES", 20)
BOOTSTRAP_SINCE = os.environ.get(
    "CRAWLER_BOOTSTRAP_SINCE",
    "1970-01-01 00:00:00",
)
BOOTSTRAP_RETRY_INTERVAL = env_int(
    "CRAWLER_BOOTSTRAP_RETRY_INTERVAL",
    60 * 60,
)
TRICKLE_INTERVAL = env_int("CRAWLER_TRICKLE_INTERVAL", 10 * 60)
DAY_TRICKLE_INTERVAL = env_int("CRAWLER_DAY_TRICKLE_INTERVAL", 60 * 60)
NIGHT_TRICKLE_INTERVAL = env_int(
    "CRAWLER_NIGHT_TRICKLE_INTERVAL",
    TRICKLE_INTERVAL,
)
DETAIL_NIGHT_START = os.environ.get("CRAWLER_DETAIL_NIGHT_START", "03:00")
DETAIL_NIGHT_END = os.environ.get("CRAWLER_DETAIL_NIGHT_END", "06:00")
TRICKLE_LIMIT_CAP = env_int("CRAWLER_TRICKLE_LIMIT_CAP", 18)
TRICKLE_LIMIT = min(env_int("CRAWLER_TRICKLE_LIMIT", 18), TRICKLE_LIMIT_CAP)
# Fixed two-window detail policy.  The old trickle/release settings remain
# readable for deployment compatibility, but cookie-pool detail work uses only
# these two targets and the actual per-lane counter for the current day.
DETAIL_WINDOW_BATCH_LIMIT = env_int("CRAWLER_DETAIL_WINDOW_BATCH_LIMIT", 25)
DETAIL_MORNING_START = os.environ.get("CRAWLER_DETAIL_MORNING_START", "01:00")
DETAIL_MORNING_END = os.environ.get("CRAWLER_DETAIL_MORNING_END", "19:00")
DETAIL_MORNING_TARGET = 400
DETAIL_EVENING_START = os.environ.get("CRAWLER_DETAIL_EVENING_START", "19:00")
DETAIL_EVENING_END = os.environ.get("CRAWLER_DETAIL_EVENING_END", "24:00")
DETAIL_DAILY_TARGET = 600
EVENING_LIST_RESERVE = env_nonnegative_int("CRAWLER_EVENING_LIST_RESERVE", 0)
HISTORY_TRICKLE_INTERVAL = env_int(
    "CRAWLER_HISTORY_TRICKLE_INTERVAL",
    30 * 60,
)
HISTORY_TRICKLE_LIMIT = min(
    env_int("CRAWLER_HISTORY_TRICKLE_LIMIT", 12),
    TRICKLE_LIMIT_CAP,
)
TRICKLE_REFRESH_LIMIT = min(
    env_nonnegative_int("CRAWLER_TRICKLE_REFRESH_LIMIT", 5),
    TRICKLE_LIMIT,
)
TRICKLE_OBSERVATION_RETRY_DELAY = env_int(
    "CRAWLER_TRICKLE_OBSERVATION_RETRY_DELAY",
    6 * 60 * 60,
)
TRICKLE_MAX_OBSERVATION_ATTEMPTS = env_int(
    "CRAWLER_TRICKLE_MAX_OBSERVATION_ATTEMPTS",
    2,
)
TRICKLE_TRANSIENT_RETRY_DELAY = env_int(
    "CRAWLER_TRICKLE_TRANSIENT_RETRY_DELAY",
    60 * 60,
)
TRICKLE_MAX_TRANSIENT_ATTEMPTS = env_int(
    "CRAWLER_TRICKLE_MAX_TRANSIENT_ATTEMPTS",
    3,
)
TRICKLE_FRESH_COVERAGE_HOURS = env_int(
    "CRAWLER_TRICKLE_FRESH_COVERAGE_HOURS",
    72,
)
TRICKLE_NEW_LOOKBACK_HOURS = max(
    1,
    env_int("CRAWLER_TRICKLE_NEW_LOOKBACK_HOURS", 24),
)
LIST_OLD_PAGE_THRESHOLD = max(
    1,
    env_int("CRAWLER_LIST_OLD_PAGE_THRESHOLD", 1),
)
TRICKLE_MIN_DELAY = env_float("CRAWLER_TRICKLE_MIN_DELAY", 8.0)
TRICKLE_MAX_DELAY = max(
    TRICKLE_MIN_DELAY,
    env_float("CRAWLER_TRICKLE_MAX_DELAY", 14.0),
)
LIST_PAGE_CAP = 18
LATEST_REGULAR_PAGE_CAP = 6
DISCOVER_LATEST_REGULAR_PAGES = max(
    1,
    min(
        env_int("CRAWLER_DISCOVER_LATEST_REGULAR_PAGES", LATEST_REGULAR_PAGE_CAP),
        LATEST_REGULAR_PAGE_CAP,
    ),
)
DISCOVER_ACTIVE_REGULAR_PAGES = max(
    1,
    min(
        env_int("CRAWLER_DISCOVER_ACTIVE_REGULAR_PAGES", LIST_PAGE_CAP),
        LIST_PAGE_CAP,
    ),
)
COOKIE_ERROR_COOLDOWN = env_int("CRAWLER_COOKIE_ERROR_COOLDOWN", 6 * 60 * 60)
DAILY_LIST_BUDGET = env_int("CRAWLER_DAILY_LIST_BUDGET", 240)
DAILY_NEW_LIST_BUDGET = env_int(
    "CRAWLER_DAILY_NEW_LIST_BUDGET",
    max(1, DAILY_LIST_BUDGET // 3),
)
DAILY_ACTIVE_LIST_BUDGET = env_int(
    "CRAWLER_DAILY_ACTIVE_LIST_BUDGET",
    max(1, DAILY_LIST_BUDGET - DAILY_NEW_LIST_BUDGET),
)
DAILY_DETAIL_BUDGET = env_int("CRAWLER_DAILY_DETAIL_BUDGET", 1000)
DAILY_ADMIN_PREVIEW_BUDGET = env_nonnegative_int("CRAWLER_DAILY_ADMIN_PREVIEW_BUDGET", 20)
DAILY_ADMIN_DETAIL_BUDGET = env_nonnegative_int("CRAWLER_DAILY_ADMIN_DETAIL_BUDGET", 10)
QUOTA_FIRST_RELEASE_HOUR = env_nonnegative_int("CRAWLER_QUOTA_FIRST_RELEASE_HOUR", 11)
QUOTA_SECOND_RELEASE_HOUR = env_nonnegative_int("CRAWLER_QUOTA_SECOND_RELEASE_HOUR", 22)
QUOTA_RELEASE_STEPS_TEXT = os.environ.get(
    "CRAWLER_QUOTA_RELEASE_STEPS",
    "11=0.20,14=0.35,17=0.50,20=0.65,21=0.75,22=0.88,23=0.97,23:30=1.00",
)
DETAIL_QUOTA_RELEASE_STEPS_TEXT = os.environ.get(
    "CRAWLER_DETAIL_QUOTA_RELEASE_STEPS",
    "0=0.05,6=0.10,10=0.20,12=0.38,15=0.58,18=0.74,20=0.84,21=0.91,22=0.97,23=0.99,23:30=1.00",
)
NEW_DETAIL_QUOTA_RELEASE_STEPS_TEXT = os.environ.get(
    "CRAWLER_NEW_DETAIL_QUOTA_RELEASE_STEPS",
    "0=0.05,04:00=0.75,06:00=1.00",
)
# Keep the existing environment variable name for deployment compatibility.
# Every configured ID-followup lane uses the same release profile.
QUOTA_ADAPTIVE_ENABLED = os.environ.get("CRAWLER_QUOTA_ADAPTIVE_ENABLED", "1") == "1"
QUOTA_ADAPTIVE_LOOKBACK_DAYS = env_int("CRAWLER_QUOTA_ADAPTIVE_LOOKBACK_DAYS", 14)
QUOTA_RATE_LIMIT_EXCLUDED_DATES = env_iso_dates(
    "CRAWLER_QUOTA_RATE_LIMIT_EXCLUDED_DATES"
)
DETAIL_ADAPTIVE_ENABLED = (
    os.environ.get("CRAWLER_DETAIL_ADAPTIVE_ENABLED", "1") == "1"
)
DETAIL_ADAPTIVE_MIN = min(
    DAILY_DETAIL_BUDGET,
    env_int("CRAWLER_DETAIL_ADAPTIVE_MIN", 900),
)
DETAIL_ADAPTIVE_START = min(
    DAILY_DETAIL_BUDGET,
    max(
        DETAIL_ADAPTIVE_MIN,
        env_int("CRAWLER_DETAIL_ADAPTIVE_START", 900),
    ),
)
DETAIL_ADAPTIVE_STEP = env_int("CRAWLER_DETAIL_ADAPTIVE_STEP", 100)
DETAIL_ADAPTIVE_UTILIZATION = min(
    1.0,
    max(
        0.50,
        env_float("CRAWLER_DETAIL_ADAPTIVE_UTILIZATION", 0.95),
    ),
)
DETAIL_ADAPTIVE_SCHEDULE_UTILIZATION = min(
    1.0,
    max(
        0.50,
        env_float("CRAWLER_DETAIL_ADAPTIVE_SCHEDULE_UTILIZATION", 0.98),
    ),
)
RESET_GRACE_MINUTES = env_int("CRAWLER_RESET_GRACE_MINUTES", 5)
RATE_LIMIT_RETRY_COOLDOWN = env_int(
    "CRAWLER_RATE_LIMIT_RETRY_COOLDOWN",
    60 * 60,
)
RATE_LIMIT_HARD_THRESHOLD = max(
    1,
    env_int("CRAWLER_RATE_LIMIT_HARD_THRESHOLD", 1),
)
PAUSE_LOG_INTERVAL = env_int("CRAWLER_PAUSE_LOG_INTERVAL", 10 * 60)
HEARTBEAT_INTERVAL = env_int("CRAWLER_SCHEDULER_HEARTBEAT_INTERVAL", 30)
METRICS_SNAPSHOT_INTERVAL = env_int(
    "CRAWLER_METRICS_SNAPSHOT_INTERVAL",
    60 * 60,
)


JOBS = {
    "new": [
        "sync-latest",
        "--pages",
        "100",
        "--min-pages",
        "20",
        "--stop-unchanged",
        "220",
        "--max-details",
        "0",
    ],
    "refresh": [
        "sync-active",
        "--pages",
        "100",
        "--min-pages",
        "20",
        "--stop-unchanged",
        "220",
        "--max-details",
        "0",
    ],
    "backfill": [
        "scan-history",
        "--endpoint",
        "lists2",
        "--start-page",
        "2",
        "--pages",
        "99",
        "--min-pages",
        "99",
        "--stop-unchanged",
        "100000",
        "--max-details",
        "0",
    ],
}

TRICKLE_JOBS = {
    "bootstrap_new": [
        "discover-latest",
        "--bootstrap",
        "--since",
        BOOTSTRAP_SINCE,
        "--max-pages",
        str(BOOTSTRAP_PAGES),
        "--min-pages",
        str(BOOTSTRAP_PAGES),
        "--no-action-page-threshold",
        "0",
        "--no-write-stubs",
        "--min-delay",
        "0.1",
        "--max-delay",
        "0.3",
    ],
    "discover_new": [
        "discover-latest",
        "--since",
        TRICKLE_SINCE,
        "--max-pages",
        str(DISCOVER_LATEST_REGULAR_PAGES),
        "--min-pages",
        "1",
        "--no-action-page-threshold",
        "1",
        "--min-delay",
        "0.1",
        "--max-delay",
        "0.3",
    ],
    "discover_active": [
        "discover-active",
        "--active-coverage",
        "--since",
        TRICKLE_SINCE,
        "--max-pages",
        str(DISCOVER_ACTIVE_REGULAR_PAGES),
        "--min-pages",
        str(min(3, DISCOVER_ACTIVE_REGULAR_PAGES)),
        "--no-action-page-threshold",
        "1",
        "--min-delay",
        "0.1",
        "--max-delay",
        "0.3",
    ],
    "trickle_fill": [
        "trickle-fill",
        "--task-type",
        TASK_ID_FOLLOWUP,
        "--limit",
        str(TRICKLE_LIMIT),
        "--refresh-limit",
        str(TRICKLE_REFRESH_LIMIT),
        "--observation-retry-delay",
        str(TRICKLE_OBSERVATION_RETRY_DELAY),
        "--max-observation-attempts",
        str(TRICKLE_MAX_OBSERVATION_ATTEMPTS),
        "--transient-retry-delay",
        str(TRICKLE_TRANSIENT_RETRY_DELAY),
        "--max-transient-attempts",
        str(TRICKLE_MAX_TRANSIENT_ATTEMPTS),
        "--fresh-coverage-hours",
        str(TRICKLE_FRESH_COVERAGE_HOURS),
        "--min-delay",
        str(TRICKLE_MIN_DELAY),
        "--max-delay",
        str(TRICKLE_MAX_DELAY),
    ],
    "trickle_fill_history": [
        "trickle-fill",
        "--task-type",
        TASK_HISTORY_DETAIL,
        "--limit",
        str(HISTORY_TRICKLE_LIMIT),
        "--refresh-limit",
        "0",
        "--observation-retry-delay",
        str(TRICKLE_OBSERVATION_RETRY_DELAY),
        "--max-observation-attempts",
        str(TRICKLE_MAX_OBSERVATION_ATTEMPTS),
        "--transient-retry-delay",
        str(TRICKLE_TRANSIENT_RETRY_DELAY),
        "--max-transient-attempts",
        str(TRICKLE_MAX_TRANSIENT_ATTEMPTS),
        "--fresh-coverage-hours",
        str(TRICKLE_FRESH_COVERAGE_HOURS),
        "--min-delay",
        str(TRICKLE_MIN_DELAY),
        "--max-delay",
        str(TRICKLE_MAX_DELAY),
    ],
}


@dataclass(frozen=True)
class JobResult:
    succeeded: bool
    error_kind: str = ""
    stderr: str = ""
    returncode: int = 0
    deferred_until: float = 0.0
    source_calls: int = 0
    lane_id: str = ""


@dataclass(frozen=True)
class ActiveListRound:
    round_id: str
    started_at: float
    lane_id: str
    task_date: str
    since: str


MONITOR_LIST1_SEED_KEY = "monitor_list1_seed_complete"
PIPELINE_PHASE_KEY = "crawler_pipeline_phase"
PIPELINE_PHASE_BOOTSTRAP = "bootstrap"
PIPELINE_PHASE_LIST1_SEED = "list1_seed"
PIPELINE_PHASE_DETAIL_BACKFILL = "detail_backfill"
PIPELINE_PHASE_MONITORING = "monitoring"
PIPELINE_PHASES = {
    PIPELINE_PHASE_BOOTSTRAP,
    PIPELINE_PHASE_LIST1_SEED,
    PIPELINE_PHASE_DETAIL_BACKFILL,
    PIPELINE_PHASE_MONITORING,
}
UNMETERED_LIST_KINDS = {"new_list", "active_list"}


def _validate_startup_paths() -> None:
    if not Path(DB_PATH).exists():
        raise FileNotFoundError(DB_PATH)
    if str(COOKIE_POOL_PATH or "").strip():
        for spec in cookie_pool_specs():
            if spec.enabled and not spec.config_path.exists():
                raise FileNotFoundError(spec.config_path)
    elif not Path(CONFIG_PATH).exists():
        raise FileNotFoundError(CONFIG_PATH)


def _log_startup_quota() -> None:
    try:
        startup_quota = refresh_runtime_state()
        lane_budgets = ",".join(
            f"{spec.lane_id}:{spec.budget('detail')}"
            for spec in cookie_pool_specs() if spec.enabled
        )
        print(
            "[scheduler] quota "
            f"cookie_lanes={lane_budgets or 'single'} "
            f"detail_policy={DETAIL_MORNING_START}->{DETAIL_MORNING_TARGET},"
            f"{DETAIL_EVENING_START}->{DETAIL_DAILY_TARGET} "
            f"source_effective={startup_quota.get('effective_source_budget')} "
            f"source_ceiling={startup_quota.get('configured_source_budget')} "
            f"pacing_anchor={startup_quota.get('rate_limit_pacing_anchor')} "
            f"source_released={startup_quota.get('source_pacing_allowance')} "
            f"rate_limit_excluded_dates="
            f"{startup_quota.get('rate_limit_excluded_dates')}",
            flush=True,
        )
    except Exception as exc:
        print(
            f"[scheduler] runtime-state refresh failed: {exc}",
            file=sys.stderr,
            flush=True,
        )


def _init_schedule(now: float) -> tuple[dict[str, float], dict[str, float]]:
    if TRICKLE_ENABLED:
        bootstrap_pending = not bootstrap_is_complete()
        phase = ensure_pipeline_phase()
        if bootstrap_pending:
            phase = PIPELINE_PHASE_BOOTSTRAP
        next_run: dict[str, float] = {}
        intervals: dict[str, float] = {}
        sync_pipeline_jobs(phase, next_run, intervals, now)
        print(
            "[scheduler] trickle enabled "
            f"bootstrap={'pending' if bootstrap_pending else 'complete'} "
            f"phase={phase} "
            f"bootstrap_pages={BOOTSTRAP_PAGES} "
            f"since=dynamic(new={TRICKLE_NEW_LOOKBACK_HOURS}h,"
            f"active={TRICKLE_FRESH_COVERAGE_HOURS}h) "
            f"list1={NEW_DISCOVER_INTERVAL}s "
            f"list2={ACTIVE_DISCOVER_INTERVAL}s "
            f"detail_windows={DETAIL_MORNING_START}->{DETAIL_MORNING_TARGET},"
            f"{DETAIL_EVENING_START}->{DETAIL_DAILY_TARGET} "
            f"detail_batch_limit={DETAIL_WINDOW_BATCH_LIMIT} "
            f"parallel_lanes={PARALLEL_LANES_ENABLED} "
            f"list1_regular={DISCOVER_LATEST_REGULAR_PAGES} "
            f"list2_regular={DISCOVER_ACTIVE_REGULAR_PAGES} "
            f"refresh_limit={TRICKLE_REFRESH_LIMIT} "
            f"fresh_hours={TRICKLE_FRESH_COVERAGE_HOURS} ",
            flush=True,
        )
        return next_run, intervals

    next_run = {
        # Avoid an extra full scan on every deployment. The two regular jobs
        # remain staggered, but the first run also respects that cadence.
        "new": now + NEW_INTERVAL / 2,
        "refresh": now + REFRESH_INTERVAL,
        "backfill": now + 6 * 60 * 60,
        "phase1": now + phase1_delay(),
    }
    intervals = {
        "new": NEW_INTERVAL,
        "refresh": REFRESH_INTERVAL,
        "backfill": BACKFILL_INTERVAL,
        "phase1": PHASE1_INTERVAL,
    }
    print(
        "[scheduler] enabled "
        f"new={NEW_INTERVAL}s refresh={REFRESH_INTERVAL}s "
        f"backfill={BACKFILL_INTERVAL}s phase1={PHASE1_INTERVAL}s",
        flush=True,
    )
    return next_run, intervals


def _resolve_due_lane(
    due: str,
    active_round: ActiveListRound | None,
) -> tuple[str, ActiveListRound | None]:
    if due == "discover_active" and active_round is not None:
        if active_round.lane_id and _lane_is_paused(active_round.lane_id, due):
            fallback_lane = job_lane_id(due)
            if fallback_lane and not _lane_is_paused(fallback_lane, due):
                active_round = ActiveListRound(
                    active_round.round_id,
                    active_round.started_at,
                    fallback_lane,
                    active_round.task_date,
                    active_round.since,
                )
        return active_round.lane_id, active_round
    return job_lane_id(due), active_round


def _handle_job_error_pause(due: str, result: JobResult) -> None:
    if result.error_kind == "rate_limited":
        handle_rate_limit(
            job=due,
            detail=result.stderr,
            lane_id=result.lane_id,
        )
    elif result.error_kind == "cookie_expired":
        save_pause(
            reason="cookie_expired",
            job=due,
            seconds=COOKIE_ERROR_COOLDOWN,
            detail=result.stderr,
            lane_id=result.lane_id,
        )
        specs = [spec for spec in cookie_pool_specs() if spec.enabled]
        if specs:
            all_paused = all(
                bool(active_pause(lane_id=spec.lane_id, job=due)) for spec in specs
            )
        else:
            all_paused = True
        notify_cookie_expired(
            db_path=DB_PATH,
            job=due,
            lane_id=result.lane_id,
            all_lanes_paused=all_paused,
            detail=result.stderr,
        )


def _handle_phase_transition(
    due: str,
    result: JobResult,
    next_run: dict[str, float],
    intervals: dict[str, float],
) -> bool:
    if due == "phase1" and result.succeeded:
        PHASE1_MARKER.touch()
    if (
        due == "discover_new"
        and result.succeeded
        and result.source_calls > 0
        and pipeline_phase() == PIPELINE_PHASE_LIST1_SEED
    ):
        set_pipeline_phase(PIPELINE_PHASE_DETAIL_BACKFILL)
        sync_pipeline_jobs(
            PIPELINE_PHASE_DETAIL_BACKFILL,
            next_run,
            intervals,
            time.monotonic(),
        )
        print(
            "[scheduler] list1 seed completed; detail backfill started",
            flush=True,
        )
        save_heartbeat(
            state="idle",
            job=due,
            detail="list1_seed_complete_detail_backfill",
        )
        return True
    if (
        due == "bootstrap_new"
        and result.succeeded
        and bootstrap_is_complete()
    ):
        set_pipeline_phase(PIPELINE_PHASE_DETAIL_BACKFILL)
        sync_pipeline_jobs(
            PIPELINE_PHASE_DETAIL_BACKFILL,
            next_run,
            intervals,
            time.monotonic(),
        )
        save_heartbeat(
            state="idle",
            job=due,
            detail="bootstrap_complete_detail_backfill",
        )
        return True
    if (
        due == "trickle_fill"
        and result.succeeded
        and pipeline_phase() == PIPELINE_PHASE_DETAIL_BACKFILL
        and detail_backfill_is_complete()
    ):
        set_pipeline_phase(PIPELINE_PHASE_MONITORING)
        sync_pipeline_jobs(
            PIPELINE_PHASE_MONITORING,
            next_run,
            intervals,
            time.monotonic(),
        )
        print(
            "[scheduler] detail backfill completed; list1/list2 monitoring started",
            flush=True,
        )
        save_heartbeat(
            state="idle",
            job=due,
            detail="detail_backfill_complete_monitoring",
        )
        return True
    return False


def _compute_next_run(
    due: str,
    result: JobResult,
    started_at: float,
    finished_at: float,
    intervals: dict[str, float],
) -> float:
    if (
        result.error_kind in {"rate_limited", "cookie_expired"}
        and _has_healthy_budget_for_job(due)
    ):
        return finished_at + 1.0
    if due == "trickle_fill" and result.succeeded:
        return (
            next_detail_window_after_no_work(finished_at)
            if result.source_calls <= 0
            else next_detail_trickle_run(finished_at)
        )
    retry_delay = (
        60 * 60
        if due == "phase1" and not result.succeeded
        else intervals[due]
    )
    return next_job_run(started_at, finished_at, retry_delay)


def main() -> int:
    global EVENING_LIST_RESERVE
    _validate_startup_paths()
    apply_runtime_config_overrides(force=True)
    _log_startup_quota()
    next_run, intervals = _init_schedule(time.monotonic())

    last_pause_log: dict[str, float] = {}
    active_round: ActiveListRound | None = None
    last_heartbeat = 0.0
    save_heartbeat(state="started")
    record_scheduler_metrics_snapshot(state="started")
    last_metrics_snapshot = time.monotonic()
    while True:
        now = time.monotonic()
        if apply_runtime_config_overrides(intervals):
            if "trickle_fill" in next_run:
                next_run["trickle_fill"] = min(next_run["trickle_fill"], now)
            print("[scheduler] reloaded runtime config", flush=True)
        phase = PIPELINE_PHASE_MONITORING
        if TRICKLE_ENABLED:
            phase = ensure_pipeline_phase()
            if not bootstrap_is_complete():
                phase = PIPELINE_PHASE_BOOTSTRAP
            sync_pipeline_jobs(phase, next_run, intervals, now)
        if "discover_active" not in next_run:
            active_round = None
        new_reserve = pending_list_reserve(next_run, intervals, now, beijing_now())
        if new_reserve < EVENING_LIST_RESERVE and "trickle_fill" in next_run:
            next_run["trickle_fill"] = min(next_run["trickle_fill"], now)
        EVENING_LIST_RESERVE = new_reserve

        due = select_next_job(next_run, now, resume_active=active_round is not None)
        lane, active_round = _resolve_due_lane(due, active_round)
        pause = active_pause(lane, due)
        if pause:
            until_monotonic = now + max(1.0, float(pause["until"]) - now_wall())
            if now - last_pause_log.get(due, 0.0) >= PAUSE_LOG_INTERVAL:
                print(
                    "[scheduler] paused "
                    f"reason={pause.get('reason')} due={due} "
                    f"until={pause.get('until_text')}",
                    flush=True,
                )
                last_pause_log[due] = now
            if now - last_heartbeat >= 60:
                save_heartbeat(state="paused", job=due, detail=str(pause.get("reason") or ""))
                check_silent_outage(db_path=DB_PATH)
                last_heartbeat = now
            if now - last_metrics_snapshot >= METRICS_SNAPSHOT_INTERVAL:
                if record_scheduler_metrics_snapshot(
                    state="paused",
                    job=due,
                    detail=str(pause.get("reason") or ""),
                ):
                    last_metrics_snapshot = now
            if cookie_pool_specs():
                next_run[due] = max(next_run[due], until_monotonic)
            else:
                for name in next_run:
                    next_run[name] = max(next_run[name], until_monotonic)
            next_due = min(next_run.values()) if next_run else until_monotonic
            if next_due > now:
                time.sleep(min(max(1.0, next_due - now), 30))
            continue

        wait = next_run[due] - now
        if wait > 0:
            if now - last_heartbeat >= 60:
                save_heartbeat(state="idle", job=due)
                check_silent_outage(db_path=DB_PATH)
                last_heartbeat = now
            if now - last_metrics_snapshot >= METRICS_SNAPSHOT_INTERVAL:
                if record_scheduler_metrics_snapshot(state="idle", job=due):
                    last_metrics_snapshot = now
            time.sleep(min(wait, 30))
            continue

        started_at = time.monotonic()
        last_heartbeat = started_at
        try:
            with running_heartbeat(due):
                if due == "discover_active":
                    if active_round is None:
                        round_start = beijing_now()
                        active_round = ActiveListRound(
                            uuid.uuid4().hex, started_at, lane,
                            round_start.date().isoformat(), monitoring_since(due, at=round_start),
                        )
                    result = run_job(due, active_round=active_round, list1_due_at=next_run["discover_new"])
                    if result.error_kind == "list1_due":
                        print(f"[scheduler] yield discover_active for discover_new round={active_round.round_id}", flush=True)
                        continue
                    started_at = active_round.started_at
                    active_round = None
                else:
                    result = run_job(
                        due,
                        list1_coverage=TRICKLE_ENABLED and due == "discover_new" and phase == PIPELINE_PHASE_MONITORING,
                    )
            _handle_job_error_pause(due, result)
            if _handle_phase_transition(due, result, next_run, intervals):
                last_heartbeat = time.monotonic()
                continue
            if result.deferred_until:
                next_run[due] = max(
                    time.monotonic() + 1.0,
                    time.monotonic() + max(0.0, result.deferred_until - now_wall()),
                )
                save_heartbeat(state="idle", job=due, detail=result.stderr)
                last_heartbeat = time.monotonic()
                if record_scheduler_metrics_snapshot(state="idle", job=due, detail=result.stderr):
                    last_metrics_snapshot = last_heartbeat
                continue
        except Exception as exc:
            print(
                f"[scheduler] job error name={due} type={type(exc).__name__} detail={exc}",
                file=sys.stderr,
                flush=True,
            )
            save_heartbeat(state="error", job=due, detail=str(exc))
            if due == "discover_active" and active_round is not None:
                next_run[due] = next_job_run(active_round.started_at, time.monotonic(), intervals[due])
                active_round = None
            else:
                next_run[due] = time.monotonic() + 60
            continue

        finished_at = time.monotonic()
        next_run[due] = _compute_next_run(due, result, started_at, finished_at, intervals)
        if result.succeeded and result.source_calls > 0:
            notify_recovered_if_needed(
                db_path=DB_PATH,
                job=due,
                lane_id=result.lane_id,
            )
        outcome = "succeeded" if result.succeeded else "failed"
        if result.succeeded and due in {"discover_new", "discover_active"}:
            outcome = "list_scan_finished"
        save_heartbeat(state="idle", job=due, detail=outcome)
        last_heartbeat = finished_at
        last_metrics_snapshot = finished_at


if __name__ == "__main__":
    raise SystemExit(main())
