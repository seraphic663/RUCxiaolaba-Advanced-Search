"""Authenticated administrator routes for live crawler & scheduler configuration."""

from __future__ import annotations

import json

from app.http.routes import admin
from jobs import scheduler
from jobs.scheduler_runtime_config import (
    get_admin_crawler_config_snapshot,
    reset_runtime_overrides,
    save_cookie_pool_lanes,
    save_runtime_overrides,
)


def page(handler):
    admin.tool_page(handler, "admin_config.html")


def _error(handler, code: int, error: str, message: str):
    handler.serve_json(
        {
            "ok": False,
            "error": error,
            "message": message,
            "csrf_token": handler.context.auth.create_csrf_token(),
        },
        code=code,
        no_store=True,
    )


def get_config(handler):
    if not handler.is_admin():
        _error(handler, 401, "admin_required", "管理员登录已失效，请重新登录")
        return
    try:
        snapshot = get_admin_crawler_config_snapshot(db_path=handler.context.posts_db)
    except Exception as exc:
        _error(handler, 500, "config_read_failed", f"读取配置失败：{exc}")
        return
    handler.serve_json(
        {
            "ok": True,
            "config": snapshot,
            "csrf_token": handler.context.auth.create_csrf_token(),
        },
        no_store=True,
    )


def save_config(handler):
    if not handler.is_admin():
        _error(handler, 401, "admin_required", "管理员登录已失效，请重新登录")
        return
    token = handler.headers.get("X-CSRF-Token", "")
    if not handler.context.auth.verify_csrf_token(token):
        _error(handler, 403, "csrf_invalid", "操作令牌已过期，请刷新页面后重试")
        return
    try:
        payload = json.loads(handler.read_body().decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _error(handler, 400, "invalid_json", "请求内容不是有效 JSON")
        return
    if not isinstance(payload, dict):
        _error(handler, 400, "invalid_json", "请求内容必须是 JSON 对象")
        return

    action = str(payload.get("action") or "save").strip().lower()
    db_path = handler.context.posts_db
    try:
        if action == "reset":
            reset_runtime_overrides(db_path=db_path)
            message = "已恢复调度器默认配置（将在下一轮调度自动生效）"
        elif action == "clear_pause":
            lane_id = str(payload.get("lane_id") or "").strip()
            if not lane_id:
                raise ValueError("缺少 lane_id")
            scheduler.clear_pause("admin_manual_clear", lane_id=lane_id)
            message = f"已清除 lane={lane_id} 的暂停状态"
        else:
            if isinstance(payload.get("scheduler"), dict):
                save_runtime_overrides(payload["scheduler"], db_path=db_path)
            if isinstance(payload.get("lanes"), list):
                save_cookie_pool_lanes(payload["lanes"], db_path=db_path)
            message = "配置已保存，调度器将在下一拍自动热加载生效"
        snapshot = get_admin_crawler_config_snapshot(db_path=db_path)
    except ValueError as exc:
        _error(handler, 400, "validation_error", str(exc))
        return
    except Exception as exc:
        _error(handler, 500, "config_save_failed", f"保存配置失败：{exc}")
        return

    handler.serve_json(
        {
            "ok": True,
            "message": message,
            "config": snapshot,
            "csrf_token": handler.context.auth.create_csrf_token(),
        },
        no_store=True,
    )
