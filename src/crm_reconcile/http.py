"""JSON over HTTP with retries: waits out rate limits (Retry-After) and server errors, fails fast on client errors."""
import time
from typing import Callable

import requests


class HttpError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body=None):
        super().__init__(message)
        self.status, self.body = status, body  # body: the parsed JSON error, whole


class Http:
    def __init__(self, base: str, headers: dict, max_tries: int = 5, sleep: Callable[[float], None] = time.sleep,
                 session: requests.Session | None = None):
        self.base = base.rstrip("/")
        self.max_tries = max_tries
        self.sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update(headers)
        self.stats = {"requests": 0, "retries": 0}

    def _wait(self, seconds: float) -> None:
        self.stats["retries"] += 1
        self.sleep(max(0.0, min(seconds, 120.0)))

    def request(self, method: str, path: str, *, json=None, params: dict | None = None,
                headers: dict | None = None) -> dict | list | None:
        for attempt in range(self.max_tries):
            self.stats["requests"] += 1
            try:
                r = self.session.request(method, self.base + path, json=json, params=params, headers=headers,
                                         timeout=60)
            except requests.ConnectionError:
                self._wait(min(60.0, 2.0 ** attempt))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                retry_after = r.headers.get("Retry-After")
                self._wait(float(retry_after) if retry_after else min(60.0, 2.0 ** attempt))
                continue
            if r.status_code >= 400:
                try:
                    body = r.json()
                except ValueError:
                    body = r.text
                raise HttpError(f"{method} {path} -> {r.status_code}: {r.text[:500]}", r.status_code, body)
            return r.json() if r.content else None
        raise HttpError(f"{method} {path}: gave up after {self.max_tries} tries")
