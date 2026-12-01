"""Stateless parsing, scheduling-priority, and CLI argument helpers for jobs.scheduler."""

from __future__ import annotations

import os
from datetime import datetime

OVERDUE_JOB_PRIORITY = {
    "bootstrap_new": 0,
    "trickle_fill": 0,
    "trickle_fill_history": 3,
    "discover_new": 1,
    "discover_active": 2,
}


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


def classify_error(stderr: str) -> str:
    text = stderr.lower()
    if "rate_limited:" in text:
        return "rate_limited"
    if "cookie_expired" in text:
        return "cookie_expired"
    return ""


def select_next_job(
    next_run: dict[str, float],
    now: float,
    *,
    resume_active: bool = False,
) -> str:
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


def replace_arg(args: list[str], flag: str, value: int | str) -> list[str]:
    updated = list(args)
    try:
        index = updated.index(flag)
    except ValueError:
        return [*updated, flag, str(value)]
    updated[index + 1] = str(value)
    return updated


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


def quota_key(kind: str) -> str:
    return {
        "new_list": "new_list_calls",
        "active_list": "active_list_calls",
        "detail": "detail_calls",
    }[kind]
