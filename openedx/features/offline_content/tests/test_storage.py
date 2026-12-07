"""
Tests of the archive storage configuration and the archive deletion.
"""
from unittest import mock

from django.conf import settings
from django.core.files.storage import InMemoryStorage, default_storage
from django.test import SimpleTestCase, override_settings

from ..storage import delete_archive, get_archive_storage


class ArchiveStorageTest(SimpleTestCase):
    """
    The storage is ``STORAGES["offline_content"]`` when it is configured, else the default storage.
    """

    def test_default_is_the_default_storage(self):
        assert get_archive_storage() is default_storage

    @override_settings(STORAGES={
        **settings.STORAGES, "offline_content": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
    })
    def test_configured_storage_is_returned(self):
        assert isinstance(get_archive_storage(), InMemoryStorage)


@override_settings(STORAGES={
    **settings.STORAGES, "offline_content": {"BACKEND": "django.core.files.storage.InMemoryStorage"},
})
class DeleteArchiveTest(SimpleTestCase):
    """
    Deleting an archive under an empty path asks the archive storage to delete nothing.
    """

    def test_an_empty_path_deletes_nothing(self):
        with mock.patch.object(get_archive_storage(), "delete") as delete:
            delete_archive("")

        delete.assert_not_called()
