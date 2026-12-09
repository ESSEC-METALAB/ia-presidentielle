"""Runs one Apify actor and returns its dataset, through Apify's REST API.

Apify (apify.com) hosts the scrapers that read the candidates' social media accounts,
whose platforms offer no affordable official access. One synchronous call per account:
the run starts, waits, and returns its items. Every run carries a spending cap.
"""

import time
from typing import Any

import httpx

from observatoire.domain.errors import SourceUnavailableError

_RUN = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"
_START = "https://api.apify.com/v2/acts/{actor}/runs"
_STATUS = "https://api.apify.com/v2/actor-runs/{run}"
_ITEMS = "https://api.apify.com/v2/datasets/{dataset}/items"


class ApifyClient:
    def __init__(
        self,
        http: httpx.Client,
        token: str | None,
        *,
        max_charge_usd: float,
        timeout_seconds: int,
    ) -> None:
        self._http = http
        self._token = token
        self._max_charge_usd = max_charge_usd
        self._timeout_seconds = timeout_seconds

    def run(self, actor: str, run_input: dict[str, Any], *, label: str) -> list[dict[str, Any]]:
        """The run's dataset items; `label` names the source in errors."""
        if not self._token:
            raise SourceUnavailableError(label, "APIFY_TOKEN is not set")
        try:
            response = self._http.post(
                _RUN.format(actor=actor.replace("/", "~")),
                params={
                    "token": self._token,
                    "maxTotalChargeUsd": self._max_charge_usd,
                    "timeout": self._timeout_seconds,
                },
                json=run_input,
                timeout=self._timeout_seconds + 30,
            )
        except httpx.HTTPError as error:
            raise SourceUnavailableError(label, f"Apify: {type(error).__name__}") from error
        if response.status_code >= 400:
            raise SourceUnavailableError(label, f"Apify {actor}: HTTP {response.status_code}")
        items = response.json()
        if not isinstance(items, list):
            raise SourceUnavailableError(label, f"Apify {actor}: unexpected answer")
        return [item for item in items if isinstance(item, dict)]

    def run_long(
        self,
        actor: str,
        run_input: dict[str, Any],
        *,
        label: str,
        max_wait_seconds: int = 1200,
        poll_seconds: float = 10,
    ) -> list[dict[str, Any]]:
        """Like `run`, for a run that may outlast Apify's synchronous wait (5 minutes):
        started, then polled until it ends."""
        if not self._token:
            raise SourceUnavailableError(label, "APIFY_TOKEN is not set")
        params: dict[str, str | float] = {
            "token": self._token,
            "maxTotalChargeUsd": self._max_charge_usd,
        }
        try:
            run = self._http.post(
                _START.format(actor=actor.replace("/", "~")), params=params, json=run_input
            ).json()["data"]
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise SourceUnavailableError(label, f"Apify {actor}: not started") from error
        deadline = time.monotonic() + max_wait_seconds
        while run.get("status") in ("READY", "RUNNING") and time.monotonic() < deadline:
            time.sleep(poll_seconds)
            try:
                run = self._http.get(
                    _STATUS.format(run=run["id"]), params={"token": self._token}
                ).json()["data"]
            except (httpx.HTTPError, ValueError, KeyError):
                continue  # a passing hiccup of the API: ask again
        if run.get("status") != "SUCCEEDED":
            raise SourceUnavailableError(label, f"Apify {actor}: {run.get('status')}")
        try:
            items = self._http.get(
                _ITEMS.format(dataset=run["defaultDatasetId"]), params={"token": self._token}
            ).json()
        except (httpx.HTTPError, ValueError) as error:
            raise SourceUnavailableError(label, f"Apify {actor}: dataset unreadable") from error
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    def download(self, url: str, *, label: str, attempts: int = 3) -> bytes:
        """A file a run stored in Apify's storage."""
        for attempt in range(attempts):
            try:
                response = self._http.get(url, params={"token": self._token})
                response.raise_for_status()
                return response.content
            except httpx.HTTPError as error:
                if attempt == attempts - 1:
                    raise SourceUnavailableError(
                        label, f"Apify file: {type(error).__name__}"
                    ) from error
                time.sleep(5)
        raise SourceUnavailableError(label, "Apify file: unreachable")
