"""ClickUp API v2 client, read-only: the tasks of a list (with closed tasks and subtasks) and a task's comments.

Free (no budget). ClickUp allows about 100 requests a minute per token, so calls are spaced out and a 429 waits for
the reset time ClickUp gives. The token is CLICKUP_API_TOKEN (a personal token, `pk_...`, in Railway only).
"""
import os
import time

import httpx

BASE = "https://api.clickup.com/api/v2"
MIN_GAP = 0.65  # seconds between calls: stays under 100 a minute


class ClickUpError(Exception):
    pass


class ClickUpClient:
    def __init__(self, token: str | None = None, http: httpx.Client | None = None, gap: float = MIN_GAP):
        self.token = token or os.environ.get("CLICKUP_API_TOKEN")
        if not self.token:
            raise ClickUpError("CLICKUP_API_TOKEN is not set")
        self.http = http or httpx.Client(timeout=60)
        self.gap, self._last = gap, 0.0

    def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(4):
            wait = self._last + self.gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            r = self.http.get(f"{BASE}/{path}", params=params or {}, headers={"Authorization": self.token})
            if r.status_code == 429 and attempt < 3:
                reset = r.headers.get("X-RateLimit-Reset")
                time.sleep(min(60.0, max(1.0, float(reset) - time.time())) if reset and reset.isdigit() else 10.0)
                continue
            if r.status_code in (401, 403):
                raise ClickUpError(f"ClickUp refused the request ({r.status_code}): check CLICKUP_API_TOKEN and that "
                                   "its user can see the list")
            if r.status_code == 404:
                raise ClickUpError(f"ClickUp says {path} doesn't exist (404)")
            if r.status_code >= 400:
                raise ClickUpError(f"ClickUp error {r.status_code}: {r.text[:300]}")
            return r.json()
        raise ClickUpError("ClickUp rate limit: still refused after waiting")

    def list_tasks(self, list_id: str) -> list[dict]:
        """Every task in the list, open and closed, with subtasks (archived tasks are left out by ClickUp)."""
        out, page = [], 0
        while True:
            data = self._get(f"list/{list_id}/task", {"include_closed": "true", "subtasks": "true", "page": page})
            out += data.get("tasks") or []
            if data.get("last_page", True) or not data.get("tasks"):
                return out
            page += 1

    def comments(self, task_id: str) -> list[dict]:
        """The task's comments, newest first (ClickUp returns the latest 25)."""
        return self._get(f"task/{task_id}/comment").get("comments") or []
