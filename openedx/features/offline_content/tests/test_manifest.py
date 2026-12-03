"""
Tests of the manifest's reads and writes that the API tests do not reach.
"""
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from .. import api, manifest
from ..models import OfflineArchive, OfflineCourse
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import OfflineContentTestCase, canonical


class MoveVersionTest(TestCase):
    """
    A course's version moves to a value it has never had.
    """
    course_key = CourseKey.from_string("course-v1:Org+Course+Run")

    def test_every_move_gives_a_version_the_course_never_had(self):
        versions = []

        for _ in range(2):  # the second time, after the course's row was removed and created again
            course_id = manifest.lock_course(self.course_key, create=True)
            versions.append(OfflineCourse.objects.get(pk=course_id).version)
            manifest.move_version(course_id)
            versions.append(OfflineCourse.objects.get(pk=course_id).version)
            OfflineCourse.objects.all().delete()

        assert len(set(versions)) == 4


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class ApplyChangesTest(OfflineContentTestCase):
    """
    A pass's changes are applied a batch of rows per statement, each transition setting exactly its fields.
    """

    def setUp(self):
        super().setUp()
        api.generate_course(self.course_key)
        self.course_id = OfflineCourse.objects.get(course_key=self.course_key).pk

    def test_rows_are_inserted_a_batch_at_a_time(self):
        OfflineArchive.objects.all().delete()

        with mock.patch.object(manifest, "BATCH_SIZE", 2), CaptureQueriesContext(connection) as queries:
            api.generate_course(self.course_key)

        assert len(self.rows()) == 3
        inserts = [query for query in queries if query["sql"].startswith("INSERT")]
        assert len(inserts) == 2
        assert all('"offline_content_offlinearchive"' in query["sql"] for query in inserts)

    def test_each_change_is_applied_a_batch_of_rows_per_statement(self):
        keys = [self.course_key.make_usage_key("html", str(number)) for number in range(6)]
        OfflineArchive.objects.bulk_create(
            OfflineArchive(course_id=self.course_id, usage_key=key, status="generated", path=f"{key.block_id}.zip")
            for key in keys
        )
        rows = manifest.archive_rows(self.course_id)
        promote = [rows[canonical(leaf)].pk for leaf in self.leaves]  # bare rows
        demote, removals = [rows[key] for key in keys[:3]], [rows[key] for key in keys[3:]]

        with mock.patch.object(manifest, "BATCH_SIZE", 2), CaptureQueriesContext(connection) as queries:
            paths = manifest.apply_changes(self.course_id, promote=promote, demote=demote, removals=removals)

        statements = [query["sql"] for query in queries]
        archive_writes = [  # each statement's verb and the number of rows it names
            (sql.split()[0], sql.split(" IN (")[1].count(",") + 1) for sql in statements[:-1]
            if '"offline_content_offlinearchive"' in sql
        ]
        assert archive_writes == [("UPDATE", 2), ("UPDATE", 1)] * 2 + [("DELETE", 2), ("DELETE", 1)]
        assert len(statements) == 7
        assert statements[-1].startswith('UPDATE "offline_content_offlinecourse" SET "version"')
        assert statements[-1].endswith(f'"id" = {self.course_id}')
        assert sorted(paths) == [f"{key.block_id}.zip" for key in keys]

    def test_the_transitions_set_exactly_their_fields(self):
        promoted, demoted, untouched = (canonical(leaf) for leaf in self.leaves)
        earlier = timezone.now() - timedelta(days=1)
        OfflineArchive.objects.filter(usage_key=demoted).update(
            status="generated", detail="d", path="p.zip", content_hash="c" * 64, size=3, generated_at=earlier,
            built_on=earlier, built_with_inherited_settings="s" * 64, skipped_assets=[{"url": "a.png"}],
        )
        rows = manifest.archive_rows(self.course_id)
        before = {row["usage_key"]: row for row in OfflineArchive.objects.values()}

        manifest.apply_changes(self.course_id, promote=[rows[promoted].pk], demote=[rows[demoted]])

        after = {row["usage_key"]: row for row in OfflineArchive.objects.values()}
        bare = {
            "status": "unsupported", "detail": "", "path": "", "content_hash": "", "size": 0, "generated_at": None,
            "built_on": None, "built_with_inherited_settings": "", "skipped_assets": [],
        }
        assert after[promoted] == {**before[promoted], "status": "pending", "modified": after[promoted]["modified"]}
        assert after[demoted] == {**before[demoted], **bare, "modified": after[demoted]["modified"]}
        assert after[promoted]["modified"] > before[promoted]["modified"]
        assert after[demoted]["modified"] > before[demoted]["modified"]
        assert after[untouched] == before[untouched]
