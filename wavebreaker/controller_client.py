"""The only HTTP client to the controller. Refuses the simulator oracles."""

from __future__ import annotations

import threading
from typing import Any

import requests

# Simulator oracles (true state, scoring). Off limits (team rule 1).
ORACLE_PATHS = ("simulation/state", "evaluation/")


class ControllerError(Exception):
    """Controller unreachable or answered with an unexpected error."""


class RateLimited(ControllerError):
    """HTTP 429 from the controller."""


class OracleRefused(ValueError):
    """A component tried to read ground truth."""


class ControllerClient:
    def __init__(self, base_url: str, token: str, timeout: float = 2.0, write_timeout: float = 1.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.write_timeout = write_timeout
        self._headers = {"Authorization": f"Bearer {token}"}
        self._local = threading.local()

    @property
    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update(self._headers)
            self._local.session = s
        return s

    @staticmethod
    def _check_path(path: str) -> str:
        path = "/" + path.lstrip("/")
        if path.lstrip("/").startswith(ORACLE_PATHS):
            raise OracleRefused(f"{path} is a simulator oracle and off limits")
        return path

    def get_raw(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, bytes, str]:
        """GET returning (status, body, content type) without raising on HTTP errors."""
        path = self._check_path(path)
        try:
            r = self._session.get(f"{self.base_url}{path}", params=params or None, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ControllerError(f"{exc.__class__.__name__}: {exc}") from exc
        if r.status_code == 429:
            raise RateLimited(f"GET {path}: rate limited")
        return r.status_code, r.content, r.headers.get("Content-Type", "application/json")

    def get(self, path: str, **params: Any) -> Any:
        status, body, _ = self.get_raw(path, params)
        if status >= 400:
            raise ControllerError(f"GET {path}: HTTP {status}")
        try:
            import json
            return json.loads(body)
        except ValueError as exc:
            raise ControllerError(f"GET {path}: invalid JSON") from exc

    def observe(self, events_limit: int = 100) -> tuple[dict, dict, dict]:
        """(readings, actuators, events) responses, unmodified."""
        readings = self.get("sensors/readings")
        actuators = self.get("actuators")
        events = self.get("simulation/events", limit=events_limit)
        return readings, actuators, events

    def command(self, name: str, value: int) -> tuple[int, dict[str, Any]]:
        """POST an actuator command. Returns (HTTP status, body)."""
        path = self._check_path(f"actuator/{name}/command")
        try:
            r = self._session.post(f"{self.base_url}{path}", json={"value": int(value)},
                                   timeout=self.write_timeout)
        except requests.RequestException as exc:
            raise ControllerError(f"{exc.__class__.__name__}: {exc}") from exc
        if r.status_code == 429:
            raise RateLimited(f"POST {path}: rate limited")
        try:
            body = r.json()
        except ValueError:
            body = {"error": r.text[:200]}
        if r.status_code >= 500:
            raise ControllerError(f"POST {path}: HTTP {r.status_code}")
        return r.status_code, body
