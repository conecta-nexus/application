"""Serializers for application submission and representation."""

from __future__ import annotations

from rest_framework import serializers

from apps.applications.models import Application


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
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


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


class StudentApplicationDetailSerializer(serializers.ModelSerializer):
    """Project status-specific fields while shielding private company contacts."""

    company_contact = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields = (
            "id",
            "student_id",
            "challenge_id",
            "motivation_letter",
            "status",
            "feedback_reason",
            "company_contact",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_company_contact(self, _application: Application) -> dict[str, object]:
        """Return company contact data supplied by the owner-only view."""
        contact = self.context.get("company_contact", {})
        return contact if isinstance(contact, dict) else {}

    def to_representation(self, instance: Application) -> dict[str, object]:
        """Expose feedback or contact data only for the matching terminal state."""
        representation = super().to_representation(instance)

        if instance.status != Application.Status.REJECTED:
            representation.pop("feedback_reason", None)
        if instance.status != Application.Status.ACCEPTED:
            representation.pop("company_contact", None)

        return representation
