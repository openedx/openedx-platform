"""
Legacy (pre-AuthZ) checks of the Instructor Dashboard AuthZ permissions.

They are evaluated only when ``authz.enable_course_authoring`` is disabled for
the course, and must keep mirroring the behavior the dashboard had before AuthZ.
Each check has the ``(user, course_key) -> bool`` signature.
"""

from django.contrib.auth.models import AbstractUser
from opaque_keys.edx.keys import CourseKey
from openedx_authz.authz import (
    COURSES_ENROLL_LEARNERS,
    COURSES_MANAGE_BULK_LEARNER_GRADING,
    COURSES_MANAGE_COHORTS,
    COURSES_MANAGE_COURSE_TEAM,
    COURSES_MANAGE_LEARNER_CERTIFICATES,
    COURSES_MANAGE_LEARNER_EXTENSIONS,
    COURSES_MANAGE_LEARNER_GRADING,
    COURSES_MANAGE_STUDENT_GENERATED_CERTIFICATE_SETTINGS,
    COURSES_UNENROLL_LEARNERS,
    COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY,
    COURSES_VIEW_COHORTS,
    COURSES_VIEW_COURSE_INFO,
    COURSES_VIEW_COURSE_TEAM,
    COURSES_VIEW_ENROLLMENTS,
    COURSES_VIEW_GRADEBOOK,
    COURSES_VIEW_GRADING_SETTINGS,
    COURSES_VIEW_LEARNER_CERTIFICATES,
    COURSES_VIEW_LEARNER_COURSE_STATUS,
    COURSES_VIEW_LEARNER_EXTENSIONS,
)

from common.djangoapps.student.auth import has_studio_read_access
from common.djangoapps.student.roles import GlobalStaff
from lms.djangoapps.courseware.access import administrative_accesses_to_course_for_user, has_access
from lms.djangoapps.discussion.django_comment_client.utils import get_user_role_names, has_forum_access
from lms.djangoapps.grades.rest_api.v1.gradebook_views import has_gradebook_api_access
from lms.djangoapps.instructor import permissions
from openedx.core.djangoapps.django_comment_common.models import (
    FORUM_ROLE_ADMINISTRATOR,
    FORUM_ROLE_COMMUNITY_TA,
    FORUM_ROLE_MODERATOR,
)


def is_django_staff(user: AbstractUser, course_key: CourseKey) -> bool:  # pylint: disable=unused-argument
    """
    Check the legacy access of the endpoints restricted to Django staff.

    It follows the same rule as DRF's ``IsAdminUser`` (``user.is_staff``), regardless
    of the course. It is not a default of ``LEGACY_PERMISSION_CHECKS``: views pass it
    as their ``legacy_permission_check``.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check. It is not used, as the rule
            does not depend on the course.

    Returns:
        bool: True for Django staff. Course staff and course instructors are not
        included.
    """
    return bool(user and user.is_staff)


def has_staff_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check whether the user has course staff access.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True for course staff, course instructors and global staff.
    """
    return bool(has_access(user, "staff", course_key))


def has_instructor_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check whether the user has course instructor access.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True for course instructors and global staff.
    """
    return bool(has_access(user, "instructor", course_key))


def has_course_team_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check the access to the course team.

    It is the pre-AuthZ rule of the course team endpoints.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True with instructor access, or with staff access plus the forum
            Administrator role.
    """
    return has_instructor_access(user, course_key) or (
        has_staff_access(user, course_key) and has_forum_access(user, course_key, FORUM_ROLE_ADMINISTRATOR)
    )


def has_cohort_manage_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check the legacy access to change cohorts.

    It applies to any non-GET request of the cohorts API. Forum roles are not
    enough here: only global staff, superusers and course staff or instructors
    can change cohorts.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True for global staff, superusers, course staff and course
        instructors.
    """
    if GlobalStaff().has_user(user) or user.is_superuser:
        return True
    _, staff_access, instructor_access = administrative_accesses_to_course_for_user(user, course_key)
    return bool(staff_access or instructor_access)


def has_cohort_view_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check the legacy access to read cohorts (GET requests of the cohorts API).

    It applies to GET requests of the cohorts API, where the forum Administrator,
    Moderator and Community TA roles are also allowed to read.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True for everyone who can manage cohorts, plus the forum
        Administrator, Moderator and Community TA roles.
    """
    if has_cohort_manage_access(user, course_key):
        return True
    return bool(
        get_user_role_names(user, course_key)
        & {FORUM_ROLE_ADMINISTRATOR, FORUM_ROLE_MODERATOR, FORUM_ROLE_COMMUNITY_TA}
    )


def has_gradebook_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check the legacy access to the gradebook.

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True with course author (Studio write) access. CCX courses follow
        the CCX rule of the gradebook API.
    """
    return has_gradebook_api_access(user, course_key)


def has_grading_settings_access(user: AbstractUser, course_key: CourseKey) -> bool:
    """
    Check the legacy access to the grading settings.

    It follows the same rule as the Studio grading settings (``grading_handler``).

    Args:
        user (AbstractUser): The user to check.
        course_key (CourseKey): The course to check.

    Returns:
        bool: True with Studio read access.
    """
    return bool(has_studio_read_access(user, course_key))


def bridgekeeper_check(permission_name: str):
    """
    Build a legacy check from a ``bridgekeeper`` permission.

    The permissions are those of ``lms.djangoapps.instructor.permissions``.

    Args:
        permission_name (str): The bridgekeeper permission, e.g.
            ``instructor.view_enrollments``.

    Returns:
        Callable[[AbstractUser, CourseKey], bool]: A check that evaluates the
        permission against the course.
    """

    def _check(user: AbstractUser, course_key: CourseKey) -> bool:
        return user.has_perm(permission_name, course_key)

    return _check


# Default legacy check of every permission, as used for the tab visibility and
# ``authz_permissions``. Endpoints whose legacy rule differs (e.g. beta testers,
# which need instructor access) pass their own check.
LEGACY_PERMISSION_CHECKS = {
    COURSES_VIEW_COURSE_INFO.identifier: bridgekeeper_check(permissions.VIEW_DASHBOARD),
    COURSES_VIEW_ENROLLMENTS.identifier: bridgekeeper_check(permissions.VIEW_ENROLLMENTS),
    COURSES_ENROLL_LEARNERS.identifier: bridgekeeper_check(permissions.CAN_ENROLL),
    COURSES_UNENROLL_LEARNERS.identifier: bridgekeeper_check(permissions.CAN_ENROLL),
    COURSES_VIEW_COURSE_TEAM.identifier: has_course_team_access,
    COURSES_MANAGE_COURSE_TEAM.identifier: has_course_team_access,
    COURSES_VIEW_GRADEBOOK.identifier: has_gradebook_access,
    COURSES_VIEW_GRADING_SETTINGS.identifier: has_grading_settings_access,
    COURSES_MANAGE_LEARNER_GRADING.identifier: bridgekeeper_check(permissions.OVERRIDE_GRADES),
    COURSES_VIEW_LEARNER_COURSE_STATUS.identifier: bridgekeeper_check(permissions.VIEW_DASHBOARD),
    COURSES_MANAGE_BULK_LEARNER_GRADING.identifier: has_instructor_access,
    COURSES_VIEW_LEARNER_EXTENSIONS.identifier: bridgekeeper_check(permissions.VIEW_DASHBOARD),
    COURSES_MANAGE_LEARNER_EXTENSIONS.identifier: bridgekeeper_check(permissions.GIVE_STUDENT_EXTENSION),
    COURSES_VIEW_COHORTS.identifier: has_cohort_view_access,
    COURSES_MANAGE_COHORTS.identifier: has_cohort_manage_access,
    COURSES_VIEW_LEARNER_CERTIFICATES.identifier: bridgekeeper_check(permissions.VIEW_ISSUED_CERTIFICATES),
    COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY.identifier: bridgekeeper_check(permissions.VIEW_ISSUED_CERTIFICATES),
    COURSES_MANAGE_LEARNER_CERTIFICATES.identifier: bridgekeeper_check(permissions.CERTIFICATE_EXCEPTION_VIEW),
    COURSES_MANAGE_STUDENT_GENERATED_CERTIFICATE_SETTINGS.identifier: bridgekeeper_check(
        permissions.ENABLE_CERTIFICATE_GENERATION
    ),
}
