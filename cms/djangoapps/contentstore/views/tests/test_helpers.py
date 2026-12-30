"""
Unit tests for helpers.py.
"""

from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import quote

import ddt

from cms.djangoapps.contentstore.tests.utils import CourseTestCase
from xmodule.modulestore.tests.factories import (  # pylint: disable=wrong-import-order
    BlockFactory,
    LibraryFactory,
)

from ... import helpers
from ...helpers import xblock_embed_lms_url, xblock_lms_url, xblock_studio_url, xblock_type_display_name


class HelpersTestCase(CourseTestCase):
    """
    Unit tests for helpers.py.
    """

    def test_xblock_studio_url(self):

        # Verify course URL
        course_url = f'/course/{str(self.course.id)}'
        self.assertEqual(xblock_studio_url(self.course), course_url)  # noqa: PT009

        # Verify chapter URL
        chapter = BlockFactory.create(parent_location=self.course.location, category='chapter',
                                      display_name="Week 1")
        self.assertEqual(  # noqa: PT009
            xblock_studio_url(chapter),
            f'{course_url}?show={quote(str(chapter.location).encode())}'
        )

        # Verify sequential URL
        sequential = BlockFactory.create(parent_location=chapter.location, category='sequential',
                                         display_name="Lesson 1")
        self.assertEqual(  # noqa: PT009
            xblock_studio_url(sequential),
            f'{course_url}?show={quote(str(sequential.location).encode())}'
        )

        # Verify unit URL
        vertical = BlockFactory.create(parent_location=sequential.location, category='vertical',
                                       display_name='Unit')
        self.assertEqual(xblock_studio_url(vertical), f'/container/{vertical.location}')  # noqa: PT009

        # Verify child vertical URL
        child_vertical = BlockFactory.create(parent_location=vertical.location, category='vertical',
                                             display_name='Child Vertical')
        self.assertEqual(xblock_studio_url(child_vertical), f'/container/{child_vertical.location}')  # noqa: PT009

        # Verify video URL
        video = BlockFactory.create(parent_location=child_vertical.location, category="video",
                                    display_name="My Video")
        self.assertIsNone(xblock_studio_url(video))  # noqa: PT009
        # Verify video URL with find_parent=True
        self.assertEqual(xblock_studio_url(video, find_parent=True), f'/container/{child_vertical.location}')  # noqa: PT009  # pylint: disable=line-too-long

        # Verify library URL
        library = LibraryFactory.create()
        expected_url = f'/library/{str(library.location.library_key)}'
        self.assertEqual(xblock_studio_url(library), expected_url)  # noqa: PT009

    @patch('cms.djangoapps.contentstore.helpers.configuration_helpers.get_value')
    def test_xblock_lms_url(self, mock_get_value: Mock):
        mock_get_value.return_value = 'lms.example.com'

        # Verify chapter URL
        chapter = BlockFactory.create(
            parent_location=self.course.location, category='chapter', display_name="Week 1"
        )
        self.assertEqual(  # noqa: PT009
            xblock_lms_url(chapter),
            f"lms.example.com/courses/{chapter.location.course_key}/jump_to/{chapter.location}"
        )

        # Verify sequential URL
        sequential = BlockFactory.create(
            parent_location=chapter.location, category='sequential', display_name="Lesson 1"
        )
        self.assertEqual(  # noqa: PT009
            xblock_lms_url(sequential),
            f"lms.example.com/courses/{sequential.location.course_key}/jump_to/{sequential.location}"
        )

    @patch('cms.djangoapps.contentstore.helpers.configuration_helpers.get_value')
    def test_xblock_embed_lms_url(self, mock_get_value: Mock):
        mock_get_value.return_value = 'lms.example.com'

        # Verify chapter URL
        chapter = BlockFactory.create(
            parent_location=self.course.location, category='chapter', display_name="Week 1"
        )
        self.assertEqual(xblock_embed_lms_url(chapter), f"lms.example.com/xblock/{chapter.location}")  # noqa: PT009

        # Verify sequential URL
        sequential = BlockFactory.create(
            parent_location=chapter.location, category='sequential', display_name="Lesson 1"
        )
        self.assertEqual(xblock_embed_lms_url(sequential), f"lms.example.com/xblock/{sequential.location}")  # noqa: PT009  # pylint: disable=line-too-long

    def test_xblock_type_display_name(self):

        # Verify chapter type display name
        chapter = BlockFactory.create(parent_location=self.course.location, category='chapter')
        self.assertEqual(xblock_type_display_name(chapter), 'Section')  # noqa: PT009
        self.assertEqual(xblock_type_display_name('chapter'), 'Section')  # noqa: PT009

        # Verify sequential type display name
        sequential = BlockFactory.create(parent_location=chapter.location, category='sequential')
        self.assertEqual(xblock_type_display_name(sequential), 'Subsection')  # noqa: PT009
        self.assertEqual(xblock_type_display_name('sequential'), 'Subsection')  # noqa: PT009

        # Verify unit type display names
        vertical = BlockFactory.create(parent_location=sequential.location, category='vertical')
        self.assertEqual(xblock_type_display_name(vertical), 'Unit')  # noqa: PT009
        self.assertEqual(xblock_type_display_name('vertical'), 'Unit')  # noqa: PT009

        # Verify child vertical type display name
        child_vertical = BlockFactory.create(parent_location=vertical.location, category='vertical',
                                             display_name='Child Vertical')
        self.assertEqual(xblock_type_display_name(child_vertical), 'Vertical')  # noqa: PT009

        # Verify video type display names
        video = BlockFactory.create(parent_location=vertical.location, category="video")
        self.assertEqual(xblock_type_display_name(video), 'Video')  # noqa: PT009
        self.assertEqual(xblock_type_display_name('video'), 'Video')  # noqa: PT009

        # Verify split test type display names
        split_test = BlockFactory.create(parent_location=vertical.location, category="split_test")
        self.assertEqual(xblock_type_display_name(split_test), 'Content Experiment')  # noqa: PT009
        self.assertEqual(xblock_type_display_name('split_test'), 'Content Experiment')  # noqa: PT009


@ddt.ddt
class ImportTranscriptsTestCase(TestCase):
    """
    Unit tests for importing a library video's transcripts into VAL when it is copied into a course.
    """

    @ddt.data(
        "transcript-en.srt",
        # Value stored by library transcript uploads before openedx-platform#39367 was fixed.
        "static/transcript-en.srt",
    )
    @patch.object(helpers, "create_or_update_video_transcript")
    @patch.object(helpers.content_staging_api, "get_staged_content_static_file_data")
    def test_library_transcript_is_imported(self, transcripts_value, mock_get_file_data, mock_create_transcript):
        mock_get_file_data.return_value = b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"
        block = Mock(transcripts={"en": transcripts_value}, edx_video_id="video-id")
        static_files = [Mock(filename="static/transcript-en.srt")]

        helpers._import_transcripts(block, staged_content_id=1, static_files=static_files)  # pylint: disable=protected-access

        mock_create_transcript.assert_called_once()
        assert mock_create_transcript.call_args.kwargs["video_id"] == "video-id"
        assert mock_create_transcript.call_args.kwargs["language_code"] == "en"

    @patch.object(helpers, "create_or_update_video_transcript")
    @patch.object(helpers.content_staging_api, "get_staged_content_static_file_data")
    def test_transcript_without_file_name_is_skipped(self, mock_get_file_data, mock_create_transcript):
        """
        A ``<transcript>`` OLX element without ``src`` stores ``None``; it must not break the other languages.
        """
        mock_get_file_data.return_value = b"1\n00:00:00,000 --> 00:00:01,000\nHola\n"
        block = Mock(transcripts={"en": None, "es": "transcript-es.srt"}, edx_video_id="video-id")
        static_files = [Mock(filename="static/transcript-es.srt")]

        helpers._import_transcripts(block, staged_content_id=1, static_files=static_files)  # pylint: disable=protected-access

        mock_create_transcript.assert_called_once()
        assert mock_create_transcript.call_args.kwargs["language_code"] == "es"
