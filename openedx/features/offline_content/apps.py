"""
Django application configuration for offline content.

The application is installed in both services, which share its manifest: in the design (ADR-003, decision 1)
the CMS generates archives and the LMS reads the manifest.
"""
from django.apps import AppConfig


class OfflineContentConfig(AppConfig):
    """
    The manifest, its storage, its toggle and its read API.
    """
    name = "openedx.features.offline_content"
    label = "offline_content"
    verbose_name = "Offline Content"
    default_auto_field = "django.db.models.BigAutoField"
