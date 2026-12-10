"""
Define the content search Django App.
"""

from django.apps import AppConfig


class ContentSearchConfig(AppConfig):
    """App config for the content search feature"""

    default_auto_field = "django.db.models.BigAutoField"
    name = "openedx.core.djangoapps.content.search"
    label = "search"

    def ready(self):
        # pylint: disable=import-outside-toplevel
        from django.db.models.signals import post_migrate
        from openedx_search.registry import register_use_case

        from . import handlers  # pylint: disable=unused-import  # noqa: F401
        from .index_config import studio_registrations

        # replace=True keeps repeated ready() calls in tests and dev reloads from failing.
        for registration in studio_registrations():
            register_use_case(registration, replace=True)

        # No sender= argument here; the handler filters by sender.label internally.
        post_migrate.connect(handlers.handle_post_migrate)
