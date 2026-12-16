import json
from pathlib import Path

from tools.operations.outage_rescue import resolve_phase_configs, run_outage_rescue


def test_resolve_phase_configs_uses_enabled_pool_lanes(tmp_path):
    c1 = tmp_path / "c1.txt"
    c2 = tmp_path / "c2.txt"
    c3 = tmp_path / "c3.txt"
    for p in (c1, c2, c3):
        p.write_text("ys_ysxy_sess_2=tok\n", encoding="utf-8")

    pool = tmp_path / "cookie_pool.json"
    pool.write_text(
        json.dumps(
            {
                "lanes": [
                    {"id": "disabled", "config": "c3.txt", "enabled": False, "daily_budgets": {"detail": 600}},
                    {"id": "new", "config": "c2.txt", "enabled": True, "daily_budgets": {"detail": 600}},
                    {"id": "old", "config": "c1.txt", "enabled": True, "daily_budgets": {"detail": 600}},
                ]
            }
        ),
        encoding="utf-8",
    )

    p1, p2 = resolve_phase_configs(cookie_pool=str(pool))
    assert Path(p1).resolve() == c2.resolve()
    assert Path(p2).resolve() == c1.resolve()


def test_run_outage_rescue_runs_list1_first_then_list2_uncapped(tmp_path):
    calls = []

    class FakeService:
        def __init__(self, *, db_path, cookie, lock_timeout):
            self.cookie = cookie
            self.lock_timeout = lock_timeout

        def discover_queue(self, **kwargs):
            calls.append((self.cookie, kwargs))
            return {
                "endpoint": kwargs["endpoint"],
                "pages": 100,
                "seen": 2000,
                "queue_inserted": 500,
                "repeat_stop": True,
                "errors": 0,
                "source_calls": 101,
            }

    res = run_outage_rescue(
        db_path=tmp_path / "posts.db",
        list1_config=tmp_path / "c1.txt",
        list2_config=tmp_path / "c2.txt",
        max_pages=105,
        service_factory=FakeService,
        cookie_loader=lambda path: f"cookie:{Path(path).name}",
    )

    assert len(calls) == 2
    # Phase 1 is list1 (lists), Phase 2 is list2 (lists2)
    assert calls[0][0] == "cookie:c1.txt"
    assert calls[0][1]["endpoint"] == "lists"
    assert calls[0][1]["since"] == "1970-01-01 00:00:00"
    assert calls[0][1]["stop_on_repeat"] is True
    assert calls[0][1]["min_pages"] == 105
    assert calls[0][1]["old_page_threshold"] > 105
    assert calls[0][1]["no_action_page_threshold"] > 105
    assert calls[0][1]["list1_coverage_enabled"] is True

    assert calls[1][0] == "cookie:c2.txt"
    assert calls[1][1]["endpoint"] == "lists2"
    assert calls[1][1]["since"] == "1970-01-01 00:00:00"
    assert calls[1][1]["stop_on_repeat"] is True
    assert calls[1][1]["active_coverage"] is False
    assert res["list1"]["pages"] == 100
    assert res["list2"]["pages"] == 100
