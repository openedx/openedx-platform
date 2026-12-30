"""
Unit tests for contentstore.views.library

More important high-level tests are in contentstore/tests/test_libraries.py
"""


from unittest.mock import patch

import ddt
from django.test.utils import override_settings
from django.urls import reverse

from cms.djangoapps.contentstore.tests.utils import AjaxEnabledTestClient, CourseTestCase, parse_json
from cms.djangoapps.course_creators.models import CourseCreator
from xmodule.modulestore.tests.factories import LibraryFactory  # pylint: disable=wrong-import-order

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
