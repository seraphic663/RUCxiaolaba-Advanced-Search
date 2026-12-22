"""Bounded concurrent recall, feature-fused ranking, and browse-then-read hydration."""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import quote

from app.domain.ai_search import excerpt

MAX_QUERIES = 8
MAX_PRIMARY_QUERIES = 6
MAX_CANDIDATES = 320
SNIPPET_CANDIDATES = 50
RERANK_CANDIDATES = SNIPPET_CANDIDATES
_QUESTION_RE = re.compile(r"[?？]|请问|求问|想问|有没有|有无|哪里|哪儿|几点|怎么|咋|求推荐|求助|求解答")
_LONG_NL_RE = re.compile(r"[?？，,。！!、；;]|请问|求问|想问|怎么|哪里|哪儿|几点|多少|有没有|是否|能不能|可以吗|什么")


def _should_skip_raw_question_scan(query: str, executed_queries: list[str], index: int) -> bool:
    """Skip direct literal scan of long natural-language raw questions when rewritten routes exist."""
    if index != 0 or len(executed_queries) <= 1:
        return False
    compact = re.sub(r"\s+", "", query)
    return len(compact) > 12 and bool(_LONG_NL_RE.search(query))


def normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")).casefold())


def grams(text: str) -> list[str]:
    runs = re.findall(r"[\u3400-\u9fff]+|[a-z0-9_]+", normalized(text))
    return [token for run in runs for token in ([run] if run.isascii() or len(run) < 2 else [run[i:i + 2] for i in range(len(run) - 1)])]


def _shorten_long_cjk_query(query: str) -> str:
    """Relax 4+ char Chinese compound tokens (e.g. 补办地点 -> 补办) when exact match misses."""
    atoms = query.split()
    if len(atoms) < 2:
        return ""
    changed = False
    shortened = []
    for index, atom in enumerate(atoms):
        if index > 0 and re.fullmatch(r"[\u3400-\u9fff]{4,}", atom):
            shortened.append(atom[:2])
            changed = True
        else:
            shortened.append(atom)
    candidate = " ".join(shortened)
    return candidate if changed and candidate != query else ""


def queries_from_plan(query: str, plan: dict) -> list[str]:
    raw = plan.get("queries", []) if isinstance(plan.get("queries"), list) else []
    # Keep the original question and add bounded relaxed routes; final relevance
    # and answerability always use the full original question and all its limits.
    relaxed = []
    for value in raw[:5]:
        if isinstance(value, str) and len(value) <= 80:
            atoms = value.split()
            if len(atoms) > 2:
                relaxed.extend(atoms[0] + " " + atom for atom in atoms[1:4])
            else:
                relaxed.append(value)
    values = [query, *relaxed, *raw[:5]]
    queries = []
    for value in values:
        if isinstance(value, str) and value.strip() and len(value.strip()) <= (500 if not queries else 80):
            value = " ".join(value.split())
            if value not in queries:
                queries.append(value)
        if len(queries) >= MAX_PRIMARY_QUERIES:
            break
    return queries


def _body_signature(text: str) -> set[str]:
    text = re.sub(r"[\W_]", "", normalized(text))
    return {text[i:i + 3] for i in range(max(0, len(text) - 2))}


def diverse_documents(documents: list[dict]) -> tuple[list[dict], int]:
    def replies(document):
        boilerplate = {"谢谢", "谢谢你", "谢谢啦", "谢", "感谢", "蹲", "蹲蹲", "同问", "dd", "顶"}
        values = [normalized(comment["content"]) for comment in document["comments"]]
        return {value for value in values if value and re.sub(r"[\W_]", "", value) not in boilerplate}

    kept = []
    removed = 0
    for document in documents:
        body = document["content"]
        signature = _body_signature(body) if len(body) >= 80 else set()
        duplicate = None
        for other in kept:
            other_signature = other.get("_signature", set())
            if signature and other_signature and len(signature & other_signature) / len(signature | other_signature) >= .82:
                # Different substantive replies are different evidence. Do not
                # erase a conflicting answer just because the question repeats.
                if replies(document) == replies(other):
                    duplicate = other
                    break
        if duplicate:
            duplicate["duplicate_post_ids"].append(document["post_id"])
            removed += 1
        else:
            document["_signature"] = signature
            kept.append(document)
    for document in kept:
        document.pop("_signature", None)
    return kept, removed


def passage_index(sources: list[dict]) -> dict[str, dict]:
    return {
        passage["id"]: {**passage, "post_id": source["post_id"], "source_ref": source["ref"]}
        for source in sources for passage in source["passages"]
    }


def _age_years(timestamp: str, reference_iso: str) -> float:
    try:
        post_day = datetime.fromisoformat(timestamp[:19]).date()
        ref_day = datetime.fromisoformat(reference_iso[:19]).date()
        return max(0.0, (ref_day - post_day).days / 365.25)
    except (ValueError, TypeError):
        return 1.0


class AiSearchRetrieval:
    def __init__(self, search, evidence, client):
        self.search, self.evidence, self.client = search, evidence, client

    def _run_route(self, request: dict, settings, query: str, sort: str, limit: int,
                   date_from, date_to) -> tuple[str, str, dict]:
        fields = {"body", "cmt"} if request["scope"] == "all" else {"body"}
        if settings.search_url:
            result = self.client.retrieve(settings, query, limit=limit, scope=request["scope"], **{
                "from": date_from.strftime("%Y-%m-%d") if date_from else "",
                "to": date_to.strftime("%Y-%m-%d") if date_to else "",
            })
            return query, sort, result
        result = self.search.search_cursor(
            query, sort, 1, limit, scope=request["scope"], admin=True,
            admin_fields=fields, source_state="available",
            date_from=date_from, date_to=date_to,
        )
        return query, sort, result

    def retrieve(self, request: dict, settings, queries: list[str], *,
                 date_from=None, date_to=None, existing_candidates: dict | None = None,
                 existing_families: dict | None = None, include_stars_route: bool = True) -> tuple[list[dict], dict]:
        eff_from = request["date_from"] if request["date_from"] is not None else date_from
        eff_to = request["date_to"] if request["date_to"] is not None else date_to
        candidates = dict(existing_candidates) if existing_candidates else {}
        families = {k: dict(v) for k, v in existing_families.items()} if existing_families else {}
        backends: set[str] = set()
        executed_queries = list(queries)

        # Build concurrent route plan: rewritten routes by time + 1 high-star route on
        # the primary rewritten short query (to surface classic high-value guides).
        # Skip direct literal scan of long (>12 chars) natural-language raw questions
        # when rewritten routes exist, since exact-phrase Bigram scans almost always
        # return 0 hits while costing 3-5s on large corpora.
        route_tasks: list[tuple[str, str, int]] = [
            (q, "time", 60)
            for idx, q in enumerate(executed_queries)
            if not _should_skip_raw_question_scan(q, executed_queries, idx)
        ]
        if include_stars_route and not settings.search_url and len(executed_queries) >= 2:
            primary_short = executed_queries[1]
            if len(primary_short) <= 32:
                route_tasks.append((primary_short, "stars", 40))

        def ingest(query: str, sort: str, result: dict) -> int:
            backends.add(str(result.get("search_backend", "external")))
            hits = 0
            for rank, item in enumerate(result["results"][:60], 1):
                if not isinstance(item, dict) or not isinstance(item.get("id"), (str, int)):
                    continue
                post_id = str(item["id"])
                if not post_id or len(post_id) > 128 or item.get("source_state", "available") != "available":
                    continue
                hits += 1
                if post_id not in candidates and len(candidates) >= MAX_CANDIDATES:
                    continue
                entry = candidates.setdefault(post_id, {**item, "matched_queries": []})
                if query not in entry["matched_queries"]:
                    entry["matched_queries"].append(query)
                family = normalized(query) + (":stars" if sort == "stars" else "")
                votes = families.setdefault(post_id, {})
                votes[family] = max(votes.get(family, 0.0), 1.0 / (60 + rank))
            return hits

        def run_batch(tasks: list[tuple[str, str, int]]) -> list[tuple[str, str, dict]]:
            if not tasks:
                return []
            if len(tasks) == 1:
                q, s, lim = tasks[0]
                return [self._run_route(request, settings, q, s, lim, eff_from, eff_to)]
            max_workers = min(6, len(tasks))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(self._run_route, request, settings, q, s, lim, eff_from, eff_to) for q, s, lim in tasks]
                return [future.result() for future in futures]

        batch_results = run_batch(route_tasks)
        zero_hit_queries = []
        for q, sort, res in batch_results:
            hits = ingest(q, sort, res)
            if sort == "time" and hits == 0:
                zero_hit_queries.append(q)

        # Fast fallback for 0-hit compound CJK queries (e.g. 校园卡 补办地点 -> 校园卡 补办)
        relaxed_tasks = []
        for q in zero_hit_queries:
            shortened = _shorten_long_cjk_query(q)
            if shortened and shortened not in executed_queries and len(executed_queries) < MAX_QUERIES:
                executed_queries.append(shortened)
                relaxed_tasks.append((shortened, "time", 60))
        if relaxed_tasks:
            for q, sort, res in run_batch(relaxed_tasks):
                ingest(q, sort, res)

        # Last-resort bigram anchor fallback only when candidates are nearly empty
        if len(candidates) < 3 and not settings.search_url:
            anchor_tasks = []
            for seed in self.evidence.anchor_candidates(request["query"], self.search.repository.bigram_db):
                if seed not in executed_queries and len(executed_queries) < MAX_QUERIES:
                    executed_queries.append(seed)
                    anchor_tasks.append((seed, "time", 60))
            if anchor_tasks:
                for q, sort, res in run_batch(anchor_tasks):
                    ingest(q, sort, res)

        terms = list(dict.fromkeys(term for q in executed_queries for term in q.split()))[:32]
        post_ids = list(candidates.keys())
        engagement = self.evidence.post_engagement(post_ids) if not settings.search_url else {}
        snippet_comments = (
            self.evidence.batch_snippet_comments(post_ids, terms, per_post=2, long_post_limit=3, engagement=engagement)
            if request["scope"] == "all" and not settings.search_url else {}
        )
        latest_iso = self.evidence.dataset_info().get("latest_post_time", "") or datetime.now().isoformat()

        documents = []
        for post_id, item in candidates.items():
            raw_body = str(item.get("content", ""))
            body = excerpt(raw_body, terms, 1200)
            comments = snippet_comments.get(post_id, [])
            eng = engagement.get(post_id, {})
            comment_count = eng.get("comment_count", len(comments))
            star_count = eng.get("star_count", 0)
            passages = [{"id": "p:" + post_id, "kind": "body", "text": body, "time": str(item.get("time", ""))}] if body else []
            for comment in comments:
                passages.append({
                    "id": "c:" + post_id + ":" + comment["id"], "kind": "comment",
                    "text": comment["content"], "time": comment["time"],
                    "parent_id": comment["parent_id"], "parent_content": comment.get("parent_content", ""),
                })
            documents.append({
                "post_id": post_id, "content": body, "_raw_content": raw_body,
                "comments": comments, "passages": passages,
                "comment_count": comment_count, "star_count": star_count,
                "time": str(item.get("time", ""))[:32], "category": str(item.get("category", ""))[:100],
                "crawl_status": str(item.get("crawl_status", "unknown")),
                "url": "/admin?post=" + quote(post_id, safe="") if not settings.search_url else "",
                "matched_queries": list(dict.fromkeys(item["matched_queries"])),
                "duplicate_post_ids": [], "_rrf": sum(families[post_id].values()),
            })
        self._score(documents, request["query"], executed_queries, latest_iso)
        documents.sort(key=lambda document: (-document["retrieval_score"], document["post_id"]))
        diverse, removed = diverse_documents(documents)
        shortlist = diverse[:SNIPPET_CANDIDATES]
        return shortlist, {
            "candidate_count": len(candidates),
            "retrieval_calls": len(route_tasks) + len(relaxed_tasks),
            "backends": sorted(backends),
            "duplicates_removed": removed,
            "ranked_candidate_count": len(shortlist),
            "queries": executed_queries,
            "terms": terms,
            "pool_post_ids": post_ids,
            "_candidates": candidates,
            "_families": families,
        }

    def hydrate_documents(self, documents: list[dict], request: dict, settings, terms: list[str]) -> list[dict]:
        """Full-read hydration: load bounded full comments + real parent replies only for selected docs."""
        hydrated = []
        for document in documents:
            doc = dict(document)
            raw_body = doc.pop("_raw_content", doc["content"])
            body = excerpt(raw_body, terms, 1200)
            if request["scope"] == "all" and not settings.search_url:
                comments = self.evidence.comments(doc["post_id"], terms, limit=8)
            else:
                comments = doc.get("comments", [])
            passages = [{"id": "p:" + doc["post_id"], "kind": "body", "text": body, "time": doc["time"]}] if body else []
            for comment in comments:
                passages.append({
                    "id": "c:" + doc["post_id"] + ":" + comment["id"], "kind": "comment",
                    "text": comment["content"], "time": comment["time"],
                    "parent_id": comment["parent_id"], "parent_content": comment.get("parent_content", ""),
                })
            doc["content"] = body
            doc["comments"] = comments
            doc["passages"] = passages
            hydrated.append(doc)
        return hydrated

    @staticmethod
    def _score(documents: list[dict], query: str, queries: list[str], latest_iso: str):
        """Plan-A feature-fused reranker: BM25(body+cmt) + RRF + gated engagement + recency - empty-question penalty."""
        features = set(grams(query)) | {gram for text in queries for gram in grams(text)}
        body_freqs = [Counter(grams(document["content"])) for document in documents]
        cmt_freqs = [Counter(grams(" ".join(c["content"] for c in document["comments"]))) for document in documents]
        body_sizes = [sum(values.values()) for values in body_freqs]
        cmt_sizes = [sum(values.values()) for values in cmt_freqs]
        avg_body = sum(body_sizes) / max(1, len(body_sizes))
        avg_cmt = sum(cmt_sizes) / max(1, len(cmt_sizes))
        df = Counter(
            term
            for bf, cf in zip(body_freqs, cmt_freqs)
            for term in (set(bf) | set(cf))
            if term in features
        )
        total_docs = len(documents)
        for document, bf, cf, bsize, csize in zip(documents, body_freqs, cmt_freqs, body_sizes, cmt_sizes):
            bm25_body = 0.0
            bm25_cmt = 0.0
            for term in features:
                idf = math.log(1 + (total_docs - df[term] + .5) / (df[term] + .5)) if df[term] else 0.0
                if not idf:
                    continue
                btf = bf.get(term, 0)
                if btf:
                    bm25_body += idf * btf * 2.2 / (btf + 1.2 * (.25 + .75 * bsize / max(1, avg_body)))
                ctf = cf.get(term, 0)
                if ctf:
                    bm25_cmt += idf * ctf * 2.2 / (ctf + 1.2 * (.25 + .75 * csize / max(1, avg_cmt)))

            text_score = bm25_body * 1.15 + bm25_cmt * 0.85
            rrf_score = document.pop("_rrf", 0.0) * 2.0

            # Gate engagement by relevance so high-star rant threads that barely match cannot hijack ranking.
            rel_gate = min(1.0, text_score / 4.0)
            body_gate = min(1.0, bm25_body / 3.0)
            cmt_cnt = max(0, int(document.get("comment_count", 0)))
            star_cnt = max(0, int(document.get("star_count", 0)))
            cmt_boost = math.log1p(min(cmt_cnt, 25)) * 0.9 * rel_gate
            star_boost = math.log1p(min(star_cnt, 50)) * 0.55 * body_gate
            recency_bonus = 0.4 / (1.0 + _age_years(document.get("time", ""), latest_iso))

            value = text_score + rrf_score + cmt_boost + star_boost + recency_bonus
            # Penalize zero-comment pure question posts so unanswered questions don't crowd out answered threads.
            if cmt_cnt == 0 and _QUESTION_RE.search(document.get("content", "")):
                value *= 0.45
            document["retrieval_score"] = round(value, 6)

    @staticmethod
    def for_browse(documents: list[dict], terms: list[str] | None = None) -> list[dict]:
        """Compact snippet cards for Agent browse-and-select (up to 50 docs, zero body duplication)."""
        cards = []
        active_terms = terms or []
        for d in documents:
            card = {
                "post_id": d["post_id"],
                "time": d["time"][:10],
                "star": d.get("star_count", 0),
                "cmt": d.get("comment_count", len(d.get("comments", []))),
                "body": excerpt(d.get("_raw_content", d["content"]), active_terms, 120),
            }
            cmts = [c["content"] for c in d.get("comments", []) if c.get("content")]
            if cmts:
                card["cmts"] = cmts
            cards.append(card)
        return cards

    @staticmethod
    def for_model(documents: list[dict]) -> list[dict]:
        return [{"post_id": d["post_id"], "post_time": d["time"], "body": d["content"],
                 "passages": d["passages"]} for d in documents]

    @staticmethod
    def sources(documents: list[dict], limit: int) -> list[dict]:
        cleaned = []
        for index, document in enumerate(documents[:limit]):
            item = {k: v for k, v in document.items() if not k.startswith("_")}
            item["ref"] = index + 1
            cleaned.append(item)
        return cleaned
