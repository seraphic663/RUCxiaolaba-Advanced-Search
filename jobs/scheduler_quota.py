"""Clock helpers, quota release curves, detail windows, and daily quota persistence."""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timedelta

from crawler.cookie_pool import COOKIE_KINDS
from crawler.lock import database_write_lock
from crawler.manual_quota import exclusive_control_lock
from crawler.task_routing import TASK_ID_FOLLOWUP
from storage.post_writer import SQLitePostStore


def _sched():
    from jobs import scheduler

    return scheduler


def now_wall() -> float:
    return time.time()


def beijing_now() -> datetime:
    s = _sched()
    return datetime.now(s.CHINA_TZ)


def quota_date() -> str:
    s = _sched()
    return s.beijing_now().date().isoformat()


def next_beijing_reset() -> datetime:
    s = _sched()
    tomorrow = s.beijing_now().date() + timedelta(days=1)
    return datetime.combine(
        tomorrow,
        datetime.min.time(),
        tzinfo=s.CHINA_TZ,
    ) + timedelta(minutes=s.RESET_GRACE_MINUTES)


def quota_release_steps() -> list[tuple[int, float]]:
    s = _sched()
    steps = s.parse_release_steps(s.QUOTA_RELEASE_STEPS_TEXT)
    if steps:
        return steps
    first_hour = min(23, s.QUOTA_FIRST_RELEASE_HOUR)
    second_hour = min(23, max(first_hour + 1, s.QUOTA_SECOND_RELEASE_HOUR))
    return [(first_hour * 60, 0.5), (second_hour * 60, 1.0)]


def detail_quota_release_steps(lane_id: str = "") -> list[tuple[int, float]]:
    s = _sched()
    lane_key = str(lane_id or "").lower()
    id_lane = lane_key in {"new", "old"} or any(
        spec.lane_id.lower() == lane_key and spec.supports_task(TASK_ID_FOLLOWUP)
        for spec in s.cookie_pool_specs()
    )
    text = (
        s.NEW_DETAIL_QUOTA_RELEASE_STEPS_TEXT
        if id_lane
        else s.DETAIL_QUOTA_RELEASE_STEPS_TEXT
    )
    steps = s.parse_release_steps(text)
    return steps or s.quota_release_steps()


def quota_release_fraction(at: datetime | None = None) -> float:
    s = _sched()
    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    current_minute = at.hour * 60 + at.minute
    released = 0.0
    for minute, fraction in s.quota_release_steps():
        if current_minute >= minute:
            released = fraction
        else:
            break
    return released


def release_fraction_for_steps(
    steps: list[tuple[int, float]],
    at: datetime | None = None,
) -> float:
    s = _sched()
    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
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
    s = _sched()
    return s.release_fraction_for_steps(s.detail_quota_release_steps(lane_id), at)


def next_detail_quota_release(
    at: datetime | None = None,
    lane_id: str = "",
) -> datetime:
    """Return the next release point for the detail-only budget lane."""
    s = _sched()
    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    current_minute = at.hour * 60 + at.minute
    current_fraction = s.detail_quota_release_fraction(at, lane_id=lane_id)
    steps = s.detail_quota_release_steps(lane_id)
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
        tzinfo=s.CHINA_TZ,
    ).replace(
        hour=first_minute // 60,
        minute=first_minute % 60,
    )


def quota_release_fraction_for_kind(
    kind: str,
    at: datetime | None = None,
    lane_id: str = "",
) -> float:
    s = _sched()
    return s.detail_quota_release_fraction(at, lane_id=lane_id) if kind == "detail" else s.quota_release_fraction(at)


def next_quota_release_for_kind(
    kind: str,
    at: datetime | None = None,
    lane_id: str = "",
) -> datetime:
    s = _sched()
    return s.next_detail_quota_release(at, lane_id=lane_id) if kind == "detail" else s.next_quota_release(at)


def quota_record_release_steps(quota: dict) -> list[tuple[int, float]]:
    s = _sched()
    records = quota.get("detail_release_steps") or quota.get("release_steps")
    if not isinstance(records, list):
        return []
    text = ",".join(
        f"{item.get('time')}={item.get('fraction')}"
        for item in records
        if isinstance(item, dict)
    )
    return s.parse_release_steps(text)


def estimated_released_capacity(
    budget: int,
    steps: list[tuple[int, float]],
) -> int:
    """Upper bound for one detail worker under a stepped release profile."""
    s = _sched()
    if budget <= 0 or not steps:
        return 0
    used = 0
    interval_minutes = max(1, int(s.TRICKLE_INTERVAL) // 60)
    per_run = max(1, int(s.TRICKLE_LIMIT))
    for index, (minute, fraction) in enumerate(steps):
        next_minute = steps[index + 1][0] if index + 1 < len(steps) else 24 * 60
        runs = max(0, (next_minute - minute) // interval_minutes)
        allowed = min(int(budget), int(int(budget) * float(fraction)))
        used = min(allowed, used + runs * per_run)
    return min(int(budget), used)


def next_quota_release(at: datetime | None = None) -> datetime:
    s = _sched()
    return s.next_quota_release_from_steps(s.quota_release_steps(), at)


def next_quota_release_from_steps(
    steps: list[tuple[int, float]],
    at: datetime | None = None,
) -> datetime:
    s = _sched()
    steps = steps or s.quota_release_steps()
    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    current_minute = at.hour * 60 + at.minute
    current_fraction = s.release_fraction_for_steps(steps, at)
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
        tzinfo=s.CHINA_TZ,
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
    s = _sched()
    specs = s.cookie_pool_specs()
    if specs:
        return sum(
            spec.budget("total") or sum(spec.budget(kind) for kind in COOKIE_KINDS)
            for spec in specs if spec.enabled
        )
    return (
        s.DAILY_NEW_LIST_BUDGET + s.DAILY_ACTIVE_LIST_BUDGET + s.DAILY_DETAIL_BUDGET
    )


def configured_admin_budget() -> int:
    s = _sched()
    return s.DAILY_ADMIN_PREVIEW_BUDGET + s.DAILY_ADMIN_DETAIL_BUDGET


def clamp_detail_budget(value: int) -> int:
    s = _sched()
    return min(
        s.DAILY_DETAIL_BUDGET,
        max(s.DETAIL_ADAPTIVE_MIN, int(value)),
    )


def detail_budget_target(quota: dict | None = None) -> int:
    s = _sched()
    if not s.DETAIL_ADAPTIVE_ENABLED:
        return s.DAILY_DETAIL_BUDGET
    stored = (quota or {}).get("detail_budget_target")
    if stored is None:
        return s.DETAIL_ADAPTIVE_START
    try:
        return s.clamp_detail_budget(int(stored))
    except (TypeError, ValueError):
        return s.DETAIL_ADAPTIVE_START


def next_detail_budget_target(previous: dict) -> tuple[int, str]:
    """Use yesterday's actual utilization to choose a stable daily target."""
    s = _sched()
    if not s.DETAIL_ADAPTIVE_ENABLED:
        return s.DAILY_DETAIL_BUDGET, "fixed"
    target = s.detail_budget_target(previous)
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
    if utilization >= s.DETAIL_ADAPTIVE_UTILIZATION:
        increased = s.clamp_detail_budget(target + s.DETAIL_ADAPTIVE_STEP)
        return (
            increased,
            "fully_used_increase" if increased > target else "at_ceiling",
        )
    previous_steps = s.quota_record_release_steps(previous)
    reachable = s.estimated_released_capacity(effective, previous_steps)
    if (
        0 < reachable < effective
        and used / reachable >= s.DETAIL_ADAPTIVE_SCHEDULE_UTILIZATION
    ):
        increased = s.clamp_detail_budget(target + s.DETAIL_ADAPTIVE_STEP)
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
    s = _sched()
    if not quota or not quota.get("date"):
        return
    record = {
        "date": quota.get("date"),
        "reason": reason,
        "job": job,
        "lane_id": str(lane_id or ""),
        "recorded_at": s.beijing_now().isoformat(),
        "source_calls": s.quota_source_calls(quota),
        "new_list_calls": int(quota.get("new_list_calls", 0) or 0),
        "active_list_calls": int(quota.get("active_list_calls", 0) or 0),
        "detail_calls": int(quota.get("detail_calls", 0) or 0),
        "admin_preview_calls": int(quota.get("admin_preview_calls", 0) or 0),
        "admin_detail_calls": int(quota.get("admin_detail_calls", 0) or 0),
        "rate_limited": int(quota.get("rate_limited", 0) or 0),
        "rate_limit_excluded_dates": sorted(s.QUOTA_RATE_LIMIT_EXCLUDED_DATES),
        "rate_limit_pacing_anchor": int(
            quota.get("rate_limit_pacing_anchor", 0) or 0
        ),
        "detail_budget_target": s.detail_budget_target(quota),
        "effective_detail_budget": int(
            quota.get("effective_detail_budget", 0) or 0
        ),
        "detail_budget_decision": str(
            quota.get("detail_budget_decision", "")
        ),
        "configured_source_budget": int(
            quota.get("configured_source_budget", 0)
            or s.configured_source_budget()
        ),
        "configured_admin_budget": int(
            quota.get("configured_admin_budget", 0)
            or s.configured_admin_budget()
        ),
        "configured_total_budget": int(
            quota.get("configured_total_budget", 0)
            or s.configured_source_budget() + s.configured_admin_budget()
        ),
        "release_fraction": float(
            quota.get("release_fraction", s.quota_release_fraction()) or 0
        ),
        "detail_release_fraction": float(
            quota.get(
                "detail_release_fraction",
                s.detail_quota_release_fraction(),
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
    with s.QUOTA_HISTORY_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def rate_limit_pacing_anchor() -> int:
    """Return the latest observed shared wall, advanced only by safe usage.

    A wall observation is that day's crawler plus user usage, not a permanent
    source capacity. Safe day rollovers may raise the anchor, but only another
    rate-limit observation may lower it.
    """
    s = _sched()
    if not s.QUOTA_ADAPTIVE_ENABLED:
        return 0
    try:
        lines = s.QUOTA_HISTORY_PATH.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return 0
    except Exception as exc:
        print(f"[scheduler] ignore invalid quota history: {exc}", flush=True)
        return 0
    cutoff = s.beijing_now().date() - timedelta(days=s.QUOTA_ADAPTIVE_LOOKBACK_DAYS)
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
    s = _sched()
    return s.configured_source_budget()


def adaptive_scale() -> float:
    return 1.0


def daily_budget(
    kind: str,
    quota: dict | None = None,
    *,
    lane_id: str = "",
) -> int:
    s = _sched()
    pool_budget = s.cookie_pool_budget(kind, lane_id=lane_id)
    if pool_budget is not None:
        # Pool budgets are explicit per-session ceilings.  Do not apply the
        # single-session adaptive detail target to them a second time.
        base = pool_budget
    else:
        base = {
            "new_list": s.DAILY_NEW_LIST_BUDGET,
            "active_list": s.DAILY_ACTIVE_LIST_BUDGET,
            "detail": s.detail_budget_target(quota),
        }[kind]
    if base <= 0:
        return 0
    return max(1, int(base * s.adaptive_scale()))


def current_source_budget(quota: dict | None = None, lane_id: str = "") -> int:
    s = _sched()
    return sum(
        s.daily_budget(kind, quota, lane_id=lane_id)
        for kind in ("new_list", "active_list", "detail")
    )


def source_pacing_allowance(
    quota: dict | None = None,
    lane_id: str = "",
) -> int:
    """Pace near the observed wall, then restore the full ceiling at 23:30."""
    s = _sched()
    quota = quota or {}
    total_budget = s.current_source_budget(quota, lane_id=lane_id)
    if lane_id and s.cookie_pool_specs():
        lane = s.ensure_cookie_lane_quota(quota, lane_id)
        anchor = int(lane.get("rate_limit_pacing_anchor", 0) or 0)
    else:
        anchor = int(
            quota.get("rate_limit_pacing_anchor", 0)
            or s.rate_limit_pacing_anchor()
            or 0
        )
    fraction = s.detail_quota_release_fraction(lane_id=lane_id)
    if anchor <= 0 or fraction >= 1.0:
        return total_budget
    return min(total_budget, max(1, int(anchor * fraction)))


def load_quota() -> dict:
    s = _sched()
    today = s.quota_date()
    try:
        quota = json.loads(s.QUOTA_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        quota = {}
    except Exception as exc:
        print(f"[scheduler] ignore invalid quota file: {exc}", flush=True)
        quota = {}
    if quota.get("date") != today:
        previous = quota
        if quota.get("date"):
            s.append_quota_history(quota, reason="day_rollover")
            detail_target, detail_decision = s.next_detail_budget_target(
                previous
            )
        else:
            detail_target = s.DETAIL_ADAPTIVE_START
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
            "updated_at": s.beijing_now().isoformat(),
        }
        s.save_quota(quota)
    quota.setdefault("new_list_calls", 0)
    quota.setdefault("active_list_calls", 0)
    quota.setdefault("admin_preview_calls", 0)
    quota.setdefault("admin_detail_calls", 0)
    if "detail_budget_target" not in quota:
        quota["detail_budget_target"] = s.DETAIL_ADAPTIVE_START
        quota["detail_budget_decision"] = "initial"
    else:
        quota["detail_budget_target"] = s.detail_budget_target(quota)
        quota.setdefault("detail_budget_decision", "carried")
    before_lanes = json.dumps(quota.get("cookie_lanes", {}), sort_keys=True)
    s.sync_cookie_lane_quotas(quota)
    if json.dumps(quota.get("cookie_lanes", {}), sort_keys=True) != before_lanes:
        s.save_quota(quota)
    if "list_calls" in quota:
        # Older quota files only had a combined list counter. Keep the value
        # visible but do not split it retroactively; the new per-source counters
        # are authoritative from this deployment onward.
        quota.setdefault("legacy_list_calls", quota.get("list_calls", 0))
        quota.pop("list_calls", None)
    return quota


def save_quota(quota: dict) -> None:
    s = _sched()
    recorded_detail_steps = quota.get("detail_release_steps")
    if not recorded_detail_steps and int(quota.get("detail_calls", 0) or 0) > 0:
        recorded_detail_steps = quota.get("release_steps")
    quota["detail_budget_target"] = s.detail_budget_target(quota)
    quota["updated_at"] = s.beijing_now().isoformat()
    quota["release_fraction"] = s.quota_release_fraction()
    quota["detail_release_fraction"] = s.detail_quota_release_fraction()
    quota["configured_source_budget"] = s.configured_source_budget()
    quota["configured_admin_budget"] = s.configured_admin_budget()
    quota["configured_total_budget"] = s.configured_source_budget() + s.configured_admin_budget()
    quota["adaptive_source_budget"] = s.adaptive_source_budget()
    quota["adaptive_scale"] = s.adaptive_scale()
    quota["rate_limit_excluded_dates"] = sorted(
        s.QUOTA_RATE_LIMIT_EXCLUDED_DATES
    )
    quota["effective_detail_budget"] = s.daily_budget("detail", quota)
    quota["effective_source_budget"] = sum(
        s.daily_budget(kind, quota)
        for kind in ("new_list", "active_list", "detail")
    )
    quota.setdefault("rate_limit_pacing_anchor", s.rate_limit_pacing_anchor())
    quota["source_pacing_allowance"] = s.source_pacing_allowance(quota)
    quota["release_steps"] = [
        {
            "time": f"{minute // 60:02d}:{minute % 60:02d}",
            "fraction": fraction,
        }
        for minute, fraction in s.quota_release_steps()
    ]
    quota["detail_release_steps"] = recorded_detail_steps or [
        {
            "time": f"{minute // 60:02d}:{minute % 60:02d}",
            "fraction": fraction,
        }
        for minute, fraction in s.detail_quota_release_steps()
    ]
    s.QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = s.QUOTA_PATH.with_name(f"{s.QUOTA_PATH.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(quota, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(s.QUOTA_PATH)


def refresh_runtime_state() -> dict:
    """Refresh quota metadata and repair local queue invariants without source I/O."""
    s = _sched()
    quota_lock = s.QUOTA_PATH.with_name(s.QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(quota_lock):
        quota = s.load_quota()
        s.save_quota(quota)
    with database_write_lock(s.DB_PATH):
        with SQLitePostStore(s.DB_PATH) as store:
            store.ensure_runtime_schema()
    return quota


def detail_night_bounds() -> tuple[int, int]:
    s = _sched()
    start = s._clock_minute(s.DETAIL_NIGHT_START, 4 * 60)
    end = s._clock_minute(s.DETAIL_NIGHT_END, 6 * 60)
    if end <= start:
        return 4 * 60, 6 * 60
    return start, end


def detail_night_active(at: datetime | None = None) -> bool:
    s = _sched()
    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    start, end = s.detail_night_bounds()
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
    s = _sched()

    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    minute = at.hour * 60 + at.minute
    morning_start = s._clock_window_minute(s.DETAIL_MORNING_START, 1 * 60)
    morning_end = s._clock_window_minute(s.DETAIL_MORNING_END, 19 * 60)
    evening_start = s._clock_window_minute(s.DETAIL_EVENING_START, 19 * 60)
    evening_end = s._clock_window_minute(s.DETAIL_EVENING_END, 24 * 60)
    if morning_start <= minute < morning_end:
        return "morning", morning_start, morning_end, s.DETAIL_MORNING_TARGET
    if evening_start <= minute < evening_end:
        return "evening", evening_start, evening_end, s.DETAIL_DAILY_TARGET
    return None


def next_detail_window_start(at: datetime | None = None) -> datetime:
    """Return the next fixed detail window start in Beijing time."""
    s = _sched()

    at = at.astimezone(s.CHINA_TZ) if at else s.beijing_now()
    minute = at.hour * 60 + at.minute
    morning_start = s._clock_window_minute(s.DETAIL_MORNING_START, 1 * 60)
    evening_start = s._clock_window_minute(s.DETAIL_EVENING_START, 19 * 60)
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
        tzinfo=s.CHINA_TZ,
    ).replace(
        hour=morning_start // 60,
        minute=morning_start % 60,
    )


def detail_window_remaining(
    quota: dict,
    lane_id: str,
    at: datetime | None = None,
) -> int:
    s = _sched()
    window = s.active_detail_window(at)
    if window is None or not lane_id:
        return 0
    total = s.cookie_pool_budget("total", lane_id) or 0
    detail_used = s._lane_detail_calls(quota, lane_id)
    detail_cap = s.cookie_pool_budget("detail", lane_id)
    if detail_cap is None:
        detail_cap = 500
    if not total:
        return max(0, min(window[3], 500, detail_cap) - detail_used)
    reserve = s.EVENING_LIST_RESERVE if window[0] == "evening" else 0
    lane_detail_target = detail_cap if window[0] == "evening" else min(detail_cap, window[3])
    return max(
        0,
        min(
            lane_detail_target - detail_used,
            total - s.lane_source_calls(quota, lane_id) - reserve,
        ),
    )


def pending_list_reserve(next_run, intervals, now, at):
    """Protect remaining scheduled list rounds until Beijing midnight."""
    s = _sched()
    window = s.active_detail_window(at)
    if window is None or window[0] != "evening":
        return 0
    midnight = (at + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = now + (midnight - at).total_seconds()
    reserve = 0
    for job, pages in (("discover_new", s.DISCOVER_LATEST_REGULAR_PAGES),
                       ("discover_active", s.DISCOVER_ACTIVE_REGULAR_PAGES)):
        due = max(now, next_run.get(job, end))
        if due < end:
            reserve += math.ceil((end - due) / max(1, intervals[job])) * pages
    return reserve


def detail_trickle_interval(at: datetime | None = None) -> int:
    s = _sched()
    return s.NIGHT_TRICKLE_INTERVAL if s.detail_night_active(at) else s.DAY_TRICKLE_INTERVAL


def next_detail_trickle_run(finished_at: float) -> float:
    """Continue immediately inside a window; otherwise wait for the next one."""
    s = _sched()

    now = s.beijing_now()
    if s.active_detail_window(now):
        return finished_at + 1.0
    target = s.next_detail_window_start(now)
    return finished_at + max(1.0, (target - now).total_seconds())


def initial_detail_window_delay() -> float:
    """Delay the first detail attempt until a fixed window is open."""
    s = _sched()

    now = s.beijing_now()
    if s.active_detail_window(now):
        return 90.0
    return max(60.0, (s.next_detail_window_start(now) - now).total_seconds())


def next_detail_window_after_no_work(finished_at: float) -> float:
    """Do not spin inside a window when the queue has no eligible work."""
    s = _sched()

    now = s.beijing_now()
    target = s.next_detail_window_start(now)
    return finished_at + max(60.0, (target - now).total_seconds())


def remaining_budget(
    kind: str,
    quota: dict,
    *,
    lane_id: str = "",
) -> int:
    # Lists share the explicit per-session total at all times. Legacy pools
    # without a total retain their previous accounting policy.
    s = _sched()
    if kind in s.UNMETERED_LIST_KINDS:
        total = s.cookie_pool_budget("total", lane_id) or 0
        if total and lane_id:
            return max(0, total - s.lane_source_calls(quota, lane_id))
        return 2**31 - 1
    if kind == "detail" and (specs := s.cookie_pool_specs()):
        # Pool detail requests never fall back to the legacy release curve:
        # it can release 5% at midnight while the fixed window is still closed.
        window = s.active_detail_window()
        if window is None:
            return 0
        if lane_id:
            hard_remaining = max(
                0,
                s.daily_budget("detail", quota, lane_id=lane_id)
                - s._lane_detail_calls(quota, lane_id),
            )
            return min(s.detail_window_remaining(quota, lane_id), hard_remaining)
        return sum(
            s.detail_window_remaining(quota, spec.lane_id)
            for spec in specs if spec.enabled
        )
    fraction = (
        s.detail_quota_release_fraction(lane_id=lane_id)
        if kind == "detail"
        else s.quota_release_fraction_for_kind(kind, lane_id=lane_id)
    )
    if fraction <= 0:
        return 0
    key = s.quota_key(kind)
    if lane_id:
        lane = s.ensure_cookie_lane_quota(quota, lane_id)
        used = int(lane.get(key, 0) or 0)
    else:
        used = int(quota.get(key, 0) or 0)
    allowed = int(s.daily_budget(kind, quota, lane_id=lane_id) * fraction)
    lane_remaining = max(0, allowed - used)
    if kind == "detail":
        # Detail is the only internally budgeted source lane now.  Subtracting
        # list calls here would make an otherwise available detail slot look
        # exhausted.
        return lane_remaining
    pacing_remaining = max(
        0,
        s.source_pacing_allowance(quota, lane_id=lane_id)
        - (s.lane_source_calls(quota, lane_id) if lane_id else s.quota_source_calls(quota)),
    )
    return min(lane_remaining, pacing_remaining)


def quota_counter_snapshot(kind: str, lane_id: str = "") -> tuple[str, int]:
    s = _sched()
    if not kind:
        return "", 0
    lock_path = s.QUOTA_PATH.with_name(s.QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(lock_path):
        quota = s.load_quota()
        if lane_id:
            lane = s.ensure_cookie_lane_quota(quota, lane_id)
            calls = int(lane.get(s.quota_key(kind), 0) or 0)
        else:
            calls = int(quota.get(s.quota_key(kind), 0) or 0)
        return str(quota.get("date") or ""), calls
