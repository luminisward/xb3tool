#!/usr/bin/python3
#
# Parse tables from Xenoblade 3 or Xenoblade X Definitive Edition BDAT
# files into per-table HTML files.  The core logic can be used for BDATs
# from Xenoblade X or later (Xenoblade X requires adding support for
# big-endian data).
#
# Requires Python 3.7 or later.
#
# Public domain, share and enjoy.
#

import argparse
import csv
from collections import namedtuple
import enum
import glob
import os
import re
import struct
import sys

########################################################################
# Utility functions

def u16(data, offset): return struct.unpack('<H', data[offset:offset+2])[0]
def u32(data, offset): return struct.unpack('<I', data[offset:offset+4])[0]

def islistlike(x):
    """Return whether x is a list-like type (list or tuple)."""
    return isinstance(x, list) or isinstance(x, tuple)

def murmur32(s):
    """Return the 32-bit Murmur3 hash of s using seed 0."""
    c1 = 0xCC9E2D51
    c2 = 0x1B873593
    c3 = 0x85EBCA6B
    c4 = 0xC2B2AE35
    r1 = 15
    r2 = 13
    s3 = 16
    s4 = 13
    s5 = 16
    m = 5
    n = 0xE6546B64

    s = s.encode('utf-8')
    l = len(s)
    hash = 0
    i = 0
    while i+4 <= l:
        k = struct.unpack('<I', s[i:i+4])[0]
        i += 4
        k = (k * c1) & 0xFFFFFFFF
        k = ((k << r1) | (k >> (32-r1))) & 0xFFFFFFFF
        k = (k * c2) & 0xFFFFFFFF
        hash ^= k
        hash = ((hash << r2) | (hash >> (32-r2))) & 0xFFFFFFFF
        hash = (hash * m + n) & 0xFFFFFFFF
    if i < l:
        s += b'\0\0\0'
        k = struct.unpack('<I', s[i:i+4])[0]
        k = (k * c1) & 0xFFFFFFFF
        k = ((k << r1) | (k >> (32-r1))) & 0xFFFFFFFF
        k = (k * c2) & 0xFFFFFFFF
        hash ^= k
    hash ^= l
    hash ^= hash >> s3
    hash = (hash * c3) & 0xFFFFFFFF
    hash ^= hash >> s4
    hash = (hash * c4) & 0xFFFFFFFF
    hash ^= hash >> s5
    return hash


########################################################################
# String unhashing

def unhash(hash, default=None, extra_hashes=None):
    """Return the string corresponding to a hash, or the default if unknown.

    Parameters:
        hash: 32-bit hash value to unhash.
        default: Value to return if the corresponding string is unknown.
        extra_hashes: Additional table in which to look up the hash if it
            is not found in the global hash map.

    Return value:
        Unhashed string, or default if the hash value could not be unhashed.
    """
    value = hashes.get(hash)
    if value is None and extra_hashes:
        value = extra_hashes.get(hash)
    return value if value is not None else default


# Resolve relative to this script so imports and other working directories work.
DEFAULT_HASH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'xeno-bdat-hash')
hashes = {0: ''}


def load_hashes(hash_dir, game='xb3'):
    """Read the game catalog, ignoring unresolved (empty) values."""
    if game not in ('xb3', 'xbx'):
        raise ValueError(f'Unsupported hash catalog: {game}')
    result = {0: ''}
    path = os.path.join(hash_dir, f'{game}_hashes.all.csv')
    with open(path, encoding='utf-8-sig', newline='') as f:
        reader = csv.reader(f, strict=True)
        for row in reader:
            location = f'{path}:{reader.line_num}'
            if len(row) != 2 or not re.fullmatch(r'[0-9A-Fa-f]{8}', row[0]):
                raise ValueError(f'{location}: Expected HASH,string with an 8-digit hexadecimal hash')
            hash = int(row[0], 16)
            word = row[1]
            if not word:
                continue
            # XBX uses "name | alias" for genuine Murmur3 collisions.
            # The parser needs one name; use the first after validating all.
            words = [word] if murmur32(word) == hash else word.split(' | ')
            for candidate in words:
                if murmur32(candidate) != hash:
                    raise ValueError(f'{location}: murmur32({candidate!r}) != 0x{hash:08X}')
            word = words[0]
            if hash in result and result[hash] != word:
                raise ValueError(f'{location}: Hash collision on 0x{hash:08X}: {result[hash]!r} and {word!r}')
            result[hash] = word
    return result


# Field names are unhashed while a table is parsed, so a field whose hash was
# missing from the catalog when it was written below is spelled
# "field_XXXXXXXX".  A later catalog update silently leaves that placeholder
# out of sync with the parsed name, so these helpers re-resolve the
# placeholder against the catalog instead of trusting the stale source text.
_fallback_field_re = re.compile(r'field_([0-9A-Fa-f]{8})$')


def catalog_field_name(name):
    """Return the catalog spelling of an unresolved field placeholder.

    Names that are not placeholders, and placeholders the catalog still does
    not resolve, are returned unchanged.
    """
    match = _fallback_field_re.fullmatch(name)
    if match is None:
        return name
    resolved = unhash(int(match.group(1), 16))
    return resolved if resolved else name


def rename_catalog_field_keys(mapping, renamed):
    """Rename placeholder keys of a field-name mapping in place.

    Each rename is recorded in the renamed dict so the caller can report the
    names that are now available in the source.
    """
    if not mapping:
        return
    for name in list(mapping):
        catalog_name = catalog_field_name(name)
        if catalog_name == name:
            continue
        renamed[name] = catalog_name
        # Never let a stale placeholder shadow an explicitly named entry.
        mapping.setdefault(catalog_name, mapping.pop(name))


def report_adopted_field_names(renamed):
    """Warn about placeholders that the catalog can now resolve."""
    if not renamed:
        return
    changes = ', '.join(f'{old} -> {new}'
                        for old, new in sorted(renamed.items()))
    print(f'Warning: hash catalog resolved {len(renamed)} field name(s);'
          f' update bdat.py: {changes}', file=sys.stderr)


def adopt_catalog_field_names(resolver):
    """Replace stale field placeholders in a resolver's cross-references.

    Cross-reference tables are keyed by field name, and a name only exists
    once its hash is in the catalog.  Rewriting the keys here keeps the
    references working after a catalog update, without having to edit the
    source.  The returned dict maps each updated placeholder to its catalog
    name.
    """
    renamed = {}
    rename_catalog_field_keys(resolver.field_xrefs, renamed)
    for xrefs in resolver.table_re_xrefs.values():
        rename_catalog_field_keys(xrefs, renamed)
    for info in resolver.table_info.values():
        rename_catalog_field_keys(info.xrefs, renamed)
    report_adopted_field_names(renamed)
    return renamed


_bdat_unhash_initted = False
def init_unhash(hash_dir=None, game='xb3'):
    """Initialize the string unhasher.

    Load the game CSV from hash_dir (default: the xeno-bdat-hash submodule),
    then add dynamically generated strings. Library callers
    parsing XBX must call init_unhash(game='xbx') before parsing any tables.
    A custom directory or game must be supplied on the first call.

    This should be called before any calls to unhash().  The Bdat class
    will take care of calling this routine if needed for table parsing, so
    users of Bdat need not call it directly.
    """
    global _bdat_unhash_initted
    if _bdat_unhash_initted:
        return
    hashes.update(load_hashes(
        hash_dir if hash_dir is not None else DEFAULT_HASH_DIR, game))

    # Data for map/gimmick table name generation
    map_names = [e for l in [
        # Regular maps (note that not all numbers are used)
        [f"ma{i+1:02}a" for i in range(80)],
        # Challenge battle maps (one for each challenge)
        [f"ma25a_{i+1:02}" for i in range(20)],
        # Challenge gauntlet maps (one for each challenge)
        [f"ma25a_{i+50:02}" for i in range(10)],
        # Debug/cutscene/unused/unknown maps
        ["gmk_test", "ma0101", "ma90a",
        "ma04a_demo", "ma09a_demo", "ma15a_demo",
        "ma90gmk", "ma90a_ai_test", "ma90a_pl_test",
        "ma90a_ts_test", "ma90a_ok_test", "ma90a_sz_test",
        "ma90a_kn_test", "ma0000", "mob_gmk_test", "debug_map"]
    ] for e in l]
    gimmick_types = [
        "Affordance",
        "AreaBattle",
        "BGM",
        "BlackMist",
        "Collection",
        "Corpse",
        "Door",
        "Elevator",
        "ElevatorCSw",
        "ElevatorDoor",
        "ElevatorSw",
        "EnemyAff",
        "EnemyDead",
        "EnemyFogPop",
        "EnemyPop",
        "EnemyWave",
        "EtherPoint",
        "EtherSphere",
        "Event",
        "EyepatchArea",
        "FieldLock",
        "FixedMob",
        "FlowEvent",
        "FootPrint",
        "Gas", # doesn't seem to be used, but "gimmickGas" is a valid table
        "Grave",
        "IconLocator",
        "Interest",
        "JumpPortal",
        "KizunaEvent",
        "Location",
        "MapJumpList",
        "Mob",
        "Object",
        "Precious",
        "Preload",
        "Puzzle",
        "SDropping",
        "SE",
        "Schedule",
        "TreasureBox",
        "WalkEvent",
        "Weather",
    ]

    # Generate gimmick table name hashes
    for map in map_names:
        for gmk_type in gimmick_types:
            table_name = f'{map}_GMK_{gmk_type}'
            hash = murmur32(table_name)
            if hash in hashes and hashes[hash] != table_name:
                raise Exception(f'Gimmick table hash collision: [{table_name}] collides with [{hashes[hash]}]')
            hashes[hash] = table_name

    # Add hashes for empty "gimmickXXX"-style tables.
    # Note: some tables may not follow this format,
    # e.g. "gimmickElevatorCallSwitch" rather than "gimmickElevatorCSw"
    for gmk_type in gimmick_types:
        empty_name = f'gimmick{gmk_type}'
        hash = murmur32(empty_name)
        if hash in hashes and hashes[hash] != empty_name:
            raise Exception(f'Gimmick table hash collision: [{empty_name}] collides with [{hashes[hash]}]')
        hashes[hash] = empty_name

    # Add "*_dlc04" hashes
    for name in list(hashes.values()):
        if not name:
            continue
        for suffix in ['_dlc04', '_DLC04']:
            dlc_name = name + suffix
            dlc_hash = murmur32(dlc_name)
            # Catalog names take precedence over speculative suffix aliases.
            # Generated aliases can also collide; keep the first one.
            hashes.setdefault(dlc_hash, dlc_name)

    # The catalog is complete, so uint_hashes placeholders may now resolve.
    # uint_hashes is keyed by XB3 table names, so another game's catalog
    # would map its hashes to unrelated strings.
    if game == 'xb3':
        adopt_uint_hash_names()

    _bdat_unhash_initted = True


def add_hashes_from_bdat(strings_table, hashmap):
    """Add hashes for strings from the embedded unhashed strings table
    found in some version 2 BDATs into the given hashmap.
    """
    if len(strings_table) < 8:
        return
    tables = []
    type = u32(strings_table, 0)
    size = u32(strings_table, 4)
    tables.append(parse_unhashed_table(type, strings_table[8:size]))
    if len(strings_table) <= size:
        return
    type = u32(strings_table, size)
    new_size = u32(strings_table, size + 4)
    tables.append(parse_unhashed_table(type, strings_table[size+8:size+new_size]))
    assert len(strings_table) == size + new_size

    for table in tables:
        for s in table:
            hash = murmur32(s)
            if hash in hashmap:
                if hashmap[hash] != s:
                    raise ValueError(f'Hash collision on 0x{hash:08X}: {hashes[hash]} {s}')
            else:
                hashmap[hash] = s


def parse_unhashed_table(type, table):
    if type == 1:
        # Row hashes
        string_ptr = u32(table, 0)
    elif type == 2:
        # Column hashes
        string_ptr = 0
    else:
        raise Exception(f'Unknown unhashed table type {type}')
    return [b.decode('utf-8') for b in table[string_ptr:].split(b'\0') if b]


########################################################################
# Miscellaneous data tables

# UINT fields that should be parsed as HSTRINGs (dict of table: [fields])
uint_hashes = {
    'SYS_GimmickLocation': ['field_6C50B44E', 'Option1'],
    'SYS_GimmickLocation_dlc04': ['field_6C50B44E', 'Option1'],
    '8F29BCAF': ['LocationBdat', 'field_5177BA21'],
    'C5C5F70E': ['FormationTopWindow', 'FormationCooking', 'field_07F1CB46',
                 'FormationMeal', 'FormationBriefing', 'FormationCookingAction',
                 'FormationTraining'],
    'DF563EF6': ['LocationBdat', 'field_5177BA21']
}


def adopt_uint_hash_names():
    """Replace stale field placeholders in the uint_hashes table.

    The parser consults this table by parsed field name, so a placeholder
    that the catalog can now resolve would stop forcing the UINT field to be
    read as a string reference.
    """
    renamed = {}
    for fields in uint_hashes.values():
        for index, field in enumerate(fields):
            catalog_name = catalog_field_name(field)
            if catalog_name != field:
                renamed[field] = catalog_name
                fields[index] = catalog_name
    report_adopted_field_names(renamed)
    return renamed


# Integer fields that should be printed in hexadecimal (set of fields,
# applied to all tables)
hex_fields = set([
    # Event text table fields
    'talkattr',
    'talkattr2',
    'talkattr3',
])


########################################################################
# BDAT table parser

class BdatValueType(enum.Enum):
    """Enumeration of value types."""
    BOOL = 0  # Not in actual data; used internally for flag fields.
    UINT8 = 1
    UINT16 = 2
    UINT32 = 3
    SINT8 = 4
    SINT16 = 5
    SINT32 = 6
    STRING = 7
    FLOAT32 = 8
    HSTRING = 9  # 32-bit Murmur3 hashed string (introduced in XC3)
    PERCENT = 10  # Signed byte * 0.01 (introduced in XC3)
    UNK_11 = 11  # FIXME: unknown 4-byte type (introduced in XC3)
    UNK_12 = 12  # FIXME: unknown 1-byte type (introduced in XC3)
    UNK_13 = 13  # FIXME: unknown 2-byte type (introduced in XC3)


class BdatFieldType(enum.Enum):
    """Enumeration of field types.

    BDAT version 1 supported array-type and bitfield-type fields; this
    enumeration is used to represent those different field types.  This
    functionality was removed in BDAT version 2, in which every field is
    a scalar.
    """
    SCALAR = 1
    ARRAY = 2
    FLAG = 3  # Rewritten to SCALAR/BOOL internally for simplicity.


class BdatField(object):
    """Class describing a single field of a BDAT table."""

    def __init__(self, name, field_type, value_type, array_size=None):
        assert isinstance(name, str)
        assert isinstance(field_type, BdatFieldType)
        assert isinstance(value_type, BdatValueType)
        self._name = name
        self._field_type = field_type
        self._value_type = value_type
        self._array_size = array_size

    @property
    def name(self):
        """The name of this field."""
        return self._name

    @property
    def field_type(self):
        """The field type (scalar, array, flag) of this field."""
        return self._field_type

    @property
    def value_type(self):
        """The value type (int, string, ...) of this field."""
        return self._value_type

    @property
    def array_size(self):
        """The length of this array field.  None if not an array field."""
        return self._array_size

    def is_id(self):
        """Whether this field can be interpreted as a row ID"""
        return self.name in ('ID', 'label') and self.value_type == BdatValueType.HSTRING


class BdatTable(object):
    """Class wrapping a single table from a BDAT file."""

    global _global_hashmap
    _global_hashmap = {}
    KEEP_COLLISIONS = False

    @staticmethod
    def global_id_lookup(id):
        """Return the table and row index corresponding to the given ID."""
        return _global_hashmap.get(id, (None, None))

    def __init__(self, name, fields, rows):
        """Initialize a BdatTable instance.

        Parameters:
            name: Table name.
            fields: List of table fields (BdatField instances).
            rows: List of data rows.  Each row must be a list containing
                one value for each element of "fields".
        """
        assert isinstance(name, str)
        assert len(name) > 0
        for row in rows:
            assert len(row) == len(fields)
            for i in range(len(fields)):
                if fields[i].array_size is not None:
                    assert islistlike(row[i])
                    assert len(row[i]) == fields[i].array_size
        self._name = name
        self._fields = fields
        self._rows = rows
        self._refs = [None] * len(rows)
        self._hashid_map = {}
        self._hashid_field_map = [None] * len(fields)
        try:
            if self._fields[1].is_id():
                for row in range(len(self._rows)):
                    id = self._rows[row][1]
                    self._hashid_map[id] = row
                    if not BdatTable.KEEP_COLLISIONS and id in _global_hashmap:
                        # Don't bother warning about these because
                        # murmur3 generates Very Many of them
                        #print(f'Global ID collision: {id}', file=sys.stderr)
                        _global_hashmap[id] = (None, None)
                    else:
                        _global_hashmap[id] = (self._name, row)
        except ValueError:
            pass

    @property
    def name(self):
        """The name of this table."""
        return self._name

    @property
    def num_fields(self):
        """The number of fields in this table."""
        return len(self._fields)

    @property
    def num_rows(self):
        """The number of rows in this table."""
        return len(self._rows)

    def field(self, index):
        """Return the given field in this table."""
        assert index >= 0 and index < len(self._fields)
        return self._fields[index]

    def field_index(self, name, allow_missing=False):
        """Return the index of the given field in this table.  The first
        field (index 0) is not considered.

        If the table has multiple fields with the same index, the first one
        is returned.

        If the specified field is not found:
           - If allow_missing is true, None is returned.
           - If allow_missing is false, a ValueError is raised.
        """
        for i in range(1, len(self._fields)):
            if self._fields[i].name == name:
                return i
        if allow_missing:
            return None
        raise ValueError(f'Field {name} not found in table {self._name}')

    def id_to_row(self, id, field_index=None):
        """Return the row index corresponding to the given numeric or hash ID.

        If id is an int, the row index returned is id - base_id (the base ID
        encoded in the table).  Otherwise id must be a string of the form
        <HASH_VAL> (HASH_VAL being 8 uppercase hexadecimal digits), and the
        row index returned is the row whose hash-type ID value is the given
        hash value.

        If field_index is specified, id must be a hash string, and
        field_index gives the index of the field to use as the row key.
        That field must be of type HSTRING.

        If id is out of range (when numeric) or not found (when a hash),
        None is returned.
        """
        if self.num_rows == 0:
            return None
        if field_index is None:
            if isinstance(id, int):
                row_index = id - self._rows[0][0]
                if row_index >= 0 and row_index < len(self._rows):
                    return row_index
                return None
            else:
                assert isinstance(id, str)
                return self._hashid_map.get(id)
        else:
            assert field_index > 0 and field_index < self.num_fields
            if not self._hashid_field_map[field_index]:
                self._hashid_field_map[field_index] = {}
                for row in range(len(self._rows)):
                    val = self._rows[row][field_index]
                    if isinstance(val, tuple):
                        val = val[0]
                    self._hashid_field_map[field_index][val] = row
            return self._hashid_field_map[field_index].get(id)

    def get(self, row, field, raw=False):
        """Return the content of the given cell.

        Parameters:
            row: Row index.
            field: Field index.
            raw: If True, return the original value of the cell (before
                any set() calls).
        """
        assert row < len(self._rows)
        assert field < len(self._fields)
        if isinstance(self._rows[row][field], tuple):
            return self._rows[row][field][0 if raw else 1]
        else:
            return self._rows[row][field]

    def set(self, row, field, value, link_table=None, link_row=None):
        """Set the content of the given cell to the given value and optional
        table link.  If link_table is given but link_row is None, a link
        will be made to the table itself rather than a row within the table.

        Parameters:
            row: Row index.
            field: Field index.
            value: Value to set.
            link_table: Name of table to which to link, or None.
            link_row: ID of row to which to link, or None.
        """
        assert row < len(self._rows)
        assert field < len(self._fields)
        assert value is not None
        if isinstance(self._rows[row][field], tuple):
            initial_value = self._rows[row][field][0]
        else:
            initial_value = self._rows[row][field]
        if link_table:
            assert isinstance(link_table, str)
            self._rows[row][field] = (initial_value, value,
                                      link_table, link_row)
        else:
            self._rows[row][field] = (initial_value, value)

    def addref(self, row, ref_name, ref_row_id, ref_text):
        """Add a reference to the given row from the named table and row.

        Parameters:
            row: Row in this table which is referenced.
            ref_name: Name of the referencing table.
            ref_row_id: ID of the referencing row in the referencing table.
            ref_text: Text to use for the reference link.
        """
        assert row < len(self._rows)
        assert isinstance(ref_name, str)
        if not self._refs[row]:
            self._refs[row] = set()
        self._refs[row].add((ref_name, ref_row_id, ref_text))

    def getrefs(self, row):
        """Return all recorded references to the given row.

        Parameters:
            row: Row for which to return references.

        Return value:
            Set containing all recorded references to this row.  Each
            element of the set is a tuple (name, row_id, text):
                name: Name of the referencing table.
                row_id: ID of the referencing row in the referencing table.
                text: Text to use for the reference link.
        """
        assert row < len(self._rows)
        return set(self._refs[row]) if self._refs[row] else None

    # Styling/scripting adapted from https://github.com/Thealexbarney/XbTool
    _HTML_HEADER = """<?xml version="1.0" encoding="UTF-8" ?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml" {LANG}>
<head>
  <meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
  <meta http-equiv="Content-Style-Type" content="text/css" />
  <title>{TITLE}</title>
  <style type="text/css">
    .nobr {white-space: nowrap;}
    table, th, td {border: 1px solid #000000; border-collapse: collapse;}
    table {border-width: 3px;}
    th, td {padding: 0.1em 0.2em;}
    tr.head th, tr.head td {border-bottom-width: 3px;}
    th.colbreak, td.colbreak {border-right-width: 3px;}
    th {text-align: center; position: sticky; top: -1px; background-color: #F0F0F0;}
    .side {position: sticky; left: -1px; background-color: #F0F0F0;}
    th.side {z-index: 3;}
    td {text-align: left;}
    td.right {text-align: right;}
    .sortable tbody tr:nth-child(odd) {background: #F5F5F5;}
    .sortable th {background: #E4E4E4; cursor: pointer; white-space: nowrap; vertical-align: middle;}
    .sortable th.dir-d::after {content:" ▾"; vertical-align: inherit;}
    .sortable th.dir-u::after {content:" ▴"; vertical-align: inherit;}
    :target td {background-color: #CCCCCC !important;}
  </style>
  <script type="text/javascript">
    function offsetAnchor() {
      if (location.hash.length !== 0) {
        window.scrollTo(window.scrollX, window.scrollY - document.getElementById("header").clientHeight);
      }
    }
    window.addEventListener("hashchange", offsetAnchor);
    window.setTimeout(offsetAnchor, 1);

    // Sort helper to get the displayed cell text without HTML markup.
    function cellText(td) {
      return td.textContent;
    }

    // Sort a table.  Also updates column header sort indicators.
    // table: <table> element of table to sort
    // column: column index (zero-based)
    // dataType: 0 = int, 1 = float, 2 = string
    // dir: >0 to sort ascending, <0 to sort descending
    function sortTable(table, column, numericType, dir) {
      for (var c = 0; c < table.rows[0].cells.length; c++) {
        var th = table.rows[0].cells[c];
        th.classList.remove("dir-u");
        th.classList.remove("dir-d");
        if (c == column) {
          th.classList.add(dir>0 ? "dir-u" : "dir-d");
        }
      }
      var parse, cmp;
      if (numericType == 0) {
        parse = function(a) {return a=="" ? 0 : parseInt(a);}
        cmp = function(a, b) {return a<b ? -dir : a>b ? dir : 0};
      } else if (numericType == 1) {
        parse = function(a) {return a=="" ? 0 : parseFloat(a);}
        cmp = function(a, b) {return a<b ? -dir : a>b ? dir : 0};
      } else {
        parse = function(a) {return a;}
        var strcmp = {STR_COMPARE};
        cmp = function(a, b) {return dir * strcmp(a, b);}
      }
      var rows = Array.prototype.slice.call(table.querySelectorAll("tr"), 1);
      rows.sort(function(a, b) {return cmp(parse(cellText(a.cells[column])),
                                           parse(cellText(b.cells[column])));});
      rows.forEach(function(tr) {table.appendChild(tr);});
    }

    // Wrapper for use as column header click handler.
    function sortColumn(th, column, dataType) {
      sortTable(th.parentElement.parentElement, column,
                dataType, th.classList.contains("dir-u") ? -1 : 1);
    }
  </script>
</head>
<body>
  <table class="sortable">
    <h2>{TITLE}</h2>
"""

    _HTML_FOOTER = """  </table>
</body>
</html>
"""

    def print(self, language=None):
        """Return a string containing this table in HTML format.

        Parameters:
            language: ISO language code for HTML header, or None if not known.
        """
        s = self._HTML_HEADER.replace('{TITLE}', self.name)
        if language is not None:
            s = s.replace('{LANG}', f'lang="{language}" xml:lang="{language}"')
            s = s.replace('{STR_COMPARE}',
                          f'Intl.Collator("{language}").compare;')
        else:
            s = s.replace('{LANG}', '')
            s = s.replace('{STR_COMPARE}',
                          'function(a,b) {return a<b ? -1 : a>b ? 1 : 0;}')
        s += '    <tr id="header">\n'
        s += '      <th class="side dir-u" onclick="sortColumn(this, 0, 0)">ID</th>\n'
        s += '      <th>Referenced By</th>\n'
        col_index = 2

        def sort_type(field_index):
            field = self._fields[field_index]
            if field.value_type in (BdatValueType.STRING,
                                    BdatValueType.HSTRING,
                                    BdatValueType.UNK_11,
                                    BdatValueType.UNK_12,
                                    BdatValueType.UNK_13):
                return 2
            if field.value_type in (BdatValueType.FLOAT32,
                                    BdatValueType.PERCENT):
                return 1
            # Cross-reference and text resolution can change the displayed
            # value from a numeric ID into a string.  Sort by what the HTML
            # cell actually shows, not only by the original BDAT type.
            for row in self._rows:
                value = row[field_index]
                if isinstance(value, tuple):
                    value = value[1]
                if isinstance(value, str) and value != '':
                    return 2
            return 0

        for field_index, field in enumerate(self._fields[1:], 1):
            if field.array_size is None:
                numeric_type = sort_type(field_index)
                s += f'      <th onclick="sortColumn(this, {col_index}, {numeric_type})">{field.name}</th>\n'
                col_index += 1
            else:
                s += f'      <th colspan="{field.array_size}">{field.name}</th>\n'
                col_index += field.array_size
        s += '    </tr>\n'
        for i in range(len(self._rows)):
            row = self._rows[i]
            id = row[0]
            s += f'    <tr id="{id}">\n'
            s += f'      <td class="side">{id}</td>\n'
            if self._refs[i]:
                s += f'      <td>\n'
                s += f'        <details>\n'
                s += f'          <summary>{len(self._refs[i])} refs</summary>\n'
                br = '     '
                for ref in sorted(self._refs[i], key=BdatTable._refkey):
                    s += f'          {br}<a href="{ref[0]}.html#{ref[1]}">{ref[0]}#{ref[2]}</a>\n'
                    br = '<br/>'
                s += f'        </details>\n'
                s += f'      </td>\n'
            else:
                s += f'      <td></td>\n'
            for i in range(1, len(self._fields)):
                if self._fields[i].array_size is None:
                    values = (row[i],)
                else:
                    values = row[i]
                for value in values:
                    if isinstance(value, tuple) and len(value) >= 4:
                        if value[3] is not None:
                            node = f'#{value[3]}'
                        else:
                            node = ''
                        value_str = (f'<a href="{value[2]}.html{node}">'
                                     + self._print_value(value[1], self._fields[i], language)
                                     + '</a>')
                    else:
                        if isinstance(value, tuple):
                            value = value[1]
                        if self._fields[i].name in hex_fields:
                            value = f'0x{value:X}'
                        value_str = self._print_value(value, self._fields[i], language)
                    s += f'      <td>{value_str}</td>\n'
            # end for
            s += '    </tr>\n'
        s += self._HTML_FOOTER
        return s

    @staticmethod
    def _refkey(x):
        """Key generator for sorting references."""
        if isinstance(x[1], int) or x[1].isdecimal():
            return f'{x[0]}#{x[1]:10d}'
        else:
            return f'{x[0]}#{x[1]}'

    def _print_value(self, value, field, language):
        """Return the given value formatted for HTML."""
        if value is None:
            s = ''
        elif field.value_type == BdatValueType.FLOAT32:
            s = f'{value:.6g}'
        else:
            s = str(value)
        s = self._quote(s)
        if language and language[:2] in ('ja', 'ko', 'zh'):
            s = self._debreak_cjk(s)
        return s

    @staticmethod
    def _quote(s):
        """Return the given string quoted according to HTML rules."""
        s = s.replace('&', '&amp;')
        s = s.replace('<', '&lt;')
        s = s.replace('>', '&gt;')
        s = s.replace('\n', '<br />')
        return s

    @staticmethod
    def _debreak_cjk(s):
        """Suppress line breaking in CJK text.

        As a simple heuristic, we treat any character in the range
        U+3001..U+9FFF as a CJK character and any span of non-blank ASCII
        (halfwidth or fullwidth) and CJK characters containing at least one
        CJK character as CJK text (thus covering the case of mixed Japanese
        text and Arabic numerals, for example).

        The text is assumed to have already been HTMLized, so angle
        brackets are treated as terminating a run of text.
        """
        cjk = '\u3001-\u9FFF'
        ascii = '!-;=?-~\uFF01-\uFF5E'  # excludes space, '<', and '>'
        return re.sub(f'([{ascii}{cjk}]*[{cjk}][{ascii}{cjk}]*)',
                      r'<span class="nobr">\1</span>', s)


class Bdat(object):
    """Class wrapping a BDAT file."""

    def __init__(self, path, verbose=0):
        """Initialize a Bdat instance.

        Parameters:
            path: Pathname of the BDAT file.
            verbose: Verbosity level for parse status messages.

        Raises:
            OSError: Raised if the file cannot be read.
            ValueError: Raised if a parsing error is encountered.
        """
        self.path = path  # For external reference.
        self.name = os.path.basename(path)  # For external reference.
        with open(path, 'rb') as f:
            self._tables = self._parse(f.read(), verbose)

    def tables(self):
        """Return a list of tables contained in this BDAT file."""
        return list(self._tables)  # Make a copy.

    @staticmethod
    def load_debug_strings(path, verbose):
        """Load debug strings embedded in version 2 (XC3/XCXDE) BDAT files
        and add them to the global hashmap.

        Debug strings will also be loaded into a local hashmap for each
        file; this routine should be called for IDs which are expected to
        be referenced from other files, but should not be called on (for
        example) individual event message files to reduce the risk of
        collisions in the global hashmap.

        Parameters:
            path: Path to BDAT file to read.
            verbose: True to print messages for each table with debug strings.
        """
        init_unhash()
        name = os.path.basename(path)
        with open(path, 'rb') as f:
            data = f.read()
        version, table_offsets = Bdat._parse_header(name, data)
        if version != 2:
            return  # Only supported for version 2 files.
        for offset in table_offsets:
            if len(data) < offset+48:
                raise ValueError(f'{name}: Table at 0x{offset:X}: Truncated data or invalid offset')
            if data[offset:offset+4] != b'BDAT' or u32(data, offset+4) != 0x3004:
                raise ValueError(f'{name}: Table at 0x{offset:X}: Invalid header')
            fields_ofs = u32(data, offset+0x18)
            if fields_ofs != 0x30:
                # Found data before columns, should be unhashed strings table
                if verbose:
                    strings_ofs = u32(data, offset+0x28)
                    table_name = u32(data, offset+strings_ofs+1)
                    if table_name != 0:
                        table_name = unhash(table_name, f'{table_name:08X}')
                    else:
                        table_name = self.name.replace('.bdat', '')
                    print(f'Found debug strings in {name}.{table_name}')
                add_hashes_from_bdat(data[offset+0x30:offset+fields_ofs], hashes)

    def _parse(self, data, verbose):
        """Parse the given data as a BDAT file.

        Parameters:
            data: BDAT file data, as a bytes.
            verbose: Verbosity level.

        Return value:
            List containing one BdatTable instance for each table in the file.

        Raises:
            ValueError: Raised on a data format error.
        """
        self._version, table_offsets = Bdat._parse_header(self.name, data)
        return list(self._parse_table(data, offset, verbose)
                    for offset in table_offsets)

    @staticmethod
    def _parse_header(name, data):
        """Parse the header of a BDAT file and return a list of data ranges
        for each table in the file.

        Parameters:
            name: File name (for error messages).
            data: File data.

        Return value:
            A tuple containing [0] = BDAT file version, [1] = list of ints
            giving the byte offset to each embedded table's data.

        Raises:
            ValueError: Raised if the file is not a valid BDAT file.
        """
        if len(data) < 4:
            raise ValueError(f'{name}: File is too short')
        if data[0:4] == b'BDAT':
            if len(data) < 12:
                raise ValueError(f'{name}: File is too short')
            if u32(data, 4) != 0x01001004:
                raise ValueError(f'{name}: Unexpected word 0x4')
            version = 2
            offset = 8
        else:
            version = 1
            offset = 0
        num_tables = u32(data, offset)
        if num_tables <= 0:
            raise ValueError(f'{name}: Invalid table count {num_tables}')
        if len(data) < offset + 8 + 4*num_tables:
            raise ValueError('{name}: File is too short')
        return (version,
                list(u32(data, offset+8+4*i) for i in range(num_tables)))

    def _parse_table(self, data, offset, verbose):
        """Parse a single table from a BDAT file.

        Parameters:
            data: BDAT file data, as a bytes.
            offset: Byte offset of the beginning of the table.
            verbose: Verbosity level.

        Return value:
            BdatTable instance for the table.

        Raises:
            ValueError: Raised on a data format error.
        """
        if self._version == 2:
            return self._parse_table_2(data, offset, verbose)
        else:
            return self._parse_table_1(data, offset, verbose)

    def _parse_table_1(self, data, offset, verbose):
        """Parse a single table from a version 1 (XCX/XC2/XCDE) BDAT file."""
        if len(data) < offset+36:
            raise ValueError(f'Table at 0x{offset:X}: Truncated data or invalid offset')
        if data[offset:offset+4] != b'BDAT':
            raise ValueError(f'Table at 0x{offset:X}: Invalid header')
        (encryption, names_ofs, row_size, hash_ofs, hash_size, rows_ofs,
         row_count, base_id, _, checksum, strings_ofs, strings_size,
         fields_ofs, field_count) = struct.unpack('<HHHHHHHHHHIIHH',
                                                   data[offset+4:offset+36])
        end_ofs = offset + max(hash_ofs + hash_size,
                               rows_ofs + row_size * row_count,
                               strings_ofs + strings_size,
                               fields_ofs + 6 * field_count)
        if len(data) < end_ofs:
            raise ValueError(f'Table at 0x{offset:X}: Truncated data')
        tdata = bytearray(data[offset:end_ofs])

        if encryption == 2:
            self._decrypt(tdata, names_ofs, hash_ofs - names_ofs, checksum)
            self._decrypt(tdata, strings_ofs, strings_size, checksum)
        elif encryption != 0:
            raise ValueError(f'Table at 0x{offset:X}: Invalid encryption flag {encryption}')

        table_name = self._stringz(tdata, names_ofs, hash_ofs)
        if verbose >= 1:
            print(f'[{self.path}] {table_name}')

        fields = [(BdatField('ID', BdatFieldType.SCALAR, BdatValueType.UINT32), None, None)]
        for i in range(field_count):
            info_ofs = u16(tdata, fields_ofs+i*6)
            name = self._stringz(tdata, u16(tdata, fields_ofs+i*6+4))
            field_type = BdatFieldType(tdata[info_ofs+0])
            if field_type == BdatFieldType.FLAG:
                field_type = BdatFieldType.SCALAR
                value_type = BdatValueType.BOOL
                flag_index, flag_mask, parent_ofs = struct.unpack(
                    '<BIH', tdata[info_ofs+1:info_ofs+8])
                parent_info_ofs = u16(tdata, parent_ofs)
                if tdata[parent_info_ofs+0] != BdatFieldType.SCALAR.value:
                    raise ValueError(f"Table {table_name} field {name}: flag field's parent value is not a scalar")
                if tdata[parent_info_ofs+1] == BdatValueType.UINT8.value:
                    flag_size = 1
                elif tdata[parent_info_ofs+1] == BdatValueType.UINT16.value:
                    flag_size = 2
                elif tdata[parent_info_ofs+1] == BdatValueType.UINT32.value:
                    flag_size = 4
                else:
                    raise ValueError(f"Table {table_name} field {name}: flag field's parent value is not an unsigned integer")
                flag_ofs = u16(tdata, parent_info_ofs+2)
                array_size = None
            else:
                value_type = BdatValueType(tdata[info_ofs+1])
                value_ofs = u16(tdata, info_ofs+2)
                flag_ofs = None
                flag_size = None
                flag_mask = None
                if field_type == BdatFieldType.ARRAY:
                    array_size = u16(tdata, info_ofs+4)
                else:
                    array_size = None
            fields.append((BdatField(name, field_type, value_type, array_size), value_ofs, flag_ofs, flag_size, flag_mask))
        # end for

        rows = []
        for i in range(row_count):
            row = [base_id + i]
            for field, value_ofs, flag_ofs, flag_size, flag_mask in fields[1:]:
                if flag_ofs is not None:
                    size = flag_size
                    if size == 1:
                        unpack = 'B'
                    elif size == 2:
                        unpack = 'H'
                    elif size == 4:
                        unpack = 'I'
                    else:
                        assert False
                elif field.value_type == BdatValueType.UINT8:
                    unpack = 'B'
                    size = 1
                elif field.value_type == BdatValueType.UINT16:
                    unpack = 'H'
                    size = 2
                elif field.value_type == BdatValueType.UINT32:
                    unpack = 'I'
                    size = 4
                elif field.value_type == BdatValueType.SINT8:
                    unpack = 'b'
                    size = 1
                elif field.value_type == BdatValueType.SINT16:
                    unpack = 'h'
                    size = 2
                elif field.value_type == BdatValueType.SINT32:
                    unpack = 'i'
                    size = 4
                elif field.value_type == BdatValueType.STRING:
                    unpack = 'I'
                    size = 4
                elif field.value_type == BdatValueType.FLOAT32:
                    unpack = 'f'
                    size = 4
                else:
                    assert False
                if field.array_size is not None:
                    size *= field.array_size
                    unpack = str(field.array_size) + unpack
                value_ofs += rows_ofs + i * row_size
                values = struct.unpack('<'+unpack, tdata[value_ofs:value_ofs+size])
                if field.value_type == BdatValueType.STRING:
                    values = list(self._stringz(tdata, ofs) for ofs in values)
                if flag_ofs is not None:
                    value = ((values[0] & flag_mask) != 0)
                elif field.array_size is not None:
                    value = values
                else:
                    value = values[0]
                row.append(value)
            # end for
            rows.append(row)
        # end for

        return BdatTable(table_name, list(f[0] for f in fields), rows)

    def _parse_table_2(self, data, offset, verbose):
        """Parse a single table from a version 2 (XC3/XCXDE) BDAT file."""
        if len(data) < offset+48:
            raise ValueError(f'Table at 0x{offset:X}: Truncated data or invalid offset')
        if data[offset:offset+4] != b'BDAT' or u32(data, offset+4) != 0x3004:
            raise ValueError(f'Table at 0x{offset:X}: Invalid header')
        # Value at 0x14: unknown, looks like a string hash and is zero in single-table files like msg_*
        # Note that the hash at offset 0x5 in the string table seems to be zero iff the value here at 0x14 is zero
        (field_count, row_count, base_id, _, fields_ofs, hash_ofs, rows_ofs,
         row_size, strings_ofs, strings_size) = \
                struct.unpack('<IIIIIIIIII', data[offset+8:offset+48])
        end_ofs = offset + max(fields_ofs + 3 * field_count,
                               hash_ofs + 8 * row_count,
                               rows_ofs + row_size * row_count,
                               strings_ofs + strings_size)
        if len(data) < end_ofs:
            raise ValueError(f'Table at 0x{offset:X}: Truncated data')
        tdata = bytearray(data[offset:end_ofs])

        init_unhash()
        self.local_hashes = {}
        if fields_ofs != 0x30:
            # Found data before columns, should be unhashed strings table
            add_hashes_from_bdat(tdata[0x30:fields_ofs], self.local_hashes)

        table_name = u32(tdata, strings_ofs+1)
        file_basename = self.name.replace('.bdat', '')
        if table_name != 0:
            # For single-table files like event text tables, the table name
            # is usually the same as the filename.  Check for that case here
            # so we don't need to manually list every table in the hash map.
            if murmur32(file_basename) == table_name:
                table_name = file_basename
            else:
                table_name = unhash(table_name, f'{table_name:08X}',
                                    self.local_hashes)
        else:
            table_name = file_basename
        if verbose >= 1:
            print(f'[{self.path}] {table_name}')

        raw_field_names = tdata[strings_ofs]
        fields = [BdatField('ID', BdatFieldType.SCALAR, BdatValueType.UINT32)]
        for i in range(field_count):
            type = BdatValueType(tdata[fields_ofs+i*3+0])
            name_ofs = u16(tdata, fields_ofs+i*3+1)
            if raw_field_names:
                name = self._stringz(tdata, strings_ofs + name_ofs)
            else:
                name = u32(tdata, strings_ofs + name_ofs)
                name = unhash(name, f'field_{name:08X}', self.local_hashes)
            # Some fields are encoded as UINT32 but are actually references
            # to row IDs in other tables.
            uint_table = uint_hashes.get(table_name)
            if uint_table is not None and name in uint_table:
                type = BdatValueType.HSTRING
            fields.append(BdatField(name, BdatFieldType.SCALAR, type))

        rows = []
        for i in range(row_count):
            row = [base_id + i]
            value_ofs = rows_ofs + i * row_size
            for field in fields[1:]:
                if field.value_type == BdatValueType.UINT8:
                    unpack = 'B'
                    size = 1
                elif field.value_type == BdatValueType.UINT16:
                    unpack = 'H'
                    size = 2
                elif field.value_type == BdatValueType.UINT32:
                    unpack = 'I'
                    size = 4
                elif field.value_type == BdatValueType.SINT8:
                    unpack = 'b'
                    size = 1
                elif field.value_type == BdatValueType.SINT16:
                    unpack = 'h'
                    size = 2
                elif field.value_type == BdatValueType.SINT32:
                    unpack = 'i'
                    size = 4
                elif field.value_type == BdatValueType.STRING:
                    unpack = 'I'
                    size = 4
                elif field.value_type == BdatValueType.FLOAT32:
                    unpack = 'f'
                    size = 4
                elif field.value_type == BdatValueType.HSTRING:
                    unpack = 'I'
                    size = 4
                elif field.value_type == BdatValueType.PERCENT:
                    unpack = 'b'
                    size = 1
                elif field.value_type == BdatValueType.UNK_11:
                    # another string pointer, generally empty
                    unpack = 'I'
                    size = 4
                elif field.value_type == BdatValueType.UNK_12:
                    unpack = 'B'
                    size = 1
                elif field.value_type == BdatValueType.UNK_13:
                    unpack = 'H'
                    size = 2
                else:
                    assert False
                if i == 0 and verbose >= 2:
                    typename = re.sub(r'BdatValueType\.', '',
                                      str(field.value_type))
                    print(f'   (+{value_ofs - rows_ofs}) {field.name}: {typename}')
                value = struct.unpack('<'+unpack, tdata[value_ofs:value_ofs+size])[0]
                value_ofs += size
                if field.value_type == BdatValueType.STRING or field.value_type == BdatValueType.UNK_11:
                    value = self._stringz(tdata, strings_ofs + value)
                elif field.value_type == BdatValueType.HSTRING:
                    value = unhash(value, f'<{value:08X}>', self.local_hashes)
                elif field.value_type == BdatValueType.PERCENT:
                    value *= 0.01
                row.append(value)
            # end for
            rows.append(row)
        # end for

        return BdatTable(table_name, fields, rows)

    def _stringz(self, data, offset, limit = 0):
        """Return a null-terminated UTF-8 string from a data buffer."""
        if limit == 0:
            limit = len(data)
        end = offset
        while end < limit:
            if data[end] == 0:
                return data[offset:end].decode('utf-8')
            end += 1
        raise ValueError(f'Null-terminated string at 0x{offset:X} overruns next data element')

    def _hash(self, s, hash_size = 0):
        """Return the hash value of the given string."""
        value = 0
        for i in range(min(len(s), 8)):
            assert s[i] < 0x80
            value = 7*value + s[i]
        return value % hash_size if hash_size else value

    def _decrypt(self, data, offset, size, key):
        """Decrypt (in place) a section of a BDAT table."""
        if size % 2 != 0:
            raise ValueError(f'Odd size for encrypted section at 0x{offset:X}+0x{size:X}')
        a = (~key >> 8) & 255
        b = ~key & 255
        for i in range(0, size, 2):
            x = data[offset+i+0]
            y = data[offset+i+1]
            data[offset+i+0] ^= a
            data[offset+i+1] ^= b
            a = (a + x) & 255
            b = (b + y) & 255


########################################################################
# XC3/XCXDE label unhashing

def resolve_labels(tables, mode):
    """Unhash row labels (string IDs) in new-style (XC3 and later) tables."""
    gmknames = dict()
    hash_matcher = re.compile(r'^<([0-9A-F]{8})>$')

    objnames = dict()
    if mode == '3':
        hidelist = tables['EVT_HideList']
        for i in range(1,16):
            field = hidelist.field_index(f'hideObj{i:02d}')
            for row in range(hidelist.num_rows):
                name = hidelist.get(row, field)
                if name != '':
                    hash = murmur32(name)
                    if hash in objnames:
                        if objnames[hash] != name:
                            print(f'Warning: object name {name} hash {hash:08X} collides with existing name {hashes[hash]}', file=sys.stderr)
                    else:
                        objnames[hash] = name
                        gmknames[f'<{hash:08X}>'] = name

    # Sort table list for sensible warning output order.
    for table in sorted(tables.values(), key=lambda t: t.name):
        assert table.field(1).is_id()
        if table.name.startswith('msg_cq') or table.name.startswith('msg_ev') or table.name.startswith('msg_tq') or table.name.startswith('msg_nq') or table.name.startswith('msg_sq') or table.name.startswith('msg_tlk'):
            prefix = f'{table.name[4:]}_'
            alt_prefix = None
            # fev cutscene files also follow the same format as tq, nq, sq
            # but we don't have table names bruteforced for those yet, so
            # they are ignored
            if table.name.startswith('msg_tq') or table.name.startswith('msg_nq') or table.name.startswith('msg_sq') or table.name.startswith('msg_tlk'):
                if(table.name[-1].isdigit()):
                    prefix += 'msg'
                else:
                    alt_prefix = prefix + 'msg'
                    prefix = f'{prefix[:-2]}_msg'
            # Already unhashed labels cannot match the hash candidates below.
            labels = {table.get(row, 1): row
                      for row in range(table.num_rows)
                      if hash_matcher.fullmatch(table.get(row, 1))}
            id = 0
            cur_prefix = prefix
            while labels:
                if id >= 10000:
                    if alt_prefix is not None and cur_prefix != alt_prefix:
                        cur_prefix = alt_prefix
                        id = 0
                    else:
                        print(f'Warning: failed to match some row labels in {table.name}',
                              file=sys.stderr)
                        break
                detected_letter = ''
                # Note: As of the time of writing this code it doesn't appear
                # that labels are going past 'c'. Additional values here are
                # just serving as a future-proofing measure.
                bruteforce_alphabet = ['','a','b','c','d','e','f']
                for letter in bruteforce_alphabet:
                    label = f'{cur_prefix}{id:04d}{letter}'
                    hash_str = f'<{murmur32(label):08X}>'
                    row = labels.get(hash_str)
                    if row is not None:
                        table.set(row, 1, label)
                        del labels[hash_str]
                        detected_letter = letter
                        break
                # Only advance the counter if we haven't found a label with
                # a letter.  Otherwise the next label is highly likely to
                # have the same id with different letter
                if detected_letter == '':
                    id += 1

        elif re.match(r'ma..a_GMK_Object', table.name):
            labels = dict()
            for row in range(table.num_rows):
                value = table.get(row, 1)
                m = hash_matcher.match(value)
                if not m:
                    # already unhashed
                    continue
                hash = int(m.group(1), base=16)
                name = objnames.get(hash)
                if name:
                    table.set(row, 1, name)
                else:
                    labels[hash] = row
            prefix = 'MA' + table.name[2:4] + 'AGMK_MAPOBJ'
            id = 0
            while labels:
                if id >= 1000:
                    print(f'Warning: failed to match some row labels in {table.name}',
                          file=sys.stderr)
                    break
                name = f'{prefix}{id:03d}'
                hash = murmur32(name)
                row = labels.get(hash)
                if row is not None:
                    table.set(row, 1, name)
                    del labels[hash]
                    hashstr = f'<{hash:08X}>'
                    if hashstr in gmknames:
                        print(f'Warning: gimmick name {name} hash {hash:08X} collides with existing name {hashes[hash]}', file=sys.stderr)
                    else:
                        gmknames[hashstr] = name
                id += 1

    # SYS_GimmickLocation.GimmickID comes last because we need the dict
    # of gimmick IDs from per-map tables.
    gmk_loc_tables = [tables.get('SYS_GimmickLocation'), tables.get('SYS_GimmickLocation_dlc04')]
    for gmkloc in gmk_loc_tables:
        if not gmkloc:
            continue
        idx_GimmickID = gmkloc.field_index('GimmickID')
        for row in range(gmkloc.num_rows):
            id = gmkloc.get(row, idx_GimmickID)
            if id in gmknames:
                gmkloc.set(row, idx_GimmickID, gmknames[id])


########################################################################
# Table cross-reference resolution
#
# Each supported game's tables are described/handled by a specialization
# of CrossReferenceResolver (see definitions below).

# Type describing a single field reference.
FieldRef = namedtuple('FieldRef',
                      'table field is_text is_table lookup postproc',
                      defaults=(None, None, False, False, None, None))
FieldRef.__doc__ = 'Type describing a single field reference.'
FieldRef.table.__doc__ = \
    """Name of reference target table.

    This may instead be a list of table names, in which case the first
    table with a matching row is used.

    May be omitted if a lookup function is provided.
    """
FieldRef.field.__doc__ = \
    """Name of reference target field.

    May be omitted if a lookup function is provided.
    """
FieldRef.is_text.__doc__ = \
    """True if the reference is a direct text reference.

    For direct text references, no link is made to the target table, and
    the target value is copied directly into the referencing cell (as
    possibly modified by the postproc function).
    """
FieldRef.is_table.__doc__ = \
    """True if the reference is to an entire table rather than a single row.

    In this case, |field| is ignored.

    If no lookup function is given, the referencing field is expected to be
    a string field whose value is the name of the referenced table.
    """
FieldRef.lookup.__doc__ = \
    """Optional value lookup function.

    If specified, this function will be called in place of the default
    behavior of finding the row in |table| whose ID is equal to the
    referencing cell's value and retrieving the value of field |field|
    in that table.

    Parameters:
        tables: Dict of all loaded tables.
        table: Table containing the referencing cell.
        row: Index of row containing the referencing cell.
        field_idx: Index of field (column) containing the referencing cell.
        id: Value of the referencing cell.
        ref: This FieldRef instance.

    Return value: Either the referenced table, or a 2-tuple (table, row)
        including both the table and the row index of the referenced cell.
        If only a table reference is returned, the caller will look up
        the row by calling table.id_to_row(id).  A table value of None or
        'None' (as a string) indicates that no target cell was found; the
        string 'None' suppresses the warning normally printed in this case.
        A row index of -1 indicates that the reference is to the table as a
        whole rather than a specific row.
    """
FieldRef.postproc.__doc__ = \
    """Optional value postprocessing function for text references.

    Receives the value loaded from the referenced field, and returns the
    value to store in the referencing cell.

    This field is ignored for non-text references.

    Parameters:
        value: Value of the referenced cell.
        table: Referencing table.
        row: Index of referencing row.
        tables: Dict of all loaded tables.
    """

def TextRef(table, field='name', lookup=None, postproc=None):
    """Shorthand wrapper for declaring a text reference."""
    return FieldRef(table=table, field=field, is_text=True, lookup=lookup,
                    postproc=postproc)

def TableRef(lookup=None):
    """Shorthand wrapper for declaring a table reference."""
    return FieldRef(is_table=True, lookup=lookup)

# Type containing information about a single table.
TableInfo = namedtuple('TableInfo', 'xrefs re_xrefs row_name',
                       defaults=(None, None, None))
TableInfo.__doc__ = 'Type containing information about a single table.'
TableInfo.xrefs.__doc__ = 'Optional dict mapping field names to FieldRefs.'
TableInfo.re_xrefs.__doc__ = \
    """Optional dict mapping field name patterns to FieldRefs.

    If a field name matches a pattern in this dict, the corresponding
    FieldRef will be applied, unless the field name is also present in
    xrefs (in which case the latter will take precedence).  Behavior is
    undefined if multiple patterns match the same field.
    """
TableInfo.row_name.__doc__ = \
    """Optional name of a field containing row names.

    If not None, the value of this field for a given row (if not empty)
    will be copied into cells which reference the row.
    """

# Class describing cross-references among a set of tables.
# This doesn't really need to be a class the way we've implemented it,
# but it's a convenient way to encapsulate everything in one place.
class CrossReferenceResolver(object):
    """Base class for declaring cross-references among a set of tables.

    For any given table and field, the first found FieldRef from the
    following list is applied:
        (1) table_info[table].xrefs
        (2) table_info[table].re_xrefs
        (3) table_re_xrefs
        (4) field_xrefs
    Any lower-precedence FieldRefs are ignored; so, for example, a FieldRef
    defined for a field in field_xrefs can be overridden for a specific
    table by specifying the same field in a TableInfo for that table.
    This check is done separately for each field, so, for example, a
    TableInfo defining a reference on field A does not suppress a
    field_xrefs definition for field B.
    """

    # List of tables which should be processed last when iterating over the
    # table set.  This can be used to ensure that nested references are
    # resolved correctly.  Tables not in this list are processed first in
    # an unspecified order, followed by tables in this list in the order
    # listed.
    delayed_tables = []

    # Dict of field names which are always references to specific tables
    # regardless of where the field name appears, mapping field names to
    # FieldRefs.
    field_xrefs = {}

    # Dict of field references to be applied to a subset of tables.
    # Each key is a regular expression matched against the table name
    # (anchored to both the beginning and the end of the name), and the
    # corresponding value is a dict in the same format as field_xrefs.
    # Behavior is undefined if multiple patterns match the same table and
    # include a FieldRef for the same-named field.
    table_re_xrefs = {}

    # Dict of table information, mapping table names to TableInfos.
    table_info = {}


def resolve_xrefs(tables, resolver):
    """Resolve all cross-references in the given dict of tables."""

    adopt_catalog_field_names(resolver)
    for do_text in (True, False):
        for name, table in tables.items():
            if name not in resolver.delayed_tables:
                resolve_table_xrefs(tables, resolver, name, table, do_text)
        for name in resolver.delayed_tables:
            resolve_table_xrefs(tables, resolver, name, tables[name], do_text)
# end def


def resolve_table_xrefs(tables, resolver, name, table, do_text):
    """Resolve cross-references in a single table."""

    matched_fields = set()
    def do_field(field_idx, target):
        if field_idx not in matched_fields:
            matched_fields.add(field_idx)
            if target:
                resolve_field_xrefs(tables, resolver, table, field_idx,
                                    target, not do_text)
    # end def
    def do_fields(xrefs):
        if not xrefs: return
        for field, target in xrefs.items():
            if (target is not None and target.is_text) == do_text:
                field_idx = table.field_index(field, allow_missing=True)
                if field_idx:
                    do_field(field_idx, target)
    # end def
    def match_fields(re_xrefs):
        if not re_xrefs: return
        for pattern, target in re_xrefs.items():
            if (target is not None and target.is_text) == do_text:
                pattern_re = re.compile(pattern+'$') # FIXME: could cache these
                for field_idx in range(1, table.num_fields):
                    field = table.field(field_idx).name
                    if pattern_re.match(field):
                        do_field(field_idx, target)
    # end def
    def do_row_name(info):
        row_name_idx = table.field_index(info.row_name)
        if info.xrefs:
            target = info.xrefs.get(info.row_name)
            if target and not target.is_text:
                do_field(row_name_idx, target)
        if info.re_xrefs:
            for pattern, target in info.re_xrefs.items():
                if re.match(pattern+'$', info.row_name) and not target.is_text:
                    do_field(row_name_idx, target)
        for pattern, xrefs in resolver.table_re_xrefs.items():
            if re.match(pattern+'$', name):
                target = xrefs.get(info.row_name)
                if target and not target.is_text:
                    do_field(row_name_idx, target)
        target = resolver.field_xrefs.get(info.row_name)
        if target and not target.is_text:
            do_field(row_name_idx, target)
    # end def
    rowname_field = None
    info = resolver.table_info.get(name)
    if info:
        # If the row name field is a link rather than a direct text
        # reference, we need to make sure we look it up first so
        # links in other tables get the correct row name text.
        if info.row_name and not do_text:
            do_row_name(info)
        do_fields(info.xrefs)
        match_fields(info.re_xrefs)
    for pattern, xrefs in resolver.table_re_xrefs.items():
        if re.match(pattern+'$', name):
            do_fields(xrefs)
    do_fields(resolver.field_xrefs)

    if not do_text:
        hash_re = re.compile(r'<([0-9A-F]{8})>$')
        for field_idx in range(2, table.num_fields):
            field = table.field(field_idx)
            if field.name == 'GimmickID' and name.startswith('SYS_GimmickLocation'):
                pass  # This is a key field, so any matches are hash collisions
            elif field.value_type == BdatValueType.HSTRING:
                for row in range(table.num_rows):
                    value = table.get(row, field_idx)
                    if isinstance(value, str):
                        m = hash_re.match(value)
                        row_hash = m.group(0) if m else value
                        target_table_name, target_row = BdatTable.global_id_lookup(row_hash)
                        if target_table_name:
                            target_table = tables[target_table_name]
                            add_xref(resolver, table, row, field_idx,
                                     target_table, target_row)
# end def


def resolve_field_xrefs(tables, resolver, table, field_idx, target, add_link):
    """Resolve cross-references in the given table column."""
    if not field_idx:
        return
    target_tables = target.table
    if not target.lookup and not islistlike(target_tables):
        target_tables = (target_tables,)
    for row in range(table.num_rows):
        id = table.get(row, field_idx)
        if id == 0 or id == '':
            table.set(row, field_idx, '')
            continue
        if target.lookup:
            target_table = target.lookup(tables, table, row, field_idx, id,
                                         target)
            if isinstance(target_table, tuple):
                target_table, target_row = target_table
            elif target_table and target_table != 'None':
                target_row = target_table.id_to_row(id)
            else:
                target_row = None
        elif target.is_table:
            # If the value is a hashed string we can't unhash, strip the
            # angle brackets which were inserted by resolve_labels().
            m = re.match('<([0-9A-F]{8})>$', id)
            target_table = tables.get(m.group(1) if m else id)
            target_row = -1 if target_table else None
        else:
            target_table = None
            target_row = None
            for name in target_tables:
                if name.split('.')[0].startswith('SYS_GimmickLocation'):
                    test_table = tables.get(name.split('.')[0])
                    if test_table:
                        idx_GimmickID = test_table.field_index('GimmickID')
                        test_row = test_table.id_to_row(id, idx_GimmickID)
                    else:
                        test_row = None
                elif len(target) > 2 and target[2] == 'event_name':
                    test_table = tables.get(name)
                    if test_table:
                        hash = murmur32(id)
                        test_row = test_table.id_to_row(f'<{hash:08X}>')
                    else:
                        test_row = None
                else:
                    test_table = tables.get(name)
                    if test_table:
                        test_row = test_table.id_to_row(id)
                    else:
                        test_row = None
                if test_row is not None:
                    if target_row is None:
                        target_table = test_table
                        target_row = test_row
                    else:
                        raise ValueError(f'Duplicate ID {id} in table {target_table.name} (reference from {table.name}#{table.get(row, 0)})')
        if target_row is None:
            # Suppress warning for intentionally unmatching cases
            if target_table == 'None':
                pass
            elif table.name == 'QST_Purpose' and table.field(field_idx).name.startswith('NextPurpose') and (id == 30000 or id == 30001):
                pass  # quest termination flag
            elif table.name == 'QST_TaskTalk' and table.field(field_idx).name == 'TargetID' and re.match(r'^[0-9]+$', id):
                pass
            elif table.name == 'QST_TaskRequest' and table.field(field_idx).name.startswith('ItemSetID') and re.match(r'^[0-9]+$', id):
                pass
            elif table.name == 'BTL_DlArtsList' and table.field(field_idx).name == 'ActNo' and id < 0:
                pass  # "empty field" value
            elif table.name == 'FLD_ConditionList_Segment' and table.field(field_idx).name == 'zoneID1' and id == -1:
                pass  # checks Mira-wide exploration instead of single zone
            elif table.name == 'FLD_questlist' and table.field(field_idx).name.startswith('next_quest_') and (id == 10000 or id == 10001):
                pass  # quest termination flag
            elif table.name == 'NPC_talkSocial' and table.field(field_idx).name == 'uid' and id == -1:
                pass  # placeholder
            else:
                print(f'Warning: {table.name}[{table.get(row, 0)}].{table.field(field_idx).name} ({id}) not matched', file=sys.stderr)
            continue
        if add_link:
            add_xref(resolver, table, row, field_idx, target_table, target_row)
        else:
            value = target_table.get(target_row,
                                     target_table.field_index(target.field))
            if value is None or value == '':
                value = id
            if target.postproc:
                value = target.postproc(value, table, row, tables)
            assert value is not None
            table.set(row, field_idx, value)
# end def


def add_xref(resolver, table, row, field_idx, target_table, target_row):
    """Add a cross-reference from table[row][field_idx] to target_table[target_row].

    If target_row is -1, the reference is taken to be to target_table as a
    whole."""
    if target_row == -1:
        table.set(row, field_idx, table.get(row, field_idx),
                  target_table.name, None)
    else:
        table.set(row, field_idx,
                  get_row_name(resolver, target_table, target_row),
                  target_table.name, target_table.get(target_row, 0))
        target_table.addref(target_row, table.name, table.get(row, 0),
                            get_row_name(resolver, table, row))
# end def


def get_row_name(resolver, table, row):
    """Return the string to use as the given table row's name."""
    info = resolver.table_info.get(table.name)
    if info and info.row_name:
        name_idx = table.field_index(info.row_name)
        value = table.get(row, name_idx)
    elif table.field(1).is_id():
        id = table.get(row, 1)
        value = '' if id.startswith('<') else id
    else:
        value = ''
    if value == '':
        value = table.get(row, 0)
    return value
# end def


def get_gmk_location_table(tables):
    """Return the correct SYS_GimmickLocation table for XC3."""
    base = tables.get('SYS_GimmickLocation')
    if base:
        return base
    dlc = tables.get('SYS_GimmickLocation_dlc04')
    if dlc:
        return dlc
    raise Exception(f'No SYS_GimmickLocation table found. Is base game or DLC4 present?')
# end def

#-----------------------------------------------------------------------
# Xenoblade 3 table descriptions

# List of all event tables
xc3_event_tables = ('EVT_listEv', 'EVT_listFev', 'EVT_listQst',
                    'EVT_listTlk', 'D1C136A1')

class XC3Resolver(CrossReferenceResolver):

    # Per-map special-action rule tables referenced by
    # <map>_GMK_EnemyAff.Affordance.  These tables are unnamed in the
    # original BDAT data, so the relationship cannot be inferred from a
    # common table/field name.
    enemy_affordance_tables = {
        'ma01a': '268AE713',
        'ma04a': '76FFBF3F',
        'ma07a': 'DF81B4D2',
        'ma09a': '55C603C7',
        'ma11a': 'BF287371',
        'ma15a': '02E2BD0D',
        'ma17a': 'C9542E75',
        'ma22a': '00CB2790',
        'ma40a': 'B0CD2B01',
        'ma44a': 'CABA4AB0',
        'ma90a_ok_test': '91A646AF',
        'ma90a_sz_test': 'B680C878',
        'ma90a_ts_test': 'C152D367',
        'ma90gmk': '0FF69724',
    }

    ######## Value lookup functions

    def lookup_talent_grow_entry(tables, table, row, field_idx, id, ref):
        # NumNN is the class rank. TypeNN determines the ParamNN ID domain:
        # 1: direct art; 2/4: intrinsic/master skill; 6: Soulhacker skill;
        # 7/9: intrinsic/master art group, with per-character PC01-06 arts.
        # Types 17/18 have Param=0 at class ranks 5/10/15/20.
        match = re.fullmatch(r'Param(\d{2})', table.field(field_idx).name)
        if not match:
            return 'None'
        type_idx = table.field_index(f'Type{match.group(1)}', allow_missing=True)
        if type_idx is None:
            return 'None'
        target_name = {
            1: 'BTL_Arts_PC',
            2: 'BTL_Skill_PC',
            4: 'BTL_Skill_PC',
            6: 'BTL_Skill_PC',
            7: 'E29EF7E9',
            9: 'E29EF7E9',
        }.get(table.get(row, type_idx, raw=True))
        return tables.get(target_name) if target_name else 'None'

    def lookup_arts_use_chr(tables, table, row, field_idx, id, ref):
        if id < 100:
            return tables['CHR_PC']
        # Ouroboros forms encode CHR_UroBody.row_id with a +100 offset.
        uro_body = tables['CHR_UroBody']
        return uro_body, uro_body.id_to_row(id - 100)

    def lookup_enemy_affordance(tables, table, row, field_idx, id, ref):
        suffix = '_GMK_EnemyAff'
        if not table.name.endswith(suffix):
            return 'None'
        map_name = table.name[:-len(suffix)]
        target_name = XC3Resolver.enemy_affordance_tables.get(map_name)
        return tables.get(target_name, 'None') if target_name else 'None'

    def lookup_achievement(tables, table, row, field_idx, id, ref):
        type = table.get(row, table.field_index('AchieveType'))
        if 9 <= type <= 11:
            return tables['BTL_Arts_PC']
        elif type == 12:
            return tables['FLD_EnemyData']
        elif 13 <= type <= 17:
            return tables['BTL_Skill_PC']
        else:
            return 'None'

    def lookup_chsu_shopitem(tables, table, row, field_idx, id, ref):
        # This is either an emblem or a hero
        type_field = table.field_index('field_6CA7326E')
        type = table.get(row, type_field)
        return tables['BTL_ChSU_Emblem'] if type == 0 else tables['CHR_PC']

    def lookup_chta_reward(tables, table, row, field_idx, id, ref):
        # Costume if CostumeChr != 0, item otherwise
        chr_field = table.field_index('CostumeChr')
        chr = table.get(row, chr_field)
        return tables['RSC_PcCostumeOpen'] if chr else tables['ITM_Accessory']

    def lookup_condition_list(tables, table, row, field_idx, id, ref):
        type = table.get(row, table.field_index('ConditionType'))
        assert type > 0
        table_map = ('FLD_ConditionList',
                     'FLD_ConditionScenario',
                     'FLD_ConditionQuest',
                     'FLD_ConditionEnv',
                     'FLD_ConditionFlag',
                     'FLD_ConditionItem',
                     'FLD_ConditionPT',
                     'FLD_ConditionMapGimmick',
                     'FLD_ConditionUMonster',
                     'FLD_ConditionTutorial',
                     'FLD_ConditionPcLv',
                     'FLD_ConditionClassLv',
                     '0186E651',
                     # Hero Records missions (unlocked by clearing mission N).
                     '4B5D9F26')
        return tables[table_map[type-1]]

    def lookup_condition_quest(tables, table, row, field_idx, id, ref):
        flag_idx = field_idx+1
        if table.get(row, flag_idx) == 1:
            return tables['QST_List']
        else:
            assert table.get(row, flag_idx) == 0
            return tables['QST_Purpose']

    def lookup_event_mstxt(tables, table, row, field_idx, id, ref):
        try:
            return tables['msg_'+id], -1
        except KeyError:
            return None

    def lookup_event_name(tables, table, row, field_idx, id, ref):
        hash_id = f'<{murmur32(id):08X}>'
        for target in ref.table:
            target_table = tables[target]
            target_row = target_table.id_to_row(hash_id)
            if target_row is not None:
                return target_table, target_row
        return 'None'

    def lookup_flow_event(tables, table, row, field_idx, id, ref):
        type = table.get(row, table.field_index('EventType'))
        if type == 0:
            target_table = 'SYS_FlowEventFlag'
        elif type == 3:
            target_table = 'SYS_ScenarioFlag'
        elif (4 <= type <= 8) or (33 <= type <= 34) or type == 51 or type == 53 or type == 56:
            target_table = 'CHR_PC'
        elif type == 9:
            # Draw/sheathe swords: 0 is for the party
            target_table = 'FLD_EnemyData'
        elif type == 10:
            target_table = 'SYS_FlowEventItem'
        elif type == 11:
            target_table = 'QST_List'
        elif type == 14 or type == 15:
            target_table = 'RSC_WeatherSet'
        elif type == 17:
            target_table = 'FLD_KizunaChangeFlag'
        elif type == 18:
            target_table = next(filter(lambda t: tables[t].id_to_row(id) is not None, xc3_event_tables))
        elif type == 19 or type == 20 or type == 64:
            target_table = 'FLD_NpcList'
        elif type == 21:
            target_table = 'FLD_ColonyList'
        elif type == 22:
            target_table = 'SYS_FlowEventAddFlag'
        elif type == 23:
            target_table = 'SYS_Tutorial'
        elif type == 25:
            target_table = 'SYS_CameraShake'
        elif type == 27:
            target_table = 'SYS_FlowEventLaunchGimmick'
        elif 28 <= type <= 31:
            target_table = 'SYS_MapPartsList'
        elif type == 35:
            target_table = 'CHR_Weathering'
        elif type == 36:
            target_table = 'SYS_FlowEventArtsStatus'
        elif type == 37:
            target_table = 'SYS_FlowEventSkillStatus'
        elif type == 38:
            target_table = 'SYS_FlowEventArtsSet'
        elif type == 42 or type == 43:
            target_table = 'SYS_SystemOpen'
        elif type == 44:
            target_table = 'SYS_IntermissionSave'
        elif type == 46:
            target_table = 'SYS_FlowEventPlaySE'
        elif type == 47:
            target_table = 'SYS_FlowEventDropInfoPiece'
        elif type == 48:
            target_table = 'RSC_PcCostumeOpen'
        elif type == 49:
            target_table = 'SYS_PopupAnnounce'
        elif type == 50:
            target_table = 'SYS_FlowEventFade'
        elif type == 52:
            target_table = 'SYS_Vibration'
        elif type == 58:
            target_table = 'A7FF9149'
        elif type == 61:
            target_table = '3B275FEB'
        elif type == 63:
            target_table = '46B9A047'
        else:
            return 'None'
        return tables[target_table]

    def lookup_gimmick_object(tables, table, row, field_idx, id, ref):
        hash = murmur32(id)
        target_table = get_gmk_location_table(tables)
        idx_GimmickID = target_table.field_index('GimmickID')
        target_row = target_table.id_to_row(f'<{hash:08X}>', idx_GimmickID)
        return target_table, target_row

    def lookup_qst_battle_wave(tables, table, row, field_idx, id, ref):
        # TargetID stores an EnemyWave ID string, not the numeric row ID.
        hash_id = (id if re.fullmatch(r'<[0-9A-F]{8}>', id)
                   else f'<{murmur32(id):08X}>')
        matches = []
        map_matches = []
        for name, target_table in tables.items():
            if not name.endswith('_GMK_EnemyWave'):
                continue
            target_row = target_table.id_to_row(id)
            if target_row is None:
                target_row = target_table.id_to_row(hash_id)
            if target_row is not None:
                match = target_table, target_row
                matches.append(match)
                # Some maps retain copies of another map's wave ID.
                # enemy_ma01a_boss_wave02 belongs to ma01a, not ma09a.
                map_name = name[:-len('_GMK_EnemyWave')]
                if f'_{map_name}_' in f'_{id}_':
                    map_matches.append(match)
        if len(map_matches) == 1:
            return map_matches[0]
        # Other battle targets retain their existing automatic references.
        return matches[0] if len(matches) == 1 else 'None'

    def lookup_soul_tree_param(tables, table, row, field_idx, id, ref):
        # SoulTree Param IDs use separate domains selected by Type:
        # 1/3 are arts and 2/4 are skills.
        type_idx = table.field_index('Type', allow_missing=True)
        if type_idx is None:
            return 'None'
        target_name = {
            1: 'BTL_Arts_PC',
            2: 'BTL_Skill_PC',
            3: 'BTL_Arts_PC',
            4: 'BTL_Skill_PC',
        }.get(table.get(row, type_idx, raw=True))
        return tables.get(target_name, 'None') if target_name else 'None'

    def lookup_qst_task(tables, table, row, field_idx, id, ref):
        type_idx = field_idx-1
        type = table.get(row, type_idx)
        assert type >= 0
        typename = ('Battle', 'Talk', 'Event', 'Ask',
                    'Reach', 'Chase', 'Request', 'Collect',
                    'Collepedia', 'Gimmick', 'Follow', 'Condition')[type]
        return tables[f'QST_Task{typename}']

    def lookup_scn_category(tables, table, row, field_idx, id, ref):
        target_table = tables[ref.table]
        return target_table, target_table.id_to_row(id) + 40

    def lookup_scn_group(tables, table, row, field_idx, id, ref):
        category = table.get(row, field_idx-1, True)
        if category == 1:
            target_table = tables[ref.table]
            offset = 1
            target_row = target_table.id_to_row(id) + 1
        elif category != 0:
            target_table = tables['msg_player_name']
            offset = -7
        else:
            return 'None'
        return target_table, target_table.id_to_row(id) + offset

    def lookup_urobody_name(tables, table, row, field_idx, id, ref):
        target_table = tables[ref.table]
        return target_table, target_table.id_to_row(id) + 81

    def lookup_vanish(tables, table, row, field_idx, id, ref):
        type_idx = field_idx-1
        type = table.get(row, type_idx)
        if type == 1 or type == 2:
            return tables['BTL_BuffDeBuff']
        else:
            return 'None'  # Suppress no-match warning


    ######## Value postprocessors

    def postproc_achievement(value, table, row, tables):
        idx_type = table.field_index('AchieveType')
        idx_param1 = table.field_index('Param1')
        idx_param2 = table.field_index('Param2')
        type = table.get(row, idx_type)
        param1 = table.get(row, idx_param1)
        param2 = table.get(row, idx_param2)
        if type <= 7:
            value += f' ({param1})'
        elif type == 12:
            t_EnemyData = tables['FLD_EnemyData']
            f_MsgName = t_EnemyData.field_index('MsgName')
            enemy_row = t_EnemyData.id_to_row(param1)
            enemy_name = (t_EnemyData.get(enemy_row, f_MsgName)
                          if enemy_row else str(param1))
            value += f' ({enemy_name}, {param2})'
        elif type != 255:
            value += f' ({param2})'
        return value

    def postproc_enhance(value, table, row, tables):
        value = str(value)
        for n in (1,2,3):
            param_idx, param_table, param_row = table.field_index(f'Param{n}', True), \
                table, row
            if n == 3:
                # Param: 3 refers to Param in BTL_EnhanceEff
                enhance_eff_table = tables['BTL_EnhanceEff']
                param_table = enhance_eff_table
                param_row = table.get(row, table.field_index('EnhanceEffect', True)) - 1
                param_idx = enhance_eff_table.field_index('Param', True)
            if param_idx is not None:
                param = param_table.get(param_row, param_idx)
                if isinstance(param, float) or isinstance(param, int):
                    param = f'{param:g}'
                value = value.replace(f'[ML:EnhanceParam paramtype={n} ]', param)
        return value


    ######## Convenience variables for reference sets

    refset_event = FieldRef(xc3_event_tables)
    refset_event_name = FieldRef(xc3_event_tables, lookup=lookup_event_name)
    refset_gimmick = FieldRef(('SYS_GimmickLocation.GimmickID',
                                 'SYS_GimmickLocation_dlc04.GimmickID'))
    refset_gimmick_object = FieldRef(lookup=lookup_gimmick_object)
    refset_item = FieldRef(('ITM_Accessory', 'ITM_Collection',
                            'ITM_Collepedia', 'ITM_Cylinder', 'ITM_Gem',
                            'ITM_Info', 'ITM_Precious'))


    ######## Data tables

    delayed_tables = (
        'FLD_NpcList',      # must be after FLD_NpcResource
        'BTL_Achievement',  # must be after FLD_EnemyData
    )

    field_xrefs = {
        'menu_sheet': TableRef(),

        'mstxt': TableRef(lookup=lookup_event_mstxt),
        'mstxt_ext': TableRef(lookup=lookup_event_mstxt),

        'GroupName': TextRef('msg_enemy_group_name'),
        'LocationName': TextRef('msg_location_name'),

        'ChainOrder': FieldRef('D9B88F26'),

        'Debuff': FieldRef('BTL_BuffDeBuff'),
        'Debuff1': FieldRef('BTL_BuffDeBuff'),
        'Debuff2': FieldRef('BTL_BuffDeBuff'),
        'Debuff3': FieldRef('BTL_BuffDeBuff'),
        'Debuff4': FieldRef('BTL_BuffDeBuff'),

         # Challenge battle - gauntlet
        'field_7EE21AA2': FieldRef('BTL_ChSU_EnemyTable'),
        'CMNRef_ID1': FieldRef('BTL_ChSU_EnemyTable'),
        'field_E0975E89': FieldRef('BTL_ChSU_EnemyTable'),
        'field_B62754C4': FieldRef('BTL_ChSU_EnemyTable'),
        'field_223EFE81': FieldRef('BTL_ChSU_RateShop'),
        'field_BC6FBC62': FieldRef('BTL_ChSU_RateEvent'),
        'field_6D8A087C': FieldRef('BTL_ChSU_RateGate'),

        'Colony': FieldRef('FLD_ColonyList'),
        'ColonyID': FieldRef('FLD_ColonyList'),
        'ColonyID1': FieldRef('FLD_ColonyList'),
        'ColonyID2': FieldRef('FLD_ColonyList'),
        'ColonyID3': FieldRef('FLD_ColonyList'),

        'AccessCondition': FieldRef('FLD_ConditionList'),
        'AddCondition1': FieldRef('FLD_ConditionList'),
        'AddCondition2': FieldRef('FLD_ConditionList'),
        'AddCondition3': FieldRef('FLD_ConditionList'),
        'AddCondition4': FieldRef('FLD_ConditionList'),
        'AddCondition5': FieldRef('FLD_ConditionList'),
        'AddCondition6': FieldRef('FLD_ConditionList'),
        'AddCondition7': FieldRef('FLD_ConditionList'),
        'AddCondition8': FieldRef('FLD_ConditionList'),
        'AddCondition9': FieldRef('FLD_ConditionList'),
        'AddCondition10': FieldRef('FLD_ConditionList'),
        'AddCondition11': FieldRef('FLD_ConditionList'),
        'AddCondition12': FieldRef('FLD_ConditionList'),
        'AddCondition13': FieldRef('FLD_ConditionList'),
        'AddCondition14': FieldRef('FLD_ConditionList'),
        'AddCondition15': FieldRef('FLD_ConditionList'),
        'AddCondition16': FieldRef('FLD_ConditionList'),
        'AddCondition17': FieldRef('FLD_ConditionList'),
        'AddCondition18': FieldRef('FLD_ConditionList'),
        'AddCondition19': FieldRef('FLD_ConditionList'),
        'AddCondition20': FieldRef('FLD_ConditionList'),
        'AnimationLoadingPlay': FieldRef('FLD_ConditionList'),
        'ChangeStatusCondition': FieldRef('FLD_ConditionList'),
        'Combo1': FieldRef('BTL_Combo'),
        'Condition': FieldRef('FLD_ConditionList'),  # Excluding FLD_ConditionList (special-cased below)
        'Condition1': FieldRef('FLD_ConditionList'),
        'Condition2': FieldRef('FLD_ConditionList'),
        'Condition3': FieldRef('FLD_ConditionList'),
        'Condition4': FieldRef('FLD_ConditionList'),
        'Condition5': FieldRef('FLD_ConditionList'),
        'Condition6': FieldRef('FLD_ConditionList'),
        'ConditionNoTarget': FieldRef('FLD_ConditionList'),
        'Conditon1': FieldRef('FLD_ConditionList'),
        'Conditon2': FieldRef('FLD_ConditionList'),
        'Conditon3': FieldRef('FLD_ConditionList'),
        'Conditon4': FieldRef('FLD_ConditionList'),
        'Conditon5': FieldRef('FLD_ConditionList'),
        'Conditon6': FieldRef('FLD_ConditionList'),
        'Conditon7': FieldRef('FLD_ConditionList'),
        'Conditon8': FieldRef('FLD_ConditionList'),
        'IgnoreCondition': FieldRef('FLD_ConditionList'),
        'NameCondition': FieldRef('FLD_ConditionList'),
        'NamedSpCond': FieldRef('FLD_ConditionList'),
        'PriceCondition': FieldRef('FLD_ConditionList'),

        'CookRecipe': FieldRef('FLD_CookRecipe'),

        'EffConvert': FieldRef('SYS_EffConvert'),

        'EnemyID': FieldRef('FLD_EnemyData'),
        'EnemyID1': FieldRef('FLD_EnemyData'),
        'EnemyID2': FieldRef('FLD_EnemyData'),
        'EnemyID3': FieldRef('FLD_EnemyData'),
        'EnemyID4': FieldRef('FLD_EnemyData'),
        'EnemyID5': FieldRef('FLD_EnemyData'),
        'EnemyID6': FieldRef('FLD_EnemyData'),
        'EnemyID01': FieldRef('FLD_EnemyData'),
        'EnemyID02': FieldRef('FLD_EnemyData'),
        'EnemyID03': FieldRef('FLD_EnemyData'),
        'MatchEnemy1': FieldRef('FLD_EnemyData'),
        'MatchEnemy2': FieldRef('FLD_EnemyData'),
        'MatchEnemy3': FieldRef('FLD_EnemyData'),
        'MatchEnemy4': FieldRef('FLD_EnemyData'),
        'Enemy1': FieldRef('FLD_EnemyData'),
        'Enemy2': FieldRef('FLD_EnemyData'),
        'Enemy3': FieldRef('FLD_EnemyData'),
        'Enemy4': FieldRef('FLD_EnemyData'),
        'Enemy5': FieldRef('FLD_EnemyData'),
        'Enemy6': FieldRef('FLD_EnemyData'),
        'Enemy7': FieldRef('FLD_EnemyData'),
        'Enemy8': FieldRef('FLD_EnemyData'),
        'EnemyMobius': FieldRef('FLD_EnemyData'),
        'EnemyRare': FieldRef('FLD_EnemyData'),

        'Enhance': FieldRef('BTL_Enhance'),
        'Enhance1': FieldRef('BTL_Enhance'),
        'Enhance2': FieldRef('BTL_Enhance'),
        'Enhance3': FieldRef('BTL_Enhance'),
        'Enhance4': FieldRef('BTL_Enhance'),
        'Enhance5': FieldRef('BTL_Enhance'),
        'EnhanceID': FieldRef('BTL_Enhance'),
        'Enhance_dlc04': FieldRef('BTL_Enhance'),

        'EnhanceEffect': FieldRef('BTL_EnhanceEff'),

        'FlowEventID': FieldRef('SYS_FlowEventList'),
        'flowEventID': FieldRef('SYS_FlowEventList'),
        'ma06a_appearanceID5': FieldRef('SYS_FlowEventList'),  # "before" flow event ID

        'Navi': refset_gimmick,

        'IK': FieldRef('RSC_IK'),
        'IkName': FieldRef('RSC_IK'),

        'EventTable': FieldRef('FLD_InterestEventStart'),

        'InfoPiece': refset_item,
        'InfoPiece1': refset_item,
        'InfoPiece2': refset_item,
        'InfoPiece3': refset_item,
        'InfoPiece4': refset_item,
        'Item': refset_item,
        'Item1': refset_item,
        'Item2': refset_item,
        'Item3': refset_item,
        'Item4': refset_item,
        'Item5': refset_item,
        'Item6': refset_item,
        'Item7': refset_item,
        'Item01': refset_item,
        'Item02': refset_item,
        'Item03': refset_item,
        'Item04': refset_item,
        'Item05': refset_item,
        'Item06': refset_item,
        'Item07': refset_item,
        'Item08': refset_item,
        'Item09': refset_item,
        'Item10': refset_item,
        'ItemID': refset_item,
        'ItemID1': refset_item,
        'ItemID2': refset_item,
        'ItemID3': refset_item,
        'ItemID4': refset_item,
        'ItemID5': refset_item,
        'ItemID6': refset_item,
        'ItemID7': refset_item,
        'ItemID8': refset_item,
        'ItemId1': refset_item,
        'ItemId2': refset_item,
        'ItemId3': refset_item,
        'ItemId4': refset_item,
        'ItemId5': refset_item,
        'ItemId6': refset_item,
        'ItemId7': refset_item,
        'ItemId8': refset_item,
        'ItemId9': refset_item,
        'ItemId10': refset_item,
        'NcType': refset_item,  # Nc*/Np* are Nopon coin references
        'NpType02': refset_item,
        'NpType03': refset_item,
        'NpType04': refset_item,
        'NpType05': refset_item,
        'NpType06': refset_item,
        'NpType07': refset_item,
        'NpType08': refset_item,
        'NpType09': refset_item,
        'NpType10': refset_item,
        'NpType11': refset_item,
        'NpType12': refset_item,
        'NpType13': refset_item,
        'NpType14': refset_item,
        'NpType15': refset_item,
        'NpType16': refset_item,
        'NpType17': refset_item,
        'NpType18': refset_item,
        'NpType19': refset_item,
        'NpType20': refset_item,
        'OrderCondition': FieldRef('FLD_ConditionList'),
        'OrderCondition2': FieldRef('FLD_ConditionList'),
        'SetItem1': refset_item,
        'SetItem2': refset_item,
        'SetItem3': refset_item,
        'SetItem4': refset_item,
        'SetItem5': refset_item,
        'SetItem6': refset_item,
        'SetItem7': refset_item,
        'SetItem8': refset_item,
        'SetItem9': refset_item,
        'SetItem10': refset_item,
        'ShopItem1': refset_item,
        'ShopItem2': refset_item,
        'ShopItem3': refset_item,
        'ShopItem4': refset_item,
        'ShopItem5': refset_item,
        'ShopItem6': refset_item,
        'ShopItem7': refset_item,
        'ShopItem8': refset_item,
        'ShopItem9': refset_item,
        'ShopItem10': refset_item,
        'ShopItem11': refset_item,
        'ShopItem12': refset_item,
        'ShopItem13': refset_item,
        'ShopItem14': refset_item,
        'ShopItem15': refset_item,
        'ShopItem16': refset_item,
        'ShopItem17': refset_item,
        'ShopItem18': refset_item,
        'ShopItem19': refset_item,
        'ShopItem20': refset_item,

        'MapJump': FieldRef('SYS_MapJumpList'),
        'MapJumpID': FieldRef('SYS_MapJumpList'),

        'CurrentMap': FieldRef('SYS_MapList'),
        'LinkMapID': FieldRef('SYS_MapList'),
        'MapID': FieldRef('SYS_MapList'),
        'mapID': FieldRef('SYS_MapList'),

        'NPCID': FieldRef('FLD_NpcList'),
        'NpcID': FieldRef('FLD_NpcList'),
        'NpcID1': FieldRef('FLD_NpcList'),
        'NpcID2': FieldRef('FLD_NpcList'),
        'NpcID3': FieldRef('FLD_NpcList'),
        'NpcID4': FieldRef('FLD_NpcList'),
        'NpcID5': FieldRef('FLD_NpcList'),
        'NpcID6': FieldRef('FLD_NpcList'),

        'CostumeChr': FieldRef('CHR_PC'),
        'PCID1': FieldRef('CHR_PC'),
        'PCID2': FieldRef('CHR_PC'),
        'PCID3': FieldRef('CHR_PC'),
        'PcID': FieldRef('CHR_PC'),

        'CraftBuff': FieldRef('FLD_PerkTemporary'),

        'QuestID': FieldRef('QST_List'),

        'Reaction': FieldRef('BTL_Reaction'),

        'AgnusReward': FieldRef('ITM_RewardDroppedSupplies'),
        'KevesReward': FieldRef('ITM_RewardDroppedSupplies'),
        'FirstReward': FieldRef('ITM_RewardDroppedSupplies'),
        'DecidedReward': FieldRef('ITM_RewardAssort'),

        'DebScenarioFlag': FieldRef('SYS_ScenarioFlag'),
        'ScenarioFlag': FieldRef('SYS_ScenarioFlag'),

        'Stance': FieldRef('BTL_Stance'),
        'Stance1': FieldRef('BTL_Stance'),
        'Stance2': FieldRef('BTL_Stance'),
        'Stance3': FieldRef('BTL_Stance'),
        'Stance4': FieldRef('BTL_Stance'),
        'Stance5': FieldRef('BTL_Stance'),

        'SysOpenID': FieldRef('SYS_SystemOpen'),

        'TalentID': FieldRef('BTL_Talent'),

        'TaskID': FieldRef('QST_Task'),

        'TutorialID': FieldRef('SYS_Tutorial'),

        'GroupVoiceId': FieldRef('VO_Group'),

        'SysWeatherID': FieldRef('SYS_WeatherList'),

        'weatherA': FieldRef('RSC_WeatherSet'),
        'weatherB': FieldRef('RSC_WeatherSet'),
        'weatherC': FieldRef('RSC_WeatherSet'),

        'setupID': FieldRef('CC55A8C8'),
    }

    table_re_xrefs = {
        r'.+_GMK_EnemyAff': {'Affordance': FieldRef(lookup=lookup_enemy_affordance)},
        r'BTL_SoulTree\d+': {'Param': FieldRef(lookup=lookup_soul_tree_param)},
        r'BTL_PowAugment\d+': {'Param': FieldRef(lookup=lookup_soul_tree_param)},
        'ma..a_GMK_Corpse': {'EventID': refset_event_name,
                             'Reward': FieldRef('ITM_RewardGrieve')},
        'ma..a_GMK_Event': {'Name': TextRef('msg_fld_searchpoint'),
                            'EventID': refset_event_name},
        'ma..a_GMK_KizunaEvent': {'EventName': refset_event_name,
                                  'ChangeEvent': refset_event_name},
        'ma..a_GMK_TreasureBox': {'RewardID': FieldRef('ITM_RewardAssort')},
    }

    table_info = {
        'AMB_CollectionLot': TableInfo(
            {'RewordID': FieldRef('ITM_RewardAssort'),
             'SetName': TextRef('msg_mnu_amiibo')}),
        'AMB_SpecialAmiibo': TableInfo(
            {'RewordName': TextRef('msg_mnu_amiibo'),
             'RewordText': TextRef('msg_mnu_amiibo')}),
        'BTL_Achievement': TableInfo(
            {'Param1': FieldRef(lookup=lookup_achievement),
             'Caption': TextRef('msg_btl_achievement',
                                postproc=postproc_achievement)},
            row_name='Caption'),
        'BTL_Arts_Chain_Set': TableInfo(
            {'UseTalent': FieldRef('BTL_Talent'),
             'UseChr': FieldRef('CHR_PC'),
             'ChainArts': FieldRef('BTL_Arts_PC')}),
        'BTL_Arts_En': TableInfo(
            {'Name': TextRef('msg_btl_arts_en_name'),
             'StateName': FieldRef('BTL_MotionState'),
             'StateName2': FieldRef('BTL_MotionState'),
             'ArtsBuffDebuff': FieldRef('BTL_BuffDeBuff'),
             'SetUpType': FieldRef('BTL_SetUp'),
             'SummonData': FieldRef('BTL_EnSummon')},
            row_name='Name'),
        'BTL_Arts_PC': TableInfo(
            {'Name': TextRef('msg_btl_arts_name'),
             'Caption': TextRef('msg_btl_arts_caption'),
             'UseTalent': FieldRef('BTL_Talent'),
             'UseChr': FieldRef(lookup=lookup_arts_use_chr),
             'WpnType': FieldRef('BTL_WpnType'),
             'HitEff': FieldRef('BTL_HitEffectSp'),
             'StateName': FieldRef('BTL_MotionState'),
             'StateName2': FieldRef('BTL_MotionState'),
             'VoiceSP': FieldRef('VO_BattleSP'),
             'ArtsBuffDebuff': FieldRef('BTL_BuffDeBuff'),
             'SetUpType': FieldRef('BTL_SetUp'),
             'SetUpUI': FieldRef('BTL_SetUp'),
             'EnArtsAchieve': FieldRef('BTL_Achievement')},
            row_name='Name'),
        'BTL_AutoSetAccessory': TableInfo(
            re_xrefs={r'Talent\d+': refset_item}),
        'BTL_AutoSetArts': TableInfo(
            re_xrefs={r'Talent\d+': FieldRef('BTL_Arts_PC')}),
        'BTL_AutoSetGem': TableInfo(
            re_xrefs={r'Talent\d+': refset_item}),
        'BTL_AutoSetSkill': TableInfo(
            re_xrefs={r'Talent\d+': FieldRef('BTL_Skill_PC')}),
        'BTL_BuffDeBuff': TableInfo(
            {'Name': TextRef('msg_btl_buffdebuff_name'),
             'Caption': TextRef('msg_btl_buffdebuff_caption'),
             # EffectID indexes SYS_CommonEffect rows; the sibling Effect /
             # EffectPoint / EffectScale columns hold the EFP_* effect pack
             # resource, attach point, and scale for that same visual.
             'EffectID': FieldRef('SYS_CommonEffect'),
             # DirectionID indexes SYS_CharacterDirection rows (e.g. #59 SE
             # 'buff_effect', #60 'debuff_effect'); DirectionType is an enum.
             'DirectionID': FieldRef('SYS_CharacterDirection')},
            row_name='Name'),
        'BTL_ChSU_Emblem': TableInfo(
            {'Name': TextRef('msg_btl_ChSU_emblem_name'),
             'Caption': TextRef('C20EDDF5')},
            row_name='Name'),
        'BTL_ChSU_List': TableInfo(
            {'Name': TextRef('192F6292'),
             'Caption1': TextRef('18D9E310'),
             'Caption2': TextRef('2BA64A98'),
             'Caption3': TextRef('2BA64A98'),
             'OrderConditionText': TextRef('EE23CB30'),
             'Reward': FieldRef('BTL_ChSU_Reward')}),
        'BTL_ChSU_Reward': TableInfo(
            {'FirstReward': FieldRef(lookup=lookup_chta_reward)}),
        'BTL_ChSU_SettingEvent': TableInfo(
            {'Caption': TextRef('msg_btl_ChSU_event_caption')}),
        'BTL_ChSU_SettingGate': TableInfo(
            {'Name': TextRef('msg_btl_ChSU_gate_name'),
             'Caption': TextRef('msg_btl_ChSU_gate_caption')}),
        'BTL_ChSU_SettingShop': TableInfo(
            {'Caption': TextRef('msg_btl_ChSU_shop_caption')}),
        'BTL_ChSU_ShopItem': TableInfo(
            {'Item': FieldRef(lookup=lookup_chsu_shopitem)}),
        'BTL_ChTA_List': TableInfo(
            {'Name': TextRef('192F6292'),
             'Caption1': TextRef('18D9E310'),
             'Caption2': TextRef('2BA64A98'),
             'Caption3': TextRef('2BA64A98'),
             'OrderConditionText': TextRef('EE23CB30'),
             'Reward': FieldRef('BTL_ChTA_Reward')}),
        'BTL_ChTA_Reward': TableInfo(
            {'FirstReward': FieldRef(lookup=lookup_chta_reward)}),
        'BTL_Combo': TableInfo(
            {'Name': TextRef('msg_btl_combo_name'),
             'PreCombo': FieldRef('BTL_Combo')},
            row_name='Name'),
        'BTL_Element': TableInfo(
            {'ImpactEnhance': FieldRef('BTL_Enhance'),
             'KeepEnhance': FieldRef('BTL_Enhance')}),
        'BTL_EnFamily': TableInfo(
            {'Gold_25': refset_item,
             'Gold_100': refset_item,
             'Gold_500': refset_item,
             'Gold_50': refset_item}),
        'BTL_Enemy': TableInfo(
            {'Resource': FieldRef('BTL_EnRsc'),
             'EnemyAiHead': FieldRef('BTL_EnemyAi'),
             'EnemyAiTail': FieldRef('BTL_EnemyAi'),
             'EnemyFamily': FieldRef('BTL_EnFamily'),
             'EnhanceSlot0': FieldRef('BTL_Enhance'),
             'EnhanceSlot1': FieldRef('BTL_Enhance'),
             'EnhanceSlot2': FieldRef('BTL_Enhance'),
             'RageStance': FieldRef('BTL_Stance')},
            re_xrefs={r'(Auto|Arts)Slot\d+': FieldRef('BTL_Arts_En')}),
        'BTL_EnemyDrop_Material': TableInfo(
            {'EnFamily': FieldRef('BTL_EnFamily')}),
        'BTL_Enhance': TableInfo(
            {'Caption': TextRef('msg_btl_enhance_cap',
                                postproc=postproc_enhance)},
            row_name='Caption'),
        'BTL_EnhanceEff': TableInfo(
            {'Name': TextRef('msg_btl_enhance_name')},
            row_name='Name'),
        'BTL_HyperCombo': TableInfo(
            {'Name': TextRef('3B9EDF2E'),
             'Caption': TextRef('6F7982E8'),
             'Caption2': TextRef('6F7982E8'),
             # Reaction is an enum: 4=Smash, 6=Burst, 14=Blowdown.
             'Reaction': None},
            row_name='Name'),
        'BTL_MotionState': TableInfo(
            row_name='StateName'),
        'BTL_Pair': TableInfo(
            {'Chr1': FieldRef('CHR_PC'),
             'Chr2': FieldRef('CHR_PC'),
             # Holding the pair's chain manual enables its enhanced tier.
             'field_3B047206': FieldRef('FLD_ConditionList'),
             'PairSkill': FieldRef('BTL_Skill_PC'),
             # Each character's first/second art parts are shared across pairs.
             'PairSpArts1': FieldRef('BTL_Arts_PC'),
             'PairSpArts2': FieldRef('BTL_Arts_PC'),
             'PairSpArts3': FieldRef('BTL_Arts_PC'),
             'PairSpArts4': FieldRef('BTL_Arts_PC'),
             # Five Chr1/Chr2 voice pairs: four use S_pair_attack, the last
             # S_pair_attack_finish. Playback selection rules remain unknown.
             'field_B801715D': FieldRef('VO_BattleSP'),
             'field_032EB839': FieldRef('VO_BattleSP'),
             # These cues depend on the other character in the pair.
             'field_577E8BB3': FieldRef('VO_BattleSP'),
             'field_79D71997': FieldRef('VO_BattleSP'),
             # Pair #10 differs from the next voice pair, including its timing.
             'field_C8CF8949': FieldRef('VO_BattleSP'),
             'field_FAA9C560': FieldRef('VO_BattleSP'),
             'field_DFD3F599': FieldRef('VO_BattleSP'),
             'field_6EA82846': FieldRef('VO_BattleSP'),
             'field_E4DD0F17': FieldRef('VO_BattleSP'),
             'field_BBCD25B3': FieldRef('VO_BattleSP'),
             'HyperCombo': FieldRef('BTL_HyperCombo'),
             'PairOrder': FieldRef('D9B88F26'),
             # Combo identity/name/caption; attack parameters live in the parts above.
             'HyperComboArts': FieldRef('BTL_Arts_PC')}),
        'BTL_Reaction': TableInfo(
            {'Name': TextRef('msg_btl_combo_name')},
            row_name='Name'),
        'BTL_SetUp': TableInfo(
            {'Name': TextRef('msg_btl_buffdebuff_name'),
             'BulletID': FieldRef('BTL_Bullet'),
             'BulletEffID': FieldRef('BTL_BulletEffect'),
             # Covers 0..3051; 3051 exists only in SYS_CommonEffect (5000
             # rows), ruling out BTL_HitEffectSp (808 rows).
             'EffectID': FieldRef('SYS_CommonEffect'),
             'VanishParam1': FieldRef(lookup=lookup_vanish)},
            row_name='Name'),
        'BTL_Arts_Combine': TableInfo(
            # FR fusion: original other art, unchanged base, and modified overlay.
            {'UroPower': FieldRef('BTL_Arts_PC'),
             'NormalArts': FieldRef('BTL_Arts_PC'),
             'UroArts': FieldRef('BTL_Arts_PC')}),
        'D9D339FE': TableInfo(
            re_xrefs={r'Param\d{2}': FieldRef(lookup=lookup_talent_grow_entry)}),
        'E29EF7E9': TableInfo(
            re_xrefs={r'PC0[1-6]': FieldRef('BTL_Arts_PC')}),
        'BTL_Skill_PC': TableInfo(
            {'Name': TextRef('msg_btl_skill_name'),
             'UseTalent': FieldRef('BTL_Talent'),
             'UseChr': FieldRef('CHR_PC'),
             'EnSkillAchieve': FieldRef('BTL_Achievement')},
            row_name='Name'),
        'BTL_SpUnique': TableInfo(
            {'SpUniqueEnemy': FieldRef('FLD_EnemyData')}),
        'BTL_Stance': TableInfo(
            {'Name': TextRef('msg_btl_stance_name')},
            row_name='Name'),
        'BTL_Talent': TableInfo(
            {'Name': TextRef('msg_btl_talent_name'),
             'Caption': TextRef('msg_btl_talent_caption'),
             'WeaponType': FieldRef('BTL_WpnType'),
             'WeaponType2': FieldRef('BTL_WpnType'),
             'TalentParamRev': TableRef(),
             'GrowSetting': FieldRef('D9D339FE'),
             'TalentAptitude1': FieldRef('BTL_TalentAptitude'),
             'TalentAptitude2': FieldRef('BTL_TalentAptitude'),
             'TalentAptitude3': FieldRef('BTL_TalentAptitude'),
             'TalentAptitude4': FieldRef('BTL_TalentAptitude'),
             'TalentAptitude5': FieldRef('BTL_TalentAptitude'),
             'TalentAptitude6': FieldRef('BTL_TalentAptitude')},
            row_name='Name'),
        'BTL_WpnType': TableInfo(
            {'Name': TextRef('msg_btl_weapon_type'),
             'Name2': TextRef('msg_btl_weapon_type')},
            row_name='Name'),
        'CHR_PC': TableInfo(
            {'Name': TextRef('msg_player_name'),
             'SpModelCond1': FieldRef('FLD_ConditionList'),
             'SpModelCond2': FieldRef('FLD_ConditionList'),
             'DefTalent': FieldRef('BTL_Talent'),
             'DefAcce1': refset_item,
             'DefAcce2': refset_item,
             'DefAcce3': refset_item,
             'DefGem1': FieldRef('MNU_Cloudgem'),
             'DefGem2': FieldRef('MNU_Cloudgem'),
             'DefGem3': FieldRef('MNU_Cloudgem'),
             'UroBody': FieldRef('CHR_UroBody'),
             'UroPartner': FieldRef('CHR_PC'),
             'UroCondition': FieldRef('FLD_ConditionList'),
             'TalentNPCArts1': FieldRef('BTL_Arts_PC'),
             'TalentNPCArts2': FieldRef('BTL_Arts_PC'),
             'TalentNPCArts3': FieldRef('BTL_Arts_PC'),
             'TalentNPCArts4': FieldRef('BTL_Arts_PC'),
             'TalentNPCArts5': FieldRef('BTL_Arts_PC'),
             'TalentNPCArtsCond1': FieldRef('FLD_ConditionList'),
             'TalentNPCArtsCond2': FieldRef('FLD_ConditionList'),
             'TalentNPCArtsCond3': FieldRef('FLD_ConditionList'),
             'TalentNPCArtsCond4': FieldRef('FLD_ConditionList'),
             'TalentNPCArtsCond5': FieldRef('FLD_ConditionList'),
             'TalentNPCTalentArts': FieldRef('BTL_Arts_PC'),
             'TalentNPCTalentArtsCond': FieldRef('FLD_ConditionList'),
             'TalentNPCSkill1': FieldRef('BTL_Skill_PC'),
             'TalentNPCSkill2': FieldRef('BTL_Skill_PC'),
             'TalentNPCSkill3': FieldRef('BTL_Skill_PC'),
             'TalentNPCSkill4': FieldRef('BTL_Skill_PC'),
             'TalentNPCSkill5': FieldRef('BTL_Skill_PC'),
             'TalentNPCSkill6': FieldRef('BTL_Skill_PC'),
             'TalentNPCSkillCond1': FieldRef('FLD_ConditionList'),
             'TalentNPCSkillCond2': FieldRef('FLD_ConditionList'),
             'TalentNPCSkillCond3': FieldRef('FLD_ConditionList'),
             'TalentNPCSkillCond4': FieldRef('FLD_ConditionList'),
             'TalentNPCSkillCond5': FieldRef('FLD_ConditionList'),
             'TalentNPCSkillCond6': FieldRef('FLD_ConditionList'),
             'PowAugment': TableRef(),
             'HeroChainEff': FieldRef('BTL_Enhance')},
            row_name='Name'),
        'CHR_UroBody': TableInfo(
            {'Name': TextRef('msg_mnu_char_ms', lookup=lookup_urobody_name),
             'Arts1': FieldRef('BTL_Arts_PC'),
             'Arts2': FieldRef('BTL_Arts_PC'),
             'Arts3': FieldRef('BTL_Arts_PC'),
             'Arts4': FieldRef('BTL_Arts_PC'),
             'Arts5': FieldRef('BTL_Arts_PC'),
             'Arts6': FieldRef('BTL_Arts_PC'),
             'TalentArts1': FieldRef('BTL_Arts_PC'),
             'TalentArts2': FieldRef('BTL_Arts_PC'),
             'TalentArts3': FieldRef('BTL_Arts_PC')},
            row_name='Name'),
        'EVT_HeroEquip': TableInfo(
            {'pc': FieldRef('CHR_PC')}),
        'EVT_HideList': TableInfo(
            re_xrefs={r'hideObj\d+': refset_gimmick_object}),
        'EVT_listEv': TableInfo(
            {'linkID': refset_event,
             'linkCondition': FieldRef('FLD_ConditionList'),
             'linkID2': refset_event,
             'linkCondition2': FieldRef('FLD_ConditionList')},
            row_name='name'),
        'EVT_listFev': TableInfo(
            {'linkID': refset_event,
             'linkCondition': FieldRef('FLD_ConditionList')},
            row_name='name'),
        'EVT_listQst': TableInfo(
            {'linkID': refset_event,
             'linkCondition': FieldRef('FLD_ConditionList'),
             'linkID2': refset_event,
             'linkCondition2': FieldRef('FLD_ConditionList')},
            row_name='name'),
        'EVT_listTlk': TableInfo(
            {'linkID': refset_event,
             'linkCondition': FieldRef('FLD_ConditionList')},
            row_name='mstxt'),  # "name" field is missing from table
        'D1C136A1': TableInfo(
            {'linkID': refset_event,
             'linkCondition': FieldRef('FLD_ConditionList'),
             'linkID2': refset_event,
             'linkCondition2': FieldRef('FLD_ConditionList')},
            row_name='name'),
        'FLD_ColonyList': TableInfo(
            {'Name': TextRef('msg_colony_name'),
             'Caption': TextRef('msg_colony_text'),
             'map': FieldRef('SYS_MapList'),
             'Reward1': FieldRef('FLD_PerkPermanent'),
             'Reward2': FieldRef('FLD_PerkPermanent'),
             'Reward3': FieldRef('FLD_PerkPermanent'),
             'Reward4': FieldRef('FLD_PerkPermanent'),
             'Reward5': FieldRef('FLD_PerkPermanent')},
            row_name='Name'),
        'FLD_ConditionClassLv': TableInfo(
            {'ClassID': FieldRef('BTL_Talent')}),
        'FLD_ConditionEnv': TableInfo(
            {'Weather': FieldRef('RSC_WeatherSet')}),
        'FLD_ConditionList': TableInfo(
            {'Condition': FieldRef(lookup=lookup_condition_list)}),
        'FLD_ConditionQuest': TableInfo(
            {'QuestFlag1': FieldRef(lookup=lookup_condition_quest),
             'QuestFlag2': FieldRef(lookup=lookup_condition_quest),
             'NotQuestFlag1': FieldRef(lookup=lookup_condition_quest),
             'NotQuestFlag2': FieldRef(lookup=lookup_condition_quest)}),
        'FLD_ConditionScenario': TableInfo(
            {'ScenarioMin': FieldRef('SYS_ScenarioFlag'),
             'ScenarioMax': FieldRef('SYS_ScenarioFlag'),
             'NotScenarioMin': FieldRef('SYS_ScenarioFlag'),
             'NotScenarioMax': FieldRef('SYS_ScenarioFlag')}),
        'FLD_CookRecipe': TableInfo(
            {'Name': TextRef('8B7D949B')},
            row_name='Name'),
        'FLD_CraftTerminal': TableInfo(
            {'Name': TextRef('41AAA47D'),
             'Caption': TextRef('41AAA47D')}),
        'FLD_EnemyData': TableInfo(
            {'IdBattleEnemy': FieldRef('BTL_Enemy'),
             'field_C6717CFE': FieldRef('152F4D70'),
             'IdDropPrecious': refset_item,
             'MsgName': TextRef('msg_enemy_name'),
             'GetEnArts': FieldRef('BTL_Arts_PC'),
             'GetEnSkill': FieldRef('BTL_Skill_PC')},
            row_name='MsgName'),
        'FLD_InfoList': TableInfo(
            {'Name': TextRef('CA2198EC'),
             'Place': FieldRef('FLD_ColonyList'),
             'EventName': refset_event_name,
             'PieceID1': refset_item,
             'PieceID2': refset_item,
             'PieceID3': refset_item,
             'PieceID4': refset_item,
             'PieceID5': refset_item,
             'FreePieceID1': refset_item,
             'FreePieceID2': refset_item,
             'FreePieceID3': refset_item,
             'FreePieceID4': refset_item,
             'FreePieceID5': refset_item,
             'NeedCharacter': FieldRef('CHR_PC')}),
        'FLD_InterestEventStart': TableInfo(
            {'Character1': FieldRef('CHR_PC'),
             'Character2': FieldRef('CHR_PC'),
             'Character3': FieldRef('CHR_PC'),
             'Character4': FieldRef('CHR_PC'),
             'Character5': FieldRef('CHR_PC'),
             'Text1': FieldRef('621C6EF4'),
             'Text2': FieldRef('621C6EF4'),
             'Text3': FieldRef('621C6EF4'),
             'Text4': FieldRef('621C6EF4'),
             'Text5': FieldRef('621C6EF4')}),
        'FLD_InterestEventReaction': TableInfo(
            {'Character': FieldRef('CHR_PC'),
             'Text': FieldRef('621C6EF4')}),
        'FLD_InterestEventTable': TableInfo(
            {'StartEvent1': FieldRef('FLD_InterestEventStart'),
             'StartEvent2': FieldRef('FLD_InterestEventStart'),
             'StartEvent3': FieldRef('FLD_InterestEventStart'),
             'StartEvent4': FieldRef('FLD_InterestEventStart'),
             'StartEvent5': FieldRef('FLD_InterestEventStart'),
             'StartEvent6': FieldRef('FLD_InterestEventStart'),
             'ReactionEvent1': FieldRef('FLD_InterestEventReaction'),
             'ReactionEvent2': FieldRef('FLD_InterestEventReaction'),
             'ReactionEvent3': FieldRef('FLD_InterestEventReaction'),
             'ReactionEvent4': FieldRef('FLD_InterestEventReaction'),
             'ReactionEvent5': FieldRef('FLD_InterestEventReaction'),
             'ReactionEvent6': FieldRef('FLD_InterestEventReaction')}),
        'FLD_KizunaChangeFlag': TableInfo(
            {'EventID': refset_event,
             'NpcIconFlag': FieldRef('2BBE255B'),
             'ColonyIconFlag': FieldRef('E1C78647'),
             'ArrowNpcFlag': FieldRef('861D003A'),
             'ArrowColonyFlag': FieldRef('FAC1F258')}),
        'FLD_MealRecipe': TableInfo(
            {'Name': TextRef('0103F5B8')},
            row_name='Name'),
        'FLD_NpcList': TableInfo(
            {'TalkListID': FieldRef('FLD_NpcTalkList'),
             # This could potentially be a FieldRef (link reference), but
             # we leave it as a TextRef to simplify ordering issues with
             # all the other tables that reference NPCs.
             'Base_Resource': TextRef('FLD_NpcResource', field='Name'),
             'Resource1': FieldRef('FLD_NpcResource'),
             'Resource2': FieldRef('FLD_NpcResource'),
             'Resource3': FieldRef('FLD_NpcResource'),
             'Resource4': FieldRef('FLD_NpcResource')},
            row_name='Base_Resource'),
        'FLD_NpcResource': TableInfo(
            {'Name': TextRef('msg_npc_name'),
             'Nickname': TextRef('msg_npc_tag_name')},
            row_name='Name'),
        'FLD_NpcTalkList': TableInfo(
            {'BaseTalkID': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk1': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk2': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk3': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk4': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk5': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk6': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk7': FieldRef('FLD_NpcTalkResource'),
             'QuestTalk8': FieldRef('FLD_NpcTalkResource'),
             'TalkID1': FieldRef('FLD_NpcTalkResource'),
             'TalkID2': FieldRef('FLD_NpcTalkResource'),
             'TalkID3': FieldRef('FLD_NpcTalkResource'),
             'TalkID4': FieldRef('FLD_NpcTalkResource'),
             'TalkID5': FieldRef('FLD_NpcTalkResource')}),
        'FLD_NpcTalkResource': TableInfo(
            {'BaseEventName': refset_event_name,
             'EventName1': refset_event_name,
             'EventName2': refset_event_name,
             'EventName3': refset_event_name,
             'EventName4': refset_event_name,
             'EventName5': refset_event_name,
             'EventName6': refset_event_name,
             'EventName7': refset_event_name,
             'EventName8': refset_event_name,
             'EventName9': refset_event_name,
             'EventName10': refset_event_name}),
        'FLD_PerkPermanent': TableInfo(
            {'Name': TextRef('msg_fld_perk_name'),
             'Caption': TextRef('msg_fld_perk_name')},
            row_name='Name'),
        'FLD_PerkTemporary': TableInfo(
            {'Name1': TextRef('msg_fld_perk_name'),
             'Name2': TextRef('msg_fld_perk_name'),
             'Name3': TextRef('msg_fld_perk_name'),
             'Caption1': TextRef('msg_fld_perk_name'),
             'Caption2': TextRef('msg_fld_perk_name'),
             'Caption3': TextRef('msg_fld_perk_name')}),
        'FLD_RelationColony': TableInfo(
            {'Colony_A': FieldRef('FLD_ColonyList'),
             'Colony_B': FieldRef('FLD_ColonyList'),
             'Text1': TextRef('msg_kizuna_name'),
             'Text2': TextRef('msg_kizuna_name'),
             'Text3': TextRef('msg_kizuna_name'),
             'Text4': TextRef('msg_kizuna_name'),
             'Text5': TextRef('msg_kizuna_name')}),
        'FLD_RelationNpc': TableInfo(
            {'NPC_A': FieldRef('FLD_NpcList'),
             'NPC_B': FieldRef('FLD_NpcList'),
             'Text1': TextRef('msg_kizuna_name'),
             'Text2': TextRef('msg_kizuna_name'),
             'Text3': TextRef('msg_kizuna_name'),
             'Text4': TextRef('msg_kizuna_name'),
             'Text5': TextRef('msg_kizuna_name')}),
        'FLD_UMonsterList': TableInfo(
            {'Zone': FieldRef('SYS_MapList')}),
        'GMK_ComSpot': TableInfo(
            {'SpotName': TextRef('msg_comspot_name')},
            {'Text': TextRef('msg_comspot_text')}),
        'ITM_Accessory': TableInfo(
            {'Name': TextRef('msg_item_accessory'),
             'ForgeType': TableRef()},
            row_name='Name'),
        'ITM_Collection': TableInfo(
            {'Name': TextRef('msg_item_collection'),
             'Name2': TextRef('msg_item_collection')},
            row_name='Name'),
        'ITM_Collepedia': TableInfo(
            {'Name': TextRef('BEDB6533'),
             'Text': TextRef('BEDB6533'),
             'Text2': TextRef('BEDB6533'),
             'Reward1': FieldRef('ITM_RewardCollepedia'),
             'RelationID': FieldRef('FLD_RelationNpc'),
             'ColonyRelationID': FieldRef('FLD_RelationColony')},
            row_name='Text'),
        'ITM_Cylinder': TableInfo(
            {'Name': TextRef('msg_item_cylinder')},
            row_name='Name'),
        'ITM_Exchange': TableInfo(
            {'Name': TextRef('msg_item_exchange')}),
        'ITM_Extra': TableInfo(
            {'Name': TextRef('msg_item_extra'),
             'Name2': TextRef('msg_item_extra')}),
        'ITM_Gem': TableInfo(
            {'Name': TextRef('msg_item_gem'),
             'Name_dlc04': TextRef('msg_item_gem'),
             'Craft': FieldRef('BTL_GemCraft'),
             'Craft2': FieldRef('BTL_GemCraft')},
            row_name='Name'),
        'ITM_Info': TableInfo(
            {'Name': TextRef('CA2198EC')},
            row_name='Name'),
        'ITM_Precious': TableInfo(
            {'Name': TextRef('msg_item_precious'),
             'Caption': TextRef('msg_item_precious'),
             'Name2': TextRef('msg_item_precious'),
             'Caption2': TextRef('msg_item_precious')},
            row_name='Name'),
        'ITM_RewardAssort': TableInfo(
            re_xrefs={r'Reward\d+': refset_item}),
        'ITM_RewardCollepedia': TableInfo(
            {'Reward1': refset_item}),
        'ITM_RewardQuest': TableInfo(
            {'Reward1': refset_item,
             'Reward2': refset_item,
             'Reward3': refset_item,
             'Reward4': refset_item}),
        'MNU_DLCVolInfo': TableInfo(
            {'field_2AF7F370': FieldRef('msg_mnu_dlc_info'),
             'ReleaseStatusText': FieldRef('msg_mnu_dlc_info'),
             'SubTitleText': FieldRef('msg_mnu_dlc_info')}),
        'MNU_DlcGift': TableInfo(
            {'vol_id': FieldRef('MNU_DLCVolInfo'),
             'contents_id': FieldRef('MNU_DLCContentsInfo')}),
        'FDF52BFB': TableInfo(
            {'vol_id': FieldRef('MNU_DLCVolInfo'),
             'cat_id': refset_item,
             'condition': FieldRef('FLD_ConditionList')}),
        'MNU_EventTheater_scn': TableInfo(
            {'title': TextRef('msg_mnu_event_name'),
             'scn_category': TextRef('msg_mnu_event_theater_ms',
                                     lookup=lookup_scn_category),
             'scn_group': TextRef('msg_mnu_event_theater_ms',
                                  lookup=lookup_scn_group)},
            re_xrefs={r'ev\d+_id': refset_event},
            row_name='title'),
        'MNU_HeroDictionary': TableInfo(
            {'CVName': TextRef('msg_mnu_hero_book'),
             'CVName2': TextRef('msg_mnu_hero_book'),
             'ArtistName': TextRef('msg_mnu_hero_book'),
             'WakeupCondition': FieldRef('FLD_ConditionList'),
             'WakeupQuest': FieldRef('QST_List'),
             'field_3530020D': TextRef('msg_mnu_hero_hint'),
             'field_C65F4B14': TextRef('msg_mnu_hero_hint'),
             'Arts1': FieldRef('BTL_Arts_PC'),
             'Arts2': FieldRef('BTL_Arts_PC'),
             'Arts3': FieldRef('BTL_Arts_PC'),
             'Arts4': FieldRef('BTL_Arts_PC'),
             'Arts5': FieldRef('BTL_Arts_PC'),
             'Arts6': FieldRef('BTL_Arts_PC')}),
        'MNU_MapInfo': TableInfo(
            {'disp_name': TextRef('msg_mnu_minimap_areaname')},
            row_name='disp_name'),
        'MNU_MapInfoFile': TableInfo(
            {'top_id': FieldRef('MNU_MapInfo')}),
        'MNU_PatchDetailA':
            TableInfo({'DetailIndexText': TextRef('msg_mnu_patch_info'),
                       'DetailInfoText': TextRef('msg_mnu_patch_info'),
                       'field_444EEAFE': TextRef('msg_mnu_patch_info')}),
        'MNU_PatchInfo': TableInfo(
            {'PatchNameText': TextRef('msg_mnu_patch_info'),
             'field_2AF7F370': TextRef('msg_mnu_patch_info')}),
        'MNU_PatchList': TableInfo(
            {'LinkDLC': FieldRef('MNU_DLCVolInfo')}),
        'MNU_ShopList': TableInfo(
            {'Name': TextRef('msg_shop_name'),
            'TableID': FieldRef('MNU_ShopTable')},
            row_name='Name'),
        'MNU_TipsList': TableInfo(
            {'Title': TextRef('msg_mnu_tutorial_tips'),
             'Comment1': TextRef('msg_mnu_tutorial_tips'),
             'Comment2': TextRef('msg_mnu_tutorial_tips'),
             'Comment3': TextRef('msg_mnu_tutorial_tips'),
             'Comment4': TextRef('msg_mnu_tutorial_tips'),
             'Comment5': TextRef('msg_mnu_tutorial_tips'),
             'Comment6': TextRef('msg_mnu_tutorial_tips')}),
        'MNU_UroSkillList': TableInfo(
            {'SkillID': FieldRef('BTL_Skill_PC'),
             'UroBodyID': FieldRef('CHR_UroBody')}),
        'MNU_WeaponCraft': TableInfo(
            {'WeaponName': TextRef('msg_btl_weapon_type')}),
        'MNU_game_option_category': TableInfo(
            {'page_sheet': TableRef(),
             'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option')}),
        'MNU_option_brightness': TableInfo(
            {'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option'),
             'help1': TextRef('msg_mnu_option'),
             'help2': TextRef('msg_mnu_option'),
             'help3': TextRef('msg_mnu_option'),
             'help4': TextRef('msg_mnu_option'),
             'field_5925DC4C': TextRef('msg_mnu_option'),
             'field_7D13B44A': TextRef('msg_mnu_option'),
             'field_B6E3A0D7': TextRef('msg_mnu_option'),
             'field_D8225635': TextRef('msg_mnu_option'),
             'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_option_camera': TableInfo(
            {'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option'),
             'help1': TextRef('msg_mnu_option'),
             'help2': TextRef('msg_mnu_option'),
             'help3': TextRef('msg_mnu_option'),
             'help4': TextRef('msg_mnu_option'),
             'field_5925DC4C': TextRef('msg_mnu_option'),
             'field_7D13B44A': TextRef('msg_mnu_option'),
             'field_B6E3A0D7': TextRef('msg_mnu_option'),
             'field_D8225635': TextRef('msg_mnu_option'),
             'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_option_display':
            TableInfo({'name': TextRef('msg_mnu_option'),
                       'help': TextRef('msg_mnu_option'),
                       'help1': TextRef('msg_mnu_option'),
                       'help2': TextRef('msg_mnu_option'),
                       'help3': TextRef('msg_mnu_option'),
                       'help4': TextRef('msg_mnu_option'),
                       'field_5925DC4C': TextRef('msg_mnu_option'),
                       'field_7D13B44A': TextRef('msg_mnu_option'),
                       'field_B6E3A0D7': TextRef('msg_mnu_option'),
                       'field_D8225635': TextRef('msg_mnu_option'),
                       'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_option_formation':
            TableInfo({'name': TextRef('msg_mnu_option'),
                       'help': TextRef('msg_mnu_option'),
                       'help1': TextRef('msg_mnu_option'),
                       'help2': TextRef('msg_mnu_option'),
                       'help3': TextRef('msg_mnu_option'),
                       'help4': TextRef('msg_mnu_option'),
                       'field_5925DC4C': TextRef('msg_mnu_option'),
                       'field_7D13B44A': TextRef('msg_mnu_option'),
                       'field_B6E3A0D7': TextRef('msg_mnu_option')}),
        'MNU_option_game': TableInfo(
            {'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option'),
             'help1': TextRef('msg_mnu_option'),
             'help2': TextRef('msg_mnu_option'),
             'help3': TextRef('msg_mnu_option'),
             'help4': TextRef('msg_mnu_option'),
             'field_5925DC4C': TextRef('msg_mnu_option'),
             'field_7D13B44A': TextRef('msg_mnu_option'),
             'field_B6E3A0D7': TextRef('msg_mnu_option'),
             'field_D8225635': TextRef('msg_mnu_option'),
             'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_option_message': TableInfo(
            {'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option'),
             'help1': TextRef('msg_mnu_option'),
             'help2': TextRef('msg_mnu_option'),
             'help3': TextRef('msg_mnu_option'),
             'help4': TextRef('msg_mnu_option'),
             'field_5925DC4C': TextRef('msg_mnu_option'),
             'field_7D13B44A': TextRef('msg_mnu_option'),
             'field_B6E3A0D7': TextRef('msg_mnu_option'),
             'field_D8225635': TextRef('msg_mnu_option'),
             'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_option_notice': TableInfo(
            {'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option'),
             'help1': TextRef('msg_mnu_option'),
             'help2': TextRef('msg_mnu_option'),
             'help3': TextRef('msg_mnu_option'),
             'help4': TextRef('msg_mnu_option'),
             'field_5925DC4C': TextRef('msg_mnu_option'),
             'field_7D13B44A': TextRef('msg_mnu_option'),
             'field_B6E3A0D7': TextRef('msg_mnu_option'),
             'field_D8225635': TextRef('msg_mnu_option'),
             'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_option_sound': TableInfo(
            {'name': TextRef('msg_mnu_option'),
             'help': TextRef('msg_mnu_option'),
             'help1': TextRef('msg_mnu_option'),
             'help2': TextRef('msg_mnu_option'),
             'help3': TextRef('msg_mnu_option'),
             'help4': TextRef('msg_mnu_option'),
             'field_5925DC4C': TextRef('msg_mnu_option'),
             'field_7D13B44A': TextRef('msg_mnu_option'),
             'field_B6E3A0D7': TextRef('msg_mnu_option'),
             'field_D8225635': TextRef('msg_mnu_option'),
             'field_6FBE92E0': TextRef('msg_mnu_option')}),
        'MNU_saveload_scenario': TableInfo(
            {'Chapter': TextRef('msg_mnu_saveload'),
             'ScenarioCond': FieldRef('FLD_ConditionList')}),
        'QST_List': TableInfo(
            {'QuestTitle': TextRef('msg_qst_task'),
             'Summary': TextRef('msg_qst_task'),
             'ResultA': TextRef('msg_qst_task'),
             'ResultB': TextRef('msg_qst_task'),
             'RewardSetA': FieldRef('ITM_RewardQuest'),
             'RewardSetB': FieldRef('ITM_RewardQuest'),
             'StartPurpose': FieldRef('QST_Purpose'),
             'LinkQuest': FieldRef('QST_List')},
            row_name='QuestTitle'),
        'QST_OverWrite': TableInfo(
            {'OverWriteText': TextRef('msg_qst_overwrite')}),
        'QST_Purpose': TableInfo(
            {'CallEventA': refset_event_name,
             'CallEventB': refset_event_name,
             'NextPurposeA': FieldRef('QST_Purpose'),
             'NextPurposeB': FieldRef('QST_Purpose')}),
        'QST_RequestItemSet': TableInfo(
            {'Name': TextRef('msg_qst_RequestItemSet')},
            row_name='Name'),
        'QST_Task': TableInfo(
            {'TaskID1': FieldRef(lookup=lookup_qst_task),
             'TaskLog1': TextRef('msg_qst_task'),
             'TaskID2': FieldRef(lookup=lookup_qst_task),
             'TaskLog2': TextRef('msg_qst_task'),
             'TaskID3': FieldRef(lookup=lookup_qst_task),
             'TaskID4': FieldRef(lookup=lookup_qst_task)},
            row_name='TaskLog1'),
        'QST_TaskBattle': TableInfo(
            {'TargetID': FieldRef(lookup=lookup_qst_battle_wave)}),
        'QST_TaskCollect': TableInfo(
            {'TargetID': refset_item}),
        'QST_TaskRequest': TableInfo(
            {'ItemSetID1': FieldRef('QST_RequestItemSet'),
             'ItemSetID2': FieldRef('QST_RequestItemSet'),
             'ItemSetID3': FieldRef('QST_RequestItemSet'),
             'ItemSetID4': FieldRef('QST_RequestItemSet'),
             'ItemSetID5': FieldRef('QST_RequestItemSet'),
             'ItemSetID6': FieldRef('QST_RequestItemSet'),
             'ItemSetID7': FieldRef('QST_RequestItemSet'),
             'ItemSetID8': FieldRef('QST_RequestItemSet'),
             'LinkQuestTask': FieldRef('QST_Task')}),
        'QST_TaskTalk': TableInfo(
            {'TargetID': FieldRef('FLD_NpcList')}),
        'RSC_IK': TableInfo(
            {'FootL00': FieldRef('RSC_FootIK'),
             'FootR00': FieldRef('RSC_FootIK'),
             'FootL01': FieldRef('RSC_FootIK'),
             'FootR01': FieldRef('RSC_FootIK'),
             'FootL02': FieldRef('RSC_FootIK'),
             'FootR02': FieldRef('RSC_FootIK'),
             'Placement': FieldRef('RSC_PlacementIK'),
             'Toe': FieldRef('RSC_ToeIK'),
             'Spine': FieldRef('RSC_SpineIK'),
             'LookAt': FieldRef('RSC_LookAtIK'),
             'Eye': FieldRef('RSC_EyeIK'),
             'SlopeGround': FieldRef('RSC_SlopeGroundIK')}),
        'SYS_CharacterDirection': TableInfo(
            {'EffectID': FieldRef('SYS_CommonEffect'),
             'BranchID': FieldRef('SYS_DirectionBranch'),
             'ParamID': FieldRef('SYS_DirectionParam')}),
        'SYS_CommonDirection': TableInfo(
            {'DirectionID': FieldRef('SYS_CharacterDirection'),
             'EndDirectionID': FieldRef('SYS_CharacterDirection')}),
        'SYS_FlowEventArtsSet': TableInfo(
            {'ChrID': FieldRef('CHR_PC'),
             'ClassID': FieldRef('BTL_Talent'),
             'ArtsID': FieldRef('BTL_Arts_PC')}),
        'SYS_FlowEventList': TableInfo(
            {'EventID': FieldRef(lookup=lookup_flow_event)}),
        'SYS_FlowEventDropInfoPiece': TableInfo(
            {'NPC': FieldRef('FLD_NpcList')}),
        'SYS_GimmickLocation': TableInfo(
            {'field_6C50B44E': FieldRef('6EDF0096')},
            row_name='GimmickID'),
        'SYS_GimmickLocation_dlc04': TableInfo(
            {'field_6C50B44E': FieldRef('6EDF0096')},
            row_name='GimmickID'),
        'SYS_GimmickPreparing': TableInfo(
            {'Gimmick': refset_gimmick}),
        'SYS_MapJumpList': TableInfo(
            {'FormationID': refset_gimmick}),
        'SYS_MapList': TableInfo(
            {'Name': TextRef('msg_location_name'),
             'ResourceId': FieldRef('RSC_MapFile'),
             'WeatherData': FieldRef('SYS_WeatherTable')},
            row_name='Name'),
        'SYS_TrialList': TableInfo(
            {'Title': TextRef('msg_mnu_tutorial_tips'),
             'Leader': FieldRef('CHR_PC'),
             'Party': FieldRef('SYS_TrialPartyInfo')},
            row_name='Title'),
        'SYS_TrialPartyInfo': TableInfo(
            {'PC01': FieldRef('CHR_PC'),
             'ArtsSet01': FieldRef('SYS_TrialPcInfo'),
             'PC02': FieldRef('CHR_PC'),
             'ArtsSet02': FieldRef('SYS_TrialPcInfo'),
             'PC03': FieldRef('CHR_PC'),
             'ArtsSet03': FieldRef('SYS_TrialPcInfo'),
             'PC04': FieldRef('CHR_PC'),
             'ArtsSet04': FieldRef('SYS_TrialPcInfo'),
             'PC05': FieldRef('CHR_PC'),
             'ArtsSet05': FieldRef('SYS_TrialPcInfo'),
             'PC06': FieldRef('CHR_PC'),
             'ArtsSet06': FieldRef('SYS_TrialPcInfo')}),
        'SYS_TrialPcInfo': TableInfo(
            {'Talent': FieldRef('BTL_Talent'),
             'arts01': FieldRef('BTL_Arts_PC'),
             'arts02': FieldRef('BTL_Arts_PC'),
             'arts03': FieldRef('BTL_Arts_PC'),
             'arts04': FieldRef('BTL_Arts_PC'),
             'arts05': FieldRef('BTL_Arts_PC'),
             'arts06': FieldRef('BTL_Arts_PC'),
             'NoahTalentArts': FieldRef('BTL_Arts_PC')}),
        'SYS_Tutorial': TableInfo(
            {'EnemyInfo': FieldRef('SYS_TutorialEnemyInfo')}),
        'SYS_TutorialEnemyInfo': TableInfo(
            {'field_10FF2123': FieldRef('FLD_EnemyData'),
             'field_1A391DEB': FieldRef('FLD_EnemyData'),
             'field_032170A4': FieldRef('FLD_EnemyData')}),
        'SYS_TutorialHintA': TableInfo(
            {'Text1': TextRef('msg_mnu_tutorial_tips'),
             'Text2': TextRef('msg_mnu_tutorial_tips')}),
        'SYS_TutorialMessage': TableInfo(
            {'Title': TextRef('msg_mnu_tutorial_tips'),
             'Text': TextRef('msg_mnu_tutorial_tips'),
             'Text2': TextRef('msg_mnu_tutorial_tips')},
            row_name='Title'),
        'SYS_TutorialSummary': TableInfo(
            {'Title': TextRef('msg_mnu_tutorial_tips')},
            row_name='Title'),
        'SYS_TutorialTask': TableInfo(
            {'Title': TextRef('msg_mnu_tutorial_tips')},
            row_name='Title'),
        'SYS_TutorialTelop': TableInfo(
            {'Title': TextRef('msg_mnu_tutorial_tips')}),
        'SYS_WeatherRate': TableInfo(
            {'Weather1': FieldRef('RSC_WeatherSet'),
             'Weather2': FieldRef('RSC_WeatherSet'),
             'Weather3': FieldRef('RSC_WeatherSet'),
             'Weather4': FieldRef('RSC_WeatherSet')}),
        'SYS_WeatherTable': TableInfo(
            {'TimeZone01': FieldRef('SYS_WeatherRate'),
             'TimeZone02': FieldRef('SYS_WeatherRate'),
             'TimeZone03': FieldRef('SYS_WeatherRate'),
             'TimeZone04': FieldRef('SYS_WeatherRate'),
             'TimeZone05': FieldRef('SYS_WeatherRate')}),
        'VO_BattleSP': TableInfo(
            re_xrefs={r'MotionState[1-8]': FieldRef('BTL_MotionState')}),
        'gimmickEvent': TableInfo(
            {'Name': TextRef('msg_fld_searchpoint')}),
        'gimmickLocation': TableInfo(
            {'LocationName': TextRef('msg_location_name')},
             row_name='LocationName'),
        'ma01a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma04a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma07a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma09a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma11a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma14a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma15a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma17a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma20a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma22a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma25a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma40a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma44a_GMK_Location': TableInfo(
            row_name='LocationName'),
        'ma90a_GMK_Location': TableInfo(
            row_name='LocationName'),
        '02E2BD0D': TableInfo(
            {'affType': FieldRef('76D0D7D9'),
             'matchPop1': refset_gimmick,
             'matchPop2': refset_gimmick,
             'matchPop3': refset_gimmick,
             'matchPop4': refset_gimmick,
             'CollectionID': FieldRef('FLD_AffCollection')}),
        '0184414B': TableInfo(
            {'Contents1': FieldRef('7138BADF'),
             'Contents2': FieldRef('7138BADF'),
             'Contents3': FieldRef('7138BADF'),
             'Contents4': FieldRef('7138BADF')}),
        '0B368E78': TableInfo(
            {'EffectCondition': FieldRef('FLD_ConditionList'),
             'SeCondition': FieldRef('FLD_ConditionList')}),
        '0F058F3F': TableInfo(
            {'Contents1': FieldRef('ABE85D5D'),
             'Contents2': FieldRef('ABE85D5D'),
             'Contents3': FieldRef('ABE85D5D'),
             'Contents4': FieldRef('ABE85D5D')}),
        '0F68F195': TableInfo(
            {'Contents1': FieldRef('70810224'),
             'Contents2': FieldRef('70810224'),
             'Contents3': FieldRef('70810224'),
             'Contents4': FieldRef('70810224')}),
        '152F4D70': TableInfo(
            {'field_791E2B72': FieldRef('BTL_EnemyDrop_Appoint')}),
        '1623B3A0': TableInfo(
            {'ContentsID': FieldRef('MNU_DLCContentsInfo')}),
        '1A109460': TableInfo(
            {'ItmGemID': refset_item}),  # mapping from gem ID to item ID
        '268AE713': TableInfo(
            {'affType': FieldRef('76D0D7D9')}),
        '296A9010': TableInfo(
            {'EventID': refset_event_name}),
        '39D667D1': TableInfo(
            {'Talent': FieldRef('BTL_Talent'),
             'UIName1': TextRef('msg_mnu_char_ms'),
             'UIName2': TextRef('msg_mnu_char_ms'),
             'UIName3': TextRef('msg_mnu_char_ms'),
             'UIName4': TextRef('msg_mnu_char_ms'),
             'UIName5': TextRef('msg_mnu_char_ms'),
             'UIName6': TextRef('msg_mnu_char_ms')}),
        '4DA4962C': TableInfo(
            {'NPC': FieldRef('FLD_NpcList')}),
        '55C603C7': TableInfo(
            {'affType': FieldRef('76D0D7D9')}),
        '57554B95': TableInfo(
            {'Contents1': FieldRef('D4A3534F'),
             'Contents2': FieldRef('D4A3534F'),
             'Contents3': FieldRef('D4A3534F'),
             'Contents4': FieldRef('D4A3534F')}),
        '5A6A68B2': TableInfo(
            {'PC1': FieldRef('CHR_PC'),
             'PC2': FieldRef('CHR_PC')}),
        '5A744A5C': TableInfo(
            {'name': TextRef('msg_mnu_mainmenu'),
             'hint': TextRef('msg_mnu_mainmenu')}),
        '5B1907A1': TableInfo(
            {'TargetID1': FieldRef('FLD_NpcList'),
             'TargetID2': FieldRef('FLD_NpcList'),
             'TargetID3': FieldRef('FLD_NpcList'),
             'TargetID4': FieldRef('FLD_NpcList'),
             'TargetID5': FieldRef('FLD_NpcList'),
             'TargetID6': FieldRef('FLD_NpcList'),
             'TargetID7': FieldRef('FLD_NpcList'),
             'TargetID8': FieldRef('FLD_NpcList')}),
        '5F654D94': TableInfo(
            {'Talent': FieldRef('BTL_Talent'),
             'SkillID': FieldRef('BTL_Skill_PC')}),
        '62E4FA3E': TableInfo(
            {'Contents1': FieldRef('7A6735C6'),
             'Contents2': FieldRef('7A6735C6'),
             'Contents3': FieldRef('7A6735C6'),
             'Contents4': FieldRef('7A6735C6')}),
        '6EC8096C': TableInfo(
            {'CookName': FieldRef('FLD_CookRecipe')}),
        '6EDF0096': TableInfo(
            {'Item': FieldRef('7729B35C')}),
        '70810224': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        '7138BADF': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        '72C56041': TableInfo(
            {'PC1': FieldRef('CHR_PC'),
             'Object1': FieldRef('RSC_MapObjList'),
             'PC2': FieldRef('CHR_PC'),
             'Object2': FieldRef('RSC_MapObjList')}),
        # Special-attack animation hit events; Arts references category 4 segments.
        '73F39787': TableInfo(
            {'Arts': FieldRef('BTL_Arts_PC')}),
        '76FFBF3F': TableInfo(
            {'affType': FieldRef('76D0D7D9')}),
        '7A066663': TableInfo(
            {'TaskID': FieldRef(
                ('QST_TaskAsk', 'QST_TaskBattle', 'QST_TaskChase',
                 'QST_TaskCollect', 'QST_TaskCollepedia', 'QST_TaskCondition',
                 'QST_TaskEvent', 'QST_TaskFollow', 'QST_TaskGimmick',
                 'QST_TaskReach', 'QST_TaskRequest', 'QST_TaskTalk',
                 'QST_TaskTalkGroup'))}),
        '7A25F920': TableInfo(
            {'Contents1': FieldRef('808F8A04'),
             'Contents2': FieldRef('808F8A04'),
             'Contents3': FieldRef('808F8A04'),
             'Contents4': FieldRef('808F8A04')}),
        '7A6735C6': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        '7E6F5DCC': TableInfo(
            {'name': TextRef('msg_mnu_mainmenu')}),
        '808F8A04': TableInfo({
                'Text1': TextRef('msg_autotalk'),
                'Text2': TextRef('msg_autotalk'),
                'Text3': TextRef('msg_autotalk')}),
        '861D003A': TableInfo(
            {'RelationID1': FieldRef('FLD_RelationNpc'),
             'RelationID2': FieldRef('FLD_RelationNpc'),
             'RelationID3': FieldRef('FLD_RelationNpc'),
             'RelationID4': FieldRef('FLD_RelationNpc'),
             'RelationID5': FieldRef('FLD_RelationNpc'),
             'RelationID6': FieldRef('FLD_RelationNpc'),
             'RelationID7': FieldRef('FLD_RelationNpc'),
             'RelationID8': FieldRef('FLD_RelationNpc'),
             'RelationID9': FieldRef('FLD_RelationNpc'),
             'RelationID10': FieldRef('FLD_RelationNpc')}),
        'MNU_DLCCollepedia': TableInfo(
            {'AreaID': FieldRef('ma40a_GMK_Location'),
             'Category': TextRef('msg_mnu_dlc_collepedia')}),
        '9AE9C010': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        '9ED5F02A': TableInfo(
            {'EventID': refset_event_name}),
        'A24771FC': TableInfo(
            {'Contents1': FieldRef('9AE9C010'),
             'Contents2': FieldRef('9AE9C010'),
             'Contents3': FieldRef('9AE9C010'),
             'Contents4': FieldRef('9AE9C010')}),
        'A6AAF689': TableInfo(
            {'ArtsID': FieldRef('BTL_Arts_PC')}),
        'ABE85D5D': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        'B30AE3F7': TableInfo(
            {'name': TextRef('msg_mnu_mainmenu'),
             'hint': TextRef('msg_mnu_mainmenu')}),
        'B4158056': TableInfo(
            {'AreaID': FieldRef('ma40a_GMK_Location')}),
        'B971C420': TableInfo(
            {'Talent': FieldRef('BTL_Talent'),
             'ArtsID': FieldRef(('BTL_Arts_PC', 'E29EF7E9'))}),
        'BB82DEE6': TableInfo(
            {'Name': TextRef('F6E689C3')},
            row_name='Name'),
        'BF287371': TableInfo(
            {'affType': FieldRef('76D0D7D9')}),
        'C29E28FD': TableInfo(
            {'Object1': FieldRef('RSC_MapObjList')}),
        'C566F8E6': TableInfo(
            {'RewardID': FieldRef('ITM_RewardAssort')}), # some ma40a_GMK table
        'CC55A8C8': TableInfo(
            {'setupName': refset_event_name}),
        'D327B2BC': TableInfo(
            {'TaskID': FieldRef('QST_Task')}),
        'D4A3534F': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        'D9B88F26': TableInfo(
            {'Name': TextRef('msg_btl_chainorder_name'),
             'CompBonus1': FieldRef('BTL_Enhance'),
             'CompBonus2': FieldRef('BTL_Enhance'),
             'CompBonus3': FieldRef('BTL_Enhance'),
             'CompBonus4': FieldRef('BTL_Enhance'),
             'CompBonus5': FieldRef('BTL_Enhance'),
             'KeyChr1': FieldRef('CHR_PC'),
             'KeyChr2': FieldRef('CHR_PC'),
             'KeyChr3': FieldRef('CHR_PC'),
             'KeyChr4': FieldRef('CHR_PC'),
             'KeyChr5': FieldRef('CHR_PC'),
             'KeyChr6': FieldRef('CHR_PC')},
            row_name='Name'),
        'DA526616': TableInfo(
            {'VolID': FieldRef('5CD15665')}),
        'DEC58736': TableInfo(
            {'name': TextRef('msg_mnu_mainmenu'),
             'hint': TextRef('msg_mnu_mainmenu')}),
        'DF81B4D2': TableInfo(
            {'affType': FieldRef('76D0D7D9')}),
        'E44BEAA2': TableInfo(
            {'PC': FieldRef('CHR_PC')}),
        'E97C90CE': TableInfo(
            {'name': TextRef('msg_mnu_mainmenu'),
             'hint': TextRef('msg_mnu_mainmenu')}),
        'F0A0A1B1': TableInfo(
            {'Text1': TextRef('msg_autotalk'),
             'Text2': TextRef('msg_autotalk'),
             'Text3': TextRef('msg_autotalk')}),
        'F0D5C3B6': TableInfo(
            {'EventID': refset_event_name}),
        'F936594B': TableInfo(
            {'SpotName': TextRef('msg_comspot_name')}),
        'FAC1F258': TableInfo(
            {'RelationID1': FieldRef('FLD_RelationColony'),
             'RelationID2': FieldRef('FLD_RelationColony'),
             'RelationID3': FieldRef('FLD_RelationColony'),
             'RelationID4': FieldRef('FLD_RelationColony')}),
        'FD4384CB': TableInfo(
            {'EventID': refset_event_name}),
        'FEF315B6': TableInfo(
            {'EventID': refset_event_name}),
    }

#-----------------------------------------------------------------------
# Xenoblade X DE table descriptions

class XCXDEResolver(CrossReferenceResolver):

    ######## Value lookup functions

    def lookup_GameCondition(tables, table, row, field_idx, id, ref):
        # Condition type is always in the previous column.
        type = table.get(row, field_idx-1)
        type_map = ('GameCondition', 'Scenario', 'Quest', 'GameEnv',
                    'Flag', 'PTin', 'PTout', 'FriendPoint',
                    'GameStat', 'Segment', 'FNStat', 'Probe',
                    'SocialNpc', 'Item', 'Party', 'SquadFlag',
                    None, 'SquadQuest', 'SquadMission', None,
                    None, 'Mode')
        # NOTE: GameStat, SocialNpc, and Mode are unconfirmed.
        # GameStat (type 8?) appears to have been used in the
        # Wii U version to check BLADE level; that feature was
        # removed in DE, and conditions which used it have been
        # changed to scenario checks (there are no type 8
        # conditions in the DE condition list).
        # SocialNpc (type 12?) only appears with index 1, and
        # its purpose is unknown.
        # Mode (type 21?) has 4 entries, and the 4 referenced
        # conditions with type 21 also use values 1-4 once each,
        # but there are also 100 unreferenced conditions with
        # type 21 values 1-100.
        if type < len(type_map) and type_map[type]:
            type_name = type_map[type]
            table.set(row, field_idx-1, type_name)
            if type == 0:
                return table
            elif type == 21 and id > 4:
                return 'None'
            else:
                return tables[f'FLD_ConditionList_{type_name}']
        else:
            return 'None'

    def lookup_QuestTask(tables, table, row, field_idx, id, ref):
        # Condition type is always in the previous column.
        type = table.get(row, field_idx-1)
        type_name = None
        if type == 1:
            type_name = 'Npc'
            ref_table = 'npc_union'
        elif type == 2:
            type_name = 'Suppress'
            ref_table = 'FLD_QuestSuppress'
        elif type == 3:
            type_name = 'Collect'
            ref_table = 'FLD_QuestCollect'
        elif type == 17:
            type_name = 'GameCondition'
            ref_table = 'FLD_GameCondition'
        if type_name:
            table.set(row, field_idx-1, type_name)
            return tables[ref_table]
        else:
            return 'None'

    def lookup_SegMapInfo(tables, table, row, field_idx, id, ref):
        match = re.match('MNU_SegMapInfo([0-9]{4})$', table.name)
        assert match
        map_id = match.group(1)
        type_field = table.field_index('type')
        type = table.get(row, type_field)
        if type == 1:
            type_name = 'Location'
            ref_table = 'FLD_Location'
        elif type == 2:
            type_name = 'Transport'
            ref_table = f'FLD_NpcPopGimmick{map_id}'
        elif type == 3:
            type_name = 'Event'
            ref_table = 'FLD_EventPopList'
        else:
            return 'None'
        table.set(row, type_field, type_name)
        return tables[ref_table]

    def lookup_SkipTravel_zone(tables, table, row, field_idx, id, ref):
        if id == 21:
            return 'None'  # floating continent
        return tables['MNU_ZoneNameConvert']

    def lookup_SkipTravel_loc(tables, table, row, field_idx, id, ref):
        zone_idx = table.field_index('zone_id')
        if table.get(row, zone_idx) == 21:
            return 'None'  # floating continent
        return tables['fieldnamelist_ms']

    def lookup_SquadTarget(tables, table, row, field_idx, id, ref):
        # Target type is always in the previous column.
        type = table.get(row, field_idx-1)
        try:
            type_name = ('Enemy', 'Item')[type]
        except IndexError:
            return 'None'
        table.set(row, field_idx-1, type_name)
        return tables[f'SCL_SquadTarget{type_name}']

    def lookup_drop_affix(tables, table, row, field_idx, id, ref):
        # Affix IDs reference either ground or skell affixes depending on
        # the item being dropped, so we have to look up the referencing item.
        # We assume DRP_ItemTable has already been processed so we can just
        # look at the xrefs.
        refs = table.getrefs(row)
        if refs:
            # Pick any ref (all should be from DRP_ItemTable).
            ref = (tuple(refs))[0]
            assert ref[0] == 'DRP_ItemTable'
            tbl_ItemTable = tables[ref[0]]
            idx_type = tbl_ItemTable.field_index('ItemType')
            type = tbl_ItemTable.get(tbl_ItemTable.id_to_row(ref[1]), idx_type)
            target_table = None
            if 1 <= type <= 7:
                return tables['BTL_ItemSkill_inner']
            elif 10 <= type <= 19:
                return tables['BTL_ItemSkill_doll']
        return 'None'

    def lookup_en_family(tables, table, row, field_idx, id, ref):
        # Text IDs are off by 1 from the family ID.  There doesn't seem to
        # be a table containing this mapping; it may be hardcoded into the
        # program itself.
        target_table = tables[ref.table]
        return target_table, target_table.id_to_row(id+1)

    # This lookup routine expects the item category field to be specified
    # in FieldRef.field.
    def lookup_item(tables, table, row, field_idx, id, ref):
        category = table.get(row, table.field_index(ref.field))
        if 1 <= category <= 5:
            target_table = 'AMR_PcList'
        elif 6 <= category <= 7:
            target_table = 'WPN_PcList'
        elif category == 9:
            target_table = 'DEF_DlList'
        elif 10 <= category <= 14:
            target_table = 'AMR_DlList'
        elif 15 <= category <= 19:
            target_table = 'WPN_DlList'
        elif 20 <= category <= 21:
            target_table = 'BTL_ItemSkill_inner'
        elif 22 <= category <= 24:
            target_table = 'BTL_ItemSkill_doll'
        elif category == 25:
            target_table = 'ITM_RareRscList'
        elif category == 26:
            target_table = 'ITM_MaterialList'
        elif category == 27:
            target_table = 'ITM_CollectList'
        elif category == 28:
            target_table = 'ITM_BeaconList'
        elif category == 29:
            target_table = 'ITM_PreciousList'
        elif category == 30:
            target_table = 'ITM_PieceList'
        elif category == 31:
            target_table = 'ITM_BattleItem'
        elif category == 64:
            target_table = 'ITM_FigList'
        elif category == 65:
            target_table = 'ITM_Blueprint'
        elif category == 66:
            target_table = 'ITM_InfoList'
        elif category == 70:
            target_table = 'BLH_PetList'
        else:
            return 'None'
        return tables[target_table]

    def lookup_quest_category(tables, table, row, field_idx, id, ref):
        # Can't find an explicit table mapping quest categories to strings,
        # but this gets us the right labels.
        target_table = tables[ref.table]
        target_id = (4709, 4711, 4710, 4712)[id-1]
        return target_table, target_table.id_to_row(target_id)

    def lookup_seg_id(tables, table, row, field_idx, id, ref):
        type_field = table.field_index('seg_type')
        type = table.get(row, type_field)
        assert type > 0
        try:
            type_name = ('Probe', 'Normal', 'Clanhome')[type-1]
        except IndexError:
            return 'None'
        table.set(row, type_field, type_name)
        return tables[f'SEG_{type_name}List']

    def lookup_seg_term_id(tables, table, row, field_idx, id, ref):
        # These fields reference IDs in the SEG_Terminal table of the
        # corresponding map, so we have to find that via xrefs.
        refs = table.getrefs(row)
        if not refs:
            return 'None'
        assert len(refs) == 1
        ref = (tuple(refs))[0]
        assert ref[0].startswith('SEG_Terminal')
        return tables[ref[0]]


    ######## Value postprocessors

    def postproc_enhance(value, table, row, tables):
        value = str(value)
        for n in (1,2):
            param_idx, param_table, param_row = \
                table.field_index(f'param{n}', True), table, row
            if param_idx is not None:
                param = param_table.get(param_row, param_idx)
                if isinstance(param, float) or isinstance(param, int):
                    param = f'{param:g}'
                value = value.replace(f'<<enp{n}>>', param)
        return value


    ######## Convenience variables for reference sets

    # It's unclear which table is used as the base "company list".
    # BTL_CoLimitList looks like an obvious choice, but it has the
    # Meredith and Ma-non name labels swapped, and using it as the
    # reference target would show incorrect names elsewhere.
    # For now we just load names from the message table directly.
    refset_arms_company = TextRef('companynamelist_ms')


    ######## Data tables

    delayed_tables = (
        'DRP_AffixTable',  # must be after DRP_ItemTable
        'DRP_BronzeBoxTable',       # must be after DRP_ItemTable
        'DRP_DlArmorTable_Gold',    # must be after DRP_ItemTable
        'DRP_DlArmorTable_Silver',  # must be after DRP_ItemTable
        'DRP_DlWpnTable_Gold',      # must be after DRP_ItemTable
        'DRP_DlWpnTable_Silver',    # must be after DRP_ItemTable
        'DRP_GoldBoxTable',         # must be after DRP_ItemTable
        'DRP_PcArmorTable_Gold',    # must be after DRP_ItemTable
        'DRP_PcArmorTable_Silver',  # must be after DRP_ItemTable
        'DRP_PcWpnTable_Gold',      # must be after DRP_ItemTable
        'DRP_PcWpnTable_Silver',    # must be after DRP_ItemTable
        'DRP_SilverBoxTable',       # must be after DRP_ItemTable
        'FnetVeinList',    # must be after FLD_Location
        'SEG_ProbeList',   # must be after FnetVeinConfig and SEG_Terminal*
    )

    field_xrefs = {

        'MakerID': refset_arms_company,

        'LearnArts01': FieldRef('BTL_ArtsList'),
        'LearnArts02': FieldRef('BTL_ArtsList'),

        'BufEff1': FieldRef('BTL_BufEffList'),
        'BufEff2': FieldRef('BTL_BufEffList'),
        'BufEff3': FieldRef('BTL_BufEffList'),

        'Buff': FieldRef('BTL_BuffList'),
        'BuffA': FieldRef('BTL_BuffList'),
        'BuffB': FieldRef('BTL_BuffList'),
        'BuffC': FieldRef('BTL_BuffList'),
        'BuffD': FieldRef('BTL_BuffList'),
        'BuffE': FieldRef('BTL_BuffList'),
        'BuffID': FieldRef('BTL_BuffList'),
        'buff_debuff': FieldRef('BTL_BuffList'),

        'BulletID': FieldRef('BTL_BulletList'),

        'BookID': FieldRef('BTL_EnBook'),

        'Enhance': FieldRef('BTL_Enhance'),
        'EnhanceID1': FieldRef('BTL_Enhance'),
        'EnhanceID2': FieldRef('BTL_Enhance'),
        'EnhanceID3': FieldRef('BTL_Enhance'),
        'Enhance[0]': FieldRef('BTL_Enhance'),
        'Enhance[1]': FieldRef('BTL_Enhance'),
        'Enhance[2]': FieldRef('BTL_Enhance'),
        'Enhance[3]': FieldRef('BTL_Enhance'),
        'Enhance[4]': FieldRef('BTL_Enhance'),
        'enhanceID': FieldRef('BTL_Enhance'),

        'LearnSkill01': FieldRef('BTL_SkillClass'),
        'LearnSkill02': FieldRef('BTL_SkillClass'),

        'SoulCode': FieldRef('BTL_SoulCode'),

        'OpenClass': FieldRef('CHR_ClassInfo'),

        'EnemyId': FieldRef('CHR_EnList'),
        'enemy_id': FieldRef('CHR_EnList'),

        'ProxyID': FieldRef('CHR_ProxyList'),

        'CONDITION1': FieldRef('FLD_GameCondition'),
        'CONDITION2': FieldRef('FLD_GameCondition'),
        'CONDITION3': FieldRef('FLD_GameCondition'),
        'CONDITION4': FieldRef('FLD_GameCondition'),
        'Condition': FieldRef('FLD_GameCondition'),
        'Condition1': FieldRef('FLD_GameCondition'),
        'ConditionA': FieldRef('FLD_GameCondition'),
        'ConditionB': FieldRef('FLD_GameCondition'),
        'GameCondition': FieldRef('FLD_GameCondition'),
        'cond': FieldRef('FLD_GameCondition'),
        'cond1': FieldRef('FLD_GameCondition'),
        'cond2': FieldRef('FLD_GameCondition'),
        'cond3': FieldRef('FLD_GameCondition'),
        'cond4': FieldRef('FLD_GameCondition'),
        'cond5': FieldRef('FLD_GameCondition'),
        'condition': FieldRef('FLD_GameCondition'),
        'condition2': FieldRef('FLD_GameCondition'),
        'condition3': FieldRef('FLD_GameCondition'),
        'condition4': FieldRef('FLD_GameCondition'),
        'condition5': FieldRef('FLD_GameCondition'),
        'gameCond': FieldRef('FLD_GameCondition'),
        'gameCondId': FieldRef('FLD_GameCondition'),
        'balloonCond': FieldRef('FLD_GameCondition'),
        'OrderCond': FieldRef('FLD_GameCondition'),
        # These are in FLD_TownInfo*, possibly a "negative condition" for each message
        'field_F55F6CD2': FieldRef('FLD_GameCondition'),
        'field_A9B2A981': FieldRef('FLD_GameCondition'),
        'field_45FA18DE': FieldRef('FLD_GameCondition'),
        'field_17D7EE60': FieldRef('FLD_GameCondition'),
        'field_FE705DC0': FieldRef('FLD_GameCondition'),

        'fieldLoc_id': FieldRef('FLD_Location'),
        'location_id': FieldRef('FLD_Location'),

        'wtr_id': FieldRef('FLD_WeatherAsset'),

        'ItemID': FieldRef(field='ItemType', lookup=lookup_item),
        'itm1ID': FieldRef(field='item1Type', lookup=lookup_item),
        'itm2ID': FieldRef(field='item2Type', lookup=lookup_item),
        'itm3ID': FieldRef(field='item3Type', lookup=lookup_item),
        'itm4ID': FieldRef(field='item4Type', lookup=lookup_item),
        'itm5ID': FieldRef(field='item5Type', lookup=lookup_item),
        'itm6ID': FieldRef(field='item6Type', lookup=lookup_item),
        'itm7ID': FieldRef(field='item7Type', lookup=lookup_item),
        'itm8ID': FieldRef(field='item8Type', lookup=lookup_item),

        'info': FieldRef('ITM_InfoList'),

        'materialMA[0]': FieldRef('ITM_MaterialList'),
        'materialMA[1]': FieldRef('ITM_MaterialList'),
        'materialMA[2]': FieldRef('ITM_MaterialList'),
        'materialST[0]': FieldRef('ITM_MaterialList'),
        'materialST[1]': FieldRef('ITM_MaterialList'),
        'materialST[2]': FieldRef('ITM_MaterialList'),

        'zone': FieldRef('MNU_ZoneNameConvert'),
        'zone_id': FieldRef('MNU_ZoneNameConvert'),

        'bgmCondition': FieldRef('RSC_BgmCondition'),

        'TypeGenus': FieldRef('RSC_EnGenusList'),

        'SeEnvID': FieldRef('RSC_SeEnvList'),
        'se_env_id': FieldRef('RSC_SeEnvList'),

        'call_uid': FieldRef('npc_union'),
        'uid': FieldRef('npc_union'),
        'union_id': FieldRef('npc_union'),

        'infoID': FieldRef(lookup=lookup_SegMapInfo),
        'seg_id': FieldRef(lookup=lookup_seg_id),
    }

    table_info = {
        'AMR_DlList': TableInfo(
            {'Name': TextRef('AMR_DlList_ms'),
             'TypeAmr': TextRef('amrdl_catlist'),
             'Affix[0]': FieldRef('BTL_ItemSkill_doll'),
             'Affix[1]': FieldRef('BTL_ItemSkill_doll'),
             'Affix[2]': FieldRef('BTL_ItemSkill_doll')},
            row_name='Name'),
        'AMR_PcList': TableInfo(
            {'Name': TextRef('AMR_PcList_ms'),
             'Caption': TextRef('AMR_PcList_cap'),
             'TypeAmr': TextRef('amrpc_catlist_ms'),
             'Affix[0]': FieldRef('BTL_ItemSkill_inner'),
             'Affix[1]': FieldRef('BTL_ItemSkill_inner'),
             'Affix[2]': FieldRef('BTL_ItemSkill_inner'),
             'Fashion': FieldRef('ITM_FashionEquip')},
            row_name='Name'),
        'BLH_PCAmrList': TableInfo(
            {'HEAD': FieldRef('AMR_PcList'),
             'UPPER': FieldRef('AMR_PcList'),
             'ARM_R': FieldRef('AMR_PcList'),
             'ARM_L': FieldRef('AMR_PcList'),
             'LOWER': FieldRef('AMR_PcList')}),
        'BLH_PetList': TableInfo(
            {'Name': TextRef('BLH_RoomList_ms'),
             'ItemID': FieldRef('ITM_PreciousList')},
            row_name='Name'),
        'BLH_RoomList': TableInfo(
            {'Parts0NAME': TextRef('BLH_RoomList_ms'),
             'Parts1NAME': TextRef('BLH_RoomList_ms'),
             'Parts2NAME': TextRef('BLH_RoomList_ms'),
             'Parts3NAME': TextRef('BLH_RoomList_ms'),
             'Parts4NAME': TextRef('BLH_RoomList_ms')}),
        'BTL_ArtsList': TableInfo(
            {'Name': TextRef('BTL_ArtsList_ms'),
             'Caption': TextRef('BTL_ArtsList_ms'),
             'RangeCaption': TextRef('BTL_ArtsList_ms')},
            row_name='Name'),
        'BTL_BufEffList': TableInfo(
            {'Caption': TextRef('BTL_BufEffList_ms')},
            row_name='Caption'),
        'BTL_BuffList': TableInfo(
            {'Name': TextRef('BTL_BuffList_ms')},
            row_name='Name'),
        'BTL_BuffWeatherList': TableInfo(
            {'Name': TextRef('BTL_BuffWeatherList_ms')},
            row_name='Name'),
        'BTL_CoLimitList': TableInfo(
            {'name': TextRef('companynamelist_ms'),  # IDs 3 and 4 are swapped in the data!  See note at refset_arms_company
             'CEO': TextRef('CoTxtList_ms'),
             'Caption1': TextRef('CoTxtList_ms'),
             'Caption2': TextRef('CoTxtList_ms')}),
        'BTL_DlArtsList': TableInfo(
            {'Name': TextRef('BTL_DlArtsList_ms'),
             'ActNo': FieldRef('BTL_DlArtsActNoList'),
             'Caption': TextRef('BTL_DlArtsList_ms'),
             'RangeCaption': TextRef('BTL_DlArtsList_ms')},
            row_name='Name'),
        'BTL_DollGearEffect': TableInfo(
            {'GearEffName': TextRef('BTL_DollGearEffect_ms')},
            row_name='GearEffName'),
        'BTL_DollGearList': TableInfo(
            {'job01': FieldRef('BTL_DollGearEffect'),
             'job02': FieldRef('BTL_DollGearEffect'),
             'job03': FieldRef('BTL_DollGearEffect'),
             'job04': FieldRef('BTL_DollGearEffect'),
             'job05': FieldRef('BTL_DollGearEffect'),
             'job06': FieldRef('BTL_DollGearEffect')}),
        'BTL_DrBonus': TableInfo(
            {'Name': TextRef('BTL_DrBonus_ms')}),
        'BTL_EnArtsList': TableInfo(
            {'Name': TextRef('BTL_EnArtsList_ms')},
            row_name='Name'),
        'BTL_EnBook': TableInfo(
            {'Caption': TextRef('BTL_EnBook_ms'),
             'BaseEnemyID': FieldRef('CHR_EnList'),
             'HighEnemyID': FieldRef('CHR_EnList'),
             'MaterialNor1': FieldRef('ITM_MaterialList'),
             'MaterialNor2': FieldRef('ITM_MaterialList'),
             'MaterialNor3': FieldRef('ITM_MaterialList'),
             'MaterialNor4': FieldRef('ITM_MaterialList'),
             'MaterialNor5': FieldRef('ITM_MaterialList'),
             'MaterialNor6': FieldRef('ITM_MaterialList'),
             'MaterialNor7': FieldRef('ITM_MaterialList'),
             'MaterialNor8': FieldRef('ITM_MaterialList')}),
        'BTL_EnBookZone': TableInfo(
            {'Name': TextRef('fieldnamelist_ms'),
             'ZoneID': FieldRef('MNU_ZoneNameConvert')}),
        'BTL_Enhance': TableInfo(
            {'condition': None,  # Unknown, but probably not a GameCondition
             'caption': TextRef('BTL_Enhance_ms', postproc=postproc_enhance)},
            row_name='caption'),
        'BTL_GearChain': TableInfo(
            {'Text': TextRef('BTL_Gear_ms')}),
        'BTL_GearColor': TableInfo(
            {'Text': TextRef('BTL_Gear_ms')}),
        'BTL_GearCombo': TableInfo(
            {'Text': TextRef('BTL_Gear_ms')}),
        'BTL_ItemSkill_doll': TableInfo(
            {'Name': TextRef('BattleSkill_DL_ms'),
             'Caption': TextRef('BattleSkill_DL_ms'),
             'materialST[3]': FieldRef('ITM_RareRscList')},
            row_name='Name'),
        'BTL_ItemSkill_inner': TableInfo(
            {'Name': TextRef('BattleSkill_ms'),
             'Caption': TextRef('BattleSkill_ms'),
             'materialST[3]': FieldRef('ITM_RareRscList')},
            row_name='Name'),
        'BTL_SkillClass': TableInfo(
            {'Name': TextRef('BTL_SkillClass_ms'),
             'Caption': TextRef('BTL_SkillClass_ms')},
            row_name='Name'),
        'BTL_SoulArts': TableInfo(
            {'Name': TextRef('BTL_SoulArts_ms')},
            row_name='Name'),
        'BTL_SoulData': TableInfo(
            {'VoiceID': FieldRef('BTL_SoulVoice')}),
        'BTL_SoulResponse': TableInfo(
            re_xrefs={r'svRes(MA|FE|NP)\[\d+\]': FieldRef('BTL_SoulResCode')}),
        'BTL_SoulTrigger': TableInfo(
            {'Name': TextRef('BTL_SoulVoiceSystem'),
             'Caption': TextRef('BTL_SoulVoiceSystem'),
             'Voice1': FieldRef('BTL_SoulVoice'),
             'Voice2': FieldRef('BTL_SoulVoice'),
             'Voice3': FieldRef('BTL_SoulVoice')},
            row_name='Name'),
        'BTL_SoulVoice': TableInfo(
            {'word_1': TextRef('BTL_SoulVoice01'),
             'word_2': TextRef('BTL_SoulVoice02'),
             'word_3': TextRef('BTL_SoulVoice03'),
             'word_4': TextRef('BTL_SoulVoice04'),
             'word_5': TextRef('BTL_SoulVoice05'),
             'word_6': TextRef('BTL_SoulVoice06'),
             'word_7': TextRef('BTL_SoulVoice07'),
             'word_8': TextRef('BTL_SoulVoice08'),
             'word_9': TextRef('BTL_SoulVoice09'),
             'word_10': TextRef('BTL_SoulVoice10'),
             'word_21': TextRef('BTL_SoulVoice21'),
             'word_22': TextRef('BTL_SoulVoice22'),
             'word_23': TextRef('BTL_SoulVoice23'),
             'word_24': TextRef('BTL_SoulVoice24'),
             'word_25': TextRef('BTL_SoulVoice25'),
             'word_26': TextRef('BTL_SoulVoice26'),
             'word_27': TextRef('BTL_SoulVoice27'),
             'word_28': TextRef('BTL_SoulVoice28'),
             'word_29': TextRef('BTL_SoulVoice29'),
             'word_30': TextRef('BTL_SoulVoice30'),
             'word_41': TextRef('BTL_SoulVoice41'),
             'word_42': TextRef('BTL_SoulVoice42'),
             'word_43': TextRef('BTL_SoulVoice43'),
             'word_44': TextRef('BTL_SoulVoice44'),
             'word_45': TextRef('BTL_SoulVoice45'),
             'word_46': TextRef('BTL_SoulVoice46'),
             'word_47': TextRef('BTL_SoulVoice47'),
             'word_48': TextRef('BTL_SoulVoice48'),
             'word_49': TextRef('BTL_SoulVoice49'),
             'word_50': TextRef('BTL_SoulVoice50'),
             'word_51': TextRef('BTL_SoulVoice51'),
             'word_52': TextRef('BTL_SoulVoice52'),
             'word_53': TextRef('BTL_SoulVoice53'),
             'word_54': TextRef('BTL_SoulVoice54'),
             'word_55': TextRef('BTL_SoulVoice55'),
             'word_56': TextRef('BTL_SoulVoice56'),
             'word_57': TextRef('BTL_SoulVoice57'),
             'word_58': TextRef('BTL_SoulVoice58'),
             'word_70': TextRef('BTL_SoulVoice70'),
             'word_71': TextRef('BTL_SoulVoice71'),
             'word_72': TextRef('BTL_SoulVoice72'),
             'word_73': TextRef('BTL_SoulVoice73')}),
        'CHR_ClassInfo': TableInfo(
            {'Name': TextRef('CHR_ClassList_ms'),
             'Caption': TextRef('CHR_ClassListCaption_ms'),
             'promotion_A': FieldRef('CHR_ClassInfo'),
             'promotion_B': FieldRef('CHR_ClassInfo'),
             'promotion_C': FieldRef('CHR_ClassInfo')},
            row_name='Name'),
        'CHR_DlList': TableInfo(
            {'Name': TextRef('CHR_DlList_ms'),
             'EngineID': FieldRef('RSC_DlEngineList'),
             'DollGearID': FieldRef('BTL_DollGearList')},
            row_name='Name'),
        'CHR_EnList': TableInfo(
            {'ParamID': FieldRef('CHR_EnParam'),
             'TypeAi': FieldRef('ai'),
             'Name': TextRef('CHR_EnList_ms'),
             'ParamRev': FieldRef('CHR_EnParamRev'),
             'FieldPatternID': FieldRef('CHR_EnFieldPattern'),
             'Partner': FieldRef('CHR_EnList'),
             'PopParamID': FieldRef('CHR_EnPopParam'),
             'DropTableID': FieldRef('DRP_BoxTable'),
             'StartupBuff': FieldRef('BTL_BuffList'),
             'BGMID': FieldRef('RSC_BattleBgm'),
             'ZoneID': FieldRef('MNU_ZoneNameConvert')},
            row_name='Name'),
        'CHR_EnParam': TableInfo(
            {'ResourceID': FieldRef('RSC_EnList')},
            re_xrefs={r'ArtsNum\d+': FieldRef('BTL_EnArtsList')}),
        'CHR_EnPopParam': TableInfo(
            {'WeatherCaption': TextRef('BTL_EnBook_Pop_ms')}),
        'DEF_DlList': TableInfo(
            {'Name': TextRef('CHR_DlList_ms'),
             'Caption': TextRef('CHR_DlList_ms'),
             'Frame': FieldRef('CHR_DlList'),
             'Armor[0]': FieldRef('AMR_DlList'),
             'Armor[1]': FieldRef('AMR_DlList'),
             'Armor[2]': FieldRef('AMR_DlList'),
             'Armor[3]': FieldRef('AMR_DlList'),
             'Armor[4]': FieldRef('AMR_DlList'),
             'Wpn[0]': FieldRef('WPN_DlList'),
             'Wpn[1]': FieldRef('WPN_DlList'),
             'Wpn[2]': FieldRef('WPN_DlList'),
             'Wpn[3]': FieldRef('WPN_DlList'),
             'Wpn[4]': FieldRef('WPN_DlList'),
             'Wpn[5]': FieldRef('WPN_DlList'),
             'Wpn[6]': FieldRef('WPN_DlList'),
             'Wpn[7]': FieldRef('WPN_DlList'),
             'Wpn[8]': FieldRef('WPN_DlList'),
             'Wpn[9]': FieldRef('WPN_DlList')},
            row_name='Name'),
        'DEF_NpcList': TableInfo(
            {'DefAmr1': FieldRef('AMR_PcList'),
             'DefAmr2': FieldRef('AMR_PcList'),
             'DefAmr3': FieldRef('AMR_PcList'),
             'DefAmr4': FieldRef('AMR_PcList'),
             'DefAmr5': FieldRef('AMR_PcList')}),
        'DEF_PcList': TableInfo(
            {'Name': TextRef('DEF_PcList_ms'),
             'ClassType': FieldRef('CHR_ClassInfo'),
             'DefWpnFar': FieldRef('WPN_PcList'),
             'DefWpnNear': FieldRef('WPN_PcList')},
            re_xrefs={r'DefAmr\d+': FieldRef('AMR_PcList'),
                      r'ArtsNo\d+': FieldRef('BTL_ArtsList'),
                      r'SoulTrigger\d+': FieldRef('BTL_SoulTrigger'),
                      r'SoulData\d+': FieldRef('BTL_SoulData')},
            row_name='Name'),
        'DRP_AffixTable': TableInfo(
            re_xrefs={r'AffixID_\d+': FieldRef(lookup=lookup_drop_affix)}),
        'DRP_BoxTable': TableInfo(
            {'PartsName': TextRef('ITM_MaterialList_ms'),
             'LotRank': FieldRef('DRP_LotRankTable'),
             'GoldBox': FieldRef('DRP_GoldBoxTable'),
             'SilverBox': FieldRef('DRP_SilverBoxTable'),
             'BronzeBox': FieldRef('DRP_BronzeBoxTable')},
            row_name='PartsName'),
        'DRP_BronzeBoxTable': TableInfo(
            re_xrefs={r'Item_\d+': FieldRef('ITM_MaterialList')}),
        'DRP_DlArmorTable_Gold': TableInfo(
            re_xrefs={r'armor\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_DlArmorTable_Silver': TableInfo(
            re_xrefs={r'armor\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_DlWpnTable_Gold': TableInfo(
            re_xrefs={r'wpn\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_DlWpnTable_Silver': TableInfo(
            re_xrefs={r'wpn\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_GoldBoxTable': TableInfo(
            re_xrefs={r'Item_\d+': FieldRef('DRP_ItemTable')}),
        'DRP_ItemTable': TableInfo(
            {'AffixLot': FieldRef('DRP_AffixTable'),
             'AffixLotGood': FieldRef('DRP_AffixTable'),
             'AffixNumLot': FieldRef('DRP_AffixSlotTable'),
             'SlotNumLot': FieldRef('DRP_AffixSlotTable'),
             'AffixNumLotG': FieldRef('DRP_AffixSlotTable'),
             'SlotNumLotG': FieldRef('DRP_AffixSlotTable')},
            row_name='ItemID'),
        'DRP_PcArmorTable_Gold': TableInfo(
            re_xrefs={r'armor\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_PcArmorTable_Silver': TableInfo(
            re_xrefs={r'armor\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_PcWpnTable_Gold': TableInfo(
            re_xrefs={r'wpn\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_PcWpnTable_Silver': TableInfo(
            re_xrefs={r'wpn\[\d+\]': FieldRef('DRP_ItemTable')}),
        'DRP_SilverBoxTable': TableInfo(
            re_xrefs={r'Item_\d+': FieldRef('DRP_ItemTable')}),
        'FLD_ConditionList_FNStat': TableInfo(
            {'veinID': FieldRef('FnetVeinList')}),
        'FLD_ConditionList_FriendPoint': TableInfo(
            {'FriendID': FieldRef('npc_union')}),
        'FLD_ConditionList_Item': TableInfo(
            {'itemID': FieldRef(field='itemType', lookup=lookup_item)}),
        'FLD_ConditionList_PTin': TableInfo(
            {'PTinID1': FieldRef('npc_union'),
             'PTinID2': FieldRef('npc_union'),
             'PTinID3': FieldRef('npc_union')}),
        'FLD_ConditionList_PTout': TableInfo(
            {'PToutID1': FieldRef('npc_union'),
             'PToutID2': FieldRef('npc_union'),
             'PToutID3': FieldRef('npc_union')}),
        'FLD_ConditionList_Quest': TableInfo(
            {'questNo1': FieldRef('FLD_questlist'),
             'questNo2': FieldRef('FLD_questlist'),
             'questNo3': FieldRef('FLD_questlist'),
             'questNo4': FieldRef('FLD_questlist')}),
        'FLD_ConditionList_Segment': TableInfo(
            {'zoneID1': FieldRef('MNU_ZoneNameConvert'),
             'zoneID2': FieldRef('MNU_ZoneNameConvert')}),
        'FLD_EvtHexInfo': TableInfo(
            {'DigreeInfo': TextRef('FLD_EvtHexInfo_ms')}),
        'FLD_FieldNameList': TableInfo(
            {'name': TextRef('fieldnamelist_ms'),
             'nameCondition': FieldRef('FLD_NameCondition')},
            row_name='name'),
        'FLD_GameCondition': TableInfo(
            re_xrefs={r'cond\d+': FieldRef(lookup=lookup_GameCondition)}),
        'FLD_Location': TableInfo(
            {'SkipTravel_id': FieldRef('FLD_SkipTravel'),
             'Loc_name': TextRef('fieldnamelist_ms'),
             'F_spot': FieldRef('FnetVeinList')},
            row_name='Loc_name'),
        'FLD_MobGrpList0003': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList0003')}),
        'FLD_MobGrpList0080': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList0080')}),
        'FLD_MobGrpList1001': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1001')}),
        'FLD_MobGrpList1101': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1101')}),
        'FLD_MobGrpList1201': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1201')}),
        'FLD_MobGrpList1301': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1301')}),
        'FLD_MobGrpList1401': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1401')}),
        'FLD_MobGrpList1501': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1501')}),
        'FLD_MobGrpList1601': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1601')}),
        'FLD_MobGrpList1701': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList1701')}),
        'FLD_MobGrpList2001': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList2001')}),
        'FLD_MobGrpList2201': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList2201')}),
        'FLD_MobGrpList5000': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList5000')}),
        'FLD_MobGrpList6000': TableInfo(
            re_xrefs={r'mob_\d+': FieldRef('FLD_MobIndivList6000')}),
        'FLD_MobList0003': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList0003')}),
        'FLD_MobList0080': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList0080')}),
        'FLD_MobList1001': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1001')}),
        'FLD_MobList1101': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1101')}),
        'FLD_MobList1201': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1201')}),
        'FLD_MobList1301': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1301')}),
        'FLD_MobList1401': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1401')}),
        'FLD_MobList1501': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1501')}),
        'FLD_MobList1601': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1601')}),
        'FLD_MobList1701': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList1701')}),
        'FLD_MobList2001': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList2001')}),
        'FLD_MobList2201': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList2201')}),
        'FLD_MobList5000': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList5000')}),
        'FLD_MobList6000': TableInfo(
            {'res_group': FieldRef('FLD_MobGrpList6000')}),
        'FLD_NameCondition': TableInfo(
            {'NameID0': TextRef('fieldnamelist_ms'),
             'NameID1': TextRef('fieldnamelist_ms')}),
        'FLD_PrcPopList': TableInfo(
            {'itm1ID': FieldRef(field='itm1Type', lookup=lookup_item)}),  # Note different spelling from the Litem* tables!
        'FLD_ProgressPopList': TableInfo(
            {'targetCondId': FieldRef('FLD_GameCondition')},
            {'name_id': TextRef('FLD_ObjectName')}),
        'FLD_QuestCollect': TableInfo(
            {'item_id': FieldRef(field='ref_item_bdat', lookup=lookup_item)}),
        'FLD_QuestSuppress': TableInfo(
            {'WeaponID': FieldRef('WPN_PcList')}),
        'FLD_QuestTask': TableInfo(
            {'purpose1': FieldRef(lookup=lookup_QuestTask),
             'purpose_log1': TextRef('quest_ms'),
             'purpose2': FieldRef(lookup=lookup_QuestTask),
             'purpose_log2': TextRef('quest_ms'),
             'purpose3': FieldRef(lookup=lookup_QuestTask),
             'purpose_log3': TextRef('quest_ms'),
             'target1': FieldRef('FLD_TargetList'),
             'target2': FieldRef('FLD_TargetList'),
             'target3': FieldRef('FLD_TargetList')
             }),
        'FLD_SkipTravel': TableInfo(
            {'zone_id': FieldRef(lookup=lookup_SkipTravel_zone),
             'loc_name': TextRef(None, lookup=lookup_SkipTravel_loc),
             'formationId': FieldRef('FLD_FormationList')}),
        'FLD_TboxAll': TableInfo(
            {'item_id': FieldRef(field='item_cat', lookup=lookup_item),
             'next_id': FieldRef('FLD_TboxAll')}),
        'FLD_TboxPopList': TableInfo(
            {'name_id': TextRef('FLD_ObjectName'),
             'reward': FieldRef('FLD_TboxAll'),
             'kizuna_id': FieldRef('FLD_KizunaActionList')},
            row_name='name_id'),
        'FLD_TownInfo1001': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1101': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1201': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1301': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1401': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1501': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1601': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo1701': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo2001': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo2201': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_TownInfo6000': TableInfo(
            {'name': TextRef('FLD_TownInfo_ms'),
             'msg1': TextRef('FLD_TownInfo_ms'),
             'msg2': TextRef('FLD_TownInfo_ms'),
             'msg3': TextRef('FLD_TownInfo_ms'),
             'msg4': TextRef('FLD_TownInfo_ms'),
             'msg5': TextRef('FLD_TownInfo_ms')}),
        'FLD_WarpPopList': TableInfo(
            {'formationId': FieldRef('FLD_FormationList')}),
        'FLD_WeatherAsset': TableInfo(
            {'wtr_name': TextRef('FLD_WeatherNameList_ms')},
            row_name='wtr_name'),
        'FLD_questlist': TableInfo(
            {'quest_title': TextRef('quest_ms'),
             'category': TextRef('menu_program_ms',
                                 lookup=lookup_quest_category),
             'name': FieldRef('npc_union'),
             'area': FieldRef('MNU_ZoneNameConvert'),
             'summary': TextRef('quest_ms'),
             'HexCondition': FieldRef('FLD_EvtHexInfo'),
             'result_text_a': TextRef('quest_ms'),
             'result_text_b': TextRef('quest_ms'),
             'itemset_id_1': FieldRef('QUEST_itemset'),
             'itemset_id_2': FieldRef('QUEST_itemset'),
             'prt_quest_id': FieldRef('FLD_questlist'),
             'task_id': FieldRef('FLD_QuestTask'),
             'next_quest_a': FieldRef('FLD_questlist'),
             'next_quest_b': FieldRef('FLD_questlist')},
            row_name='quest_title'),
        'FnetBeaconType': TableInfo(
            {'Name': TextRef('ITM_BeaconList_ms')},
            row_name='Name'),
        'FnetVeinList': TableInfo(
            {'name': FieldRef('FLD_Location'),
             'caption': TextRef('FNT_VeinList_ms'),
             'itm1ID': FieldRef('ITM_RareRscList'),
             'itm2ID': FieldRef('ITM_RareRscList'),
             'itm3ID': FieldRef('ITM_RareRscList'),
             'itm4ID': FieldRef('ITM_RareRscList'),
             'itm5ID': FieldRef('ITM_RareRscList'),
             'connection[0]': FieldRef('FnetVeinList'),
             'connection[1]': FieldRef('FnetVeinList'),
             'connection[2]': FieldRef('FnetVeinList'),
             'connection[3]': FieldRef('FnetVeinList'),
             'sight[0]': FieldRef('FLD_Location'),
             'sight[1]': FieldRef('FLD_Location'),
             'sight[2]': FieldRef('FLD_Location'),
             'sight[3]': FieldRef('FLD_Location'),
             'sight[4]': FieldRef('FLD_Location')},
            row_name='name'),  # references FLD_Location.Loc_name
        'ITM_BattleItem': TableInfo(
            {'Name': TextRef('ITM_BattleItem_ms'),
             'Caption': TextRef('ITM_BattleItem_ms')},
            row_name='Name'),
        'ITM_BeaconList': TableInfo(
            {'Name': TextRef('ITM_BeaconList_ms'),
             'Caption': TextRef('ITM_BeaconList_ms'),
             'type': FieldRef('FnetBeaconType'),
             'zoneBuf1': FieldRef('BTL_BuffList'),
             'zoneBuf2': FieldRef('BTL_BuffList'),
             'zoneBuf3': FieldRef('BTL_BuffList'),
             'zoneBuf4': FieldRef('BTL_BuffList'),
             'zoneBuf5': FieldRef('BTL_BuffList')},
            row_name='Name'),
        'ITM_Blueprint': TableInfo(
            {'Name': TextRef('ITM_Blueprint_ms'),
             'Caption': TextRef('ITM_Blueprint_ms'),
             'itemID': FieldRef(field='category', lookup=lookup_item),
             'material_0': FieldRef('ITM_MaterialList'),
             'material_1': FieldRef('ITM_MaterialList'),
             'material_2': FieldRef('ITM_MaterialList'),
             'material_3': FieldRef('ITM_MaterialList'),
             'material_4': FieldRef('ITM_MaterialList'),
             'material_5': FieldRef('ITM_MaterialList'),
             'rareReID': FieldRef('ITM_RareRscList')},
            row_name='Name'),
        'ITM_CollectList': TableInfo(
            {'Name': TextRef('ITM_CollectList_ms'),
             'Caption': TextRef('ITM_CollectList_ms'),
             'category': FieldRef('MNU_CollectItemCategory'),
             'zoneID': FieldRef('MNU_ZoneNameConvert')},
            row_name='Name'),
        'ITM_FashionEquip': TableInfo(
            {'name': TextRef('ITM_FashionEquip_ms')},
            row_name='name'),
        'ITM_FigList': TableInfo(
            {'Name': TextRef('ITM_FigList_ms'),
             'Caption': TextRef('ITM_FigList_ms')},
            row_name='Name'),
        'ITM_InfoList': TableInfo(
            {'Name': TextRef('ITM_InfoList_ms'),
             'Caption': TextRef('ITM_InfoList_ms')},
            row_name='Name'),
        'ITM_MaterialList': TableInfo(
            {'Name': TextRef('ITM_MaterialList_ms'),
             'Caption': TextRef('ITM_MaterialList_ms'),
             'Lot': FieldRef('DRP_LotMaterialTable'),
             'LotParts': FieldRef('DRP_LotMaterialTable')},
            row_name='Name'),
        'ITM_PieceList': TableInfo(
            {'Name': TextRef('ITM_PieceList_ms'),
             'Caption': TextRef('ITM_PieceList_ms')},
            row_name='Name'),
        'ITM_PreciousList': TableInfo(
            {'Name': TextRef('ITM_PreciousList_ms'),
             'Caption': TextRef('ITM_PreciousList_ms')},
            row_name='Name'),
        'ITM_RareRscList': TableInfo(
            {'Name': TextRef('ITM_RareRscList_ms'),
             'Caption': TextRef('ITM_RareRscList_ms')},
            row_name='Name'),
        'MNU_Announce': TableInfo(
            {'txt[0]': TextRef('MNU_Announce_ms'),
             'txt[1]': TextRef('MNU_Announce_ms'),
             'txt[2]': TextRef('MNU_Announce_ms'),
             'txt[3]': TextRef('MNU_Announce_ms'),
             'txt[4]': TextRef('MNU_Announce_ms'),
             'txt[5]': TextRef('MNU_Announce_ms'),
             'NpcID': FieldRef('DEF_PcList')}),
        'MNU_ChapterList': TableInfo(
            {'chapter': TextRef('MNU_ChapterList_ms'),
             'title': TextRef('MNU_ChapterList_ms'),
             'title_ruby': TextRef('MNU_ChapterList_ms')},
            row_name='chapter'),
        'MNU_CollectItemCategory': TableInfo(
            {'CategoryName': TextRef('menu_program_ms')},
            row_name='CategoryName'),
        'MNU_CommonTelop': TableInfo(
            {'Text': TextRef('MNU_CommonTelop_ms')}),
        'MNU_EnemyTalk': TableInfo(
            {'Text': TextRef('MNU_EnemyTalk_ms')}),
        'MNU_Filtering': TableInfo(
            {'HeadText': TextRef('menu_program_ms'),
             'ListText[0]': TextRef('menu_program_ms'),
             'ListText[1]': TextRef('menu_program_ms'),
             'ListText[2]': TextRef('menu_program_ms'),
             'ListText[3]': TextRef('menu_program_ms'),
             'ListText[4]': TextRef('menu_program_ms'),
             'ListText[5]': TextRef('menu_program_ms'),
             'ListText[6]': TextRef('menu_program_ms'),
             'ListText[7]': TextRef('menu_program_ms'),
             'ListText[8]': TextRef('menu_program_ms')}),
        'MNU_GlossaryList': TableInfo(
            {'title': TextRef('MNU_GlossaryList_ms'),
             'condition': FieldRef('FLD_GameCondition'),
             'field_3E139884': FieldRef('MNU_GlossaryPage'),
             'field_A5F5679A': FieldRef('MNU_GlossaryPage')},
            row_name='title'),
        'MNU_GlossaryPage': TableInfo(
            {'content': TextRef('MNU_GlossaryList_ms')}),
        'MNU_HomeTerminal': TableInfo(
            {'Text': TextRef('menu_program_ms')}),
        'MNU_MemberChange': TableInfo(
            {'pc_id': FieldRef('DEF_PcList'),
             'in_cond': FieldRef('FLD_GameCondition'),
             'test_cond': FieldRef('FLD_GameCondition'),
             'icon_cond': FieldRef('FLD_GameCondition')},
            re_xrefs={r'one_cond\[\d+\]': FieldRef('FLD_GameCondition')}),
        'MNU_NetTerminal': TableInfo(
            {'Text': TextRef('menu_program_ms')}),
        'MNU_SocialInfo': TableInfo(
            {'Text': TextRef('menu_program_ms'),
             'TextTitle': TextRef('MNU_SocialInfo_ms'),
             'TextCaption': TextRef('MNU_SocialInfo_ms')}),
        'MNU_SoulVoiceStyle': TableInfo(
            {'Text': TextRef('MNU_SoulVoiceStyle_ms')},
            row_name='Text'),
        'MNU_TipsList': TableInfo(
            {'title': TextRef('MNU_TipsList_ms'),
             'subtitle': TextRef('MNU_TipsList_ms')},
            row_name='title'),
        'MNU_TownMesWindow': TableInfo(
            {'Text': TextRef('MNU_TownMesWindow_ms')}),
        'MNU_ZoneNameConvert': TableInfo(
            {'name': TextRef('fieldnamelist_ms'),
             'MenuZoneName': TextRef('menu_zonenamelist_ms')},
            row_name='name'),
        'MNU_option_battle': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_camera': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_category': TableInfo(
            {'sheet': TableRef(),
             'name': TextRef('menu_program_ms')}),
        'MNU_option_event': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_field': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_game': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_graphic': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_notify': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_online': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_sign': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_social': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_sound': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_status': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_telop': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_option_voice': TableInfo(
            {'name': TextRef('MNU_Option_ms'),
             'help': TextRef('MNU_Option_ms'),
             'field_75EB95AD': TextRef('MNU_Option_ms'),
             'field_E2DF5D40': TextRef('MNU_Option_ms'),
             'field_2C42EC4E': TextRef('MNU_Option_ms'),
             'field_AF4E3326': TextRef('MNU_Option_ms'),
             'field_CA6B5496': TextRef('MNU_Option_ms')}),
        'MNU_qiconsetlist': TableInfo(
            {'questNo': FieldRef('FLD_questlist')}),
        'QUEST_itemset': TableInfo(
            {'item_id1': FieldRef(field='ref_item_bdat_1', lookup=lookup_item),
             'item_id2': FieldRef(field='ref_item_bdat_2', lookup=lookup_item),
             'item_id3': FieldRef(field='ref_item_bdat_3', lookup=lookup_item),
             'item_id4': FieldRef(field='ref_item_bdat_4', lookup=lookup_item)}),
        'RSC_BattleBgm': TableInfo(
            {'BgmID': FieldRef('RSC_BgmList'),
             'BgmID2': FieldRef('RSC_BgmList')}),
        'RSC_BgmCondition': TableInfo(
            {'BgmIDA': FieldRef('RSC_BgmList'),
             'BgmIDB': FieldRef('RSC_BgmList')}),
        'RSC_EnGenusList': TableInfo(
            {'Name': TextRef('RSC_EnGenusList_ms'),
             'Caption': TextRef('RSC_EnGenusList_ms')},
            row_name='Name'),
        'RSC_EnList': TableInfo(
            {'TypeFamily': TextRef('RSC_EnFamilyList_ms',
                                   lookup=lookup_en_family)}),
        'SCL_AchiveList': TableInfo(
            {'Title': TextRef('MNU_Achievement_ms'),
             'Description': TextRef('MNU_Achievement_ms')},
            row_name='Title'),
        'SCL_BRPT_TagList': TableInfo(
            {'Title': TextRef('MNU_BladeReport_ms'),
             'Suggest': TextRef('MNU_BladeReport_ms')}),
        'SCL_NamedLinkList': TableInfo(
            {'EnNumber': FieldRef('CHR_EnList')}),
        'SCL_QuestTableList': TableInfo(
            {'QuestCondition1': FieldRef('FLD_GameCondition'),
             'QuestID1': FieldRef('SCL_SquadQuestList'),
             'QuestCondition2': FieldRef('FLD_GameCondition'),
             'QuestID2': FieldRef('SCL_SquadQuestList'),
             'QuestCondition3': FieldRef('FLD_GameCondition'),
             'QuestID3': FieldRef('SCL_SquadQuestList'),
             'QuestCondition4': FieldRef('FLD_GameCondition'),
             'QuestID4': FieldRef('SCL_SquadQuestList'),
             'QuestCondition5': FieldRef('FLD_GameCondition'),
             'QuestID5': FieldRef('SCL_SquadQuestList'),
             'QuestCondition6': FieldRef('FLD_GameCondition'),
             'QuestID6': FieldRef('SCL_SquadQuestList'),
             'QuestCondition7': FieldRef('FLD_GameCondition'),
             'QuestID7': FieldRef('SCL_SquadQuestList'),
             'QuestCondition8': FieldRef('FLD_GameCondition'),
             'QuestID8': FieldRef('SCL_SquadQuestList'),
             'QuestCondition9': FieldRef('FLD_GameCondition'),
             'QuestID9': FieldRef('SCL_SquadQuestList'),
             'QuestCondition10': FieldRef('FLD_GameCondition'),
             'QuestID10': FieldRef('SCL_SquadQuestList'),
             'OrderCondition': FieldRef('FLD_GameCondition')}),
        'SCL_RankingList': TableInfo(
            {'Name': TextRef('MNU_Ranking_ms')},
            row_name='Name'),
        'SCL_SNPCQuest': TableInfo(
            {'UnionID': FieldRef('npc_union'),
             'QuestID': FieldRef('FLD_questlist')}),
        'SCL_SquadItemPerList': TableInfo(
            {'QuestID': FieldRef('SCL_SquadQuestList'),
             'item_id1': FieldRef(field='ref_item_bdat1', lookup=lookup_item),
             'item_id2': FieldRef(field='ref_item_bdat2', lookup=lookup_item),
             'item_id3': FieldRef(field='ref_item_bdat3', lookup=lookup_item),
             'item_id4': FieldRef(field='ref_item_bdat4', lookup=lookup_item),
             'item_id5': FieldRef(field='ref_item_bdat5', lookup=lookup_item),
             'item_id6': FieldRef(field='ref_item_bdat6', lookup=lookup_item),
             'item_id7': FieldRef(field='ref_item_bdat7', lookup=lookup_item),
             'item_id8': FieldRef(field='ref_item_bdat8', lookup=lookup_item),
             'item_id9': FieldRef(field='ref_item_bdat9', lookup=lookup_item),
             'item_id10': FieldRef(field='ref_item_bdat10', lookup=lookup_item),
             'item_id11': FieldRef(field='ref_item_bdat11', lookup=lookup_item),
             'item_id12': FieldRef(field='ref_item_bdat12', lookup=lookup_item),
             'item_id13': FieldRef(field='ref_item_bdat13', lookup=lookup_item),
             'item_id14': FieldRef(field='ref_item_bdat14', lookup=lookup_item),
             'item_id15': FieldRef(field='ref_item_bdat15', lookup=lookup_item),
             'item_id16': FieldRef(field='ref_item_bdat16', lookup=lookup_item)}),
        'SCL_SquadMissionList': TableInfo(
            {'SquadTarget1': FieldRef(lookup=lookup_SquadTarget),
             'SquadTarget2': FieldRef(lookup=lookup_SquadTarget),
             'SquadTarget3': FieldRef(lookup=lookup_SquadTarget),
             'SquadTarget4': FieldRef(lookup=lookup_SquadTarget),
             'SquadTarget5': FieldRef(lookup=lookup_SquadTarget),
             'QuestTable': FieldRef('SCL_QuestTableList'),
             'OrderCondition': FieldRef('FLD_GameCondition')}),
        'SCL_SquadProgressList': TableInfo(
            re_xrefs={r'TaskID\d+': FieldRef('SCL_SquadTaskList'),
                      r'TaskTxt\d+': FieldRef('MNU_CommonTelop')}),
        'SCL_SquadQuestList': TableInfo(
            {'title': TextRef('MultiQuest_Title_ms'),
             'summary': TextRef('MultiQuest_Summary_ms'),
             'task': FieldRef('SCL_SquadProgressList'),
             'reward': FieldRef('SCL_SquadRewardList'),
             'PurposeTxt': TextRef('MultiQuest_Purpose_ms'),
             'weather': FieldRef('FLD_WeatherAsset'),
             'formationID': FieldRef('FLD_FormationList'),
             'unionID': FieldRef('npc_union')},
            row_name='title'),
        'SCL_SquadTaskList': TableInfo(
            {'enemyID1': FieldRef('CHR_EnList'),
             'enemyID2': FieldRef('CHR_EnList'),
             'enemyID3': FieldRef('CHR_EnList'),
             'enemyID4': FieldRef('CHR_EnList'),
             'PartsEneID1': FieldRef('CHR_EnList'),
             'PartsEneID2': FieldRef('CHR_EnList'),
             'partseneid3': FieldRef('CHR_EnList'),
             'partseneid4': FieldRef('CHR_EnList'),
             'Navi_Title': TextRef('MultiQuest_Navi_ms')}),
        'SCL_SquadTargetEnemy': TableInfo(
            {'GenusId': FieldRef('RSC_EnGenusList'),
             'TargetId': FieldRef('CHR_EnList')}),
        'SCL_SquadTargetItem': TableInfo(
            {'GroupId': FieldRef('MNU_CollectItemCategory'),
             'TargetId': FieldRef('ITM_CollectList')}),
        'SCL_SupportBuff': TableInfo(
            {'Union': FieldRef('SCL_Union'),
             'UnionBuff': FieldRef('BTL_BuffList')}),
        'SCL_Union': TableInfo(
            {'UnionName': TextRef('unionnamelist_ms'),
             'UnionCaption': TextRef('unionnamelist_ms')},
            row_name='UnionName'),
        'SCL_WldEnReword': TableInfo(
            {'TargetEnemy': FieldRef('CHR_EnList')}),
        'SEG_NormalList': TableInfo({
            'info_title': TextRef('SEG_Segment_ms'),
            'info_summary': TextRef('SEG_Segment_ms')
            }),
        'SEG_ProbeList': TableInfo(
            {'vein_id': FieldRef('FnetVeinList'),
             'seg_term_id1': FieldRef(lookup=lookup_seg_term_id),
             'seg_term_id2': FieldRef(lookup=lookup_seg_term_id),
             'seg_term_id3': FieldRef(lookup=lookup_seg_term_id),
             'seg_term_id4': FieldRef(lookup=lookup_seg_term_id),
             'seg_term_id5': FieldRef(lookup=lookup_seg_term_id),
             'seg_term_id6': FieldRef(lookup=lookup_seg_term_id)}),
        'SHP_AmrDL': TableInfo(
            {'shpAmrDlList01': FieldRef('AMR_DlList'),
             'shpAmrDlList02': FieldRef('AMR_DlList'),
             'shpAmrDlList03': FieldRef('AMR_DlList'),
             'shpAmrDlList04': FieldRef('AMR_DlList'),
             'shpAmrDlList05': FieldRef('AMR_DlList')}),
        'SHP_AmrPC': TableInfo(
            {'shpAmrPcList01': FieldRef('AMR_PcList'),
             'shpAmrPcList02': FieldRef('AMR_PcList'),
             'shpAmrPcList03': FieldRef('AMR_PcList'),
             'shpAmrPcList04': FieldRef('AMR_PcList'),
             'shpAmrPcList05': FieldRef('AMR_PcList')}),
        'SHP_AssetDL': TableInfo(
            {'name': TextRef('CHR_DlList_ms'),
             'caption': TextRef('CHR_DlList_ms'),
             'DollSetupID': FieldRef('DEF_DlList')}),
        'SHP_ItemSkill_Cat_doll': TableInfo(
            {'name': TextRef('SHP_ItemSkill_doll_ms')},
            row_name='name'),
        'SHP_ItemSkill_Cat_inner': TableInfo(
            {'name': TextRef('SHP_ItemSkill_inner_ms')},
            row_name='name'),
        'SHP_ItemSkill_doll': TableInfo(
            {'name': TextRef('SHP_ItemSkill_doll_ms'),
             'Caption': TextRef('SHP_ItemSkill_doll_ms'),
             'category': FieldRef('SHP_ItemSkill_Cat_doll'),
             'skillTopID': FieldRef('BTL_ItemSkill_doll')}),
        'SHP_ItemSkill_inner': TableInfo(
            {'name': TextRef('SHP_ItemSkill_inner_ms'),
             'Caption': TextRef('SHP_ItemSkill_inner_ms'),
             'category': FieldRef('SHP_ItemSkill_Cat_inner'),
             'skillTopID': FieldRef('BTL_ItemSkill_inner')}),
        'SHP_WpnDL': TableInfo(
            {'shpWpnDlList01': FieldRef('WPN_DlList'),
             'shpWpnDlList02': FieldRef('WPN_DlList'),
             'shpWpnDlList03': FieldRef('WPN_DlList'),
             'shpWpnDlList04': FieldRef('WPN_DlList'),
             'shpWpnDlList05': FieldRef('WPN_DlList')}),
        'SHP_WpnPC': TableInfo(
            re_xrefs={r'shpWpnPcList\d+': FieldRef('WPN_PcList')}),
        'WPN_DlList': TableInfo(
            {'Name': TextRef('WPN_DlList_ms'),
             'RBodyRscID': FieldRef('RSC_DlWpnList'),
             'LBodyRscID': FieldRef('RSC_DlWpnList'),
             'RscBullet': FieldRef('RSC_BulletList'),
             'TypeWpn': TextRef('wpndl_catlist_ms'),
             'Affix[0]': FieldRef('BTL_ItemSkill_doll'),
             'Affix[1]': FieldRef('BTL_ItemSkill_doll'),
             'Affix[2]': FieldRef('BTL_ItemSkill_doll'),
             'ArtsID': FieldRef('BTL_DlArtsList')},
            row_name='Name'),
        'WPN_EnList': TableInfo(
            {'Name': TextRef('WPN_EnList_ms')}),
        'WPN_PcList': TableInfo(
            {'Name': TextRef('WPN_PcList_ms'),
             'Caption': TextRef('WPN_PcList_ms'),
             'TypeWpn': TextRef('wpnpc_catlist_ms'),
             'Affix[0]': FieldRef('BTL_ItemSkill_inner'),
             'Affix[1]': FieldRef('BTL_ItemSkill_inner'),
             'Affix[2]': FieldRef('BTL_ItemSkill_inner')},
            row_name='Name'),
        'collepediareward': TableInfo(
            {'zoneID': FieldRef('MNU_ZoneNameConvert'),
             'category': FieldRef('MNU_CollectItemCategory'),
             'Item_ID': FieldRef(field='Lgroup', lookup=lookup_item)}),
        'npc_relatelist': TableInfo(
            {'unionID1': FieldRef('npc_union'),
             'unionID2': FieldRef('npc_union'),
             # These indicate a range of messages, so it makes sense to link
             # to the message table rather than inserting the text directly.
             'msg_start': FieldRef('npc_relatelist_ms'),
             'msg_end': FieldRef('npc_relatelist_ms')}),
        'npc_union': TableInfo(
            {'name': TextRef('npc_union_ms'),
             'job1': TextRef('npc_peopleinfolist_ms'),
             'job2': TextRef('npc_peopleinfolist_ms'),
             'job3': TextRef('npc_peopleinfolist_ms'),
             'job4': TextRef('npc_peopleinfolist_ms'),
             'outline1': TextRef('npc_peopleinfolist_ms'),
             'outline2': TextRef('npc_peopleinfolist_ms'),
             'outline3': TextRef('npc_peopleinfolist_ms'),
             'outline4': TextRef('npc_peopleinfolist_ms'),
             'outline5': TextRef('npc_peopleinfolist_ms'),
             'outline6': TextRef('npc_peopleinfolist_ms'),
             'outline7': TextRef('npc_peopleinfolist_ms'),
             'UnionSet': FieldRef('SCL_Union')},
            row_name='name'),
        'A8012BAC': TableInfo(
            {'item_id': FieldRef(field='item_type', lookup=lookup_item)}),
        'FA12D19B': TableInfo(
            {'item_id': FieldRef(field='item_type', lookup=lookup_item)}),
    }


########################################################################
# Program entry point

def main(argv):
    """Program entry point."""
    parser = argparse.ArgumentParser(
        description='Extract tables from Xenoblade BDAT files.')
    parser.add_argument('-v', '--verbose', action='count',
                        help=('Output status messages during parsing.\n'
                              'Use multiple times for more verbosity.'))
    parser.add_argument('-l', '--language', metavar='LANG', default='en',
                        help=('Language subdirectory for text files, typically one of: cn fr gb ge it jp kr sp tw us.\n'
                              'The default of "en" selects English text, either "gb" or "us" depending on which one is present.'))
    parser.add_argument('-o', '--outdir', metavar='OUTPUT-DIR', required=True,
                        help='Path of output directory for table HTML files.')
    parser.add_argument('--hash-dir', metavar='HASH-DIR', default=DEFAULT_HASH_DIR,
                        help=('Hash catalog directory (xb3_hashes.all.csv for XB3, xbx_hashes.all.csv for XBX).\n'
                              'Default: the xeno-bdat-hash submodule in this repository.'))
    parser.add_argument('bdatdir', metavar='BDAT-DIR', nargs='+',
                        help=('Path of Xenoblade "bdat" directory.\n'
                              'If multiple directories are given, tables in later directories (DLC data, for example) will override same-named tables in earlier directories.'))
    args = parser.parse_args()
    verbose = args.verbose if args.verbose is not None else 0

    files = []
    mode = None
    for dir in args.bdatdir:
        if not os.path.exists(dir):
            print(f'BDAT directory {dir} does not exist', file=sys.stderr)
            sys.exit(1)
        if os.path.exists(os.path.join(dir, 'common_gmk.bdat')):
            mode = '2'
        elif os.path.exists(os.path.join(dir, 'bdat_common.bdat')):
            mode = 'DE'
        elif os.path.exists(os.path.join(dir, 'sys.bdat')):
            mode = '3'
        elif os.path.exists(os.path.join(dir, 'common.bdat')):
            mode = 'XDE'
        else:
            print(f'{dir} does not look like a BDAT directory',
                  file=sys.stderr)
            sys.exit(1)
        if args.language == 'en':
            if os.path.exists(os.path.join(dir, 'gb')):
                args.language = 'gb'
            elif os.path.exists(os.path.join(dir, 'us')):
                args.language = 'us'
        if not os.path.exists(os.path.join(dir, args.language)):
            print(f'Language directory not found: {args.language}',
                  file=sys.stderr)
            sys.exit(1)
        files += glob.glob(os.path.join(dir, '*.bdat'))
        files += glob.glob(os.path.join(dir, args.language, '*.bdat'))
        files += glob.glob(os.path.join(dir, args.language, '*/*.bdat'))
        files += glob.glob(os.path.join(dir, args.language, '*/*/*.bdat'))

    if mode in ('3', 'XDE'):
        try:
            init_unhash(args.hash_dir, 'xbx' if mode == 'XDE' else 'xb3')
        except (OSError, ValueError, UnicodeError, csv.Error) as e:
            parser.error(f'Unable to load hash catalogs: {e}')

    if mode == '3':
        for file in files:
            Bdat.load_debug_strings(file, verbose)

    tables = {}
    for file in files:
        bdat = Bdat(file, verbose)
        for table in bdat.tables():
            tables[table.name] = table

    # Special case for XC3 DLC4: SYS_GimmickLocation_dlc04 replaces the
    # base SYS_GimmickLocation table rather than adding to it (and if we
    # leave both tables in, the gimmick xref logic gets confused by
    # duplicate IDs).
    if mode == '3' and 'SYS_GimmickLocation_dlc04' in tables:
        try:
            del tables['SYS_GimmickLocation']
        except KeyError:
            pass

    if mode in ('3', 'XDE'):
        resolve_labels(tables, mode)

    resolvers = {'3': XC3Resolver,
                 'XDE': XCXDEResolver}
    if mode in resolvers:
        resolver = resolvers[mode]
        resolve_xrefs(tables, resolver)

    langcodes = {'cn': 'zh-Hans',
                 'fr': 'fr',
                 'gb': 'en',
                 'ge': 'de',
                 'it': 'it',
                 'jp': 'ja',
                 'kr': 'ko',
                 'sp': 'es',
                 'tw': 'zh-Hant',
                 'us': 'en'}
    if not os.path.exists(args.outdir):
        os.mkdir(args.outdir)
    for name, table in tables.items():
        fname = re.sub('[^ -.0-~]', '_', name) + '.html'
        s = table.print(langcodes.get(args.language))
        with open(os.path.join(args.outdir, fname), 'wb') as f:
            f.write(s.encode('utf-8'))
# end def


if __name__ == '__main__':
    main(sys.argv)
