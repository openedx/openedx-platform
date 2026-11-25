"""
Where offline archives live.

One storage is used for every read and write (ADR-003, decision 5): ``STORAGES["offline_content"]`` when a
deployment defines it, else the default storage. The LMS and the CMS must resolve the same storage: the same
``STORAGES["offline_content"]`` in both, or a default storage they share. The storage needs no public access; in
the default storage, archives are as reachable as the platform's other media, so a deployment that keeps them
private defines ``STORAGES["offline_content"]`` with a private backend.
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

    The name is the fixed prefix, a digest of the course key, a digest of the usage key and the content hash,
    never an author-controlled string, so it is safe as a path; the archives of a course share one prefix. The
    key is taken without branch and version, the form the manifest stores, so a key read off the published
    structure names the same file.
    """
    usage_key = usage_key.for_branch(None).version_agnostic()
    course_hash = hashlib.sha256(str(usage_key.course_key).encode("utf-8")).hexdigest()[:16]
    key_hash = hashlib.sha256(str(usage_key).encode("utf-8")).hexdigest()[:16]
    return f"{ARCHIVE_PREFIX}/{course_hash}/{key_hash}-{content_hash[:32]}.zip"


def delete_archive(path: str) -> None:
    """
    Delete the archive stored under ``path``; an empty path or a missing file is not an error.
    """
    if path:
        get_archive_storage().delete(path)
