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
from .data import GeneratedArchive, Outcome, PassResult
from .models import OfflineArchive as _OfflineArchive
from .storage import delete_archive as _delete_archive
from .toggles import is_offline_content_enabled as _is_offline_content_enabled

log = logging.getLogger(__name__)


class _Leaf(NamedTuple):
    """
    What a pass needs to know about one leaf block of the published branch.

    Attributes:
        usage_key: the block's key, without branch and version.
        supported: whether its type has ``content_view``.
        published_on: its publish time.
        settings_hash: the hash of the settings its archive is built with (:func:`_settings_hash`).
    """
    usage_key: UsageKey
    supported: bool
    published_on: datetime | None
    settings_hash: str


class _Course(NamedTuple):
    """
    What generation needs to know about the published course.

    Attributes:
        mobile_available: whether it is available on mobile.
        leaves: its leaf blocks.
        version: the version of its published branch that was read.
    """
    mobile_available: bool
    leaves: list[_Leaf]
    version: str


class _CourseKeys(NamedTuple):
    """
    What a prune needs to know about the published course.

    Attributes:
        mobile_available: whether it is available on mobile.
        keys: the keys of its leaf blocks, without branch and version.
        version: the version of its published branch that was read.
    """
    mobile_available: bool
    keys: set[UsageKey]
    version: str


def get_course_versions(course_keys: Iterable[CourseKey]) -> dict[CourseKey, str]:
    """
    Return the offline content versions of ``course_keys``.

    Returns:
        The version of each course by course key; a course without a version is left out.
    """
    return _manifest.course_versions(course_keys)


def get_generated_archives(usage_keys: Iterable[UsageKey]) -> dict[UsageKey, GeneratedArchive]:
    """
    Return the generated archives of the blocks of ``usage_keys``.

    Returns:
        The archive of each block that has a generated one, by usage key without branch and version; the other
        blocks are left out.
    """
    return {archive.usage_key: archive for archive in _manifest.generated_archives(usage_keys)}


def generate_course(course_key: CourseKey) -> PassResult:
    """
    Bring the manifest of ``course_key`` in line with its published branch.

    A course not found loses its rows. Leaves to render are counted, not changed: an out-of-date archive is served
    until rebuilt.
    """
    course_key = _canonical(course_key)

    if not _is_offline_content_enabled(course_key):
        log.info("Offline content for %s: disabled; nothing generated.", course_key)

        return PassResult(course_key, Outcome.DISABLED)

    course = _published_course(course_key)

    if course is None:
        return _remove_course_not_found(course_key)

    if not course.mobile_available:
        log.info("Offline content for %s: not available on mobile; nothing generated.", course_key)

        return PassResult(course_key, Outcome.NOT_AVAILABLE_ON_MOBILE)

    _manifest.ensure_course(course_key)  # the course's row, committed before the pass's transaction

    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)

        if _published_version(course_key) != course.version:  # read under the course's lock
            return _left_published_again(course_key, "left to the next pass")

        rows = _manifest.archive_rows(course_id)
        new, promote, demote, to_render = [], [], [], 0

        for leaf in course.leaves:
            row = rows.pop(leaf.usage_key, None)

            if leaf.supported and _needs_render(leaf, row):
                to_render += 1

            if row is None:
                new.append((leaf.usage_key, leaf.supported))
                continue

            if leaf.supported and row.bare:  # the type gained content_view
                promote.append(row.pk)
            elif not leaf.supported and not row.bare:  # the type lost it
                demote.append(row)

        removed = _apply_changes(course_key, course_id, removals=rows.values(), new=new, promote=promote, demote=demote)

    supported = sum(leaf.supported for leaf in course.leaves)
    unsupported = len(course.leaves) - supported

    log.info(
        "Offline content for %s: %d supported, %d unsupported, %d removed, %d to render.",
        course_key, supported, unsupported, removed, to_render,
    )

    return PassResult(
        course_key, Outcome.DONE, supported=supported, unsupported=unsupported, removed=removed, to_render=to_render
    )


def prune_course(course_key: CourseKey) -> PassResult:
    """
    Remove what must no longer exist for ``course_key``.

    All of its rows go when offline content is disabled for the course, it is not found or it is not available on
    mobile, and otherwise the rows of blocks no longer published.
    """
    course_key = _canonical(course_key)

    if not _is_offline_content_enabled(course_key):  # no course is read, only its published version
        outcome, version, keep = Outcome.DISABLED, _published_version(course_key), ()
    elif (course := _published_keys(course_key)) is None:
        outcome, version, keep = Outcome.NOT_FOUND, "", ()
    else:  # a course not available on mobile comes without its keys
        outcome = Outcome.DONE if course.mobile_available else Outcome.NOT_AVAILABLE_ON_MOBILE
        version, keep = course.version, course.keys

    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)

        if _published_version(course_key) != version:  # read under the course's lock
            return _left_published_again(course_key, "nothing removed, run the prune again")

        removed = _remove_rows(course_key, course_id, keep)

    return PassResult(course_key, outcome, removed=removed)


def iter_course_keys(start_after: CourseKey | None = None) -> Iterator[CourseKey]:
    """
    Yield the key of every course that has a published branch, in key order.

    The keys come from the split modulestore's course index, a page at a time along its
    unique key: no course structure is loaded and the catalogue is never held whole.

    Arguments:
        start_after: the key to start after, or None to start from the first.
    """
    return _page_through(_course_index_keys_after, start_after)


def iter_offline_course_keys(start_after: CourseKey | None = None) -> Iterator[CourseKey]:
    """
    Yield the key of every course that has a row in the manifest, in key order, a page at a time.

    Arguments:
        start_after: the key to start after, or None to start from the first.
    """
    return _page_through(_manifest.course_keys_after, start_after)


def _course_index_keys_after(after: CourseKey | None) -> list[CourseKey]:
    """
    Return the next ``BATCH_SIZE`` keys of courses with a published branch in the course index, in key order.

    Libraries have no published branch.

    Arguments:
        after: the key to start after, or None to start from the first.
    """
    courses = SplitModulestoreCourseIndex.objects.exclude(published_version="").order_by("course_id")

    if after is not None:
        courses = courses.filter(course_id__gt=after)

    return list(courses.values_list("course_id", flat=True)[:_manifest.BATCH_SIZE])


def _page_through(
    read_page: Callable[[CourseKey | None], list[CourseKey]], after: CourseKey | None
) -> Iterator[CourseKey]:
    """
    Yield the keys of the pages ``read_page`` returns, a page at a time.

    Each page starts after the last key of the one before (keyset paging); the first page that is not full is the last.

    Arguments:
        read_page: reads the page after a key, or the first page for None.
        after: the key the first page starts after, or None.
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
    Yield the published course ``course_key`` with every block, or None, in one bulk operation.
    """
    store = modulestore()
    with store.bulk_operations(course_key, emit_signals=False), \
            store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
        yield store.get_course(course_key, depth=None)


def _published_keys(course_key: CourseKey) -> _CourseKeys | None:
    """
    Return the published course ``course_key`` as a prune reads it: no leaf's type, no course setting.

    Returns:
        The course, or None when it has no published branch. A course that is not available on mobile comes without
        its keys.
    """
    with _published(course_key) as course:
        if course is None:
            return None

        leaves = _iter_leaf_blocks(course) if course.mobile_available else ()
        keys = {_canonical(block.usage_key) for block, _ in leaves}

        return _CourseKeys(course.mobile_available, keys, str(course.course_version))


def _published_course(course_key: CourseKey) -> _Course | None:
    """
    Return the published course ``course_key`` with its leaf blocks in course order.

    Returns:
        The course, or None when it has no published branch. A course that is not available on mobile comes without
        its leaves: no block below the course is loaded. A leaf whose type has no ``content_view`` is never rendered,
        so it comes without its publish time and settings hash.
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
    Return the hash of the settings an archive of ``block`` is built with.

    They are every inheritable field's value as the block sees it, ``course_wide`` and whether ``subsection`` is
    timed or proctored.

    Arguments:
        course_wide: the course's language, in which archives are rendered, and its custom CSS and JavaScript lists
            (Advanced Settings), which the packager adds to the archive page.
        subsection: the block's subsection, which makes the block unsupported when it is timed or proctored; None
            (left out of the hash) when the block has none.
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
    Return whether a later step renders ``leaf``.

    Arguments:
        leaf: a leaf whose type has ``content_view``.
        row: the leaf's row as the pass read it, None when it has none.
    """
    if row is None or row.status in (_OfflineArchive.Status.PENDING, _OfflineArchive.Status.FAILED):
        return True

    if row.built_on is None or leaf.published_on is None:
        return True

    return row.built_on < leaf.published_on or row.built_with_inherited_settings != leaf.settings_hash


def _published_version(course_key: CourseKey) -> str:
    """
    Return the published version of ``course_key``, empty when the course has no published branch.
    """
    index = SplitModulestoreCourseIndex.objects.filter(course_id=course_key)

    return index.values_list("published_version", flat=True).first() or ""


def _supports_offline_content(block: XBlock) -> bool:
    """
    Return whether ``block`` can have an offline archive, which is when its class implements ``content_view``.

    Blocks opt in by implementing the view.
    """
    return callable(getattr(block, "content_view", None))


def _iter_leaf_blocks(course: XBlock) -> Iterator[tuple[XBlock, XBlock | None]]:
    """
    Yield the blocks of the course tree that have no children, in course order.

    A block that is the child of two units is yielded once, at its first place.

    Yields:
        Each block with its subsection (its nearest ``sequential`` ancestor), or None when it has none.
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


def _remove_course_not_found(course_key: CourseKey) -> PassResult:
    """
    Remove the rows of ``course_key``, which generation did not find, and return what the pass did.
    """
    with transaction.atomic():
        course_id = _manifest.lock_course(course_key)

        if _published_version(course_key) != "":  # read under the course's lock
            return _left_published_again(course_key, "left to the next pass")

        removed = _remove_rows(course_key, course_id)
        log.info("Offline content for %s: course not found; %d row(s) removed.", course_key, removed)

    return PassResult(course_key, Outcome.NOT_FOUND, removed=removed)


def _left_published_again(course_key: CourseKey, left: str) -> PassResult:
    """
    Log that a pass found its course published again since it read it, and return the pass's result.

    A pass checks the published version before any write, so there is nothing to undo.

    Arguments:
        left: the end of the log line, what becomes of the work the pass leaves undone.
    """
    log.info("Offline content for %s: published again since this pass read it; %s.", course_key, left)

    return PassResult(course_key, Outcome.PUBLISHED_AGAIN)


def _remove_rows(course_key: CourseKey, course_id: int | None, keep: Collection[UsageKey] = ()) -> int:
    """
    Remove the archive rows of the course whose blocks are not in ``keep`` and return how many went.

    It runs under the course's lock.

    Arguments:
        course_id: the id of the course's row, or None when it has none, and then no archive rows either.
    """
    if course_id is None:
        return 0

    removals = [row for row in _manifest.archive_rows(course_id).values() if row.usage_key not in keep]

    return _apply_changes(course_key, course_id, removals=removals)


def _apply_changes(
    course_key: CourseKey, course_id: int, *, removals: Collection[_manifest.ArchiveRow],
    new: Iterable[tuple[UsageKey, bool]] = (), promote: Iterable[int] = (),
    demote: Collection[_manifest.ArchiveRow] = (),
) -> int:
    """
    Apply a pass's changes to the manifest (:func:`manifest.apply_changes`) and return how many rows were removed.

    A ``generated`` row that goes or turns bare moves the course's version.
    """
    _manifest.apply_changes(course_id, new=new, promote=promote, demote=demote, removals=removals)

    # Removal part
    paths = [row.path for row in (*demote, *removals) if row.status == _OfflineArchive.Status.GENERATED]
    if paths:
        _manifest.move_version(course_id)
        transaction.on_commit(lambda: _delete_archives(course_key, paths))

    return len(removals)


def _delete_archives(course_key: CourseKey, paths: list[str]) -> None:
    """
    Delete the archives under ``paths``, each on its own.

    One that fails is logged and left behind.
    """
    for path in paths:
        try:
            _delete_archive(path)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception(
                "Offline content for %s: the archive %s could not be deleted and is left behind.", course_key, path
            )
