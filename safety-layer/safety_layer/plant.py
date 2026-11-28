"""HTTP client for the data-center controller.

The safety layer only uses the documented observation endpoints
(readings, actuators, world events) and the actuator command endpoint.
It deliberately never reads ``/simulation/state`` (hidden true state) or
``/evaluation/score``: a real plant has no such oracle.
"""

from __future__ import annotations

from typing import Any

import requests


class PlantError(RuntimeError):
    """The controller could not be reached or answered with an error."""


class PlantClient:
    def __init__(self, base_url: str, token: str, timeout: float = 2.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {token}"})

    def _get(self, path: str, **params: Any) -> Any:
        try:
            response = self._session.get(f"{self.base_url}{path}", params=params or None, timeout=self.timeout)
        except requests.RequestException as exc:
            raise PlantError(f"GET {path}: {exc.__class__.__name__}") from exc
        if response.status_code != 200:
            raise PlantError(f"GET {path}: HTTP {response.status_code}")
        return response.json()

    def readings(self) -> dict[str, Any]:
        return self._get("/sensors/readings")

    def actuators(self) -> dict[str, Any]:
        return self._get("/actuators")["details"]

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._get("/simulation/events", limit=limit).get("events", [])

    def command(self, name: str, value: int) -> tuple[int, Any]:
        """Send an actuator command; returns (HTTP status, JSON body)."""
        try:
            response = self._session.post(
                f"{self.base_url}/actuator/{name}/command", json={"value": value}, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise PlantError(f"POST command {name}: {exc.__class__.__name__}") from exc
        try:
            body = response.json()
        except ValueError:
            body = {"raw": response.text}
        return response.status_code, body
