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
from apps.applications.events import (
    build_accepted_event_contacts,
    get_event_dispatcher,
)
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
    ApplicationDetailSerializer,
    ApplicationRejectSerializer,
    ApplicationResponseSerializer,
    StudentApplicationDetailSerializer,
    StudentApplicationListSerializer,
)
from apps.applications.signals import (
    application_event_context,
    submit_application_event_async,
)
from apps.core.permissions import IsCompanyUser, IsStudentUser

logger = logging.getLogger(__name__)


def _extract_user_id(request: Request) -> Any:
    return getattr(request.user, "id", None) or getattr(request.user, "pk", None)


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if isinstance(auth_header, str) and auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        return token or None
    return None


def _get_owned_challenge_or_error(
    challenge_client: ChallengeServiceClient,
    challenge_id: Any,
    company_id: Any,
) -> tuple[dict[str, Any] | None, Response | None]:
    """Verify challenge existence, upstream health, and company ownership."""
    try:
        challenge_data = challenge_client.get_challenge_internal(challenge_id)
    except ChallengeNotFoundError as exc:
        return None, Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
    except ChallengeServiceUnavailableError as exc:
        logger.error("Challenge service unavailable during ownership verification: %s", exc)
        return None, Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

    if str(challenge_data.get("company_id")) != str(company_id):
        return None, Response(
            {"detail": "Forbidden: You do not own the challenge for this application."},
            status=status.HTTP_403_FORBIDDEN,
        )

    return challenge_data, None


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
                if isinstance(challenge.get("title"), str) and challenge["title"].strip():
                    serializer_context["challenge_title"] = challenge["title"].strip()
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


class CompanyApplicationListView(APIView):
    """List applications submitted to a company-owned challenge with academic profiles."""

    permission_classes = [permissions.IsAuthenticated, IsCompanyUser]

    def get_challenge_client(self) -> ChallengeServiceClient:
        """Obtain the shared Challenge service client."""
        return get_challenge_service_client()

    def get_profile_client(self) -> ProfileServiceClient:
        """Obtain a Profile service client."""
        return ProfileServiceClient()

    def get(
        self, request: Request, challenge_id: Any, *args: Any, **kwargs: Any
    ) -> Response:
        company_id = _extract_user_id(request)
        if not company_id:
            return Response(
                {"detail": "Unable to determine company identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        _, error_response = _get_owned_challenge_or_error(
            self.get_challenge_client(),
            challenge_id,
            company_id,
        )
        if error_response is not None:
            return error_response

        status_filter = str(request.query_params.get("status", "")).strip().upper()
        valid_statuses = {choice for choice, _ in Application.Status.choices}
        if status_filter and status_filter not in valid_statuses:
            return Response(
                {"detail": f"Invalid status filter '{status_filter}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        queryset = Application.objects.filter(challenge_id=challenge_id)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        applications = list(queryset.order_by("created_at", "id"))

        profile_client = self.get_profile_client()
        caller_token = _extract_bearer_token(request)
        student_profiles: dict[str, dict[str, Any]] = {}

        for application in applications:
            sid = str(application.student_id)
            if sid in student_profiles:
                continue
            try:
                student_profiles[sid] = profile_client.get_student_public_profile(
                    application.student_id,
                    token=caller_token,
                )
            except StudentProfileNotFoundError:
                student_profiles[sid] = {}
            except ProfileServiceUnavailableError as exc:
                logger.error(
                    "Profile service unavailable while listing challenge %s applications: %s",
                    challenge_id,
                    exc,
                )
                return Response(
                    {"detail": str(exc)},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        serialized: list[dict[str, Any]] = []
        company_contact_cache: dict[str, Any] | None = None
        for application in applications:
            sid = str(application.student_id)
            context: dict[str, Any] = {"student_profile": student_profiles.get(sid, {})}
            if application.status == Application.Status.ACCEPTED:
                try:
                    if company_contact_cache is None:
                        company_contact_cache = profile_client.get_company_contact(company_id)
                    context["student_contact"] = profile_client.get_student_contact(
                        application.student_id
                    )
                    context["company_contact"] = company_contact_cache
                except (StudentProfileNotFoundError, ProfileServiceUnavailableError) as exc:
                    logger.warning(
                        "Unable to enrich contact details for accepted application %s: %s",
                        application.id,
                        exc,
                    )
            serialized.append(ApplicationDetailSerializer(application, context=context).data)

        return Response(serialized, status=status.HTTP_200_OK)


class CompanyApplicationReviewView(APIView):
    """Retrieve a single application review projection for the owning company."""

    permission_classes = [permissions.IsAuthenticated, IsCompanyUser]

    def get_challenge_client(self) -> ChallengeServiceClient:
        """Obtain the shared Challenge service client."""
        return get_challenge_service_client()

    def get_profile_client(self) -> ProfileServiceClient:
        """Obtain a Profile service client."""
        return ProfileServiceClient()

    def get(
        self, request: Request, application_id: Any, *args: Any, **kwargs: Any
    ) -> Response:
        company_id = _extract_user_id(request)
        if not company_id:
            return Response(
                {"detail": "Unable to determine company identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        application = Application.objects.filter(pk=application_id).first()
        if application is None:
            return Response(
                {"detail": "Application not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        _, error_response = _get_owned_challenge_or_error(
            self.get_challenge_client(),
            application.challenge_id,
            company_id,
        )
        if error_response is not None:
            return error_response

        profile_client = self.get_profile_client()
        caller_token = _extract_bearer_token(request)
        try:
            student_profile = profile_client.get_student_public_profile(
                application.student_id,
                token=caller_token,
            )
        except StudentProfileNotFoundError:
            student_profile = {}
        except ProfileServiceUnavailableError as exc:
            logger.error(
                "Profile service unavailable while reviewing application %s: %s",
                application.id,
                exc,
            )
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        context: dict[str, Any] = {"student_profile": student_profile}
        if application.status == Application.Status.ACCEPTED:
            try:
                context["student_contact"] = profile_client.get_student_contact(
                    application.student_id
                )
            except (StudentProfileNotFoundError, ProfileServiceUnavailableError) as exc:
                logger.warning("Unable to enrich student contact during review: %s", exc)
            try:
                context["company_contact"] = profile_client.get_company_contact(company_id)
            except ProfileServiceUnavailableError as exc:
                logger.warning("Unable to enrich company contact during review: %s", exc)

        serializer = ApplicationDetailSerializer(application, context=context)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ApplicationCreateView(APIView):
    """Orchestration controller for submitting a student application (RB-02 / RB-03)."""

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
        student_id = _extract_user_id(request)

        if not student_id:
            return Response(
                {"detail": "Unable to determine student identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # 1. Non-duplicity check excluding previously CANCELLED attempts (RB-03)
        if (
            Application.objects.filter(student_id=student_id, challenge_id=challenge_id)
            .exclude(status=Application.Status.CANCELLED)
            .exists()
        ):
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
            challenge_data = challenge_client.validate_open_challenge(challenge_id)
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

        # 4. Atomic database persistence with row-level duplicate guard (RB-03 / Concurrency)
        company_id = challenge_data.get("company_id") if isinstance(challenge_data, dict) else None
        try:
            with transaction.atomic():
                if (
                    Application.objects.select_for_update()
                    .filter(student_id=student_id, challenge_id=challenge_id)
                    .exclude(status=Application.Status.CANCELLED)
                    .exists()
                ):
                    return Response(
                        {
                            "detail": (
                                "Student has already submitted an active application "
                                "for this challenge."
                            )
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                with application_event_context(
                    {"company_id": str(company_id)} if company_id else None
                ):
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


class _AcceptConflictError(Exception):
    """Internal control-flow exception to trigger atomic rollback on state conflict."""


class ApplicationAcceptView(APIView):
    """Atomically accept a student application, lock the challenge (RB-04), and reveal contacts (RB-05)."""

    permission_classes = [permissions.IsAuthenticated, IsCompanyUser]

    def get_challenge_client(self) -> ChallengeServiceClient:
        """Obtain a ChallengeServiceClient instance."""
        return get_challenge_service_client()

    def get_profile_client(self) -> ProfileServiceClient:
        """Obtain a ProfileServiceClient instance."""
        return ProfileServiceClient()

    def post(self, request: Request, application_id: Any, *args: Any, **kwargs: Any) -> Response:
        company_id = _extract_user_id(request)
        if not company_id:
            return Response(
                {"detail": "Unable to determine company identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        target_meta = (
            Application.objects.filter(pk=application_id)
            .values("id", "challenge_id")
            .first()
        )
        if target_meta is None:
            return Response(
                {"detail": "Application not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        challenge_id = target_meta["challenge_id"]
        challenge_client = self.get_challenge_client()

        challenge_data, error_response = _get_owned_challenge_or_error(
            challenge_client,
            challenge_id,
            company_id,
        )
        if error_response is not None:
            return error_response

        if str(challenge_data.get("status", "")).upper() != "OPEN":
            return Response(
                {
                    "detail": (
                        f"Challenge is not OPEN (current status: {challenge_data.get('status')})."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        # Atomic state transition with deterministic row locking (RB-04 / Concurrency)
        try:
            with transaction.atomic():
                locked_apps = list(
                    Application.objects.select_for_update()
                    .filter(challenge_id=challenge_id)
                    .order_by("id")
                )
                target = next((app for app in locked_apps if app.id == application_id), None)
                if target is None:
                    return Response(
                        {"detail": "Application not found."},
                        status=status.HTTP_404_NOT_FOUND,
                    )

                if any(
                    app.status == Application.Status.ACCEPTED and app.id != target.id
                    for app in locked_apps
                ):
                    raise _AcceptConflictError(
                        "Another candidate has already been accepted for this challenge."
                    )

                if target.status != Application.Status.PENDING:
                    raise _AcceptConflictError(
                        f"Application cannot be accepted from '{target.status}' state."
                    )

                target._skip_status_signal = True  # type: ignore[attr-defined]
                target.status = Application.Status.ACCEPTED
                target.save(update_fields=["status", "updated_at"])

                # Freeze/reject competing pending applications on the same challenge
                Application.objects.filter(
                    challenge_id=challenge_id,
                    status=Application.Status.PENDING,
                ).exclude(pk=target.pk).update(status=Application.Status.REJECTED)

                # Synchronously lock challenge to IN_PROGRESS; rolls back DB on failure
                locked_challenge = challenge_client.lock_challenge_in_progress(challenge_id)
        except _AcceptConflictError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except ChallengeNotFoundError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except ChallengeNotOpenError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except ChallengeServiceUnavailableError as exc:
            logger.error("Challenge lock failed; rolled back application acceptance: %s", exc)
            return Response({"detail": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        # Reciprocal contact reveal (RB-05)
        profile_client = self.get_profile_client()
        student_contact: dict[str, Any] = {}
        company_contact: dict[str, Any] = {}
        try:
            student_contact = profile_client.get_student_contact(target.student_id)
        except (StudentProfileNotFoundError, ProfileServiceUnavailableError) as exc:
            logger.warning("Unable to enrich student contact after acceptance: %s", exc)

        try:
            company_contact = profile_client.get_company_contact(company_id)
        except ProfileServiceUnavailableError as exc:
            logger.warning("Unable to enrich company contact after acceptance: %s", exc)

        if get_event_dispatcher().is_enabled():
            submit_application_event_async(
                application_id=str(target.id),
                student_id=str(target.student_id),
                challenge_id=str(target.challenge_id),
                status_value=Application.Status.ACCEPTED,
                event_context={
                    "company_id": str(company_id),
                    "contacts": build_accepted_event_contacts(
                        student_contact=student_contact,
                        company_contact=company_contact,
                        challenge_title=locked_challenge.get("title")
                        or challenge_data.get("title"),
                    ),
                },
            )

        response_data = dict(ApplicationResponseSerializer(target).data)
        response_data["challenge_status"] = locked_challenge.get("status", "IN_PROGRESS")
        response_data["contact_reveal"] = {
            "student": student_contact,
            "company": company_contact,
        }
        return Response(response_data, status=status.HTTP_200_OK)


class ApplicationRejectView(APIView):
    """Reject a pending application with mandatory feedback without closing the challenge."""

    permission_classes = [permissions.IsAuthenticated, IsCompanyUser]

    def get_challenge_client(self) -> ChallengeServiceClient:
        """Obtain a ChallengeServiceClient instance."""
        return get_challenge_service_client()

    def post(self, request: Request, application_id: Any, *args: Any, **kwargs: Any) -> Response:
        company_id = _extract_user_id(request)
        if not company_id:
            return Response(
                {"detail": "Unable to determine company identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        serializer = ApplicationRejectSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        feedback_reason = serializer.validated_data["feedback_reason"]

        target_meta = (
            Application.objects.filter(pk=application_id)
            .values("id", "challenge_id")
            .first()
        )
        if target_meta is None:
            return Response(
                {"detail": "Application not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        _, error_response = _get_owned_challenge_or_error(
            self.get_challenge_client(),
            target_meta["challenge_id"],
            company_id,
        )
        if error_response is not None:
            return error_response

        with transaction.atomic():
            target = Application.objects.select_for_update().filter(pk=application_id).first()
            if target is None:
                return Response(
                    {"detail": "Application not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            if target.status != Application.Status.PENDING:
                return Response(
                    {"detail": f"Application cannot be rejected from '{target.status}' state."},
                    status=status.HTTP_409_CONFLICT,
                )

            target.status = Application.Status.REJECTED
            target.feedback_reason = feedback_reason
            target.save(update_fields=["status", "feedback_reason", "updated_at"])

        return Response(ApplicationResponseSerializer(target).data, status=status.HTTP_200_OK)


class ApplicationCancelView(APIView):
    """Allow an authenticated student to cancel their own pending application (RB-03)."""

    permission_classes = [permissions.IsAuthenticated, IsStudentUser]

    def post(self, request: Request, application_id: Any, *args: Any, **kwargs: Any) -> Response:
        student_id = _extract_user_id(request)
        if not student_id:
            return Response(
                {"detail": "Unable to determine student identity from token."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        with transaction.atomic():
            application = Application.objects.select_for_update().filter(pk=application_id).first()
            if application is None:
                return Response(
                    {"detail": "Application not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            if str(application.student_id) != str(student_id):
                return Response(
                    {"detail": "Forbidden: You can only cancel your own applications."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if application.status != Application.Status.PENDING:
                return Response(
                    {
                        "detail": (
                            f"Only PENDING applications can be cancelled "
                            f"(current status: {application.status})."
                        )
                    },
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            application.status = Application.Status.CANCELLED
            application.save(update_fields=["status", "updated_at"])

        return Response(ApplicationResponseSerializer(application).data, status=status.HTTP_200_OK)
