"""
Every read and write of the offline content manifest (``models.py``), and nothing else: no modulestore, no storage.

Private to the application; ``api.py`` decides and this module carries the decisions out. The key columns store
and compare keys without branch and version, whatever keys they are given.
"""
from collections.abc import Iterable
from uuid import uuid4

from opaque_keys.edx.keys import CourseKey, UsageKey

from .data import GeneratedArchive
from .models import OfflineArchive, OfflineCourse


def move_version(course_key: CourseKey) -> str:
    """
    Give ``course_key`` a version it has never had, creating its row when it has none, and return the version.

    The version is a random token, not a counter: a counter would start again from its first values once the
    course's rows were removed and generated again, and an application holding one of them would miss the change.
    """
    version = uuid4().hex
    OfflineCourse.objects.update_or_create(course_key=course_key, defaults={"version": version})
    return version


def course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the versions of ``course_keys`` by course, in one query; a course without a row is left out.
    """
    return dict(OfflineCourse.objects.filter(course_key__in=course_keys).values_list("course_key", "version"))


def generated_archives(usage_keys: Iterable[UsageKey]) -> list[GeneratedArchive]:
    """
    Return the archives of the ``generated`` rows of ``usage_keys``, in one query that reads only the fields an
    archive needs; a key without a ``generated`` row is left out.
    """
    rows = OfflineArchive.objects.filter(usage_key__in=usage_keys, status=OfflineArchive.Status.GENERATED)
    return [
        GeneratedArchive(usage_key=usage_key, path=path, size=size, last_modified=generated_at)
        for usage_key, path, size, generated_at in rows.values_list("usage_key", "path", "size", "generated_at")
    ]
