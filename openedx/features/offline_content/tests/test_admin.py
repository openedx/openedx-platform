"""
Tests of the read-only admin of the manifest.
"""
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from opaque_keys.edx.keys import CourseKey

from common.djangoapps.student.tests.factories import TEST_PASSWORD, UserFactory

from ..models import OfflineArchive, OfflineCourse


class ReadOnlyAdminTest(TestCase):
    """
    A superuser can browse and search both models in the admin and can never add, change or delete a row; an
    archive's settings hash is in its detail view, not in the list.
    """

    def setUp(self):
        super().setUp()
        course_key = CourseKey.from_string("course-v1:Org+Course+Run")
        self.course = OfflineCourse.objects.create(course_key=course_key, version="v1")
        self.archive = OfflineArchive.objects.create(
            course=self.course, usage_key=course_key.make_usage_key("html", "intro")
        )
        operator = UserFactory(is_staff=True, is_superuser=True)
        self.client.login(username=operator.username, password=TEST_PASSWORD)

    def test_rows_are_shown_and_never_written(self):
        for row in (self.archive, self.course):
            name = f"admin:offline_content_{type(row).__name__.lower()}"
            assert self.client.get(reverse(f"{name}_change", args=[row.pk])).status_code == 200
            assert self.client.get(reverse(f"{name}_add")).status_code == 403
            assert self.client.post(reverse(f"{name}_change", args=[row.pk])).status_code == 403
            assert self.client.post(reverse(f"{name}_delete", args=[row.pk]), {"post": "yes"}).status_code == 403

    def test_the_settings_hash_is_shown_in_the_detail_view_only(self):
        settings_hash = "f" * 64
        OfflineArchive.objects.filter(pk=self.archive.pk).update(built_with_inherited_settings=settings_hash)

        changelist = self.client.get(reverse("admin:offline_content_offlinearchive_changelist")).content.decode()
        detail = self.client.get(reverse("admin:offline_content_offlinearchive_change", args=[self.archive.pk]))

        assert "column-built_on" in changelist
        assert settings_hash not in changelist
        assert settings_hash in detail.content.decode()

    def test_search_is_by_key_prefix(self):
        searches = [
            (self.archive, str(self.archive.usage_key)),
            (self.archive, "block-v1:Org+Course+Run"),  # a course's rows
            (self.course, str(self.course.course_key)),
        ]
        for row, term in searches:
            url = reverse(f"admin:offline_content_{type(row).__name__.lower()}_changelist")
            assert list(self.client.get(url, {"q": term}).context["cl"].result_list) == [row]
            assert not self.client.get(url, {"q": "Course+Run"}).context["cl"].result_list
        archives = reverse("admin:offline_content_offlinearchive_changelist")
        assert not self.client.get(archives, {"q": "course-v1:Org+Course"}).context["cl"].result_list

    def test_a_page_of_archives_makes_no_query_per_row(self):
        url = reverse("admin:offline_content_offlinearchive_changelist")
        self.client.get(url)
        with CaptureQueriesContext(connection) as one_row:
            self.client.get(url)
        for run in ("Run1", "Run2"):
            course_key = CourseKey.from_string(f"course-v1:Org+Course+{run}")
            course = OfflineCourse.objects.create(course_key=course_key, version="v1")
            OfflineArchive.objects.create(course=course, usage_key=course_key.make_usage_key("html", "intro"))

        with CaptureQueriesContext(connection) as three_rows:
            response = self.client.get(url)

        assert len(response.context["cl"].result_list) == 3
        assert len(three_rows) == len(one_row)
