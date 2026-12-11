"""
Miscellaneous system checks
"""
from django.conf import settings
from django.core import checks

_DEVSTACK_SETTINGS_MODULES = [
    "lms.envs.devstack",
    "cms.envs.devstack",
]


@checks.register(checks.Tags.compatibility)
def warn_if_devstack_settings(**kwargs):
    """
    Raises a warning if we're using any Devstack settings file.
    """
    if settings.SETTINGS_MODULE in _DEVSTACK_SETTINGS_MODULES:
        return [
            checks.Warning(
                "Open edX Devstack is deprecated, so the Django settings module you are using "
                f"({settings.SETTINGS_MODULE}) will be removed from openedx/edx-platform in 2025. "
                "Please either migrate off of Devstack, or modify your Devstack fork to work with an externally-"
                "managed Django settings file. "
                "For details and discussion, see: https://github.com/openedx/public-engineering/issues/247.",
                id="openedx.core.djangoapps.util.W247",
            ),
        ]
    return []


# Frontend app URLs that must be set, each with the setting that turns its app on (None when the
# app is always on) and the id of the error reported when the URL is missing.
_REQUIRED_FRONTEND_URLS = [
    ("LEARNING_MICROFRONTEND_URL", None, "openedx.core.djangoapps.util.E001"),
    ("AUTHN_MICROFRONTEND_URL", "ENABLE_AUTHN_MICROFRONTEND", "openedx.core.djangoapps.util.E002"),
    ("CATALOG_MICROFRONTEND_URL", "ENABLE_CATALOG_MICROFRONTEND", "openedx.core.djangoapps.util.E003"),
]


@checks.register()
def check_frontend_urls(**kwargs):
    """
    Report an error for each frontend app that is in use but whose URL is not set.

    Without the URL, the pages that send users to the app redirect them to "None/..." or fail
    outright, so stop at startup with a message that says what to set instead.
    """
    errors = []
    for url_setting, switch_setting, error_id in _REQUIRED_FRONTEND_URLS:
        if getattr(settings, url_setting, None):
            continue
        if switch_setting and not getattr(settings, switch_setting, False):
            continue
        if switch_setting:
            message = f"{switch_setting} is True but {url_setting} is not set."
            turn_off = f", or set {switch_setting} = False to keep using the legacy pages"
        else:
            message = f"{url_setting} is not set."
            turn_off = ""
        errors.append(
            checks.Error(
                message,
                hint=(
                    f"Set FRONTEND_SITE_URL to the origin of the frontend site that serves this app, "
                    f"or set {url_setting} directly{turn_off}. If every site sets {url_setting} in its "
                    f"site configuration instead, add '{error_id}' to SILENCED_SYSTEM_CHECKS."
                ),
                id=error_id,
            )
        )
    return errors
