"""
Tests for the search index update handlers
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from django.test import LiveServerTestCase, TestCase, override_settings
from freezegun import freeze_time
from opaque_keys.edx.locator import (
    LibraryCollectionLocator,
    LibraryContainerLocator,
    LibraryLocatorV2,
    LibraryUsageLocatorV2,
)
from openedx_events.content_authoring.data import (
    ContentLibraryData,
    ContentObjectChangedData,
    LibraryBlockData,
    LibraryCollectionData,
    LibraryContainerData,
)
from organizations.tests.factories import OrganizationFactory

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.content_libraries import api as library_api
from openedx.core.djangolib.testing.utils import skip_unless_cms
from xmodule.modulestore.tests.django_utils import (
    TEST_DATA_SPLIT_MODULESTORE,
    ModuleStoreTestCase,
)

from .search_engine import BACKENDS, start_in_memory_search

try:
    # This import errors in the lms because content.search is not an installed app there.
    from .. import api, handlers
    from ..models import SearchAccess
except RuntimeError:
    SearchAccess = {}

# Every indexed document is complete, so items without tags, collections or parent units carry empty values.
EMPTY_TAGS = {"taxonomy": [], "level0": [], "level1": [], "level2": [], "level3": []}
NO_MEMBERSHIP = {"display_name": [], "key": []}


@skip_unless_cms
class TestUpdateIndexHandlers(ModuleStoreTestCase, LiveServerTestCase):
    """
    Test that the search index is updated when XBlocks and Library Blocks are modified
    """

    MODULESTORE = TEST_DATA_SPLIT_MODULESTORE

    def setUp(self):
        super().setUp()
        # Create user
        self.user = UserFactory.create()
        self.user_id = self.user.id

        self.orgA = OrganizationFactory.create(short_name="orgA")
        self.engine = start_in_memory_search(self)

    def stored(self, index_name: str, doc: dict) -> dict | None:
        return self.engine.document(index_name, doc["id"])

    def test_create_delete_xblock(self):
        # Create course
        course = self.store.create_course(
            self.orgA.short_name,
            "test_course",
            "test_run",
            self.user_id,
            fields={"display_name": "Test Course"},
        )
        course_access, _ = SearchAccess.objects.get_or_create(context_key=course.id)

        # Create XBlocks
        created_date = datetime(2023, 4, 5, 6, 7, 8, tzinfo=timezone.utc)  # noqa: UP017
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(created_date), self.captureOnCommitCallbacks(execute=True):
            sequential = self.store.create_child(self.user_id, course.location, "sequential", "test_sequential")
        doc_sequential = {
            "id": "block-v1orgatest_coursetest_runtypesequentialblocktest_sequential-0cdb9395",
            "type": "course_block",
            "usage_key": "block-v1:orgA+test_course+test_run+type@sequential+block@test_sequential",
            "block_id": "test_sequential",
            "display_name": "sequential",
            "block_type": "sequential",
            "context_key": "course-v1:orgA+test_course+test_run",
            "org": "orgA",
            "breadcrumbs": [
                {
                    "display_name": "Test Course",
                },
            ],
            "content": {},
            "access_id": course_access.id,
            "modified": created_date.timestamp(),
            "tags": EMPTY_TAGS,
        }

        assert self.stored(api.STUDIO_COURSE_INDEX_NAME, doc_sequential) == api.prepare_document(doc_sequential)

        with freeze_time(created_date), self.captureOnCommitCallbacks(execute=True):
            vertical = self.store.create_child(self.user_id, sequential.location, "vertical", "test_vertical")
        doc_vertical = {
            "id": "block-v1orgatest_coursetest_runtypeverticalblocktest_vertical-011f143b",
            "type": "course_block",
            "usage_key": "block-v1:orgA+test_course+test_run+type@vertical+block@test_vertical",
            "block_id": "test_vertical",
            "display_name": "vertical",
            "block_type": "vertical",
            "context_key": "course-v1:orgA+test_course+test_run",
            "org": "orgA",
            "breadcrumbs": [
                {
                    "display_name": "Test Course",
                },
                {
                    "display_name": "sequential",
                    "usage_key": "block-v1:orgA+test_course+test_run+type@sequential+block@test_sequential",
                },
            ],
            "content": {},
            "access_id": course_access.id,
            "modified": created_date.timestamp(),
            "tags": EMPTY_TAGS,
        }

        assert self.stored(api.STUDIO_COURSE_INDEX_NAME, doc_vertical) == api.prepare_document(doc_vertical)

        # Update the XBlock
        sequential = self.store.get_item(sequential.location, self.user_id)  # Refresh the XBlock
        sequential.display_name = "Updated Sequential"
        modified_date = datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)  # noqa: UP017
        with freeze_time(modified_date), self.captureOnCommitCallbacks(execute=True):
            self.store.update_item(sequential, self.user_id)

        # The display name and the child's breadcrumbs should be updated
        doc_sequential["display_name"] = "Updated Sequential"
        doc_vertical["breadcrumbs"][1]["display_name"] = "Updated Sequential"
        doc_sequential["modified"] = modified_date.timestamp()

        assert self.stored(api.STUDIO_COURSE_INDEX_NAME, doc_sequential) == api.prepare_document(doc_sequential)
        assert self.stored(api.STUDIO_COURSE_INDEX_NAME, doc_vertical) == api.prepare_document(doc_vertical)

        # Delete the XBlock
        with self.captureOnCommitCallbacks(execute=True):
            self.store.delete_item(vertical.location, self.user_id)

        assert self.stored(api.STUDIO_COURSE_INDEX_NAME, doc_vertical) is None
        assert self.stored(api.STUDIO_COURSE_INDEX_NAME, doc_sequential) is not None
        assert set(self.engine.indexes) == {api.STUDIO_COURSE_INDEX_NAME}

    def test_library_creation_creates_search_access(self):
        """
        Test that creating a library automatically creates a SearchAccess record.
        This is required for course creators to search library content immediately after creation.
        """
        # Create a library
        library = library_api.create_library(
            org=self.orgA,
            slug="test_lib",
            title="Test Library",
            description="Test library for SearchAccess creation",
        )

        assert SearchAccess.objects.filter(context_key=library.key).exists()
        search_access = SearchAccess.objects.get(context_key=library.key)
        assert search_access.context_key == library.key

    def test_create_delete_library_block(self):
        # Create library
        library = library_api.create_library(
            org=self.orgA,
            slug="lib_a",
            title="Library Org A",
            description="This is a library from Org A",
        )
        lib_access = SearchAccess.objects.get(context_key=library.key)

        # Populate it with a problem, freezing the date so we can verify created date serializes correctly.
        created_date = datetime(2023, 4, 5, 6, 7, 8, tzinfo=timezone.utc)  # noqa: UP017

        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(created_date), self.captureOnCommitCallbacks(execute=True):
            problem = library_api.create_library_block(library.key, "problem", "Problem1")

        doc_problem = {
            "id": "lborgalib_aproblemproblem1-ca3186e9",
            "type": "library_block",
            "usage_key": "lb:orgA:lib_a:problem:Problem1",
            "block_id": "Problem1",
            "display_name": "Blank Problem",
            "block_type": "problem",
            "context_key": "lib:orgA:lib_a",
            "org": "orgA",
            "breadcrumbs": [{"display_name": "Library Org A"}],
            "content": {"problem_types": [], "capa_content": ""},
            "access_id": lib_access.id,
            "last_published": None,
            "created": created_date.timestamp(),
            "modified": created_date.timestamp(),
            "publish_status": "never",
            "tags": EMPTY_TAGS,
            "collections": NO_MEMBERSHIP,
            "units": NO_MEMBERSHIP,
        }

        assert self.stored(api.STUDIO_LIBRARY_INDEX_NAME, doc_problem) == api.prepare_document(doc_problem)

        # Rename the content library
        library_api.update_library(library.key, title="Updated Library Org A")

        # The breadcrumbs should be updated (but nothing else)
        doc_problem["breadcrumbs"][0]["display_name"] = "Updated Library Org A"
        assert self.stored(api.STUDIO_LIBRARY_INDEX_NAME, doc_problem) == api.prepare_document(doc_problem)

        # Edit the problem block, freezing the date so we can verify modified date serializes correctly
        modified_date = datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)  # noqa: UP017
        with freeze_time(modified_date), self.captureOnCommitCallbacks(execute=True):
            library_api.set_library_block_olx(problem.usage_key, "<problem />")
        doc_problem["modified"] = modified_date.timestamp()
        assert self.stored(api.STUDIO_LIBRARY_INDEX_NAME, doc_problem) == api.prepare_document(doc_problem)

        # Publish the content library, freezing the date so we can verify last_published date serializes correctly
        published_date = datetime(2024, 6, 7, 8, 9, 10, tzinfo=timezone.utc)  # noqa: UP017
        with freeze_time(published_date), self.captureOnCommitCallbacks(execute=True):
            library_api.publish_changes(library.key)
        doc_problem["last_published"] = published_date.timestamp()
        doc_problem["published"] = {"display_name": "Blank Problem"}
        doc_problem["publish_status"] = "published"
        assert self.stored(api.STUDIO_LIBRARY_INDEX_NAME, doc_problem) == api.prepare_document(doc_problem)

        # Delete the Library Block
        with self.captureOnCommitCallbacks(execute=True):
            library_api.delete_library_block(problem.usage_key)

        assert self.stored(api.STUDIO_LIBRARY_INDEX_NAME, doc_problem) is None

        # Restore the Library Block
        with self.captureOnCommitCallbacks(execute=True):
            library_api.restore_library_block(problem.usage_key)
        assert self.stored(api.STUDIO_LIBRARY_INDEX_NAME, doc_problem) == api.prepare_document(doc_problem)
        assert set(self.engine.indexes) == {api.STUDIO_LIBRARY_INDEX_NAME}


@override_settings(OPENEDX_SEARCH_BACKENDS=BACKENDS, OPENEDX_SEARCH_DEFAULT_BACKEND="default")
@skip_unless_cms
class TestInlineWritesBoundTheWait(TestCase):
    """
    The handlers that index library changes inline pass SYNC_INDEX_WAIT_TIMEOUT, so a backed-up search
    engine write queue cannot hold the Studio request open.
    """

    library_key = LibraryLocatorV2.from_string("lib:orgA:lib1")
    usage_key = LibraryUsageLocatorV2.from_string("lb:orgA:lib1:problem:p1")
    collection_key = LibraryCollectionLocator.from_string("lib-collection:orgA:lib1:c1")
    container_key = LibraryContainerLocator.from_string("lct:orgA:lib1:unit:u1")

    def assert_bounded(self, task):
        task.apply.assert_called_once()
        assert task.apply.call_args.kwargs["kwargs"] == {"wait_timeout": api.SYNC_INDEX_WAIT_TIMEOUT}

    @patch("openedx.core.djangoapps.content.search.handlers.delete_library_block_index_doc")
    def test_library_block_deleted(self, task):
        handlers.library_block_deleted(
            library_block=LibraryBlockData(library_key=self.library_key, usage_key=self.usage_key)
        )
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.update_content_library_index_docs")
    def test_content_library_created(self, task):
        handlers.content_library_created_handler(content_library=ContentLibraryData(library_key=self.library_key))
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.update_content_library_index_docs")
    def test_content_library_updated(self, task):
        handlers.content_library_updated_handler(content_library=ContentLibraryData(library_key=self.library_key))
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.update_library_collection_index_doc")
    def test_library_collection_updated(self, task):
        handlers.library_collection_updated_handler(
            library_collection=LibraryCollectionData(collection_key=self.collection_key)
        )
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.update_library_collection_index_doc")
    def test_background_collection_update_is_not_bounded(self, task):
        handlers.library_collection_updated_handler(
            library_collection=LibraryCollectionData(collection_key=self.collection_key, background=True)
        )
        task.delay.assert_called_once_with(str(self.collection_key))
        task.apply.assert_not_called()

    @patch("openedx.core.djangoapps.content.search.handlers.update_library_container_index_doc")
    def test_library_container_updated(self, task):
        handlers.library_container_updated_handler(
            library_container=LibraryContainerData(container_key=self.container_key)
        )
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.lib_api.get_container", new=MagicMock())
    @patch("openedx.core.djangoapps.content.search.handlers.update_library_container_index_doc")
    def test_library_container_published(self, task):
        handlers.library_container_published_handler(
            library_container=LibraryContainerData(container_key=self.container_key)
        )
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.delete_library_container_index_doc")
    def test_library_container_deleted(self, task):
        handlers.library_container_deleted(library_container=LibraryContainerData(container_key=self.container_key))
        self.assert_bounded(task)

    @patch("openedx.core.djangoapps.content.search.handlers.upsert_content_object_index_doc")
    def test_content_object_associations_changed(self, upsert):
        handlers.content_object_associations_changed_handler(
            content_object=ContentObjectChangedData(object_id=str(self.usage_key))
        )
        upsert.assert_called_once_with(self.usage_key, wait_timeout=api.SYNC_INDEX_WAIT_TIMEOUT)

    @patch("openedx.core.djangoapps.content.search.handlers.upsert_content_object_index_doc")
    def test_unrelated_association_change_is_ignored(self, upsert):
        handlers.content_object_associations_changed_handler(
            content_object=ContentObjectChangedData(object_id=str(self.usage_key), changes=["something_else"])
        )
        upsert.assert_not_called()
