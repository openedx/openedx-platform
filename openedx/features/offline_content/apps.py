"""
Django application configuration for offline content.

The application is installed in both services, which share its manifest: in the design (ADR-003, decision 1)
the CMS generates archives and the LMS reads the manifest. The publish receiver is connected in both, like the
platform's other receivers of ``course_published``, and acts only in the CMS: the LMS also sends
``course_published``, for CCX courses, and those have no offline content in this scope.
"""
from django.apps import AppConfig


class OfflineContentConfig(AppConfig):
    """
    The manifest, its storage, its toggle, its API and the publish receiver.
    """
    name = "openedx.features.offline_content"
    label = "offline_content"
    verbose_name = "Offline Content"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from .signals import handlers  # pylint: disable=import-outside-toplevel, unused-import  # noqa: F401
