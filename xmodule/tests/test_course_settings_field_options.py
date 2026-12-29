"""
Tests for xmodule.course_settings_field_options.

The option lists mirror enums defined elsewhere (capa_block, xblock.scorable,
xmodule.data). These tests fail if the two drift apart, so the Advanced
Settings API never offers a choice the platform does not accept, nor misses
one it does.
"""

from unittest import TestCase

import ddt
from xblock.scorable import ShowCorrectness

from xmodule.capa_block import ProblemBlock
from xmodule.course_settings_field_options import (
    CERTIFICATES_DISPLAY_BEHAVIOR_FIELD_OPTIONS,
    RERANDOMIZE_FIELD_OPTIONS,
    SHOW_CORRECTNESS_FIELD_OPTIONS,
    SHOWANSWER_FIELD_OPTIONS,
)
from xmodule.data import CertificatesDisplayBehaviors

ALL_OPTION_LISTS = (
    SHOWANSWER_FIELD_OPTIONS,
    RERANDOMIZE_FIELD_OPTIONS,
    SHOW_CORRECTNESS_FIELD_OPTIONS,
    CERTIFICATES_DISPLAY_BEHAVIOR_FIELD_OPTIONS,
)


def _values(options):
    return [option["value"] for option in options]


@ddt.ddt
class CourseSettingsFieldOptionsTest(TestCase):
    """
    The course-level option lists stay in sync with their source enums.
    """

    @ddt.data(*ALL_OPTION_LISTS)
    def test_options_are_well_formed(self, options):
        assert options, "option list must not be empty"
        for option in options:
            assert set(option) == {"display_name", "value"}
            assert option["display_name"]
        assert len(set(_values(options))) == len(options), "values must be unique"

    @ddt.data(
        ("showanswer", SHOWANSWER_FIELD_OPTIONS),
        ("rerandomize", RERANDOMIZE_FIELD_OPTIONS),
        ("show_correctness", SHOW_CORRECTNESS_FIELD_OPTIONS),
    )
    @ddt.unpack
    def test_matches_problem_level_values(self, field_name, options):
        """
        Course-level choices match the problem-level field's choices, in order.
        """
        problem_field = ProblemBlock.fields[field_name]
        assert _values(options) == _values(problem_field.values)

    def test_show_correctness_values_are_known(self):
        known = {value for name, value in vars(ShowCorrectness).items() if name.isupper()}
        assert set(_values(SHOW_CORRECTNESS_FIELD_OPTIONS)) <= known

    def test_certificates_display_behavior_matches_enum(self):
        assert _values(CERTIFICATES_DISPLAY_BEHAVIOR_FIELD_OPTIONS) == [
            behavior.value for behavior in CertificatesDisplayBehaviors
        ]
