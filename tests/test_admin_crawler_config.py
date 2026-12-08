"""Tests for live runtime scheduler config, cookie pool editing, and admin config APIs."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.http.routes import admin_config
from jobs import scheduler
from jobs import scheduler_runtime_config as rtc


class _FakeAuth:
    def create_csrf_token(self) -> str:
        return "valid-csrf"

    def verify_csrf_token(self, token: str) -> bool:
        return token == "valid-csrf"


class _FakeHandler:
    def __init__(self, *, is_admin: bool, posts_db: str, body: dict | None = None, csrf: str = ""):
        self._is_admin = is_admin
        self._body = json.dumps(body or {}).encode("utf-8")
        self.headers = {"X-CSRF-Token": csrf}
        self.context = SimpleNamespace(posts_db=posts_db, auth=_FakeAuth())
        self.response_code = None
        self.response_json = None

    def is_admin(self) -> bool:
        return self._is_admin

    def read_body(self) -> bytes:
        return self._body

    def serve_json(self, data, code: int = 200, **_kwargs):
        self.response_code = code
        self.response_json = data


@pytest.fixture
def isolated_runtime(tmp_path, monkeypatch):
    db_path = tmp_path / "posts.db"
    db_path.write_text("", encoding="utf-8")
    pool_path = tmp_path / "cookie_pool.json"
    pool_path.write_text(
        json.dumps(
            {
                "lanes": [
                    {
                        "id": "new",
                        "config": "cookies/cookie_02.txt",
                        "enabled": True,
                        "task_types": ["list_new", "list_active", "id_followup"],
                        "daily_budgets": {"detail": 600, "total": 600},
                    },
                    {
                        "id": "old",
                        "config": "cookies/cookie_01.txt",
                        "enabled": True,
                        "task_types": ["list_new", "list_active", "id_followup"],
                        "daily_budgets": {"detail": 600, "total": 600},
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    cookie_file = tmp_path / "cookies" / "cookie_01.txt"
    cookie_file.parent.mkdir(parents=True, exist_ok=True)
    cookie_file.write_text("ys7_ysxy_session=SECRET_COOKIE_SHOULD_NEVER_LEAK\n", encoding="utf-8")

    monkeypatch.setattr(scheduler, "DB_PATH", str(db_path))
    monkeypatch.setattr(scheduler, "COOKIE_POOL_PATH", str(pool_path))
    monkeypatch.setattr(scheduler, "QUOTA_PATH", tmp_path / ".crawler_quota.json")
    monkeypatch.setattr(scheduler, "QUOTA_HISTORY_PATH", tmp_path / ".crawler_quota_history.jsonl")
    monkeypatch.setattr(scheduler, "PAUSE_PATH", tmp_path / ".crawler_pause.json")
    monkeypatch.delenv("CRAWLER_RUNTIME_CONFIG_FILE", raising=False)
    monkeypatch.setattr(rtc, "_LAST_STAT", None)
    yield db_path, pool_path
    rtc.reset_runtime_overrides(db_path=db_path)


def test_runtime_overrides_validate_hot_reload_and_reset(isolated_runtime):
    db_path, _ = isolated_runtime
    intervals = {"discover_new": 3600.0, "discover_active": 10800.0}

    with pytest.raises(ValueError, match="上午窗口目标"):
        rtc.save_runtime_overrides({"DETAIL_MORNING_TARGET": 999}, db_path=db_path)
    with pytest.raises(ValueError, match="最大请求间隔"):
        rtc.save_runtime_overrides({"TRICKLE_MIN_DELAY": 15, "TRICKLE_MAX_DELAY": 10}, db_path=db_path)

    saved = rtc.save_runtime_overrides(
        {
            "DETAIL_EVENING_START": "18:00",
            "DETAIL_MORNING_TARGET": 450,
            "NEW_DISCOVER_INTERVAL": 1800,
            "DISCOVER_LATEST_REGULAR_PAGES": 8,
            "ACTIVE_DISCOVER_INTERVAL": 7200,
            "DISCOVER_ACTIVE_REGULAR_PAGES": 12,
        },
        db_path=db_path,
    )
    assert saved["DETAIL_EVENING_START"] == "18:00"
    assert scheduler.DETAIL_EVENING_START == "18:00"
    assert scheduler.DETAIL_MORNING_TARGET == 450

    rtc.apply_runtime_config_overrides(intervals, force=True, db_path=db_path)
    assert intervals["discover_new"] == 1800.0
    assert intervals["discover_active"] == 7200.0

    rtc.reset_runtime_overrides(db_path=db_path)
    assert scheduler.DETAIL_EVENING_START == rtc._BASE_DEFAULTS["DETAIL_EVENING_START"]


def test_admin_config_routes_auth_save_and_no_cookie_leak(isolated_runtime):
    db_path, pool_path = isolated_runtime

    # Unauthenticated GET -> 401
    h_unauth = _FakeHandler(is_admin=False, posts_db=str(db_path))
    admin_config.get_config(h_unauth)
    assert h_unauth.response_code == 401

    # Authenticated GET -> 200 and never leaks cookie secret
    h_get = _FakeHandler(is_admin=True, posts_db=str(db_path))
    admin_config.get_config(h_get)
    assert h_get.response_code == 200
    assert h_get.response_json["ok"] is True
    assert "SECRET_COOKIE_SHOULD_NEVER_LEAK" not in json.dumps(h_get.response_json)

    # POST without CSRF -> 403
    h_nocsrf = _FakeHandler(is_admin=True, posts_db=str(db_path), body={"action": "save"})
    admin_config.save_config(h_nocsrf)
    assert h_nocsrf.response_code == 403

    # Valid POST updates both scheduler runtime config and cookie_pool.json
    h_save = _FakeHandler(
        is_admin=True,
        posts_db=str(db_path),
        csrf="valid-csrf",
        body={
            "action": "save",
            "scheduler": {"DETAIL_WINDOW_BATCH_LIMIT": 20, "DISCOVER_LATEST_REGULAR_PAGES": 5},
            "lanes": [
                {"id": "new", "enabled": True, "daily_budgets": {"total": 550, "detail": 550}},
                {"id": "old", "enabled": False, "daily_budgets": {"total": 500, "detail": 500}},
            ],
        },
    )
    admin_config.save_config(h_save)
    assert h_save.response_code == 200
    assert h_save.response_json["ok"] is True
    assert scheduler.DETAIL_WINDOW_BATCH_LIMIT == 20
    persisted = json.loads(pool_path.read_text(encoding="utf-8"))
    by_id = {item["id"]: item for item in persisted["lanes"]}
    assert by_id["new"]["daily_budgets"]["total"] == 550
    assert by_id["old"]["enabled"] is False


def test_evening_lane_cap_is_per_lane_and_pool_change_triggers_reload(isolated_runtime):
    from datetime import datetime, timedelta, timezone

    db_path, _ = isolated_runtime
    rtc.apply_runtime_config_overrides(force=True, db_path=db_path)
    assert rtc.apply_runtime_config_overrides(db_path=db_path) is False

    # Raise only 'new' to 640 while DETAIL_DAILY_TARGET remains 600
    rtc.save_cookie_pool_lanes(
        [{"id": "new", "enabled": True, "daily_budgets": {"total": 640, "detail": 640}}],
        db_path=db_path,
    )
    assert rtc.apply_runtime_config_overrides(db_path=db_path) is True

    evening = datetime(2026, 12, 8, 22, 0, tzinfo=timezone(timedelta(hours=8)))
    quota = {
        "cookie_lanes": {
            "new": {"detail_calls": 600, "new_list_calls": 0, "active_list_calls": 0},
            "old": {"detail_calls": 600, "new_list_calls": 0, "active_list_calls": 0},
        }
    }
    assert scheduler.detail_window_remaining(quota, "new", evening) == 40
    assert scheduler.detail_window_remaining(quota, "old", evening) == 0
