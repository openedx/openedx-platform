"""
Unit tests for the vertical block.
"""

from unittest.mock import patch
from urllib.parse import quote

import ddt
from django.urls import reverse
from edx_toggles.toggles.testutils import override_waffle_flag
from openedx_authz.authz import COURSE_ADMIN, COURSE_AUDITOR, COURSE_EDITOR, COURSE_STAFF
from rest_framework import status
from xblock.core import XBlock
from xblock.utils.studio_editable import NestedXBlockSpec, StudioContainerWithNestedXBlocksMixin
from xblock.validation import ValidationMessage

from cms.djangoapps.contentstore.tests.utils import CourseTestCase
from common.djangoapps.student.roles import CourseStaffRole
from common.djangoapps.student.tests.factories import UserFactory
from openedx.core.djangoapps.authz.tests.mixins import CourseAuthoringAuthzTestMixin
from openedx.core.djangoapps.content_libraries.tests import ContentLibrariesRestApiTest
from openedx.core.djangoapps.content_tagging.toggles import DISABLE_TAGGING_FEATURE
from xmodule.modulestore import ModuleStoreEnum  # pylint: disable=wrong-import-order
from xmodule.modulestore.django import modulestore  # pylint: disable=wrong-import-order
from xmodule.modulestore.tests.factories import BlockFactory  # pylint: disable=wrong-import-order
from xmodule.partitions.partitions import ENROLLMENT_TRACK_PARTITION_ID, Group, UserPartition


class TestNestedContainerBlock(StudioContainerWithNestedXBlocksMixin, XBlock):
    """
    Test-only XBlock that simulates a third-party container (e.g. Problem Builder)
    which restricts and annotates its allowed child types via allowed_nested_blocks.

    Third-party container XBlocks often declare child types that are not part of the
    standard course-wide component_templates (e.g. "Ranged Value Slider"). If the
    backend simply filtered the course-wide list, those custom types would be silently
    dropped and authors would have no way to add them in Studio. This block lets us
    verify that the API builds component_templates from the spec instead, and correctly
    surfaces single_instance/disabled/disabled_reason so the MFE can disable buttons
    and show tooltips.
    """
    CATEGORY = 'nested-container-test'
    STUDIO_LABEL = 'Nested Container Test'

    @property
    def allowed_nested_blocks(self):
        return [
            NestedXBlockSpec(None, category='html', label='HTML', single_instance=True),
            NestedXBlockSpec(None, category='video', label='Video', disabled=True, disabled_reason='Not available'),
        ]



class BaseXBlockContainer(CourseTestCase, ContentLibrariesRestApiTest):
    """
    Base xBlock container handler.

    Contains common function for processing course xblocks.
    """

    view_name = None

    def setUp(self):
        super().setUp()
        self.store = modulestore()
        self.setup_xblock()

    def setup_xblock(self):
        """
        Set up XBlock objects for testing purposes.

        This method creates XBlock objects representing a course structure with chapters,
        sequentials, verticals and others.
        """
        self.lib = self._create_library(
            slug="containers",
            title="Container Test Library",
            description="Units and more",
        )
        self.unit = self._create_container(self.lib["id"], "unit", display_name="Unit", slug=None)
        self.html_block = self._add_block_to_library(self.lib["id"], "html", "Html1", can_stand_alone=False)
        self._set_library_block_olx(
            self.html_block["id"],
            '<html display_name="Html1">updated content upstream 1</html>'
        )
        # Set version of html to 2
        self._publish_library_block(self.html_block["id"])

        self.chapter = self.create_block(
            parent=self.course.location,
            category="chapter",
            display_name="Week 1",
        )

        self.sequential = self.create_block(
            parent=self.chapter.location,
            category="sequential",
            display_name="Lesson 1",
        )

        self.vertical = self.create_block(
            self.sequential.location,
            "vertical",
            "Unit",
            upstream=self.unit["id"],
            upstream_version=1,
        )

        self.html_unit_first = self.create_block(
            parent=self.vertical.location,
            category="html",
            display_name="Html Content 1",
        )

        self.html_unit_second = self.create_block(
            parent=self.vertical.location,
            category="html",
            display_name="Html Content 2",
            upstream=self.html_block["id"],
            upstream_version=1,
        )

    def create_block(self, parent, category, display_name, **kwargs):
        """
        Creates a block without publishing it.
        """
        return BlockFactory.create(
            parent_location=parent,
            category=category,
            display_name=display_name,
            modulestore=self.store,
            publish_item=False,
            user_id=self.user.id,
            **kwargs,
        )

    def get_reverse_url(self, location):
        """
        Creates url to current view api name
        """
        return reverse(
            f"cms.djangoapps.contentstore:v1:{self.view_name}",
            kwargs={"usage_key_string": location},
        )

    def publish_item(self, store, item_location):
        """
        Publish the item at the given location
        """
        with store.branch_setting(ModuleStoreEnum.Branch.draft_preferred):
            store.publish(item_location, ModuleStoreEnum.UserID.test)

    def set_group_access(self, xblock, value):
        """
        Sets group_access to specified value and calls update_item to persist the change.
        """
        xblock.group_access = value
        self.store.update_item(xblock, self.user.id)


class ContainerHandlerViewTest(BaseXBlockContainer):
    """
    Unit tests for the ContainerHandlerView.
    """

    view_name = "container_handler"

    def test_success_response(self):
        """
        Check that endpoint is valid and success response.
        """
        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009

    def test_ancestor_xblocks_response(self):
        """
        Check if the ancestor_xblocks are returned as expected.
        """
        course_key_str = str(self.course.id)
        chapter_usage_key = str(self.chapter.location)
        sequential_usage_key = str(self.sequential.location)

        # URL encode the usage keys for the URLs
        chapter_encoded = quote(chapter_usage_key, safe='')
        sequential_encoded = quote(sequential_usage_key, safe='')

        expected_ancestor_xblocks = [
            {
                'children': [
                    {
                        'url': f'/course/{course_key_str}?show={chapter_encoded}',
                        'display_name': 'Week 1',
                        'usage_key': chapter_usage_key,
                    }
                ],
                'title': 'Week 1',
                'is_last': False,
            },
            {
                'children': [
                    {
                        'url': f'/course/{course_key_str}?show={sequential_encoded}',
                        'display_name': 'Lesson 1',
                        'usage_key': sequential_usage_key,
                    }
                ],
                'title': 'Lesson 1',
                'is_last': True,
            }
        ]

        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)
        response_ancestor_xblocks = response.json().get("ancestor_xblocks", [])

        def sort_key(block):
            return block.get("title", "")

        self.assertEqual(  # noqa: PT009
            sorted(response_ancestor_xblocks, key=sort_key),
            sorted(expected_ancestor_xblocks, key=sort_key)
        )

    def test_not_valid_usage_key_string(self):
        """
        Check that invalid 'usage_key_string' raises Http404.
        """
        usage_key_string = (
            "i4x://InvalidOrg/InvalidCourse/vertical/static/InvalidContent"
        )
        url = self.get_reverse_url(usage_key_string)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)  # noqa: PT009

    def _all_templates(self, response):
        """Return a flat list of all template dicts from a component_templates response."""
        return [
            template
            for group in response.json().get('component_templates', [])
            for template in group.get('templates', [])
        ]

    @XBlock.register_temp_plugin(TestNestedContainerBlock, identifier='nested-container-test')
    def test_component_templates_for_mixin_xblock(self):
        """
        Test for containers implementing StudioContainerWithNestedXBlocksMixin.
        """
        container = self.create_block(self.vertical.location, 'nested-container-test', 'Test Container')
        response = self.client.get(self.get_reverse_url(container.location))

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        component_templates = response.json().get('component_templates', [])

        # Each spec maps to its own top-level group.
        group_types = {group['type'] for group in component_templates}
        self.assertEqual(group_types, {'html', 'video'})  # noqa: PT009
        self.assertNotIn('advanced', group_types)  # noqa: PT009

        # Each group carries exactly one template whose category matches the group type.
        all_templates = self._all_templates(response)
        self.assertEqual({t['category'] for t in all_templates}, {'html', 'video'})  # noqa: PT009

        html_template = next(t for t in all_templates if t['category'] == 'html')
        self.assertTrue(html_template.get('single_instance'))  # noqa: PT009

        video_template = next(t for t in all_templates if t['category'] == 'video')
        self.assertTrue(video_template.get('disabled'))  # noqa: PT009
        self.assertEqual(video_template.get('disabled_reason'), 'Not available')  # noqa: PT009

    def test_component_templates_for_non_mixin_xblock(self):
        """
        Test for containers do not implementing StudioContainerWithNestedXBlocksMixin.
        """
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        group_types = {group['type'] for group in response.json().get('component_templates', [])}
        self.assertIn('html', group_types)  # noqa: PT009
        self.assertIn('problem', group_types)  # noqa: PT009
        self.assertIn('video', group_types)  # noqa: PT009


@ddt.ddt
class ContainerHandlerViewAuthzTest(CourseAuthoringAuthzTestMixin, BaseXBlockContainer):
    """
    Regression test for openedx-authz#384: ContainerHandlerView (the endpoint the
    Authoring MFE's unit page calls to render a unit) required legacy write access
    via _get_item_in_course(), so AuthZ-native roles with no legacy equivalent
    (course_auditor, course_editor) got a 403 despite holding COURSES_VIEW_COURSE.
    """

    view_name = "container_handler"

    @ddt.data(
        COURSE_STAFF.external_key,
        COURSE_ADMIN.external_key,
        COURSE_AUDITOR.external_key,
        COURSE_EDITOR.external_key,
    )
    def test_course_roles_can_view_unit_container(self, role_key):
        role_user = UserFactory(password=self.password)
        self.add_user_to_role_in_course(role_user, role_key, self.course.id)

        self.client.login(username=role_user.username, password=self.password)
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_200_OK

    def test_unauthorized_user_gets_permission_denied(self):
        self.client.login(username=self.unauthorized_user.username, password=self.password)
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_403_FORBIDDEN


@ddt.ddt
class ContainerChildrenViewAuthzTest(CourseAuthoringAuthzTestMixin, BaseXBlockContainer):
    """
    Regression tests for ContainerChildrenView, which did not check course
    access, so any authenticated user could list a container's children.
    """

    view_name = "container_children"

    @ddt.data(
        COURSE_STAFF.external_key,
        COURSE_ADMIN.external_key,
        COURSE_AUDITOR.external_key,
        COURSE_EDITOR.external_key,
    )
    def test_course_roles_can_view_children(self, role_key):
        """
        Users holding any course role with view access can list the container's children.
        """
        role_user = UserFactory(password=self.password)
        self.add_user_to_role_in_course(role_user, role_key, self.course.id)

        self.client.login(username=role_user.username, password=self.password)
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_200_OK

    def test_unauthorized_user_gets_permission_denied(self):
        """
        An authenticated user with no access to the course receives a 403.
        """
        self.client.login(username=self.unauthorized_user.username, password=self.password)
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_permission_check_runs_before_get_xblock(self):
        """
        The permission check runs before get_xblock, which may create course_info blocks on GET.
        """
        self.client.login(username=self.unauthorized_user.username, password=self.password)
        with patch("cms.djangoapps.contentstore.rest_api.v1.views.course_index.get_xblock") as mock_get_xblock:
            response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_get_xblock.assert_not_called()

    def test_user_without_role_then_added_can_access(self):
        """
        A user denied access gets a 200 once they are assigned a course role.
        """
        self.client.login(username=self.unauthorized_user.username, password=self.password)
        url = self.get_reverse_url(self.vertical.location)
        assert self.client.get(url).status_code == status.HTTP_403_FORBIDDEN

        self.add_user_to_role_in_course(self.unauthorized_user, COURSE_EDITOR.external_key, self.course.id)

        assert self.client.get(url).status_code == status.HTTP_200_OK

    def test_user_without_role_gets_403_when_authz_disabled(self):
        """
        With AuthZ disabled, a user without legacy read access receives a 403.
        """
        self.set_authz_enabled(False)

        self.client.login(username=self.unauthorized_user.username, password=self.password)
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_legacy_course_staff_can_view_children_when_authz_disabled(self):
        """
        With AuthZ disabled, legacy course staff can list the container's children.
        """
        self.set_authz_enabled(False)
        course_staff = UserFactory(password=self.password)
        CourseStaffRole(self.course.id).add_users(course_staff)

        self.client.login(username=course_staff.username, password=self.password)
        response = self.client.get(self.get_reverse_url(self.vertical.location))

        assert response.status_code == status.HTTP_200_OK


class ContainerVerticalViewTest(BaseXBlockContainer):
    """
    Unit tests for the ContainerVerticalViewTest.
    """

    view_name = "container_children"

    def test_success_response(self):
        """
        Check that endpoint returns valid response data.
        """
        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        data = response.json()
        self.assertEqual(len(data["children"]), 2)  # noqa: PT009
        self.assertFalse(data["is_published"])  # noqa: PT009
        self.assertTrue(data["can_paste_component"])  # noqa: PT009
        self.assertEqual(data["display_name"], "Unit")  # noqa: PT009
        self.assertEqual(data["upstream_ready_to_sync_children_info"], [])  # noqa: PT009

    def test_success_response_with_upstream_info(self):
        """
        Check that endpoint returns valid response data using `get_upstream_info` query param
        """
        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(f"{url}?get_upstream_info=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # noqa: PT009
        data = response.json()
        self.assertEqual(len(data["children"]), 2)  # noqa: PT009
        self.assertFalse(data["is_published"])  # noqa: PT009
        self.assertTrue(data["can_paste_component"])  # noqa: PT009
        self.assertEqual(data["display_name"], "Unit")  # noqa: PT009
        self.assertEqual(data["upstream_ready_to_sync_children_info"], [{  # noqa: PT009
            "id": str(self.html_unit_second.usage_key),
            "upstream": self.html_block["id"],
            "block_type": "html",
            "downstream_customized": [],
            "name": "Html Content 2",
        }])

    def test_xblock_is_published(self):
        """
        Check that published xBlock container returns.
        """
        self.publish_item(self.store, self.vertical.location)
        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)
        self.assertTrue(response.data["is_published"])  # noqa: PT009

    def test_children_content(self):
        """
        Check that returns valid response with children of vertical container.
        """
        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)

        expected_user_partition_info = {
            "selectable_partitions": [],
            "selected_partition_index": -1,
            "selected_groups_label": "",
        }

        expected_user_partitions = [
            {
                "id": ENROLLMENT_TRACK_PARTITION_ID,
                "name": "Enrollment Track Groups",
                "scheme": "enrollment_track",
                "groups": [
                    {"id": 1, "name": "Audit", "selected": False, "deleted": False}
                ],
            }
        ]

        expected_response = [
            {
                "name": self.html_unit_first.display_name_with_default,
                "block_id": str(self.html_unit_first.location),
                "block_type": self.html_unit_first.location.block_type,
                "upstream_link": None,
                "user_partition_info": expected_user_partition_info,
                "user_partitions": expected_user_partitions,
                "actions": {
                    "can_copy": True,
                    "can_duplicate": True,
                    "can_move": True,
                    "can_manage_access": True,
                    "can_delete": True,
                    "can_manage_tags": True,
                },
                "validation_messages": [],
                "render_error": "",
            },
            {
                "name": self.html_unit_second.display_name_with_default,
                "block_id": str(self.html_unit_second.location),
                "block_type": self.html_unit_second.location.block_type,
                "actions": {
                    "can_copy": True,
                    "can_duplicate": True,
                    "can_move": True,
                    "can_manage_access": True,
                    "can_delete": True,
                    "can_manage_tags": True,
                },
                "upstream_link": {
                    "upstream_ref": self.html_block["id"],
                    "version_synced": 1,
                    "version_available": 2,
                    "version_declined": None,
                    "error_message": None,
                    "ready_to_sync": True,
                    "top_level_parent_key": None,
                    "downstream_customized": [],
                },
                "user_partition_info": expected_user_partition_info,
                "user_partitions": expected_user_partitions,
                "validation_messages": [],
                "render_error": "",
            },
        ]
        self.maxDiff = None
        # Using json() shows meaningful diff in case of error
        self.assertEqual(response.json()["children"], expected_response)  # noqa: PT009

    def test_not_valid_usage_key_string(self):
        """
        Check that invalid 'usage_key_string' raises Http404.
        """
        usage_key_string = (
            "i4x://InvalidOrg/InvalidCourse/vertical/static/InvalidContent"
        )
        url = self.get_reverse_url(usage_key_string)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)  # noqa: PT009

    @override_waffle_flag(DISABLE_TAGGING_FEATURE, True)
    def test_actions_with_turned_off_taxonomy_flag(self):
        """
        Check that action manage_tags for each child item has the same value as taxonomy flag.
        """
        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)
        for children in response.data["children"]:
            self.assertFalse(children["actions"]["can_manage_tags"])  # noqa: PT009

    def test_validation_errors(self):
        """
        Check that child has an error.
        """
        self.course.user_partitions = [
            UserPartition(
                0,
                "first_partition",
                "Test Partition",
                [Group("0", "alpha"), Group("1", "beta")],
            ),
        ]
        self.store.update_item(self.course, self.user.id)

        user_partition = self.course.user_partitions[0]
        vertical = self.store.get_item(self.vertical.location)
        html_unit_first = self.store.get_item(self.html_unit_first.location)

        group_first = user_partition.groups[0]
        group_second = user_partition.groups[1]

        # Set access settings so html will contradict vertical
        self.set_group_access(vertical, {user_partition.id: [group_second.id]})
        self.set_group_access(html_unit_first, {user_partition.id: [group_first.id]})

        # update vertical/html
        vertical = self.store.get_item(self.vertical.location)
        html_unit_first = self.store.get_item(self.html_unit_first.location)

        url = self.get_reverse_url(self.vertical.location)
        response = self.client.get(url)
        children_response = response.data["children"]

        # Verify that html_unit_first access settings contradict its parent's access settings.
        self.assertEqual(children_response[0]["validation_messages"][0]["type"], ValidationMessage.ERROR)  # noqa: PT009

        # Verify that html_unit_second has no validation messages.
        self.assertFalse(children_response[1]["validation_messages"])  # noqa: PT009
