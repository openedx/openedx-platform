"""
Tests for the seed_content_dates management command.

Tests build real courses, so the published course tree, the dates stored by ``extract_dates``
and the rows written by edx-when are all exercised.
"""
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from edx_when.api import (
    get_dates_for_course,
    get_overrides_for_user,
    set_date_for_block,
    set_dates_for_course,
    update_or_create_assignments_due_dates,
)
from edx_when.models import ContentDate

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.content.course_overviews.tests.factories import CourseOverviewFactory
from openedx.core.djangoapps.course_date_signals.handlers import extract_dates_from_course
from openedx.core.djangoapps.course_date_signals.models import SelfPacedRelativeDatesConfig
from xmodule.modulestore.tests.django_utils import TEST_DATA_SPLIT_MODULESTORE, ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

COMMAND_MODULE = 'openedx.core.djangoapps.course_date_signals.management.commands.seed_content_dates'
DUE_DATE = datetime(2030, 12, 31, 23, 59, 59, tzinfo=UTC)


class TestSeedContentDates(ModuleStoreTestCase):
    """
    Tests for the seed_content_dates management command.
    """
    MODULESTORE = TEST_DATA_SPLIT_MODULESTORE

    def setUp(self):
        super().setUp()
        self.stdout = StringIO()
        self.stderr = StringIO()
        self.course = self._create_course()

    def _create_course(self, **kwargs):
        """
        Create a course that is also present in CourseOverview.
        """
        course = CourseFactory.create(**kwargs)
        CourseOverviewFactory.create(id=course.id, org=course.id.org)
        return course

    def _create_subsection(self, course=None, **kwargs):
        """
        Create a graded subsection with a due date in its own section of the course.
        """
        chapter = BlockFactory.create(category='chapter', parent=course or self.course)
        kwargs = {'display_name': 'Homework 1', 'graded': True, 'due': DUE_DATE, **kwargs}
        return BlockFactory.create(category='sequential', parent=chapter, **kwargs)

    def _extract_dates(self, course_key):
        """
        Store the course dates the way the ``extract_dates`` receiver does on publish.
        """
        set_dates_for_course(course_key, extract_dates_from_course(self.store.get_course(course_key)))

    def _content_date(self, location):
        """
        Return the only ``due`` ContentDate stored for the given block.
        """
        return ContentDate.objects.select_related('policy').get(location=location, field='due')

    def _call(self, *args):
        """
        Run the command and return what it printed to stdout.
        """
        call_command('seed_content_dates', *args, stdout=self.stdout, stderr=self.stderr)
        return self.stdout.getvalue()

    def test_creates_missing_rows(self):
        """
        Test that a graded subsection without a row gets one with its date and metadata.
        """
        subsection = self._create_subsection()

        output = self._call('--course-id', str(self.course.id))

        content_date = self._content_date(subsection.location)
        assert content_date.policy.abs_date == DUE_DATE
        assert content_date.assignment_title == 'Homework 1'
        assert content_date.subsection_name == 'Homework 1'
        assert content_date.course_name == self.course.id.course
        assert 'Assignments: 1 created, 0 updated' in output

    def test_fills_metadata_of_existing_row(self):
        """
        Test that a row stored by ``extract_dates`` gets its metadata and keeps its date.
        """
        subsection = self._create_subsection()
        self._extract_dates(self.course.id)
        before = self._content_date(subsection.location)
        assert (before.assignment_title, before.course_name, before.subsection_name) == ('', '', '')

        output = self._call('--course-id', str(self.course.id))

        after = self._content_date(subsection.location)
        assert after.id == before.id
        assert after.policy_id == before.policy_id
        assert after.assignment_title == 'Homework 1'
        assert after.course_name == self.course.id.course
        assert after.subsection_name == 'Homework 1'
        assert 'Assignments: 0 created, 1 updated' in output

    def test_rerun_keeps_dates_and_learner_overrides(self):
        """
        Test that repeated runs change neither the course dates nor learners' own dates.
        """
        subsection = self._create_subsection()
        self._extract_dates(self.course.id)
        extended, shifted, regular = UserFactory.create_batch(3)
        set_date_for_block(
            self.course.id, subsection.location, 'due', DUE_DATE + timedelta(days=5), user=extended
        )
        set_date_for_block(self.course.id, subsection.location, 'due', timedelta(days=3), user=shifted)

        def effective_dates():
            return [
                get_dates_for_course(self.course.id, user=user, use_cached=False)
                for user in (None, extended, shifted, regular)
            ]

        dates_before = effective_dates()
        overrides_before = [list(get_overrides_for_user(self.course.id, user)) for user in (extended, shifted)]
        assert dates_before[1][(subsection.location, 'due')] == DUE_DATE + timedelta(days=5)

        for _ in range(2):
            self._call('--course-id', str(self.course.id))
            assert effective_dates() == dates_before
            assert [
                list(get_overrides_for_user(self.course.id, user)) for user in (extended, shifted)
            ] == overrides_before

        assert self._content_date(subsection.location).policy.abs_date == DUE_DATE

    def test_skips_self_paced_course(self):
        """
        Test that relative dates of a self-paced course are left alone and the skip is reported.
        """
        SelfPacedRelativeDatesConfig.objects.create(enabled=True)
        course = self._create_course(self_paced=True)
        subsection = self._create_subsection(course=course)
        vertical = BlockFactory.create(category='vertical', parent=subsection)
        BlockFactory.create(category='problem', parent=vertical, graded=True)
        self._extract_dates(course.id)
        rel_date = self._content_date(subsection.location).policy.rel_date
        assert rel_date is not None

        output = self._call('--course-id', str(course.id))

        content_date = self._content_date(subsection.location)
        assert content_date.policy.rel_date == rel_date
        assert content_date.policy.abs_date is None
        assert content_date.assignment_title == ''
        assert 'Skipped: self-paced course' in output
        assert 'Courses: 0 processed, 1 skipped (self-paced)' in output

    def test_dry_run_writes_nothing(self):
        """
        Test that a dry run issues no write queries, even with randomized content in the course.
        """
        existing = self._create_subsection()
        self._extract_dates(self.course.id)
        subsection = self._create_subsection(display_name='Homework 2')
        vertical = BlockFactory.create(category='vertical', parent=subsection)
        library_content = BlockFactory.create(category='library_content', parent=vertical, max_count=1)
        BlockFactory.create_batch(2, category='problem', parent=library_content)

        with CaptureQueriesContext(connection) as queries:
            output = self._call('--course-id', str(self.course.id), '--dry-run')

        writes = [
            query['sql'] for query in queries.captured_queries
            if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
        ]
        assert not writes
        assert self._content_date(existing.location).assignment_title == ''
        assert not ContentDate.objects.filter(location=subsection.location).exists()
        assert 'DRY RUN MODE' in output
        assert 'Assignments: 1 would be created, 1 would be updated' in output

    def test_ora_steps_do_not_change_due_date(self):
        """
        Test that the deadlines of ORA steps are not written and do not replace any due date.
        """
        subsection = self._create_subsection()
        vertical = BlockFactory.create(category='vertical', parent=subsection)
        ora = BlockFactory.create(
            category='openassessment',
            parent=vertical,
            graded=True,
            submission_due='2031-01-10T00:00:00+00:00',
            rubric_assessments=[
                {'name': 'peer-assessment', 'must_grade': 1, 'must_be_graded_by': 1,
                 'start': None, 'due': '2031-01-20T00:00:00+00:00'},
                {'name': 'self-assessment', 'start': None, 'due': '2031-01-30T00:00:00+00:00'},
            ],
        )

        self._call('--course-id', str(self.course.id))

        assert self._content_date(subsection.location).policy.abs_date == DUE_DATE
        assert not ContentDate.objects.filter(location=ora.location).exists()

    def test_failed_batch_is_reported(self):
        """
        Test that a failed batch does not stop the others, is not counted as written, and fails the command.
        """
        for index in range(3):
            self._create_subsection(display_name=f'Homework {index}')

        with (
            patch(
                f'{COMMAND_MODULE}.update_or_create_assignments_due_dates',
                side_effect=[RuntimeError('DB error'), None],
            ) as mock_write,
            self.assertLogs(COMMAND_MODULE, level='ERROR') as logs,
            pytest.raises(CommandError, match='2 assignments could not be written'),
        ):
            self._call('--course-id', str(self.course.id), '--batch-size', '2')

        assert [len(call.args[1]) for call in mock_write.call_args_list] == [2, 1]
        assert 'Assignments: 1 created, 0 updated, 0 skipped (no due date or title), 2 failed' in self.stdout.getvalue()
        assert 'DB error' in self.stderr.getvalue()
        assert logs.records[0].exc_info

    def test_failed_course_is_reported(self):
        """
        Test that a course that cannot be read does not stop the others and fails the command.
        """
        other_course = self._create_course()
        subsections = [self._create_subsection(), self._create_subsection(course=other_course)]
        real_write = update_or_create_assignments_due_dates

        with (
            patch(
                f'{COMMAND_MODULE}.get_locations_with_due_dates',
                side_effect=[RuntimeError('Broken course'), set()],
            ),
            patch(
                f'{COMMAND_MODULE}.update_or_create_assignments_due_dates', side_effect=real_write,
            ) as mock_write,
            self.assertLogs(COMMAND_MODULE, level='ERROR') as logs,
            pytest.raises(CommandError, match='1 courses could not be processed'),
        ):
            self._call()

        mock_write.assert_called_once()
        locations = [subsection.location for subsection in subsections]
        assert ContentDate.objects.filter(location__in=locations).count() == 1
        output = self.stdout.getvalue()
        assert 'Courses: 1 processed' in output
        assert '1 failed\nAssignments: 1 created' in output
        assert logs.records[0].exc_info

    def test_assignment_without_date_is_not_counted_as_written(self):
        """
        Test that an assignment edx-when would silently ignore is reported as skipped.
        """
        subsection = self._create_subsection(due=None)

        output = self._call('--course-id', str(self.course.id))

        assert not ContentDate.objects.filter(location=subsection.location).exists()
        assert 'Assignments: 0 created, 0 updated, 1 skipped' in output

    def test_course_missing_from_modulestore(self):
        """
        Test that a stale CourseOverview is reported and does not fail the run.
        """
        overview = CourseOverviewFactory.create()

        output = self._call('--course-id', str(overview.id))

        assert 'Skipped: no published course in the modulestore' in output
        assert '1 skipped (not published)' in output

    def test_org_filter(self):
        """
        Test that only the courses of the given organization are processed.
        """
        other_course = self._create_course(org='OtherOrg')
        subsection = self._create_subsection()
        other_subsection = self._create_subsection(course=other_course)

        self._call('--org', 'OtherOrg')

        assert ContentDate.objects.filter(location=other_subsection.location).exists()
        assert not ContentDate.objects.filter(location=subsection.location).exists()

    def test_invalid_arguments(self):
        """
        Test that unusable arguments are rejected with a clear message.
        """
        for args, message in (
            (('--course-id', 'not-a-course-key'), 'Invalid course ID format'),
            (('--course-id', 'course-v1:edX+Missing+Course'), 'Course not found'),
            (('--org', 'UnknownOrg'), "No courses found for org 'UnknownOrg'"),
            (('--batch-size', '0'), '--batch-size must be a positive integer'),
        ):
            with self.subTest(args=args), pytest.raises(CommandError, match=message):
                self._call(*args)
