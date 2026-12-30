"""
Where offline archives live.

One storage is used for every read and write: ``STORAGES["offline_content"]`` when a deployment defines it
or the default storage. The LMS and the CMS must resolve the same storage: the same
``STORAGES["offline_content"]`` in both, or a default storage they share.

The storage needs no public access. In the default storage, archives are reachable as the platform's other media,
so a deployment that keeps them private defines ``STORAGES["offline_content"]`` with a private backend.
"""
from django.conf import settings
from django.core.files.storage import Storage, default_storage, storages


def get_archive_storage() -> Storage:
    """
    Return the storage that holds the offline archives.
    """
    if "offline_content" in settings.STORAGES:
        return storages["offline_content"]

    return default_storage


def delete_archive(path: str) -> None:
    """
    Delete the archive stored under ``path``.

    An empty path or a missing file is not an error.
    """
    if path:
        get_archive_storage().delete(path)
