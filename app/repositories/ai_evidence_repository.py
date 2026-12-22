"""Read bounded, matching comment excerpts without identity metadata."""

from __future__ import annotations

import math
import re
import sqlite3
import threading
from pathlib import Path

from app.domain.ai_search import excerpt
from app.domain.search import bigram_query
from app.repositories.connections import connect_readonly


class AiEvidenceRepository:
    def __init__(self, posts_db: str | Path):
        self.posts_db = Path(posts_db)
        self._dataset_lock = threading.Lock()
        self._dataset_cache = None

    def dataset_info(self) -> dict:
        # All concurrent queries share one source timestamp scan. Invalidate on
        # database or WAL changes so a live writer cannot leave it stale.
        if not self.posts_db.exists():
            return {"latest_post_time": "", "scope": "saved historical user posts, not official/live data"}
        with self._dataset_lock:
            signature = []
            for path in (self.posts_db, Path(str(self.posts_db) + "-wal")):
                try:
                    stat = path.stat()
                    signature.append((stat.st_size, stat.st_mtime_ns))
                except FileNotFoundError:
                    signature.append(None)
            if self._dataset_cache and self._dataset_cache[0] == signature:
                return dict(self._dataset_cache[1])
            result = self._dataset_info_uncached()
            self._dataset_cache = (signature, result)
            return dict(result)

    def _dataset_info_uncached(self) -> dict:
        with connect_readonly(self.posts_db) as conn:
            columns = {row[1] for row in conn.execute("pragma table_info(posts)")}
            latest = conn.execute("select max(create_time) from posts").fetchone()[0] if "create_time" in columns else ""
        return {"latest_post_time": str(latest or ""), "scope": "saved historical user posts, not official/live data"}

    def anchor_candidates(self, question: str, bigram_db: Path | None) -> list[str]:
        """Recover existing literal phrases from unsegmented Chinese questions.

        Counts use the existing sidecar, never the benchmark or a subject list.
        The full original question still governs relevance and answerability.
        """
        if not bigram_db or not Path(bigram_db).exists():
            return []
        stopwords = set("的了呢吗呀啊哪什怎么何请问到底现在个想能可到里有是会在和与及或还都就也要被把给对从去来多多少几")
        runs = re.findall(r"[\u3400-\u9fff]{3,}", question)
        phrases = []
        for width in (4, 3):
            group = [
                run[i:i + width]
                for run in runs
                for i in range(len(run) - width + 1)
                if not stopwords.intersection(run[i:i + width])
            ]
            phrases.extend(list(dict.fromkeys(group))[:12])
        counts = {}
        try:
            with connect_readonly(self.posts_db, bigram_db) as conn:
                for phrase in phrases:
                    count = conn.execute(
                        "select count(distinct m.post_id) from bigram.search_bigram f "
                        "join bigram.search_rows m on m.row_id=f.rowid where f.tokens match ?",
                        (bigram_query(phrase),),
                    ).fetchone()[0]
                    if 0 < count < 50000:
                        counts[phrase] = count
        except sqlite3.Error:
            return []
        if not counts:
            return []
        ranked = sorted(counts, key=lambda phrase: len(phrase) ** 2 / math.log(2 + counts[phrase]), reverse=True)
        return ranked[:2]

    def post_engagement(self, post_ids: list[str]) -> dict[str, dict]:
        """Batch-load engagement counts (comment_count, star_count) for candidates."""
        if not post_ids or not self.posts_db.exists():
            return {}
        unique = list(dict.fromkeys(post_ids))
        result: dict[str, dict] = {}
        with connect_readonly(self.posts_db) as conn:
            columns = {row[1] for row in conn.execute("pragma table_info(posts)")}
            cmt_expr = "coalesce(comment_count, 0)" if "comment_count" in columns else "0"
            star_expr = "coalesce(star_count, 0)" if "star_count" in columns else "0"
            for start in range(0, len(unique), 200):
                batch = unique[start:start + 200]
                placeholders = ",".join("?" for _ in batch)
                for row in conn.execute(
                    f"select id, {cmt_expr} as cmt_cnt, {star_expr} as star_cnt "
                    f"from posts where id in ({placeholders})",
                    batch,
                ):
                    result[str(row["id"])] = {
                        "comment_count": int(row["cmt_cnt"] or 0),
                        "star_count": int(row["star_cnt"] or 0),
                    }
        return result

    def batch_snippet_comments(self, post_ids: list[str], terms: list[str],
                               per_post: int = 2, long_post_limit: int = 3,
                               engagement: dict[str, dict] | None = None) -> dict[str, list[dict]]:
        """Fast batch read of top short comments for browse-stage snippets.

        Normal threads (<=40 comments, ~99.3% of corpus) are fetched in batches.
        Long threads (>40 comments) use bounded per-post head(15) + tail(25) SQL queries
        so 1000-comment mega-threads never blow up SQLite scan IO.
        """
        if not post_ids or not self.posts_db.exists():
            return {}
        unique = list(dict.fromkeys(post_ids))
        clean_terms = [t.casefold() for t in dict.fromkeys(terms) if t][:24]
        eng = engagement or {}
        normal_ids = [pid for pid in unique if eng.get(pid, {}).get("comment_count", 0) <= 40]
        long_ids = [pid for pid in unique if eng.get(pid, {}).get("comment_count", 0) > 40]

        grouped: dict[str, list[sqlite3.Row]] = {}
        with connect_readonly(self.posts_db) as conn:
            for start in range(0, len(normal_ids), 100):
                batch = normal_ids[start:start + 100]
                placeholders = ",".join("?" for _ in batch)
                for row in conn.execute(
                    f"select post_id, comment_id, parent_comment_id, detail, create_time "
                    f"from comments where post_id in ({placeholders}) "
                    f"order by post_id, create_time asc",
                    batch,
                ):
                    pid = str(row["post_id"])
                    bucket = grouped.setdefault(pid, [])
                    if len(bucket) < 40:
                        bucket.append(row)
            for pid in long_ids:
                head = conn.execute(
                    "select post_id, comment_id, parent_comment_id, detail, create_time "
                    "from comments where post_id=? order by create_time asc limit 15",
                    (pid,),
                ).fetchall()
                tail = conn.execute(
                    "select post_id, comment_id, parent_comment_id, detail, create_time "
                    "from comments where post_id=? order by create_time desc limit 25",
                    (pid,),
                ).fetchall()
                seen_cid: set[str] = set()
                merged = []
                for row in (*head, *reversed(tail)):
                    cid = str(row["comment_id"] or "")
                    if cid not in seen_cid:
                        seen_cid.add(cid)
                        merged.append(row)
                if merged:
                    grouped[pid] = merged

        boilerplate = {"谢谢", "谢谢！", "好的谢谢！", "谢谢你", "谢", "蹲", "蹲蹲", "同问", "顶", "dd", "+1"}
        out: dict[str, list[dict]] = {}
        for pid, rows in grouped.items():
            total_in_thread = max(len(rows), int(eng.get(pid, {}).get("comment_count", 0)))

            def score(row):
                text = str(row["detail"] or "").strip()
                low = text.casefold()
                hits = sum(term in low for term in clean_terms)
                informative = bool(re.search(r"\d|[一二三四五六七八九十]点|元|块|层|楼|可以|不用|不能|需要|建议", text))
                generic = text in boilerplate or len(text) <= 1
                return (hits * 3 + informative * 2 - generic * 10, str(row["create_time"] or ""))

            k = long_post_limit if total_in_thread > 10 else per_post
            selected = sorted(rows, key=score, reverse=True)[:k]
            out[pid] = [
                {
                    "id": str(row["comment_id"] or ""),
                    "parent_id": str(row["parent_comment_id"] or ""),
                    "content": excerpt(row["detail"], terms, 70),
                    "time": str(row["create_time"] or ""),
                    "parent_content": "",
                }
                for row in selected
                if str(row["detail"] or "").strip()
            ]
        return out

    def comments(self, post_id: str, terms: list[str], limit: int = 8) -> list[dict]:
        if not self.posts_db.exists():
            return []
        terms = list(dict.fromkeys(terms))[:24]
        with connect_readonly(self.posts_db) as conn:
            # Keep short answers even when the subject appears only in the post.
            # Prefer direct matches before the bounded per-thread scan, rather
            # than throwing away all replies without a repeated query keyword.
            order = " + ".join("(instr(lower(detail), lower(?)) > 0)" for _ in terms) or "0"
            rows = conn.execute(
                f"select comment_id, parent_comment_id, detail, create_time from comments "
                f"where post_id=? order by ({order}) desc, create_time desc, row_key limit 300",
                [post_id, *terms],
            ).fetchall()
            by_id = {str(row["comment_id"]): row for row in rows}
            parent_ids = {str(row["parent_comment_id"]) for row in rows if row["parent_comment_id"]} - by_id.keys()
            if parent_ids:
                placeholders = ",".join("?" for _ in parent_ids)
                for row in conn.execute(
                    f"select comment_id, detail from comments where post_id=? and comment_id in ({placeholders})",
                    [post_id, *sorted(parent_ids)],
                ):
                    by_id[str(row["comment_id"])] = row

        def score(row):
            text = str(row["detail"] or "").strip()
            hits = sum(term.casefold() in text.casefold() for term in terms if term)
            informative = bool(re.search(r"\d|[一二三四五六七八九十]点|元|块|层|楼|可以|不用|不能|需要|建议", text))
            generic = text in {"谢谢", "谢谢！", "好的谢谢！", "谢", "蹲", "蹲蹲", "同问", "顶", "dd"}
            return (hits * 3 + informative * 2 - generic * 10, str(row["create_time"] or ""))

        selected = sorted(rows, key=score, reverse=True)[:limit]
        return [
            {"id": str(row["comment_id"] or ""), "parent_id": str(row["parent_comment_id"] or ""),
             "content": excerpt(row["detail"], terms, 600), "time": str(row["create_time"] or ""),
             "parent_content": str(by_id[str(row["parent_comment_id"])]["detail"] or "")[:600]
             if str(row["parent_comment_id"] or "") in by_id else ""}
            for row in selected if str(row["detail"] or "").strip()
        ]
