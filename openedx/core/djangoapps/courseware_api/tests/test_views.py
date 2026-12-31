"""
Tests for courseware API
"""

from datetime import datetime, timedelta
from typing import Optional
from unittest import mock
from urllib.parse import urlencode

import ddt
from completion.test_utils import CompletionWaffleTestMixin, submit_completions_for_testing
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.test.client import RequestFactory
from django.urls import reverse
from edx_django_utils.cache import TieredCache
from edx_toggles.toggles.testutils import override_waffle_flag, override_waffle_switch
from openedx_filters import PipelineStep
from openedx_filters.learning.filters import VerticalBlockChildRenderStarted
from xblock_problem.capa.testing.response_xml_factory import OptionResponseXMLFactory

from common.djangoapps.course_modes.models import CourseMode
from common.djangoapps.course_modes.tests.factories import CourseModeFactory
from common.djangoapps.student.models import CourseEnrollment, CourseEnrollmentCelebration
from common.djangoapps.student.roles import CourseInstructorRole
from common.djangoapps.student.tests.factories import CourseEnrollmentCelebrationFactory, UserFactory
from lms.djangoapps.certificates.api import get_certificate_url
from lms.djangoapps.certificates.tests.factories import (
    GeneratedCertificateFactory,
    LinkedInAddToProfileConfigurationFactory,
)
from lms.djangoapps.courseware.access_utils import ACCESS_DENIED, ACCESS_GRANTED
from lms.djangoapps.courseware.models import LastSeenCoursewareTimezone
from lms.djangoapps.courseware.tabs import ExternalLinkCourseTab
from lms.djangoapps.courseware.tests.helpers import MasqueradeMixin
from lms.djangoapps.courseware.toggles import (
    COURSEWARE_MFE_MILESTONES_STREAK_DISCOUNT,
    COURSEWARE_MICROFRONTEND_PROGRESS_MILESTONES,
    COURSEWARE_MICROFRONTEND_PROGRESS_MILESTONES_STREAK_CELEBRATION,
)
from lms.djangoapps.verify_student.services import IDVerificationService
from openedx.core.djangoapps.agreements.api import create_integrity_signature
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangolib.testing.utils import skip_unless_lms
from openedx.core.lib.jwt import create_jwt
from openedx.core.lib.url_utils import quote_slashes
from openedx.features.course_experience.waffle import ENABLE_COURSE_ABOUT_SIDEBAR_HTML
from xmodule.data import CertificatesDisplayBehaviors
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.split_mongo.mongo_connection import MongoPersistenceBackend
from xmodule.modulestore.tests.django_utils import SharedModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory, ToyCourseFactory
from xmodule.partitions.partitions import ENROLLMENT_TRACK_PARTITION_ID
from xmodule.vertical_block import VerticalBlock

User = get_user_model()

_NEXT_WEEK = datetime.now() + timedelta(days=7)


@skip_unless_lms
class BaseCoursewareTests(SharedModuleStoreTestCase):
    """
    Base class for courseware API tests
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.store = modulestore()
        cls.course = ToyCourseFactory.create(
            end=datetime(2028, 1, 1, 1, 1, 1),
            enrollment_start=datetime(2020, 1, 1, 1, 1, 1),
            enrollment_end=datetime(2028, 1, 1, 1, 1, 1),
            emit_signals=True,
            modulestore=cls.store,
            certificate_available_date=_NEXT_WEEK,
            certificates_display_behavior=CertificatesDisplayBehaviors.END_WITH_DATE
        )
        cls.chapter = BlockFactory(parent=cls.course, category='chapter')
        cls.sequence = BlockFactory(parent=cls.chapter, category='sequential', display_name='sequence')
        cls.unit = BlockFactory.create(parent=cls.sequence, category='vertical', display_name="Vertical")

        cls.user = UserFactory(
            username='student',
            email='user@example.com',
            password='foo',
            is_staff=False
        )
        cls.instructor = UserFactory(
            username='instructor',
            email='instructor@example.com',
            password='foo',
            is_staff=False
        )
        CourseInstructorRole(cls.course.id).add_users(cls.instructor)
        cls.url = f'/api/courseware/course/{cls.course.id}'

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.store.delete_course(cls.course.id, cls.user.id)

    def setUp(self):
        super().setUp()
        self.client.login(username=self.user.username, password='foo')


@ddt.ddt
@override_waffle_flag(COURSEWARE_MICROFRONTEND_PROGRESS_MILESTONES, active=True)
@override_waffle_flag(COURSEWARE_MICROFRONTEND_PROGRESS_MILESTONES_STREAK_CELEBRATION, active=True)
@skip_unless_lms
class CourseApiTestViews(BaseCoursewareTests, MasqueradeMixin):
    """
    Tests for the courseware REST API
    """
    @classmethod
    def setUpClass(cls):
        BaseCoursewareTests.setUpClass()
        cls.course.tabs.append(ExternalLinkCourseTab.load('external_link', name='Zombo', link='http://zombo.com'))
        cls.course.tabs.append(
            ExternalLinkCourseTab.load('external_link', name='Hidden', link='http://hidden.com', is_hidden=True)
        )
        cls.store.update_item(cls.course, cls.user.id)
        LinkedInAddToProfileConfigurationFactory.create()
        CourseModeFactory(course_id=cls.course.id, mode_slug=CourseMode.AUDIT)
        CourseModeFactory(
            course_id=cls.course.id,
            mode_slug=CourseMode.VERIFIED,
            expiration_datetime=datetime(3028, 1, 1),
            min_price=149,
            sku='ABCD1234',
        )

    @ddt.data(
        (True, 'audit'),
        (True, 'verified'),
    )
    @ddt.unpack
    @override_settings(CERTIFICATES_HTML_VIEW=True)
    def test_enrolled_course_metadata(self, logged_in, enrollment_mode):
        check_public_access = mock.Mock()
        check_public_access.return_value = ACCESS_DENIED
        with mock.patch('lms.djangoapps.courseware.access_utils.check_public_access', check_public_access):
            if not logged_in:
                self.client.logout()
            if enrollment_mode == 'verified':
                cert = GeneratedCertificateFactory.create(
                    user=self.user,
                    course_id=self.course.id,
                    status='downloadable',
                    mode='verified',
                )
            if enrollment_mode:
                CourseEnrollment.enroll(self.user, self.course.id, enrollment_mode)

            response = self.client.get(self.url)
            assert response.status_code == 200

            enrollment = response.data['enrollment']
            assert enrollment_mode == enrollment['mode']
            assert enrollment['is_active']

            assert not response.data['user_has_passing_grade']
            assert response.data['celebrations']['first_section']
            assert not response.data['celebrations']['weekly_goal']

            # This import errors in cms if it is imported at the top level
            from lms.djangoapps.course_goals.api import get_course_goal
            selected_goal = get_course_goal(self.user, self.course.id)
            if selected_goal:
                assert response.data['course_goals']['selected_goal'] == {
                    'days_per_week': selected_goal.days_per_week,
                    'subscribed_to_reminders': selected_goal.subscribed_to_reminders,
                }

            if enrollment_mode == 'audit':
                assert response.data['verify_identity_url'] is None
                assert response.data['verification_status'] == 'none'
                assert response.data['linkedin_add_to_profile_url'] is None
            else:
                assert response.data['certificate_data']['cert_status'] == 'earned_but_not_available'
                expected_verify_identity_url = IDVerificationService.get_verify_location(
                    course_id=self.course.id
                )
                # The response contains an absolute URL so this is only checking the path of the final
                assert expected_verify_identity_url in response.data['verify_identity_url']
                assert response.data['verification_status'] == 'none'

                request = RequestFactory().request()
                cert_url = get_certificate_url(course_id=self.course.id, uuid=cert.verify_uuid)
                linkedin_url_params = {
                    'name': '{platform_name} Verified Certificate for {course_name}'.format(  # noqa: UP032
                        platform_name=settings.PLATFORM_NAME, course_name=self.course.display_name,
                    ),
                    'certUrl': request.build_absolute_uri(cert_url),
                    # default value from the LinkedInAddToProfileConfigurationFactory company_identifier
                    'organizationId': 1337,
                    'certId': cert.verify_uuid,
                    'issueYear': cert.created_date.year,
                    'issueMonth': cert.created_date.month,
                }
                expected_linkedin_url = (
                    'https://www.linkedin.com/profile/add?startTask=CERTIFICATION_NAME&{params}'.format(  # noqa: UP032
                        params=urlencode(linkedin_url_params)
                    )
                )
                assert response.data['linkedin_add_to_profile_url'] == expected_linkedin_url

    @ddt.data(
        (True, ACCESS_DENIED),
        (False, ACCESS_DENIED),
        (False, ACCESS_GRANTED),
    )
    @ddt.unpack
    @override_settings(CERTIFICATES_HTML_VIEW=True)
    def test_unenrolled_course_metadata(self, logged_in, enable_anonymous):
        check_public_access = mock.Mock()
        check_public_access.return_value = enable_anonymous
        with mock.patch('lms.djangoapps.courseware.access_utils.check_public_access', check_public_access):
            if not logged_in:
                self.client.logout()

            response = self.client.get(self.url)
            assert response.status_code == 200

            if enable_anonymous and not logged_in:
                # multiple checks use this handler
                assert response.data['enrollment']['mode'] is None
                assert response.data['course_goals']['selected_goal'] is None
                assert response.data['course_goals']['weekly_learning_goal_enabled'] is False

    @ddt.data(
        # Who has access to MFE courseware?
        {
            # Enrolled learners should have access.
            "mfe_is_visible": True,
            "username": "student",
            "enroll_user": True,
            "masquerade_role": None,
        },
        {
            # Un-enrolled learners should NOT have access.
            "mfe_is_visible": True,
            "username": "student",
            "enroll_user": False,
            "masquerade_role": None,
        },
        {
            # Un-enrolled instructors should have access.
            "mfe_is_visible": True,
            "username": "instructor",
            "enroll_user": False,
            "masquerade_role": None,
        },
        {
            # Un-enrolled instructors masquerading as students should have access.
            "mfe_is_visible": True,
            "username": "instructor",
            "enroll_user": False,
            "masquerade_role": "student",
        },
        {
            # If MFE is not visible, enrolled learners shouldn't have access.
            "mfe_is_visible": False,
            "username": "student",
            "enroll_user": True,
            "masquerade_role": None,
        },
        {
            # If MFE is not visible, instructors shouldn't have access.
            "mfe_is_visible": False,
            "username": "instructor",
            "enroll_user": False,
            "masquerade_role": None,
        },
        {
            # If MFE is not visible, masquerading instructors shouldn't have access.
            "mfe_is_visible": False,
            "username": "instructor",
            "enroll_user": False,
            "masquerade_role": "student",
        },
    )
    @ddt.unpack
    def test_course_access(
            self,
            mfe_is_visible: bool,
            username: str,
            enroll_user: bool,
            masquerade_role: Optional[str],  # noqa: UP045
    ):
        """
        Test that course_access is calculated correctly based on
        access to MFE and access to the course itself.
        """
        user = User.objects.get(username=username)
        if enroll_user:
            CourseEnrollment.enroll(user, self.course.id, 'audit')

        self.client.login(username=user, password='foo')
        if masquerade_role:
            self.update_masquerade(role=masquerade_role)

        response = self.client.get(self.url)

        assert response.status_code == 200

    @ddt.data((True, 0.75), (False, 0.0))
    @ddt.unpack
    def test_entrance_exam_score(self, has_entrance_exam, expected_score):
        """ Test that the entrance exam score is only computed for a course with an entrance exam """
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        views = 'openedx.core.djangoapps.courseware_api.views'
        with (
            mock.patch(f'{views}.course_has_entrance_exam', return_value=has_entrance_exam),
            mock.patch(f'{views}.get_entrance_exam_score', return_value=0.75) as get_score,
        ):
            response = self.client.get(self.url)

        assert response.status_code == 200
        assert response.data['entrance_exam_data']['entrance_exam_enabled'] is has_entrance_exam
        assert response.data['entrance_exam_data']['entrance_exam_current_score'] == expected_score
        assert get_score.called is has_entrance_exam

    def test_loads_course_structure_once(self):
        """ Test that the fields of the response share one copy of the course structure """
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        with mock.patch.object(
            MongoPersistenceBackend,
            'get_structure',
            autospec=True,
            side_effect=MongoPersistenceBackend.get_structure,
        ) as get_structure:
            response = self.client.get(self.url)

        assert response.status_code == 200
        assert get_structure.call_count == 1

    def test_streak_data_in_response(self):
        """ Test that metadata endpoint returns data for the streak celebration """
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        with override_waffle_flag(COURSEWARE_MFE_MILESTONES_STREAK_DISCOUNT, active=True):
            UPDATE_MTHD_NAME = 'common.djangoapps.student.models.user.UserCelebration.perform_streak_updates'
            with mock.patch(UPDATE_MTHD_NAME, return_value=3):
                response = self.client.get(self.url, content_type='application/json')
                celebrations = response.json()['celebrations']
                assert celebrations['streak_length_to_celebrate'] == 3
                assert celebrations['streak_discount_enabled'] is True

    def test_streak_segment_suppressed_for_unverified(self):
        """ Test that metadata endpoint does not return a discount and signal is not sent if flag is not set """
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        with override_waffle_flag(COURSEWARE_MFE_MILESTONES_STREAK_DISCOUNT, active=False):
            UPDATE_MTHD_NAME = 'common.djangoapps.student.models.user.UserCelebration.perform_streak_updates'
            with mock.patch(UPDATE_MTHD_NAME, return_value=3):
                response = self.client.get(self.url, content_type='application/json')
                celebrations = response.json()['celebrations']
                assert celebrations['streak_length_to_celebrate'] == 3
                assert celebrations['streak_discount_enabled'] is False

    @ddt.data(
        (None, False, False, False),
        ('verified', False, False, True),
        ('masters', False, False, False),
        ('audit', False, False, False),
        ('verified', False, True, False),
        ('masters', False, True, False),
        ('verified', True, False, True),
        ('audit', True, False, False),
    )
    @ddt.unpack
    @override_settings(ENABLE_INTEGRITY_SIGNATURE=True)
    def test_user_needs_integrity_signature(
        self, enrollment_mode, is_staff, has_integrity_signature, needs_integrity_signature,
    ):
        """
        Test that the correct value is returned if the user needs to sign the integrity agreement for the course.
        """
        if is_staff:
            self.user.is_staff = True
            self.user.save()
        if enrollment_mode:
            CourseEnrollment.enroll(self.user, self.course.id, enrollment_mode)
        if has_integrity_signature:
            create_integrity_signature(self.user.username, str(self.course.id))
        response = self.client.get(self.url)
        assert response.status_code == 200
        courseware_data = response.json()
        assert 'is_integrity_signature_enabled' in courseware_data
        assert courseware_data['is_integrity_signature_enabled'] is True
        assert 'user_needs_integrity_signature' in courseware_data
        assert courseware_data['user_needs_integrity_signature'] == needs_integrity_signature

    def test_set_last_seen_courseware_timezone_no_integrity_error(self):
        # Previously this function was trying to create duplicate records
        # that would bump into a uniqueness constraint causing an integrity error
        self.client.get(self.url, {'browser_timezone': 'America/New_York'})
        TieredCache.dangerous_clear_all_tiers()
        self.client.get(self.url, {'browser_timezone': 'Asia/Tokyo'})
        assert len(LastSeenCoursewareTimezone.objects.filter()) == 1

    @ddt.data(
        (1, False),
        (2, True),
        (3, True),
    )
    @ddt.unpack
    @override_settings(ENABLE_INTEGRITY_SIGNATURE=True)
    def test_course_staff_masquerade(self, masquerade_group_id, needs_signature):
        self.user.is_staff = True
        self.user.save()
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        masquerade_config = {
            'role': 'student',
            'user_partition_id': ENROLLMENT_TRACK_PARTITION_ID,
            'group_id': masquerade_group_id
        }
        self.update_masquerade(**masquerade_config)
        response = self.client.get(self.url)
        assert response.status_code == 200
        courseware_data = response.json()
        assert 'is_integrity_signature_enabled' in courseware_data
        assert courseware_data['is_integrity_signature_enabled'] is True
        assert 'user_needs_integrity_signature' in courseware_data
        assert courseware_data['user_needs_integrity_signature'] == needs_signature

    @ddt.data(
        ('audit', False),
        ('honor', False),
        ('verified', True),
        ('masters', True),
        ('professional', True),
        ('no-id-professional', True),
        ('executive-education', True),
        ('credit', True),
    )
    @ddt.unpack
    @override_settings(DISABLE_HONOR_CERTIFICATES=True)
    def test_can_access_proctored_exams(self, mode, result):
        CourseEnrollment.enroll(self.user, self.course.id, mode)
        response = self.client.get(self.url)
        assert response.status_code == 200
        courseware_data = response.json()
        assert 'can_access_proctored_exams' in courseware_data
        assert courseware_data['can_access_proctored_exams'] == result

    @ddt.data(
        (1, False),
        (2, True),
        (3, True),
    )
    @ddt.unpack
    @override_settings(DISABLE_HONOR_CERTIFICATES=True)
    def test_can_access_proctored_exams_masquerading(self, masquerade_group_id, result):
        self.user.is_staff = True
        self.user.save()
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        masquerade_config = {
            'role': 'student',
            'user_partition_id': ENROLLMENT_TRACK_PARTITION_ID,
            'group_id': masquerade_group_id
        }
        self.update_masquerade(**masquerade_config)
        response = self.client.get(self.url)
        assert response.status_code == 200
        courseware_data = response.json()
        assert 'can_access_proctored_exams' in courseware_data
        assert courseware_data['can_access_proctored_exams'] == result

    @ddt.data(
        True,
        False
    )
    def test_learning_assistant_enabled(self, setting_enabled):
        with override_settings(LEARNING_ASSISTANT_AVAILABLE=setting_enabled):
            response = self.client.get(self.url)

        learning_assistant_enabled = response.json()['learning_assistant_enabled']
        self.assertEqual(learning_assistant_enabled, setting_enabled)  # noqa: PT009


@skip_unless_lms
@override_settings(COURSE_ABOUT_VISIBILITY_PERMISSION='see_about_page')
class CourseApiCatalogVisibilityNoneTests(MasqueradeMixin, SharedModuleStoreTestCase):
    """
    The courseware API on a course whose about page is hidden (catalog_visibility='none')
    must answer with JSON, never with a redirect to the dashboard.
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = ToyCourseFactory.create(catalog_visibility='none', emit_signals=True)
        cls.url = f'/api/courseware/course/{cls.course.id}'

    def setUp(self):
        super().setUp()
        self.learner = UserFactory(password='foo')
        CourseEnrollment.enroll(self.learner, self.course.id, CourseMode.AUDIT)
        self.instructor = UserFactory(password='foo')
        CourseInstructorRole(self.course.id).add_users(self.instructor)

    def assert_catalog_visibility_403(self, response):
        assert response.status_code == 403
        assert 'not currently accessible' in response.json()['detail']

    def test_enrolled_learner_gets_403(self):
        self.client.login(username=self.learner.username, password='foo')
        # DRF marks the test's wrapping transaction for rollback on the 403, which breaks
        # the session save in middleware. The view itself runs non-atomic in production.
        with mock.patch('rest_framework.views.set_rollback'):
            response = self.client.get(self.url)
        self.assert_catalog_visibility_403(response)

    def test_anonymous_user_gets_403(self):
        self.assert_catalog_visibility_403(self.client.get(self.url))

    def test_course_staff_gets_200(self):
        self.client.login(username=self.instructor.username, password='foo')
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.json()['show_courseware_link'] is True

    def test_course_staff_masquerading_as_learner_gets_200(self):
        self.client.login(username=self.instructor.username, password='foo')
        self.update_masquerade(course=self.course, role='student')
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.json()['show_courseware_link'] is False


@ddt.ddt
class SequenceApiTestViews(MasqueradeMixin, BaseCoursewareTests):
    """
    Tests for the sequence REST API
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.url = f'/api/courseware/sequence/{cls.sequence.location}'

    @classmethod
    def tearDownClass(cls):
        cls.store.delete_item(cls.sequence.location, cls.user.id)
        super().tearDownClass()

    def test_sequence_metadata(self):
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.data['display_name'] == 'sequence'
        assert len(response.data['items']) == 1

    def test_unit_error(self):
        """Verify that we return a proper error when passed a non-sequence"""
        response = self.client.get(f'/api/courseware/sequence/{self.unit.location}')
        assert response.status_code == 422

    @ddt.data(
        (False, None, False, False),
        (True, None, True, False),
        (True, {'username': 'student'}, False, True),
        # Masquerading as a limited-access learner here, but specific partition/group doesn't matter.
        # We just want to test that masquerading as a non-specific learner has a different outcome.
        (True, {'user_partition_id': 51, 'group_id': 1}, True, False),
    )
    @ddt.unpack
    def test_hidden_after_due(self, is_past_due, masquerade_config, expected_hidden, expected_banner):
        """Validate the metadata when hide-after-due is set for a sequence"""
        due = datetime.now() + timedelta(days=-1 if is_past_due else 1)
        sequence = BlockFactory(
            parent_location=self.chapter.location,
            # ^ It is very important that we use parent_location=self.chapter.location (and not parent=self.chapter), as
            # chapter is a class attribute and passing it by value will update its .children=[] which will then leak
            # into other tests and cause errors if the children no longer exist.
            category='sequential',
            hide_after_due=True,
            due=due,
        )

        CourseEnrollment.enroll(self.user, self.course.id)

        user = self.instructor if masquerade_config else self.user
        self.client.login(username=user.username, password='foo')
        if masquerade_config:
            self.update_masquerade(**masquerade_config)

        response = self.client.get(f'/api/courseware/sequence/{sequence.location}')
        assert response.status_code == 200
        assert response.data['is_hidden_after_due'] == expected_hidden
        assert bool(response.data['banner_text']) == expected_banner


class PreventEveryChildRender(PipelineStep):
    """
    Test filter step that stops every child of a unit from rendering.
    """

    def run_filter(self, block, context):  # pylint: disable=arguments-differ
        raise VerticalBlockChildRenderStarted.PreventChildBlockRender('Skipped by a test filter')


@ddt.ddt
class XBlockChildrenApiTestViews(BaseCoursewareTests):
    """
    Tests for the xblock_children batch REST API (incremental assessment load)
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        CourseEnrollment.enroll(cls.user, cls.course.id, 'audit')
        cls.children = [
            BlockFactory(parent=cls.unit, category='html', display_name=f'child-{i}', data=f'<p>child {i}</p>')
            for i in range(3)
        ]
        cls.url = f'/api/courseware/xblock_children/{cls.unit.location}'

    @staticmethod
    def _child_keys_param(children):
        return ','.join(str(child.location) for child in children)

    def test_batch_renders_requested_children(self):
        response = self.client.get(self.url, {'child_usage_keys': self._child_keys_param(self.children)})
        assert response.status_code == 200
        data = response.json()
        assert data['parent_usage_key'] == str(self.unit.location)
        assert not data['errors']
        returned_keys = {result['usage_key'] for result in data['results']}
        assert returned_keys == {str(child.location) for child in self.children}
        for result in data['results']:
            assert result['html']

    def _create_problem(self, parent_location):
        """
        Create a one-input option-response problem under `parent_location`.
        """
        problem_xml = OptionResponseXMLFactory().build_xml(
            question_text='The correct answer is Correct',
            num_inputs=1,
            weight=1,
            options=['Correct', 'Incorrect'],
            correct_option='Correct',
        )
        return BlockFactory.create(
            parent_location=parent_location,
            category='problem',
            data=problem_xml,
            display_name='persisted-problem',
        )

    def _submit_correct_answer(self, problem):
        """
        Submit `problem` through the normal problem_check handler; return its answer input key.
        """
        problem_check_url = reverse(
            'xblock_handler',
            kwargs={
                'course_id': str(self.course.id),
                'usage_id': quote_slashes(str(problem.location)),
                'handler': 'xmodule_handler',
                'suffix': 'problem_check',
            },
        )
        answer_key = f'input_{problem.location.html_id()}_2_1'
        submit_response = self.client.post(problem_check_url, {answer_key: 'Correct'})
        assert submit_response.status_code == 200
        return answer_key

    def _render_single_child(self, child):
        """
        Fetch one child through the batch endpoint and return its rendered HTML.
        """
        response = self.client.get(self.url, {'child_usage_keys': str(child.location)})
        assert response.status_code == 200
        data = response.json()
        assert not data['errors']
        return data['results'][0]['html']

    def test_batch_renders_persisted_problem_state(self):
        """
        A problem rendered after the eager window must use the same StudentModule state
        as the normal problem handler, rather than appearing as a fresh attempt.
        """
        problem = self._create_problem(self.unit.location)
        answer_key = self._submit_correct_answer(problem)

        rendered_html = self._render_single_child(problem)
        assert 'data-attempts-used="1"' in rendered_html
        assert answer_key in rendered_html

    def test_batch_renders_persisted_item_bank_problem_state(self):
        """
        A problem the learner was assigned from a randomized bank (item_bank /
        library_content) is loaded by the bank through the shared runtime, not by this
        endpoint, so it must still see the learner's saved state. Otherwise it renders as
        unanswered, and resubmitting fails with "The state of this problem has changed".
        """
        bank = BlockFactory.create(parent_location=self.unit.location, category='itembank', max_count=1)
        problem = self._create_problem(bank.location)

        # First visit assigns and persists the learner's selection, as it would in courseware.
        assert 'data-attempts-used="0"' in self._render_single_child(bank)
        self._submit_correct_answer(problem)

        rendered_html = self._render_single_child(bank)
        assert 'data-attempts-used="1"' in rendered_html

    def test_batch_requires_authentication(self):
        self.client.logout()
        response = self.client.get(self.url, {'child_usage_keys': self._child_keys_param(self.children)})
        assert response.status_code in (401, 403)

    def test_missing_child_usage_keys_is_a_400(self):
        response = self.client.get(self.url)
        assert response.status_code == 400

    def test_invalid_child_usage_key_is_a_400(self):
        response = self.client.get(self.url, {'child_usage_keys': 'not-a-usage-key'})
        assert response.status_code == 400

    def test_oversized_batch_is_a_400(self):
        with override_settings(XBLOCK_CHILDREN_BATCH_MAX=2):
            response = self.client.get(self.url, {'child_usage_keys': self._child_keys_param(self.children)})
        assert response.status_code == 400

    def test_child_not_under_this_parent_is_forbidden(self):
        # A learner must not be able to pull HTML for a block that isn't among this
        # parent's own children -- this is the batch endpoint's security boundary.
        # Use parent_location=... (not parent=...) for these scaffolding blocks: passing
        # the live object would mutate self.chapter's in-memory .children, leaking into
        # other tests -- see SequenceApiTestViews.test_hidden_after_due for the same note.
        other_sequence = BlockFactory(parent_location=self.chapter.location, category='sequential')
        other_unit = BlockFactory(parent_location=other_sequence.location, category='vertical')
        stray_child = BlockFactory(parent_location=other_unit.location, category='html', display_name='stray')

        response = self.client.get(self.url, {'child_usage_keys': str(stray_child.location)})
        assert response.status_code == 200
        data = response.json()
        assert not data['results']
        assert data['errors'][0]['usage_key'] == str(stray_child.location)
        assert data['errors'][0]['error'] == 'forbidden'

    def test_partial_failure_still_returns_the_rest(self):
        # One bad key in the batch shouldn't cost the learner the other, valid ones.
        # parent_location=... (not parent=...) for the same reason as
        # test_child_not_under_this_parent_is_forbidden above.
        other_sequence = BlockFactory(parent_location=self.chapter.location, category='sequential')
        other_unit = BlockFactory(parent_location=other_sequence.location, category='vertical')
        stray_child = BlockFactory(parent_location=other_unit.location, category='html')
        response = self.client.get(
            self.url,
            {'child_usage_keys': self._child_keys_param(self.children) + ',' + str(stray_child.location)},
        )
        assert response.status_code == 200
        data = response.json()
        assert len(data['results']) == len(self.children)
        assert len(data['errors']) == 1
        assert data['errors'][0]['usage_key'] == str(stray_child.location)

    def test_parent_that_is_not_a_unit_is_a_400(self):
        # Only a unit leaves placeholders for this endpoint, and its children are rendered
        # by the unit's own rules, so any other parent is a malformed request.
        response = self.client.get(
            f'/api/courseware/xblock_children/{self.children[0].location}',
            {'child_usage_keys': self._child_keys_param(self.children[1:])},
        )
        assert response.status_code == 400

    def test_batch_returns_the_resources_its_children_need(self):
        # A block type that first appears after the eager window has no JS/CSS on the page
        # yet, so the page must get it from the batch before it initializes the children.
        response = self.client.get(self.url, {'child_usage_keys': self._child_keys_param(self.children)})
        assert response.status_code == 200
        resources = response.json()['resources']
        assert resources
        for resource_hash, resource in resources:
            assert resource_hash
            assert set(resource) == {'kind', 'data', 'mimetype', 'placement'}
        assert any(resource['mimetype'] == 'application/javascript' for _, resource in resources)

    def test_child_the_learner_cannot_access_is_skipped(self):
        # The unit's own render silently leaves out a child the learner can't access, so a
        # lazily loaded one must not become an error with a Retry button that can't succeed.
        staff_only_child = BlockFactory(
            parent_location=self.unit.location, category='html', visible_to_staff_only=True
        )
        response = self.client.get(self.url, {'child_usage_keys': str(staff_only_child.location)})
        assert response.status_code == 200
        data = response.json()
        assert data['results'] == [{'usage_key': str(staff_only_child.location), 'html': ''}]
        assert not data['errors']

    def test_child_that_cannot_be_loaded_is_skipped(self):
        child = self.children[0]
        with mock.patch(
            'lms.djangoapps.courseware.block_render._load_unbound_child_descriptors',
            return_value=({}, [child.location]),
        ):
            response = self.client.get(self.url, {'child_usage_keys': str(child.location)})
        assert response.status_code == 200
        data = response.json()
        assert data['results'] == [{'usage_key': str(child.location), 'html': ''}]
        assert not data['errors']

    @override_settings(
        OPEN_EDX_FILTERS_CONFIG={
            'org.openedx.learning.vertical_block_child.render.started.v1': {
                'pipeline': [f'{__name__}.PreventEveryChildRender'],
                'fail_silently': False,
            },
        },
    )
    def test_child_a_filter_stops_is_skipped(self):
        child = self.children[0]
        response = self.client.get(self.url, {'child_usage_keys': str(child.location)})
        assert response.status_code == 200
        data = response.json()
        assert data['results'] == [{'usage_key': str(child.location), 'html': ''}]
        assert not data['errors']

    def test_unexpected_render_error_returns_a_fixed_message(self):
        # One child failing must not cost the rest of the batch, and the learner must not
        # see the exception text.
        failing_child, working_child = self.children[0], self.children[1]
        real_run_filter = VerticalBlockChildRenderStarted.run_filter

        def run_filter(block, context):
            if block.location == failing_child.location:
                raise RuntimeError('internal detail')
            return real_run_filter(block=block, context=context)

        with mock.patch.object(VerticalBlockChildRenderStarted, 'run_filter', side_effect=run_filter):
            response = self.client.get(
                self.url, {'child_usage_keys': self._child_keys_param([failing_child, working_child])}
            )

        assert response.status_code == 200
        data = response.json()
        assert [result['usage_key'] for result in data['results']] == [str(working_child.location)]
        assert len(data['errors']) == 1
        error = data['errors'][0]
        assert error['usage_key'] == str(failing_child.location)
        assert error['error'] == 'render_failed'
        assert error['message']
        assert 'internal detail' not in error['message']

    def test_children_get_the_context_the_unit_gives_its_own_children(self):
        child = self.children[0]
        contexts = []
        real_run_filter = VerticalBlockChildRenderStarted.run_filter

        def run_filter(block, context):
            contexts.append(context)
            return real_run_filter(block=block, context=context)

        with mock.patch.object(VerticalBlockChildRenderStarted, 'run_filter', side_effect=run_filter):
            response = self.client.get(self.url, {'child_usage_keys': str(child.location), 'show_title': '0'})

        assert response.status_code == 200
        context = contexts[0]
        assert context['username'] == self.user.username
        assert 'bookmarked' in context
        assert context['child_of_vertical'] is True
        assert context['show_title'] is False
        assert 'child_usage_keys' not in context

    def test_access_error_children_are_hidden_for_the_learning_mfe(self):
        # The unit page passes the Learning MFE flag, because this request's Referer is the
        # unit page itself, not the MFE.
        child = self.children[0]
        params = {'child_usage_keys': str(child.location), 'recheck_access': '1'}
        with mock.patch.object(VerticalBlock, 'block_has_access_error', return_value=True):
            mfe_response = self.client.get(self.url, {**params, 'is_learning_mfe': '1'})
            other_response = self.client.get(self.url, params)

        assert mfe_response.json()['results'] == [{'usage_key': str(child.location), 'html': ''}]
        assert other_response.json()['results'][0]['html']

    def _create_unit_in_new_sequence(self, **sequence_fields):
        """
        Create a sequence under the shared chapter with one unit holding one HTML child.
        """
        sequence = BlockFactory(parent_location=self.chapter.location, category='sequential', **sequence_fields)
        unit = BlockFactory(parent_location=sequence.location, category='vertical')
        child = BlockFactory(parent_location=unit.location, category='html', data='<p>exam question</p>')
        return unit, child

    def test_children_of_a_timed_exam_that_has_not_started_are_gated(self):
        # render_xblock sends a learner who hasn't started a timed exam to the sequence
        # instead of its content, so this endpoint must not hand that content out either.
        unit, child = self._create_unit_in_new_sequence(is_time_limited=True)
        response = self.client.get(
            f'/api/courseware/xblock_children/{unit.location}', {'child_usage_keys': str(child.location)}
        )
        assert response.status_code == 403

    @ddt.data(
        ('valid', 200),
        ('expired a minute ago', 200),
        ('expired ten minutes ago', 403),
        ('for another sequence', 403),
        ('missing', 403),
    )
    @ddt.unpack
    @override_settings(PROCTORING_BACKENDS={'DEFAULT': 'null', 'null': {}, 'lti_external': {}})
    @override_settings(ENABLE_PROCTORED_EXAMS=True)
    def test_lti_exam_children_need_a_recent_exam_access_token(self, case, expected_status):
        # edx-exams' token lasts a minute, and the page forwards the one it was rendered with,
        # so the batches accept it for a few minutes after it expires, and no longer.
        with self.store.default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create(proctoring_provider='lti_external')
            chapter = BlockFactory.create(parent=course, category='chapter')
            exam = BlockFactory.create(parent=chapter, category='sequential', is_time_limited=True)
            other_sequence = BlockFactory.create(parent=chapter, category='sequential')
            unit = BlockFactory.create(parent=exam, category='vertical')
            child = BlockFactory.create(parent=unit, category='html', data='<p>exam question</p>')
        CourseOverview.load_from_module_store(course.id)
        CourseEnrollment.enroll(self.user, course.id)
        now = int(datetime.now().timestamp())
        claims = {'content_id': str(exam.location)}
        tokens = {
            'valid': create_jwt(self.user.id, 60, claims),
            'expired a minute ago': create_jwt(self.user.id, 60, claims, now=now - 120),
            'expired ten minutes ago': create_jwt(self.user.id, 60, claims, now=now - 660),
            'for another sequence': create_jwt(self.user.id, 60, {'content_id': str(other_sequence.location)}),
        }
        params = {'child_usage_keys': str(child.location)}
        if case in tokens:
            params['exam_access'] = tokens[case]

        response = self.client.get(f'/api/courseware/xblock_children/{unit.location}', params)

        assert response.status_code == expected_status


class ResumeApiTestViews(BaseCoursewareTests, CompletionWaffleTestMixin):
    """
    Tests for the resume API
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.url = f'/api/courseware/resume/{cls.course.id}'

    def test_resume_no_completion(self):
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.data['block_id'] is None
        assert response.data['unit_id'] is None
        assert response.data['section_id'] is None

    def test_resume_with_completion(self):
        self.override_waffle_switch(True)
        submit_completions_for_testing(self.user, [self.unit.location])
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.data['block_id'] == str(self.unit.location)
        assert response.data['unit_id'] == str(self.unit.location)
        assert response.data['section_id'] == str(self.sequence.location)

    def test_resume_invalid_key(self):
        """A resume key that does not exist should return null IDs (i.e. "redirect to first section")"""
        self.override_waffle_switch(True)
        submit_completions_for_testing(self.user, [self.course.id.make_usage_key('html', 'doesnotexist')])
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.data['block_id'] is None
        assert response.data['unit_id'] is None
        assert response.data['section_id'] is None


@ddt.ddt
class CelebrationApiTestViews(BaseCoursewareTests, MasqueradeMixin):
    """
    Tests for the celebration API
    """
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.url = f'/api/courseware/celebration/{cls.course.id}'

    def setUp(self):
        super().setUp()
        self.enrollment = CourseEnrollment.enroll(self.user, self.course.id, 'verified')

    @ddt.data(True, False)
    def test_happy_path(self, update):
        if update:
            CourseEnrollmentCelebrationFactory(enrollment=self.enrollment)

        data = {'first_section': True, 'weekly_goal': True}
        response = self.client.post(self.url, data, content_type='application/json')
        assert response.status_code == (200 if update else 201)

        celebration = CourseEnrollmentCelebration.objects.first()
        assert celebration.celebrate_first_section
        assert celebration.celebrate_weekly_goal
        assert celebration.enrollment.id == self.enrollment.id

    def test_extra_data(self):
        response = self.client.post(self.url, {'extra': True}, content_type='application/json')
        assert response.status_code == 400

    def test_no_data(self):
        response = self.client.post(self.url, {}, content_type='application/json')
        assert response.status_code == 200
        assert CourseEnrollmentCelebration.objects.count() == 0

    def test_no_enrollment(self):
        self.enrollment.delete()
        response = self.client.post(self.url, {'first_section': True}, content_type='application/json')
        assert response.status_code == 404

    def test_no_login(self):
        self.client.logout()
        response = self.client.post(self.url, {'first_section': True}, content_type='application/json')
        assert response.status_code == 401

    def test_invalid_course(self):
        response = self.client.post('/api/courseware/celebration/course-v1:does+not+exist',
                                    {'first_section': True}, content_type='application/json')
        assert response.status_code == 404

    def test_masquerade(self):
        self.user.is_staff = True
        self.user.save()

        user = UserFactory()
        CourseEnrollment.enroll(user, self.course.id, 'verified')

        data = {'first_section': True, 'weekly_goal': False}
        response = self.client.post(self.url, data, content_type='application/json')
        assert response.status_code == 201

        self.update_masquerade(username=user.username)
        data = {'first_section': False, 'weekly_goal': True}
        response = self.client.post(self.url, data, content_type='application/json')
        assert response.status_code == 202

        celebration = CourseEnrollmentCelebration.objects.first()
        # make sure they didn't change during masquerade attempt
        assert celebration.celebrate_first_section
        assert not celebration.celebrate_weekly_goal


@ddt.ddt
@skip_unless_lms  # If run in CMS, the tests fail as the courseware_api.views module contains imports from the LMS.
class CoursewareMetaTestViews(BaseCoursewareTests):
    """
    Tests for the CoursewareMeta class
    """

    def setUp(self):
        super().setUp()
        self.course_enrollment = CourseEnrollment.enroll(self.user, self.course.id, 'audit')
        self.request = RequestFactory().get(self.url)

    def create_courseware_meta(self, user=None):
        """
        Helper method to create CoursewareMeta instance
        """
        from openedx.core.djangoapps.courseware_api.views import CoursewareMeta

        user = user or self.user
        self.request.user = user
        return CoursewareMeta(self.course.id, self.request, username=user.username)

    @ddt.data(True, False)
    def test_is_course_full_property(self, is_course_full):
        """
        Test is_course_full property
        """
        with mock.patch(
            'openedx.core.djangoapps.courseware_api.views.CourseEnrollment.objects.is_course_full'
        ) as mock_is_course_full:
            mock_is_course_full.return_value = is_course_full
            meta = self.create_courseware_meta()
            assert meta.is_course_full is is_course_full

    @ddt.data(True, False)
    def test_invitation_only_property(self, invitation_only):
        """
        Test invitation_only property
        """
        with override_settings(COURSES_INVITE_ONLY=invitation_only):
            meta = self.create_courseware_meta()
            assert meta.invitation_only is invitation_only

    @ddt.data(True, False)
    @mock.patch(
        'openedx.core.djangoapps.courseware_api.views.get_course_about_section', new_callable=mock.PropertyMock
    )
    def test_about_sidebar_html_property(self, waffle_enabled, mock_get_course_about_section):
        """
        Test about_sidebar_html property with different waffle settings.

        Ensure that when a value is returned, <script> tags are stripped.
        """
        # We're mocking the underlying method used to grab both the overview
        # html and the about_sidebar_html, so we can test sanitization on both.
        mock_get_course_about_section.return_value = '<div>About Course<script>alert("warning!");</script></div>'
        with override_waffle_switch(ENABLE_COURSE_ABOUT_SIDEBAR_HTML, active=waffle_enabled):
            meta = self.create_courseware_meta()
            if waffle_enabled:
                assert meta.about_sidebar_html == '<div>About Course</div>'
            else:
                assert meta.about_sidebar_html is None
            assert meta.overview == '<div>About Course</div>'


@ddt.ddt
@skip_unless_lms
class CoursewareMetaAPIResponseTestViews(BaseCoursewareTests):
    """
    Tests for API response fields returned by CoursewareMeta through the API endpoint
    """

    def setUp(self):
        super().setUp()
        CourseEnrollment.enroll(self.user, self.course.id, 'audit')

    def test_api_returns_show_courseware_link_field(self):
        """
        Test that API response contains show_courseware_link field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'show_courseware_link' in response.data
        assert isinstance(response.data['show_courseware_link'], bool)

    def test_api_returns_is_course_full_field(self):
        """
        Test that API response contains is_course_full field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'is_course_full' in response.data
        assert isinstance(response.data['is_course_full'], bool)

    def test_api_returns_can_enroll_field(self):
        """
        Test that API response contains can_enroll field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'can_enroll' in response.data
        assert isinstance(response.data['can_enroll'], bool)

    def test_api_returns_invitation_only_field(self):
        """
        Test that API response contains invitation_only field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'invitation_only' in response.data
        assert isinstance(response.data['invitation_only'], bool)

    def test_api_returns_is_shib_course_field(self):
        """
        Test that API response contains is_shib_course field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'is_shib_course' in response.data
        assert isinstance(response.data['is_shib_course'], bool)

    def test_api_returns_allow_anonymous_field(self):
        """
        Test that API response contains allow_anonymous field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'allow_anonymous' in response.data
        assert isinstance(response.data['allow_anonymous'], bool)

    def test_api_returns_ecommerce_checkout_field(self):
        """
        Test that API response contains ecommerce_checkout field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'ecommerce_checkout' in response.data
        assert isinstance(response.data['ecommerce_checkout'], bool)

    def test_api_returns_single_paid_mode_field(self):
        """
        Test that API response contains single_paid_mode field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'single_paid_mode' in response.data
        assert isinstance(response.data['single_paid_mode'], dict)

    def test_api_returns_ecommerce_checkout_link_field(self):
        """
        Test that API response contains ecommerce_checkout_link field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'ecommerce_checkout_link' in response.data
        checkout_link = response.data['ecommerce_checkout_link']
        assert isinstance(checkout_link, str) or checkout_link is None

    def test_api_returns_course_image_urls_field(self):
        """
        Test that API response contains course_image_urls field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'course_image_urls' in response.data
        assert isinstance(response.data['course_image_urls'], list)

    def test_api_returns_start_date_is_still_default_field(self):
        """
        Test that API response contains start_date_is_still_default field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'start_date_is_still_default' in response.data
        assert isinstance(response.data['start_date_is_still_default'], bool)

    def test_api_returns_advertised_start_field(self):
        """
        Test that API response contains advertised_start field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'advertised_start' in response.data
        advertised_start = response.data['advertised_start']
        assert isinstance(advertised_start, str) or advertised_start is None

    def test_api_returns_course_price_field(self):
        """
        Test that API response contains course_price field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'course_price' in response.data
        assert isinstance(response.data['course_price'], str)

    def test_api_returns_pre_requisite_courses_field(self):
        """
        Test that API response contains pre_requisite_courses field
        """
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert 'pre_requisite_courses' in response.data
        assert isinstance(response.data['pre_requisite_courses'], list)

    @ddt.data(True, False)
    @mock.patch(
        'openedx.core.djangoapps.courseware_api.views.get_course_about_section', new_callable=mock.PropertyMock
    )
    def test_api_about_sidebar_html_with_waffle(self, waffle_enabled, mock_get_course_about_section):
        """
        Test API returns correct about_sidebar_html value based on waffle flag
        """
        with override_waffle_switch(ENABLE_COURSE_ABOUT_SIDEBAR_HTML, active=waffle_enabled):
            mock_get_course_about_section.return_value = '<div>About Course</div>'
            response = self.client.get(self.url)
            assert response.status_code == 200
            assert 'about_sidebar_html' in response.data
            if waffle_enabled:
                assert response.data['about_sidebar_html'] == '<div>About Course</div>'
            else:
                assert response.data['about_sidebar_html'] is None


@ddt.ddt
@skip_unless_lms
class CoursewareMetaIntegrationTestViews(BaseCoursewareTests):
    """
    Integration tests for CoursewareMeta with different user states and course configurations
    """

    @ddt.data(
        ('audit', False),
        ('verified', True),
        ('honor', True),
        ('professional', True),
    )
    @ddt.unpack
    def test_enrollment_mode_affects_can_access_proctored_exams(self, enrollment_mode, expected_access):
        """
        Test that enrollment mode affects proctored exam access in API response
        """
        CourseEnrollment.enroll(self.user, self.course.id, enrollment_mode)

        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.data['can_access_proctored_exams'] == expected_access

    @mock.patch('openedx.core.djangoapps.courseware_api.views.check_public_access')
    def test_public_course_affects_allow_anonymous(self, mock_check_public_access):
        """
        Test that course visibility settings affect allow_anonymous field
        """
        mock_check_public_access.return_value = ACCESS_GRANTED

        response = self.client.get(self.url)
        assert response.status_code == 200
        assert response.data['allow_anonymous'] is True
