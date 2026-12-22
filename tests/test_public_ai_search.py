"""Tests for public (non-admin) RAG access policy and 24h quota tracking."""

from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace

from app.domain.ai_search import AiSearchError
from app.http.routes import public_ai_search
from app.services.public_access_policy import DEFAULT_PUBLIC_ACCESS, PublicAccessPolicy
from app.services.public_ai_quota import PublicAiQuotaStore


def test_quota_cookie_signing_and_tamper_rejection(tmp_path):
    store = PublicAiQuotaStore(tmp_path / "quota.db")
    vid1, cookie1 = store.resolve_visitor_id(None)
    assert cookie1 and "." in cookie1
    vid2, cookie2 = store.resolve_visitor_id(cookie1)
    assert vid2 == vid1 and cookie2 is None
    # Tampered signature issues a fresh visitor id
    tampered = cookie1[:-1] + ("0" if cookie1[-1] != "0" else "1")
    vid3, cookie3 = store.resolve_visitor_id(tampered)
    assert vid3 != vid1 and cookie3 is not None


def test_quota_device_ip_global_limits_and_expiry(tmp_path):
    clock = [1_000_000.0]
    store = PublicAiQuotaStore(
        tmp_path / "quota.db",
        device_limit=5,
        ip_limit=7,
        global_limit=8,
        window_seconds=86400,
        now_fn=lambda: clock[0],
    )
    for _ in range(5):
        st = store.status("v1", "10.0.0.1")
        assert st["allowed"] is True
        store.consume("v1", "10.0.0.1")
    blocked = store.status("v1", "10.0.0.1")
    assert blocked["allowed"] is False
    assert blocked["remaining"] == 0
    assert blocked["limit_reason"] == "device"

    # Fresh cookie from same IP shares IP cap (5 already used, 2 left)
    store.consume("v2", "10.0.0.1")
    store.consume("v3", "10.0.0.1")
    ip_blocked = store.status("v4", "10.0.0.1")
    assert ip_blocked["allowed"] is False
    assert ip_blocked["limit_reason"] == "ip"

    # Different IP hits global cap after 1 more query (7 -> 8)
    store.consume("v5", "10.0.0.2")
    global_blocked = store.status("v6", "10.0.0.3")
    assert global_blocked["allowed"] is False
    assert global_blocked["limit_reason"] == "global"

    # Advance past 24h window -> quota fully restored
    clock[0] += 86401
    reset = store.status("v1", "10.0.0.1")
    assert reset["allowed"] is True
    assert reset["remaining"] == 5


def test_public_access_policy_includes_ai_search(tmp_path):
    assert DEFAULT_PUBLIC_ACCESS["ai_search"] is True
    policy = PublicAccessPolicy(tmp_path / "policy.json")
    assert policy.load()["ai_search"] is True
    saved = policy.save({"ai_search": False})
    assert saved["ai_search"] is False
    assert policy.load()["ai_search"] is False


class _FakeHandler:
    def __init__(self, context, *, payload=None, admin=False, cookie=None, ip="1.2.3.4"):
        self.context = context
        self._payload = payload or {}
        self._admin = admin
        self._cookie = cookie
        self._ip = ip
        self.status = None
        self.headers_out = []
        self.wfile = BytesIO()
        raw = json.dumps(self._payload).encode("utf-8")
        self.headers = {"Content-Length": str(len(raw))}
        self._raw = raw

    def is_admin(self):
        return self._admin

    def get_cookie(self, name):
        return self._cookie if name == "xlb_visitor_id" else None

    def client_ip(self):
        return self._ip

    def read_body(self, max_bytes=None):
        return self._raw

    def send_response(self, code):
        self.status = code

    def send_header(self, k, v):
        self.headers_out.append((k, v))

    def set_cookie(self, name, value, max_age=0):
        self.headers_out.append(("Set-Cookie", f"{name}={value}"))

    def end_headers(self):
        pass

    def json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _make_context(tmp_path, ai_fn):
    return SimpleNamespace(
        public_access=PublicAccessPolicy(tmp_path / "policy.json"),
        public_ai_quota=PublicAiQuotaStore(tmp_path / "quota.db"),
        ai_search=SimpleNamespace(run=ai_fn),
    )


def test_public_rag_route_deducts_on_success_not_on_error(tmp_path):
    calls = []

    def fake_run(payload):
        calls.append(payload)
        if payload["query"] == "boom":
            raise AiSearchError("ai_failed", "上游超时", 502)
        return {"answer": "ok", "sources": [], "stats": {"elapsed_ms": 1000}}

    ctx = _make_context(tmp_path, fake_run)

    # Error does NOT deduct quota
    h_err = _FakeHandler(ctx, payload={"query": "boom", "top_k": 10})
    public_ai_search.search(h_err)
    assert h_err.status == 502
    assert h_err.json()["quota"]["remaining"] == 5
    # Verify non-admin top_k clamped to 6 and mode forced to answer
    assert calls[-1]["top_k"] == 6
    assert calls[-1]["mode"] == "answer"

    # Extract visitor cookie and succeed once -> 4 left
    cookie = next(v.split("=", 1)[1] for k, v in h_err.headers_out if k == "Set-Cookie")
    h_ok = _FakeHandler(ctx, payload={"query": "游泳馆"}, cookie=cookie)
    public_ai_search.search(h_ok)
    assert h_ok.status == 200
    assert h_ok.json()["quota"]["remaining"] == 4

    # Disabled policy blocks non-admin with 403
    ctx.public_access.save({"ai_search": False})
    h_off = _FakeHandler(ctx, payload={"query": "游泳馆"}, cookie=cookie)
    public_ai_search.search(h_off)
    assert h_off.status == 403

    # Admin bypasses both disabled switch and quota
    h_adm = _FakeHandler(ctx, payload={"query": "游泳馆"}, admin=True)
    public_ai_search.search(h_adm)
    assert h_adm.status == 200
    assert h_adm.json()["quota"]["unlimited"] is True
