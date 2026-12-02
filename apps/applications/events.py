"""Non-blocking HTTP domain event dispatcher for the Notification microservice (HU-12 / HU-13)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)


class ApplicationEventDispatcher:
    """Emit application lifecycle events to Notification service without blocking transactions."""

    def __init__(
        self,
        base_url: str | None = None,
        event_secret: str | None = None,
        timeout: float | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        raw_url = (
            base_url
            if base_url is not None
            else getattr(settings, "NOTIFICATION_SERVICE_URL", "http://notification:8000")
        )
        self.base_url = str(raw_url).rstrip("/")
        self.event_secret = (
            event_secret
            if event_secret is not None
            else str(getattr(settings, "APPLICATION_EVENT_SECRET", "") or "")
        )
        self.timeout = (
            timeout
            if timeout is not None
            else float(getattr(settings, "NOTIFICATION_SERVICE_TIMEOUT_SECONDS", 10.0))
        )
        self._explicit_client = client is not None
        self._client = client

    def is_enabled(self) -> bool:
        """Return True when target URL and producer secret (or injected client) are available."""
        return bool(self.base_url and (self.event_secret or self._explicit_client))

    def dispatch_event(self, event_type: str, payload: dict[str, Any]) -> bool:
        """Send a domain event to POST /api/v1/notifications/events cleanly and fail-open."""
        if not self.is_enabled():
            logger.debug(
                "Skipping %s dispatch because notification producer secret is not configured.",
                event_type,
            )
            return False

        url = f"{self.base_url}/api/v1/notifications/events"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Event-Producer": "application",
            "X-Event-Producer-Token": self.event_secret,
        }
        body = {
            "type": event_type,
            "payload": payload,
        }

        client = self._client or httpx.Client(timeout=self.timeout, trust_env=False)
        try:
            response = client.post(url, json=body, headers=headers)
            if response.status_code >= 400:
                logger.warning(
                    "Notification service rejected %s event with HTTP %s: %s",
                    event_type,
                    response.status_code,
                    response.text[:300],
                )
                return False
            return True
        except Exception as exc:
            logger.warning(
                "Failed dispatching %s event to %s: %s",
                event_type,
                url,
                exc,
            )
            return False
        finally:
            if not self._explicit_client:
                client.close()

    def emit_application_created(
        self,
        *,
        student_id: uuid.UUID | str,
        challenge_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
    ) -> bool:
        """Emit APPLICATION_CREATED when a student submits a new application."""
        return self.dispatch_event(
            "APPLICATION_CREATED",
            {
                "student_id": str(student_id),
                "challenge_id": str(challenge_id),
                "company_id": str(company_id),
            },
        )

    def emit_application_accepted(
        self,
        *,
        application_id: uuid.UUID | str,
        student_id: uuid.UUID | str,
        company_id: uuid.UUID | str,
        contacts: dict[str, Any] | None = None,
    ) -> bool:
        """Emit APPLICATION_ACCEPTED with reciprocal contact metadata for emails and alerts."""
        return self.dispatch_event(
            "APPLICATION_ACCEPTED",
            {
                "application_id": str(application_id),
                "student_id": str(student_id),
                "company_id": str(company_id),
                "contacts": contacts if isinstance(contacts, dict) else {},
            },
        )

    def emit_application_rejected(
        self,
        *,
        application_id: uuid.UUID | str,
        student_id: uuid.UUID | str,
        feedback_reason: str,
    ) -> bool:
        """Emit APPLICATION_REJECTED with mandatory explanatory feedback."""
        cleaned_reason = str(feedback_reason or "").strip()
        if not cleaned_reason:
            logger.warning(
                "Skipping APPLICATION_REJECTED dispatch for %s without feedback_reason.",
                application_id,
            )
            return False
        return self.dispatch_event(
            "APPLICATION_REJECTED",
            {
                "application_id": str(application_id),
                "student_id": str(student_id),
                "feedback_reason": cleaned_reason,
            },
        )


def build_accepted_event_contacts(
    *,
    student_contact: dict[str, Any] | None = None,
    company_contact: dict[str, Any] | None = None,
    student_name: str | None = None,
    challenge_title: str | None = None,
) -> dict[str, str | None]:
    """Build flat contact metadata matching notification runtime email handlers."""
    student = student_contact if isinstance(student_contact, dict) else {}
    company = company_contact if isinstance(company_contact, dict) else {}
    return {
        "student_email": student.get("email"),
        "student_phone": student.get("phone"),
        "student_name": student_name or student.get("name"),
        "company_email": company.get("email"),
        "company_phone": company.get("phone"),
        "company_name": company.get("business_name") or company.get("name"),
        "challenge_title": challenge_title,
    }


def get_event_dispatcher() -> ApplicationEventDispatcher:
    """Factory returning a default ApplicationEventDispatcher instance."""
    return ApplicationEventDispatcher()
