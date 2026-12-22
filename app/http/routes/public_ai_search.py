"""Public AI search (RAG) page and quota-limited API routes."""

from __future__ import annotations

import json

from app.domain.ai_search import AiSearchError
from app.services.public_ai_quota import VISITOR_COOKIE_MAX_AGE, VISITOR_COOKIE_NAME


def _public_quota_view(raw: dict) -> dict:
    """Expose only visitor-safe quota fields (never leak other users' IP usage)."""
    return {
        "unlimited": False,
        "used": raw["used"],
        "limit": raw["limit"],
        "remaining": raw["remaining"],
        "window_hours": raw["window_hours"],
        "reset_in_seconds": raw["reset_in_seconds"],
        "limit_reason": raw["limit_reason"],
    }


def _unlimited_quota_view() -> dict:
    return {
        "unlimited": True,
        "used": 0,
        "limit": None,
        "remaining": None,
        "window_hours": 24,
        "reset_in_seconds": 0,
        "limit_reason": None,
    }


def _format_reset_hint(seconds: int) -> str:
    if seconds <= 60:
        return "不到 1 分钟"
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0 and minutes > 0:
        return f"约 {hours} 小时 {minutes} 分钟"
    if hours > 0:
        return f"约 {hours} 小时"
    return f"约 {minutes} 分钟"


def _send_json(handler, payload: dict, status: int = 200, *, new_cookie: str | None = None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    if new_cookie:
        handler.set_cookie(VISITOR_COOKIE_NAME, new_cookie, max_age=VISITOR_COOKIE_MAX_AGE)
    handler.end_headers()
    handler.wfile.write(body)


def page(handler):
    is_admin = handler.is_admin()
    policy = handler.context.public_access.load()
    if is_admin:
        policy = {key: True for key in policy}
    visitor_id, new_cookie = handler.context.public_ai_quota.resolve_visitor_id(
        handler.get_cookie(VISITOR_COOKIE_NAME)
    )
    html = handler.context.templates.render(
        "public_ai_search.html",
        IS_ADMIN_JSON="true" if is_admin else "false",
        AI_ENABLED_JSON="true" if (is_admin or policy.get("ai_search", True)) else "false",
        COMMENTS_SEARCH_JSON="true" if (is_admin or policy.get("comments_search", True)) else "false",
    )
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    if new_cookie and not is_admin:
        handler.set_cookie(VISITOR_COOKIE_NAME, new_cookie, max_age=VISITOR_COOKIE_MAX_AGE)
    handler.end_headers()
    handler.wfile.write(html.encode("utf-8"))


def quota(handler):
    is_admin = handler.is_admin()
    policy = handler.context.public_access.load()
    service = handler.context.ai_search
    configured = False
    model = ""
    if service is not None:
        try:
            settings = service.config.load()
            configured = bool(settings.api_key and settings.base_url and settings.model)
            model = settings.model if is_admin else ""
        except AiSearchError:
            configured = False
    if is_admin:
        _send_json(
            handler,
            {
                "ok": True,
                "enabled": True,
                "is_admin": True,
                "configured": configured,
                "model": model,
                "quota": _unlimited_quota_view(),
            },
        )
        return
    visitor_id, new_cookie = handler.context.public_ai_quota.resolve_visitor_id(
        handler.get_cookie(VISITOR_COOKIE_NAME)
    )
    raw = handler.context.public_ai_quota.status(visitor_id, handler.client_ip())
    _send_json(
        handler,
        {
            "ok": True,
            "enabled": bool(policy.get("ai_search", True)),
            "is_admin": False,
            "configured": configured,
            "quota": _public_quota_view(raw),
        },
        new_cookie=new_cookie,
    )


def _read_body(handler) -> dict:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if length < 0 or length > 8192:
            raise ValueError("size")
        payload = json.loads(handler.read_body(max_bytes=8192).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("object required")
        return payload
    except (ValueError, UnicodeDecodeError) as exc:
        raise AiSearchError("invalid_json", "请求须为不超过 8 KiB 的 JSON 对象") from exc


def search(handler):
    is_admin = handler.is_admin()
    policy = handler.context.public_access.load()
    service = handler.context.ai_search
    if service is None:
        _send_json(handler, {"ok": False, "error": "ai_unavailable", "message": "AI 问答服务暂不可用"}, 503)
        return
    visitor_id, new_cookie = handler.context.public_ai_quota.resolve_visitor_id(
        handler.get_cookie(VISITOR_COOKIE_NAME)
    )
    ip = handler.client_ip()

    if not is_admin and not policy.get("ai_search", True):
        _send_json(
            handler,
            {"ok": False, "error": "ai_disabled", "message": "普通访客 AI 问答功能已暂停开放"},
            403,
            new_cookie=new_cookie,
        )
        return

    if not is_admin:
        raw_quota = handler.context.public_ai_quota.status(visitor_id, ip)
        if not raw_quota["allowed"]:
            reason = raw_quota["limit_reason"]
            wait_hint = _format_reset_hint(raw_quota["reset_in_seconds"])
            if reason == "global":
                msg = f"今日全站 AI 问答额度已用尽，请于{wait_hint}后再试，或直接返回主页使用免费检索。"
            elif reason == "ip":
                msg = f"当前网络 24 小时 AI 问答额度已用尽，请于{wait_hint}后再试。"
            else:
                msg = f"本设备 24 小时 {raw_quota['limit']} 条额度已用尽，请于{wait_hint}后再试。"
            _send_json(
                handler,
                {
                    "ok": False,
                    "error": "quota_exceeded",
                    "message": msg,
                    "quota": _public_quota_view(raw_quota),
                },
                429,
                new_cookie=new_cookie,
            )
            return

    try:
        payload = _read_body(handler)
        raw_top_k = payload.get("top_k", 6)
        if isinstance(raw_top_k, bool) or not isinstance(raw_top_k, int):
            raw_top_k = 6
        scope = str(payload.get("scope") or "all")
        if not is_admin:
            if not policy.get("comments_search", True):
                scope = "content"
            elif scope not in ("all", "content"):
                scope = "all"
            safe_payload = {
                "query": payload.get("query", ""),
                "scope": scope,
                "mode": "answer",
                "top_k": max(1, min(raw_top_k, 6)),
                "date_from": payload.get("date_from", "") or "",
                "date_to": payload.get("date_to", "") or "",
            }
        else:
            safe_payload = {
                "query": payload.get("query", ""),
                "scope": scope if scope in ("all", "content") else "all",
                "mode": payload.get("mode", "answer") if payload.get("mode") in ("answer", "retrieve") else "answer",
                "top_k": max(1, min(raw_top_k, 10)),
                "date_from": payload.get("date_from", "") or "",
                "date_to": payload.get("date_to", "") or "",
            }
        result = service.run(safe_payload)
    except AiSearchError as exc:
        # Errors / timeouts do NOT consume visitor quota
        q_view = _unlimited_quota_view() if is_admin else _public_quota_view(
            handler.context.public_ai_quota.status(visitor_id, ip)
        )
        _send_json(
            handler,
            {"ok": False, "error": exc.code, "message": str(exc), "quota": q_view},
            exc.status,
            new_cookie=None if is_admin else new_cookie,
        )
        return

    if is_admin:
        q_view = _unlimited_quota_view()
    else:
        updated = handler.context.public_ai_quota.consume(visitor_id, ip)
        q_view = _public_quota_view(updated)

    _send_json(
        handler,
        {"ok": True, **result, "quota": q_view},
        new_cookie=None if is_admin else new_cookie,
    )
