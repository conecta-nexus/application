"""Tests for student application voluntary cancellation and RB-03 slot freeing (#27)."""

from __future__ import annotations

import uuid

import pytest
import respx
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.core.authentication import StatelessJWTUser

CHALLENGE_BASE_URL = "http://challenge:8000"
PROFILE_BASE_URL = "http://profile:8000"
MOTIVATION = (
    "Student motivation letter detailing full interest and readiness for this project."
)

pytestmark = pytest.mark.django_db


def _student_user(user_id: uuid.UUID | None = None) -> StatelessJWTUser:
    uid = user_id or uuid.uuid4()
    return StatelessJWTUser(
        {
            "sub": str(uid),
            "email": "student@ufps.edu.co",
            "role": "STUDENT",
            "is_active": True,
        }
    )


def test_cancel_application_transitions_pending_to_cancelled() -> None:
    """Owner student can cancel a PENDING application and receive 200 CANCELLED."""
    student = _student_user()
    application = Application.objects.create(
        student_id=student.id,
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=Application.Status.PENDING,
    )

    client = APIClient()
    client.force_authenticate(user=student)
    response = client.post(f"/api/v1/applications/{application.id}/cancel/", format="json")

    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] == Application.Status.CANCELLED
    application.refresh_from_db()
    assert application.status == Application.Status.CANCELLED


def test_cancel_application_rejects_other_student_with_403() -> None:
    """A different student attempting withdrawal receives 403 Forbidden."""
    owner_id = uuid.uuid4()
    other_student = _student_user()
    application = Application.objects.create(
        student_id=owner_id,
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=Application.Status.PENDING,
    )

    client = APIClient()
    client.force_authenticate(user=other_student)
    response = client.post(f"/api/v1/applications/{application.id}/cancel/", format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    application.refresh_from_db()
    assert application.status == Application.Status.PENDING


@pytest.mark.parametrize(
    "terminal_status",
    [
        Application.Status.ACCEPTED,
        Application.Status.REJECTED,
        Application.Status.CANCELLED,
    ],
)
def test_cancel_application_rejects_non_pending_with_422(terminal_status: str) -> None:
    """Non-PENDING applications cannot be withdrawn and return HTTP 422."""
    student = _student_user()
    application = Application.objects.create(
        student_id=student.id,
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=terminal_status,
    )

    client = APIClient()
    client.force_authenticate(user=student)
    response = client.post(f"/api/v1/applications/{application.id}/cancel/", format="json")

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    application.refresh_from_db()
    assert application.status == terminal_status


def test_cancel_application_requires_student_role_and_returns_404_when_missing() -> None:
    """Reject non-student callers with 403 and missing UUIDs with 404."""
    company = StatelessJWTUser(
        {"sub": str(uuid.uuid4()), "email": "corp@nexus.co", "role": "COMPANY", "is_active": True}
    )
    client = APIClient()
    client.force_authenticate(user=company)
    forbidden = client.post(f"/api/v1/applications/{uuid.uuid4()}/cancel/", format="json")
    assert forbidden.status_code == status.HTTP_403_FORBIDDEN

    client.force_authenticate(user=_student_user())
    not_found = client.post(f"/api/v1/applications/{uuid.uuid4()}/cancel/", format="json")
    assert not_found.status_code == status.HTTP_404_NOT_FOUND


@respx.mock
def test_cancel_application_frees_rb03_slot_for_fresh_submission() -> None:
    """After cancelling a PENDING application, the student can apply again to the same challenge."""
    student = _student_user()
    challenge_id = uuid.uuid4()
    first = Application.objects.create(
        student_id=student.id,
        challenge_id=challenge_id,
        motivation_letter=MOTIVATION,
        status=Application.Status.PENDING,
    )

    client = APIClient()
    client.force_authenticate(user=student)
    cancel_resp = client.post(f"/api/v1/applications/{first.id}/cancel/", format="json")
    assert cancel_resp.status_code == status.HTTP_200_OK

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/catalog/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "status": "OPEN", "company_id": str(uuid.uuid4())},
    )
    respx.get(
        f"{PROFILE_BASE_URL}/api/v1/profiles/internal/{student.id}/eligibility"
    ).respond(
        200,
        json={
            "user_id": str(student.id),
            "is_eligible": True,
            "current_semester": 8,
            "has_consent": True,
        },
    )

    reapply_resp = client.post(
        "/api/v1/applications/",
        {
            "challenge_id": str(challenge_id),
            "motivation_letter": "Second thoughtful motivation letter spanning over fifty chars.",
        },
        format="json",
    )
    assert reapply_resp.status_code == status.HTTP_201_CREATED
    assert Application.objects.filter(student_id=student.id, challenge_id=challenge_id).count() == 2
