from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from crawler.task_routing import TASK_HISTORY_DETAIL, TASK_ID_FOLLOWUP
from storage.post_writer import SQLitePostStore


def add_ledger_row(store: SQLitePostStore, post_id: str) -> None:
    store.conn.execute(
        """
        insert into post_id_ledger(
            post_id, first_seen_at, first_seen_source,
            last_list_seen_at, updated_at
        ) values (?, ?, ?, ?, ?)
        """,
        (
            str(post_id),
            "2026-08-17T00:00:00+08:00",
            "lists",
            "2026-08-17T00:00:00+08:00",
            "2026-08-17T00:00:00+08:00",
        ),
    )


def enqueue(store: SQLitePostStore, post_id: str, task_type: str) -> None:
    store.enqueue_crawler_candidate(
        post_id=post_id,
        source="history",
        priority=10,
        list_create_time="2026-08-16 00:00:00",
        list_update_time="2026-08-16 00:00:00",
        list_comment_count=0,
        db_comment_count=None,
        reason="history_candidate",
        task_type=task_type,
    )


class QueueRoutePrecedenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "posts.db"
        with SQLitePostStore(self.db) as store:
            store.init_schema()

    def tearDown(self):
        self.temp.cleanup()

    def test_id_ledger_wins_when_history_enqueues_duplicate(self):
        with SQLitePostStore(self.db) as store:
            add_ledger_row(store, "100")
            store.conn.commit()

            enqueue(store, "100", TASK_HISTORY_DETAIL)
            row = store.conn.execute(
                "select task_type from crawler_queue where post_id='100'"
            ).fetchone()

        self.assertEqual(row[0], TASK_ID_FOLLOWUP)

    def test_existing_id_route_cannot_be_downgraded_by_history(self):
        with SQLitePostStore(self.db) as store:
            enqueue(store, "101", TASK_ID_FOLLOWUP)
            enqueue(store, "101", TASK_HISTORY_DETAIL)
            row = store.conn.execute(
                "select task_type from crawler_queue where post_id='101'"
            ).fetchone()

        self.assertEqual(row[0], TASK_ID_FOLLOWUP)

    def test_legacy_history_duplicate_is_migrated_and_filtered(self):
        with SQLitePostStore(self.db) as store:
            enqueue(store, "102", TASK_HISTORY_DETAIL)
            add_ledger_row(store, "102")
            store.conn.commit()

            self.assertEqual(store.migrate_history_duplicates_to_id_followup(), 1)
            row = store.conn.execute(
                "select task_type from crawler_queue where post_id='102'"
            ).fetchone()
            self.assertEqual(row[0], TASK_ID_FOLLOWUP)

            enqueue(store, "103", TASK_HISTORY_DETAIL)
            add_ledger_row(store, "103")
            store.conn.commit()
            history_rows = store.next_crawler_queue_items(
                10,
                task_type=TASK_HISTORY_DETAIL,
            )

        self.assertEqual(history_rows, [])

    def test_runtime_schema_migrates_active_duplicate_on_reopen(self):
        with SQLitePostStore(self.db) as store:
            enqueue(store, "104", TASK_HISTORY_DETAIL)
            add_ledger_row(store, "104")
            store.conn.commit()

        with SQLitePostStore(self.db) as store:
            store.ensure_runtime_schema()
            row = store.conn.execute(
                "select task_type from crawler_queue where post_id='104'"
            ).fetchone()

        self.assertEqual(row[0], TASK_ID_FOLLOWUP)

    def test_t0_list_only_beats_t1_full_and_scores_by_delta_and_recency(self):
        from datetime import datetime, timedelta, timezone

        china_tz = timezone(timedelta(hours=8))
        now_bj = datetime.now(china_tz)
        t_recent = (now_bj - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        t_mid = (now_bj - timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
        t_old = (now_bj - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        fresh_cutoff = (now_bj - timedelta(hours=72)).strftime("%Y-%m-%d %H:%M:%S")

        with SQLitePostStore(self.db) as store:
            # T1 full post with huge delta (already fetched info once)
            store.upsert_post(
                {"id": "201", "content": "full", "create_time": t_mid, "comment_count": 2},
                [],
                commit=False,
            )
            store.enqueue_crawler_candidate(
                post_id="201",
                source="lists2",
                priority=0,
                list_create_time=t_mid,
                list_update_time=t_recent,
                list_comment_count=20,
                db_comment_count=2,
                reason="comment_changed",
                commit=False,
            )
            # T0 list_only post bumped to priority=0 by lists2 (never fetched info!)
            store.upsert_list_stub(
                {"id": "202", "content": "stub", "create_time": t_mid, "comment_count": 2},
                source="lists2",
                commit=False,
            )
            store.enqueue_crawler_candidate(
                post_id="202",
                source="lists2",
                priority=0,
                list_create_time=t_mid,
                list_update_time=t_recent,
                list_comment_count=2,
                db_comment_count=0,
                reason="comment_changed",
                commit=False,
            )
            # T0 list_only fresher & hotter post (within 72h)
            store.upsert_list_stub(
                {"id": "203", "content": "hot stub", "create_time": t_recent, "comment_count": 8},
                source="lists",
                commit=False,
            )
            store.enqueue_crawler_candidate(
                post_id="203",
                source="lists",
                priority=10,
                list_create_time=t_recent,
                list_update_time=t_recent,
                list_comment_count=8,
                db_comment_count=None,
                reason="new_post",
                commit=False,
            )
            # T0 list_only > 72h old post (backlog)
            store.upsert_list_stub(
                {"id": "204", "content": "old stub", "create_time": t_old, "comment_count": 15},
                source="lists",
                commit=False,
            )
            store.enqueue_crawler_candidate(
                post_id="204",
                source="lists",
                priority=10,
                list_create_time=t_old,
                list_update_time=t_old,
                list_comment_count=15,
                db_comment_count=None,
                reason="new_post",
                commit=False,
            )
            # T0 list_only zero-comment fresh post
            store.upsert_list_stub(
                {"id": "205", "content": "quiet stub", "create_time": t_recent, "comment_count": 0},
                source="lists",
                commit=False,
            )
            store.enqueue_crawler_candidate(
                post_id="205",
                source="lists",
                priority=40,
                list_create_time=t_recent,
                list_update_time=t_recent,
                list_comment_count=0,
                db_comment_count=None,
                reason="new_post",
                commit=False,
            )
            # T1 partial post (already probed info once, 77 comments in DB, +1 new)
            store.upsert_post(
                {"id": "206", "content": "partial", "create_time": t_mid, "comment_count": 77},
                [],
                commit=False,
            )
            store.conn.execute("update posts set crawl_status='partial' where id='206'")
            store.enqueue_crawler_candidate(
                post_id="206",
                source="lists2",
                priority=0,
                list_create_time=t_mid,
                list_update_time=t_recent,
                list_comment_count=78,
                db_comment_count=77,
                reason="comment_changed",
                commit=False,
            )
            store.conn.commit()

            rows = store.next_crawler_queue_items(
                6,
                refresh_limit=2,
                fresh_coverage_after=fresh_cutoff,
            )

        ids = [row["post_id"] for row in rows]
        # 1) Fresh 72h non-zero pure list_only T0 first, ordered by score (203 > 202)
        self.assertEqual(ids[:2], ["203", "202"])
        # 2) All T0 (203, 202, 204, 205) precede both T1 full (201) and T1 partial (206)
        self.assertEqual(set(ids[:4]), {"202", "203", "204", "205"})
        # 3) Within T1, higher delta (201: +18) beats low delta (206: +1)
        self.assertEqual(ids[4:], ["201", "206"])

    def test_stale_partial_phantom_delta_does_not_starve_real_t1_comment_growth(self):
        from datetime import datetime, timedelta, timezone

        china_tz = timezone(timedelta(hours=8))
        now_bj = datetime.now(china_tz)
        t_recent = (now_bj - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        t_mid = (now_bj - timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S")

        with SQLitePostStore(self.db) as store:
            # Stale partial post: list=80, db=40 (40 deleted upstream comments),
            # already probed at list=80 -> 0 real new comments since last attempt.
            store.upsert_post(
                {"id": "301", "content": "stale partial", "create_time": t_mid, "comment_count": 40},
                [],
                commit=False,
            )
            store.conn.execute("update posts set crawl_status='partial' where id='301'")
            store.enqueue_crawler_candidate(
                post_id="301",
                source="lists2",
                priority=0,
                list_create_time=t_mid,
                list_update_time=t_recent,
                list_comment_count=80,
                db_comment_count=40,
                reason="comment_changed|comment_rows_incomplete",
                commit=False,
            )
            store.conn.execute(
                "update crawler_queue set last_attempt_list_comment_count=80 where post_id='301'"
            )

            # Active full post with just +2 genuine new comments
            store.upsert_post(
                {"id": "302", "content": "active full", "create_time": t_mid, "comment_count": 3},
                [],
                commit=False,
            )
            store.enqueue_crawler_candidate(
                post_id="302",
                source="lists2",
                priority=0,
                list_create_time=t_mid,
                list_update_time=t_recent,
                list_comment_count=5,
                db_comment_count=3,
                reason="comment_changed",
                commit=False,
            )

            # Partial post that genuinely grew from 80 -> 82 since last attempt
            store.upsert_post(
                {"id": "303", "content": "growing partial", "create_time": t_mid, "comment_count": 40},
                [],
                commit=False,
            )
            store.conn.execute("update posts set crawl_status='partial' where id='303'")
            store.enqueue_crawler_candidate(
                post_id="303",
                source="lists2",
                priority=0,
                list_create_time=t_mid,
                list_update_time=t_recent,
                list_comment_count=82,
                db_comment_count=40,
                reason="comment_changed|comment_rows_incomplete",
                commit=False,
            )
            store.conn.execute(
                "update crawler_queue set last_attempt_list_comment_count=80 where post_id='303'"
            )
            store.conn.commit()

            rows = store.next_crawler_queue_items(3, refresh_limit=3)

        ids = [row["post_id"] for row in rows]
        # Both genuine +2 growth posts (302, 303) must precede stale phantom-delta partial (301)
        self.assertEqual(ids[2], "301")
        self.assertEqual(set(ids[:2]), {"302", "303"})


if __name__ == "__main__":
    unittest.main()
