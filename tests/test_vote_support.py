"""Regression tests for vote payload storage, API passthrough, and UI rendering."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from app.domain.search import SearchQuery
from app.repositories.search_repository import SearchRepository
from crawler.config import COMMUNITY_ID
from crawler.normalizer import normalize_detail, validate_normalized_detail
from storage.bigram_index import build_bigram_index
from storage.post_writer import SQLitePostStore, extract_media_json, extract_vote_payload
from storage.symbol_index import build_symbol_index

SAMPLE_VOTE_PAYLOAD = {
    "id": 6959403,
    "community_id": str(COMMUNITY_ID),
    "category_name": "",
    "title": "",
    "detail": "大家复习一科需要多久",
    "show_user_name": "某同学wbUFjpRD",
    "show_user_id": "25114695",
    "real_user_id": 0,
    "create_time": "2026-12-11 19:16:11",
    "count_comment": 0,
    "count_star": 0,
    "count_trace": 0,
    "comment_list": [],
    "has_vote": 1,
    "vote": {
        "vote_id": 3074,
        "title": "大家复习一科需要多久",
        "vote_type": 1,
        "has_voted": 2,
        "my_option_no": 0,
        "total_count": 73,
        "options": [
            {
                "id": 10759,
                "option_no": 1,
                "content": "整个学期",
                "vote_count": 4,
                "vote_percent": "5",
                "vote_show_text": "4人(5%)",
            },
            {
                "id": 10766,
                "option_no": 8,
                "content": "围观",
                "vote_count": 21,
                "vote_percent": "29",
                "vote_show_text": "21人(29%)",
            },
        ],
    },
}


def test_extract_vote_payload_strips_account_state_and_handles_empty():
    vote = extract_vote_payload(SAMPLE_VOTE_PAYLOAD)
    assert vote is not None
    assert vote["vote_id"] == 3074
    assert vote["title"] == "大家复习一科需要多久"
    assert vote["vote_type"] == 1
    assert vote["total_count"] == 73
    assert "has_voted" not in vote
    assert "my_option_no" not in vote
    assert len(vote["options"]) == 2
    assert vote["options"][0]["content"] == "整个学期"
    assert vote["options"][1]["vote_show_text"] == "21人(29%)"

    assert extract_media_json({"detail": "普通帖子"}) == "{}"
    assert extract_media_json({"has_vote": 1, "vote": {"options": []}}) == "{}"


def test_normalize_detail_accepts_vote_only_post():
    payload = dict(SAMPLE_VOTE_PAYLOAD, detail="", title="")
    normalized = normalize_detail("6959403", payload)
    assert normalized is not None
    post, comments = normalized
    assert validate_normalized_detail(post, comments) is None
    media = json.loads(post["media_json"])
    assert media["vote"]["vote_id"] == 3074


def test_vote_stored_in_media_json_not_indexed_and_returned_by_search(tmp_path: Path):
    db_path = tmp_path / "posts.db"
    bigram_path = tmp_path / "bigram_index.db"
    symbol_path = tmp_path / "symbol_index.db"
    with SQLitePostStore(db_path) as init_store:
        init_store.init_schema()
    build_bigram_index(db_path, bigram_path)
    build_symbol_index(db_path, symbol_path)

    normalized = normalize_detail("6959403", SAMPLE_VOTE_PAYLOAD)
    assert normalized is not None
    post, comments = normalized

    with SQLitePostStore(db_path, bigram_path=bigram_path, symbol_path=symbol_path) as store:
        store.upsert_post(post, comments)
        # Subsequent list stub without vote must preserve stored vote media_json.
        store.upsert_list_stub(
            {
                "id": 6959403,
                "detail": "大家复习一科需要多久",
                "create_time": "2026-12-11 19:16:11",
                "update_time": "2026-12-11 19:30:00",
                "count_comment": 0,
                "count_star": 1,
                "count_trace": 0,
            },
            source="lists2",
        )

    # Confirm option-only text ("整个学期") is NOT indexed into bigram_index.
    with sqlite3.connect(bigram_path) as bconn:
        hits = bconn.execute(
            "select count(*) from search_bigram where search_bigram match '\"整个\"'"
        ).fetchone()[0]
        assert hits == 0

    repo = SearchRepository(db_path, bigram_db=bigram_path, symbol_db=symbol_path)

    public_res = repo.search(SearchQuery(text="复习一科", limit=10))
    assert public_res["search_backend"] == "bigram"
    assert public_res["total"] == 1
    item = public_res["results"][0]
    assert item["media"]["vote"]["vote_id"] == 3074
    assert len(item["media"]["vote"]["options"]) == 2

    # Searching option-only keyword does not match because vote options are not indexed.
    opt_res = repo.search(SearchQuery(text="整个学期", limit=10))
    assert opt_res["search_backend"] == "bigram"
    assert opt_res["total"] == 0

    # Admin search also receives vote payload.
    admin_res = repo.search(
        SearchQuery(text="复习一科", limit=10, admin=True, admin_fields=("body",))
    )
    assert admin_res["total"] == 1
    assert admin_res["results"][0]["media"]["vote"]["total_count"] == 73

    # Restricted public body view hides media including vote.
    hidden_res = repo.search(SearchQuery(text="复习一科", limit=10, public_body_view=False))
    assert hidden_res["total"] == 1
    assert "media" not in hidden_res["results"][0]


def test_frontend_templates_include_shared_vote_renderer():
    root = Path(__file__).resolve().parent.parent / "app" / "templates"
    shared_js = (root / "shared_ui.js").read_text(encoding="utf-8")
    shared_css = (root / "shared_ui.css").read_text(encoding="utf-8")
    main_html = (root / "main.html").read_text(encoding="utf-8")
    admin_html = (root / "admin_dashboard.html").read_text(encoding="utf-8")

    assert "function renderVoteBlock(post)" in shared_js
    assert ".vote-card" in shared_css
    assert "renderVoteBlock(post)" in main_html
    assert "renderVoteBlock(p)" in admin_html
