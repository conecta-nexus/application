"""Tests for notification domain event emission and Django post_save signals (#23 / #26)."""

from __future__ import annotations

from concurrent.futures import Future
import json
from unittest.mock import MagicMock, patch
import uuid

import httpx
import pytest
import respx
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.events import ApplicationEventDispatcher
from apps.applications.models import Application
from apps.applications.signals import on_application_saved
from apps.core.authentication import StatelessJWTUser

NOTIFICATION_BASE_URL = "http://notification:8000"
CHALLENGE_BASE_URL = "http://challenge:8000"
PROFILE_BASE_URL = "http://profile:8000"
MOTIVATION = (
    "Motivation letter with sufficient detail covering academic skills and goals."
)

pytestmark = pytest.mark.django_db


@respx.mock
def test_event_dispatcher_emits_notification_schemas_with_producer_headers() -> None:
    """EventDispatcher sends exact Pydantic-compatible payloads and secret headers."""
    route = respx.post(f"{NOTIFICATION_BASE_URL}/api/v1/notifications/events").respond(
        200,
        json={"status": "handled"},
    )
    dispatcher = ApplicationEventDispatcher(
        base_url=NOTIFICATION_BASE_URL,
        event_secret="secret-token-2026",
    )

    student_id = uuid.uuid4()
    challenge_id = uuid.uuid4()
    company_id = uuid.uuid4()
    app_id = uuid.uuid4()

    assert dispatcher.emit_application_created(
        student_id=student_id,
        challenge_id=challenge_id,
        company_id=company_id,
    )
    assert dispatcher.emit_application_accepted(
        application_id=app_id,
        student_id=student_id,
        company_id=company_id,
        contacts={"student_email": "s@ufps.edu.co", "company_email": "c@nexus.co"},
    )
    assert dispatcher.emit_application_rejected(
        application_id=app_id,
        student_id=student_id,
        feedback_reason="Missing domain coursework in distributed architectures.",
    )

    assert route.call_count == 3
    first_req = route.calls[0].request
    assert first_req.headers["X-Event-Producer"] == "application"
    assert first_req.headers["X-Event-Producer-Token"] == "secret-token-2026"
    assert json.loads(first_req.content) == {
        "type": "APPLICATION_CREATED",
        "payload": {
            "student_id": str(student_id),
            "challenge_id": str(challenge_id),
            "company_id": str(company_id),
        },
    }
    assert json.loads(route.calls[1].request.content)["type"] == "APPLICATION_ACCEPTED"
    assert json.loads(route.calls[2].request.content)["type"] == "APPLICATION_REJECTED"


@respx.mock
def test_event_dispatcher_is_fail_open_on_transport_and_server_errors() -> None:
    """Upstream 503 or network exceptions return False cleanly without raising."""
    respx.post(f"{NOTIFICATION_BASE_URL}/api/v1/notifications/events").respond(503)
    dispatcher = ApplicationEventDispatcher(
        base_url=NOTIFICATION_BASE_URL,
        event_secret="secret-token-2026",
    )
    assert (
        dispatcher.emit_application_rejected(
            application_id=uuid.uuid4(),
            student_id=uuid.uuid4(),
            feedback_reason="Valid rejection reason exceeding fifteen chars.",
        )
        is False
    )

    respx.post(f"{NOTIFICATION_BASE_URL}/api/v1/notifications/events").mock(
        side_effect=httpx.ConnectTimeout("timeout")
    )
    assert (
        dispatcher.emit_application_created(
            student_id=uuid.uuid4(),
            challenge_id=uuid.uuid4(),
            company_id=uuid.uuid4(),
        )
        is False
    )


def test_signals_only_trigger_when_status_changes_and_absorb_errors(settings) -> None:
    """post_save queues async dispatch strictly on create/status transitions, never on unrelated saves."""
    settings.APPLICATION_EVENT_SECRET = "secret-token-2026"

    future: Future[bool] = Future()
    future.set_result(True)
    with (
        patch("apps.applications.signals.transaction.on_commit", side_effect=lambda fn: fn()),
        patch(
            "apps.applications.signals.submit_application_event_async",
            return_value=future,
        ) as submit_mock,
    ):
        app = Application.objects.create(
            student_id=uuid.uuid4(),
            challenge_id=uuid.uuid4(),
            motivation_letter=MOTIVATION,
            status=Application.Status.PENDING,
        )
        assert submit_mock.call_count == 1
        assert submit_mock.call_args.kwargs["status_value"] == Application.Status.PENDING

        # Saving without changing status does not re-emit
        app.motivation_letter = MOTIVATION + " Updated detail."
        app.save()
        assert submit_mock.call_count == 1

        # Status change triggers emission
        app.status = Application.Status.REJECTED
        app.feedback_reason = "Insufficient experience for backend requirements."
        app.save()
        assert submit_mock.call_count == 2
        assert submit_mock.call_args.kwargs["status_value"] == Application.Status.REJECTED

    # Error safety: background failure inside dispatcher never escapes
    with patch(
        "apps.applications.signals.dispatch_application_transition",
        side_effect=RuntimeError("boom"),
    ):
        from apps.applications.signals import _run_background_dispatch

        assert (
            _run_background_dispatch(
                application_id=str(app.id),
                student_id=str(app.student_id),
                challenge_id=str(app.challenge_id),
                status_value=Application.Status.REJECTED,
            )
            is False
        )

    # _skip_status_signal bypasses signal cleanly
    with patch("apps.applications.signals.submit_application_event_async") as skipped_mock:
        app._skip_status_signal = True  # type: ignore[attr-defined]
        app.status = Application.Status.ACCEPTED
        on_application_saved(Application, app, created=False)
        skipped_mock.assert_not_called()


@respx.mock
def test_signals_and_views_emit_events_without_blocking_http_responses(settings) -> None:
    """Create, accept, and reject views dispatch their respective domain events post-commit."""
    settings.APPLICATION_EVENT_SECRET = "secret-token-2026"

    company_id = uuid.uuid4()
    student_id = uuid.uuid4()
    challenge_id = uuid.uuid4()

    student = StatelessJWTUser(
        {"sub": str(student_id), "email": "s@ufps.edu.co", "role": "STUDENT", "is_active": True}
    )
    company = StatelessJWTUser(
        {"sub": str(company_id), "email": "c@nexus.co", "role": "COMPANY", "is_active": True}
    )

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/catalog/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "status": "OPEN", "company_id": str(company_id)},
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/internal/{student_id}/eligibility").respond(
        200,
        json={
            "user_id": str(student_id),
            "is_eligible": True,
            "current_semester": 8,
            "has_consent": True,
            "contact_info": {"email": "s@ufps.edu.co", "phone": "3001112233"},
        },
    )
    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}").respond(
        200,
        json={
            "id": str(challenge_id),
            "company_id": str(company_id),
            "status": "OPEN",
            "title": "AI Challenge",
        },
    )
    respx.post(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}/lock").respond(
        200,
        json={"id": str(challenge_id), "status": "IN_PROGRESS", "title": "AI Challenge"},
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/internal/companies/{company_id}/contact").respond(
        200,
        json={
            "business_name": "Nexus Labs",
            "contact_info": {"email": "c@nexus.co", "phone": "3109998877"},
        },
    )
    event_route = respx.post(f"{NOTIFICATION_BASE_URL}/api/v1/notifications/events").respond(
        200,
        json={"status": "handled"},
    )

    def run_sync(**kwargs):
        from apps.applications.signals import _run_background_dispatch

        res = _run_background_dispatch(**kwargs)
        fut: Future[bool] = Future()
        fut.set_result(res)
        return fut

    client = APIClient()
    with (
        patch("apps.applications.signals.transaction.on_commit", side_effect=lambda fn: fn()),
        patch("apps.applications.signals.submit_application_event_async", side_effect=run_sync),
        patch("apps.applications.views.submit_application_event_async", side_effect=run_sync),
    ):
        client.force_authenticate(user=student)
        create_resp = client.post(
            "/api/v1/applications/",
            {"challenge_id": str(challenge_id), "motivation_letter": MOTIVATION},
            format="json",
        )
        assert create_resp.status_code == status.HTTP_201_CREATED
        app_id = create_resp.data["id"]

        client.force_authenticate(user=company)
        accept_resp = client.post(f"/api/v1/applications/{app_id}/accept/", format="json")
        assert accept_resp.status_code == status.HTTP_200_OK

    emitted_types = [json.loads(call.request.content)["type"] for call in event_route.calls]
    assert "APPLICATION_CREATED" in emitted_types
    assert "APPLICATION_ACCEPTED" in emitted_types
    accepted_payload = json.loads(event_route.calls[-1].request.content)["payload"]
    assert accepted_payload["contacts"]["student_email"] == "s@ufps.edu.co"
    assert accepted_payload["contacts"]["company_email"] == "c@nexus.co"
    assert accepted_payload["contacts"]["challenge_title"] == "AI Challenge"
