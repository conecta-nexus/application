"""Django signal hooks dispatching asynchronous domain notifications on status changes."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
import logging
import threading
from typing import Any, Iterator

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.applications.clients.challenge_client import get_challenge_service_client
from apps.applications.clients.profile_client import ProfileServiceClient
from apps.applications.events import (
    ApplicationEventDispatcher,
    build_accepted_event_contacts,
    get_event_dispatcher,
)
from apps.applications.models import Application

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="app-events")
_thread_state = threading.local()


@contextmanager
def application_event_context(context: dict[str, Any] | None) -> Iterator[None]:
    """Attach transient event context (such as company_id) for ORM create() hooks."""
    previous = getattr(_thread_state, "event_context", None)
    _thread_state.event_context = dict(context or {})
    try:
        yield
    finally:
        _thread_state.event_context = previous


def dispatch_application_transition(
    *,
    application_id: str,
    student_id: str,
    challenge_id: str,
    status_value: str,
    feedback_reason: str | None = None,
    event_context: dict[str, Any] | None = None,
    dispatcher: ApplicationEventDispatcher | None = None,
) -> bool:
    """Resolve missing context if needed and emit the matching notification event."""
    target_dispatcher = dispatcher or get_event_dispatcher()
    if not target_dispatcher.is_enabled():
        return False

    ctx = event_context if isinstance(event_context, dict) else {}

    if status_value == Application.Status.PENDING:
        company_id = ctx.get("company_id")
        if not company_id:
            challenge = get_challenge_service_client().get_challenge_internal(challenge_id)
            company_id = challenge.get("company_id")
        if not company_id:
            logger.warning(
                "Skipping APPLICATION_CREATED event for %s: missing company_id.",
                application_id,
            )
            return False
        return target_dispatcher.emit_application_created(
            student_id=student_id,
            challenge_id=challenge_id,
            company_id=company_id,
        )

    if status_value == Application.Status.ACCEPTED:
        company_id = ctx.get("company_id")
        contacts = ctx.get("contacts")
        if not company_id or not isinstance(contacts, dict):
            challenge = get_challenge_service_client().get_challenge_internal(challenge_id)
            company_id = company_id or challenge.get("company_id")
            profile_client = ProfileServiceClient()
            student_contact = profile_client.get_student_contact(student_id)
            company_contact = (
                profile_client.get_company_contact(company_id) if company_id else {}
            )
            contacts = build_accepted_event_contacts(
                student_contact=student_contact,
                company_contact=company_contact,
                challenge_title=challenge.get("title"),
            )
        if not company_id:
            logger.warning(
                "Skipping APPLICATION_ACCEPTED event for %s: missing company_id.",
                application_id,
            )
            return False
        return target_dispatcher.emit_application_accepted(
            application_id=application_id,
            student_id=student_id,
            company_id=company_id,
            contacts=contacts,
        )

    if status_value == Application.Status.REJECTED:
        if not feedback_reason or not str(feedback_reason).strip():
            return False
        return target_dispatcher.emit_application_rejected(
            application_id=application_id,
            student_id=student_id,
            feedback_reason=feedback_reason,
        )

    return False


def _run_background_dispatch(**kwargs: Any) -> bool:
    """Execute background dispatch and log unexpected exceptions safely."""
    try:
        return dispatch_application_transition(**kwargs)
    except Exception:
        logger.exception(
            "Unhandled error while dispatching notification event for application %s",
            kwargs.get("application_id"),
        )
        return False


def submit_application_event_async(**kwargs: Any) -> Future[bool]:
    """Queue notification dispatch onto a non-blocking worker thread."""
    return _executor.submit(_run_background_dispatch, **kwargs)


@receiver(post_save, sender=Application, dispatch_uid="application_status_notification_signal")
def on_application_saved(
    sender: type[Application],
    instance: Application,
    created: bool,
    **kwargs: Any,
) -> None:
    """Trigger post-commit async notification dispatch strictly on creation or status transitions."""
    previous_status = getattr(instance, "_initial_status", instance.status)
    status_changed = created or (previous_status != instance.status)
    instance.mark_status_synced()

    if getattr(instance, "_skip_status_signal", False) or not status_changed:
        return

    if instance.status not in {
        Application.Status.PENDING,
        Application.Status.ACCEPTED,
        Application.Status.REJECTED,
    }:
        return

    # Only dispatch when notification producer credentials are enabled to avoid no-op threads in tests.
    if not get_event_dispatcher().is_enabled():
        return

    merged_context = dict(getattr(_thread_state, "event_context", None) or {})
    merged_context.update(dict(getattr(instance, "_event_context", {}) or {}))
    payload = {
        "application_id": str(instance.id),
        "student_id": str(instance.student_id),
        "challenge_id": str(instance.challenge_id),
        "status_value": instance.status,
        "feedback_reason": instance.feedback_reason,
        "event_context": merged_context,
    }
    transaction.on_commit(lambda: submit_application_event_async(**payload))
