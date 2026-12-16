"""
Tests for the helpers that gather the data shown on a learner's dashboard.
"""

from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import ddt
from django.conf import settings
from django.test.client import Client
from django.test.utils import override_settings
from milestones.tests.utils import MilestonesTestCaseMixin

from common.djangoapps.course_modes.models import CourseMode
from common.djangoapps.course_modes.tests.factories import CourseModeFactory
from common.djangoapps.entitlements.tests.factories import CourseEntitlementFactory
from common.djangoapps.student.models import CourseEnrollment, CourseEnrollmentAttribute
from common.djangoapps.student.roles import GlobalStaff
from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, UserFactory
from common.djangoapps.util.milestones_helpers import get_pre_requisite_courses_not_completed, set_prerequisite_courses
from lms.djangoapps.learner_home.enrollment_helpers import (
    complete_course_mode_info,
    credit_statuses,
    get_course_enrollments,
    get_filtered_course_entitlements,
)
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.credit import api as credit_api
from openedx.core.djangoapps.credit.models import CreditCourse, CreditProvider
from openedx.core.djangolib.testing.utils import skip_unless_lms
from xmodule.error_block import ErrorBlock  # pylint: disable=wrong-import-order
from xmodule.modulestore import ModuleStoreEnum  # pylint: disable=wrong-import-order
from xmodule.modulestore.django import modulestore  # pylint: disable=wrong-import-order
from xmodule.modulestore.tests.django_utils import (
    ModuleStoreTestCase,  # pylint: disable=wrong-import-order
)
from xmodule.modulestore.tests.factories import CourseFactory  # pylint: disable=wrong-import-order


class TestCourseListing(ModuleStoreTestCase, MilestonesTestCaseMixin):
    """
    Unit tests for getting the list of courses for a logged in user
    """
    ENABLED_SIGNALS = ['course_deleted']

    def setUp(self):
        """
        Add a student & teacher
        """
        super().setUp()

        self.student = UserFactory()
        self.teacher = UserFactory()
        GlobalStaff().add_users(self.teacher)
        self.client = Client()
        self.client.login(username=self.teacher.username, password='test')

    def _create_course_with_access_groups(self, course_location, metadata=None, default_store=None):
        """
        Create dummy course with 'CourseFactory' and enroll the student
        """
        metadata = {} if not metadata else metadata
        course = CourseFactory.create(
            org=course_location.org,
            number=course_location.course,
            run=course_location.run,
            metadata=metadata,
            default_store=default_store
        )

        CourseEnrollment.enroll(self.student, course.id)

        return course

    def tearDown(self):
        """
        Reverse the setup
        """
        self.client.logout()
        super().tearDown()

    @skip_unless_lms
    def test_get_course_list(self):
        """
        Test getting courses
        """
        course_location = self.store.make_course_key('Org1', 'Course1', 'Run1')
        self._create_course_with_access_groups(course_location)

        # get dashboard
        courses_list = list(get_course_enrollments(self.student, None, []))
        assert len(courses_list) == 1
        assert courses_list[0].course_id == course_location

        CourseEnrollment.unenroll(self.student, course_location)
        # get dashboard
        courses_list = list(get_course_enrollments(self.student, None, []))
        assert len(courses_list) == 0

    @skip_unless_lms
    def test_get_limited_number_of_courses_using_config(self):
        course_location = self.store.make_course_key('Org0', 'Course0', 'Run0')
        self._create_course_with_access_groups(course_location)

        course_location = self.store.make_course_key('Org1', 'Course1', 'Run1')
        self._create_course_with_access_groups(course_location)

        # get dashboard
        courses_list = list(get_course_enrollments(self.student, None, []))
        assert len(courses_list) == 2

        with self.settings(DASHBOARD_COURSE_LIMIT=1):
            course_limit = settings.DASHBOARD_COURSE_LIMIT
            courses_list = list(get_course_enrollments(self.student, None, [], course_limit))
            assert len(courses_list) == 1

    def test_errored_course_regular_access(self):
        """
        Test the course list for regular staff when get_course returns an ErrorBlock
        """
        store = modulestore()
        course_key = store.make_course_key('Org1', 'Course1', 'Run1')
        self._create_course_with_access_groups(course_key)

        with mock.patch(
            'xmodule.modulestore.split_mongo.runtime.SplitMongoKVS', mock.Mock(side_effect=Exception)
        ):
            assert isinstance(modulestore().get_course(course_key), ErrorBlock)

            # Invalidate (e.g., delete) the corresponding CourseOverview, forcing get_course to be called.
            CourseOverview.objects.filter(id=course_key).delete()

            courses_list = list(get_course_enrollments(self.student, None, []))
            assert not courses_list

    def test_course_listing_errored_deleted_courses(self):
        """
        Create good courses, courses that won't load, and deleted courses which still have
        roles. Test course listing.
        """
        store = modulestore()

        good_location = store.make_course_key('testOrg', 'testCourse', 'RunBabyRun')
        self._create_course_with_access_groups(good_location)

        course_location = store.make_course_key('testOrg', 'doomedCourse', 'RunBabyRun')
        self._create_course_with_access_groups(course_location)
        store.delete_course(course_location, ModuleStoreEnum.UserID.test)

        courses_list = list(get_course_enrollments(self.student, None, []))
        assert len(courses_list) == 1, courses_list
        assert courses_list[0].course_id == good_location

    @override_settings(ENABLE_PREREQUISITE_COURSES=True)
    def test_course_listing_has_pre_requisite_courses(self):
        """
        Creates four courses. Enroll test user in all courses
        Sets two of them as pre-requisites of another course.
        Checks course where pre-requisite course is set has appropriate info.
        """
        course_location2 = self.store.make_course_key('Org1', 'Course2', 'Run2')
        self._create_course_with_access_groups(course_location2)
        pre_requisite_course_location = self.store.make_course_key('Org1', 'Course3', 'Run3')
        self._create_course_with_access_groups(pre_requisite_course_location)
        pre_requisite_course_location2 = self.store.make_course_key('Org1', 'Course4', 'Run4')
        self._create_course_with_access_groups(pre_requisite_course_location2)
        # create a course with pre_requisite_courses
        pre_requisite_courses = [
            str(pre_requisite_course_location),
            str(pre_requisite_course_location2),
        ]
        course_location = self.store.make_course_key('Org1', 'Course1', 'Run1')
        self._create_course_with_access_groups(course_location, {
            'pre_requisite_courses': pre_requisite_courses
        })

        set_prerequisite_courses(course_location, pre_requisite_courses)
        # get dashboard
        course_enrollments = list(get_course_enrollments(self.student, None, []))
        courses_having_prerequisites = frozenset(
            enrollment.course_id for enrollment in course_enrollments
            if enrollment.course_overview.pre_requisite_courses
        )
        courses_requirements_not_met = get_pre_requisite_courses_not_completed(
            self.student,
            courses_having_prerequisites
        )
        assert len(courses_requirements_not_met[course_location]['courses']) == len(pre_requisite_courses)


@skip_unless_lms
@ddt.ddt
class TestCompleteCourseModeInfo(ModuleStoreTestCase):
    """
    Tests for complete_course_mode_info
    """

    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create()
        self.user = UserFactory.create()

    def test_course_mode_info(self):
        verified_mode = CourseModeFactory.create(
            course_id=self.course.id,
            mode_slug='verified',
            mode_display_name='Verified',
            expiration_datetime=datetime.now(ZoneInfo("UTC")) + timedelta(days=1)
        )
        enrollment = CourseEnrollment.enroll(self.user, self.course.id)
        course_mode_info = complete_course_mode_info(self.course.id, enrollment)
        assert course_mode_info['show_upsell']
        assert course_mode_info['days_for_upsell'] == 1

        verified_mode.expiration_datetime = datetime.now(ZoneInfo("UTC")) + timedelta(days=-1)
        verified_mode.save()
        course_mode_info = complete_course_mode_info(self.course.id, enrollment)
        assert not course_mode_info['show_upsell']
        assert course_mode_info['days_for_upsell'] is None

    def test_course_mode_info_with_honor_enrollment(self):
        """It will be true only if enrollment mode is honor and course has verified mode."""
        course_mode_info = self._enrollment_with_complete_course('honor')
        assert course_mode_info['show_upsell']
        assert course_mode_info['days_for_upsell'] == 1

    @ddt.data('verified', 'credit')
    def test_course_mode_info_with_different_enrollments(self, enrollment_mode):
        """If user enrollment mode is either verified or credit then show_upsell
        will be always false.
        """
        course_mode_info = self._enrollment_with_complete_course(enrollment_mode)
        assert not course_mode_info['show_upsell']
        assert course_mode_info['days_for_upsell'] is None

    def _enrollment_with_complete_course(self, enrollment_mode):
        """"Dry method for course enrollment."""
        CourseModeFactory.create(
            course_id=self.course.id,
            mode_slug='verified',
            mode_display_name='Verified',
            expiration_datetime=datetime.now(ZoneInfo("UTC")) + timedelta(days=1)
        )
        enrollment = CourseEnrollment.enroll(self.user, self.course.id, mode=enrollment_mode)
        return complete_course_mode_info(self.course.id, enrollment)


@skip_unless_lms
class TestGetFilteredCourseEntitlements(ModuleStoreTestCase):
    """
    Tests for get_filtered_course_entitlements
    """
    MODULE = 'lms.djangoapps.learner_home.enrollment_helpers'
    SESSION = {'key': 'course-v1:FakeOrg+FA1+2017', 'type': 'verified'}

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create()
        self.entitlement = CourseEntitlementFactory.create(user=self.user)

    def _get_entitlements(self, org_whitelist=None, org_blacklist=None, sessions=None, pseudo_session=None):
        """
        Call the helper with the catalog lookups mocked.
        """
        with mock.patch(f'{self.MODULE}.get_visible_sessions_for_entitlement', return_value=sessions or []):
            with mock.patch(f'{self.MODULE}.get_pseudo_session_for_entitlement', return_value=pseudo_session):
                return get_filtered_course_entitlements(self.user, org_whitelist, org_blacklist)

    def test_unfulfilled_entitlement_with_sessions(self):
        uuid = str(self.entitlement.uuid)
        assert self._get_entitlements(sessions=[self.SESSION], pseudo_session=self.SESSION) == (
            [self.entitlement], {uuid: [self.SESSION]}, {uuid: self.SESSION}
        )

    def test_unfulfilled_entitlement_without_sessions(self):
        uuid = str(self.entitlement.uuid)
        assert self._get_entitlements(pseudo_session=self.SESSION) == (
            [self.entitlement], {uuid: []}, {uuid: self.SESSION}
        )

    def test_entitlement_without_any_course_run_is_excluded(self):
        entitlements, available_sessions, __ = self._get_entitlements()
        assert not entitlements
        assert not available_sessions

    def test_org_filters(self):
        kwargs = {'sessions': [self.SESSION], 'pseudo_session': self.SESSION}
        assert self._get_entitlements(org_whitelist=['FakeOrg'], **kwargs)[0] == [self.entitlement]
        assert not self._get_entitlements(org_whitelist=['OtherOrg'], **kwargs)[0]
        assert not self._get_entitlements(org_blacklist=['FakeOrg'], **kwargs)[0]
        assert self._get_entitlements(org_blacklist=['OtherOrg'], **kwargs)[0] == [self.entitlement]


@skip_unless_lms
@override_settings(
    CREDIT_PROVIDER_SECRET_KEYS={'hogwarts': '931433d583c84ca7ba41784bad3232e6'},
    ENABLE_CREDIT_ELIGIBILITY=True,
)
class TestCreditStatuses(ModuleStoreTestCase):
    """
    Tests for credit_statuses
    """
    PROVIDER_ID = 'hogwarts'
    PROVIDER_NAME = 'Hogwarts School of Witchcraft and Wizardry'
    PROVIDER_STATUS_URL = 'http://credit.example.com/status'

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create()
        self.course = CourseFactory.create()
        CreditCourse.objects.create(course_key=self.course.id, enabled=True)
        CreditProvider.objects.create(
            provider_id=self.PROVIDER_ID,
            display_name=self.PROVIDER_NAME,
            provider_status_url=self.PROVIDER_STATUS_URL,
            enable_integration=True,
        )
        credit_api.set_credit_requirements(self.course.id, [{
            'namespace': 'grade',
            'name': 'grade',
            'display_name': 'Final Grade',
            'criteria': {'min_grade': 0.8},
        }])
        self.enrollment = CourseEnrollmentFactory(user=self.user, course_id=self.course.id, mode=CourseMode.VERIFIED)

    def _make_eligible(self):
        """Make the user eligible for credit in the course."""
        credit_api.set_credit_requirement_status(
            self.user, self.course.id, 'grade', 'grade', status='satisfied', reason={'final_grade': 0.95}
        )

    def _purchase_credit(self):
        """Move the user to the credit mode, recording the provider."""
        self.enrollment.mode = CourseMode.CREDIT_MODE
        self.enrollment.save()
        CourseEnrollmentAttribute.objects.create(
            enrollment=self.enrollment, namespace='credit', name='provider_id', value=self.PROVIDER_ID
        )

    def _status(self):
        """Return the credit status for the course."""
        return credit_statuses(self.user, [self.enrollment])[self.course.id]

    def test_not_eligible(self):
        assert not credit_statuses(self.user, [self.enrollment])

    def test_feature_disabled(self):
        self._make_eligible()
        with override_settings(ENABLE_CREDIT_ELIGIBILITY=False):
            assert not credit_statuses(self.user, [self.enrollment])

    def test_eligible(self):
        self._make_eligible()
        status = self._status()
        assert status['eligible']
        assert not status['purchased']
        assert not status['error']
        assert status['provider_id'] is None
        assert status['request_status'] is None
        assert status['credit_btn_href'].endswith(f'/credit/checkout/{self.course.id}/')

    def test_purchased_and_requested(self):
        self._make_eligible()
        self._purchase_credit()
        status = self._status()
        assert status['purchased']
        assert not status['error']
        assert status['provider_id'] == self.PROVIDER_ID
        assert status['provider_name'] == self.PROVIDER_NAME
        assert status['provider_status_url'] == self.PROVIDER_STATUS_URL
        assert status['request_status'] is None

        request = credit_api.create_credit_request(self.course.id, self.PROVIDER_ID, self.user.username)
        assert self._status()['request_status'] == 'pending'

        credit_api.update_credit_request_status(
            request['parameters']['request_uuid'], self.PROVIDER_ID, 'approved'
        )
        assert self._status()['request_status'] == 'approved'

    def test_purchased_without_provider_is_an_error(self):
        self._make_eligible()
        self._purchase_credit()
        CourseEnrollmentAttribute.objects.all().delete()
        assert self._status()['error']
