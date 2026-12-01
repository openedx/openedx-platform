"""
Python API of the offline content application: the only module other code imports, besides ``data.py``.

The read functions are the LMS's read-only access to the manifest (ADR-003, decisions 1 and 6): one query each.
Generation and pruning work per course, on its published branch and on the manifest; the CMS Celery task and the
management command are thin wrappers around them. This module decides; every read and write of the manifest is
in ``manifest.py``. A key with a branch or a version stands for the key without them, the form in which the
manifest's key columns store and compare keys.
"""
import hashlib
import json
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
from xmodule.modulestore.inheritance import InheritanceMixin

from . import manifest as _manifest
from .data import GeneratedArchive, GenerationResult, PruneResult
from .models import OfflineArchive as _OfflineArchive
from .storage import delete_archive as _delete_archive
from .toggles import is_offline_content_enabled as _is_offline_content_enabled

log = logging.getLogger(__name__)

# The fields of a row of a block type without ``content_view``: no reason, no build, no archive.
_UNSUPPORTED = {
    "status": _OfflineArchive.Status.UNSUPPORTED, "detail": "", "built_on": None, "built_with_inherited_settings": "",
    "path": "", "content_hash": "", "size": 0, "generated_at": None, "skipped_assets": [],
}


class _Leaf(NamedTuple):
    """
    What a pass needs to know about one leaf block of the published branch.
    """
    usage_key: UsageKey
    supported: bool
    published_on: datetime | None
    settings_hash: str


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
    Otherwise a leaf block whose type has ``content_view`` gets a ``pending`` row when it has none, or when its row
    is ``unsupported`` without a reason and without ``built_on`` (the type gained the view since; a declined row
    has a ``built_on``); any other row of it keeps its state. A leaf block whose type has no ``content_view`` gets
    an ``unsupported`` row without a reason, build or archive.
    Rows of blocks that are no longer published are removed with their archives. The course's version moves once
    when a ``generated`` row is removed or stops being ``generated``. The pass then counts the render list, the
    leaves that a later step renders (:func:`_needs_render`); it changes no row for them, so a ``generated`` row
    that is out of date keeps serving its archive until it is rebuilt (decision 5). Rendering is not part of this
    step yet.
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
        new_rows, updates, to_render = [], [], 0
        for leaf in course.leaves:
            state = _UNSUPPORTED
            if leaf.supported:
                state = {"status": _OfflineArchive.Status.PENDING}
            row = rows.pop(leaf.usage_key, None)
            to_render += leaf.supported and _needs_render(leaf, row)
            if row is None:
                new_rows.append((leaf.usage_key, state))
                continue
            # A bare row (unsupported, no reason, no build) is what a type without content_view gets: a leaf of
            # such a type turns any other row bare; a leaf whose type has the view keeps its row, unless bare.
            bare = (row.status, row.detail, row.built_on) == (_OfflineArchive.Status.UNSUPPORTED, "", None)
            if bare == leaf.supported:
                updates.append((row, state))
        _manifest.insert_archives(course_id, new_rows)
        removed = _apply_changes(course_key, updates, removals=rows.values())
    supported = sum(leaf.supported for leaf in course.leaves)
    unsupported = len(course.leaves) - supported
    log.info(
        "Offline content for %s: %d supported, %d unsupported, %d removed, %d to render.",
        course_key, supported, unsupported, removed, to_render,
    )
    return GenerationResult(
        course_key, enabled=True, mobile_available=True, supported=supported, unsupported=unsupported, removed=removed,
        to_render=to_render,
    )


def prune_course(course_key: CourseKey) -> PruneResult:
    """
    Remove what must no longer exist for ``course_key``: all of its rows, with their archives, when offline content
    is disabled for the course (ADR-003, decision 9), it is not found (decision 2) or it is not available on mobile
    (decision 9), and otherwise the rows of blocks that are no longer published. A course published again since
    this prune read it loses nothing, and the prune says that it can be run again: no pass is sure to follow the
    publish, which queues none with offline content disabled and one that removes nothing when the course is not
    available on mobile.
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
        if _published_again(course_key, version, "nothing removed, run the prune again"):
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

    The whole read runs in one bulk operation, each leaf's settings hash (:func:`_settings_hash`) included:
    ``published_on`` is computed per block from the published structure, which outside a bulk operation is one
    course lookup per block. The course's values in the hash are read once, and each leaf's subsection comes with it.
    """
    store = modulestore()
    with store.bulk_operations(course_key, emit_signals=False), \
            store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
        course = store.get_course(course_key, depth=None)
        if course is None:
            return None
        if not course.mobile_available:
            return _Course(False, [], str(course.course_version))
        course_wide = {
            "course_language": course.language,
            "course_wide_css": course.course_wide_css, "course_wide_js": course.course_wide_js,
        }
        return _Course(True, [
            _Leaf(_canonical(block.usage_key), _supports_offline_content(block), block.published_on,
                  _settings_hash(block, course_wide, subsection))
            for block, subsection in _iter_leaf_blocks(course)
        ], str(course.course_version))


def _settings_hash(block: XBlock, course_wide: dict, subsection: XBlock | None) -> str:
    """
    Return the hash of the settings an archive of ``block`` is built with: every inheritable field's value as the
    block sees it; ``course_wide``, the course's language, in which archives are rendered, and its custom CSS and
    JavaScript lists (Advanced Settings), which the packager adds to the archive page; and whether ``subsection``,
    the block's subsection, is timed or proctored, which makes the block unsupported (absent when it has none). It
    covers more than the inherited settings that its column, ``built_with_inherited_settings``, is named for.
    """
    values = {name: field.to_json(field.read_from(block)) for name, field in block.fields.items()
              if name in InheritanceMixin.fields}  # pylint: disable=unsupported-membership-test
    values.update(course_wide)
    if subsection is not None:
        values.update(is_time_limited=subsection.is_time_limited, is_proctored_enabled=subsection.is_proctored_enabled)
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _needs_render(leaf: _Leaf, row) -> bool:
    """
    Return whether a later step renders ``leaf``, a leaf whose type has ``content_view``, given its row as the pass
    read it (None when it has none): when the row is new, ``pending`` (as a bare row becomes) or ``failed``, or when
    it was built (or declined) from an older publish of the block or with other settings than the leaf's; a row
    without ``built_on`` or a leaf without a publish time counts as older (ADR-003, decisions 2 and 5).
    """
    return (
        row is None or row.status in (_OfflineArchive.Status.PENDING, _OfflineArchive.Status.FAILED)
        or row.built_on is None or leaf.published_on is None or row.built_on < leaf.published_on
        or row.built_with_inherited_settings != leaf.settings_hash
    )


def _published_again(course_key: CourseKey, version: str, then: str = "left to the next pass") -> bool:
    """
    Return whether the published branch of ``course_key`` moved since the pass read it at ``version`` (empty when
    the course had no published branch); when it did, log it with ``then``, what becomes of the work (generation
    leaves it to the next pass, a prune asks to be run again), and roll the pass's transaction back, so the pass
    writes nothing. Called under the course's lock when the course has a row, so a publish that this check does
    not see is followed by any pass it queues, which waits for this one.
    """
    if _published_version(course_key) == version:
        return False
    transaction.set_rollback(True)
    log.info("Offline content for %s: published again since this pass read it; %s.", course_key, then)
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
    ``content_view`` view. Blocks opt in by implementing the view; there is no ``student_view`` fallback
    (ADR-003, decision 3).
    """
    return callable(getattr(block, "content_view", None))


def _iter_leaf_blocks(course: XBlock) -> Iterator[tuple[XBlock, XBlock | None]]:
    """
    Yield the blocks of the course tree that have no children, in course order, each with its subsection (its
    nearest ``sequential`` ancestor), or None when it has none. A block that is the child of two units is yielded
    once, at its first place.
    """
    stack, seen = [(course, None)], set()
    while stack:
        block, subsection = stack.pop()
        if block.has_children:
            subsection = block if block.scope_ids.block_type == "sequential" else subsection
            stack.extend((child, subsection) for child in reversed(block.get_children()))
        elif block.usage_key not in seen:
            seen.add(block.usage_key)
            yield block, subsection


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
