"""
Tests for the subsection submission states check.
"""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import ddt
from crum import set_current_request
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from edx_django_utils.cache import RequestCache
from edx_proctoring.models import ProctoredExam, ProctoredExamStudentAttempt
from edx_toggles.toggles.testutils import override_waffle_flag
from edx_when.api import set_date_for_block
from openassessment.workflow.models import AssessmentWorkflow
from pymongo.collection import Collection
from submissions import api as sub_api
from xblock_problem.capa.testing.response_xml_factory import MultipleChoiceResponseXMLFactory

from common.djangoapps.course_modes.tests.factories import CourseModeFactory
from common.djangoapps.student.models import AnonymousUserId, anonymous_id_for_user
from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, GlobalStaffFactory, UserFactory
from lms.djangoapps.course_home_api.progress import submission_states
from lms.djangoapps.course_home_api.progress.submission_states import (
    _UNKNOWN_COMPONENT_STATE,
    SubsectionSubmissionState,
    _all_tri_state,
    _any_tri_state,
    _combine_component_states,
    _ComponentSubmissionState,
    get_subsection_submission_states,
)
from lms.djangoapps.courseware.field_overrides import OverrideModulestoreFieldData
from lms.djangoapps.courseware.masquerade import CourseMasquerade
from lms.djangoapps.courseware.models import StudentModule
from lms.djangoapps.courseware.tests.factories import StudentModuleFactory
from openedx.core.djangoapps.content.block_structure.api import get_block_structure_manager
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.course_apps.toggles import EXAMS_IDA
from openedx.core.djangoapps.course_groups.cohorts import add_user_to_cohort, set_course_cohorted
from openedx.core.djangoapps.course_groups.partition_scheme import CohortPartitionScheme
from openedx.core.djangoapps.course_groups.tests.helpers import CohortFactory
from openedx.core.djangoapps.course_groups.views import link_cohort_to_partition_group
from openedx.core.djangolib.testing.utils import get_mock_request
from openedx.features.content_type_gating.models import ContentTypeGatingConfig
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.mixed import MixedModuleStore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory
from xmodule.partitions.partitions import Group, UserPartition

MODULE = 'lms.djangoapps.course_home_api.progress.submission_states'

# ORA steps for ``add_ora``. A step's ``start`` and ``due`` are offsets from now, or absent for a blank date.
STAFF_STEP = {'name': 'staff-assessment', 'required': True}
PEER_STEP = {'name': 'peer-assessment', 'must_grade': 1, 'must_be_graded_by': 1}
SELF_STEP = {'name': 'self-assessment'}
TRAINING_STEP = {'name': 'student-training', 'examples': []}

EXAM_NOT_STARTED_STATUSES = ('eligible', 'created', 'download_software_clicked', 'ready_to_start', 'declined')


@ddt.ddt
class CombineTests(TestCase):
    """
    Tests for combining the states of a subsection's components into the subsection's state.
    """

    @ddt.data(
        ([True, False, None], True),
        ([False, None], None),
        ([False, False], False),
        ([None], None),
    )
    @ddt.unpack
    def test_any(self, values, expected):
        assert _any_tri_state(values) is expected

    @ddt.data(
        ([True, False, None], False),
        ([True, None], None),
        ([True, True], True),
        ([None], None),
    )
    @ddt.unpack
    def test_all(self, values, expected):
        assert _all_tri_state(values) is expected

    def test_combine_failed_ora_with_unanswered_problem(self):
        problem = _ComponentSubmissionState(
            accepts_learner_work=True, attempted=False, learner_work_done=False, scored=False
        )
        assert _combine_component_states([_UNKNOWN_COMPONENT_STATE, problem]) == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=None,
            all_learner_work_done=False,
            all_scored=False,
        )

    def test_combine_single_failed_component(self):
        assert _combine_component_states([_UNKNOWN_COMPONENT_STATE]) == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=None,
            all_learner_work_done=None,
            all_scored=None,
        )


class PublicApiTests(TestCase):
    """
    Tests that the check is importable from the progress API module.
    """

    def test_public_names_are_exported_from_api(self):
        from lms.djangoapps.course_home_api.progress import api  # pylint: disable=import-outside-toplevel

        assert api.SubsectionSubmissionState is SubsectionSubmissionState
        assert api.get_subsection_submission_states is get_subsection_submission_states


class SubmissionStatesTestBase(ModuleStoreTestCase):
    """
    Helpers for building a course and a learner's state in it.
    """

    ENABLED_SIGNALS = ['course_published']

    def setUp(self):
        super().setUp()
        self.now = datetime.now(UTC)
        self.learner = UserFactory()
        self.course = None
        self._verticals = {}
        self._exams = {}

    def make_course(self, end=timedelta(days=30), graceperiod=None, mode='audit', gated=False, **course_fields):
        """
        The learner is enrolled in the ``mode`` track. ``end`` is an offset from now, or None for no end date.

        ``gated`` locks graded content for audit learners. It only takes effect in a test class that turns on
        the modulestore field overrides, as production settings do.
        """
        if gated:
            ContentTypeGatingConfig.objects.create(enabled=True, enabled_as_of=datetime(2018, 1, 1))
        fields = {
            'start': self.now - timedelta(days=30),
            'end': None if end is None else self.now + end,
            **course_fields,
        }
        if graceperiod is not None:
            fields['graceperiod'] = graceperiod
        self.course = CourseFactory.create(**fields)
        if gated:
            CourseModeFactory.create(course_id=self.course.id, mode_slug='audit')
            CourseModeFactory.create(course_id=self.course.id, mode_slug='verified')
        CourseEnrollmentFactory(user=self.learner, course_id=self.course.id, mode=mode)
        if gated:
            # Creating the course cached, for this request, that it has no track modes and no gating.
            RequestCache.clear_all_namespaces()
        return self.course

    def make_cohorted_course(self):
        """
        Create a course with two content groups and put the learner in a cohort linked to the first.

        Returns the ``group_access`` value that hides a block from the learner.
        """
        partition = UserPartition(
            id=100,
            name='Content groups',
            description='Content groups',
            groups=[Group(1, 'Group 1'), Group(2, 'Group 2')],
            scheme=CohortPartitionScheme,
        )
        partition.scheme.name = 'cohort'
        self.make_course(user_partitions=[partition])
        set_course_cohorted(self.course.id, True)
        cohort = CohortFactory(course_id=self.course.id)
        link_cohort_to_partition_group(cohort, partition.id, 1)
        add_user_to_cohort(cohort, self.learner.username)
        return {partition.id: [2]}

    def staff_request(self, masquerade=False):
        """
        Make the current request a staff member's, and return the user object to run the check for.

        When masquerading, that is the learner as ``setup_masquerade`` returns them: carrying the staff
        member's masquerade settings.
        """
        staff = GlobalStaffFactory()
        set_current_request(get_mock_request(staff))
        self.addCleanup(set_current_request, None)
        if not masquerade:
            return self.learner
        masquerade_settings = {
            self.course.id: CourseMasquerade(self.course.id, role='student', user_name=self.learner.username),
        }
        staff.masquerade_settings = masquerade_settings
        learner = get_user_model().objects.get(id=self.learner.id)
        learner.masquerade_settings = masquerade_settings
        learner.real_user = staff
        return learner

    def make_subsection(self, due=timedelta(days=7), **fields):
        """
        The subsection is graded and holds one unit. ``due`` is an offset from now, or None for no due date.
        """
        if self.course is None:
            self.make_course()
        chapter = BlockFactory.create(parent_location=self.course.location, category='chapter')
        if due is not None:
            fields['due'] = self.now + due
        fields.setdefault('graded', True)
        fields.setdefault('format', 'Homework')
        subsection = BlockFactory.create(parent_location=chapter.location, category='sequential', **fields)
        vertical = BlockFactory.create(parent_location=subsection.location, category='vertical')
        self._verticals[subsection.location] = vertical.location
        return subsection

    def add_block(self, subsection, category, **fields):
        return BlockFactory.create(parent_location=self._verticals[subsection.location], category=category, **fields)

    def add_problem(self, subsection, max_attempts=3, **fields):
        problem_xml = MultipleChoiceResponseXMLFactory().build_xml(choices=[False, True])
        return self.add_block(subsection, 'problem', data=problem_xml, max_attempts=max_attempts, **fields)

    def add_lti(self, subsection, **fields):
        return self.add_block(subsection, 'lti', has_score=True, **fields)

    def set_score(self, block, grade=1.0, user=None):
        """
        For a component that is not a problem or an ORA, such as an LTI component.
        """
        return StudentModuleFactory(
            student=user or self.learner,
            course_id=block.location.course_key,
            module_state_key=block.location,
            module_type=block.location.block_type,
            grade=grade,
            max_grade=1.0,
        )

    def _iso(self, offset):
        return None if offset is None else (self.now + offset).isoformat()

    def add_ora(self, subsection, steps=(STAFF_STEP,), submission_start=None, submission_due=None, **fields):
        """
        The ORA is graded by staff only and uses its own dates, unless the arguments say otherwise.
        """
        rubric_assessments = [
            {**step, 'start': self._iso(step.get('start')), 'due': self._iso(step.get('due'))} for step in steps
        ]
        return self.add_block(
            subsection,
            'openassessment',
            rubric_assessments=rubric_assessments,
            submission_start=self._iso(submission_start),
            submission_due=self._iso(submission_due),
            **fields,
        )

    def _student_item(self, ora, user=None):
        """
        Return the submissions API's identifier for the learner's work on an ORA.
        """
        course_key = ora.location.course_key
        return {
            'student_id': anonymous_id_for_user(user or self.learner, course_key),
            'course_id': str(course_key),
            'item_id': str(ora.location),
            'item_type': 'openassessment',
        }

    def submit_ora(self, ora, status='waiting', user=None):  # pylint: disable=missing-function-docstring
        submission = sub_api.create_submission(self._student_item(ora, user), 'An answer')
        AssessmentWorkflow.objects.create(
            submission_uuid=submission['uuid'],
            course_id=str(ora.location.course_key),
            item_id=str(ora.location),
            status=status,
        )
        return submission

    def grade_ora(self, submission):
        sub_api.set_score(submission['uuid'], 1, 1)
        AssessmentWorkflow.objects.filter(submission_uuid=submission['uuid']).update(status='done')

    def staff_reset_ora(self, ora, user=None):
        student_item = self._student_item(ora, user)
        sub_api.reset_score(
            student_item['student_id'], student_item['course_id'], student_item['item_id'], clear_state=True
        )

    def save_ora_draft(self, ora, user=None):  # pylint: disable=missing-function-docstring
        return StudentModuleFactory(
            student=user or self.learner,
            course_id=ora.location.course_key,
            module_state_key=ora.location,
            module_type='openassessment',
            state=json.dumps({'saved_response': '{"parts": [{"text": "A draft"}]}', 'has_saved': True}),
        )

    def make_exam_subsection(self, practice=False, proctored=False, **fields):
        """
        Also creates the subsection's edx-proctoring exam. A practice exam is always proctored.
        """
        proctored = proctored or practice
        subsection = self.make_subsection(
            is_time_limited=True,
            default_time_limit_minutes=30,
            is_proctored_enabled=proctored,
            is_practice_exam=practice,
            **fields,
        )
        # bulk_create skips the save signal that would register a proctored exam with a proctoring provider.
        ProctoredExam.objects.bulk_create([ProctoredExam(
            course_id=str(self.course.id),
            content_id=str(subsection.location),
            exam_name='Exam',
            time_limit_mins=30,
            is_proctored=proctored,
            is_practice_exam=practice,
            is_active=True,
        )])
        self._exams[subsection.location] = ProctoredExam.objects.get(content_id=str(subsection.location))
        return subsection

    def add_attempt(self, subsection, status, started_minutes_ago=5, user=None, **fields):
        """
        The attempt's start time is left blank for a status that comes before the exam starts.
        """
        exam = self._exams[subsection.location]
        started_at = None
        if status not in EXAM_NOT_STARTED_STATUSES:
            started_at = self.now - timedelta(minutes=started_minutes_ago)
        return ProctoredExamStudentAttempt.objects.create(
            user=user or self.learner,
            proctored_exam=exam,
            status=status,
            started_at=started_at,
            allowed_time_limit_mins=30,
            attempt_code=uuid4().hex,
            external_id=uuid4().hex,
            taking_as_proctored=exam.is_proctored,
            **fields,
        )

    def set_problem_state(self, problem, attempts=None, user=None, state=None):
        """
        Give either an attempt count or a raw state string.
        """
        if state is None:
            state = json.dumps({'attempts': attempts})
        return StudentModuleFactory(
            student=user or self.learner,
            course_id=problem.location.course_key,
            module_state_key=problem.location,
            state=state,
        )

    def state(self, subsection, user=None):
        states = get_subsection_submission_states(user or self.learner, [subsection.location])
        return states[subsection.location]


class InputHandlingTests(SubmissionStatesTestBase):
    """
    Tests for the keys the check is given.
    """

    def test_unknown_key_maps_to_none(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        missing_key = self.course.id.make_usage_key('sequential', 'missing')

        states = get_subsection_submission_states(self.learner, [subsection.location, missing_key])

        assert states[missing_key] is None
        assert states[subsection.location] is not None

    def test_key_from_another_course_run_maps_to_none(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        other_course = CourseFactory.create()
        other_chapter = BlockFactory.create(parent_location=other_course.location, category='chapter')
        other_subsection = BlockFactory.create(
            parent_location=other_chapter.location, category='sequential', graded=True, format='Homework'
        )
        BlockFactory.create(parent_location=other_subsection.location, category='problem')

        states = get_subsection_submission_states(self.learner, [subsection.location, other_subsection.location])

        assert states[other_subsection.location] is None
        assert states[subsection.location] is not None

    def test_key_that_is_not_a_subsection_maps_to_none(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)

        states = get_subsection_submission_states(self.learner, [problem.location])

        assert states == {problem.location: None}

    def test_duplicate_keys_give_one_entry(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)

        states = get_subsection_submission_states(self.learner, [subsection.location, subsection.location])

        assert list(states) == [subsection.location]
        assert states[subsection.location].accepts_learner_work is True

    def test_empty_input_returns_empty_dict_without_building_view(self):
        with patch(f'{MODULE}.get_course_blocks') as mock_get_course_blocks:
            states = get_subsection_submission_states(self.learner, [])

        assert isinstance(states, dict)
        assert not states
        mock_get_course_blocks.assert_not_called()


@ddt.ddt
class ProblemTests(SubmissionStatesTestBase):
    """
    Tests for problems, their attempts, and the dates that close them.
    """

    @ddt.data(
        ('used_1_of_3', 1, 3, timedelta(days=7), None, None, timedelta(days=30), True),
        ('unlimited_used_5', 5, None, timedelta(days=7), None, None, timedelta(days=30), True),
        ('used_3_of_3', 3, 3, timedelta(days=7), None, None, timedelta(days=30), False),
        ('staff_reset_attempts', 0, 3, timedelta(days=7), None, None, timedelta(days=30), True),
        ('due_passed', 1, 3, -timedelta(hours=1), None, None, timedelta(days=30), False),
        ('extension_not_passed', 1, 3, -timedelta(hours=1), timedelta(days=1), None, timedelta(days=30), True),
        ('due_passed_within_grace', 1, 3, -timedelta(hours=1), None, timedelta(days=1), timedelta(days=30), True),
        ('due_and_grace_passed', 1, 3, -timedelta(days=2), None, timedelta(days=1), timedelta(days=30), False),
        ('no_due_course_ended', 1, 3, None, None, None, -timedelta(hours=1), False),
        ('no_due_course_ended_within_grace', 1, 3, None, None, timedelta(days=1), -timedelta(hours=1), True),
        ('no_due_course_not_ended', 1, 3, None, None, None, timedelta(days=30), True),
    )
    @ddt.unpack
    def test_problem_accepts_work(
        self, label, attempts, max_attempts, due, extension, graceperiod, course_end, expected
    ):  # pylint: disable=too-many-positional-arguments
        self.make_course(end=course_end, graceperiod=graceperiod)
        subsection = self.make_subsection(due=due)
        problem = self.add_problem(subsection, max_attempts=max_attempts)
        self.set_problem_state(problem, attempts)
        if extension is not None:
            set_date_for_block(self.course.id, subsection.location, 'due', self.now + extension, user=self.learner)

        assert self.state(subsection).accepts_learner_work is expected

    @override_settings(DISABLE_START_DATES=False)
    def test_unreleased_subsection_has_nothing_to_evaluate(self):
        self.make_course()
        subsection = self.make_subsection(start=self.now + timedelta(days=1))
        self.add_problem(subsection)

        assert self.state(subsection) is None

    def test_staff_only_subsection_has_nothing_to_evaluate(self):
        subsection = self.make_subsection(visible_to_staff_only=True)
        self.add_problem(subsection)

        assert self.state(subsection) is None

    def test_html_and_video_only_has_nothing_to_evaluate(self):
        subsection = self.make_subsection()
        self.add_block(subsection, 'html')
        self.add_block(subsection, 'video')

        assert self.state(subsection) is None

    def test_only_zero_point_problems_has_nothing_to_evaluate(self):
        subsection = self.make_subsection()
        self.add_problem(subsection, weight=0)
        self.add_problem(subsection, weight=0)

        assert self.state(subsection) is None

    def test_zero_point_problem_does_not_make_subsection_accept_work(self):
        subsection = self.make_subsection()
        used_up = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(used_up, 3)
        self.add_problem(subsection, max_attempts=3, weight=0)

        assert self.state(subsection).accepts_learner_work is False

    def test_submitting_an_answer_counts_as_attempted(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, 1)

        state = self.state(subsection)
        assert state.attempted is True
        assert state.all_learner_work_done is True
        assert state.all_scored is True

    def test_opening_a_problem_without_submitting_is_not_attempted(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, 0)

        state = self.state(subsection)
        assert state.attempted is False
        assert state.all_learner_work_done is False
        assert state.all_scored is False

    def test_never_opened_subsection_is_not_attempted(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=False,
            all_learner_work_done=False,
            all_scored=False,
        )

    def test_state_without_attempts_key_counts_as_zero(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, state='{}')

        state = self.state(subsection)
        assert state.accepts_learner_work is True
        assert state.attempted is False

    def test_max_attempts_zero_is_closed(self):
        subsection = self.make_subsection()
        self.add_problem(subsection, max_attempts=0)

        assert self.state(subsection).accepts_learner_work is False

    def test_no_due_date_and_no_course_end_stays_open(self):
        self.make_course(end=None)
        subsection = self.make_subsection(due=None)
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is True

    def test_problem_needing_the_course_end_is_unknown_when_the_course_has_no_overview(self):
        self.make_course()
        subsection = self.make_subsection(due=None)
        self.add_problem(subsection)
        CourseOverview.objects.filter(id=self.course.id).delete()

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection).accepts_learner_work is None

    def test_problem_with_a_due_date_does_not_need_the_course_overview(self):
        self.make_course()
        subsection = self.make_subsection(due=TOMORROW)
        self.add_problem(subsection)
        CourseOverview.objects.filter(id=self.course.id).delete()

        assert self.state(subsection).accepts_learner_work is True


# Production settings wrap every modulestore block in this field-override layer. Test settings leave it off.
with_modulestore_field_overrides = override_settings(
    XBLOCK_FIELD_DATA_WRAPPERS=['lms.djangoapps.courseware.field_overrides:OverrideModulestoreFieldData.wrap'],
    MODULESTORE_FIELD_OVERRIDE_PROVIDERS=[
        'openedx.features.content_type_gating.field_override.ContentTypeGatingFieldOverride',
    ],
)


class ModulestoreFieldOverridesMixin:
    """
    Reset the field-override providers, which are cached on a class, around each test.

    Use with the ``with_modulestore_field_overrides`` decorator.
    """

    def setUp(self):
        OverrideModulestoreFieldData.provider_classes = None
        self.addCleanup(setattr, OverrideModulestoreFieldData, 'provider_classes', None)
        super().setUp()


@ddt.ddt
@with_modulestore_field_overrides
class GatingAndUnknownContentTests(ModulestoreFieldOverridesMixin, SubmissionStatesTestBase):
    """
    Tests for content locked by enrollment track and for scored content the check can't evaluate.

    Content gating reaches the block structure through the modulestore field-override layer.
    """

    def test_gated_problem_does_not_accept_work(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_subsection()
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is False

    def test_gated_lti_does_not_accept_work(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_subsection()
        self.add_lti(subsection)

        assert self.state(subsection).accepts_learner_work is False

    def test_gated_ora_does_not_accept_work(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_subsection()
        self.add_ora(subsection)

        assert self.state(subsection).accepts_learner_work is False

    def test_gated_problem_in_submitted_practice_exam_does_not_accept_work(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_exam_subsection(practice=True)
        self.add_problem(subsection)
        self.add_attempt(subsection, 'submitted')

        assert self.state(subsection).accepts_learner_work is False

    @override_waffle_flag(EXAMS_IDA, active=True)
    def test_gated_exam_problems_report_no_with_exams_ida_on(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_exam_subsection()
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is False

    @ddt.data(False, True)
    def test_gated_answer_is_for_the_learner_not_the_staff_request(self, masquerade):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_subsection()
        self.add_problem(subsection)
        learner = self.staff_request(masquerade=masquerade)

        assert self.state(subsection, user=learner).accepts_learner_work is False

    def test_gated_problem_still_reports_what_the_learner_did(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, 1)

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=False,
            attempted=True,
            all_learner_work_done=True,
            all_scored=True,
        )

    def test_verified_learner_is_not_locked_out(self):
        self.make_course(mode='verified', gated=True)
        subsection = self.make_subsection()
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is True

    def test_audit_learner_is_not_locked_out_when_course_does_not_gate(self):
        self.make_course(mode='audit')
        subsection = self.make_subsection()
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is True

    def test_audit_learner_is_not_locked_out_of_ungraded_subsection(self):
        self.make_course(mode='audit', gated=True)
        subsection = self.make_subsection(graded=False)
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is True

    @ddt.data(
        ('no_due_date', None, None),
        ('due_not_passed', timedelta(days=7), None),
        ('due_passed_within_grace', -timedelta(hours=1), timedelta(days=1)),
        ('due_and_grace_passed', -timedelta(days=2), timedelta(days=1)),
    )
    @ddt.unpack
    def test_lti_is_unknown_whatever_the_dates(self, label, due, graceperiod):
        self.make_course(graceperiod=graceperiod)
        subsection = self.make_subsection(due=due)
        self.add_lti(subsection)

        assert self.state(subsection).accepts_learner_work is None

    def test_problem_that_accepts_work_wins_over_lti(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        self.add_lti(subsection)

        assert self.state(subsection).accepts_learner_work is True

    def test_unknown_lti_wins_over_problem_that_does_not_accept_work(self):
        subsection = self.make_subsection()
        used_up = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(used_up, 3)
        self.add_lti(subsection)

        assert self.state(subsection).accepts_learner_work is None

    def test_lti_score_counts_as_attempted_done_and_scored(self):
        subsection = self.make_subsection()
        lti = self.add_lti(subsection)
        self.set_score(lti)

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=True,
            all_learner_work_done=True,
            all_scored=True,
        )

    def test_lti_without_a_score_is_not_attempted(self):
        subsection = self.make_subsection()
        lti = self.add_lti(subsection)
        self.set_score(lti, grade=None)

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=False,
            all_learner_work_done=False,
            all_scored=False,
        )


HOUR_AGO = -timedelta(hours=1)
TOMORROW = timedelta(days=1)

ORA_CASES = (
    {'label': 'never_submitted_window_open', 'expected': True},
    {'label': 'draft_saved_window_open', 'draft': True, 'expected': True},
    {'label': 'awaiting_grading', 'submitted': 'waiting', 'expected': False},
    {'label': 'awaiting_grading_can_self_reset', 'submitted': 'waiting', 'allow_resubmissions': True, 'expected': True},
    {
        'label': 'awaiting_grading_self_reset_blocked_by_peer_step',
        'submitted': 'waiting',
        'allow_resubmissions': True,
        'steps': (PEER_STEP, STAFF_STEP),
        'expected': False,
    },
    {'label': 'owes_open_peer_step', 'submitted': 'peer', 'steps': (PEER_STEP, STAFF_STEP), 'expected': True},
    {'label': 'owes_open_self_step', 'submitted': 'self', 'steps': (SELF_STEP, STAFF_STEP), 'expected': True},
    {
        'label': 'owes_peer_step_past_due',
        'submitted': 'peer',
        'steps': ({**PEER_STEP, 'due': HOUR_AGO}, STAFF_STEP),
        'expected': False,
    },
    {'label': 'graded', 'submitted': 'waiting', 'graded': True, 'expected': False},
    {'label': 'removed_from_grading_without_reset', 'submitted': 'cancelled', 'expected': False},
    {
        'label': 'graded_then_staff_reset_window_open',
        'submitted': 'waiting',
        'graded': True,
        'staff_reset': True,
        'expected': True,
    },
    {
        'label': 'staff_reset_window_closed',
        'submitted': 'waiting',
        'staff_reset': True,
        'submission_due': HOUR_AGO,
        'expected': False,
    },
    {'label': 'window_not_open_yet', 'submission_start': TOMORROW, 'expected': False},
    {'label': 'subsection_dates_due_passed', 'date_config_type': 'subsection', 'due': HOUR_AGO, 'expected': False},
    {
        'label': 'subsection_dates_due_passed_no_grace_applies',
        'date_config_type': 'subsection',
        'due': HOUR_AGO,
        'graceperiod': TOMORROW,
        'expected': False,
    },
    {
        'label': 'subsection_dates_extension_not_passed',
        'date_config_type': 'subsection',
        'due': HOUR_AGO,
        'extension': TOMORROW,
        'expected': True,
    },
    {'label': 'own_dates_deadline_passed', 'submission_due': HOUR_AGO, 'expected': False},
    {
        'label': 'own_dates_deadline_open_subsection_past_due',
        'submission_due': TOMORROW,
        'due': HOUR_AGO,
        'expected': True,
    },
    {
        'label': 'course_dates_no_due_course_ended',
        'date_config_type': 'course_end',
        'due': None,
        'course_end': HOUR_AGO,
        'expected': False,
    },
    {
        'label': 'graded_can_self_reset',
        'submitted': 'waiting',
        'graded': True,
        'allow_resubmissions': True,
        'expected': False,
    },
    {
        'label': 'removed_from_grading_can_self_reset',
        'submitted': 'cancelled',
        'allow_resubmissions': True,
        'expected': False,
    },
    {
        'label': 'owes_peer_step_not_open_yet_after_an_open_self_step',
        'submitted': 'peer',
        # ORA requires step dates in order, so a peer step after an open step can't be past due, only not open yet.
        'steps': (
            {**SELF_STEP, 'start': HOUR_AGO, 'due': 2 * TOMORROW},
            {**PEER_STEP, 'start': TOMORROW},
            STAFF_STEP,
        ),
        'expected': False,
    },
)


@ddt.ddt
class OraTests(SubmissionStatesTestBase):
    """
    Tests for ORA components: submission windows, the learner's own steps, and self-reset.
    """

    @ddt.data(*ORA_CASES)
    @ddt.unpack
    def test_ora_accepts_work(  # pylint: disable=too-many-positional-arguments
        self,
        label,  # pylint: disable=unused-argument
        expected,
        steps=(STAFF_STEP,),
        date_config_type='manual',
        submission_start=None,
        submission_due=None,
        due=timedelta(days=7),
        course_end=timedelta(days=30),
        graceperiod=None,
        extension=None,
        allow_resubmissions=False,
        submitted=None,
        graded=False,
        staff_reset=False,
        draft=False,
    ):
        self.make_course(end=course_end, graceperiod=graceperiod)
        subsection = self.make_subsection(due=due)
        ora = self.add_ora(
            subsection,
            steps=steps,
            submission_start=submission_start,
            submission_due=submission_due,
            date_config_type=date_config_type,
            allow_learner_resubmissions=allow_resubmissions,
        )
        if extension is not None:
            set_date_for_block(self.course.id, subsection.location, 'due', self.now + extension, user=self.learner)
        if draft:
            self.save_ora_draft(ora)
        if submitted:
            submission = self.submit_ora(ora, status=submitted)
            if graded:
                self.grade_ora(submission)
        if staff_reset:
            self.staff_reset_ora(ora)

        assert self.state(subsection).accepts_learner_work is expected

    def test_problem_that_accepts_work_wins_over_ora_awaiting_grading(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        ora = self.add_ora(subsection)
        self.submit_ora(ora)

        assert self.state(subsection).accepts_learner_work is True

    def test_submitted_ora_awaiting_grading_counts_as_attempted(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection)
        self.submit_ora(ora)

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=False,
            attempted=True,
            all_learner_work_done=True,
            all_scored=False,
        )

    def test_ora_draft_is_not_attempted(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection)
        self.save_ora_draft(ora)

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=False,
            all_learner_work_done=False,
            all_scored=False,
        )

    def _problem_and_ora(self, steps=(STAFF_STEP,)):
        """
        The learner has answered the problem and has not touched the ORA.
        """
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, 1)
        ora = self.add_ora(subsection, steps=steps)
        return subsection, ora

    def test_work_not_done_while_ora_is_untouched(self):
        subsection, _ora = self._problem_and_ora()

        state = self.state(subsection)
        assert state.accepts_learner_work is True
        assert state.all_learner_work_done is False
        assert state.all_scored is False

    def test_work_done_but_not_scored_while_ora_awaits_grading(self):
        subsection, ora = self._problem_and_ora()
        self.submit_ora(ora)

        state = self.state(subsection)
        assert state.all_learner_work_done is True
        assert state.all_scored is False

    def test_work_done_and_scored_once_ora_is_graded(self):
        subsection, ora = self._problem_and_ora()
        self.grade_ora(self.submit_ora(ora))

        state = self.state(subsection)
        assert state.all_learner_work_done is True
        assert state.all_scored is True

    @ddt.data(('peer', PEER_STEP), ('self', SELF_STEP))
    @ddt.unpack
    def test_work_not_done_while_learner_owes_their_own_step(self, status, step):
        subsection, ora = self._problem_and_ora(steps=(step, STAFF_STEP))
        self.submit_ora(ora, status=status)

        state = self.state(subsection)
        assert state.attempted is True
        assert state.all_learner_work_done is False
        assert state.all_scored is False

    def test_newest_active_submission_decides_over_an_older_graded_one(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection)
        self.grade_ora(self.submit_ora(ora))
        self.submit_ora(ora)

        state = self.state(subsection)
        assert state.all_scored is False
        assert state.accepts_learner_work is False

    def test_work_not_done_after_staff_reset_a_graded_ora(self):
        subsection, ora = self._problem_and_ora()
        self.grade_ora(self.submit_ora(ora))
        self.staff_reset_ora(ora)

        state = self.state(subsection)
        assert state.accepts_learner_work is True
        assert state.all_learner_work_done is False
        assert state.all_scored is False

    def test_owed_training_step_accepts_work_while_open(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection, steps=(TRAINING_STEP, PEER_STEP, STAFF_STEP))
        self.submit_ora(ora, status='training')

        state = self.state(subsection)
        assert state.accepts_learner_work is True
        assert state.all_learner_work_done is False

    @ddt.data(
        ('subsection_dates_open', 'subsection', timedelta(days=7), timedelta(days=30), True),
        ('subsection_dates_due_passed', 'subsection', HOUR_AGO, timedelta(days=30), False),
        ('course_dates_open', 'course_end', None, timedelta(days=30), True),
        ('course_dates_course_ended', 'course_end', None, HOUR_AGO, False),
    )
    @ddt.unpack
    def test_owed_peer_step_uses_the_window_of_the_date_mode(self, label, date_config_type, due, course_end, expected):
        self.make_course(end=course_end)
        subsection = self.make_subsection(due=due)
        ora = self.add_ora(subsection, steps=(PEER_STEP, STAFF_STEP), date_config_type=date_config_type)
        self.submit_ora(ora, status='peer')

        assert self.state(subsection).accepts_learner_work is expected

    def test_learner_with_no_anonymous_id_row(self):
        subsection = self.make_subsection()
        self.add_ora(subsection)

        state = self.state(subsection)

        assert state.accepts_learner_work is True
        assert state.attempted is False
        assert not AnonymousUserId.objects.filter(user=self.learner).exists()

    def test_blank_peer_due_date_is_filled_from_an_open_learner_due_date(self):
        subsection = self.make_subsection(due=timedelta(days=7))
        ora = self.add_ora(subsection, steps=(PEER_STEP, STAFF_STEP))
        self.submit_ora(ora, status='peer')

        assert self.state(subsection).accepts_learner_work is True

    def test_blank_peer_due_date_is_filled_from_a_passed_learner_due_date(self):
        subsection = self.make_subsection(due=HOUR_AGO)
        ora = self.add_ora(subsection, steps=(PEER_STEP, STAFF_STEP))
        self.submit_ora(ora, status='peer')

        assert self.state(subsection).accepts_learner_work is False

    def test_self_reset_is_refused_once_its_grace_period_has_passed(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection, allow_learner_resubmissions=True, resubmissions_grace_period='0:0:0')
        self.submit_ora(ora)

        assert self.state(subsection).accepts_learner_work is False

    def test_self_reset_is_allowed_within_its_grace_period(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection, allow_learner_resubmissions=True, resubmissions_grace_period='1:0:0')
        self.submit_ora(ora)

        assert self.state(subsection).accepts_learner_work is True


@ddt.ddt
class ProctoringExamTests(SubmissionStatesTestBase):
    """
    Tests for timed and proctored exams whose attempts are kept by edx-proctoring.
    """

    # A status of None means the learner has no attempt.
    @ddt.data(
        ('no_attempt', None, {}, True),
        ('created_not_started', 'created', {}, True),
        ('declined', 'declined', {}, True),
        ('in_progress', 'started', {}, True),
        ('ready_to_submit', 'ready_to_submit', {}, True),
        ('in_progress_time_ran_out', 'started', {'started_minutes_ago': 31}, False),
        ('submitted', 'submitted', {}, False),
        ('second_review_required', 'second_review_required', {}, False),
        ('verified', 'verified', {}, False),
        ('rejected', 'rejected', {}, False),
        ('error', 'error', {}, False),
        ('error_then_ready_to_resume', 'error', {'ready_to_resume': True}, True),
        ('error_already_resumed', 'error', {'ready_to_resume': True, 'resumed': True}, False),
        ('ready_to_submit_time_ran_out', 'ready_to_submit', {'started_minutes_ago': 31}, False),
    )
    @ddt.unpack
    def test_exam_is_judged_by_its_problems_until_the_attempt_ends(self, label, status, attempt_fields, expected):
        subsection = self.make_exam_subsection()
        self.add_problem(subsection)
        if status is not None:
            self.add_attempt(subsection, status, **attempt_fields)

        assert self.state(subsection).accepts_learner_work is expected

    # The problem allows 3 attempts.
    @ddt.data(
        ('submitted_reset_would_wipe_used_attempts', 'submitted', 3, True),
        ('error_reset_keeps_attempts_left', 'error', 1, True),
        ('error_reset_keeps_used_attempts', 'error', 3, False),
        ('verified_cannot_be_reset', 'verified', 1, False),
        ('timed_out_reset_keeps_attempts_left', 'timed_out', 1, True),
        ('in_progress_is_judged_by_its_problems', 'started', 1, True),
    )
    @ddt.unpack
    def test_ended_practice_exam_answers_from_what_a_reset_would_allow(self, label, status, attempts, expected):
        subsection = self.make_exam_subsection(practice=True)
        problem = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(problem, attempts)
        self.add_attempt(subsection, status)

        assert self.state(subsection).accepts_learner_work is expected

    @ddt.data(
        ('started_timed_exam', False, False, 'started', True),
        ('created_proctored_exam_not_started', False, True, 'created', False),
        ('declined_proctoring', False, True, 'declined', False),
        ('submitted_practice_exam', True, True, 'submitted', True),
    )
    @ddt.unpack
    def test_starting_an_exam_attempt_counts_as_attempted(self, label, practice, proctored, status, expected):
        subsection = self.make_exam_subsection(practice=practice, proctored=proctored)
        self.add_problem(subsection)
        self.add_attempt(subsection, status)

        assert self.state(subsection).attempted is expected

    # The exam has 2 problems.
    @ddt.data(
        ('submitted_one_unanswered', 'submitted', 1, True, False),
        ('submitted_both_answered', 'submitted', 2, True, True),
        ('in_progress_one_answered', 'started', 1, False, False),
    )
    @ddt.unpack
    def test_ended_attempt_means_all_learner_work_is_done(self, label, status, answered, work_done, scored):
        subsection = self.make_exam_subsection(practice=True)
        problems = [self.add_problem(subsection), self.add_problem(subsection)]
        for problem in problems[:answered]:
            self.set_problem_state(problem, 1)
        self.add_attempt(subsection, status)

        state = self.state(subsection)
        assert state.all_learner_work_done is work_done
        assert state.all_scored is scored

    def test_submitted_practice_exam_past_due_does_not_accept_work(self):
        # A reset would wipe the problems, but they would still be closed by the due date.
        subsection = self.make_exam_subsection(practice=True, due=HOUR_AGO)
        problem = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(problem, 1)
        self.add_attempt(subsection, 'submitted')

        assert self.state(subsection).accepts_learner_work is False

    def test_submitted_practice_exam_with_no_attempts_allowed_does_not_accept_work(self):
        # A reset would wipe the problem, but it allows no attempts at all.
        subsection = self.make_exam_subsection(practice=True)
        self.add_problem(subsection, max_attempts=0)
        self.add_attempt(subsection, 'submitted')

        assert self.state(subsection).accepts_learner_work is False

    def test_submitted_practice_exam_leaves_a_problem_whose_check_failed_unknown(self):
        subsection = self.make_exam_subsection(practice=True)
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, state='not json')
        self.add_attempt(subsection, 'submitted')

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection).accepts_learner_work is None

    def test_submitted_practice_exam_leaves_other_scored_content_unknown(self):
        subsection = self.make_exam_subsection(practice=True)
        self.add_problem(subsection, max_attempts=0)
        self.add_lti(subsection)
        self.add_attempt(subsection, 'submitted')

        with self.assertNoLogs(MODULE, level='ERROR'):
            state = self.state(subsection)

        assert state == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=True,
            all_learner_work_done=True,
            all_scored=False,
        )

    # The reset clears the state of everything in the exam, so an ORA is judged as if nothing had been submitted.
    @ddt.data(
        ('awaiting_grading_window_open', False, None, True),
        ('graded_window_open', True, None, True),
        ('awaiting_grading_window_closed', False, HOUR_AGO, False),
    )
    @ddt.unpack
    def test_submitted_practice_exam_judges_an_ora_as_not_yet_submitted(self, label, graded, submission_due, expected):
        subsection = self.make_exam_subsection(practice=True)
        self.add_problem(subsection, max_attempts=0)
        ora = self.add_ora(subsection, submission_due=submission_due)
        submission = self.submit_ora(ora)
        if graded:
            self.grade_ora(submission)
        self.add_attempt(subsection, 'submitted')

        assert self.state(subsection).accepts_learner_work is expected

    def test_failed_reset_check_leaves_what_the_attempt_settles(self):
        subsection = self.make_exam_subsection(practice=True)
        ora = self.add_ora(subsection, date_config_type='course_end')
        self.submit_ora(ora)
        self.add_attempt(subsection, 'submitted')
        CourseOverview.objects.filter(id=self.course.id).delete()

        with self.assertLogs(MODULE, level='ERROR') as logs:
            state = self.state(subsection)

        assert state == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=True,
            all_learner_work_done=True,
            all_scored=False,
        )
        logged = '\n'.join(logs.output)
        assert str(self.course.id) in logged
        assert str(ora.location) in logged

    def test_newer_created_row_decides_over_onboarding_reset_row(self):
        subsection = self.make_exam_subsection(practice=True)
        self.add_problem(subsection)
        older = self.add_attempt(subsection, 'onboarding_reset')
        ProctoredExamStudentAttempt.objects.filter(id=older.id).update(created=self.now - timedelta(days=1))
        self.add_attempt(subsection, 'created')

        state = self.state(subsection)
        assert state.accepts_learner_work is True
        assert state.attempted is False
        assert state.all_learner_work_done is False

    def test_attempt_on_another_exam_does_not_affect_this_subsection(self):
        exam = self.make_exam_subsection()
        self.add_problem(exam)
        other_exam = self.make_exam_subsection()
        self.add_problem(other_exam)
        self.add_attempt(other_exam, 'submitted')

        assert self.state(exam) == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=False,
            all_learner_work_done=False,
            all_scored=False,
        )


@override_waffle_flag(EXAMS_IDA, active=True)
class ExamsIdaTests(SubmissionStatesTestBase):
    """
    Tests for exams in a course whose exams run on the edx-exams service, which keeps attempts where the check can't
    read them.
    """

    def test_exam_is_unknown_until_the_learner_answers_something(self):
        subsection = self.make_exam_subsection()
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is None

    def test_exam_does_not_accept_work_once_the_learner_has_answered(self):
        subsection = self.make_exam_subsection()
        problem = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(problem, 1)
        self.add_problem(subsection, max_attempts=3)

        assert self.state(subsection).accepts_learner_work is False

    def test_past_due_exam_is_still_unknown(self):
        subsection = self.make_exam_subsection(due=HOUR_AGO)
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is None

    def test_local_exam_attempts_are_ignored(self):
        subsection = self.make_exam_subsection()
        self.add_problem(subsection)
        self.add_attempt(subsection, 'submitted')

        assert self.state(subsection) == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=False,
            all_learner_work_done=False,
            all_scored=False,
        )

    def test_subsection_that_is_not_an_exam_is_judged_as_usual(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)

        assert self.state(subsection).accepts_learner_work is True


ALL_UNKNOWN = SubsectionSubmissionState(
    accepts_learner_work=None,
    attempted=None,
    all_learner_work_done=None,
    all_scored=None,
)


@ddt.ddt
class FailureAndIdentityTests(SubmissionStatesTestBase):
    """
    Tests for a component whose check fails, for content hidden from the learner, and for whose answers are given.
    """

    def failing_ora_check(self):
        patcher = patch(f'{MODULE}._evaluate_ora_submission_state', side_effect=RuntimeError('ORA check failed'))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_check_is_logged_and_the_other_component_settles_what_it_can(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        ora = self.add_ora(subsection)
        self.failing_ora_check()

        with self.assertLogs(MODULE, level='ERROR') as logs:
            state = self.state(subsection)

        assert state == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=None,
            all_learner_work_done=False,
            all_scored=False,
        )
        logged = '\n'.join(logs.output)
        assert str(self.course.id) in logged
        assert str(ora.location) in logged

    def test_only_component_failing_makes_every_answer_unknown(self):
        subsection = self.make_subsection()
        self.add_ora(subsection)
        self.failing_ora_check()

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection) == ALL_UNKNOWN

    def test_failed_check_is_unknown_when_no_other_component_accepts_work(self):
        subsection = self.make_subsection()
        used_up = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(used_up, 3)
        self.add_ora(subsection)
        self.failing_ora_check()

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection).accepts_learner_work is None

    def test_failed_check_in_a_past_due_subsection_is_unknown(self):
        subsection = self.make_subsection(due=HOUR_AGO)
        self.add_ora(subsection)
        self.failing_ora_check()

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection).accepts_learner_work is None

    def test_work_done_and_scored_are_unknown_when_the_ora_check_fails(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, 1)
        self.add_ora(subsection)
        self.failing_ora_check()

        with self.assertLogs(MODULE, level='ERROR'):
            state = self.state(subsection)

        assert state.all_learner_work_done is None
        assert state.all_scored is None

    def test_invalid_state_json_makes_component_unknown(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection)
        self.set_problem_state(problem, state='not json')

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection) == ALL_UNKNOWN

    def test_malformed_resubmission_grace_period_is_unknown(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection, allow_learner_resubmissions=True, resubmissions_grace_period='soon')
        self.submit_ora(ora)

        with self.assertLogs(MODULE, level='ERROR'):
            assert self.state(subsection) == ALL_UNKNOWN

    def test_component_whose_settings_cannot_be_read_is_unknown(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        ora = self.add_ora(subsection)
        # A submitted ORA needs its reset settings, which are the ones that can't be read.
        self.submit_ora(ora)
        # Build the course's block structure first, so that only the check's own read of the ORA fails.
        self.state(subsection)
        read_block = MixedModuleStore.get_item

        def failing_for_the_ora(store, usage_key, *args, **kwargs):
            if usage_key.block_id == ora.location.block_id:
                raise RuntimeError('Could not read the ORA')
            return read_block(store, usage_key, *args, **kwargs)

        with patch.object(MixedModuleStore, 'get_item', failing_for_the_ora):
            with self.assertLogs(MODULE, level='ERROR') as logs:
                state = self.state(subsection)

        assert state == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=None,
            all_learner_work_done=False,
            all_scored=False,
        )
        assert str(ora.location) in '\n'.join(logs.output)

    def test_failing_exam_check_makes_only_that_subsection_unknown(self):
        broken = self.make_exam_subsection()
        self.add_problem(broken)
        healthy = self.make_exam_subsection()
        self.add_problem(healthy)
        well_behaved = submission_states._get_exam_attempt_outcome  # pylint: disable=protected-access

        def failing_for_the_broken_exam(subsection_key, data):
            if subsection_key == broken.location:
                raise RuntimeError('Exam check failed')
            return well_behaved(subsection_key, data)

        with patch(f'{MODULE}._get_exam_attempt_outcome', side_effect=failing_for_the_broken_exam):
            with self.assertLogs(MODULE, level='ERROR') as logs:
                states = get_subsection_submission_states(self.learner, [broken.location, healthy.location])

        assert states[broken.location] == ALL_UNKNOWN
        assert states[healthy.location].accepts_learner_work is True
        assert str(broken.location) in '\n'.join(logs.output)

    def test_problem_hidden_by_cohort_does_not_make_subsection_accept_work(self):
        hidden_from_learner = self.make_cohorted_course()
        subsection = self.make_subsection()
        used_up = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(used_up, 3)
        self.add_problem(subsection, max_attempts=3, group_access=hidden_from_learner)

        assert self.state(subsection).accepts_learner_work is False

    def test_only_problems_hidden_by_cohort_has_nothing_to_evaluate(self):
        hidden_from_learner = self.make_cohorted_course()
        subsection = self.make_subsection()
        self.add_problem(subsection, group_access=hidden_from_learner)
        self.add_problem(subsection, group_access=hidden_from_learner)

        assert self.state(subsection) is None

    def test_library_problem_not_picked_for_learner_does_not_make_subsection_accept_work(self):
        subsection = self.make_subsection()
        library_content = self.add_block(subsection, 'library_content', max_count=1)
        problem_xml = MultipleChoiceResponseXMLFactory().build_xml(choices=[False, True])
        picked, _not_picked = [
            BlockFactory.create(
                parent_location=library_content.location, category='problem', data=problem_xml, max_attempts=3
            )
            for _ in range(2)
        ]
        StudentModuleFactory(
            student=self.learner,
            course_id=self.course.id,
            module_state_key=library_content.location,
            module_type='library_content',
            state=json.dumps({'selected': [['problem', picked.location.block_id]]}),
        )
        self.set_problem_state(picked, 3)

        assert self.state(subsection).accepts_learner_work is False

    @ddt.data(False, True)
    def test_extension_is_the_learners_not_the_staff_members(self, masquerade):
        subsection = self.make_subsection(due=HOUR_AGO)
        self.add_problem(subsection)
        set_date_for_block(self.course.id, subsection.location, 'due', self.now + TOMORROW, user=self.learner)
        learner = self.staff_request(masquerade=masquerade)

        assert self.state(subsection, user=learner).accepts_learner_work is True

    def test_attempts_are_the_learners_not_the_staff_members(self):
        subsection = self.make_subsection()
        problem = self.add_problem(subsection, max_attempts=3)
        self.set_problem_state(problem, 3)
        learner = self.staff_request()

        assert self.state(subsection, user=learner).accepts_learner_work is False

    def test_ora_submission_is_the_learners_not_the_staff_members(self):
        subsection = self.make_subsection()
        ora = self.add_ora(subsection)
        self.submit_ora(ora)
        learner = self.staff_request()

        assert self.state(subsection, user=learner).accepts_learner_work is False

    def test_exam_attempt_is_the_learners_not_the_staff_members(self):
        subsection = self.make_exam_subsection(practice=True)
        self.add_problem(subsection)
        self.add_attempt(subsection, 'submitted')
        learner = self.staff_request()

        state = self.state(subsection, user=learner)
        assert state.attempted is True
        assert state.all_learner_work_done is True

    def test_closed_ora_window_applies_to_the_learner_whatever_staff_could_do(self):
        subsection = self.make_subsection()
        self.add_ora(subsection, submission_due=HOUR_AGO)
        learner = self.staff_request()

        assert self.state(subsection, user=learner).accepts_learner_work is False


@contextmanager
def count_mongo_finds():
    """
    Count the MongoDB reads made inside the block. The count is in the yielded dict's ``finds`` entry.

    Only ``find`` and ``count_documents`` calls are counted, so MongoDB writes are not observed.
    """
    counts = {'finds': 0}

    def counting(original):
        def wrapper(self, *args, **kwargs):
            counts['finds'] += 1
            return original(self, *args, **kwargs)
        return wrapper

    with patch.multiple(
        Collection,
        find=counting(Collection.find),
        count_documents=counting(Collection.count_documents),
    ):
        yield counts


def write_statements(queries):
    """
    Return the write statements among ``queries``, which come from a capture on the default connection.

    Only SQL on the default connection is observed, so writes to other database aliases, such as
    ``student_module_history``, and MongoDB writes are not seen.
    """
    return [
        query['sql'] for query in queries
        if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
    ]


class GuaranteeTestBase(SubmissionStatesTestBase):
    """
    Fixtures shared by the tests of the check's guarantees and the tests that guard them.
    """

    def _ora_and_problem_both_submitted(self):
        subsection = self.make_subsection()
        self.submit_ora(self.add_ora(subsection))
        self.set_problem_state(self.add_problem(subsection), 1)
        return subsection

    def _subsections_submitted_to(self, count=50, **course_kwargs):
        """
        Each subsection has a problem and an ORA, and the learner has submitted to both.
        """
        self.make_course(**course_kwargs)
        subsections = []
        with self.store.bulk_operations(self.course.id):
            for _ in range(count):
                subsection = self.make_subsection()
                subsections.append((subsection, self.add_problem(subsection), self.add_ora(subsection)))
        for _subsection, problem, ora in subsections:
            self.set_problem_state(problem, 1)
            self.submit_ora(ora)
        subsection_keys = [subsection.location for subsection, _problem, _ora in subsections]
        # Warm the caches that outlive a request, so both measured calls start from the same state.
        get_subsection_submission_states(self.learner, subsection_keys)
        return subsection_keys


@ddt.ddt
class ReadOnlyAndBatchingTests(GuaranteeTestBase):
    """
    Tests that the check changes nothing and that its cost does not grow with the number of subsections.
    """

    def _never_opened_ora_problem_and_lti(self):  # pylint: disable=missing-function-docstring
        subsection = self.make_subsection()
        self.add_ora(subsection)
        self.add_problem(subsection)
        self.add_lti(subsection)
        return subsection

    def _timed_exam_never_started(self):
        subsection = self.make_exam_subsection()
        self.add_problem(subsection)
        return subsection

    def _ora_whose_grading_status_is_out_of_date(self):
        """
        Build a subsection whose ORA response is still stored as owing its peer step.

        This stands for a response that has every peer assessment it needs but whose stored workflow status
        has not caught up. The workflow API would update that status as it reads it.
        """
        subsection = self.make_subsection()
        self.submit_ora(self.add_ora(subsection, steps=(PEER_STEP, STAFF_STEP)), status='peer')
        return subsection

    @ddt.data(
        ('_never_opened_ora_problem_and_lti', False),
        ('_never_opened_ora_problem_and_lti', True),
        ('_ora_and_problem_both_submitted', False),
        ('_ora_and_problem_both_submitted', True),
        ('_timed_exam_never_started', False),
        ('_timed_exam_never_started', True),
        ('_ora_whose_grading_status_is_out_of_date', False),
        ('_ora_whose_grading_status_is_out_of_date', True),
    )
    @ddt.unpack
    def test_check_writes_nothing_and_emits_no_events(self, build_subsection, as_staff_request):
        subsection = getattr(self, build_subsection)()
        # Warm the course's block structure with another learner, so that this learner's first check is measured.
        other_learner = UserFactory()
        CourseEnrollmentFactory(user=other_learner, course_id=self.course.id)
        get_subsection_submission_states(other_learner, [subsection.location])
        RequestCache.clear_all_namespaces()
        if as_staff_request:
            self.staff_request()

        with CaptureQueriesContext(connection) as queries, patch('eventtracking.tracker.Tracker.emit') as mock_emit:
            state = self.state(subsection)

        assert state is not None
        assert not write_statements(queries)
        mock_emit.assert_not_called()

    def test_query_count_does_not_grow_with_subsections(self):
        subsection_keys = self._subsections_submitted_to()

        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_one:
            states = get_subsection_submission_states(self.learner, subsection_keys[:1])
        assert states[subsection_keys[0]].attempted is True

        RequestCache.clear_all_namespaces()
        with self.assertNumQueries(len(queries_for_one)):
            states = get_subsection_submission_states(self.learner, subsection_keys)
        assert len(states) == 50
        assert all(state.attempted is True for state in states.values())

    def test_mongo_reads_do_not_grow_with_subsections(self):
        subsection_keys = self._subsections_submitted_to()

        RequestCache.clear_all_namespaces()
        with count_mongo_finds() as reads_for_one:
            get_subsection_submission_states(self.learner, subsection_keys[:1])

        RequestCache.clear_all_namespaces()
        with count_mongo_finds() as reads_for_fifty:
            get_subsection_submission_states(self.learner, subsection_keys)

        assert reads_for_fifty['finds'] == reads_for_one['finds']

    def test_query_and_mongo_counts_do_not_grow_with_exam_subsections(self):
        self.make_course()
        exams = []
        with self.store.bulk_operations(self.course.id):
            for _ in range(10):
                exam = self.make_exam_subsection()
                self.set_problem_state(self.add_problem(exam), 1)
                exams.append(exam)
        for exam in exams:
            self.add_attempt(exam, 'started')
        exam_keys = [exam.location for exam in exams]
        get_subsection_submission_states(self.learner, exam_keys)

        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_one, count_mongo_finds() as reads_for_one:
            get_subsection_submission_states(self.learner, exam_keys[:1])

        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_ten, count_mongo_finds() as reads_for_ten:
            states = get_subsection_submission_states(self.learner, exam_keys)

        assert all(state.attempted is True for state in states.values())
        assert len(queries_for_ten) == len(queries_for_one)
        assert reads_for_ten['finds'] == reads_for_one['finds']

    def test_course_view_is_built_once(self):
        subsection_keys = self._subsections_submitted_to()

        with patch(f'{MODULE}.get_course_blocks', wraps=submission_states.get_course_blocks) as mock_get_course_blocks:
            get_subsection_submission_states(self.learner, subsection_keys)

        assert mock_get_course_blocks.call_count == 1

    def test_collected_block_structure_is_passed_through(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        collected = get_block_structure_manager(self.course.id).get_collected()

        with patch(f'{MODULE}.get_course_blocks', wraps=submission_states.get_course_blocks) as mock_get_course_blocks:
            states = get_subsection_submission_states(self.learner, [subsection.location], collected)

        assert mock_get_course_blocks.call_args.kwargs['collected_block_structure'] is collected
        assert states[subsection.location].accepts_learner_work is True


class GuaranteeTestGuards(GuaranteeTestBase):
    """
    Tests of the tests above, which pass when the check behaves and so never show that they can fail.

    Each test here makes the check misbehave on purpose, by wrapping one of its internal functions, and
    confirms that the measurement the guarantee tests rely on notices. If one of these fails, the matching
    guarantee test has stopped being able to catch a regression.
    """

    def misbehave_on_every_component(self, misbehave):
        """
        Make the check call ``misbehave(component_key)`` each time it evaluates a component.
        """
        well_behaved = submission_states._evaluate_component_submission_state  # pylint: disable=protected-access

        def misbehaving(component_key, subsection_key, data):
            misbehave(component_key)
            return well_behaved(component_key, subsection_key, data)

        patcher = patch(f'{MODULE}._evaluate_component_submission_state', side_effect=misbehaving)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_write_is_detected(self):
        subsection = self._ora_and_problem_both_submitted()
        self.misbehave_on_every_component(
            lambda component_key: StudentModule.objects.filter(module_state_key=component_key).update(done='na')
        )

        with CaptureQueriesContext(connection) as queries:
            self.state(subsection)

        assert write_statements(queries)

    def test_a_query_per_component_is_detected(self):
        subsection_keys = self._subsections_submitted_to(count=5)
        self.misbehave_on_every_component(
            lambda component_key: StudentModule.objects.filter(module_state_key=component_key).exists()
        )

        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_one:
            get_subsection_submission_states(self.learner, subsection_keys[:1])
        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_five:
            get_subsection_submission_states(self.learner, subsection_keys)

        assert len(queries_for_five) > len(queries_for_one)

    def test_a_mongo_read_per_component_is_detected(self):
        subsection_keys = self._subsections_submitted_to(count=5)

        def read_past_the_cache(component_key):
            # Dropping the request cache makes the modulestore go back to MongoDB for the course structure.
            RequestCache.clear_all_namespaces()
            modulestore().get_item(component_key)

        self.misbehave_on_every_component(read_past_the_cache)

        RequestCache.clear_all_namespaces()
        with count_mongo_finds() as reads_for_one:
            get_subsection_submission_states(self.learner, subsection_keys[:1])
        RequestCache.clear_all_namespaces()
        with count_mongo_finds() as reads_for_five:
            get_subsection_submission_states(self.learner, subsection_keys)

        assert reads_for_five['finds'] > reads_for_one['finds']


@with_modulestore_field_overrides
class FieldOverrideBatchingTests(ModulestoreFieldOverridesMixin, GuaranteeTestBase):
    """
    Tests that the check's cost stays fixed with the modulestore field-override layer on, as it is in production.

    The check reads each block's settings through that layer, so a provider that did work on every read would
    make the cost grow with the number of components.
    """

    def test_query_and_mongo_counts_do_not_grow_with_field_overrides_on(self):
        subsection_keys = self._subsections_submitted_to(count=10, mode='audit', gated=True)

        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_one, count_mongo_finds() as reads_for_one:
            get_subsection_submission_states(self.learner, subsection_keys[:1])

        RequestCache.clear_all_namespaces()
        with CaptureQueriesContext(connection) as queries_for_ten, count_mongo_finds() as reads_for_ten:
            states = get_subsection_submission_states(self.learner, subsection_keys)

        # The content-gating provider is live: the audit learner is locked out of the graded content.
        assert all(state.accepts_learner_work is False for state in states.values())
        assert len(queries_for_ten) == len(queries_for_one)
        assert reads_for_ten['finds'] == reads_for_one['finds']
