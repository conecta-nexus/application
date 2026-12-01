"""Security tests for Law 1581 / RB-05 reciprocal contact serialization (#22)."""

from __future__ import annotations

import json
import uuid

import pytest

from apps.applications.models import Application
from apps.applications.serializers import (
    ApplicationDetailSerializer,
    StudentApplicationDetailSerializer,
    sanitize_student_public_profile,
)

MOTIVATION = (
    "Academic proposal explaining domain understanding and implementation milestones."
)

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "masked_status",
    [
        Application.Status.PENDING,
        Application.Status.REJECTED,
        Application.Status.CANCELLED,
    ],
)
def test_detail_serializer_never_exposes_contacts_before_accepted(
    masked_status: str,
) -> None:
    """PENDING, REJECTED, and CANCELLED states omit all email and phone fields."""
    application = Application.objects.create(
        student_id=uuid.uuid4(),
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=masked_status,
        feedback_reason="Explanatory rejection feedback reason." if masked_status == "REJECTED" else None,
    )
    context = {
        "student_profile": {
            "full_name": "Ana Student",
            "current_semester": 8,
            "contact_email": "ana@ufps.edu.co",
            "contact_phone": "+57 3001112233",
        },
        "student_contact": {"email": "ana@ufps.edu.co", "phone": "+57 3001112233"},
        "company_contact": {
            "business_name": "Acme Co",
            "name": "Lead Eng",
            "email": "lead@acme.co",
            "phone": "+57 3109998877",
        },
    }

    company_data = ApplicationDetailSerializer(application, context=context).data
    student_data = StudentApplicationDetailSerializer(application, context=context).data

    assert "contacts" not in company_data
    assert "company_contact" not in student_data
    dumped_company = json.dumps(company_data)
    dumped_student = json.dumps(student_data)
    assert "ana@ufps.edu.co" not in dumped_company
    assert "+57 3001112233" not in dumped_company
    assert "lead@acme.co" not in dumped_company
    assert "lead@acme.co" not in dumped_student


def test_detail_serializer_reveals_reciprocal_contacts_only_when_accepted() -> None:
    """ACCEPTED status reveals unmasked student and company contact channels."""
    application = Application.objects.create(
        student_id=uuid.uuid4(),
        challenge_id=uuid.uuid4(),
        motivation_letter=MOTIVATION,
        status=Application.Status.ACCEPTED,
    )
    context = {
        "student_profile": {"full_name": "Ana Student", "current_semester": 9},
        "student_contact": {"email": "ana@ufps.edu.co", "phone": "+57 3001112233"},
        "company_contact": {
            "business_name": "Acme Co",
            "name": "Lead Eng",
            "email": "lead@acme.co",
            "phone": "+57 3109998877",
        },
    }

    data = ApplicationDetailSerializer(application, context=context).data
    assert "feedback_reason" not in data
    assert data["contacts"] == {
        "student": {
            "contact_name": "Ana Student",
            "email": "ana@ufps.edu.co",
            "phone": "+57 3001112233",
        },
        "company": {
            "contact_name": "Acme Co",
            "business_name": "Acme Co",
            "email": "lead@acme.co",
            "phone": "+57 3109998877",
        },
    }


def test_sanitize_student_public_profile_strips_private_keys() -> None:
    """Public profile sanitization always removes email/phone keys."""
    sanitized = sanitize_student_public_profile(
        {
            "full_name": "Student",
            "current_semester": 7,
            "email": "secret@ufps.edu.co",
            "phone": "300",
            "contact_email": "secret@ufps.edu.co",
            "contact_phone": "300",
        }
    )
    assert sanitized == {"full_name": "Student", "current_semester": 7}
