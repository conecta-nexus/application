"""Serializers for application submission, company review, rejection, and Law 1581 protection."""

from __future__ import annotations

from typing import Any

from rest_framework import serializers

from apps.applications.models import Application

_PRIVATE_CONTACT_KEYS = frozenset({"email", "phone", "contact_email", "contact_phone"})


def sanitize_student_public_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    """Return academic student summary fields without private contact details (Law 1581)."""
    if not isinstance(profile, dict):
        return {}
    return {
        key: value
        for key, value in profile.items()
        if key not in _PRIVATE_CONTACT_KEYS
    }


def _build_contact_channel(
    raw: dict[str, Any] | None,
    *,
    fallback_name: str = "",
) -> dict[str, Any]:
    """Normalize a contact channel dictionary with email, phone, and contact_name."""
    source = raw if isinstance(raw, dict) else {}
    contact_name = (
        source.get("contact_name")
        or source.get("business_name")
        or source.get("name")
        or fallback_name
        or None
    )
    channel: dict[str, Any] = {
        "contact_name": contact_name,
        "email": source.get("email"),
        "phone": source.get("phone"),
    }
    if source.get("business_name") is not None:
        channel["business_name"] = source.get("business_name")
    return channel


class ApplicationCreateSerializer(serializers.Serializer):
    """Validate incoming payload for application submission."""

    challenge_id = serializers.UUIDField(
        required=True,
        error_messages={
            "required": "The 'challenge_id' field is required.",
            "invalid": "Must be a valid UUID.",
        },
    )
    motivation_letter = serializers.CharField(
        min_length=50,
        max_length=2000,
        required=True,
        trim_whitespace=True,
        error_messages={
            "required": "The 'motivation_letter' field is required.",
            "min_length": "Ensure motivation letter has at least 50 characters.",
            "max_length": "Ensure motivation letter has no more than 2000 characters.",
        },
    )


class ApplicationRejectSerializer(serializers.Serializer):
    """Validate mandatory explanatory feedback for application rejection (RF27 / HU-12)."""

    feedback_reason = serializers.CharField(
        min_length=15,
        max_length=2000,
        required=True,
        trim_whitespace=True,
        error_messages={
            "required": "The 'feedback_reason' field is required.",
            "blank": "The 'feedback_reason' field cannot be blank.",
            "min_length": "Ensure feedback_reason has at least 15 characters.",
            "max_length": "Ensure feedback_reason has no more than 2000 characters.",
        },
    )


class ApplicationResponseSerializer(serializers.ModelSerializer):
    """Serialize persisted application entities for HTTP response."""

    class Meta:
        model = Application
        fields = (
            "id",
            "student_id",
            "challenge_id",
            "motivation_letter",
            "status",
            "feedback_reason",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def to_representation(self, instance: Application) -> dict[str, Any]:
        """Expose feedback_reason only when the application has been rejected."""
        representation = super().to_representation(instance)
        if instance.status != Application.Status.REJECTED:
            representation.pop("feedback_reason", None)
        return representation


class StudentApplicationListSerializer(serializers.ModelSerializer):
    """Serialize a student's application history without remote enrichment."""

    class Meta:
        model = Application
        fields = (
            "id",
            "challenge_id",
            "status",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class ApplicationDetailSerializer(serializers.ModelSerializer):
    """Serialize detailed application view with strict Law 1581 / RB-05 contact reveal."""

    student_profile = serializers.SerializerMethodField()
    contacts = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            "id",
            "student_id",
            "challenge_id",
            "motivation_letter",
            "status",
            "feedback_reason",
            "student_profile",
            "contacts",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_student_profile(self, _application: Application) -> dict[str, Any]:
        """Return sanitized academic summary supplied via serializer context."""
        profiles = self.context.get("student_profiles")
        if isinstance(profiles, dict):
            profile = profiles.get(str(_application.student_id))
            return sanitize_student_public_profile(profile)
        return sanitize_student_public_profile(self.context.get("student_profile"))

    def get_contacts(self, _application: Application) -> dict[str, Any] | None:
        """Return reciprocal contact channels strictly when status is ACCEPTED."""
        if _application.status != Application.Status.ACCEPTED:
            return None

        student_contact = self.context.get("student_contact")
        company_contact = self.context.get("company_contact")
        if not student_contact and not company_contact:
            raw_contacts = self.context.get("contacts")
            if isinstance(raw_contacts, dict):
                return raw_contacts
            return None

        profile = self.get_student_profile(_application)
        student_name = str(profile.get("full_name") or "").strip()
        return {
            "student": _build_contact_channel(student_contact, fallback_name=student_name),
            "company": _build_contact_channel(company_contact),
        }

    def to_representation(self, instance: Application) -> dict[str, Any]:
        """Shield feedback_reason and contacts outside their authorized lifecycle states."""
        representation = super().to_representation(instance)

        if instance.status != Application.Status.REJECTED:
            representation.pop("feedback_reason", None)
        if instance.status != Application.Status.ACCEPTED:
            representation.pop("contacts", None)

        return representation


class StudentApplicationDetailSerializer(serializers.ModelSerializer):
    """Project status-specific fields while shielding private company contacts."""

    challenge_title = serializers.SerializerMethodField()
    company_contact = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            "id",
            "student_id",
            "challenge_id",
            "challenge_title",
            "motivation_letter",
            "status",
            "feedback_reason",
            "company_contact",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_challenge_title(self, _application: Application) -> str | None:
        """Return optional resolved challenge title when supplied by the detail view."""
        title = self.context.get("challenge_title")
        if isinstance(title, str) and title.strip():
            return title.strip()
        return None

    def get_company_contact(self, _application: Application) -> dict[str, Any]:
        """Return company contact data supplied by the owner-only view."""
        contact = self.context.get("company_contact", {})
        return contact if isinstance(contact, dict) else {}

    def to_representation(self, instance: Application) -> dict[str, Any]:
        """Expose feedback or contact data only for the matching terminal state."""
        representation = super().to_representation(instance)

        if not representation.get("challenge_title"):
            representation.pop("challenge_title", None)
        if instance.status != Application.Status.REJECTED:
            representation.pop("feedback_reason", None)
        if instance.status != Application.Status.ACCEPTED:
            representation.pop("company_contact", None)

        return representation
