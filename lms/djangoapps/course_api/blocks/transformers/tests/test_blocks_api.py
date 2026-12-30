"""
Tests for BlocksAPITransformer.
"""

import ddt

from common.djangoapps.student.tests.factories import UserFactory
from lms.djangoapps.course_blocks.api import get_course_blocks
from openedx.core.djangoapps.content.block_structure.transformers import BlockStructureTransformers
from xmodule.modulestore.tests.django_utils import SharedModuleStoreTestCase  # pylint: disable=wrong-import-order
from xmodule.modulestore.tests.factories import SampleCourseFactory  # pylint: disable=wrong-import-order

from ..block_depth import BlockDepthTransformer
from ..blocks_api import BlocksAPITransformer
from ..navigation import BlockNavigationTransformer

ALL_BLOCK_TYPES = {'course', 'chapter', 'sequential', 'vertical', 'problem', 'html'}
BLOCK_DEPTHS = {'course': 0, 'chapter': 1, 'sequential': 2, 'vertical': 3, 'problem': 4, 'html': 4}


@ddt.ddt
class TestBlocksAPITransformer(SharedModuleStoreTestCase):
    """
    Tests for BlocksAPITransformer.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = SampleCourseFactory.create()

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create()

    @ddt.data(
        # depth, nav_depth, types of the blocks left, whether block depths are computed
        (None, None, ALL_BLOCK_TYPES, False),
        (0, None, {'course'}, True),
        (2, None, {'course', 'chapter', 'sequential'}, True),
        (None, 2, ALL_BLOCK_TYPES, True),
    )
    @ddt.unpack
    def test_block_depths(self, depth, nav_depth, expected_block_types, depths_computed):
        """
        Block depths are only computed when depth or nav_depth needs them.
        """
        transformers = BlockStructureTransformers([BlocksAPITransformer(None, None, depth=depth, nav_depth=nav_depth)])
        block_structure = get_course_blocks(self.user, self.course.location, transformers)

        assert {block_key.block_type for block_key in block_structure} == expected_block_types
        for block_key in block_structure:
            expected_depth = BLOCK_DEPTHS[block_key.block_type] if depths_computed else None
            assert BlockDepthTransformer.get_block_depth(block_structure, block_key) == expected_depth

            navigation = block_structure.get_transformer_block_field(
                block_key, BlockNavigationTransformer, BlockNavigationTransformer.BLOCK_NAVIGATION,
            )
            has_navigation = nav_depth is not None and BLOCK_DEPTHS[block_key.block_type] <= nav_depth
            assert (navigation is not None) == has_navigation
