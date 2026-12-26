"""
Tests of the offline content API, the read functions on their own and the passes against a fixture course.
"""
from contextlib import ExitStack
from datetime import timedelta
from functools import partial
from unittest import mock

import pytest
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey
from web_fragments.fragment import Fragment
from xblock.core import XBlock

from openedx.core.djangoapps.waffle_utils.models import WaffleFlagCourseOverrideModel
from xmodule.course_block import CourseBlock
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.split_mongo.runtime import SplitModuleStoreRuntime
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory, LibraryFactory, check_mongo_calls_range

from .. import api, blocks, manifest
from ..data import GeneratedArchive, Outcome, PassResult
from ..models import OfflineArchive, OfflineCourse
from ..storage import get_archive_storage
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import FOR_UPDATE, INCAPABLE_BLOCK_TYPE, OfflineContentTestCase, canonical, row_locks_in_sql

BRANCH, VERSION = "published-branch", "0123456789abcdef01234567"
#: Leaves whose type has ``content_view``, and the MongoDB reads a pass over them may make: one bulk operation reads
#: the course a few times, while outside one each leaf's publish time is a read of its own.
MANY_LEAVES, FEW_READS = 20, 5


def publish_after_the_first(read_name, publish):
    """
    Patch the API's function ``read_name`` so that ``publish`` runs right after its first call, as a publish in
    another process would while the pass waits for the course's lock.
    """
    read = getattr(api, read_name)

    def read_then_publish(course_key, **kwargs):
        result = read(course_key, **kwargs)
        if reads.call_count == 1:
            publish()
        return result

    reads = mock.Mock(side_effect=read_then_publish)
    return mock.patch.object(api, read_name, reads)


def locks_and_version_reads(function, course_key):
    """
    Call ``function`` with ``course_key`` and return, in order, its locks of the course row (``"lock"``) and its
    reads of the published version (``"version"``).
    """
    calls, read_version = mock.Mock(), api._published_version  # pylint: disable=protected-access
    with mock.patch.object(manifest, "lock_course", wraps=manifest.lock_course) as lock, \
            mock.patch.object(api, "_published_version", wraps=read_version) as version:
        calls.attach_mock(lock, "lock")
        calls.attach_mock(version, "version")
        function(course_key)

    return [name for name, _, _ in calls.mock_calls]


class OfflineCapableBlock(XBlock):
    """
    A block type that implements ``content_view``; it stands in for the blocks that opt in.
    """

    def content_view(self, context=None):  # pylint: disable=unused-argument
        """
        The offline rendering of the block.
        """
        return Fragment("<p>offline</p>")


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


@override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
class GenerateCourseTest(OfflineContentTestCase):
    """
    ``generate_course`` records the leaf blocks of the published branch and nothing else.
    """

    def test_records_leaf_blocks_of_the_published_branch(self):
        result = api.generate_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.DONE, unsupported=3)
        rows = self.rows()
        assert set(rows) == {canonical(leaf) for leaf in self.leaves}
        assert self.version() is not None
        for row in rows.values():
            assert row.status == OfflineArchive.Status.UNSUPPORTED
            assert row.detail == ""
            assert (row.built_on, row.built_with_inherited_settings) == (None, "")
            assert row.block_type == INCAPABLE_BLOCK_TYPE

    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_block_with_content_view_is_pending(self):
        capable = BlockFactory.create(parent=self.vertical, category="offline_capable")

        result = api.generate_course(self.course_key)

        assert (result.supported, result.unsupported) == (1, 3)
        row = self.rows()[canonical(capable)]
        assert row.status == OfflineArchive.Status.PENDING
        assert row.block_type == "offline_capable"
        assert row.detail == ""
        assert (row.built_on, row.built_with_inherited_settings) == (None, "")

    def test_disabled_course_is_left_alone(self):
        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, False), self.assertLogs(api.log, "INFO") as logs:
            result = api.generate_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.DISABLED)
        assert logs.records[-1].getMessage() == f"Offline content for {self.course_key}: disabled; nothing generated."
        assert not OfflineArchive.objects.exists()

    def test_a_course_override_turns_generation_on_for_that_course_only(self):
        other_key = CourseKey.from_string("course-v1:Org+Other+Run")
        WaffleFlagCourseOverrideModel.objects.create(
            waffle_flag=ENABLE_OFFLINE_CONTENT.name, course_id=self.course_key, enabled=True
        )

        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, False):
            result = api.generate_course(self.course_key)
            other = api.generate_course(other_key)

        assert result.outcome == Outcome.DONE
        assert set(self.rows()) == {canonical(leaf) for leaf in self.leaves}
        assert other == PassResult(other_key, Outcome.DISABLED)

    def test_course_not_available_on_mobile_is_left_alone(self):
        api.generate_course(self.course_key)
        path = self.give_archive(self.rows()[canonical(self.first)])
        version = self.version()
        self.remove_and_publish(self.second)
        self.make_unavailable_on_mobile()

        with self.assertLogs(api.log, "INFO") as logs:
            result = api.generate_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.NOT_AVAILABLE_ON_MOBILE)
        assert logs.records[-1].getMessage() == (
            f"Offline content for {self.course_key}: not available on mobile; nothing generated."
        )
        rows = self.rows()
        assert set(rows) == {canonical(leaf) for leaf in self.leaves}
        first = rows[canonical(self.first)]
        assert (first.status, first.path) == (OfflineArchive.Status.GENERATED, path)
        assert get_archive_storage().exists(path)
        assert self.version() == version

    def test_the_published_version_is_read_under_the_course_lock(self):
        assert locks_and_version_reads(api.generate_course, self.course_key) == ["lock", "version"]

    def test_the_published_version_of_a_course_not_found_is_read_under_the_course_lock(self):
        api.generate_course(self.course_key)  # the course row to lock
        self.store.delete_course(self.course_key, self.user.id)

        assert locks_and_version_reads(api.generate_course, self.course_key) == ["lock", "version"]

    def test_a_first_pass_over_a_course_published_again_since_it_was_read_writes_only_its_course_row(self):
        publish = partial(BlockFactory.create, parent=self.vertical, category=INCAPABLE_BLOCK_TYPE)

        with publish_after_the_first("_published_course", publish), self.assertLogs(api.log, "INFO") as logs:
            result = api.generate_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.PUBLISHED_AGAIN)
        assert logs.records[-1].getMessage() == (
            f"Offline content for {self.course_key}: published again since this pass read it; left to the next pass."
        )
        assert self.version() is not None
        assert not OfflineArchive.objects.exists()

    def test_a_key_with_a_branch_reads_the_published_course(self):
        BlockFactory.create(parent=self.vertical, category=INCAPABLE_BLOCK_TYPE, publish_item=False)

        api.generate_course(self.course_key.for_branch(ModuleStoreEnum.BranchName.draft))

        assert set(self.rows()) == {canonical(leaf) for leaf in self.leaves}

    def test_a_key_that_differs_only_in_case_removes_nothing(self):
        api.generate_course(self.course_key)

        result = api.generate_course(self.course_key.replace(org=self.course_key.org.upper()))

        assert (result.outcome, result.removed) == (Outcome.NOT_FOUND, 0)
        assert len(self.rows()) == 3

    def test_a_pass_reads_no_diagnostics_of_the_rows(self):
        api.generate_course(self.course_key)

        with CaptureQueriesContext(connection) as queries:
            api.generate_course(self.course_key)

        table = '"offline_content_offlinearchive"'
        reads = [query["sql"] for query in queries if query["sql"].startswith(f"SELECT {table}")]
        assert reads
        assert not [sql for sql in reads if "content_hash" in sql or "skipped_assets" in sql]

    def test_publish_does_not_rewrite_unsupported_rows(self):
        api.generate_course(self.course_key)
        before = {row.usage_key: row.modified for row in OfflineArchive.objects.all()}
        self.first.display_name = "Changed"
        self.store.update_item(self.first, self.user.id)
        self.store.publish(self.course.location, self.user.id)

        api.generate_course(self.course_key)

        assert {row.usage_key: row.modified for row in OfflineArchive.objects.all()} == before

    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_rows_of_supported_blocks_keep_their_state(self):
        capable = [BlockFactory.create(parent=self.vertical, category="offline_capable") for _ in range(5)]
        api.generate_course(self.course_key)
        generated, failed, declined, declined_without_reason, _ = (self.rows()[canonical(block)] for block in capable)
        path = self.give_archive(generated)
        OfflineArchive.objects.filter(pk=failed.pk).update(status=OfflineArchive.Status.FAILED, detail="error")
        OfflineArchive.objects.filter(pk=declined.pk).update(status=OfflineArchive.Status.UNSUPPORTED, detail="no")
        OfflineArchive.objects.filter(pk=declined_without_reason.pk).update(  # not bare: it has a built_on
            status=OfflineArchive.Status.UNSUPPORTED, built_on=timezone.now()
        )
        version = self.version()
        before = {key: (row.status, row.detail, row.path, row.built_on) for key, row in self.rows().items()}
        for block in capable:
            block.display_name = "Changed"
            self.store.update_item(block, self.user.id)
        self.store.publish(self.vertical.location, self.user.id)

        api.generate_course(self.course_key)

        assert {key: (row.status, row.detail, row.path, row.built_on) for key, row in self.rows().items()} == before
        assert get_archive_storage().exists(path)
        assert self.version() == version

    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_a_bare_row_turns_pending_when_its_type_gains_content_view(self):
        capable = BlockFactory.create(parent=self.vertical, category="offline_capable")
        api.generate_course(self.course_key)
        before = self.rows()[canonical(capable)]
        OfflineArchive.objects.filter(pk=before.pk).update(status=OfflineArchive.Status.UNSUPPORTED)

        api.generate_course(self.course_key)

        row = self.rows()[canonical(capable)]
        assert (row.status, row.built_on) == (OfflineArchive.Status.PENDING, None)
        assert row.modified > before.modified

    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_the_render_list_holds_new_pending_failed_and_out_of_date_rows_and_changes_none(self):
        capable = BlockFactory.create(parent=self.vertical, category="offline_capable")
        with self.assertLogs(api.log, "INFO") as logs:
            assert api.generate_course(self.course_key).to_render == 1  # a new row; the three bare rows, never
        assert logs.records[-1].getMessage().endswith(": 1 supported, 3 unsupported, 0 removed, 1 to render.")
        published = api._published_course(self.course_key)  # pylint: disable=protected-access
        leaf = next(leaf for leaf in published.leaves if leaf.supported)
        row = self.rows()[canonical(capable)]
        path = self.give_archive(row)
        built = {"built_on": leaf.published_on, "built_with_inherited_settings": leaf.settings_hash}
        older, other = {"built_on": leaf.published_on - timedelta(seconds=1)}, {"built_with_inherited_settings": "0"}
        generated = {"status": OfflineArchive.Status.GENERATED, "path": path, **built}
        declined = {"status": OfflineArchive.Status.UNSUPPORTED, "detail": "declined", **built}
        cases = [
            ("pending", {"status": OfflineArchive.Status.PENDING, **built}, 1),
            ("failed", {"status": OfflineArchive.Status.FAILED, "detail": "error", **built}, 1),
            ("generated", generated, 0),
            ("generated from an older publish", {**generated, **older}, 1),
            ("generated with other settings", {**generated, **other}, 1),
            ("declined", declined, 0),
            ("declined from an older publish", {**declined, **older}, 1),
        ]
        for name, case, listed in cases:
            with self.subTest(name):
                fields = {"detail": "", "path": "", "built_on": None, "built_with_inherited_settings": "", **case}
                OfflineArchive.objects.filter(pk=row.pk).update(**fields)

                result = self.commit(api.generate_course, self.course_key)

                assert result.to_render == listed
                assert OfflineArchive.objects.values(*fields).get(pk=row.pk) == fields
        assert get_archive_storage().exists(path)

    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_only_the_leaves_whose_type_has_content_view_are_hashed(self):
        capable = BlockFactory.create(parent=self.vertical, category="offline_capable")

        with mock.patch.object(blocks, "settings_hash", wraps=blocks.settings_hash) as hashed:
            api.generate_course(self.course_key)

        assert [canonical(call.args[0]) for call in hashed.call_args_list] == [canonical(capable)]

    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_a_pass_makes_few_mongodb_reads_whatever_the_number_of_leaves(self):
        for _ in range(MANY_LEAVES):
            BlockFactory.create(parent=self.vertical, category="offline_capable")

        with check_mongo_calls_range(max_finds=FEW_READS):
            api.generate_course(self.course_key)

    def test_a_course_not_available_on_mobile_loads_no_block_below_it(self):
        self.make_unavailable_on_mobile()
        with mock.patch.object(
            SplitModuleStoreRuntime, "xblock_from_json", autospec=True,
            side_effect=SplitModuleStoreRuntime.xblock_from_json,
        ) as load:
            api.generate_course(self.course_key)
            api.prune_course(self.course_key)

        assert {call.args[3].type for call in load.call_args_list} <= {"course"}

    def test_a_row_that_exists_already_fails_the_pass_and_leaves_only_the_course_row(self):
        bulk_create = OfflineArchive.objects.bulk_create

        def insert_first(rows, **kwargs):
            OfflineArchive.objects.create(course_id=rows[0].course_id, usage_key=rows[0].usage_key)
            return bulk_create(rows, **kwargs)

        with mock.patch.object(OfflineArchive.objects, "bulk_create", side_effect=insert_first), \
                pytest.raises(IntegrityError):
            api.generate_course(self.course_key)

        assert self.version() is not None
        assert not OfflineArchive.objects.exists()

    def test_a_leaf_in_two_units_is_recorded_once(self):
        sequential = self.store.get_item(self.store.get_parent_location(self.vertical.location))
        unit = BlockFactory.create(parent=sequential, category="vertical")
        with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course_key):
            unit = self.store.get_item(unit.location)
            unit.children.append(self.first.location)
            self.store.update_item(unit, self.user.id)
        self.store.publish(unit.location, self.user.id)

        result = api.generate_course(self.course_key)

        assert (result.supported, result.unsupported) == (0, 3)
        assert set(self.rows()) == {canonical(leaf) for leaf in self.leaves}

    def test_the_leaves_are_the_blocks_whose_type_cannot_have_children_in_course_order(self):
        BlockFactory.create(parent=self.vertical, category="split_test")  # a container without children
        last = BlockFactory.create(parent=self.vertical, category=INCAPABLE_BLOCK_TYPE)

        leaves = api._published_course(self.course_key).leaves  # pylint: disable=protected-access

        assert [leaf.usage_key for leaf in leaves] == [canonical(leaf) for leaf in (*self.leaves, last)]

    def test_removed_block_loses_row_and_archive(self):
        api.generate_course(self.course_key)
        path = self.give_archive(self.rows()[canonical(self.second)])
        self.remove_and_publish(self.second)

        result = self.commit(api.generate_course, self.course_key)

        assert result.removed == 1
        assert set(self.rows()) == {canonical(self.first), canonical(self.third)}
        assert not get_archive_storage().exists(path)

    def test_block_that_stops_being_generated_loses_its_archive_and_build(self):
        api.generate_course(self.course_key)
        row = self.rows()[canonical(self.first)]
        row.built_on, row.built_with_inherited_settings = timezone.now(), "f" * 64
        path = self.give_archive(row)

        self.commit(api.generate_course, self.course_key)

        row.refresh_from_db()
        assert row.status == OfflineArchive.Status.UNSUPPORTED
        assert (row.path, row.built_on, row.built_with_inherited_settings) == ("", None, "")
        assert not get_archive_storage().exists(path)

    def test_course_that_is_not_found_loses_its_rows(self):
        api.generate_course(self.course_key)
        self.store.delete_course(self.course_key, self.user.id)

        with self.assertLogs(api.log, "INFO") as logs:
            result = api.generate_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.NOT_FOUND, removed=3)
        assert logs.records[-1].getMessage() == (
            f"Offline content for {self.course_key}: course not found; 3 row(s) removed."
        )
        assert not self.rows()

    def test_a_course_not_found_and_then_published_again_loses_nothing(self):
        api.generate_course(self.course_key)
        path = self.give_archive(self.rows()[canonical(self.first)])
        version = self.version()

        # Read as not found, while the course index under the lock has a published version.
        with mock.patch.object(api, "_published_course", return_value=None), self.assertLogs(api.log, "INFO") as logs:
            result = self.commit(api.generate_course, self.course_key)

        assert result == PassResult(self.course_key, Outcome.PUBLISHED_AGAIN)
        assert logs.records[-1].getMessage() == (
            f"Offline content for {self.course_key}: published again since this pass read it; left to the next pass."
        )
        assert len(self.rows()) == 3
        assert get_archive_storage().exists(path)
        assert self.version() == version

    def test_removing_a_generated_row_moves_the_version(self):
        api.generate_course(self.course_key)
        self.give_archive(self.rows()[canonical(self.second)])
        version = self.version()
        self.remove_and_publish(self.second)

        api.generate_course(self.course_key)

        assert self.version() not in (None, version)

    def test_a_row_that_stops_being_generated_moves_the_version(self):
        api.generate_course(self.course_key)
        self.give_archive(self.rows()[canonical(self.first)])
        version = self.version()

        api.generate_course(self.course_key)

        assert self.version() not in (None, version)

    def test_version_moves_once_per_pass(self):
        api.generate_course(self.course_key)
        for leaf in self.leaves:
            self.give_archive(self.rows()[canonical(leaf)])
        self.remove_and_publish(self.second)

        with mock.patch.object(manifest, "move_version") as move:
            api.generate_course(self.course_key)

        move.assert_called_once_with(OfflineCourse.objects.get(course_key=self.course_key).pk)

    def give_archives_and_remove_one(self):
        """
        Give the first and second rows archives and remove the second block: the next pass demotes the first row
        and removes the second. Return the archive paths and the version.
        """
        api.generate_course(self.course_key)
        paths = [self.give_archive(self.rows()[canonical(leaf)]) for leaf in (self.first, self.second)]
        self.remove_and_publish(self.second)
        return paths, self.version()

    def test_a_failed_archive_delete_leaves_the_others_deleted_and_the_pass_committed(self):
        _, version = self.give_archives_and_remove_one()
        delete, attempted = api._delete_archive, []  # pylint: disable=protected-access

        def fail_the_first(path):
            attempted.append(path)
            if len(attempted) == 1:
                raise OSError("storage")
            delete(path)

        with mock.patch.object(api, "_delete_archive", side_effect=fail_the_first), \
                self.assertLogs(api.log, "ERROR") as logs:
            self.commit(api.generate_course, self.course_key)

        assert [get_archive_storage().exists(path) for path in attempted] == [True, False]
        assert logs.records[-1].getMessage().startswith(f"Offline content for {self.course_key}: the archive ")
        rows = self.rows()
        assert set(rows) == {canonical(self.first), canonical(self.third)}
        assert rows[canonical(self.first)].status == OfflineArchive.Status.UNSUPPORTED
        assert self.version() not in (None, version)

    def test_archives_stay_when_the_caller_rolls_back(self):
        paths, _ = self.give_archives_and_remove_one()

        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            api.generate_course(self.course_key)
            transaction.set_rollback(True)

        assert all(get_archive_storage().exists(path) for path in paths)
        assert len(self.rows()) == 3

    def test_a_failed_version_move_leaves_the_rows_and_archives_as_they_were(self):
        paths, version = self.give_archives_and_remove_one()
        before = {usage_key: (row.status, row.path) for usage_key, row in self.rows().items()}

        with mock.patch.object(manifest, "move_version", side_effect=RuntimeError), pytest.raises(RuntimeError):
            self.commit(api.generate_course, self.course_key)

        assert {usage_key: (row.status, row.path) for usage_key, row in self.rows().items()} == before
        assert all(get_archive_storage().exists(path) for path in paths)
        assert self.version() == version

    def test_version_stays_when_no_generated_row_changes(self):
        api.generate_course(self.course_key)
        version = self.version()
        failed = self.rows()[canonical(self.first)]
        failed.status = OfflineArchive.Status.FAILED
        failed.save()
        self.remove_and_publish(self.second)

        result = api.generate_course(self.course_key)

        assert self.rows()[canonical(self.first)].status == OfflineArchive.Status.UNSUPPORTED
        assert result.removed == 1
        assert self.version() == version


class SettingsHashTest(OfflineContentTestCase):
    """
    A leaf's settings hash moves with the settings it inherits, whether every learner may see it, and the course's
    language and custom CSS and JavaScript, and with nothing else.
    """

    def hashes(self):
        """
        The settings hash of every leaf of the published course, by usage key, as if every leaf's type had
        ``content_view``.
        """
        with mock.patch.object(blocks, "supports_offline_content", return_value=True):
            course = api._published_course(self.course_key)  # pylint: disable=protected-access
        return {leaf.usage_key: leaf.settings_hash for leaf in course.leaves}

    def update(self, location, **fields):
        """
        Give the block at ``location`` the values of ``fields``; a course, a section and a subsection publish at once.
        """
        block = self.store.get_item(location)
        for name, value in fields.items():
            setattr(block, name, value)
        self.store.update_item(block, self.user.id)

    def test_a_course_setting_changes_the_hash_of_every_leaf_that_does_not_set_it_itself(self):
        with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course_key):  # as in the CMS
            self.update(self.first.location, max_attempts=5)
        self.store.publish(self.vertical.location, self.user.id)
        leaves = {canonical(leaf) for leaf in self.leaves}
        changes = [
            ("showanswer", "never", leaves),
            ("max_attempts", 3, leaves - {canonical(self.first)}),  # the first leaf keeps its own value
            ("language", "fr", leaves),
            ("course_wide_css", ["/static/course.css"], leaves),
            ("course_wide_js", ["/static/course.js"], leaves),
            ("display_name", "Renamed", set()),  # not a setting an archive is built with
        ]
        for name, value, changed in changes:
            with self.subTest(name):
                before = self.hashes()

                self.update(self.course.location, **{name: value})

                after = self.hashes()
                assert {key for key in before if after[key] != before[key]} == changed

    def test_a_subsection_setting_changes_the_hashes_of_its_leaves_only(self):
        sequential = BlockFactory.create(parent=BlockFactory.create(parent=self.course, category="chapter"),
                                         category="sequential")
        BlockFactory.create(parent=BlockFactory.create(parent=sequential, category="vertical"),
                            category=INCAPABLE_BLOCK_TYPE)
        subsection = self.store.get_parent_location(self.vertical.location)
        for name, value in (("show_correctness", "never"), ("is_time_limited", True), ("is_proctored_enabled", True)):
            with self.subTest(name):
                before, was = self.hashes(), getattr(self.store.get_item(subsection), name)

                self.update(subsection, **{name: value})

                after = self.hashes()
                self.update(subsection, **{name: was})  # each on its own: timed or proctored is one reason
                assert {key for key in before if after[key] != before[key]} == {canonical(leaf) for leaf in self.leaves}

    def test_a_section_hidden_above_a_unit_with_its_own_value_changes_the_hashes_of_its_leaves(self):
        with self.store.branch_setting(ModuleStoreEnum.Branch.draft_preferred, self.course_key):
            self.update(self.vertical.location, visible_to_staff_only=False)  # what the leaves inherit
        self.store.publish(self.vertical.location, self.user.id)
        before = self.hashes()

        self.update(self.vertical.get_parent().get_parent().location, visible_to_staff_only=True)

        after = self.hashes()
        assert {key for key in before if after[key] != before[key]} == {canonical(leaf) for leaf in self.leaves}


class PruneCourseTest(OfflineContentTestCase):
    """
    ``prune_course`` removes what must no longer exist and keeps the rest.
    """

    def setUp(self):
        super().setUp()
        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, True):
            api.generate_course(self.course_key)

    def test_disabled_course_loses_everything(self):
        path = self.give_archive(self.rows()[canonical(self.first)])
        version = self.version()

        result = self.commit(api.prune_course, self.course_key)

        assert result == PassResult(self.course_key, Outcome.DISABLED, removed=3)
        assert not self.rows()
        assert not get_archive_storage().exists(path)
        assert self.version() not in (None, version)

    def test_a_failed_version_move_leaves_a_disabled_course_as_it_was(self):
        path = self.give_archive(self.rows()[canonical(self.first)])

        with mock.patch.object(manifest, "move_version", side_effect=RuntimeError), pytest.raises(RuntimeError):
            self.commit(api.prune_course, self.course_key)

        assert len(self.rows()) == 3
        assert get_archive_storage().exists(path)

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_a_key_with_a_branch_prunes_against_the_published_course(self):
        self.store.delete_item(self.third.location, self.user.id)  # deleted in the draft, still published

        result = self.commit(api.prune_course, self.course_key.for_branch(ModuleStoreEnum.BranchName.draft))

        assert (result.course_key, result.removed) == (self.course_key, 0)
        assert len(self.rows()) == 3

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_enabled_course_keeps_published_blocks(self):
        self.remove_and_publish(self.third)

        result = api.prune_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.DONE, removed=1)
        assert set(self.rows()) == {canonical(self.first), canonical(self.second)}

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    @XBlock.register_temp_plugin(OfflineCapableBlock, "offline_capable")
    def test_a_prune_reads_only_the_keys_of_the_leaves(self):
        BlockFactory.create(parent=self.vertical, category="offline_capable")
        published_on = SplitModuleStoreRuntime.get_published_on
        spies = [
            mock.patch.object(blocks, "supports_offline_content"),
            mock.patch.object(blocks, "settings_hash"),
            mock.patch.object(SplitModuleStoreRuntime, "get_published_on", autospec=True, side_effect=published_on),
            *(mock.patch.object(CourseBlock, name, new_callable=mock.PropertyMock)
              for name in ("language", "course_wide_css", "course_wide_js")),
        ]

        with ExitStack() as stack:
            reads = [stack.enter_context(spy) for spy in spies]
            result = api.prune_course(self.course_key)

        assert [read.call_count for read in reads] == [0] * len(spies)
        assert result == PassResult(self.course_key, Outcome.DONE)

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_course_that_is_not_found_loses_everything(self):
        path = self.give_archive(self.rows()[canonical(self.first)])
        self.store.delete_course(self.course_key, self.user.id)

        result = self.commit(api.prune_course, self.course_key)

        assert result == PassResult(self.course_key, Outcome.NOT_FOUND, removed=3)
        assert not self.rows()
        assert not get_archive_storage().exists(path)

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_course_not_available_on_mobile_loses_everything(self):
        path = self.give_archive(self.rows()[canonical(self.first)])
        version = self.version()
        self.make_unavailable_on_mobile()

        result = self.commit(api.prune_course, self.course_key)

        assert result == PassResult(self.course_key, Outcome.NOT_AVAILABLE_ON_MOBILE, removed=3)
        assert not self.rows()
        assert not get_archive_storage().exists(path)
        assert self.version() not in (None, version)

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_a_course_published_again_since_this_prune_read_it_loses_nothing(self):
        def publish_and_generate():
            BlockFactory.create(parent=self.vertical, category=INCAPABLE_BLOCK_TYPE)
            api.generate_course(self.course_key)

        with publish_after_the_first("_published_keys", publish_and_generate), \
                self.assertLogs(api.log, "INFO") as logs:
            result = api.prune_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.PUBLISHED_AGAIN)
        assert logs.records[-1].getMessage().endswith("since this pass read it; nothing removed, run the prune again.")
        assert len(self.rows()) == 4

    def test_the_published_version_is_read_under_the_course_lock(self):
        for enabled in (True, False):  # with the flag off, the version the prune compares is read before the lock
            with self.subTest(enabled=enabled), override_waffle_flag(ENABLE_OFFLINE_CONTENT, enabled):
                assert locks_and_version_reads(api.prune_course, self.course_key)[-2:] == ["lock", "version"]

    def test_a_disabled_course_published_since_this_prune_read_its_version_loses_nothing(self):
        publish = partial(BlockFactory.create, parent=self.vertical, category=INCAPABLE_BLOCK_TYPE)

        with publish_after_the_first("_published_version", publish), self.assertLogs(api.log, "INFO") as logs:
            result = api.prune_course(self.course_key)

        assert result == PassResult(self.course_key, Outcome.PUBLISHED_AGAIN)
        assert logs.records[-1].getMessage() == (
            f"Offline content for {self.course_key}: published again since this pass read it; nothing removed, "
            "run the prune again."
        )
        assert len(self.rows()) == 3

    def test_every_pass_locks_the_course_row_before_archive_rows(self):
        def generate_a_course_not_found(course_key):
            self.store.delete_course(course_key, self.user.id)
            api.generate_course(course_key)

        self.remove_and_publish(self.third)
        passes = [("generate", True, api.generate_course), ("prune", True, api.prune_course),
                  ("generate a course not found", True, generate_a_course_not_found),
                  ("prune with the flag off", False, api.prune_course)]
        for name, enabled, function in passes:
            with self.subTest(name), override_waffle_flag(ENABLE_OFFLINE_CONTENT, enabled):
                with row_locks_in_sql(), CaptureQueriesContext(connection) as queries:
                    function(self.course_key)

                manifest_sql = [  # the course table where it is locked: generation ensures its row beforehand
                    query["sql"] for query in queries
                    if "offline_content_offlinearchive" in query["sql"] or query["sql"].endswith(FOR_UPDATE)
                ]
                assert '"offline_content_offlinecourse"' in manifest_sql[0]
                assert [sql for sql in manifest_sql if sql.endswith(FOR_UPDATE)] == manifest_sql[:1]  # its only lock
                assert any('"offline_content_offlinearchive"' in sql for sql in manifest_sql[1:])


class CourseKeysTest(ModuleStoreTestCase):
    """
    The courses of the platform are listed from the course index, a page at a time and in key order.
    """

    def test_courses_come_a_page_at_a_time_in_key_order(self):
        keys = sorted((CourseFactory.create().id for _ in range(3)), key=str)
        LibraryFactory.create()

        with mock.patch.object(manifest, "BATCH_SIZE", 1), CaptureQueriesContext(connection) as queries:
            listed = list(api.iter_course_keys())
        with mock.patch.object(manifest, "BATCH_SIZE", 1):
            resumed = list(api.iter_course_keys(start_after=keys[0]))

        assert listed == keys
        assert resumed == keys[1:]
        assert len([query for query in queries if "splitmodulestorecourseindex" in query["sql"]]) == 4
