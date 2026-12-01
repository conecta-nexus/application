from django.apps import AppConfig


class ApplicationsConfig(AppConfig):
    """Configure the applications domain Django app."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.applications"
    verbose_name = "Applications"

    def ready(self) -> None:
        """Register model signals once Django application initialization completes."""
        import apps.applications.signals  # noqa: F401
