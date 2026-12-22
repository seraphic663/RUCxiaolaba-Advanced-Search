"""Explicit route table for the standard-library HTTP server."""

from __future__ import annotations

from app.http.routes import admin, admin_ai_benchmark, admin_ai_search, admin_config, admin_crawl, public, public_ai_search

GET_ROUTES = {
    "/": public.main_page,
    "/favicon.svg": public.favicon,
    "/api/search": public.search,
    "/api/comments": public.comments,
    "/api/categories": public.categories,
    "/healthz": public.health,
    "/ai-search": public_ai_search.page,
    "/api/ai-search/quota": public_ai_search.quota,
    "/admin": admin.get,
    "/admin/reports": admin.reports_page,
    "/admin/crawl": admin.crawl_page,
    "/admin/config": admin_config.page,
    "/admin/ai-search": admin_ai_search.page,
    "/admin/ai-search/bench": admin_ai_benchmark.page,
    "/api/admin/ai-search/bench": admin_ai_benchmark.get,
    "/api/admin/ai-search/settings": admin_ai_search.settings,
    "/api/admin/crawler-report": admin.report_data,
    "/api/admin/crawler-config": admin_config.get_config,
    "/api/admin/public-access": admin.public_access_settings,
    "/api/admin/live-crawl": admin_crawl.status,
    "/api/admin/crawl-status": admin_crawl.overview,
}

POST_ROUTES = {
    "/admin": admin.post,
    "/api/ai-search": public_ai_search.search,
    "/api/admin/ai-search": admin_ai_search.search,
    "/api/admin/ai-search/settings": admin_ai_search.save_settings,
    "/api/admin/ai-search/test": admin_ai_search.test_connection,
    "/api/admin/ai-search/estimate": admin_ai_search.estimate,
    "/api/admin/public-access": admin.save_public_access_settings,
    "/api/admin/crawler-config": admin_config.save_config,
    "/api/admin/ai-search/bench/run": admin_ai_benchmark.start,
    "/api/admin/ai-search/bench/estimate": admin_ai_benchmark.estimate,
    "/api/admin/upstream-preview": admin_crawl.preview,
    "/api/admin/live-crawl": admin_crawl.create,
}


def dispatch(handler, method: str, path: str) -> bool:
    route = (GET_ROUTES if method == "GET" else POST_ROUTES).get(path)
    if route is None:
        return False
    route(handler)
    return True
