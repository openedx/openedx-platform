"""
Test for course API
"""

from datetime import datetime, timedelta
from hashlib import md5
from unittest import mock

import ddt
import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import Http404
from django.test import TestCase, override_settings
from opaque_keys.edx.keys import CourseKey
from openedx_authz.api.custom_roles import create_custom_role
from openedx_authz.api.data import CourseOverviewData, OrgCourseOverviewGlobData
from openedx_authz.authz import COURSE_ADMIN, COURSE_AUDITOR, COURSE_EDITOR, COURSE_STAFF, COURSES_VIEW_COURSE
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from common.djangoapps.student.models import UserProfile
from common.djangoapps.student.roles import CourseLimitedStaffRole
from common.djangoapps.student.tests.factories import StaffFactory, UserFactory
from lms.djangoapps.courseware.exceptions import CourseAccessRedirect
from openedx.core.djangoapps.authz.tests.mixins import AuthzTestMixin, CourseAuthoringAuthzTestMixin
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.toggles import AUTHZ_COURSE_AUTHORING_FLAG
from xmodule.course_block import CATALOG_VISIBILITY_ABOUT, CATALOG_VISIBILITY_NONE
from xmodule.modulestore.exceptions import ItemNotFoundError  # pylint: disable=wrong-import-order
from xmodule.modulestore.tests.django_utils import (  # pylint: disable=wrong-import-order
    ModuleStoreTestCase,
    SharedModuleStoreTestCase,
)
from xmodule.modulestore.tests.factories import (  # pylint: disable=wrong-import-order
    BlockFactory,
    check_mongo_calls,
)

from ..api import (
    UNKNOWN_BLOCK_DISPLAY_NAME,
    course_detail,
    get_course_members,
    get_course_run_url,
    get_due_dates,
    list_courses,
)
from ..exceptions import OverEnrollmentLimitException
from .mixins import CourseApiFactoryMixin


class CourseApiTestMixin(CourseApiFactoryMixin):
    """
    Establish basic functionality for Course API tests
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.request_factory = APIRequestFactory()
        CourseOverview.get_all_courses()  # seed the CourseOverview table

    def verify_course(self, course, course_id='course-v1:edX+toy+2012_Fall'):
        """
        Ensure that the returned course is the course we just created
        """
        assert course_id == str(course.id)


class CourseDetailTestMixin(CourseApiTestMixin):
    """
    Common functionality for course_detail tests
    """
    ENABLED_SIGNALS = ['course_published']

    def _make_api_call(self, requesting_user, target_user, course_key):
        """
        Call the `course_detail` api endpoint to get information on the course
        identified by `course_key`.
        """
        request = Request(self.request_factory.get('/'))
        request.user = requesting_user
        with check_mongo_calls(0):
            return course_detail(request, target_user.username, course_key)


class TestGetCourseDetail(CourseDetailTestMixin, SharedModuleStoreTestCase):
    """
    Test course_detail api function
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = cls.create_course()
        cls.hidden_course = cls.create_course(course='hidden', visible_to_staff_only=True)
        cls.honor_user = cls.create_user('honor', is_staff=False)
        cls.staff_user = cls.create_user('staff', is_staff=True)

    def test_get_existing_course(self):
        course = self._make_api_call(self.honor_user, self.honor_user, self.course.id)
        self.verify_course(course)

    def test_get_nonexistent_course(self):
        course_key = CourseKey.from_string('edX/toy/nope')
        with pytest.raises(Http404):
            self._make_api_call(self.honor_user, self.honor_user, course_key)

    def test_hidden_course_for_honor(self):
        with pytest.raises(Http404):
            self._make_api_call(self.honor_user, self.honor_user, self.hidden_course.id)

    def test_hidden_course_for_staff(self):
        course = self._make_api_call(self.staff_user, self.staff_user, self.hidden_course.id)
        self.verify_course(course, course_id='course-v1:edX+hidden+2012_Fall')

    def test_hidden_course_for_staff_as_honor(self):
        with pytest.raises(Http404):
            self._make_api_call(self.staff_user, self.honor_user, self.hidden_course.id)


class CourseDetailSeeAboutPermTestMixin(CourseApiTestMixin):
    """
    Common functionality for course_detail tests
    """
    ENABLED_SIGNALS = ['course_published']

    def _make_api_call(self, requesting_user, target_user, course_key):
        """
        Call the `course_detail` api endpoint to get information on the course
        identified by `course_key`.
        """
        mock_path = 'lms.djangoapps.course_api.api.get_permission_for_course_about'
        with mock.patch(mock_path) as mock_get_permission:
            mock_get_permission.return_value = "see_about_page"
            request = Request(self.request_factory.get('/'))
            request.user = requesting_user
            with check_mongo_calls(0):
                return course_detail(request, target_user.username, course_key)


class TestGetCourseDetailAuthz(
    CourseAuthoringAuthzTestMixin,
    CourseDetailSeeAboutPermTestMixin,
    SharedModuleStoreTestCase,
):
    """
    AuthZ-based tests for course_detail API function.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        cls.course = cls.create_course()
        cls.hidden_course = cls.create_course(
            course="hidden",
            visible_to_staff_only=True,
            catalog_visibility=CATALOG_VISIBILITY_NONE,
        )
        cls.about_only_course = cls.create_course(
            course="aboutonly",
            catalog_visibility=CATALOG_VISIBILITY_ABOUT,
        )

    def test_get_existing_course_as_authorized_user(self):
        """User with COURSE_EDITOR role can access course."""
        self.add_user_to_role_in_course(self.authorized_user, COURSE_EDITOR.external_key, self.course.id)

        course = self._make_api_call(self.authorized_user, self.authorized_user, self.course.id)

        self.verify_course(course)

    def test_get_existing_course_without_authz_role_when_catalog_visible(self):
        """User without AuthZ role can still access when catalog visibility allows."""
        course = self._make_api_call(self.unauthorized_user, self.unauthorized_user, self.course.id)

        self.verify_course(course)

    def test_about_only_catalog_visibility_without_authz_role(self):
        """User without AuthZ role can access when catalog visibility is about-only."""
        course = self._make_api_call(self.unauthorized_user, self.unauthorized_user, self.about_only_course.id)

        self.verify_course(course, course_id=str(self.about_only_course.id))

    def test_hidden_course_denied_without_authz_role(self):
        """User without AuthZ role is denied when catalog visibility is none."""
        with pytest.raises(CourseAccessRedirect):
            self._make_api_call(self.unauthorized_user, self.unauthorized_user, self.hidden_course.id)

    def test_get_nonexistent_course(self):
        """Nonexistent course should raise 404."""
        course_key = CourseKey.from_string("edX/toy/nope")

        with pytest.raises(Http404):
            self._make_api_call(self.authorized_user, self.authorized_user, course_key)

    def test_course_staff_bypasses_authz_on_hidden_course(self):
        """Course staff can access a hidden course without an AuthZ role."""
        course_staff = StaffFactory.create(course_key=self.hidden_course.id)

        course = self._make_api_call(course_staff, course_staff, self.hidden_course.id)

        self.verify_course(course, course_id=str(self.hidden_course.id))

    def test_limited_staff_bypasses_authz_on_hidden_course(self):
        """Limited course staff can access a hidden course without an AuthZ role."""
        limited_staff = UserFactory(password=self.password)
        CourseLimitedStaffRole(self.hidden_course.id).add_users(limited_staff)

        course = self._make_api_call(limited_staff, limited_staff, self.hidden_course.id)

        self.verify_course(course, course_id=str(self.hidden_course.id))

    def test_hidden_course_for_staff(self):
        """Staff can access hidden course."""
        course = self._make_api_call(self.staff_user, self.staff_user, self.hidden_course.id)

        self.verify_course(course, course_id=str(self.hidden_course.id))

    def test_hidden_course_for_staff_as_unauthorized_user(self):
        """
        Staff requesting data for another user without permissions
        should not bypass visibility rules.
        """
        with pytest.raises(CourseAccessRedirect):
            self._make_api_call(self.staff_user, self.unauthorized_user, self.hidden_course.id)

    def test_user_gains_access_after_role_assignment(self):
        """User denied when catalog is hidden, then allowed after role assignment."""
        with pytest.raises(CourseAccessRedirect):
            self._make_api_call(self.unauthorized_user, self.unauthorized_user, self.hidden_course.id)

        self.add_user_to_role_in_course(self.unauthorized_user, COURSE_EDITOR.external_key, self.hidden_course.id)

        course = self._make_api_call(self.unauthorized_user, self.unauthorized_user, self.hidden_course.id)

        self.verify_course(course, course_id=str(self.hidden_course.id))

    def test_staff_access_without_authz_role(self):
        """Staff bypasses AuthZ roles."""
        course = self._make_api_call(self.staff_user, self.staff_user, self.course.id)

        self.verify_course(course)


class CourseListTestMixin(CourseApiTestMixin):
    """
    Common behavior for list_courses tests
    """

    def _make_api_call(self,
                       requesting_user,
                       specified_user,
                       org=None,
                       filter_=None,
                       permissions=None,
                       course_keys=None):
        """
        Call the list_courses api endpoint to get information about
        `specified_user` on behalf of `requesting_user`.
        """
        request = Request(self.request_factory.get('/'))
        request.user = requesting_user
        with check_mongo_calls(0):
            return list_courses(
                request,
                specified_user.username,
                org=org,
                filter_=filter_,
                permissions=permissions,
                course_keys=course_keys,
            )

    def verify_courses(self, courses):
        """
        Verify that there is one course, and that it has the expected format.
        """
        assert len(courses) == 1
        self.verify_course(courses[0])


class TestGetCourseList(CourseListTestMixin, SharedModuleStoreTestCase):
    """
    Test the behavior of the `list_courses` api function.
    """
    ENABLED_SIGNALS = ['course_published']

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = cls.create_course()
        cls.staff_user = cls.create_user("staff", is_staff=True)
        cls.honor_user = cls.create_user("honor", is_staff=False)

    def test_as_staff(self):
        courses = self._make_api_call(self.staff_user, self.staff_user)
        assert len(courses) == 1
        self.verify_courses(courses)

    def test_for_honor_user_as_staff(self):
        courses = self._make_api_call(self.staff_user, self.honor_user)
        self.verify_courses(courses)

    def test_as_honor(self):
        courses = self._make_api_call(self.honor_user, self.honor_user)
        self.verify_courses(courses)

    def test_for_staff_user_as_honor(self):
        with pytest.raises(PermissionDenied):
            self._make_api_call(self.honor_user, self.staff_user)

    def test_as_anonymous(self):
        anonuser = AnonymousUser()
        courses = self._make_api_call(anonuser, anonuser)
        self.verify_courses(courses)

    def test_for_honor_user_as_anonymous(self):
        anonuser = AnonymousUser()
        with pytest.raises(PermissionDenied):
            self._make_api_call(anonuser, self.staff_user)


class TestGetCourseListMultipleCourses(CourseListTestMixin, ModuleStoreTestCase):
    """
    Test the behavior of the `list_courses` api function (with tests that
    modify the courseware).
    """
    ENABLED_SIGNALS = ['course_published']

    def setUp(self):
        super().setUp()
        self.course = self.create_course(mobile_available=False)
        self.staff_user = self.create_user("staff", is_staff=True)
        self.honor_user = self.create_user("honor", is_staff=False)

    def test_multiple_courses(self):
        self.create_course(course='second')
        courses = self._make_api_call(self.honor_user, self.honor_user)
        assert len(courses) == 2

    def test_filter_by_org(self):
        """Verify that courses are filtered by the provided org key."""
        # Create a second course to be filtered out of queries.
        alternate_course = self.create_course(
            org=md5(self.course.org.encode('utf-8')).hexdigest()
        )

        assert alternate_course.org != self.course.org

        # No filtering.
        unfiltered_courses = self._make_api_call(self.staff_user, self.staff_user)
        for org in [self.course.org, alternate_course.org]:
            assert any((course.org == org) for course in unfiltered_courses)

        # With filtering.
        filtered_courses = self._make_api_call(self.staff_user, self.staff_user, org=self.course.org)
        assert all((course.org == self.course.org) for course in filtered_courses)

    def test_filter(self):
        # Create a second course to be filtered out of queries.
        alternate_course = self.create_course(course='mobile')

        test_cases = [
            (None, [alternate_course, self.course]),
            (dict(mobile_available=True), [alternate_course]),
            (dict(mobile_available=False), [self.course]),
        ]
        for filter_, expected_courses in test_cases:
            filtered_courses = self._make_api_call(self.staff_user, self.staff_user, filter_=filter_)
            assert {course.id for course in filtered_courses} == {course.id for course in expected_courses},\
                f'testing course_api.api.list_courses with filter_={filter_}'

    def test_permissions(self):

        # Create a second course to be filtered out of queries.
        self.create_course(course='should-be-hidden-course')

        # Create instructor (non-staff), and enroll him in the course.
        instructor_user = self.create_user('the-instructor', is_staff=False)
        self.create_enrollment(user=instructor_user, course_id=self.course.id)
        self.create_courseaccessrole(
            user=instructor_user,
            course_id=self.course.id,
            role='instructor',
            org='edX',
        )

        filtered_courses = self._make_api_call(
            instructor_user,
            instructor_user,
            permissions={'instructor'})

        self.assertEqual({c.id for c in filtered_courses}, {self.course.id})  # noqa: PT009

    def test_filter_by_keys(self):
        """
        Verify that courses are filtered by the provided course keys.
        """

        # Create alternative courses to be included in the `course_keys` filter.
        alternative_course_1 = self.create_course(course='alternative-course-1')
        alternative_course_2 = self.create_course(course='alternative-course-2')

        # No filtering.
        unfiltered_expected_courses = [
            self.course,
            alternative_course_1,
            alternative_course_2,
        ]
        unfiltered_courses = self._make_api_call(self.honor_user, self.honor_user)
        assert {course.id for course in unfiltered_courses} == {course.id for course in unfiltered_expected_courses}

        # With filtering.
        filtered_expected_courses = [
            alternative_course_1,
            alternative_course_2,
        ]
        filtered_courses = self._make_api_call(
            self.honor_user,
            self.honor_user,
            course_keys={
                alternative_course_1.id,
                alternative_course_2.id
            }
        )
        assert {course.id for course in filtered_courses} == {course.id for course in filtered_expected_courses}


class TestGetCourseListExtras(CourseListTestMixin, ModuleStoreTestCase):
    """
    Tests of course_list api function that require alternative configurations
    of created courses.
    """
    ENABLED_SIGNALS = ['course_published']

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.staff_user = cls.create_user("staff", is_staff=True)
        cls.honor_user = cls.create_user("honor", is_staff=False)

    def test_no_courses(self):
        courses = self._make_api_call(self.honor_user, self.honor_user)
        assert len(list(courses)) == 0

    def test_hidden_course_for_honor(self):
        self.create_course(visible_to_staff_only=True)
        courses = self._make_api_call(self.honor_user, self.honor_user)
        assert len(list(courses)) == 0

    def test_hidden_course_for_staff(self):
        self.create_course(visible_to_staff_only=True)
        courses = self._make_api_call(self.staff_user, self.staff_user)
        self.verify_courses(courses)


class TestGetCourseDates(CourseDetailTestMixin, SharedModuleStoreTestCase):
    """
    Test get_due_dates function
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = cls.create_course()
        cls.staff_user = cls.create_user("staff", is_staff=True)
        cls.today = datetime.utcnow()
        cls.yesterday = cls.today - timedelta(days=1)
        cls.tomorrow = cls.today + timedelta(days=1)

        cls.section_1 = BlockFactory.create(
            category='chapter',
            start=cls.yesterday,
            due=cls.tomorrow,
            parent=cls.course,
            display_name='section 1'
        )

        cls.subsection_1 = BlockFactory.create(
            category='sequential',
            parent=cls.section_1,
            display_name='subsection 1'
        )

    def test_get_due_dates(self):
        request = mock.Mock()

        mock_path = 'lms.djangoapps.course_api.api.get_dates_for_course'
        with mock.patch(mock_path) as mock_get_dates:
            mock_get_dates.return_value = {
                (self.section_1.location, 'due'): self.section_1.due.strftime('%Y-%m-%dT%H:%M:%SZ'),
                (self.section_1.location, 'start'): self.section_1.start.strftime('%Y-%m-%dT%H:%M:%SZ'),
            }

            expected_due_dates = [
                {
                    'name': self.section_1.display_name,
                    'url': request.build_absolute_uri.return_value,
                    'date': self.tomorrow.strftime('%Y-%m-%dT%H:%M:%SZ'),
                },
            ]
            actual_due_dates = get_due_dates(request, self.course.id, self.staff_user)
            assert expected_due_dates == actual_due_dates

    def test_get_due_dates_error_fetching_block(self):
        request = mock.Mock()

        mock_path = 'lms.djangoapps.course_api.api.'
        with mock.patch(mock_path + 'get_dates_for_course') as mock_get_dates:
            with mock.patch(mock_path + 'modulestore') as mock_modulestore:
                mock_modulestore.return_value.get_item.side_effect = ItemNotFoundError('whatever')
                mock_get_dates.return_value = {
                    (self.section_1.location, 'due'): self.section_1.due.strftime('%Y-%m-%dT%H:%M:%SZ'),
                    (self.section_1.location, 'start'): self.section_1.start.strftime('%Y-%m-%dT%H:%M:%SZ'),
                }

                expected_due_dates = [
                    {
                        'name': UNKNOWN_BLOCK_DISPLAY_NAME,
                        'url': request.build_absolute_uri.return_value,
                        'date': self.tomorrow.strftime('%Y-%m-%dT%H:%M:%SZ'),
                    },
                ]
                actual_due_dates = get_due_dates(request, self.course.id, self.staff_user)
                assert expected_due_dates == actual_due_dates


class TestGetCourseMembers(CourseApiTestMixin, SharedModuleStoreTestCase):
    """
    Test get_course_members function
    """
    @classmethod
    def setUpClass(cls):
        super(TestGetCourseMembers, cls).setUpClass()  # noqa: UP008
        cls.course = cls.create_course()
        cls.honor = cls.create_user('honor', is_staff=False)
        cls.staff = cls.create_user('staff', is_staff=True)
        cls.instructor = cls.create_user('instructor', is_staff=True)

        # Attach honor to course with enrollment
        cls.create_enrollment(user=cls.honor, course_id=cls.course.id)
        # Attach instructor to course with both enrollment and course access role
        cls.create_enrollment(user=cls.instructor, course_id=cls.course.id)
        cls.create_courseaccessrole(user=cls.instructor, course_id=cls.course.id, role='instructor')
        # Attach staff to course using only course access role
        cls.create_courseaccessrole(user=cls.staff, course_id=cls.course.id, role='staff')

    def test_get_course_members(self):
        """
        Test all different possible filtering
        """
        # Patch the flag so that only the member queries are counted, not the flag lookup.
        with mock.patch.object(AUTHZ_COURSE_AUTHORING_FLAG, 'is_enabled', return_value=False):
            with self.assertNumQueries(3):
                members = get_course_members(self.course.id)

        self.assertEqual(len(members), 3)  # noqa: PT009

        # Check parameters for all users
        expected_properties = ['id', 'username', 'email', 'name', 'enrollment_mode', 'roles']
        for user_id in members:
            self.assertCountEqual(members[user_id], expected_properties)  # noqa: PT009

        # Check that users have correct roles
        # Honor should be only a student and have the enrollment mode set
        self.assertEqual(members[self.honor.id]['roles'], ['student'])  # noqa: PT009
        self.assertEqual(members[self.honor.id]['enrollment_mode'], 'audit')  # noqa: PT009
        # Instructor should have both roles and enrollment_mode set
        self.assertEqual(members[self.instructor.id]['roles'], ['student', 'instructor'])  # noqa: PT009
        self.assertEqual(members[self.instructor.id]['enrollment_mode'], 'audit')  # noqa: PT009
        # Staff should only have the staff role
        self.assertEqual(members[self.staff.id]['roles'], ['staff'])  # noqa: PT009
        self.assertEqual(members[self.staff.id]['enrollment_mode'], None)  # noqa: PT009

    def test_same_result_with_csa_or_enrollment(self):
        """
        Checks that the API returns the same result regardless if a user
        comes from CourseAccessRoles or CourseEnrollments table.
        """
        # Create new user
        user = TestGetCourseMembers.create_user('test_use', is_staff=True)

        # Attach with course enrollment
        enrollment = TestGetCourseMembers.create_enrollment(
            user=user,
            course_id=self.course.id
        )
        members_enrollments = get_course_members(self.course.id)
        enrollment.delete()

        # Attach with course enrollment
        enrollment = TestGetCourseMembers.create_courseaccessrole(
            user=user,
            course_id=self.course.id,
            role='staff',
        )
        members_courseaccessroles = get_course_members(self.course.id)

        # Check properties (except the ones that change depending on role)
        for item in ['id', 'username', 'email', 'name']:
            self.assertEqual(  # noqa: PT009
                members_courseaccessroles[user.id][item],
                members_enrollments[user.id][item]
            )

    def test_members_without_profile_have_an_empty_name(self):
        """
        Members without a profile are listed with an empty name, whether they come from an
        enrollment or from a course access role, and the other members are not affected.
        """
        enrolled = self.create_user('enrolled_no_profile', is_staff=False)
        team_member = self.create_user('team_no_profile', is_staff=False)
        self.create_enrollment(user=enrolled, course_id=self.course.id)
        self.create_courseaccessrole(user=team_member, course_id=self.course.id, role='staff')
        UserProfile.objects.filter(user__in=[enrolled, team_member]).delete()

        members = get_course_members(self.course.id)

        assert members[enrolled.id]['name'] == ''
        assert members[enrolled.id]['roles'] == ['student']
        assert members[team_member.id]['name'] == ''
        assert members[team_member.id]['roles'] == ['staff']
        assert members[self.honor.id]['name'] == self.honor.profile.name

    @override_settings(COURSE_MEMBER_API_ENROLLMENT_LIMIT=1)
    def test_course_members_fails_overlimit(self):
        """
        Check if trying to retrieve more than settings.COURSE_MEMBER_API_ENROLLMENT_LIMIT
        fails.
        """
        with self.assertRaises(OverEnrollmentLimitException):  # noqa: PT027
            get_course_members(self.course.id)


@ddt.ddt
class TestGetCourseMembersAuthz(AuthzTestMixin, CourseApiTestMixin, SharedModuleStoreTestCase):
    """
    Test get_course_members on courses with ``authz.enable_course_authoring`` on.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = cls.create_course()

    def setUp(self):
        super().setUp()
        self.user = self.create_user('member', is_staff=False)

    def test_enrolled_admin_has_both_roles(self):
        """An enrolled Course Admin is listed as a student and with the legacy Admin role."""
        self.create_enrollment(user=self.user, course_id=self.course.id)
        self.assign_authz_role(self.user, COURSE_ADMIN.external_key, self.course.id)

        assert get_course_members(self.course.id) == {
            self.user.id: {
                'id': self.user.id,
                'username': self.user.username,
                'email': self.user.email,
                'name': self.user.profile.name,
                'enrollment_mode': 'audit',
                'roles': ['student', 'instructor'],
            }
        }

    def test_staff_who_is_not_enrolled_is_listed(self):
        """Course Staff who are not enrolled are listed without an enrollment mode."""
        self.assign_authz_role(self.user, COURSE_STAFF.external_key, self.course.id)

        assert get_course_members(self.course.id) == {
            self.user.id: {
                'id': self.user.id,
                'username': self.user.username,
                'email': self.user.email,
                'name': self.user.profile.name,
                'enrollment_mode': None,
                'roles': ['staff'],
            }
        }

    def test_team_member_without_profile_has_an_empty_name(self):
        """An AuthZ team member without a profile is listed with an empty name."""
        self.assign_authz_role(self.user, COURSE_STAFF.external_key, self.course.id)
        UserProfile.objects.filter(user=self.user).delete()

        member = get_course_members(self.course.id)[self.user.id]

        assert member['name'] == ''
        assert member['roles'] == ['staff']

    def test_enrolled_learner_is_only_a_student(self):
        """A learner without AuthZ roles is only a student."""
        self.create_enrollment(user=self.user, course_id=self.course.id)

        assert get_course_members(self.course.id)[self.user.id]['roles'] == ['student']

    def assert_role_adds_nothing(self, role):
        """
        Check that the role changes nothing for an enrolled user, and doesn't list one who is not enrolled.
        """
        not_enrolled = self.create_user('not_enrolled', is_staff=False)
        self.create_enrollment(user=self.user, course_id=self.course.id)
        self.assign_authz_role(self.user, role, self.course.id)
        self.assign_authz_role(not_enrolled, role, self.course.id)

        members = get_course_members(self.course.id)

        assert members[self.user.id]['roles'] == ['student']
        assert not_enrolled.id not in members

    @ddt.data(COURSE_EDITOR.external_key, COURSE_AUDITOR.external_key)
    def test_roles_without_legacy_equivalent_are_left_out(self, role):
        """A predefined role without a legacy equivalent adds nothing."""
        self.assert_role_adds_nothing(role)

    def test_custom_roles_are_left_out(self):
        """A custom role adds nothing."""
        role = create_custom_role(
            display_name='Course Viewer',
            description='',
            scope_type=CourseOverviewData.NAMESPACE,
            permissions=[COURSES_VIEW_COURSE.identifier],
        )

        self.assert_role_adds_nothing(role.role_id)

    def test_organization_admin_is_not_listed(self):
        """A Course Admin of the whole organization is not a member of each of its courses."""
        org_scope = OrgCourseOverviewGlobData.build_external_key(self.course.id.org)
        self.assign_authz_role(self.user, COURSE_ADMIN.external_key, org_scope)

        assert self.user.id not in get_course_members(self.course.id)

    def test_remaining_legacy_roles_are_kept_without_duplicates(self):
        """Legacy rows still count, and a role held both ways is listed once."""
        self.create_courseaccessrole(user=self.user, course_id=self.course.id, role='staff')
        self.create_courseaccessrole(user=self.user, course_id=self.course.id, role='support')
        self.assign_authz_role(self.user, COURSE_STAFF.external_key, self.course.id)
        self.assign_authz_role(self.user, COURSE_ADMIN.external_key, self.course.id)

        roles = get_course_members(self.course.id)[self.user.id]['roles']

        assert sorted(roles) == ['instructor', 'staff', 'support']

    def test_authz_roles_are_ignored_when_the_flag_is_off(self):
        """With the flag off, only enrollments and legacy roles count."""
        legacy_staff = self.create_user('legacy_staff', is_staff=False)
        self.create_courseaccessrole(user=legacy_staff, course_id=self.course.id, role='staff')
        self.assign_authz_role(self.user, COURSE_ADMIN.external_key, self.course.id)
        self.set_authz_enabled(False)

        members = get_course_members(self.course.id)

        assert list(members) == [legacy_staff.id]
        assert members[legacy_staff.id]['roles'] == ['staff']


class TestGetCourseRunUrl(TestCase):
    """
    Tests of get_course_run_url.
    """
    def test_simple_lookup(self):
        request = Request(APIRequestFactory().get('/'))
        url = get_course_run_url(request, 'course-v1:org+course+run')
        assert url == 'http://learning-mfe/course/course-v1:org+course+run/home'
