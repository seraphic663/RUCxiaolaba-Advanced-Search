"""SQLite writer for the future DB-first crawler pipeline.

The store targets the slim production schema by default. It also tolerates the
older full schema by filling posts.comments_json when that column exists.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from app.domain.search import bigram_tokens, symbol_tokens
from crawler.id_ledger import ensure_ledger_schema
from crawler.task_routing import (
    TASK_HISTORY_DETAIL,
    TASK_ID_FOLLOWUP,
    normalize_task_type,
)
from storage.crawler_metrics import (
    format_crawler_pool_snapshot_log,
    metrics_path_for_db,
    record_crawler_pool_snapshot,
)
from storage.queue_repository import CrawlerQueueRepository, QueueClaim


def safe_int(value, default=0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def later_text(seconds: int) -> str:
    return (datetime.now() + timedelta(seconds=max(0, int(seconds)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def comment_time(item: dict) -> str:
    return str(
        item.get("create_time") or item.get("show_create_time") or item.get("update_time") or ""
    )


def article_text(item: dict) -> str:
    return f"{item.get('title') or ''} {item.get('detail') or ''}".strip()


MEDIA_FIELDS = (
    "images",
    "show_images",
    "image_list",
    "video",
    "videos",
    "file_list",
    "attachments",
)


def extract_vote_payload(item: dict) -> dict | None:
    raw_vote = item.get("vote")
    if not isinstance(raw_vote, dict):
        return None
    raw_options = raw_vote.get("options")
    if not isinstance(raw_options, list):
        return None
    options: list[dict] = []
    for idx, opt in enumerate(raw_options):
        if not isinstance(opt, dict):
            continue
        content = str(opt.get("content") or "").strip()
        if not content:
            continue
        options.append(
            {
                "id": safe_int(opt.get("id")),
                "option_no": safe_int(opt.get("option_no"), idx + 1),
                "content": content,
                "vote_count": safe_int(opt.get("vote_count")),
                "vote_percent": str(opt.get("vote_percent") or "").strip(),
                "vote_show_text": str(opt.get("vote_show_text") or "").strip(),
            }
        )
    if not options:
        return None
    total_count = safe_int(raw_vote.get("total_count"))
    if total_count <= 0:
        total_count = sum(opt["vote_count"] for opt in options)
    return {
        "vote_id": safe_int(raw_vote.get("vote_id")),
        "title": str(raw_vote.get("title") or "").strip(),
        "vote_type": safe_int(raw_vote.get("vote_type"), 1),
        "total_count": total_count,
        "options": options,
    }


def extract_media_json(item: dict) -> str:
    payload = {}
    for field in MEDIA_FIELDS:
        value = item.get(field)
        if value in (None, "", [], {}):
            continue
        if isinstance(value, str) and value.strip().lower() in {
            "",
            "[]",
            "{}",
            "null",
        }:
            continue
        payload[field] = value
    vote = extract_vote_payload(item)
    if vote is not None:
        payload["vote"] = vote
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def has_media_json(value: object) -> bool:
    return str(value or "{}").strip().lower() not in {"", "{}", "null"}


def comment_row(
    post_id: str,
    parent_id: str,
    comment_id: str,
    item: dict,
    updated_at: str,
    row_key: str,
) -> dict:
    replies = item.get("reply_comment_list") or []
    return {
        "row_key": row_key,
        "comment_id": comment_id,
        "post_id": post_id,
        "parent_comment_id": parent_id,
        "detail": str(item.get("detail") or ""),
        "media_json": extract_media_json(item),
        "show_user_name": str(item.get("show_user_name") or ""),
        "show_user_id": str(item.get("show_user_id") or ""),
        "real_user_id": str(item.get("real_user_id") or "0"),
        "reply_show_user_name": str(item.get("reply_show_user_name") or ""),
        "reply_show_user_id": str(item.get("reply_show_user_id") or ""),
        "is_publisher": safe_int(item.get("is_publisher")),
        "create_time": comment_time(item),
        # Older production-shaped databases still require this legacy JSON
        # column.  The slim schema simply ignores it because it is not in
        # ``_comment_columns``; keeping the value here makes both schemas
        # writable without changing the normalized parent/child rows.
        "reply_comment_list": (
            json.dumps(
                {"reply_comment_list": replies},
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
            if replies
            else "{}"
        ),
        "updated_at": updated_at,
    }


def flatten_comments(
    post_id: str,
    comments: Iterable[dict],
    updated_at: str,
    *,
    parent_id: str = "",
    parent_key: str | None = None,
) -> list[dict]:
    rows: list[dict] = []
    base_key = parent_key or post_id
    for idx, item in enumerate(comments or []):
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or f"{base_key}-c-{idx}")
        row_key = f"{base_key}:{cid}"
        rows.append(comment_row(post_id, parent_id, cid, item, updated_at, row_key))
        replies = item.get("reply_comment_list") or []
        if isinstance(replies, list):
            rows.extend(
                flatten_comments(
                    post_id,
                    replies,
                    updated_at,
                    parent_id=cid,
                    parent_key=row_key,
                )
            )
    return rows


class SQLitePostStore:
    def __init__(
        self,
        db_path: str | Path,
        bigram_path: str | Path | None = None,
        symbol_path: str | Path | None = None,
    ):
        self.db_path = Path(db_path)
        configured_bigram = (
            bigram_path
            if bigram_path is not None
            else os.environ.get("BIGRAM_DB_PATH") or os.environ.get("BIGRAM_DB", "")
        )
        self.bigram_path = Path(configured_bigram).resolve() if configured_bigram else None
        configured_symbol = (
            symbol_path
            if symbol_path is not None
            else os.environ.get("SYMBOL_INDEX_DB_PATH") or os.environ.get("SYMBOL_INDEX_DB", "")
        )
        self.symbol_path = Path(configured_symbol).resolve() if configured_symbol else None
        # Parallel lane workers claim different queue rows and commit each
        # source result separately.  WAL allows their reads to overlap, while
        # a generous busy timeout lets SQLite serialize the short write
        # transactions instead of failing during a concurrent commit.
        self.conn = sqlite3.connect(self.db_path, timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("pragma busy_timeout=60000")
        self.conn.execute("pragma journal_mode=wal")
        self.conn.execute("pragma synchronous=normal")
        self.conn.execute("pragma foreign_keys=off")
        self.conn.execute("pragma mmap_size=0")
        self.conn.execute("pragma cache_size=-2000")
        self.conn.execute("pragma temp_store=file")
        self.queue_repository = CrawlerQueueRepository(self)
        self._has_bigram_index = False
        self._has_symbol_index = False
        if self.bigram_path:
            if not self.bigram_path.exists():
                raise FileNotFoundError(f"bigram index not found: {self.bigram_path}")
            self.conn.execute("attach database ? as bigram", (str(self.bigram_path),))
            meta = self.conn.execute(
                "select value from bigram.index_meta where key='schema_version'"
            ).fetchone()
            if meta is None or meta[0] != "bigram-v1":
                raise RuntimeError(f"unsupported bigram index: {self.bigram_path}")
            self.conn.execute("pragma bigram.journal_mode=wal")
            self.conn.execute("pragma bigram.synchronous=normal")
            self._has_bigram_index = True
        if self.symbol_path:
            if not self.symbol_path.exists():
                raise FileNotFoundError(f"symbol index not found: {self.symbol_path}")
            self.conn.execute("attach database ? as symbol", (str(self.symbol_path),))
            meta = self.conn.execute(
                "select value from symbol.index_meta where key='schema_version'"
            ).fetchone()
            if meta is None or meta[0] != "symbol-v1":
                raise RuntimeError(f"unsupported symbol index: {self.symbol_path}")
            self.conn.execute("pragma symbol.journal_mode=wal")
            self.conn.execute("pragma symbol.synchronous=normal")
            self._has_symbol_index = True
        self._post_columns = self._columns("posts") if self._table_exists("posts") else set()
        self._comment_columns = (
            self._columns("comments") if self._table_exists("comments") else set()
        )
        self._has_search_index = self._table_exists("search_index")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "SQLitePostStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _table_exists(self, name: str) -> bool:
        row = self.conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,),
        ).fetchone()
        return row is not None

    def _columns(self, table: str) -> set[str]:
        return {row[1] for row in self.conn.execute(f"pragma table_info({table})")}

    def init_schema(self) -> None:
        self.conn.executescript(
            """
            create table if not exists posts (
                id text primary key,
                content text not null,
                media_json text not null default '{}',
                category_name text not null,
                user_name text not null,
                show_user_id text not null,
                real_user_id text not null,
                create_time text not null,
                comment_count integer not null,
                star_count integer not null,
                trace_count integer not null,
                crawl_status text not null default 'full',
                list_update_time text not null default '',
                list_source text not null default '',
                source_state text not null default 'available',
                source_state_changed_at text not null default '',
                source_state_reason text not null default '',
                source_observed_at text not null default '',
                updated_at text not null
            );

            create table if not exists comments (
                row_key text primary key,
                comment_id text not null,
                post_id text not null,
                parent_comment_id text not null,
                detail text not null,
                media_json text not null default '{}',
                show_user_name text not null,
                show_user_id text not null,
                real_user_id text not null,
                reply_show_user_name text not null,
                reply_show_user_id text not null,
                is_publisher integer not null,
                create_time text not null,
                updated_at text not null
            );

            create table if not exists crawl_state (
                key text primary key,
                value text not null,
                updated_at text not null
            );

            create table if not exists crawler_queue (
                post_id text primary key,
                queue_order integer not null default 0,
                source text not null,
                priority integer not null,
                list_create_time text not null,
                list_update_time text not null,
                list_comment_count integer not null,
                db_comment_count integer,
                status text not null,
                reason text not null,
                attempts integer not null,
                last_error text not null,
                last_attempt_list_comment_count integer,
                last_attempt_list_update_time text not null default '',
                last_detail_comment_count integer,
                same_observation_attempts integer not null default 0,
                next_attempt_at text not null default '',
                claim_owner text not null default '',
                claim_lane_id text not null default '',
                claim_token text not null default '',
                claim_started_at text not null default '',
                claim_until text not null default '',
                last_lane_id text not null default '',
                task_type text not null default '',
                created_at text not null,
                updated_at text not null
            );

            create table if not exists crawler_run_history (
                run_id integer primary key autoincrement,
                command text not null,
                started_at text not null,
                finished_at text not null,
                source_calls integer not null,
                seen integer not null,
                selected integer not null,
                written integer not null,
                queue_inserted integer not null,
                queue_reopened integer not null,
                queue_updated integer not null,
                completed_details integer not null,
                refreshed_details integer not null,
                new_comment_rows integer not null,
                comment_row_delta integer not null,
                misses integer not null,
                errors integer not null,
                rate_limited integer not null,
                stats_json text not null
            );

            create table if not exists crawler_quarantine_posts (
                post_id text primary key,
                reason text not null,
                target_post_id text not null,
                payload_json text not null,
                quarantined_at text not null
            );

            create index if not exists idx_posts_create_time on posts(create_time);
            create index if not exists idx_posts_id_int on posts(cast(id as integer));
            create index if not exists idx_posts_stars on posts(star_count desc, id desc);
            create index if not exists idx_posts_category on posts(category_name);
            create index if not exists idx_posts_show_user_id on posts(show_user_id);
            create index if not exists idx_posts_real_user_id on posts(real_user_id);
            create index if not exists idx_posts_user_name_lower on posts(lower(user_name));
            create index if not exists idx_comments_post_id on comments(post_id);
            create index if not exists idx_comments_create_time on comments(create_time);
            create index if not exists idx_comments_post_time on comments(post_id, create_time, row_key);
            create index if not exists idx_comments_show_user_id on comments(show_user_id);
            create index if not exists idx_comments_real_user_id on comments(real_user_id);
            create index if not exists idx_comments_reply_show_user_id on comments(reply_show_user_id);
            create index if not exists idx_comments_show_user_name_lower on comments(lower(show_user_name));
            create index if not exists idx_comments_reply_user_name_lower on comments(lower(reply_show_user_name));
            create index if not exists idx_crawler_queue_status_priority on crawler_queue(status, priority, updated_at);
            create index if not exists idx_crawler_queue_due on crawler_queue(status, next_attempt_at, priority);
            create index if not exists idx_crawler_run_finished
                on crawler_run_history(finished_at, command);
            """
        )
        if not self._table_exists("search_index"):
            self.conn.execute(
                """
                create virtual table search_index using fts5(
                    post_id unindexed,
                    kind unindexed,
                    body,
                    tokenize='trigram'
                )
                """
            )
        self.conn.commit()
        self.ensure_runtime_schema()
        self._post_columns = self._columns("posts")
        self._comment_columns = self._columns("comments")
        self._has_search_index = True

    def ensure_runtime_schema(self) -> None:
        if self._table_exists("posts"):
            columns = self._columns("posts")
            for name, ddl in {
                "crawl_status": "alter table posts add column crawl_status text not null default 'full'",
                "list_update_time": "alter table posts add column list_update_time text not null default ''",
                "list_source": "alter table posts add column list_source text not null default ''",
                "media_json": "alter table posts add column media_json text not null default '{}'",
                "source_state": (
                    "alter table posts add column source_state text not null "
                    "default 'available'"
                ),
                "source_state_changed_at": (
                    "alter table posts add column source_state_changed_at text not null "
                    "default ''"
                ),
                "source_state_reason": (
                    "alter table posts add column source_state_reason text not null default ''"
                ),
                "source_observed_at": (
                    "alter table posts add column source_observed_at text not null default ''"
                ),
            }.items():
                if name not in columns:
                    self.conn.execute(ddl)
            self.conn.execute(
                "create index if not exists idx_posts_id_int on posts(cast(id as integer))"
            )
        if self._table_exists("comments"):
            comment_columns = self._columns("comments")
            if "media_json" not in comment_columns:
                self.conn.execute(
                    "alter table comments add column media_json text not null default '{}'"
                )
        self.ensure_crawler_queue(commit=False)
        ensure_ledger_schema(self.conn)
        task_type_migration = self.migrate_crawler_queue_task_types(commit=False)
        history_duplicate_migration = (
            self.migrate_history_duplicates_to_id_followup(commit=False)
        )
        self.ensure_crawler_run_history(commit=False)
        self.ensure_crawler_quarantine(commit=False)
        deleted_post_migration = self.migrate_crawler_not_found_posts(commit=False)
        observation_migration = self.migrate_crawler_queue_observations(commit=False)
        terminal_migration = self.migrate_crawler_queue_terminal_states(commit=False)
        partial_payload_migration = (
            self.migrate_crawler_partial_payload_retries(commit=False)
        )
        comment_gap_migration = self.migrate_crawler_comment_row_gaps(commit=False)
        full_comment_gap_migration = self.migrate_crawler_comment_row_gaps(
            commit=False,
            migration_key="crawler_full_comment_gap_v2",
            mark_partial=True,
        )
        partial_comment_gap_migration = self.migrate_partial_comment_row_gaps(
            commit=False
        )
        comment_gap_priority_migration = (
            self.migrate_crawler_comment_row_gap_priorities(commit=False)
        )
        invalid_zero_post_migration = self.migrate_invalid_zero_post(commit=False)
        empty_content_migration = self.migrate_empty_content_audit(commit=False)
        self.conn.commit()
        if deleted_post_migration:
            print(
                f"[posts] migrated unavailable posts {deleted_post_migration}",
                flush=True,
            )
        if observation_migration:
            print(
                f"[queue] migrated observation state {observation_migration}",
                flush=True,
            )
        if history_duplicate_migration:
            print(
                "[queue] routed history duplicates to id_followup "
                f"{history_duplicate_migration}",
                flush=True,
            )
        if terminal_migration:
            print(
                f"[queue] migrated terminal state {terminal_migration}",
                flush=True,
            )
        if partial_payload_migration:
            print(
                "[queue] requeued partial payloads "
                f"{partial_payload_migration}",
                flush=True,
            )
        if comment_gap_migration:
            print(
                f"[queue] migrated comment row gaps {comment_gap_migration}",
                flush=True,
            )
        if full_comment_gap_migration:
            print(
                "[queue] marked full posts with comment row gaps partial "
                f"{full_comment_gap_migration}",
                flush=True,
            )
        if partial_comment_gap_migration:
            print(
                "[queue] requeued partial comment row gaps "
                f"{partial_comment_gap_migration}",
                flush=True,
            )
        if comment_gap_priority_migration:
            print(
                "[queue] migrated comment row gap priorities "
                f"{comment_gap_priority_migration}",
                flush=True,
            )
        if invalid_zero_post_migration:
            print(
                "[posts] quarantined invalid zero post "
                f"{invalid_zero_post_migration}",
                flush=True,
            )
        if empty_content_migration:
            print(
                "[queue] migrated empty content audit "
                f"{empty_content_migration}",
                flush=True,
            )
        if task_type_migration:
            print(
                f"[queue] migrated task routes {task_type_migration}",
                flush=True,
            )
        self._post_columns = self._columns("posts") if self._table_exists("posts") else set()
        self._comment_columns = (
            self._columns("comments") if self._table_exists("comments") else set()
        )

    def ensure_crawler_queue(self, commit: bool = True) -> None:
        self.conn.execute(
            """
            create table if not exists crawler_queue (
                post_id text primary key,
                source text not null,
                priority integer not null,
                list_create_time text not null,
                list_update_time text not null,
                list_comment_count integer not null,
                db_comment_count integer,
                status text not null,
                reason text not null,
                attempts integer not null,
                last_error text not null,
                last_attempt_list_comment_count integer,
                last_attempt_list_update_time text not null default '',
                last_detail_comment_count integer,
                same_observation_attempts integer not null default 0,
                next_attempt_at text not null default '',
                claim_owner text not null default '',
                claim_lane_id text not null default '',
                claim_token text not null default '',
                claim_started_at text not null default '',
                claim_until text not null default '',
                last_lane_id text not null default '',
                task_type text not null default '',
                created_at text not null,
                updated_at text not null
            )
            """
        )
        columns = self._columns("crawler_queue")
        for name, ddl in {
            "queue_order": (
                "alter table crawler_queue "
                "add column queue_order integer not null default 0"
            ),
            "last_attempt_list_comment_count": (
                "alter table crawler_queue "
                "add column last_attempt_list_comment_count integer"
            ),
            "last_attempt_list_update_time": (
                "alter table crawler_queue "
                "add column last_attempt_list_update_time text not null default ''"
            ),
            "last_detail_comment_count": (
                "alter table crawler_queue add column last_detail_comment_count integer"
            ),
            "same_observation_attempts": (
                "alter table crawler_queue "
                "add column same_observation_attempts integer not null default 0"
            ),
            "next_attempt_at": (
                "alter table crawler_queue "
                "add column next_attempt_at text not null default ''"
            ),
            "claim_owner": (
                "alter table crawler_queue "
                "add column claim_owner text not null default ''"
            ),
            "claim_lane_id": (
                "alter table crawler_queue "
                "add column claim_lane_id text not null default ''"
            ),
            "claim_token": (
                "alter table crawler_queue "
                "add column claim_token text not null default ''"
            ),
            "claim_started_at": (
                "alter table crawler_queue "
                "add column claim_started_at text not null default ''"
            ),
            "claim_until": (
                "alter table crawler_queue "
                "add column claim_until text not null default ''"
            ),
            "last_lane_id": (
                "alter table crawler_queue "
                "add column last_lane_id text not null default ''"
            ),
            "task_type": (
                "alter table crawler_queue "
                "add column task_type text not null default ''"
            ),
        }.items():
            if name not in columns:
                self.conn.execute(ddl)
        missing_order = self.conn.execute(
            "select post_id from crawler_queue where queue_order<=0 "
            "order by created_at asc, rowid asc"
        ).fetchall()
        if missing_order:
            next_order = safe_int(
                self.conn.execute(
                    "select coalesce(max(queue_order), 0) from crawler_queue"
                ).fetchone()[0]
            )
            for row in missing_order:
                next_order += 1
                self.conn.execute(
                    "update crawler_queue set queue_order=? where post_id=?",
                    (next_order, str(row[0])),
                )
        self.conn.execute(
            "create index if not exists idx_crawler_queue_status_priority "
            "on crawler_queue(status, priority, updated_at)"
        )
        self.conn.execute(
            "create index if not exists idx_crawler_queue_due "
            "on crawler_queue(status, next_attempt_at, priority)"
        )
        self.conn.execute(
            "create index if not exists idx_crawler_queue_order "
            "on crawler_queue(status, priority, queue_order)"
        )
        self.conn.execute(
            "create index if not exists idx_crawler_queue_claim_until "
            "on crawler_queue(status, claim_until)"
        )
        self.conn.execute(
            "create index if not exists idx_crawler_queue_task_status "
            "on crawler_queue(task_type, status, priority, queue_order)"
        )
        if commit:
            self.conn.commit()

    def migrate_crawler_queue_task_types(self, commit: bool = True) -> int:
        """Assign routes to queue rows created before task routing existed."""

        if not self._table_exists("crawler_queue"):
            return 0
        ensure_ledger_schema(self.conn)
        current = self.conn.execute(
            """
            update crawler_queue
            set task_type=?
            where coalesce(task_type, '')=''
              and exists(
                  select 1 from post_id_ledger l
                  where l.post_id=crawler_queue.post_id
              )
            """,
            (TASK_ID_FOLLOWUP,),
        ).rowcount
        history = self.conn.execute(
            """
            update crawler_queue
            set task_type=?
            where coalesce(task_type, '')=''
            """,
            (TASK_HISTORY_DETAIL,),
        ).rowcount
        if commit:
            self.conn.commit()
        return int(current or 0) + int(history or 0)

    def migrate_history_duplicates_to_id_followup(self, commit: bool = True) -> int:
        """Move active historical rows that are already in the ID ledger.

        The queue is keyed by ``post_id``.  A post can therefore be discovered
        by the historical path before the list/ledger path sees it.  Once the
        ID ledger knows the post, it belongs to the current-ID route and must
        not remain stranded behind the historical queue filter.
        """

        if not self._table_exists("crawler_queue"):
            return 0
        ensure_ledger_schema(self.conn)
        cursor = self.conn.execute(
            """
            update crawler_queue
            set task_type=?, updated_at=?
            where task_type=?
              and status in ('pending', 'deferred', 'failed', 'in_progress')
              and exists(
                  select 1 from post_id_ledger l
                  where l.post_id=crawler_queue.post_id
              )
            """,
            (TASK_ID_FOLLOWUP, now_text(), TASK_HISTORY_DETAIL),
        )
        if commit:
            self.conn.commit()
        return int(cursor.rowcount or 0)

    def migrate_crawler_not_found_posts(self, commit: bool = True) -> dict:
        """Materialize previously observed missing posts and hide them publicly."""
        if not self._table_exists("posts") or not self._table_exists("crawler_queue"):
            return {}
        post_columns = self._columns("posts")
        if "source_state" not in post_columns:
            return {}
        self.conn.execute(
            """
            create table if not exists crawl_state (
                key text primary key,
                value text not null,
                updated_at text not null
            )
            """
        )
        migration_key = "crawler_not_found_posts_v1"
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}

        inserted = self.conn.execute(
            """
            insert into posts(
                id,content,media_json,category_name,user_name,
                show_user_id,real_user_id,create_time,
                comment_count,star_count,trace_count,crawl_status,
                list_update_time,list_source,source_state,
                source_state_changed_at,source_state_reason,
                source_observed_at,updated_at
            )
            select q.post_id,'','{}','','','','0',q.list_create_time,
                   q.list_comment_count,0,0,'list_only',
                   q.list_update_time,q.source,'deleted_or_unavailable',
                   q.updated_at,'not_found',q.updated_at,q.updated_at
            from crawler_queue q
            left join posts p on p.id=q.post_id
            where p.id is null
              and q.status='skipped'
              and q.last_error='not_found'
              and (q.source like '%lists%' or q.source like '%lists2%')
            """
        ).rowcount
        updated = self.conn.execute(
            """
            update posts
            set source_state='deleted_or_unavailable',
                source_state_changed_at=case
                    when source_state='deleted_or_unavailable'
                    then source_state_changed_at
                    else coalesce((
                        select q.updated_at from crawler_queue q
                        where q.post_id=posts.id
                    ), updated_at)
                end,
                source_state_reason='not_found',
                source_observed_at=coalesce((
                    select q.updated_at from crawler_queue q
                    where q.post_id=posts.id
                ), source_observed_at),
                comment_count=case
                    when exists(
                        select 1 from crawler_queue q
                        where q.post_id=posts.id
                          and (q.source like '%lists%' or q.source like '%lists2%')
                    ) then (
                        select q.list_comment_count from crawler_queue q
                        where q.post_id=posts.id
                    )
                    else comment_count
                end
            where exists(
                select 1 from crawler_queue q
                where q.post_id=posts.id
                  and q.status='skipped'
                  and q.last_error='not_found'
            )
            """
        ).rowcount
        now = now_text()
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (migration_key, "1", now),
        )
        if commit:
            self.conn.commit()
        result = {
            "inserted_tombstones": max(0, int(inserted or 0)),
            "marked_unavailable": max(0, int(updated or 0)),
        }
        return result if any(result.values()) else {}

    def mark_post_source_unavailable(
        self,
        post_id: str,
        reason: str = "not_found",
        *,
        commit: bool = True,
    ) -> bool:
        """Mark a known or list-observed post unavailable without deleting its archive."""
        post_id = str(post_id or "")
        if not post_id:
            return False
        if "source_state" not in self._post_columns:
            self.ensure_runtime_schema()
        queue = self.conn.execute(
            """
            select source,list_create_time,list_update_time,list_comment_count
            from crawler_queue where post_id=?
            """,
            (post_id,),
        ).fetchone()
        existing = self.conn.execute(
            "select 1 from posts where id=?",
            (post_id,),
        ).fetchone()
        observed_in_list = bool(
            queue
            and (
                "lists" in str(queue["source"] or "").split(",")
                or "lists2" in str(queue["source"] or "").split(",")
            )
        )
        if existing is None and not observed_in_list:
            return False
        if existing is None:
            self.upsert_list_stub(
                {
                    "id": post_id,
                    "create_time": str(queue["list_create_time"] or ""),
                    "update_time": str(queue["list_update_time"] or ""),
                    "count_comment": safe_int(queue["list_comment_count"]),
                },
                source=str(queue["source"] or "lists"),
                commit=False,
            )
        now = now_text()
        list_count = (
            safe_int(queue["list_comment_count"])
            if observed_in_list
            else None
        )
        self.conn.execute(
            """
            update posts
            set source_state='deleted_or_unavailable',
                source_state_changed_at=case
                    when source_state='deleted_or_unavailable'
                    then source_state_changed_at
                    else ?
                end,
                source_state_reason=?,
                source_observed_at=?,
                comment_count=case when ? is null then comment_count else ? end,
                updated_at=?
            where id=?
            """,
            (now, str(reason or "not_found"), now, list_count, list_count, now, post_id),
        )
        if commit:
            self.conn.commit()
        return True

    def migrate_crawler_queue_observations(self, commit: bool = True) -> dict:
        """One-time repair for queue rows created before observation tracking."""
        if not self._table_exists("posts") or not self._table_exists("crawler_queue"):
            return {}
        self.conn.execute(
            """
            create table if not exists crawl_state (
                key text primary key,
                value text not null,
                updated_at text not null
            )
            """
        )
        migration_key = "crawler_queue_observation_state_v1"
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        now = now_text()
        seeded = self.conn.execute(
            """
            update crawler_queue
            set last_attempt_list_comment_count=list_comment_count,
                last_attempt_list_update_time=list_update_time,
                same_observation_attempts=case
                    when attempts >= 2 then 2
                    when attempts > 0 then attempts
                    else 0
                end
            where attempts > 0
              and last_attempt_list_comment_count is null
            """
        ).rowcount
        stale = self.conn.execute(
            """
            select count(*)
            from crawler_queue q
            join posts p on p.id=q.post_id
            where q.priority=0
              and q.attempts > 0
              and coalesce(p.crawl_status,'full')='full'
              and coalesce(q.list_comment_count,0) > coalesce(p.comment_count,0)
            """
        ).fetchone()[0]
        self.conn.execute(
            """
            update crawler_queue
            set status=case when attempts >= 2 then 'deferred' else 'pending' end,
                db_comment_count=(
                    select p.comment_count from posts p
                    where p.id=crawler_queue.post_id
                ),
                last_detail_comment_count=(
                    select p.comment_count from posts p
                    where p.id=crawler_queue.post_id
                ),
                next_attempt_at='',
                last_error='legacy_list_detail_gap',
                updated_at=?
            where priority=0
              and attempts > 0
              and exists(
                  select 1 from posts p
                  where p.id=crawler_queue.post_id
                    and coalesce(p.crawl_status,'full')='full'
                    and coalesce(crawler_queue.list_comment_count,0)
                        > coalesce(p.comment_count,0)
              )
            """,
            (now,),
        )
        deferred = self.conn.execute(
            """
            select count(*) from crawler_queue
            where status='deferred' and last_error='legacy_list_detail_gap'
            """
        ).fetchone()[0]
        result = {
            "seeded": max(0, int(seeded or 0)),
            "stale_gaps": safe_int(stale),
            "deferred": safe_int(deferred),
        }
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (migration_key, "1", now),
        )
        if commit:
            self.conn.commit()
        return result if any(result.values()) else {}

    def migrate_crawler_queue_terminal_states(self, commit: bool = True) -> dict:
        """One-time normalization of terminal states written by the old worker."""
        if not self._table_exists("crawler_queue"):
            return {}
        self.conn.execute(
            """
            create table if not exists crawl_state (
                key text primary key,
                value text not null,
                updated_at text not null
            )
            """
        )
        migration_key = "crawler_queue_terminal_state_v2"
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        now = now_text()
        normalized = self.conn.execute(
            """
            update crawler_queue
            set status='skipped', updated_at=?
            where status='failed'
              and last_error in ('not_found','foreign_or_invalid')
            """,
            (now,),
        ).rowcount
        requeued = self.conn.execute(
            """
            update crawler_queue
            set status='pending', next_attempt_at='', updated_at=?
            where status='failed'
              and attempts < 3
              and last_error not like 'suspicious_payload:%'
            """,
            (now,),
        ).rowcount
        result = {
            "normalized_skipped": max(0, int(normalized or 0)),
            "requeued_transient": max(0, int(requeued or 0)),
        }
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (migration_key, "1", now),
        )
        if commit:
            self.conn.commit()
        return result if any(result.values()) else {}

    def migrate_crawler_partial_payload_retries(
        self,
        commit: bool = True,
    ) -> dict:
        """Give rows rejected by the destructive old policy one merge attempt."""
        if not self._table_exists("crawler_queue"):
            return {}
        migration_key = "crawler_partial_payload_retry_v1"
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        now = now_text()
        suspicious = self.conn.execute(
            """
            update crawler_queue
            set status='pending', next_attempt_at='',
                same_observation_attempts=0, updated_at=?
            where status='failed'
              and last_error like 'suspicious_payload:%'
            """,
            (now,),
        ).rowcount
        legacy_gaps = self.conn.execute(
            """
            update crawler_queue
            set status='pending', next_attempt_at='',
                same_observation_attempts=0, updated_at=?
            where status='deferred'
              and last_error='legacy_list_detail_gap'
            """,
            (now,),
        ).rowcount
        result = {
            "suspicious": max(0, int(suspicious or 0)),
            "legacy_gaps": max(0, int(legacy_gaps or 0)),
        }
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (
                migration_key,
                json.dumps(result, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        if commit:
            self.conn.commit()
        return result if any(result.values()) else {}

    def migrate_crawler_comment_row_gaps(
        self,
        commit: bool = True,
        *,
        migration_key: str = "crawler_comment_row_gap_v1",
        mark_partial: bool = False,
    ) -> dict:
        """Queue posts whose declared comments exceed saved comment rows."""
        if not all(
            self._table_exists(name)
            for name in ("posts", "comments", "crawler_queue")
        ):
            return {}
        self.conn.execute(
            """
            create table if not exists crawl_state (
                key text primary key,
                value text not null,
                updated_at text not null
            )
            """
        )
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        rows = self.conn.execute(
            """
            with saved as (
                select post_id, count(*) as actual_count
                from comments
                group by post_id
            )
            select p.id, p.create_time, p.comment_count,
                   p.list_update_time,
                   coalesce(saved.actual_count, 0) as actual_count
            from posts p
            left join saved on saved.post_id=p.id
            where coalesce(p.crawl_status, 'full')='full'
              and coalesce(p.comment_count, 0)
                  > coalesce(saved.actual_count, 0)
            order by cast(p.id as integer)
            """
        ).fetchall()
        now = now_text()
        inserted = requeued = marked_partial = 0
        for row in rows:
            if mark_partial:
                marked_partial += max(
                    0,
                    int(
                        self.conn.execute(
                            """
                            update posts
                            set crawl_status='partial'
                            where id=? and coalesce(crawl_status, 'full')='full'
                            """,
                            (str(row["id"]),),
                        ).rowcount
                        or 0
                    ),
                )
            existing = self.conn.execute(
                "select source,reason,status,task_type from crawler_queue where post_id=?",
                (str(row["id"]),),
            ).fetchone()
            if existing is None:
                task_type = self._queue_task_type_for_post(
                    str(row["id"]), TASK_ID_FOLLOWUP, ""
                )
                self.conn.execute(
                    """
                    insert into crawler_queue(
                        post_id, source, priority, list_create_time,
                        list_update_time, list_comment_count, db_comment_count,
                        status, reason, attempts, last_error,
                        last_attempt_list_comment_count,
                        last_attempt_list_update_time, last_detail_comment_count,
                        same_observation_attempts, next_attempt_at,
                        task_type, created_at, updated_at
                    ) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        str(row["id"]),
                        "local_audit",
                        35,
                        str(row["create_time"] or ""),
                        str(row["list_update_time"] or row["create_time"] or ""),
                        safe_int(row["comment_count"]),
                        safe_int(row["actual_count"]),
                        "pending",
                        "comment_rows_incomplete",
                        0,
                        "",
                        None,
                        "",
                        safe_int(row["actual_count"]),
                        0,
                        "",
                        task_type,
                        now,
                        now,
                    ),
                )
                inserted += 1
                continue
            sources = set(filter(None, str(existing["source"] or "").split(",")))
            sources.add("local_audit")
            reasons = set(filter(None, str(existing["reason"] or "").split("|")))
            reasons.add("comment_rows_incomplete")
            task_type = self._queue_task_type_for_post(
                str(row["id"]),
                TASK_ID_FOLLOWUP,
                str(existing["task_type"] or ""),
            )
            if str(existing["status"] or "") != "pending":
                requeued += 1
            self.conn.execute(
                """
                update crawler_queue
                set source=?, priority=min(priority, 35),
                    list_create_time=?, list_update_time=?,
                    list_comment_count=?, db_comment_count=?,
                    status='pending', reason=?, task_type=?, last_error='',
                    last_attempt_list_comment_count=null,
                    last_attempt_list_update_time='',
                    last_detail_comment_count=?,
                    same_observation_attempts=0, next_attempt_at='',
                    claim_owner='', claim_lane_id='', claim_token='',
                    claim_started_at='', claim_until='',
                    updated_at=?
                where post_id=?
                """,
                (
                    ",".join(sorted(sources)),
                    str(row["create_time"] or ""),
                    str(row["list_update_time"] or row["create_time"] or ""),
                    safe_int(row["comment_count"]),
                    safe_int(row["actual_count"]),
                    "|".join(sorted(reasons)),
                    task_type,
                    safe_int(row["actual_count"]),
                    now,
                    str(row["id"]),
                ),
            )
        result = {
            "candidates": len(rows),
            "inserted": inserted,
            "requeued": requeued,
        }
        if mark_partial:
            result["marked_partial"] = marked_partial
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (migration_key, "1", now),
        )
        if commit:
            self.conn.commit()
        return result if any(result.values()) else {}

    def migrate_partial_comment_row_gaps(self, commit: bool = True) -> dict:
        """Requeue partial posts still marked done while rows are missing."""
        if not all(
            self._table_exists(name)
            for name in ("posts", "comments", "crawler_queue")
        ):
            return {}
        migration_key = "crawler_partial_comment_gap_v3"
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        rows = self.conn.execute(
            """
            with saved as (
                select post_id, count(*) as actual_count
                from comments
                group by post_id
            )
            select p.id, p.create_time, p.list_update_time, p.comment_count,
                   coalesce(saved.actual_count, 0) as actual_count,
                   q.source, q.reason, q.task_type
            from posts p
            join crawler_queue q on q.post_id=p.id
            left join saved on saved.post_id=p.id
            where p.crawl_status='partial'
              and q.status='done'
              and coalesce(p.comment_count, 0)
                  > coalesce(saved.actual_count, 0)
            order by cast(p.id as integer)
            """
        ).fetchall()
        now = now_text()
        for row in rows:
            sources = set(filter(None, str(row["source"] or "").split(",")))
            sources.add("local_audit")
            reasons = set(filter(None, str(row["reason"] or "").split("|")))
            reasons.add("comment_rows_incomplete")
            task_type = self._queue_task_type_for_post(
                str(row["id"]),
                TASK_ID_FOLLOWUP,
                str(row["task_type"] or ""),
            )
            self.conn.execute(
                """
                update crawler_queue
                set source=?, priority=min(priority, 35),
                    list_create_time=?, list_update_time=?,
                    list_comment_count=?, db_comment_count=?,
                    status='pending', reason=?, task_type=?, last_error='',
                    last_attempt_list_comment_count=null,
                    last_attempt_list_update_time='',
                    last_detail_comment_count=?,
                    same_observation_attempts=0, next_attempt_at='',
                    claim_owner='', claim_lane_id='', claim_token='',
                    claim_started_at='', claim_until='', updated_at=?
                where post_id=? and status='done'
                """,
                (
                    ",".join(sorted(sources)),
                    str(row["create_time"] or ""),
                    str(row["list_update_time"] or row["create_time"] or ""),
                    safe_int(row["comment_count"]),
                    safe_int(row["actual_count"]),
                    "|".join(sorted(reasons)),
                    task_type,
                    safe_int(row["actual_count"]),
                    now,
                    str(row["id"]),
                ),
            )
        result = {"candidates": len(rows), "requeued": len(rows)}
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (migration_key, "1", now),
        )
        if commit:
            self.conn.commit()
        return result if any(result.values()) else {}

    def migrate_crawler_comment_row_gap_priorities(
        self,
        commit: bool = True,
    ) -> dict:
        """Move no-yield local audits behind known list/detail coverage."""
        if not self._table_exists("crawler_queue"):
            return {}
        migration_key = "crawler_comment_row_gap_priority_v2"
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        now = now_text()
        rebalanced = self.conn.execute(
            """
            update crawler_queue
            set priority=case
                    when reason like '%comment_changed%' then 0
                    when reason like '%new_post%' then 10
                    when reason like '%active_missing%' then 20
                    else 35
                end,
                updated_at=?
            where status='pending'
              and priority=5
              and reason like '%comment_rows_incomplete%'
            """,
            (now,),
        ).rowcount
        result = {"rebalanced": max(0, int(rebalanced or 0))}
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (migration_key, "1", now),
        )
        if commit:
            self.conn.commit()
        return result if any(result.values()) else {}

    def ensure_crawler_run_history(self, commit: bool = True) -> None:
        self.conn.execute(
            """
            create table if not exists crawler_run_history (
                run_id integer primary key autoincrement,
                command text not null,
                started_at text not null,
                finished_at text not null,
                source_calls integer not null,
                seen integer not null,
                selected integer not null,
                written integer not null,
                queue_inserted integer not null,
                queue_reopened integer not null,
                queue_updated integer not null,
                completed_details integer not null,
                refreshed_details integer not null,
                new_comment_rows integer not null,
                comment_row_delta integer not null,
                misses integer not null,
                errors integer not null,
                rate_limited integer not null,
                stats_json text not null
            )
            """
        )
        self.conn.execute(
            """
            create index if not exists idx_crawler_run_finished
            on crawler_run_history(finished_at, command)
            """
        )
        if commit:
            self.conn.commit()

    def ensure_crawler_quarantine(self, commit: bool = True) -> None:
        self.conn.execute(
            """
            create table if not exists crawler_quarantine_posts (
                post_id text primary key,
                reason text not null,
                target_post_id text not null,
                payload_json text not null,
                quarantined_at text not null
            )
            """
        )
        if commit:
            self.conn.commit()

    def migrate_invalid_zero_post(self, commit: bool = True) -> dict:
        """Quarantine the known import row whose body is duplicate comment JSON."""
        migration_key = "crawler_invalid_zero_post_v1"
        if not self._table_exists("posts") or not self._table_exists("comments"):
            return {}
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        invalid = self.conn.execute("select * from posts where id='0'").fetchone()
        if invalid is None:
            return {}
        try:
            comments = json.loads(str(invalid["content"] or ""))
        except (TypeError, ValueError):
            return {}
        if not isinstance(comments, list) or not comments:
            return {}
        article_ids = {
            str(item.get("article_id") or "")
            for item in comments
            if isinstance(item, dict)
        }
        if len(article_ids) != 1:
            return {}
        target_post_id = next(iter(article_ids))
        if safe_int(target_post_id) <= 0:
            return {}
        if self.conn.execute(
            "select 1 from posts where id=?",
            (target_post_id,),
        ).fetchone() is None:
            return {}
        flattened = flatten_comments(target_post_id, comments, now_text())
        comment_ids = {
            str(row["comment_id"])
            for row in flattened
            if str(row["comment_id"] or "")
        }
        if not comment_ids:
            return {}
        placeholders = ",".join("?" for _ in comment_ids)
        stored_ids = {
            str(row["comment_id"])
            for row in self.conn.execute(
                f"""
                select distinct comment_id from comments
                where post_id=? and comment_id in ({placeholders})
                """,
                (target_post_id, *sorted(comment_ids)),
            )
        }
        if stored_ids != comment_ids:
            return {}
        if self.conn.execute(
            "select 1 from comments where post_id='0' limit 1"
        ).fetchone():
            return {}
        if self.conn.execute(
            "select 1 from crawler_queue where post_id='0'"
        ).fetchone():
            return {}

        quarantined_at = now_text()
        self.ensure_crawler_quarantine(commit=False)
        self.conn.execute(
            """
            insert into crawler_quarantine_posts(
                post_id,reason,target_post_id,payload_json,quarantined_at
            ) values (?,?,?,?,?)
            on conflict(post_id) do update set
                reason=excluded.reason,
                target_post_id=excluded.target_post_id,
                payload_json=excluded.payload_json,
                quarantined_at=excluded.quarantined_at
            """,
            (
                "0",
                "invalid_import_duplicate_comment_json",
                target_post_id,
                json.dumps(dict(invalid), ensure_ascii=False, sort_keys=True),
                quarantined_at,
            ),
        )
        self.refresh_search_index("0", "", [], commit=False)
        self.refresh_bigram_index("0", "", [], commit=False)
        self.refresh_symbol_index("0", "", [], commit=False)
        self.conn.execute("delete from posts where id='0'")
        result = {
            "post_id": "0",
            "target_post_id": target_post_id,
            "duplicate_comments": len(comment_ids),
        }
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (
                migration_key,
                json.dumps(result, ensure_ascii=False, sort_keys=True),
                quarantined_at,
            ),
        )
        if commit:
            self.conn.commit()
        return result

    def migrate_empty_content_audit(self, commit: bool = True) -> dict:
        """Queue text-empty historical rows without assuming they are corrupt."""
        migration_key = "crawler_empty_content_audit_v1"
        if not self._table_exists("posts"):
            return {}
        if self.conn.execute(
            "select 1 from crawl_state where key=?",
            (migration_key,),
        ).fetchone():
            return {}
        rows = self.conn.execute(
            """
            select id,create_time,list_update_time,comment_count
            from posts
            where id!='0'
              and crawl_status='full'
              and trim(coalesce(content,''))=''
              and trim(coalesce(media_json,'{}')) in ('', '{}')
            order by create_time desc,cast(id as integer) desc
            """
        ).fetchall()
        actions = {"inserted": 0, "reopened": 0, "updated": 0, "unchanged": 0}
        for index, row in enumerate(rows):
            action = self.enqueue_crawler_candidate(
                post_id=str(row["id"]),
                source="local_audit",
                priority=5 if index < 4 else 35,
                list_create_time=str(row["create_time"] or ""),
                list_update_time=str(
                    row["list_update_time"] or row["create_time"] or ""
                ),
                list_comment_count=safe_int(row["comment_count"]),
                db_comment_count=safe_int(row["comment_count"]),
                reason="empty_content_audit",
                commit=False,
            )
            actions[action] += 1
        result = {
            "candidates": len(rows),
            "sample_priority": min(4, len(rows)),
            **actions,
        }
        self.conn.execute(
            "insert into crawl_state(key,value,updated_at) values (?,?,?)",
            (
                migration_key,
                json.dumps(result, ensure_ascii=False, sort_keys=True),
                now_text(),
            ),
        )
        if commit:
            self.conn.commit()
        return result if rows else {}

    def record_crawler_run(
        self,
        *,
        command: str,
        stats: dict,
        started_at: str,
        commit: bool = True,
    ) -> None:
        self.ensure_crawler_run_history(commit=False)
        cursor = self.conn.execute(
            """
            insert into crawler_run_history(
                command,started_at,finished_at,source_calls,seen,selected,
                written,queue_inserted,queue_reopened,queue_updated,
                completed_details,refreshed_details,new_comment_rows,
                comment_row_delta,misses,errors,rate_limited,stats_json
            ) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                str(command),
                str(started_at),
                datetime.now(timezone(timedelta(hours=8))).isoformat(),
                safe_int(stats.get("source_calls")),
                safe_int(stats.get("seen", stats.get("sampled", 0))),
                safe_int(stats.get("selected", stats.get("queued", 0))),
                safe_int(stats.get("written", stats.get("saved", 0))),
                safe_int(stats.get("queue_inserted")),
                safe_int(stats.get("queue_reopened")),
                safe_int(stats.get("queue_updated")),
                safe_int(stats.get("completed_details")),
                safe_int(stats.get("refreshed_details")),
                safe_int(stats.get("new_comment_rows")),
                safe_int(stats.get("comment_row_delta")),
                safe_int(stats.get("misses", stats.get("missing", 0))),
                safe_int(stats.get("errors")),
                int(bool(stats.get("rate_limited"))),
                json.dumps(stats, ensure_ascii=False, sort_keys=True),
            ),
        )
        snapshot = record_crawler_pool_snapshot(
            self.conn,
            metrics_path=metrics_path_for_db(self.db_path),
            source_run_id=int(cursor.lastrowid),
            source_command=str(command),
            source_lane_id=str(stats.get("lane_id") or ""),
            sample_kind="run",
            method="exact",
            stats=stats,
        )
        print(
            format_crawler_pool_snapshot_log(
                snapshot,
                source=str(command),
                lane=str(stats.get("lane_id") or ""),
            ),
            flush=True,
        )
        if commit:
            self.conn.commit()

    def upsert_post(
        self, post: dict, comments: list[dict] | None = None, commit: bool = True
    ) -> None:
        updated_at = now_text()
        post_id = str(post.get("id") or "")
        if not post_id:
            raise ValueError("post id is required")

        existing_meta = {}
        if {"list_update_time", "list_source"}.issubset(self._post_columns):
            selected_meta = ["list_update_time", "list_source"]
            if "media_json" in self._post_columns:
                selected_meta.append("media_json")
            if "source_state" in self._post_columns:
                selected_meta.extend(["source_state", "source_state_changed_at"])
            row = self.conn.execute(
                f"select {','.join(selected_meta)} from posts where id=?",
                (post_id,),
            ).fetchone()
            if row is not None:
                existing_meta = {
                    "list_update_time": str(row["list_update_time"] or ""),
                    "list_source": str(row["list_source"] or ""),
                }
                if "media_json" in row.keys():
                    existing_meta["media_json"] = str(row["media_json"] or "{}")
                if "source_state" in row.keys():
                    existing_meta["source_state"] = str(
                        row["source_state"] or "available"
                    )
                    existing_meta["source_state_changed_at"] = str(
                        row["source_state_changed_at"] or ""
                    )

        values = {
            "id": post_id,
            "content": str(post.get("content") or ""),
            "media_json": str(
                post.get("media_json")
                if "media_json" in post
                else existing_meta.get("media_json") or "{}"
            ),
            "category_name": str(post.get("category_name") or post.get("category") or ""),
            "user_name": str(post.get("user_name") or post.get("user") or ""),
            "show_user_id": str(post.get("show_user_id") or ""),
            "real_user_id": str(post.get("real_user_id") or "0"),
            "create_time": str(post.get("create_time") or post.get("time") or ""),
            "comment_count": safe_int(post.get("comment_count", post.get("comments", 0))),
            "star_count": safe_int(post.get("star_count", post.get("stars", 0))),
            "trace_count": safe_int(post.get("trace_count", post.get("trace", 0))),
            "updated_at": updated_at,
        }
        values.update(
            {
                key: value
                for key, value in {
                    "show_user_head": str(post.get("show_user_head") or ""),
                    "views": safe_int(post.get("views")),
                    "hot": safe_int(post.get("hot")),
                    "crawl_status": str(post.get("crawl_status") or "full"),
                    "list_update_time": str(
                        post.get("list_update_time")
                        or post.get("update_time")
                        or existing_meta.get("list_update_time")
                        or ""
                    ),
                    "list_source": str(
                        post.get("list_source") or existing_meta.get("list_source") or ""
                    ),
                    "source_state": "available",
                    "source_state_changed_at": (
                        updated_at
                        if existing_meta.get("source_state", "available")
                        != "available"
                        else existing_meta.get("source_state_changed_at", "")
                    ),
                    "source_state_reason": "",
                    "source_observed_at": updated_at,
                }.items()
                if key in self._post_columns
            }
        )

        columns = [col for col in values if col in self._post_columns]
        placeholders = ",".join("?" for _ in columns)
        update_sql = ",".join(f"{col}=excluded.{col}" for col in columns if col != "id")
        self.conn.execute(
            f"insert into posts({','.join(columns)}) values ({placeholders}) "
            f"on conflict(id) do update set {update_sql}",
            [values[col] for col in columns],
        )
        if comments is not None:
            self.replace_comments(
                post_id,
                comments,
                updated_at=updated_at,
                comment_count=values["comment_count"],
                commit=False,
            )
        self.refresh_search_index(post_id, values["content"], comments, commit=False)
        self.refresh_bigram_index(post_id, values["content"], comments, commit=False)
        self.refresh_symbol_index(post_id, values["content"], comments, commit=False)
        if commit:
            self.conn.commit()

    def merge_partial_post(
        self,
        post: dict,
        comments: list[dict],
        *,
        preserve_existing_content: bool = False,
        force_partial: bool = False,
        commit: bool = True,
    ) -> dict[str, int]:
        """Merge useful data from an incomplete detail without deleting rows."""
        post_id = str(post.get("id") or "")
        if not post_id:
            raise ValueError("partial post is missing id")
        existing = self.conn.execute(
            """
            select content,media_json,comment_count,crawl_status
            from posts where id=?
            """,
            (post_id,),
        ).fetchone()
        before_rows = safe_int(
            self.conn.execute(
                "select count(*) from comments where post_id=?",
                (post_id,),
            ).fetchone()[0]
        )
        merged_post = dict(post)
        if existing is not None and preserve_existing_content:
            merged_post["content"] = str(existing["content"] or "")
            merged_post["media_json"] = str(existing["media_json"] or "{}")
        merged_post["crawl_status"] = (
            "partial"
            if force_partial
            else (
                "full"
                if existing is not None
                and str(existing["crawl_status"] or "full") == "full"
                else "partial"
            )
        )
        merged_post["comment_count"] = max(
            safe_int(post.get("comment_count")),
            safe_int(existing["comment_count"]) if existing is not None else 0,
            before_rows,
        )
        self.upsert_post(merged_post, comments=None, commit=False)

        rows = flatten_comments(post_id, comments, now_text())
        if rows:
            columns = [
                col
                for col in [
                    "row_key",
                    "comment_id",
                    "post_id",
                    "parent_comment_id",
                    "detail",
                    "media_json",
                    "show_user_name",
                    "show_user_id",
                    "real_user_id",
                    "reply_show_user_name",
                    "reply_show_user_id",
                    "is_publisher",
                    "create_time",
                    "reply_comment_list",
                    "updated_at",
                ]
                if col in self._comment_columns
            ]
            placeholders = ",".join("?" for _ in columns)
            updates = ",".join(
                f"{column}=excluded.{column}"
                for column in columns
                if column != "row_key"
            )
            self.conn.executemany(
                f"""
                insert into comments({','.join(columns)})
                values ({placeholders})
                on conflict(row_key) do update set {updates}
                """,
                ([row[column] for column in columns] for row in rows),
            )

        after_rows = safe_int(
            self.conn.execute(
                "select count(*) from comments where post_id=?",
                (post_id,),
            ).fetchone()[0]
        )
        self.conn.execute(
            """
            update posts
            set comment_count=max(comment_count, ?), updated_at=?
            where id=?
            """,
            (after_rows, now_text(), post_id),
        )
        self.refresh_search_index(post_id, commit=False)
        self.refresh_bigram_index(post_id, commit=False)
        self.refresh_symbol_index(post_id, commit=False)
        if commit:
            self.conn.commit()
        return {
            "before_comment_rows": before_rows,
            "after_comment_rows": after_rows,
            "added_comment_rows": max(0, after_rows - before_rows),
            "returned_comment_rows": len(rows),
        }

    def upsert_list_stub(
        self,
        article: dict,
        *,
        source: str,
        commit: bool = True,
    ) -> bool:
        if not {"crawl_status", "source_state"}.issubset(self._post_columns):
            self.ensure_runtime_schema()
        post_id = str(article.get("id") or "")
        if not post_id:
            return False
        content = article_text(article)
        create_time = str(article.get("create_time") or article.get("show_create_time") or "")
        list_update_time = str(article.get("update_time") or create_time)
        now = now_text()
        values = {
            "id": post_id,
            "content": content,
            "media_json": extract_media_json(article),
            "category_name": str(article.get("category_name") or ""),
            "user_name": str(article.get("show_user_name") or article.get("user_name") or ""),
            "show_user_id": str(article.get("show_user_id") or ""),
            "show_user_head": str(
                article.get("show_user_head") or article.get("user_head") or ""
            ),
            "real_user_id": str(article.get("real_user_id") or "0"),
            "create_time": create_time,
            "comment_count": safe_int(
                article.get("comment_count", article.get("count_comment", 0))
            ),
            "star_count": safe_int(article.get("count_star", article.get("star_count", 0))),
            "trace_count": safe_int(article.get("count_trace", article.get("trace_count", 0))),
            "views": safe_int(article.get("views")),
            "hot": safe_int(article.get("hot")),
            "crawl_status": "list_only",
            "list_update_time": list_update_time,
            "list_source": source,
            "source_state": "available",
            "source_state_changed_at": "",
            "source_state_reason": "",
            "source_observed_at": now,
            "updated_at": now,
        }
        columns = [col for col in values if col in self._post_columns]
        existing = self.conn.execute(
            """
            select crawl_status, content, category_name, user_name,
                   show_user_id, real_user_id, create_time,
                   comment_count, star_count, trace_count,
                   list_update_time, list_source, media_json,
                   source_state, source_state_changed_at,
                   source_state_reason, source_observed_at
            from posts where id=?
            """,
            (post_id,),
        ).fetchone()
        if existing is None:
            placeholders = ",".join("?" for _ in columns)
            self.conn.execute(
                f"insert into posts({','.join(columns)}) values ({placeholders})",
                [values[col] for col in columns],
            )
            self.refresh_search_index(post_id, content, [], commit=False)
            self.refresh_bigram_index(post_id, content, [], commit=False)
            changed = True
        else:
            status = str(existing["crawl_status"] or "full")
            actual_comment_count = safe_int(
                self.conn.execute(
                    "select count(*) from comments where post_id=?",
                    (post_id,),
                ).fetchone()[0]
            )
            if status == "full":
                existing_media = str(existing["media_json"] or "{}")
                promoted_media = (
                    values["media_json"]
                    if existing_media in {"", "{}"}
                    else existing_media
                )
                metadata_changed = any(
                    (
                        existing_media != promoted_media,
                        safe_int(existing["comment_count"]) != values["comment_count"],
                        safe_int(existing["star_count"]) != values["star_count"],
                        safe_int(existing["trace_count"]) != values["trace_count"],
                        str(existing["list_update_time"] or "") != list_update_time,
                        str(existing["list_source"] or "") != source,
                        str(existing["source_state"] or "available") != "available",
                    )
                )
                self.conn.execute(
                    """
                    update posts
                    set media_json=?, comment_count=?, star_count=?, trace_count=?,
                        list_update_time=?, list_source=?,
                        crawl_status=?, source_state='available',
                        source_state_changed_at=case
                            when source_state='available'
                            then source_state_changed_at else ? end,
                        source_state_reason='', source_observed_at=?,
                        updated_at=case when ? then ? else updated_at end
                    where id=?
                    """,
                    (
                        promoted_media,
                        values["comment_count"],
                        values["star_count"],
                        values["trace_count"],
                        list_update_time,
                        source,
                        (
                            "partial"
                            if values["comment_count"] > actual_comment_count
                            else "full"
                        ),
                        now,
                        now,
                        metadata_changed,
                        now,
                        post_id,
                    ),
                )
                changed = False
            else:
                content_changed = str(existing["content"] or "") != content
                metadata_changed = any(
                    (
                        content_changed,
                        str(existing["media_json"] or "{}") != values["media_json"],
                        str(existing["category_name"] or "") != values["category_name"],
                        str(existing["user_name"] or "") != values["user_name"],
                        str(existing["show_user_id"] or "") != values["show_user_id"],
                        str(existing["real_user_id"] or "") != values["real_user_id"],
                        str(existing["create_time"] or "") != create_time,
                        safe_int(existing["comment_count"]) != values["comment_count"],
                        safe_int(existing["star_count"]) != values["star_count"],
                        safe_int(existing["trace_count"]) != values["trace_count"],
                        str(existing["list_update_time"] or "") != list_update_time,
                        str(existing["list_source"] or "") != source,
                        str(existing["source_state"] or "available") != "available",
                    )
                )
                self.conn.execute(
                    """
                    update posts
                    set content=?, media_json=?, category_name=?, user_name=?,
                        show_user_id=?, real_user_id=?, create_time=?,
                        comment_count=?, star_count=?, trace_count=?,
                        crawl_status=?, list_update_time=?, list_source=?,
                        source_state='available',
                        source_state_changed_at=case
                            when source_state='available'
                            then source_state_changed_at else ? end,
                        source_state_reason='', source_observed_at=?,
                        updated_at=case when ? then ? else updated_at end
                    where id=?
                    """,
                    (
                        content,
                        values["media_json"],
                        values["category_name"],
                        values["user_name"],
                        values["show_user_id"],
                        values["real_user_id"],
                        create_time,
                        values["comment_count"],
                        values["star_count"],
                        values["trace_count"],
                        (
                            "partial"
                            if status == "partial"
                            or values["comment_count"] > actual_comment_count
                            else "list_only"
                        ),
                        list_update_time,
                        source,
                        now,
                        now,
                        metadata_changed,
                        now,
                        post_id,
                    ),
                )
                if content_changed:
                    self.refresh_search_index(post_id, content, [], commit=False)
                    self.refresh_bigram_index(post_id, content, [], commit=False)
                changed = metadata_changed
        if commit:
            self.conn.commit()
        return changed

    def replace_comments(
        self,
        post_id: str,
        comments: list[dict],
        updated_at: str | None = None,
        comment_count: int | None = None,
        commit: bool = True,
    ) -> None:
        updated_at = updated_at or now_text()
        rows = flatten_comments(post_id, comments, updated_at)
        self.conn.execute("delete from comments where post_id=?", (post_id,))
        if rows:
            columns = [
                col
                for col in [
                    "row_key",
                    "comment_id",
                    "post_id",
                    "parent_comment_id",
                    "detail",
                    "media_json",
                    "show_user_name",
                    "show_user_id",
                    "real_user_id",
                    "reply_show_user_name",
                    "reply_show_user_id",
                    "is_publisher",
                    "create_time",
                    "reply_comment_list",
                    "updated_at",
                ]
                if col in self._comment_columns
            ]
            placeholders = ",".join("?" for _ in columns)
            self.conn.executemany(
                f"insert into comments({','.join(columns)}) values ({placeholders})",
                ([row[col] for col in columns] for row in rows),
            )
        if comment_count is None:
            comment_count = len(rows)
        self.conn.execute(
            "update posts set comment_count=?, updated_at=? where id=?",
            (comment_count, updated_at, post_id),
        )
        if commit:
            self.conn.commit()

    def refresh_search_index(
        self,
        post_id: str,
        content: str | None = None,
        comments: list[dict] | None = None,
        commit: bool = True,
    ) -> None:
        if not self._has_search_index:
            return
        self.conn.execute("delete from search_index where post_id=?", (post_id,))
        if content is None:
            row = self.conn.execute("select content from posts where id=?", (post_id,)).fetchone()
            content = row[0] if row else ""
        if content:
            self.conn.execute(
                "insert into search_index(post_id, kind, body) values (?,?,?)",
                (post_id, "post", content),
            )
        if comments is None:
            rows = self.conn.execute(
                "select detail from comments where post_id=? and detail != ''", (post_id,)
            ).fetchall()
            bodies = [row[0] for row in rows]
        else:
            bodies = [
                row["detail"]
                for row in flatten_comments(post_id, comments, now_text())
                if row["detail"]
            ]
        self.conn.executemany(
            "insert into search_index(post_id, kind, body) values (?,?,?)",
            ((post_id, "comment", body) for body in bodies),
        )
        if commit:
            self.conn.commit()

    def refresh_bigram_index(
        self,
        post_id: str,
        content: str | None = None,
        comments: list[dict] | None = None,
        commit: bool = True,
    ) -> None:
        if not self._has_bigram_index:
            return

        row_ids = self.conn.execute(
            "select row_id from bigram.search_rows where post_id=?",
            (post_id,),
        ).fetchall()
        if row_ids:
            self.conn.executemany(
                "delete from bigram.search_bigram where rowid=?",
                ((row[0],) for row in row_ids),
            )
            self.conn.execute("delete from bigram.search_rows where post_id=?", (post_id,))

        if content is None:
            row = self.conn.execute("select content from posts where id=?", (post_id,)).fetchone()
            content = row[0] if row else ""
        if comments is None:
            rows = self.conn.execute(
                "select detail from comments where post_id=? and detail != ''",
                (post_id,),
            ).fetchall()
            comment_bodies = [row[0] for row in rows]
        else:
            comment_bodies = [
                row["detail"]
                for row in flatten_comments(post_id, comments, now_text())
                if row["detail"]
            ]

        bodies = []
        if content:
            bodies.append(("post", content))
        bodies.extend(("comment", body) for body in comment_bodies if body)
        for kind, body in bodies:
            cursor = self.conn.execute(
                "insert into bigram.search_rows(post_id, kind) values (?,?)",
                (post_id, kind),
            )
            self.conn.execute(
                "insert into bigram.search_bigram(rowid, tokens) values (?,?)",
                (cursor.lastrowid, bigram_tokens(body)),
            )
        if commit:
            self.conn.commit()

    def refresh_symbol_index(
        self,
        post_id: str,
        content: str | None = None,
        comments: list[dict] | None = None,
        commit: bool = True,
    ) -> None:
        if not self._has_symbol_index:
            return
        self.conn.execute("delete from symbol.symbol_rows where post_id=?", (post_id,))
        if content is None:
            row = self.conn.execute("select content from posts where id=?", (post_id,)).fetchone()
            content = row[0] if row else ""
        if comments is None:
            rows = self.conn.execute(
                "select detail from comments where post_id=? and detail != ''",
                (post_id,),
            ).fetchall()
            bodies = [("comment", row[0]) for row in rows]
        else:
            bodies = [
                ("comment", row["detail"])
                for row in flatten_comments(post_id, comments, now_text())
                if row["detail"]
            ]
        if content:
            bodies.insert(0, ("post", content))
        inserts = []
        for kind, body in bodies:
            inserts.extend(
                (token, post_id, kind, position)
                for position, token in enumerate(symbol_tokens(body or ""))
            )
        if inserts:
            self.conn.executemany(
                "insert into symbol.symbol_rows(token,post_id,kind,position) values (?,?,?,?)",
                inserts,
            )
        if commit:
            self.conn.commit()

    def get_post_counts(self, post_id: str) -> int | None:
        row = self.conn.execute(
            "select comment_count from posts where id=?",
            (str(post_id),),
        ).fetchone()
        if row is None:
            return None
        return safe_int(row[0])

    def get_post_crawl_snapshot(self, post_id: str) -> dict | None:
        columns = ["comment_count"]
        if "crawl_status" in self._post_columns:
            columns.append("crawl_status")
        if "media_json" in self._post_columns:
            columns.append("media_json")
        row = self.conn.execute(
            f"select {','.join(columns)} from posts where id=?",
            (str(post_id),),
        ).fetchone()
        if row is None:
            return None
        return {
            "comment_count": safe_int(row["comment_count"]),
            "crawl_status": str(row["crawl_status"] or "full")
            if "crawl_status" in row.keys()
            else "full",
            "media_json": str(row["media_json"] or "{}")
            if "media_json" in row.keys()
            else "{}",
        }

    def post_exists(self, post_id: str) -> bool:
        row = self.conn.execute(
            "select 1 from posts where id=?",
            (str(post_id),),
        ).fetchone()
        return row is not None

    def _queue_task_type_for_post(
        self,
        post_id: str,
        requested_task_type: str,
        existing_task_type: str = "",
    ) -> str:
        """Resolve a queue route without downgrading an ID-ledger post.

        ``crawler_queue`` is one row per post, so the current-ID route must
        win over historical work whenever the post is present in the ledger.
        Keeping an existing ``id_followup`` route is also safer for legacy
        rows that predate the ledger migration.
        """

        if self._table_exists("post_id_ledger"):
            known = self.conn.execute(
                "select 1 from post_id_ledger where post_id=? limit 1",
                (str(post_id),),
            ).fetchone()
            if known is not None:
                return TASK_ID_FOLLOWUP
        if existing_task_type == TASK_ID_FOLLOWUP:
            return TASK_ID_FOLLOWUP
        return requested_task_type or existing_task_type or TASK_ID_FOLLOWUP

    def enqueue_crawler_candidate(
        self,
        *,
        post_id: str,
        source: str,
        priority: int,
        list_create_time: str,
        list_update_time: str,
        list_comment_count: int,
        db_comment_count: int | None,
        reason: str,
        task_type: str | None = None,
        commit: bool = True,
    ) -> str:
        self.ensure_crawler_queue(commit=False)
        requested_task_type = (
            normalize_task_type(task_type)
            if task_type
            else ""
        )
        now = now_text()
        existing = self.conn.execute(
            """
            select source, priority, reason, status, list_create_time,
                   list_update_time, list_comment_count, db_comment_count,
                   last_attempt_list_comment_count,
                   last_attempt_list_update_time,
                   last_detail_comment_count,
                   same_observation_attempts, next_attempt_at, task_type
            from crawler_queue where post_id=?
            """,
            (str(post_id),),
        ).fetchone()
        existing_task_type = (
            str(existing["task_type"] or "") if existing is not None else ""
        )
        resolved_task_type = self._queue_task_type_for_post(
            str(post_id),
            requested_task_type,
            existing_task_type,
        )
        if existing is None:
            queue_order = safe_int(
                self.conn.execute(
                    "select coalesce(max(queue_order), 0) + 1 from crawler_queue"
                ).fetchone()[0]
            )
            self.conn.execute(
                """
                insert into crawler_queue(
                    post_id, queue_order, source, priority, list_create_time,
                    list_update_time, list_comment_count, db_comment_count,
                    status, reason, attempts, last_error,
                    last_attempt_list_comment_count,
                    last_attempt_list_update_time, last_detail_comment_count,
                    same_observation_attempts, next_attempt_at,
                    task_type,
                    created_at, updated_at
                ) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(post_id),
                    queue_order,
                    source,
                    priority,
                    list_create_time,
                    list_update_time,
                    list_comment_count,
                    db_comment_count,
                    "pending",
                    reason,
                    0,
                    "",
                    None,
                    "",
                    None,
                    0,
                    "",
                    resolved_task_type,
                    now,
                    now,
                ),
            )
            action = "inserted"
        else:
            sources = set(filter(None, str(existing["source"]).split(",")))
            sources.add(source)
            reasons = set(filter(None, str(existing["reason"]).split("|")))
            reasons.add(reason)
            old_status = str(existing["status"] or "")
            old_task_type = existing_task_type
            new_task_type = resolved_task_type
            status = old_status
            old_list_count = safe_int(existing["list_comment_count"])
            attempted_count = existing["last_attempt_list_comment_count"]
            attempted_update = str(existing["last_attempt_list_update_time"] or "")
            snapshot = self.get_post_crawl_snapshot(str(post_id))
            is_full = bool(snapshot and snapshot["crawl_status"] == "full")
            has_detail_snapshot = bool(
                snapshot and snapshot["crawl_status"] in {"full", "partial"}
            )
            current_db_count = (
                safe_int(snapshot["comment_count"])
                if snapshot is not None
                else safe_int(existing["db_comment_count"])
            )
            if not is_full and existing["last_detail_comment_count"] is not None:
                # A list stub's counter is not the number of comments saved by
                # the last detail attempt. Keep same-observation retry limits.
                current_db_count = safe_int(existing["last_detail_comment_count"])
            observed_count = old_list_count if attempted_count is None else safe_int(attempted_count)
            count_growth = (
                list_comment_count > observed_count
                and list_comment_count > current_db_count
            )
            never_attempted = attempted_count is None and not attempted_update
            incomplete_changed = (
                not has_detail_snapshot
                and (
                    list_comment_count != safe_int(attempted_count)
                    or (
                        bool(list_update_time)
                        and list_update_time > attempted_update
                    )
                )
            )
            reason_tokens = {
                token for token in str(reason or "").split("|") if token
            }
            has_new_evidence = (
                reason == "admin_selected"
                or "active_event" in reason_tokens
                or never_attempted
                or count_growth
                or incomplete_changed
            )
            if old_status in {"done", "skipped", "failed", "deferred"} and has_new_evidence:
                status = "pending"
            new_source = ",".join(sorted(sources))
            new_reason = "|".join(sorted(reasons))
            new_priority = min(safe_int(existing["priority"]), priority)
            new_create_time = (
                list_create_time if list_create_time else str(existing["list_create_time"] or "")
            )
            # For a full post, an update-time-only change is not detail evidence.
            # Keeping the previous timestamp also lets discovery count this as a
            # true no-op instead of extending list scans with metadata churn.
            if (
                has_detail_snapshot
                and list_comment_count == old_list_count
                and reason != "admin_selected"
            ):
                new_update_time = str(existing["list_update_time"] or "")
            else:
                new_update_time = (
                    list_update_time
                    if list_update_time
                    else str(existing["list_update_time"] or "")
                )
            unchanged = all(
                (
                    str(existing["source"] or "") == new_source,
                    safe_int(existing["priority"]) == new_priority,
                    str(existing["reason"] or "") == new_reason,
                    str(existing["status"] or "") == status,
                    old_task_type == new_task_type,
                    str(existing["list_create_time"] or "") == new_create_time,
                    str(existing["list_update_time"] or "") == new_update_time,
                    safe_int(existing["list_comment_count"]) == list_comment_count,
                    (existing["db_comment_count"] is None and db_comment_count is None)
                    or safe_int(existing["db_comment_count"]) == safe_int(db_comment_count),
                )
            )
            if unchanged:
                if commit:
                    self.conn.commit()
                return "unchanged"
            reopened = old_status != "pending" and status == "pending"
            reset_observation = has_new_evidence and (
                attempted_count is None
                or list_comment_count != safe_int(attempted_count)
                or str(list_update_time or "") != attempted_update
            )
            self.conn.execute(
                """
                update crawler_queue
                set source=?, priority=min(priority, ?),
                    list_create_time=?,
                    list_update_time=?,
                    list_comment_count=?, db_comment_count=?,
                    status=?, reason=?, task_type=?,
                    same_observation_attempts=case when ? then 0
                        else same_observation_attempts end,
                    next_attempt_at=case when ? then '' else next_attempt_at end,
                    last_error=case when ? then '' else last_error end,
                    updated_at=?
                where post_id=?
                """,
                (
                    new_source,
                    priority,
                    new_create_time,
                    new_update_time,
                    list_comment_count,
                    db_comment_count,
                    status,
                    new_reason,
                    new_task_type,
                    reset_observation,
                    reset_observation,
                    reset_observation,
                    now,
                    str(post_id),
                ),
            )
            action = "reopened" if reopened else "updated"
        if commit:
            self.conn.commit()
        return action

    def next_crawler_queue_items(
        self,
        limit: int,
        refresh_limit: int | None = None,
        fresh_coverage_after: str = "",
        task_type: str = "",
    ) -> list[sqlite3.Row]:
        self.ensure_crawler_queue()
        # ``ledger_state`` is created by the runtime schema migration, but a
        # few old/local databases call this queue method directly.  Ensure the
        # sidecar exists before reading the durable monitor cutover switch.
        ensure_ledger_schema(self.conn)
        monitor_filter, monitor_filter_params = self._monitor_queue_filter(task_type)
        phase_filter, phase_filter_params = self._pipeline_queue_filter(task_type)
        queue_filter = f"({phase_filter}) and ({monitor_filter})"
        queue_filter_params = (*phase_filter_params, *monitor_filter_params)
        limit = max(1, int(limit))
        now_bj = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        is_t1 = (
            "(coalesce(p.crawl_status, '') in ('full', 'partial') "
            "or (p.id is null and crawler_queue.priority = 0 "
            "and crawler_queue.db_comment_count is not null))"
        )
        is_t0 = f"(not {is_t1})"
        has_comments = "coalesce(crawler_queue.list_comment_count, 0) > 0"
        activity_time = (
            "coalesce(nullif(crawler_queue.list_update_time, ''), "
            "nullif(crawler_queue.list_create_time, ''), '')"
        )
        delta_expr = (
            "max(0, coalesce(crawler_queue.list_comment_count, 0) "
            "- coalesce(crawler_queue.db_comment_count, 0))"
        )
        effective_delta_t1 = (
            "max(0, coalesce(crawler_queue.list_comment_count, 0) - max("
            "coalesce(crawler_queue.db_comment_count, 0), "
            "case when coalesce(p.crawl_status, '') = 'partial' "
            "then coalesce(crawler_queue.last_attempt_list_comment_count, 0) "
            "else 0 end))"
        )
        cmts_expr = "min(50, max(0, coalesce(crawler_queue.list_comment_count, 0)))"
        age_hours_expr = (
            f"case when {activity_time} != '' "
            f"then max(0.0, (julianday('{now_bj}') - julianday({activity_time})) * 24.0) "
            "else 720.0 end"
        )
        score_t0 = (
            f"(({delta_expr}) * 3.0 + ({cmts_expr}) * 1.2 "
            f"+ 36.0 / (1.0 + ({age_hours_expr}) / 24.0) "
            f"+ 48.0 / (1.0 + ({age_hours_expr}) / 168.0))"
        )
        # Active T1 rows with genuine unprobed comment growth (effective_delta_t1 > 0)
        # always outrank stale partial retries whose phantom list-db gap has not grown
        # since last_attempt_list_comment_count (+1000 tier offset).
        score_t1 = (
            f"((case when ({effective_delta_t1}) > 0 then 1000.0 else 0.0 end) "
            f"+ ({effective_delta_t1}) * 4.0 + ({cmts_expr}) * 0.5 "
            f"+ 24.0 / (1.0 + ({age_hours_expr}) / 24.0))"
        )

        if refresh_limit is None:
            return self.conn.execute(
                f"""
            select crawler_queue.* from crawler_queue
            left join posts p on p.id = crawler_queue.post_id
            where crawler_queue.status='pending'
              and (crawler_queue.next_attempt_at='' or crawler_queue.next_attempt_at <= ?)
              and ({queue_filter})
            order by
                case
                    when crawler_queue.priority < 0 then 0
                    when {is_t0} and {has_comments} then 1
                    when {is_t0} then 2
                    else 3
                end asc,
                case
                    when crawler_queue.priority < 0 then crawler_queue.priority
                    else 0
                end asc,
                case
                    when {is_t0} then {score_t0}
                    else {score_t1}
                end desc,
                {activity_time} desc,
                coalesce(crawler_queue.queue_order, 2147483647) asc,
                cast(crawler_queue.post_id as integer) desc
            limit ?
            """,
                (now_text(), *queue_filter_params, limit),
            ).fetchall()

        selected: list[sqlite3.Row] = []
        selected_ids: set[str] = set()

        def append_lane(
            where: str,
            lane_limit: int,
            where_params: tuple[object, ...] = (),
            *,
            score_expr: str = score_t0,
        ) -> None:
            if lane_limit <= 0 or len(selected) >= limit:
                return
            params: list[object] = [now_text()]
            params.extend(queue_filter_params)
            params.extend(where_params)
            exclude = ""
            if selected_ids:
                placeholders = ",".join("?" for _ in selected_ids)
                exclude = f" and crawler_queue.post_id not in ({placeholders})"
                params.extend(sorted(selected_ids))
            params.append(min(lane_limit, limit - len(selected)))
            rows = self.conn.execute(
                f"""
                select crawler_queue.* from crawler_queue
                left join posts p on p.id = crawler_queue.post_id
                where crawler_queue.status='pending'
                  and (crawler_queue.next_attempt_at='' or crawler_queue.next_attempt_at <= ?)
                  and ({queue_filter})
                  and ({where})
                  {exclude}
                order by
                    case
                        when crawler_queue.priority < 0 then crawler_queue.priority
                        else 0
                    end asc,
                    {score_expr} desc,
                    {activity_time} desc,
                    coalesce(crawler_queue.queue_order, 2147483647) asc,
                    cast(crawler_queue.post_id as integer) desc
                limit ?
                """,
                params,
            ).fetchall()
            selected.extend(rows)
            selected_ids.update(str(row["post_id"]) for row in rows)

        # Tier ordering:
        #   Urgent (priority < 0)
        #   -> T0-fresh non-zero (never fetched info, <=72h, comments > 0)
        #   -> T0-backlog non-zero (never fetched info, >72h, comments > 0)
        #   -> T0-quiet (never fetched info, comments = 0)
        #   -> T1 (already full posts refreshing comments, scored by delta & recency)
        append_lane("crawler_queue.priority < 0", limit, score_expr=score_t0)
        if fresh_coverage_after:
            fresh_cond = (
                f"{is_t0} and {has_comments} "
                f"and coalesce(nullif(crawler_queue.list_create_time, ''), "
                f"nullif(crawler_queue.list_update_time, ''), '') >= ?"
            )
            append_lane(fresh_cond, limit, (fresh_coverage_after,), score_expr=score_t0)

        remaining = max(0, limit - len(selected))
        if remaining:
            quiet_available = bool(
                self.conn.execute(
                    f"""
                    select exists(
                        select 1 from crawler_queue
                        left join posts p on p.id = crawler_queue.post_id
                        where crawler_queue.status='pending'
                          and (crawler_queue.next_attempt_at='' or crawler_queue.next_attempt_at <= ?)
                          and ({queue_filter})
                          and {is_t0} and not ({has_comments})
                        )
                        """,
                    (now_text(), *queue_filter_params),
                ).fetchone()[0]
            )
            quiet_slot = 1 if quiet_available and remaining >= 3 else 0
            t1_cap = min(max(0, int(refresh_limit)), remaining // 4) if refresh_limit else 0
            t0_backlog_budget = max(0, remaining - quiet_slot - t1_cap)
            append_lane(f"{is_t0} and {has_comments}", t0_backlog_budget, score_expr=score_t0)
            append_lane(f"{is_t0} and not ({has_comments})", quiet_slot, score_expr=score_t0)
            append_lane(is_t1, t1_cap, score_expr=score_t1)

        # Fill any leftover slots: remaining T0 (non-zero then quiet), then T1.
        append_lane(f"{is_t0} and {has_comments}", limit, score_expr=score_t0)
        append_lane(f"{is_t0} and not ({has_comments})", limit, score_expr=score_t0)
        append_lane(is_t1, limit, score_expr=score_t1)
        return selected

    def _pipeline_queue_filter(
        self,
        task_type: str = "",
    ) -> tuple[str, tuple[object, ...]]:
        """Scope detail work to the current durable pipeline phase.

        ``list1_seed`` deliberately exposes no detail rows.  During
        ``detail_backfill`` only IDs tagged by the completed bootstrap list1
        cohort are eligible.  Monitoring returns to the normal shared queue;
        the older cutover filter then decides whether historical coverage is
        held back.
        """

        normalized_task = ""
        if task_type:
            normalized_task = normalize_task_type(task_type)
        filters: list[str] = []
        params: list[object] = []
        if normalized_task:
            filters.append("crawler_queue.task_type=?")
            params.append(normalized_task)
        if not self._table_exists("ledger_state"):
            return (" and ".join(filters) or "1=1", tuple(params))
        phase_row = self.conn.execute(
            "select value from ledger_state where key=?",
            ("crawler_pipeline_phase",),
        ).fetchone()
        phase = str(phase_row[0] if phase_row else "")
        if normalized_task == TASK_HISTORY_DETAIL:
            # Historical work must never reclaim a post that the ID ledger
            # already owns.  The enqueue/migration path routes normal active
            # rows to id_followup; this predicate also protects legacy rows
            # that were written before the route was made explicit.
            filters.append(
                "not exists("
                "select 1 from post_id_ledger l "
                "where l.post_id=crawler_queue.post_id"
                ")"
            )
        if phase == "list1_seed" and normalized_task != TASK_HISTORY_DETAIL:
            filters.append("0=1")
        elif phase == "detail_backfill" and normalized_task != TASK_HISTORY_DETAIL:
            filters.append("crawler_queue.task_type=?")
            params.append(TASK_ID_FOLLOWUP)
        return (" and ".join(filters) or "1=1", tuple(params))

    def _monitor_queue_filter(
        self,
        task_type: str = "",
    ) -> tuple[str, tuple[object, ...]]:
        """Return the durable cutover filter for normal coverage work.

        During monitor cutover, historical positive-priority coverage rows are
        intentionally left pending.  Priority 0 refreshes (new list2
        evidence) and rows appended after the cutover remain eligible.  This
        keeps the single de-duplicated queue while allowing monitoring to start
        before the historical bootstrap detail backlog is drained.
        """

        if not self._table_exists("ledger_state"):
            return "1=1", ()
        normalized_task = normalize_task_type(task_type) if task_type else ""
        phase_row = self.conn.execute(
            "select value from ledger_state where key=?",
            ("crawler_pipeline_phase",),
        ).fetchone()
        phase = str(phase_row[0] if phase_row else "")
        # The monitor cutoff is only a post-cutover current-coverage rule.
        # During bootstrap/list1/detail backfill all current rows are eligible,
        # and historical work remains independently drainable in every phase.
        if phase in {"bootstrap", "list1_seed", "detail_backfill"}:
            return "1=1", ()
        if normalized_task == TASK_HISTORY_DETAIL:
            return "1=1", ()
        paused = self.conn.execute(
            "select value from ledger_state where key=?",
            ("monitor_old_coverage_paused",),
        ).fetchone()
        cutoff_row = self.conn.execute(
            "select value from ledger_state where key=?",
            ("monitor_queue_order_cutoff",),
        ).fetchone()
        if str(paused[0] if paused else "") not in {"1", "true", "True"}:
            return "1=1", ()
        try:
            cutoff = int(str(cutoff_row[0] if cutoff_row else "0"))
        except (TypeError, ValueError):
            return "1=1", ()
        return "(priority <= 0 or coalesce(queue_order, 0) > ?)", (cutoff,)

    def recover_expired_crawler_queue_claims(
        self,
        *,
        now: str | None = None,
        commit: bool = True,
    ) -> int:
        """Return abandoned in-progress rows to the shared pending queue."""
        self.ensure_crawler_queue(commit=False)
        current = now or now_text()
        cursor = self.conn.execute(
            """
            update crawler_queue
            set status='pending',
                claim_owner='', claim_lane_id='', claim_token='',
                claim_started_at='', claim_until='',
                last_error=case
                    when last_error='' then 'claim_expired'
                    else last_error
                end,
                updated_at=?
            where status='in_progress'
              and (claim_until='' or claim_until <= ?)
            """,
            (current, current),
        )
        if commit:
            self.conn.commit()
        return int(cursor.rowcount or 0)

    def claim_crawler_queue_item(
        self,
        post_id: str,
        *,
        owner: str,
        lane_id: str = "",
        claim_ttl_seconds: int = 30 * 60,
        token: str = "",
        commit: bool = True,
    ) -> bool:
        """Atomically move one due pending row to ``in_progress``."""
        return (
            self.queue_repository.claim(
                post_id,
                owner=owner,
                lane_id=lane_id,
                claim_ttl_seconds=claim_ttl_seconds,
                token=token,
                commit=commit,
            )
            is not None
        )

    def set_crawler_queue_claim_lane(
        self,
        post_id: str,
        *,
        owner: str,
        lane_id: str,
        claim: QueueClaim | None = None,
        commit: bool = True,
    ) -> bool:
        """Persist the actual routed lane while a claim is active."""
        return self.queue_repository.set_claim_lane(
            post_id,
            owner=owner,
            lane_id=lane_id,
            claim=claim,
            commit=commit,
        )

    def crawler_queue_pending_snapshot(self) -> dict[str, int]:
        """Return mutually useful pending-lane counts for run-level deltas."""
        self.ensure_crawler_queue(commit=False)
        now = now_text()
        if self._table_exists("posts"):
            row = self.conn.execute(
                """
                select count(*) total,
                       sum(q.next_attempt_at='' or q.next_attempt_at <= ?) due,
                       sum(q.priority < 0) urgent,
                       sum(q.priority = 0) refresh,
                       sum(q.priority > 0 and q.priority < 40)
                           commented_coverage,
                       sum(q.priority >= 40) quiet_coverage,
                       sum(p.id is null) missing_post,
                       sum(coalesce(p.crawl_status,'')='list_only') list_only,
                       sum(coalesce(p.crawl_status,'')='full') full_post
                from crawler_queue q
                left join posts p on p.id=q.post_id
                where q.status='pending'
                """,
                (now,),
            ).fetchone()
        else:
            row = self.conn.execute(
                """
                select count(*) total,
                       sum(next_attempt_at='' or next_attempt_at <= ?) due,
                       sum(priority < 0) urgent,
                       sum(priority = 0) refresh,
                       sum(priority > 0 and priority < 40)
                           commented_coverage,
                       sum(priority >= 40) quiet_coverage,
                       count(*) missing_post,
                       0 list_only,
                       0 full_post
                from crawler_queue
                where status='pending'
                """,
                (now,),
            ).fetchone()
        return {
            key: safe_int(row[key])
            for key in (
                "total",
                "due",
                "urgent",
                "refresh",
                "commented_coverage",
                "quiet_coverage",
                "missing_post",
                "list_only",
                "full_post",
            )
        }

    def mark_crawler_queue_item(
        self,
        post_id: str,
        *,
        status: str,
        last_error: str = "",
        increment_attempts: bool = True,
        record_observation: bool = False,
        next_attempt_at: str = "",
        claim: QueueClaim | None = None,
        commit: bool = True,
    ) -> bool:
        return self.queue_repository.mark(
            post_id,
            status=status,
            last_error=last_error,
            increment_attempts=increment_attempts,
            record_observation=record_observation,
            next_attempt_at=next_attempt_at,
            claim=claim,
            commit=commit,
        )

    def finish_crawler_queue_detail(
        self,
        post_id: str,
        *,
        detail_comment_count: int,
        retry_delay_seconds: int,
        max_same_observation_attempts: int,
        accept_detail_count: bool = False,
        claim: QueueClaim | None = None,
        commit: bool = True,
    ) -> str:
        """Record the list observation consumed by a detail response."""
        return self.queue_repository.finish_detail(
            post_id,
            detail_comment_count=detail_comment_count,
            retry_delay_seconds=retry_delay_seconds,
            max_same_observation_attempts=max_same_observation_attempts,
            accept_detail_count=accept_detail_count,
            claim=claim,
            commit=commit,
        )

    def defer_crawler_queue_failure(
        self,
        post_id: str,
        *,
        last_error: str,
        retry_delay_seconds: int,
        max_same_observation_attempts: int,
        claim: QueueClaim | None = None,
        commit: bool = True,
    ) -> str:
        return self.queue_repository.defer_failure(
            post_id,
            last_error=last_error,
            retry_delay_seconds=retry_delay_seconds,
            max_same_observation_attempts=max_same_observation_attempts,
            claim=claim,
            commit=commit,
        )

    def set_state(self, key: str, value: str, commit: bool = True) -> None:
        for attempt in range(2):
            try:
                self.conn.execute(
                    "insert into crawl_state values (?,?,?) on conflict(key) do update set value=excluded.value, updated_at=excluded.updated_at",
                    (key, value, now_text()),
                )
                if commit:
                    self.conn.commit()
                return
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) or 0
                if attempt or (int(code) & 0xFF) not in {
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                }:
                    raise
                time.sleep(0.1)

    def latest_post_id(self) -> str | None:
        row = self.conn.execute(
            "select id from posts order by create_time desc, id desc limit 1"
        ).fetchone()
        return row[0] if row else None
