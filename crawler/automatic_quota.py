"""Per-request quota claims for scheduler-started crawler processes."""

from __future__ import annotations

import os

from crawler.manual_quota import exclusive_control_lock

AUTOMATIC_QUOTA_KIND_ENV = "CRAWLER_AUTOMATIC_QUOTA_KIND"
AUTOMATIC_QUOTA_DATE_ENV = "CRAWLER_AUTOMATIC_QUOTA_DATE"


class AutomaticQuotaError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class AutomaticQuota:
    """Atomically consume automatic quota immediately before a source request."""

    VALID_KINDS = {"new_list", "active_list", "detail"}
    _KIND_TO_JOB = {
        "new_list": "discover_new",
        "active_list": "discover_active",
        "detail": "trickle_fill",
    }

    def __init__(self, kind: str, lane_id: str = "", *, claim_date: str = ""):
        if kind not in self.VALID_KINDS:
            raise ValueError(f"unsupported automatic quota kind: {kind}")
        self.kind = kind
        self.lane_id = str(lane_id or "")
        self._claim_date = str(claim_date or "")

    @classmethod
    def from_environment(
        cls,
        *,
        lane_id: str = "",
    ) -> "AutomaticQuota | None":
        kind = str(os.environ.get(AUTOMATIC_QUOTA_KIND_ENV, "")).strip()
        return cls(
            kind,
            lane_id=lane_id,
            claim_date=os.environ.get(AUTOMATIC_QUOTA_DATE_ENV, "").strip(),
        ) if kind else None

    @staticmethod
    def _scheduler():
        # Import lazily so the API client remains usable outside Railway's
        # scheduler process without creating an import cycle.
        from jobs import scheduler

        return scheduler

    def claim(self, count: int = 1) -> dict:
        if count <= 0:
            return {}
        scheduler = self._scheduler()
        lock_path = scheduler.QUOTA_PATH.with_name(scheduler.QUOTA_PATH.name + ".lock")
        with exclusive_control_lock(lock_path):
            job_name = self._KIND_TO_JOB.get(self.kind, "")
            pause = scheduler.active_pause(self.lane_id, job=job_name)
            if pause:
                raise AutomaticQuotaError(
                    "source_quota_paused",
                    f"crawler paused until {pause.get('until_text') or 'later'}",
                )
            quota = scheduler.load_quota()
            if not self.lane_id and scheduler.cookie_pool_budget("total"):
                raise AutomaticQuotaError("source_quota_lane_required", "combined quota needs a pinned lane")
            today = str(quota["date"])
            if not self._claim_date:
                self._claim_date = today
            if self._claim_date != today:
                raise AutomaticQuotaError(
                    "source_quota_day_changed",
                    "automatic task belongs to a previous Beijing date",
                )
            if (
                self.kind == "detail"
                and scheduler.cookie_pool_specs()
                and scheduler.active_detail_window() is None
            ):
                raise AutomaticQuotaError(
                    "source_quota_window_locked",
                    f"automatic detail quota locked until "
                    f"{scheduler.next_detail_window_start().isoformat()}",
                )
            remaining = scheduler.remaining_budget(
                self.kind,
                quota,
                lane_id=self.lane_id,
            )
            if remaining < count:
                if (
                    scheduler.quota_release_fraction_for_kind(
                        self.kind,
                        lane_id=self.lane_id,
                    )
                    <= 0
                ):
                    raise AutomaticQuotaError(
                        "source_quota_window_locked",
                        f"automatic quota locked until "
                        f"{scheduler.next_quota_release_for_kind(self.kind, lane_id=self.lane_id).isoformat()}",
                    )
                raise AutomaticQuotaError(
                    "source_quota_budget_exhausted",
                    f"{self.kind} automatic quota exhausted",
                )
            key = scheduler.quota_key(self.kind)
            quota[key] = int(quota.get(key, 0) or 0) + count
            if self.lane_id:
                lane = scheduler.ensure_cookie_lane_quota(quota, self.lane_id)
                lane[key] = int(lane.get(key, 0) or 0) + count
            scheduler.save_quota(quota)
            return {
                "kind": self.kind,
                "lane_id": self.lane_id,
                "used": quota[key],
                "lane_used": (
                    int(
                        scheduler.ensure_cookie_lane_quota(
                            quota,
                            self.lane_id,
                        ).get(key, 0)
                    )
                    if self.lane_id
                    else None
                ),
                "remaining": remaining - count,
            }
