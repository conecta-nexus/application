"""Contract tests for the student application consultation endpoints."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
import respx
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.core.authentication import StatelessJWTUser

CHALLENGE_BASE_URL = "http://challenge:8000"
PROFILE_BASE_URL = "http://profile:8000"
MOTIVATION = (
    "I have the academic background and technical skills required for this challenge."
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture
def student_user() -> StatelessJWTUser:
    return StatelessJWTUser(
        {
            "sub": str(uuid.uuid4()),
            "email": "student@ufps.edu.co",
            "role": "STUDENT",
            "is_active": True,
        }
    )


def create_application(
    student_id: uuid.UUID,
    *,
    status_value: str = Application.Status.PENDING,
    feedback_reason: str | None = None,
) -> Application:
    """Persist an application with concise test defaults."""
    return Application.objects.create(
        student_id=student_id,
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=status_value,
        feedback_reason=feedback_reason,
    )


def test_student_applications_list_requires_authentication(
    api_client: APIClient,
) -> None:
    response = api_client.get("/api/v1/applications/me/")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_student_applications_list_rejects_non_student_role(
    api_client: APIClient,
) -> None:
    company = StatelessJWTUser(
        {
            "sub": str(uuid.uuid4()),
            "email": "company@example.com",
            "role": "COMPANY",
            "is_active": True,
        }
    )
    api_client.force_authenticate(user=company)

    response = api_client.get("/api/v1/applications/me/")

    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_student_applications_list_is_paginated_scoped_and_newest_first(
    api_client: APIClient,
    student_user: StatelessJWTUser,
) -> None:
    api_client.force_authenticate(user=student_user)
    older = create_application(student_user.id)
    newer = create_application(student_user.id)
    create_application(uuid.uuid4())
    now = timezone.now()
    Application.objects.filter(pk=older.pk).update(created_at=now - timedelta(days=1))
    Application.objects.filter(pk=newer.pk).update(created_at=now)

    response = api_client.get("/api/v1/applications/me/?page=1&page_size=1")

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["count"] == 2
    assert len(payload["results"]) == 1
    assert payload["results"][0]["id"] == str(newer.id)
    assert payload["next"] is not None


def test_student_applications_detail_hides_another_students_record(
    api_client: APIClient,
    student_user: StatelessJWTUser,
) -> None:
    api_client.force_authenticate(user=student_user)
    foreign_application = create_application(uuid.uuid4())

    response = api_client.get(f"/api/v1/applications/{foreign_application.id}/")

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_student_applications_pending_detail_omits_conditional_fields(
    api_client: APIClient,
    student_user: StatelessJWTUser,
) -> None:
    api_client.force_authenticate(user=student_user)
    application = create_application(student_user.id)

    response = api_client.get(f"/api/v1/applications/{application.id}/")

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["status"] == Application.Status.PENDING
    assert "feedback_reason" not in payload
    assert "company_contact" not in payload


def test_student_applications_rejected_detail_includes_feedback_only(
    api_client: APIClient,
    student_user: StatelessJWTUser,
) -> None:
    api_client.force_authenticate(user=student_user)
    feedback = "The required backend experience was not demonstrated."
    application = create_application(
        student_user.id,
        status_value=Application.Status.REJECTED,
        feedback_reason=feedback,
    )

    response = api_client.get(f"/api/v1/applications/{application.id}/")

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["feedback_reason"] == feedback
    assert "company_contact" not in payload


@respx.mock
def test_student_applications_accepted_detail_includes_company_contact_only(
    api_client: APIClient,
    student_user: StatelessJWTUser,
) -> None:
    api_client.force_authenticate(user=student_user)
    application = create_application(
        student_user.id,
        status_value=Application.Status.ACCEPTED,
    )
    company_id = uuid.uuid4()
    respx.get(
        f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{application.challenge_id}"
    ).respond(
        status.HTTP_200_OK,
        json={
            "id": str(application.challenge_id),
            "company_id": str(company_id),
            "title": "Plataforma IoT Logística",
            "status": "IN_PROGRESS",
        },
    )
    respx.get(
        f"{PROFILE_BASE_URL}/api/v1/profiles/internal/companies/{company_id}/contact"
    ).respond(
        status.HTTP_200_OK,
        json={
            "user_id": str(company_id),
            "business_name": "Acme Technology SAS",
            "contact_info": {
                "name": "Laura Gomez",
                "email": "contact@acme.example",
                "phone": "+57 300 555 0101",
            },
        },
    )

    response = api_client.get(f"/api/v1/applications/{application.id}/")

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload["challenge_title"] == "Plataforma IoT Logística"
    assert payload["company_contact"] == {
        "business_name": "Acme Technology SAS",
        "name": "Laura Gomez",
        "email": "contact@acme.example",
        "phone": "+57 300 555 0101",
    }
    assert "feedback_reason" not in payload


@respx.mock
def test_student_applications_accepted_detail_fails_closed_when_contact_is_unavailable(
    api_client: APIClient,
    student_user: StatelessJWTUser,
) -> None:
    api_client.force_authenticate(user=student_user)
    application = create_application(
        student_user.id,
        status_value=Application.Status.ACCEPTED,
    )
    company_id = uuid.uuid4()
    respx.get(
        f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{application.challenge_id}"
    ).respond(
        status.HTTP_200_OK,
        json={
            "id": str(application.challenge_id),
            "company_id": str(company_id),
            "status": "IN_PROGRESS",
        },
    )
    respx.get(
        f"{PROFILE_BASE_URL}/api/v1/profiles/internal/companies/{company_id}/contact"
    ).respond(status.HTTP_503_SERVICE_UNAVAILABLE)

    response = api_client.get(f"/api/v1/applications/{application.id}/")

    assert response.status_code == status.HTTP_502_BAD_GATEWAY
    assert response.json() == {"detail": "Unable to retrieve company contact details."}
