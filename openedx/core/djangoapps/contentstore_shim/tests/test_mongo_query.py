"""
Tests for translating MongoDB queries to Django ORM.
"""

import re

import ddt
import pytest
from django.db.models import Q
from django.db.models.functions import Lower
from django.test import SimpleTestCase

from openedx.core.djangoapps.contentstore_shim.mongo_query import (
    QueryField,
    UnsupportedQuery,
    mongo_filter_to_q,
    mongo_sort_to_order_by,
)

FIELDS = {
    "displayname": QueryField("title", case_insensitive_sort=True),
    "contentType": QueryField("content_type"),
    "length": QueryField("size"),
}


@ddt.ddt
class MongoFilterToQTest(SimpleTestCase):
    """
    Tests for mongo_filter_to_q()
    """

    @ddt.data(
        ({}, Q()),
        ({"displayname": {"$eq": "a.png"}}, Q(title__exact="a.png")),
        ({"contentType": {"$in": ["a/b", "c/d"]}}, Q(content_type__in=["a/b", "c/d"])),
        ({"contentType": {"$nin": ["a/b"]}}, ~Q(content_type__in=["a/b"])),
        ({"displayname": {"$regex": re.escape("a b.(png)\\"), "$options": "i"}}, Q(title__icontains="a b.(png)\\")),
        (
            {"$or": [{"displayname": {"$eq": "a"}}, {"displayname": {"$eq": "b"}}]},
            Q(title__exact="a") | Q(title__exact="b"),
        ),
        (
            {"$and": [{"displayname": {"$eq": "a"}}, {"contentType": {"$eq": "a/b"}}]},
            Q(title__exact="a") & Q(content_type__exact="a/b"),
        ),
        # Multiple conditions must all match:
        (
            {
                "$or": [{"contentType": {"$nin": ["a/b"]}}, {"contentType": {"$in": ["c/d"]}}],
                "displayname": {"$eq": "a"},
            },
            (~Q(content_type__in=["a/b"]) | Q(content_type__in=["c/d"])) & Q(title__exact="a"),
        ),
    )
    @ddt.unpack
    def test_filter(self, filter_doc, expected):
        assert mongo_filter_to_q(filter_doc, FIELDS) == expected

    @ddt.data(
        {"filename": {"$eq": "a"}},  # unknown field
        {"$nor": [{"displayname": {"$eq": "a"}}]},  # unsupported top-level operator
        {"$or": []},  # empty $or (also an error in MongoDB)
        {"displayname": "a"},  # no operator
        {"displayname": {"$ne": "a"}},  # unsupported operator
        {"displayname": {"$eq": "a", "$in": ["a"]}},  # more than one operator
        {"displayname": {"$regex": "^a.*", "$options": "i"}},  # not an escaped string
        {"displayname": {"$regex": "a"}},  # case-sensitive
        {"displayname": {"$regex": "a", "$options": "m"}},  # unsupported regex option
    )
    def test_unsupported(self, filter_doc):
        with pytest.raises(UnsupportedQuery):
            mongo_filter_to_q(filter_doc, FIELDS)


class MongoSortToOrderByTest(SimpleTestCase):
    """
    Tests for mongo_sort_to_order_by()
    """

    def test_sort(self):
        order_by = mongo_sort_to_order_by([("length", -1), ("displayname", 1), ("unknown", 1)], FIELDS)
        assert len(order_by) == 2
        assert order_by[0].descending
        assert order_by[0].expression.name == "size"
        assert not order_by[1].descending
        assert isinstance(order_by[1].expression, Lower)

    def test_empty(self):
        assert not mongo_sort_to_order_by(None, FIELDS)
        assert not mongo_sort_to_order_by([], FIELDS)
