"""
Tests of the offline content API.
"""
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from opaque_keys.edx.keys import CourseKey

from .. import api
from ..data import GeneratedArchive
from ..models import OfflineArchive, OfflineCourse

BRANCH, VERSION = "published-branch", "0123456789abcdef01234567"


class ReadApiTest(TestCase):
    """
    The read functions make one query each, answer for keys with a branch or a version as for the keys without,
    and return plain values and data classes.
    """
    course_key = CourseKey.from_string("course-v1:Org+Course+Run")

    def setUp(self):
        super().setUp()
        course = OfflineCourse.objects.create(course_key=self.course_key, version="v1")
        OfflineCourse.objects.create(course_key=CourseKey.from_string("course-v1:Org+Other+Run"), version="v2")
        self.generated_at = timezone.now()
        self.generated_key = OfflineArchive.objects.create(
            course=course, usage_key=self.course_key.make_usage_key("html", "generated"), path="generated.zip",
            status=OfflineArchive.Status.GENERATED, size=3, generated_at=self.generated_at, content_hash="a" * 64,
        ).usage_key
        self.other_keys = [
            OfflineArchive.objects.create(
                course=course, usage_key=self.course_key.make_usage_key("html", status), status=status, path="x.zip"
            ).usage_key
            for status in ("pending", "failed", "unsupported")
        ]

    def test_course_versions(self):
        unknown = CourseKey.from_string("course-v1:Org+Unknown+Run")

        with self.assertNumQueries(1):
            versions = api.get_course_versions([self.course_key.for_branch(BRANCH).for_version(VERSION), unknown])

        assert versions == {self.course_key: "v1"}

    def test_generated_archives_only(self):
        keys = [self.generated_key.for_branch(BRANCH).for_version(VERSION), *self.other_keys]

        with CaptureQueriesContext(connection) as queries:
            archives = api.get_generated_archives(keys)

        archive = GeneratedArchive(self.generated_key, "generated.zip", 3, self.generated_at)
        assert archives == {self.generated_key: archive}
        assert len(queries) == 1
        assert "content_hash" not in queries[0]["sql"]

    def test_generated_archives_of_keys_not_asked_for_are_left_out(self):
        assert not api.get_generated_archives([self.course_key.make_usage_key("html", "unknown")])
