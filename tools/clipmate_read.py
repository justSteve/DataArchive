#!/usr/bin/env python3
"""ClipMate reader, Phases 1 and 2: read a ClipMate 7 database with our own code. [da-u5m]

A ClipMate database is a set of DBISAM 4 tables, either a folder or a ClipMate7_DB_*.zip
backup of one. No ClipMate, no DBISAM: this reads the files as bytes.

    from clipmate_read import Database
    db = Database.open(path_to_zip_or_folder)
    for clip in db.clips():            # dict: CLIP columns + 'formats': [{name, size, data}]
        ...

    python3 tools/clipmate_read.py <zip-or-folder> [--json-output] [--limit N]

Table file (.dat)
  0x000 dword  a counter           0x02d word  record size     0x02f word  field count
  0x033 word   block size of the table's blob file (256 for BLOBTXT, 8192 for the others)
  0x200 field definitions, 768 bytes each: +0 word number, +2 byte name length, +3 name,
        +0xa4 byte type, +0xa9 word data length, +0xac word offset in the record
  then fixed-size records. Record: byte 0 flag (0 live, anything else deleted), dword
  at 5 the record number, 16 bytes at 9 a digest; each field is one "has a value" byte
  followed by its data.
  Types met in ClipMate: 1 string (NUL padded, Windows-1252), 3 blob reference
  (first block, id), 4 boolean (word), 6 integer (int32), 11 timestamp (double:
  milliseconds since 0001-01-01, local time).

Blob file (.blb), one per blob table
  512-byte header; the block size is in the table's .dat header. Block n (from 1) sits at
  512 + (n - 1) * block size and starts with 18 bytes: dword previous, dword next
  (0 = last), word data bytes used in this block, dword blob id, dword total length
  (both zero in every block after a blob's first); then data.

Eight backups (2025-05-03 to 2026-03-01) carry empty field definitions in CLIP, BLOBTXT
and shortcut; their record sizes are the usual ones, so the known layout for that table
and record size is used and the database is marked schema_from='known-layout'.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import struct
import sys
import zipfile

HDR = 0x200
FIELD_DEF = 768
REC_HEADER = 25
BLOCK_HEADER = 18
EPOCH = datetime.datetime(1, 1, 1)
ONE_DAY_MS = 86400000.0   # the stored count starts one day before 0001-01-01
T_STRING, T_BLOB, T_BOOL, T_INT, T_TIMESTAMP = 1, 3, 4, 6, 11
BLOB_TABLES = ('blobtxt', 'blobjpg', 'blobpng', 'blobblob', 'blobimg')

# (table, record size) -> [(name, type, data length, offset)], for headers that lost theirs.
KNOWN_LAYOUTS = {
    ('clip', 568): [
        ('ID', 6, 4, 25), ('COLLECTION_ID', 6, 4, 30), ('TITLE', 1, 61, 35), ('CREATOR', 1, 61, 97),
        ('TIMESTAMP', 11, 8, 159), ('SORTKEY', 6, 4, 168), ('SOURCEURL', 1, 251, 173),
        ('CUSTOMTITLE', 4, 2, 425), ('LOCALE', 6, 4, 428), ('WRAPCHECK', 4, 2, 433),
        ('ENCRYPTED', 4, 2, 436), ('ICONS', 6, 4, 439), ('DEL', 4, 2, 444), ('SIZE', 6, 4, 447),
        ('DELDATE', 11, 8, 452), ('USER_ID', 6, 4, 461), ('CHECKSUM', 6, 4, 466),
        ('VIEWTAB', 6, 4, 471), ('MACRO', 4, 2, 476), ('CLIP_GUID', 1, 39, 479),
        ('COLL_GUID', 1, 39, 519), ('LASTMODIFIED', 11, 8, 559)],
    ('blobtxt', 56): [('ID', 6, 4, 25), ('CLIPDATA_ID', 6, 4, 30), ('CLIP_ID', 6, 4, 35), ('DATA', 3, 8, 40)],
    ('shortcut', 144): [('ID', 6, 4, 25), ('CLIP_ID', 6, 4, 30), ('NICKNAME', 1, 65, 35), ('CLIP_GUID', 1, 39, 101)],
}


class FormatError(Exception):
    pass


def to_datetime(ms: float):
    try:
        return EPOCH + datetime.timedelta(milliseconds=ms - ONE_DAY_MS)
    except (OverflowError, ValueError):
        return None


class Table:
    """One .dat file: its field list and its rows."""

    def __init__(self, name: str, data: bytes):
        self.name = name.lower()
        self.data = data
        self.schema_from = 'header'
        if len(data) < HDR:
            raise FormatError(f'{name}: {len(data)} bytes, shorter than a table header')
        self.counter = struct.unpack_from('<I', data, 0)[0]
        self.record_size, n_fields = struct.unpack_from('<HH', data, 0x2d)
        self.blob_block_size = struct.unpack_from('<H', data, 0x33)[0]
        if not 0 < n_fields <= 200 or self.record_size <= REC_HEADER:
            raise FormatError(f'{name}: implausible header (fields {n_fields}, record {self.record_size})')
        self.header_size = HDR + n_fields * FIELD_DEF
        if len(data) < self.header_size:
            raise FormatError(f'{name}: header truncated')
        self.fields = []
        for i in range(n_fields):
            p = HDR + i * FIELD_DEF
            nlen = data[p + 2]
            self.fields.append((data[p + 3:p + 3 + nlen].decode('latin1'), data[p + 0xa4],
                                struct.unpack_from('<H', data, p + 0xa9)[0],
                                struct.unpack_from('<H', data, p + 0xac)[0]))
        if not all(f[0] for f in self.fields):
            known = KNOWN_LAYOUTS.get((self.name, self.record_size))
            if not known or len(known) != n_fields:
                raise FormatError(f'{name}: field definitions are empty and no known layout fits '
                                  f'({n_fields} fields, record {self.record_size})')
            self.fields, self.schema_from = known, 'known-layout'
        end = max(off + 1 + ln for _, _, ln, off in self.fields)
        if end > self.record_size:
            raise FormatError(f'{name}: fields run to byte {end} of a {self.record_size}-byte record')
        body = len(data) - self.header_size
        self.slots = body // self.record_size
        self.slack = body % self.record_size

    def rows(self, deleted: bool = False):
        """Live rows as dicts; with deleted=True, rows flagged deleted instead."""
        d, size = self.data, self.record_size
        for i in range(self.slots):
            base = self.header_size + i * size
            if bool(d[base]) != deleted:
                continue
            row = {'_recno': struct.unpack_from('<I', d, base + 5)[0]}
            for name, ftype, ln, off in self.fields:
                p = base + off
                if not d[p]:
                    row[name] = None
                    continue
                raw = d[p + 1:p + 1 + ln]
                if ftype == T_STRING:
                    row[name] = raw.split(b'\0', 1)[0].decode('cp1252', 'replace')
                elif ftype == T_INT:
                    row[name] = struct.unpack('<i', raw)[0]
                elif ftype == T_BOOL:
                    row[name] = bool(struct.unpack('<H', raw)[0])
                elif ftype == T_TIMESTAMP:
                    row[name] = to_datetime(struct.unpack('<d', raw)[0])
                elif ftype == T_BLOB:
                    row[name] = struct.unpack('<II', raw)
                else:
                    raise FormatError(f'{self.name}.{name}: field type {ftype} is not decoded')
            yield row

    def deleted_count(self) -> int:
        d = self.data
        return sum(1 for i in range(self.slots) if d[self.header_size + i * self.record_size])


class BlobFile:
    """One .blb file: blobs stored as chains of fixed-size blocks."""

    def __init__(self, name: str, data: bytes, block_size: int):
        self.name, self.data, self.block_size = name, data, block_size
        if len(data) < 512:
            raise FormatError(f'{name}: {len(data)} bytes, shorter than a blob header')
        if self.block_size < 64 or (len(data) - 512) % self.block_size:
            raise FormatError(f'{name}: block size {self.block_size} does not divide the file')
        self.blocks = (len(data) - 512) // self.block_size

    def read(self, first_block: int, blob_id: int | None = None) -> bytes:
        d, bs = self.data, self.block_size
        out = bytearray()
        total = None
        n, seen = first_block, set()
        while n:
            if n in seen or not 1 <= n <= self.blocks:
                raise FormatError(f'{self.name}: bad block chain at {n} (blob starting {first_block})')
            seen.add(n)
            p = 512 + (n - 1) * bs
            _prev, nxt, used, got_id, length = struct.unpack_from('<IIHII', d, p)
            if used > bs - BLOCK_HEADER:
                raise FormatError(f'{self.name}: block {n} claims {used} bytes of a {bs}-byte block')
            if total is None:
                total = length
                if blob_id is not None and got_id != blob_id:
                    raise FormatError(f'{self.name}: block {n} holds blob {got_id}, wanted {blob_id}')
            payload = d[p + BLOCK_HEADER:p + BLOCK_HEADER + used]
            out += payload
            n = nxt
        if total is None:
            return b''
        if len(out) != total:
            raise FormatError(f'{self.name}: blob at {first_block} is {len(out)} bytes, header says {total}')
        return bytes(out)


class Database:
    """A ClipMate database: tables by lower-case name, blob files by table name."""

    def __init__(self, files: dict[str, bytes], source: str):
        self.source = source
        self.tables: dict[str, Table] = {}
        self.blobs: dict[str, BlobFile] = {}
        self.problems: list[str] = []
        by_ext: dict[str, dict[str, bytes]] = {'.dat': {}, '.blb': {}}
        for fname, data in files.items():
            stem, ext = os.path.splitext(os.path.basename(fname).lower())
            if ext in by_ext:
                by_ext[ext][stem] = data
        for stem, data in by_ext['.dat'].items():
            try:
                self.tables[stem] = Table(stem, data)
            except FormatError as e:
                self.problems.append(str(e))
        for stem, data in by_ext['.blb'].items():
            try:
                if stem not in self.tables:
                    raise FormatError(f'{stem}.blb has no readable {stem}.dat to give its block size')
                self.blobs[stem] = BlobFile(stem, data, self.tables[stem].blob_block_size)
            except FormatError as e:
                self.problems.append(str(e))
        for need in ('clip', 'clipdata'):
            if need not in self.tables:
                raise FormatError(f'{source}: no readable {need.upper()} table'
                                  + (f" ({'; '.join(self.problems)})" if self.problems else ''))
        self.schema_from = ('known-layout' if any(t.schema_from != 'header' for t in self.tables.values())
                            else 'header')

    @classmethod
    def open(cls, path: str) -> 'Database':
        files = {}
        if os.path.isdir(path):
            for name in os.listdir(path):
                if name.lower().endswith(('.dat', '.blb')):
                    with open(os.path.join(path, name), 'rb') as fh:
                        files[name] = fh.read()
        else:
            with zipfile.ZipFile(path) as zf:
                for zi in zf.infolist():
                    if zi.filename.lower().endswith(('.dat', '.blb')):
                        files[zi.filename] = zf.read(zi)
        return cls(files, path)

    def collections(self) -> list[dict]:
        return list(self.tables['coll'].rows()) if 'coll' in self.tables else []

    def _blob_index(self) -> dict[int, tuple[str, tuple[int, int]]]:
        """CLIPDATA_ID -> (blob table, DATA reference)."""
        index = {}
        for name in BLOB_TABLES:
            t = self.tables.get(name)
            if not t:
                continue
            for row in t.rows():
                if row.get('DATA') and row.get('CLIPDATA_ID') is not None:
                    index.setdefault(row['CLIPDATA_ID'], (name, row['DATA']))
        return index

    def clips(self, with_data: bool = True, deleted: bool = False):
        """Each clip with its clipboard formats. A format whose bytes cannot be read keeps
        data None and says why in 'error'; the clip is still returned."""
        index = self._blob_index()
        formats: dict[int, list[dict]] = {}
        for cd in self.tables['clipdata'].rows():
            f = {'clipdata_id': cd['ID'], 'name': cd.get('FORMAT_NAME'), 'format': cd.get('FORMAT'),
                 'size': cd.get('SIZE'), 'storage_type': cd.get('STORAGE_TYPE'), 'data': None}
            ref = index.get(cd['ID'])
            if ref is None:
                f['error'] = 'no blob row'
            else:
                f['blob_table'] = ref[0]
                if with_data:
                    blob = self.blobs.get(ref[0])
                    try:
                        if blob is None:
                            raise FormatError(f'{ref[0]}.blb is missing')
                        f['data'] = blob.read(ref[1][0], ref[1][1])
                    except (FormatError, struct.error) as e:
                        f['error'] = str(e)
            formats.setdefault(cd['CLIP_ID'], []).append(f)
        shortcuts = {}
        if 'shortcut' in self.tables:
            for s in self.tables['shortcut'].rows():
                shortcuts[s.get('CLIP_ID')] = s.get('NICKNAME')
        colls = {c['ID']: c for c in self.collections()}
        for clip in self.tables['clip'].rows(deleted=deleted):
            clip['formats'] = formats.get(clip['ID'], [])
            clip['shortcut'] = shortcuts.get(clip['ID'])
            clip['collection'] = (colls.get(clip.get('COLLECTION_ID')) or {}).get('TITLE')
            yield clip

    def summary(self) -> dict:
        s = {'source': self.source, 'schema_from': self.schema_from, 'problems': list(self.problems),
             'tables': {n: {'rows': t.slots - t.deleted_count(), 'deleted': t.deleted_count(),
                            'record_size': t.record_size, 'slack': t.slack}
                        for n, t in sorted(self.tables.items())}}
        clips = fmts = unread = 0
        nbytes = 0
        errors: dict[str, int] = {}
        for c in self.clips():
            clips += 1
            for f in c['formats']:
                fmts += 1
                if f['data'] is None:
                    unread += 1
                    errors[f.get('error', '?')[:60]] = errors.get(f.get('error', '?')[:60], 0) + 1
                else:
                    nbytes += len(f['data'])
        s.update(clips=clips, formats=fmts, formats_unread=unread, format_bytes=nbytes, errors=errors)
        return s


def main() -> int:
    ap = argparse.ArgumentParser(description='Read a ClipMate 7 database (zip backup or folder)')
    ap.add_argument('path')
    ap.add_argument('--json-output', action='store_true')
    ap.add_argument('--limit', type=int, default=10, help='clips to list (default 10)')
    args = ap.parse_args()
    try:
        db = Database.open(args.path)
    except (FormatError, zipfile.BadZipFile, OSError) as e:
        if args.json_output:
            print(json.dumps({'success': False, 'error': str(e)}))
        else:
            print(f'ERROR: {e}', file=sys.stderr)
        return 1
    s = db.summary()
    if args.json_output:
        print(json.dumps({'success': True, **s}))
        return 0
    print(json.dumps(s, indent=2))
    for i, c in enumerate(db.clips()):
        if i >= args.limit:
            break
        text = next((f['data'] for f in c['formats'] if f['name'] == 'TEXT' and f['data']), b'')
        print(f"{c['TIMESTAMP']}  [{c['collection']}] {c['TITLE']!r}  "
              f"{[f['name'] for f in c['formats']]}  {text[:60]!r}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
