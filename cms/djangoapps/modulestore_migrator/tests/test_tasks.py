"""
Tests for the modulestore_migrator tasks
"""

from unittest.mock import Mock, patch

import ddt
from django.utils import timezone
from lxml import etree
from opaque_keys.edx.keys import CourseKey
from opaque_keys.edx.locator import LibraryLocator, LibraryLocatorV2
from openedx_content import api as content_api
from openedx_content.models_api import (
    Collection,
    ComponentVersionMedia,
    Container,
    Media,
    PublishableEntityVersion,
    Section,
    Subsection,
    Unit,
)
from organizations.tests.factories import OrganizationFactory
from user_tasks.models import UserTaskArtifact
from user_tasks.tasks import UserTaskStatus

from cms.djangoapps.modulestore_migrator.data import CompositionLevel, RepeatHandlingStrategy
from cms.djangoapps.modulestore_migrator.models import ModulestoreMigration, ModulestoreSource
from cms.djangoapps.modulestore_migrator.tasks import (
    MigrationStep,
    _BulkMigrationTask,
    _migrate_component,
    _migrate_container,
    _migrate_node,
    _MigratedNode,
    _MigrationContext,
    bulk_migrate_from_modulestore,
)
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.content_libraries import api as lib_api
from xmodule.contentstore.content import StaticContent
from xmodule.contentstore.django import contentstore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory, LibraryFactory

from .. import api as migrator_api


@ddt.ddt
class TestMigrateFromModulestore(ModuleStoreTestCase):
    """
    Test the bulk_migrate_from_modulestore task
    """

    def setUp(self):
        super().setUp()
        self.user = UserFactory()
        self.organization = OrganizationFactory(short_name="testorg")
        self.lib_key = LibraryLocatorV2.from_string(
            f"lib:{self.organization.short_name}:test-key"
        )
        self.lib_key_2 = LibraryLocatorV2.from_string(
            f"lib:{self.organization.short_name}:test-key-2"
        )
        lib_api.create_library(
            org=self.organization,
            slug=self.lib_key.slug,
            title="Test Library",
        )
        lib_api.create_library(
            org=self.organization,
            slug=self.lib_key_2.slug,
            title="Test Library 2",
        )
        self.library = lib_api.ContentLibrary.objects.get(slug=self.lib_key.slug)
        self.library_2 = lib_api.ContentLibrary.objects.get(slug=self.lib_key_2.slug)
        self.learning_package = self.library.learning_package
        self.learning_package_2 = self.library_2.learning_package
        self.course = CourseFactory(
            org=self.organization.short_name,
            course="TestCourse",
            run="TestRun",
            display_name="Test Course",
        )
        self.course_2 = CourseFactory(
            org=self.organization.short_name,
            course="TestCourse2",
            run="TestRun2",
            display_name="Test Course 2",
        )
        self.legacy_library = LibraryFactory(
            org=self.organization.short_name,
            library="LegacyLibrary",
            display_name="Legacy Library",
        )
        self.legacy_library_2 = LibraryFactory(
            org=self.organization.short_name,
            library="LegacyLibrary2",
            display_name="Legacy Library 2",
        )
        self.collection = Collection.objects.create(
            learning_package=self.learning_package,
            collection_code="test_collection",
            title="Test Collection",
        )
        self.collection2 = Collection.objects.create(
            learning_package=self.learning_package,
            collection_code="test_collection2",
            title="Test Collection 2",
        )

    def tearDown(self):
        # If we're working with Containers in test cases, we need this line:
        Container.reset_cache()
        return super().tearDown()

    def _make_migration_context(self, **kwargs) -> _MigrationContext:
        """
        Builds a _MigrationContext object with default values, overridable with kwargs
        """
        return _MigrationContext(
            **{
                "used_component_keys": set(),
                "used_container_slugs": set(),
                "previous_block_migrations": {},
                "target_package_id": self.learning_package.id,
                "target_library_key": self.library.library_key,
                "source_context_key": self.course.id,
                "content_by_filename": {},
                "composition_level": CompositionLevel.Unit,
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip,
                "preserve_url_slugs": True,
                "created_at": timezone.now(),
                "created_by": self.user.id,
                **kwargs,
            },
        )

    def _get_task_status_fail_message(self, status):
        """
        Helper method to get the failure message from a UserTaskStatus object.
        """
        if status.state == UserTaskStatus.FAILED:
            return UserTaskArtifact.objects.get(status=status, name="Error").text
        return None

    def test_migrate_node_wiki_tag(self):
        """
        Test _migrate_node ignores wiki tags
        """
        wiki_node = etree.fromstring("<wiki />")
        context = self._make_migration_context()

        result = _migrate_node(
            context=context,
            source_node=wiki_node,
        )

        self.assertIsNone(result.source_to_target)  # noqa: PT009
        self.assertEqual(len(result.children), 0)  # noqa: PT009

    def test_migrate_node_course_root(self):
        """
        Test _migrate_node handles course root
        """
        course_node = etree.fromstring(
            '<course url_name="course" display_name="Test Course">'
            '<chapter url_name="chapter1" display_name="Chapter 1" />'
            "</course>"
        )
        context = self._make_migration_context()
        result = _migrate_node(
            context=context,
            source_node=course_node,
        )

        # Course root should not be migrated
        self.assertIsNone(result.source_to_target)  # noqa: PT009
        # But should have children processed
        self.assertEqual(len(result.children), 1)  # noqa: PT009

    def test_migrate_node_library_root(self):
        """
        Test _migrate_node handles library root
        """
        library_node = etree.fromstring(
            '<library url_name="library" display_name="Test Library">'
            '<problem url_name="problem1" display_name="Problem 1" />'
            "</library>"
        )
        context = self._make_migration_context()
        result = _migrate_node(
            context=context,
            source_node=library_node,
        )

        # Library root should not be migrated
        self.assertIsNone(result.source_to_target)  # noqa: PT009
        # But should have children processed
        self.assertEqual(len(result.children), 1)  # noqa: PT009

    @ddt.data(
        ("chapter", CompositionLevel.Unit, None),
        ("sequential", CompositionLevel.Unit, None),
        ("vertical", CompositionLevel.Unit, True),
        ("chapter", CompositionLevel.Section, True),
        ("sequential", CompositionLevel.Section, True),
        ("vertical", CompositionLevel.Section, True),
    )
    @ddt.unpack
    def test_migrate_node_container_composition_level(
        self, tag_name, composition_level, should_migrate
    ):
        """
        Test _migrate_node respects composition level for containers
        """
        container_node = etree.fromstring(
            f'<{tag_name} url_name="test_{tag_name}" display_name="Test {tag_name.title()}" />'
        )
        context = self._make_migration_context(composition_level=composition_level)
        result = _migrate_node(
            context=context,
            source_node=container_node,
        )

        if should_migrate:
            self.assertIsNotNone(result.source_to_target)  # noqa: PT009
            source_key, _, reason = result.source_to_target
            self.assertEqual(source_key.block_type, tag_name)  # noqa: PT009
            self.assertEqual(source_key.block_id, f"test_{tag_name}")  # noqa: PT009
            self.assertIsNone(reason)  # noqa: PT009
        else:
            self.assertIsNone(result.source_to_target)  # noqa: PT009

    def test_migrate_node_without_url_name(self):
        """
        Test _migrate_node handles nodes without url_name
        """
        node_without_url_name = etree.fromstring(
            '<problem display_name="No URL Name" />'
        )
        context = self._make_migration_context()
        result = _migrate_node(
            context=context,
            source_node=node_without_url_name,
        )

        self.assertIsNone(result.source_to_target)  # noqa: PT009
        self.assertEqual(len(result.children), 0)  # noqa: PT009

    def test_migrate_node_with_children_components(self):
        """
        Test _migrate_node handles nodes with children components
        """
        node_without_url_name = etree.fromstring('''
        <library_content display_name="Test lib content" url_name="test_library_content">
        <problem display_name="Test Problem"><multiplechoiceresponse></multiplechoiceresponse></problem>
        <problem display_name="Test Problem2"><multiplechoiceresponse></multiplechoiceresponse></problem>
        </library_content>
        ''')
        context = self._make_migration_context()
        result = _migrate_node(
            context=context,
            source_node=node_without_url_name,
        )

        self.assertEqual(  # noqa: PT009
            result.source_to_target,
            (
                self.course.id.make_usage_key('library_content', 'test_library_content'),
                None,
                'The "library_content" XBlock (ID: "test_library_content") has children, '
                'so it is not supported in content libraries. It has 2 children blocks.',
            ),
        )
        self.assertEqual(len(result.children), 0)  # noqa: PT009

    def test_migrated_node_all_source_to_target_pairs(self):
        """
        Test _MigratedNode.all_source_to_target_pairs traversal
        """
        mock_version1 = Mock(spec=PublishableEntityVersion)
        mock_version2 = Mock(spec=PublishableEntityVersion)
        mock_version3 = Mock(spec=PublishableEntityVersion)

        key1 = self.course.id.make_usage_key("problem", "problem1")
        key2 = self.course.id.make_usage_key("problem", "problem2")
        key3 = self.course.id.make_usage_key("problem", "problem3")

        child_node = _MigratedNode(source_to_target=(key3, mock_version3, None), children=[])
        parent_node = _MigratedNode(
            source_to_target=(key1, mock_version1, None),
            children=[
                _MigratedNode(source_to_target=(key2, mock_version2, None), children=[]),
                child_node,
            ],
        )

        pairs = list(parent_node.all_source_to_target_pairs())

        self.assertEqual(len(pairs), 3)  # noqa: PT009
        self.assertEqual(pairs[0][0], key1)  # noqa: PT009
        self.assertEqual(pairs[1][0], key2)  # noqa: PT009
        self.assertEqual(pairs[2][0], key3)  # noqa: PT009

    def test_bulk_migrate_invalid_sources(self):
        """
        Test bulk_migrate_from_modulestore with invalid source
        """
        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [999999],  # Non-existent source
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.FAILED)  # noqa: PT009
        self.assertEqual(self._get_task_status_fail_message(status), "ModulestoreSource matching query does not exist.")  # noqa: PT009  # pylint: disable=line-too-long

    def test_bulk_migrate_invalid_collection(self):
        """
        Test bulk_migrate_from_modulestore with invalid collection
        """
        source = ModulestoreSource.objects.create(
            key=self.course.id,
        )

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [999999],  # Non-existent collection
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.FAILED)  # noqa: PT009
        self.assertEqual(self._get_task_status_fail_message(status), "Collection matching query does not exist.")  # noqa: PT009  # pylint: disable=line-too-long

    def test_bulk_migration_task_calculate_total_steps(self):
        """
        Test _BulkMigrationTask.calculate_total_steps returns correct count
        """
        total_steps = _BulkMigrationTask.calculate_total_steps({
            "sources_pks": [1, 2, 3, 4],
        })
        expected_steps = len(list(MigrationStep)) - 1 + 6 * 3
        self.assertEqual(total_steps, expected_steps)  # noqa: PT009

    def test_migrate_component_success(self):
        """
        Test _migrate_component successfully creates a new component
        """
        source_key = self.course.id.make_usage_key(
            "problem",
            "Test.Problem-With_Acceptable_Chars"  # ".", "-", and "_" are all legal.
        )
        olx = '<problem display_name="Test Problem"><multiplechoiceresponse></multiplechoiceresponse></problem>'
        context = self._make_migration_context()
        result, reason = _migrate_component(
            context=context,
            source_key=source_key,
            olx=olx,
            title="test_problem"
        )

        self.assertIsNone(reason)  # noqa: PT009
        self.assertIsNotNone(result)  # noqa: PT009
        self.assertIsInstance(result, PublishableEntityVersion)  # noqa: PT009

        self.assertEqual(  # noqa: PT009
            "problem", result.componentversion.component.component_type.name
        )

        # The component is left as a draft; publishing is the caller's responsibility
        # (handled in _import_structure after bulk_draft_changes_for exits).
        self.assertTrue(result.componentversion.component.versioning.has_unpublished_changes)  # noqa: PT009

    def test_migrate_component_failure(self):
        """
        Test _migrate_component fails to import component with children
        """
        source_key = self.course.id.make_usage_key("library_content", "test_library_content")
        olx = '''
        <library_content display_name="Test lib content">
        <problem display_name="Test Problem"><multiplechoiceresponse></multiplechoiceresponse></problem>
        <problem display_name="Test Problem2"><multiplechoiceresponse></multiplechoiceresponse></problem>
        </library_content>
        '''
        context = self._make_migration_context()
        result, reason = _migrate_component(
            context=context,
            source_key=source_key,
            olx=olx,
            title="test_library content"
        )

        self.assertIsNone(result)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            reason,
            'The "library_content" XBlock (ID: "test_library_content") has children,'
            ' so it is not supported in content libraries.',
        )

    def test_migrate_component_with_static_content(self):
        """
        Test _migrate_component with static file content
        """
        source_key = self.course.id.make_usage_key("problem", "test_problem_with_image")
        olx = '<problem display_name="Test Problem"><p>See image: test_image.png</p></problem>'

        media_type = content_api.get_or_create_media_type("image/png")
        test_media = content_api.get_or_create_file_media(
            self.learning_package.id,
            media_type.id,
            data=b"fake_image_data",
            created=timezone.now(),
        )
        content_by_filename = {"test_image.png": test_media.id}
        context = self._make_migration_context(content_by_filename=content_by_filename)
        result, reason = _migrate_component(
            context=context,
            source_key=source_key,
            olx=olx,
            title="test_problem"
        )

        self.assertIsNotNone(result)  # noqa: PT009
        self.assertIsNone(reason)  # noqa: PT009

        component_media = result.componentversion.componentversionmedia_set.filter(
            path="static/test_image.png"
        ).first()
        self.assertIsNotNone(component_media)  # noqa: PT009
        self.assertEqual(component_media.media.id, test_media.id)  # noqa: PT009

    def test_migrate_skip_repeats(self):
        """
        Test that, when requested, the migration will Skip blocks that have previously been migrated

        Tests with both a container and a component
        """
        source = ModulestoreSource.objects.create(key=self.course.id)

        # Create a legacy lib with 2 blocks and migrate it
        source_html = BlockFactory.create(
            category="html",
            display_name="Test HTML for Skip",
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        source_unit = BlockFactory.create(
            category="vertical",
            display_name="Test Unit for Skip",
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,  # arbitrary
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        # Update both blocks, and add a new one. Then migrate again.
        source_html.display_name = "Test HTML for Skip - Source Updated"
        source_html.save()
        self.store.update_item(source_html, self.user.id)
        source_unit.display_name = "Test Unit for Skip - Source Updated"
        source_unit.save()
        self.store.update_item(source_unit, self.user.id)
        source_html_new = BlockFactory.create(
            category="html",
            display_name="Test HTML New",
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,  # <-- important
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        # The first migration's info includes the initial two blocks.
        migration_1, migration_0 = list(migrator_api.get_migrations(source_key=source.key))
        mappings_0 = migrator_api.get_migration_blocks(migration_0.pk)
        assert set(mappings_0) == {source_html.usage_key, source_unit.usage_key}
        assert mappings_0[source_html.usage_key].target_title == "Test HTML for Skip"
        assert mappings_0[source_unit.usage_key].target_title == "Test Unit for Skip"

        # The next migration's info includes the newly-added block,
        # but not the edited blocks, because we chose Skip.
        mappings_1 = migrator_api.get_migration_blocks(migration_1.pk)
        assert set(mappings_1) == {source_html_new.usage_key}
        assert mappings_1[source_html_new.usage_key].target_title == "Test HTML New"

    def test_migrate_component_same_title(self):
        """
        Test a migration with two components of the same title, when updating.

        We expect that both blocks will be migrated to target components with usage keys
        based on the shared title, but disambiguated by a _1 suffix.
        """
        source = ModulestoreSource.objects.create(key=self.course.id)
        source_key_1 = self.course.id.make_usage_key("html", "existing_html_1")
        source_key_2 = self.course.id.make_usage_key("html", "existing_html_2")
        BlockFactory.create(
            category="html",
            display_name="Test HTML Same Title",
            location=source_key_1,
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        BlockFactory.create(
            category="html",
            display_name="Test HTML Same Title",
            location=source_key_2,
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": False,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        migrations = list(migrator_api.get_migrations(source_key=source.key))
        assert len(migrations) == 1
        mappings = migrator_api.get_migration_blocks(migrations[0].pk)
        assert (html_migration_1 := mappings.get(source_key_1))
        assert (block_migration_2 := mappings.get(source_key_2))
        assert html_migration_1.target_title == "Test HTML Same Title"
        assert block_migration_2.target_title == "Test HTML Same Title"
        assert str(html_migration_1.target_key) == "lb:testorg:test-key:html:test-html-same-title"
        assert str(block_migration_2.target_key) == "lb:testorg:test-key:html:test-html-same-title_1"

    def test_migrate_update_repeats(self):
        """
        Test that, when requested, the migration will update blocks that have previously been migrated

        Tests with both a container and a component
        """
        source = ModulestoreSource.objects.create(key=self.course.id)
        source_html = BlockFactory.create(
            category="html",
            display_name="Test HTML for Update",
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        source_unit = BlockFactory.create(
            category="vertical",
            display_name="Test Unit for Update",
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                # (the value of repeat_handling_strategy here doesn't matter for this test)
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        source_html.display_name = "Test HTML for Update - Source Updated"
        source_html.save()
        self.store.update_item(source_html, self.user.id)
        source_unit.display_name = "Test Unit for Update - Source Updated"
        source_unit.save()
        self.store.update_item(source_unit, self.user.id)
        bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "repeat_handling_strategy": RepeatHandlingStrategy.Update.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        migration_1, migration_0 = list(migrator_api.get_migrations(source_key=source.key))
        mappings_0 = migrator_api.get_migration_blocks(migration_0.pk)
        mappings_1 = migrator_api.get_migration_blocks(migration_1.pk)
        assert (html_migration_0 := mappings_0.get(source_html.usage_key))
        assert (unit_migration_0 := mappings_0.get(source_unit.usage_key))
        assert (html_migration_1 := mappings_1.get(source_html.usage_key))
        assert (unit_migration_1 := mappings_1.get(source_unit.usage_key))

        # The targets of both migrations are the same
        assert str(html_migration_0.target_key) == "lb:testorg:test-key:html:Test_HTML_for_Update"
        assert str(html_migration_1.target_key) == "lb:testorg:test-key:html:Test_HTML_for_Update"
        assert html_migration_0.target_entity_pk == html_migration_1.target_entity_pk
        assert str(unit_migration_0.target_key) == "lct:testorg:test-key:unit:Test_Unit_for_Update"
        assert unit_migration_0.target_entity_pk == unit_migration_1.target_entity_pk

        # And because we specified Update, the targets were updated on the 2nd migration
        assert html_migration_0.target_title == "Test HTML for Update"
        assert unit_migration_0.target_title == "Test Unit for Update"
        assert html_migration_1.target_title == "Test HTML for Update - Source Updated"
        assert unit_migration_1.target_title == "Test Unit for Update - Source Updated"
        assert html_migration_0.target_version_num == html_migration_1.target_version_num - 1
        assert unit_migration_0.target_version_num == unit_migration_1.target_version_num - 1

    def test_migrate_component_content_filename_not_in_olx(self):
        """
        Test _migrate_component ignores content files not referenced in OLX
        """
        source_key = self.course.id.make_usage_key(
            "problem", "test_problem_selective_content"
        )
        olx = '<problem display_name="Test Problem"><p>See image: referenced.png</p></problem>'

        media_type = content_api.get_or_create_media_type("image/png")
        referenced_content = content_api.get_or_create_file_media(
            self.learning_package.id,
            media_type.id,
            data=b"referenced_image_data",
            created=timezone.now(),
        )
        unreferenced_content = content_api.get_or_create_file_media(
            self.learning_package.id,
            media_type.id,
            data=b"unreferenced_image_data",
            created=timezone.now(),
        )

        content_by_filename = {
            "referenced.png": referenced_content.id,
            "unreferenced.png": unreferenced_content.id,
        }
        context = self._make_migration_context(
            content_by_filename=content_by_filename,
            repeat_handling_strategy=RepeatHandlingStrategy.Skip,
        )
        result, reason = _migrate_component(
            context=context,
            source_key=source_key,
            olx=olx,
            title="test_problem"
        )

        self.assertIsNotNone(result)  # noqa: PT009
        self.assertIsNone(reason)  # noqa: PT009

        referenced_content_exists = (
            result.componentversion.componentversionmedia_set.filter(
                path="static/referenced.png"
            ).exists()
        )
        unreferenced_content_exists = (
            result.componentversion.componentversionmedia_set.filter(
                path="static/unreferenced.png"
            ).exists()
        )

        self.assertTrue(referenced_content_exists)  # noqa: PT009
        self.assertFalse(unreferenced_content_exists)  # noqa: PT009

    def test_migrate_component_library_source_key(self):
        """
        Test _migrate_component with library source key
        """
        library_key = LibraryLocator(org="TestOrg", library="TestLibrary")
        source_key = library_key.make_usage_key("problem", "library_problem")
        olx = '<problem display_name="Library Problem"><multiplechoiceresponse></multiplechoiceresponse></problem>'
        context = self._make_migration_context()
        result, reason = _migrate_component(
            context=context,
            source_key=source_key,
            olx=olx,
            title="library_problem"
        )

        self.assertIsNotNone(result)  # noqa: PT009
        self.assertIsNone(reason)  # noqa: PT009

        self.assertEqual(  # noqa: PT009
            "problem", result.componentversion.component.component_type.name
        )

    def test_migrate_container_creates_new_container(self):
        """
        Test _migrate_container creates a new container when none exists
        """
        source_key = self.course.id.make_usage_key("vertical", "test_vertical")

        child_component_1 = content_api.create_component(
            self.learning_package.id,
            component_type=content_api.get_or_create_component_type(
                "xblock.v1", "problem"
            ),
            component_code="child_problem_1",
            created=timezone.now(),
            created_by=self.user.id,
        )
        child_version_1 = content_api.create_next_component_version(
            child_component_1.id,
            media_to_replace={},
            created=timezone.now(),
            created_by=self.user.id,
        )

        child_component_2 = content_api.create_component(
            self.learning_package.id,
            component_type=content_api.get_or_create_component_type(
                "xblock.v1", "html"
            ),
            component_code="child_html_1",
            created=timezone.now(),
            created_by=self.user.id,
        )
        child_version_2 = content_api.create_next_component_version(
            child_component_2.id,
            media_to_replace={},
            created=timezone.now(),
            created_by=self.user.id,
        )

        children = [
            child_version_1.publishable_entity_version,
            child_version_2.publishable_entity_version,
        ]
        context = self._make_migration_context(repeat_handling_strategy=RepeatHandlingStrategy.Skip)

        result, reason = _migrate_container(
            context=context,
            source_key=source_key,
            container_cls=Unit,
            title="Test Vertical",
            children=children,
        )

        self.assertIsNone(reason)  # noqa: PT009
        self.assertIsInstance(result, PublishableEntityVersion)  # noqa: PT009

        container_version = result.containerversion
        self.assertEqual(container_version.title, "Test Vertical")  # noqa: PT009

        entity_rows = container_version.entity_list.entitylistrow_set.all()
        self.assertEqual(len(entity_rows), 2)  # noqa: PT009

        child_entity_ids = {row.entity_id for row in entity_rows}
        expected_entity_ids = {child.entity_id for child in children}
        self.assertEqual(child_entity_ids, expected_entity_ids)  # noqa: PT009

    def test_migrate_container_different_container_types(self):
        """
        Test _migrate_container works with different container types
        """
        container_types = [
            (Unit, "vertical"),
            (Subsection, "sequential"),
            (Section, "chapter"),
        ]
        context = self._make_migration_context(repeat_handling_strategy=RepeatHandlingStrategy.Skip)

        for container_cls, block_type in container_types:
            with self.subTest(container_cls=container_cls, block_type=block_type):
                source_key = self.course.id.make_usage_key(
                    block_type, f"test_{block_type}"
                )

                result, reason = _migrate_container(
                    context=context,
                    source_key=source_key,
                    container_cls=container_cls,
                    title=f"Test {block_type.title()}",
                    children=[],
                )

                self.assertIsNone(reason)  # noqa: PT009
                self.assertIsNotNone(result)  # noqa: PT009

                container_version = result.containerversion
                self.assertEqual(container_version.title, f"Test {block_type.title()}")  # noqa: PT009
                # The container is left as a draft; publishing is the caller's
                # responsibility (handled in _import_structure after bulk_draft_changes_for exits).
                self.assertTrue(content_api.contains_unpublished_changes(container_version.container.id))  # noqa: PT009  # pylint: disable=line-too-long

    def test_migrate_container_same_title(self):
        """
        Test a migration with two containers of the same title and preserve_url_slugs=False

        We expect that both units will be migrated to target units with container keys
        based on the shared title, but disambiguated by a _1 suffix.
        """
        source = ModulestoreSource.objects.create(key=self.course.id)
        source_key_1 = self.course.id.make_usage_key("vertical", "existing_unit_1")
        source_key_2 = self.course.id.make_usage_key("vertical", "existing_unit_2")
        BlockFactory.create(
            category="vertical",
            display_name="Test Unit Same Title",
            location=source_key_1,
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        BlockFactory.create(
            category="html",
            display_name="Test Unit Same Title",
            location=source_key_2,
            parent_location=self.course.usage_key,
            user_id=self.user.id,
            publish_item=False
        )
        bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": False,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        (migration,) = list(migrator_api.get_migrations(source_key=source.key))
        mappings = migrator_api.get_migration_blocks(migration.pk)
        assert (html_migration_1 := mappings.get(source_key_1))
        assert (block_migration_2 := mappings.get(source_key_2))
        assert html_migration_1.target_title == "Test Unit Same Title"
        assert block_migration_2.target_title == "Test Unit Same Title"
        assert str(html_migration_1.target_key) == "lct:testorg:test-key:unit:test-unit-same-title"
        assert str(block_migration_2.target_key) == "lct:testorg:test-key:unit:test-unit-same-title_1"

    def test_migrate_container_with_library_source_key(self):
        """
        Test _migrate_container with library source key
        """
        library_key = LibraryLocator(org="TestOrg", library="TestLibrary")
        source_key = library_key.make_usage_key("vertical", "library_vertical")
        context = self._make_migration_context(repeat_handling_strategy=RepeatHandlingStrategy.Skip)

        result, _ = _migrate_container(
            context=context,
            source_key=source_key,
            container_cls=Unit,
            title="Library Vertical",
            children=[],
        )

        self.assertIsNotNone(result)  # noqa: PT009

        container_version = result.containerversion
        self.assertEqual(container_version.title, "Library Vertical")  # noqa: PT009

    def test_migrate_container_empty_children_list(self):
        """
        Test _migrate_container handles empty children list
        """
        source_key = self.course.id.make_usage_key("vertical", "empty_vertical")
        context = self._make_migration_context(repeat_handling_strategy=RepeatHandlingStrategy.Skip)
        result, reason = _migrate_container(
            context=context,
            source_key=source_key,
            container_cls=Unit,
            title="Empty Vertical",
            children=[],
        )

        self.assertIsNone(reason)  # noqa: PT009
        self.assertIsNotNone(result)  # noqa: PT009

        container_version = result.containerversion
        self.assertEqual(container_version.entity_list.entitylistrow_set.count(), 0)  # noqa: PT009

    def test_migrate_container_preserves_child_order(self):
        """
        Test _migrate_container preserves the order of children
        """
        source_key = self.course.id.make_usage_key("vertical", "ordered_vertical")
        context = self._make_migration_context(repeat_handling_strategy=RepeatHandlingStrategy.Skip)
        children = []
        for i in range(3):
            child_component = content_api.create_component(
                self.learning_package.id,
                component_type=content_api.get_or_create_component_type(
                    "xblock.v1", "problem"
                ),
                component_code=f"child_problem_{i}",
                created=timezone.now(),
                created_by=self.user.id,
            )
            child_version = content_api.create_next_component_version(
                child_component.id,
                media_to_replace={},
                created=timezone.now(),
                created_by=self.user.id,
            )
            children.append(child_version.publishable_entity_version)

        result, _ = _migrate_container(
            context=context,
            source_key=source_key,
            container_cls=Unit,
            title="Ordered Vertical",
            children=children,
        )

        container_version = result.containerversion
        entity_rows = list(
            container_version.entity_list.entitylistrow_set.order_by("order_num")
        )

        self.assertEqual(len(entity_rows), 3)  # noqa: PT009
        for i, (expected_child, actual_row) in enumerate(zip(children, entity_rows)):  # noqa: B007, B905
            self.assertEqual(expected_child.entity_id, actual_row.entity_id)  # noqa: PT009

    def test_migrate_container_with_mixed_child_types(self):
        """
        Test _migrate_container with children of different component types
        """
        source_key = self.course.id.make_usage_key("vertical", "mixed_vertical")

        problem_component = content_api.create_component(
            self.learning_package.id,
            component_type=content_api.get_or_create_component_type(
                "xblock.v1", "problem"
            ),
            component_code="mixed_problem",
            created=timezone.now(),
            created_by=self.user.id,
        )
        problem_version = content_api.create_next_component_version(
            problem_component.id,
            media_to_replace={},
            created=timezone.now(),
            created_by=self.user.id,
        )

        html_component = content_api.create_component(
            self.learning_package.id,
            component_type=content_api.get_or_create_component_type(
                "xblock.v1", "html"
            ),
            component_code="mixed_html",
            created=timezone.now(),
            created_by=self.user.id,
        )
        html_version = content_api.create_next_component_version(
            html_component.id,
            media_to_replace={},
            created=timezone.now(),
            created_by=self.user.id,
        )

        video_component = content_api.create_component(
            self.learning_package.id,
            component_type=content_api.get_or_create_component_type(
                "xblock.v1", "video"
            ),
            component_code="mixed_video",
            created=timezone.now(),
            created_by=self.user.id,
        )
        video_version = content_api.create_next_component_version(
            video_component.id,
            media_to_replace={},
            created=timezone.now(),
            created_by=self.user.id,
        )

        children = [
            problem_version.publishable_entity_version,
            html_version.publishable_entity_version,
            video_version.publishable_entity_version,
        ]
        context = self._make_migration_context(repeat_handling_strategy=RepeatHandlingStrategy.Skip)
        result, _ = _migrate_container(
            context=context,
            source_key=source_key,
            container_cls=Unit,
            title="Mixed Content Vertical",
            children=children,
        )

        self.assertIsNotNone(result)  # noqa: PT009

        container_version = result.containerversion
        self.assertEqual(container_version.entity_list.entitylistrow_set.count(), 3)  # noqa: PT009

        child_entity_ids = set(
            container_version.entity_list.entitylistrow_set.values_list(
                "entity_id", flat=True
            )
        )
        expected_entity_ids = {child.entity_id for child in children}
        self.assertEqual(child_entity_ids, expected_entity_ids)  # noqa: PT009

    def test_bulk_migrate_success_courses(self):
        """
        Test successful bulk migration from courses to library
        """
        source_1 = ModulestoreSource.objects.create(key=self.course.id)
        source_2 = ModulestoreSource.objects.create(key=self.course_2.id)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source_1.id, source_2.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id, self.collection2.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source_1.id, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009

        migration_2 = ModulestoreMigration.objects.get(
            source=source_2.id, target=self.learning_package
        )
        self.assertEqual(migration_2.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration_2.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009

    def test_migrate_from_modulestore_success_legacy_library(self):
        """
        Test successful migration from legacy library to V2 library
        """
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009

    def test_bulk_migrate_success_legacy_libraries(self):
        """
        Test successful bulk migration from legacy libraries to V2 library
        """
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)
        source_2 = ModulestoreSource.objects.create(key=self.legacy_library_2.location.library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id, source_2.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id, self.collection2.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009

        migration_2 = ModulestoreMigration.objects.get(
            source=source_2, target=self.learning_package
        )
        self.assertEqual(migration_2.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration_2.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009

    def test_bulk_migrate_create_collections(self):
        """
        Test successful bulk migration from legacy libraries to V2 library with create collections
        """
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)
        source_2 = ModulestoreSource.objects.create(key=self.legacy_library_2.location.library_key)
        source_3 = ModulestoreSource.objects.create(key=self.course.id)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id, source_2.id, source_3.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009
        self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009
        self.assertIn(  # noqa: PT009
            "This collection contains content migrated from a legacy library on:",
            migration.target_collection.description,
        )

        migration_2 = ModulestoreMigration.objects.get(
            source=source_2, target=self.learning_package
        )
        self.assertEqual(migration_2.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration_2.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009
        self.assertEqual(migration_2.target_collection.title, self.legacy_library_2.display_name)  # noqa: PT009
        self.assertIn(  # noqa: PT009
            "This collection contains content migrated from a legacy library on:",
            migration_2.target_collection.description,
        )

        migration_3 = ModulestoreMigration.objects.get(
            source=source_3, target=self.learning_package
        )
        self.assertEqual(migration_3.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration_3.repeat_handling_strategy, RepeatHandlingStrategy.Skip.value)  # noqa: PT009
        self.assertEqual(migration_3.target_collection.title, self.course.display_name)  # noqa: PT009
        self.assertIn(  # noqa: PT009
            f"This collection contains content imported from the course {self.course.display_name} on:",
            migration_3.target_collection.description,
        )

    @ddt.data(
        RepeatHandlingStrategy.Skip,
        RepeatHandlingStrategy.Update,
    )
    def test_bulk_migrate_use_previous_collection_on_skip_and_update(self, repeat_handling_strategy):
        """
        Test successful bulk migration from legacy libraries to V2 library using previous collection
        """
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": repeat_handling_strategy.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, repeat_handling_strategy.value)  # noqa: PT009
        self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009

        # Migrate again and check that the migration uses the previos collection
        previous_collection = migration.target_collection

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": repeat_handling_strategy.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migrations = ModulestoreMigration.objects.filter(
            source=source, target=self.learning_package
        )
        for migration in migrations:
            self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
            self.assertEqual(migration.repeat_handling_strategy, repeat_handling_strategy.value)  # noqa: PT009
            self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009
            self.assertEqual(migration.target_collection.id, previous_collection.id)  # noqa: PT009

    @ddt.data(
        RepeatHandlingStrategy.Skip,
        RepeatHandlingStrategy.Update,
    )
    def test_bulk_migrate_create_collection_in_different_learning_packages(self, repeat_handling_strategy):
        """
        Test successful bulk migration from legacy libraries to different V2 libraries
        """
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": repeat_handling_strategy.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, repeat_handling_strategy.value)  # noqa: PT009
        self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009

        # Migrate again in other V2 library, verify that the collections are different
        previous_collection = migration.target_collection

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key_2),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": repeat_handling_strategy.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, repeat_handling_strategy.value)  # noqa: PT009
        self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009
        self.assertEqual(migration.target_collection.id, previous_collection.id)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package_2
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, repeat_handling_strategy.value)  # noqa: PT009
        self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009
        self.assertNotEqual(migration.target_collection.id, previous_collection.id)  # noqa: PT009

    def test_bulk_migrate_create_a_new_collection_on_fork(self):
        """
        Test successful bulk migration from legacy libraries to V2 library using previous collection
        """
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": RepeatHandlingStrategy.Fork.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migration.repeat_handling_strategy, RepeatHandlingStrategy.Fork.value)  # noqa: PT009
        self.assertEqual(migration.target_collection.title, self.legacy_library.display_name)  # noqa: PT009
        previous_collection = migration.target_collection

        # Migrate again and check that it creates a new collection
        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [],
                "create_collections": True,
                "repeat_handling_strategy": RepeatHandlingStrategy.Fork.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )
        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migrations = ModulestoreMigration.objects.filter(
            source=source, target=self.learning_package
        )

        # First migration
        self.assertEqual(migrations[0].composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migrations[0].repeat_handling_strategy, RepeatHandlingStrategy.Fork.value)  # noqa: PT009
        self.assertEqual(migrations[0].target_collection.title, self.legacy_library.display_name)  # noqa: PT009
        self.assertEqual(migrations[0].target_collection.id, previous_collection.id)  # noqa: PT009

        # Second migration
        self.assertEqual(migrations[1].composition_level, CompositionLevel.Unit.value)  # noqa: PT009
        self.assertEqual(migrations[1].repeat_handling_strategy, RepeatHandlingStrategy.Fork.value)  # noqa: PT009
        self.assertEqual(migrations[1].target_collection.title, f"{self.legacy_library.display_name}_1")  # noqa: PT009
        self.assertNotEqual(migrations[1].target_collection.id, previous_collection.id)  # noqa: PT009

    def test_bulk_migrate_invalid_source_key_type(self):
        """
        Test bulk migration with invalid source key type
        """
        invalid_key = LibraryLocatorV2.from_string("lib:testorg:invalid")
        source = ModulestoreSource.objects.create(key=invalid_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.FAILED)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            self._get_task_status_fail_message(status),
            f"Not a valid source context key: {invalid_key}. Source key must reference a course or a legacy library."
        )

    def test_migrate_component_with_fake_block_type(self):
        """
        Test _migrate_component with with_fake_block_type
        """
        source_key = self.course.id.make_usage_key("fake_block", "test_fake_block")
        olx = '<fake_block display_name="Test fake_block"></fake_block>'
        context = _MigrationContext(
            used_component_keys=set(),
            used_container_slugs=set(),
            previous_block_migrations={},
            target_package_id=self.learning_package.id,
            target_library_key=self.library.library_key,
            source_context_key=self.course.id,
            content_by_filename={},
            composition_level=CompositionLevel.Unit,
            repeat_handling_strategy=RepeatHandlingStrategy.Skip,
            preserve_url_slugs=True,
            created_at=timezone.now(),
            created_by=self.user.id,
        )

        result, reason = _migrate_component(
            context=context,
            source_key=source_key,
            olx=olx,
            title="test"
        )

        self.assertIsNone(result)  # noqa: PT009
        self.assertEqual(reason, "Invalid block type: fake_block")  # noqa: PT009

    def test_bulk_migrate_nonexistent_modulestore_item(self):
        """
        Test bulk migration when modulestore item doesn't exist
        """
        nonexistent_course_key = CourseKey.from_string(
            "course-v1:NonExistent+Course+Run"
        )
        source = ModulestoreSource.objects.create(key=nonexistent_course_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        self.assertEqual(status.state, UserTaskStatus.FAILED)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            self._get_task_status_fail_message(status),
            "Failed to load source item 'block-v1:NonExistent+Course+Run+type@course+block@course' "
            "from ModuleStore: course-v1:NonExistent+Course+Run+branch@draft-branch"
        )

    def test_bulk_migrate_nonexistent_library(self):
        """
        Test migration from legacy library fails when modulestore content doesn't exist
        """
        library_key = LibraryLocator(org="TestOrg", library="TestLibrary")

        source = ModulestoreSource.objects.create(key=library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [None],
                "repeat_handling_strategy": RepeatHandlingStrategy.Update.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Section.value,
                "forward_source_to_target": True,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)

        # Should fail at loading step since we don't have real modulestore content
        self.assertEqual(status.state, UserTaskStatus.FAILED)  # noqa: PT009
        self.assertEqual(  # noqa: PT009
            self._get_task_status_fail_message(status),
            "Failed to load source item 'lib-block-v1:TestOrg+TestLibrary+type@library+block@library' "
            "from ModuleStore: library-v1:TestOrg+TestLibrary+branch@library"
        )

    def test_bulk_migrate_from_modulestore_task_status_progression(self):
        """Test that task status progresses through expected steps"""
        source = ModulestoreSource.objects.create(key=self.course.id)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)

        # Should either succeed or fail, but should have progressed past validation
        self.assertIn(status.state, [UserTaskStatus.SUCCEEDED, UserTaskStatus.FAILED])  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertEqual(migration.task_status, status)  # noqa: PT009

    def test_bulk_migrate_multiple_users_no_interference(self):
        """
        Test that migrations by different users don't interfere with each other
        """
        source = ModulestoreSource.objects.create(key=self.course.id)
        other_user = UserFactory()

        task1 = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        task2 = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": other_user.id,
                "sources_pks": [source.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status1 = UserTaskStatus.objects.get(task_id=task1.id)
        status2 = UserTaskStatus.objects.get(task_id=task2.id)

        self.assertEqual(status1.user, self.user)  # noqa: PT009
        self.assertEqual(status2.user, other_user)  # noqa: PT009

        # The first task should not be cancelled since it's from a different user
        self.assertNotEqual(status1.state, UserTaskStatus.CANCELED)  # noqa: PT009

    @patch("cms.djangoapps.modulestore_migrator.tasks._import_assets")
    def test_bulk_migrate_fails_on_import(self, mock_import_assets):
        """
        Test failed bulk migration from legacy libraries to V2 library
        """
        mock_import_assets.side_effect = Exception("Simulated import error")
        source = ModulestoreSource.objects.create(key=self.legacy_library.location.library_key)
        source_2 = ModulestoreSource.objects.create(key=self.legacy_library_2.location.library_key)

        task = bulk_migrate_from_modulestore.apply_async(
            kwargs={
                "user_id": self.user.id,
                "sources_pks": [source.id, source_2.id],
                "target_library_key": str(self.lib_key),
                "target_collection_pks": [self.collection.id, self.collection2.id],
                "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                "preserve_url_slugs": True,
                "composition_level": CompositionLevel.Unit.value,
                "forward_source_to_target": False,
            }
        )

        status = UserTaskStatus.objects.get(task_id=task.id)
        # The task is successful because the entire bulk migration ends successfully.
        # When a legacy library fails to import, it is marked as failed but continues to the next one.
        self.assertEqual(status.state, UserTaskStatus.SUCCEEDED)  # noqa: PT009

        migration = ModulestoreMigration.objects.get(
            source=source, target=self.learning_package
        )
        self.assertTrue(migration.is_failed)  # noqa: PT009

        migration_2 = ModulestoreMigration.objects.get(
            source=source_2, target=self.learning_package
        )
        self.assertTrue(migration_2.is_failed)  # noqa: PT009

    @ddt.data(True, False)
    def test_bulk_migrate_course_with_large_static_asset(self, fits_in_library):
        """
        A static asset too big to be copied into staged content is still imported into the library,
        unless it is over the library's file size limit, in which case only that asset is skipped.
        """
        size = 10 * 1024 * 1024 + 1
        asset_key = self.course.id.make_asset_key("asset", "big.mp3")
        contentstore().save(StaticContent(asset_key, "big.mp3", "audio/mpeg", b"x" * size))
        chapter = BlockFactory(parent=self.course, category="chapter")
        sequential = BlockFactory(parent=chapter, category="sequential")
        vertical = BlockFactory(parent=sequential, category="vertical")
        BlockFactory(parent=vertical, category="html", data='<audio src="/static/big.mp3"></audio>')
        source = ModulestoreSource.objects.create(key=self.course.id)

        with patch.object(Media, "MAX_FILE_SIZE", size if fits_in_library else size - 1):
            bulk_migrate_from_modulestore.apply_async(
                kwargs={
                    "user_id": self.user.id,
                    "sources_pks": [source.id],
                    "target_library_key": str(self.lib_key),
                    "target_collection_pks": [],
                    "repeat_handling_strategy": RepeatHandlingStrategy.Skip.value,
                    "preserve_url_slugs": True,
                    "composition_level": CompositionLevel.Unit.value,
                    "forward_source_to_target": False,
                }
            )

        migration = ModulestoreMigration.objects.get(source=source, target=self.learning_package)
        assert not migration.is_failed
        assert "html" in {bm.source.key.block_type for bm in migration.block_migrations.all()}
        assert ComponentVersionMedia.objects.filter(
            path="static/big.mp3", media__learning_package=self.learning_package, media__size=size,
        ).exists() == fits_in_library
