"""
Tests of the archive storage configuration, the archive naming and the archive deletion.
"""
import re
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, InMemoryStorage
from django.test import SimpleTestCase, override_settings
from opaque_keys.edx.keys import UsageKey

from ..storage import ARCHIVE_PREFIX, archive_path, delete_archive, get_archive_storage


class ArchivePathTest(SimpleTestCase):
    """
    Archive names are made of digests, never of author-controlled strings.
    """
    usage_key = UsageKey.from_string("block-v1:Org+Course+Run+type@html+block@intro_text")

    def test_name_is_the_prefix_and_digests_only(self):
        path = archive_path(self.usage_key, "a" * 64)

        assert re.fullmatch(rf"{ARCHIVE_PREFIX}/[0-9a-f]+/[0-9a-f]+-[0-9a-f]+\.zip", path)
        assert path == archive_path(self.usage_key, "a" * 64)
        assert path != archive_path(self.usage_key, "b" * 64)

    def test_branch_and_version_do_not_change_the_name(self):
        published = self.usage_key.for_branch("published-branch").for_version("0123456789abcdef01234567")

        assert archive_path(published, "a" * 64) == archive_path(self.usage_key, "a" * 64)

    def test_blocks_of_a_course_share_its_prefix_and_never_a_name(self):
        other = self.usage_key.course_key.make_usage_key("html", "other_text")
        folder, name = archive_path(self.usage_key, "a" * 64).rsplit("/", 1)
        other_folder, other_name = archive_path(other, "a" * 64).rsplit("/", 1)

        assert folder == other_folder
        assert name != other_name


class ArchiveStorageTest(SimpleTestCase):
    """
    The storage is ``STORAGES["offline_content"]`` when it is configured, else the default storage.
    """

    def test_default_is_the_default_storage(self):
        assert isinstance(get_archive_storage(), FileSystemStorage)

    @override_settings(STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        "offline_content": {"BACKEND": "django.core.files.storage.InMemoryStorage", "OPTIONS": {"location": "/x"}},
    })
    def test_configured_storage_with_its_options(self):
        storage = get_archive_storage()

        assert isinstance(storage, InMemoryStorage)
        assert storage.location == "/x"


class DeleteArchiveTest(SimpleTestCase):
    """
    Deleting an archive removes its file from the archive storage; an empty path or a missing file is not an error.
    """

    def test_delete_removes_the_file_and_tolerates_empty_and_missing_paths(self):
        backend = "django.core.files.storage.FileSystemStorage"
        with TemporaryDirectory() as location, override_settings(STORAGES={
            **settings.STORAGES, "offline_content": {"BACKEND": backend, "OPTIONS": {"location": location}},
        }):
            storage = get_archive_storage()
            path = storage.save(f"{ARCHIVE_PREFIX}/archive.zip", ContentFile(b"zip"))

            delete_archive("")
            assert storage.exists(path)
            delete_archive(path)
            assert not storage.exists(path)
            delete_archive(path)
