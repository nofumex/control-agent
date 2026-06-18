from __future__ import annotations

import time
from dataclasses import dataclass
from threading import Lock
from typing import Any, Iterable

import requests

from loguru import logger


class AmoCRMError(RuntimeError):
    pass


class ReadOnlyAmoCRMClient:
    """Small amoCRM v4 client intentionally limited to GET requests."""

    def __init__(self, base_url: str, access_token: str, rps_limit: float = 7.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.min_interval = 1.0 / max(min(rps_limit, 7.0), 0.1)
        self._last_request_at = 0.0
        self._lock = Lock()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(
            {
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
                "User-Agent": "control-agent/0.1 read-only",
            }
        )

    def _throttle(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self.min_interval - (now - self._last_request_at)
            if wait > 0:
                time.sleep(wait)
            self._last_request_at = time.monotonic()

    def get(self, path_or_url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = path_or_url if path_or_url.startswith("http") else f"{self.base_url}{path_or_url}"
        last_error: Exception | None = None
        for attempt in range(1, 4):
            self._throttle()
            try:
                logger.debug("amoCRM GET {} attempt={}", path_or_url, attempt)
                response = self.session.get(url, params=params, timeout=35)
                if response.status_code == 204:
                    return {}
                if response.status_code in (429, 500, 502, 503, 504):
                    retry_after = response.headers.get("Retry-After")
                    wait = int(retry_after) if retry_after and retry_after.isdigit() else 2 * attempt
                    logger.warning("amoCRM GET {} returned {}, retrying in {}s", path_or_url, response.status_code, wait)
                    time.sleep(wait)
                    continue
                if response.status_code >= 400:
                    raise AmoCRMError(f"amoCRM GET {response.url} failed: {response.status_code} {response.text[:500]}")
                logger.debug("amoCRM GET {} ok status={}", path_or_url, response.status_code)
                return response.json()
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 3:
                    wait = 2 * attempt
                    logger.warning("amoCRM GET {} failed on attempt {}/3: {}; retrying in {}s", path_or_url, attempt, exc, wait)
                    time.sleep(wait)
                    continue
                break
        raise AmoCRMError(f"amoCRM GET {path_or_url} failed after retries: {last_error}")

    def paginate(
        self,
        path: str,
        collection_key: str,
        params: dict[str, Any] | None = None,
        limit: int = 100,
        max_pages: int = 500,
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        params.setdefault("limit", limit)
        params.setdefault("page", 1)
        url: str | None = path
        items: list[dict[str, Any]] = []

        for _ in range(max_pages):
            page = int(params.get("page", 1)) if params else 0
            logger.debug("amoCRM paginate {} page={} collection={}", path, page or "next", collection_key)
            payload = self.get(url, params=params if url == path else None)
            batch = payload.get("_embedded", {}).get(collection_key, [])
            items.extend(batch)
            logger.debug("amoCRM paginate {} got={} total={}", path, len(batch), len(items))
            next_href = payload.get("_links", {}).get("next", {}).get("href")
            if not next_href:
                break
            url = next_href
            params = {}
        else:
            raise AmoCRMError(f"Pagination limit reached for {path}")

        return items

    def account_datetime_settings(self) -> dict[str, Any]:
        payload = self.get("/api/v4/account", {"with": "datetime_settings,users_groups,task_types"})
        return payload.get("_embedded", {}).get("datetime_settings") or payload.get("datetime_settings") or {}

    def users(self) -> list[dict[str, Any]]:
        return self.paginate("/api/v4/users", "users", limit=250)

    def events_types(self) -> list[dict[str, Any]]:
        payload = self.get("/api/v4/events/types")
        return payload.get("_embedded", {}).get("events_types", [])

    def events(
        self,
        created_at_from: int,
        created_at_to: int,
        event_types: Iterable[str],
        user_ids: Iterable[int],
    ) -> list[dict[str, Any]]:
        all_events: dict[str, dict[str, Any]] = {}
        users = list(user_ids)
        types = list(event_types)
        for user_chunk in _chunks(users, 5):
            logger.info("amoCRM events chunk users={} types={}", user_chunk, types)
            params: dict[str, Any] = {
                "filter[created_at][from]": created_at_from,
                "filter[created_at][to]": created_at_to,
            }
            for index, event_type in enumerate(types):
                params[f"filter[type][{index}]"] = event_type
            for index, user_id in enumerate(user_chunk):
                params[f"filter[created_by][{index}]"] = user_id
            chunk_events = self.paginate("/api/v4/events", "events", params=params, limit=100)
            logger.info("amoCRM events chunk users={} loaded={}", user_chunk, len(chunk_events))
            for event in chunk_events:
                all_events[str(event["id"])] = event

        result = sorted(all_events.values(), key=lambda item: (item.get("created_at", 0), str(item.get("id"))))
        logger.info("amoCRM events total unique={}", len(result))
        return result

    def note(self, entity_type: str, entity_id: int, note_id: int) -> dict[str, Any]:
        plural = {
            "lead": "leads",
            "leads": "leads",
            "contact": "contacts",
            "contacts": "contacts",
            "company": "companies",
            "companies": "companies",
            "customer": "customers",
            "customers": "customers",
        }.get(entity_type, f"{entity_type}s")
        return self.get(f"/api/v4/{plural}/{entity_id}/notes/{note_id}")

    def incomplete_tasks_due_to(self, responsible_user_id: int, complete_till_to: int) -> list[dict[str, Any]]:
        logger.info("amoCRM overdue tasks user={} complete_till_to={}", responsible_user_id, complete_till_to)
        params = {
            "filter[responsible_user_id][0]": responsible_user_id,
            "filter[is_completed]": 0,
            "filter[complete_till][to]": complete_till_to,
        }
        tasks = self.paginate("/api/v4/tasks", "tasks", params=params, limit=250)
        logger.info("amoCRM overdue tasks user={} count={}", responsible_user_id, len(tasks))
        return tasks


def _chunks(items: list[int], size: int) -> Iterable[list[int]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


@dataclass(frozen=True)
class AmoUser:
    id: int
    name: str
    email: str = ""

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "AmoUser":
        return cls(id=int(payload["id"]), name=payload.get("name") or str(payload["id"]), email=payload.get("email") or "")
