"""Routing configuration for the applications domain."""

from django.urls import path

from apps.applications.views import (
    ApplicationAcceptView,
    ApplicationCreateView,
    StudentApplicationDetailView,
    StudentApplicationListView,
)

app_name = "applications"

urlpatterns = [
    path("", ApplicationCreateView.as_view(), name="application-create"),
    path("me/", StudentApplicationListView.as_view(), name="student-application-list"),
    path(
        "<uuid:application_id>/",
        StudentApplicationDetailView.as_view(),
        name="student-application-detail",
    ),
    path(
        "<uuid:application_id>/accept/",
        ApplicationAcceptView.as_view(),
        name="application-accept",
    ),
]
