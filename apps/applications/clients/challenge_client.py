"""Synchronous client for challenge status validation."""

from __future__ import annotations

import logging
import time
import uuid
from functools import lru_cache
from typing import Any

import httpx
from django.conf import settings

from apps.applications.exceptions import (
    ChallengeNotFoundError,
    ChallengeNotOpenError,
    ChallengeServiceUnavailableError,
)

logger = logging.getLogger(__name__)


class ChallengeServiceClient:
    """Validate challenge availability through the Challenge microservice."""

    _MAX_CONNECTIONS = 20
    _MAX_KEEPALIVE_CONNECTIONS = 10

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        base_url: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        """Create a reusable client, allowing transport injection in tests."""
        self._owns_http_client = http_client is None

        if http_client is not None:
            self._http_client = http_client
            return

        resolved_base_url = (
            (
                getattr(settings, "CHALLENGE_SERVICE_URL", "http://challenge:8000")
                if base_url is None
                else base_url
            )
            .strip()
            .rstrip("/")
        )
        resolved_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else getattr(settings, "CHALLENGE_SERVICE_TIMEOUT_SECONDS", 10.0)
        )

        if not resolved_base_url:
            raise ValueError("Challenge service base URL cannot be empty")
        if resolved_timeout <= 0:
            raise ValueError("Challenge service timeout must be greater than zero")

        self._http_client = httpx.Client(
            base_url=resolved_base_url,
            timeout=httpx.Timeout(resolved_timeout),
            trust_env=False,
            limits=httpx.Limits(
                max_connections=self._MAX_CONNECTIONS,
                max_keepalive_connections=self._MAX_KEEPALIVE_CONNECTIONS,
            ),
            headers={"Accept": "application/json"},
        )

    def _get_with_retries(
        self,
        endpoint: str,
        headers: dict[str, str],
        *,
        max_retries: int = 2,
        backoff_factor: float = 0.25,
    ) -> httpx.Response:
        """Issue an idempotent GET with bounded retries on cold-start timeouts or 5xx."""
        for attempt in range(max_retries + 1):
            try:
                response = self._http_client.get(endpoint, headers=headers)
            except httpx.RequestError as exc:
                if attempt < max_retries:
                    time.sleep(backoff_factor * (2**attempt))
                    continue
                raise ChallengeServiceUnavailableError(
                    f"Challenge service request failed: {exc}"
                ) from exc

            if response.status_code >= httpx.codes.INTERNAL_SERVER_ERROR and attempt < max_retries:
                time.sleep(backoff_factor * (2**attempt))
                continue
            return response

        raise ChallengeServiceUnavailableError("Challenge service request failed after retries")

    def validate_open_challenge(
        self,
        challenge_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Return challenge data when it exists and its status is OPEN.

        Raises:
            ChallengeNotFoundError: Challenge not found (404).
            ChallengeNotOpenError: Challenge status is not OPEN (RB-03).
            ChallengeServiceUnavailableError: Challenge service down, timed out,
                or returned an invalid payload.
        """
        normalized_id = str(challenge_id)
        endpoint = f"/api/v1/challenges/catalog/{normalized_id}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        response = self._get_with_retries(endpoint, headers)

        if response.status_code == httpx.codes.NOT_FOUND:
            raise ChallengeNotFoundError(normalized_id)

        if response.status_code >= httpx.codes.INTERNAL_SERVER_ERROR:
            raise ChallengeServiceUnavailableError(
                f"Challenge service returned HTTP {response.status_code}"
            )

        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ChallengeServiceUnavailableError(
                f"Challenge service returned unexpected HTTP {response.status_code}"
            ) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise ChallengeServiceUnavailableError(
                "Challenge service returned invalid JSON"
            ) from exc

        if not isinstance(payload, dict):
            raise ChallengeServiceUnavailableError(
                "Challenge service returned an invalid response payload"
            )

        raw_status = payload.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise ChallengeServiceUnavailableError(
                "Challenge service response does not contain a valid status"
            )

        status = raw_status.strip().upper()
        if status != "OPEN":
            raise ChallengeNotOpenError(normalized_id, status)

        return payload

    def get_challenge_internal(
        self,
        challenge_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Fetch challenge metadata (owner company_id, title, status) via internal lookup."""
        normalized_id = str(challenge_id)
        endpoint = f"/api/v1/challenges/internal/{normalized_id}"
        auth_token = (
            token
            if token is not None
            else getattr(
                settings,
                "INTERNAL_SERVICE_TOKEN",
                "",
            )
        )
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        response = self._get_with_retries(endpoint, headers)

        if response.status_code == httpx.codes.NOT_FOUND:
            raise ChallengeNotFoundError(normalized_id)
        if response.status_code >= httpx.codes.INTERNAL_SERVER_ERROR:
            raise ChallengeServiceUnavailableError(
                f"Challenge service returned HTTP {response.status_code}"
            )

        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPStatusError, ValueError) as exc:
            raise ChallengeServiceUnavailableError(
                f"Challenge service returned invalid response: {exc}"
            ) from exc

        if not isinstance(payload, dict):
            raise ChallengeServiceUnavailableError(
                "Challenge service returned an invalid response payload"
            )

        company_id = payload.get("company_id")
        if not isinstance(company_id, str) or not company_id.strip():
            raise ChallengeServiceUnavailableError(
                "Challenge service response does not contain a valid company_id"
            )

        return payload

    def lock_challenge_in_progress(
        self,
        challenge_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Atomically transition an OPEN challenge to IN_PROGRESS in Challenge service (RB-04)."""
        normalized_id = str(challenge_id)
        endpoint = f"/api/v1/challenges/internal/{normalized_id}/lock"
        auth_token = token if token is not None else getattr(settings, "INTERNAL_SERVICE_TOKEN", "")
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        try:
            response = self._http_client.post(endpoint, headers=headers)
        except httpx.RequestError as exc:
            raise ChallengeServiceUnavailableError(
                f"Challenge service lock request failed: {exc}"
            ) from exc

        if response.status_code == httpx.codes.NOT_FOUND:
            raise ChallengeNotFoundError(normalized_id)
        if response.status_code in (httpx.codes.CONFLICT, httpx.codes.UNPROCESSABLE_ENTITY):
            raise ChallengeNotOpenError(normalized_id, "LOCKED")
        if response.status_code >= httpx.codes.INTERNAL_SERVER_ERROR:
            raise ChallengeServiceUnavailableError(
                f"Challenge service returned HTTP {response.status_code}"
            )
        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPStatusError, ValueError) as exc:
            raise ChallengeServiceUnavailableError(
                f"Challenge service returned invalid lock response: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise ChallengeServiceUnavailableError(
                "Challenge service returned an invalid lock payload"
            )
        return payload

    def close(self) -> None:
        """Release the owned HTTP connection pool."""
        if self._owns_http_client:
            self._http_client.close()

    def __enter__(self) -> ChallengeServiceClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


@lru_cache(maxsize=1)
def get_challenge_service_client() -> ChallengeServiceClient:
    """Return one process-wide client so its connection pool is reused."""
    return ChallengeServiceClient()
