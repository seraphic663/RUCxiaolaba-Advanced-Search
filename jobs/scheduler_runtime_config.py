"""Runtime-editable scheduler configuration with validation, atomic persistence, and hot reload."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from crawler.manual_quota import exclusive_control_lock

CLOCK_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
CLOCK_END_RE = re.compile(r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$")

RUNTIME_FIELDS: tuple[str, ...] = (
    "DETAIL_MORNING_START",
    "DETAIL_MORNING_END",
    "DETAIL_MORNING_TARGET",
    "DETAIL_EVENING_START",
    "DETAIL_EVENING_END",
    "DETAIL_DAILY_TARGET",
    "DETAIL_WINDOW_BATCH_LIMIT",
    "TRICKLE_MIN_DELAY",
    "TRICKLE_MAX_DELAY",
    "NEW_DISCOVER_INTERVAL",
    "DISCOVER_LATEST_REGULAR_PAGES",
    "ACTIVE_DISCOVER_INTERVAL",
    "DISCOVER_ACTIVE_REGULAR_PAGES",
    "TRICKLE_REFRESH_LIMIT",
)

_BASE_DEFAULTS: dict[str, Any] = {}
_LAST_STAT: tuple[bool, int, int] | None = None


def _sched():
    from jobs import scheduler

    return scheduler


def runtime_config_path(db_path: str | Path | None = None) -> Path:
    explicit = os.environ.get("CRAWLER_RUNTIME_CONFIG_FILE", "").strip()
    if explicit:
        return Path(explicit)
    s = _sched()
    base = Path(db_path) if db_path is not None else Path(s.DB_PATH)
    return base.with_name("scheduler_runtime_config.json")


def _ensure_base_defaults() -> dict[str, Any]:
    s = _sched()
    if not _BASE_DEFAULTS:
        for key in RUNTIME_FIELDS:
            _BASE_DEFAULTS[key] = getattr(s, key)
    return _BASE_DEFAULTS


def _parse_int(value: Any, name: str, lo: int, hi: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if num < lo or num > hi:
        raise ValueError(f"{name} 必须在 {lo} 到 {hi} 之间")
    return num


def _parse_float(value: Any, name: str, lo: float, hi: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是数字") from exc
    if num < lo or num > hi:
        raise ValueError(f"{name} 必须在 {lo} 到 {hi} 之间")
    return round(num, 2)


def _parse_clock(value: Any, name: str, *, allow_24: bool = False) -> str:
    text = str(value or "").strip()
    pattern = CLOCK_END_RE if allow_24 else CLOCK_RE
    if not pattern.match(text):
        hint = "HH:MM（或 24:00）" if allow_24 else "HH:MM"
        raise ValueError(f"{name} 格式无效，应为 {hint}")
    return text


def validate_runtime_overrides(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("scheduler 配置必须是 JSON 对象")
    defaults = _ensure_base_defaults()
    merged = dict(defaults)
    clean: dict[str, Any] = {}

    validators = {
        "DETAIL_MORNING_START": lambda v: _parse_clock(v, "上午窗口开始时间"),
        "DETAIL_MORNING_END": lambda v: _parse_clock(v, "上午窗口结束时间", allow_24=True),
        "DETAIL_MORNING_TARGET": lambda v: _parse_int(v, "上午窗口目标", 0, 800),
        "DETAIL_EVENING_START": lambda v: _parse_clock(v, "晚间窗口开始时间"),
        "DETAIL_EVENING_END": lambda v: _parse_clock(v, "晚间窗口结束时间", allow_24=True),
        "DETAIL_DAILY_TARGET": lambda v: _parse_int(v, "全天详情目标", 0, 800),
        "DETAIL_WINDOW_BATCH_LIMIT": lambda v: _parse_int(v, "单批详情条数", 1, 50),
        "TRICKLE_MIN_DELAY": lambda v: _parse_float(v, "最小请求间隔(秒)", 3.0, 60.0),
        "TRICKLE_MAX_DELAY": lambda v: _parse_float(v, "最大请求间隔(秒)", 3.0, 120.0),
        "NEW_DISCOVER_INTERVAL": lambda v: _parse_int(v, "list1 扫描间隔(秒)", 300, 86400),
        "DISCOVER_LATEST_REGULAR_PAGES": lambda v: _parse_int(v, "list1 最大页数", 1, 30),
        "ACTIVE_DISCOVER_INTERVAL": lambda v: _parse_int(v, "list2 扫描间隔(秒)", 300, 86400),
        "DISCOVER_ACTIVE_REGULAR_PAGES": lambda v: _parse_int(v, "list2 最大页数", 1, 30),
        "TRICKLE_REFRESH_LIMIT": lambda v: _parse_int(v, "单批刷新上限", 0, 50),
    }

    for key, value in raw.items():
        if key not in validators or value is None:
            continue
        parsed = validators[key](value)
        clean[key] = parsed
        merged[key] = parsed

    if merged["TRICKLE_MAX_DELAY"] < merged["TRICKLE_MIN_DELAY"]:
        raise ValueError("最大请求间隔不能小于最小请求间隔")
    if merged["DETAIL_MORNING_TARGET"] > merged["DETAIL_DAILY_TARGET"]:
        raise ValueError("上午窗口目标不能大于全天详情目标")

    s = _sched()
    if s._clock_window_minute(merged["DETAIL_MORNING_END"], 19 * 60) <= s._clock_minute(merged["DETAIL_MORNING_START"], 60):
        raise ValueError("上午窗口结束时间必须晚于开始时间")
    if s._clock_window_minute(merged["DETAIL_EVENING_END"], 24 * 60) <= s._clock_minute(merged["DETAIL_EVENING_START"], 19 * 60):
        raise ValueError("晚间窗口结束时间必须晚于开始时间")
    return clean


def load_runtime_overrides(db_path: str | Path | None = None) -> dict[str, Any]:
    path = runtime_config_path(db_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[scheduler] ignore invalid runtime config file: {exc}", flush=True)
        return {}
    if not isinstance(data, dict):
        return {}
    try:
        return validate_runtime_overrides(data)
    except ValueError as exc:
        print(f"[scheduler] ignore out-of-range runtime config: {exc}", flush=True)
        return {}


def save_runtime_overrides(raw: dict[str, Any], db_path: str | Path | None = None) -> dict[str, Any]:
    clean = validate_runtime_overrides(raw)
    path = runtime_config_path(db_path)
    lock_path = path.with_name(path.name + ".lock")
    with exclusive_control_lock(lock_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    apply_runtime_config_overrides(force=True, db_path=db_path)
    return clean


def reset_runtime_overrides(db_path: str | Path | None = None) -> None:
    path = runtime_config_path(db_path)
    lock_path = path.with_name(path.name + ".lock")
    with exclusive_control_lock(lock_path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    apply_runtime_config_overrides(force=True, db_path=db_path)


def _file_sig(path: Path | None) -> tuple[bool, int, int]:
    if path is None:
        return (False, 0, 0)
    try:
        st = path.stat()
        return (True, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return (False, 0, 0)


def apply_runtime_config_overrides(
    intervals: dict[str, float] | None = None,
    *,
    force: bool = False,
    db_path: str | Path | None = None,
) -> bool:
    """Hot-reload scheduler constants when runtime config or cookie pool changes."""
    global _LAST_STAT
    s = _sched()
    defaults = _ensure_base_defaults()
    path = runtime_config_path(db_path)
    pool_path = _resolve_cookie_pool_path(db_path)
    cfg_sig = _file_sig(path)
    pool_sig = _file_sig(pool_path)
    sig = (cfg_sig, pool_sig)

    if not force and sig == _LAST_STAT:
        return False
    _LAST_STAT = sig

    overrides = load_runtime_overrides(db_path) if cfg_sig[0] else {}
    effective = dict(defaults)
    effective.update(overrides)
    for key, value in effective.items():
        setattr(s, key, value)
    if intervals is not None:
        if "discover_new" in intervals:
            intervals["discover_new"] = float(s.NEW_DISCOVER_INTERVAL)
        if "discover_active" in intervals:
            intervals["discover_active"] = float(s.ACTIVE_DISCOVER_INTERVAL)
    return True


def _resolve_cookie_pool_path(db_path: str | Path | None = None) -> Path | None:
    s = _sched()
    raw = str(s.COOKIE_POOL_PATH or "").strip()
    if raw:
        return Path(raw)
    base = Path(db_path) if db_path is not None else Path(s.DB_PATH)
    candidate = base.with_name("cookie_pool.json")
    return candidate if candidate.exists() else None


def read_cookie_pool_for_admin(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Return lane budgets and enable flags without ever reading cookie values."""
    pool_path = _resolve_cookie_pool_path(db_path)
    if pool_path is None or not pool_path.exists():
        return []
    data = json.loads(pool_path.read_text(encoding="utf-8"))
    lanes = data.get("lanes") if isinstance(data, dict) else []
    result: list[dict[str, Any]] = []
    for item in lanes or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        budgets = item.get("daily_budgets") if isinstance(item.get("daily_budgets"), dict) else {}
        result.append(
            {
                "id": str(item["id"]),
                "config": str(item.get("config") or ""),
                "enabled": bool(item.get("enabled", True)),
                "daily_budgets": {
                    "detail": int(budgets.get("detail", 0) or 0),
                    "total": int(budgets.get("total", 0) or 0),
                },
            }
        )
    return result


def save_cookie_pool_lanes(
    lane_updates: list[dict[str, Any]],
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Update only enabled and daily_budgets (total/detail) for existing lanes."""
    pool_path = _resolve_cookie_pool_path(db_path)
    if pool_path is None or not pool_path.exists():
        return []
    if not isinstance(lane_updates, list):
        raise ValueError("lanes 必须是数组")
    by_id: dict[str, dict[str, Any]] = {}
    for item in lane_updates:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        lid = str(item["id"]).strip()
        enabled = bool(item.get("enabled", True))
        budgets = item.get("daily_budgets") if isinstance(item.get("daily_budgets"), dict) else {}
        detail = _parse_int(budgets.get("detail", 600), f"lane {lid} detail 上限", 0, 1000)
        total = _parse_int(budgets.get("total", detail), f"lane {lid} total 上限", 0, 1000)
        if detail > total and total > 0:
            raise ValueError(f"lane {lid} 的 detail 上限不能大于 total 上限")
        by_id[lid] = {"enabled": enabled, "detail": detail, "total": total}

    lock_path = pool_path.with_name(pool_path.name + ".lock")
    with exclusive_control_lock(lock_path):
        doc = json.loads(pool_path.read_text(encoding="utf-8"))
        lanes = doc.get("lanes") if isinstance(doc, dict) else []
        for item in lanes or []:
            lid = str(item.get("id") or "")
            if lid in by_id:
                upd = by_id[lid]
                item["enabled"] = upd["enabled"]
                budgets = item.setdefault("daily_budgets", {})
                budgets["detail"] = upd["detail"]
                budgets["total"] = upd["total"]
        tmp = pool_path.with_name(f"{pool_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(pool_path)
    return read_cookie_pool_for_admin(db_path)


def get_admin_crawler_config_snapshot(db_path: str | Path | None = None) -> dict[str, Any]:
    s = _sched()
    apply_runtime_config_overrides(db_path=db_path)
    defaults = _ensure_base_defaults()
    overrides = load_runtime_overrides(db_path)
    effective = {k: getattr(s, k) for k in RUNTIME_FIELDS}
    quota = s.load_quota()
    pause_doc = s.load_pause()
    pause_lanes = pause_doc.get("lanes") if isinstance(pause_doc.get("lanes"), dict) else {}
    lanes = read_cookie_pool_for_admin(db_path)
    quota_lanes = quota.get("cookie_lanes") if isinstance(quota.get("cookie_lanes"), dict) else {}
    for lane in lanes:
        lid = lane["id"]
        q = quota_lanes.get(lid) if isinstance(quota_lanes.get(lid), dict) else {}
        p = pause_lanes.get(lid) if isinstance(pause_lanes.get(lid), dict) else {}
        lane["usage"] = {
            "detail_calls": int(q.get("detail_calls", 0) or 0),
            "new_list_calls": int(q.get("new_list_calls", 0) or 0),
            "active_list_calls": int(q.get("active_list_calls", 0) or 0),
            "total_calls": int(q.get("detail_calls", 0) or 0)
            + int(q.get("new_list_calls", 0) or 0)
            + int(q.get("active_list_calls", 0) or 0),
        }
        lane["pause"] = {
            "active": float(p.get("until", 0) or 0) > s.now_wall(),
            "reason": str(p.get("reason") or ""),
            "until_text": str(p.get("until_text") or ""),
        }
    return {
        "date": str(quota.get("date") or s.quota_date()),
        "scheduler": effective,
        "defaults": dict(defaults),
        "overrides": overrides,
        "lanes": lanes,
    }
