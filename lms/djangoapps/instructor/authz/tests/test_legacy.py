"""
Tests for the legacy (pre-AuthZ) checks of the Instructor Dashboard.
"""

import ddt
from django.contrib.auth.models import AbstractUser
from django.test import TestCase
from opaque_keys.edx.locator import CourseLocator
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

from common.djangoapps.student.roles import (
    CourseDataResearcherRole,
    CourseInstructorRole,
    CourseLimitedStaffRole,
    CourseStaffRole,
    OrgInstructorRole,
    OrgStaffRole,
)
from common.djangoapps.student.tests.factories import InstructorFactory, UserFactory
from lms.djangoapps.instructor import permissions
from lms.djangoapps.instructor.authz.legacy import (
    LEGACY_PERMISSION_CHECKS,
    bridgekeeper_check,
    has_cohort_manage_access,
    has_cohort_view_access,
    has_course_team_access,
    has_gradebook_access,
    has_grading_settings_access,
    has_instructor_access,
    has_staff_access,
    is_django_staff,
)
from openedx.core.djangoapps.django_comment_common.models import (
    FORUM_ROLE_ADMINISTRATOR,
    FORUM_ROLE_COMMUNITY_TA,
    FORUM_ROLE_MODERATOR,
    Role,
)
from openedx.core.djangolib.testing.utils import skip_unless_lms

COURSE_KEY = CourseLocator("edX", "Demo", "2026")
OTHER_COURSE_KEY = CourseLocator("edX", "Demo", "2027")
FORUM_ROLES = (FORUM_ROLE_ADMINISTRATOR, FORUM_ROLE_MODERATOR, FORUM_ROLE_COMMUNITY_TA)

USER_TYPES = (
    "no_roles",
    "global_staff",
    "course_staff",
    "course_instructor",
    "limited_staff",
    "data_researcher",
    "org_staff",
    "org_instructor",
    "forum_administrator",
    "course_staff_forum_administrator",
    "other_course_instructor",
)

# User types with course staff access in the LMS.
STAFF_ACCESS = frozenset(
    {
        "global_staff",
        "course_staff",
        "course_instructor",
        "limited_staff",
        "org_staff",
        "org_instructor",
        "course_staff_forum_administrator",
    }
)
INSTRUCTOR_ACCESS = frozenset({"global_staff", "course_instructor", "org_instructor"})
COURSE_TEAM_ACCESS = INSTRUCTOR_ACCESS | {"course_staff_forum_administrator"}
# Limited Staff has no Studio read access, but keeps course author access in the LMS.
STUDIO_READ_ACCESS = STAFF_ACCESS - {"limited_staff"}
DASHBOARD_ACCESS = STAFF_ACCESS | {"data_researcher"}
COHORT_VIEW_ACCESS = STAFF_ACCESS | {"forum_administrator"}
# ``instructor.view_issued_certificates``: staff access, plus the data researcher role.
ISSUED_CERTIFICATES_ACCESS = STAFF_ACCESS | {"data_researcher"}


def create_user_with_roles(user_type: str) -> AbstractUser:
    """
    Create a user holding the roles of a user type.

    Course and forum roles are granted in ``COURSE_KEY``, except those of
    ``other_course_instructor``, granted in ``OTHER_COURSE_KEY``.

    Args:
        user_type (str): One of ``USER_TYPES``.

    Returns:
        User: The new user.
    """
    user = UserFactory(is_staff=user_type == "global_staff")
    course_roles = {
        "course_staff": CourseStaffRole(COURSE_KEY),
        "course_instructor": CourseInstructorRole(COURSE_KEY),
        "limited_staff": CourseLimitedStaffRole(COURSE_KEY),
        "data_researcher": CourseDataResearcherRole(COURSE_KEY),
        "org_staff": OrgStaffRole(COURSE_KEY.org),
        "org_instructor": OrgInstructorRole(COURSE_KEY.org),
        "course_staff_forum_administrator": CourseStaffRole(COURSE_KEY),
        "other_course_instructor": CourseInstructorRole(OTHER_COURSE_KEY),
    }
    if user_type in course_roles:
        course_roles[user_type].add_users(user)
    if user_type in ("forum_administrator", "course_staff_forum_administrator"):
        Role.objects.get_or_create(name=FORUM_ROLE_ADMINISTRATOR, course_id=COURSE_KEY)[0].users.add(user)
    return user


@skip_unless_lms
class IsDjangoStaffTest(TestCase):
    """
    ``is_django_staff`` must behave as DRF's ``IsAdminUser``.
    """

    def test_django_staff_is_allowed(self):
        """A user with the Django ``is_staff`` flag is allowed."""
        assert is_django_staff(UserFactory(is_staff=True), COURSE_KEY)

    def test_regular_user_is_denied(self):
        """A user without the ``is_staff`` flag is denied."""
        assert not is_django_staff(UserFactory(), COURSE_KEY)

    def test_course_instructor_without_is_staff_is_denied(self):
        """Course-level roles do not grant access, only the Django ``is_staff`` flag does."""
        instructor = InstructorFactory(course_key=COURSE_KEY)
        assert not is_django_staff(instructor, COURSE_KEY)

    def test_missing_user_is_denied(self):
        """A missing user is denied instead of raising."""
        assert not is_django_staff(None, COURSE_KEY)


@skip_unless_lms
@ddt.ddt
class CohortLegacyAccessTest(TestCase):
    """
    ``has_cohort_view_access`` and ``has_cohort_manage_access`` must keep the rule of
    the removed ``IsStaffOrAdmin`` permission class for reads and writes.
    """

    def _assert_access(self, user, can_view, can_manage):
        """
        Assert the result of both cohort checks for the user in ``COURSE_KEY``.

        Args:
            user (User): The user to check.
            can_view (bool): The expected result of ``has_cohort_view_access``.
            can_manage (bool): The expected result of ``has_cohort_manage_access``.
        """
        assert has_cohort_view_access(user, COURSE_KEY) == can_view
        assert has_cohort_manage_access(user, COURSE_KEY) == can_manage

    @ddt.data({"is_staff": True}, {"is_superuser": True})
    def test_platform_users_can_view_and_manage(self, user_flags):
        """
        Global staff and superusers without ``is_staff`` can view and manage.

        Args:
            user_flags (dict): The Django user flags to set.
        """
        self._assert_access(UserFactory(**user_flags), can_view=True, can_manage=True)

    @ddt.data(CourseStaffRole, CourseInstructorRole)
    def test_course_roles_can_view_and_manage(self, role_class):
        """
        Course staff and course instructors can view and manage.

        Args:
            role_class (type): The course role to grant.
        """
        user = UserFactory()
        role_class(COURSE_KEY).add_users(user)

        self._assert_access(user, can_view=True, can_manage=True)

    @ddt.data(OrgStaffRole, OrgInstructorRole)
    def test_org_roles_can_view_and_manage(self, role_class):
        """
        Organization staff and instructors can view and manage the courses of the org.

        Args:
            role_class (type): The organization role to grant.
        """
        user = UserFactory()
        role_class(COURSE_KEY.org).add_users(user)

        self._assert_access(user, can_view=True, can_manage=True)

    @ddt.data(*FORUM_ROLES)
    def test_forum_roles_can_only_view(self, role_name):
        """
        The privileged forum roles pass the view check but not the manage check.

        Args:
            role_name (str): The forum role to grant.
        """
        user = UserFactory()
        Role.objects.get_or_create(name=role_name, course_id=COURSE_KEY)[0].users.add(user)

        self._assert_access(user, can_view=True, can_manage=False)

    def test_user_without_roles_is_denied(self):
        """A user without roles can neither view nor manage."""
        self._assert_access(UserFactory(), can_view=False, can_manage=False)

    def test_roles_in_another_course_are_denied(self):
        """Course and forum roles of another course do not grant access."""
        user = UserFactory()
        CourseStaffRole(OTHER_COURSE_KEY).add_users(user)
        Role.objects.get_or_create(name=FORUM_ROLE_MODERATOR, course_id=OTHER_COURSE_KEY)[0].users.add(user)

        self._assert_access(user, can_view=False, can_manage=False)


@skip_unless_lms
@ddt.ddt
class CourseAccessTest(TestCase):
    """
    ``has_staff_access`` and ``has_instructor_access`` follow the courseware access levels.
    """

    @ddt.data(*USER_TYPES)
    def test_staff_access(self, user_type):
        """
        Course and org staff and instructors, and global staff, have staff access.

        Args:
            user_type (str): The user type to check.
        """
        assert has_staff_access(create_user_with_roles(user_type), COURSE_KEY) == (user_type in STAFF_ACCESS)

    @ddt.data(*USER_TYPES)
    def test_instructor_access(self, user_type):
        """
        Only course and org instructors, and global staff, have instructor access.

        Args:
            user_type (str): The user type to check.
        """
        assert has_instructor_access(create_user_with_roles(user_type), COURSE_KEY) == (user_type in INSTRUCTOR_ACCESS)


@skip_unless_lms
@ddt.ddt
class CourseTeamAccessTest(TestCase):
    """
    ``has_course_team_access`` follows the pre-AuthZ rule of the course team endpoints.
    """

    @ddt.data(*USER_TYPES)
    def test_course_team_access(self, user_type):
        """
        It requires instructor access, or staff access plus the forum Administrator role.

        Args:
            user_type (str): The user type to check.
        """
        user = create_user_with_roles(user_type)

        assert has_course_team_access(user, COURSE_KEY) == (user_type in COURSE_TEAM_ACCESS)


@skip_unless_lms
@ddt.ddt
class GradingAccessTest(TestCase):
    """
    ``has_gradebook_access`` and ``has_grading_settings_access`` follow the Studio rules.
    """

    @ddt.data(*USER_TYPES)
    def test_gradebook_access(self, user_type):
        """
        The gradebook requires course author access, which Limited Staff holds in the LMS.

        Args:
            user_type (str): The user type to check.
        """
        assert has_gradebook_access(create_user_with_roles(user_type), COURSE_KEY) == (user_type in STAFF_ACCESS)

    @ddt.data(*USER_TYPES)
    def test_grading_settings_access(self, user_type):
        """
        The grading settings require Studio read access, which Limited Staff lacks.

        Args:
            user_type (str): The user type to check.
        """
        user = create_user_with_roles(user_type)

        assert has_grading_settings_access(user, COURSE_KEY) == (user_type in STUDIO_READ_ACCESS)


@skip_unless_lms
@ddt.ddt
class BridgekeeperCheckTest(TestCase):
    """
    ``bridgekeeper_check`` evaluates the given permission against the course.
    """

    @ddt.data(
        ("data_researcher", True),
        ("global_staff", True),
        ("course_staff", False),
        ("no_roles", False),
    )
    @ddt.unpack
    def test_evaluates_the_given_permission(self, user_type, expected):
        """
        The check follows the rule of the permission it was built with.

        Args:
            user_type (str): The user type to check.
            expected (bool): Whether ``instructor.research`` is granted.
        """
        check = bridgekeeper_check(permissions.CAN_RESEARCH)

        assert check(create_user_with_roles(user_type), COURSE_KEY) == expected

    def test_is_scoped_to_the_course(self):
        """A role only grants the permission in its own course."""
        check = bridgekeeper_check(permissions.CAN_RESEARCH)
        user = create_user_with_roles("data_researcher")

        assert not check(user, OTHER_COURSE_KEY)


@skip_unless_lms
@ddt.ddt
class LegacyPermissionChecksTest(TestCase):
    """
    ``LEGACY_PERMISSION_CHECKS`` maps every AuthZ permission to its legacy rule.
    """

    EXPECTED_ACCESS = {
        COURSES_VIEW_COURSE_INFO.identifier: DASHBOARD_ACCESS,
        COURSES_VIEW_ENROLLMENTS.identifier: STAFF_ACCESS,
        COURSES_ENROLL_LEARNERS.identifier: STAFF_ACCESS,
        COURSES_UNENROLL_LEARNERS.identifier: STAFF_ACCESS,
        COURSES_VIEW_COURSE_TEAM.identifier: COURSE_TEAM_ACCESS,
        COURSES_MANAGE_COURSE_TEAM.identifier: COURSE_TEAM_ACCESS,
        COURSES_VIEW_GRADEBOOK.identifier: STAFF_ACCESS,
        COURSES_VIEW_GRADING_SETTINGS.identifier: STUDIO_READ_ACCESS,
        COURSES_MANAGE_LEARNER_GRADING.identifier: STAFF_ACCESS,
        COURSES_VIEW_LEARNER_COURSE_STATUS.identifier: DASHBOARD_ACCESS,
        COURSES_MANAGE_BULK_LEARNER_GRADING.identifier: INSTRUCTOR_ACCESS,
        COURSES_VIEW_LEARNER_EXTENSIONS.identifier: DASHBOARD_ACCESS,
        COURSES_MANAGE_LEARNER_EXTENSIONS.identifier: STAFF_ACCESS,
        COURSES_VIEW_COHORTS.identifier: COHORT_VIEW_ACCESS,
        COURSES_MANAGE_COHORTS.identifier: STAFF_ACCESS,
        COURSES_VIEW_LEARNER_CERTIFICATES.identifier: ISSUED_CERTIFICATES_ACCESS,
        COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY.identifier: ISSUED_CERTIFICATES_ACCESS,
        COURSES_MANAGE_LEARNER_CERTIFICATES.identifier: INSTRUCTOR_ACCESS,
        COURSES_MANAGE_STUDENT_GENERATED_CERTIFICATE_SETTINGS.identifier: INSTRUCTOR_ACCESS,
    }

    def test_every_permission_has_an_expected_rule(self):
        """A permission added to the mapping must also be added to this test."""
        assert set(LEGACY_PERMISSION_CHECKS) == set(self.EXPECTED_ACCESS)

    @ddt.data(*USER_TYPES)
    def test_access_of_user_type(self, user_type):
        """
        Each permission grants the user type the access its legacy rule gives.

        Args:
            user_type (str): The user type to check.
        """
        user = create_user_with_roles(user_type)

        for permission, allowed_user_types in self.EXPECTED_ACCESS.items():
            with self.subTest(permission=permission):
                assert LEGACY_PERMISSION_CHECKS[permission](user, COURSE_KEY) == (user_type in allowed_user_types)
