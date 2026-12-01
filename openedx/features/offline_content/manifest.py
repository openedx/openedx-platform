"""
Every read and write of the offline content manifest (``models.py``), and nothing else: no modulestore, no storage.

Private to the application; ``api.py`` decides and this module carries the decisions out. The key columns store
and compare keys without branch and version, whatever keys they are given.
"""
from collections.abc import Iterable
from typing import Any
from uuid import uuid4

from django.utils import timezone
from opaque_keys.edx.keys import CourseKey, UsageKey

from .data import GeneratedArchive
from .models import OfflineArchive, OfflineCourse

# Rows are inserted, locked and deleted, and course keys listed, this many at a time.
BATCH_SIZE = 1000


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


def lock_course(course_key: CourseKey, create: bool) -> int | None:
    """
    Lock the row of ``course_key`` until the end of the transaction and return its id. A course without a row gets
    one, with a new version, when ``create`` is true, and otherwise None: it has no archive rows either.

    Every pass takes this lock before it reads or writes an archive row of the course, so passes over one course run
    one at a time and no two writers wait on each other's rows in opposite orders; two first passes are serialised
    on the row's unique key.
    """
    courses = OfflineCourse.objects.select_for_update()
    if create:
        return courses.get_or_create(course_key=course_key, defaults={"version": uuid4().hex})[0].pk
    return courses.filter(course_key=course_key).values_list("pk", flat=True).first()


def archive_rows(course_id: int | None) -> dict[UsageKey, Any]:
    """
    Return the archive rows of the course ``course_id`` by usage key, as named tuples of only the fields a pass
    compares and its conditional updates match on: ``pk``, ``usage_key``, ``status``, ``detail``, ``path``,
    ``built_on`` and ``built_with_inherited_settings``. A course without a row (None) has none, and no query is made.
    """
    if course_id is None:
        return {}
    rows = OfflineArchive.objects.filter(course_id=course_id).values_list(
        "pk", "usage_key", "status", "detail", "path", "built_on", "built_with_inherited_settings", named=True
    )
    return {row.usage_key: row for row in rows}


def insert_archives(course_id: int, rows: Iterable[tuple[UsageKey, dict]]) -> None:
    """
    Insert, for each ``(usage_key, fields)`` of ``rows``, a row of the course ``course_id`` with those fields,
    ``BATCH_SIZE`` per statement. Rows are inserted only under the course's lock, so no other writer adds one
    meanwhile: a row that exists already, or a key too long for its column, fails the pass.
    """
    OfflineArchive.objects.bulk_create(
        [
            OfflineArchive(course_id=course_id, usage_key=key, block_type=key.block_type, **fields)
            for key, fields in rows
        ],
        batch_size=BATCH_SIZE,
    )


def apply_changes(
    course_key: CourseKey, updates: Iterable[tuple[Any, dict]] = (), removals: Iterable[Any] = ()
) -> tuple[int, list[str]]:
    """
    Give each row of ``updates`` its new fields and delete the rows of ``removals`` (rows as :func:`archive_rows`
    returns them); return how many rows were deleted and the names of the archives no row points at any more, for
    the caller to delete once the transaction commits.

    Run under the course's lock (:func:`lock_course`), in its transaction. A row is updated only while it is still
    as it was read (ADR-003, decision 5, the write rule), and its ``modified`` moves; a row changed or deleted since
    is left as it is. The version of ``course_key`` moves, once, when a ``generated`` row is deleted or updated. The
    rows to delete are locked and deleted ``BATCH_SIZE`` at a time, and every one of them is locked, not only the
    ``generated`` ones: at read committed, a row that another writer turned ``generated`` after the read would go
    without its file.
    """
    pks = [row.pk for row in removals]
    paths, removed = [], 0
    for start in range(0, len(pks), BATCH_SIZE):
        chunk = pks[start:start + BATCH_SIZE]
        locked = OfflineArchive.objects.select_for_update().filter(pk__in=chunk).values_list("status", "path")
        paths += [path for status, path in locked if status == OfflineArchive.Status.GENERATED]
        removed += OfflineArchive.objects.filter(pk__in=chunk).delete()[0]
    for row, fields in updates:
        updated = OfflineArchive.objects.filter(
            pk=row.pk, status=row.status, detail=row.detail, path=row.path, built_on=row.built_on,
            built_with_inherited_settings=row.built_with_inherited_settings,
        ).update(modified=timezone.now(), **fields)
        if updated and row.status == OfflineArchive.Status.GENERATED:
            paths.append(row.path)
    if paths:
        move_version(course_key)
    return removed, paths


def course_keys_after(after: CourseKey | None) -> list[CourseKey]:
    """
    Return the next ``BATCH_SIZE`` course keys of the manifest after ``after`` (from the first when None), in the
    order of the key column.
    """
    courses = OfflineCourse.objects.order_by("course_key")
    if after is not None:
        courses = courses.filter(course_key__gt=after)
    return list(courses.values_list("course_key", flat=True)[:BATCH_SIZE])
