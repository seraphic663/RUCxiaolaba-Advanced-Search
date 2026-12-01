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


def env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def env_nonnegative_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def env_iso_dates(name: str) -> frozenset[str]:
    dates: set[str] = set()
    for raw_value in os.environ.get(name, "").split(","):
        value = raw_value.strip()
        if not value:
            continue
        try:
            dates.add(datetime.strptime(value, "%Y-%m-%d").date().isoformat())
        except ValueError:
            print(
                f"[scheduler] ignore invalid {name} date={value!r}",
                flush=True,
            )
    return frozenset(dates)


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


def cookie_pool_specs() -> tuple[CookieLaneSpec, ...]:
    """Return lane metadata; values never contain the cookie itself."""
    if not str(COOKIE_POOL_PATH or "").strip():
        return ()
    return load_cookie_pool_specs(COOKIE_POOL_PATH)


def job_task_type(name: str) -> str:
    """Map a scheduler job to its semantic queue/cookie route."""

    return {
        "bootstrap_new": TASK_LIST_NEW,
        "discover_new": TASK_LIST_NEW,
        "discover_active": TASK_LIST_ACTIVE,
        "trickle_fill": TASK_ID_FOLLOWUP,
        "trickle_fill_history": TASK_HISTORY_DETAIL,
        "phase1": TASK_HISTORY_DETAIL,
        "backfill": TASK_HISTORY_DETAIL,
    }.get(name, "")


def _lane_detail_calls(quota: dict, lane_id: str) -> int:
    lane = (quota.get("cookie_lanes") or {}).get(str(lane_id))
    if not isinstance(lane, dict):
        return 0
    try:
        return max(0, int(lane.get("detail_calls", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _lane_counter(quota: dict, lane_id: str, key: str) -> int:
    lane = (quota.get("cookie_lanes") or {}).get(str(lane_id))
    if not isinstance(lane, dict):
        return 0
    try:
        return max(0, int(lane.get(key, 0) or 0))
    except (TypeError, ValueError):
        return 0


def _lane_is_paused(lane_id: str) -> bool:
    document = load_pause()
    lanes = document.get("lanes")
    pause = lanes.get(str(lane_id), {}) if isinstance(lanes, dict) else {}
    try:
        return float(pause.get("until", 0) or 0) > now_wall()
    except (AttributeError, TypeError, ValueError):
        return False


def job_lane_id(name: str) -> str:
    """Choose one fixed cookie lane for the whole scheduler job.

    A unique task route is pinned directly.  When a task is valid on more than
    one lane, list observations choose the lane with fewer same-kind list calls;
    detail tasks choose the lane with lower persisted detail utilization.  Both
    choices prefer ``new`` on ties.  This keeps one scheduler process
    responsible for one queue claim at a time; the old parallel worker remains
    available only for explicitly enabled legacy deployments.
    """

    task_type = job_task_type(name)
    if not task_type:
        return ""
    specs = cookie_pool_specs()
    if not specs:
        return ""
    if COOKIE_POOL_LANE:
        forced = [
            spec
            for spec in specs
            if spec.lane_id.lower() == COOKIE_POOL_LANE
            and spec.supports_task(task_type)
        ]
        if forced:
            return forced[0].lane_id
    matches = [spec for spec in specs if spec.supports_task(task_type)]
    if len(matches) == 1:
        return matches[0].lane_id

    if PARALLEL_LANES_ENABLED or not matches:
        return ""

    quota = load_quota()
    healthy = [spec for spec in matches if not _lane_is_paused(spec.lane_id)]
    if not healthy:
        def paused_until(spec: CookieLaneSpec) -> tuple[float, int]:
            pause = active_pause(spec.lane_id)
            return float(pause.get("until") or 0.0), specs.index(spec)

        return min(matches, key=paused_until).lane_id

    matches = healthy
    list_task = task_type in {TASK_LIST_NEW, TASK_LIST_ACTIVE}
    available = (
        list(matches)
        if list_task
        else [
            spec
            for spec in matches
            if spec.budget("detail") <= 0
            or _lane_detail_calls(quota, spec.lane_id) < spec.budget("detail")
        ]
    )
    if available:
        matches = available
    if any(spec.budget("total") for spec in matches):
        kind = job_budget_kind(name)
        eligible = [s for s in matches if remaining_budget(kind, quota, lane_id=s.lane_id) > 0]
        if eligible:
            matches = eligible

    def lane_key(spec: CookieLaneSpec) -> tuple[float, int, int]:
        if list_task:
            counter_key = (
                "new_list_calls"
                if task_type == TASK_LIST_NEW
                else "active_list_calls"
            )
            calls = _lane_counter(quota, spec.lane_id, counter_key)
            new_preference = 0 if spec.lane_id.casefold() == "new" else 1
            return float(calls), new_preference, specs.index(spec)
        budget = max(1, spec.budget("detail"))
        utilization = _lane_detail_calls(quota, spec.lane_id) / budget
        new_preference = 0 if spec.lane_id.casefold() == "new" else 1
        return utilization, new_preference, specs.index(spec)

    return min(matches, key=lane_key).lane_id


def pool_supports_job(name: str) -> bool:
    task_type = job_task_type(name)
    if not task_type:
        return True
    specs = cookie_pool_specs()
    return not specs or any(spec.supports_task(task_type) for spec in specs)


def cookie_pool_budget(kind: str, lane_id: str = "") -> int | None:
    specs = cookie_pool_specs()
    if not specs:
        return None
    if lane_id:
        for spec in specs:
            if spec.lane_id == lane_id and spec.enabled:
                return spec.budget(kind)
        return 0
    return sum(spec.budget(kind) for spec in specs if spec.enabled)


def ensure_cookie_lane_quota(quota: dict, lane_id: str) -> dict:
    """Create only numeric per-lane counters in the shared quota ledger."""
    lanes = quota.setdefault("cookie_lanes", {})
    lane = lanes.setdefault(
        str(lane_id),
        {f"{kind}_calls": 0 for kind in COOKIE_KINDS},
    )
    for kind in COOKIE_KINDS:
        lane.setdefault(f"{kind}_calls", 0)
    lane.setdefault("rate_limited", 0)
    lane.setdefault("rate_limit_state", "")
    lane.setdefault("rate_limit_pacing_anchor", 0)
    return lane


def sync_cookie_lane_quotas(quota: dict) -> None:
    for spec in cookie_pool_specs():
        ensure_cookie_lane_quota(quota, spec.lane_id)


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


OVERDUE_JOB_PRIORITY = {
    "bootstrap_new": 0,
    "trickle_fill": 0,
    "trickle_fill_history": 3,
    "discover_new": 1,
    "discover_active": 2,
}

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


def now_wall() -> float:
    return time.time()


def beijing_now() -> datetime:
    return datetime.now(CHINA_TZ)


def quota_date() -> str:
    return beijing_now().date().isoformat()


def next_beijing_reset() -> datetime:
    tomorrow = beijing_now().date() + timedelta(days=1)
    return datetime.combine(
        tomorrow,
        datetime.min.time(),
        tzinfo=CHINA_TZ,
    ) + timedelta(minutes=RESET_GRACE_MINUTES)


def parse_release_steps(text: str) -> list[tuple[int, float]]:
    steps: list[tuple[int, float]] = []
    for chunk in text.split(","):
        item = chunk.strip()
        if not item:
            continue
        if "=" in item:
            time_part, value_part = item.split("=", 1)
        elif ":" in item:
            time_part, value_part = item.split(":", 1)
        else:
            continue
        try:
            if ":" in time_part:
                hour_text, minute_text = time_part.split(":", 1)
                minutes = int(hour_text) * 60 + int(minute_text)
            else:
                minutes = int(time_part) * 60
            fraction = max(0.0, min(1.0, float(value_part)))
        except ValueError:
            continue
        if 0 <= minutes < 24 * 60:
            steps.append((minutes, fraction))
    steps.sort(key=lambda pair: pair[0])
    deduped: list[tuple[int, float]] = []
    for minutes, fraction in steps:
        if deduped and deduped[-1][0] == minutes:
            deduped[-1] = (minutes, fraction)
        else:
            deduped.append((minutes, fraction))
    return deduped


def quota_release_steps() -> list[tuple[int, float]]:
    steps = parse_release_steps(QUOTA_RELEASE_STEPS_TEXT)
    if steps:
        return steps
    first_hour = min(23, QUOTA_FIRST_RELEASE_HOUR)
    second_hour = min(23, max(first_hour + 1, QUOTA_SECOND_RELEASE_HOUR))
    return [(first_hour * 60, 0.5), (second_hour * 60, 1.0)]


def detail_quota_release_steps(lane_id: str = "") -> list[tuple[int, float]]:
    lane_key = str(lane_id or "").lower()
    id_lane = lane_key in {"new", "old"} or any(
        spec.lane_id.lower() == lane_key and spec.supports_task(TASK_ID_FOLLOWUP)
        for spec in cookie_pool_specs()
    )
    text = (
        NEW_DETAIL_QUOTA_RELEASE_STEPS_TEXT
        if id_lane
        else DETAIL_QUOTA_RELEASE_STEPS_TEXT
    )
    steps = parse_release_steps(text)
    return steps or quota_release_steps()


def quota_release_fraction(at: datetime | None = None) -> float:
    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    current_minute = at.hour * 60 + at.minute
    released = 0.0
    for minute, fraction in quota_release_steps():
        if current_minute >= minute:
            released = fraction
        else:
            break
    return released


def release_fraction_for_steps(
    steps: list[tuple[int, float]],
    at: datetime | None = None,
) -> float:
    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    current_minute = at.hour * 60 + at.minute
    released = 0.0
    for minute, fraction in steps:
        if current_minute >= minute:
            released = fraction
        else:
            break
    return released


def detail_quota_release_fraction(
    at: datetime | None = None,
    lane_id: str = "",
) -> float:
    return release_fraction_for_steps(detail_quota_release_steps(lane_id), at)


def next_detail_quota_release(
    at: datetime | None = None,
    lane_id: str = "",
) -> datetime:
    """Return the next release point for the detail-only budget lane."""
    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    current_minute = at.hour * 60 + at.minute
    current_fraction = detail_quota_release_fraction(at, lane_id=lane_id)
    steps = detail_quota_release_steps(lane_id)
    for minute, fraction in steps:
        if minute > current_minute and fraction > current_fraction:
            return at.replace(
                hour=minute // 60,
                minute=minute % 60,
                second=0,
                microsecond=0,
            )
    tomorrow = at.date() + timedelta(days=1)
    first_minute = steps[0][0]
    return datetime.combine(
        tomorrow,
        datetime.min.time(),
        tzinfo=CHINA_TZ,
    ).replace(
        hour=first_minute // 60,
        minute=first_minute % 60,
    )


def quota_release_fraction_for_kind(
    kind: str,
    at: datetime | None = None,
    lane_id: str = "",
) -> float:
    return detail_quota_release_fraction(at, lane_id=lane_id) if kind == "detail" else quota_release_fraction(at)


def next_quota_release_for_kind(
    kind: str,
    at: datetime | None = None,
    lane_id: str = "",
) -> datetime:
    return next_detail_quota_release(at, lane_id=lane_id) if kind == "detail" else next_quota_release(at)


def quota_record_release_steps(quota: dict) -> list[tuple[int, float]]:
    records = quota.get("detail_release_steps") or quota.get("release_steps")
    if not isinstance(records, list):
        return []
    text = ",".join(
        f"{item.get('time')}={item.get('fraction')}"
        for item in records
        if isinstance(item, dict)
    )
    return parse_release_steps(text)


def estimated_released_capacity(
    budget: int,
    steps: list[tuple[int, float]],
) -> int:
    """Upper bound for one detail worker under a stepped release profile."""
    if budget <= 0 or not steps:
        return 0
    used = 0
    interval_minutes = max(1, int(TRICKLE_INTERVAL) // 60)
    per_run = max(1, int(TRICKLE_LIMIT))
    for index, (minute, fraction) in enumerate(steps):
        next_minute = steps[index + 1][0] if index + 1 < len(steps) else 24 * 60
        runs = max(0, (next_minute - minute) // interval_minutes)
        allowed = min(int(budget), int(int(budget) * float(fraction)))
        used = min(allowed, used + runs * per_run)
    return min(int(budget), used)


def next_quota_release(at: datetime | None = None) -> datetime:
    return next_quota_release_from_steps(quota_release_steps(), at)


def next_quota_release_from_steps(
    steps: list[tuple[int, float]],
    at: datetime | None = None,
) -> datetime:
    steps = steps or quota_release_steps()
    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    current_minute = at.hour * 60 + at.minute
    current_fraction = release_fraction_for_steps(steps, at)
    for minute, fraction in steps:
        if minute > current_minute and fraction > current_fraction:
            return at.replace(
                hour=minute // 60,
                minute=minute % 60,
                second=0,
                microsecond=0,
            )
    tomorrow = at.date() + timedelta(days=1)
    first_minute = steps[0][0]
    return datetime.combine(
        tomorrow,
        datetime.min.time(),
        tzinfo=CHINA_TZ,
    ).replace(
        hour=first_minute // 60,
        minute=first_minute % 60,
    )


def quota_source_calls(quota: dict) -> int:
    return sum(
        int(quota.get(key, 0) or 0)
        for key in (
            "new_list_calls",
            "active_list_calls",
            "detail_calls",
            "admin_preview_calls",
            "admin_detail_calls",
        )
    )


def lane_source_calls(quota: dict, lane_id: str) -> int:
    lane = (quota.get("cookie_lanes") or {}).get(str(lane_id))
    if not isinstance(lane, dict):
        return 0
    return sum(
        int(lane.get(f"{kind}_calls", 0) or 0)
        for kind in COOKIE_KINDS
    )


def configured_source_budget() -> int:
    specs = cookie_pool_specs()
    if specs:
        return sum(
            spec.budget("total") or sum(spec.budget(kind) for kind in COOKIE_KINDS)
            for spec in specs if spec.enabled
        )
    return (
        DAILY_NEW_LIST_BUDGET + DAILY_ACTIVE_LIST_BUDGET + DAILY_DETAIL_BUDGET
    )


def configured_admin_budget() -> int:
    return DAILY_ADMIN_PREVIEW_BUDGET + DAILY_ADMIN_DETAIL_BUDGET


def clamp_detail_budget(value: int) -> int:
    return min(
        DAILY_DETAIL_BUDGET,
        max(DETAIL_ADAPTIVE_MIN, int(value)),
    )


def detail_budget_target(quota: dict | None = None) -> int:
    if not DETAIL_ADAPTIVE_ENABLED:
        return DAILY_DETAIL_BUDGET
    stored = (quota or {}).get("detail_budget_target")
    if stored is None:
        return DETAIL_ADAPTIVE_START
    try:
        return clamp_detail_budget(int(stored))
    except (TypeError, ValueError):
        return DETAIL_ADAPTIVE_START


def next_detail_budget_target(previous: dict) -> tuple[int, str]:
    """Use yesterday's actual utilization to choose a stable daily target."""
    if not DETAIL_ADAPTIVE_ENABLED:
        return DAILY_DETAIL_BUDGET, "fixed"
    target = detail_budget_target(previous)
    effective = max(
        1,
        int(previous.get("effective_detail_budget", target) or target),
    )
    used = max(0, int(previous.get("detail_calls", 0) or 0))
    if int(previous.get("rate_limited", 0) or 0) > 0:
        # A shared-session wall varies with the user's own browsing. Keep the
        # target stable; the observation is used only to pace the next day.
        return target, "rate_limited_pacing_hold"
    utilization = used / effective
    if utilization >= DETAIL_ADAPTIVE_UTILIZATION:
        increased = clamp_detail_budget(target + DETAIL_ADAPTIVE_STEP)
        return (
            increased,
            "fully_used_increase" if increased > target else "at_ceiling",
        )
    previous_steps = quota_record_release_steps(previous)
    reachable = estimated_released_capacity(effective, previous_steps)
    if (
        0 < reachable < effective
        and used / reachable >= DETAIL_ADAPTIVE_SCHEDULE_UTILIZATION
    ):
        increased = clamp_detail_budget(target + DETAIL_ADAPTIVE_STEP)
        return (
            increased,
            "schedule_limited_increase" if increased > target else "at_ceiling",
        )
    return target, "underused_hold"


def append_quota_history(
    quota: dict,
    *,
    reason: str,
    job: str = "",
    lane_id: str = "",
) -> None:
    if not quota or not quota.get("date"):
        return
    record = {
        "date": quota.get("date"),
        "reason": reason,
        "job": job,
        "lane_id": str(lane_id or ""),
        "recorded_at": beijing_now().isoformat(),
        "source_calls": quota_source_calls(quota),
        "new_list_calls": int(quota.get("new_list_calls", 0) or 0),
        "active_list_calls": int(quota.get("active_list_calls", 0) or 0),
        "detail_calls": int(quota.get("detail_calls", 0) or 0),
        "admin_preview_calls": int(quota.get("admin_preview_calls", 0) or 0),
        "admin_detail_calls": int(quota.get("admin_detail_calls", 0) or 0),
        "rate_limited": int(quota.get("rate_limited", 0) or 0),
        "rate_limit_excluded_dates": sorted(QUOTA_RATE_LIMIT_EXCLUDED_DATES),
        "rate_limit_pacing_anchor": int(
            quota.get("rate_limit_pacing_anchor", 0) or 0
        ),
        "detail_budget_target": detail_budget_target(quota),
        "effective_detail_budget": int(
            quota.get("effective_detail_budget", 0) or 0
        ),
        "detail_budget_decision": str(
            quota.get("detail_budget_decision", "")
        ),
        "configured_source_budget": int(
            quota.get("configured_source_budget", 0)
            or configured_source_budget()
        ),
        "configured_admin_budget": int(
            quota.get("configured_admin_budget", 0)
            or configured_admin_budget()
        ),
        "configured_total_budget": int(
            quota.get("configured_total_budget", 0)
            or configured_source_budget() + configured_admin_budget()
        ),
        "release_fraction": float(
            quota.get("release_fraction", quota_release_fraction()) or 0
        ),
        "detail_release_fraction": float(
            quota.get(
                "detail_release_fraction",
                detail_quota_release_fraction(),
            )
            or 0
        ),
        "cookie_lanes": {
            str(lane_id): {
                f"{kind}_calls": int(
                    lane.get(f"{kind}_calls", 0) or 0
                )
                for kind in COOKIE_KINDS
            }
            | {
                "rate_limited": int(lane.get("rate_limited", 0) or 0),
                "rate_limit_state": str(lane.get("rate_limit_state", "")),
                "rate_limit_pacing_anchor": int(
                    lane.get("rate_limit_pacing_anchor", 0) or 0
                ),
            }
            for lane_id, lane in (quota.get("cookie_lanes") or {}).items()
            if isinstance(lane, dict)
        },
    }
    with QUOTA_HISTORY_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def rate_limit_pacing_anchor() -> int:
    """Return the latest observed shared wall, advanced only by safe usage.

    A wall observation is that day's crawler plus user usage, not a permanent
    source capacity. Safe day rollovers may raise the anchor, but only another
    rate-limit observation may lower it.
    """
    if not QUOTA_ADAPTIVE_ENABLED:
        return 0
    try:
        lines = QUOTA_HISTORY_PATH.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return 0
    except Exception as exc:
        print(f"[scheduler] ignore invalid quota history: {exc}", flush=True)
        return 0
    cutoff = beijing_now().date() - timedelta(days=QUOTA_ADAPTIVE_LOOKBACK_DAYS)
    anchor = 0
    observed = False
    for line in lines[-200:]:
        try:
            record = json.loads(line)
            date_text = str(record.get("date", ""))
            if date_text and datetime.fromisoformat(date_text).date() < cutoff:
                continue
            source_calls = int(record.get("source_calls", 0) or 0)
        except Exception:
            continue
        if source_calls <= 0:
            continue
        if record.get("reason") in {"rate_limited_soft", "rate_limited"}:
            anchor = source_calls
            observed = True
        elif (
            observed
            and record.get("reason") == "day_rollover"
            and int(record.get("rate_limited", 0) or 0) == 0
        ):
            anchor = max(anchor, source_calls)
    return anchor if observed else 0


def adaptive_source_budget() -> int:
    """Keep the configured ceiling; shared-session walls affect pacing only."""
    return configured_source_budget()


def adaptive_scale() -> float:
    return 1.0


def daily_budget(
    kind: str,
    quota: dict | None = None,
    *,
    lane_id: str = "",
) -> int:
    pool_budget = cookie_pool_budget(kind, lane_id=lane_id)
    if pool_budget is not None:
        # Pool budgets are explicit per-session ceilings.  Do not apply the
        # single-session adaptive detail target to them a second time.
        base = pool_budget
    else:
        base = {
            "new_list": DAILY_NEW_LIST_BUDGET,
            "active_list": DAILY_ACTIVE_LIST_BUDGET,
            "detail": detail_budget_target(quota),
        }[kind]
    if base <= 0:
        return 0
    return max(1, int(base * adaptive_scale()))


def current_source_budget(quota: dict | None = None, lane_id: str = "") -> int:
    return sum(
        daily_budget(kind, quota, lane_id=lane_id)
        for kind in ("new_list", "active_list", "detail")
    )


def source_pacing_allowance(
    quota: dict | None = None,
    lane_id: str = "",
) -> int:
    """Pace near the observed wall, then restore the full ceiling at 23:30."""
    quota = quota or {}
    total_budget = current_source_budget(quota, lane_id=lane_id)
    if lane_id and cookie_pool_specs():
        lane = ensure_cookie_lane_quota(quota, lane_id)
        anchor = int(lane.get("rate_limit_pacing_anchor", 0) or 0)
    else:
        anchor = int(
            quota.get("rate_limit_pacing_anchor", 0)
            or rate_limit_pacing_anchor()
            or 0
        )
    fraction = detail_quota_release_fraction(lane_id=lane_id)
    if anchor <= 0 or fraction >= 1.0:
        return total_budget
    return min(total_budget, max(1, int(anchor * fraction)))


def classify_error(stderr: str) -> str:
    text = stderr.lower()
    if "rate_limited:" in text:
        return "rate_limited"
    if "cookie_expired" in text:
        return "cookie_expired"
    return ""


def load_pause() -> dict:
    try:
        return json.loads(PAUSE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[scheduler] ignore invalid pause file: {exc}", flush=True)
        return {}


def _write_pause_document(document: dict) -> None:
    PAUSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not document:
        try:
            PAUSE_PATH.unlink()
        except FileNotFoundError:
            pass
        return
    temporary = PAUSE_PATH.with_name(
        f"{PAUSE_PATH.name}.{os.getpid()}.tmp"
    )
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(PAUSE_PATH)


def save_pause(
    *,
    reason: str,
    job: str,
    seconds: int,
    detail: str,
    lane_id: str = "",
) -> dict:
    until_dt = datetime.fromtimestamp(now_wall() + max(1, int(seconds)), CHINA_TZ)
    return save_pause_until(
        reason=reason,
        job=job,
        until_dt=until_dt,
        detail=detail,
        lane_id=lane_id,
    )


def save_pause_until(
    *,
    reason: str,
    job: str,
    until_dt: datetime,
    detail: str,
    lane_id: str = "",
) -> dict:
    until = until_dt.timestamp()
    entry = {
        "reason": reason,
        "job": job,
        "until": until,
        "until_text": until_dt.astimezone(CHINA_TZ).isoformat(),
        "detail": detail[-500:],
        "updated_at": beijing_now().isoformat(),
    }
    document = load_pause()
    if lane_id:
        lanes = document.get("lanes")
        if not isinstance(lanes, dict):
            lanes = {}
        lanes[str(lane_id)] = entry
        document["lanes"] = lanes
        pause = dict(entry)
        pause["lane_id"] = str(lane_id)
    else:
        lanes = document.get("lanes")
        pause = dict(entry)
        document = dict(entry)
        if isinstance(lanes, dict) and lanes:
            document["lanes"] = lanes
    _write_pause_document(document)
    print(
        f"[scheduler] pause crawler reason={reason} job={job} "
        f"lane={lane_id or 'global'} until={pause['until_text']}",
        flush=True,
    )
    return pause


def clear_pause(reason: str, lane_id: str = "") -> None:
    document = load_pause()
    if lane_id:
        lanes = document.get("lanes")
        if isinstance(lanes, dict):
            lanes.pop(str(lane_id), None)
            if lanes:
                document["lanes"] = lanes
            else:
                document.pop("lanes", None)
        _write_pause_document(document)
    else:
        lanes = document.get("lanes")
        document = {"lanes": lanes} if isinstance(lanes, dict) and lanes else {}
        _write_pause_document(document)
    print(
        f"[scheduler] clear pause reason={reason} "
        f"lane={lane_id or 'global'}",
        flush=True,
    )


def _normalize_pause_entry(pause: dict) -> dict:
    normalized = dict(pause)
    if normalized.get("reason") != "rate_limited":
        return normalized
    if str(normalized.get("updated_at", ""))[:10] != quota_date():
        return normalized
    reset_dt = next_beijing_reset()
    reset_ts = reset_dt.timestamp()
    until = float(normalized.get("until") or 0)
    if until >= reset_ts:
        return normalized
    normalized["until"] = reset_ts
    normalized["until_text"] = reset_dt.isoformat()
    normalized["detail"] = str(normalized.get("detail", ""))[-500:]
    normalized["updated_at"] = beijing_now().isoformat()
    return normalized


def normalize_pause(pause: dict) -> dict:
    normalized = _normalize_pause_entry(pause)
    if normalized != pause:
        document = load_pause()
        lanes = document.get("lanes")
        document = dict(normalized)
        if isinstance(lanes, dict) and lanes:
            document["lanes"] = lanes
        _write_pause_document(document)
    print(
        f"[scheduler] extend rate-limit pause until={normalized['until_text']}",
        flush=True,
    )
    return normalized


def active_pause(lane_id: str = "") -> dict:
    pool_enabled = bool(cookie_pool_specs())
    if lane_id and pool_enabled:
        document = load_pause()
        lanes = document.get("lanes")
        pause = lanes.get(str(lane_id), {}) if isinstance(lanes, dict) else {}
        if not isinstance(pause, dict):
            pause = {}
        if pause:
            normalized = _normalize_pause_entry(pause)
            if normalized != pause:
                lanes[str(lane_id)] = normalized
                document["lanes"] = lanes
                _write_pause_document(document)
            pause = normalized
        until = float(pause.get("until") or 0)
        if until > now_wall():
            return pause
        if pause:
            clear_pause("expired", lane_id=lane_id)
        return {}
    # In pool mode a legacy global pause belongs to the old single-cookie
    # route. It must not stop an otherwise healthy lane.
    if pool_enabled:
        return {}
    pause = load_pause()
    if pause:
        pause = normalize_pause(pause)
    until = float(pause.get("until") or 0)
    if until > now_wall():
        return pause
    if pause:
        clear_pause("expired")
    return {}


def handle_rate_limit(*, job: str, detail: str, lane_id: str = "") -> dict:
    """Record a bounded soft-limit recovery before declaring a daily hard wall."""
    lock_path = QUOTA_PATH.with_name(QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(lock_path):
        quota = load_quota()
        count = int(quota.get("rate_limited", 0) or 0) + 1
        quota["rate_limited"] = count
        quota["last_rate_limited_at"] = beijing_now().isoformat()
        quota["last_rate_limited_job"] = job
        quota["last_rate_limited_lane"] = str(lane_id or "")
        quota["last_rate_limited_source_calls"] = quota_source_calls(quota)
        lane = None
        if lane_id:
            lane = ensure_cookie_lane_quota(quota, lane_id)
            lane["rate_limited"] = int(lane.get("rate_limited", 0) or 0) + 1
            lane["last_rate_limited_at"] = beijing_now().isoformat()
            lane["last_rate_limited_job"] = job
            lane["rate_limit_pacing_anchor"] = lane_source_calls(quota, lane_id)
            hard = lane["rate_limited"] >= RATE_LIMIT_HARD_THRESHOLD
            lane["rate_limit_state"] = "hard" if hard else "cooldown"
        else:
            hard = count >= RATE_LIMIT_HARD_THRESHOLD
        quota["rate_limit_state"] = "hard" if hard else "cooldown"
        quota["rate_limit_pacing_anchor"] = quota_source_calls(quota)
        save_quota(quota)
        append_quota_history(
            quota,
            reason="rate_limited" if hard else "rate_limited_soft",
            job=job,
            lane_id=lane_id,
        )

    if hard:
        return save_pause_until(
            reason="rate_limited",
            job=job,
            until_dt=next_beijing_reset(),
            detail=detail,
            lane_id=lane_id,
        )

    cooldown_until = beijing_now() + timedelta(seconds=RATE_LIMIT_RETRY_COOLDOWN)
    return save_pause_until(
        reason="rate_limited_cooldown",
        job=job,
        until_dt=min(cooldown_until, next_beijing_reset()),
        detail=detail,
        lane_id=lane_id,
    )


def load_quota() -> dict:
    today = quota_date()
    try:
        quota = json.loads(QUOTA_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        quota = {}
    except Exception as exc:
        print(f"[scheduler] ignore invalid quota file: {exc}", flush=True)
        quota = {}
    if quota.get("date") != today:
        previous = quota
        if quota.get("date"):
            append_quota_history(quota, reason="day_rollover")
            detail_target, detail_decision = next_detail_budget_target(
                previous
            )
        else:
            detail_target = DETAIL_ADAPTIVE_START
            detail_decision = "initial"
        quota = {
            "date": today,
            "new_list_calls": 0,
            "active_list_calls": 0,
            "detail_calls": 0,
            "rate_limited": 0,
            "admin_preview_calls": 0,
            "admin_detail_calls": 0,
            "cookie_lanes": {},
            "detail_budget_target": detail_target,
            "detail_budget_decision": detail_decision,
            "updated_at": beijing_now().isoformat(),
        }
        save_quota(quota)
    quota.setdefault("new_list_calls", 0)
    quota.setdefault("active_list_calls", 0)
    quota.setdefault("admin_preview_calls", 0)
    quota.setdefault("admin_detail_calls", 0)
    if "detail_budget_target" not in quota:
        quota["detail_budget_target"] = DETAIL_ADAPTIVE_START
        quota["detail_budget_decision"] = "initial"
    else:
        quota["detail_budget_target"] = detail_budget_target(quota)
        quota.setdefault("detail_budget_decision", "carried")
    before_lanes = json.dumps(quota.get("cookie_lanes", {}), sort_keys=True)
    sync_cookie_lane_quotas(quota)
    if json.dumps(quota.get("cookie_lanes", {}), sort_keys=True) != before_lanes:
        save_quota(quota)
    if "list_calls" in quota:
        # Older quota files only had a combined list counter. Keep the value
        # visible but do not split it retroactively; the new per-source counters
        # are authoritative from this deployment onward.
        quota.setdefault("legacy_list_calls", quota.get("list_calls", 0))
        quota.pop("list_calls", None)
    return quota


def save_quota(quota: dict) -> None:
    recorded_detail_steps = quota.get("detail_release_steps")
    if not recorded_detail_steps and int(quota.get("detail_calls", 0) or 0) > 0:
        recorded_detail_steps = quota.get("release_steps")
    quota["detail_budget_target"] = detail_budget_target(quota)
    quota["updated_at"] = beijing_now().isoformat()
    quota["release_fraction"] = quota_release_fraction()
    quota["detail_release_fraction"] = detail_quota_release_fraction()
    quota["configured_source_budget"] = configured_source_budget()
    quota["configured_admin_budget"] = configured_admin_budget()
    quota["configured_total_budget"] = configured_source_budget() + configured_admin_budget()
    quota["adaptive_source_budget"] = adaptive_source_budget()
    quota["adaptive_scale"] = adaptive_scale()
    quota["rate_limit_excluded_dates"] = sorted(
        QUOTA_RATE_LIMIT_EXCLUDED_DATES
    )
    quota["effective_detail_budget"] = daily_budget("detail", quota)
    quota["effective_source_budget"] = sum(
        daily_budget(kind, quota)
        for kind in ("new_list", "active_list", "detail")
    )
    quota.setdefault("rate_limit_pacing_anchor", rate_limit_pacing_anchor())
    quota["source_pacing_allowance"] = source_pacing_allowance(quota)
    quota["release_steps"] = [
        {
            "time": f"{minute // 60:02d}:{minute % 60:02d}",
            "fraction": fraction,
        }
        for minute, fraction in quota_release_steps()
    ]
    quota["detail_release_steps"] = recorded_detail_steps or [
        {
            "time": f"{minute // 60:02d}:{minute % 60:02d}",
            "fraction": fraction,
        }
        for minute, fraction in detail_quota_release_steps()
    ]
    QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = QUOTA_PATH.with_name(f"{QUOTA_PATH.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(quota, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(QUOTA_PATH)


def save_heartbeat(*, state: str, job: str = "", detail: str = "") -> None:
    """Publish scheduler liveness without letting telemetry stop the crawler."""
    payload = {
        "date": quota_date(),
        "updated_at": beijing_now().isoformat(),
        "state": state,
        "job": job,
        "detail": str(detail)[-500:],
        "pid": os.getpid(),
    }
    try:
        HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = HEARTBEAT_PATH.with_name(f"{HEARTBEAT_PATH.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(HEARTBEAT_PATH)
    except Exception as exc:
        print(f"[scheduler] heartbeat write failed: {exc}", flush=True)


def record_scheduler_metrics_snapshot(
    *,
    state: str,
    job: str = "",
    detail: str = "",
) -> bool:
    """Persist an exact queue snapshot without making an upstream request."""

    try:
        with database_write_lock(DB_PATH, 30):
            with SQLitePostStore(DB_PATH) as store:
                quota = load_quota()
                lanes = quota.get("cookie_lanes") or {}
                lane_detail_calls = {
                    str(lane_id): int((lane or {}).get("detail_calls", 0) or 0)
                    for lane_id, lane in lanes.items()
                    if isinstance(lane, dict)
                }
                snapshot = record_crawler_pool_snapshot(
                    store.conn,
                    metrics_path=metrics_path_for_db(DB_PATH),
                    source_command="scheduler-heartbeat",
                    sample_kind="heartbeat",
                    method="exact",
                    stats={
                        "scheduler_state": str(state or ""),
                        "scheduler_job": str(job or ""),
                        "scheduler_detail": str(detail or "")[-500:],
                        "quota_detail_calls": int(quota.get("detail_calls", 0) or 0),
                        "quota_rate_limited": int(quota.get("rate_limited", 0) or 0),
                        "quota_effective_detail_budget": int(
                            quota.get("effective_detail_budget", 0) or 0
                        ),
                        "quota_lane_detail_calls": lane_detail_calls,
                    },
                )
                print(
                    format_crawler_pool_snapshot_log(
                        snapshot,
                        source="scheduler-heartbeat",
                        state=str(state or ""),
                        job=str(job or ""),
                    ),
                    flush=True,
                )
        return True
    except Exception as exc:
        print(f"[scheduler] metrics snapshot failed: {exc}", flush=True)
        return False


def refresh_runtime_state() -> dict:
    """Refresh quota metadata and repair local queue invariants without source I/O."""
    quota_lock = QUOTA_PATH.with_name(QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(quota_lock):
        quota = load_quota()
        save_quota(quota)
    with database_write_lock(DB_PATH):
        with SQLitePostStore(DB_PATH) as store:
            store.ensure_runtime_schema()
    return quota


def bootstrap_is_complete() -> bool:
    """Check the durable 20-page list1 baseline without source I/O."""
    try:
        with database_write_lock(DB_PATH):
            with SQLitePostStore(DB_PATH) as store:
                store.ensure_runtime_schema()
                row = store.conn.execute(
                    "select value from ledger_state where key=?",
                    ("lists_bootstrap_complete",),
                ).fetchone()
                return bool(
                    row
                    and str(row[0] or "")
                    in {"1", "true", '"1"', '"true"'}
                )
    except Exception as exc:
        print(
            f"[scheduler] bootstrap state check failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return False


def pipeline_phase() -> str:
    """Read the durable three-stage crawler phase without source I/O."""
    try:
        with database_write_lock(DB_PATH):
            with SQLitePostStore(DB_PATH) as store:
                store.ensure_runtime_schema()
                value = ledger_state(store.conn, PIPELINE_PHASE_KEY, "")
                return value if value in PIPELINE_PHASES else ""
    except Exception as exc:
        print(
            f"[scheduler] pipeline phase check failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return ""


def set_pipeline_phase(phase: str) -> str:
    """Persist one of the explicit crawler phases across restarts."""
    if phase not in PIPELINE_PHASES:
        raise ValueError(f"unsupported crawler pipeline phase: {phase}")
    with database_write_lock(DB_PATH):
        with SQLitePostStore(DB_PATH) as store:
            store.ensure_runtime_schema()
            set_ledger_state(store.conn, PIPELINE_PHASE_KEY, phase)
            store.conn.commit()
    return phase


def ensure_pipeline_phase() -> str:
    """Migrate old monitor state into list1 -> backfill -> monitoring.

    The previous scheduler used ``monitor_list1_seed_complete`` as a gate and
    could start monitoring before the initial detail queue was drained.  The
    new phase is authoritative.  The old ``monitor_list1_seed_complete``
    marker is deliberately ignored, so a fresh list1 seed is required before
    any detail task or list2 monitor is scheduled.
    """
    with database_write_lock(DB_PATH):
        with SQLitePostStore(DB_PATH) as store:
            store.ensure_runtime_schema()
            current = ledger_state(store.conn, PIPELINE_PHASE_KEY, "")
            bootstrap_done = ledger_state(
                store.conn,
                "lists_bootstrap_complete",
                "0",
            ) in {"1", "true", "True", '"1"', '"true"'}
            if not bootstrap_done:
                target = PIPELINE_PHASE_BOOTSTRAP
            elif current == PIPELINE_PHASE_BOOTSTRAP:
                target = PIPELINE_PHASE_DETAIL_BACKFILL
            elif current in {
                PIPELINE_PHASE_LIST1_SEED,
                PIPELINE_PHASE_DETAIL_BACKFILL,
                PIPELINE_PHASE_MONITORING,
            }:
                target = current
            else:
                # ``monitor_list1_seed_complete`` belongs to the retired
                # scheduler.  Do not let that legacy marker skip the fresh
                # list1 stage after this architecture is enabled.
                target = PIPELINE_PHASE_LIST1_SEED
            if current != target:
                set_ledger_state(store.conn, PIPELINE_PHASE_KEY, target)
                store.conn.commit()
            return target


def bootstrap_details_are_complete() -> bool:
    """Return whether all current ID-table detail rows reached a terminal state."""
    try:
        with database_write_lock(DB_PATH):
            with SQLitePostStore(DB_PATH) as store:
                store.ensure_runtime_schema()
                total = int(
                    store.conn.execute(
                        """
                        select count(*) from crawler_queue
                        where task_type='id_followup'
                        """
                    ).fetchone()[0]
                    or 0
                )
                if total <= 0:
                    return False
                incomplete = int(
                    store.conn.execute(
                        """
                        select count(*)
                        from crawler_queue q
                        left join post_id_ledger l on l.post_id=q.post_id
                        left join posts p on p.id=l.post_id
                        where q.task_type='id_followup'
                          and not (
                              (
                                  l.detail_status='succeeded'
                                  and coalesce(q.status,'') in ('done','deferred')
                              )
                              or (
                                  l.detail_status='not_found'
                                  and coalesce(q.status,'')='skipped'
                              )
                              or (
                                  coalesce(q.status,'')='done'
                                  and coalesce(p.crawl_status,'')='full'
                              )
                              or coalesce(q.status,'') in
                                  ('failed','skipped','deferred')
                          )
                        """
                    ).fetchone()[0]
                    or 0
                )
                return incomplete == 0
    except Exception as exc:
        print(
            f"[scheduler] bootstrap detail state check failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return False


def detail_backfill_is_complete() -> bool:
    """Return whether the initial list1 ID cohort reached terminal detail state."""
    return bootstrap_details_are_complete()


def prepare_monitor_cutover() -> dict[str, object]:
    """Pause historical coverage rows at one durable queue boundary.

    The monitor still uses the one shared queue.  Only positive-priority rows
    that existed at this boundary are held; priority 0 refreshes and rows
    appended by later list scans remain eligible.  The boundary is written
    once so a restart cannot gradually move the definition of "old" work.
    """

    with database_write_lock(DB_PATH):
        with SQLitePostStore(DB_PATH) as store:
            store.ensure_runtime_schema()
            existing = ledger_state(store.conn, "monitor_queue_order_cutoff", "")
            if existing:
                try:
                    cutoff = int(existing)
                except (TypeError, ValueError):
                    cutoff = 0
                if ledger_state(store.conn, "monitor_old_coverage_paused", "") not in {
                    "1",
                    "true",
                    "True",
                }:
                    set_ledger_state(store.conn, "monitor_old_coverage_paused", "1")
                    store.conn.commit()
                return {"queue_order_cutoff": cutoff, "created": False}

            cutoff = int(
                store.conn.execute(
                    "select coalesce(max(queue_order), 0) from crawler_queue"
                ).fetchone()[0]
                or 0
            )
            set_ledger_state(store.conn, "monitor_queue_order_cutoff", str(cutoff))
            set_ledger_state(store.conn, "monitor_old_coverage_paused", "1")
            set_ledger_state(
                store.conn,
                "monitor_cutover_at",
                beijing_now().isoformat(),
            )
            store.conn.commit()
            return {"queue_order_cutoff": cutoff, "created": True}


def monitor_list1_seed_is_complete() -> bool:
    """Return whether the post-cutover list1 seed made a real source call."""
    try:
        with database_write_lock(DB_PATH):
            with SQLitePostStore(DB_PATH) as store:
                store.ensure_runtime_schema()
                return ledger_state(store.conn, MONITOR_LIST1_SEED_KEY, "") in {
                    "1",
                    "true",
                    "True",
                }
    except Exception as exc:
        print(
            f"[scheduler] list1 seed state check failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return False


def mark_monitor_list1_seed_complete() -> None:
    """Persist the one-time list1 seed completion across restarts."""
    with database_write_lock(DB_PATH):
        with SQLitePostStore(DB_PATH) as store:
            store.ensure_runtime_schema()
            set_ledger_state(store.conn, MONITOR_LIST1_SEED_KEY, "1")
            store.conn.commit()


def enable_monitor_jobs(
    next_run: dict[str, float],
    intervals: dict[str, float],
    now: float,
) -> None:
    """Schedule the first list1 monitor pass after bootstrap cutover.

    list2 is deliberately added only after this first list1 job has made at
    least one source request; otherwise a quota-window deferral could make
    both jobs due together and select list2 first.
    """
    if "discover_new" in next_run:
        return

    next_run["discover_new"] = now + 3 * 60
    intervals["discover_new"] = NEW_DISCOVER_INTERVAL


def enable_remaining_monitor_jobs(
    next_run: dict[str, float],
    intervals: dict[str, float],
    now: float,
) -> None:
    """Add detail/list2 jobs after the first list1 request."""
    if "discover_new" not in next_run:
        next_run["discover_new"] = now + 3 * 60
        intervals["discover_new"] = NEW_DISCOVER_INTERVAL
    if "trickle_fill" not in next_run:
        next_run["trickle_fill"] = now + initial_detail_window_delay()
        intervals["trickle_fill"] = 60.0
    if "discover_active" not in next_run:
        list1_start = next_run.get("discover_new", now + 3 * 60)
        next_run["discover_active"] = list1_start + ACTIVE_DISCOVER_OFFSET
        intervals["discover_active"] = ACTIVE_DISCOVER_INTERVAL
def sync_pipeline_jobs(
    phase: str,
    next_run: dict[str, float],
    intervals: dict[str, float],
    now: float,
) -> None:
    """Make the in-memory schedule match the durable three-stage phase."""
    desired: set[str]
    if phase == PIPELINE_PHASE_BOOTSTRAP:
        desired = {"bootstrap_new", "trickle_fill_history"}
    elif phase == PIPELINE_PHASE_LIST1_SEED:
        desired = {"discover_new", "trickle_fill_history"}
    elif phase == PIPELINE_PHASE_DETAIL_BACKFILL:
        desired = {"trickle_fill", "trickle_fill_history"}
    elif phase == PIPELINE_PHASE_MONITORING:
        desired = {
            "trickle_fill",
            "discover_new",
            "discover_active",
        }
        prepare_monitor_cutover()
    else:
        raise ValueError(f"unsupported pipeline phase: {phase}")

    if PARALLEL_LANES_ENABLED:
        # The old/history lane is owned by jobs.lane_worker in parallel mode.
        # Keeping it here would let the main scheduler and the lane worker
        # compete for the same queue route.
        desired.discard("trickle_fill_history")

    for name in list(next_run):
        if name not in desired:
            next_run.pop(name, None)
            intervals.pop(name, None)

    starts = {
        "bootstrap_new": (60.0, BOOTSTRAP_RETRY_INTERVAL),
        "discover_new": (60.0 if phase == PIPELINE_PHASE_LIST1_SEED else 3 * 60, NEW_DISCOVER_INTERVAL),
        "discover_active": (
            (
                60.0
                if phase == PIPELINE_PHASE_LIST1_SEED
                else 3 * 60
            )
            + ACTIVE_DISCOVER_OFFSET,
            ACTIVE_DISCOVER_INTERVAL,
        ),
        "trickle_fill": (initial_detail_window_delay(), 60.0),
        "trickle_fill_history": (3 * 60, HISTORY_TRICKLE_INTERVAL),
    }
    for name in desired:
        if name not in next_run:
            delay, interval = starts[name]
            if name == "discover_active" and "discover_new" in next_run:
                next_run[name] = next_run["discover_new"] + ACTIVE_DISCOVER_OFFSET
            else:
                next_run[name] = now + delay
            intervals[name] = interval


@contextmanager
def running_heartbeat(job: str):
    """Keep liveness fresh while a long crawler subprocess is running."""
    stopped = threading.Event()

    def refresh() -> None:
        while not stopped.wait(HEARTBEAT_INTERVAL):
            save_heartbeat(state="running", job=job)

    worker = threading.Thread(
        target=refresh,
        daemon=True,
        name=f"scheduler-heartbeat-{job}",
    )
    save_heartbeat(state="running", job=job)
    worker.start()
    try:
        yield
    finally:
        stopped.set()
        worker.join(timeout=max(1.0, HEARTBEAT_INTERVAL + 1.0))


def select_next_job(next_run: dict[str, float], now: float, *, resume_active: bool = False) -> str:
    """Prefer valuable overdue work; otherwise return the earliest future job."""
    overdue = [name for name, due_at in next_run.items() if due_at <= now]
    if resume_active and "discover_active" in overdue:
        return "discover_new" if "discover_new" in overdue else "discover_active"
    if overdue:
        return min(
            overdue,
            key=lambda name: (
                OVERDUE_JOB_PRIORITY.get(name, 100),
                next_run[name],
                name,
            ),
        )
    return min(next_run, key=lambda name: (next_run[name], name))


def next_job_run(started_at: float, finished_at: float, interval: float) -> float:
    """Keep start-to-start cadence without replaying missed runs in a burst."""
    return max(started_at + interval, finished_at + 1.0)


def _clock_minute(value: str, default: int) -> int:
    text = str(value or "").strip()
    try:
        if ":" in text:
            hour, minute = text.split(":", 1)
            result = int(hour) * 60 + int(minute)
        else:
            result = int(text) * 60
    except (TypeError, ValueError):
        return default
    return max(0, min(23 * 60 + 59, result))


def _clock_window_minute(value: str, default: int) -> int:
    """Parse a window boundary, allowing ``24:00`` as the day end."""

    text = str(value or "").strip()
    if text in {"24", "24:00"}:
        return 24 * 60
    return _clock_minute(text, default)


def detail_night_bounds() -> tuple[int, int]:
    start = _clock_minute(DETAIL_NIGHT_START, 4 * 60)
    end = _clock_minute(DETAIL_NIGHT_END, 6 * 60)
    if end <= start:
        return 4 * 60, 6 * 60
    return start, end


def detail_night_active(at: datetime | None = None) -> bool:
    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    start, end = detail_night_bounds()
    minute = at.hour * 60 + at.minute
    return start <= minute < end


def active_detail_window(
    at: datetime | None = None,
) -> tuple[str, int, int, int] | None:
    """Return the active fixed detail window and its daily target.

    The production policy intentionally has only two windows: top up each
    cookie lane to 400 detail calls after 01:00, then use its remaining combined
    list and detail allowance after 19:00.
    """

    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    minute = at.hour * 60 + at.minute
    morning_start = _clock_window_minute(DETAIL_MORNING_START, 1 * 60)
    morning_end = _clock_window_minute(DETAIL_MORNING_END, 19 * 60)
    evening_start = _clock_window_minute(DETAIL_EVENING_START, 19 * 60)
    evening_end = _clock_window_minute(DETAIL_EVENING_END, 24 * 60)
    if morning_start <= minute < morning_end:
        return "morning", morning_start, morning_end, DETAIL_MORNING_TARGET
    if evening_start <= minute < evening_end:
        return "evening", evening_start, evening_end, DETAIL_DAILY_TARGET
    return None


def next_detail_window_start(at: datetime | None = None) -> datetime:
    """Return the next fixed detail window start in Beijing time."""

    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    minute = at.hour * 60 + at.minute
    morning_start = _clock_window_minute(DETAIL_MORNING_START, 1 * 60)
    evening_start = _clock_window_minute(DETAIL_EVENING_START, 19 * 60)
    if minute < morning_start:
        return at.replace(
            hour=morning_start // 60,
            minute=morning_start % 60,
            second=0,
            microsecond=0,
        )
    if minute < evening_start:
        return at.replace(
            hour=evening_start // 60,
            minute=evening_start % 60,
            second=0,
            microsecond=0,
        )
    tomorrow = at.date() + timedelta(days=1)
    return datetime.combine(
        tomorrow,
        datetime.min.time(),
        tzinfo=CHINA_TZ,
    ).replace(
        hour=morning_start // 60,
        minute=morning_start % 60,
    )


def detail_window_remaining(
    quota: dict,
    lane_id: str,
    at: datetime | None = None,
) -> int:
    window = active_detail_window(at)
    if window is None or not lane_id:
        return 0
    total = cookie_pool_budget("total", lane_id) or 0
    detail_used = _lane_detail_calls(quota, lane_id)
    detail_cap = cookie_pool_budget("detail", lane_id)
    if detail_cap is None:
        detail_cap = 500
    if not total:
        return max(0, min(window[3], 500, detail_cap) - detail_used)
    reserve = EVENING_LIST_RESERVE if window[0] == "evening" else 0
    return max(0, min(min(detail_cap, window[3]) - detail_used,
                      total - lane_source_calls(quota, lane_id) - reserve))


def pending_list_reserve(next_run, intervals, now, at):
    """Protect remaining scheduled list rounds until Beijing midnight."""
    window = active_detail_window(at)
    if window is None or window[0] != "evening":
        return 0
    midnight = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = now + (midnight - at).total_seconds()
    reserve = 0
    for job, pages in (("discover_new", DISCOVER_LATEST_REGULAR_PAGES),
                       ("discover_active", DISCOVER_ACTIVE_REGULAR_PAGES)):
        due = max(now, next_run.get(job, end))
        if due < end:
            reserve += math.ceil((end - due) / max(1, intervals[job])) * pages
    return reserve


def any_detail_window_remaining(
    quota: dict,
    at: datetime | None = None,
) -> bool:
    window = active_detail_window(at)
    if window is None:
        return False
    specs = cookie_pool_specs()
    if not specs:
        return False
    return any(
        detail_window_remaining(quota, spec.lane_id, at) > 0
        for spec in specs
        if spec.enabled
        and spec.supports_task(TASK_ID_FOLLOWUP)
        and not _lane_is_paused(spec.lane_id)
    )


def detail_trickle_interval(at: datetime | None = None) -> int:
    return NIGHT_TRICKLE_INTERVAL if detail_night_active(at) else DAY_TRICKLE_INTERVAL


def next_detail_trickle_run(finished_at: float) -> float:
    """Continue immediately inside a window; otherwise wait for the next one."""

    now = beijing_now()
    if active_detail_window(now):
        return finished_at + 1.0
    target = next_detail_window_start(now)
    return finished_at + max(1.0, (target - now).total_seconds())


def initial_detail_window_delay() -> float:
    """Delay the first detail attempt until a fixed window is open."""

    now = beijing_now()
    if active_detail_window(now):
        return 90.0
    return max(60.0, (next_detail_window_start(now) - now).total_seconds())


def next_detail_window_after_no_work(finished_at: float) -> float:
    """Do not spin inside a window when the queue has no eligible work."""

    now = beijing_now()
    target = next_detail_window_start(now)
    return finished_at + max(60.0, (target - now).total_seconds())


def replace_arg(args: list[str], flag: str, value: int | str) -> list[str]:
    updated = list(args)
    try:
        index = updated.index(flag)
    except ValueError:
        return [*updated, flag, str(value)]
    updated[index + 1] = str(value)
    return updated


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

    at = at.astimezone(CHINA_TZ) if at else beijing_now()
    hours = (
        TRICKLE_NEW_LOOKBACK_HOURS
        if name == "discover_new"
        else TRICKLE_FRESH_COVERAGE_HOURS
    )
    return (at - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def monitoring_list_args(
    name: str,
    *,
    at: datetime | None = None,
) -> list[str]:
    """Apply the rolling cutoff and per-feed bounds to monitoring scans."""

    if name not in TRICKLE_JOBS:
        return job_args(name)
    args = job_args(name)
    if name not in {"discover_new", "discover_active"}:
        return args
    if not all(
        flag in args
        for flag in ("--max-pages", "--min-pages", "--no-action-page-threshold")
    ):
        return args

    if name == "discover_new":
        max_pages = DISCOVER_LATEST_REGULAR_PAGES
        min_pages = 1
    else:
        max_pages = DISCOVER_ACTIVE_REGULAR_PAGES
        min_pages = min(3, max_pages)
    args = replace_arg(args, "--since", monitoring_since(name, at=at))
    args = replace_arg(args, "--max-pages", max_pages)
    args = replace_arg(args, "--min-pages", min_pages)
    args = replace_arg(args, "--old-page-threshold", LIST_OLD_PAGE_THRESHOLD)
    return replace_arg(args, "--no-action-page-threshold", 1)


def job_budget_kind(name: str) -> str:
    if name in {"bootstrap_new", "discover_new"}:
        return "new_list"
    if name == "discover_active":
        return "active_list"
    if name in {"trickle_fill", "trickle_fill_history", "phase1"}:
        return "detail"
    return ""


def planned_job_calls(name: str, args: list[str]) -> int:
    if name in {"bootstrap_new", "discover_new", "discover_active"}:
        return int(args[args.index("--max-pages") + 1])
    if name in {"trickle_fill", "trickle_fill_history"}:
        return int(args[args.index("--limit") + 1])
    if name == "phase1":
        return 0
    return 0


def remaining_budget(
    kind: str,
    quota: dict,
    *,
    lane_id: str = "",
) -> int:
    # Lists share the explicit per-session total at all times. Legacy pools
    # without a total retain their previous accounting policy.
    if kind in UNMETERED_LIST_KINDS:
        total = cookie_pool_budget("total", lane_id) or 0
        if total and lane_id:
            return max(0, total - lane_source_calls(quota, lane_id))
        return 2**31 - 1
    if kind == "detail" and (specs := cookie_pool_specs()):
        # Pool detail requests never fall back to the legacy release curve:
        # it can release 5% at midnight while the fixed window is still closed.
        window = active_detail_window()
        if window is None:
            return 0
        if lane_id:
            hard_remaining = max(
                0,
                daily_budget("detail", quota, lane_id=lane_id)
                - _lane_detail_calls(quota, lane_id),
            )
            return min(detail_window_remaining(quota, lane_id), hard_remaining)
        return sum(
            detail_window_remaining(quota, spec.lane_id)
            for spec in specs if spec.enabled
        )
    fraction = (
        detail_quota_release_fraction(lane_id=lane_id)
        if kind == "detail"
        else quota_release_fraction_for_kind(kind, lane_id=lane_id)
    )
    if fraction <= 0:
        return 0
    key = quota_key(kind)
    if lane_id:
        lane = ensure_cookie_lane_quota(quota, lane_id)
        used = int(lane.get(key, 0) or 0)
    else:
        used = int(quota.get(key, 0) or 0)
    allowed = int(daily_budget(kind, quota, lane_id=lane_id) * fraction)
    lane_remaining = max(0, allowed - used)
    if kind == "detail":
        # Detail is the only internally budgeted source lane now.  Subtracting
        # list calls here would make an otherwise available detail slot look
        # exhausted.
        return lane_remaining
    pacing_remaining = max(
        0,
        source_pacing_allowance(quota, lane_id=lane_id)
        - (lane_source_calls(quota, lane_id) if lane_id else quota_source_calls(quota)),
    )
    return min(lane_remaining, pacing_remaining)


def quota_key(kind: str) -> str:
    return {
        "new_list": "new_list_calls",
        "active_list": "active_list_calls",
        "detail": "detail_calls",
    }[kind]


def quota_counter_snapshot(kind: str, lane_id: str = "") -> tuple[str, int]:
    if not kind:
        return "", 0
    lock_path = QUOTA_PATH.with_name(QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(lock_path):
        quota = load_quota()
        if lane_id:
            lane = ensure_cookie_lane_quota(quota, lane_id)
            calls = int(lane.get(quota_key(kind), 0) or 0)
        else:
            calls = int(quota.get(quota_key(kind), 0) or 0)
        return str(quota.get("date") or ""), calls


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
    target_db = str(db_path or DB_PATH)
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
    lock_path = QUOTA_PATH.with_name(QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(lock_path):
        args = monitoring_list_args(name, at=beijing_now())
        kind = job_budget_kind(name)
        if not kind:
            return args, ""
        if not pool_supports_job(name):
            return None, f"cookie_pool_no_lane_for_task={job_task_type(name)}"
        if kind in UNMETERED_LIST_KINDS:
            planned = planned_job_calls(name, args)
            if lane_id is None:
                lane_id = job_lane_id(name)
            if lane_id and cookie_pool_budget("total", lane_id):
                remaining = remaining_budget(kind, load_quota(), lane_id=lane_id)
                if remaining <= 0:
                    return None, "lane_total_budget_exhausted"
                return args, f"{kind} lane={lane_id} total_remaining={remaining} planned_max={planned}"
            lane_note = f" lane={lane_id}" if lane_id else ""
            return args, (
                f"{kind}_observation_unmetered{lane_note} planned_max={planned}"
            )
        quota = load_quota()
        if lane_id is None:
            lane_id = job_lane_id(name)
        if name == "trickle_fill" and lane_id and cookie_pool_specs():
            window = active_detail_window()
            if window is None:
                return None, (
                    "quota_window_locked_until="
                    f"{next_detail_window_start().isoformat()}"
                )
        remaining = remaining_budget(kind, quota, lane_id=lane_id)
        if remaining <= 0:
            if name == "trickle_fill" and lane_id and cookie_pool_specs():
                if not any_detail_window_remaining(quota):
                    return None, (
                        "quota_window_locked_until="
                        f"{next_detail_window_start().isoformat()}"
                    )
            if quota_release_fraction_for_kind(kind, lane_id=lane_id) <= 0:
                return None, (
                    f"{kind}_quota_window_locked_until="
                    f"{next_quota_release_for_kind(kind, lane_id=lane_id).isoformat()}"
                )
            return None, f"{kind}_budget_exhausted"
        if name in {"discover_new", "discover_active"}:
            max_pages = max(
                1,
                min(int(args[args.index("--max-pages") + 1]), remaining),
            )
            args = replace_arg(args, "--max-pages", max_pages)
        elif name in {"trickle_fill", "trickle_fill_history"}:
            fixed_detail_window = (
                name == "trickle_fill" and lane_id and cookie_pool_specs()
            )
            if fixed_detail_window:
                remaining = min(remaining, DETAIL_WINDOW_BATCH_LIMIT)
            requested_limit = (
                DETAIL_WINDOW_BATCH_LIMIT
                if fixed_detail_window
                else int(args[args.index("--limit") + 1])
            )
            args = replace_arg(
                args,
                "--limit",
                max(1, min(requested_limit, remaining)),
            )
        planned = planned_job_calls(name, args)
        lane_note = f" lane={lane_id}" if lane_id else ""
        if name == "trickle_fill" and lane_id and cookie_pool_specs():
            window = active_detail_window()
            window_name = window[0] if window else "none"
            return args, (
                f"detail_window={window_name} calls_remaining={remaining}"
                f"{lane_note} planned_max={planned}"
            )
        return args, (
            f"{kind}_calls_available={remaining}{lane_note} planned_max={planned}"
        )


def job_args(name: str) -> list[str]:
    if name in TRICKLE_JOBS:
        return list(TRICKLE_JOBS[name])
    if name == "phase1":
        from_date = (datetime.now(CHINA_TZ).date() - timedelta(days=7)).isoformat()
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
    return JOBS[name]


def run_job(
    name: str,
    *,
    active_round: ActiveListRound | None = None,
    list1_due_at: float | None = None,
    list1_coverage: bool = False,
) -> JobResult:
    task_date = active_round.task_date if active_round else quota_date()
    lane_id = active_round.lane_id if active_round else job_lane_id(name)
    args, quota_note = prepare_job(name, lane_id=lane_id)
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
        return JobResult(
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
        args = replace_arg(args, "--since", active_round.since)
        args.extend(["--active-round-id", active_round.round_id])
        if list1_due_at is not None:
            args.extend(["--yield-at-monotonic", str(list1_due_at)])
    command = [
        sys.executable,
        str(ROOT / "crawler_db.py"),
        *args,
        "--db-path",
        DB_PATH,
        "--config",
        CONFIG_PATH,
    ]
    if str(COOKIE_POOL_PATH or "").strip():
        command.extend(["--cookie-pool", COOKIE_POOL_PATH])
    child_env = os.environ.copy()
    child_env["CRAWLER_EVENING_LIST_RESERVE"] = str(EVENING_LIST_RESERVE)
    child_env["SQLITE_DB"] = DB_PATH
    child_env["CRAWLER_QUOTA_FILE"] = str(QUOTA_PATH)
    child_env["CRAWLER_QUOTA_HISTORY_FILE"] = str(QUOTA_HISTORY_PATH)
    child_env["CRAWLER_PAUSE_FILE"] = str(PAUSE_PATH)
    if str(COOKIE_POOL_PATH or "").strip():
        child_env["CRAWLER_COOKIE_POOL"] = COOKIE_POOL_PATH
        if lane_id:
            # The scheduler's lane choice must survive the process boundary.
            # Without this pin, a fresh CookiePoolClient would reset its local
            # counters and route one task across both cookies again.
            child_env["CRAWLER_COOKIE_POOL_LANE"] = lane_id
        else:
            child_env.pop("CRAWLER_COOKIE_POOL_LANE", None)
    kind = job_budget_kind(name)
    if kind:
        child_env[AUTOMATIC_QUOTA_KIND_ENV] = kind
    else:
        child_env.pop(AUTOMATIC_QUOTA_KIND_ENV, None)
        child_env.pop(AUTOMATIC_QUOTA_DATE_ENV, None)
    run_started_at = beijing_now().isoformat()
    before_date, before_calls = quota_counter_snapshot(kind, lane_id=lane_id)
    if kind:
        # A delayed or long-running child must not spend the next day's quota,
        # even if it survives until the next open detail window.
        child_env[AUTOMATIC_QUOTA_DATE_ENV] = task_date
    route = job_task_type(name)
    route_note = f" task={route}" if route else ""
    if lane_id:
        route_note += f" lane={lane_id}"
    print(f"[scheduler] start {name}{route_note}", flush=True)
    try:
        result = subprocess.run(
            command,
            cwd=ROOT,
            env=child_env,
            check=False,
            text=True,
            stderr=subprocess.PIPE,
        )
    except Exception as exc:
        after_date, after_calls = quota_counter_snapshot(kind, lane_id=lane_id)
        source_calls = (
            max(0, after_calls - before_calls)
            if before_date == after_date
            else max(0, after_calls)
        )
        record_failed_crawler_run(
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
    after_date, after_calls = quota_counter_snapshot(kind, lane_id=lane_id)
    source_calls = (
        max(0, after_calls - before_calls)
        if before_date == after_date
        else max(0, after_calls)
    )
    yielded = active_round is not None and result.returncode == LIST1_DUE_EXIT
    scan_error_recorded = name in {"discover_new", "discover_active"} and result.returncode == LIST_SCAN_ERROR_EXIT
    error_kind = classify_error(stderr)
    if yielded:
        error_kind = "list1_due"
    elif scan_error_recorded:
        error_kind = "list_scan_error"
    job_result = JobResult(
        succeeded=result.returncode == 0 or yielded,
        error_kind=error_kind,
        stderr=stderr,
        returncode=result.returncode,
        source_calls=source_calls,
        lane_id=lane_id,
    )
    if not job_result.succeeded and not scan_error_recorded:
        record_failed_crawler_run(
            name=name,
            started_at=run_started_at,
            source_calls=source_calls,
            returncode=job_result.returncode,
            error_kind=job_result.error_kind,
            stderr=job_result.stderr,
            lane_id=lane_id,
        )
    return job_result


def _has_healthy_budget_for_job(name: str) -> bool:
    """Return True when another unpaused pool lane can still run this job now."""

    if not cookie_pool_specs():
        return False
    candidate = job_lane_id(name)
    if not candidate or _lane_is_paused(candidate):
        return False
    kind = job_budget_kind(name)
    if not kind:
        return True
    return remaining_budget(kind, load_quota(), lane_id=candidate) > 0


def phase1_delay() -> float:
    if not PHASE1_MARKER.exists():
        PHASE1_MARKER.touch()
    elapsed = max(0.0, time.time() - PHASE1_MARKER.stat().st_mtime)
    return max(60.0, PHASE1_INTERVAL - elapsed)


def main() -> int:
    global EVENING_LIST_RESERVE
    if not Path(DB_PATH).exists():
        raise FileNotFoundError(DB_PATH)
    if str(COOKIE_POOL_PATH or "").strip():
        for spec in cookie_pool_specs():
            if spec.enabled and not spec.config_path.exists():
                raise FileNotFoundError(spec.config_path)
    elif not Path(CONFIG_PATH).exists():
        raise FileNotFoundError(CONFIG_PATH)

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

    now = time.monotonic()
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
    else:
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

    last_pause_log: dict[str, float] = {}
    active_round: ActiveListRound | None = None
    last_heartbeat = 0.0
    last_metrics_snapshot = 0.0
    save_heartbeat(state="started")
    record_scheduler_metrics_snapshot(state="started")
    last_metrics_snapshot = time.monotonic()
    while True:
        now = time.monotonic()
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
        if due == "discover_active" and active_round is not None:
            if active_round.lane_id and _lane_is_paused(active_round.lane_id):
                fallback_lane = job_lane_id(due)
                if fallback_lane and not _lane_is_paused(fallback_lane):
                    active_round = ActiveListRound(
                        active_round.round_id,
                        active_round.started_at,
                        fallback_lane,
                        active_round.task_date,
                        active_round.since,
                    )
            lane = active_round.lane_id
        else:
            lane = job_lane_id(due)
        pause = active_pause(lane)
        if pause:
            until_monotonic = now + max(1.0, float(pause["until"]) - now_wall())
            last_logged = last_pause_log.get(due, 0.0)
            if now - last_logged >= PAUSE_LOG_INTERVAL:
                print(
                    "[scheduler] paused "
                    f"reason={pause.get('reason')} due={due} "
                    f"until={pause.get('until_text')}",
                    flush=True,
                )
                last_pause_log[due] = now
            if now - last_heartbeat >= 60:
                save_heartbeat(
                    state="paused",
                    job=due,
                    detail=str(pause.get("reason") or ""),
                )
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
                        # Both jobs are now due. Run list1 once, then resume
                        # this round with its original cutoff, lane and budget.
                        print(f"[scheduler] yield discover_active for discover_new round={active_round.round_id}", flush=True)
                        continue
                    started_at = active_round.started_at
                    active_round = None
                else:
                    result = run_job(
                        due,
                        list1_coverage=TRICKLE_ENABLED and due == "discover_new" and phase == PIPELINE_PHASE_MONITORING,
                    )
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
                last_heartbeat = time.monotonic()
                continue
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
                last_heartbeat = time.monotonic()
                continue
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
                last_heartbeat = time.monotonic()
                continue
            if result.deferred_until:
                next_run[due] = max(
                    time.monotonic() + 1.0,
                    time.monotonic() + max(0.0, result.deferred_until - now_wall()),
                )
                save_heartbeat(
                    state="idle",
                    job=due,
                    detail=result.stderr,
                )
                last_heartbeat = time.monotonic()
                if record_scheduler_metrics_snapshot(
                    state="idle",
                    job=due,
                    detail=result.stderr,
                ):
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
        if (
            result.error_kind in {"rate_limited", "cookie_expired"}
            and _has_healthy_budget_for_job(due)
        ):
            next_run[due] = finished_at + 1.0
        elif due == "trickle_fill" and result.succeeded:
            next_run[due] = (
                next_detail_window_after_no_work(finished_at)
                if result.source_calls <= 0
                else next_detail_trickle_run(finished_at)
            )
        else:
            retry_delay = (
                60 * 60
                if due == "phase1" and not result.succeeded
                else intervals[due]
            )
            next_run[due] = next_job_run(started_at, finished_at, retry_delay)
        outcome = "succeeded" if result.succeeded else "failed"
        if result.succeeded and due in {"discover_new", "discover_active"}:
            outcome = "list_scan_finished"
        save_heartbeat(
            state="idle",
            job=due,
            detail=outcome,
        )
        last_heartbeat = finished_at
        last_metrics_snapshot = finished_at


if __name__ == "__main__":
    raise SystemExit(main())
