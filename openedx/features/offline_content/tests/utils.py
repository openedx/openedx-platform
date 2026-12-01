"""
Helpers shared by the tests of the offline content application.
"""
import shutil
import tempfile
from contextlib import contextmanager
from unittest import mock

from django.core.files.base import ContentFile
from django.db import connection
from django.test import override_settings

from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory

from .. import api
from ..models import OfflineArchive
from ..storage import archive_path, get_archive_storage

#: A leaf block type that has no ``content_view`` and never will: the applications download videos themselves
#: (ADR-003, decision 3), so the fixtures do not depend on what the block packages implement.
INCAPABLE_BLOCK_TYPE = "video"
#: What :func:`row_locks_in_sql` writes where a database that locks rows writes ``FOR UPDATE``.
FOR_UPDATE = "/* FOR UPDATE */"


def canonical(block):
    """
    The usage key of ``block`` as the manifest stores it: without branch and version.
    """
    return block.location.for_branch(None).version_agnostic()


@contextmanager
def row_locks_in_sql():
    """
    Show ``select_for_update`` in the SQL of the test database, which locks no rows and leaves it out: a statement
    that locks its rows ends with :data:`FOR_UPDATE`, a comment that changes nothing.
    """
    with mock.patch.object(connection.features, "has_select_for_update", True), \
            mock.patch.object(connection.ops, "for_update_sql", return_value=FOR_UPDATE):
        yield


class OfflineContentTestCase(ModuleStoreTestCase):
    """
    A published course with one unit of three leaf blocks, and an isolated archive storage.
    """

    def setUp(self):
        super().setUp()
        storage_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, storage_dir, ignore_errors=True)
        settings_override = override_settings(STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            "offline_content": {
                "BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": storage_dir},
            },
        })
        settings_override.enable()
        self.addCleanup(settings_override.disable)

        self.course = CourseFactory.create(mobile_available=True)
        self.course_key = self.course.id
        chapter = BlockFactory.create(parent=self.course, category="chapter")
        sequential = BlockFactory.create(parent=chapter, category="sequential")
        self.vertical = BlockFactory.create(parent=sequential, category="vertical")
        self.leaves = [BlockFactory.create(parent=self.vertical, category=INCAPABLE_BLOCK_TYPE) for _ in range(3)]
        self.first, self.second, self.third = self.leaves

    def rows(self):
        """
        The manifest rows of the course by usage key.
        """
        return {row.usage_key: row for row in OfflineArchive.objects.filter(course__course_key=self.course_key)}

    def remove_and_publish(self, block):
        """
        Delete ``block`` and publish its parent unit, as Studio does.
        """
        self.store.delete_item(block.location, self.user.id)
        self.store.publish(self.vertical.location, self.user.id)

    def give_archive(self, row):
        """
        Store a file for ``row`` and mark it generated; return the storage name.
        """
        path = archive_path(row.usage_key, "0" * 64)
        get_archive_storage().save(path, ContentFile(b"zip"))
        row.status = OfflineArchive.Status.GENERATED
        row.path = path
        row.save()
        return path

    def make_unavailable_on_mobile(self):
        """
        Turn the course's "Mobile Course Available" setting off; course settings publish at once.
        """
        course = self.store.get_course(self.course_key)
        course.mobile_available = False
        self.store.update_item(course, self.user.id)

    def commit(self, function, *args, **kwargs):
        """
        Call ``function`` and run what it left for the commit, as a real transaction would.
        """
        with self.captureOnCommitCallbacks(execute=True):
            return function(*args, **kwargs)

    def version(self):
        """
        The version of the course's offline content, or None.
        """
        return api.get_course_versions([self.course_key]).get(self.course_key)
