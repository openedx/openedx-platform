"""
Tests for the flat course-structure cache format (xmodule/modulestore/split_mongo/flat_structure.py).
"""
import copy
import datetime
import gc
import pickle
import random
import zlib
from collections import defaultdict
from unittest import TestCase
from unittest.mock import patch

import ddt
import pytest
from bson.objectid import ObjectId
from bson.tz_util import FixedOffset, utc
from django.core.cache import caches
from django.test import override_settings

from openedx.core.djangolib.testing.utils import CacheIsolationMixin
from xmodule.modulestore import BlockData
from xmodule.modulestore.split_mongo import BlockKey, flat_structure
from xmodule.modulestore.split_mongo.flat_structure import FlatBlocks, FlatStructureUnsupported
from xmodule.modulestore.split_mongo.mongo_connection import CourseStructureCache
from xmodule.modulestore.tests import test_split_modulestore as split_tests
from xmodule.modulestore.tests.factories import check_mongo_calls

# Imported as a module: pytest collects every TestCase subclass a test module names, imported or not.
modulestore = split_tests.modulestore

CODECS = ["zlib", "none"] + (["zstd"] if flat_structure.zstandard else [])


def make_structure(chapters=3, sequentials=3, units=4, components=3, seed=1):
    """A structure shaped like a real course: course > chapter > sequential > vertical > leaf, plus an orphan."""
    rnd = random.Random(seed)
    blocks = {}

    def add(block_type, block_id, children=(), **fields):
        key = BlockKey(block_type, block_id)
        if children:
            fields["children"] = list(children)
        blocks[key] = BlockData(
            fields=fields, block_type=block_type, definition=ObjectId(), defaults={}, asides={},
            edit_info={
                "edited_on": datetime.datetime(2026, 1, rnd.randint(1, 28), 12, rnd.randint(0, 59), tzinfo=utc),
                "edited_by": rnd.randint(1, 9), "previous_version": ObjectId(), "update_version": ObjectId(),
                "source_version": None, "original_usage": None, "original_usage_version": None,
            },
        )
        return key

    add("html", "orphan", display_name="Not attached to the tree")  # first, so dict order isn't tree order
    chapter_keys = []
    for c in range(chapters):
        sequential_keys = []
        for s in range(sequentials):
            unit_keys = []
            for u in range(units):
                component_keys = [
                    add(rnd.choice(["html", "problem", "video"]), f"c{c}s{s}u{u}x{x}",
                        display_name=f"Component {x} – ünïcode", weight=rnd.random(), data={"nested": [1, {"a": None}]})
                    for x in range(components)
                ]
                unit_keys.append(add("vertical", f"c{c}s{s}u{u}", component_keys, display_name=f"Unit {u}"))
            sequential_keys.append(add("sequential", f"c{c}s{s}", unit_keys, graded=bool(s % 2), format="Homework"))
        chapter_keys.append(add("chapter", f"c{c}", sequential_keys, display_name=f"Section {c}"))
    root = add("course", "course", chapter_keys, display_name="Synthetic course",
               start=datetime.datetime(2026, 1, 1, tzinfo=utc))
    return {
        "_id": ObjectId(), "root": root, "previous_version": None, "original_version": ObjectId(),
        "edited_by": 7, "edited_on": datetime.datetime(2026, 2, 3, 4, 5, 6, 789, tzinfo=utc),
        "blocks": blocks, "schema_version": 1,
    }


def round_trip(structure, codec="zlib"):
    return flat_structure.loads(flat_structure.dumps(structure, codec))


def assert_same_block(got, want):
    """Every attribute equal, and in the same order."""
    assert list(vars(got)) == list(vars(want))
    assert list(got.fields.items()) == list(want.fields.items())
    assert vars(got.edit_info) == vars(want.edit_info)
    assert {k: v for k, v in vars(got).items() if k not in ("fields", "edit_info")} == \
        {k: v for k, v in vars(want).items() if k not in ("fields", "edit_info")}


def plain_parents(blocks):
    """{child: [parents]} from a walk over every block, as split computes it for a plain dict."""
    parents = defaultdict(list)
    for key, block in blocks.items():
        for child in block.fields.get("children", []):
            parents[child].append(key)
    return parents


@ddt.ddt
class TestFlatStructureFormat(TestCase):
    """The format on its own, on synthetic structures (no database)."""

    def setUp(self):
        super().setUp()
        self.structure = make_structure()
        self.blocks = self.structure["blocks"]

    @ddt.data(*CODECS)
    def test_every_block_round_trips(self, codec):
        loaded = round_trip(self.structure, codec)
        assert isinstance(loaded["blocks"], FlatBlocks)
        assert list(loaded) == list(self.structure)
        assert {k: v for k, v in loaded.items() if k != "blocks"} == \
            {k: v for k, v in self.structure.items() if k != "blocks"}
        assert list(loaded["blocks"]) == list(self.blocks)  # same order as the original dict
        for key, block in self.blocks.items():
            assert_same_block(loaded["blocks"][key], block)
        assert loaded["blocks"] == self.blocks
        assert loaded == self.structure

    def test_lookups(self):
        blocks = round_trip(self.structure)["blocks"]
        assert len(blocks) == len(self.blocks)
        assert BlockKey("vertical", "c0s0u0") in blocks
        assert ("vertical", "c0s0u0") in blocks  # a plain tuple works, as with a dict
        assert blocks[("vertical", "c0s0u0")] is blocks[BlockKey("vertical", "c0s0u0")]
        assert BlockKey("vertical", "missing") not in blocks
        assert "vertical" not in blocks
        assert blocks.get(BlockKey("vertical", "missing")) is None
        with pytest.raises(KeyError):
            blocks[BlockKey("vertical", "missing")]  # pylint: disable=pointless-statement
        with pytest.raises(TypeError):
            assert [] not in blocks  # unhashable, as with a dict
        assert set(blocks.keys()) == set(self.blocks.keys())
        assert all(type(key) is BlockKey for key in blocks)

    def test_a_block_is_built_once_and_keeps_changes(self):
        blocks = round_trip(self.structure)["blocks"]
        key = BlockKey("problem", next(k.id for k in self.blocks if k.type == "problem"))
        block = blocks[key]
        assert blocks[key] is block
        block.fields.update({"data": "<problem/>"})  # what cache_items does with a block's definition
        block.definition_loaded = True
        assert blocks[key].fields["data"] == "<problem/>"
        assert dict(blocks.items())[key] is block
        assert blocks.copy()[key] is block

    def test_writing_turns_it_into_a_dict(self):
        blocks = round_trip(self.structure)["blocks"]
        read = blocks[self.structure["root"]]
        assert blocks.tidy
        new_key = BlockKey("html", "new")
        blocks[new_key] = BlockData(block_type="html", fields={})
        assert not blocks.tidy
        assert blocks[self.structure["root"]] is read
        assert new_key in blocks
        del blocks[BlockKey("html", "orphan")]
        assert BlockKey("html", "orphan") not in blocks
        assert len(blocks) == len(self.blocks)
        assert list(blocks)[-1] == new_key

    def test_deepcopy_returns_an_independent_dict(self):
        loaded = round_trip(self.structure)
        read_key = self.structure["root"]
        read = loaded["blocks"][read_key]
        read.fields["display_name"] = "changed before the copy"
        copied = copy.deepcopy(loaded)
        assert type(copied["blocks"]) is dict
        assert list(copied["blocks"]) == list(self.blocks)
        assert copied["blocks"][read_key] is not read
        assert copied["blocks"][read_key].fields["display_name"] == "changed before the copy"
        copied["blocks"][read_key].fields["children"].append(BlockKey("html", "orphan"))
        for key, block in copied["blocks"].items():
            assert block is not loaded["blocks"][key]
        assert BlockKey("html", "orphan") not in loaded["blocks"][read_key].fields["children"]
        loaded["blocks"][read_key].fields["display_name"] = self.blocks[read_key].fields["display_name"]
        assert loaded["blocks"] == self.blocks

    def test_pickle_and_copy_give_plain_dicts(self):
        blocks = round_trip(self.structure)["blocks"]
        for result in (pickle.loads(pickle.dumps(blocks, 4)), copy.copy(blocks), blocks.copy()):
            assert type(result) is dict
            assert result == self.blocks

    def test_table_lookups_match_a_walk_over_every_block(self):
        blocks = round_trip(self.structure)["blocks"]
        assert blocks.tidy
        expected = plain_parents(self.blocks)
        for key in self.blocks:
            assert blocks.parent_of(key) == (expected[key][0] if key in expected else None)
        assert blocks.parent_of(BlockKey("vertical", "missing")) is None
        assert dict(blocks.parents_mapping()) == dict(expected)
        for block_type in ("course", "chapter", "sequential", "vertical", "html", "problem", "video", "missing"):
            assert blocks.keys_of_type(block_type) == [key for key in self.blocks if key.type == block_type]

    @ddt.data("dangling child", "two parents", "listed twice", "child as a list", "type mismatch")
    def test_unusual_structures_round_trip_without_table_lookups(self, case):
        unit = self.blocks[BlockKey("vertical", "c0s0u0")]
        children = unit.fields["children"]
        if case == "dangling child":
            children.append(BlockKey("html", "deleted"))
        elif case == "two parents":
            self.blocks[BlockKey("vertical", "c0s0u1")].fields["children"].append(children[0])
        elif case == "listed twice":
            children.append(children[0])
        elif case == "child as a list":
            children[0] = list(children[0])
        else:
            unit.block_type = "problem"
        loaded = round_trip(self.structure)
        assert not loaded["blocks"].tidy
        for key, block in self.blocks.items():
            assert_same_block(loaded["blocks"][key], block)
            assert [type(child) for child in loaded["blocks"][key].fields.get("children", [])] == \
                [type(child) for child in block.fields.get("children", [])]

    def test_unusual_blocks_round_trip(self):
        blocks = list(self.blocks.values())
        blocks[0].extra_attribute = "set by some code path"
        blocks[1].edit_info.edited_on = datetime.datetime(2026, 5, 1, 9, 30, tzinfo=FixedOffset(330, "IST"))
        blocks[2].fields["due"] = datetime.datetime(2026, 6, 1)  # naive
        blocks[3].fields["children"] = []
        blocks[4].edit_info.edited_on = datetime.datetime.now(datetime.UTC)
        loaded = round_trip(self.structure)
        for key, block in self.blocks.items():
            assert_same_block(loaded["blocks"][key], block)
        assert loaded["blocks"][list(self.blocks)[4]].edit_info.edited_on.tzinfo is datetime.UTC

    def test_empty_structure(self):
        structure = {"_id": ObjectId(), "root": BlockKey("course", "course"), "blocks": {}}
        loaded = round_trip(structure)
        assert len(loaded["blocks"]) == 0
        assert loaded == structure

    @ddt.data("plain tuple key", "not a BlockData", "NUL in the type", "not a structure")
    def test_unsupported_structures_are_refused(self, case):
        if case == "plain tuple key":
            self.blocks[("html", "tuple")] = BlockData(block_type="html")
        elif case == "not a BlockData":
            self.blocks[BlockKey("html", "dict")] = {"fields": {}}
        elif case == "NUL in the type":
            self.blocks[BlockKey("ht\0ml", "x")] = BlockData(block_type="html")
        else:
            self.structure = b"\x00" * 10
        with pytest.raises(FlatStructureUnsupported):
            flat_structure.dumps(self.structure)

    def test_bad_values_are_rejected(self):
        legacy = zlib.compress(pickle.dumps(self.structure, 4), 1)
        assert not flat_structure.is_flat_value(legacy)
        assert not flat_structure.is_flat_value(b"")
        value = flat_structure.dumps(self.structure, "none")
        assert flat_structure.is_flat_value(value)
        with pytest.raises(ValueError, match="not a flat structure"):
            flat_structure.loads(legacy)
        with pytest.raises(ValueError, match="not a flat structure"):
            flat_structure.loads(value[:1] + b"NOPE" + value[5:])  # magic
        with pytest.raises(ValueError, match="not a flat structure"):
            flat_structure.loads(value[:20])

    @pytest.mark.skipif(flat_structure.zstandard is None, reason="zstandard isn't installed")
    def test_zstd_checksum_catches_corruption(self):
        value = bytearray(flat_structure.dumps(self.structure, "zstd"))
        value[len(value) // 2] ^= 0xFF
        with pytest.raises(flat_structure.zstandard.ZstdError):
            flat_structure.loads(bytes(value))

    def test_loading_creates_the_same_few_gc_objects_for_any_size(self):
        def tracked_objects_created(structure):
            value = flat_structure.dumps(structure, "zlib")
            gc.disable()
            try:
                gc.collect(0)  # empties the youngest generation, where new objects go
                loaded = flat_structure.loads(value)
                created = len(gc.get_objects(0))
            finally:
                gc.enable()
            assert len(loaded["blocks"]) == len(structure["blocks"])
            return created

        small = tracked_objects_created(make_structure(chapters=1, sequentials=1, units=1, components=1))
        large = tracked_objects_created(make_structure(chapters=6, sequentials=4, units=5, components=4))
        assert small == large
        assert large <= 20


class TestFlatStructureCache(CacheIsolationMixin, split_tests.SplitModuleTest):
    """CourseStructureCache with SPLIT_MONGO_FLAT_STRUCTURE_CACHE on."""

    ENABLED_CACHES = ["default"]

    def setUp(self):
        super().setUp()
        course = modulestore().create_course("org", "course", "test_run", self.user_id, split_tests.BRANCH_NAME_DRAFT)
        self.version = course.location.as_object_id(course.location.version_guid)
        # turned on after the course is created, so the tests start with nothing cached
        self.cache = caches["default"]
        get_cache = patch("xmodule.modulestore.split_mongo.mongo_connection.get_cache", return_value=self.cache)
        get_cache.start()
        self.addCleanup(get_cache.stop)
        flag = override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=True)
        flag.enable()
        self.addCleanup(flag.disable)

    def get_structure(self):
        return modulestore().db_connection.get_structure(self.version)

    def test_cache_hits_return_flat_blocks(self):
        with check_mongo_calls(1):
            from_mongo = self.get_structure()
        with check_mongo_calls(0):
            cached = self.get_structure()
        assert isinstance(cached["blocks"], FlatBlocks)
        assert type(from_mongo["blocks"]) is dict
        assert cached == from_mongo
        assert flat_structure.is_flat_value(self.cache.get(f"{flat_structure.CACHE_KEY_PREFIX}{self.version}"))
        assert self.cache.get(self.version) is None

    def test_bad_data_is_fetched_again(self):
        from_mongo = self.get_structure()
        self.cache.set(f"{flat_structure.CACHE_KEY_PREFIX}{self.version}", bytes([0xF1]) + b"bad data")
        with check_mongo_calls(1):
            assert self.get_structure() == from_mongo

    def test_a_structure_the_format_cant_store_is_cached_as_a_pickle(self):
        with patch.object(flat_structure, "dumps", side_effect=FlatStructureUnsupported("test")):
            from_mongo = self.get_structure()
        with check_mongo_calls(0):
            cached = self.get_structure()
        assert type(cached["blocks"]) is dict
        assert cached == from_mongo

    def test_each_format_has_its_own_cache_keys(self):
        flag_off = override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=False)
        with flag_off:
            self.get_structure()
        legacy = self.cache.get(self.version)
        assert legacy is not None
        assert not flat_structure.is_flat_value(legacy)
        with check_mongo_calls(1):
            self.get_structure()  # the pickle-format value isn't used
        with check_mongo_calls(0):
            assert isinstance(self.get_structure()["blocks"], FlatBlocks)
        with flag_off, check_mongo_calls(0):
            assert type(self.get_structure()["blocks"]) is dict

    def test_set_without_a_structure(self):
        CourseStructureCache().set("key", b"\x00" * 100)
        assert not flat_structure.is_flat_value(self.cache.get(f"{flat_structure.CACHE_KEY_PREFIX}key"))


class FlatStructureCacheMixin(CacheIsolationMixin):
    """
    Run a split test class with a working course-structure cache in the flat format, so that
    reads after the first come from FlatBlocks.
    """

    ENABLED_CACHES = ["default"]

    def setUp(self):
        super().setUp()
        get_cache = patch("xmodule.modulestore.split_mongo.mongo_connection.get_cache", return_value=caches["default"])
        get_cache.start()
        self.addCleanup(get_cache.stop)
        flag = override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=True)
        flag.enable()
        self.addCleanup(flag.disable)


class FlatCacheSplitModuleCourseTests(FlatStructureCacheMixin, split_tests.SplitModuleCourseTests):
    """The split course tests, reading structures from the flat cache."""


class FlatCacheSplitModuleItemTests(FlatStructureCacheMixin, split_tests.SplitModuleItemTests):
    """The split item read tests, reading structures from the flat cache."""


class FlatCacheTestItemCrud(FlatStructureCacheMixin, split_tests.TestItemCrud):
    """The split item create, update and delete tests, reading structures from the flat cache."""


class FlatCacheTestPublish(FlatStructureCacheMixin, split_tests.TestPublish):
    """The split publish tests, reading structures from the flat cache."""
