"""
Tests for exporting OLX content.
"""


import json
import shutil
import tarfile
import unittest
from io import BytesIO
from tempfile import mkdtemp
from unittest import mock

from django.core.management import CommandError, call_command
from openedx_catalog import api as catalog_api
from openedx_catalog.models_api import CourseRun
from openedx_learning.api import associate_competency_criterion, create_competency_taxonomy
from openedx_learning.models_api import RuleType
from openedx_tagging.api import add_tag_to_taxonomy
from path import Path as path

from openedx.core.djangoapps.content_tagging.tests.test_objecttag_export_helpers import TaggedCourseMixin
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory


class TestArgParsingCourseExportOlx(unittest.TestCase):
    """
    Tests for parsing arguments for the `export_olx` management command
    """
    def test_no_args(self):
        """
        Test export command with no arguments
        """
        errstring = "Error: the following arguments are required: course_id"
        with self.assertRaisesRegex(CommandError, errstring):  # noqa: PT027
            call_command('export_olx')


class TestCourseExportOlx(TaggedCourseMixin, ModuleStoreTestCase):
    """
    Test exporting OLX content from a course or library.
    """

    def test_invalid_course_key(self):
        """
        Test export command with an invalid course key.
        """
        errstring = "Unparsable course_id"
        with self.assertRaisesRegex(CommandError, errstring):  # noqa: PT027
            call_command('export_olx', 'InvalidCourseID')

    def test_course_key_not_found(self):
        """
        Test export command with a valid course key that doesn't exist.
        """
        errstring = "Invalid course_id"
        with self.assertRaisesRegex(CommandError, errstring):  # noqa: PT027
            call_command('export_olx', 'x/y/z')

    def create_dummy_course(self, store_type):
        """Create small course."""
        course = CourseFactory.create(default_store=store_type)
        self.assertTrue(  # noqa: PT009
            modulestore().has_course(course.id),
            f"Could not find course in {store_type}"
        )
        return course.id

    def check_export_file(self, tar_file, course_key, with_tags=False):
        """Check content of export file."""
        names = tar_file.getnames()
        dirname = "{0.org}-{0.course}-{0.run}".format(course_key)  # noqa: UP032
        self.assertIn(dirname, names)  # noqa: PT009
        # Check if some of the files are present, without being exhaustive.
        self.assertIn(f"{dirname}/about", names)  # noqa: PT009
        self.assertIn(f"{dirname}/about/overview.html", names)  # noqa: PT009
        self.assertIn(f"{dirname}/assets/assets.xml", names)  # noqa: PT009
        assert tar_file.extractfile(f"{dirname}/assets/assets.xml").read() == b'<assets/>'
        self.assertIn(f"{dirname}/policies", names)  # noqa: PT009
        if with_tags:
            self.assertIn(f"{dirname}/tags.csv", names)  # noqa: PT009
        else:
            self.assertNotIn(f"{dirname}/tags.csv", names)  # noqa: PT009

    def test_export_course(self):
        test_course_key = self.create_dummy_course(ModuleStoreEnum.Type.split)
        tmp_dir = path(mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir)
        filename = tmp_dir / 'test.tar.gz'
        call_command('export_olx', '--output', filename, str(test_course_key))
        with tarfile.open(filename) as tar_file:
            self.check_export_file(tar_file, test_course_key)

    def test_export_course_stdout(self):
        """Check content of stdout."""

        class BytesIOBufferWrapper:
            """wrapper to facilitate operations with a BytesIO as a buffer"""

            def __init__(self, bytes_io):
                self.bytes_io = bytes_io
                self.buffer = bytes_io

        test_course_key = self.create_dummy_course(ModuleStoreEnum.Type.split)
        output_wrapper = BytesIOBufferWrapper(BytesIO())
        call_command('export_olx', str(test_course_key), stdout=output_wrapper)
        output_wrapper.bytes_io.seek(0)
        output = output_wrapper.bytes_io.read()
        with tarfile.open(fileobj=BytesIO(output), mode="r:gz") as tar_file:
            self.check_export_file(tar_file, test_course_key)

    def test_export_course_with_tags(self):
        tmp_dir = path(mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir)
        filename = tmp_dir / 'test.tar.gz'
        call_command('export_olx', '--output', filename, str(self.course.id))
        with tarfile.open(filename) as tar_file:
            self.check_export_file(tar_file, self.course.id, with_tags=True)

    def _add_criterion(self):
        """
        Creates a competency with one criterion on the sequential, through openedx-core's public API.
        """
        try:
            catalog_api.get_course_run(self.course.id)
        except CourseRun.DoesNotExist:
            catalog_api.create_course_run_for_modulestore_course_with(self.course.id, title=self.course.display_name)
        taxonomy = create_competency_taxonomy(name='Competencies')
        tag = add_tag_to_taxonomy(taxonomy, 'Critical Thinking')
        associate_competency_criterion(
            tag.id,
            str(self.sequential.location),
            rule_type_override=RuleType.GRADE,
            rule_payload_override={'op': 'gte', 'value': 0.75, 'scale': 'percent'},
        )

    def _export_course_members(self):
        """
        Exports the tagged course and returns its tarball members as a dict of name to bytes.
        """
        tmp_dir = path(mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir)
        filename = tmp_dir / 'test.tar.gz'
        call_command('export_olx', '--output', filename, str(self.course.id))
        with tarfile.open(filename) as tar_file:
            return {
                member.name: tar_file.extractfile(member).read()
                for member in tar_file.getmembers() if member.isfile()
            }

    def test_export_course_writes_competency_criteria_beside_tags(self):
        self._add_criterion()
        course_key = self.course.id
        dirname = "{0.org}-{0.course}-{0.run}".format(course_key)  # noqa: UP032

        members = self._export_course_members()

        self.assertIn(f"{dirname}/tags.csv", members)  # noqa: PT009
        self.assertIn(f"{dirname}/competency_criteria.json", members)  # noqa: PT009
        doc = json.loads(members[f"{dirname}/competency_criteria.json"])
        assert doc["version"] == 1
        assert len(doc["competencies"]) == 1
        competency = doc["competencies"][0]
        assert competency["tag_value"] == "Critical Thinking"

        def walk(node):
            """Yield every dict in the nested structure."""
            if isinstance(node, dict):
                yield node
                for value in node.values():
                    yield from walk(value)
            elif isinstance(node, list):
                for item in node:
                    yield from walk(item)

        matches = [
            node for node in walk(competency["course_group"])
            if node.get("block_type") == "sequential" and node.get("block_id") == self.sequential.location.block_id
        ]
        assert len(matches) == 1

    def test_export_course_without_criteria_writes_tags_csv_unchanged_and_no_criteria_file(self):
        dirname = "{0.org}-{0.course}-{0.run}".format(self.course.id)  # noqa: UP032

        members = self._export_course_members()

        self.assertNotIn(f"{dirname}/competency_criteria.json", members)  # noqa: PT009
        tags_csv = members[f"{dirname}/tags.csv"].decode('utf-8').replace('\r\n', '\n')
        self.assertEqual(tags_csv, self.expected_csv.replace('\r\n', '\n'))  # noqa: PT009

    def test_export_fails_when_criteria_export_fails(self):
        self._add_criterion()
        tmp_dir = path(mkdtemp())
        self.addCleanup(shutil.rmtree, tmp_dir)
        filename = tmp_dir / 'test.tar.gz'
        with mock.patch(
            'xmodule.modulestore.xml_exporter.export_competency_criteria_for_course',
            side_effect=RuntimeError('criteria export failed'),
        ):
            with self.assertRaisesRegex(RuntimeError, 'criteria export failed'):  # noqa: PT027
                call_command('export_olx', '--output', filename, str(self.course.id))
