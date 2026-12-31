"""
Tests for the flat course-structure cache format (xmodule/modulestore/split_mongo/flat_structure.py).
"""
import base64
import copy
import datetime
import gc
import pickle
import random
import struct
import zlib
from collections import defaultdict
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

import ddt
import pytest
import zstandard
from bson.objectid import ObjectId
from bson.tz_util import FixedOffset, utc
from django.core.cache import caches
from django.test import override_settings
from edx_django_utils.cache import RequestCache

from openedx.core.djangolib.testing.utils import CacheIsolationMixin
from xmodule.modulestore import BlockData
from xmodule.modulestore.split_mongo import BlockKey, flat_structure
from xmodule.modulestore.split_mongo.flat_structure import FlatBlocks, FlatStructureUnsupported
from xmodule.modulestore.split_mongo.mongo_connection import FLAT_READERS, CourseStructureCache
from xmodule.modulestore.tests import test_split_modulestore as split_tests
from xmodule.modulestore.tests.factories import check_mongo_calls

# Imported as a module: pytest collects every TestCase subclass a test module names, imported or not.
modulestore = split_tests.modulestore

# What dumps(stored_structure()) returned when the format got its current FORMAT_VERSION.
#
# If test_a_stored_value_still_loads fails, the code no longer reads what servers have in their caches.
# Unless that's a mistake, give flat_structure.FORMAT_VERSION a new number, and replace this value with
# what this prints:
#
#   DJANGO_SETTINGS_MODULE=lms.envs.test python -c "import django; django.setup(); \
#       from xmodule.modulestore.tests import test_split_flat_structure as tests; tests.print_stored_value()"
#
# Never replace the value and keep the number. Compare what the value loads as, not its bytes: another
# version of zstd can compress the same buffer differently.
STORED_VALUE = """
8ii1L/1ktQf1FgCmYXhFIK02BwAMhEVAAFPCgQSEAMBI4HZVJVZ2F6cRSZ7Juj6ZfdlN+gAetYjd
sLFo1is0zPZ88ob+wNssk7P1bquP39213TsFXwBhAGMA9XTpyXYe7Whu/D96J4g7LGXQwj8EylUc
O5xezZeeNv5N8R2td+Hcc+gRDNbS0a25VCXdGYmFaVVI90UilUqlutvqbhRrpbti0F1p6G4T3V1i
RHd/dHfV3Vh3XyCUEpSjrSd6TRx/Dw9CA2b+L4+iUsWz4cjmj1FUpQtrHgP4Z2tvxn/Df/iqNST/
8hkqf3rH7I03Y1GeYUpnSaItiXINTbij12bc0XD8bGml8/+q6HLuWbpbAwZr6ehT0ZIo/DvQz4Ir
5OdwnCn00/xZKno8eZHeL6ygt/mTZP60NEURaoYmXD+NywiG8eTxKPNKzhIFPbzJF4ZJJjGZkZe0
pHbChPuXt1C5Bb5oL/mokeijuX6UwsqA4RQrqV7L8ZMXbcWXnkQ4FDImfEAkhECyj8wjC4VCGEen
AeHz0cE92BxsDTaO40oZzDh+EVOEEPpZL0SMKCJGxBTC8Z95fpkKCxR4JPBwbCDweDwZBgp8QgQ6
AzQBGobW6XQ2xyBOy0tWBwB8QBuUNPG4+UZWVH2hsaAAL9Cv4ol5gIaowbAkIiJRkoKCJB3wAhGa
Uh0SQLNQhFKMI62AMFKEaCQoWX6lxWBegCwFsnGyo1adxtp14YUkUFPApU8hCEuB2TztoKles3Z0
QVwIF7heIeI62V4T+BNlmc3PhUzBL7SlA0vqPCCW/GzDPqrpkf4iq70WTGK7wqa3RlU2C5EpWtN/
JodQBQazj5Rr3JoCgCMbXIwRCBb9zY4x84lGiJB0VJp76dME9flar/7IBbXRHp7/1MIXhdL0lPdX
RTHllc+JIjWdTUr1rdx+/kOvY1z+f9yPZhN+MI94wjoedUq//vHFfeJrTy9DRAe67ogEDOu/NfrQ
7Udw/LOilNQ=
"""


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


def stored_structure():
    """
    The structure in STORED_VALUE: a course with two units that share a child, one of which also
    lists a child that isn't in the structure, and a standalone block.
    """
    def object_id(number):
        return ObjectId(f"{number:024x}")

    def block(number, block_type, **fields):
        # Every attribute has a value of its own, so that two of them can't trade places unnoticed.
        return BlockData(
            fields=fields, block_type=block_type, definition=object_id(number), definition_loaded=bool(number % 2),
            defaults={"default": number}, asides={"aside": number},
            edit_info={
                "previous_version": object_id(number + 1), "update_version": object_id(number + 2),
                "source_version": object_id(number + 3), "edited_by": number + 4,
                "edited_on": datetime.datetime(2026, 1, 2, 3, 4, 5, number, tzinfo=utc),
                "original_usage": f"usage {number}", "original_usage_version": object_id(number + 5),
                "_subtree_edited_on": datetime.datetime(2026, 1, 3, tzinfo=utc), "_subtree_edited_by": number + 6,
            },
        )

    root, unit1, unit2 = BlockKey("course", "course"), BlockKey("vertical", "unit1"), BlockKey("vertical", "unit2")
    shared, missing, standalone = BlockKey("html", "shared"), BlockKey("html", "gone"), BlockKey("about", "overview")
    return {
        "_id": object_id(1), "root": root, "previous_version": None, "original_version": object_id(2),
        "edited_by": 3, "edited_on": datetime.datetime(2026, 2, 3, 4, 5, 6, 789, tzinfo=utc), "schema_version": 1,
        "blocks": {
            root: block(10, "course", display_name="Course", children=[unit1, unit2]),
            unit1: block(20, "vertical", children=[shared]),
            unit2: block(30, "vertical", children=[missing, shared]),
            shared: block(40, "html", data="<p>ünïcode</p>"),
            standalone: block(50, "about"),
        },
    }


def print_stored_value():
    """Print a new STORED_VALUE. The comment on it says when to use this."""
    print(base64.encodebytes(flat_structure.dumps(stored_structure())).decode())


def round_trip(structure):
    return flat_structure.loads(flat_structure.dumps(structure))


def with_buffer(value, change):
    """The cache value with ``change`` applied to its decompressed buffer."""
    return flat_structure._compress(change(flat_structure._decompress(value)))  # pylint: disable=protected-access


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


def add_block(blocks, block_type, block_id, children=()):
    """Add a block to a structure's blocks, and return its key."""
    key = BlockKey(block_type, block_id)
    blocks[key] = BlockData(block_type=block_type, fields={"children": list(children)} if children else {})
    return key


@contextmanager
def count_blocks_built():
    """
    Collects the position of every BlockData that a FlatBlocks builds inside the ``with`` block.

    Building a block is what the format's table lookups are there to avoid: a read that builds
    every block is slower in this format than in the pickle format.
    """
    real_build = flat_structure._Reader.build  # pylint: disable=protected-access
    built = []

    def build(reader, i, key_at):
        built.append(i)
        return real_build(reader, i, key_at)

    with patch.object(flat_structure._Reader, "build", build):  # pylint: disable=protected-access
        yield built


@ddt.ddt
class TestFlatStructureFormat(TestCase):
    """The format on its own, on synthetic structures (no database)."""

    def setUp(self):
        super().setUp()
        self.structure = make_structure()
        self.blocks = self.structure["blocks"]

    def test_every_block_round_trips(self):
        loaded = round_trip(self.structure)
        assert isinstance(loaded["blocks"], FlatBlocks)
        assert list(loaded) == list(self.structure)
        assert {k: v for k, v in loaded.items() if k != "blocks"} == \
            {k: v for k, v in self.structure.items() if k != "blocks"}
        assert list(loaded["blocks"]) == list(self.blocks)  # same order as the original dict
        for key, block in self.blocks.items():
            assert_same_block(loaded["blocks"][key], block)
        assert loaded["blocks"] == self.blocks
        assert loaded == self.structure

    def test_a_stored_value_still_loads(self):
        """See STORED_VALUE for what to do when this fails."""
        expected = stored_structure()
        value = base64.b64decode(STORED_VALUE)
        loaded = flat_structure.loads(value)
        blocks = loaded["blocks"]
        assert {**loaded, "blocks": None} == {**expected, "blocks": None}
        assert list(blocks) == list(expected["blocks"])
        for key, block in expected["blocks"].items():
            assert_same_block(blocks[key], block)
        assert blocks.has_parent_index
        assert blocks.has_type_index
        assert dict(blocks.parents_mapping()) == dict(plain_parents(expected["blocks"]))
        assert blocks.keys_without_parents() == [BlockKey("course", "course"), BlockKey("about", "overview")]
        assert blocks.keys_of_type("vertical") == [BlockKey("vertical", "unit1"), BlockKey("vertical", "unit2")]
        # The value has both header flags set, so it loads the same if the two trade places. Check each one alone.
        for flags, has_type_index, has_parent_index in ((1, True, False), (2, False, True)):
            one_flag = with_buffer(value, lambda raw, flags=flags: raw[:4] + struct.pack("<I", flags) + raw[8:])
            blocks = flat_structure.loads(one_flag)["blocks"]
            assert (blocks.has_type_index, blocks.has_parent_index) == (has_type_index, has_parent_index)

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
            blocks[BlockKey("vertical", "missing")]  # pylint: disable=expression-not-assigned
        with pytest.raises(TypeError):
            assert [] not in blocks  # unhashable, as with a dict
        assert set(blocks.keys()) == set(self.blocks.keys())
        # pylint: disable-next=unidiomatic-typecheck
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
        assert blocks.has_parent_index
        assert blocks.has_type_index
        new_key = BlockKey("html", "new")
        blocks[new_key] = BlockData(block_type="html", fields={})
        assert not blocks.has_parent_index
        assert not blocks.has_type_index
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
        # pylint: disable-next=unidiomatic-typecheck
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
            # pylint: disable-next=unidiomatic-typecheck
            assert type(result) is dict
            assert result == self.blocks

    def test_table_lookups_match_a_walk_over_every_block(self):
        blocks = round_trip(self.structure)["blocks"]
        assert blocks.has_parent_index
        assert blocks.has_type_index
        self.assert_parent_lookups_match_a_walk(blocks)
        for block_type in ("course", "chapter", "sequential", "vertical", "html", "problem", "video", "missing"):
            assert blocks.keys_of_type(block_type) == [key for key in self.blocks if key.type == block_type]

    def assert_parent_lookups_match_a_walk(self, blocks):
        """
        The table's parent lookups give what split computes from a walk over every block, for
        every block and for every key that a block lists as a child, and they build no block.
        """
        expected = plain_parents(self.blocks)
        with count_blocks_built() as built:
            for key in [*self.blocks, *expected]:
                walked = [parent for parent, block in self.blocks.items() if key in block.fields.get("children", [])]
                assert blocks.parents_of(key) == walked
                assert blocks.last_parent_of(key) == (expected[key][-1] if key in expected else None)
            assert blocks.parents_of(BlockKey("vertical", "never listed")) == []
            assert blocks.last_parent_of(BlockKey("vertical", "never listed")) is None
            assert dict(blocks.parents_mapping()) == dict(expected)
            assert blocks.keys_without_parents() == [key for key in self.blocks if key not in expected]
        assert not built

    @ddt.data(
        "two parents", "a shared subtree", "three parents", "listed twice", "a parent that is an orphan",
        "a later block is the first parent",
    )
    def test_dags_keep_their_table_lookups(self, case):
        unit = self.blocks[BlockKey("vertical", "c0s0u0")]
        children = unit.fields["children"]
        if case == "two parents":
            self.blocks[BlockKey("vertical", "c0s0u1")].fields["children"].append(children[0])
        elif case == "a shared subtree":
            self.blocks[BlockKey("sequential", "c2s2")].fields["children"].insert(0, BlockKey("vertical", "c0s0u0"))
        elif case == "three parents":
            for other in ("c0s0u1", "c1s1u1", "c2s2u3"):
                self.blocks[BlockKey("vertical", other)].fields["children"].append(children[0])
        elif case == "listed twice":
            children.append(children[0])
            self.blocks[BlockKey("vertical", "c1s1u1")].fields["children"][:0] = [children[0], children[0]]
        elif case == "a parent that is an orphan":
            self.blocks[BlockKey("html", "orphan")].fields["children"] = [children[0], BlockKey("vertical", "c1s1u1")]
        else:
            # c2s2u3 comes after c0s0u0 in the dict, and lists its child first
            self.blocks[BlockKey("vertical", "c2s2u3")].fields["children"].insert(0, children[-1])
        loaded = round_trip(self.structure)
        assert loaded["blocks"].has_parent_index
        assert loaded["blocks"].has_type_index
        for key, block in self.blocks.items():
            assert_same_block(loaded["blocks"][key], block)
        self.assert_parent_lookups_match_a_walk(round_trip(self.structure)["blocks"])

    @ddt.data(
        "standalone blocks", "an orphaned subtree", "an orphan that lists blocks of the tree",
        "a missing child", "a missing child that two blocks list", "all of them",
    )
    def test_blocks_outside_the_tree_keep_their_table_lookups(self, case):
        """
        Old courses have blocks that the course tree doesn't reach, and children that no longer
        exist. None of that may turn the table lookups off, or reads of those courses get slower
        than they are in the pickle format.
        """
        tree_unit = self.blocks[BlockKey("vertical", "c1s1u1")]
        tree_leaf = tree_unit.fields["children"][0]
        if case in ("standalone blocks", "all of them"):
            add_block(self.blocks, "about", "overview")
            add_block(self.blocks, "course_info", "updates")
            add_block(self.blocks, "static_tab", "syllabus")
        if case in ("an orphaned subtree", "all of them"):
            leaves = [add_block(self.blocks, "html", f"orphaned_leaf{i}") for i in range(2)]
            add_block(self.blocks, "vertical", "orphaned_unit", leaves)
        if case in ("an orphan that lists blocks of the tree", "all of them"):
            # listed by the orphan before and after the tree lists them
            add_block(self.blocks, "vertical", "orphaned_sharer", [tree_leaf, BlockKey("vertical", "c2s2u3")])
            self.blocks[BlockKey("html", "orphan")].fields["children"] = [tree_leaf, BlockKey("sequential", "c0s1")]
        if case in ("a missing child", "all of them"):
            tree_unit.fields["children"].insert(1, BlockKey("problem", "deleted"))
        if case in ("a missing child that two blocks list", "all of them"):
            add_block(self.blocks, "vertical", "orphaned_with_missing", [BlockKey("html", "gone"), tree_leaf])
            self.blocks[BlockKey("vertical", "c2s0u0")].fields["children"] += [
                BlockKey("html", "gone"), BlockKey("html", "gone"),
            ]

        loaded = round_trip(self.structure)
        blocks = loaded["blocks"]
        assert blocks.has_parent_index
        assert blocks.has_type_index
        self.assert_parent_lookups_match_a_walk(blocks)
        with count_blocks_built() as built:
            for block_type in {key.type for key in self.blocks}:
                assert blocks.keys_of_type(block_type) == [key for key in self.blocks if key.type == block_type]
        assert not built
        # a missing child is in the lookups, and still isn't a block
        assert len(blocks) == len(self.blocks)
        assert list(blocks) == list(self.blocks)
        for missing in set(plain_parents(self.blocks)) - set(self.blocks):
            assert missing not in blocks
            assert blocks.get(missing) is None
            assert missing not in blocks.keys_of_type(missing.type)
        for key, block in self.blocks.items():
            assert_same_block(blocks[key], block)
        assert copy.deepcopy(loaded) == self.structure

    @ddt.data(
        "children as a tuple", "child as a list", "a child that can't be a key",
        "a missing child before one that isn't a key", "type mismatch",
    )
    def test_unusual_structures_round_trip_without_table_lookups(self, case):
        unit = self.blocks[BlockKey("vertical", "c0s0u0")]
        children = unit.fields["children"]
        if case == "children as a tuple":
            unit.fields["children"] = tuple(children)
        elif case == "child as a list":
            children[0] = list(children[0])
        elif case == "a child that can't be a key":
            children.append(BlockKey("html", 5))
        elif case == "a missing child before one that isn't a key":
            children.extend([BlockKey("html", "deleted"), ["html", "a list"]])
        else:
            unit.block_type = "problem"
        loaded = round_trip(self.structure)
        # each kind of lookup is turned off only by what would make it wrong
        assert loaded["blocks"].has_parent_index == (case == "type mismatch")
        assert loaded["blocks"].has_type_index == (case != "type mismatch")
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

    def test_a_lone_surrogate_in_a_key_round_trips(self):
        key = BlockKey("html", "lone\ud800surrogate")
        self.blocks[key] = BlockData(block_type="html")
        blocks = round_trip(self.structure)["blocks"]
        assert key in blocks
        assert_same_block(blocks[key], self.blocks[key])

    def test_a_nul_in_a_lookup_type_finds_nothing(self):
        # A stored id can hold a NUL, so "html\0x" + "\0" + "y" is also the key string of ("html", "x\0y").
        stored = BlockKey("html", "x\0y")
        self.blocks[stored] = BlockData(block_type="html")
        self.blocks[self.structure["root"]].fields["children"].append(stored)
        blocks = round_trip(self.structure)["blocks"]
        assert stored in blocks
        assert blocks.parents_of(stored) == [self.structure["root"]]
        lookup = BlockKey("html\0x", "y")
        assert lookup not in blocks
        assert blocks.get(lookup) is None
        with pytest.raises(KeyError):
            blocks[lookup]  # pylint: disable=pointless-statement
        assert not blocks.parents_of(lookup)
        assert blocks.last_parent_of(lookup) is None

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
        value = flat_structure.dumps(self.structure)
        assert flat_structure.is_flat_value(value)
        with pytest.raises(ValueError, match="not a flat structure"):
            flat_structure.loads(legacy)
        with pytest.raises(ValueError, match="not a flat structure"):
            flat_structure.loads(with_buffer(value, lambda raw: b"NOPE" + raw[4:]))  # magic
        with pytest.raises(ValueError, match="not a flat structure"):
            flat_structure.loads(with_buffer(value, lambda raw: raw[:20]))

    def test_zstd_checksum_catches_corruption(self):
        value = bytearray(flat_structure.dumps(self.structure))
        value[len(value) // 2] ^= 0xFF
        with pytest.raises(zstandard.ZstdError):
            flat_structure.loads(bytes(value))

    def test_loading_creates_the_same_few_gc_objects_for_any_size(self):
        def tracked_objects_created(structure):
            value = flat_structure.dumps(structure)
            counts = []
            # The count includes what other threads create during the load, and MongoClients from other
            # tests can leave monitor threads running. They can only add to it, so the lowest count is the load's.
            # They work in bursts that can last for several loads, hence this many.
            for _ in range(50):
                gc.disable()
                try:
                    gc.collect(0)  # empties the youngest generation, where new objects go
                    loaded = flat_structure.loads(value)
                    counts.append(len(gc.get_objects(0)))
                finally:
                    gc.enable()
                assert len(loaded["blocks"]) == len(structure["blocks"])
            return min(counts)

        small = tracked_objects_created(make_structure(chapters=1, sequentials=1, units=1, components=1))
        large = tracked_objects_created(make_structure(chapters=6, sequentials=4, units=5, components=4))
        assert small == large
        assert large <= 20


@ddt.ddt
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
        # pylint: disable-next=unidiomatic-typecheck
        assert type(from_mongo["blocks"]) is dict
        assert cached == from_mongo
        assert flat_structure.is_flat_value(self.cache.get(f"{flat_structure.CACHE_KEY_PREFIX}{self.version}"))
        assert self.cache.get(self.version) is None

    def assert_fetched_again(self, from_mongo):
        """The value in the cache is logged with its error and replaced, and the structure comes from Mongo."""
        with self.assertLogs("xmodule.modulestore.split_mongo.mongo_connection", "WARNING") as logs:
            with check_mongo_calls(1):
                assert self.get_structure() == from_mongo
        assert "Bad data in cache" in logs.records[0].getMessage()
        assert logs.records[0].exc_info
        with check_mongo_calls(0):
            assert self.get_structure() == from_mongo

    @ddt.data(
        bytes([0xF2]) + b"bad data",
        bytes([0xF1]) + zlib.compress(b"a first byte that this format doesn't use"),
    )
    def test_bad_data_is_fetched_again(self, value):
        from_mongo = self.get_structure()
        self.cache.set(f"{flat_structure.CACHE_KEY_PREFIX}{self.version}", value)
        self.assert_fetched_again(from_mongo)

    def test_a_value_this_code_cant_rebuild_is_fetched_again(self):
        """As if a release had added a BlockData attribute without a new FORMAT_VERSION."""
        from_mongo = self.get_structure()  # cached by "the old release"
        # pylint: disable-next=protected-access
        with patch.object(flat_structure, "_BLOCK_ATTRS", (*flat_structure._BLOCK_ATTRS, "added")):
            self.assert_fetched_again(from_mongo)

    def test_a_structure_the_format_cant_store_is_cached_as_a_pickle(self):
        with patch.object(flat_structure, "dumps", side_effect=FlatStructureUnsupported("test")):
            from_mongo = self.get_structure()
        with check_mongo_calls(0):
            cached = self.get_structure()
        # pylint: disable-next=unidiomatic-typecheck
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
            # pylint: disable-next=unidiomatic-typecheck
            assert type(self.get_structure()["blocks"]) is dict

    def test_reads_in_one_request_share_a_reader(self):
        self.get_structure()  # from Mongo, and cached
        with patch.object(self.cache, "get", wraps=self.cache.get) as cache_get, check_mongo_calls(0):
            first = self.get_structure()
            second = self.get_structure()
        assert cache_get.call_count == 1
        assert first["blocks"] is not second["blocks"]
        assert first["blocks"]._reader is second["blocks"]._reader  # pylint: disable=protected-access
        assert first == second
        # each read has a structure of its own
        root = first["root"]
        first["blocks"][root].fields["display_name"] = "changed"
        first["blocks"][BlockKey("html", "added")] = BlockData(block_type="html")
        first["previous_version"] = ObjectId()
        assert second["blocks"][root].fields.get("display_name") != "changed"
        assert BlockKey("html", "added") not in second["blocks"]
        assert second["previous_version"] != first["previous_version"]
        assert isinstance(self.get_structure()["blocks"], FlatBlocks)

    def test_a_new_request_reads_the_cache_again(self):
        self.get_structure()
        self.get_structure()
        with patch.object(self.cache, "get", wraps=self.cache.get) as cache_get:
            self.get_structure()
            assert cache_get.call_count == 0
            RequestCache.clear_all_namespaces()
            self.get_structure()
        assert cache_get.call_count == 1

    def test_the_pickle_format_keeps_no_reader(self):
        with override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=False):
            self.get_structure()
            with patch.object(self.cache, "get", wraps=self.cache.get) as cache_get:
                self.get_structure()
                self.get_structure()
        assert cache_get.call_count == 2
        assert not RequestCache(namespace=FLAT_READERS).data

    def test_set_without_a_structure(self):
        CourseStructureCache().set("key", b"\x00" * 100)
        assert not flat_structure.is_flat_value(self.cache.get(f"{flat_structure.CACHE_KEY_PREFIX}key"))


class TestFlatStructureOutsideTheTree(CacheIsolationMixin, split_tests.SplitModuleTest):
    """
    A course with blocks outside its tree reads the same from the flat format as from the pickle
    format, and the reads that ask about parents and orphans don't build the course's blocks.
    """

    ENABLED_CACHES = ["default"]

    def setUp(self):
        super().setUp()
        get_cache = patch("xmodule.modulestore.split_mongo.mongo_connection.get_cache", return_value=caches["default"])
        get_cache.start()
        self.addCleanup(get_cache.stop)
        self.course_key = self.build_course()

    def build_course(self):
        """
        course > ch0 > seq0 > unit0 > leaf00 leaf01 leaf02
               > ch1 > seq1 > unit1 > leaf10 leaf11 leaf12
        and, outside that tree:
            a static tab, an about block and a course_info block (standalone: they never have a parent)
            orphan_unit > orphan_leaf     an orphaned subtree
            orphan_unit > leaf01          an orphan that still lists a block of the tree
            unit1, orphan_unit > "gone"   a child that isn't in the structure
        """
        store = modulestore()
        store.create_course("org", "outside", "run", self.user_id, split_tests.BRANCH_NAME_DRAFT)
        course_key = split_tests.CourseLocator("org", "outside", "run", branch=split_tests.BRANCH_NAME_DRAFT)

        def usage(block_type, block_id):
            return course_key.make_usage_key(block_type, block_id)

        def child(parent, block_type, block_id):
            store.create_child(self.user_id, parent, block_type, block_id=block_id, fields={"display_name": block_id})
            return usage(block_type, block_id)

        def add_children(parent, new_children):
            block = store.get_item(parent)
            block.children = block.children + new_children
            store.update_item(block, self.user_id)

        for i in range(2):
            chapter = child(usage("course", "course"), "chapter", f"ch{i}")
            sequential = child(chapter, "sequential", f"seq{i}")
            unit = child(sequential, "vertical", f"unit{i}")
            for j in range(3):
                child(unit, "problem" if j else "html", f"leaf{i}{j}")
        for block_type, block_id in (("static_tab", "syllabus"), ("about", "overview"), ("course_info", "updates")):
            store.create_item(self.user_id, course_key, block_type, block_id=block_id)
        store.create_item(self.user_id, course_key, "vertical", block_id="orphan_unit")
        child(usage("vertical", "orphan_unit"), "html", "orphan_leaf")
        add_children(usage("vertical", "orphan_unit"), [usage("problem", "leaf01"), usage("html", "gone")])
        add_children(usage("vertical", "unit1"), [usage("html", "gone")])
        return course_key

    def cached_blocks(self):
        """The structure's blocks, as a second read gets them from the cache."""
        modulestore()._lookup_course(self.course_key)  # pylint: disable=protected-access
        return modulestore()._lookup_course(self.course_key).structure["blocks"]  # pylint: disable=protected-access

    def collect(self):
        """Everything that the read paths with a table lookup return for this course."""
        store = modulestore()
        keys = [self.course_key.make_usage_key(key.type, key.id) for key in self.cached_blocks()]
        keys.append(self.course_key.make_usage_key("html", "gone"))
        results = {}
        for key in keys:
            parent = store.get_parent_location(key)
            results["get_parent_location", key.block_id] = parent and parent.block_id
            if key.block_id != "gone":
                block = store.get_item(key)
                results["block.parent", key.block_id] = block.parent and block.parent.block_id
        for block_type in sorted({key.block_type for key in keys}):
            for include_orphans in (True, False):
                items = store.get_items(
                    self.course_key, qualifiers={"category": block_type}, include_orphans=include_orphans,
                )
                results["get_items", block_type, include_orphans] = [item.location.block_id for item in items]
        results["get_orphans"] = sorted(orphan.block_id for orphan in store.get_orphans(self.course_key))
        return results

    def test_reads_match_the_pickle_format(self):
        with override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=False):
            assert not isinstance(self.cached_blocks(), FlatBlocks)
            from_pickle = self.collect()
        with override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=True):
            assert isinstance(self.cached_blocks(), FlatBlocks)
            from_flat = self.collect()
        assert from_flat == from_pickle

        # the course has what the docstring of build_course says, and today's rules for it held
        assert from_pickle["get_orphans"] == ["orphan_unit"]
        assert from_pickle["get_parent_location", "orphan_leaf"] is None  # its parent has no path to the root
        assert from_pickle["block.parent", "orphan_leaf"] == "orphan_unit"
        assert from_pickle["get_parent_location", "leaf01"] == "unit0"  # the orphaned parent isn't counted
        assert from_pickle["get_parent_location", "gone"] == "unit1"
        assert from_pickle["get_parent_location", "syllabus"] is None
        assert from_pickle["get_items", "static_tab", False] == ["syllabus"]
        assert from_pickle["get_items", "html", True] == ["leaf00", "leaf10", "orphan_leaf"]
        assert from_pickle["get_items", "html", False] == ["leaf00", "leaf10"]

    @override_settings(SPLIT_MONGO_FLAT_STRUCTURE_CACHE=True)
    def test_parent_and_orphan_reads_dont_build_the_course(self):
        store = modulestore()
        blocks = self.cached_blocks()
        assert blocks.has_parent_index
        assert blocks.has_type_index
        without_parents = blocks.keys_without_parents()
        assert {key.id for key in without_parents} == {"course", "syllabus", "overview", "updates", "orphan_unit"}

        for block_id in ("leaf01", "leaf12", "orphan_leaf", "orphan_unit", "syllabus", "gone"):
            with count_blocks_built() as built:
                store.get_parent_location(self.course_key.make_usage_key("html", block_id))
            assert not built, block_id

        with count_blocks_built() as built:
            store.get_orphans(self.course_key)
        # only the blocks that could be orphans, to read their block_type
        assert len(built) == len(without_parents)

        with count_blocks_built() as built:
            tabs = store.get_items(self.course_key, qualifiers={"category": "static_tab"}, include_orphans=False)
        assert [tab.location.block_id for tab in tabs] == ["syllabus"]
        assert len(built) == 1  # the tab itself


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


# pylint: disable-next=test-inherits-tests
class FlatCacheSplitModuleCourseTests(FlatStructureCacheMixin, split_tests.SplitModuleCourseTests):
    """The split course tests, reading structures from the flat cache."""


# pylint: disable-next=test-inherits-tests
class FlatCacheSplitModuleItemTests(FlatStructureCacheMixin, split_tests.SplitModuleItemTests):
    """The split item read tests, reading structures from the flat cache."""


# pylint: disable-next=test-inherits-tests
class FlatCacheTestItemCrud(FlatStructureCacheMixin, split_tests.TestItemCrud):
    """The split item create, update and delete tests, reading structures from the flat cache."""


# pylint: disable-next=test-inherits-tests
class FlatCacheTestPublish(FlatStructureCacheMixin, split_tests.TestPublish):
    """The split publish tests, reading structures from the flat cache."""
