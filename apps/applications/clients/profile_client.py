"""Synchronous HTTP client for student data from the Profile microservice."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import httpx
from django.conf import settings

from apps.applications.exceptions import (
    ConsentMissingError,
    ProfileServiceUnavailableError,
    StudentNotEligibleError,
    StudentProfileNotFoundError,
)

logger = logging.getLogger(__name__)


class ProfileServiceClient:
    """Synchronous HTTP client for the profile microservice internal eligibility API."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float | None = None,
        max_retries: int = 2,
        backoff_factor: float = 0.25,
        client: httpx.Client | None = None,
    ) -> None:
        """Initialize the profile service client.

        Args:
            base_url: Base URL of the profile service.
            token: Bearer JWT token with internal service scope.
            timeout: Request timeout in seconds.
            max_retries: Maximum number of retries for 5xx errors or network failures.
            backoff_factor: Multiplier for exponential backoff between retries.
            client: Optional pre-configured httpx.Client instance.
        """
        raw_url = base_url or getattr(
            settings, "PROFILE_SERVICE_URL", "http://profile:8000"
        )
        self.base_url = str(raw_url).rstrip("/")
        self.token = (
            token
            if token is not None
            else getattr(settings, "INTERNAL_SERVICE_TOKEN", "")
        )
        self.timeout = (
            float(timeout)
            if timeout is not None
            else float(getattr(settings, "PROFILE_SERVICE_TIMEOUT_SECONDS", 10.0))
        )
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor

        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            limits = httpx.Limits(max_keepalive_connections=10, max_connections=20)
            self._client = httpx.Client(
                timeout=self.timeout,
                limits=limits,
                trust_env=False,
            )
            self._owns_client = True

    def close(self) -> None:
        """Close underlying HTTP client connections."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ProfileServiceClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def check_eligibility(
        self,
        student_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Query the internal eligibility endpoint of the profile microservice.

        Validates whether a student is in semesters 6-10 and has accepted the
        mandatory Habeas Data consent (RB-02).

        Args:
            student_id: UUID of the student to query.
            token: Optional override token for Authorization header.

        Returns:
            Dictionary containing student eligibility and profile details:
            {
                "user_id": "<uuid>",
                "is_eligible": True,
                "current_semester": 7,
                "has_consent": True,
                "contact_info": {"email": "...", "phone": "..."}
            }

        Raises:
            StudentProfileNotFoundError: Student does not exist in Profile service.
            ConsentMissingError: Student has not accepted Habeas Data consent.
            StudentNotEligibleError: Student is not eligible (semester outside 6-10).
            ProfileServiceUnavailableError: Service returned 5xx, timed out, or
                the connection failed.
        """
        url = f"{self.base_url}/api/v1/profiles/internal/{student_id}/eligibility"
        auth_token = token if token is not None else self.token

        headers: dict[str, str] = {
            "Accept": "application/json",
        }
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        last_exception: Exception | None = None
        response: httpx.Response | None = None

        total_attempts = self.max_retries + 1
        for attempt in range(total_attempts):
            try:
                response = self._client.get(url, headers=headers)
                if response.status_code >= 500:
                    if attempt < self.max_retries:
                        logger.warning(
                            "Profile service returned status %d on attempt %d/%d; "
                            "retrying...",
                            response.status_code,
                            attempt + 1,
                            total_attempts,
                        )
                        time.sleep(self.backoff_factor * (2**attempt))
                        continue
                    raise ProfileServiceUnavailableError(
                        f"Profile service returned server error {response.status_code}."
                    )
                # Success or client-side error (4xx) - do not retry 4xx
                break
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.TransportError,
            ) as exc:
                last_exception = exc
                if attempt < self.max_retries:
                    logger.warning(
                        "Network error connecting to Profile service on attempt "
                        "%d/%d: %s; retrying...",
                        attempt + 1,
                        total_attempts,
                        exc,
                    )
                    time.sleep(self.backoff_factor * (2**attempt))
                    continue
                raise ProfileServiceUnavailableError(
                    "Profile service communication error after "
                    f"{total_attempts} attempts: {exc}"
                ) from exc

        if response is None:
            raise ProfileServiceUnavailableError(
                f"Profile service unavailable: {last_exception}"
            )

        if response.status_code == 404:
            raise StudentProfileNotFoundError(
                "Student profile not found for the specified user."
            )

        if response.status_code in (401, 403):
            raise ProfileServiceUnavailableError(
                "Application service is unauthorized to access Profile eligibility."
            )

        if response.status_code != 200:
            raise ProfileServiceUnavailableError(
                f"Profile service returned unexpected status {response.status_code}."
            )

        try:
            data = response.json()
        except Exception as exc:
            raise ProfileServiceUnavailableError(
                "Profile service returned invalid JSON response."
            ) from exc

        # RB-02: Habeas data consent verification
        has_consent = bool(data.get("has_consent", False))
        if not has_consent:
            raise ConsentMissingError(
                "Student has not provided mandatory Habeas Data consent."
            )

        # RB-02: Semester range [6, 10] verification
        current_semester = data.get("current_semester")
        is_eligible = bool(data.get("is_eligible", False))

        if (
            not is_eligible
            or current_semester is None
            or not (6 <= int(current_semester) <= 10)
        ):
            raise StudentNotEligibleError(
                f"Student in semester {current_semester} is not academically "
                "eligible (semesters 6-10 required)."
            )

        return data

    def get_student_contact(
        self,
        student_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve student contact channels from the internal eligibility endpoint (RB-05)."""
        url = f"{self.base_url}/api/v1/profiles/internal/{student_id}/eligibility"
        auth_token = token if token is not None else self.token
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        try:
            response = self._client.get(url, headers=headers)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.TransportError) as exc:
            raise ProfileServiceUnavailableError(
                f"Profile service communication error: {exc}"
            ) from exc

        if response.status_code == 404:
            raise StudentProfileNotFoundError("Student profile not found for the specified user.")
        if response.status_code != 200:
            raise ProfileServiceUnavailableError(
                f"Profile service returned unexpected status {response.status_code}."
            )
        data = response.json()
        contact_info = data.get("contact_info") if isinstance(data, dict) else {}
        return contact_info if isinstance(contact_info, dict) else {}

    def get_company_contact(
        self,
        company_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve company contact channels from the protected internal endpoint (RB-05)."""
        url = f"{self.base_url}/api/v1/profiles/internal/companies/{company_id}/contact"
        auth_token = token if token is not None else self.token
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        response: httpx.Response | None = None
        last_exception: Exception | None = None
        total_attempts = self.max_retries + 1

        for attempt in range(total_attempts):
            try:
                response = self._client.get(url, headers=headers)
                if response.status_code >= 500:
                    if attempt < self.max_retries:
                        time.sleep(self.backoff_factor * (2**attempt))
                        continue
                    raise ProfileServiceUnavailableError(
                        f"Profile service returned unexpected status {response.status_code}."
                    )
                break
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.TransportError,
            ) as exc:
                last_exception = exc
                if attempt < self.max_retries:
                    time.sleep(self.backoff_factor * (2**attempt))
                    continue
                raise ProfileServiceUnavailableError(
                    f"Profile service communication error: {exc}"
                ) from exc

        if response is None:
            raise ProfileServiceUnavailableError(
                f"Profile service communication error: {last_exception}"
            )

        if response.status_code == httpx.codes.NOT_FOUND:
            raise ProfileServiceUnavailableError(
                "Company contact details are unavailable."
            )
        if response.status_code != httpx.codes.OK:
            raise ProfileServiceUnavailableError(
                f"Profile service returned unexpected status {response.status_code}."
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProfileServiceUnavailableError(
                "Profile service returned invalid JSON response."
            ) from exc

        contact_info = data.get("contact_info") if isinstance(data, dict) else None
        if not isinstance(contact_info, dict):
            raise ProfileServiceUnavailableError(
                "Profile service returned invalid company contact data."
            )

        return {
            "business_name": data.get("business_name"),
            **contact_info,
        }

    def get_student_public_profile(
        self,
        student_id: uuid.UUID | str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve a student's academic public profile without private contact channels."""
        url = f"{self.base_url}/api/v1/profiles/students/{student_id}/public"
        auth_token = token if token is not None else self.token
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        response: httpx.Response | None = None
        last_exception: Exception | None = None
        total_attempts = self.max_retries + 1

        for attempt in range(total_attempts):
            try:
                response = self._client.get(url, headers=headers)
                if response.status_code >= 500:
                    if attempt < self.max_retries:
                        time.sleep(self.backoff_factor * (2**attempt))
                        continue
                    raise ProfileServiceUnavailableError(
                        f"Profile service returned server error {response.status_code}."
                    )
                break
            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.TransportError,
            ) as exc:
                last_exception = exc
                if attempt < self.max_retries:
                    time.sleep(self.backoff_factor * (2**attempt))
                    continue
                raise ProfileServiceUnavailableError(
                    "Profile service communication error after "
                    f"{total_attempts} attempts: {exc}"
                ) from exc

        if response is None:
            raise ProfileServiceUnavailableError(
                f"Profile service unavailable: {last_exception}"
            )

        if response.status_code == httpx.codes.NOT_FOUND:
            raise StudentProfileNotFoundError(
                "Student profile not found for the specified user."
            )
        if response.status_code != httpx.codes.OK:
            raise ProfileServiceUnavailableError(
                f"Profile service returned unexpected status {response.status_code}."
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProfileServiceUnavailableError(
                "Profile service returned invalid JSON response."
            ) from exc

        if not isinstance(data, dict):
            raise ProfileServiceUnavailableError(
                "Profile service returned an invalid student profile payload."
            )

        # Strip any private contact fields defensively (Law 1581 / RB-05).
        return {
            key: value
            for key, value in data.items()
            if key not in {"contact_email", "contact_phone", "email", "phone"}
        }
