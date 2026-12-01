"""Persistent pipeline phases, scheduler heartbeat, and pool metrics snapshots."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from crawler.id_ledger import ledger_state, set_ledger_state
from crawler.lock import database_write_lock
from crawler.task_routing import TASK_HISTORY_DETAIL, TASK_ID_FOLLOWUP
from storage.crawler_metrics import (
    format_crawler_pool_snapshot_log,
    metrics_path_for_db,
    record_crawler_pool_snapshot,
)
from storage.post_writer import SQLitePostStore


def _sched():
    from jobs import scheduler

    return scheduler


def save_heartbeat(*, state: str, job: str = "", detail: str = "") -> None:
    """Publish scheduler liveness without letting telemetry stop the crawler."""
    s = _sched()
    payload = {
        "date": s.quota_date(),
        "updated_at": s.beijing_now().isoformat(),
        "state": state,
        "job": job,
        "detail": str(detail)[-500:],
        "pid": os.getpid(),
    }
    try:
        s.HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = s.HEARTBEAT_PATH.with_name(f"{s.HEARTBEAT_PATH.name}.{os.getpid()}.tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(s.HEARTBEAT_PATH)
    except Exception as exc:
        print(f"[scheduler] heartbeat write failed: {exc}", flush=True)


def record_scheduler_metrics_snapshot(
    *,
    state: str,
    job: str = "",
    detail: str = "",
) -> bool:
    """Persist an exact queue snapshot without making an upstream request."""
    s = _sched()

    try:
        with database_write_lock(s.DB_PATH, 30):
            with SQLitePostStore(s.DB_PATH) as store:
                quota = s.load_quota()
                lanes = quota.get("cookie_lanes") or {}
                lane_detail_calls = {
                    str(lane_id): int((lane or {}).get("detail_calls", 0) or 0)
                    for lane_id, lane in lanes.items()
                    if isinstance(lane, dict)
                }
                snapshot = record_crawler_pool_snapshot(
                    store.conn,
                    metrics_path=metrics_path_for_db(s.DB_PATH),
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


def bootstrap_is_complete() -> bool:
    """Check the durable 20-page list1 baseline without source I/O."""
    s = _sched()
    try:
        with database_write_lock(s.DB_PATH):
            with SQLitePostStore(s.DB_PATH) as store:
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
    s = _sched()
    try:
        with database_write_lock(s.DB_PATH):
            with SQLitePostStore(s.DB_PATH) as store:
                store.ensure_runtime_schema()
                value = ledger_state(store.conn, s.PIPELINE_PHASE_KEY, "")
                return value if value in s.PIPELINE_PHASES else ""
    except Exception as exc:
        print(
            f"[scheduler] pipeline phase check failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return ""


def set_pipeline_phase(phase: str) -> str:
    """Persist one of the explicit crawler phases across restarts."""
    s = _sched()
    if phase not in s.PIPELINE_PHASES:
        raise ValueError(f"unsupported crawler pipeline phase: {phase}")
    with database_write_lock(s.DB_PATH):
        with SQLitePostStore(s.DB_PATH) as store:
            store.ensure_runtime_schema()
            set_ledger_state(store.conn, s.PIPELINE_PHASE_KEY, phase)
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
    s = _sched()
    with database_write_lock(s.DB_PATH):
        with SQLitePostStore(s.DB_PATH) as store:
            store.ensure_runtime_schema()
            current = ledger_state(store.conn, s.PIPELINE_PHASE_KEY, "")
            bootstrap_done = ledger_state(
                store.conn,
                "lists_bootstrap_complete",
                "0",
            ) in {"1", "true", "True", '"1"', '"true"'}
            if not bootstrap_done:
                target = s.PIPELINE_PHASE_BOOTSTRAP
            elif current == s.PIPELINE_PHASE_BOOTSTRAP:
                target = s.PIPELINE_PHASE_DETAIL_BACKFILL
            elif current in {
                s.PIPELINE_PHASE_LIST1_SEED,
                s.PIPELINE_PHASE_DETAIL_BACKFILL,
                s.PIPELINE_PHASE_MONITORING,
            }:
                target = current
            else:
                # ``monitor_list1_seed_complete`` belongs to the retired
                # scheduler.  Do not let that legacy marker skip the fresh
                # list1 stage after this architecture is enabled.
                target = s.PIPELINE_PHASE_LIST1_SEED
            if current != target:
                set_ledger_state(store.conn, s.PIPELINE_PHASE_KEY, target)
                store.conn.commit()
            return target


def bootstrap_details_are_complete() -> bool:
    """Return whether all current ID-table detail rows reached a terminal state."""
    s = _sched()
    try:
        with database_write_lock(s.DB_PATH):
            with SQLitePostStore(s.DB_PATH) as store:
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
    s = _sched()
    return s.bootstrap_details_are_complete()


def prepare_monitor_cutover() -> dict[str, object]:
    """Pause historical coverage rows at one durable queue boundary.

    The monitor still uses the one shared queue.  Only positive-priority rows
    that existed at this boundary are held; priority 0 refreshes and rows
    appended by later list scans remain eligible.  The boundary is written
    once so a restart cannot gradually move the definition of "old" work.
    """
    s = _sched()

    with database_write_lock(s.DB_PATH):
        with SQLitePostStore(s.DB_PATH) as store:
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
                s.beijing_now().isoformat(),
            )
            store.conn.commit()
            return {"queue_order_cutoff": cutoff, "created": True}


def monitor_list1_seed_is_complete() -> bool:
    """Return whether the post-cutover list1 seed made a real source call."""
    s = _sched()
    try:
        with database_write_lock(s.DB_PATH):
            with SQLitePostStore(s.DB_PATH) as store:
                store.ensure_runtime_schema()
                return ledger_state(store.conn, s.MONITOR_LIST1_SEED_KEY, "") in {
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
    s = _sched()
    with database_write_lock(s.DB_PATH):
        with SQLitePostStore(s.DB_PATH) as store:
            store.ensure_runtime_schema()
            set_ledger_state(store.conn, s.MONITOR_LIST1_SEED_KEY, "1")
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
    s = _sched()
    if "discover_new" in next_run:
        return

    next_run["discover_new"] = now + 3 * 60
    intervals["discover_new"] = s.NEW_DISCOVER_INTERVAL


def enable_remaining_monitor_jobs(
    next_run: dict[str, float],
    intervals: dict[str, float],
    now: float,
) -> None:
    """Add detail/list2 jobs after the first list1 request."""
    s = _sched()
    if "discover_new" not in next_run:
        next_run["discover_new"] = now + 3 * 60
        intervals["discover_new"] = s.NEW_DISCOVER_INTERVAL
    if "trickle_fill" not in next_run:
        next_run["trickle_fill"] = now + s.initial_detail_window_delay()
        intervals["trickle_fill"] = 60.0
    if "discover_active" not in next_run:
        list1_start = next_run.get("discover_new", now + 3 * 60)
        next_run["discover_active"] = list1_start + s.ACTIVE_DISCOVER_OFFSET
        intervals["discover_active"] = s.ACTIVE_DISCOVER_INTERVAL


def sync_pipeline_jobs(
    phase: str,
    next_run: dict[str, float],
    intervals: dict[str, float],
    now: float,
) -> None:
    """Make the in-memory schedule match the durable three-stage phase."""
    s = _sched()
    desired: set[str]
    if phase == s.PIPELINE_PHASE_BOOTSTRAP:
        desired = {"bootstrap_new", "trickle_fill_history"}
    elif phase == s.PIPELINE_PHASE_LIST1_SEED:
        desired = {"discover_new", "trickle_fill_history"}
    elif phase == s.PIPELINE_PHASE_DETAIL_BACKFILL:
        desired = {"trickle_fill", "trickle_fill_history"}
    elif phase == s.PIPELINE_PHASE_MONITORING:
        desired = {
            "trickle_fill",
            "discover_new",
            "discover_active",
        }
        s.prepare_monitor_cutover()
    else:
        raise ValueError(f"unsupported pipeline phase: {phase}")

    if s.PARALLEL_LANES_ENABLED:
        # The old/history lane is owned by jobs.lane_worker in parallel mode.
        # Keeping it here would let the main scheduler and the lane worker
        # compete for the same queue route.
        desired.discard("trickle_fill_history")

    for name in list(next_run):
        if name not in desired:
            next_run.pop(name, None)
            intervals.pop(name, None)

    starts = {
        "bootstrap_new": (60.0, s.BOOTSTRAP_RETRY_INTERVAL),
        "discover_new": (60.0 if phase == s.PIPELINE_PHASE_LIST1_SEED else 3 * 60, s.NEW_DISCOVER_INTERVAL),
        "discover_active": (
            (
                60.0
                if phase == s.PIPELINE_PHASE_LIST1_SEED
                else 3 * 60
            )
            + s.ACTIVE_DISCOVER_OFFSET,
            s.ACTIVE_DISCOVER_INTERVAL,
        ),
        "trickle_fill": (s.initial_detail_window_delay(), 60.0),
        "trickle_fill_history": (3 * 60, s.HISTORY_TRICKLE_INTERVAL),
    }
    for name in desired:
        if name not in next_run:
            delay, interval = starts[name]
            if name == "discover_active" and "discover_new" in next_run:
                next_run[name] = next_run["discover_new"] + s.ACTIVE_DISCOVER_OFFSET
            else:
                next_run[name] = now + delay
            intervals[name] = interval


@contextmanager
def running_heartbeat(job: str):
    """Keep liveness fresh while a long crawler subprocess is running."""
    s = _sched()
    stopped = threading.Event()

    def refresh() -> None:
        while not stopped.wait(s.HEARTBEAT_INTERVAL):
            s.save_heartbeat(state="running", job=job)

    worker = threading.Thread(
        target=refresh,
        daemon=True,
        name=f"scheduler-heartbeat-{job}",
    )
    s.save_heartbeat(state="running", job=job)
    worker.start()
    try:
        yield
    finally:
        stopped.set()
        worker.join(timeout=max(1.0, s.HEARTBEAT_INTERVAL + 1.0))
