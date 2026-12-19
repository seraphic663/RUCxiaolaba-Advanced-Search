"""Per-lane and global crawler pause persistence and rate-limit handling."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

from crawler.manual_quota import exclusive_control_lock
from jobs.scheduler_utils import job_budget_kind

_LIST_JOBS = frozenset({"bootstrap_new", "discover_new", "discover_active"})
_RATE_LIMIT_REASONS = frozenset({"rate_limited", "rate_limited_cooldown"})


def pause_blocks_job(pause: dict, job: str = "") -> bool:
    """Return True if *pause* applies to *job*.

    Upstream ``code=0103`` rate limits observed during detail fetches
    (``/article/article/info``) do not block list endpoints (``lists`` /
    ``lists2``).  Keeping list discovery running while detail jobs stay paused
    prevents full-day new-post coverage gaps without bypassing the detail limit.
    Any ``cookie_expired`` pause or list-job rate limit still blocks all jobs.
    """
    if not pause:
        return False
    if not job:
        return True
    if (
        job in _LIST_JOBS
        and pause.get("reason") in _RATE_LIMIT_REASONS
        and job_budget_kind(str(pause.get("job") or "")) == "detail"
    ):
        return False
    return True


def _sched():
    from jobs import scheduler

    return scheduler


def load_pause() -> dict:
    s = _sched()
    try:
        return json.loads(s.PAUSE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[scheduler] ignore invalid pause file: {exc}", flush=True)
        return {}


def _write_pause_document(document: dict) -> None:
    s = _sched()
    s.PAUSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not document:
        try:
            s.PAUSE_PATH.unlink()
        except FileNotFoundError:
            pass
        return
    temporary = s.PAUSE_PATH.with_name(f"{s.PAUSE_PATH.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(s.PAUSE_PATH)


def save_pause(
    *,
    reason: str,
    job: str,
    seconds: int,
    detail: str,
    lane_id: str = "",
) -> dict:
    s = _sched()
    until_dt = datetime.fromtimestamp(s.now_wall() + max(1, int(seconds)), s.CHINA_TZ)
    return s.save_pause_until(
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
    s = _sched()
    until = until_dt.timestamp()
    entry = {
        "reason": reason,
        "job": job,
        "until": until,
        "until_text": until_dt.astimezone(s.CHINA_TZ).isoformat(),
        "detail": detail[-500:],
        "updated_at": s.beijing_now().isoformat(),
    }
    document = s.load_pause()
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
    s._write_pause_document(document)
    print(
        f"[scheduler] pause crawler reason={reason} job={job} "
        f"lane={lane_id or 'global'} until={pause['until_text']}",
        flush=True,
    )
    return pause


def clear_pause(reason: str, lane_id: str = "") -> None:
    s = _sched()
    document = s.load_pause()
    if lane_id:
        lanes = document.get("lanes")
        if isinstance(lanes, dict):
            lanes.pop(str(lane_id), None)
            if lanes:
                document["lanes"] = lanes
            else:
                document.pop("lanes", None)
        s._write_pause_document(document)
    else:
        lanes = document.get("lanes")
        document = {"lanes": lanes} if isinstance(lanes, dict) and lanes else {}
        s._write_pause_document(document)
    print(
        f"[scheduler] clear pause reason={reason} "
        f"lane={lane_id or 'global'}",
        flush=True,
    )


def _normalize_pause_entry(pause: dict) -> dict:
    s = _sched()
    normalized = dict(pause)
    if normalized.get("reason") != "rate_limited":
        return normalized
    if str(normalized.get("updated_at", ""))[:10] != s.quota_date():
        return normalized
    reset_dt = s.next_beijing_reset()
    reset_ts = reset_dt.timestamp()
    until = float(normalized.get("until") or 0)
    if until >= reset_ts:
        return normalized
    normalized["until"] = reset_ts
    normalized["until_text"] = reset_dt.isoformat()
    normalized["detail"] = str(normalized.get("detail", ""))[-500:]
    normalized["updated_at"] = s.beijing_now().isoformat()
    return normalized


def normalize_pause(pause: dict) -> dict:
    s = _sched()
    normalized = s._normalize_pause_entry(pause)
    if normalized != pause:
        document = s.load_pause()
        lanes = document.get("lanes")
        document = dict(normalized)
        if isinstance(lanes, dict) and lanes:
            document["lanes"] = lanes
        s._write_pause_document(document)
    print(
        f"[scheduler] extend rate-limit pause until={normalized['until_text']}",
        flush=True,
    )
    return normalized


def active_pause(lane_id: str = "", job: str = "") -> dict:
    s = _sched()
    pool_enabled = bool(s.cookie_pool_specs())
    if lane_id and pool_enabled:
        document = s.load_pause()
        lanes = document.get("lanes")
        pause = lanes.get(str(lane_id), {}) if isinstance(lanes, dict) else {}
        if not isinstance(pause, dict):
            pause = {}
        if pause:
            normalized = s._normalize_pause_entry(pause)
            if normalized != pause:
                lanes[str(lane_id)] = normalized
                document["lanes"] = lanes
                s._write_pause_document(document)
            pause = normalized
        until = float(pause.get("until") or 0)
        if until > s.now_wall():
            return pause if pause_blocks_job(pause, job) else {}
        if pause:
            s.clear_pause("expired", lane_id=lane_id)
        return {}
    # In pool mode a legacy global pause belongs to the old single-cookie
    # route. It must not stop an otherwise healthy lane.
    if pool_enabled:
        return {}
    pause = s.load_pause()
    if pause:
        pause = s.normalize_pause(pause)
    until = float(pause.get("until") or 0)
    if until > s.now_wall():
        return pause if pause_blocks_job(pause, job) else {}
    if pause:
        s.clear_pause("expired")
    return {}


def handle_rate_limit(*, job: str, detail: str, lane_id: str = "") -> dict:
    """Record rate limit and pause only the affected lane until next Beijing reset."""
    s = _sched()
    lock_path = s.QUOTA_PATH.with_name(s.QUOTA_PATH.name + ".lock")
    with exclusive_control_lock(lock_path):
        quota = s.load_quota()
        count = int(quota.get("rate_limited", 0) or 0) + 1
        quota["rate_limited"] = count
        quota["last_rate_limited_at"] = s.beijing_now().isoformat()
        quota["last_rate_limited_job"] = job
        quota["last_rate_limited_lane"] = str(lane_id or "")
        quota["last_rate_limited_source_calls"] = s.quota_source_calls(quota)
        lane = None
        if lane_id:
            lane = s.ensure_cookie_lane_quota(quota, lane_id)
            lane["rate_limited"] = int(lane.get("rate_limited", 0) or 0) + 1
            lane["last_rate_limited_at"] = s.beijing_now().isoformat()
            lane["last_rate_limited_job"] = job
            lane["rate_limit_pacing_anchor"] = s.lane_source_calls(quota, lane_id)
            hard = lane["rate_limited"] >= s.RATE_LIMIT_HARD_THRESHOLD
            lane["rate_limit_state"] = "hard" if hard else "cooldown"
        else:
            hard = count >= s.RATE_LIMIT_HARD_THRESHOLD
        quota["rate_limit_state"] = "hard" if hard else "cooldown"
        quota["rate_limit_pacing_anchor"] = s.quota_source_calls(quota)
        s.save_quota(quota)
        s.append_quota_history(
            quota,
            reason="rate_limited" if hard else "rate_limited_soft",
            job=job,
            lane_id=lane_id,
        )

    if hard:
        return s.save_pause_until(
            reason="rate_limited",
            job=job,
            until_dt=s.next_beijing_reset(),
            detail=detail,
            lane_id=lane_id,
        )

    cooldown_until = s.beijing_now() + timedelta(seconds=s.RATE_LIMIT_RETRY_COOLDOWN)
    return s.save_pause_until(
        reason="rate_limited_cooldown",
        job=job,
        until_dt=min(cooldown_until, s.next_beijing_reset()),
        detail=detail,
        lane_id=lane_id,
    )
