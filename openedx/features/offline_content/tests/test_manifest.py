"""
Tests of the manifest's reads and writes that the API tests do not reach.
"""
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from xmodule.modulestore.tests.factories import BlockFactory

from .. import api, manifest
from ..models import OfflineArchive, OfflineCourse
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import FOR_UPDATE, INCAPABLE_BLOCK_TYPE, OfflineContentTestCase, canonical, row_locks_in_sql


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


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class ApplyChangesTest(OfflineContentTestCase):
    """
    Updates and removals apply to rows only while they are as they were read, and in batches.
    """

    def setUp(self):
        super().setUp()
        api.generate_course(self.course_key)

    def read(self, block):
        """
        The row of ``block`` as a pass reads it.
        """
        course_id = OfflineCourse.objects.get(course_key=self.course_key).pk
        return manifest.archive_rows(course_id)[canonical(block)]

    def test_a_row_demoted_since_it_was_read_does_not_move_the_version(self):
        self.give_archive(self.rows()[canonical(self.first)])
        stale = self.read(self.first)
        OfflineArchive.objects.filter(pk=stale.pk).update(status=OfflineArchive.Status.UNSUPPORTED, path="")
        version = manifest.move_version(self.course_key)

        result = manifest.apply_changes(self.course_key, [(stale, {"status": OfflineArchive.Status.UNSUPPORTED})])

        assert result == (0, [])
        assert self.version() == version

    def test_a_row_generated_since_it_was_read_goes_with_its_archive_and_moves_the_version(self):
        OfflineArchive.objects.filter(usage_key=canonical(self.second)).update(status=OfflineArchive.Status.PENDING)
        stale = self.read(self.second)
        path = self.give_archive(self.rows()[canonical(self.second)])
        version = manifest.move_version(self.course_key)

        result = manifest.apply_changes(self.course_key, removals=[stale])

        assert result == (1, [path])
        assert canonical(self.second) not in self.rows()
        assert self.version() not in (None, version)

    def test_rows_changed_or_deleted_since_they_were_read_are_left_as_they_are(self):
        changed, deleted = self.read(self.first), self.read(self.second)
        path = self.give_archive(self.rows()[canonical(self.first)])
        OfflineArchive.objects.filter(pk=deleted.pk).delete()
        pending = {"status": OfflineArchive.Status.PENDING}

        manifest.apply_changes(self.course_key, [(changed, pending), (deleted, pending)])

        rows = self.rows()
        assert (rows[canonical(self.first)].status, rows[canonical(self.first)].path) == ("generated", path)
        assert canonical(self.second) not in rows

    def test_a_row_rebuilt_or_failed_again_since_it_was_read_is_left_as_it_is(self):
        fourth = BlockFactory.create(parent=self.vertical, category=INCAPABLE_BLOCK_TYPE)
        api.generate_course(self.course_key)
        for leaf in self.leaves:
            self.give_archive(self.rows()[canonical(leaf)])
        failed = {"status": OfflineArchive.Status.FAILED, "detail": "timeout"}
        OfflineArchive.objects.filter(usage_key=canonical(fourth)).update(**failed)
        read = [self.read(leaf) for leaf in (*self.leaves, fourth)]
        rebuilds = [  # another file, a later publish, other settings, another failure
            {"path": f"{read[0].path}.new"}, {"built_on": timezone.now()}, {"built_with_inherited_settings": "f" * 64},
            {"detail": "error"},
        ]
        for row, rebuild in zip(read, rebuilds, strict=True):
            OfflineArchive.objects.filter(pk=row.pk).update(**rebuild)
        fields = ("pk", "status", "detail", "path", "built_on", "built_with_inherited_settings")
        before = set(OfflineArchive.objects.values_list(*fields))
        demote = {"status": OfflineArchive.Status.UNSUPPORTED, "path": ""}

        manifest.apply_changes(self.course_key, [(row, demote) for row in read])

        assert set(OfflineArchive.objects.values_list(*fields)) == before

    def test_rows_are_inserted_a_batch_at_a_time(self):
        OfflineArchive.objects.all().delete()

        with mock.patch.object(manifest, "BATCH_SIZE", 2), CaptureQueriesContext(connection) as queries:
            api.generate_course(self.course_key)

        assert len(self.rows()) == 3
        inserts = [query for query in queries if query["sql"].startswith("INSERT")]
        assert len(inserts) == 2
        assert all('"offline_content_offlinearchive"' in query["sql"] for query in inserts)

    def test_rows_are_locked_and_deleted_a_batch_at_a_time(self):
        course_id = OfflineCourse.objects.get(course_key=self.course_key).pk

        with mock.patch.object(manifest, "BATCH_SIZE", 2), row_locks_in_sql(), \
                CaptureQueriesContext(connection) as queries:
            removed, _ = manifest.apply_changes(self.course_key, removals=manifest.archive_rows(course_id).values())

        locks_and_deletes = [  # each statement's verb and the number of rows it names
            (sql.split()[0], sql.split(" IN (")[1].split(")")[0].count(",") + 1)
            for sql in (query["sql"] for query in queries if '"offline_content_offlinearchive"' in query["sql"])
            if sql.endswith(FOR_UPDATE) or sql.startswith("DELETE")
        ]
        assert removed == 3
        assert locks_and_deletes == [("SELECT", 2), ("DELETE", 2), ("SELECT", 1), ("DELETE", 1)]
