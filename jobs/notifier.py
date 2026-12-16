#!/usr/bin/env python3
"""Proactive WeChat alerting (PushPlus / ServerChan) for crawler health.

Designed to be zero-risk for the scheduler:
- No-op when neither ``PUSHPLUS_TOKEN`` nor ``SERVERCHAN_SENDKEY`` is configured.
- Persists cooldown & active-alert state next to ``posts.db`` so restarts never
  cause notification storms.
- Every network/IO call is bounded by a short timeout and never raises into the
  caller.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import requests

CHINA_TZ = timezone(timedelta(hours=8))
DEFAULT_COOLDOWN_SECONDS = 6 * 60 * 60
DEFAULT_SILENT_HOURS = 6.0
PUSHPLUS_URL = "https://www.pushplus.plus/send"


def _now_ts() -> float:
    return time.time()


def _now_bj_str(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(_now_ts() if ts is None else ts, CHINA_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S +08:00")


def _state_path(db_path: str | Path) -> Path:
    explicit = os.environ.get("CRAWLER_ALERT_STATE_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path(db_path).with_name(".crawler_alert_state.json")


def _cooldown_seconds() -> int:
    raw = os.environ.get("ALERT_COOLDOWN_SECONDS", "").strip()
    if raw:
        try:
            return max(60, int(raw))
        except ValueError:
            pass
    return DEFAULT_COOLDOWN_SECONDS


def _silent_hours() -> float:
    raw = os.environ.get("ALERT_SILENT_HOURS", "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_SILENT_HOURS


def is_configured() -> bool:
    return bool(
        os.environ.get("PUSHPLUS_TOKEN", "").strip()
        or os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    )


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return {}


def _save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception as exc:
        print(f"[notifier] failed to save state: {exc}", file=sys.stderr, flush=True)


def send_message(
    title: str,
    content: str,
    *,
    post_fn: Callable = requests.post,
    timeout: float = 10.0,
) -> bool:
    """Send a markdown notification via PushPlus (primary) or ServerChan."""
    pushplus_token = os.environ.get("PUSHPLUS_TOKEN", "").strip()
    if pushplus_token:
        try:
            resp = post_fn(
                PUSHPLUS_URL,
                json={
                    "token": pushplus_token,
                    "title": title,
                    "content": content,
                    "template": "markdown",
                },
                timeout=timeout,
            )
            payload = resp.json() if hasattr(resp, "json") else {}
            ok = int(getattr(resp, "status_code", 0)) == 200 and int(payload.get("code", 200)) == 200
            if not ok:
                print(
                    f"[notifier] pushplus failed status={getattr(resp, 'status_code', '?')} "
                    f"code={payload.get('code')} msg={payload.get('msg')}",
                    file=sys.stderr,
                    flush=True,
                )
            return ok
        except Exception as exc:
            print(f"[notifier] pushplus error: {exc}", file=sys.stderr, flush=True)
            return False

    sc_key = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
    if sc_key:
        try:
            resp = post_fn(
                f"https://sctapi.ftqq.com/{sc_key}.send",
                data={"title": title, "desp": content},
                timeout=timeout,
            )
            return int(getattr(resp, "status_code", 0)) == 200
        except Exception as exc:
            print(f"[notifier] serverchan error: {exc}", file=sys.stderr, flush=True)
            return False

    return False


def _send_with_cooldown(
    *,
    db_path: str | Path,
    alert_key: str,
    title: str,
    content: str,
    cooldown: int | None = None,
    now_ts: float | None = None,
    post_fn: Callable = requests.post,
) -> bool:
    if not is_configured():
        return False
    now = _now_ts() if now_ts is None else now_ts
    cd = _cooldown_seconds() if cooldown is None else cooldown
    path = _state_path(db_path)
    state = _load_state(path)
    last_sent = state.setdefault("last_sent", {})
    prev = float(last_sent.get(alert_key, 0.0) or 0.0)
    if now - prev < cd:
        return False

    ok = send_message(title, content, post_fn=post_fn)
    if ok:
        last_sent[alert_key] = now
        active = state.setdefault("active_alerts", {})
        active[alert_key] = {"title": title, "sent_at": _now_bj_str(now)}
        _save_state(path, state)
        print(f"[notifier] sent alert key={alert_key}", flush=True)
    return ok


def notify_cookie_expired(
    *,
    db_path: str | Path,
    job: str,
    lane_id: str = "",
    all_lanes_paused: bool = False,
    detail: str = "",
    now_ts: float | None = None,
    post_fn: Callable = requests.post,
) -> bool:
    """Alert immediately when a cookie lane expires (or all lanes are down)."""
    try:
        lane_label = lane_id or "default"
        if all_lanes_paused:
            alert_key = "cookie_expired:all"
            title = "【P0 全线停摆】小喇叭爬虫 Cookie 全部失效"
            urgency = (
                "**全部启用中的 Cookie 均已失效，爬虫已停止入库！**\n\n"
                "- 上游 `list1` 最多仅保留约 **39 小时（100 页）** 新帖，请尽快更新 Cookie 避免断档。\n"
            )
        else:
            alert_key = f"cookie_expired:{lane_label}"
            title = f"【告警】小喇叭爬虫 Cookie 失效（{lane_label}）"
            urgency = f"Lane `{lane_label}` 返回 `cookie_expired`，已自动暂停该路。\n\n"

        content = (
            f"### {title}\n\n"
            f"{urgency}"
            f"- **时间**：{_now_bj_str(now_ts)}\n"
            f"- **任务**：`{job}`\n"
            f"- **Lane**：`{lane_label}`\n"
            f"- **详情**：`{(detail or 'cookie_expired').strip()[:180]}`\n"
        )
        return _send_with_cooldown(
            db_path=db_path,
            alert_key=alert_key,
            title=title,
            content=content,
            now_ts=now_ts,
            post_fn=post_fn,
        )
    except Exception as exc:
        print(f"[notifier] notify_cookie_expired error: {exc}", file=sys.stderr, flush=True)
        return False


def check_silent_outage(
    *,
    db_path: str | Path,
    silent_hours: float | None = None,
    now_ts: float | None = None,
    post_fn: Callable = requests.post,
) -> bool:
    """Alert if no successful discover-latest run has occurred for too long."""
    try:
        if not is_configured():
            return False
        db = Path(db_path)
        if not db.exists():
            return False
        now = _now_ts() if now_ts is None else now_ts
        threshold_hours = _silent_hours() if silent_hours is None else silent_hours
        conn = sqlite3.connect(str(db), timeout=5.0)
        try:
            row = conn.execute(
                "SELECT finished_at FROM crawler_run_history "
                "WHERE command = 'discover-latest' AND errors = 0 AND source_calls > 0 "
                "ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return False
        last_dt = datetime.fromisoformat(str(row[0]))
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=CHINA_TZ)
        gap_hours = (now - last_dt.timestamp()) / 3600.0
        if gap_hours < threshold_hours:
            return False

        title = f"【P0 断流告警】小喇叭爬虫已 {gap_hours:.1f} 小时无新帖成功入库"
        content = (
            f"### {title}\n\n"
            f"- **当前时间**：{_now_bj_str(now)}\n"
            f"- **上次成功 `discover-latest`**：`{row[0]}`\n"
            f"- **已静默时长**：约 **{gap_hours:.1f} 小时**（阈值 {threshold_hours:.1f} 小时）\n"
            f"- **提示**：上游 `list1` 最多仅保留约 39 小时（100 页），请及时检查 Railway 日志或更新 Cookie。\n"
        )
        return _send_with_cooldown(
            db_path=db_path,
            alert_key="silent_outage",
            title=title,
            content=content,
            now_ts=now,
            post_fn=post_fn,
        )
    except Exception as exc:
        print(f"[notifier] check_silent_outage error: {exc}", file=sys.stderr, flush=True)
        return False


def notify_recovered_if_needed(
    *,
    db_path: str | Path,
    job: str,
    lane_id: str = "",
    now_ts: float | None = None,
    post_fn: Callable = requests.post,
) -> bool:
    """Send a one-time recovery notice when a previously alerted issue clears."""
    try:
        if not is_configured():
            return False
        path = _state_path(db_path)
        state = _load_state(path)
        active = state.get("active_alerts")
        if not isinstance(active, dict) or not active:
            return False

        cleared_keys: list[str] = []
        lane_key = f"cookie_expired:{lane_id or 'default'}"
        for key in (lane_key, "cookie_expired:all"):
            if key in active:
                cleared_keys.append(key)
        if job == "discover_new" and "silent_outage" in active:
            cleared_keys.append("silent_outage")

        if not cleared_keys:
            return False

        title = "✅ 小喇叭爬虫已恢复正常"
        content = (
            f"### {title}\n\n"
            f"- **恢复时间**：{_now_bj_str(now_ts)}\n"
            f"- **成功任务**：`{job}`\n"
            f"- **Lane**：`{lane_id or 'default'}`\n"
            f"- **已解除告警**：`{', '.join(cleared_keys)}`\n"
        )
        ok = send_message(title, content, post_fn=post_fn)
        if ok:
            for key in cleared_keys:
                active.pop(key, None)
                state.get("last_sent", {}).pop(key, None)
            _save_state(path, state)
            print(f"[notifier] sent recovery notice cleared={cleared_keys}", flush=True)
        return ok
    except Exception as exc:
        print(f"[notifier] notify_recovered error: {exc}", file=sys.stderr, flush=True)
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Test crawler WeChat notifications.")
    parser.add_argument("--test", action="store_true", help="Send a test alert now.")
    args = parser.parse_args(argv)
    if args.test:
        if not is_configured():
            print("PUSHPLUS_TOKEN / SERVERCHAN_SENDKEY is not configured.", file=sys.stderr)
            return 1
        ok = send_message(
            "🔔 RUC小喇叭爬虫告警通道测试成功",
            (
                "### 告警通道连通测试\n\n"
                f"- **时间**：{_now_bj_str()}\n"
                "- **状态**：Railway 线上服务已成功接通微信推送。\n"
                "- 后续发生 `cookie_expired` 或超过 6 小时无新帖入库时，将自动推送提醒。\n"
            ),
        )
        print("test_sent=" + str(ok))
        return 0 if ok else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
