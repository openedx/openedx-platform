"""
Python API of the offline content application: the only module other code imports, besides ``data.py``.

The read functions are the LMS's read-only access to the manifest (ADR-003, decisions 1 and 6): one query each.
Generation and pruning work per course, on its published branch and on the manifest; the CMS Celery task and the
management command are thin wrappers around them. This module decides; every read and write of the manifest is
in ``manifest.py``. A key with a branch or a version stands for the key without them, the form in which the
manifest's key columns store and compare keys.
"""
import logging
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from typing import NamedTuple

from django.db import transaction
from opaque_keys.edx.keys import CourseKey, UsageKey
from xblock.core import XBlock

from common.djangoapps.split_modulestore_django.models import SplitModulestoreCourseIndex
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore

from . import manifest as _manifest
from .data import GeneratedArchive, GenerationResult, PruneResult
from .models import OfflineArchive as _OfflineArchive
from .storage import delete_archive as _delete_archive
from .toggles import is_offline_content_enabled as _is_offline_content_enabled

log = logging.getLogger(__name__)

# The fields of a row of a block type without ``offline_view``: no reason, no publish time, no archive.
_UNSUPPORTED = {
    "status": _OfflineArchive.Status.UNSUPPORTED, "detail": "", "published_on": None,
    "path": "", "content_hash": "", "size": 0, "generated_at": None, "skipped_assets": [],
}


class _Leaf(NamedTuple):
    """
    What a pass needs to know about one leaf block of the published branch.
    """
    usage_key: UsageKey
    supported: bool
    published_on: datetime | None


class _Course(NamedTuple):
    """
    What a pass needs to know about the published course: whether it is available on mobile, its leaves, and the
    version of its published branch that was read.
    """
    mobile_available: bool
    leaves: list[_Leaf]
    version: str


def get_course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the offline content versions of ``course_keys`` by course; a course without a version is left out.
    """
    return _manifest.course_versions(course_keys)


def get_generated_archives(usage_keys: Iterable[UsageKey]) -> dict[UsageKey, GeneratedArchive]:
    """
    Return the archives of the blocks of ``usage_keys`` that have a generated one, by usage key without branch and
    version; the other blocks are left out.
    """
    return {archive.usage_key: archive for archive in _manifest.generated_archives(usage_keys)}


def generate_course(course_key: CourseKey) -> GenerationResult:
    """
    Bring the manifest of ``course_key`` in line with its published branch.

    Nothing happens while offline content is disabled for the course or the published course is not available
    on mobile (its ``mobile_available`` field); a course that is not found loses its rows (ADR-003, decision 2).
    Otherwise a leaf block whose type has ``offline_view`` gets a ``pending`` row with its publish time when it has
    none, or when its row is ``unsupported`` without a reason (the type gained the view since); any other row of it
    keeps its state. A leaf block whose type has no ``offline_view`` gets an ``unsupported`` row without a reason,
    publish time or archive. Rows of blocks that are no longer published are removed with their archives. The
    course's version moves once when a ``generated`` row is removed or stops being ``generated``. Rendering, which
    takes a row to ``generated``, is not part of this step yet.
    """
    course_key = _canonical(course_key)
    if not _is_offline_content_enabled(course_key):
        log.info("Offline content for %s: disabled; nothing generated.", course_key)
        return GenerationResult(course_key, enabled=False)
    course = _published_course(course_key)
    if course is not None and not course.mobile_available:
        log.info("Offline content for %s: not available on mobile; nothing generated.", course_key)
        return GenerationResult(course_key, enabled=True, mobile_available=False)
    with transaction.atomic():
        course_id = _manifest.lock_course(course_key, create=course is not None)
        if _published_again(course_key, course.version if course else ""):
            return GenerationResult(course_key, enabled=True, published_again=True)
        rows = _manifest.archive_rows(course_id)
        if course is None:
            removed = _apply_changes(course_key, removals=rows.values())
            log.info("Offline content for %s: course not found; %d row(s) removed.", course_key, removed)
            return GenerationResult(course_key, enabled=True, found=False, removed=removed)
        new_rows, updates = [], []
        for leaf in course.leaves:
            state = _UNSUPPORTED
            if leaf.supported:
                state = {"status": _OfflineArchive.Status.PENDING, "published_on": leaf.published_on}
            row = rows.pop(leaf.usage_key, None)
            if row is None:
                new_rows.append((leaf.usage_key, state))
                continue
            # A bare row (unsupported, no reason, no publish time) is what a type without offline_view gets: a leaf
            # of such a type turns any other row bare; a leaf whose type has the view keeps its row, unless bare.
            bare = (row.status, row.detail, row.published_on) == (_OfflineArchive.Status.UNSUPPORTED, "", None)
            if bare == leaf.supported:
                updates.append((row, state))
        _manifest.insert_archives(course_id, new_rows)
        removed = _apply_changes(course_key, updates, removals=rows.values())
    supported = sum(leaf.supported for leaf in course.leaves)
    unsupported = len(course.leaves) - supported
    log.info(
        "Offline content for %s: %d supported, %d unsupported, %d removed.", course_key, supported, unsupported, removed
    )
    return GenerationResult(
        course_key, enabled=True, mobile_available=True, supported=supported, unsupported=unsupported, removed=removed
    )


def prune_course(course_key: CourseKey) -> PruneResult:
    """
    Remove what must no longer exist for ``course_key``: all of its rows, with their archives, when offline content
    is disabled for the course (ADR-003, decision 9), it is not found (decision 2) or it is not available on mobile
    (decision 9), and otherwise the rows of blocks that are no longer published. A course published again since
    this prune read it is left to the next one.
    """
    course_key = _canonical(course_key)
    enabled = _is_offline_content_enabled(course_key)
    if enabled:
        course = _published_course(course_key)
        version = course.version if course else ""
    else:  # no course is read, only its published version
        course, version = None, _published_version(course_key)
    with transaction.atomic():
        course_id = _manifest.lock_course(course_key, create=False)
        if _published_again(course_key, version):
            return PruneResult(course_key, enabled=enabled, published_again=True)
        rows = _manifest.archive_rows(course_id).values()
        if course is not None and course.mobile_available:
            live = {leaf.usage_key for leaf in course.leaves}
            rows = [row for row in rows if row.usage_key not in live]
        removed = _apply_changes(course_key, removals=rows)
    if not enabled:
        return PruneResult(course_key, enabled=False, removed=removed)
    return PruneResult(
        course_key, enabled=True, found=course is not None, mobile_available=course and course.mobile_available,
        removed=removed,
    )


def iter_course_keys(start_after: CourseKey | None = None) -> Iterator[CourseKey]:
    """
    Yield the key of every course that has a published branch, in key order, after ``start_after`` when given.

    The keys come from the split modulestore's course index, the platform's record of which courses exist, a page
    at a time along its unique key: no course structure is loaded and the catalogue is never held whole.
    """
    return _pages(_course_index_page, start_after)


def iter_offline_course_keys(start_after: CourseKey | None = None) -> Iterator[CourseKey]:
    """
    Yield the key of every course that has a row in the manifest, in key order, after ``start_after`` when given, a
    page at a time.
    """
    return _pages(_manifest.course_keys_after, start_after)


def _course_index_page(after: CourseKey | None) -> list[CourseKey]:
    """
    Return the next ``BATCH_SIZE`` keys of courses with a published branch in the course index after ``after`` (from
    the first when None), in the order of the key column. Libraries have no published branch.
    """
    courses = SplitModulestoreCourseIndex.objects.exclude(published_version="").order_by("course_id")
    if after is not None:
        courses = courses.filter(course_id__gt=after)
    return list(courses.values_list("course_id", flat=True)[:_manifest.BATCH_SIZE])


def _pages(read_page: Callable[[CourseKey | None], list[CourseKey]], after: CourseKey | None) -> Iterator[CourseKey]:
    """
    Yield the keys of the pages ``read_page`` returns, each page after the last key of the one before, until a page
    is not full.
    """
    while True:
        page = read_page(after)
        yield from page
        if len(page) < _manifest.BATCH_SIZE:
            return
        after = page[-1]


def _published_course(course_key: CourseKey) -> _Course | None:
    """
    Return the published course ``course_key`` with its leaf blocks in course order, or None when the course
    has no published branch. A course that is not available on mobile comes without its leaves: no block below
    the course is loaded.

    The whole read runs in one bulk operation: ``published_on`` is computed per block from the published
    structure, which outside a bulk operation is one course lookup per block.
    """
    store = modulestore()
    with store.bulk_operations(course_key, emit_signals=False), \
            store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
        course = store.get_course(course_key, depth=None)
        if course is None:
            return None
        if not course.mobile_available:
            return _Course(False, [], str(course.course_version))
        return _Course(True, [
            _Leaf(_canonical(block.usage_key), _supports_offline_content(block), block.published_on)
            for block in _iter_leaf_blocks(course)
        ], str(course.course_version))


def _published_again(course_key: CourseKey, version: str) -> bool:
    """
    Return whether the published branch of ``course_key`` moved since the pass read it at ``version`` (empty when
    the course had no published branch); when it did, log it and roll the pass's transaction back, so the pass
    writes nothing and leaves the course to the next one. Called under the course's lock when the course has a row,
    so a publish that this check does not see is followed by a pass that waits for this one.
    """
    if _published_version(course_key) == version:
        return False
    transaction.set_rollback(True)
    log.info("Offline content for %s: published again since this pass read it; left to the next pass.", course_key)
    return True


def _published_version(course_key: CourseKey) -> str:
    """
    Return the published version of ``course_key`` from the split modulestore's course index, in one query on its
    unique key that no cache answers; empty when the course has no published branch.
    """
    index = SplitModulestoreCourseIndex.objects.filter(course_id=course_key)
    return index.values_list("published_version", flat=True).first() or ""


def _supports_offline_content(block: XBlock) -> bool:
    """
    Return whether ``block`` can have an offline archive, which is the case when its class implements the
    ``offline_view`` view. Blocks opt in by implementing the view; there is no ``student_view`` fallback
    (ADR-003, decision 3).
    """
    return callable(getattr(block, "offline_view", None))


def _iter_leaf_blocks(course: XBlock) -> Iterator[XBlock]:
    """
    Yield the blocks of the course tree that have no children, in course order.
    """
    stack = [course]
    while stack:
        block = stack.pop()
        if block.has_children:
            stack.extend(reversed(block.get_children()))
        else:
            yield block


def _canonical(key: CourseKey | UsageKey) -> CourseKey | UsageKey:
    """
    Return the course or usage ``key`` without branch and version, the form the manifest stores and compares.
    """
    return key.for_branch(None).version_agnostic()


def _apply_changes(course_key: CourseKey, updates: Iterable = (), removals: Iterable = ()) -> int:
    """
    Apply ``updates`` and ``removals`` to the manifest (:func:`manifest.apply_changes`), have the archives that no
    row points at any more deleted after the outermost transaction commits, and return how many rows were removed.
    """
    removed, paths = _manifest.apply_changes(course_key, updates, removals)
    if paths:
        transaction.on_commit(lambda: _delete_archives(course_key, paths))
    return removed


def _delete_archives(course_key: CourseKey, paths: list[str]) -> None:
    """
    Delete the archives under ``paths``, each on its own; one that fails is logged and left behind (ADR-003,
    decision 5).
    """
    for path in paths:
        try:
            _delete_archive(path)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception(
                "Offline content for %s: the archive %s could not be deleted and is left behind.", course_key, path
            )
