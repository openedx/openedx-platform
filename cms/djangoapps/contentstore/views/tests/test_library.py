"""
Unit tests for legacy library helpers in contentstore.utils

More important high-level tests are in contentstore/tests/test_libraries.py
"""


from unittest import mock
from unittest.mock import patch

import ddt
from django.test.utils import override_settings
from django.urls import reverse

from cms.djangoapps.contentstore.tests.utils import AjaxEnabledTestClient, CourseTestCase, parse_json
from cms.djangoapps.course_creators.models import CourseCreator
from cms.djangoapps.course_creators.views import add_user_with_status_granted as grant_course_creator_status
from common.djangoapps.student import auth
from common.djangoapps.student.roles import CourseInstructorRole, CourseStaffRole
from xmodule.modulestore.tests.factories import LibraryFactory  # pylint: disable=wrong-import-order

from ...utils import _user_can_create_library_for_org as user_can_create_library
from ..course import get_allowed_organizations_for_libraries


@ddt.ddt
@override_settings(DISABLE_COURSE_CREATION=False)
class UnitTestLibraries(CourseTestCase):
    """
    Unit tests for library views
    """

    def setUp(self):
        super().setUp()

        self.client = AjaxEnabledTestClient()
        self.client.login(username=self.user.username, password=self.user_password)

    # When libraries are disabled, nobody can create libraries
    @mock.patch("cms.djangoapps.contentstore.utils.libraries_v1_enabled", mock.Mock(return_value=False))
    def test_library_creator_status_libraries_not_enabled(self):
        _, nostaff_user = self.create_non_staff_authed_user_client()
        self.assertEqual(user_can_create_library(nostaff_user, None), False)  # noqa: PT009

    # When creator group is disabled, non-staff users can create libraries
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_with_no_course_creator_role(self):
        _, nostaff_user = self.create_non_staff_authed_user_client()
        self.assertEqual(user_can_create_library(nostaff_user, 'An Org'), True)  # noqa: PT009

    # When creator group is enabled, Non staff users cannot create libraries
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_for_enabled_creator_group_setting_for_non_staff_users(self):
        _, nostaff_user = self.create_non_staff_authed_user_client()
        with override_settings(ENABLE_CREATOR_GROUP=True):
            self.assertEqual(user_can_create_library(nostaff_user, None), False)  # noqa: PT009

    # Global staff can create libraries for any org, even ones that don't exist.
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_with_is_staff_user(self):
        print(self.user.is_staff)
        self.assertEqual(user_can_create_library(self.user, 'aNyOrg'), True)  # noqa: PT009

    # When creator groups are enabled, global staff can create libraries in any org
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_for_enabled_creator_group_setting_with_is_staff_user(self):
        with override_settings(ENABLE_CREATOR_GROUP=True):
            self.assertEqual(user_can_create_library(self.user, 'RandomOrg'), True)  # noqa: PT009

    # When creator groups are enabled, course creators can create libraries in any org.
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_with_course_creator_role_for_enabled_creator_group_setting(self):
        _, nostaff_user = self.create_non_staff_authed_user_client()
        with override_settings(ENABLE_CREATOR_GROUP=True):
            grant_course_creator_status(self.user, nostaff_user)
            self.assertEqual(user_can_create_library(nostaff_user, 'soMeRandOmoRg'), True)  # noqa: PT009

    # When creator groups are enabled, course staff members can create libraries
    # but only in the org they are course staff for.
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_with_course_staff_role_for_enabled_creator_group_setting(self):
        _, nostaff_user = self.create_non_staff_authed_user_client()
        with override_settings(ENABLE_CREATOR_GROUP=True):
            auth.add_users(self.user, CourseStaffRole(self.course.id), nostaff_user)
            self.assertEqual(user_can_create_library(nostaff_user, self.course.org), True)  # noqa: PT009
            self.assertEqual(user_can_create_library(nostaff_user, 'SomEOtherOrg'), False)  # noqa: PT009

    # When creator groups are enabled, course instructor members can create libraries
    # but only in the org they are course staff for.
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_with_course_instructor_role_for_enabled_creator_group_setting(self):
        _, nostaff_user = self.create_non_staff_authed_user_client()
        with override_settings(ENABLE_CREATOR_GROUP=True):
            auth.add_users(self.user, CourseInstructorRole(self.course.id), nostaff_user)
            self.assertEqual(user_can_create_library(nostaff_user, self.course.org), True)  # noqa: PT009
            self.assertEqual(user_can_create_library(nostaff_user, 'SomEOtherOrg'), False)  # noqa: PT009

    @ddt.data(
        (False, False, True),
        (False, True, False),
        (True, False, True),
        (True, True, False),
        (True, None, False),
        (False, None, True)
    )
    @ddt.unpack
    def test_library_creator_status_settings(self, disable_course, disable_library, expected_status):
        """
        Ensure that the setting DISABLE_LIBRARY_CREATION overrides DISABLE_COURSE_CREATION as expected.
        """
        _, nostaff_user = self.create_non_staff_authed_user_client()
        with mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True):
            with override_settings(
                DISABLE_COURSE_CREATION=disable_course,
                DISABLE_LIBRARY_CREATION=disable_library,
            ):
                self.assertEqual(user_can_create_library(nostaff_user, 'SomEOrg'), expected_status)  # noqa: PT009

    @override_settings(DISABLE_COURSE_CREATION=True)
    @mock.patch("cms.djangoapps.contentstore.toggles.libraries_v1_enabled", True)
    def test_library_creator_status_with_no_course_creator_role_and_disabled_nonstaff_course_creation(self):
        """
        Ensure that `DISABLE_COURSE_CREATION` feature works with libraries as well.
        """
        _, nostaff_user = self.create_non_staff_authed_user_client()
        self.assertFalse(user_can_create_library(nostaff_user, 'SomEOrg'))  # noqa: PT009

    def test_component_limits(self):
        """
        Test that component limits in libraries are respected.
        """
        with self.settings(MAX_BLOCKS_PER_CONTENT_LIBRARY=1):
            library = LibraryFactory.create()
            data = {
                'parent_locator': str(library.location),
                'category': 'html'
            }
            response = self.client.ajax_post(reverse('xblock_handler'), data)
            self.assertEqual(response.status_code, 200)  # noqa: PT009

            # Adding another component should cause failure:
            response = self.client.ajax_post(reverse('xblock_handler'), data)
            self.assertEqual(response.status_code, 400)  # noqa: PT009
            self.assertIn('cannot have more than 1 component', parse_json(response)['error'])  # noqa: PT009

    def test_allowed_organizations_for_library(self):
        """
        Test the different organizations that a user can select for creating a library, depending
        on Feature Flags and on user role.
        With organization staff access enabled, a user should be able to select organizations they
        are a staff member of. Else, with creator groups enabled, the user should be able to select
        organizations they are course creator for.
        """
        course_creator = CourseCreator.objects.create(user=self.user, all_organizations=True)
        with patch('cms.djangoapps.course_creators.models.CourseCreator.objects.filter') as mock_filter:
            mock_filter.return_value.first.return_value = course_creator
            with patch('organizations.models.Organization.objects.all') as mock_all:
                mock_all.return_value.values_list.return_value = ['org1', 'org2']
                with patch('common.djangoapps.student.roles.OrgStaffRole.get_orgs_for_user') as get_user_orgs:
                    get_user_orgs.return_value = ['org3']
                    # Call the method under test
                    with override_settings(ENABLE_ORGANIZATION_STAFF_ACCESS_FOR_CONTENT_LIBRARIES=False):
                        with override_settings(ENABLE_CREATOR_GROUP=False):
                            organizations = get_allowed_organizations_for_libraries(self.user)
                            # Assert that the method returned the expected value
                            self.assertEqual(organizations, [])  # noqa: PT009
                        with override_settings(ENABLE_CREATOR_GROUP=True):
                            # Assert that correct org values are returned based on course creator state
                            for course_creator_state in CourseCreator.STATES:
                                course_creator.state = course_creator_state
                                organizations = get_allowed_organizations_for_libraries(self.user)
                                if course_creator_state != CourseCreator.GRANTED:
                                    self.assertEqual(organizations, [])  # noqa: PT009
                                else:
                                    self.assertEqual(organizations, ['org1', 'org2'])  # noqa: PT009
                    with override_settings(ENABLE_ORGANIZATION_STAFF_ACCESS_FOR_CONTENT_LIBRARIES=True):
                        organizations = get_allowed_organizations_for_libraries(self.user)
                        self.assertEqual(organizations, ['org3'])  # noqa: PT009
