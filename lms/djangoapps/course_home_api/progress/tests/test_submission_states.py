"""
Tests for the subsection submission states check.
"""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import ddt
from django.test import TestCase, override_settings
from edx_when.api import set_date_for_block
from xblock_problem.capa.testing.response_xml_factory import MultipleChoiceResponseXMLFactory

from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, UserFactory
from lms.djangoapps.course_home_api.progress.submission_states import (
    _UNKNOWN_FACTS,
    SubsectionSubmissionState,
    _all,
    _any,
    _combine,
    _ComponentFacts,
    get_subsection_submission_states,
)
from lms.djangoapps.courseware.tests.factories import StudentModuleFactory
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

MODULE = 'lms.djangoapps.course_home_api.progress.submission_states'


@ddt.ddt
class CombineTests(TestCase):
    """
    Tests for combining per-component facts into a subsection's answers.
    """

    @ddt.data(
        ([True, False, None], True),
        ([False, None], None),
        ([False, False], False),
        ([None], None),
    )
    @ddt.unpack
    def test_any(self, values, expected):
        assert _any(values) is expected

    @ddt.data(
        ([True, False, None], False),
        ([True, None], None),
        ([True, True], True),
        ([None], None),
    )
    @ddt.unpack
    def test_all(self, values, expected):
        assert _all(values) is expected

    def test_combine_failed_ora_with_unanswered_problem(self):
        problem = _ComponentFacts(accepts_work=True, attempted=False, work_done=False, scored=False)
        assert _combine([_UNKNOWN_FACTS, problem]) == SubsectionSubmissionState(
            accepts_learner_work=True,
            attempted=None,
            all_learner_work_done=False,
            all_scored=False,
        )

    def test_combine_single_failed_component(self):
        assert _combine([_UNKNOWN_FACTS]) == SubsectionSubmissionState(
            accepts_learner_work=None,
            attempted=None,
            all_learner_work_done=None,
            all_scored=None,
        )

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
        self.now = datetime.now(timezone.utc)
        self.learner = UserFactory()
        self.course = None
        self._verticals = {}

    def make_course(self, end=timedelta(days=30), graceperiod=None):
        """
        Create a started course the learner is enrolled in. ``end`` is an offset from now, or None for no end date.
        """
        fields = {
            'start': self.now - timedelta(days=30),
            'end': None if end is None else self.now + end,
        }
        if graceperiod is not None:
            fields['graceperiod'] = graceperiod
        self.course = CourseFactory.create(**fields)
        CourseEnrollmentFactory(user=self.learner, course_id=self.course.id)
        return self.course

    def make_subsection(self, due=timedelta(days=7), **fields):
        """
        Create a graded subsection holding one unit. ``due`` is an offset from now, or None for no due date.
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
        """
        Add a component to the subsection's unit.
        """
        return BlockFactory.create(parent_location=self._verticals[subsection.location], category=category, **fields)

    def add_problem(self, subsection, max_attempts=3, **fields):
        """
        Add a one-point problem to the subsection's unit.
        """
        problem_xml = MultipleChoiceResponseXMLFactory().build_xml(choices=[False, True])
        return self.add_block(subsection, 'problem', data=problem_xml, max_attempts=max_attempts, **fields)

    def set_problem_state(self, problem, attempts=None, user=None, state=None):
        """
        Record the learner's state for a problem, either as an attempt count or as a raw state string.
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
        """
        Run the check for one subsection and return its entry.
        """
        states = get_subsection_submission_states(user or self.learner, [subsection.location])
        return states[subsection.location]


@ddt.ddt
class ProblemTests(SubmissionStatesTestBase):
    """
    Tests for problems, their attempts, and the dates that close them.
    """

    # label, attempts used, max attempts, due, learner's extension, grace period, course end, accepts work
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
        self, _label, attempts, max_attempts, due, extension, graceperiod, course_end, expected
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

    def test_unknown_key_maps_to_none(self):
        subsection = self.make_subsection()
        self.add_problem(subsection)
        missing_key = self.course.id.make_usage_key('sequential', 'missing')

        states = get_subsection_submission_states(self.learner, [subsection.location, missing_key])

        assert states[missing_key] is None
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

    def test_empty_input_returns_empty_dict_without_building_view(self):
        with patch(f'{MODULE}.get_course_blocks') as mock_get_course_blocks:
            assert get_subsection_submission_states(self.learner, []) == {}

        mock_get_course_blocks.assert_not_called()
