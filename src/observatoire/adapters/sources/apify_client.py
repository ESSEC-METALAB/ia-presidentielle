"""Runs one Apify actor and returns its dataset, through Apify's REST API.

Apify (apify.com) hosts the scrapers that read the candidates' social media accounts,
whose platforms offer no affordable official access. One synchronous call per account:
the run starts, waits, and returns its items. Every run carries a spending cap.
"""

import contextlib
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
        start_attempts: int = 60,
        start_retry_seconds: float = 60,
    ) -> None:
        self._http = http
        self._start_attempts = start_attempts
        self._start_retry_seconds = start_retry_seconds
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

    def start(
        self, actor: str, run_input: dict[str, Any], *, label: str, timeout_seconds: int
    ) -> str:
        """Starts a run that may outlast Apify's synchronous wait (5 minutes): its id, for
        `wait`. It runs at most `timeout_seconds`, on Apify's side."""
        if not self._token:
            raise SourceUnavailableError(label, "APIFY_TOKEN is not set")
        params: dict[str, str | float] = {
            "token": self._token,
            "maxTotalChargeUsd": self._max_charge_usd,
            "timeout": timeout_seconds,
        }
        # Refused while the account runs as many actors as its plan allows (all 136 starts
        # of 2026-12-09's backfill on a free account): wait for a slot, up to an hour.
        for attempt in range(self._start_attempts):
            try:
                response = self._http.post(
                    _START.format(actor=actor.replace("/", "~")), params=params, json=run_input
                )
                if response.status_code < 400:
                    return str(response.json()["data"]["id"])
                answer = response.text[:200]
            except (httpx.HTTPError, ValueError, KeyError) as error:
                answer = type(error).__name__
            if attempt < self._start_attempts - 1:
                time.sleep(self._start_retry_seconds)
        raise SourceUnavailableError(label, f"Apify {actor}: not started ({answer})")

    def status(self, run_id: str) -> str | None:
        """READY, RUNNING, SUCCEEDED, FAILED, TIMED-OUT, ABORTED; None when unreadable."""
        try:
            data = self._http.get(_STATUS.format(run=run_id), params={"token": self._token})
            return str(data.json()["data"]["status"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None

    def wait(
        self,
        run_id: str,
        *,
        label: str,
        max_wait_seconds: int,
        poll_seconds: float = 10,
    ) -> list[dict[str, Any]]:
        """The dataset items of a started run, once it has ended. Past `max_wait_seconds`,
        SourceUnavailableError, the run going on at Apify: waiting again later costs
        nothing more."""
        deadline = time.monotonic() + max_wait_seconds
        run: dict[str, Any] = {"id": run_id, "status": "RUNNING"}
        while True:
            # A passing hiccup of the API: ask again.
            with contextlib.suppress(httpx.HTTPError, ValueError, KeyError):
                run = self._http.get(
                    _STATUS.format(run=run_id), params={"token": self._token}
                ).json()["data"]
            if run.get("status") not in ("READY", "RUNNING") or time.monotonic() >= deadline:
                break
            time.sleep(poll_seconds)
        if run.get("status") != "SUCCEEDED":
            raise SourceUnavailableError(label, f"Apify run {run_id}: {run.get('status')}")
        try:
            items = self._http.get(
                _ITEMS.format(dataset=run["defaultDatasetId"]), params={"token": self._token}
            ).json()
        except (httpx.HTTPError, ValueError, KeyError) as error:
            raise SourceUnavailableError(
                label, f"Apify run {run_id}: dataset unreadable"
            ) from error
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
