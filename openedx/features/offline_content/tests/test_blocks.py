"""
Tests of the rules about one block of the published course.
"""
from xmodule.modulestore import ModuleStoreEnum
from xmodule.modulestore.tests.factories import BlockFactory

from ..blocks import CONTENT_EXPERIMENT, GROUP_ACCESS, STAFF_ONLY, TIMED_OR_PROCTORED, audience
from .utils import INCAPABLE_BLOCK_TYPE, OfflineContentTestCase, canonical


class AudienceTest(OfflineContentTestCase):
    """
    ``audience`` says why not every learner may see a block, from its own values and its ancestors'.
    """

    def leaf(self, parent=None, **fields):
        """
        Create a published leaf under ``parent``, the fixture's unit by default; return its usage key.
        """
        return canonical(BlockFactory.create(parent=parent or self.vertical, category=INCAPABLE_BLOCK_TYPE, **fields))

    def unit(self, section=None, subsection=None, unit=None):
        """
        Create a published unit in a new subsection of a new section, each with the given fields.
        """
        chapter = BlockFactory.create(parent=self.course, category="chapter", **(section or {}))
        sequential = BlockFactory.create(parent=chapter, category="sequential", **(subsection or {}))
        return BlockFactory.create(parent=sequential, category="vertical", **(unit or {}))

    def test_the_reason_comes_from_the_block_or_an_ancestor(self):
        staff, shown = {"visible_to_staff_only": True}, {"visible_to_staff_only": False}
        group = {"group_access": {50: [1]}}
        cases = [
            ("an empty group list restricts no one", self.leaf(group_access={50: []}), ""),
            ("staff only", self.leaf(**staff), STAFF_ONLY),
            ("in a staff-only unit", self.leaf(self.unit(unit=staff), **shown), STAFF_ONLY),
            ("in a staff-only section above a unit's own value", self.leaf(self.unit(section=staff, unit=shown)),
             STAFF_ONLY),
            ("restricted to a group", self.leaf(**group), GROUP_ACCESS),
            ("in a unit restricted to a group", self.leaf(self.unit(unit=group), group_access={50: []}), GROUP_ACCESS),
            ("in a content experiment", self.leaf(BlockFactory.create(parent=self.vertical, category="split_test")),
             CONTENT_EXPERIMENT),
            ("in a timed subsection", self.leaf(self.unit(subsection={"is_time_limited": True})), TIMED_OR_PROCTORED),
            ("in a proctored subsection", self.leaf(self.unit(subsection={"is_proctored_enabled": True})),
             TIMED_OR_PROCTORED),
            ("in a question bank of a timed subsection", self.leaf(BlockFactory.create(
                parent=self.unit(subsection={"is_time_limited": True}), category="library_content")),
             TIMED_OR_PROCTORED),
        ]

        for name, key, reason in cases:
            with self.subTest(name), self.store.branch_setting(ModuleStoreEnum.Branch.published_only, self.course_key):
                assert audience(self.store.get_item(key)) == reason
