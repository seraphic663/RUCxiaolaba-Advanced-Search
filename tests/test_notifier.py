import sqlite3
from datetime import datetime, timedelta, timezone

from jobs.notifier import (
    check_silent_outage,
    notify_cookie_expired,
    notify_recovered_if_needed,
)

CHINA_TZ = timezone(timedelta(hours=8))


class _FakeResp:
    def __init__(self, status_code=200, code=200):
        self.status_code = status_code
        self._code = code

    def json(self):
        return {"code": self._code, "msg": "ok"}


def test_cookie_expired_alert_dedups_and_recovers(monkeypatch, tmp_path):
    monkeypatch.setenv("PUSHPLUS_TOKEN", "test-token-123")
    monkeypatch.setenv("ALERT_COOLDOWN_SECONDS", "3600")
    db_path = tmp_path / "posts.db"
    sent = []

    def fake_post(url, *, json=None, timeout=10.0, **kwargs):
        sent.append((url, json))
        return _FakeResp()

    t0 = 1_800_000_000.0
    assert notify_cookie_expired(
        db_path=db_path,
        job="discover_new",
        lane_id="old",
        all_lanes_paused=False,
        now_ts=t0,
        post_fn=fake_post,
    ) is True
    assert len(sent) == 1
    assert "old" in sent[0][1]["title"]

    # Within cooldown -> suppressed
    assert notify_cookie_expired(
        db_path=db_path,
        job="discover_new",
        lane_id="old",
        all_lanes_paused=False,
        now_ts=t0 + 600,
        post_fn=fake_post,
    ) is False
    assert len(sent) == 1

    # Recovery sends once and clears active alert
    assert notify_recovered_if_needed(
        db_path=db_path,
        job="discover_new",
        lane_id="old",
        now_ts=t0 + 700,
        post_fn=fake_post,
    ) is True
    assert len(sent) == 2
    assert "已恢复" in sent[1][1]["title"]

    # Second recovery call is a no-op
    assert notify_recovered_if_needed(
        db_path=db_path,
        job="discover_new",
        lane_id="old",
        now_ts=t0 + 800,
        post_fn=fake_post,
    ) is False
    assert len(sent) == 2


def test_silent_outage_alerts_only_past_threshold(monkeypatch, tmp_path):
    monkeypatch.setenv("PUSHPLUS_TOKEN", "test-token-123")
    db_path = tmp_path / "posts.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE crawler_run_history ("
        "run_id INTEGER PRIMARY KEY, command TEXT, finished_at TEXT, source_calls INTEGER, errors INTEGER)"
    )
    last_ok = datetime(2026, 12, 17, 0, 0, 0, tzinfo=CHINA_TZ)
    conn.execute(
        "INSERT INTO crawler_run_history VALUES (1, 'discover-latest', ?, 3, 0)",
        (last_ok.isoformat(),),
    )
    conn.commit()
    conn.close()

    sent = []

    def fake_post(url, *, json=None, timeout=10.0, **kwargs):
        sent.append(json)
        return _FakeResp()

    # 3 hours later -> under 6h threshold -> no alert
    assert check_silent_outage(
        db_path=db_path,
        silent_hours=6.0,
        now_ts=(last_ok + timedelta(hours=3)).timestamp(),
        post_fn=fake_post,
    ) is False
    assert not sent

    # 7 hours later -> triggers alert
    assert check_silent_outage(
        db_path=db_path,
        silent_hours=6.0,
        now_ts=(last_ok + timedelta(hours=7)).timestamp(),
        post_fn=fake_post,
    ) is True
    assert len(sent) == 1
    assert "断流告警" in sent[0]["title"]


def test_noop_without_token(monkeypatch, tmp_path):
    monkeypatch.delenv("PUSHPLUS_TOKEN", raising=False)
    monkeypatch.delenv("SERVERCHAN_SENDKEY", raising=False)
    assert notify_cookie_expired(db_path=tmp_path / "posts.db", job="discover_new") is False
