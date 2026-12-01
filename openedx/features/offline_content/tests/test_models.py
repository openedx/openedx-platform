"""
Tests of the manifest models.
"""
import pytest
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from opaque_keys.edx.keys import CourseKey

from ..models import OfflineArchive, OfflineCourse


class ManifestModelsTest(TestCase):
    """
    The database keeps one row per block and one per course, compares keys with case, starts an archive row with
    no build recorded, and never deletes a course's row under its archive rows.
    """
    course_key = CourseKey.from_string("course-v1:Org+Course+Run")

    def setUp(self):
        super().setUp()
        self.course = OfflineCourse.objects.create(course_key=self.course_key, version="a")
        self.usage_key = self.course_key.make_usage_key("html", "intro")
        self.archive = OfflineArchive.objects.create(course=self.course, usage_key=self.usage_key)

    def test_second_row_for_a_block_or_a_course_is_refused(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            OfflineArchive.objects.create(course=self.course, usage_key=self.usage_key)
        with pytest.raises(IntegrityError), transaction.atomic():
            OfflineCourse.objects.create(course_key=self.course_key, version="b")

    def test_keys_that_differ_only_in_case_are_different(self):
        other_case = CourseKey.from_string("course-v1:org+Course+Run")
        other_course = OfflineCourse.objects.create(course_key=other_case, version="b")
        other_archive = OfflineArchive.objects.create(
            course=self.course, usage_key=self.course_key.make_usage_key("html", "Intro")
        )

        assert OfflineCourse.objects.get(course_key=self.course_key) == self.course
        assert OfflineCourse.objects.get(course_key=other_case) == other_course
        assert OfflineArchive.objects.get(usage_key=self.usage_key) == self.archive
        assert OfflineArchive.objects.get(usage_key=other_archive.usage_key) == other_archive

    def test_a_new_row_records_no_build(self):
        self.archive.refresh_from_db()

        assert (self.archive.built_on, self.archive.built_with_inherited_settings) == (None, "")

    def test_a_course_with_archive_rows_is_never_deleted(self):
        with pytest.raises(ProtectedError):
            OfflineCourse.objects.filter(pk=self.course.pk).delete()

        assert OfflineArchive.objects.filter(course=self.course).exists()
