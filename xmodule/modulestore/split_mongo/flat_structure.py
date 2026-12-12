"""
A course-structure cache format that the garbage collector doesn't have to scan.

``CourseStructureCache`` normally stores ``zlib(pickle(structure))``, so every cache hit rebuilds
the whole structure as Python objects: about a dozen objects tracked by the cyclic garbage
collector per block, even when the request then reads only a few blocks. This module stores the
same structure as one bytes buffer instead:

    header    magic, flags, block count and the offset of each section
    table     8 x uint32 per block: key offset and length, payload offset and length,
              first child and child count (in ``kids``), parent, flags
    perm      block positions sorted by key, for binary-search lookups
    kids      every block's children, as block positions
    keys      b"<type>\\0<id>" for every block
    meta      the structure without its blocks, pickled
    payloads  one pickle per ``BlockData``, whose children are kept in ``kids`` instead

Blocks keep the order of the original ``blocks`` dict. ``loads()`` decompresses the buffer and
returns the structure with ``blocks`` set to a :class:`FlatBlocks` mapping. The mapping builds a
block's ``BlockData`` the first time it's read and then keeps it, so a change made to a block that
was read (``cache_items`` makes one) is still there on the next read, as with a plain dict.
Writing to the mapping turns it into a plain dict, and deep-copying it (as ``version_structure``
does) returns one.

Payloads use a compact pickle: ``BlockData``, ``EditInfo``, ``ObjectId`` and UTC datetimes are
written as calls to the short constructors below instead of repeating class paths and attribute
names in every block.
"""
import copy
import copyreg
import io
import pickle
import struct
import sys
import threading
import zlib
from bisect import bisect_left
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

FORMAT_VERSION = 1
# Values in this format are cached under a different key, so servers running code that only knows
# the pickle format never read them.
CACHE_KEY_PREFIX = f"flat{FORMAT_VERSION}:"

_MAGIC = b"SFS1"
_HEADER = struct.Struct("<4s10I")  # magic, flags, n, table, perm, kids, nkids, keys, meta, meta_len, payloads
_ROW = struct.Struct("<8I")
_NONE = 0xFFFFFFFF
# The first byte of a value names its codec. A pickle-format value is a zlib stream, which starts with 0x78.
_TAG_NONE, _TAG_ZLIB, _TAG_ZSTD = 0xF0, 0xF1, 0xF2
_CODEC_TAGS = {"none": _TAG_NONE, "zlib": _TAG_ZLIB, "zstd": _TAG_ZSTD}
DEFAULT_CODEC = "zstd" if zstandard else "zlib"

# Header flag: every child is listed by exactly one parent, and every key's type matches its
# block's block_type. Parent and type lookups can then read the table instead of every block.
_TIDY = 1
# Row flag: the block's children are in ``kids``; its payload has None in their place.
_CHILDREN_IN_KIDS = 1

SUPPORTED_PLATFORM = sys.byteorder == "little" and struct.calcsize("I") == 4


class FlatStructureUnsupported(ValueError):
    """The structure can't be stored in this format, so the caller should use the pickle format."""


# ------------------------------------------------------------------ compact pickle
_BLOCK_ATTRS = ("definition_loaded", "fields", "block_type", "definition", "defaults", "asides", "edit_info")
_EDIT_INFO_ATTRS = (
    "previous_version", "update_version", "source_version", "edited_on", "edited_by",
    "original_usage", "original_usage_version", "_subtree_edited_on", "_subtree_edited_by",
)
_ZERO = timedelta(0)


def B(*state):  # pylint: disable=invalid-name
    """Rebuild a BlockData from its attribute values."""
    block = BlockData.__new__(BlockData)
    block.__dict__.update(zip(_BLOCK_ATTRS, state, strict=True))
    return block


def E(*state):  # pylint: disable=invalid-name
    """Rebuild an EditInfo from its attribute values."""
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
        self._buffer.seek(0)
        self._buffer.truncate()
        self._pickler.clear_memo()
        self._pickler.dump(obj)
        return self._buffer.getvalue()


# ------------------------------------------------------------------ codecs
_local = threading.local()


def _compress(raw, codec):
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
def _key_bytes(key):
    return f"{key[0]}\0{key[1]}".encode()


def dumps(structure, codec=None):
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
    key_bytes = []
    for i, key in enumerate(keys):
        if type(key) is not BlockKey or type(key.type) is not str or type(key.id) is not str or "\0" in key.type:
            raise FlatStructureUnsupported(f"unsupported block key {key!r}")
        try:
            key_bytes.append(_key_bytes(key))
        except UnicodeEncodeError as error:
            raise FlatStructureUnsupported(f"unsupported block key {key!r}") from error
        position[key] = i
    n = len(keys)

    tidy = True
    parent = [_NONE] * n
    kid_lists = []
    row_flags = []
    payloads = []
    pickler = _Pickler()
    for i, key in enumerate(keys):
        block = blocks[key]
        if type(block) is not BlockData:
            raise FlatStructureUnsupported(f"block {key!r} isn't a BlockData")
        if block.block_type != key.type:
            tidy = False
        children = block.fields.get("children")
        kids = None
        if type(children) is list and children:
            kids = [position.get(child, -1) if type(child) is BlockKey else -1 for child in children]
            if -1 in kids:
                kids = None  # dangling or unusual references: keep them in the payload, exactly as they are
        if kids is None:
            if children:
                tidy = False
            kid_lists.append(())
            row_flags.append(0)
            payloads.append(pickler.dumps(block))
        else:
            for kid in kids:
                if parent[kid] != _NONE:
                    tidy = False  # a second parent, or listed twice by the same one
                parent[kid] = i
            kid_lists.append(kids)
            row_flags.append(_CHILDREN_IN_KIDS)
            stripped = copy.copy(block)
            stripped.fields = {name: (None if name == "children" else value) for name, value in block.fields.items()}
            payloads.append(pickler.dumps(stripped))

    meta = pickler.dumps({name: (None if name == "blocks" else value) for name, value in structure.items()})
    perm = sorted(range(n), key=key_bytes.__getitem__)
    kids_flat = [kid for kids in kid_lists for kid in kids]
    keys_blob = b"".join(key_bytes)

    table_off = _HEADER.size
    perm_off = table_off + _ROW.size * n
    kids_off = perm_off + 4 * n
    keys_off = kids_off + 4 * len(kids_flat)
    meta_off = keys_off + len(keys_blob)
    payloads_off = meta_off + len(meta)
    buf = bytearray(payloads_off)
    _HEADER.pack_into(
        buf, 0, _MAGIC, _TIDY if tidy else 0, n, table_off, perm_off, kids_off, len(kids_flat),
        keys_off, meta_off, len(meta), payloads_off,
    )
    key_off, payload_off, kid_start = keys_off, payloads_off, 0
    for i in range(n):
        _ROW.pack_into(
            buf, table_off + _ROW.size * i, key_off, len(key_bytes[i]), payload_off, len(payloads[i]),
            kid_start, len(kid_lists[i]), parent[i], row_flags[i],
        )
        key_off += len(key_bytes[i])
        payload_off += len(payloads[i])
        kid_start += len(kid_lists[i])
    struct.pack_into(f"<{n}I", buf, perm_off, *perm)
    struct.pack_into(f"<{len(kids_flat)}I", buf, kids_off, *kids_flat)
    buf[keys_off:meta_off] = keys_blob
    buf[meta_off:payloads_off] = meta
    buf += b"".join(payloads)
    return _compress(bytes(buf), codec or DEFAULT_CODEC)


# ------------------------------------------------------------------ read
class _Reader:
    """Read-only access to one decompressed buffer."""

    __slots__ = ("raw", "view", "table", "perm", "kids", "n", "tidy", "meta")

    def __init__(self, raw):
        if len(raw) < _HEADER.size:
            raise ValueError("not a flat structure")
        (magic, flags, n, table_off, perm_off, kids_off, nkids, _keys_off,
         meta_off, meta_len, _payloads_off) = _HEADER.unpack_from(raw, 0)
        if magic != _MAGIC:
            raise ValueError("not a flat structure")
        view = memoryview(raw)
        self.raw, self.view, self.n, self.tidy = raw, view, n, bool(flags & _TIDY)
        self.table = view[table_off:table_off + _ROW.size * n].cast("I")
        self.perm = view[perm_off:perm_off + 4 * n].cast("I")
        self.kids = view[kids_off:kids_off + 4 * nkids].cast("I")
        self.meta = view[meta_off:meta_off + meta_len]

    def key_bytes(self, i):
        offset = self.table[8 * i]
        return self.raw[offset:offset + self.table[8 * i + 1]]

    def pair(self, i):
        block_type, _, block_id = self.key_bytes(i).decode().partition("\0")
        return block_type, block_id

    def find(self, key):
        """The position of a (block_type, block_id) key, or -1."""
        if not isinstance(key, tuple) or len(key) != 2 or type(key[0]) is not str or type(key[1]) is not str:
            return -1
        try:
            wanted = _key_bytes(key)
        except UnicodeEncodeError:
            return -1
        perm = self.perm
        i = bisect_left(range(self.n), wanted, key=lambda j: self.key_bytes(perm[j]))
        if i < self.n and self.key_bytes(perm[i]) == wanted:
            return perm[i]
        return -1

    def positions_of_type(self, block_type):
        """Positions of every block of one type, in their original order."""
        low_key, high_key = f"{block_type}\0".encode(), f"{block_type}\1".encode()
        sorted_keys = range(self.n)
        perm = self.perm
        low = bisect_left(sorted_keys, low_key, key=lambda j: self.key_bytes(perm[j]))
        high = bisect_left(sorted_keys, high_key, lo=low, key=lambda j: self.key_bytes(perm[j]))
        return sorted(perm[low:high])

    def parent(self, i):
        parent = self.table[8 * i + 6]
        return None if parent == _NONE else parent

    def build(self, i, key_at):
        """A new BlockData for the block at position i."""
        row = 8 * i
        table = self.table
        offset = table[row + 2]
        block = pickle.loads(self.view[offset:offset + table[row + 3]])
        if table[row + 7] & _CHILDREN_IN_KIDS:
            start = table[row + 4]
            block.fields["children"] = [key_at(kid) for kid in self.kids[start:start + table[row + 5]]]
        return block


def loads(data):
    """Decode a cache value written by dumps(): the structure, with ``blocks`` as a FlatBlocks."""
    reader = _Reader(_decompress(data))
    structure = pickle.loads(reader.meta)
    structure["blocks"] = FlatBlocks(reader)
    return structure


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
    """

    __slots__ = ("_reader", "_built", "_keys", "_dict")

    def __init__(self, reader):
        self._reader = reader
        self._built = {}
        self._keys = [None] * reader.n
        self._dict = None

    @property
    def tidy(self):
        """True while parent and type lookups can use the table (see parent_of, keys_of_type)."""
        return self._dict is None and self._reader.tidy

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
        key = self._key(i)
        block = self._built.get(key)
        if block is None:
            # setdefault: if two threads build the same block, both get the one that was kept
            block = self._built.setdefault(key, self._reader.build(i, self._key))
        return block

    def _iter_items(self):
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

    # -- lookups that read the table instead of every block; only while ``tidy``
    def parent_of(self, block_key):
        """The block's only parent, or None (no parent, or not in the structure)."""
        assert self.tidy
        i = self._reader.find(block_key)
        if i < 0:
            return None
        parent = self._reader.parent(i)
        return None if parent is None else self._key(parent)

    def parents_mapping(self):
        """{child: [parent]}, as SplitMongoModuleStore.build_block_key_to_parents_mapping returns."""
        assert self.tidy
        mapping = defaultdict(list)
        for i in range(self._reader.n):
            parent = self._reader.parent(i)
            if parent is not None:
                mapping[self._key(i)].append(self._key(parent))
        return mapping

    def keys_of_type(self, block_type):
        """Keys of every block of one type, in the structure's order."""
        assert self.tidy
        return [self._key(i) for i in self._reader.positions_of_type(block_type)]
