#!/usr/bin/env python3
"""Standalone post-outage list1-first, list2-supplement rescue tool.

Invoked explicitly by an operator after extended downtime (for example cookie
expiration) to sweep the full upstream ``lists`` (list1) window first and then
supplement with ``lists2`` (list2) before older posts age out of the upstream
100-page cap.

Does not modify normal scheduler behavior, respects SQLite write locking, and
stops immediately on ``cookie_expired``, ``rate_limited``, empty page, or
confirmed repeat page.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable

from crawler.client import load_cookie
from crawler.config import DEFAULT_CONFIG, DEFAULT_DB
from crawler.cookie_pool import load_cookie_pool_specs
from crawler.service import CrawlerService

SUMMARY_FIELDS = (
    "endpoint",
    "pages",
    "seen",
    "observed_ids",
    "missing_observed",
    "queued",
    "queue_inserted",
    "queue_reopened",
    "queue_updated",
    "comment_changed",
    "source_create_time_min",
    "source_create_time_max",
    "repeat_stop",
    "errors",
    "source_calls",
    "list1_open_gaps",
)


def resolve_phase_configs(
    *,
    cookie_pool: str = "",
    config: str = "",
    list1_config: str = "",
    list2_config: str = "",
) -> tuple[str, str]:
    """Resolve cookie config file paths for Phase 1 (list1) and Phase 2 (list2)."""
    p1 = str(list1_config or "").strip()
    p2 = str(list2_config or "").strip()
    if p1 and p2:
        return p1, p2

    pool_configs: list[str] = []
    if str(cookie_pool or "").strip():
        specs = [
            spec
            for spec in load_cookie_pool_specs(cookie_pool)
            if spec.enabled
        ]
        pool_configs = [str(spec.config_path) for spec in specs]

    fallback = str(config or "").strip() or str(DEFAULT_CONFIG)
    if not p1:
        p1 = pool_configs[0] if pool_configs else fallback
    if not p2:
        if len(pool_configs) >= 2:
            p2 = pool_configs[1]
        elif pool_configs:
            p2 = pool_configs[0]
        else:
            p2 = p1
    return p1, p2


def _compact_stats(stats: dict) -> dict:
    return {k: stats.get(k) for k in SUMMARY_FIELDS if k in stats}


def run_outage_rescue(
    *,
    db_path: str | Path,
    list1_config: str | Path,
    list2_config: str | Path | None = None,
    max_pages: int = 105,
    min_delay: float = 0.3,
    max_delay: float = 0.6,
    lock_timeout: float = 600.0,
    skip_list2: bool = False,
    dry_run: bool = False,
    write_stubs: bool = True,
    service_factory: Callable[..., CrawlerService] = CrawlerService,
    cookie_loader: Callable[[str | Path], str] = load_cookie,
) -> dict:
    """Execute list1-first, list2-supplement full-window outage rescue."""
    max_pages = max(1, int(max_pages))
    uncapped = max_pages + 100
    results: dict[str, dict] = {}

    print(
        f"[outage-rescue] phase=list1 max_pages={max_pages} "
        f"config={list1_config} dry_run={dry_run}",
        flush=True,
    )
    svc1 = service_factory(
        db_path=str(db_path),
        cookie=cookie_loader(list1_config),
        lock_timeout=lock_timeout,
    )
    s1 = svc1.discover_queue(
        command="discover-latest",
        endpoint="lists",
        since="1970-01-01 00:00:00",
        max_pages=max_pages,
        old_page_threshold=uncapped,
        stop_on_repeat=True,
        min_pages=max_pages,
        no_action_page_threshold=uncapped,
        dry_run=dry_run,
        write_stubs=write_stubs,
        bootstrap=False,
        list1_coverage_enabled=True,
        min_delay=min_delay,
        max_delay=max_delay,
    )
    results["list1"] = _compact_stats(s1)
    print(
        "[outage-rescue] phase=list1 done "
        + json.dumps(results["list1"], ensure_ascii=False),
        flush=True,
    )

    if skip_list2:
        return results

    phase2_cfg = list2_config or list1_config
    print(
        f"[outage-rescue] phase=list2 max_pages={max_pages} "
        f"config={phase2_cfg} dry_run={dry_run}",
        flush=True,
    )
    svc2 = service_factory(
        db_path=str(db_path),
        cookie=cookie_loader(phase2_cfg),
        lock_timeout=lock_timeout,
    )
    s2 = svc2.discover_queue(
        command="discover-active",
        endpoint="lists2",
        since="1970-01-01 00:00:00",
        max_pages=max_pages,
        old_page_threshold=uncapped,
        stop_on_repeat=True,
        min_pages=max_pages,
        no_action_page_threshold=uncapped,
        dry_run=dry_run,
        write_stubs=write_stubs,
        bootstrap=False,
        active_coverage=False,
        min_delay=min_delay,
        max_delay=max_delay,
    )
    results["list2"] = _compact_stats(s2)
    print(
        "[outage-rescue] phase=list2 done "
        + json.dumps(results["list2"], ensure_ascii=False),
        flush=True,
    )
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Post-outage rescue: sweep full upstream list1 (lists) window first, "
            "then supplement with list2 (lists2), stopping only on repeat/empty/auth/rate-limit."
        )
    )
    parser.add_argument("--db-path", default=str(DEFAULT_DB))
    parser.add_argument("--cookie-pool", default="", help="cookie_pool.json path")
    parser.add_argument("--config", default="", help="fallback single cookie file")
    parser.add_argument("--list1-config", default="", help="cookie file for Phase 1 (list1)")
    parser.add_argument("--list2-config", default="", help="cookie file for Phase 2 (list2)")
    parser.add_argument("--max-pages", type=int, default=105)
    parser.add_argument("--min-delay", type=float, default=0.3)
    parser.add_argument("--max-delay", type=float, default=0.6)
    parser.add_argument("--lock-timeout", type=float, default=600.0)
    parser.add_argument("--skip-list2", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-write-stubs", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    list1_cfg, list2_cfg = resolve_phase_configs(
        cookie_pool=args.cookie_pool,
        config=args.config,
        list1_config=args.list1_config,
        list2_config=args.list2_config,
    )
    results = run_outage_rescue(
        db_path=args.db_path,
        list1_config=list1_cfg,
        list2_config=list2_cfg,
        max_pages=args.max_pages,
        min_delay=args.min_delay,
        max_delay=args.max_delay,
        lock_timeout=args.lock_timeout,
        skip_list2=args.skip_list2,
        dry_run=args.dry_run,
        write_stubs=not args.no_write_stubs,
    )
    print(json.dumps(results, ensure_ascii=False, indent=2), flush=True)
    had_errors = any(int(phase.get("errors") or 0) > 0 for phase in results.values())
    return 1 if had_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
