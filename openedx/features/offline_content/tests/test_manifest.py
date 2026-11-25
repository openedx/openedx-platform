"""
Tests of the manifest's reads and writes that the API tests do not reach.
"""
from django.test import TestCase
from opaque_keys.edx.keys import CourseKey

from .. import manifest
from ..models import OfflineCourse


class MoveVersionTest(TestCase):
    """
    A course's version moves to a value it has never had.
    """
    course_key = CourseKey.from_string("course-v1:Org+Course+Run")

    def test_every_move_gives_a_version_the_course_never_had(self):
        versions = [manifest.move_version(self.course_key) for _ in range(2)]
        OfflineCourse.objects.all().delete()
        versions.append(manifest.move_version(self.course_key))

        assert len(set(versions)) == 3
        assert OfflineCourse.objects.get(course_key=self.course_key).version == versions[-1]
