"""
Tests for the Studio content search API.
"""
from __future__ import annotations

import copy
import importlib
import time
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import ddt
import pytest
from django.apps import apps
from django.test import TestCase, override_settings
from freezegun import freeze_time
from opaque_keys.edx.keys import CourseKey, UsageKey
from opaque_keys.edx.locator import LibraryCollectionLocator, LibraryContainerLocator, LibraryLocatorV2
from openedx_content import api as content_api
from openedx_content import models_api as content_models
from openedx_search import api as search_api
from openedx_search.adapters import FilterGroup, FilterTerm, WriteFailed, WriteReceipt
from openedx_search.config import BackendNotConfigured
from organizations.tests.factories import OrganizationFactory

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.content.course_overviews.api import CourseOverview
from openedx.core.djangoapps.content_libraries import api as library_api
from openedx.core.djangoapps.content_tagging import api as tagging_api
from openedx.core.djangolib.testing.utils import skip_unless_cms
from xmodule.modulestore.tests.django_utils import TEST_DATA_SPLIT_MODULESTORE, ModuleStoreTestCase

from .search_engine import InMemoryAdapter, start_in_memory_search

try:
    # This import errors in the lms because content.search is not an installed app there.
    from .. import api
    from ..models import IncrementalIndexCompleted, SearchAccess
except RuntimeError:
    SearchAccess = {}

STUDIO_SEARCH_ENDPOINT_URL = "/api/content_search/v2/studio/"
EMPTY_TAGS = {
    "taxonomy": [],
    "level0": [],
    "level1": [],
    "level2": [],
    "level3": [],
}
NO_MEMBERSHIP = {"display_name": [], "key": []}


def _with(doc: dict, **fields) -> dict:
    """A deep copy of ``doc`` with ``fields`` set."""
    return {**copy.deepcopy(doc), **copy.deepcopy(fields)}


@ddt.ddt
@skip_unless_cms
class TestSearchApi(ModuleStoreTestCase):
    """
    Tests for the Studio content search and index API.

    Search is enabled at the end of setUp, so the content created there is not indexed by the signal handlers.
    """

    MODULESTORE = TEST_DATA_SPLIT_MODULESTORE

    def setUp(self) -> None:
        # pylint: disable=too-many-statements
        super().setUp()
        self.user = UserFactory.create()
        self.user_id = self.user.id

        self.modulestore_patcher = patch(
            "openedx.core.djangoapps.content.search.api.modulestore", return_value=self.store
        )
        self.addCleanup(self.modulestore_patcher.stop)
        self.modulestore_patcher.start()

        modified_date = datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC)
        # Create course
        with freeze_time(modified_date):
            self.course = self.store.create_course(
                "org1",
                "test_course",
                "test_run",
                self.user_id,
                fields={"display_name": "Test Course"},
            )
            course_access, _ = SearchAccess.objects.get_or_create(context_key=self.course.id)
            self.course_block_key = "block-v1:org1+test_course+test_run+type@course+block@course"

            # Create XBlocks
            self.sequential = self.store.create_child(
                self.user_id,
                self.course.location,
                "sequential",
                "test_sequential"
            )
            self.store.create_child(self.user_id, self.sequential.location, "vertical", "test_vertical")
        self.doc_sequential = {
            "id": "block-v1org1test_coursetest_runtypesequentialblocktest_sequential-f702c144",
            "type": "course_block",
            "usage_key": "block-v1:org1+test_course+test_run+type@sequential+block@test_sequential",
            "block_id": "test_sequential",
            "display_name": "sequential",
            "block_type": "sequential",
            "context_key": "course-v1:org1+test_course+test_run",
            "org": "org1",
            "breadcrumbs": [
                {
                    "display_name": "Test Course",
                },
            ],
            "content": {},
            "access_id": course_access.id,
            "modified": modified_date.timestamp(),
        }
        self.doc_vertical = {
            "id": "block-v1org1test_coursetest_runtypeverticalblocktest_vertical-e76a10a4",
            "type": "course_block",
            "usage_key": "block-v1:org1+test_course+test_run+type@vertical+block@test_vertical",
            "block_id": "test_vertical",
            "display_name": "vertical",
            "block_type": "vertical",
            "context_key": "course-v1:org1+test_course+test_run",
            "org": "org1",
            "breadcrumbs": [
                {
                    "display_name": "Test Course",
                },
                {
                    "display_name": "sequential",
                    "usage_key": "block-v1:org1+test_course+test_run+type@sequential+block@test_sequential",
                },
            ],
            "content": {},
            "access_id": course_access.id,
            "modified": modified_date.timestamp(),
        }
        # Make sure the CourseOverview for the course is created:
        CourseOverview.get_from_id(self.course.id)

        # Create a content library:
        self.library = library_api.create_library(
            org=OrganizationFactory.create(short_name="org1"),
            slug="lib",
            title="Library",
        )
        lib_access, _ = SearchAccess.objects.get_or_create(context_key=self.library.key)

        # Populate it with 2 problems, freezing the date so we can verify created date serializes correctly.
        self.created_date = datetime(2023, 4, 5, 6, 7, 8, tzinfo=UTC)
        with freeze_time(self.created_date):
            self.problem1 = library_api.create_library_block(self.library.key, "problem", "p1")
            self.problem2 = library_api.create_library_block(self.library.key, "problem", "p2")
        # Update problem1, freezing the date so we can verify modified date serializes correctly.
        with freeze_time(modified_date):
            library_api.set_library_block_olx(self.problem1.usage_key, "<problem />")

        self.doc_problem1 = {
            "id": "lborg1libproblemp1-a698218e",
            "usage_key": "lb:org1:lib:problem:p1",
            "block_id": "p1",
            "display_name": "Blank Problem",
            "block_type": "problem",
            "context_key": "lib:org1:lib",
            "org": "org1",
            "breadcrumbs": [{"display_name": "Library"}],
            "content": {"problem_types": [], "capa_content": ""},
            "type": "library_block",
            "access_id": lib_access.id,
            "last_published": None,
            "created": self.created_date.timestamp(),
            "modified": modified_date.timestamp(),
            "publish_status": "never",
        }
        self.doc_problem2 = {
            "id": "lborg1libproblemp2-b2f65e29",
            "usage_key": "lb:org1:lib:problem:p2",
            "block_id": "p2",
            "display_name": "Blank Problem",
            "block_type": "problem",
            "context_key": "lib:org1:lib",
            "org": "org1",
            "breadcrumbs": [{"display_name": "Library"}],
            "content": {"problem_types": [], "capa_content": ""},
            "type": "library_block",
            "access_id": lib_access.id,
            "last_published": None,
            "created": self.created_date.timestamp(),
            "modified": self.created_date.timestamp(),
            "publish_status": "never",
        }

        # Create a couple of taxonomies with tags
        self.taxonomyA = tagging_api.create_taxonomy(name="A", export_id="A")
        self.taxonomyB = tagging_api.create_taxonomy(name="B", export_id="B")
        tagging_api.set_taxonomy_orgs(self.taxonomyA, all_orgs=True)
        tagging_api.set_taxonomy_orgs(self.taxonomyB, all_orgs=True)
        tagging_api.add_tag_to_taxonomy(self.taxonomyA, "one")
        tagging_api.add_tag_to_taxonomy(self.taxonomyA, "two")
        tagging_api.add_tag_to_taxonomy(self.taxonomyB, "three")
        tagging_api.add_tag_to_taxonomy(self.taxonomyB, "four")

        # Create a collection:
        self.learning_package = content_api.get_learning_package_by_ref(str(self.library.key))
        with freeze_time(self.created_date):
            self.collection = content_api.create_collection(
                learning_package_id=self.learning_package.id,
                collection_code="MYCOL",
                title="my_collection",
                created_by=None,
                description="my collection description"
            )
            self.collection_key = LibraryCollectionLocator.from_string(
                "lib-collection:org1:lib:MYCOL",
            )
        self.collection_dict = {
            "id": "lib-collectionorg1libmycol-5b647617",
            "block_id": self.collection.collection_code,
            "usage_key": str(self.collection_key),
            "type": "collection",
            "display_name": "my_collection",
            "description": "my collection description",
            "num_children": 0,
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": self.created_date.timestamp(),
            "modified": self.created_date.timestamp(),
            "access_id": lib_access.id,
            "published": {
                "num_children": 0
            },
            "breadcrumbs": [{"display_name": "Library"}],
        }

        # Create a container:
        with freeze_time(self.created_date):
            self.unit = library_api.create_container(
                library_key=self.library.key,
                container_cls=content_models.Unit,
                slug="unit-1",
                title="Unit 1",
                user_id=None,
            )
            self.unit_key = "lct:org1:lib:unit:unit-1"
            self.subsection = library_api.create_container(
                self.library.key,
                container_cls=content_models.Subsection,
                slug="subsection-1",
                title="Subsection 1",
                user_id=None,
            )
            library_api.update_container_children(
                self.subsection.container_key,
                [self.unit.container_key],
                None,
            )
            self.subsection_key = "lct:org1:lib:subsection:subsection-1"
            self.section = library_api.create_container(
                self.library.key,
                container_cls=content_models.Section,
                slug="section-1",
                title="Section 1",
                user_id=None,
            )
            self.section_key = "lct:org1:lib:section:section-1"
            library_api.update_container_children(
                self.section.container_key,
                [self.subsection.container_key],
                None,
            )

        self.unit_dict = {
            "id": "lctorg1libunitunit-1-e4527f7c",
            "block_id": "unit-1",
            "block_type": "unit",
            "usage_key": self.unit_key,
            "type": "library_container",
            "display_name": "Unit 1",
            # description is not set for containers
            "num_children": 0,
            "content": {
                "child_usage_keys": [],
                "child_display_names": [],
            },
            "publish_status": "never",
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": self.created_date.timestamp(),
            "modified": self.created_date.timestamp(),
            "last_published": None,
            "access_id": lib_access.id,
            "breadcrumbs": [{"display_name": "Library"}],
            # "published" is not set since we haven't published it yet
        }
        self.subsection_dict = {
            "id": "lctorg1libsubsectionsubsection-1-cf808309",
            "block_id": "subsection-1",
            "block_type": "subsection",
            "usage_key": self.subsection_key,
            "type": "library_container",
            "display_name": "Subsection 1",
            # description is not set for containers
            "num_children": 1,
            "content": {
                "child_usage_keys": ["lct:org1:lib:unit:unit-1"],
                "child_display_names": ["Unit 1"],
            },
            "publish_status": "never",
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": self.created_date.timestamp(),
            "modified": self.created_date.timestamp(),
            "last_published": None,
            "access_id": lib_access.id,
            "breadcrumbs": [{"display_name": "Library"}],
            # "published" is not set since we haven't published it yet
        }
        self.section_dict = {
            "id": "lctorg1libsectionsection-1-dc4791a4",
            "block_id": "section-1",
            "block_type": "section",
            "usage_key": self.section_key,
            "type": "library_container",
            "display_name": "Section 1",
            # description is not set for containers
            "num_children": 1,
            "content": {
                "child_usage_keys": ["lct:org1:lib:subsection:subsection-1"],
                "child_display_names": ["Subsection 1"],
            },
            "publish_status": "never",
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": self.created_date.timestamp(),
            "modified": self.created_date.timestamp(),
            "last_published": None,
            "access_id": lib_access.id,
            "breadcrumbs": [{"display_name": "Library"}],
            # "published" is not set since we haven't published it yet
        }


        # The complete documents a rebuild writes: each item plus its tags, collections and containers.
        self.full_doc_sequential = _with(self.doc_sequential, tags=EMPTY_TAGS)
        self.full_doc_vertical = _with(self.doc_vertical, tags=EMPTY_TAGS)
        self.full_doc_problem1 = _with(
            self.doc_problem1, tags=EMPTY_TAGS, collections=NO_MEMBERSHIP, units=NO_MEMBERSHIP,
        )
        self.full_doc_problem2 = _with(
            self.doc_problem2, tags=EMPTY_TAGS, collections=NO_MEMBERSHIP, units=NO_MEMBERSHIP,
        )
        self.full_collection = _with(self.collection_dict, tags=EMPTY_TAGS)
        self.full_unit = _with(
            self.unit_dict,
            tags=EMPTY_TAGS,
            collections=NO_MEMBERSHIP,
            subsections={"display_name": ["Subsection 1"], "key": [self.subsection_key]},
        )
        self.full_subsection = _with(
            self.subsection_dict,
            tags=EMPTY_TAGS,
            collections=NO_MEMBERSHIP,
            sections={"display_name": ["Section 1"], "key": [self.section_key]},
        )
        self.full_section = _with(self.section_dict, tags=EMPTY_TAGS, collections=NO_MEMBERSHIP)

        self.engine = start_in_memory_search(self)

    def tearDown(self):
        content_models.Container.reset_cache()
        return super().tearDown()

    def library_docs(self) -> list[dict]:
        return self.engine.documents(api.STUDIO_LIBRARY_INDEX_NAME)

    def course_docs(self) -> list[dict]:
        return self.engine.documents(api.STUDIO_COURSE_INDEX_NAME)

    def assert_indexed(self, index_name: str, *docs: dict) -> None:
        """Each document is stored in the index exactly as the schema-ready form of ``doc``."""
        for doc in docs:
            assert self.engine.document(index_name, doc["id"]) == api.prepare_document(doc)

    def assert_library_indexed(self, *docs: dict) -> None:
        self.assert_indexed(api.STUDIO_LIBRARY_INDEX_NAME, *docs)

    def assert_course_indexed(self, *docs: dict) -> None:
        self.assert_indexed(api.STUDIO_COURSE_INDEX_NAME, *docs)

    def upserted_indexes(self) -> set[str]:
        return {entry[1] for entry in self.engine.calls_named("upsert")}

    def test_reindex_disabled(self) -> None:
        with override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND=None):
            assert not api.is_studio_search_enabled()
            with pytest.raises(BackendNotConfigured):
                api.rebuild_index()

    def test_reindex(self) -> None:
        api.rebuild_index()

        assert self.library_docs() == [
            api.prepare_document(doc) for doc in sorted(
                [
                    self.full_doc_problem1, self.full_doc_problem2, self.full_collection,
                    self.full_unit, self.full_subsection, self.full_section,
                ],
                key=lambda doc: doc["id"],
            )
        ]
        assert self.course_docs() == [
            api.prepare_document(self.full_doc_sequential), api.prepare_document(self.full_doc_vertical),
        ]
        # Each index is rebuilt in a target and swapped in by openedx-search
        assert self.engine.calls_named("commit_rebuild") == [
            ("commit_rebuild", api.STUDIO_LIBRARY_INDEX_NAME),
            ("commit_rebuild", api.STUDIO_COURSE_INDEX_NAME),
        ]
        # Library documents left over from the single shared index are removed from the course index
        assert self.engine.calls_named("delete") == [(
            "delete",
            api.STUDIO_COURSE_INDEX_NAME,
            None,
            (FilterGroup((FilterTerm("type", ("library_block", "library_container", "collection")),)),),
        )]

    def test_reindex_removes_library_docs_from_course_index(self) -> None:
        leftover = api.prepare_document(self.full_doc_problem1)
        self.engine.indexes[api.STUDIO_COURSE_INDEX_NAME] = {leftover["id"]: leftover}

        api.rebuild_index(include_courses=False)

        assert self.course_docs() == []

    def test_reindex_libraries_only(self) -> None:
        """
        include_courses=False rebuilds the library index and cleans up the course index without reindexing courses.
        """
        api.rebuild_index(include_courses=False)

        assert len(self.library_docs()) == 6
        assert self.engine.calls_named("commit_rebuild") == [("commit_rebuild", api.STUDIO_LIBRARY_INDEX_NAME)]
        assert self.course_docs() == []
        assert len(self.engine.calls_named("delete")) == 1

    def test_reindex_library_write_error_aborts_before_swap(self) -> None:
        """
        A failed library write must not swap in the partial library index or clean up the course index.
        """
        with patch.object(InMemoryAdapter, "upsert", side_effect=WriteFailed("write failed")):
            with pytest.raises(WriteFailed):
                api.rebuild_index(include_courses=False)

        assert self.engine.calls_named("commit_rebuild") == []
        assert self.engine.calls_named("abort_rebuild") == [("abort_rebuild", api.STUDIO_LIBRARY_INDEX_NAME)]
        assert self.engine.calls_named("delete") == []

    def test_migration_clears_library_incremental_checkpoints(self) -> None:
        """
        Library checkpoints from before the index split are dropped so incremental rebuilds reindex those libraries.
        """
        migration = importlib.import_module(
            "openedx.core.djangoapps.content.search.migrations.0003_clear_library_incremental_index_checkpoints"
        )
        IncrementalIndexCompleted.objects.create(context_key=self.library.key)
        IncrementalIndexCompleted.objects.create(context_key=self.course.id)

        migration.clear_library_checkpoints(apps, None)

        assert list(IncrementalIndexCompleted.objects.values_list("context_key", flat=True)) == [self.course.id]

    def test_reindex_incremental(self) -> None:
        api.rebuild_index(incremental=True)

        # Incremental rebuilds write straight into the live indexes
        assert self.engine.calls_named("begin_rebuild") == []
        assert len(self.library_docs()) == 6
        assert len(self.course_docs()) == 2

        def upserts(index_name):
            return [entry for entry in self.engine.calls_named("upsert") if entry[1] == index_name]

        # Blocks, collections and containers are written in separate batches
        assert len(upserts(api.STUDIO_LIBRARY_INDEX_NAME)) == 3
        assert len(upserts(api.STUDIO_COURSE_INDEX_NAME)) == 1

        # Now we simulate interruption by passing this function to the status_cb argument
        def simulated_interruption(message):
            # this exception prevents courses from being indexed
            if "Indexing courses" in message:
                raise Exception("Simulated interruption")

        with pytest.raises(Exception, match="Simulated interruption"):
            api.rebuild_index(simulated_interruption, incremental=True)

        # The library was indexed again (blocks, collections and containers); no courses were
        assert len(upserts(api.STUDIO_LIBRARY_INDEX_NAME)) == 6
        assert len(upserts(api.STUDIO_COURSE_INDEX_NAME)) == 1
        assert IncrementalIndexCompleted.objects.all().count() == 1
        api.rebuild_index(incremental=True)
        assert IncrementalIndexCompleted.objects.all().count() == 0
        # one missing course indexed, the already-indexed library skipped
        assert len(upserts(api.STUDIO_COURSE_INDEX_NAME)) == 2
        assert len(upserts(api.STUDIO_LIBRARY_INDEX_NAME)) == 6

    def test_reconcile_indexes(self) -> None:
        status_cb, warn_cb = Mock(), Mock()

        api.reconcile_indexes(status_cb, warn_cb)

        assert set(self.engine.indexes) == {api.STUDIO_COURSE_INDEX_NAME, api.STUDIO_LIBRARY_INDEX_NAME}
        assert warn_cb.call_count == 2
        warn_cb.assert_any_call(
            f"Studio search index '{api.STUDIO_LIBRARY_INDEX_NAME}' was created or had its settings updated. "
            "If it is new or empty, run './manage.py cms reindex_studio --libraries-only' to populate it."
        )

        # Nothing left to change: the deprecated init_index() wrapper reports both indexes as configured
        status_cb.reset_mock()
        warn_cb.reset_mock()
        api.init_index(status_cb, warn_cb)
        warn_cb.assert_not_called()
        assert status_cb.call_count == 2

    @patch(
        "openedx.core.djangoapps.content.search.api.searchable_doc_for_collection",
        Mock(side_effect=Exception("Failed to generate document")),
    )
    def test_reindex_collection_error(self) -> None:
        mock_logger = Mock()
        api.rebuild_index(mock_logger)
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.collection_dict["id"]) is None
        mock_logger.assert_any_call(
            f"Error indexing collection {self.collection}: Failed to generate document"
        )

    @patch(
        "openedx.core.djangoapps.content.search.api.searchable_doc_for_container",
        Mock(side_effect=Exception("Failed to generate document")),
    )
    def test_reindex_container_error(self) -> None:
        mock_logger = Mock()
        api.rebuild_index(mock_logger)
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.unit_dict["id"]) is None
        mock_logger.assert_any_call(
            "Error indexing container unit-1: Failed to generate document"
        )

    def test_reindex_library_block_error(self) -> None:
        orig_from_component = library_api.LibraryXBlockMetadata.from_component

        def mocked_from_component(lib_key, component):
            # Simulate an error when processing problem 1
            if component.entity_ref == 'xblock.v1:problem:p1':
                raise Exception('Error')

            return orig_from_component(lib_key, component)

        with patch.object(
            library_api.LibraryXBlockMetadata,
            "from_component",
            new=mocked_from_component,
        ):
            api.rebuild_index()

        # Problem 1 should not be indexed
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.doc_problem1["id"]) is None
        self.assert_library_indexed(self.full_doc_problem2)
        self.assert_course_indexed(self.full_doc_sequential, self.full_doc_vertical)

    def test_reindex_skips_documents_the_schema_rejects(self) -> None:
        """
        A document the schema rejects is reported and skipped instead of failing the whole rebuild.
        """
        orig_doc = api.searchable_doc_for_library_block

        def doc_with_unknown_field(metadata):
            doc = orig_doc(metadata)
            if metadata.usage_key == self.problem1.usage_key:
                doc["unknown_field"] = "x"
            return doc

        mock_logger = Mock()
        with patch.object(api, "searchable_doc_for_library_block", doc_with_unknown_field):
            api.rebuild_index(mock_logger, include_courses=False)

        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.doc_problem1["id"]) is None
        self.assert_library_indexed(self.full_doc_problem2)
        assert any(
            "Skipping a document the search schema rejects" in call.args[0] and self.doc_problem1["id"] in call.args[0]
            for call in mock_logger.call_args_list
        )

    def test_prepare_document(self) -> None:
        """
        Null values are dropped, and the free-form content values the schema can't hold become strings or go away.
        """
        doc = {
            "id": "x",
            "last_published": None,
            "breadcrumbs": [{"display_name": "Course"}],
            "content": {
                "problem_types": ["multiplechoiceresponse"],
                "capa_content": "text",
                "transcripts": ["one", "two"],
                "weight": 1.5,
                "graded": True,
                "nested": {"a": "b"},
                "missing": None,
            },
            "published": {"content": {"child_usage_keys": ["k"], "count": 2}},
        }
        assert api.prepare_document(doc) == {
            "id": "x",
            "breadcrumbs": [{"display_name": "Course"}],
            "content": {
                "problem_types": ["multiplechoiceresponse"],
                "capa_content": "text",
                "transcripts": "one two",
                "weight": "1.5",
            },
            "published": {"content": {"child_usage_keys": ["k"], "count": "2"}},
        }

    @ddt.data(
        True,
        False
    )
    def test_index_xblock_metadata(self, recursive) -> None:
        """
        Test indexing an XBlock.
        """
        api.upsert_xblock_index_doc(self.sequential.usage_key, recursive=recursive)

        if recursive:
            expected_docs = [self.full_doc_sequential, self.full_doc_vertical]
        else:
            expected_docs = [self.full_doc_sequential]

        assert self.course_docs() == [api.prepare_document(doc) for doc in expected_docs]
        assert self.upserted_indexes() == {api.STUDIO_COURSE_INDEX_NAME}

    def test_no_index_excluded_xblocks(self) -> None:
        api.upsert_xblock_index_doc(UsageKey.from_string(self.course_block_key))

        assert self.engine.calls_named("upsert") == []

    def test_index_xblock_tags(self) -> None:
        """
        Test indexing an XBlock with tags.
        """
        # Tag XBlock (these internally call `upsert_content_object_index_doc`)
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyA, ["one", "two"])
        self.assert_course_indexed(_with(self.full_doc_sequential, tags={
            'taxonomy': ['A'],
            'level0': ['A > one', 'A > two'],
            'level1': [],
            'level2': [],
            'level3': [],
        }))

        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyB, ["three", "four"])
        self.assert_course_indexed(_with(self.full_doc_sequential, tags={
            'taxonomy': ['A', 'B'],
            'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
            'level1': [],
            'level2': [],
            'level3': [],
        }))
        assert len(self.engine.calls_named("upsert")) == 2
        assert self.upserted_indexes() == {api.STUDIO_COURSE_INDEX_NAME}

    def test_remove_xblock_tag_clears_index_tags(self) -> None:
        """
        Test that removing tags from an XBlock clears tag facets in the index.
        """
        # Add a tag first so we can verify it is later cleared.
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyA, ["one"])
        self.assert_course_indexed(_with(self.full_doc_sequential, tags={
            "taxonomy": ["A"],
            "level0": ["A > one"],
            "level1": [],
            "level2": [],
            "level3": [],
        }))

        # Remove all tags for taxonomyA from this object.
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyA, [])

        self.assert_course_indexed(self.full_doc_sequential)

    def test_delete_index_xblock(self) -> None:
        """
        Test deleting an XBlock doc and its children docs from the index.
        """
        api.upsert_xblock_index_doc(self.sequential.usage_key)
        assert len(self.course_docs()) == 2

        api.delete_index_doc(self.sequential.usage_key, delete_children=True)

        assert self.course_docs() == []
        assert self.engine.calls_named("delete") == [
            ("delete", api.STUDIO_COURSE_INDEX_NAME, (self.doc_sequential["id"],), None),
            (
                "delete",
                api.STUDIO_COURSE_INDEX_NAME,
                None,
                (FilterGroup((FilterTerm("breadcrumbs.usage_key", (str(self.sequential.usage_key),)),)),),
            ),
        ]

    def test_index_library_block_metadata(self) -> None:
        """
        Test indexing a Library Block.
        """
        api.upsert_library_block_index_doc(self.problem1.usage_key)

        assert self.library_docs() == [api.prepare_document(self.full_doc_problem1)]
        assert self.upserted_indexes() == {api.STUDIO_LIBRARY_INDEX_NAME}

    def test_index_library_block_tags(self) -> None:
        """
        Test indexing an Library Block with tags.
        """
        tagging_api.tag_object(str(self.problem1.usage_key), self.taxonomyA, ["one", "two"])
        self.assert_library_indexed(_with(self.full_doc_problem1, tags={
            'taxonomy': ['A'],
            'level0': ['A > one', 'A > two'],
            'level1': [],
            'level2': [],
            'level3': [],
        }))

        tagging_api.tag_object(str(self.problem1.usage_key), self.taxonomyB, ["three", "four"])
        self.assert_library_indexed(_with(self.full_doc_problem1, tags={
            'taxonomy': ['A', 'B'],
            'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
            'level1': [],
            'level2': [],
            'level3': [],
        }))
        assert self.upserted_indexes() == {api.STUDIO_LIBRARY_INDEX_NAME}

    def test_index_library_block_and_collections(self) -> None:
        """
        Test indexing an Library Block and the Collections it's in.
        """
        # Create collections (these internally call `upsert_library_collection_index_doc`)
        created_date = datetime(2023, 5, 6, 7, 8, 9, tzinfo=UTC)
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(created_date), self.captureOnCommitCallbacks(execute=True):
            collection1 = library_api.create_library_collection(
                self.library.key,
                collection_key="COL1",
                title="Collection 1",
                created_by=None,
                description="First Collection",
            )

            collection2 = library_api.create_library_collection(
                self.library.key,
                collection_key="COL2",
                title="Collection 2",
                created_by=None,
                description="Second Collection",
            )

        lib_access, _ = SearchAccess.objects.get_or_create(context_key=self.library.key)
        doc_collection1 = {
            "id": "lib-collectionorg1libcol1-283a79c9",
            "block_id": collection1.collection_code,
            "usage_key": f"lib-collection:org1:lib:{collection1.collection_code}",
            "type": "collection",
            "display_name": "Collection 1",
            "description": "First Collection",
            "num_children": 0,
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": created_date.timestamp(),
            "modified": created_date.timestamp(),
            "access_id": lib_access.id,
            "published": {
                "num_children": 0
            },
            "breadcrumbs": [{"display_name": "Library"}],
            "tags": EMPTY_TAGS,
        }
        doc_collection2 = _with(
            doc_collection1,
            id="lib-collectionorg1libcol2-46823d4d",
            block_id=collection2.collection_code,
            usage_key=f"lib-collection:org1:lib:{collection2.collection_code}",
            display_name="Collection 2",
            description="Second Collection",
        )
        self.assert_library_indexed(doc_collection1, doc_collection2)

        # Add Problem1 to both Collections (these internally call `upsert_content_object_index_doc` and
        # `upsert_library_collection_index_doc`)
        # (adding in reverse order to test sorting of collection tag)
        updated_date = datetime(2023, 6, 7, 8, 9, 10, tzinfo=UTC)
        with freeze_time(updated_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_library_collection_items(
                self.library.key,
                collection_key=collection2.collection_code,
                opaque_keys=[self.problem1.usage_key],
            )
        self.assert_library_indexed(
            _with(self.full_doc_problem1, collections={"display_name": ["Collection 2"], "key": ["COL2"]}),
        )

        with freeze_time(updated_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_library_collection_items(
                self.library.key,
                collection_key=collection1.collection_code,
                opaque_keys=[self.problem1.usage_key],
            )

        self.assert_library_indexed(
            _with(doc_collection1, num_children=1, modified=updated_date.timestamp()),
            _with(doc_collection2, num_children=1, modified=updated_date.timestamp()),
            _with(
                self.full_doc_problem1,
                collections={"display_name": ["Collection 1", "Collection 2"], "key": ["COL1", "COL2"]},
            ),
        )
        assert self.upserted_indexes() == {api.STUDIO_LIBRARY_INDEX_NAME}

    def test_delete_index_library_block(self) -> None:
        """
        Test deleting a Library Block doc from the index.
        """
        api.upsert_library_block_index_doc(self.problem1.usage_key)

        api.delete_index_doc(self.problem1.usage_key)

        assert self.library_docs() == []
        assert self.engine.calls_named("delete") == [
            ("delete", api.STUDIO_LIBRARY_INDEX_NAME, (self.doc_problem1["id"],), None),
        ]

    def test_library_components_are_indexed_in_bounded_batches(self) -> None:
        """
        A rebuild refreshes its lease between batches, so one library's components must not arrive as one batch.
        """
        components = list(library_api.get_library_components(self.library.key))
        assert len(components) > 1

        # pylint: disable=protected-access
        with patch.object(api, "LIBRARY_BATCH_SIZE", 1):
            batches = list(api._library_batches(self.library.key, lambda _message: None, full_index=False))

        assert [len(batch) for batch in batches] == [1] * len(components)
        assert sorted(doc["id"] for batch in batches for doc in batch) == sorted(
            api._library_block_doc(self.library.key, component)["id"] for component in components
        )

    def test_tag_change_on_a_deleted_library_block_writes_nothing(self) -> None:
        """
        A block deleted in draft still has a Component row, so a late tag or collection event must not rebuild it.
        """
        with self.captureOnCommitCallbacks(execute=True):
            library_api.delete_library_block(self.problem1.usage_key)
        self.engine.calls.clear()

        api.upsert_content_object_index_doc(self.problem1.usage_key)

        assert self.engine.calls_named("upsert") == []
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.doc_problem1["id"]) is None

    @ddt.data("unit", "subsection", "section")
    def test_tag_change_on_a_deleted_container_writes_nothing(self, container_type) -> None:
        """
        A late tag or collection event for a container deleted in draft must not write a stub with only its key.
        """
        container = getattr(self, container_type)
        container_dict = getattr(self, f"{container_type}_dict")
        with self.captureOnCommitCallbacks(execute=True):
            library_api.delete_container(container.container_key)
        self.engine.calls.clear()

        api.upsert_content_object_index_doc(container.container_key)

        assert self.engine.calls_named("upsert") == []
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, container_dict["id"]) is None

    def test_delete_docs_with_context_key(self) -> None:
        """
        Test deleting a all Block docs from the index using context_key.
        """
        api.rebuild_index()

        api.delete_docs_with_context_key(self.course.id)
        assert self.course_docs() == []
        assert len(self.library_docs()) == 6

        api.delete_docs_with_context_key(self.library.key)
        assert self.library_docs() == []

    def test_index_content_library_metadata(self) -> None:
        """
        Test indexing a whole content library.
        """
        api.upsert_content_library_index_docs(self.library.key)

        assert self.library_docs() == [
            api.prepare_document(self.full_doc_problem1), api.prepare_document(self.full_doc_problem2),
        ]

    def test_index_full_content_library(self) -> None:
        """
        A full index of one library also writes its collections and containers.
        """
        api.upsert_content_library_index_docs(self.library.key, full_index=True)

        assert len(self.library_docs()) == 6
        self.assert_library_indexed(self.full_collection, self.full_unit, self.full_subsection, self.full_section)

    def test_index_tags_in_collections(self) -> None:
        tagging_api.tag_object(str(self.collection_key), self.taxonomyA, ["one", "two"])
        tagging_api.tag_object(str(self.collection_key), self.taxonomyB, ["three", "four"])

        self.assert_library_indexed(_with(self.full_collection, tags={
            'taxonomy': ['A', 'B'],
            'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
            'level1': [],
            'level2': [],
            'level3': [],
        }))
        assert len(self.engine.calls_named("upsert")) == 2

    def test_delete_collection(self) -> None:
        """
        Test soft-deleting, restoring, and hard-deleting a collection.
        """
        # Add a component to the collection
        updated_date = datetime(2023, 6, 7, 8, 9, 10, tzinfo=UTC)
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(updated_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_library_collection_items(
                self.library.key,
                collection_key=self.collection.collection_code,
                opaque_keys=[
                    self.problem1.usage_key,
                    self.unit.container_key
                ],
            )

        in_collection = {"display_name": [self.collection.title], "key": [self.collection.collection_code]}
        problem_in_collection = _with(self.full_doc_problem1, collections=in_collection)
        unit_in_collection = _with(self.full_unit, collections=in_collection)

        # Should update the collection and its component
        self.assert_library_indexed(
            _with(self.full_collection, num_children=2, modified=updated_date.timestamp()),
            problem_in_collection,
            unit_in_collection,
        )

        # Soft-delete the collection
        with self.captureOnCommitCallbacks(execute=True):
            content_api.delete_collection(
                self.collection.learning_package_id,
                self.collection.collection_code,
            )

        # Should delete the collection document and update the component's "collections" field
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.collection_dict["id"]) is None
        self.assert_library_indexed(self.full_doc_problem1, self.full_unit)

        # Restore the collection
        restored_date = datetime(2023, 8, 9, 10, 11, 12, tzinfo=UTC)
        with freeze_time(restored_date), self.captureOnCommitCallbacks(execute=True):
            content_api.restore_collection(
                self.collection.learning_package_id,
                self.collection.collection_code,
            )

        # Should update the collection and its component's "collections" field
        self.assert_library_indexed(
            _with(self.full_collection, num_children=2, modified=restored_date.timestamp()),
            problem_in_collection,
            unit_in_collection,
        )

        # Hard-delete the collection
        with self.captureOnCommitCallbacks(execute=True):
            content_api.delete_collection(
                self.collection.learning_package_id,
                self.collection.collection_code,
                hard_delete=True,
            )

        # Should delete the collection document, and the cascade updates the "collections" field of its items
        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, self.collection_dict["id"]) is None
        self.assert_library_indexed(self.full_doc_problem1, self.full_unit)
        assert self.upserted_indexes() == {api.STUDIO_LIBRARY_INDEX_NAME}

    @ddt.data(
        "unit",
        "subsection",
        "section",
    )
    def test_delete_index_container(self, container_type) -> None:
        """
        Test that the search index is updated correctly when a container is deleted.

        That container's entry should be deleted, and its parent and children should also be updated.

        Then test reverting/restoring the container.
        """
        api.rebuild_index(include_courses=False)
        container = getattr(self, container_type)
        container_dict = getattr(self, f"{container_type}_dict")

        def clear_contents(data: dict):
            return _with(data, num_children=0, content={"child_usage_keys": [], "child_display_names": []})

        if container_type == "unit":
            # The parent subsection's "child_usage_keys" and "child_display_names" should be cleared:
            updated_after_delete = [clear_contents(self.full_subsection)]
        elif container_type == "subsection":
            updated_after_delete = [
                # The parent section's "child_usage_keys" and "child_display_names" should be cleared:
                clear_contents(self.full_section),
                # The subsection gets removed from the child unit's "subsections this is used in":
                _with(self.full_unit, subsections=NO_MEMBERSHIP),
            ]
        else:
            # The section gets removed from the child subsection's "sections this is used in":
            updated_after_delete = [_with(self.full_subsection, sections=NO_MEMBERSHIP)]

        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with self.captureOnCommitCallbacks(execute=True):
            library_api.delete_container(container.container_key)

        assert self.engine.document(api.STUDIO_LIBRARY_INDEX_NAME, container_dict["id"]) is None
        self.assert_library_indexed(*updated_after_delete)

        # Restore: the parent containers' index data is updated again.
        with self.captureOnCommitCallbacks(execute=True):
            library_api.restore_container(container.container_key)
        self.assert_library_indexed(self.full_unit, self.full_subsection, self.full_section)

    @ddt.data(
        "unit",
        "subsection",
        "section",
    )
    def test_index_library_container_metadata(self, container_type) -> None:
        """
        Test indexing a Library Container.
        """
        container = getattr(self, container_type)
        api.upsert_library_container_index_doc(container.container_key)

        assert self.library_docs() == [api.prepare_document(getattr(self, f"full_{container_type}"))]

    @ddt.data("unit", "subsection", "section")
    def test_index_tags_in_containers(self, container_type) -> None:
        container_key = getattr(self, f"{container_type}_key")

        tagging_api.tag_object(container_key, self.taxonomyA, ["one", "two"])
        tagging_api.tag_object(container_key, self.taxonomyB, ["three", "four"])

        self.assert_library_indexed(_with(getattr(self, f"full_{container_type}"), tags={
            'taxonomy': ['A', 'B'],
            'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
            'level1': [],
            'level2': [],
            'level3': [],
        }))
        assert len(self.engine.calls_named("upsert")) == 2

    def test_block_in_units(self) -> None:
        """Test that search index is updated correctly when we add a problem block to a unit"""
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(self.created_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_container_children(
                LibraryContainerLocator.from_string(self.unit_key),
                [self.problem1.usage_key],
                None,
            )

        self.assert_library_indexed(
            # The problem block's index document gets updated so that its "[parent] units" field lists the new unit
            _with(self.full_doc_problem1, units={"display_name": [self.unit.display_name], "key": [self.unit_key]}),
            # Update the parent unit so that the problem block is in "child_usage_keys" and "child_display_names"
            _with(self.full_unit, num_children=1, content={
                'child_usage_keys': [self.doc_problem1["usage_key"]],
                'child_display_names': [self.doc_problem1["display_name"]],
            }),
            # The ancestor containers are updated too, because they're included as dependencies in the event.
            self.full_subsection,
            self.full_section,
        )
        assert self.upserted_indexes() == {api.STUDIO_LIBRARY_INDEX_NAME}

    def test_units_in_subsection(self) -> None:
        """Test adding a unit to a subsection"""

        # First, remove all children from the subsection:
        with self.captureOnCommitCallbacks(execute=False):  # suppress events
            library_api.update_container_children(self.subsection.container_key, [], None)

        # We suppresssed events just now so we don't expect the index to have been updated
        assert self.engine.calls_named("upsert") == []

        # Now add the unit to the subsection - this is what we want to test.
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(self.created_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_container_children(
                LibraryContainerLocator.from_string(self.subsection_key),
                [LibraryContainerLocator.from_string(self.unit_key)],
                None,
            )

        self.assert_library_indexed(
            # The unit isn't directly modified but its "parent subsections: ..." field must be updated:
            self.full_unit,
            # Update the parent subsection so that the new unit is in "child_usage_keys" and "child_display_names"
            self.full_subsection,
            # The ancestor section is updated too because it's included in the event. We don't really need this.
            self.full_section,
        )

    def test_section_in_subsections(self) -> None:
        """Test that search index is updated correctly when we add a subsection to a section"""

        # Setup: first, remove all children from the section:
        with self.captureOnCommitCallbacks(execute=False):  # suppress events
            library_api.update_container_children(self.section.container_key, [], None)
        # We suppresssed events just now so we don't expect the index to have been updated
        assert self.engine.calls_named("upsert") == []

        # Now add the subsection to the section - this is what we want to test.
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(self.created_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_container_children(
                self.section.container_key,
                [self.subsection.container_key],
                None,
            )

        self.assert_library_indexed(
            # The subsection isn't directly modified but its "parent sections: ..." field must be updated:
            self.full_subsection,
            # Update the parent section so that the new subsection is in "child_usage_keys" & "child_display_names"
            self.full_section,
        )

    def test_count_course_blocks(self) -> None:
        api.index_course(self.course.id)

        count = api.count_course_blocks(
            str(self.course.id), ancestor_usage_keys=[str(self.sequential.usage_key)],
        )

        # The vertical sits under the sequential
        assert count == 1
        assert api.count_course_blocks(str(self.course.id), ancestor_usage_keys=[]) == 0

    def test_get_all_blocks_from_context(self) -> None:
        api.index_course(self.course.id)

        # Pages of SEARCH_PAGE_SIZE, so a page size of 1 takes one query per block plus none past the end
        with patch.object(api, "SEARCH_PAGE_SIZE", 1):
            result = list(api.get_all_blocks_from_context(context_key=str(self.course.id)))

        assert [block["usage_key"] for block in result] == [
            self.doc_sequential["usage_key"], self.doc_vertical["usage_key"],
        ] or [block["usage_key"] for block in result] == [
            self.doc_vertical["usage_key"], self.doc_sequential["usage_key"],
        ]
        searches = self.engine.calls_named("search")
        assert len(searches) == 2
        assert {entry[1] for entry in searches} == {api.STUDIO_COURSE_INDEX_NAME}

    @ddt.data(
        (CourseKey, "course-v1:org1+test_course+test_run", "course"),
        (UsageKey, "block-v1:org1+test_course+test_run+type@sequential+block@test_sequential", "course"),
        (CourseKey, "library-v1:org1+legacy_lib", "course"),
        (LibraryLocatorV2, "lib:org1:lib", "library"),
        (UsageKey, "lb:org1:lib:problem:p1", "library"),
        (LibraryCollectionLocator, "lib-collection:org1:lib:MYCOL", "library"),
        (LibraryContainerLocator, "lct:org1:lib:unit:unit-1", "library"),
    )
    @ddt.unpack
    def test_use_case_for_key(self, key_type, key_str, expected) -> None:
        """
        Modulestore content (courses, legacy libraries) routes to the course index, Libraries V2 content to the
        library index.
        """
        expected_use_case = {"course": api.STUDIO_COURSE_USE_CASE, "library": api.STUDIO_LIBRARY_USE_CASE}[expected]
        assert api._use_case_for_key(key_type.from_string(key_str)) == expected_use_case  # pylint: disable=protected-access

    def test_update_during_rebuild_writes_to_the_target(self) -> None:
        """
        While the library index is being rebuilt, library writes also reach the rebuild target, so they survive
        the swap. Course writes are unaffected by the library rebuild.
        """
        def source():
            api.upsert_library_block_index_doc(self.problem1.usage_key)
            api.upsert_xblock_index_doc(self.sequential.usage_key, recursive=False)
            yield search_api.SourceBatch(unit="empty", documents=[])

        search_api.rebuild(api.STUDIO_LIBRARY_USE_CASE, source)

        assert self.library_docs() == [api.prepare_document(self.full_doc_problem1)]
        assert self.course_docs() == [api.prepare_document(self.full_doc_sequential)]


@skip_unless_cms
class TestWaitForWrite(TestCase):
    """
    Tests for the bounded wait in ``_wait_for_write``.
    """
    # pylint: disable=protected-access

    @staticmethod
    def _check_write_returning(*complete):
        """A check_write whose successive results have the given completion flags."""
        return patch.object(
            search_api, "check_write", side_effect=[WriteReceipt(task_id=1, complete=flag) for flag in complete],
        )

    def test_returns_false_once_the_timeout_elapses(self):
        """
        A write that never finishes must not block the caller past the timeout.

        This is the whole point of the bound: the documents have already been accepted by the engine and will be
        applied regardless, so there is nothing to gain by waiting.
        """
        with patch.object(search_api, "check_write", return_value=WriteReceipt(task_id=1)):
            started = time.monotonic()
            completed = api._wait_for_write(api.STUDIO_LIBRARY_USE_CASE, WriteReceipt(task_id=1), timeout=0.5)
            elapsed = time.monotonic() - started

        assert completed is False
        # Generous upper bound so this does not flake on a loaded CI worker, but tight enough to
        # fail if the timeout is ignored (without it, this call never returns).
        assert elapsed < 5

    def test_does_not_sleep_past_the_deadline(self):
        """
        The backoff caps at 2s, so a naive implementation would overshoot a shorter timeout.
        """
        with patch.object(search_api, "check_write", return_value=WriteReceipt(task_id=1)):
            started = time.monotonic()
            api._wait_for_write(api.STUDIO_LIBRARY_USE_CASE, WriteReceipt(task_id=1), timeout=0.1)
            elapsed = time.monotonic() - started

        assert elapsed < 2

    def test_returns_true_when_the_write_completes(self):
        with self._check_write_returning(True):
            assert api._wait_for_write(api.STUDIO_LIBRARY_USE_CASE, WriteReceipt(task_id=1), timeout=5) is True

    def test_complete_receipt_needs_no_check(self):
        """Typesense writes are complete when they return, so there is nothing to poll."""
        with patch.object(search_api, "check_write") as check_write:
            assert api._wait_for_write(api.STUDIO_LIBRARY_USE_CASE, WriteReceipt(complete=True)) is True
        check_write.assert_not_called()

    def test_raises_on_failure_rather_than_reporting_completion(self):
        with patch.object(search_api, "check_write", side_effect=WriteFailed("failed")):
            with pytest.raises(WriteFailed):
                api._wait_for_write(api.STUDIO_LIBRARY_USE_CASE, WriteReceipt(task_id=1), timeout=5)

    def test_waits_indefinitely_by_default(self):
        """
        Omitting ``timeout`` must keep the historical behaviour, which reindex and the management
        commands rely on. Verified by letting the write complete on the second poll.
        """
        with self._check_write_returning(False, True) as check_write:
            assert api._wait_for_write(api.STUDIO_LIBRARY_USE_CASE, WriteReceipt(task_id=1)) is True
        assert check_write.call_count == 2


@skip_unless_cms
@patch("openedx.core.djangoapps.content.search.api._wait_for_write")
class TestDocumentWriteWaitTimeout(TestCase):
    """
    Tests for how long the incremental document write helpers wait on the search engine.
    """
    # pylint: disable=protected-access

    def setUp(self) -> None:
        super().setUp()
        start_in_memory_search(self)

    def _write(self, **kwargs) -> None:
        api._upsert_docs(api.STUDIO_LIBRARY_USE_CASE, [{"id": "a"}], **kwargs)
        api._delete_docs(api.STUDIO_LIBRARY_USE_CASE, doc_ids=["a"], **kwargs)
        api._delete_docs(
            api.STUDIO_LIBRARY_USE_CASE,
            filters=(FilterGroup((FilterTerm("context_key", ("x",)),)),),
            **kwargs,
        )

    def test_document_writes_pass_wait_timeout_through(self, mock_wait) -> None:
        """
        Incremental document writes and deletes wait at most the caller's wait_timeout.
        """
        self._write(wait_timeout=api.SYNC_INDEX_WAIT_TIMEOUT)

        assert mock_wait.call_count == 3
        for wait_call in mock_wait.call_args_list:
            assert wait_call.args[2] == api.SYNC_INDEX_WAIT_TIMEOUT

    def test_document_writes_wait_indefinitely_by_default(self, mock_wait) -> None:
        """
        Without a wait_timeout (the Celery worker path), document writes wait as long as the engine takes.
        """
        self._write()

        assert mock_wait.call_count == 3
        for wait_call in mock_wait.call_args_list:
            assert wait_call.args[2] is None
