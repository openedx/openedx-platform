"""
Content index and search API for Studio, built on openedx-search.

The engine (Meilisearch or Typesense) is chosen by the deployment through OPENEDX_SEARCH_BACKENDS; nothing
here talks to an engine directly. See index_config.py for the use cases and their schema.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import timedelta
from functools import wraps

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from opaque_keys import OpaqueKey
from opaque_keys.edx.keys import CourseKey, LearningContextKey, UsageKey
from opaque_keys.edx.locator import (
    LibraryCollectionLocator,
    LibraryContainerLocator,
    LibraryLocatorV2,
    LibraryUsageLocatorV2,
)
from openedx_content import api as content_api
from openedx_content import models_api as content_models
from openedx_search import api as search_api
from openedx_search.adapters import FilterGroup, FilterTerm, WriteReceipt
from openedx_search.config import BackendNotConfigured, get_backend_config
from openedx_search.documents import validate_document
from rest_framework.request import Request

from common.djangoapps.student.role_helpers import get_course_roles
from common.djangoapps.student.roles import GlobalStaff
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.content.search.models import (
    IncrementalIndexCompleted,
    _get_authz_library_org_keys_for_search,
    _get_authz_org_keys_for_search,
    _get_authz_platform_org_keys_for_search,
    authz_has_all_libraries_access,
    authz_has_platform_access,
    get_course_access_ids_for_request,
    get_library_access_ids_for_request,
)
from openedx.core.djangoapps.content_libraries import api as lib_api
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.exceptions import ItemNotFoundError

from .documents import (
    DocType,
    Fields,
    meili_id_from_opaque_key,
    searchable_doc_collections,
    searchable_doc_containers,
    searchable_doc_for_collection,
    searchable_doc_for_container,
    searchable_doc_for_course_block,
    searchable_doc_for_library_block,
    searchable_doc_tags,
)
from .index_config import (
    STUDIO_CONTENT_SCHEMA,
    STUDIO_COURSE_USE_CASE,
    STUDIO_LIBRARY_USE_CASE,
    STUDIO_USE_CASES,
    studio_registrations,
)

log = logging.getLogger(__name__)

# How long a request may block waiting for the engine to finish applying an index update before giving up
# and returning. Giving up does not lose the update: the engine has already accepted the documents and will
# apply them regardless, so this only bounds how long the user waits for the index to become consistent.
# The search signal handlers pass it for every write they make inline (with .apply() or a direct call); the
# tasks they dispatch with .delay() leave the wait unbounded, so a write that fails there is still raised
# and retried. Typesense applies writes before it answers, so there is nothing to wait for there.
SYNC_INDEX_WAIT_TIMEOUT = 3.0

# How many library items one rebuild batch holds. openedx-search refreshes the rebuild lease between batches,
# so one batch must take well under its lease (REBUILD_LEASE_SECONDS, 300s) to build.
LIBRARY_BATCH_SIZE = 100

# Studio has always issued week-long credentials; the frontend refreshes them about hourly.
STUDIO_SEARCH_CREDENTIAL_LIFETIME = timedelta(days=7)

# The filter travels inside the credential, so it is capped (see openedx-search ADR 0004).
MAX_ACCESS_IDS_IN_FILTER = 1_000
MAX_ORGS_IN_FILTER = 1_000

# Typesense refuses pages over 250 hits; Meilisearch accepts them, so one size serves both.
SEARCH_PAGE_SIZE = 250

EXCLUDED_XBLOCK_TYPES = ["course", "course_info"]

User = get_user_model()

STUDIO_COURSE_INDEX_NAME, STUDIO_LIBRARY_INDEX_NAME = (registration.index for registration in studio_registrations())

_DECLARED_FIELDS = frozenset(field.name for field in STUDIO_CONTENT_SCHEMA.fields)
_FREE_FORM_FIELDS = frozenset(field.name for field in STUDIO_CONTENT_SCHEMA.fields if field.additional_properties)

StatusCallback = Callable[[str], None]


def is_studio_search_enabled() -> bool:
    """
    Return whether a search backend is configured for the Studio indexes.

    A deployment enables Studio search by configuring an openedx-search backend (OPENEDX_SEARCH_BACKENDS plus
    OPENEDX_SEARCH_DEFAULT_BACKEND or a per-use-case override). A backend that is selected but misconfigured
    raises instead of quietly disabling search.
    """
    try:
        for use_case in STUDIO_USE_CASES:
            get_backend_config(use_case)
    except BackendNotConfigured:
        return False
    return True


def only_if_studio_search_enabled(f):
    """
    Only call `f` if Studio search is enabled
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        """Wraps the decorated function."""
        if is_studio_search_enabled():
            return f(*args, **kwargs)

    return wrapper


def _use_case_for_key(key: OpaqueKey) -> str:
    """
    Return the use case whose index holds the document(s) for the given key.

    Accepts a learning context key (course/library) or any key inside one (block, collection, container).
    """
    context_key = key if isinstance(key, LearningContextKey) else key.context_key
    if isinstance(context_key, LibraryLocatorV2):
        return STUDIO_LIBRARY_USE_CASE
    return STUDIO_COURSE_USE_CASE


############## Documents ##############

def _free_form_value(value) -> str | None:
    """
    Coerce one undeclared value of a free-form object (e.g. ``content``) to a string.

    openedx-search requires these values to be strings, while XBlock index_dictionary() output can hold lists
    and numbers. Lists of strings are joined so their words stay searchable; anything else that has no
    meaningful text form is dropped.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return " ".join(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _prepare_object(obj: Mapping, prefix: str) -> dict:
    """Return a copy of one object level without None values and with free-form values as strings."""
    free_form = prefix[:-1] in _FREE_FORM_FIELDS
    prepared = {}
    for key, value in obj.items():
        name = prefix + key
        if value is None:
            # The library rejects null; an absent field searches, filters and sorts the same way.
            continue
        if free_form and name not in _DECLARED_FIELDS:
            value = _free_form_value(value)
            if value is not None:
                prepared[key] = value
        elif isinstance(value, Mapping):
            prepared[key] = _prepare_object(value, name + ".")
        elif isinstance(value, list):
            prepared[key] = [
                _prepare_object(item, name + ".") if isinstance(item, Mapping) else item
                for item in value
                if item is not None
            ]
        else:
            prepared[key] = value
    return prepared


def prepare_document(document: Mapping) -> dict:
    """
    Turn a document from documents.py into one the Studio schema accepts.
    """
    return _prepare_object(document, "")


def _prepare_batch(docs: Iterable[Mapping], status_cb: StatusCallback) -> list[dict]:
    """
    Prepare documents for a bulk write, skipping and reporting any the schema rejects.

    A rejected document would fail its whole batch (and abort a rebuild), so one block with odd
    index_dictionary() output must not stop a library or course from being indexed.
    """
    prepared = []
    for doc in docs:
        doc = prepare_document(doc)
        try:
            validate_document(STUDIO_CONTENT_SCHEMA, doc)
        except ValueError as err:
            status_cb(f"Skipping a document the search schema rejects: {err}")
            continue
        prepared.append(doc)
    return prepared


def _course_block_doc(block) -> dict:
    """The complete index document for a course block."""
    doc = searchable_doc_for_course_block(block)
    doc.update(searchable_doc_tags(block.usage_key))
    return doc


def _library_block_doc(library_key: LibraryLocatorV2, component) -> dict:
    """The complete index document for a library component."""
    metadata = lib_api.LibraryXBlockMetadata.from_component(library_key, component)
    doc = searchable_doc_for_library_block(metadata)
    doc.update(searchable_doc_tags(metadata.usage_key))
    doc.update(searchable_doc_collections(metadata.usage_key))
    doc.update(searchable_doc_containers(metadata.usage_key, "units"))
    return doc


def _container_doc(container_key: LibraryContainerLocator) -> dict:
    """The complete index document for a library container."""
    doc = searchable_doc_for_container(container_key)
    doc.update(searchable_doc_tags(container_key))
    doc.update(searchable_doc_collections(container_key))
    match container_key.container_type:
        case content_models.Unit.type_code:
            doc.update(searchable_doc_containers(container_key, "subsections"))
        case content_models.Subsection.type_code:
            doc.update(searchable_doc_containers(container_key, "sections"))
    return doc


def _collection_doc(collection_key: LibraryCollectionLocator, collection=None) -> dict:
    """The complete index document for a library collection; see searchable_doc_for_collection()."""
    doc = searchable_doc_for_collection(collection_key, collection=collection)
    if doc.get(Fields.type):
        doc.update(searchable_doc_tags(collection_key))
    return doc


def _doc_for_key(key: OpaqueKey) -> dict | None:
    """
    Build the complete index document for any indexed key, or None when there is nothing to index.

    openedx-search replaces whole documents, so a change to one part of a document (its tags, collections or
    containers) rewrites all of it.
    """
    if isinstance(key, LibraryUsageLocatorV2):
        try:
            component = lib_api.get_component_from_usage_key(key)
        except ObjectDoesNotExist:
            return None
        # A block deleted in draft keeps its Component row (and may still be published), but has no draft to index.
        if component.versioning.draft is None:
            return None
        return _library_block_doc(key.context_key, component)
    if isinstance(key, UsageKey):
        try:
            block = modulestore().get_item(key)
        except ItemNotFoundError:
            return None
        if block.scope_ids.block_type in EXCLUDED_XBLOCK_TYPES:
            return None
        return _course_block_doc(block)
    if isinstance(key, LibraryContainerLocator):
        doc = _container_doc(key)
        # For a missing or draft-deleted container, searchable_doc_for_container() returns only the fields it can
        # derive from the key, with no display name.
        return doc if Fields.display_name in doc else None
    if isinstance(key, LibraryCollectionLocator):
        doc = _collection_doc(key)
        return doc if doc.get(Fields.type) and not doc.get("_disabled") else None
    raise TypeError(f"Studio search does not index {key!r}")


############## Writes ##############

def _wait_for_write(use_case: str, receipt: WriteReceipt, timeout: float | None = None) -> bool:
    """
    Wait for a submitted write to be applied.

    By default this blocks until the write is applied, so the default should only be used in celery tasks or
    management commands. Pass ``timeout`` (seconds) to bound the wait when calling from a request thread.

    Returns True if the write was applied, False if we stopped waiting because ``timeout`` elapsed. Giving up
    does not lose the update: the engine has already accepted it. A failed write raises WriteFailed.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    # Meilisearch almost never finishes a task in under 15ms, so the first check comes after 20ms and the
    # delay then backs off exponentially.
    sleep_delay = 0.020
    while not receipt.complete:
        if deadline is not None and time.monotonic() >= deadline:
            log.warning(
                "Stopped waiting for search write %s after %.1fs. The update has been accepted by the search "
                "engine and will still be applied; the search index is briefly stale.",
                receipt.task_id, timeout,
            )
            return False
        # Never sleep past the deadline - otherwise a 2s backoff can overshoot a short timeout.
        if deadline is not None:
            sleep_delay = min(sleep_delay, max(deadline - time.monotonic(), 0.005))
        time.sleep(sleep_delay)
        sleep_delay = min(sleep_delay * 1.5, 2.0)
        receipt = search_api.check_write(use_case, receipt)
    return True


def _upsert_docs(use_case: str, docs: Iterable[Mapping], wait_timeout: float | None = None) -> None:
    """
    Write complete documents to the given use case's index and wait for them to be applied.

    During a rebuild of that index, openedx-search writes them to the rebuild target as well.
    """
    prepared = [prepare_document(doc) for doc in docs]
    if not prepared:
        return
    _wait_for_write(use_case, search_api.upsert(use_case, prepared), wait_timeout)


def _delete_docs(
    use_case: str,
    *,
    doc_ids: list[str] | None = None,
    filters: tuple[FilterGroup, ...] | None = None,
    wait_timeout: float | None = None,
) -> None:
    """Delete documents by id or by filter and wait for the delete to be applied."""
    receipt = search_api.delete(use_case, doc_ids, filter=filters)
    _wait_for_write(use_case, receipt, wait_timeout)


def _match(field: str, *values) -> FilterGroup:
    """A filter group matching documents whose ``field`` has any of ``values``."""
    return FilterGroup((FilterTerm(field, tuple(values)),))


def reconcile_indexes(status_cb: StatusCallback | None = None, warn_cb: StatusCallback | None = None) -> None:
    """
    Create the Studio course and library indexes when missing and apply settings that drifted.

    openedx-search compares each index with the registered schema and changes only what it can change in place.
    It never deletes documents: an index it cannot reconcile in place (e.g. a Meilisearch index with another
    primary key) raises, and needs a rebuild with ``reindex_studio``.

    ``migrate`` does not call this: openedx-search reconciles every registered index, these included, after
    ``migrate`` of the default database. This backs init_index().
    """
    if status_cb is None:
        status_cb = log.info
    if warn_cb is None:
        warn_cb = log.warning

    for use_case in STUDIO_USE_CASES:
        populate_cmd = (
            "./manage.py cms reindex_studio --libraries-only" if use_case == STUDIO_LIBRARY_USE_CASE
            else "./manage.py cms reindex_studio"
        )
        result = search_api.reconcile(use_case)
        if result.changed:
            warn_cb(
                f"Studio search index '{result.index}' was created or had its settings updated. "
                f"If it is new or empty, run '{populate_cmd}' to populate it."
            )
        else:
            status_cb(f"Studio search index '{result.index}' is correctly configured. No action needed.")


def init_index(status_cb: StatusCallback | None = None, warn_cb: StatusCallback | None = None) -> None:
    """
    This method is depricated as of Verawood and would be removed in the future release.

    This is a compatibility wrapper around reconcile_indexes().
    """
    log.warning("init_index is deprecated as of Verawood and will be removed in the future release.")
    reconcile_indexes(status_cb=status_cb, warn_cb=warn_cb)


def _recurse_children(block, fn, status_cb: StatusCallback | None = None) -> None:
    """
    Recurse the children of an XBlock and call the given function for each

    The main purpose of this is just to wrap the loading of each child in
    try...except. Otherwise block.get_children() would do what we need.
    """
    if block.has_children:
        for child_id in block.children:
            try:
                child = block.get_child(child_id)
                if child is None:
                    # XBlocks with XModuleMixin will return None from get_child() instead of raising an exception :/
                    raise ItemNotFoundError(f"block.get_child() from {block.usage_key} failed to load child {child_id}")
            except Exception as err:  # pylint: disable=broad-except
                log.exception(err)
                if status_cb is not None:
                    status_cb(f"Unable to load block {child_id}")
            else:
                fn(child)


def _course_docs(course_key: CourseKey, status_cb: StatusCallback) -> list[dict]:
    """Build the documents for every block in a course."""
    # Pre-fetch the course with all of its children:
    course = modulestore().get_course(course_key, depth=None)
    if course is None:
        status_cb(f"Error: course {course_key} does not seem to exist! It may have been incompletely deleted.")
        return []

    docs = []

    def add_with_children(block):
        """Recursively index the given XBlock/component"""
        docs.append(_course_block_doc(block))
        _recurse_children(block, add_with_children)

    _recurse_children(course, add_with_children)
    return docs


def index_course(course_key: CourseKey, status_cb: StatusCallback | None = None) -> list[dict]:
    """
    Rebuilds the index documents for a given course, in the live course index.
    """
    if status_cb is None:
        status_cb = log.info
    docs = _prepare_batch(_course_docs(course_key, status_cb), status_cb)
    # Add all the docs in this course at once (usually faster than adding one at a time):
    _upsert_docs(STUDIO_COURSE_USE_CASE, docs)
    return docs


def _library_batches(
    lib_key: LibraryLocatorV2, status_cb: StatusCallback, *, full_index: bool = True
) -> Iterator[list[dict]]:
    """
    Yield the documents of one library in batches: its components, then (with full_index) its collections and
    its containers, LIBRARY_BATCH_SIZE at a time to bound memory use and keep the rebuild lease fresh.

    A document that fails to build is reported and skipped.
    """
    components = Paginator(lib_api.get_library_components(lib_key).order_by("pk"), LIBRARY_BATCH_SIZE)
    for page in components.page_range:
        docs = []
        for component in components.page(page).object_list:
            try:
                docs.append(_library_block_doc(lib_key, component))
            except Exception as err:  # pylint: disable=broad-except
                status_cb(f"Error indexing library component {component}: {err}")
        yield docs
    if not full_index:
        return

    library = lib_api.get_library(lib_key)

    collections = content_api.get_collections(library.learning_package_id, enabled=True)
    num_collections = collections.count()
    num_collections_done = 0
    if num_collections:
        status_cb(f"Now indexing {num_collections} collections in library {lib_key}")
    paginator = Paginator(collections, LIBRARY_BATCH_SIZE)
    for page in paginator.page_range:
        docs = []
        for collection in paginator.page(page).object_list:
            try:
                collection_key = lib_api.library_collection_locator(lib_key, collection.collection_code)
                docs.append(_collection_doc(collection_key, collection=collection))
            except Exception as err:  # pylint: disable=broad-except
                status_cb(f"Error indexing collection {collection}: {err}")
            num_collections_done += 1
        yield docs
    status_cb(f"Indexed {num_collections_done}/{num_collections} collections in library {lib_key}")

    containers = content_api.get_containers(library.learning_package_id)
    num_containers = containers.count()
    num_containers_done = 0
    if num_containers:
        status_cb(f"Now indexing {num_containers} containers in library {lib_key}")
    paginator = Paginator(containers, LIBRARY_BATCH_SIZE)
    for page in paginator.page_range:
        docs = []
        for container in paginator.page(page).object_list:
            try:
                docs.append(_container_doc(lib_api.library_container_locator(lib_key, container)))
            except Exception as err:  # pylint: disable=broad-except
                status_cb(f"Error indexing container {container.entity_ref}: {err}")
            num_containers_done += 1
        yield docs
        status_cb(f"Indexed {num_containers_done}/{num_containers} containers in library {lib_key}")


def _write_source(use_case: str, source: Callable[[], Iterable[search_api.SourceBatch]]) -> None:
    """Write every batch of a rebuild source straight to the live index, waiting for each one."""
    for batch in source():
        _upsert_docs(use_case, batch.documents)


def rebuild_index(  # pylint: disable=too-many-statements
    status_cb: StatusCallback | None = None, incremental=False, include_courses=True
) -> None:
    """
    Rebuild the Studio search indexes from scratch

    Libraries go into the library index, courses into the course index. Each index is rebuilt and swapped in
    separately by openedx-search, so the library index is live as soon as the (fast) library pass finishes.

    With incremental=True the documents are written straight to the live indexes, and each finished course or
    library is recorded in IncrementalIndexCompleted so an interrupted run resumes where it stopped.

    With include_courses=False only the library index is rebuilt. This is how an existing install
    populates the library index when upgrading from a single shared index without reindexing courses.
    """
    if status_cb is None:
        status_cb = log.info

    # Get the lists of libraries
    status_cb("Counting libraries...")
    keys_indexed = []
    if incremental:
        keys_indexed = list(IncrementalIndexCompleted.objects.values_list("context_key", flat=True))
        if keys_indexed:
            status_cb(f"Resuming incremental index - {len(keys_indexed)} courses/libraries already indexed.")
    lib_keys = [
        lib.library_key
        for lib in lib_api.ContentLibrary.objects.select_related("org").only("org", "slug").order_by("-id")
        if lib.library_key not in keys_indexed
    ]
    num_libraries = len(lib_keys)

    # Get the list of courses
    status_cb("Counting courses...")
    num_courses = CourseOverview.objects.count() if include_courses else 0

    # Some counters so we can track our progress as indexing progresses:
    num_libs_skipped = len(keys_indexed)
    progress = {
        "contexts": num_libs_skipped,  # How many courses/libraries we've indexed
        "blocks": 0,  # How many individual components/XBlocks we've indexed
    }
    num_contexts = num_courses + num_libraries + num_libs_skipped

    status_cb(f"Found {num_courses} courses, {num_libraries} libraries.")

    ############## Libraries ##############
    def library_source() -> Iterator[search_api.SourceBatch]:
        for lib_key in lib_keys:
            status_cb(f"{progress['contexts'] + 1}/{num_contexts}. Now indexing blocks in library {lib_key}")
            for docs in _library_batches(lib_key, status_cb):
                batch = _prepare_batch(docs, status_cb)
                progress["blocks"] += len(batch)
                yield search_api.SourceBatch(unit=str(lib_key), documents=batch)
            # Mark this library as indexed. The generator only resumes here after the caller has written the
            # library's last batch.
            if incremental:
                IncrementalIndexCompleted.objects.get_or_create(context_key=lib_key)
            progress["contexts"] += 1

    # A write error is not caught here: an incomplete library index must not be swapped in or followed by the
    # course index cleanup, and the Celery task needs the error to retry.
    status_cb("Indexing libraries...")
    if incremental:
        _write_source(STUDIO_LIBRARY_USE_CASE, library_source)
    else:
        search_api.rebuild(STUDIO_LIBRARY_USE_CASE, library_source)

    # Library content used to be stored in the course index. Now that the library index has it, drop the old copies.
    delete_library_docs_from_course_index(status_cb)

    ############## Courses ##############
    def course_source() -> Iterator[search_api.SourceBatch]:
        # To reduce memory usage on large instances, split up the CourseOverviews into pages of 1,000 courses:
        paginator = Paginator(CourseOverview.objects.only("id", "display_name").order_by("-created", "id"), 1000)
        for page in paginator.page_range:
            for course in paginator.page(page).object_list:
                status_cb(
                    f"{progress['contexts'] + 1}/{num_contexts}. "
                    f"Now indexing course {course.display_name} ({course.id})"
                )
                if course.id in keys_indexed:
                    progress["contexts"] += 1
                    continue
                batch = _prepare_batch(_course_docs(course.id, status_cb), status_cb)
                progress["blocks"] += len(batch)
                yield search_api.SourceBatch(unit=str(course.id), documents=batch)
                if incremental:
                    IncrementalIndexCompleted.objects.get_or_create(context_key=course.id)
                progress["contexts"] += 1

    if include_courses:
        status_cb("Indexing courses...")
        if incremental:
            _write_source(STUDIO_COURSE_USE_CASE, course_source)
        else:
            search_api.rebuild(STUDIO_COURSE_USE_CASE, course_source)

    IncrementalIndexCompleted.objects.all().delete()
    status_cb(
        f"Done! {progress['blocks']} blocks indexed across {progress['contexts']} courses, collections and libraries."
    )


def upsert_xblock_index_doc(usage_key: UsageKey, recursive: bool = True) -> None:
    """
    Creates or updates the document for the given XBlock in the search index


    Args:
        usage_key (UsageKey): The usage key of the XBlock to index
        recursive (bool): If True, also index all children of the XBlock
    """
    xblock = modulestore().get_item(usage_key)
    xblock_type = xblock.scope_ids.block_type

    if xblock_type in EXCLUDED_XBLOCK_TYPES:
        return

    docs = []

    def add_with_children(block):
        """Recursively index the given XBlock/component"""
        docs.append(_course_block_doc(block))
        if recursive:
            _recurse_children(block, add_with_children)

    add_with_children(xblock)

    _upsert_docs(STUDIO_COURSE_USE_CASE, docs)


def delete_index_doc(key: OpaqueKey, *, delete_children: bool = False, wait_timeout: float | None = None) -> None:
    """
    Deletes the document for the given XBlock from the search index

    Args:
        key (OpaqueKey): The opaque key of the XBlock/Container to be removed from the index
    """
    use_case = _use_case_for_key(key)
    _delete_docs(use_case, doc_ids=[meili_id_from_opaque_key(key)], wait_timeout=wait_timeout)
    if delete_children:
        _delete_docs(
            use_case,
            filters=(_match(f"{Fields.breadcrumbs}.{Fields.usage_key}", str(key)),),
            wait_timeout=wait_timeout,
        )


def delete_docs_with_context_key(key: OpaqueKey) -> None:
    """
    Delete all docs for given context key
    """
    _delete_docs(_use_case_for_key(key), filters=(_match(Fields.context_key, str(key)),))


def delete_library_docs_from_course_index(status_cb: StatusCallback | None = None) -> None:
    """
    Delete every non-course document from the course index.

    Before the course/library index split, library blocks, containers and collections were stored in the
    course index. This removes those leftovers. It is a no-op once they are gone.
    """
    if status_cb is None:
        status_cb = log.info

    status_cb(f"Removing library documents from course index '{STUDIO_COURSE_INDEX_NAME}'...")
    # openedx-search filters match values exactly, with no negation, so this names the non-course types.
    _delete_docs(
        STUDIO_COURSE_USE_CASE,
        filters=(_match(Fields.type, DocType.library_block, DocType.library_container, DocType.collection),),
    )


def upsert_library_block_index_doc(usage_key: UsageKey, wait_timeout: float | None = None) -> None:
    """
    Creates or updates the document for the given Library Block in the search index

    ``wait_timeout`` bounds how long to wait for the engine to apply the update; pass it when
    calling from a request thread so a slow search backend cannot hold the response open.
    """
    library_block = lib_api.get_component_from_usage_key(usage_key)
    _upsert_docs(
        STUDIO_LIBRARY_USE_CASE,
        [_library_block_doc(usage_key.context_key, library_block)],
        wait_timeout=wait_timeout,
    )


def upsert_library_collection_index_doc(
    collection_key: LibraryCollectionLocator, wait_timeout: float | None = None
) -> None:
    """
    Creates, updates, or deletes the document for the given Library Collection in the search index.

    If the Collection is not found or disabled (i.e. soft-deleted), then delete it from the search index.
    """
    doc = _collection_doc(collection_key)
    # Soft-deleted/disabled/hard-deleted collections are removed from the index:
    # (If the collection is soft-deleted, searchable_doc_for_collection() sets `_disabled: True`)
    # (If the collection is hard-deleted, searchable_doc_for_collection() leaves all fields other than ID empty)
    if doc.get("_disabled") or not doc.get(Fields.type):
        _delete_docs(STUDIO_LIBRARY_USE_CASE, doc_ids=[doc[Fields.id]], wait_timeout=wait_timeout)
        return

    # Normal case - update the collection doc.
    _upsert_docs(STUDIO_LIBRARY_USE_CASE, [doc], wait_timeout=wait_timeout)

    # We do NOT update the individual entities (components/containers) in the collection here.
    # This event can be called if a single entity is added or removed from the collection (to update the "# of items in
    # collection" field (Fields.num_children), and we don't want to re-index all entities in that case).
    #
    # If the collection is renamed, the COLLECTION_CHANGED signal will be emitted, and content_libraries will handle it
    # and emit CONTENT_OBJECT_ASSOCIATIONS_CHANGED for every entity in the collection, which will update their
    # "collections" field in the search index.
    #
    # If the collection is enabled/disabled/deleted, the COLLECTION_CHANGED signal will include all entities in the
    # collection as added or removed, which the same libraries signal handler will convert to
    # CONTENT_OBJECT_ASSOCIATIONS_CHANGED events, which will update them.


def update_library_components_collections(
    collection_key: LibraryCollectionLocator,
    batch_size: int = 1000,
) -> None:
    """
    Updates the "collections" field for all components associated with a given Library Collection.

    Each component's whole document is rewritten, in batches, because openedx-search replaces whole documents.
    """
    library_key = collection_key.lib_key
    library = lib_api.get_library(library_key)
    components = content_api.get_collection_components(
        library.learning_package_id,
        collection_key.collection_id,
    )

    paginator = Paginator(components, batch_size)
    for page in paginator.page_range:
        docs = [_library_block_doc(library_key, component) for component in paginator.page(page).object_list]
        log.info(
            f"Updating document.collections for library {library_key} components page {page} / {paginator.num_pages}"
        )
        _upsert_docs(STUDIO_LIBRARY_USE_CASE, docs)


def update_library_containers_collections(
    collection_key: LibraryCollectionLocator,
    batch_size: int = 1000,
) -> None:
    """
    Updates the "collections" field for all containers associated with a given Library Collection.

    Each container's whole document is rewritten, in batches, because openedx-search replaces whole documents.
    """
    library_key = collection_key.lib_key
    library = lib_api.get_library(library_key)
    container_entities = (
        content_api.get_collection_entities(
            library.learning_package_id,
            collection_key.collection_id,
        )
        .exclude(container=None)
        .select_related("container")
    )

    paginator = Paginator(container_entities, batch_size)
    for page in paginator.page_range:
        docs = [
            _container_doc(lib_api.library_container_locator(library_key, container_entity.container))
            for container_entity in paginator.page(page).object_list
        ]
        log.info(
            f"Updating document.collections for library {library_key} containers page {page} / {paginator.num_pages}"
        )
        _upsert_docs(STUDIO_LIBRARY_USE_CASE, docs)


def upsert_library_container_index_doc(
    container_key: LibraryContainerLocator, wait_timeout: float | None = None
) -> None:
    """
    Creates, updates, or deletes the document for the given Library Container in the search index.

    TODO: add support for indexing a container's components, like upsert_library_collection_index_doc does.
    """
    doc = _container_doc(container_key)

    # Soft-deleted/disabled containers and hard-deleted containers are removed from the index.
    if doc.get("_disabled") or not doc.get(Fields.type):
        _delete_docs(STUDIO_LIBRARY_USE_CASE, doc_ids=[doc[Fields.id]], wait_timeout=wait_timeout)
    else:
        _upsert_docs(STUDIO_LIBRARY_USE_CASE, [doc], wait_timeout=wait_timeout)


def upsert_content_library_index_docs(
    library_key: LibraryLocatorV2, full_index: bool = False, wait_timeout: float | None = None
) -> None:
    """
    Creates or updates the documents for the given Content Library in the search index

    With full_index, the library's collections and containers are rewritten too.
    """
    for docs in _library_batches(library_key, log.info, full_index=full_index):
        _upsert_docs(STUDIO_LIBRARY_USE_CASE, docs, wait_timeout=wait_timeout)


def upsert_content_object_index_doc(key: OpaqueKey, wait_timeout: float | None = None) -> None:
    """
    Rewrite the document of a course or library item after its tags, collections or containers changed.

    Nothing is written when the item no longer exists; its own delete event removes its document.
    """
    doc = _doc_for_key(key)
    if doc is None:
        log.info(f"Not updating the search document for {key}: it no longer exists.")
        return
    _upsert_docs(_use_case_for_key(key), [doc], wait_timeout=wait_timeout)


############## Credentials ##############

# SearchAccess ids start at 1, so a credential scoped to this id matches no document. openedx-search rejects
# an empty filter term, so this is how a user with no access still gets a working credential.
NO_ACCESS_ID = 0


def _access_scope(orgs: list[str], access_ids: list[int]) -> search_api.CredentialScope:
    """
    Build the scope ``org IN orgs OR access_id IN access_ids``.
    """
    terms = []
    if orgs:
        terms.append(FilterTerm(Fields.org, tuple(orgs)))
    if access_ids or not orgs:
        terms.append(FilterTerm(Fields.access_id, tuple(access_ids) or (NO_ACCESS_ID,)))
    return search_api.CredentialScope(filters=(FilterGroup(tuple(terms)),))


def _get_user_orgs(request: Request) -> list[str]:
    """
    Get the org.short_names for the organizations that the requesting user has OrgStaffRole or OrgInstructorRole.

    Note: org-level roles have course_id=None to distinguish them from course-level roles.

    Also includes orgs where the user holds an org-wide (glob) authz course role, so that
    authz-only users granted at the org level (e.g. ``course-v1:Org+*``) are covered by the
    ``org IN [...]`` search filter clause rather than being dropped.
    """
    course_roles = get_course_roles(request.user)
    orgs = set(
        role.org for role in course_roles if role.course_id is None and role.role in ["staff", "instructor"]
    )
    # Union in org-level authz grants (flag-gated per org inside the helper).
    orgs.update(_get_authz_org_keys_for_search(request.user, omit_orgs=list(orgs)))
    # A platform-wide (course-v1:*) authz grant, when the flag is not globally on,
    # surfaces its force-on-override orgs here. (When the flag IS globally on,
    # _get_course_access_scope short-circuits to see-everything before this runs.)
    orgs.update(_get_authz_platform_org_keys_for_search(request.user, omit_orgs=list(orgs)))
    return list(orgs)


def _get_user_library_orgs(request: Request) -> list[str]:
    """
    Get the org short_names for the organizations where the requesting user holds
    an org-wide (``lib:Org:*``) authz ``view_library`` grant, so those users are
    covered by the library filter's ``org IN [...]`` clause rather than dropped.

    Legacy library-team access is per-library, not org-wide, so it contributes
    only to the library access-id clause, not here.
    """
    return list(_get_authz_library_org_keys_for_search(request.user, omit_orgs=[]))


def _get_course_access_scope(request: Request) -> search_api.CredentialScope:
    """
    Return the credential scope for the COURSE index based on the requesting
    user's course-view permissions (legacy course/org roles unioned with authz
    ``view_course`` grants).
    """
    # Global staff can see anything, so no filters required.
    if GlobalStaff().has_user(request.user):
        return search_api.CredentialScope(unrestricted=True)

    # An authz platform-wide grant (course-v1:*) is the authz analogue of global
    # staff -- it means "all courses across the platform", so no filters required.
    if authz_has_platform_access(request.user):
        return search_api.CredentialScope(unrestricted=True)

    # Everyone else is limited to their org staff roles...
    user_orgs = _get_user_orgs(request)[:MAX_ORGS_IN_FILTER]

    # ...or the N most recent courses they can access.
    access_ids = get_course_access_ids_for_request(request, omit_orgs=user_orgs)[:MAX_ACCESS_IDS_IN_FILTER]
    return _access_scope(user_orgs, access_ids)


def _get_library_access_scope(request: Request) -> search_api.CredentialScope:
    """
    Return the credential scope for the LIBRARY index based on the requesting
    user's library-view permissions (legacy library-team access unioned with authz
    ``view_library`` grants).
    """
    # Global staff can see anything, so no filters required.
    if GlobalStaff().has_user(request.user):
        return search_api.CredentialScope(unrestricted=True)

    # An authz platform-wide library grant (lib:*) admits every library, so no
    # filters required.
    if authz_has_all_libraries_access(request.user):
        return search_api.CredentialScope(unrestricted=True)

    # Everyone else is limited to the orgs they hold an org-wide library grant on...
    user_orgs = _get_user_library_orgs(request)[:MAX_ORGS_IN_FILTER]

    # ...or the N most recent libraries they can access.
    access_ids = get_library_access_ids_for_request(request, omit_orgs=user_orgs)[:MAX_ACCESS_IDS_IN_FILTER]
    return _access_scope(user_orgs, access_ids)


def generate_user_token_for_studio_search(request) -> dict:
    """
    Return the search credentials that only allow the user to search content that they have permission to view.

    Each index gets its own credential, under "course" and "library", holding the engine name, the public
    engine URL, the index name and a scoped key. A user who can see nothing in an index still gets a
    credential for it, scoped to match no document. On Typesense minting makes no call to the engine; on
    Meilisearch the adapter looks up the uid of the key that signs the tenant token, once per credential.

    The top-level "url", "index_name" and "api_key" repeat the course credential for frontends that predate
    per-index credentials. They only cover the course index.
    """
    scopes = {
        "course": (STUDIO_COURSE_USE_CASE, _get_course_access_scope(request)),
        "library": (STUDIO_LIBRARY_USE_CASE, _get_library_access_scope(request)),
    }
    response = {
        "course_index_name": STUDIO_COURSE_INDEX_NAME,
        "library_index_name": STUDIO_LIBRARY_INDEX_NAME,
    }
    for name, (use_case, scope) in scopes.items():
        credential = search_api.mint_credential(use_case, scope, STUDIO_SEARCH_CREDENTIAL_LIFETIME)
        response[name] = {
            "engine": get_backend_config(use_case).engine,
            "url": credential.url,
            "index_name": credential.index_name,
            "api_key": credential.api_key,
        }

    # Deprecated: use "course" and "library". Remove once frontends read the per-index credentials.
    response["url"] = response["course"]["url"]
    response["index_name"] = response["course"]["index_name"]
    response["api_key"] = response["course"]["api_key"]
    return response


############## Reads ##############

def count_course_blocks(context_key: str, *, ancestor_usage_keys: list[str]) -> int:
    """
    Count the course index documents in a course or legacy library that sit under any of the given blocks.

    The count comes from the search index, so it may not be 100% accurate or up to date; use it only for
    analysis/estimation purposes. On Meilisearch it is an estimate.
    """
    if not ancestor_usage_keys:
        return 0
    query = search_api.SearchQuery(
        filters=(
            _match(Fields.context_key, context_key),
            _match(f"{Fields.breadcrumbs}.{Fields.usage_key}", *ancestor_usage_keys),
        ),
        limit=1,
    )
    return search_api.search(STUDIO_COURSE_USE_CASE, query).total


def get_all_blocks_from_context(context_key: str) -> Iterator[dict]:
    """
    Lazily yields all block documents for a given course or legacy library context key, one page at a time.

    This data may not always be 100% accurate / up to date because it's based
    on the search index, so this should only be used for analysis/estimation
    purposes. Meilisearch returns at most its pagination.maxTotalHits (1000 by default) hits for one query.
    """
    offset = 0
    while True:
        result = search_api.search(
            STUDIO_COURSE_USE_CASE,
            search_api.SearchQuery(
                filters=(_match(Fields.context_key, context_key),),
                offset=offset,
                limit=SEARCH_PAGE_SIZE,
            ),
        )
        yield from result.documents
        offset += SEARCH_PAGE_SIZE
        if result.total <= offset or not result.documents:
            break
