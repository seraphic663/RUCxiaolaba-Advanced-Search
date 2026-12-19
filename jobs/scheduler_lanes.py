"""Cookie-pool lane selection, budgets, and per-lane health checks."""

from __future__ import annotations

from datetime import datetime

from crawler.cookie_pool import COOKIE_KINDS, CookieLaneSpec, load_cookie_pool_specs
from crawler.task_routing import (
    TASK_HISTORY_DETAIL,
    TASK_ID_FOLLOWUP,
    TASK_LIST_ACTIVE,
    TASK_LIST_NEW,
)
from jobs.scheduler_pause import pause_blocks_job
from jobs.scheduler_utils import job_budget_kind


def _sched():
    from jobs import scheduler

    return scheduler


def cookie_pool_specs() -> tuple[CookieLaneSpec, ...]:
    """Return lane metadata; values never contain the cookie itself."""
    s = _sched()
    if not str(s.COOKIE_POOL_PATH or "").strip():
        return ()
    return load_cookie_pool_specs(s.COOKIE_POOL_PATH)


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


def _lane_is_paused(lane_id: str, job: str = "") -> bool:
    s = _sched()
    document = s.load_pause()
    lanes = document.get("lanes")
    pause = lanes.get(str(lane_id), {}) if isinstance(lanes, dict) else {}
    try:
        if float(pause.get("until", 0) or 0) <= s.now_wall():
            return False
    except (AttributeError, TypeError, ValueError):
        return False
    return pause_blocks_job(pause, job)


def job_lane_id(name: str) -> str:
    """Choose one fixed cookie lane for the whole scheduler job."""
    s = _sched()
    task_type = s.job_task_type(name)
    if not task_type:
        return ""
    specs = s.cookie_pool_specs()
    if not specs:
        return ""
    if s.COOKIE_POOL_LANE:
        forced = [
            spec
            for spec in specs
            if spec.lane_id.lower() == s.COOKIE_POOL_LANE
            and spec.supports_task(task_type)
        ]
        if forced:
            return forced[0].lane_id
    matches = [spec for spec in specs if spec.supports_task(task_type)]
    if len(matches) == 1:
        return matches[0].lane_id

    if s.PARALLEL_LANES_ENABLED or not matches:
        return ""

    quota = s.load_quota()
    healthy = [spec for spec in matches if not s._lane_is_paused(spec.lane_id, name)]
    if not healthy:
        def paused_until(spec: CookieLaneSpec) -> tuple[float, int]:
            pause = s.active_pause(spec.lane_id, name)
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
            or s._lane_detail_calls(quota, spec.lane_id) < spec.budget("detail")
        ]
    )
    if available:
        matches = available
    if any(spec.budget("total") for spec in matches):
        kind = job_budget_kind(name)
        eligible = [
            spec
            for spec in matches
            if s.remaining_budget(kind, quota, lane_id=spec.lane_id) > 0
        ]
        if eligible:
            matches = eligible

    def lane_key(spec: CookieLaneSpec) -> tuple[float, int, int]:
        if list_task:
            counter_key = (
                "new_list_calls"
                if task_type == TASK_LIST_NEW
                else "active_list_calls"
            )
            calls = s._lane_counter(quota, spec.lane_id, counter_key)
            new_preference = 0 if spec.lane_id.casefold() == "new" else 1
            return float(calls), new_preference, specs.index(spec)
        budget = max(1, spec.budget("detail"))
        utilization = s._lane_detail_calls(quota, spec.lane_id) / budget
        new_preference = 0 if spec.lane_id.casefold() == "new" else 1
        return utilization, new_preference, specs.index(spec)

    return min(matches, key=lane_key).lane_id


def pool_supports_job(name: str) -> bool:
    s = _sched()
    task_type = s.job_task_type(name)
    if not task_type:
        return True
    specs = s.cookie_pool_specs()
    return not specs or any(spec.supports_task(task_type) for spec in specs)


def cookie_pool_budget(kind: str, lane_id: str = "") -> int | None:
    s = _sched()
    specs = s.cookie_pool_specs()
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
    s = _sched()
    for spec in s.cookie_pool_specs():
        s.ensure_cookie_lane_quota(quota, spec.lane_id)


def any_detail_window_remaining(
    quota: dict,
    at: datetime | None = None,
) -> bool:
    s = _sched()
    window = s.active_detail_window(at)
    if window is None:
        return False
    specs = s.cookie_pool_specs()
    if not specs:
        return False
    return any(
        s.detail_window_remaining(quota, spec.lane_id, at) > 0
        for spec in specs
        if spec.enabled
        and spec.supports_task(TASK_ID_FOLLOWUP)
        and not s._lane_is_paused(spec.lane_id)
    )


def _has_healthy_budget_for_job(name: str) -> bool:
    """Return True when another unpaused pool lane can still run this job now."""
    s = _sched()
    if not s.cookie_pool_specs():
        return False
    candidate = s.job_lane_id(name)
    if not candidate or s._lane_is_paused(candidate, name):
        return False
    kind = job_budget_kind(name)
    if not kind:
        return True
    return s.remaining_budget(kind, s.load_quota(), lane_id=candidate) > 0
