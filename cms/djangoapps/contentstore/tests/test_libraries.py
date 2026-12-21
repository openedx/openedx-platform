"""
Content library unit tests that require the CMS runtime.
"""


from unittest.mock import Mock, patch

import ddt
from django.test.utils import override_settings
from django.urls import reverse
from opaque_keys.edx.keys import UsageKey
from opaque_keys.edx.locator import LibraryLocator

from cms.djangoapps.contentstore.tests.utils import AjaxEnabledTestClient, parse_json
from cms.djangoapps.contentstore.utils import add_instructor, duplicate_block, reverse_url, reverse_usage_url
from cms.djangoapps.contentstore.views.preview import _load_preview_block
from common.djangoapps.student.auth import has_studio_read_access
from common.djangoapps.student.roles import (
    CourseInstructorRole,
    CourseStaffRole,
    LibraryUserRole,
    OrgInstructorRole,
    OrgLibraryUserRole,
    OrgStaffRole,
)
from common.djangoapps.student.tests.factories import UserFactory
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.django import modulestore
from xmodule.modulestore.tests.django_utils import TEST_DATA_MONGO_MODULESTORE, ModuleStoreTestCase
from xmodule.modulestore.tests.factories import BlockFactory, CourseFactory, LibraryFactory


class LibraryTestCase(ModuleStoreTestCase):
    """
    Common functionality for content libraries tests
    """
    MODULESTORE = TEST_DATA_MONGO_MODULESTORE

    def setUp(self):
        super().setUp()

        self.user = UserFactory(password=self.user_password, is_staff=True)
        self.client = AjaxEnabledTestClient()
        self._login_as_staff_user(logout_first=False)

        self.lib_key = self._create_library()
        self.library = modulestore().get_library(self.lib_key)

        self.session_data = {}  # Used by _bind_block

    def _login_as_staff_user(self, logout_first=True):
        """ Login as a staff user """
        if logout_first:
            self.client.logout()
        self.client.login(username=self.user.username, password=self.user_password)

    def _create_library(self, org="org", library="lib", display_name="Test Library", user=None):
        """
        Helper method used to create a library, with `user` (default: self.user) as its admin.

        Legacy libraries can no longer be created through Studio, but existing ones are kept in
        the modulestore until they are migrated to Content Libraries: courses still use them as
        the source of Randomized Content Blocks, and they can still be listed and exported for
        migration. So the library is created directly in the modulestore, and `user` gets the
        admin role that Studio used to give the library's creator.
        """
        user = user or self.user
        new_lib = LibraryFactory.create(
            org=org,
            library=library,
            display_name=display_name,
            user_id=user.id,
            modulestore=self.store,
        )
        lib_key = new_lib.location.library_key
        self.assertIsInstance(lib_key, LibraryLocator)  # noqa: PT009
        # Give the user admin ("Instructor") role for this library:
        add_instructor(lib_key, user, user)
        return lib_key

    def _add_library_content_block(self, course, library_key, publish_item=False, other_settings=None):
        """
        Helper method to add a LibraryContent block to a course.
        The block will be configured to select content from the library
        specified by library_key.
        other_settings can be a dict of Scope.settings fields to set on the block.
        """
        return BlockFactory.create(
            category='library_content',
            parent_location=course.location,
            user_id=self.user.id,
            publish_item=publish_item,
            source_library_id=str(library_key),
            **(other_settings or {})
        )

    def _add_simple_content_block(self):
        """ Adds simple HTML block to library """
        return BlockFactory.create(
            category="html", parent_location=self.library.location,
            user_id=self.user.id, publish_item=False
        )

    def _upgrade_and_sync(self, lib_content_block):
        """
        Helper method: syncs the children of a LibraryContent block with the latest version of its source library
        """
        lib_content_block.sync_from_library(upgrade_to_latest=True)
        return modulestore().get_item(lib_content_block.location)

    def _bind_block(self, block, user=None):
        """
        Helper to use the CMS's module system so we can access student-specific fields.
        """
        if user is None:
            user = self.user
        if user not in self.session_data:
            self.session_data[user] = {}
        request = Mock(user=user, session=self.session_data[user])
        _load_preview_block(request, block)

    def _update_block(self, usage_key, metadata):
        """
        Helper method: Uses the REST API to update the fields of an XBlock.
        This will result in the XBlock's editor_saved() method being called.
        """
        update_url = reverse_usage_url("xblock_handler", usage_key)
        return self.client.ajax_post(
            update_url,
            data={
                'metadata': metadata,
            }
        )

    def _list_libraries(self):
        """
        Use the REST API to get a list of libraries visible to the current user.
        """
        response = self.client.get_json(reverse('cms.djangoapps.contentstore:v1:libraries'))
        self.assertEqual(response.status_code, 200)  # noqa: PT009
        return parse_json(response)['libraries']


@ddt.ddt
class TestLibraries(LibraryTestCase):
    """
    High-level tests for libraries
    """

    @ddt.data(
        (2, 1, 1),
        (2, 2, 2),
        (2, 20, 2),
    )
    @ddt.unpack
    def test_max_items(self, num_to_create, num_to_select, num_expected):
        """
        Test the 'max_count' property of LibraryContent blocks.
        """
        for _ in range(num_to_create):
            self._add_simple_content_block()

        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()

        lc_block = self._add_library_content_block(course, self.lib_key, other_settings={'max_count': num_to_select})
        self.assertEqual(len(lc_block.children), 0)  # noqa: PT009
        lc_block = self._upgrade_and_sync(lc_block)

        # Now, we want to make sure that .children has the total # of potential
        # children, and that get_child_blocks() returns the actual children
        # chosen for a given student.
        # In order to be able to call get_child_blocks(), we must first
        # call bind_for_student:
        self._bind_block(lc_block)
        self.assertEqual(len(lc_block.children), num_to_create)  # noqa: PT009
        self.assertEqual(len(lc_block.get_child_blocks()), num_expected)  # noqa: PT009

    def test_consistent_children(self):
        """
        Test that the same student will always see the same selected child block
        """
        # Create many blocks in the library and add them to a course:
        for num in range(8):
            BlockFactory.create(
                data=f"This is #{num + 1}",
                category="html", parent_location=self.library.location, user_id=self.user.id, publish_item=False
            )

        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()

        lc_block = self._add_library_content_block(course, self.lib_key, {'max_count': 1})
        lc_block_key = lc_block.location
        lc_block = self._upgrade_and_sync(lc_block)

        def get_child_of_lc_block(block):
            """
            Fetch the child shown to the current user.
            """
            children = block.get_child_blocks()
            self.assertEqual(len(children), 1)  # noqa: PT009
            return children[0]

        # Check which child a student will see:
        self._bind_block(lc_block)
        chosen_child = get_child_of_lc_block(lc_block)
        chosen_child_defn_id = chosen_child.definition_locator.definition_id
        lc_block.save()

        modulestore().update_item(lc_block, self.user.id)

        # Now re-load the block and try again:
        def check():
            """
            Confirm that chosen_child is still the child seen by the test student
            """
            for _ in range(6):  # Repeat many times b/c blocks are randomized
                lc_block = modulestore().get_item(lc_block_key)  # Reload block from the database
                self._bind_block(lc_block)
                current_child = get_child_of_lc_block(lc_block)
                self.assertEqual(current_child.location, chosen_child.location)  # noqa: PT009
                self.assertEqual(current_child.data, chosen_child.data)  # noqa: PT009
                self.assertEqual(current_child.definition_locator.definition_id, chosen_child_defn_id)  # noqa: PT009

        check()
        # Refresh the children:
        lc_block = self._upgrade_and_sync(lc_block)
        # Now re-load the block and try yet again, in case refreshing the children changed anything:
        check()

    def test_definition_shared_with_library(self):
        """
        Test that the same block definition is used for the library and course[s]
        """
        block1 = self._add_simple_content_block()
        def_id1 = block1.definition_locator.definition_id
        block2 = self._add_simple_content_block()
        def_id2 = block2.definition_locator.definition_id
        self.assertNotEqual(def_id1, def_id2)  # noqa: PT009

        # Next, create a course:
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()

        # Add a LibraryContent block to the course:
        lc_block = self._add_library_content_block(course, self.lib_key)
        lc_block = self._upgrade_and_sync(lc_block)
        for child_key in lc_block.children:
            child = modulestore().get_item(child_key)
            def_id = child.definition_locator.definition_id
            self.assertIn(def_id, (def_id1, def_id2))  # noqa: PT009

    def test_fields(self):
        """
        Test that blocks used from a library have the same field values as
        defined by the library author.
        """
        data_value = "A Scope.content value"
        name_value = "A Scope.settings value"
        lib_block = BlockFactory.create(
            category="html",
            parent_location=self.library.location,
            user_id=self.user.id,
            publish_item=False,
            display_name=name_value,
            data=data_value,
        )
        self.assertEqual(lib_block.data, data_value)  # noqa: PT009
        self.assertEqual(lib_block.display_name, name_value)  # noqa: PT009

        # Next, create a course:
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()

        # Add a LibraryContent block to the course:
        lc_block = self._add_library_content_block(course, self.lib_key)
        lc_block = self._upgrade_and_sync(lc_block)
        course_block = modulestore().get_item(lc_block.children[0])

        self.assertEqual(course_block.data, data_value)  # noqa: PT009
        self.assertEqual(course_block.display_name, name_value)  # noqa: PT009

    def test_block_with_children(self):
        """
        Test that blocks used from a library can have children.
        """
        data_value = "A Scope.content value"
        name_value = "A Scope.settings value"
        # In the library, create a vertical block with a child:
        vert_block = BlockFactory.create(
            category="vertical",
            parent_location=self.library.location,
            user_id=self.user.id,
            publish_item=False,
        )
        child_block = BlockFactory.create(
            category="html",
            parent_location=vert_block.location,
            user_id=self.user.id,
            publish_item=False,
            display_name=name_value,
            data=data_value,
        )
        self.assertEqual(child_block.data, data_value)  # noqa: PT009
        self.assertEqual(child_block.display_name, name_value)  # noqa: PT009

        # Next, create a course:
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()

        # Add a LibraryContent block to the course:
        lc_block = self._add_library_content_block(course, self.lib_key)
        lc_block = self._upgrade_and_sync(lc_block)
        self.assertEqual(len(lc_block.children), 1)  # noqa: PT009
        course_vert_block = modulestore().get_item(lc_block.children[0])
        self.assertEqual(len(course_vert_block.children), 1)  # noqa: PT009
        course_child_block = modulestore().get_item(course_vert_block.children[0])

        self.assertEqual(course_child_block.data, data_value)  # noqa: PT009
        self.assertEqual(course_child_block.display_name, name_value)  # noqa: PT009


@ddt.ddt
@patch('django.conf.settings.SEARCH_ENGINE', None)
class TestLibraryAccess(LibraryTestCase):
    """
    Test Roles and Permissions related to Content Libraries
    """

    def setUp(self):
        """ Create a library, staff user, and non-staff user """
        super().setUp()
        self.non_staff_user_password = 'foo'
        self.non_staff_user = UserFactory(password=self.non_staff_user_password, is_staff=False)

    def _login_as_non_staff_user(self, logout_first=True):
        """ Login as a user that starts out with no roles/permissions granted. """
        if logout_first:
            self.client.logout()  # We start logged in as a staff user
        self.client.login(username=self.non_staff_user.username, password=self.non_staff_user_password)

    def _can_access_library(self, library):
        """
        Check if non_staff_user has Studio read access to the library

        `library` can be a LibraryLocator or the library's root XBlock
        """
        if isinstance(library, (str, LibraryLocator)):
            lib_key = library
        else:
            lib_key = library.location.library_key
        return has_studio_read_access(self.non_staff_user, lib_key)

    def tearDown(self):
        """
        Log out when done each test
        """
        self.client.logout()
        super().tearDown()

    @ddt.data(
        CourseInstructorRole,
        CourseStaffRole,
        LibraryUserRole,
    )
    def test_acccess(self, access_role):
        """
        Test the various roles that allow viewing libraries are working correctly.
        """
        # At this point, one library exists, created by the currently-logged-in staff user.
        # Create another library as staff:
        library2_key = self._create_library(library="lib2")
        # Login as non_staff_user:
        self._login_as_non_staff_user()

        # non_staff_user shouldn't be able to access any libraries:
        lib_list = self._list_libraries()
        self.assertEqual(len(lib_list), 0)  # noqa: PT009
        self.assertFalse(self._can_access_library(self.library))  # noqa: PT009
        self.assertFalse(self._can_access_library(library2_key))  # noqa: PT009

        # Now manually intervene to give non_staff_user access to library2_key:
        access_role(library2_key).add_users(self.non_staff_user)

        # Now non_staff_user should be able to access library2_key only:
        lib_list = self._list_libraries()
        self.assertEqual(len(lib_list), 1)  # noqa: PT009
        self.assertEqual(lib_list[0]["library_key"], str(library2_key))  # noqa: PT009
        self.assertTrue(self._can_access_library(library2_key))  # noqa: PT009
        self.assertFalse(self._can_access_library(self.library))  # noqa: PT009

    @ddt.data(
        OrgStaffRole,
        OrgInstructorRole,
        OrgLibraryUserRole,
    )
    def test_org_based_access(self, org_access_role):
        """
        Test the various roles that allow viewing all of an organization's
        libraries are working correctly.
        """
        # Create some libraries as the staff user:
        lib_key_pacific = self._create_library(org="PacificX", library="libP")
        lib_key_atlantic = self._create_library(org="AtlanticX", library="libA")

        # Login as a non-staff:
        self._login_as_non_staff_user()

        # Now manually intervene to give non_staff_user access to all "PacificX" libraries:
        org_access_role(lib_key_pacific.org).add_users(self.non_staff_user)

        # Now non_staff_user should be able to access lib_key_pacific only:
        lib_list = self._list_libraries()
        self.assertEqual(len(lib_list), 1)  # noqa: PT009
        self.assertEqual(lib_list[0]["library_key"], str(lib_key_pacific))  # noqa: PT009
        self.assertTrue(self._can_access_library(lib_key_pacific))  # noqa: PT009
        self.assertFalse(self._can_access_library(lib_key_atlantic))  # noqa: PT009
        self.assertFalse(self._can_access_library(self.lib_key))  # noqa: PT009

    @ddt.data(True, False)
    def test_read_only_role(self, use_org_level_role):
        """
        Test the read-only role (LibraryUserRole and its org-level equivalent)
        """
        # As staff user, add a block to self.library:
        block = self._add_simple_content_block()

        # Login as a non_staff_user:
        self._login_as_non_staff_user()
        self.assertFalse(self._can_access_library(self.library))  # noqa: PT009

        block_url = reverse_usage_url('xblock_handler', block.location)

        def can_read_block():
            """ Check if studio lets us view the XBlock in the library """
            response = self.client.get_json(block_url)
            self.assertIn(response.status_code, (200, 403))  # 400 would be ambiguous  # noqa: PT009
            return response.status_code == 200

        def can_edit_block():
            """ Check if studio lets us edit the XBlock in the library """
            response = self.client.ajax_post(block_url)
            self.assertIn(response.status_code, (200, 403))  # 400 would be ambiguous  # noqa: PT009
            return response.status_code == 200

        def can_delete_block():
            """ Check if studio lets us delete the XBlock in the library """
            response = self.client.delete(block_url)
            self.assertIn(response.status_code, (200, 403))  # 400 would be ambiguous  # noqa: PT009
            return response.status_code == 200

        def can_copy_block():
            """ Check if studio lets us duplicate the XBlock in the library """
            response = self.client.ajax_post(reverse_url('xblock_handler'), {
                'parent_locator': str(self.library.location),
                'duplicate_source_locator': str(block.location),
            })
            self.assertIn(response.status_code, (200, 403))  # 400 would be ambiguous  # noqa: PT009
            return response.status_code == 200

        def can_create_block():
            """ Check if studio lets us make a new XBlock in the library """
            response = self.client.ajax_post(reverse_url('xblock_handler'), {
                'parent_locator': str(self.library.location), 'category': 'html',
            })
            self.assertIn(response.status_code, (200, 403))  # 400 would be ambiguous  # noqa: PT009
            return response.status_code == 200

        # Check that we do not have read or write access to block:
        self.assertFalse(can_read_block())  # noqa: PT009
        self.assertFalse(can_edit_block())  # noqa: PT009
        self.assertFalse(can_delete_block())  # noqa: PT009
        self.assertFalse(can_copy_block())  # noqa: PT009
        self.assertFalse(can_create_block())  # noqa: PT009

        # Give non_staff_user read-only permission:
        if use_org_level_role:
            OrgLibraryUserRole(self.lib_key.org).add_users(self.non_staff_user)
        else:
            LibraryUserRole(self.lib_key).add_users(self.non_staff_user)

        self.assertTrue(self._can_access_library(self.library))  # noqa: PT009
        self.assertTrue(can_read_block())  # noqa: PT009
        self.assertFalse(can_edit_block())  # noqa: PT009
        self.assertFalse(can_delete_block())  # noqa: PT009
        self.assertFalse(can_copy_block())  # noqa: PT009
        self.assertFalse(can_create_block())  # noqa: PT009

    @ddt.data(
        (LibraryUserRole, CourseStaffRole, True),
        (CourseStaffRole, CourseStaffRole, True),
        (None, CourseStaffRole, False),
        (LibraryUserRole, None, False),
    )
    @ddt.unpack
    def test_duplicate_across_courses(self, library_role, course_role, expected_result):
        """
        Test that the REST API will correctly allow/refuse when copying
        from a library with (write, read, or no) access to a course with (write or no) access.
        """
        # As staff user, add a block to self.library:
        block = self._add_simple_content_block()
        # And create a course:
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()

        self._login_as_non_staff_user()

        # Assign roles:
        if library_role:
            library_role(self.lib_key).add_users(self.non_staff_user)
        if course_role:
            course_role(course.location.course_key).add_users(self.non_staff_user)

        # Copy block to the course:
        response = self.client.ajax_post(reverse_url('xblock_handler'), {
            'parent_locator': str(course.location),
            'duplicate_source_locator': str(block.location),
        })
        self.assertIn(response.status_code, (200, 403))  # 400 would be ambiguous  # noqa: PT009
        duplicate_action_allowed = (response.status_code == 200)
        self.assertEqual(duplicate_action_allowed, expected_result)  # noqa: PT009

    def test_duplicate_library_block_into_course_creates_block_in_course(self):
        """
        Duplicating a library block into a course creates the copy in that course,
        leaves the library untouched, and the new child resolves under its parent.
        """
        block = self._add_simple_content_block()
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            course = CourseFactory.create()
        store = modulestore()
        library_items_before = len(store.get_items(self.library.location.library_key))

        response = self.client.ajax_post(reverse_url("xblock_handler"), {
            "parent_locator": str(course.location),
            "duplicate_source_locator": str(block.location),
        })

        assert response.status_code == 200
        new_key = UsageKey.from_string(parse_json(response)["locator"])
        assert new_key.course_key == course.id
        assert len(store.get_items(self.library.location.library_key)) == library_items_before
        parent = store.get_item(course.location)
        assert new_key in parent.children
        assert store.get_item(new_key).location == new_key


@ddt.ddt
@override_settings(SEARCH_ENGINE=None)
class TestOverrides(LibraryTestCase):
    """
    Test that overriding block Scope.settings fields from a library in a specific course works
    """

    def setUp(self):
        super().setUp()
        self.original_display_name = "A Problem Block"
        self.original_weight = 1

        # Create a problem block in the library:
        self.problem = BlockFactory.create(
            category="problem",
            parent_location=self.library.location,
            display_name=self.original_display_name,  # display_name is a Scope.settings field
            weight=self.original_weight,  # weight is also a Scope.settings field
            user_id=self.user.id,
            publish_item=False,
        )

        # Refresh library now that we've added something.
        self.library = modulestore().get_library(self.lib_key)

        # Also create a course:
        with modulestore().default_store(ModuleStoreEnum.Type.split):
            self.course = CourseFactory.create()

        # Add a LibraryContent block to the course:
        self.lc_block = self._add_library_content_block(self.course, self.lib_key)
        self.lc_block = self._upgrade_and_sync(self.lc_block)
        self.problem_in_course = modulestore().get_item(self.lc_block.children[0])

    def test_overrides(self):
        """
        Test that we can override Scope.settings values in a course.
        """
        new_display_name = "Modified Problem Title"
        new_weight = 10
        self.problem_in_course.display_name = new_display_name
        self.problem_in_course.weight = new_weight
        modulestore().update_item(self.problem_in_course, self.user.id)

        # Add a second LibraryContent block to the course, with no override:
        lc_block2 = self._add_library_content_block(self.course, self.lib_key)
        lc_block2 = self._upgrade_and_sync(lc_block2)
        # Re-load the two problem blocks - one with and one without an override:
        self.problem_in_course = modulestore().get_item(self.lc_block.children[0])
        problem2_in_course = modulestore().get_item(lc_block2.children[0])

        self.assertEqual(self.problem_in_course.display_name, new_display_name)  # noqa: PT009
        self.assertEqual(self.problem_in_course.weight, new_weight)  # noqa: PT009

        self.assertEqual(problem2_in_course.display_name, self.original_display_name)  # noqa: PT009
        self.assertEqual(problem2_in_course.weight, self.original_weight)  # noqa: PT009

    def test_reset_override(self):
        """
        If we override a setting and then reset it, we should get the library value.
        """
        new_display_name = "Modified Problem Title"
        new_weight = 10
        self.problem_in_course.display_name = new_display_name
        self.problem_in_course.weight = new_weight
        modulestore().update_item(self.problem_in_course, self.user.id)
        self.problem_in_course = modulestore().get_item(self.problem_in_course.location)

        self.assertEqual(self.problem_in_course.display_name, new_display_name)  # noqa: PT009
        self.assertEqual(self.problem_in_course.weight, new_weight)  # noqa: PT009

        # Reset:
        for field_name in ["display_name", "weight"]:
            self.problem_in_course.fields[field_name].delete_from(self.problem_in_course)

        # Save, reload, and verify:
        modulestore().update_item(self.problem_in_course, self.user.id)
        self.problem_in_course = modulestore().get_item(self.problem_in_course.location)

        self.assertEqual(self.problem_in_course.display_name, self.original_display_name)  # noqa: PT009
        self.assertEqual(self.problem_in_course.weight, self.original_weight)  # noqa: PT009

    def test_consistent_definitions(self):
        """
        Make sure that the new child of the LibraryContent block
        shares its definition with the original (self.problem).

        This test is specific to split mongo.
        """
        definition_id = self.problem.definition_locator.definition_id
        self.assertEqual(self.problem_in_course.definition_locator.definition_id, definition_id)  # noqa: PT009

        # Now even if we change some Scope.settings fields and refresh, the definition should be unchanged
        self.problem.weight = 20
        self.problem.display_name = "NEW"
        modulestore().update_item(self.problem, self.user.id)
        self.lc_block = self._upgrade_and_sync(self.lc_block)
        self.problem_in_course = modulestore().get_item(self.problem_in_course.location)

        self.assertEqual(self.problem.definition_locator.definition_id, definition_id)  # noqa: PT009
        self.assertEqual(self.problem_in_course.definition_locator.definition_id, definition_id)  # noqa: PT009

    @ddt.data(False, True)
    def test_persistent_overrides(self, duplicate):
        """
        Test that when we override Scope.settings values in a course,
        the override values persist even when the block is refreshed
        with updated blocks from the library.
        """
        new_display_name = "Modified Problem Title"
        new_weight = 15
        self.problem_in_course.display_name = new_display_name
        self.problem_in_course.weight = new_weight

        modulestore().update_item(self.problem_in_course, self.user.id)
        if duplicate:
            # Check that this also works when the RCB is duplicated.
            self.lc_block = modulestore().get_item(
                duplicate_block(self.course.location, self.lc_block.location, self.user)
            )
            self.problem_in_course = modulestore().get_item(self.lc_block.children[0])
        else:
            self.problem_in_course = modulestore().get_item(self.problem_in_course.location)
        self.assertEqual(self.problem_in_course.display_name, new_display_name)  # noqa: PT009
        self.assertEqual(self.problem_in_course.weight, new_weight)  # noqa: PT009

        # Change the settings in the library version:
        self.problem.display_name = "X"
        self.problem.weight = 99
        new_data_value = "<problem><p>Changed data to check that non-overriden fields *do* get updated.</p></problem>"
        self.problem.data = new_data_value
        modulestore().update_item(self.problem, self.user.id)

        self.lc_block = self._upgrade_and_sync(self.lc_block)
        self.problem_in_course = modulestore().get_item(self.problem_in_course.location)

        self.assertEqual(self.problem_in_course.display_name, new_display_name)  # noqa: PT009
        self.assertEqual(self.problem_in_course.weight, new_weight)  # noqa: PT009
        self.assertEqual(self.problem_in_course.data, new_data_value)  # noqa: PT009

    def test_duplicated_version(self):
        """
        Test that if a library is updated, and the content block is duplicated,
        the new block will use the old library version and not the new one.
        """
        store = modulestore()
        self.assertEqual(len(self.library.children), 1)  # noqa: PT009
        self.assertEqual(len(self.lc_block.children), 1)  # noqa: PT009

        # Edit the only problem in the library:
        self.problem.display_name = "--changed in library--"
        store.update_item(self.problem, self.user.id)
        # Create an additional problem block in the library:
        BlockFactory.create(
            category="problem",
            parent_location=self.library.location,
            user_id=self.user.id,
            publish_item=False,
        )

        # Refresh our reference to the library
        self.library = store.get_library(self.lib_key)

        # The library has changed...
        self.assertEqual(len(self.library.children), 2)  # noqa: PT009

        # But the block hasn't.
        self.lc_block = store.get_item(self.lc_block.location)
        self.assertEqual(len(self.lc_block.children), 1)  # noqa: PT009
        self.assertEqual(self.problem_in_course.location, self.lc_block.children[0])  # noqa: PT009
        self.assertEqual(self.problem_in_course.display_name, self.original_display_name)  # noqa: PT009

        # Duplicate self.lc_block:
        duplicate = store.get_item(
            duplicate_block(self.course.location, self.lc_block.location, self.user)
        )
        # The duplicate should have identical children to the original:
        self.assertTrue(self.lc_block.source_library_version)  # noqa: PT009
        self.assertEqual(self.lc_block.source_library_version, duplicate.source_library_version)  # noqa: PT009
        self.assertEqual(len(duplicate.children), 1)  # noqa: PT009
        problem2_in_course = store.get_item(duplicate.children[0])
        self.assertEqual(problem2_in_course.display_name, self.original_display_name)  # noqa: PT009

        # Refresh our reference to the block
        self.lc_block = self._upgrade_and_sync(self.lc_block)
        self.problem_in_course = store.get_item(self.problem_in_course.location)

        # and the block has changed too.
        self.assertEqual(len(self.lc_block.children), 2)  # noqa: PT009
