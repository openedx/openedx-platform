"""
Tests for coursewarehistoryextended
Many aspects of this app are covered by the courseware tests,
but these are specific to the new storage model with multiple
backend tables.
"""


import json
from unittest import skipUnless

import ddt
from django.conf import settings
from django.db import connections
from django.test import TestCase
from django.test.utils import override_settings

from lms.djangoapps.courseware.models import BaseStudentModuleHistory, StudentModule, StudentModuleHistory
from lms.djangoapps.courseware.tests.factories import COURSE_KEY, LOCATION, StudentModuleFactory


@skipUnless(settings.ENABLE_CSMH_EXTENDED, "CSMH Extended needs to be enabled")
@ddt.ddt
class TestStudentModuleHistoryBackends(TestCase):
    """ Tests of data in CSMH and CSMHE """
    # Tell Django to clean out all databases, not just default
    databases = set(connections)

    def setUp(self):
        super().setUp()
        for record in (1, 2, 3):
            # This will store into CSMHE via the post_save signal
            csm = StudentModuleFactory.create(
                module_state_key=LOCATION('usage_id'),
                course_id=COURSE_KEY,
                state=json.dumps({'type': 'csmhe', 'order': record}),
            )
            # This manually gets us a CSMH record to compare
            csmh = StudentModuleHistory(student_module=csm,
                                        version=None,
                                        created=csm.modified,
                                        state=json.dumps({'type': 'csmh', 'order': record}),
                                        grade=csm.grade,
                                        max_grade=csm.max_grade)
            csmh.save()

    @override_settings(ENABLE_CSMH_EXTENDED=True, ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=True)
    def test_get_history_true_true(self):
        student_module = StudentModule.objects.all()
        history = BaseStudentModuleHistory.get_history(student_module)
        assert len(history) == 6
        assert {'type': 'csmhe', 'order': 3} == json.loads(history[0].state)
        assert {'type': 'csmhe', 'order': 2} == json.loads(history[1].state)
        assert {'type': 'csmhe', 'order': 1} == json.loads(history[2].state)
        assert {'type': 'csmh', 'order': 3} == json.loads(history[3].state)
        assert {'type': 'csmh', 'order': 2} == json.loads(history[4].state)
        assert {'type': 'csmh', 'order': 1} == json.loads(history[5].state)

    @override_settings(ENABLE_CSMH_EXTENDED=True, ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=False)
    def test_get_history_true_false(self):
        student_module = StudentModule.objects.all()
        history = BaseStudentModuleHistory.get_history(student_module)
        assert len(history) == 3
        assert {'type': 'csmhe', 'order': 3} == json.loads(history[0].state)
        assert {'type': 'csmhe', 'order': 2} == json.loads(history[1].state)
        assert {'type': 'csmhe', 'order': 1} == json.loads(history[2].state)

    @override_settings(ENABLE_CSMH_EXTENDED=False, ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=True)
    def test_get_history_false_true(self):
        student_module = StudentModule.objects.all()
        history = BaseStudentModuleHistory.get_history(student_module)
        assert len(history) == 3
        assert {'type': 'csmh', 'order': 3} == json.loads(history[0].state)
        assert {'type': 'csmh', 'order': 2} == json.loads(history[1].state)
        assert {'type': 'csmh', 'order': 1} == json.loads(history[2].state)

    @override_settings(ENABLE_CSMH_EXTENDED=False, ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=False)
    def test_get_history_false_false(self):
        student_module = StudentModule.objects.all()
        history = BaseStudentModuleHistory.get_history(student_module)
        assert len(history) == 0

    @override_settings(ENABLE_CSMH_EXTENDED=True, ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=True)
    def test_get_history_limit(self):
        student_module = StudentModule.objects.all()

        history = BaseStudentModuleHistory.get_history(student_module, limit=2)
        assert [json.loads(entry.state) for entry in history] == [
            {'type': 'csmhe', 'order': 3},
            {'type': 'csmhe', 'order': 2},
        ]

        # Once the extended table runs out, the rest of the limit comes from the older table.
        history = BaseStudentModuleHistory.get_history(student_module, limit=4)
        assert [json.loads(entry.state) for entry in history] == [
            {'type': 'csmhe', 'order': 3},
            {'type': 'csmhe', 'order': 2},
            {'type': 'csmhe', 'order': 1},
            {'type': 'csmh', 'order': 3},
        ]

    @override_settings(ENABLE_CSMH_EXTENDED=True, ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=True)
    def test_get_history_without_state(self):
        history = BaseStudentModuleHistory.get_history(StudentModule.objects.all(), include_state=False)

        assert all('state' in entry.get_deferred_fields() for entry in history)
        assert [entry.state_size for entry in history] == [
            len(json.dumps({'type': table, 'order': order}))
            for table in ('csmhe', 'csmh')
            for order in (3, 2, 1)
        ]

    @ddt.data(
        (True, True, 6),
        (True, False, 3),
        (False, True, 3),
        (False, False, 0),
    )
    @ddt.unpack
    def test_get_history_count(self, csmh_extended, multiple_tables, expected_count):
        with override_settings(
            ENABLE_CSMH_EXTENDED=csmh_extended,
            ENABLE_READING_FROM_MULTIPLE_HISTORY_TABLES=multiple_tables,
        ):
            assert BaseStudentModuleHistory.get_history_count(StudentModule.objects.all()) == expected_count
