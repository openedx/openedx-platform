"""
A course-structure cache format that the garbage collector doesn't have to scan.

Why
===
``CourseStructureCache`` normally stores ``zlib(pickle(structure))``, so every cache hit rebuilds
the whole structure as Python objects: about a dozen objects tracked by the cyclic garbage
collector per block, even when the request then reads only a few blocks. This module stores the
same structure as one bytes buffer instead. A block's ``BlockData`` is built only when something
reads that block, and the questions split asks all the time ("what is this block's parent?",
"which blocks are chapters?") are answered from a table of integers in the buffer, without
building any block.

There is a price. Building blocks one at a time costs more than unpickling them all at once, so
a read that builds every block is slower here than in the pickle format. The format only pays
off while the common reads stay on the table. "Lookups that don't build blocks" below says
which reads those are and what turns them off.

How it's used
=============
With ``SPLIT_MONGO_FLAT_STRUCTURE_CACHE`` on, ``CourseStructureCache`` (mongo_connection.py) calls
``dumps()`` when it caches a structure. On a cache hit it calls ``read()``, which decompresses the
buffer into a reader, and keeps the reader for the rest of the request. Each read of that
structure in the request, the first one included, calls ``structure_from()`` with the reader,
which returns a structure of its own with ``blocks`` set to a :class:`FlatBlocks`. (``loads()``
does both in one call.) A ``FlatBlocks`` stands in for the ``{BlockKey: BlockData}`` dict:

* Reading a block builds its ``BlockData`` the first time and then keeps it, so a change made to
  a block that was read (``cache_items`` makes one) is still there on the next read, as with a
  plain dict.
* Blocks keep the order of the original dict.
* The first write turns the mapping into a plain dict. A deep copy of it (``version_structure``
  makes one before any edit) is a plain dict, and so is a copy or a pickle of it.

Code that only knows dicts keeps working. The code that knows about ``FlatBlocks`` is in split.py
and runtime.py, where the lookups below are used. Each of those places first checks that the
lookup is available, and otherwise runs the loop over every block that it runs for a dict.

The value
=========
The first byte names the codec (zstd, zlib or none). The rest is the buffer, compressed. Every
number in the buffer is a little-endian uint32. A block's *position* is its row in the table.

    header    magic, flags, number of blocks, number of missing children, then where each
              section below starts (and for some, how long it is)
    table     one row of 6 numbers per block, in the order of the ``blocks`` dict:
                  0, 1  offset and length of its payload
                  2, 3  offset in ``kids`` of its first child, and its number of children
                  4     parent: the position of the block that lists it as a child, or
                        0xFFFFFFFF for none, or an offset in ``parents`` (see row flags)
                  5     row flags
              After the blocks' rows comes one row per missing child (see "Blocks outside the
              course tree"). It has a parent and row flags, and zeros in the other columns.
    kids      every block's children, as positions
    parents   for each row that more than one block lists as a child: how many, then those
              blocks' positions. A tree has none.
    keys      one pickled list of "<type>\\0<id>" strings, one per row, in row order (a missing
              child's key too). The first lookup unpickles it and builds a {key: row} dict.
    meta      the structure without its blocks, pickled
    payloads  one pickle per ``BlockData``, with None in place of its children

``children`` and ``kids`` are the same thing in two forms, and the code keeps the two words apart:

* ``children`` is split's data: the list of ``BlockKey`` in a block's ``fields["children"]``.
* ``kids`` is this format's encoding of it: the same children as positions, every block's list
  end to end in one section. Columns 2 and 3 of a block's row say which slice is its own.

``dumps()`` turns each block's ``children`` into ``kids`` and leaves None under ``"children"`` in the
payload, so that the field keeps its place in ``fields``. Building a block turns its slice of
``kids`` back into a list of keys. The ``parent`` column and the ``parents`` section are computed
from ``kids`` in ``dumps()``, and they are what lets a parent be looked up without building a block.

Lookups that don't build blocks
===============================
    FlatBlocks method      what uses it                                               index
    last_parent_of         runtime.py, for a loaded block's parent                    parent
    parents_of             split.py _get_parents_from_structure, which is behind
                           get_parent_location and has_path_to_root                   parent
    parents_mapping        split.py build_block_key_to_parents_mapping, which
                           get_items uses to leave orphans out                        parent
    keys_without_parents   split.py get_orphans                                       parent
    keys_of_type           split.py get_items with a category                         type

Each index is a header flag that ``dumps()`` sets, and ``FlatBlocks`` reports them as
``has_parent_index`` and ``has_type_index``:

* The parent index is there when every block's children are in ``kids``. A block's ``children``
  stays in its payload only when it isn't a list of ``BlockKey`` made of two strings.
* The type index is there when the type in every block's key is its ``block_type``.

``structure_from_mongo`` builds every key and every list of children in those forms, so a
structure that was read from Mongo is expected to have both indexes. A structure that lacks one
still round-trips exactly, and the lookups that need the missing index run the loop over every
block.
Both indexes are gone once the mapping has turned into a dict.

Blocks outside the course tree
==============================
A structure isn't always one tree under its root, and old courses in particular have all of
the following. None of them may cost a structure its indexes, because then every read of it
would be slower than in the pickle format. test_split_flat_structure.py has a test for each.

* Standalone blocks: static tabs, and the ``about`` and ``course_info`` blocks. No block lists
  them as a child, so their ``parent`` is 0xFFFFFFFF.
* Orphans: blocks that were taken out of the tree and never deleted, with any subtree they
  had. The top of an orphaned subtree has no parent either. ``get_orphans`` gets these blocks
  and the standalone ones from ``keys_without_parents``, and tells them apart by block type.
* Several parents (a DAG): an orphan often still lists a block that the tree lists too. Such
  a block has the row flag ``_PARENTS_IN_LIST``, and its ``parent`` is the offset of its list in
  ``parents``. The list is in the structure's order and has one entry for each time the block
  is listed, because split's callers disagree about which parent counts: the runtime takes
  the last one, and ``get_parent_location`` takes the alphabetically least that has a path to
  the root.
* Missing children: a block can list a child that isn't in the structure (the
  ``fix_not_found`` management command removes these). A missing child gets a row of its own
  after the blocks' rows, so that it can be in ``kids`` and have parents like any other child.
  It is not a block: only parent lookups find its row, so the mapping doesn't contain it,
  iterate over it or count it.

Payloads
========
A payload is a pickle of one ``BlockData``. It's written with a private ``dispatch_table`` that
stores ``BlockData``, ``EditInfo``, ``ObjectId`` and UTC datetimes as calls to four one-letter
constructors (``B``, ``E``, ``O`` and ``D``) instead of as class paths and attribute names. The
comment above those functions explains the names.

Changing the format
===================
Cached values outlive a deploy, and during one the old and the new code read the same cache.
All of this is part of the stored format:

* the header and row layouts, the flags and the codec tags
* the names ``B``, ``E``, ``O`` and ``D``, and this module's import path
* the order of ``_BLOCK_ATTRS`` and ``_EDIT_INFO_ATTRS``

A change to any of them needs a new ``FORMAT_VERSION``, which changes the cache key so that
neither release reads the other's values. Nothing else protects against it. A payload is only
unpickled when its block is read, which is after ``CourseStructureCache.get`` has returned, so
a payload that the running code can't rebuild raises in the middle of a request. It isn't
treated as a cache miss.
"""
import copy
import copyreg
import io
import pickle
import struct
import sys
import threading
import zlib
from collections import defaultdict
from collections.abc import ItemsView, Mapping, MutableMapping, ValuesView
from datetime import datetime, timedelta

from bson.objectid import ObjectId
from bson.tz_util import FixedOffset
from bson.tz_util import utc as BSON_UTC

from xmodule.modulestore import BlockData, EditInfo
from xmodule.util.keys import BlockKey

try:
    import zstandard
except ImportError:  # pragma: no cover
    zstandard = None

FORMAT_VERSION = 3
# Values in this format are cached under a different key, so servers running code that only knows
# the pickle format never read them.
CACHE_KEY_PREFIX = f"flat{FORMAT_VERSION}:"

_MAGIC = b"SFS1"
# magic, flags, n, nmissing, table, kids, nkids, parents, nparents, keys, meta, meta_len, payloads
_HEADER = struct.Struct("<4s12I")
_ROW = struct.Struct("<6I")
_NONE = 0xFFFFFFFF
# The first byte of a value names its codec. A pickle-format value is a zlib stream, which starts with 0x78.
_TAG_NONE, _TAG_ZLIB, _TAG_ZSTD = 0xF0, 0xF1, 0xF2
_CODEC_TAGS = {"none": _TAG_NONE, "zlib": _TAG_ZLIB, "zstd": _TAG_ZSTD}
DEFAULT_CODEC = "zstd" if zstandard else "zlib"

# Header flags. Each one is an index: it lets a kind of lookup read the table instead of every
# block. See "Lookups that don't build blocks" in the module docstring.
# The type index: every key's type matches its block's block_type, so blocks of one type can be found by key.
_TYPES_IN_KEYS = 1
# The parent index: every block's children are in ``kids``, so the table has every parent of every child.
_ALL_CHILDREN_IN_KIDS = 2
# Row flag: the block's children are in ``kids``; its payload has None in their place.
_CHILDREN_IN_KIDS = 1
# Row flag: more than one block lists this row as a child; its ``parent`` is the offset of its list in ``parents``.
_PARENTS_IN_LIST = 2

SUPPORTED_PLATFORM = sys.byteorder == "little" and struct.calcsize("I") == 4


class FlatStructureUnsupported(ValueError):
    """The structure can't be stored in this format, so the caller should use the pickle format."""


# ------------------------------------------------------------------ compact pickle
# Every block's payload is a pickle of its own, so that one block can be built without the
# others. That also means nothing is shared between payloads: whatever pickle writes to describe
# a BlockData, it writes again in every block. Left alone, it writes the class path and every
# attribute name of the BlockData and of its EditInfo, and the class path of each ObjectId and
# datetime inside them. In a small block that is most of the bytes.
#
# So the _reduce_* functions below (which _DISPATCH hands to the pickler) store those four
# types as a call to a constructor with positional arguments: "call B with these seven values".
#
#     B  BlockData      E  EditInfo      O  ObjectId      D  datetime in UTC, as pymongo returns it
#
# No code calls B, E, O or D. pickle.loads does, when a payload is read: the payload names this
# module and the function, and pickle imports the one and looks up the other.
#
# The names are one letter because each of them is spelled out once in every payload.
# Descriptive names would add tens of bytes to every block. Compression hides nearly all of
# that in the cached value, but not in the decompressed buffer, which every cache hit has to
# produce and then keep in memory.
#
# The names, this module's path and the order of the two tuples below are part of the stored
# format. Read "Changing the format" in the module docstring before changing any of them.
#
# A block whose attributes aren't exactly the ones below (some code set an extra one, say) is
# pickled the ordinary way, and so is a datetime that isn't in bson's UTC. That is still
# correct, only bigger.
_BLOCK_ATTRS = ("definition_loaded", "fields", "block_type", "definition", "defaults", "asides", "edit_info")
_EDIT_INFO_ATTRS = (
    "previous_version", "update_version", "source_version", "edited_on", "edited_by",
    "original_usage", "original_usage_version", "_subtree_edited_on", "_subtree_edited_by",
)
_ZERO = timedelta(0)


def B(*state):  # pylint: disable=invalid-name
    """Rebuild a BlockData from its attribute values, which are in the order of _BLOCK_ATTRS."""
    block = BlockData.__new__(BlockData)
    block.__dict__.update(zip(_BLOCK_ATTRS, state, strict=True))
    return block


def E(*state):  # pylint: disable=invalid-name
    """Rebuild an EditInfo from its attribute values, which are in the order of _EDIT_INFO_ATTRS."""
    edit_info = EditInfo.__new__(EditInfo)
    edit_info.__dict__.update(zip(_EDIT_INFO_ATTRS, state, strict=True))
    return edit_info


def O(binary):  # pylint: disable=invalid-name  # noqa: E743
    """Rebuild an ObjectId."""
    return ObjectId(binary)


def D(year, month, day, hour, minute, second, microsecond):  # pylint: disable=invalid-name
    """Rebuild a datetime in bson's UTC, as pymongo returns them."""
    return datetime(year, month, day, hour, minute, second, microsecond, BSON_UTC)


def _reduce_block(block):
    state = block.__dict__
    if tuple(state) == _BLOCK_ATTRS:
        return B, tuple(state.values())
    return block.__reduce_ex__(5)


def _reduce_edit_info(edit_info):
    state = edit_info.__dict__
    if tuple(state) == _EDIT_INFO_ATTRS:
        return E, tuple(state.values())
    return edit_info.__reduce_ex__(5)


def _reduce_object_id(object_id):
    return O, (object_id.binary,)


def _reduce_datetime(value):
    if isinstance(value.tzinfo, FixedOffset) and value.utcoffset() == _ZERO and not value.fold:
        return D, (value.year, value.month, value.day, value.hour, value.minute, value.second, value.microsecond)
    return value.__reduce_ex__(5)


_DISPATCH = copyreg.dispatch_table.copy()
_DISPATCH.update({
    BlockData: _reduce_block, EditInfo: _reduce_edit_info, ObjectId: _reduce_object_id, datetime: _reduce_datetime,
})


class _Pickler:
    """One pickler reused for many small pickles; each one stands alone."""

    def __init__(self):
        self._buffer = io.BytesIO()
        self._pickler = pickle.Pickler(self._buffer, 5)
        self._pickler.dispatch_table = _DISPATCH

    def dumps(self, obj):
        """Pickle one object on its own: no memo is shared with the previous call."""
        self._buffer.seek(0)
        self._buffer.truncate()
        self._pickler.clear_memo()
        self._pickler.dump(obj)
        return self._buffer.getvalue()


# ------------------------------------------------------------------ codecs
_local = threading.local()


def _compress(raw, codec):
    """Compress ``raw`` with ``codec`` and prefix the codec's tag byte."""
    if codec == "zstd":
        if zstandard is None:
            raise ValueError("the zstd codec needs the zstandard package")
        compressor = zstandard.ZstdCompressor(level=3, write_content_size=True, write_checksum=True)
        return bytes([_TAG_ZSTD]) + compressor.compress(raw)
    if codec == "zlib":
        return bytes([_TAG_ZLIB]) + zlib.compress(raw, 1)
    if codec == "none":
        return bytes([_TAG_NONE]) + raw
    raise ValueError(f"unknown codec {codec!r}")


def _decompress(data):
    """Undo _compress(), picking the codec from the value's first byte."""
    tag, body = data[0], memoryview(data)[1:]
    if tag == _TAG_ZSTD:
        if zstandard is None:
            raise ValueError("this value needs the zstandard package")
        decompressor = getattr(_local, "zstd", None)
        if decompressor is None:  # a ZstdDecompressor must not be shared between threads
            decompressor = _local.zstd = zstandard.ZstdDecompressor()
        return decompressor.decompress(body)
    if tag == _TAG_ZLIB:
        return zlib.decompress(body)
    if tag == _TAG_NONE:
        return bytes(body)
    raise ValueError(f"not a flat structure value (first byte {tag:#x})")


def is_flat_value(data):
    """Whether a cached value is in this format (and not the pickle format)."""
    return bool(data) and data[0] in (_TAG_NONE, _TAG_ZLIB, _TAG_ZSTD)


# ------------------------------------------------------------------ encode
def _key_string(key):
    return f"{key[0]}\0{key[1]}"


def _encoded_key(key):
    """A key's string in ``keys``, or None if it isn't a BlockKey of two strings that the format can hold."""
    # Exact types, not isinstance(): only these classes round-trip through the format.
    # pylint: disable-next=unidiomatic-typecheck
    if type(key) is not BlockKey or type(key.type) is not str or type(key.id) is not str or "\0" in key.type:
        return None
    return _key_string(key)


def dumps(structure, codec=None):  # pylint: disable=too-many-statements
    """
    Encode a split structure (``{"blocks": {BlockKey: BlockData}, ...}``) as a cache value.

    ``codec`` is "zstd", "zlib" or "none"; the default is zstd when the zstandard package is
    installed, otherwise zlib. Raises FlatStructureUnsupported for anything this format can't
    reproduce exactly.
    """
    if not SUPPORTED_PLATFORM:
        raise FlatStructureUnsupported("needs a little-endian platform")
    if not isinstance(structure, dict) or not isinstance(structure.get("blocks"), Mapping):
        raise FlatStructureUnsupported("not a split structure")
    blocks = structure["blocks"]
    keys = list(blocks)
    position = {}
    key_strings = []
    for i, key in enumerate(keys):
        encoded = _encoded_key(key)
        if encoded is None:
            raise FlatStructureUnsupported(f"unsupported block key {key!r}")
        key_strings.append(encoded)
        position[key] = i
    n = len(keys)

    types_in_keys = all_children_in_kids = True
    # One entry per row. Rows for missing children are added after the blocks' rows, as they're found.
    parent_lists = [[] for _ in range(n)]
    row_flags = [0] * n
    # One entry per block.
    kid_lists = []
    payloads = []
    pickler = _Pickler()

    def row_of(child):
        """The row of a child: its block's, or a row of its own if the structure has no such block."""
        # pylint: disable-next=unidiomatic-typecheck
        if type(child) is not BlockKey or type(child.type) is not str or type(child.id) is not str:
            return None
        row = position.get(child)
        if row is None:
            encoded = _encoded_key(child)
            if encoded is None:
                return None
            row = position[child] = len(key_strings)
            key_strings.append(encoded)
            parent_lists.append([])
            row_flags.append(0)
        return row

    for i, key in enumerate(keys):
        block = blocks[key]
        # pylint: disable-next=unidiomatic-typecheck
        if type(block) is not BlockData:
            raise FlatStructureUnsupported(f"block {key!r} isn't a BlockData")
        if block.block_type != key.type:
            types_in_keys = False
        children = block.fields.get("children")
        kids = None
        # pylint: disable-next=unidiomatic-typecheck
        if type(children) is list and children:
            kids = [row_of(child) for child in children]
            if None in kids:
                # Something in the list isn't a key. Keep the list in the payload, exactly as it is.
                # A row that row_of() just added for a missing child of this list stays. It does no
                # harm, because the parent index is now off for the whole structure.
                kids = None
        if kids is None:
            if children:
                all_children_in_kids = False
            kid_lists.append(())
            payloads.append(pickler.dumps(block))
        else:
            for kid in kids:
                # Blocks are visited in order, so each list is in the structure's order. A parent
                # that lists a child twice is in the child's list twice.
                parent_lists[kid].append(i)
            kid_lists.append(kids)
            row_flags[i] = _CHILDREN_IN_KIDS
            stripped = copy.copy(block)
            stripped.fields = {name: (None if name == "children" else value) for name, value in block.fields.items()}
            payloads.append(pickler.dumps(stripped))

    meta = pickler.dumps({name: (None if name == "blocks" else value) for name, value in structure.items()})
    kids_flat = [kid for kids in kid_lists for kid in kids]
    parent_slots = []
    parents_flat = []
    for i, parents in enumerate(parent_lists):
        if len(parents) > 1:
            row_flags[i] |= _PARENTS_IN_LIST
            parent_slots.append(len(parents_flat))
            parents_flat.append(len(parents))
            parents_flat.extend(parents)
        else:
            parent_slots.append(parents[0] if parents else _NONE)
    keys_pickle = pickle.dumps(key_strings, 5)

    rows = len(key_strings)
    table_off = _HEADER.size
    kids_off = table_off + _ROW.size * rows
    parents_off = kids_off + 4 * len(kids_flat)
    keys_off = parents_off + 4 * len(parents_flat)
    meta_off = keys_off + len(keys_pickle)
    payloads_off = meta_off + len(meta)
    buf = bytearray(payloads_off)
    _HEADER.pack_into(
        buf, 0, _MAGIC,
        (_TYPES_IN_KEYS if types_in_keys else 0) | (_ALL_CHILDREN_IN_KIDS if all_children_in_kids else 0),
        n, rows - n, table_off, kids_off, len(kids_flat), parents_off, len(parents_flat),
        keys_off, meta_off, len(meta), payloads_off,
    )
    payload_off, kid_start = payloads_off, 0
    for i in range(n):
        _ROW.pack_into(
            buf, table_off + _ROW.size * i, payload_off, len(payloads[i]),
            kid_start, len(kid_lists[i]), parent_slots[i], row_flags[i],
        )
        payload_off += len(payloads[i])
        kid_start += len(kid_lists[i])
    for i in range(n, rows):  # a missing child has a key and parents, and nothing else
        _ROW.pack_into(buf, table_off + _ROW.size * i, 0, 0, 0, 0, parent_slots[i], row_flags[i])
    struct.pack_into(f"<{len(kids_flat)}I", buf, kids_off, *kids_flat)
    struct.pack_into(f"<{len(parents_flat)}I", buf, parents_off, *parents_flat)
    buf[keys_off:meta_off] = keys_pickle
    buf[meta_off:payloads_off] = meta
    buf += b"".join(payloads)
    return _compress(bytes(buf), codec or DEFAULT_CODEC)


# ------------------------------------------------------------------ read
class _Reader:
    """Read-only access to one decompressed buffer."""

    __slots__ = (
        "raw", "view", "table", "kids", "parents", "n", "rows", "types_in_keys", "all_children_in_kids", "meta",
        "keys_pickle", "key_list", "positions",
    )

    def __init__(self, raw):
        if len(raw) < _HEADER.size:
            raise ValueError("not a flat structure")
        (magic, flags, n, nmissing, table_off, kids_off, nkids, parents_off, nparents, keys_off,
         meta_off, meta_len, _payloads_off) = _HEADER.unpack_from(raw, 0)
        if magic != _MAGIC:
            raise ValueError("not a flat structure")
        view = memoryview(raw)
        rows = n + nmissing
        self.raw, self.view, self.n, self.rows = raw, view, n, rows
        self.types_in_keys = bool(flags & _TYPES_IN_KEYS)
        self.all_children_in_kids = bool(flags & _ALL_CHILDREN_IN_KIDS)
        self.table = view[table_off:table_off + _ROW.size * rows].cast("I")
        self.kids = view[kids_off:kids_off + 4 * nkids].cast("I")
        self.parents = view[parents_off:parents_off + 4 * nparents].cast("I")
        self.keys_pickle = view[keys_off:meta_off]
        self.meta = view[meta_off:meta_off + meta_len]
        self.key_list = self.positions = None  # see keys() and key_positions()

    def keys(self):
        """Every row's key string, in row order. Unpickled on first use; the list is the one object the GC tracks."""
        if self.key_list is None:
            self.key_list = pickle.loads(self.keys_pickle)
        return self.key_list

    def pair(self, i):
        block_type, _, block_id = self.keys()[i].partition("\0")
        return block_type, block_id

    def find(self, key, or_missing=False):
        """
        The position of the block with a (block_type, block_id) key, or -1. With ``or_missing``,
        the key of a missing child gives its row too.
        """
        # pylint: disable-next=unidiomatic-typecheck
        if not isinstance(key, tuple) or len(key) != 2 or type(key[0]) is not str or type(key[1]) is not str:
            return -1
        # No stored type has a NUL (dumps() refuses one), but a stored id can, so without this
        # ("html\0x", "y") would find the block stored as ("html", "x\0y").
        if "\0" in key[0]:
            return -1
        i = self.key_positions().get(_key_string(key), -1)
        if i >= self.n and not or_missing:  # a missing child's row
            return -1
        return i

    def key_positions(self):
        """
        {key string: row} for every row, missing children's too, in row order. Built on first use. It
        holds only strings and ints, so the garbage collector doesn't track it.
        """
        if self.positions is None:
            self.positions = dict(zip(self.keys(), range(self.rows), strict=True))
        return self.positions

    def positions_of_type(self, block_type):
        """Positions of every block of one type, in their original order."""
        prefix = f"{block_type}\0"
        keys = self.keys()
        return [row for row in range(self.n) if keys[row].startswith(prefix)]

    def parents_of(self, i):
        """Positions of the blocks that list row i as a child, in their original order."""
        parent = self.table[6 * i + 4]
        if self.table[6 * i + 5] & _PARENTS_IN_LIST:
            return self.parents[parent + 1:parent + 1 + self.parents[parent]]
        return () if parent == _NONE else (parent,)

    def positions_without_parents(self):
        """Positions of the blocks that no block lists as a child, in their original order."""
        # every block's parent column; a row with _PARENTS_IN_LIST holds an offset there, never _NONE
        parent_column = self.table[4:6 * self.n:6].tolist()
        return [i for i, parent in enumerate(parent_column) if parent == _NONE]

    def build(self, i, key_at):
        """A new BlockData for the block at position i."""
        row = 6 * i
        table = self.table
        offset = table[row]
        block = pickle.loads(self.view[offset:offset + table[row + 1]])
        if table[row + 5] & _CHILDREN_IN_KIDS:
            start = table[row + 2]
            block.fields["children"] = [key_at(kid) for kid in self.kids[start:start + table[row + 3]]]
        return block


def read(data):
    """
    The reader for a cache value written by dumps(). A reader never changes after it's made (its key
    list and key dict are built on first use, the same either way), so several structures can share one.
    """
    return _Reader(_decompress(data))


def structure_from(reader):
    """A structure over a reader, with fields and a FlatBlocks of its own, so changes to it stay in it."""
    structure = pickle.loads(reader.meta)
    structure["blocks"] = FlatBlocks(reader)
    return structure


def loads(data):
    """
    Decode a cache value written by dumps(): the structure, with ``blocks`` as a FlatBlocks. This is
    ``structure_from(read(data))``; CourseStructureCache calls the two itself, so it can keep the reader.
    """
    return structure_from(read(data))


class _ItemsView(ItemsView):
    __slots__ = ()

    def __iter__(self):
        return self._mapping._iter_items()  # pylint: disable=protected-access


class _ValuesView(ValuesView):
    __slots__ = ()

    def __iter__(self):
        return (block for _key, block in self._mapping._iter_items())  # pylint: disable=protected-access


class FlatBlocks(MutableMapping):
    """
    A structure's ``blocks`` dict ({BlockKey: BlockData}), read from a flat buffer.

    Each block is built the first time it's read, then kept. The first write turns the mapping
    into a plain dict, so it behaves exactly like the dict that the pickle format gives.

    The methods at the end answer questions about parents and types from the table, without
    building a block. Check has_parent_index or has_type_index before calling one.
    """

    __slots__ = ("_reader", "_built", "_keys", "_dict")

    def __init__(self, reader):
        self._reader = reader
        self._built = {}
        self._keys = [None] * reader.rows  # the keys of missing children too
        self._dict = None

    @property
    def has_parent_index(self):
        """True while parent lookups can use the table (see parents_of, last_parent_of, parents_mapping)."""
        return self._dict is None and self._reader.all_children_in_kids

    @property
    def has_type_index(self):
        """True while type lookups can use the table (see keys_of_type)."""
        return self._dict is None and self._reader.types_in_keys

    @property
    def nbytes(self):
        """Size of the decompressed buffer."""
        return len(self._reader.raw) if self._dict is None else 0

    def _key(self, i):
        key = self._keys[i]
        if key is None:
            key = self._keys[i] = BlockKey(*self._reader.pair(i))
        return key

    def _block(self, i):
        """The BlockData in row ``i``, built on first use and kept."""
        key = self._key(i)
        block = self._built.get(key)
        if block is None:
            # setdefault: if two threads build the same block, both get the one that was kept
            block = self._built.setdefault(key, self._reader.build(i, self._key))
        return block

    def _iter_items(self):
        """(BlockKey, BlockData) pairs in the structure's order, building each block as it goes."""
        if self._dict is not None:
            yield from self._dict.items()
            return
        for i in range(self._reader.n):
            yield self._key(i), self._block(i)

    def _materialize(self):
        if self._dict is None:
            self._dict = dict(self._iter_items())
            self._reader = self._built = self._keys = None
        return self._dict

    # -- Mapping
    def __getitem__(self, key):
        if self._dict is not None:
            return self._dict[key]
        block = self._built.get(key)
        if block is not None:
            return block
        i = self._reader.find(key)
        if i < 0:
            raise KeyError(key)
        return self._block(i)

    def __contains__(self, key):
        if self._dict is not None:
            return key in self._dict
        return key in self._built or self._reader.find(key) >= 0

    def __iter__(self):
        if self._dict is not None:
            return iter(self._dict)
        return (self._key(i) for i in range(self._reader.n))

    def __len__(self):
        return len(self._dict) if self._dict is not None else self._reader.n

    def items(self):
        return _ItemsView(self)

    def values(self):
        return _ValuesView(self)

    # -- MutableMapping: the first write turns the mapping into a plain dict
    def __setitem__(self, key, value):
        self._materialize()[key] = value

    def __delitem__(self, key):
        del self._materialize()[key]

    # -- copies are plain dicts
    def copy(self):
        return dict(self._iter_items())

    __copy__ = copy

    def __deepcopy__(self, memo):
        if self._dict is not None:
            return copy.deepcopy(self._dict, memo)
        result = memo[id(self)] = {}
        for i in range(self._reader.n):
            key = self._key(i)
            block = self._built.get(key)
            # a block that hasn't been read yet is built fresh, which is already a deep copy
            result[key] = copy.deepcopy(block, memo) if block is not None else self._reader.build(i, self._key)
        return result

    def __reduce__(self):
        return dict, (self.copy(),)

    def __repr__(self):
        return f"<FlatBlocks: {len(self)} blocks>"

    # -- lookups that read the table instead of every block
    def parents_of(self, block_key):
        """
        Every block that lists this key as a child, in the structure's order. A block of a DAG
        has several. The key can be a missing child's. Empty if no block lists it.
        """
        assert self.has_parent_index
        i = self._reader.find(block_key, or_missing=True)
        if i < 0:
            return []
        parents = []
        last = None
        for parent in self._reader.parents_of(i):
            if parent != last:  # a parent that lists the child twice counts once
                parents.append(self._key(parent))
            last = parent
        return parents

    def last_parent_of(self, block_key):
        """
        The last block, in the structure's order, that lists this key as a child, or None. For a
        block with several parents, this is the one the runtime's _parent_map gives. The key can
        be a missing child's.
        """
        assert self.has_parent_index
        i = self._reader.find(block_key, or_missing=True)
        if i < 0:
            return None
        parents = self._reader.parents_of(i)
        return self._key(parents[-1]) if len(parents) else None

    def parents_mapping(self):
        """{child: [parents]}, as SplitMongoModuleStore.build_block_key_to_parents_mapping returns."""
        assert self.has_parent_index
        mapping = defaultdict(list)
        for i in range(self._reader.rows):  # missing children too: the walk over every block has them
            parents = self._reader.parents_of(i)
            if len(parents):
                mapping[self._key(i)] = [self._key(parent) for parent in parents]
        return mapping

    def keys_without_parents(self):
        """
        Keys of the blocks that no block lists as a child, in the structure's order: the root,
        standalone blocks (a static tab, say) and the top block of each orphaned subtree.
        """
        assert self.has_parent_index
        return [self._key(i) for i in self._reader.positions_without_parents()]

    def keys_of_type(self, block_type):
        """Keys of every block of one type, in the structure's order."""
        assert self.has_type_index
        return [self._key(i) for i in self._reader.positions_of_type(block_type)]
