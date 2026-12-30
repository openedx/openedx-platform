"""Helper functions for drf-spectacular"""

import re

from drf_spectacular.openapi import AutoSchema

# Legacy operations superseded by a conforming address, under /api/authoring/ or another standardized API.
# A route whose regex makes its final character optional is listed in the
# truncated spelling as well as the full one: both addresses resolve, and
# which one the generator emits depends on how it renders that regex.
SUPERSEDED_PATHS = (
    "/api/contentstore/v0/youtube_transcripts/{course_id}/chec",
    "/api/contentstore/v0/youtube_transcripts/{course_id}/check",
    "/api/contentstore/v0/youtube_transcripts/{course_id}/uploa",
    "/api/contentstore/v0/youtube_transcripts/{course_id}/upload",
    "/api/contentstore/v1/help_urls",
    "/api/contentstore/v1/course_index/{course_id}",  # → /api/authoring/v2/courses/{course_key}/outline/
    "/api/contentstore/v0/grading/{course_id}",         # → /api/authoring/v3/courses/{course_key}/grading/
    "/api/contentstore/v1/course_grading/{course_id}",  # → /api/authoring/v3/courses/{course_key}/grading/
    "/api/contentstore/v1/certificates/{course_id}",  # → /api/authoring/v2/courses/{course_key}/certificate_settings/
    "/api/contentstore/v1/textbooks/{course_id}",  # → /api/authoring/v2/courses/{course_key}/textbooks/
    "/api/contentstore/v1/videos/{course_id}",  # → /api/authoring/v2/courses/{course_key}/video_settings/
    # → /api/authoring/v1/courses/{course_key}/advanced_settings/
    "/api/contentstore/v0/advanced_settings/{course_id}",
    # → /api/authoring/v1/courses/{course_key}/link_check/
    "/api/contentstore/v0/link_check/{course_id}",
    "/api/contentstore/v0/link_check_status/{course_id}",
    # → /api/authoring/v1/courses/{course_key}/previous_run_link_update/
    "/api/contentstore/v0/rerun_link_update/{course_id}",
    "/api/contentstore/v0/rerun_link_update_status/{course_id}",
    # → /api/authoring/v1/custom_pages/?course_key={course_key}
    "/api/contentstore/v0/tabs/{course_id}",
    # → /api/authoring/v1/courses/{course_key}/custom_page_order/
    "/api/contentstore/v0/tabs/{course_id}/reorder",
    # → PATCH /api/course_apps/v1/apps/{course_id} (the course apps API)
    "/api/contentstore/v0/tabs/{course_id}/settings",
    "/api/contentstore/v1/course_rerun/{course_id}",  # → /api/authoring/v2/courses/{course_key}/rerun_defaults/
    "/api/contentstore/v1/course_settings/{course_id}",  # → /api/authoring/v2/courses/{course_key}/settings/
    # Removal of these two is tracked in
    # https://github.com/openedx/openedx-platform/issues/39128#issuecomment-5983792833
    # → /api/authoring/v2/courses/{course_key}/video_usages/{edx_video_id}/
    "/api/contentstore/v1/videos/{course_id}/{edx_video_id}/usage",
    # → /api/authoring/v2/courses/{course_key}/videos_archive/
    "/api/contentstore/v1/videos/{course_id}/download",
    # The user API, which this service mounts as the LMS does; the LMS serves
    # the replacements.
    "/api/user/v1/preferences/time_zones/",  # → /api/user/v2/time_zones/
    "/api/user/v1/me",
    "/api/user/v1/accounts",
    "/api/user/v1/accounts/{username}",
    "/api/user/v1/accounts/search_emails",
    "/api/user/v1/accounts/{username}/deactivate/",
    "/api/user/v1/accounts/name_change/",
    "/api/user/v1/accounts/name_change/{username}/confirm/",
    "/api/user/v1/accounts/{username}/verification_status/",
    "/api/user/v1/accounts/{username}/verifications/",
    "/api/user/v1/accounts/{username}/image",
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
    # The user directory and stored preferences, retired without replacement:
    # they were built for the forum digest notifier, archived in 2020.
    "/api/user/v1/users/",
    "/api/user/v1/users/{id}/",
    "/api/user/v1/user_prefs/",
    "/api/user/v1/user_prefs/{id}/",
    "/api/user/v1/preferences/{pref_key}/users/",
    "/api/user/v1/forum_roles/{name}/users/",
)

# Legacy addresses of APIs migrated to /api/authoring/, marked deprecated for
# their deprecation window.
LEGACY_MIGRATED_PATH_PREFIXES = (
    "/api/contentstore/v0/videos/uploads/",     # → /api/authoring/v1/courses/{course_key}/videos/
    "/api/contentstore/v1/xblock/",             # → /api/authoring/v1/xblocks/
    "/api/contentstore/v3/home/",               # → /api/authoring/v3/home/
    "/api/contentstore/v3/course_details/",     # → /api/authoring/v3/courses/{course_key}/details/
    "/api/contentstore/v3/authoring_grading/",  # → /api/authoring/v3/courses/{course_key}/grading/
    "/api/contentstore/v4/home/courses/",       # → /api/authoring/v4/courses/
)

# Legacy addresses whose path differs from their conforming twin only in the
# stripped SCHEMA_PATH_PREFIX, so both tokenize to the same operationId. The
# other legacy addresses already have distinct ids and keep them.
COLLIDING_LEGACY_PATH_PREFIXES = (
    "/api/contentstore/v3/home/",
)

# BFF surfaces, marked x-internal so clients can tell them from a stable
# resource contract. Both the legacy and conforming mounts.
INTERNAL_BFF_PATH_PREFIXES = (
    "/api/contentstore/v3/home/",
    "/api/authoring/v3/home/",
)


def cms_api_filter(endpoints):
    """
    Pre-processing hook: keep only contentstore + authoring versioned
    endpoints and select course-level endpoints.
    """
    filtered = []
    CMS_PATH_PATTERN = re.compile(r"^/api/(contentstore|authoring)/v\d+/")

    for path, path_regex, method, callback in endpoints:
        if (
            CMS_PATH_PATTERN.match(path)
            or (
                path.startswith("/api/courses/")
                and "bulk_enable_disable_discussions" in path
            )
        ):
            filtered.append((path, path_regex, method, callback))

    return filtered


def cms_mark_superseded_paths(result, generator, request, public):  # pylint: disable=unused-argument
    """
    Post-processing hook: mark the operations of superseded paths deprecated.
    """
    for path in SUPERSEDED_PATHS:
        for operation in result.get("paths", {}).get(path, {}).values():
            if isinstance(operation, dict):
                operation["deprecated"] = True
    return result


class CmsAutoSchema(AutoSchema):
    """
    Give a colliding legacy address a distinct operationId.

    Where a legacy mount and its conforming mount tokenize to the same
    operationId, drf-spectacular would otherwise break the tie with a numeral
    suffix in registration order. The conforming address keeps the clean id;
    the deprecated one is suffixed ``_legacy``.
    """

    def get_operation_id(self):
        """Suffix the colliding legacy address so the pair never shares an operationId."""
        operation_id = super().get_operation_id()
        if self.path.startswith(COLLIDING_LEGACY_PATH_PREFIXES):
            return f"{operation_id}_legacy"
        return operation_id


def cms_mark_migrated_paths(result, generator, request, public):  # pylint: disable=unused-argument
    """
    Post-processing hook: mark the legacy addresses of
    migrated APIs ``deprecated: true`` and BFF surfaces ``x-internal``.
    """
    for path, path_item in result.get("paths", {}).items():
        legacy = path.startswith(LEGACY_MIGRATED_PATH_PREFIXES)
        internal = path.startswith(INTERNAL_BFF_PATH_PREFIXES)
        if not (legacy or internal):
            continue
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            if legacy:
                operation["deprecated"] = True
            if internal:
                operation["x-internal"] = True
    return result
