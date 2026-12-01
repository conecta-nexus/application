"""Routing configuration for the applications domain."""

from django.urls import path

from apps.applications.views import (
    ApplicationAcceptView,
    ApplicationCancelView,
    ApplicationCreateView,
    ApplicationRejectView,
    CompanyApplicationListView,
    CompanyApplicationReviewView,
    StudentApplicationDetailView,
    StudentApplicationListView,
)

app_name = "applications"

urlpatterns = [
    path("", ApplicationCreateView.as_view(), name="application-create"),
    path("me/", StudentApplicationListView.as_view(), name="student-application-list"),
    path(
        "challenge/<uuid:challenge_id>/",
        CompanyApplicationListView.as_view(),
        name="company-application-list",
    ),
    path(
        "<uuid:application_id>/",
        StudentApplicationDetailView.as_view(),
        name="student-application-detail",
    ),
    path(
        "<uuid:application_id>/review/",
        CompanyApplicationReviewView.as_view(),
        name="company-application-review",
    ),
    path(
        "<uuid:application_id>/accept/",
        ApplicationAcceptView.as_view(),
        name="application-accept",
    ),
    path(
        "<uuid:application_id>/reject/",
        ApplicationRejectView.as_view(),
        name="application-reject",
    ),
    path(
        "<uuid:application_id>/cancel/",
        ApplicationCancelView.as_view(),
        name="application-cancel",
    ),
]
