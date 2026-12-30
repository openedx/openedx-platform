"""
Django application configuration for offline content.

The application is installed in both services, which share its manifest: in the design
the CMS generates archives and the LMS reads the manifest.
"""
from django.apps import AppConfig


class OfflineContentConfig(AppConfig):
    """
    The manifest, its storage, toggle, API and the publish receiver.
    """
    name = "openedx.features.offline_content"
    label = "offline_content"
    verbose_name = "Offline Content"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from .signals import handlers  # pylint: disable=import-outside-toplevel, unused-import  # noqa: F401
