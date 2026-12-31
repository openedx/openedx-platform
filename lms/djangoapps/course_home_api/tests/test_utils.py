""" Tests for course home api utils """

from contextlib import contextmanager
from unittest import mock

import ddt
import pytest
from ccx_keys.locator import CCXLocator
from django.contrib.sessions.backends.base import SessionBase
from django.http import Http404
from django.test import RequestFactory
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.test import force_authenticate

from common.djangoapps.student.models import CourseEnrollment
from common.djangoapps.student.roles import CourseCcxCoachRole, CourseStaffRole
from common.djangoapps.student.tests.factories import TEST_PASSWORD, UserFactory
from lms.djangoapps.ccx.tests.factories import CcxFactory
from lms.djangoapps.course_home_api.utils import get_course_or_403, get_student_user, resolve_course_learner
from lms.djangoapps.courseware.access_response import AccessError
from lms.djangoapps.courseware.exceptions import CourseAccessRedirect
from lms.djangoapps.courseware.masquerade import MASQUERADE_DATA_KEY, MASQUERADE_SETTINGS_KEY, CourseMasquerade
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory


def make_drf_request(user):
    """
    Build the DRF ``Request`` openedx-core's views pass to the resolver, authenticated as ``user``.

    The session is a ``SessionBase``, not a dict: ``setup_masquerade`` sets ``session.modified`` when it
    drops a masquerade whose learner has since unenrolled.
    """
    http_request = RequestFactory().get('/')
    http_request.session = SessionBase()
    force_authenticate(http_request, user=user)
    return Request(http_request)


def make_ccx(course_key, coach):
    """ Create a CCX of the course, make ``coach`` its coach, and return the CCX's course key """
    ccx = CcxFactory(course_id=course_key, coach=coach)
    ccx_key = CCXLocator.from_course_locator(course_key, str(ccx.id))
    CourseCcxCoachRole(ccx_key).add_users(coach)
    return ccx_key


class GetCourseOr403Test(ModuleStoreTestCase):
    """ Tests for get_course_or_403 """

    @contextmanager
    def mock_get_course(self, *args, **kwargs):
        """ Mock base_get_course_with_access helper """
        with mock.patch(
            'lms.djangoapps.course_home_api.utils.base_get_course_with_access',
            *args,
            **kwargs
        ) as mock_get:
            yield mock_get

    def test_no_exception(self):
        """ If no exception is raised we should return the return of get_course_with_access """
        expected_return = mock.Mock()
        with self.mock_get_course(return_value=expected_return):
            assert get_course_or_403() == expected_return

    def test_redirect(self):
        """ Test for behavior when get_course_with_access raises a redirect error """
        expected_url = "www.testError.access/redirect.php?work=yes"
        mock_access_error = AccessError('code', 'dev_msg', 'usr_msg')
        mock_course_access_redirect = CourseAccessRedirect(expected_url, mock_access_error)

        with self.mock_get_course(side_effect=mock_course_access_redirect):
            try:
                get_course_or_403()
                self.fail('Call to get_course_or_403 should raise exception')
            except PermissionDenied as e:
                assert str(e.detail) == mock_access_error.user_message  # noqa: PT017
                assert e.detail.code == mock_access_error.error_code  # noqa: PT017

    def test_other_exception(self):
        """ Any other exception should not be caught """
        class MyException(Exception):
            pass

        with self.mock_get_course(side_effect=MyException()):
            with self.assertRaises(MyException):  # noqa: PT027
                get_course_or_403()


@ddt.ddt
class GetStudentUserTest(ModuleStoreTestCase):
    """ Tests for get_student_user """

    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create()
        self.requester = UserFactory()
        self.other_user = UserFactory()

    def make_request(self):
        """ Build a request for the requester """
        return make_drf_request(self.requester)

    @ddt.data(int, str)
    def test_self_when_student_id_is_requester_id(self, id_type):
        request = self.make_request()
        assert get_student_user(request, self.course.id, id_type(self.requester.id), False) == self.requester

    @ddt.data('not-an-id', '')
    def test_non_integer_string_is_404(self, student_id):
        request = self.make_request()
        with pytest.raises(Http404) as exc_info:
            get_student_user(request, self.course.id, student_id, True)
        assert exc_info.value.args == ()

    def test_ccx_coach_gets_other_user(self):
        ccx_key = make_ccx(self.course.id, self.requester)
        request = self.make_request()
        assert get_student_user(request, ccx_key, self.other_user.id, False) == self.other_user


@ddt.ddt
class ResolveCourseLearnerTest(ModuleStoreTestCase):
    """ Tests for resolve_course_learner """

    def setUp(self):
        super().setUp()
        self.course = CourseFactory.create()
        self.other_course = CourseFactory.create()
        self.requester = UserFactory()
        self.learner = UserFactory()

    def make_request(self, user=None):
        """ Build a DRF request for the given user (default: the requester) """
        return make_drf_request(user or self.requester)

    def make_staff_requester(self):
        """ Make the requester staff of the course, without enrolling them """
        CourseStaffRole(self.course.id).add_users(self.requester)

    def masquerade_as(self, request, **kwargs):
        """ Start a masquerade for the course on the request's session """
        request.session[MASQUERADE_SETTINGS_KEY] = {
            self.course.id: CourseMasquerade(self.course.id, **kwargs),
        }

    def assert_bare_404(self, request, learner_id):
        """ Assert that resolving ``learner_id`` raises ``Http404`` with no message """
        with pytest.raises(Http404) as exc_info:
            resolve_course_learner(request, self.course.id, learner_id)
        assert exc_info.value.args == ()

    @ddt.data(False, True)
    def test_enrolled_learner_resolves_to_self(self, names_own_id):
        CourseEnrollment.enroll(self.requester, self.course.id)
        learner_id = self.requester.id if names_own_id else None
        assert resolve_course_learner(self.make_request(), self.course.id, learner_id) == self.requester

    @ddt.data(False, True)
    def test_staff_naming_learner(self, has_since_unenrolled):
        self.make_staff_requester()
        CourseEnrollment.enroll(self.learner, self.course.id)
        if has_since_unenrolled:
            CourseEnrollment.unenroll(self.learner, self.course.id)
        assert resolve_course_learner(self.make_request(), self.course.id, self.learner.id) == self.learner

    def test_staff_masquerading_as_enrolled_learner(self):
        self.make_staff_requester()
        CourseEnrollment.enroll(self.learner, self.course.id)
        request = self.make_request()
        self.masquerade_as(request, user_name=self.learner.username)
        assert resolve_course_learner(request, self.course.id, None) == self.learner

    def test_staff_masquerading_as_learner_naming_own_id_gets_that_learner(self):
        self.make_staff_requester()
        CourseEnrollment.enroll(self.learner, self.course.id)
        request = self.make_request()
        self.masquerade_as(request, user_name=self.learner.username)
        assert resolve_course_learner(request, self.course.id, self.requester.id) == self.learner

    def test_non_staff_with_stale_masquerade_resolves_to_requester(self):
        # A requester who lost their staff role can still hold a masquerade in the session. Only the
        # requester's staff access, computed before masquerading, keeps that session from being honored.
        CourseEnrollment.enroll(self.requester, self.course.id)
        CourseEnrollment.enroll(self.learner, self.course.id)
        request = self.make_request()
        self.masquerade_as(request, user_name=self.learner.username)
        assert resolve_course_learner(request, self.course.id, None) == self.requester

    @ddt.data(
        {'role': 'student'},
        {'role': 'student', 'user_partition_id': 50, 'group_id': 1},
    )
    def test_staff_masquerading_without_a_specific_learner_resolves_to_requester(self, masquerade):
        # The requester is not enrolled: the enrollment refusal must not apply to staff.
        self.make_staff_requester()
        assert not CourseEnrollment.is_enrolled(self.requester, self.course.id)
        request = self.make_request()
        self.masquerade_as(request, **masquerade)
        assert resolve_course_learner(request, self.course.id, None) == self.requester

    def test_staff_masquerading_as_since_unenrolled_learner_resolves_to_requester(self):
        self.make_staff_requester()
        CourseEnrollment.enroll(self.learner, self.course.id)
        request = self.make_request()
        self.masquerade_as(request, user_name=self.learner.username)
        CourseEnrollment.unenroll(self.learner, self.course.id)
        assert resolve_course_learner(request, self.course.id, None) == self.requester

    def test_staff_request_clears_masquerade_field_data(self):
        self.make_staff_requester()
        request = self.make_request()
        request.session[MASQUERADE_DATA_KEY] = {'field': 'written while masquerading'}
        resolve_course_learner(request, self.course.id, None)
        assert MASQUERADE_DATA_KEY not in request.session

    def test_forbidden_and_unknown_ids_get_identical_responses(self):
        CourseEnrollment.enroll(self.requester, self.course.id)
        CourseEnrollment.enroll(self.learner, self.course.id)
        staff = UserFactory()
        CourseStaffRole(self.course.id).add_users(staff)
        with pytest.raises(Http404) as forbidden:
            resolve_course_learner(self.make_request(), self.course.id, self.learner.id)
        with pytest.raises(Http404) as unknown_for_non_staff:
            resolve_course_learner(self.make_request(), self.course.id, 99999999)
        # Staff are not refused by the visibility check, so this reaches the user lookup.
        with pytest.raises(Http404) as unknown_for_staff:
            resolve_course_learner(self.make_request(staff), self.course.id, 99999999)
        assert type(forbidden.value) is type(unknown_for_non_staff.value) is type(unknown_for_staff.value)
        assert forbidden.value.args == unknown_for_non_staff.value.args == unknown_for_staff.value.args == ()

    def test_staff_of_another_course_naming_learner_is_bare_404(self):
        CourseStaffRole(self.other_course.id).add_users(self.requester)
        CourseEnrollment.enroll(self.learner, self.course.id)
        self.assert_bare_404(self.make_request(), self.learner.id)

    @ddt.data(
        # (was enrolled before, names own id)
        (False, False),
        (False, True),
        (True, False),
        (True, True),
    )
    @ddt.unpack
    def test_requester_without_active_enrollment_is_denied(self, was_enrolled, names_own_id):
        if was_enrolled:
            CourseEnrollment.enroll(self.requester, self.course.id)
            CourseEnrollment.unenroll(self.requester, self.course.id)
        learner_id = self.requester.id if names_own_id else None
        with pytest.raises(PermissionDenied):
            resolve_course_learner(self.make_request(), self.course.id, learner_id)

    @ddt.data(True, False)
    def test_learner_id_zero_is_bare_404(self, is_staff):
        """ An id of 0 is another user's id, not a missing id, so it gets the same 404 as any unknown user. """
        CourseEnrollment.enroll(self.requester, self.course.id)
        if is_staff:
            self.make_staff_requester()
        self.assert_bare_404(self.make_request(), 0)

    def test_unenrolled_non_staff_naming_enrolled_learner_is_404_not_403(self):
        CourseEnrollment.enroll(self.learner, self.course.id)
        self.assert_bare_404(self.make_request(), self.learner.id)

    def test_ccx_coach_naming_unenrolled_learner_is_denied(self):
        # The requester is enrolled, so only a check of the resolved learner's enrollment raises.
        ccx_key = make_ccx(self.course.id, self.requester)
        CourseEnrollment.enroll(self.requester, ccx_key)
        with pytest.raises(PermissionDenied):
            resolve_course_learner(self.make_request(), ccx_key, self.learner.id)

    def test_resolver_is_registered_with_openedx_core(self):
        """
        Course staff can read another learner's competency statuses over HTTP. openedx-core's default
        resolver answers 404 there, so a 200 shows that the LMS registered its own resolver.
        """
        self.make_staff_requester()
        assert self.client.login(username=self.requester.username, password=TEST_PASSWORD)
        response = self.client.get(
            f'/api/cbe/v1/courses/{self.course.id}/competency-statuses/?learner_id={self.learner.id}'
        )
        assert response.status_code == 200
