"""
Tests for the AuthZ enforcement of the Instructor Dashboard API v2.

They cover the tabs, ``authz_enabled`` and the migrated endpoints.
"""

import json
from datetime import datetime
from itertools import product
from textwrap import dedent
from unittest.mock import MagicMock, patch
from uuid import uuid4

import ddt
from ccx_keys.locator import CCXLocator
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from openedx_authz.api import users as authz_users_api
from openedx_authz.api.data import ActionData, CourseOverviewData, OrgCourseOverviewGlobData, RoleData
from openedx_authz.authz import (
    COURSE_ADMIN,
    COURSE_AUDITOR,
    COURSE_BETA_TESTER,
    COURSE_DATA_RESEARCHER,
    COURSE_EDITOR,
    COURSE_LIMITED_STAFF,
    COURSE_STAFF,
    COURSES_ENROLL_LEARNERS,
    COURSES_MANAGE_BULK_LEARNER_GRADING,
    COURSES_MANAGE_COURSE_TEAM,
    COURSES_MANAGE_LEARNER_CERTIFICATES,
    COURSES_MANAGE_LEARNER_EXTENSIONS,
    COURSES_MANAGE_LEARNER_GRADING,
    COURSES_MANAGE_STUDENT_GENERATED_CERTIFICATE_SETTINGS,
    COURSES_UNENROLL_LEARNERS,
    COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY,
    COURSES_VIEW_COURSE_INFO,
    COURSES_VIEW_COURSE_TEAM,
    COURSES_VIEW_ENROLLMENTS,
    COURSES_VIEW_GRADEBOOK,
    COURSES_VIEW_GRADING_SETTINGS,
    COURSES_VIEW_LEARNER_CERTIFICATES,
    COURSES_VIEW_LEARNER_COURSE_STATUS,
    COURSES_VIEW_LEARNER_EXTENSIONS,
)
from openedx_authz.engine.enforcer import AuthzEnforcer
from organizations.tests.factories import OrganizationFactory
from pytz import UTC
from rest_framework import status
from rest_framework.test import APIClient

from common.djangoapps.student.models import CourseEnrollment
from common.djangoapps.student.roles import (
    CourseBetaTesterRole,
    CourseDataResearcherRole,
    CourseInstructorRole,
    CourseLimitedStaffRole,
    CourseStaffRole,
)
from common.djangoapps.student.tests.factories import (
    CourseEnrollmentFactory,
    InstructorFactory,
    StaffFactory,
    UserFactory,
)
from lms.djangoapps.ccx.tests.utils import CcxTestCase
from lms.djangoapps.certificates.data import CertificateStatuses
from lms.djangoapps.certificates.tests.factories import (
    CertificateAllowlistFactory,
    CertificateInvalidationFactory,
    GeneratedCertificateFactory,
)
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.courseware.tabs import get_course_tab_list
from lms.djangoapps.instructor.access import update_forum_role
from lms.djangoapps.instructor.authz import constants
from lms.djangoapps.instructor.authz.api import user_has_instructor_permission
from lms.djangoapps.instructor.authz.compat import LEGACY_ROLE_COMPAT_PERMISSIONS
from lms.djangoapps.instructor.authz.tests.mixins import InstructorAuthzTestMixin
from lms.djangoapps.instructor.permissions import OVERRIDE_GRADES
from lms.djangoapps.instructor_task.models import InstructorTask
from openedx.core.djangoapps.course_date_signals.handlers import extract_dates
from openedx.core.djangoapps.django_comment_common.models import (
    FORUM_ROLE_ADMINISTRATOR,
    FORUM_ROLE_MODERATOR,
    Role,
)
from openedx.core.djangoapps.django_comment_common.utils import seed_permissions_roles
from xmodule.modulestore.tests.django_utils import SharedModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

API = "lms.djangoapps.instructor.authz.api"

# Tabs migrated to AuthZ, each with one of the permissions that show it.
MIGRATED_TABS = {tab: permissions[0] for tab, permissions in constants.TAB_PERMISSIONS.items()}

# Every (tab, permission) pair: a single permission of the tab is enough to show it.
TAB_PERMISSION_PAIRS = [
    (tab, permission) for tab, permissions in constants.TAB_PERMISSIONS.items() for permission in permissions
]

def allowed_only(*permissions):
    """
    Build an ``is_user_allowed`` side effect that grants only the given permissions.
    """
    return lambda _username, permission, _scope: permission in permissions


def allowed_all_except(*permissions):
    """
    Build an ``is_user_allowed`` side effect that grants every permission but the given ones.
    """
    return lambda _username, permission, _scope: permission not in permissions


@ddt.ddt
class CourseMetadataViewAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    ``CourseMetadataView`` tabs and permissions follow the AuthZ flag.

    With the flag on they are resolved through AuthZ, and through the legacy
    roles when it is off.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        # The Date Extensions tab is only shown when edx-when is enabled for the course, and the
        # Certificates tab when certificate generation is enabled on the platform.
        for target, return_value in (
            ("lms.djangoapps.instructor.views.serializers_v2.is_enabled_for_course", True),
            (
                "lms.djangoapps.instructor.views.serializers_v2.CertificateGenerationConfiguration.current",
                MagicMock(enabled=True),
            ),
        ):
            patcher = patch(target, return_value=return_value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.url = reverse("instructor_api_v2:course_metadata", kwargs={"course_id": str(self.course_key)})

    def _get(self, user):
        self.client.force_authenticate(user=user)
        return self.client.get(self.url)

    def _tab_ids(self, response):
        return {tab["tab_id"] for tab in response.data["tabs"]}

    def test_existing_permissions_field_is_unchanged(self):
        """The legacy ``permissions`` field keeps the same keys."""
        user = self.create_user_with_authz_role(COURSE_ADMIN.external_key, self.course_key)

        response = self._get(user)

        assert response.status_code == status.HTTP_200_OK
        assert set(response.data["permissions"]) == {
            "admin",
            "instructor",
            "finance_admin",
            "sales_admin",
            "staff",
            "forum_admin",
            "data_researcher",
        }

    @ddt.data(COURSE_ADMIN, COURSE_STAFF)
    def test_authz_role_sees_migrated_tabs(self, role):
        """A Course Admin and a Course Staff see exactly the migrated tabs, and AuthZ is reported as enabled."""
        user = self.create_user_with_authz_role(role.external_key, self.course_key)

        response = self._get(user)

        assert response.status_code == status.HTTP_200_OK
        assert self._tab_ids(response) == set(MIGRATED_TABS)
        assert response.data["authz_enabled"] is True

    def test_authz_denied_overrides_legacy_roles(self):
        """
        With the flag on, AuthZ denying a legacy instructor means no access.
        """
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            response = self._get(instructor)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["error_code"] == "permission_denied"
        assert response.data["developer_message"]

    def test_authz_limited_staff_has_the_legacy_access(self):
        """
        With the flag on, the legacy limited staff gets the same tabs as with the flag off.

        AuthZ defines no dashboard permission for ``course_limited_staff``, which had the
        access of the course staff before AuthZ.
        """
        self.set_authz_enabled(False)
        legacy_user = UserFactory()
        CourseLimitedStaffRole(self.course_key).add_users(legacy_user)
        legacy_response = self._get(legacy_user)

        self.set_authz_enabled(True)
        user = self.create_user_with_authz_role(COURSE_LIMITED_STAFF.external_key, self.course_key)
        response = self._get(user)

        assert legacy_response.status_code == status.HTTP_200_OK
        assert response.status_code == status.HTTP_200_OK
        assert self._tab_ids(response)
        assert self._tab_ids(response) == self._tab_ids(legacy_response)

    def test_authz_beta_tester_keeps_the_legacy_denial(self):
        """With the flag on, the legacy beta tester is denied, as it was before AuthZ."""
        user = self.create_user_with_authz_role(COURSE_BETA_TESTER.external_key, self.course_key)

        assert self._get(user).status_code == status.HTTP_403_FORBIDDEN

    def test_authz_data_researcher_sees_its_tabs(self):
        """
        With the flag on, a data researcher sees Data Downloads through its legacy rule, and
        Course Info and Certificates through the permissions its AuthZ role grants
        (``courses.view_course_info`` and the certificate view permissions).
        """
        user = self.create_user_with_authz_role(COURSE_DATA_RESEARCHER.external_key, self.course_key)

        response = self._get(user)

        assert response.status_code == status.HTTP_200_OK
        assert self._tab_ids(response) == {"data_downloads", "course_info", "certificates"}

    def test_legacy_data_researcher_sees_only_data_downloads(self):
        """With the flag off, a data researcher sees the same tab through the legacy role."""
        self.set_authz_enabled(False)
        user = UserFactory()
        CourseDataResearcherRole(self.course_key).add_users(user)

        response = self._get(user)

        assert response.status_code == status.HTTP_200_OK
        assert self._tab_ids(response) == {"data_downloads"}

    @ddt.data(COURSE_AUDITOR.external_key, COURSE_EDITOR.external_key, COURSE_STAFF.external_key)
    def test_authz_other_roles_do_not_get_data_downloads(self, role):
        """With the flag on, the data researcher permission does not leak into other roles."""
        user = self.create_user_with_authz_role(role, self.course_key)

        response = self._get(user)

        assert "data_downloads" not in self._tab_ids(response)

    @ddt.data(*constants.INSTRUCTOR_DASHBOARD_PERMISSIONS)
    def test_authz_any_dashboard_permission_grants_access(self, permission):
        """With the flag on, a single dashboard permission, not only ``view_course_info``, grants access."""
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=lambda _u, perm, _s: perm == permission):
            response = self._get(user)

        assert response.status_code == status.HTTP_200_OK

    @ddt.data(*TAB_PERMISSION_PAIRS)
    @ddt.unpack
    def test_authz_tab_shown_with_any_of_its_permissions(self, tab_id, tab_permission):
        """
        A tab is shown with any one of its permissions, and hidden without all of them.
        """
        user = UserFactory()

        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=allowed_only(COURSES_VIEW_COURSE_INFO.identifier),
        ):
            tabs_without_permission = self._tab_ids(self._get(user))
        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=allowed_only(COURSES_VIEW_COURSE_INFO.identifier, tab_permission),
        ):
            tabs_with_permission = self._tab_ids(self._get(user))

        assert tab_id in tabs_with_permission
        if tab_id != "course_info":
            assert tab_id not in tabs_without_permission

    @ddt.data(
        # Without ENABLE_CERTIFICATES_INSTRUCTOR_MANAGE, only global staff sees Certificates.
        (InstructorFactory, {"certificates"}),
        # Staff without the forum Administrator role does not see Course Team, and without
        # instructor access does not see Date Extensions.
        (StaffFactory, {"course_team", "date_extensions", "certificates"}),
    )
    @ddt.unpack
    def test_legacy_role_sees_its_migrated_tabs(self, user_factory, hidden_tabs):
        """With the flag off, the legacy role decides the migrated tabs and AuthZ is reported as disabled."""
        self.set_authz_enabled(False)
        user = user_factory(course_key=self.course_key)

        response = self._get(user)

        assert response.status_code == status.HTTP_200_OK
        assert self._tab_ids(response) & set(MIGRATED_TABS) == set(MIGRATED_TABS) - hidden_tabs
        assert response.data["authz_enabled"] is False

    def test_legacy_does_not_query_authz(self):
        """With the flag off, AuthZ is not queried."""
        self.set_authz_enabled(False)
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._get(instructor)

        assert response.status_code == status.HTTP_200_OK
        is_user_allowed.assert_not_called()


class GradebookAccessTestMixin:
    """
    Compare ``has_gradebook_access`` with the answer of the Gradebook API.
    """

    def assert_gradebook_access(self, user, course_key, expected) -> None:
        """
        Assert the course info value, and that the Gradebook API agrees with it.

        Args:
            user (User): The user making both requests.
            course_key (CourseKey): The course to check.
            expected (bool): Whether the user should have Gradebook access.
        """
        self.client.force_authenticate(user=user)

        course_info = self.client.get(
            reverse("instructor_api_v2:course_metadata", kwargs={"course_id": str(course_key)})
        )
        gradebook = self.client.get(
            reverse("grades_api:v1:course_gradebook_grading_info", kwargs={"course_id": str(course_key)})
        )

        assert course_info.status_code == status.HTTP_200_OK
        assert course_info.data["has_gradebook_access"] is expected
        assert gradebook.status_code == (status.HTTP_200_OK if expected else status.HTTP_403_FORBIDDEN)


@ddt.ddt
class CourseMetadataViewGradebookAccessTest(
    GradebookAccessTestMixin, InstructorAuthzTestMixin, SharedModuleStoreTestCase
):
    """
    ``has_gradebook_access`` follows the access check of the Gradebook API.
    """

    @classmethod
    def setUpClass(cls) -> None:
        """Create the course shared by the tests."""
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    def setUp(self) -> None:
        """Create the API client."""
        super().setUp()
        self.client = APIClient()

    @ddt.data(
        (COURSE_ADMIN, True),
        (COURSE_STAFF, True),
        # Has course author access in the LMS through its legacy equivalent.
        (COURSE_LIMITED_STAFF, True),
        (COURSE_EDITOR, False),
        (COURSE_AUDITOR, False),
    )
    @ddt.unpack
    def test_authz_role(self, role, expected) -> None:
        """
        With the flag on, only the roles the Gradebook API accepts get ``true``.

        Args:
            role (RoleData): The AuthZ role assigned to the user.
            expected (bool): Whether the role should have Gradebook access.
        """
        user = self.create_user_with_authz_role(role.external_key, self.course_key)

        self.assert_gradebook_access(user, self.course_key, expected)

    def test_authz_custom_role_with_view_gradebook(self) -> None:
        """The Gradebook API does not check ``courses.view_gradebook``, so a role granting it gets ``false``."""
        AuthzEnforcer.get_enforcer().add_policy(
            RoleData(external_key="gradebook_viewer").namespaced_key,
            ActionData(external_key=COURSES_VIEW_GRADEBOOK.identifier).namespaced_key,
            f"{CourseOverviewData.NAMESPACE}^*",
            "allow",
        )
        user = self.create_user_with_authz_role("gradebook_viewer", self.course_key)
        assert authz_users_api.is_user_allowed(user.username, COURSES_VIEW_GRADEBOOK.identifier, str(self.course_key))

        self.assert_gradebook_access(user, self.course_key, False)

    @ddt.data(COURSE_EDITOR, COURSE_AUDITOR)
    def test_authz_one_role_with_access_is_enough(self, role_without_access) -> None:
        """
        A role without Gradebook access does not take away the access given by another role.

        Args:
            role_without_access (RoleData): The AuthZ role combined with Course Staff.
        """
        user = self.create_user_with_authz_role(role_without_access.external_key, self.course_key)
        self.assign_authz_role(user, COURSE_STAFF.external_key, self.course_key)

        self.assert_gradebook_access(user, self.course_key, True)

    @ddt.data(True, False)
    def test_global_staff(self, authz_enabled) -> None:
        """
        Global staff can access the Gradebook without a course role.

        Args:
            authz_enabled (bool): The value of the AuthZ flag.
        """
        self.set_authz_enabled(authz_enabled)

        self.assert_gradebook_access(UserFactory(is_staff=True), self.course_key, True)

    @ddt.data(StaffFactory, InstructorFactory)
    def test_legacy_course_team(self, user_factory) -> None:
        """
        With the flag off, the legacy course team can access the Gradebook.

        Args:
            user_factory (type): The factory that creates the course team member.
        """
        self.set_authz_enabled(False)

        self.assert_gradebook_access(user_factory(course_key=self.course_key), self.course_key, True)

    def test_legacy_data_researcher(self) -> None:
        """With the flag off, a dashboard user without course author access gets ``false``."""
        self.set_authz_enabled(False)
        user = UserFactory()
        CourseDataResearcherRole(self.course_key).add_users(user)

        self.assert_gradebook_access(user, self.course_key, False)


@ddt.ddt
@override_settings(CUSTOM_COURSES_EDX=True)
class CourseMetadataViewCcxGradebookAccessTest(GradebookAccessTestMixin, InstructorAuthzTestMixin, CcxTestCase):
    """
    ``has_gradebook_access`` and the legacy ``courses.view_gradebook`` check follow
    the CCX rule of the Gradebook API.
    """

    def setUp(self) -> None:
        """Create a CCX course, with the AuthZ flag off, and the API client."""
        super().setUp()
        self.set_authz_enabled(False)
        self.make_coach()
        ccx = self.make_ccx()
        self.ccx_key = CCXLocator.from_course_locator(self.course.id, str(ccx.id))
        self.client = APIClient()

    @ddt.data(CourseStaffRole, CourseInstructorRole)
    def test_ccx_course_team(self, role_class) -> None:
        """
        The CCX course team can access its Gradebook, although CCX courses have no course authors.

        Args:
            role_class (type): The legacy role class assigned on the CCX course.
        """
        user = UserFactory()
        role_class(self.ccx_key).add_users(user)

        self.assert_gradebook_access(user, self.ccx_key, True)
        assert user_has_instructor_permission(user, COURSES_VIEW_GRADEBOOK.identifier, self.ccx_key)

    def test_custom_courses_disabled(self) -> None:
        """With CCX disabled on the platform, the Gradebook API rejects even global staff."""
        user = UserFactory(is_staff=True)

        with override_settings(CUSTOM_COURSES_EDX=False):
            self.assert_gradebook_access(user, self.ccx_key, False)
            assert not user_has_instructor_permission(user, COURSES_VIEW_GRADEBOOK.identifier, self.ccx_key)


@ddt.ddt
class InstructorDashboardTabAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    The "Instructor" course tab of the LMS follows the AuthZ flag.

    With the flag on it is shown when the user holds at least one of the Instructor
    Dashboard permissions, and through the legacy roles when it is off.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()

    def _has_instructor_tab(self, user):
        return any(tab.type == "instructor" for tab in get_course_tab_list(user, self.course))

    def test_authz_role_with_permissions_shown(self):
        """With the flag on, a role that holds dashboard permissions sees the tab."""
        user = self.create_user_with_authz_role(COURSE_STAFF.external_key, self.course.id)

        assert self._has_instructor_tab(user)

    def test_authz_limited_staff_shown(self):
        """With the flag on, the legacy limited staff sees the tab, as it did before AuthZ."""
        user = self.create_user_with_authz_role(COURSE_LIMITED_STAFF.external_key, self.course.id)

        assert self._has_instructor_tab(user)

    def test_authz_data_researcher_shown(self):
        """With the flag on, a data researcher sees the tab, as it did before AuthZ."""
        user = self.create_user_with_authz_role(COURSE_DATA_RESEARCHER.external_key, self.course.id)

        assert self._has_instructor_tab(user)

    @ddt.data(*constants.INSTRUCTOR_DASHBOARD_PERMISSIONS)
    def test_authz_instructor_course_tab_shown_with_any_dashboard_permission(self, permission):
        """With the flag on, a single dashboard permission is enough to show the "Instructor" course tab."""
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=lambda _u, perm, _c: perm == permission):
            assert self._has_instructor_tab(user)

    def test_authz_without_permissions_hidden(self):
        """With the flag on, a user holding none of the permissions does not see the tab."""
        user = UserFactory()

        assert not self._has_instructor_tab(user)

    def test_authz_denied_overrides_legacy_staff(self):
        """With the flag on, legacy staff without AuthZ permissions does not see the tab."""
        staff = StaffFactory(course_key=self.course.id)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            assert not self._has_instructor_tab(staff)

    def test_legacy_staff_shown(self):
        """With the flag off, a legacy staff user sees the tab without querying AuthZ."""
        self.set_authz_enabled(False)
        staff = StaffFactory(course_key=self.course.id)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            assert self._has_instructor_tab(staff)

        is_user_allowed.assert_not_called()

    def test_legacy_without_role_hidden(self):
        """With the flag off, a user without any role does not see the tab."""
        self.set_authz_enabled(False)

        assert not self._has_instructor_tab(UserFactory())


@ddt.ddt
class CourseMetadataViewCourseInfoAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    ``CourseMetadataView`` returns the Course Info fields only with ``courses.view_course_info``.

    Without it, a user who can open the dashboard gets ``200`` with those fields set to ``null``,
    and the header and tab fields unchanged.
    """

    # Fields only the Course Info tab reads.
    COURSE_INFO_FIELDS = (
        "enrollment_start",
        "enrollment_end",
        "start",
        "end",
        "pacing",
        "has_started",
        "has_ended",
        "total_enrollment",
        "learner_count",
        "staff_count",
        "enrollment_counts",
        "num_sections",
        "grade_cutoffs",
        "course_errors",
        "studio_url",
    )
    # Course Info fields that always have a value for the test course when shown.
    VALUED_COURSE_INFO_FIELDS = (
        "start",
        "pacing",
        "has_started",
        "has_ended",
        "total_enrollment",
        "learner_count",
        "staff_count",
        "enrollment_counts",
        "num_sections",
        "grade_cutoffs",
        "course_errors",
    )
    # Fields the page header and the other tabs read, always returned.
    SHARED_FIELDS = (
        "course_id",
        "username",
        "display_name",
        "org",
        "course_number",
        "course_run",
        "tabs",
        "permissions",
        "authz_enabled",
        "disable_buttons",
        "gradebook_url",
        "has_gradebook_access",
        "studio_grading_url",
        "admin_console_url",
        "certificates_enabled",
        "analytics_dashboard_message",
        "proctored_exams_enabled",
    )

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.url = reverse("instructor_api_v2:course_metadata", kwargs={"course_id": str(self.course_key)})

    def _get(self, user):
        self.client.force_authenticate(user=user)
        return self.client.get(self.url)

    @staticmethod
    def _allow_only(*permissions):
        """Return an ``is_user_allowed`` side effect that grants only the given permissions."""
        identifiers = {permission.identifier for permission in permissions}
        return lambda _user, permission, _scope: permission in identifiers

    def _assert_course_info_shown(self, response):
        """Assert a ``200`` with the Course Info fields filled in."""
        assert response.status_code == status.HTTP_200_OK
        for field in self.VALUED_COURSE_INFO_FIELDS:
            assert response.data[field] is not None, field

    def _assert_course_info_hidden(self, response):
        """Assert a ``200`` with the Course Info fields ``null``, no Course Info tab, and the shared fields returned."""
        assert response.status_code == status.HTTP_200_OK
        for field in self.COURSE_INFO_FIELDS:
            assert response.data[field] is None, field
        assert "course_info" not in {tab["tab_id"] for tab in response.data["tabs"]}
        for field in self.SHARED_FIELDS:
            assert field in response.data, field
        assert response.data["course_id"] == str(self.course_key)
        assert response.data["display_name"] == self.course.display_name
        assert response.data["org"] == self.course_key.org
        assert response.data["course_number"] == self.course_key.course

    @ddt.data(COURSE_ADMIN, COURSE_STAFF)
    def test_authz_role_sees_course_info(self, role):
        """With the flag on, Course Admin and Course Staff get the Course Info fields."""
        user = self.create_user_with_authz_role(role.external_key, self.course_key)

        self._assert_course_info_shown(self._get(user))

    def test_authz_view_course_info_alone_shows_course_info(self):
        """With the flag on, ``courses.view_course_info`` alone is enough to get the Course Info fields."""
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=self._allow_only(COURSES_VIEW_COURSE_INFO)):
            self._assert_course_info_shown(self._get(user))

    @ddt.data(*(p for p in constants.INSTRUCTOR_DASHBOARD_PERMISSIONS if p != COURSES_VIEW_COURSE_INFO.identifier))
    def test_authz_other_dashboard_permission_hides_course_info(self, permission):
        """
        With the flag on, a user who opens the dashboard without ``courses.view_course_info``
        gets the Course Info fields as ``null`` and the shared fields unchanged.
        """
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=lambda _u, perm, _s: perm == permission):
            self._assert_course_info_hidden(self._get(user))

    def test_authz_denied_hides_course_info_from_legacy_staff(self):
        """With the flag on, AuthZ decides: legacy staff without ``courses.view_course_info`` gets no fields."""
        staff = StaffFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=self._allow_only(COURSES_VIEW_ENROLLMENTS)):
            self._assert_course_info_hidden(self._get(staff))

    def test_authz_data_researcher_keeps_course_info(self):
        """
        With the flag on, a data researcher keeps the Course Info fields it had before AuthZ,
        through the ``courses.view_course_info`` permission its AuthZ role grants.
        """
        user = self.create_user_with_authz_role(COURSE_DATA_RESEARCHER.external_key, self.course_key)

        self._assert_course_info_shown(self._get(user))

    def test_hidden_fields_are_not_computed(self):
        """Without ``courses.view_course_info``, the enrollment counts are not queried."""
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=self._allow_only(COURSES_VIEW_ENROLLMENTS)):
            with patch.object(CourseEnrollment.objects, "enrollment_counts") as enrollment_counts:
                self._assert_course_info_hidden(self._get(user))

        enrollment_counts.assert_not_called()

    def test_view_course_info_is_resolved_once(self):
        """``courses.view_course_info`` is checked once per response, not once per field."""
        user = self.create_user_with_authz_role(COURSE_STAFF.external_key, self.course_key)

        with patch(
            "lms.djangoapps.instructor.views.serializers_v2.user_has_instructor_permission",
            wraps=user_has_instructor_permission,
        ) as check:
            self._assert_course_info_shown(self._get(user))

        assert check.call_count == 1

    @ddt.data(StaffFactory, InstructorFactory)
    def test_authz_legacy_role_without_authz_role_is_denied(self, user_factory):
        """With the flag on, legacy staff and instructors without an AuthZ role get the standard ``403``."""
        # With the flag on, adding a legacy role assigns its AuthZ equivalent instead,
        # so the legacy-only user is created with the flag off.
        self.set_authz_enabled(False)
        user = user_factory(course_key=self.course_key)
        self.set_authz_enabled(True)

        response = self._get(user)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["error_code"] == "permission_denied"

    @ddt.data(StaffFactory, InstructorFactory)
    def test_legacy_role_sees_course_info(self, user_factory):
        """With the flag off, legacy staff and instructors get the Course Info fields without querying AuthZ."""
        self.set_authz_enabled(False)
        user = user_factory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            self._assert_course_info_shown(self._get(user))

        is_user_allowed.assert_not_called()

    def test_legacy_data_researcher_sees_course_info(self):
        """With the flag off, a data researcher keeps the Course Info fields through ``VIEW_DASHBOARD``."""
        self.set_authz_enabled(False)
        user = UserFactory()
        CourseDataResearcherRole(self.course_key).add_users(user)

        self._assert_course_info_shown(self._get(user))

@ddt.ddt
class EnrollmentsTabAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    The endpoints of the Enrollments tab follow the AuthZ flag.

    With the flag on each one requires its AuthZ permission; enrolling and unenrolling
    are checked separately. With the flag off the legacy rules apply.
    """

    # Endpoint -> AuthZ permission it requires.
    ENDPOINT_PERMISSIONS = {
        "list": COURSES_VIEW_ENROLLMENTS,
        "status": COURSES_VIEW_ENROLLMENTS,
        "enroll": COURSES_ENROLL_LEARNERS,
        "unenroll": COURSES_UNENROLL_LEARNERS,
        "beta": COURSES_MANAGE_COURSE_TEAM,
    }
    ALL_ENDPOINTS = frozenset(ENDPOINT_PERMISSIONS)
    # Endpoints of the instructor v2 API, which return the standard error format.
    V2_ENDPOINTS = ALL_ENDPOINTS - {"status"}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.learner = UserFactory()
        CourseEnrollmentFactory.create(user=self.learner, course_id=self.course_key)

    def _request(self, user, endpoint):
        """Call one endpoint of the tab as the user."""
        self.client.force_authenticate(user=user)
        course_kwargs = {"course_id": str(self.course_key)}
        if endpoint == "list":
            return self.client.get(reverse("instructor_api_v2:course_enrollments", kwargs=course_kwargs))
        if endpoint == "status":
            url = reverse("get_student_enrollment_status", kwargs=course_kwargs)
            return self.client.post(url, {"unique_student_identifier": self.learner.email}, format="json")
        if endpoint == "beta":
            url = reverse("instructor_api_v2:beta_tester_modify", kwargs=course_kwargs)
            return self.client.post(url, {"identifier": [self.learner.email], "action": "add"}, format="json")
        url = reverse("instructor_api_v2:enrollment_modify", kwargs=course_kwargs)
        return self.client.post(url, {"identifier": [self.learner.email], "action": endpoint}, format="json")

    def _assert_access(self, user, allowed):
        """Assert ``200`` on the ``allowed`` endpoints and the standard ``403`` on the rest."""
        for endpoint in self.ALL_ENDPOINTS:
            response = self._request(user, endpoint)
            if endpoint in allowed:
                assert response.status_code == status.HTTP_200_OK, endpoint
            else:
                assert response.status_code == status.HTTP_403_FORBIDDEN, endpoint
                if endpoint in self.V2_ENDPOINTS:
                    assert response.data["error_code"] == "permission_denied", endpoint

    @staticmethod
    def _allow_only(*permissions):
        """Return an ``is_user_allowed`` side effect that grants only the given permissions."""
        identifiers = {permission.identifier for permission in permissions}
        return lambda _user, permission, _scope: permission in identifiers

    def test_authz_course_admin_has_every_endpoint(self):
        """With the flag on, a Course Admin can use the whole tab, beta testers included."""
        user = self.create_user_with_authz_role(COURSE_ADMIN.external_key, self.course_key)

        self._assert_access(user, self.ALL_ENDPOINTS)

    def test_authz_course_staff_cannot_manage_beta_testers(self):
        """With the flag on, a Course Staff manages enrollments, but not beta testers."""
        user = self.create_user_with_authz_role(COURSE_STAFF.external_key, self.course_key)

        self._assert_access(user, self.ALL_ENDPOINTS - {"beta"})

    def test_authz_without_permissions_is_denied(self):
        """With the flag on, a user without any AuthZ role gets ``403`` on every endpoint."""
        self._assert_access(UserFactory(), set())

    @ddt.data(COURSES_VIEW_ENROLLMENTS, COURSES_ENROLL_LEARNERS, COURSES_UNENROLL_LEARNERS, COURSES_MANAGE_COURSE_TEAM)
    def test_authz_permission_alone_grants_only_its_endpoints(self, permission):
        """
        With the flag on, each permission grants exactly its endpoints.

        In particular, ``enroll_learners`` does not allow unenrolling, and the other way around.
        """
        user = UserFactory()
        allowed = {endpoint for endpoint, perm in self.ENDPOINT_PERMISSIONS.items() if perm == permission}

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=self._allow_only(permission)):
            self._assert_access(user, allowed)

    def test_authz_role_without_legacy_equivalent_has_every_endpoint(self):
        """
        With the flag on, AuthZ alone decides: no legacy role check inside the views blocks a
        user who holds the permissions.
        """
        user = self.create_user_with_authz_role(COURSE_ADMIN.external_key, self.course_key)

        with patch(
            "common.djangoapps.student.roles.get_authz_compat_course_access_roles_for_user",
            return_value=set(),
        ):
            self._assert_access(user, self.ALL_ENDPOINTS)

    @ddt.data(StaffFactory, InstructorFactory)
    def test_authz_legacy_role_without_authz_role_is_denied(self, user_factory):
        """With the flag on, legacy staff and instructors without an AuthZ role get ``403`` on every endpoint."""
        # With the flag on, adding a legacy role assigns its AuthZ equivalent instead,
        # so the legacy-only user is created with the flag off.
        self.set_authz_enabled(False)
        user = user_factory(course_key=self.course_key)
        self.set_authz_enabled(True)

        self._assert_access(user, set())

    def test_authz_denied_overrides_legacy_instructor(self):
        """With the flag on, AuthZ denying a legacy instructor means no access."""
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            self._assert_access(instructor, set())

    @ddt.data(
        (InstructorFactory, ALL_ENDPOINTS),
        (StaffFactory, ALL_ENDPOINTS - {"beta"}),
    )
    @ddt.unpack
    def test_legacy_role_keeps_its_access(self, user_factory, allowed):
        """With the flag off, legacy instructors and staff keep their access, without querying AuthZ."""
        self.set_authz_enabled(False)
        user = user_factory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            self._assert_access(user, allowed)

        is_user_allowed.assert_not_called()

    def test_legacy_staff_with_forum_admin_cannot_manage_beta_testers(self):
        """
        With the flag off, beta testers keep requiring instructor access.

        Legacy staff with the forum Administrator role reaches the Course Team tab, but not this endpoint.
        """
        self.set_authz_enabled(False)
        seed_permissions_roles(self.course_key)
        staff = StaffFactory(course_key=self.course_key)
        update_forum_role(self.course_key, staff, FORUM_ROLE_ADMINISTRATOR, "allow")

        self._assert_access(staff, self.ALL_ENDPOINTS - {"beta"})

    def test_legacy_learner_is_denied(self):
        """With the flag off, an enrolled learner without a staff role gets ``403`` on every endpoint."""
        self.set_authz_enabled(False)

        self._assert_access(self.learner, set())


# Legacy roles that openedx-authz maps without dashboard permissions (see ``authz/compat.py``),
# each with its AuthZ role.
LEGACY_COMPAT_ROLES = (
    (COURSE_LIMITED_STAFF.external_key, CourseLimitedStaffRole),
    (COURSE_DATA_RESEARCHER.external_key, CourseDataResearcherRole),
    (COURSE_BETA_TESTER.external_key, CourseBetaTesterRole),
)


class CourseTeamAuthzTestMixin(InstructorAuthzTestMixin):
    """
    Setup, helpers and checks shared by the Course Team endpoint tests.

    Each test class defines ``_send_default_request``, a request a course
    instructor is allowed to make on its endpoint, and ``_send_compat_requests``,
    the requests compared for the legacy compatibility roles.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def _send_default_request(self, user):
        """Send a request a course instructor is allowed to make on the endpoint."""
        raise NotImplementedError

    def _send_compat_requests(self, user):
        """Send the endpoint's requests as ``user`` and return their outcome, keyed by request."""
        raise NotImplementedError

    def _create_user(self, authz_role=None):
        """Create a user with the AuthZ role in the course, or without any role."""
        if authz_role is None:
            return UserFactory()
        return self.create_user_with_authz_role(authz_role, self.course_key)

    def _create_legacy_user(self, legacy_role):
        """
        Create a user with a legacy course role: ``instructor`` or ``staff``.

        Call it with the flag off, otherwise the factories assign the
        equivalent AuthZ role instead of the legacy one.
        """
        if legacy_role == "instructor":
            return InstructorFactory(course_key=self.course_key)
        return StaffFactory(course_key=self.course_key)

    def _add_forum_role(self, user, rolename):
        """Give the user a forum role in the course."""
        seed_permissions_roles(self.course_key)
        Role.objects.get(course_id=self.course_key, name=rolename).users.add(user)

    def _has_course_role(self, role_class, user):
        """Check a course role on a fresh copy of the user, since roles are cached on the user object."""
        return role_class(self.course_key).has_user(get_user_model().objects.get(pk=user.pk))

    def _has_forum_role(self, user, rolename):
        """Check whether the user holds the forum role in the course."""
        return Role.objects.filter(course_id=self.course_key, name=rolename, users=user).exists()

    def _target_has_role(self, user, rolename):
        """Check whether the user holds the course role (``instructor`` or ``staff``) or the forum role."""
        course_roles = {"instructor": CourseInstructorRole, "staff": CourseStaffRole}
        if rolename in course_roles:
            return self._has_course_role(course_roles[rolename], user)
        return self._has_forum_role(user, rolename)

    def test_authz_denied_overrides_legacy_instructor(self):
        """With the flag on, AuthZ denying a legacy instructor means no access."""
        self.set_authz_enabled(False)
        instructor = self._create_legacy_user("instructor")
        self.set_authz_enabled(True)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            response = self._send_default_request(instructor)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_legacy_does_not_query_authz(self):
        """With the flag off, AuthZ is not queried."""
        self.set_authz_enabled(False)
        instructor = self._create_legacy_user("instructor")

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._send_default_request(instructor)

        assert response.status_code == status.HTTP_200_OK
        is_user_allowed.assert_not_called()

    def test_authz_legacy_compat_role_keeps_legacy_access(self):
        """
        With the flag on, a legacy role that openedx-authz maps without dashboard
        permissions gets the same results as the legacy role with the flag off.

        Each user is also a forum Administrator: without it, no legacy role in
        ``LEGACY_COMPAT_ROLES`` has access to the course team.
        """
        for authz_role, legacy_role in LEGACY_COMPAT_ROLES:
            with self.subTest(role=authz_role):
                self.set_authz_enabled(True)
                authz_user = self.create_user_with_authz_role(authz_role, self.course_key)
                self._add_forum_role(authz_user, FORUM_ROLE_ADMINISTRATOR)

                authz_results = self._send_compat_requests(authz_user)

                self.set_authz_enabled(False)
                legacy_user = UserFactory()
                legacy_role(self.course_key).add_users(legacy_user)
                self._add_forum_role(legacy_user, FORUM_ROLE_ADMINISTRATOR)

                legacy_results = self._send_compat_requests(legacy_user)

                assert authz_results == legacy_results


@ddt.ddt
class CourseTeamRolesViewAuthzTest(CourseTeamAuthzTestMixin, SharedModuleStoreTestCase):
    """
    ``CourseTeamRolesView`` (``GET /team/roles``) follows the AuthZ flag.

    With the flag on, listing the roles requires ``courses.view_course_team``,
    and ``editable=true`` lists every role to users with ``courses.manage_course_team``.
    With it off, the legacy ``has_course_team_access`` check is used.
    """

    def setUp(self):
        super().setUp()
        self.url = reverse("instructor_api_v2:course_team_roles", kwargs={"course_id": str(self.course_key)})

    def _get(self, user):
        self.client.force_authenticate(user=user)
        return self.client.get(self.url)

    def _send_default_request(self, user):
        return self._get(user)

    def _send_compat_requests(self, user):
        self.client.force_authenticate(user=user)
        editable = self.client.get(self.url, {"editable": "true"})
        return {
            "list": self.client.get(self.url).status_code,
            "editable": (editable.status_code, editable.data.get("results")),
        }

    @ddt.data(
        (COURSE_ADMIN.external_key, status.HTTP_200_OK),
        (COURSE_STAFF.external_key, status.HTTP_200_OK),
        (None, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_authz_list_roles(self, authz_role, expected_status):
        """With the flag on, listing the roles requires ``courses.view_course_team``."""
        user = self._create_user(authz_role)

        response = self._get(user)

        assert response.status_code == expected_status

    @ddt.data(
        (allowed_only(COURSES_VIEW_COURSE_TEAM.identifier), status.HTTP_200_OK),
        # The legacy compatibility permissions would send the check to the legacy rule instead.
        (
            allowed_all_except(COURSES_VIEW_COURSE_TEAM.identifier, *LEGACY_ROLE_COMPAT_PERMISSIONS),
            status.HTTP_403_FORBIDDEN,
        ),
    )
    @ddt.unpack
    def test_authz_get_requires_view_course_team(self, is_user_allowed, expected_status):
        """With the flag on, GET requires ``courses.view_course_team`` and no other permission grants it."""
        user = self._create_user()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=is_user_allowed):
            response = self._get(user)

        assert response.status_code == expected_status

    def test_authz_manage_course_team_alone_can_assign_every_role(self):
        """
        With the flag on, ``courses.manage_course_team`` lists every role as
        assignable, not only the forum roles, without any legacy role.
        """
        user = self._create_user()
        self.client.force_authenticate(user=user)

        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=allowed_only(COURSES_VIEW_COURSE_TEAM.identifier, COURSES_MANAGE_COURSE_TEAM.identifier),
        ):
            all_roles = self.client.get(self.url).data["results"]
            editable_roles = self.client.get(self.url, {"editable": "true"}).data["results"]

        assert {"role": "instructor", "display_name": "Admin"} in editable_roles
        assert editable_roles == all_roles

    @ddt.data(
        ("instructor", status.HTTP_200_OK),
        ("staff", status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_legacy_list_roles(self, legacy_role, expected_status):
        """With the flag off, legacy instructors can list the roles, plain staff cannot."""
        self.set_authz_enabled(False)
        user = self._create_legacy_user(legacy_role)

        response = self._get(user)

        assert response.status_code == expected_status


@ddt.ddt
class CourseTeamViewAuthzTest(CourseTeamAuthzTestMixin, SharedModuleStoreTestCase):
    """
    ``CourseTeamView`` (``GET`` and ``POST /team``) follows the AuthZ flag.

    With the flag on, listing the members requires ``courses.view_course_team``
    and granting or revoking any role requires ``courses.manage_course_team``.
    With the flag off, both methods use the legacy ``has_course_team_access``
    check, and changing a non-forum role also requires instructor access.
    """

    def setUp(self):
        super().setUp()
        self.url = reverse("instructor_api_v2:course_team", kwargs={"course_id": str(self.course_key)})
        self.target = UserFactory()

    def _get(self, user):
        self.client.force_authenticate(user=user)
        return self.client.get(self.url)

    def _grant(self, user, role, identifier=None):
        """Grant the role to the target user, or to ``identifier`` if given."""
        self.client.force_authenticate(user=user)
        data = {"identifiers": [identifier or self.target.username], "role": role, "action": "allow"}
        return self.client.post(self.url, data, format="json")

    def _send_default_request(self, user):
        return self._get(user)

    def _send_compat_requests(self, user):
        return {
            "list": self._get(user).status_code,
            "grant_staff": self._grant(user, "staff", identifier=UserFactory().username).status_code,
            "grant_forum_role": self._grant(user, FORUM_ROLE_MODERATOR, identifier=UserFactory().username).status_code,
        }

    @ddt.data(
        (COURSE_ADMIN.external_key, status.HTTP_200_OK),
        (COURSE_STAFF.external_key, status.HTTP_200_OK),
        (None, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_authz_list_members(self, authz_role, expected_status):
        """With the flag on, listing the members requires ``courses.view_course_team``."""
        user = self._create_user(authz_role)

        response = self._get(user)

        assert response.status_code == expected_status

    @ddt.data(
        (allowed_only(COURSES_VIEW_COURSE_TEAM.identifier), status.HTTP_200_OK),
        # The legacy compatibility permissions would send the check to the legacy rule instead.
        (
            allowed_all_except(COURSES_VIEW_COURSE_TEAM.identifier, *LEGACY_ROLE_COMPAT_PERMISSIONS),
            status.HTTP_403_FORBIDDEN,
        ),
    )
    @ddt.unpack
    def test_authz_get_requires_view_course_team(self, is_user_allowed, expected_status):
        """With the flag on, GET requires ``courses.view_course_team`` and no other permission grants it."""
        user = self._create_user()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=is_user_allowed):
            response = self._get(user)

        assert response.status_code == expected_status

    @ddt.data(
        (COURSE_ADMIN.external_key, status.HTTP_200_OK),
        (COURSE_STAFF.external_key, status.HTTP_403_FORBIDDEN),
        (None, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_authz_grant_role(self, authz_role, expected_status):
        """With the flag on, granting a role requires ``courses.manage_course_team``."""
        user = self._create_user(authz_role)

        response = self._grant(user, "staff")

        assert response.status_code == expected_status
        assert self._has_course_role(CourseStaffRole, self.target) == (expected_status == status.HTTP_200_OK)

    def test_authz_course_staff_cannot_grant_itself_instructor_role(self):
        """
        Privilege escalation: a Course Staff, which can only view the course
        team, cannot make itself a course instructor.
        """
        staff = self._create_user(COURSE_STAFF.external_key)

        response = self._grant(staff, "instructor", identifier=staff.username)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not self._has_course_role(CourseInstructorRole, staff)

    @ddt.data("instructor", "staff", FORUM_ROLE_MODERATOR)
    def test_authz_manage_course_team_alone_grants_any_role(self, role):
        """
        With the flag on, ``courses.manage_course_team`` grants course and forum
        roles to a user without any legacy role, as a role defined through the
        openedx-authz schema would have.
        """
        seed_permissions_roles(self.course_key)
        user = self._create_user()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=allowed_only(COURSES_MANAGE_COURSE_TEAM.identifier)):
            response = self._grant(user, role)

        assert response.status_code == status.HTTP_200_OK
        assert self._target_has_role(self.target, role)

    @ddt.data(
        ("instructor", status.HTTP_200_OK),
        ("staff", status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_legacy_list_members(self, legacy_role, expected_status):
        """With the flag off, legacy instructors can list the members, plain staff cannot."""
        self.set_authz_enabled(False)
        user = self._create_legacy_user(legacy_role)

        response = self._get(user)

        assert response.status_code == expected_status

    def test_legacy_instructor_can_grant_role(self):
        """With the flag off, a legacy instructor can grant a role."""
        self.set_authz_enabled(False)
        instructor = self._create_legacy_user("instructor")

        response = self._grant(instructor, "staff")

        assert response.status_code == status.HTTP_200_OK
        assert self._has_course_role(CourseStaffRole, self.target)


@ddt.ddt
class CourseTeamMemberViewAuthzTest(CourseTeamAuthzTestMixin, SharedModuleStoreTestCase):
    """
    ``CourseTeamMemberView`` (``DELETE /team/<email_or_username>``) follows the AuthZ flag.

    With the flag on, revoking any role requires ``courses.manage_course_team``.
    With the flag off, the legacy ``has_course_team_access`` check is used, and
    revoking a non-forum role also requires instructor access.
    """

    def _revoke(self, user, target, roles):
        """Revoke the roles from the target user, acting as ``user``."""
        self.client.force_authenticate(user=user)
        url = reverse(
            "instructor_api_v2:course_team_member",
            kwargs={"course_id": str(self.course_key), "email_or_username": target.username},
        )
        return self.client.delete(url, {"roles": roles}, format="json")

    def _send_default_request(self, user):
        return self._revoke(user, StaffFactory(course_key=self.course_key), ["staff"])

    def _send_compat_requests(self, user):
        forum_target = UserFactory()
        self._add_forum_role(forum_target, FORUM_ROLE_MODERATOR)
        return {
            "revoke_staff": self._revoke(user, StaffFactory(course_key=self.course_key), ["staff"]).status_code,
            "revoke_forum_role": self._revoke(user, forum_target, [FORUM_ROLE_MODERATOR]).status_code,
        }

    @ddt.data(
        (COURSE_ADMIN.external_key, status.HTTP_200_OK),
        (COURSE_STAFF.external_key, status.HTTP_403_FORBIDDEN),
        (None, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_authz_revoke_role(self, authz_role, expected_status):
        """With the flag on, revoking a role requires ``courses.manage_course_team``."""
        target = StaffFactory(course_key=self.course_key)
        user = self._create_user(authz_role)

        response = self._revoke(user, target, ["staff"])

        assert response.status_code == expected_status
        assert self._has_course_role(CourseStaffRole, target) == (expected_status != status.HTTP_200_OK)

    def test_authz_course_staff_cannot_revoke_course_admin(self):
        """Privilege escalation: a Course Staff cannot remove a course instructor."""
        admin = self._create_user(COURSE_ADMIN.external_key)
        staff = self._create_user(COURSE_STAFF.external_key)

        response = self._revoke(staff, admin, ["instructor"])

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert self._has_course_role(CourseInstructorRole, admin)

    @ddt.data(
        ("instructor", InstructorFactory),
        ("staff", StaffFactory),
        (FORUM_ROLE_MODERATOR, None),
    )
    @ddt.unpack
    def test_authz_manage_course_team_alone_revokes_any_role(self, role, target_factory):
        """
        With the flag on, ``courses.manage_course_team`` revokes course and forum
        roles for a user without any legacy role, as a role defined through the
        openedx-authz schema would have.
        """
        if target_factory:
            target = target_factory(course_key=self.course_key)
        else:
            target = self._create_user()
            self._add_forum_role(target, role)
        user = self._create_user()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=allowed_only(COURSES_MANAGE_COURSE_TEAM.identifier)):
            response = self._revoke(user, target, [role])

        assert response.status_code == status.HTTP_200_OK
        assert not self._target_has_role(target, role)

    @ddt.data(
        ("instructor", status.HTTP_200_OK),
        ("staff", status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_legacy_revoke_staff_role(self, legacy_role, expected_status):
        """With the flag off, legacy instructors can revoke the staff role, plain staff cannot."""
        self.set_authz_enabled(False)
        target = StaffFactory(course_key=self.course_key)
        user = self._create_legacy_user(legacy_role)

        response = self._revoke(user, target, ["staff"])

        assert response.status_code == expected_status
        assert self._has_course_role(CourseStaffRole, target) == (expected_status != status.HTTP_200_OK)


@ddt.ddt
class DateExtensionsAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    AuthZ enforcement of the Date Extensions tab endpoints: ``GradedSubsectionsView``
    ``UnitExtensionsView`` (``courses.view_learner_extensions``), ``ChangeDueDateView``
    and the legacy ``ResetDueDate`` (``courses.manage_learner_extensions``), and
    ``LearnerView``, the learner search of the tab (``courses.view_learner_course_status``).
    """

    # (url_name, "get" or "post")
    VIEW_ENDPOINTS = (("graded_subsections", "get"), ("unit_extensions", "get"))
    MANAGE_ENDPOINTS = (("change_due_date", "post"), ("reset_due_date", "post"))
    SEARCH_ENDPOINTS = (("learner_detail", "get"),)
    ALL_ENDPOINTS = (*VIEW_ENDPOINTS, *MANAGE_ENDPOINTS, *SEARCH_ENDPOINTS)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id
        cls.chapter = BlockFactory.create(parent=cls.course, category="chapter")
        cls.sequential = BlockFactory.create(
            parent=cls.chapter,
            category="sequential",
            due=datetime(2030, 1, 1, tzinfo=UTC),
            metadata={"graded": True, "format": "Homework"},
        )
        # ChangeDueDateView extends a date through edx-when, which needs the course's
        # dates extracted into its own store before it recognizes this due date exists.
        extract_dates(None, cls.course_key)

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.learner = UserFactory()
        CourseEnrollmentFactory.create(user=self.learner, course_id=self.course_key)

    def _request(self, user, url_name, method):
        """Call the given endpoint as ``user``, GET or POST depending on ``method``."""
        self.client.force_authenticate(user=user)
        if url_name == "reset_due_date":
            # Legacy (v1) endpoint, used by the Date Extensions tab to rescind an extension.
            return self.client.post(
                reverse(url_name, kwargs={"course_id": str(self.course_key)}),
                {"student": self.learner.username, "url": str(self.sequential.location)},
            )
        kwargs = {"course_id": str(self.course_key)}
        if url_name == "learner_detail":
            kwargs["email_or_username"] = self.learner.username
        url = reverse(f"instructor_api_v2:{url_name}", kwargs=kwargs)
        if method == "get":
            return self.client.get(url)
        return self.client.post(
            url,
            {
                "block_id": str(self.sequential.location),
                "due_datetime": "01/01/2030 00:00",
                "email_or_username": self.learner.username,
            },
            format="json",
        )

    @ddt.data(*ALL_ENDPOINTS)
    @ddt.unpack
    def test_authz_course_admin_has_access(self, url_name, method):
        """A Course Admin can view and manage date extensions."""
        user = self.create_user_with_authz_role(COURSE_ADMIN.external_key, self.course_key)

        response = self._request(user, url_name, method)

        assert response.status_code == status.HTTP_200_OK

    @ddt.data(*ALL_ENDPOINTS)
    @ddt.unpack
    def test_authz_course_staff_has_access(self, url_name, method):
        """A Course Staff can view and manage date extensions."""
        user = self.create_user_with_authz_role(COURSE_STAFF.external_key, self.course_key)

        response = self._request(user, url_name, method)

        assert response.status_code == status.HTTP_200_OK

    @ddt.data(*ALL_ENDPOINTS)
    @ddt.unpack
    def test_authz_user_without_permission_is_denied(self, url_name, method):
        """A user with no AuthZ role in the course is denied."""
        user = UserFactory()

        response = self._request(user, url_name, method)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(*ALL_ENDPOINTS)
    @ddt.unpack
    def test_authz_denied_overrides_legacy_roles(self, url_name, method):
        """With the flag on, AuthZ denying a legacy instructor means no access."""
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            response = self._request(instructor, url_name, method)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(*ALL_ENDPOINTS)
    @ddt.unpack
    def test_legacy_instructor_keeps_access(self, url_name, method):
        """With the flag off, a legacy instructor keeps the access it always had."""
        self.set_authz_enabled(False)
        instructor = InstructorFactory(course_key=self.course_key)

        response = self._request(instructor, url_name, method)

        assert response.status_code == status.HTTP_200_OK

    @ddt.data(*ALL_ENDPOINTS)
    @ddt.unpack
    def test_legacy_student_is_denied(self, url_name, method):
        """With the flag off, an enrolled learner with no staff role is denied."""
        self.set_authz_enabled(False)

        response = self._request(self.learner, url_name, method)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(True, False)
    def test_denial_uses_the_standard_error_format(self, authz_enabled):
        """
        With the flag on or off, every endpoint of the tab denies access with the
        ``permission_denied`` error code.

        Args:
            authz_enabled (bool): Whether the AuthZ flag is enabled for the course.
        """
        self.set_authz_enabled(authz_enabled)

        for url_name, method in self.ALL_ENDPOINTS:
            response = self._request(self.learner, url_name, method)

            assert response.status_code == status.HTTP_403_FORBIDDEN, url_name
            assert response.data["error_code"] == "permission_denied", url_name

    @ddt.data(COURSE_AUDITOR.external_key, COURSE_EDITOR.external_key)
    def test_authz_roles_without_legacy_equivalent_are_denied(self, role):
        """
        With the flag on, the AuthZ roles that have no legacy equivalent hold no date
        extensions permission, so they are denied on every endpoint.
        """
        user = self.create_user_with_authz_role(role, self.course_key)

        for url_name, method in self.ALL_ENDPOINTS:
            response = self._request(user, url_name, method)

            assert response.status_code == status.HTTP_403_FORBIDDEN, url_name

    @ddt.data(
        # (AuthZ role, status of the view endpoints, status of the manage endpoint)
        (COURSE_LIMITED_STAFF.external_key, status.HTTP_200_OK, status.HTTP_200_OK),
        (COURSE_DATA_RESEARCHER.external_key, status.HTTP_200_OK, status.HTTP_403_FORBIDDEN),
        (COURSE_BETA_TESTER.external_key, status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_authz_legacy_roles_keep_their_legacy_access(self, authz_role, view_status, manage_status):
        """
        With the flag on, the AuthZ roles that stand for a legacy role are evaluated with
        its legacy rule, so they keep exactly the access it had.
        """
        user = self.create_user_with_authz_role(authz_role, self.course_key)

        self._assert_statuses(user, view_status, manage_status)

    @ddt.data(
        (CourseStaffRole, status.HTTP_200_OK, status.HTTP_200_OK),
        (CourseLimitedStaffRole, status.HTTP_200_OK, status.HTTP_200_OK),
        (CourseDataResearcherRole, status.HTTP_200_OK, status.HTTP_403_FORBIDDEN),
        (CourseBetaTesterRole, status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_legacy_roles_keep_their_access(self, role_class, view_status, manage_status):
        """With the flag off, each legacy role keeps the access it had before AuthZ."""
        self.set_authz_enabled(False)
        user = UserFactory()
        role_class(self.course_key).add_users(user)

        self._assert_statuses(user, view_status, manage_status)

    def _assert_statuses(self, user, view_status, manage_status, search_status=None):
        """
        Assert the status ``user`` gets on the view endpoints and on the manage endpoints.

        Args:
            user (User): The user calling the endpoints.
            view_status (int): The expected status of the view endpoints and, unless
                ``search_status`` is given, of the learner search.
            manage_status (int): The expected status of the manage endpoints.
            search_status (int): Optional. The expected status of the learner search,
                when it differs from ``view_status``.
        """
        for url_name, method in self.SEARCH_ENDPOINTS:
            expected_status = view_status if search_status is None else search_status
            assert self._request(user, url_name, method).status_code == expected_status, url_name
        for url_name, method in self.VIEW_ENDPOINTS:
            assert self._request(user, url_name, method).status_code == view_status, url_name
        for url_name, method in self.MANAGE_ENDPOINTS:
            assert self._request(user, url_name, method).status_code == manage_status, url_name

    def test_authz_role_without_legacy_equivalent_can_view_and_manage(self):
        """
        With the flag on, AuthZ alone decides: a user holding the date extensions permissions
        without any legacy role, nor its compatibility projection, has access to every endpoint.
        """
        user = self.create_user_with_authz_role(COURSE_STAFF.external_key, self.course_key)

        with patch(
            "common.djangoapps.student.roles.get_authz_compat_course_access_roles_for_user",
            return_value=set(),
        ):
            self._assert_statuses(user, status.HTTP_200_OK, status.HTTP_200_OK)

    @ddt.data(
        # (permission the user holds, status of the view, manage and search endpoints)
        (COURSES_VIEW_LEARNER_EXTENSIONS, status.HTTP_200_OK, status.HTTP_403_FORBIDDEN, status.HTTP_403_FORBIDDEN),
        (COURSES_MANAGE_LEARNER_EXTENSIONS, status.HTTP_403_FORBIDDEN, status.HTTP_200_OK, status.HTTP_403_FORBIDDEN),
        (
            COURSES_VIEW_LEARNER_COURSE_STATUS,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_200_OK,
        ),
    )
    @ddt.unpack
    def test_authz_permission_alone_grants_its_endpoints(
        self, permission, view_status, manage_status, search_status
    ):
        """
        With the flag on, a user with no legacy role at all that is allowed only one of the
        permissions gets exactly the endpoints that permission covers. The dependencies
        between permissions are resolved by openedx-authz, so they don't apply to this mock.

        Args:
            permission (PermissionData): The only permission the user is allowed.
            view_status (int): The expected status of the view endpoints.
            manage_status (int): The expected status of the manage endpoints.
            search_status (int): The expected status of the learner search.
        """
        user = UserFactory()

        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=lambda _user, perm, _scope: perm == permission.identifier,
        ):
            self._assert_statuses(user, view_status, manage_status, search_status)

    def test_legacy_does_not_query_authz(self):
        """With the flag off, AuthZ is not queried."""
        self.set_authz_enabled(False)
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._request(instructor, "graded_subsections", "get")

        assert response.status_code == status.HTTP_200_OK
        is_user_allowed.assert_not_called()


@ddt.ddt
class ListInstructorTasksAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    ``ListInstructorTasks`` (the pending tasks list of the MFE) requires ``courses.view_course_info``
    with the AuthZ flag on, and ``instructor.show_tasks`` with it off.

    The legacy GET path (``InstructorTasks``) is not migrated and keeps requiring ``instructor.show_tasks``.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.learner = UserFactory()
        CourseEnrollmentFactory.create(user=self.learner, course_id=self.course_key)

    def _request(self, user):
        """Call ``ListInstructorTasks`` as ``user``."""
        self.client.force_authenticate(user=user)
        url = reverse("list_instructor_tasks", kwargs={"course_id": str(self.course_key)})
        return self.client.post(url, {}, format="json")

    def _request_legacy_get(self, user):
        """Call the legacy GET path (``InstructorTasks``), which shares the listing with ``ListInstructorTasks``."""
        self.client.force_authenticate(user=user)
        return self.client.get(
            reverse("instructor_api_v1:list_instructor_tasks", kwargs={"course_id": str(self.course_key)})
        )

    def _create_legacy_only_user(self, user_factory):
        """
        Create a user with a legacy role and no AuthZ role.

        With the flag on, adding a legacy role assigns its AuthZ equivalent instead,
        so the user is created with the flag off.
        """
        self.set_authz_enabled(False)
        user = user_factory(course_key=self.course_key)
        self.set_authz_enabled(True)
        return user

    @ddt.data(COURSE_ADMIN.external_key, COURSE_STAFF.external_key)
    def test_authz_role_with_view_course_info_has_access(self, role):
        """With the flag on, Course Admin and Course Staff can list the tasks."""
        user = self.create_user_with_authz_role(role, self.course_key)

        response = self._request(user)

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"tasks": []}

    @ddt.data(True, False)
    def test_user_without_permission_gets_standard_403(self, authz_enabled):
        """With the flag on or off, a learner is denied with the ``permission_denied`` error code."""
        self.set_authz_enabled(authz_enabled)

        response = self._request(self.learner)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["error_code"] == "permission_denied"

    def test_authz_view_course_info_alone_grants_access(self):
        """
        With the flag on, ``courses.view_course_info`` is enough: the legacy
        ``instructor.show_tasks`` check of the shared listing is not applied on top of AuthZ.
        """
        user = UserFactory()

        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=allowed_only(COURSES_VIEW_COURSE_INFO.identifier),
        ):
            response = self._request(user)

        assert response.status_code == status.HTTP_200_OK

    def test_authz_other_permissions_are_denied(self):
        """With the flag on, every permission but ``courses.view_course_info`` is not enough."""
        user = UserFactory()

        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=allowed_all_except(
                COURSES_VIEW_COURSE_INFO.identifier, *LEGACY_ROLE_COMPAT_PERMISSIONS
            ),
        ):
            response = self._request(user)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(COURSE_AUDITOR.external_key, COURSE_EDITOR.external_key)
    def test_authz_roles_without_view_course_info_are_denied(self, role):
        """With the flag on, the AuthZ roles that do not hold ``courses.view_course_info`` are denied."""
        user = self.create_user_with_authz_role(role, self.course_key)

        response = self._request(user)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_authz_denied_overrides_legacy_instructor(self):
        """With the flag on, AuthZ denying a legacy instructor means no access."""
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            response = self._request(instructor)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(StaffFactory, InstructorFactory)
    def test_authz_legacy_role_without_authz_role_is_denied(self, user_factory):
        """With the flag on, legacy staff and instructors without an AuthZ role are denied."""
        user = self._create_legacy_only_user(user_factory)

        response = self._request(user)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @ddt.data(
        (COURSE_LIMITED_STAFF.external_key, status.HTTP_200_OK),
        (COURSE_DATA_RESEARCHER.external_key, status.HTTP_200_OK),
        (COURSE_BETA_TESTER.external_key, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_authz_legacy_roles_keep_their_legacy_access(self, authz_role, expected_status):
        """
        With the flag on, the AuthZ roles that stand for a legacy role are evaluated with
        ``instructor.show_tasks``, so they keep exactly the access the legacy role had.
        """
        user = self.create_user_with_authz_role(authz_role, self.course_key)

        response = self._request(user)

        assert response.status_code == expected_status

    @ddt.data(
        (CourseInstructorRole, status.HTTP_200_OK),
        (CourseStaffRole, status.HTTP_200_OK),
        (CourseLimitedStaffRole, status.HTTP_200_OK),
        (CourseDataResearcherRole, status.HTTP_200_OK),
        (CourseBetaTesterRole, status.HTTP_403_FORBIDDEN),
    )
    @ddt.unpack
    def test_legacy_roles_keep_their_access(self, role_class, expected_status):
        """With the flag off, each legacy role keeps its ``instructor.show_tasks`` access, without querying AuthZ."""
        self.set_authz_enabled(False)
        user = UserFactory()
        role_class(self.course_key).add_users(user)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._request(user)

        assert response.status_code == expected_status
        is_user_allowed.assert_not_called()

    def test_legacy_get_path_keeps_requiring_show_tasks(self):
        """
        With the flag on, the legacy GET path is not migrated: ``courses.view_course_info``
        alone is not enough, and legacy staff without an AuthZ role keeps its access.
        """
        user = UserFactory()
        with patch(
            f"{API}.authz_api.is_user_allowed",
            side_effect=allowed_only(COURSES_VIEW_COURSE_INFO.identifier),
        ):
            assert self._request_legacy_get(user).status_code == status.HTTP_403_FORBIDDEN

        staff = self._create_legacy_only_user(StaffFactory)
        assert self._request_legacy_get(staff).status_code == status.HTTP_200_OK


# Grading tab requests: the AuthZ permission each one requires and the status it returns on success.
GRADING_ACTIONS = {
    "view_learner": (COURSES_VIEW_LEARNER_COURSE_STATUS.identifier, status.HTTP_200_OK),
    "view_problem": (COURSES_MANAGE_LEARNER_GRADING.identifier, status.HTTP_200_OK),
    "view_grading_config": (COURSES_VIEW_GRADING_SETTINGS.identifier, status.HTTP_200_OK),
    "reset_attempts": (COURSES_MANAGE_LEARNER_GRADING.identifier, status.HTTP_200_OK),
    "delete_state": (COURSES_MANAGE_LEARNER_GRADING.identifier, status.HTTP_200_OK),
    "rescore": (COURSES_MANAGE_LEARNER_GRADING.identifier, status.HTTP_202_ACCEPTED),
    "override_score": (COURSES_MANAGE_LEARNER_GRADING.identifier, status.HTTP_202_ACCEPTED),
    "reset_attempts_all_learners": (COURSES_MANAGE_BULK_LEARNER_GRADING.identifier, status.HTTP_202_ACCEPTED),
    "rescore_all_learners": (COURSES_MANAGE_BULK_LEARNER_GRADING.identifier, status.HTTP_202_ACCEPTED),
}

# All Learners actions: Course Admin only with the flag on, instructor access with it off.
ALL_LEARNERS_GRADING_ACTIONS = ("reset_attempts_all_learners", "rescore_all_learners")

# The reads and the Single Learner actions: Course Staff can use them with the flag on, and legacy
# course staff with it off.
STAFF_GRADING_ACTIONS = tuple(
    action for action in GRADING_ACTIONS if action not in ALL_LEARNERS_GRADING_ACTIONS
)


@ddt.ddt
class GradingTabAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    The Grading tab endpoints follow the AuthZ flag.

    With the flag on, ``LearnerView`` requires ``courses.view_learner_course_status``,
    ``GradingConfigView`` requires ``courses.view_grading_settings``,
    ``ProblemView`` and the Single Learner actions require
    ``courses.manage_learner_grading``, and the All Learners actions require
    ``courses.manage_bulk_learner_grading``. With the flag off, each view uses
    its legacy bridgekeeper permission, and the All Learners actions also
    require instructor access.

    The functional behavior of each endpoint, with a legacy instructor, is
    covered in ``tests/views/test_api_v2.py``.
    """

    PROBLEM_XML = dedent("""\
        <problem>
          <optionresponse>
            <optioninput options="('Option 1','Option 2')" correct="Option 1" />
          </optionresponse>
        </problem>
    """)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create()
        cls.course_key = cls.course.id
        chapter = BlockFactory.create(parent=cls.course, category="chapter")
        sequential = BlockFactory.create(parent=chapter, category="sequential")
        cls.problem = BlockFactory.create(parent=sequential, category="problem", data=cls.PROBLEM_XML)

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        # The asynchronous actions only queue their task, and deleting state skips the grade signal.
        for target in (
            "lms.djangoapps.instructor_task.tasks.reset_problem_attempts.apply_async",
            "lms.djangoapps.instructor_task.tasks.rescore_problem.apply_async",
            "lms.djangoapps.instructor_task.tasks.override_problem_score.apply_async",
            "lms.djangoapps.grades.signals.handlers.PROBLEM_WEIGHTED_SCORE_CHANGED.send",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.learner = UserFactory()
        CourseEnrollment.enroll(self.learner, self.course_key)
        self._reset_learner_state()

    def _reset_learner_state(self):
        """Give the learner problem state and drop the queued tasks, so an action can be sent again."""
        InstructorTask.objects.filter(course_id=self.course_key).delete()
        StudentModule.objects.update_or_create(
            student=self.learner,
            course_id=self.course_key,
            module_state_key=self.problem.location,
            defaults={"state": json.dumps({"attempts": 1})},
        )

    def _request(self, action, user):
        """Send the request of a Grading tab action as ``user``."""
        self.client.force_authenticate(user=user)
        course_id = str(self.course_key)
        problem = str(self.problem.location)
        single_learner = f"?learner={self.learner.username}"

        def grading_url(name):
            return reverse(f"instructor_api_v2:{name}", kwargs={"course_id": course_id, "problem": problem})

        requests = {
            "view_learner": lambda: self.client.get(reverse(
                "instructor_api_v2:learner_detail",
                kwargs={"course_id": course_id, "email_or_username": self.learner.username},
            )),
            "view_problem": lambda: self.client.get(reverse(
                "instructor_api_v2:problem_detail", kwargs={"course_id": course_id, "location": problem},
            )),
            "view_grading_config": lambda: self.client.get(reverse(
                "instructor_api_v2:grading_config", kwargs={"course_id": course_id},
            )),
            "reset_attempts": lambda: self.client.post(grading_url("reset_attempts") + single_learner),
            "delete_state": lambda: self.client.delete(grading_url("delete_state") + single_learner),
            "rescore": lambda: self.client.post(grading_url("rescore") + single_learner),
            "override_score": lambda: self.client.put(
                grading_url("score_override") + single_learner, {"score": 0.5}, format="json",
            ),
            "reset_attempts_all_learners": lambda: self.client.post(grading_url("reset_attempts")),
            "rescore_all_learners": lambda: self.client.post(grading_url("rescore")),
        }
        return requests[action]()

    def _has_queued_task(self):
        """Check whether any instructor task was submitted for the course."""
        return InstructorTask.objects.filter(course_id=self.course_key).exists()

    @ddt.data(
        *product((COURSE_ADMIN.external_key,), GRADING_ACTIONS),
        *product((COURSE_STAFF.external_key,), STAFF_GRADING_ACTIONS),
    )
    @ddt.unpack
    def test_authz_course_role_allowed(self, authz_role, action):
        """
        With the flag on, Course Admin can use every Grading tab action, and
        Course Staff the reads and the Single Learner actions.
        """
        user = self.create_user_with_authz_role(authz_role, self.course_key)

        response = self._request(action, user)

        assert response.status_code == GRADING_ACTIONS[action][1]

    @ddt.data(*ALL_LEARNERS_GRADING_ACTIONS)
    def test_authz_course_staff_cannot_run_all_learners_action(self, action):
        """
        With the flag on, Course Staff cannot run an All Learners action: it holds
        ``courses.manage_learner_grading`` but not ``courses.manage_bulk_learner_grading``.
        """
        user = self.create_user_with_authz_role(COURSE_STAFF.external_key, self.course_key)

        response = self._request(action, user)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["error_code"] == "permission_denied"
        assert not self._has_queued_task()

    @ddt.data(*GRADING_ACTIONS)
    def test_authz_without_permission_denied(self, action):
        """With the flag on, a user without AuthZ permissions is denied every Grading tab action."""
        user = UserFactory()

        response = self._request(action, user)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not self._has_queued_task()

    @ddt.data(*GRADING_ACTIONS)
    def test_authz_requires_permission(self, action):
        """
        With the flag on, each action requires its own permission: no other
        permission grants it, even to a Course Admin.
        """
        permission = GRADING_ACTIONS[action][0]
        user = self.create_user_with_authz_role(COURSE_ADMIN.external_key, self.course_key)

        # A Course Admin does not hold the legacy compatibility permissions; granting them
        # would send the check to the legacy rule, which a Course Admin passes.
        denied = allowed_all_except(permission, *LEGACY_ROLE_COMPAT_PERMISSIONS)
        with patch(f"{API}.authz_api.is_user_allowed", side_effect=denied):
            response = self._request(action, user)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not self._has_queued_task()

    @ddt.data(*GRADING_ACTIONS)
    def test_authz_permission_alone_grants(self, action):
        """With the flag on, the action's permission grants it to a user without any course role."""
        permission, expected_status = GRADING_ACTIONS[action]
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=allowed_only(permission)):
            response = self._request(action, user)

        assert response.status_code == expected_status

    @ddt.data(*product(LEGACY_COMPAT_ROLES, GRADING_ACTIONS))
    @ddt.unpack
    def test_authz_legacy_compat_role_keeps_legacy_access(self, roles, action):
        """
        With the flag on, a legacy role that openedx-authz maps without dashboard
        permissions gets the same result as the legacy role with the flag off.
        """
        authz_role, legacy_role = roles
        authz_user = self.create_user_with_authz_role(authz_role, self.course_key)

        authz_status = self._request(action, authz_user).status_code

        self._reset_learner_state()
        self.set_authz_enabled(False)
        legacy_user = UserFactory()
        legacy_role(self.course_key).add_users(legacy_user)

        legacy_status = self._request(action, legacy_user).status_code

        assert authz_status == legacy_status

    @ddt.data(*STAFF_GRADING_ACTIONS)
    def test_legacy_staff_allowed(self, action):
        """With the flag off, legacy course staff can use the reads and the Single Learner actions."""
        self.set_authz_enabled(False)
        staff = StaffFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._request(action, staff)

        assert response.status_code == GRADING_ACTIONS[action][1]
        is_user_allowed.assert_not_called()

    def test_legacy_single_learner_reset_uses_the_view_permission(self):
        """
        With the flag off, a Single Learner reset is decided by the view's legacy permission
        (``GIVE_STUDENT_EXTENSION``), not by the default one of ``courses.manage_learner_grading``
        (``OVERRIDE_GRADES``).
        """
        self.set_authz_enabled(False)
        staff = StaffFactory(course_key=self.course_key)
        has_perm = get_user_model().has_perm

        def has_perm_without_override_grades(user, perm, obj=None):
            return perm != OVERRIDE_GRADES and has_perm(user, perm, obj)

        with patch.object(get_user_model(), "has_perm", autospec=True, side_effect=has_perm_without_override_grades):
            response = self._request("reset_attempts", staff)

        assert response.status_code == status.HTTP_200_OK

    @ddt.data(*ALL_LEARNERS_GRADING_ACTIONS)
    def test_legacy_staff_cannot_run_all_learners_action(self, action):
        """With the flag off, legacy course staff cannot run an All Learners action: it needs instructor access."""
        self.set_authz_enabled(False)
        staff = StaffFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._request(action, staff)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.data["error_code"] == "permission_denied"
        assert not self._has_queued_task()
        is_user_allowed.assert_not_called()

    @ddt.data(*GRADING_ACTIONS)
    def test_legacy_without_role_denied(self, action):
        """With the flag off, a user without a course role is denied every Grading tab action."""
        self.set_authz_enabled(False)
        user = UserFactory()

        response = self._request(action, user)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not self._has_queued_task()


@ddt.ddt
class CertificatesTabAuthzTest(InstructorAuthzTestMixin, SharedModuleStoreTestCase):
    """
    The Certificates tab follows the AuthZ flag.

    With the flag on, ``IssuedCertificatesView`` requires ``courses.view_learner_certificates``,
    ``CertificateGenerationHistoryView`` requires ``courses.view_certificate_generation_history``,
    the certificate actions (regeneration, exceptions and invalidations) require
    ``courses.manage_learner_certificates``, and ``CertificateConfigView`` and
    ``ToggleCertificateGenerationView`` require
    ``courses.manage_student_generated_certificate_settings``. With the flag off, each
    view keeps its legacy bridgekeeper permission.

    The functional behavior of each endpoint, with a legacy instructor, is covered in
    ``tests/test_api_v2.py`` and ``tests/test_certificates_api_v2.py``.
    """

    # (url_name, HTTP method)
    RECORDS_ENDPOINTS = (("issued_certificates", "get"),)
    HISTORY_ENDPOINTS = (("certificate_generation_history", "get"),)
    MANAGE_ENDPOINTS = (
        ("regenerate_certificates", "post"),
        ("certificate_exceptions", "post"),
        ("certificate_exceptions", "delete"),
        ("bulk_certificate_exceptions", "post"),
        ("certificate_invalidations", "post"),
        ("certificate_invalidations", "delete"),
    )
    SETTINGS_READ_ENDPOINTS = (("certificate_config", "get"),)
    SETTINGS_WRITE_ENDPOINTS = (("toggle_certificate_generation", "post"),)
    READ_ENDPOINTS = (*RECORDS_ENDPOINTS, *HISTORY_ENDPOINTS)
    ALL_ENDPOINTS = (
        *READ_ENDPOINTS,
        *MANAGE_ENDPOINTS,
        *SETTINGS_READ_ENDPOINTS,
        *SETTINGS_WRITE_ENDPOINTS,
    )

    ALLOWED = status.HTTP_200_OK
    DENIED = status.HTTP_403_FORBIDDEN

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create(org="CertOrgA", number="Course1", run="Run")
        cls.course_key = cls.course.id
        # A second course of the same organization, and a course of another organization.
        cls.same_org_course = CourseFactory.create(org="CertOrgA", number="Course2", run="Run")
        cls.other_org_course = CourseFactory.create(org="CertOrgB", number="Course1", run="Run")

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        # The certificate tasks are only queued.
        task = MagicMock(task_id="certificate-task")
        for target in (
            "lms.djangoapps.instructor.views.api_v2.task_api.generate_certificates_for_students",
            "lms.djangoapps.instructor.views.api_v2.task_api.regenerate_certificates",
        ):
            patcher = patch(target, return_value=task)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The tab is only shown when certificate generation is enabled on the platform.
        patcher = patch(
            "lms.djangoapps.instructor.views.serializers_v2.CertificateGenerationConfiguration.current",
            return_value=MagicMock(enabled=True),
        )
        self.certificate_config_mock = patcher.start()
        self.addCleanup(patcher.stop)

        # One learner per certificate action, so each action has a valid target.
        self.exception_learner = self._create_learner()
        self.bulk_exception_learner = self._create_learner()
        self.allowlisted_learner = self._create_learner()
        CertificateAllowlistFactory(user=self.allowlisted_learner, course_id=self.course_key)
        self.certified_learner = self._create_learner()
        self._create_certificate(self.certified_learner)
        self.invalidated_learner = self._create_learner()
        CertificateInvalidationFactory(
            generated_certificate=self._create_certificate(self.invalidated_learner),
            invalidated_by=UserFactory(),
        )

    def _create_learner(self):
        """Create a learner enrolled in the course."""
        learner = UserFactory()
        CourseEnrollmentFactory.create(user=learner, course_id=self.course_key)
        return learner

    def _create_certificate(self, learner):
        """Give the learner a downloadable certificate in the course."""
        return GeneratedCertificateFactory(
            user=learner,
            course_id=self.course_key,
            status=CertificateStatuses.downloadable,
            verify_uuid=uuid4().hex,
        )

    def _request(self, user, url_name, method, course_key=None):
        """
        Send a valid request to a Certificates tab endpoint as ``user``.

        Args:
            user (User): The user sending the request.
            url_name (str): The URL name of the endpoint, in ``instructor_api_v2``.
            method (str): The HTTP method, in lowercase.
            course_key (CourseKey): Optional. The course of the request. Defaults to ``self.course_key``.

        Returns:
            Response: The response of the endpoint.
        """
        self.client.force_authenticate(user=user)
        url = reverse(f"instructor_api_v2:{url_name}", kwargs={"course_id": str(course_key or self.course_key)})
        if method == "get":
            return self.client.get(url)
        if url_name == "bulk_certificate_exceptions":
            csv_file = SimpleUploadedFile(
                "exceptions.csv", f"{self.bulk_exception_learner.username},Notes\n".encode(), content_type="text/csv"
            )
            return self.client.post(url, {"file": csv_file}, format="multipart")
        data = {
            ("regenerate_certificates", "post"): {"student_set": "all"},
            ("certificate_exceptions", "post"): {"learners": [self.exception_learner.username], "notes": "Notes"},
            ("certificate_exceptions", "delete"): {"username": self.allowlisted_learner.username},
            ("certificate_invalidations", "post"): {"learners": [self.certified_learner.username], "notes": "Notes"},
            ("certificate_invalidations", "delete"): {"username": self.invalidated_learner.username},
            ("toggle_certificate_generation", "post"): {"enabled": True},
        }[(url_name, method)]
        return getattr(self.client, method)(url, data, format="json")

    def _assert_statuses(self, user, records, history, manage, settings_read, settings_write):
        """
        Assert the status ``user`` gets on each group of endpoints.

        Each endpoint is called once, so the actions don't depend on each other.

        Args:
            user (User): The user sending the requests.
            records (int): The expected status of the certificate records.
            history (int): The expected status of the generation history.
            manage (int): The expected status of every certificate action.
            settings_read (int): The expected status of reading the setting.
            settings_write (int): The expected status of changing the setting.
        """
        groups = (
            (self.RECORDS_ENDPOINTS, records),
            (self.HISTORY_ENDPOINTS, history),
            (self.MANAGE_ENDPOINTS, manage),
            (self.SETTINGS_READ_ENDPOINTS, settings_read),
            (self.SETTINGS_WRITE_ENDPOINTS, settings_write),
        )
        for endpoints, expected_status in groups:
            for url_name, method in endpoints:
                response = self._request(user, url_name, method)

                assert response.status_code == expected_status, (url_name, method, response.data)
                if expected_status == self.DENIED:
                    assert response.data["error_code"] == "permission_denied", (url_name, method)

    def _tab_ids(self, user, course_key=None):
        """Return the tab ids that ``CourseMetadataView`` returns to ``user``."""
        self.client.force_authenticate(user=user)
        response = self.client.get(
            reverse("instructor_api_v2:course_metadata", kwargs={"course_id": str(course_key or self.course_key)})
        )
        assert response.status_code == status.HTTP_200_OK
        return {tab["tab_id"] for tab in response.data["tabs"]}

    def _list_pending_tasks(self, user):
        """Request the pending tasks list (``ListInstructorTasks``) as ``user``."""
        self.client.force_authenticate(user=user)
        return self.client.post(
            reverse("list_instructor_tasks", kwargs={"course_id": str(self.course_key)}), {}, format="json"
        )

    @ddt.data(
        # (AuthZ role, records, history, certificate actions, read the setting, change the setting)
        (COURSE_ADMIN.external_key, ALLOWED, ALLOWED, ALLOWED, ALLOWED, ALLOWED),
        (COURSE_STAFF.external_key, ALLOWED, ALLOWED, DENIED, DENIED, DENIED),
        # The data researcher holds both read permissions. ``CertificateConfigView`` turns off
        # the legacy role fallback, so its broader legacy rule doesn't let it read the setting.
        (COURSE_DATA_RESEARCHER.external_key, ALLOWED, ALLOWED, DENIED, DENIED, DENIED),
        # The limited staff holds no certificate permission: it reads the records and the
        # history through the legacy role fallback, as before AuthZ, but not the setting.
        (COURSE_LIMITED_STAFF.external_key, ALLOWED, ALLOWED, DENIED, DENIED, DENIED),
        (COURSE_BETA_TESTER.external_key, DENIED, DENIED, DENIED, DENIED, DENIED),
        (COURSE_EDITOR.external_key, DENIED, DENIED, DENIED, DENIED, DENIED),
        (COURSE_AUDITOR.external_key, DENIED, DENIED, DENIED, DENIED, DENIED),
    )
    @ddt.unpack
    def test_authz_role(self, role, records, history, manage, settings_read, settings_write):
        """
        With the flag on, each built-in role gets the endpoints of the permissions it holds.
        """
        user = self.create_user_with_authz_role(role, self.course_key)

        self._assert_statuses(user, records, history, manage, settings_read, settings_write)

    @ddt.data(COURSE_ADMIN.external_key, COURSE_STAFF.external_key, COURSE_DATA_RESEARCHER.external_key)
    def test_authz_role_with_read_permissions_sees_the_tab(self, role):
        """With the flag on, Course Admin, Course Staff and Data Researcher see the tab."""
        user = self.create_user_with_authz_role(role, self.course_key)

        assert "certificates" in self._tab_ids(user)

    @ddt.data(
        # (permission, its dependencies, records, history, actions, read the setting, change the setting)
        (
            COURSES_VIEW_LEARNER_CERTIFICATES,
            (COURSES_VIEW_COURSE_INFO,),
            ALLOWED, DENIED, DENIED, DENIED, DENIED,
        ),
        (
            COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY,
            (COURSES_VIEW_COURSE_INFO,),
            DENIED, ALLOWED, DENIED, DENIED, DENIED,
        ),
        (
            COURSES_MANAGE_LEARNER_CERTIFICATES,
            (COURSES_VIEW_LEARNER_CERTIFICATES, COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY, COURSES_VIEW_COURSE_INFO),
            ALLOWED, ALLOWED, ALLOWED, DENIED, DENIED,
        ),
        (
            COURSES_MANAGE_STUDENT_GENERATED_CERTIFICATE_SETTINGS,
            (COURSES_VIEW_LEARNER_CERTIFICATES, COURSES_VIEW_CERTIFICATE_GENERATION_HISTORY, COURSES_VIEW_COURSE_INFO),
            ALLOWED, ALLOWED, DENIED, ALLOWED, ALLOWED,
        ),
    )
    @ddt.unpack
    def test_authz_permission_with_its_dependencies(
        self, permission, dependencies, records, history, manage, settings_read, settings_write
    ):
        """
        With the flag on, a user with no legacy role that is allowed one permission and its
        dependencies sees the tab and the Pending Tasks list, and gets exactly the endpoints
        of those permissions.

        The dependencies are resolved by openedx-authz, so the mock lists them explicitly.
        """
        user = UserFactory()
        allowed = allowed_only(permission.identifier, *(dependency.identifier for dependency in dependencies))

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=allowed):
            assert "certificates" in self._tab_ids(user)
            assert self._list_pending_tasks(user).status_code == status.HTTP_200_OK
            self._assert_statuses(user, records, history, manage, settings_read, settings_write)

    def test_authz_without_read_permissions(self):
        """
        With the flag on, a user that opens the dashboard without either read permission
        doesn't see the tab and is denied every endpoint.
        """
        user = UserFactory()

        with patch(f"{API}.authz_api.is_user_allowed", side_effect=allowed_only(COURSES_VIEW_COURSE_INFO.identifier)):
            assert "certificates" not in self._tab_ids(user)
            self._assert_statuses(user, self.DENIED, self.DENIED, self.DENIED, self.DENIED, self.DENIED)

    def test_authz_tab_absent_when_certificates_are_unavailable(self):
        """
        With the flag on, the tab is absent when certificate generation is disabled on the
        platform, even for a user with every certificate permission.
        """
        user = self.create_user_with_authz_role(COURSE_ADMIN.external_key, self.course_key)
        self.certificate_config_mock.return_value = MagicMock(enabled=False)

        assert "certificates" not in self._tab_ids(user)

    def test_authz_data_researcher_of_one_course(self):
        """
        With the flag on, a data researcher assigned to one course reads its records and history,
        and is denied in another course of the same organization.
        """
        user = self.create_user_with_authz_role(COURSE_DATA_RESEARCHER.external_key, self.course_key)

        for url_name, method in self.READ_ENDPOINTS:
            assert self._request(user, url_name, method).status_code == self.ALLOWED, url_name
            response = self._request(user, url_name, method, course_key=self.same_org_course.id)
            assert response.status_code == self.DENIED, url_name

    def test_authz_data_researcher_of_one_organization(self):
        """
        With the flag on, a data researcher assigned to an organization, as the migration of an
        organization-level legacy role assigns it, reads records and history in every course of
        the organization, and is denied in a course of another organization.
        """
        OrganizationFactory(short_name=self.course_key.org)
        user = UserFactory()
        authz_users_api.assign_role_to_user_in_scope(
            user.username,
            COURSE_DATA_RESEARCHER.external_key,
            OrgCourseOverviewGlobData.build_external_key(self.course_key.org),
        )

        for url_name, method in self.READ_ENDPOINTS:
            for course_key in (self.course_key, self.same_org_course.id):
                response = self._request(user, url_name, method, course_key=course_key)
                assert response.status_code == self.ALLOWED, (url_name, course_key)
            response = self._request(user, url_name, method, course_key=self.other_org_course.id)
            assert response.status_code == self.DENIED, url_name

    @ddt.data(True, False)
    def test_global_staff_has_every_endpoint(self, authz_enabled):
        """With the flag on or off, global staff keeps access to every endpoint and sees the tab."""
        self.set_authz_enabled(authz_enabled)
        user = UserFactory(is_staff=True)

        assert "certificates" in self._tab_ids(user)
        self._assert_statuses(user, self.ALLOWED, self.ALLOWED, self.ALLOWED, self.ALLOWED, self.ALLOWED)

    def test_authz_denied_overrides_legacy_instructor(self):
        """With the flag on, AuthZ denying a legacy instructor means no access."""
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed", return_value=False):
            self._assert_statuses(instructor, self.DENIED, self.DENIED, self.DENIED, self.DENIED, self.DENIED)

    @ddt.data(
        # (legacy role, records, history, certificate actions, read the setting, change the setting)
        (CourseInstructorRole, ALLOWED, ALLOWED, ALLOWED, ALLOWED, ALLOWED),
        (CourseStaffRole, ALLOWED, ALLOWED, DENIED, ALLOWED, DENIED),
        (CourseLimitedStaffRole, ALLOWED, ALLOWED, DENIED, ALLOWED, DENIED),
        (CourseDataResearcherRole, ALLOWED, ALLOWED, DENIED, ALLOWED, DENIED),
        (CourseBetaTesterRole, DENIED, DENIED, DENIED, DENIED, DENIED),
    )
    @ddt.unpack
    def test_legacy_role_keeps_its_access(
        self, role_class, records, history, manage, settings_read, settings_write
    ):
        """With the flag off, each legacy role keeps the access its bridgekeeper permissions give."""
        self.set_authz_enabled(False)
        user = UserFactory()
        role_class(self.course_key).add_users(user)

        self._assert_statuses(user, records, history, manage, settings_read, settings_write)

    @ddt.data(
        # (legacy role, ENABLE_CERTIFICATES_INSTRUCTOR_MANAGE, whether the tab is shown)
        (CourseInstructorRole, False, False),
        (CourseInstructorRole, True, True),
        (CourseStaffRole, True, False),
        (CourseDataResearcherRole, True, False),
    )
    @ddt.unpack
    def test_legacy_tab_visibility_is_unchanged(self, role_class, instructor_manage_enabled, shown):
        """
        With the flag off, the tab keeps its legacy rule: course instructors only see it with
        ``ENABLE_CERTIFICATES_INSTRUCTOR_MANAGE``, and course staff and data researchers never do.
        """
        self.set_authz_enabled(False)
        user = UserFactory()
        role_class(self.course_key).add_users(user)

        with override_settings(ENABLE_CERTIFICATES_INSTRUCTOR_MANAGE=instructor_manage_enabled):
            assert ("certificates" in self._tab_ids(user)) == shown

    @ddt.data(True, False)
    def test_denial_uses_the_standard_error_format(self, authz_enabled):
        """With the flag on or off, every endpoint denies a learner with the ``permission_denied`` error code."""
        self.set_authz_enabled(authz_enabled)

        self._assert_statuses(
            self.exception_learner, self.DENIED, self.DENIED, self.DENIED, self.DENIED, self.DENIED
        )

    def test_legacy_does_not_query_authz(self):
        """With the flag off, AuthZ is not queried."""
        self.set_authz_enabled(False)
        instructor = InstructorFactory(course_key=self.course_key)

        with patch(f"{API}.authz_api.is_user_allowed") as is_user_allowed:
            response = self._request(instructor, "issued_certificates", "get")

        assert response.status_code == status.HTTP_200_OK
        is_user_allowed.assert_not_called()
