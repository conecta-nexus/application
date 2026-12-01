"""Tests for application rejection endpoint requiring mandatory feedback (#21)."""

from __future__ import annotations

import uuid

import pytest
import respx
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.core.authentication import StatelessJWTUser

CHALLENGE_BASE_URL = "http://challenge:8000"
MOTIVATION = (
    "Candidate motivation explaining relevant coursework and engineering strengths."
)

pytestmark = pytest.mark.django_db


def _company_user(company_id: uuid.UUID | None = None) -> StatelessJWTUser:
    cid = company_id or uuid.uuid4()
    return StatelessJWTUser(
        {
            "sub": str(cid),
            "email": "company@nexus.co",
            "role": "COMPANY",
            "is_active": True,
        }
    )


@respx.mock
def test_reject_application_success_preserves_open_challenge() -> None:
    """Valid rejection saves feedback_reason, returns REJECTED, and never calls lock."""
    company = _company_user()
    challenge_id = uuid.uuid4()
    application = Application.objects.create(
        student_id=uuid.uuid4(),
        challenge_id=challenge_id,
        motivation_letter=MOTIVATION,
        status=Application.Status.PENDING,
    )

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "company_id": str(company.id), "status": "OPEN"},
    )
    lock_route = respx.post(
        f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}/lock"
    ).respond(200, json={})

    client = APIClient()
    client.force_authenticate(user=company)
    reason = "We selected profiles with stronger PostgreSQL optimization experience."
    response = client.post(
        f"/api/v1/applications/{application.id}/reject/",
        {"feedback_reason": f"  {reason}  "},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] == Application.Status.REJECTED
    assert response.data["feedback_reason"] == reason
    assert lock_route.call_count == 0
    application.refresh_from_db()
    assert application.status == Application.Status.REJECTED
    assert application.feedback_reason == reason


@pytest.mark.parametrize("payload", [{}, {"feedback_reason": ""}, {"feedback_reason": "   too short   "}])
def test_reject_application_requires_min_15_char_feedback(payload: dict[str, str]) -> None:
    """Empty or < 15-char explanation returns HTTP 400 without mutating status."""
    company = _company_user()
    application = Application.objects.create(
        student_id=uuid.uuid4(),
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=Application.Status.PENDING,
    )

    client = APIClient()
    client.force_authenticate(user=company)
    response = client.post(
        f"/api/v1/applications/{application.id}/reject/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    application.refresh_from_db()
    assert application.status == Application.Status.PENDING


@respx.mock
def test_reject_application_forbids_non_owner_and_rejects_terminal_state() -> None:
    """Non-owner receives 403 and already-decided applications return 409 Conflict."""
    owner_id = uuid.uuid4()
    other_company = _company_user()
    challenge_id = uuid.uuid4()
    application = Application.objects.create(
        student_id=uuid.uuid4(),
        challenge_id=challenge_id,
        motivation_letter=MOTIVATION,
        status=Application.Status.ACCEPTED,
    )

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "company_id": str(owner_id), "status": "IN_PROGRESS"},
    )

    client = APIClient()
    client.force_authenticate(user=other_company)
    forbidden = client.post(
        f"/api/v1/applications/{application.id}/reject/",
        {"feedback_reason": "Valid explanatory feedback spanning at least fifteen chars."},
        format="json",
    )
    assert forbidden.status_code == status.HTTP_403_FORBIDDEN

    client.force_authenticate(user=_company_user(owner_id))
    conflict = client.post(
        f"/api/v1/applications/{application.id}/reject/",
        {"feedback_reason": "Valid explanatory feedback spanning at least fifteen chars."},
        format="json",
    )
    assert conflict.status_code == status.HTTP_409_CONFLICT
