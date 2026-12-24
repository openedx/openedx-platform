"""
Tests for StartDateTransformer.
"""


from datetime import timedelta
from unittest.mock import patch

import ddt
from django.test.utils import override_settings
from django.utils.timezone import now

from common.djangoapps.student.tests.factories import BetaTesterFactory
from lms.djangoapps.courseware.access_utils import check_start_date

from ...api import get_course_blocks
from ..start_date import DEFAULT_START_DATE, StartDateTransformer
from .helpers import BlockParentsMapTestCase, update_block


@ddt.ddt
class StartDateTransformerTestCase(BlockParentsMapTestCase):
    """
    StartDateTransformer Test
    """
    STUDENT = 1
    BETA_USER = 2
    TRANSFORMER_CLASS_TO_TEST = StartDateTransformer

    class StartDateType:
        """
        Use constant enum types for deterministic ddt test method names (rather than dynamically generated timestamps)
        """
        released = 1
        future = 2
        default = 3

        TODAY = now()
        LAST_MONTH = TODAY - timedelta(days=30)
        NEXT_MONTH = TODAY + timedelta(days=30)

        @classmethod
        def start(cls, enum_value):
            """
            Returns a start date for the given enum value
            """
            if enum_value == cls.released:
                return cls.LAST_MONTH
            elif enum_value == cls.future:
                return cls.NEXT_MONTH
            else:
                return DEFAULT_START_DATE

    def setUp(self):
        super().setUp()
        self.beta_user = BetaTesterFactory(course_key=self.course.id, username='beta_tester', password=self.password)
        course = self.get_block(0)
        course.days_early_for_beta = 33
        update_block(course)

    # Following test cases are based on BlockParentsMapTestCase.parents_map:
    #        0
    #     /     \
    #    1       2
    #   / \     / \
    #  3   4   /   5
    #       \ /
    #        6
    @override_settings(DISABLE_START_DATES=False)
    @ddt.data(
        (STUDENT, {}, {}, {}),
        (STUDENT, {0: StartDateType.default}, {}, {}),
        (STUDENT, {0: StartDateType.future}, {}, {}),
        (STUDENT, {0: StartDateType.released}, {0, 1, 2, 3, 4, 5, 6}, {}),

        # has_access checks on block directly and doesn't follow negative access set on parent/ancestor (i.e., 0)
        (STUDENT, {1: StartDateType.released}, {}, {1, 3, 4, 6}),
        (STUDENT, {2: StartDateType.released}, {}, {2, 5}),
        (STUDENT, {1: StartDateType.released, 2: StartDateType.released}, {}, {1, 2, 3, 4, 5, 6}),

        # DAG conflicts: has_access relies on field inheritance so it takes only the value from the first parent-chain
        (STUDENT, {0: StartDateType.released, 4: StartDateType.future}, {0, 1, 2, 3, 5, 6}, {6}),
        (
            STUDENT,
            {0: StartDateType.released, 2: StartDateType.released, 4: StartDateType.future},
            {0, 1, 2, 3, 5, 6},
            {6},
        ),
        (STUDENT, {0: StartDateType.released, 2: StartDateType.future, 4: StartDateType.released}, {0, 1, 3, 4, 6}, {}),

        # beta user cases
        (BETA_USER, {}, {}, {}),
        (BETA_USER, {0: StartDateType.default}, {}, {}),
        (BETA_USER, {0: StartDateType.future}, {0, 1, 2, 3, 4, 5, 6}, {}),
        (BETA_USER, {0: StartDateType.released}, {0, 1, 2, 3, 4, 5, 6}, {}),

        (
            BETA_USER,
            {0: StartDateType.released, 2: StartDateType.default, 5: StartDateType.future},
            {0, 1, 3, 4, 6},
            {5},
        ),
        (BETA_USER, {1: StartDateType.released, 2: StartDateType.default}, {}, {1, 3, 4, 6}),
        (BETA_USER, {0: StartDateType.released, 4: StartDateType.future}, {0, 1, 2, 3, 4, 5, 6}, {}),
        (BETA_USER, {0: StartDateType.released, 4: StartDateType.default}, {0, 1, 2, 3, 5, 6}, {6}),
    )
    @ddt.unpack
    def test_block_start_date(
            self,
            user_type,
            start_date_type_values,
            expected_student_visible_blocks,
            blocks_with_differing_student_access
    ):
        for idx, start_date_type in start_date_type_values.items():
            block = self.get_block(idx)
            block.start = self.StartDateType.start(start_date_type)
            update_block(block)

        self.assert_transform_results(
            self.beta_user if user_type == self.BETA_USER else self.student,
            expected_student_visible_blocks,
            blocks_with_differing_student_access,
            self.transformers,
        )

    @override_settings(DISABLE_START_DATES=False)
    @ddt.data(
        (STUDENT, {0, 1, 2}),
        (BETA_USER, {0, 1, 2, 3}),
    )
    @ddt.unpack
    def test_mixed_start_dates_and_beta_days(self, user_type, expected_visible_blocks):
        """
        Blocks that share a start date but not days_early_for_beta, or the
        other way around, are each decided on their own values, and each
        distinct pair of values is checked once.
        """
        #        0         Starts last month, 33 days early for beta testers (from setUp).
        #     /     \
        #    1       2     1 inherits both from 0. 2 is 10 days early.
        #   / \     / \
        #  3   4   /   5   3, 4 and 5 start next month. 3 inherits 33 days early,
        #       \ /        4 is 10 days early, and 5 inherits 10 days early from 2.
        #        6         Starts in two months, 33 days early.
        #
        # That makes five distinct (days_early_for_beta, merged start) pairs:
        # (33, last month) for 0 and 1, (10, last month) for 2, (33, next
        # month) for 3, (10, next month) for 4 and 5, and (33, in two months)
        # for 6. Beta testers can see 3, but not 4, 5 or 6.
        for idx, days_early_for_beta, start in (
            (2, 10, None),
            (3, None, self.StartDateType.NEXT_MONTH),
            (4, 10, self.StartDateType.NEXT_MONTH),
            (5, None, self.StartDateType.NEXT_MONTH),
            (6, 33, self.StartDateType.TODAY + timedelta(days=60)),
        ):
            block = self.get_block(idx)
            if days_early_for_beta is not None:
                block.days_early_for_beta = days_early_for_beta
            if start is not None:
                block.start = start
            update_block(block)
        course = self.get_block(0)
        course.start = self.StartDateType.LAST_MONTH
        update_block(course)

        user = self.beta_user if user_type == self.BETA_USER else self.student
        self.assert_transform_results(user, expected_visible_blocks, transformers=self.transformers)

        # Ask for has_scheduled_content too, so that blocks are checked in that
        # scan as well as in the filter. Each distinct pair is still checked
        # only once.
        with patch(
            'lms.djangoapps.course_blocks.transformers.start_date.check_start_date', wraps=check_start_date
        ) as mock_check_start_date:
            block_structure = get_course_blocks(
                user, self.course.location, self.transformers, include_has_scheduled_content=True
            )
        assert set(block_structure) == {self.xblock_keys[idx] for idx in expected_visible_blocks}
        assert block_structure.get_xblock_field(self.course.location, 'has_scheduled_content')
        assert mock_check_start_date.call_count == 5
