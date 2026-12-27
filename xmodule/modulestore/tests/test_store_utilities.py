"""
Tests for store_utilities.py
"""

import unittest
from unittest.mock import Mock

import ddt
from opaque_keys.edx.locator import CourseLocator

from xmodule.modulestore.store_utilities import (
    draft_node_constructor,
    get_draft_subtree_roots,
    rewrite_nonportable_content_links,
)


@ddt.ddt
class TestUtils(unittest.TestCase):
    """
    Tests for store_utilities

    ASCII trees for ONLY_ROOTS and SOME_TREES:

    ONLY_ROOTS:
    1)
        vertical (not draft)
          |
        url1

    2)
        sequential (not draft)
          |
        url2

    SOME_TREES:

    1)
            sequential_1 (not draft)
                 |
            vertical_1
              /     \
             /       \
        child_1    child_2


    2)
        great_grandparent_vertical (not draft)
                    |
            grandparent_vertical
                    |
                vertical_2
                 /      \
                /        \
            child_3    child_4
    """

    ONLY_ROOTS = [
        ('url1', 'vertical'),
        ('url2', 'sequential'),
    ]
    ONLY_ROOTS_URLS = ['url1', 'url2']

    SOME_TREES = [
        ('child_1', 'vertical_1'),
        ('child_2', 'vertical_1'),
        ('vertical_1', 'sequential_1'),

        ('child_3', 'vertical_2'),
        ('child_4', 'vertical_2'),
        ('vertical_2', 'grandparent_vertical'),
        ('grandparent_vertical', 'great_grandparent_vertical'),
    ]
    SOME_TREES_ROOTS_URLS = ['vertical_1', 'grandparent_vertical']

    @ddt.data(
        (ONLY_ROOTS, ONLY_ROOTS_URLS),
        (SOME_TREES, SOME_TREES_ROOTS_URLS),
    )
    @ddt.unpack
    def test_get_draft_subtree_roots(self, node_arguments_list, expected_roots_urls):
        """tests for get_draft_subtree_roots"""
        block_nodes = []
        for node_args in node_arguments_list:
            block_nodes.append(draft_node_constructor(Mock(), node_args[0], node_args[1]))
        subtree_roots_urls = [root.url for root in get_draft_subtree_roots(block_nodes)]
        # check that we return the expected urls
        assert set(subtree_roots_urls) == set(expected_roots_urls)


@ddt.ddt
class TestRewriteNonportableContentLinks(unittest.TestCase):
    """
    Tests for rewrite_nonportable_content_links
    """
    SOURCE = CourseLocator('org', 'course', 'run1', deprecated=True)
    DEST = CourseLocator('org', 'course', 'run2')

    @ddt.data(
        ('<a href="/c4x/org/course/asset/a.pdf">', '<a href="/static/a.pdf">'),
        ('<a href="/asset-v1:org+course+run1+type@asset+block@a.pdf">', '<a href="/static/a.pdf">'),
        ("<img src='/asset-v1:org+course+run1+type@asset+block@pic.jpg'/>", "<img src='/static/pic.jpg'/>"),
        (
            '<a href="https://lms.example.com/asset-v1:org+course+run1+type@asset+block@a.pdf">',
            '<a href="/static/a.pdf">',
        ),
        (
            '<a href="//lms.example.com/asset-v1:org+course+run1+type@asset+block@a.pdf">',
            '<a href="/static/a.pdf">',
        ),
        (
            '<img src="/assets/courseware/v1/0a1b/asset-v1:org+course+run1+type@asset+block/pic.jpg"/>',
            '<img src="/static/pic.jpg"/>',
        ),
        # A /static/ link would not keep these working, so they use the destination course's asset key.
        (
            '<a href="/asset-v1:org+course+run1+type@asset+block@a.pdf#page=3">',
            '<a href="/asset-v1:org+course+run2+type@asset+block@a.pdf#page=3">',
        ),
        (
            '<a href="https://lms.example.com/assets/courseware/v1/0a1b/'
            'asset-v1:org+course+run1+type@asset+block/caf%C3%A9.pdf">',
            '<a href="/asset-v1:org+course+run2+type@asset+block@caf%C3%A9.pdf">',
        ),
        (
            '<a href="/asset-v1:org+course+run1+type@asset+block@a.pdf?raw">',
            '<a href="/asset-v1:org+course+run2+type@asset+block@a.pdf?raw">',
        ),
        (
            '<img srcset="/asset-v1:org+course+run1+type@asset+block@a.png, /static/b.png 2x">',
            '<img srcset="/asset-v1:org+course+run2+type@asset+block@a.png, /static/b.png 2x">',
        ),
        (
            '<img srcset="/asset-v1:org+course+run1+type@asset+block@a.png, '
            'https://lms.example.com/asset-v1:org+course+run1+type@asset+block@b.png 2x">',
            '<img srcset="/asset-v1:org+course+run2+type@asset+block@a.png, '
            'https://lms.example.com/asset-v1:org+course+run2+type@asset+block@b.png 2x">',
        ),
        (
            '<a href="/asset-v1:org+course+run1+type@asset+block@a.pdf?wmode=transparent">',
            '<a href="/static/a.pdf?wmode=transparent">',
        ),
        # Links to another course's assets are left alone.
        (
            '<a href="/asset-v1:org+course+run1_v2+type@asset+block@a.pdf">',
            '<a href="/asset-v1:org+course+run1_v2+type@asset+block@a.pdf">',
        ),
        (
            '<a href="/asset-v1:other+course+run1+type@asset+block@a.pdf">',
            '<a href="/asset-v1:other+course+run1+type@asset+block@a.pdf">',
        ),
        ('<a href="/static/a.pdf">', '<a href="/static/a.pdf">'),
    )
    @ddt.unpack
    def test_asset_links_are_made_portable(self, text, expected):
        assert rewrite_nonportable_content_links(self.SOURCE, self.DEST, text) == expected
