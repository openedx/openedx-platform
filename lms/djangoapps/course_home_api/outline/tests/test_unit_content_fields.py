"""
Tests that the course outline reads only OUTLINE_UNIT_CONTENT_FIELDS from the blocks inside units.
"""

from unittest.mock import patch

import ddt
from completion.models import BlockCompletion
from django.urls import reverse
from edx_toggles.toggles.testutils import override_waffle_flag

from cms.djangoapps.contentstore.outlines import update_outline_from_modulestore
from common.djangoapps.student.models import CourseEnrollment
from lms.djangoapps.course_api.blocks.api import get_blocks
from lms.djangoapps.course_home_api.tests.utils import BaseCourseHomeTests
from lms.djangoapps.courseware.toggles import COURSEWARE_MICROFRONTEND_NAVIGATION_SIDEBAR_BLOCKS_DISABLE_CACHING
from openedx.features.course_experience import utils as course_experience_utils
from xmodule.modulestore.tests.factories import BlockFactory  # pylint: disable=wrong-import-order


class ReadRecordingBlock(dict):
    """
    A serialized block that records which of the watched fields are read from it.

    Fields that the reader sets itself, such as the 'complete' field that the course
    navigation sidebar computes, stop being watched once they are set.
    """

    def __init__(self, block, watched_fields, reads):
        super().__init__(block)
        self._watched_fields = set(watched_fields)
        self._reads = reads

    def _record(self, *fields):
        for field in fields:
            if field in self._watched_fields:
                self._reads.add((dict.__getitem__(self, 'id'), field))

    def __getitem__(self, field):
        self._record(field)
        return super().__getitem__(field)

    def __contains__(self, field):
        self._record(field)
        return super().__contains__(field)

    def get(self, field, default=None):
        self._record(field)
        return super().get(field, default)

    def __iter__(self):
        self._record(*self._watched_fields)
        return super().__iter__()

    def keys(self):
        self._record(*self._watched_fields)
        return super().keys()

    def values(self):
        self._record(*self._watched_fields)
        return super().values()

    def items(self):
        self._record(*self._watched_fields)
        return super().items()

    def __setitem__(self, field, value):
        self._watched_fields.discard(field)
        super().__setitem__(field, value)

    def __reduce__(self):
        # Pickle (for example, into a cache) as a plain dict, without recording reads.
        return (dict, (dict(dict.items(self)),))


@ddt.ddt
@override_waffle_flag(COURSEWARE_MICROFRONTEND_NAVIGATION_SIDEBAR_BLOCKS_DISABLE_CACHING, active=True)
class OutlineUnitContentFieldsTests(BaseCourseHomeTests):
    """
    get_course_outline_block_tree() asks get_blocks() for only OUTLINE_UNIT_CONTENT_FIELDS on
    the blocks inside units. These tests fail if the outline code, or the Outline tab or course
    navigation sidebar that use it, read any other requested field from those blocks.
    """

    def setUp(self):
        super().setUp()
        # Add the content to the course's first subsection, so that get_start_block() finds it.
        chapter = self.store.get_item(self.store.get_course(self.course.id).children[0])
        sequential_location = chapter.children[0]
        unit = BlockFactory.create(parent_location=sequential_location, category='vertical')
        self.problem = BlockFactory.create(parent=unit, category='problem', graded=True, has_score=True)
        video = BlockFactory.create(parent=unit, category='video')
        html = BlockFactory.create(parent=unit, category='html')
        library = BlockFactory.create(parent=unit, category='library_content', graded=True, has_score=True)
        library_problem = BlockFactory.create(parent=library, category='problem', graded=True, has_score=True)
        nested_unit = BlockFactory.create(parent=unit, category='vertical')
        nested_problem = BlockFactory.create(parent=nested_unit, category='problem')
        # Blocks that the outline does show: content directly in a subsection, and a unit
        # directly in a section, with content.
        BlockFactory.create(parent_location=sequential_location, category='problem')
        unit_in_chapter = BlockFactory.create(parent_location=chapter.location, category='vertical')
        BlockFactory.create(parent=unit_in_chapter, category='html')
        update_outline_from_modulestore(self.course.id)
        self.inside_units = {
            str(block.location)
            for block in (self.problem, video, html, library, library_problem, nested_unit, nested_problem)
        }

    def assert_reads_only_unit_content_fields(self, url):
        """
        Fetch url normally, then with get_blocks() returning every requested field for the
        blocks inside units, and recording which of the fields the outline doesn't ask for are read.
        """
        expected = self.client.get(url)
        assert expected.status_code == 200

        reads = set()
        recording_blocks = set()

        def get_blocks_recording_reads(*args, unit_content_fields=None, **kwargs):
            assert unit_content_fields == course_experience_utils.OUTLINE_UNIT_CONTENT_FIELDS
            all_fields = get_blocks(*args, **kwargs)
            unit_fields = get_blocks(*args, unit_content_fields=unit_content_fields, **kwargs)
            left_out = set(kwargs['requested_fields']) - set(unit_content_fields)
            for block_id, block in all_fields['blocks'].items():
                if block != unit_fields['blocks'][block_id]:
                    all_fields['blocks'][block_id] = ReadRecordingBlock(block, left_out, reads)
                    recording_blocks.add(block_id)
            return all_fields

        with patch.object(course_experience_utils, 'get_blocks', side_effect=get_blocks_recording_reads):
            response = self.client.get(url)
        assert response.status_code == 200

        assert recording_blocks == self.inside_units
        assert not reads
        return expected.json(), response.json()

    @ddt.data(False, True)
    def test_course_navigation(self, is_staff):
        if is_staff:
            self.switch_to_staff()
        else:
            CourseEnrollment.enroll(self.user, self.course.id)
        url = reverse('course-home:course-navigation', args=[self.course.id])

        expected, response = self.assert_reads_only_unit_content_fields(url)
        assert response == expected

    @ddt.data(False, True)
    def test_outline_tab(self, has_completions):
        CourseEnrollment.enroll(self.user, self.course.id)
        if has_completions:
            BlockCompletion.objects.create(
                user=self.user,
                context_key=self.course.id,
                block_type='problem',
                block_key=self.problem.location,
                completion=1.0,
            )
        url = reverse('course-home:outline-tab', args=[self.course.id])

        expected, response = self.assert_reads_only_unit_content_fields(url)
        # Without completions, the resume URL is that of the problem that get_start_block() finds.
        if not has_completions:
            assert expected['resume_course']['url'].endswith(str(self.problem.location))
        assert response['resume_course'] == expected['resume_course']
        assert response['course_blocks'] == expected['course_blocks']
