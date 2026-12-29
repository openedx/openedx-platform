"""
Tests for the Studio content search API.
"""
from __future__ import annotations

import copy
import importlib
import threading
import time
from collections import defaultdict
from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock, call, patch

import ddt
import pytest
from django.apps import apps
from django.test import TestCase, override_settings
from freezegun import freeze_time
from meilisearch.errors import MeilisearchApiError, MeilisearchError
from opaque_keys.edx.keys import CourseKey, UsageKey
from opaque_keys.edx.locator import LibraryCollectionLocator, LibraryContainerLocator, LibraryLocatorV2
from openedx_content import api as content_api
from openedx_content import models_api as content_models
from organizations.tests.factories import OrganizationFactory

from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.content.course_overviews.api import CourseOverview
from openedx.core.djangoapps.content_libraries import api as library_api
from openedx.core.djangoapps.content_tagging import api as tagging_api
from openedx.core.djangolib.testing.utils import skip_unless_cms
from xmodule.modulestore.tests.django_utils import TEST_DATA_SPLIT_MODULESTORE, ModuleStoreTestCase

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


@ddt.ddt
@skip_unless_cms
@patch("openedx.core.djangoapps.content.search.api._wait_for_meili_task", new=MagicMock(return_value=None))
@patch("openedx.core.djangoapps.content.search.api.MeilisearchClient")
class TestSearchApi(ModuleStoreTestCase):
    """
    Tests for the Studio content search and index API.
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

        # Clear the Meilisearch client to avoid side effects from other tests
        api.clear_meilisearch_client()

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

    def tearDown(self):
        content_models.Container.reset_cache()
        return super().tearDown()

    def _mock_indexes(self, mock_meilisearch) -> defaultdict:
        """
        Give each index name its own mock, so tests can assert which index a call went to.
        """
        indexes = defaultdict(MagicMock)
        mock_meilisearch.return_value.index.side_effect = lambda name: indexes[name]
        return indexes

    def _indexes_used(self, mock_meilisearch) -> set[str]:
        """
        Names of all indexes that were written to via client.index(name).
        """
        return {c.args[0] for c in mock_meilisearch.return_value.index.call_args_list}

    @override_settings(MEILISEARCH_ENABLED=False)
    def test_reindex_meilisearch_disabled(self, mock_meilisearch) -> None:
        with self.assertRaises(RuntimeError):  # noqa: PT027
            api.rebuild_index()

        mock_meilisearch.return_value.swap_indexes.assert_not_called()

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_reindex_meilisearch(self, mock_meilisearch) -> None:

        # Add tags field to doc, since reindex calls includes tags
        doc_sequential = copy.deepcopy(self.doc_sequential)
        doc_sequential["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_vertical = copy.deepcopy(self.doc_vertical)
        doc_vertical["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem1 = copy.deepcopy(self.doc_problem1)
        doc_problem1["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem1["collections"] = {'display_name': [], 'key': []}
        doc_problem1["units"] = {'display_name': [], 'key': []}
        doc_problem2 = copy.deepcopy(self.doc_problem2)
        doc_problem2["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem2["collections"] = {'display_name': [], 'key': []}
        doc_problem2["units"] = {'display_name': [], 'key': []}
        doc_collection = copy.deepcopy(self.collection_dict)
        doc_collection["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_unit = copy.deepcopy(self.unit_dict)
        doc_unit["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_unit["collections"] = {'display_name': [], 'key': []}
        doc_unit["subsections"] = {'display_name': ['Subsection 1'], 'key': ['lct:org1:lib:subsection:subsection-1']}
        doc_subsection = copy.deepcopy(self.subsection_dict)
        doc_subsection["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_subsection["collections"] = {'display_name': [], 'key': []}
        doc_subsection["sections"] = {'display_name': ['Section 1'], 'key': ['lct:org1:lib:section:section-1']}
        doc_section = copy.deepcopy(self.section_dict)
        doc_section["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_section["collections"] = {'display_name': [], 'key': []}

        indexes = self._mock_indexes(mock_meilisearch)
        api.rebuild_index()

        # Library content goes to a temporary library index, course content to a temporary course index
        library_temp_index = indexes[api.STUDIO_LIBRARY_INDEX_NAME + "_new"]
        course_temp_index = indexes[api.STUDIO_COURSE_INDEX_NAME + "_new"]
        assert library_temp_index.add_documents.call_count == 3
        library_temp_index.add_documents.assert_has_calls(
            [
                call([doc_problem1, doc_problem2]),
                call([doc_collection]),
                call([doc_unit, doc_subsection, doc_section]),
            ],
            any_order=True,
        )
        course_temp_index.add_documents.assert_called_once_with([doc_sequential, doc_vertical])
        library_temp_index.update_filterable_attributes.assert_called_once_with(api.INDEX_FILTERABLE_ATTRIBUTES)
        course_temp_index.update_filterable_attributes.assert_called_once_with(api.INDEX_FILTERABLE_ATTRIBUTES)
        # Each temporary index is swapped into its own live index
        assert mock_meilisearch.return_value.swap_indexes.call_args_list == [
            call([{"indexes": [api.STUDIO_LIBRARY_INDEX_NAME + "_new", api.STUDIO_LIBRARY_INDEX_NAME]}]),
            call([{"indexes": [api.STUDIO_COURSE_INDEX_NAME + "_new", api.STUDIO_COURSE_INDEX_NAME]}]),
        ]
        # Library documents left over from the single shared index are removed from the course index
        indexes[api.STUDIO_COURSE_INDEX_NAME].delete_documents.assert_called_once_with(
            filter='type != "course_block"'
        )
        indexes[api.STUDIO_LIBRARY_INDEX_NAME].delete_documents.assert_not_called()

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_reindex_meilisearch_libraries_only(self, mock_meilisearch) -> None:
        """
        include_courses=False rebuilds the library index and cleans up the course index without reindexing courses.
        """
        indexes = self._mock_indexes(mock_meilisearch)
        api.rebuild_index(include_courses=False)

        assert indexes[api.STUDIO_LIBRARY_INDEX_NAME + "_new"].add_documents.call_count == 3
        mock_meilisearch.return_value.swap_indexes.assert_called_once_with(
            [{"indexes": [api.STUDIO_LIBRARY_INDEX_NAME + "_new", api.STUDIO_LIBRARY_INDEX_NAME]}]
        )
        assert api.STUDIO_COURSE_INDEX_NAME + "_new" not in indexes
        course_index = indexes[api.STUDIO_COURSE_INDEX_NAME]
        course_index.add_documents.assert_not_called()
        course_index.delete_documents.assert_called_once_with(filter='type != "course_block"')

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_reindex_library_write_error_aborts_before_swap(self, mock_meilisearch) -> None:
        """
        A failed library write must not swap in the partial library index or clean up the course index.
        """
        indexes = self._mock_indexes(mock_meilisearch)
        indexes[api.STUDIO_LIBRARY_INDEX_NAME + "_new"].add_documents.side_effect = MeilisearchError("write failed")

        with pytest.raises(MeilisearchError):
            api.rebuild_index(include_courses=False)

        mock_meilisearch.return_value.swap_indexes.assert_not_called()
        indexes[api.STUDIO_COURSE_INDEX_NAME].delete_documents.assert_not_called()

    def test_migration_clears_library_incremental_checkpoints(self, mock_meilisearch) -> None:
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

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_reindex_meilisearch_incremental(self, mock_meilisearch) -> None:

        # Add tags field to doc, since reindex calls includes tags
        doc_sequential = copy.deepcopy(self.doc_sequential)
        doc_sequential["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_vertical = copy.deepcopy(self.doc_vertical)
        doc_vertical["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem1 = copy.deepcopy(self.doc_problem1)
        doc_problem1["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem1["collections"] = {"display_name": [], "key": []}
        doc_problem1["units"] = {'display_name': [], 'key': []}
        doc_problem2 = copy.deepcopy(self.doc_problem2)
        doc_problem2["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem2["collections"] = {"display_name": [], "key": []}
        doc_problem2["units"] = {'display_name': [], 'key': []}
        doc_collection = copy.deepcopy(self.collection_dict)
        doc_collection["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_unit = copy.deepcopy(self.unit_dict)
        doc_unit["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_unit["collections"] = {"display_name": [], "key": []}
        doc_unit["subsections"] = {'display_name': ['Subsection 1'], 'key': ['lct:org1:lib:subsection:subsection-1']}
        doc_subsection = copy.deepcopy(self.subsection_dict)
        doc_subsection["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_subsection["collections"] = {'display_name': [], 'key': []}
        doc_subsection["sections"] = {'display_name': ['Section 1'], 'key': ['lct:org1:lib:section:section-1']}
        doc_section = copy.deepcopy(self.section_dict)
        doc_section["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_section["collections"] = {'display_name': [], 'key': []}

        indexes = self._mock_indexes(mock_meilisearch)
        library_index = indexes[api.STUDIO_LIBRARY_INDEX_NAME]
        course_index = indexes[api.STUDIO_COURSE_INDEX_NAME]

        api.rebuild_index(incremental=True)
        # Incremental rebuilds write straight into the live indexes
        mock_meilisearch.return_value.swap_indexes.assert_not_called()
        assert library_index.add_documents.call_count == 3
        library_index.add_documents.assert_has_calls(
            [
                call([doc_problem1, doc_problem2]),
                call([doc_collection]),
                call([doc_unit, doc_subsection, doc_section]),
            ],
            any_order=True,
        )
        course_index.add_documents.assert_called_once_with([doc_sequential, doc_vertical])
        course_index.delete_documents.assert_called_once_with(filter='type != "course_block"')

        # Now we simulate interruption by passing this function to the status_cb argument
        def simulated_interruption(message):
            # this exception prevents courses from being indexed
            if "Indexing courses" in message:
                raise Exception("Simulated interruption")

        with pytest.raises(Exception, match="Simulated interruption"):
            api.rebuild_index(simulated_interruption, incremental=True)

        # The library was indexed again (blocks, collections and containers); no courses were
        assert library_index.add_documents.call_count == 6
        assert course_index.add_documents.call_count == 1
        assert IncrementalIndexCompleted.objects.all().count() == 1
        api.rebuild_index(incremental=True)
        assert IncrementalIndexCompleted.objects.all().count() == 0
        # one missing course indexed, the already-indexed library skipped
        assert course_index.add_documents.call_count == 2
        assert library_index.add_documents.call_count == 6

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_reset_meilisearch_index(self, mock_meilisearch) -> None:
        api.reset_index(api.STUDIO_LIBRARY_INDEX_NAME)
        mock_meilisearch.return_value.swap_indexes.assert_called_once_with(
            [{"indexes": [api.STUDIO_LIBRARY_INDEX_NAME + "_new", api.STUDIO_LIBRARY_INDEX_NAME]}]
        )
        mock_meilisearch.return_value.create_index.assert_called_once_with(
            api.STUDIO_LIBRARY_INDEX_NAME + "_new", {"primaryKey": "id"}
        )
        mock_meilisearch.return_value.delete_index.call_count = 2
        api.reset_index(api.STUDIO_LIBRARY_INDEX_NAME)
        mock_meilisearch.return_value.delete_index.call_count = 4

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_init_meilisearch_index(self, mock_meilisearch) -> None:
        # Test index already exists, is populated, and correctly configured
        mock_index = Mock()
        mock_index.primary_key = "id"
        mock_index.get_stats.return_value = Mock(number_of_documents=100)
        mock_index.get_settings.return_value = {
            "distinctAttribute": "usage_key",
            "filterableAttributes": list(api.INDEX_FILTERABLE_ATTRIBUTES),
            "searchableAttributes": list(api.INDEX_SEARCHABLE_ATTRIBUTES),
            "sortableAttributes": list(api.INDEX_SORTABLE_ATTRIBUTES),
            "rankingRules": list(api.INDEX_RANKING_RULES),
        }
        mock_meilisearch.return_value.get_index.return_value = mock_index

        api.init_index()
        mock_meilisearch.return_value.swap_indexes.assert_not_called()
        mock_meilisearch.return_value.create_index.assert_not_called()
        mock_meilisearch.return_value.delete_index.assert_not_called()

        # Test index already exists and is empty but correctly configured
        mock_index.get_stats.return_value = Mock(number_of_documents=0)
        api.init_index()
        mock_meilisearch.return_value.swap_indexes.assert_not_called()
        mock_meilisearch.return_value.create_index.assert_not_called()
        mock_meilisearch.return_value.delete_index.assert_not_called()

        # Test the library index does not exist (upgrade from a single shared index) — should create only that one
        created_indexes = set()

        def get_index(name):
            if name == api.STUDIO_COURSE_INDEX_NAME or name in created_indexes:
                return mock_index
            raise MeilisearchApiError("Testing reindex", Mock(text='{"code":"index_not_found"}'))

        mock_meilisearch.return_value.get_index.side_effect = get_index
        mock_meilisearch.return_value.create_index.side_effect = lambda name, *args: created_indexes.add(name)
        api.init_index()
        mock_meilisearch.return_value.swap_indexes.assert_called_once_with(
            [{"indexes": [api.STUDIO_LIBRARY_INDEX_NAME + "_new", api.STUDIO_LIBRARY_INDEX_NAME]}]
        )
        assert created_indexes == {api.STUDIO_LIBRARY_INDEX_NAME + "_new", api.STUDIO_LIBRARY_INDEX_NAME}
        mock_meilisearch.return_value.delete_index.assert_called_once_with(api.STUDIO_LIBRARY_INDEX_NAME + "_new")

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch(
        "openedx.core.djangoapps.content.search.api.searchable_doc_for_collection",
        Mock(side_effect=Exception("Failed to generate document")),
    )
    def test_reindex_meilisearch_collection_error(self, mock_meilisearch) -> None:

        mock_logger = Mock()
        api.rebuild_index(mock_logger)
        assert call(
            [self.collection_dict]
        ) not in mock_meilisearch.return_value.index.return_value.add_documents.mock_calls
        mock_logger.assert_any_call(
            f"Error indexing collection {self.collection}: Failed to generate document"
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch(
        "openedx.core.djangoapps.content.search.api.searchable_doc_for_container",
        Mock(side_effect=Exception("Failed to generate document")),
    )
    def test_reindex_meilisearch_container_error(self, mock_meilisearch) -> None:

        mock_logger = Mock()
        api.rebuild_index(mock_logger)
        assert call(
            [self.unit_dict]
        ) not in mock_meilisearch.return_value.index.return_value.add_documents.mock_calls
        mock_logger.assert_any_call(
            "Error indexing container unit-1: Failed to generate document"
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_reindex_meilisearch_library_block_error(self, mock_meilisearch) -> None:

        # Add tags field to doc, since reindex calls includes tags
        doc_sequential = copy.deepcopy(self.doc_sequential)
        doc_sequential["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_vertical = copy.deepcopy(self.doc_vertical)
        doc_vertical["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem2 = copy.deepcopy(self.doc_problem2)
        doc_problem2["tags"] = copy.deepcopy(EMPTY_TAGS)
        doc_problem2["collections"] = {'display_name': [], 'key': []}
        doc_problem2["units"] = {'display_name': [], 'key': []}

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

        mock_meilisearch.return_value.index.return_value.add_documents.assert_has_calls(
            [
                call([doc_sequential, doc_vertical]),
                # Problem 1 should not be indexed
                call([doc_problem2]),
            ],
            any_order=True,
        )

        # Check that the sorting-related settings were updated to support sorting on the expected fields
        mock_meilisearch.return_value.index.return_value.update_sortable_attributes.assert_called_with([
            "display_name",
            "created",
            "modified",
            "last_published",
        ])
        mock_meilisearch.return_value.index.return_value.update_ranking_rules.assert_called_with([
            "sort",
            "words",
            "typo",
            "proximity",
            "attribute",
            "exactness",
        ])

    @ddt.data(
        True,
        False
    )
    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_xblock_metadata(self, recursive, mock_meilisearch) -> None:
        """
        Test indexing an XBlock.
        """
        api.upsert_xblock_index_doc(self.sequential.usage_key, recursive=recursive)

        if recursive:
            expected_docs = [self.doc_sequential, self.doc_vertical]
        else:
            expected_docs = [self.doc_sequential]

        mock_meilisearch.return_value.index.return_value.update_documents.assert_called_once_with(expected_docs)
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_COURSE_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_no_index_excluded_xblocks(self, mock_meilisearch) -> None:
        api.upsert_xblock_index_doc(UsageKey.from_string(self.course_block_key))

        mock_meilisearch.return_value.index.return_value.update_document.assert_not_called()

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_xblock_tags(self, mock_meilisearch) -> None:
        """
        Test indexing an XBlock with tags.
        """
        # Tag XBlock (these internally call `upsert_content_object_tags_index_doc`)
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyA, ["one", "two"])
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyB, ["three", "four"])

        # Build expected docs with tags at each stage
        doc_sequential_with_tags1 = {
            "id": self.doc_sequential["id"],
            "tags": {
                'taxonomy': ['A'],
                'level0': ['A > one', 'A > two'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }
        doc_sequential_with_tags2 = {
            "id": self.doc_sequential["id"],
            "tags": {
                'taxonomy': ['A', 'B'],
                'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 2
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_sequential_with_tags1]),
                call([doc_sequential_with_tags2]),
            ],
            any_order=True,
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_COURSE_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_remove_xblock_tag_clears_index_tags(self, mock_meilisearch) -> None:
        """
        Test that removing tags from an XBlock clears tag facets in the index.
        """
        # Add a tag first so we can verify it is later cleared.
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyA, ["one"])

        # Remove all tags for taxonomyA from this object.
        tagging_api.tag_object(str(self.sequential.usage_key), self.taxonomyA, [])

        doc_with_tag = {
            "id": self.doc_sequential["id"],
            "tags": {
                "taxonomy": ["A"],
                "level0": ["A > one"],
                "level1": [],
                "level2": [],
                "level3": [],
            },
        }
        doc_without_tags = {
            "id": self.doc_sequential["id"],
            "tags": copy.deepcopy(EMPTY_TAGS),
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 2
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_with_tag]),
                call([doc_without_tags]),
            ],
            any_order=True,
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_delete_index_xblock(self, mock_meilisearch) -> None:
        """
        Test deleting an XBlock doc and its children docs from the index.
        """
        api.delete_index_doc(self.sequential.usage_key, delete_children=True)

        mock_meilisearch.return_value.index.return_value.delete_document.assert_called_once_with(
            self.doc_sequential['id']
        )

        mock_meilisearch.return_value.index.return_value.delete_documents.assert_called_once_with(
            filter=f'breadcrumbs.usage_key = "{self.sequential.usage_key}"'
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_COURSE_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_library_block_metadata(self, mock_meilisearch) -> None:
        """
        Test indexing a Library Block.
        """
        api.upsert_library_block_index_doc(self.problem1.usage_key)

        mock_meilisearch.return_value.index.return_value.update_documents.assert_called_once_with([self.doc_problem1])
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_library_block_tags(self, mock_meilisearch) -> None:
        """
        Test indexing an Library Block with tags.
        """

        # Tag XBlock (these internally call `upsert_block_tags_index_docs`)
        tagging_api.tag_object(str(self.problem1.usage_key), self.taxonomyA, ["one", "two"])
        tagging_api.tag_object(str(self.problem1.usage_key), self.taxonomyB, ["three", "four"])

        # Build expected docs with tags at each stage
        doc_problem_with_tags1 = {
            "id": self.doc_problem1["id"],
            "tags": {
                'taxonomy': ['A'],
                'level0': ['A > one', 'A > two'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }
        doc_problem_with_tags2 = {
            "id": self.doc_problem1["id"],
            "tags": {
                'taxonomy': ['A', 'B'],
                'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 2
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_problem_with_tags1]),
                call([doc_problem_with_tags2]),
            ],
            any_order=True,
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_library_block_and_collections(self, mock_meilisearch) -> None:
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

        # Add Problem1 to both Collections (these internally call `upsert_item_collections_index_docs` and
        # `upsert_library_collection_index_doc`)
        # (adding in reverse order to test sorting of collection tag)
        updated_date = datetime(2023, 6, 7, 8, 9, 10, tzinfo=UTC)
        for collection in (collection2, collection1):
            with freeze_time(updated_date), self.captureOnCommitCallbacks(execute=True):
                library_api.update_library_collection_items(
                    self.library.key,
                    collection_key=collection.collection_code,
                    opaque_keys=[
                        self.problem1.usage_key,
                    ],
                )

        # Build expected docs at each stage
        lib_access, _ = SearchAccess.objects.get_or_create(context_key=self.library.key)
        doc_collection1_created = {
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
        }
        doc_collection2_created = {
            "id": "lib-collectionorg1libcol2-46823d4d",
            "block_id": collection2.collection_code,
            "usage_key": f"lib-collection:org1:lib:{collection2.collection_code}",
            "type": "collection",
            "display_name": "Collection 2",
            "description": "Second Collection",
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
        }
        doc_collection2_updated = {
            "id": "lib-collectionorg1libcol2-46823d4d",
            "block_id": collection2.collection_code,
            "usage_key": f"lib-collection:org1:lib:{collection2.collection_code}",
            "type": "collection",
            "display_name": "Collection 2",
            "description": "Second Collection",
            "num_children": 1,
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": created_date.timestamp(),
            "modified": updated_date.timestamp(),
            "access_id": lib_access.id,
            "published": {
                "num_children": 0
            },
            "breadcrumbs": [{"display_name": "Library"}],
        }
        doc_collection1_updated = {
            "id": "lib-collectionorg1libcol1-283a79c9",
            "block_id": collection1.collection_code,
            "usage_key": f"lib-collection:org1:lib:{collection1.collection_code}",
            "type": "collection",
            "display_name": "Collection 1",
            "description": "First Collection",
            "num_children": 1,
            "context_key": "lib:org1:lib",
            "org": "org1",
            "created": created_date.timestamp(),
            "modified": updated_date.timestamp(),
            "access_id": lib_access.id,
            "published": {
                "num_children": 0
            },
            "breadcrumbs": [{"display_name": "Library"}],
        }
        doc_problem_with_collection1 = {
            "id": self.doc_problem1["id"],
            "collections": {
                "display_name": ["Collection 2"],
                "key": ["COL2"],
            },
        }
        doc_problem_with_collection2 = {
            "id": self.doc_problem1["id"],
            "collections": {
                "display_name": ["Collection 1", "Collection 2"],
                "key": ["COL1", "COL2"],
            },
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 6
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_collection1_created]),
                call([doc_collection2_created]),
                call([doc_collection2_updated]),
                call([doc_collection1_updated]),
                call([doc_problem_with_collection1]),
                call([doc_problem_with_collection2]),
            ],
            any_order=True,
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_delete_index_library_block(self, mock_meilisearch) -> None:
        """
        Test deleting a Library Block doc from the index.
        """
        api.delete_index_doc(self.problem1.usage_key)

        mock_meilisearch.return_value.index.return_value.delete_document.assert_called_once_with(
            self.doc_problem1['id']
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_delete_docs_with_context_key(self, mock_meilisearch) -> None:
        """
        Test deleting a all Block docs from the index using context_key.
        """
        indexes = self._mock_indexes(mock_meilisearch)

        api.delete_docs_with_context_key(self.course.id)
        api.delete_docs_with_context_key(self.library.key)

        indexes[api.STUDIO_COURSE_INDEX_NAME].delete_documents.assert_called_once_with(
            filter=f'context_key = "{self.course.id}"'
        )
        indexes[api.STUDIO_LIBRARY_INDEX_NAME].delete_documents.assert_called_once_with(
            filter=f'context_key = "{self.library.key}"'
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_content_library_metadata(self, mock_meilisearch) -> None:
        """
        Test indexing a whole content library.
        """
        api.upsert_content_library_index_docs(self.library.key)

        mock_meilisearch.return_value.index.return_value.update_documents.assert_called_once_with(
            [self.doc_problem1, self.doc_problem2]
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_tags_in_collections(self, mock_meilisearch) -> None:
        # Tag collection
        tagging_api.tag_object(str(self.collection_key), self.taxonomyA, ["one", "two"])
        tagging_api.tag_object(str(self.collection_key), self.taxonomyB, ["three", "four"])

        # Build expected docs with tags at each stage
        doc_collection_with_tags1 = {
            "id": "lib-collectionorg1libmycol-5b647617",
            "tags": {
                'taxonomy': ['A'],
                'level0': ['A > one', 'A > two'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }
        doc_collection_with_tags2 = {
            "id": "lib-collectionorg1libmycol-5b647617",
            "tags": {
                'taxonomy': ['A', 'B'],
                'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 2
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_collection_with_tags1]),
                call([doc_collection_with_tags2]),
            ],
            any_order=True,
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_delete_collection(self, mock_meilisearch) -> None:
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

        doc_collection = copy.deepcopy(self.collection_dict)
        doc_collection["num_children"] = 2
        doc_collection["modified"] = updated_date.timestamp()
        doc_problem_with_collection = {
            "id": self.doc_problem1["id"],
            "collections": {
                "display_name": [self.collection.title],
                "key": [self.collection.collection_code],
            },
        }
        doc_unit_with_collection = {
            "id": self.unit_dict["id"],
            "collections": {
                "display_name": [self.collection.title],
                "key": [self.collection.collection_code],
            },
        }

        # Should update the collection and its component
        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 3
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_collection]),
                call([doc_problem_with_collection]),
                call([doc_unit_with_collection]),
            ],
            any_order=True,
        )
        mock_meilisearch.return_value.index.reset_mock()

        # Soft-delete the collection
        with self.captureOnCommitCallbacks(execute=True):
            content_api.delete_collection(
                self.collection.learning_package_id,
                self.collection.collection_code,
            )

        doc_problem_without_collection = {
            "id": self.doc_problem1["id"],
            "collections": {'display_name': [], 'key': []},
        }
        doc_unit_without_collection = {
            "id": self.unit_dict["id"],
            "collections": {'display_name': [], 'key': []},
        }

        # Should delete the collection document
        mock_meilisearch.return_value.index.return_value.delete_document.assert_called_once_with(
            self.collection_dict["id"],
        )
        # ...and update the component's "collections" field
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_problem_without_collection]),
                call([doc_unit_without_collection]),
            ],
            any_order=True,
        )
        mock_meilisearch.return_value.index.reset_mock()

        # We need to mock get_document here so that when we restore the collection below, meilisearch knows the
        # collection is being re-added, so it will update its components too.
        mock_meilisearch.return_value.get_index.return_value.get_document.return_value = None

        # Restore the collection
        restored_date = datetime(2023, 8, 9, 10, 11, 12, tzinfo=UTC)
        with freeze_time(restored_date), self.captureOnCommitCallbacks(execute=True):
            content_api.restore_collection(
                self.collection.learning_package_id,
                self.collection.collection_code,
            )

        doc_collection = copy.deepcopy(self.collection_dict)
        doc_collection["num_children"] = 2
        doc_collection["modified"] = restored_date.timestamp()

        # Should update the collection and its component's "collections" field
        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 3
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_collection]),
                call([doc_problem_with_collection]),
                call([doc_unit_with_collection]),
            ],
            any_order=True,
        )
        mock_meilisearch.return_value.index.reset_mock()

        # Hard-delete the collection
        with self.captureOnCommitCallbacks(execute=True):
            content_api.delete_collection(
                self.collection.learning_package_id,
                self.collection.collection_code,
                hard_delete=True,
            )

        # Should delete the collection document
        mock_meilisearch.return_value.index.return_value.delete_document.assert_called_once_with(
            self.collection_dict["id"],
        )
        # ...and cascade delete updates the "collections" field for the associated components
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_problem_without_collection]),
                call([doc_unit_without_collection]),
            ],
            any_order=True,
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @ddt.data(
        "unit",
        "subsection",
        "section",
    )
    @override_settings(MEILISEARCH_ENABLED=True)
    def test_delete_index_container(self, container_type, mock_meilisearch) -> None:
        """
        Test that the search index is updated correctly when a container is deleted.

        That container's entry should be deleted, and its parent and children should also be updated.

        Then test reverting/restoring the container.
        """
        container = getattr(self, container_type)
        container_dict = getattr(self, f"{container_type}_dict")
        update_doc_calls = []

        def clear_contents(data: dict):
            return {
                **data,
                "num_children": 0,
                "content": {
                    "child_usage_keys": [],
                    "child_display_names": [],
                },
            }
        if container_type == "unit":
            # The parent subsection's "child_usage_keys" and "child_display_names" should be cleared:
            update_doc_calls.append(call([clear_contents(self.subsection_dict)]))
        elif container_type == "subsection":
            # The parent section's "child_usage_keys" and "child_display_names" should be cleared:
            update_doc_calls.append(call([clear_contents(self.section_dict)]))
            # The subsection gets removed from the child unit's "subsections this is used in":
            update_doc_calls.append(call([{
                'id': self.unit_dict['id'],
                'subsections': {'display_name': [], 'key': []},
            }]))
        elif container_type == "section":
            # The subsection gets removed from the child unit's "subsections this is used in":
            update_doc_calls.append(call([{
                'id': self.subsection_dict['id'],
                'sections': {'display_name': [], 'key': []},
            }]))

        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with self.captureOnCommitCallbacks(execute=True):
            library_api.delete_container(container.container_key)

        mock_meilisearch.return_value.index.return_value.delete_document.assert_called_once_with(
            container_dict["id"],
        )
        # Parent containers index data is updated.
        if update_doc_calls:
            mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
                update_doc_calls,
                any_order=True,
            )

        # Restore
        with self.captureOnCommitCallbacks(execute=True):
            library_api.restore_container(container.container_key)
        if container_type == "unit":
            update_doc_calls.append(call([self.subsection_dict]))
        elif container_type == "subsection":
            update_doc_calls.append(call([self.section_dict]))
            update_doc_calls.append(call([{
                'id': self.unit_dict['id'],
                'subsections': {
                    'display_name': [self.subsection_dict['display_name']],
                    'key': [self.subsection_key],
                },
            }]))
        elif container_type == "section":
            update_doc_calls.append(call([{
                'id': self.subsection_dict['id'],
                'sections': {
                    'display_name': [self.section_dict['display_name']],
                    'key': [self.section_key],
                },
            }]))
        # Parent containers index data is updated on restore again.
        if update_doc_calls:
            mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
                update_doc_calls,
                any_order=True,
            )

    @ddt.data(
        "unit",
        "subsection",
        "section",
    )
    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_library_container_metadata(self, container_type, mock_meilisearch) -> None:
        """
        Test indexing a Library Container.
        """
        container = getattr(self, container_type)
        container_dict = getattr(self, f"{container_type}_dict")
        api.upsert_library_container_index_doc(container.container_key)

        mock_meilisearch.return_value.index.return_value.update_documents.assert_called_once_with([container_dict])
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @ddt.data(
        ("unit", "lctorg1libunitunit-1-e4527f7c"),
        ("subsection", "lctorg1libsubsectionsubsection-1-cf808309"),
        ("section", "lctorg1libsectionsection-1-dc4791a4"),
    )
    @ddt.unpack
    @override_settings(MEILISEARCH_ENABLED=True)
    def test_index_tags_in_containers(self, container_type, container_id, mock_meilisearch) -> None:
        container_key = getattr(self, f"{container_type}_key")

        # Tag container
        tagging_api.tag_object(container_key, self.taxonomyA, ["one", "two"])
        tagging_api.tag_object(container_key, self.taxonomyB, ["three", "four"])

        # Build expected docs with tags at each stage
        doc_unit_with_tags1 = {
            "id": container_id,
            "tags": {
                'taxonomy': ['A'],
                'level0': ['A > one', 'A > two'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }
        doc_unit_with_tags2 = {
            "id": container_id,
            "tags": {
                'taxonomy': ['A', 'B'],
                'level0': ['A > one', 'A > two', 'B > four', 'B > three'],
                'level1': [],
                'level2': [],
                'level3': [],
            }
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 2
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                call([doc_unit_with_tags1]),
                call([doc_unit_with_tags2]),
            ],
            any_order=True,
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_block_in_units(self, mock_meilisearch) -> None:
        """Test that search index is updated correctly when we add a problem block to a unit"""
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(self.created_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_container_children(
                LibraryContainerLocator.from_string(self.unit_key),
                [self.problem1.usage_key],
                None,
            )

        doc_block_with_units = {
            "id": self.doc_problem1["id"],
            "units": {
                "display_name": [self.unit.display_name],
                "key": [self.unit_key],
            },
        }
        new_unit_dict = {
            **self.unit_dict,
            "num_children": 1,
            'content': {
                'child_usage_keys': [self.doc_problem1["usage_key"]],
                'child_display_names': [self.doc_problem1["display_name"]],
            }
        }

        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 4
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                # The problem block's index document gets updated so that its "[parent] units" field lists the new unit
                call([doc_block_with_units]),
                # Update the parent unit so that the problem block is in "child_usage_keys" and "child_display_names"
                call([new_unit_dict]),
                # The ancestor containers are updated too, because they're included as dependencies in the event.
                # We don't really need this.
                call([self.subsection_dict]),
                call([self.section_dict]),
            ],
            any_order=True,
        )
        assert self._indexes_used(mock_meilisearch) == {api.STUDIO_LIBRARY_INDEX_NAME}

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_units_in_subsection(self, mock_meilisearch) -> None:
        """Test adding a unit to a subsection"""

        # First, remove all children from the subsection:
        with self.captureOnCommitCallbacks(execute=False):  # suppress events
            library_api.update_container_children(self.subsection.container_key, [], None)

        # We suppresssed events just now so we don't expect Meilisearch to have updated
        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 0

        # Now add the unit to the subsection - this is what we want to test.
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(self.created_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_container_children(
                LibraryContainerLocator.from_string(self.subsection_key),
                [LibraryContainerLocator.from_string(self.unit_key)],
                None,
            )

        doc_block_with_subsections = {
            "id": self.unit_dict["id"],
            "subsections": {
                "display_name": [self.subsection.display_name],
                "key": [self.subsection_key],
            },
        }
        new_subsection_dict = {
            **self.subsection_dict,
            "num_children": 1,
            'content': {
                'child_usage_keys': [self.unit_key],
                'child_display_names': [self.unit.display_name]
            }
        }
        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 3
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                # The unit isn't directly modified but its "parent subsections: ..." field must be updated:
                call([doc_block_with_subsections]),
                # Update the parent subsection so that the new unit is in "child_usage_keys" and "child_display_names"
                call([new_subsection_dict]),
                # The ancestor section is updated too because it's included in the event. We don't really need this.
                call([self.section_dict]),
            ],
            any_order=True,
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_section_in_subsections(self, mock_meilisearch) -> None:
        """Test that search index is updated correctly when we add a subsection to a section"""

        # Setup: first, remove all children from the section:
        with self.captureOnCommitCallbacks(execute=False):  # suppress events
            library_api.update_container_children(self.section.container_key, [], None)
        # We suppresssed events just now so we don't expect Meilisearch to have updated
        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 0

        # Now add the subsection to the section - this is what we want to test.
        # Note: because TestCase keeps the transaction open, we need self.captureOnCommitCallbacks(execute=True) to
        # ensure events get emitted here as if this part were its own transaction as it normally would be.
        with freeze_time(self.created_date), self.captureOnCommitCallbacks(execute=True):
            library_api.update_container_children(
                self.section.container_key,
                [self.subsection.container_key],
                None,
            )

        doc_block_with_sections = {
            "id": self.subsection_dict["id"],
            "sections": {
                "display_name": [self.section.display_name],
                "key": [self.section_key],
            },
        }
        new_section_dict = {
            **self.section_dict,
            "num_children": 1,
            'content': {
                'child_usage_keys': [self.subsection_key],
                'child_display_names': [self.subsection.display_name],
            }
        }
        assert mock_meilisearch.return_value.index.return_value.update_documents.call_count == 2
        mock_meilisearch.return_value.index.return_value.update_documents.assert_has_calls(
            [
                # The subsection isn't directly modified but its "parent sections: ..." field must be updated:
                call([doc_block_with_sections]),
                # Update the parent section so that the new subsection is in "child_usage_keys" & "child_display_names"
                call([new_section_dict]),
            ],
            any_order=True,
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_fetch_block_types(self, mock_meilisearch):
        from openedx.core.djangoapps.content.search.api import fetch_block_types

        mock_index = mock_meilisearch.return_value.get_index.return_value
        fetch_block_types('context_key = test')

        mock_meilisearch.return_value.get_index.assert_called_once_with(api.STUDIO_COURSE_INDEX_NAME)
        mock_index.search.assert_called_once_with(
            "",
            {
                "facets": ["block_type"],
                "filter": ['context_key = test'],
                "limit": 0,
            }
        )

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_get_all_blocks_from_context(self, mock_meilisearch):
        from openedx.core.djangoapps.content.search.api import get_all_blocks_from_context

        mock_index = mock_meilisearch.return_value.get_index.return_value
        expected_result = [
            {"usage_key": "block-v1:test+type@html+block@1"},
            {"usage_key": "block-v1:test+type@video+block@2"},
        ]

        # Simulate two pages: one with results and one empty (while loop ends)
        mock_index.search.side_effect = [
            {
                "hits": expected_result,
                "estimatedTotalHits": 1200,
            },
            {
                "hits": [],
                "estimatedTotalHits": 1200,
            },
        ]

        result = list(get_all_blocks_from_context(
            context_key="course-v1:TestOrg+TestCourse+TestRun",
            extra_attributes_to_retrieve=["display_name"],
        ))

        assert result == expected_result
        assert mock_index.search.call_count == 2
        mock_index.search.assert_any_call(
            "",
            {
                "filter": ['context_key = "course-v1:TestOrg+TestCourse+TestRun"'],
                "limit": 1000,
                "offset": 0,
                "attributesToRetrieve": ["usage_key", "display_name"],
            }
        )

        mock_index.search.assert_any_call(
            "",
            {
                "filter": ['context_key = "course-v1:TestOrg+TestCourse+TestRun"'],
                "limit": 1000,
                "offset": 1000,
                "attributesToRetrieve": ["usage_key", "display_name"],
            }
        )
        mock_meilisearch.return_value.get_index.assert_called_once_with(api.STUDIO_COURSE_INDEX_NAME)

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
    def test_index_name_for_key(self, key_type, key_str, expected, mock_meilisearch) -> None:
        """
        Modulestore content (courses, legacy libraries) routes to the course index, Libraries V2 content to the
        library index.
        """
        expected_index = {"course": api.STUDIO_COURSE_INDEX_NAME, "library": api.STUDIO_LIBRARY_INDEX_NAME}[expected]
        assert api._index_name_for_key(key_type.from_string(key_str)) == expected_index  # pylint: disable=protected-access

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_update_during_rebuild_uses_that_index_temp_index(self, mock_meilisearch) -> None:
        """
        While the library index is being rebuilt, library writes also go to its temporary index.
        Course writes are unaffected by the library rebuild lock.
        """
        indexes = self._mock_indexes(mock_meilisearch)

        with api._index_rebuild_lock(api.STUDIO_LIBRARY_INDEX_NAME):  # pylint: disable=protected-access
            api.upsert_library_block_index_doc(self.problem1.usage_key)
            api.upsert_xblock_index_doc(self.sequential.usage_key, recursive=False)

        indexes[api.STUDIO_LIBRARY_INDEX_NAME + "_new"].update_documents.assert_called_once_with([self.doc_problem1])
        indexes[api.STUDIO_LIBRARY_INDEX_NAME].update_documents.assert_called_once_with([self.doc_problem1])
        indexes[api.STUDIO_COURSE_INDEX_NAME].update_documents.assert_called_once_with([self.doc_sequential])
        assert api.STUDIO_COURSE_INDEX_NAME + "_new" not in indexes

    @override_settings(MEILISEARCH_ENABLED=True)
    def test_delete_library_docs_from_missing_course_index(self, mock_meilisearch) -> None:
        """
        Cleaning up the course index does nothing if there is no course index yet.
        """
        mock_meilisearch.return_value.get_index.side_effect = MeilisearchApiError(
            "Not found", Mock(text='{"code":"index_not_found"}')
        )

        api.delete_library_docs_from_course_index()

        mock_meilisearch.return_value.index.assert_not_called()


def _wait_for_meili_task(*args, **kwargs):
    """
    Call the module-private helper under test.

    Wrapped rather than aliased at module level: `api` is imported inside a try/except above
    because it raises in the LMS, so resolving the attribute at import time would break
    collection on LMS test runs even though these tests are CMS-only.
    """
    return api._wait_for_meili_task(*args, **kwargs)  # pylint: disable=protected-access


@override_settings(MEILISEARCH_ENABLED=True)
@skip_unless_cms
class TestWaitForMeiliTaskTimeout(TestCase):
    """
    Tests for the bounded wait in ``_wait_for_meili_task``.
    """

    def setUp(self):
        super().setUp()
        api.clear_meilisearch_client()

    def tearDown(self):
        super().tearDown()
        api.clear_meilisearch_client()

    @staticmethod
    def _client_with_status(status):
        """A Meilisearch client whose tasks never leave ``status``."""
        client = MagicMock()
        client.get_task.return_value = MagicMock(status=status, error=None)
        return client

    def test_returns_false_once_the_timeout_elapses(self):
        """
        A task that never finishes must not block the caller past the timeout.

        This is the whole point of the bound: the documents have already been accepted by
        Meilisearch and will be applied regardless, so there is nothing to gain by waiting.
        """
        with patch.object(api, "_MEILI_CLIENT", self._client_with_status("processing")):
            started = time.monotonic()
            completed = _wait_for_meili_task(MagicMock(task_uid=1), timeout=0.5)
            elapsed = time.monotonic() - started

        assert completed is False
        # Generous upper bound so this does not flake on a loaded CI worker, but tight enough to
        # fail if the timeout is ignored (without it, this call never returns).
        assert elapsed < 5

    def test_does_not_sleep_past_the_deadline(self):
        """
        The backoff caps at 2s, so a naive implementation would overshoot a shorter timeout.
        """
        with patch.object(api, "_MEILI_CLIENT", self._client_with_status("enqueued")):
            started = time.monotonic()
            _wait_for_meili_task(MagicMock(task_uid=2), timeout=0.1)
            elapsed = time.monotonic() - started

        assert elapsed < 2

    def test_returns_true_when_the_task_succeeds(self):
        with patch.object(api, "_MEILI_CLIENT", self._client_with_status("succeeded")):
            assert _wait_for_meili_task(MagicMock(task_uid=3), timeout=5) is True

    def test_raises_on_failure_rather_than_reporting_completion(self):
        with patch.object(api, "_MEILI_CLIENT", self._client_with_status("failed")):
            with pytest.raises(MeilisearchError):
                _wait_for_meili_task(MagicMock(task_uid=4), timeout=5)

    def test_waits_indefinitely_by_default(self):
        """
        Omitting ``timeout`` must keep the historical behaviour, which reindex and the management
        commands rely on. Verified by letting the task complete on the second poll.
        """
        client = MagicMock()
        client.get_task.side_effect = [
            MagicMock(status="processing", error=None),
            MagicMock(status="succeeded", error=None),
        ]
        with patch.object(api, "_MEILI_CLIENT", client):
            assert _wait_for_meili_task(MagicMock(task_uid=5)) is True
        assert client.get_task.call_count == 2


@skip_unless_cms
@override_settings(MEILISEARCH_ENABLED=True)
@patch("openedx.core.djangoapps.content.search.api._wait_for_meili_task")
@patch("openedx.core.djangoapps.content.search.api.MeilisearchClient")
class TestDocumentWriteWaitTimeout(TestCase):
    """
    Tests for how long the incremental document write helpers wait on Meilisearch.
    """
    # pylint: disable=protected-access

    def setUp(self) -> None:
        super().setUp()
        api.clear_meilisearch_client()
        self.addCleanup(api.clear_meilisearch_client)

    def test_document_writes_pass_wait_timeout_through(self, mock_meilisearch, mock_wait) -> None:
        """
        Incremental document writes and deletes wait at most the caller's wait_timeout.
        """
        api._update_index_docs("idx", [{"id": "a"}], wait_timeout=api.SYNC_INDEX_WAIT_TIMEOUT)
        api._delete_index_doc("idx", "a", wait_timeout=api.SYNC_INDEX_WAIT_TIMEOUT)
        api._delete_documents("idx", 'context_key = "x"', wait_timeout=api.SYNC_INDEX_WAIT_TIMEOUT)

        assert mock_wait.call_count == 3
        for wait_call in mock_wait.call_args_list:
            assert wait_call.kwargs == {"timeout": api.SYNC_INDEX_WAIT_TIMEOUT}

    def test_document_writes_wait_indefinitely_by_default(self, mock_meilisearch, mock_wait) -> None:
        """
        Without a wait_timeout (the Celery worker path), document writes wait as long as Meilisearch takes.
        """
        api._update_index_docs("idx", [{"id": "a"}])
        api._delete_index_doc("idx", "a")
        api._delete_documents("idx", 'context_key = "x"')

        assert mock_wait.call_count == 3
        for wait_call in mock_wait.call_args_list:
            assert wait_call.kwargs == {"timeout": None}


@skip_unless_cms
@override_settings(MEILISEARCH_ENABLED=True)
class TestMeilisearchClientThreads(TestCase):
    """
    Tests for ``_get_meilisearch_client`` when two threads build a client at once.
    """
    # pylint: disable=protected-access

    def setUp(self) -> None:
        super().setUp()
        api.clear_meilisearch_client()
        self.addCleanup(api.clear_meilisearch_client)

    def test_failed_check_on_another_thread_does_not_return_none(self) -> None:
        """
        Thread A's check succeeds while thread B's fails: A must still return a client.
        """
        both_built = threading.Barrier(2, timeout=5)
        a_checking, b_failed = threading.Event(), threading.Event()
        clients = {}

        def make_client(*args, **kwargs):
            client = MagicMock()
            name = threading.current_thread().name
            clients[name] = client
            if name == "A":
                def health():
                    a_checking.set()
                    assert b_failed.wait(5)
            else:
                def health():
                    assert a_checking.wait(5)
                    raise MeilisearchError("down")
            client.health.side_effect = health
            both_built.wait()
            return client

        results = {}

        def get_client():
            try:
                results[threading.current_thread().name] = api._get_meilisearch_client()
            except ConnectionError as err:
                results[threading.current_thread().name] = err
            finally:
                if threading.current_thread().name == "B":
                    b_failed.set()

        with patch.object(api, "MeilisearchClient", side_effect=make_client):
            threads = [threading.Thread(target=get_client, name=name) for name in ("A", "B")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        assert isinstance(results["B"], ConnectionError)
        assert results["A"] is clients["A"]
        assert api._MEILI_CLIENT is clients["A"]

    def test_failed_check_after_another_thread_published_keeps_its_client(self) -> None:
        """
        Thread A publishes its client, then thread B's check fails: A's client must stay published.
        """
        both_built = threading.Barrier(2, timeout=5)
        a_published = threading.Event()
        clients = {}

        def make_client(*args, **kwargs):
            client = MagicMock()
            name = threading.current_thread().name
            clients[name] = client
            if name == "B":
                def health():
                    assert a_published.wait(5)
                    raise MeilisearchError("down")
                client.health.side_effect = health
            both_built.wait()
            return client

        results = {}

        def get_client():
            name = threading.current_thread().name
            try:
                results[name] = api._get_meilisearch_client()
            except ConnectionError as err:
                results[name] = err
            finally:
                if name == "A":
                    a_published.set()

        with patch.object(api, "MeilisearchClient", side_effect=make_client):
            threads = [threading.Thread(target=get_client, name=name) for name in ("A", "B")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        assert results["A"] is clients["A"]
        assert isinstance(results["B"], ConnectionError)
        assert api._MEILI_CLIENT is clients["A"]

    def test_failed_check_keeps_no_client(self) -> None:
        """
        On one thread, a failed check raises and leaves no client behind, as before.
        """
        with patch.object(api, "MeilisearchClient") as mock_client:
            mock_client.return_value.health.side_effect = MeilisearchError("down")
            with pytest.raises(ConnectionError):
                api._get_meilisearch_client()
        assert api._MEILI_CLIENT is None
