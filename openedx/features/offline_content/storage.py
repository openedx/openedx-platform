"""
Where offline archives live.

One storage is used for every read and write: ``STORAGES["offline_content"]`` when a deployment defines it
or the default storage. The LMS and the CMS must resolve the same storage: the same
``STORAGES["offline_content"]`` in both, or a default storage they share.

The storage needs no public access. In the default storage, archives are reachable as the platform's other media,
so a deployment that keeps them private defines ``STORAGES["offline_content"]`` with a private backend.
"""
import hashlib

from django.conf import settings
from django.core.files.storage import Storage, default_storage, storages
from opaque_keys.edx.keys import UsageKey

ARCHIVE_PREFIX = "offline_content"


def get_archive_storage() -> Storage:
    """
    Return the storage that holds the offline archives.
    """
    if "offline_content" in settings.STORAGES:
        return storages["offline_content"]

    return default_storage


def archive_path(usage_key: UsageKey, content_hash: str) -> str:
    """
    Return the storage name of the archive of ``usage_key`` built from content ``content_hash``.

    The name combines a fixed prefix, digests of the course and usage keys, and the content hash.
    It contains no author-controlled input, making it safe to use as a path, and ensures all archives
    belonging to the same course share a common prefix.

    The key omits the branch and version to match the format stored in the manifest, ensuring that
    a key read from the published structure resolves to the same file.
    """
    usage_key = usage_key.for_branch(None).version_agnostic()

    course_hash = hashlib.sha256(str(usage_key.course_key).encode("utf-8")).hexdigest()[:16]
    key_hash = hashlib.sha256(str(usage_key).encode("utf-8")).hexdigest()[:16]

    return f"{ARCHIVE_PREFIX}/{course_hash}/{key_hash}-{content_hash[:32]}.zip"


def delete_archive(path: str) -> None:
    """
    Delete the archive stored under ``path``.

    An empty path or a missing file is not an error.
    """
    if path:
        get_archive_storage().delete(path)
