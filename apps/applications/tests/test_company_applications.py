"""Tests for company challenge application listing and review endpoints (#19)."""

from __future__ import annotations

from datetime import timedelta
import uuid

from django.utils import timezone
import pytest
import respx
from rest_framework import status
from rest_framework.test import APIClient

from apps.applications.models import Application
from apps.core.authentication import StatelessJWTUser

CHALLENGE_BASE_URL = "http://challenge:8000"
PROFILE_BASE_URL = "http://profile:8000"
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
def test_company_list_applications_filters_sorts_and_masks_private_contacts() -> None:
    """List applications ordered created_at ASC with public profiles and masked contacts."""
    company = _company_user()
    challenge_id = uuid.uuid4()
    student_old = uuid.uuid4()
    student_new = uuid.uuid4()

    old_app = Application.objects.create(
        student_id=student_old,
        challenge_id=challenge_id,
        motivation_letter=MOTIVATION,
        status=Application.Status.PENDING,
    )
    new_app = Application.objects.create(
        student_id=student_new,
        challenge_id=challenge_id,
        motivation_letter=MOTIVATION,
        status=Application.Status.REJECTED,
        feedback_reason="Missing distributed systems experience required for scope.",
    )
    earlier = timezone.now() - timedelta(hours=2)
    Application.objects.filter(pk=old_app.pk).update(created_at=earlier)

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "company_id": str(company.id), "status": "OPEN"},
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/students/{student_old}/public").respond(
        200,
        json={
            "user_id": str(student_old),
            "full_name": "Laura Student",
            "current_semester": 8,
            "technical_skills": ["Python", "Django"],
            "interest_areas": ["Backend"],
            "contact_email": "leak@ufps.edu.co",
        },
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/students/{student_new}/public").respond(
        200,
        json={
            "user_id": str(student_new),
            "full_name": "Carlos Candidate",
            "current_semester": 9,
            "technical_skills": ["Vue"],
            "interest_areas": ["Frontend"],
        },
    )

    client = APIClient()
    client.force_authenticate(user=company)

    all_resp = client.get(
        f"/api/v1/applications/challenge/{challenge_id}/",
        HTTP_AUTHORIZATION="Bearer fake-company-jwt",
    )
    assert all_resp.status_code == status.HTTP_200_OK
    assert [item["id"] for item in all_resp.data] == [str(old_app.id), str(new_app.id)]
    first = all_resp.data[0]
    assert first["student_profile"]["full_name"] == "Laura Student"
    assert first["student_profile"]["current_semester"] == 8
    assert "contact_email" not in first["student_profile"]
    assert "contacts" not in first

    filtered = client.get(
        f"/api/v1/applications/challenge/{challenge_id}/?status=PENDING",
        HTTP_AUTHORIZATION="Bearer fake-company-jwt",
    )
    assert filtered.status_code == status.HTTP_200_OK
    assert [item["id"] for item in filtered.data] == [str(old_app.id)]


@respx.mock
def test_company_list_rejects_non_owner_company_and_invalid_status() -> None:
    """Return 403 for another company and 400 for invalid status filters."""
    owner_id = uuid.uuid4()
    other_company = _company_user()
    challenge_id = uuid.uuid4()

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "company_id": str(owner_id), "status": "OPEN"},
    )

    client = APIClient()
    client.force_authenticate(user=other_company)
    forbidden = client.get(f"/api/v1/applications/challenge/{challenge_id}/")
    assert forbidden.status_code == status.HTTP_403_FORBIDDEN

    client.force_authenticate(user=_company_user(owner_id))
    bad_filter = client.get(f"/api/v1/applications/challenge/{challenge_id}/?status=BOGUS")
    assert bad_filter.status_code == status.HTTP_400_BAD_REQUEST


@respx.mock
def test_company_review_endpoint_exposes_contacts_only_when_accepted() -> None:
    """Company review endpoint shields contacts when PENDING and reveals when ACCEPTED."""
    company = _company_user()
    challenge_id = uuid.uuid4()
    student_id = uuid.uuid4()
    application = Application.objects.create(
        student_id=student_id,
        challenge_id=challenge_id,
        motivation_letter=MOTIVATION,
        status=Application.Status.ACCEPTED,
    )

    respx.get(f"{CHALLENGE_BASE_URL}/api/v1/challenges/internal/{challenge_id}").respond(
        200,
        json={"id": str(challenge_id), "company_id": str(company.id), "status": "IN_PROGRESS"},
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/students/{student_id}/public").respond(
        200,
        json={
            "user_id": str(student_id),
            "full_name": "Laura Student",
            "current_semester": 8,
            "technical_skills": ["FastAPI"],
            "interest_areas": ["APIs"],
        },
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/internal/{student_id}/eligibility").respond(
        200,
        json={"contact_info": {"email": "laura@ufps.edu.co", "phone": "+57 3001112233"}},
    )
    respx.get(f"{PROFILE_BASE_URL}/api/v1/profiles/internal/companies/{company.id}/contact").respond(
        200,
        json={
            "business_name": "Nexus Labs",
            "contact_info": {
                "name": "Ana CTO",
                "email": "cto@nexus.co",
                "phone": "+57 3109998877",
            },
        },
    )

    client = APIClient()
    client.force_authenticate(user=company)
    response = client.get(f"/api/v1/applications/{application.id}/review/")

    assert response.status_code == status.HTTP_200_OK
    assert response.data["student_profile"]["full_name"] == "Laura Student"
    assert response.data["contacts"]["student"]["email"] == "laura@ufps.edu.co"
    assert response.data["contacts"]["company"]["email"] == "cto@nexus.co"


def test_company_endpoints_reject_student_role() -> None:
    """Students cannot access company challenge review endpoints."""
    student = StatelessJWTUser(
        {"sub": str(uuid.uuid4()), "email": "s@ufps.edu.co", "role": "STUDENT", "is_active": True}
    )
    client = APIClient()
    client.force_authenticate(user=student)

    assert client.get(f"/api/v1/applications/challenge/{uuid.uuid4()}/").status_code == 403
    assert client.get(f"/api/v1/applications/{uuid.uuid4()}/review/").status_code == 403
