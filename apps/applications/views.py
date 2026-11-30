"""API views for student applications management and orchestration."""

from __future__ import annotations

import logging
from typing import Any

from django.db import IntegrityError, transaction
from rest_framework import permissions, status
from rest_framework.exceptions import APIException
from rest_framework.generics import ListAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.applications.clients.challenge_client import (
    ChallengeServiceClient,
    get_challenge_service_client,
)
from apps.applications.clients.profile_client import ProfileServiceClient
from apps.applications.exceptions import (
    ChallengeNotFoundError,
    ChallengeNotOpenError,
    ChallengeServiceUnavailableError,
    ConsentMissingError,
    ProfileServiceUnavailableError,
    StudentNotEligibleError,
    StudentProfileNotFoundError,
)
from apps.applications.models import Application
from apps.applications.serializers import (
    ApplicationCreateSerializer,
    ApplicationResponseSerializer,
    StudentApplicationDetailSerializer,
    StudentApplicationListSerializer,
)
from apps.core.permissions import IsStudentUser

logger = logging.getLogger(__name__)


class UpstreamServiceUnavailable(APIException):
    """Map required inter-service dependency failures to HTTP 502."""

    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "A required upstream service is unavailable."
    default_code = "upstream_service_unavailable"


class StudentApplicationPagination(PageNumberPagination):
    """Bound application-history pagination to a safe, configurable page size."""

    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class StudentApplicationListView(ListAPIView):
    """List only the authenticated student's applications, newest first."""

    permission_classes = [permissions.IsAuthenticated, IsStudentUser]
    serializer_class = StudentApplicationListSerializer
    pagination_class = StudentApplicationPagination

    def get_queryset(self):
        """Scope every query to the authenticated student."""
        return Application.objects.filter(
            student_id=self.request.user.id,
        ).order_by("-created_at")


class StudentApplicationDetailView(APIView):
    """Return an owner-only application detail with state-safe projections."""

    permission_classes = [permissions.IsAuthenticated, IsStudentUser]

    def get_challenge_client(self) -> ChallengeServiceClient:
        """Obtain the shared Challenge service client."""
        return get_challenge_service_client()

    def get_profile_client(self) -> ProfileServiceClient:
        """Obtain a Profile service client."""
        return ProfileServiceClient()

    def get(
        self, request: Request, application_id: Any, *args: Any, **kwargs: Any
    ) -> Response:
        """Retrieve an application only when it belongs to the current student."""
        application = Application.objects.filter(
            pk=application_id,
            student_id=request.user.id,
        ).first()
        if application is None:
            return Response(
                {"detail": "Application not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer_context: dict[str, Any] = {}
        if application.status == Application.Status.ACCEPTED:
            try:
                challenge = self.get_challenge_client().get_challenge_internal(
                    application.challenge_id
                )
                serializer_context["company_contact"] = (
                    self.get_profile_client().get_company_contact(
                        challenge["company_id"]
                    )
                )
            except (ChallengeNotFoundError, ChallengeServiceUnavailableError) as exc:
                logger.error(
                    "Unable to resolve challenge owner for accepted application %s: %s",
                    application.id,
                    exc,
                )
                return Response(
                    {"detail": "Unable to retrieve company contact details."},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            except ProfileServiceUnavailableError as exc:
                logger.error(
                    "Company contact lookup failed for accepted application %s: %s",
                    application.id,
                    exc,
                )
                return Response(
                    {"detail": "Unable to retrieve company contact details."},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        serializer = StudentApplicationDetailSerializer(
            application,
            context=serializer_context,
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class ApplicationCreateView(APIView):
    """Orchestration controller for submitting a student application.

    Enforces:
    - Authentication and STUDENT role (RBAC).
    - Motivation letter length (50-2000 characters).
    - Challenge existence and OPEN status in challenge microservice.
    - Student eligibility and Habeas Data consent in Profile service (RB-02).
    - Application non-duplicity per student/challenge pair (RB-03).
    - Atomic DB persistence in db_applications.
    """

    permission_classes = [permissions.IsAuthenticated, IsStudentUser]

    def get_challenge_client(self) -> ChallengeServiceClient:
        """Obtain a ChallengeServiceClient instance."""
        return get_challenge_service_client()

    def get_profile_client(self) -> ProfileServiceClient:
        """Obtain a ProfileServiceClient instance."""
        return ProfileServiceClient()

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle application submission and validation pipeline."""
        serializer = ApplicationCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        challenge_id = serializer.validated_data["challenge_id"]
        motivation_letter = serializer.validated_data["motivation_letter"]
        student_id = getattr(request.user, "id", None) or getattr(
            request.user, "pk", None
        )

        if not student_id:
            return Response(
                {"detail": "Unable to determine student identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # 1. Non-duplicity check (RB-03 fast check before remote HTTP calls)
        if Application.objects.filter(
            student_id=student_id, challenge_id=challenge_id
        ).exists():
            return Response(
                {
                    "detail": (
                        "Student has already submitted an active application "
                        "for this challenge."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        # 2. Challenge service validation: challenge must exist and be OPEN
        challenge_client = self.get_challenge_client()
        try:
            challenge_client.validate_open_challenge(challenge_id)
        except ChallengeNotFoundError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ChallengeNotOpenError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        except ChallengeServiceUnavailableError as exc:
            logger.error(
                "Challenge service unavailable during application submission: %s", exc
            )
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # 3. Profile service validation: eligibility and Habeas Data consent
        profile_client = self.get_profile_client()
        try:
            profile_client.check_eligibility(student_id)
        except (StudentNotEligibleError, ConsentMissingError) as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except StudentProfileNotFoundError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ProfileServiceUnavailableError as exc:
            logger.error(
                "Profile service unavailable during application submission: %s", exc
            )
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # 4. Atomic database persistence
        try:
            with transaction.atomic():
                application = Application.objects.create(
                    student_id=student_id,
                    challenge_id=challenge_id,
                    motivation_letter=motivation_letter,
                    status=Application.Status.PENDING,
                )
        except IntegrityError:
            return Response(
                {
                    "detail": (
                        "Student has already submitted an active application "
                        "for this challenge."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        response_data = ApplicationResponseSerializer(application).data
        return Response(response_data, status=status.HTTP_201_CREATED)
