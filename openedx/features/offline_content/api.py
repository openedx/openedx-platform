"""
Python API of the offline content application: the only module other code imports, besides ``data.py``.

The read functions make one query each; a key with a branch or a version stands for the key without them.
"""
import hashlib
import json
import logging
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager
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
    What generation needs to know about the published course: whether it is available on mobile, its leaves, and
    the version of its published branch that was read.
    """
    mobile_available: bool
    leaves: list[_Leaf]
    version: str


class _CourseKeys(NamedTuple):
    """
    What a prune needs to know about the published course: as :class:`_Course`, with only its leaves' keys.
    """
    mobile_available: bool
    keys: set[UsageKey]
    version: str


def get_course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the offline content versions of ``course_keys`` by course.

    A course without a version is left out.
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
    Bring the manifest of ``course_key`` in line with its published branch and return what the pass did.

    Nothing happens while offline content is disabled for the course or it is not available on mobile, and nothing
    is written when it was published again since the pass read it; a course not found loses its rows. A leaf whose
    type has ``content_view`` gets a ``pending`` row when it has none or a bare one (``unsupported``, no reason, no
    build) and keeps any other; any other leaf gets a bare row. Rows of blocks no longer published go, their
    archives after the outermost commit; the version moves once when a ``generated`` row goes or turns bare. Leaves
    to render are counted, not changed: an out-of-date archive is served until rebuilt (ADR-003, decision 5).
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

        if _published_version(course_key) != (course.version if course else ""):  # read under the course's lock
            transaction.set_rollback(True)  # writes nothing, not even the course row of a first pass
            log.info(
                "Offline content for %s: published again since this pass read it; left to the next pass.", course_key
            )

            return GenerationResult(course_key, enabled=True, published_again=True)

        rows = _manifest.archive_rows(course_id)

        if course is None:
            removed = _apply_changes(course_key, course_id, removals=rows.values())
            log.info("Offline content for %s: course not found; %d row(s) removed.", course_key, removed)

            return GenerationResult(course_key, enabled=True, found=False, removed=removed)

        new, promote, demote, to_render = [], [], [], 0

        for leaf in course.leaves:
            row = rows.pop(leaf.usage_key, None)
            to_render += leaf.supported and _needs_render(leaf, row)

            if row is None:
                new.append((leaf.usage_key, leaf.supported))
                continue

            # A bare row (unsupported, no reason, no build) is what a type without content_view gets.
            bare = (row.status, row.detail, row.built_on) == (_OfflineArchive.Status.UNSUPPORTED, "", None)

            if leaf.supported and bare:  # the type gained content_view
                promote.append(row.pk)
            elif not leaf.supported and not bare:  # the type lost it
                demote.append(row)

        removed = _apply_changes(course_key, course_id, removals=rows.values(), new=new, promote=promote, demote=demote)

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
    Remove what must no longer exist for ``course_key`` and return what the prune did.

    All of its rows go when offline content is disabled for the course, it is not found or it is not available on
    mobile, and otherwise the rows of blocks no longer published; their archives go after the outermost commit. A
    course published again since the prune read it loses nothing, and the result says to run the prune again: no
    pass is sure to follow that publish (ADR-003, decisions 2 and 9).
    """
    course_key = _canonical(course_key)
    enabled = _is_offline_content_enabled(course_key)

    if enabled:
        course = _published_keys(course_key)
        version = course.version if course else ""
    else:  # no course is read, only its published version
        course, version = None, _published_version(course_key)

    with transaction.atomic():
        course_id = _manifest.lock_course(course_key, create=False)

        if _published_version(course_key) != version:  # read under the course's lock
            transaction.set_rollback(True)
            log.info(
                "Offline content for %s: published again since this pass read it; nothing removed, run the prune "
                "again.", course_key,
            )

            return PruneResult(course_key, enabled=enabled, published_again=True)

        rows = _manifest.archive_rows(course_id).values()

        if course is not None and course.mobile_available:
            rows = [row for row in rows if row.usage_key not in course.keys]

        removed = _apply_changes(course_key, course_id, removals=rows)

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


def _pages(
    read_page: Callable[[CourseKey | None], list[CourseKey]],
    after: CourseKey | None
) -> Iterator[CourseKey]:
    """
    Yield the keys of the pages ``read_page`` returns.

    Each page after the last key of the one before, until a page is not full.
    """
    while True:
        page = read_page(after)

        yield from page

        if len(page) < _manifest.BATCH_SIZE:
            return

        after = page[-1]


@contextmanager
def _published(course_key: CourseKey) -> Iterator[XBlock | None]:
    """
    Yield the published course ``course_key`` with every block, or None, in one bulk operation: outside one, each
    block's ``published_on`` is a course lookup.
    """
    store = modulestore()
    with store.bulk_operations(course_key, emit_signals=False), \
            store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
        yield store.get_course(course_key, depth=None)


def _published_keys(course_key: CourseKey) -> _CourseKeys | None:
    """
    Return the published course ``course_key`` as a prune reads it (no leaf's type, no course setting), or None when
    it has no published branch. A course that is not available on mobile comes without its keys.
    """
    with _published(course_key) as course:
        if course is None:
            return None

        leaves = _iter_leaf_blocks(course) if course.mobile_available else ()
        keys = {_canonical(block.usage_key) for block, _ in leaves}

        return _CourseKeys(course.mobile_available, keys, str(course.course_version))


def _published_course(course_key: CourseKey) -> _Course | None:
    """
    Return the published course ``course_key`` with its leaf blocks in course order, or None when the course
    has no published branch. A course that is not available on mobile comes without its leaves: no block below
    the course is loaded. A leaf whose type has no ``content_view`` is never rendered, so it comes without its
    publish time and settings hash.
    """
    with _published(course_key) as course:
        if course is None:
            return None

        if not course.mobile_available:
            return _Course(False, [], str(course.course_version))

        course_wide = {
            "course_language": course.language,
            "course_wide_css": course.course_wide_css, "course_wide_js": course.course_wide_js,
        }

        leaves = []

        for block, subsection in _iter_leaf_blocks(course):
            supported = _supports_offline_content(block)

            leaves.append(_Leaf(
                _canonical(block.usage_key),
                supported,
                block.published_on if supported else None,
                _settings_hash(block, course_wide, subsection) if supported else "",
            ))

        return _Course(True, leaves, str(course.course_version))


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
        values.update(
            is_time_limited=subsection.is_time_limited,
            is_proctored_enabled=subsection.is_proctored_enabled
        )

    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _needs_render(leaf: _Leaf, row: _manifest.ArchiveRow | None) -> bool:
    """
    Return whether a later step renders ``leaf``, a leaf whose type has ``content_view``, given its row as the pass
    read it (None when it has none): when the row is new, ``pending`` (as a bare row becomes) or ``failed``, or when
    it was built (or declined) from an older publish of the block or with other settings than the leaf's; a row
    without ``built_on`` or a leaf without a publish time counts as older (ADR-003, decisions 2 and 5).
    """
    if row is None or row.status in (_OfflineArchive.Status.PENDING, _OfflineArchive.Status.FAILED):
        return True
    if row.built_on is None or leaf.published_on is None:
        return True
    return row.built_on < leaf.published_on or row.built_with_inherited_settings != leaf.settings_hash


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


def _apply_changes(
    course_key: CourseKey, course_id: int | None, *, removals: Collection[_manifest.ArchiveRow],
    new: Iterable[tuple[UsageKey, bool]] = (), promote: Iterable[int] = (),
    demote: Collection[_manifest.ArchiveRow] = (),
) -> int:
    """
    Apply a pass's changes to the manifest (:func:`manifest.apply_changes`), have the archives that no row points at
    any more deleted after the outermost transaction commits, and return how many rows were removed.
    """
    paths = _manifest.apply_changes(course_id, new=new, promote=promote, demote=demote, removals=removals)

    if paths:
        transaction.on_commit(lambda: _delete_archives(course_key, paths))

    return len(removals)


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
