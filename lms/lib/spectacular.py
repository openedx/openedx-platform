"""Helper functions for drf-spectacular (LMS schema)."""

import re

from drf_spectacular.openapi import AutoSchema

LEGACY_V2_PREFIX = "/api/enrollment/v2/"

# The one legacy address that differs from its conforming twin only by the
# trailing slash, so both tokenize to the same operationId. The other legacy
# addresses already have distinct ids and keep them.
COLLIDING_LEGACY_PATH = "/api/enrollment/v2/enrollments"

# Routes a newer version supersedes. They are published so that clients can
# see they are deprecated, and every operation under them is marked so. The
# removal window of each is recorded on
# https://github.com/openedx/openedx-platform/issues/39128.
SUPERSEDED_PATH_PATTERNS = (
    # Cohorts v1 settings, cohorts and membership, removal recorded at
    # https://github.com/openedx/openedx-platform/issues/39128#issuecomment-6769149285.
    # The v1 CSV upload route has no successor and stays unpublished.
    re.compile(r"^/api/cohorts/v1/(settings/|courses/[^/]+/cohorts/)"),
)

# Mounts published in the LMS schema. Anything else is left out, apart from
# the user addresses below.
SCHEMA_PATH_PATTERNS = (
    re.compile(r"^/api/enrollment/v\d+/"),
    re.compile(r"^/api/cohorts/v2/courses/[^/]+/(cohorts|cohort_settings)/"),
    *SUPERSEDED_PATH_PATTERNS,
)

# Deprecated addresses of the user API. Unlike the cohorts routes above, they
# are not published in this schema: they were never part of the SDK surface,
# so publishing them here only to mark them deprecated would add them to the
# SDK for the first time. The service-wide /api-docs/ publishes them, and the
# postprocessing hook below marks them deprecated there. Their removal window
# is recorded in the User API v1 entries on
# https://github.com/openedx/openedx-platform/issues/39128.
SUPERSEDED_USER_PATHS = (
    "/api/user/v1/preferences/time_zones/",  # → /api/user/v2/time_zones/
    "/user_api/v1/preferences/time_zones/",  # the same view at its legacy mount
    "/api/user/v1/me",                       # → /api/user/v2/accounts/me/
    "/api/user/v1/accounts",                 # → /api/user/v2/accounts/
    "/api/user/v1/accounts/{username}",      # → /api/user/v2/accounts/{username}/
    "/api/user/v1/accounts/search_emails",   # → /api/user/v2/email_searches/
    "/api/user/v1/accounts/{username}/deactivate/",  # → /api/user/v2/accounts/{username}/deactivation/
    "/api/user/v1/accounts/name_change/",     # → /api/user/v2/name_changes/
    "/api/user/v1/accounts/name_change/{username}/confirm/",  # → /api/user/v2/name_changes/{username}/confirmations/
    "/api/user/v1/accounts/{username}/verification_status/",  # → /api/user/v2/accounts/{username}/verification_status/
    "/api/user/v1/accounts/{username}/verifications/",        # → /api/user/v2/accounts/{username}/verifications/
    "/api/user/v1/accounts/{username}/image",  # → /api/user/v2/accounts/{username}/profile_image/
    # The user directory and stored preferences, retired without replacement:
    # they were built for the forum digest notifier, archived in 2020. Each is
    # served at /api/user/v1/ and at its legacy /user_api/v1/ mount.
    "/api/user/v1/users/",
    "/api/user/v1/users/{id}/",
    "/api/user/v1/user_prefs/",
    "/api/user/v1/user_prefs/{id}/",
    "/api/user/v1/preferences/{pref_key}/users/",
    "/api/user/v1/forum_roles/{name}/users/",
    "/user_api/v1/users/",
    "/user_api/v1/users/{id}/",
    "/user_api/v1/user_prefs/",
    "/user_api/v1/user_prefs/{id}/",
    "/user_api/v1/preferences/{pref_key}/users/",
    "/user_api/v1/forum_roles/{name}/users/",
    # Both → /api/user/v2/accounts/{username}/preferences/. Studio publishes them
    # as current: its header changes the language there and it serves no replacement.
    "/api/user/v1/preferences/{username}",
    "/api/user/v1/preferences/{username}/{preference_key}",
    # The same view at two addresses, both → /api/user/v2/email_opt_ins/. Studio
    # publishes the first as current: it serves no replacement.
    "/api/user/v1/preferences/email_opt_in/",
    "/user_api/v1/preferences/email_opt_in/",
    "/api/user/v1/accounts/{username}/retirement_status/",  # → /api/user/v2/retirements/{username}/
    "/api/user/v1/accounts/retirement_queue/",  # → /api/user/v2/retirements/
    "/api/user/v1/accounts/retirements_by_status_and_date/",  # → /api/user/v2/retirements/
    "/api/user/v1/accounts/update_retirement_status/",  # → /api/user/v2/retirements/{username}/
    "/api/user/v1/accounts/cancel_retirement/",  # → /api/user/v2/retirements/{username}/
    "/api/user/v1/accounts/retire/",  # → /api/user/v2/retirements/{username}/erasures/
    "/api/user/v1/accounts/retire_misc/",  # → /api/user/v2/retirements/{username}/erasures/
    "/api/user/v1/accounts/retirement_partner_report/",  # → /api/user/v2/retirement_partner_reports/
    "/api/user/v1/accounts/retirement_partner_report_cleanup/",  # → /api/user/v2/retirement_partner_report_cleanups/
    "/api/user/v1/accounts/retirement_cleanup/",  # → /api/user/v2/retirement_cleanups/
    "/api/user/v1/accounts/deactivate_logout/",  # → /api/user/v2/retirements/
    "/api/user/v1/accounts/replace_usernames/",  # → /api/user/v2/username_replacements/
    "/api/user/v1/account/registration/",  # → /api/user/v2/registrations/
    "/api/user/v2/account/registration/",  # → /api/user/v2/registrations/
    "/api/user/v1/validation/registration",  # → /api/user/v2/registration_validations/
    "/api/user/{api_version}/account/login_session/",  # v1 and v2 → /api/user/v2/login_sessions/
    "/api/user/v1/account/password_reset/",  # → /api/user/v2/password_resets/
    "/api/user/v1/account/password_reset/token/validate/",  # → /api/user/v2/password_reset_token_validations/
)

# Conforming user addresses. Other apps also serve under /api/user/, so the
# view's package decides what this schema publishes.
PUBLISHED_USER_PREFIX = "/api/user/v2/"
PUBLISHED_USER_VIEW_MODULES = ("openedx.core.djangoapps.user_api.v2.",)


def _is_published_user_path(path, callback):
    """Return True for a user address served by one of the published packages."""
    if not path.startswith(PUBLISHED_USER_PREFIX):
        return False
    view = getattr(callback, "cls", None)
    return getattr(view, "__module__", "").startswith(PUBLISHED_USER_VIEW_MODULES)


def _is_legacy_path(path):
    """Conforming routes always end in a slash, so a slashless v2 path is a legacy address."""
    return path.startswith(LEGACY_V2_PREFIX) and not path.endswith("/")


def _is_deprecated_path(path):
    """Return True for a legacy slashless address or a route a newer version supersedes."""
    return (
        _is_legacy_path(path)
        or path in SUPERSEDED_USER_PATHS
        or any(pattern.match(path) for pattern in SUPERSEDED_PATH_PATTERNS)
    )


def lms_api_filter(endpoints):
    """
    Pre-processing hook: keep only the endpoints under the mounts the LMS schema publishes.
    """
    return [
        (path, path_regex, method, callback)
        for path, path_regex, method, callback in endpoints
        if any(pattern.match(path) for pattern in SCHEMA_PATH_PATTERNS) or _is_published_user_path(path, callback)
    ]


class LmsAutoSchema(AutoSchema):
    """
    Give the colliding legacy Enrollment v2 address a distinct operationId.

    It and its conforming twin tokenize to the same operationId, so
    drf-spectacular would otherwise break the tie with a numeral suffix in
    registration order. The conforming address keeps the clean id; the
    deprecated one is suffixed ``_legacy``.
    """

    def get_operation_id(self):
        """Suffix the colliding legacy address so the pair never shares an operationId."""
        operation_id = super().get_operation_id()
        if self.path == COLLIDING_LEGACY_PATH:
            return f"{operation_id}_legacy"
        return operation_id


def lms_mark_legacy_paths_deprecated(result, generator, request, public):  # pylint: disable=unused-argument
    """Mark the legacy slashless Enrollment v2 addresses and superseded routes ``deprecated: true``."""
    for path, path_item in result.get("paths", {}).items():
        if not _is_deprecated_path(path):
            continue
        for operation in path_item.values():
            if isinstance(operation, dict):
                operation["deprecated"] = True
    return result
