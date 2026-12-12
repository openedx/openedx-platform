"""
Every read and write of the offline content manifest (``models.py``).

Every write to a course's archive rows runs in a transaction that has taken the course's lock (:func:`lock_course`)
first, before any archive row: writers of one course run one at a time, never wait on each other's rows in opposite
orders, and what a writer reads after taking the lock is what it writes against.
"""
from collections.abc import Collection, Iterable
from datetime import datetime
from itertools import batched
from typing import NamedTuple
from uuid import uuid4

from django.utils import timezone
from opaque_keys.edx.keys import CourseKey, UsageKey

from .data import GeneratedArchive
from .models import OfflineArchive, OfflineCourse

# Rows per statement of the row operations, and course keys per page when courses are listed
BATCH_SIZE = 1000

# The fields of a bare row, the row of a block whose type has no ``content_view``: no reason, no build, no archive.
_BARE = {
    "status": OfflineArchive.Status.UNSUPPORTED,
    "detail": "",
    "built_on": None,
    "built_with_inherited_settings": "",
    "path": "",
    "content_hash": "",
    "size": 0,
    "generated_at": None,
    "skipped_assets": [],
}


class ArchiveRow(NamedTuple):
    """
    An archive row as a pass reads it: only the fields it compares.

    Attributes:
        pk: the row's id.
        usage_key: the block.
        status: where the block stands.
        detail: why the block is unsupported or failed.
        path: the archive's name in the offline content storage.
        built_on: the publish time of the block version the archive was built from or declined.
        built_with_inherited_settings: the hash of the settings the archive was built (or declined) with.
    """
    pk: int
    usage_key: UsageKey
    status: str
    detail: str
    path: str
    built_on: datetime | None
    built_with_inherited_settings: str

    @property
    def bare(self) -> bool:
        """
        Whether the row is bare (:data:`_BARE`): unsupported, with no reason and no build.
        """
        return (self.status, self.detail, self.built_on) == (_BARE["status"], _BARE["detail"], _BARE["built_on"])


def move_version(course_id: int) -> None:
    """
    Give a course a new random version.

    Arguments:
        course_id: the id of the course's row.
    """
    OfflineCourse.objects.filter(pk=course_id).update(version=uuid4().hex)


def course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the versions of ``course_keys``, in one query.

    Returns:
        The version of each course by course key; a course without a row is left out.
    """
    return dict(OfflineCourse.objects.filter(course_key__in=course_keys).values_list("course_key", "version"))


def generated_archives(usage_keys: Iterable[UsageKey]) -> list[GeneratedArchive]:
    """
    Return the archives of the ``generated`` rows of ``usage_keys``, in one query.

    Returns:
        The archive of each key that has a ``generated`` row; a key without one is left out.
    """
    rows = OfflineArchive.objects.filter(usage_key__in=usage_keys, status=OfflineArchive.Status.GENERATED)
    return [
        GeneratedArchive(usage_key=usage_key, path=path, size=size, last_modified=generated_at)
        for usage_key, path, size, generated_at in rows.values_list("usage_key", "path", "size", "generated_at")
    ]


def ensure_course(course_key: CourseKey) -> int:
    """
    Return the id of the row of ``course_key``, created with a new version when it has none.

    Called before the pass's transaction, the row is committed in a transaction of its own: a pass that rolls back
    keeps it, and no first pass waits on another's uncommitted insert of its unique key.
    """
    return OfflineCourse.objects.get_or_create(course_key=course_key, defaults={"version": uuid4().hex})[0].pk


def lock_course(course_key: CourseKey) -> int | None:
    """
    Lock the row of ``course_key`` until the end of the transaction.

    Returns:
        The row's id, or None when the course has no row, and then no archive rows either.
    """
    return OfflineCourse.objects.select_for_update().filter(course_key=course_key).values_list("pk", flat=True).first()


def archive_rows(course_id: int) -> dict[UsageKey, ArchiveRow]:
    """
    Return the archive rows of a course by usage key.

    Arguments:
        course_id: the id of the course's row.
    """
    rows = OfflineArchive.objects.filter(course_id=course_id).values_list(*ArchiveRow._fields)

    return {row.usage_key: row for row in map(ArchiveRow._make, rows.iterator())}


def apply_changes(
    course_id: int, *, new: Iterable[tuple[UsageKey, bool]] = (), promote: Iterable[int] = (),
    demote: Collection[ArchiveRow] = (), removals: Collection[ArchiveRow] = (),
) -> None:
    """
    Apply a pass's changes to the archive rows of a course.

    It must run under the course's lock (:func:`lock_course`), with the rows read under it.

    Arguments:
        course_id: the id of the course's row.
        new: a ``(usage_key, supported)`` pair for each block that gets a row.
        promote: the ids of bare rows that become ``pending``.
        demote: the rows that become bare.
        removals: the rows that go.
    """
    OfflineArchive.objects.bulk_create(
        [
            OfflineArchive(
                course_id=course_id, usage_key=key, block_type=key.block_type,
                **({"status": OfflineArchive.Status.PENDING} if supported else _BARE),
            )
            for key, supported in new
        ],
        batch_size=BATCH_SIZE,
    )

    for ids in batched(promote, BATCH_SIZE):
        OfflineArchive.objects.filter(pk__in=ids).update(status=OfflineArchive.Status.PENDING, modified=timezone.now())

    for rows in batched(demote, BATCH_SIZE):
        OfflineArchive.objects.filter(pk__in=[row.pk for row in rows]).update(modified=timezone.now(), **_BARE)

    for rows in batched(removals, BATCH_SIZE):
        OfflineArchive.objects.filter(pk__in=[row.pk for row in rows]).delete()


def course_keys_after(after: CourseKey | None) -> list[CourseKey]:
    """
    Return the next ``BATCH_SIZE`` course keys of the manifest, in the order of the key column.

    Arguments:
        after: the key to start after, or None to start from the first.
    """
    courses = OfflineCourse.objects.order_by("course_key")

    if after is not None:
        courses = courses.filter(course_key__gt=after)

    return list(courses.values_list("course_key", flat=True)[:BATCH_SIZE])
