"""clipmate_read on a database built here from the documented layout. [da-u5m]

Run:  cd /root/projects/DataArchive && python3 -m unittest discover -s tools/tests -v

The real check is tools/clipmate_oracle.py against ClipMate's own XML export (needs Z).
This one guards the byte layout: header offsets, record flags, field types, blob chains.
"""
from __future__ import annotations

import datetime
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clipmate_read as cr  # noqa: E402


def table(fields, rows, record_size, blob_block=0, names=True):
    """fields: [(name, type, data_len, offset)]; rows: [(deleted, {name: raw bytes or None})]."""
    head = bytearray(cr.HDR + len(fields) * cr.FIELD_DEF)
    struct.pack_into('<I', head, 0, len(rows))
    struct.pack_into('<HH', head, 0x2d, record_size, len(fields))
    struct.pack_into('<H', head, 0x33, blob_block)
    for i, (name, ftype, ln, off) in enumerate(fields):
        p = cr.HDR + i * cr.FIELD_DEF
        if names:
            struct.pack_into('<H', head, p, i + 1)
            head[p + 2] = len(name)
            head[p + 3:p + 3 + len(name)] = name.encode()
            head[p + 0xa4] = ftype
            struct.pack_into('<H', head, p + 0xa9, ln)
            struct.pack_into('<H', head, p + 0xac, off)
    body = bytearray()
    for n, (deleted, values) in enumerate(rows, 1):
        rec = bytearray(record_size)
        rec[0] = 1 if deleted else 0
        struct.pack_into('<I', rec, 5, n)
        for name, _t, ln, off in fields:
            v = values.get(name)
            if v is not None:
                rec[off] = 1
                rec[off + 1:off + 1 + len(v)] = v
        body += rec
    return bytes(head + body)


def blob_file(block_size, blobs):
    """blobs: {id: bytes} -> (file bytes, {id: first block})."""
    out = bytearray(512)
    first = {}
    n = 0
    room = block_size - cr.BLOCK_HEADER
    for blob_id, data in blobs.items():
        chunks = [data[i:i + room] for i in range(0, len(data), room)] or [b'']
        for j, chunk in enumerate(chunks):
            n += 1
            if j == 0:
                first[blob_id] = n
            block = bytearray(block_size)
            struct.pack_into('<IIHII', block, 0, n - 1 if j else 0, n + 1 if j + 1 < len(chunks) else 0,
                             len(chunk), blob_id if j == 0 else 0, len(data) if j == 0 else 0)
            block[cr.BLOCK_HEADER:cr.BLOCK_HEADER + len(chunk)] = chunk
            out += block
    return bytes(out), first


def ts(dt):
    return struct.pack('<d', (dt - cr.EPOCH).total_seconds() * 1000 + cr.ONE_DAY_MS)


CLIP = cr.KNOWN_LAYOUTS[('clip', 568)]
CLIPDATA = [('ID', 6, 4, 25), ('CLIP_ID', 6, 4, 30), ('FORMAT_NAME', 1, 61, 35), ('FORMAT', 6, 4, 97),
            ('SIZE', 6, 4, 102), ('STORAGE_TYPE', 6, 4, 107)]
BLOBTXT = cr.KNOWN_LAYOUTS[('blobtxt', 56)]
WHEN = datetime.datetime(2025, 12, 15, 5, 45, 12, 500000)
LONG = b'x' * 700          # spans three 256-byte blocks


def database(clip_names=True):
    i32 = lambda v: struct.pack('<i', v)
    blb, first = blob_file(256, {1: b'hello\x00', 2: LONG})
    clip_rows = [
        (False, {'ID': i32(1), 'TITLE': b'caf\xe9', 'TIMESTAMP': ts(WHEN), 'ENCRYPTED': b'\0\0',
                 'MACRO': b'\x01\0', 'CLIP_GUID': b'{G1}', 'COLL_GUID': b'{C1}'}),
        (True, {'ID': i32(2), 'TITLE': b'gone', 'CLIP_GUID': b'{G2}'}),
        (False, {'ID': i32(3), 'TITLE': b'long', 'CLIP_GUID': b'{G3}'}),
    ]
    return {
        'CLIP.dat': table(CLIP, clip_rows, 568, names=clip_names),
        'ClipData.dat': table(CLIPDATA, [
            (False, {'ID': i32(10), 'CLIP_ID': i32(1), 'FORMAT_NAME': b'TEXT', 'SIZE': i32(6)}),
            (False, {'ID': i32(11), 'CLIP_ID': i32(3), 'FORMAT_NAME': b'TEXT', 'SIZE': i32(700)}),
            (False, {'ID': i32(12), 'CLIP_ID': i32(3), 'FORMAT_NAME': b'HTML Format', 'SIZE': i32(9)}),
        ], 112),
        'BLOBTXT.dat': table(BLOBTXT, [
            (False, {'ID': i32(1), 'CLIPDATA_ID': i32(10), 'CLIP_ID': i32(1), 'DATA': struct.pack('<II', first[1], 1)}),
            (False, {'ID': i32(2), 'CLIPDATA_ID': i32(11), 'CLIP_ID': i32(3), 'DATA': struct.pack('<II', first[2], 2)}),
        ], 56, blob_block=256),
        'BLOBTXT.blb': blb,
    }


class Reader(unittest.TestCase):
    def test_rows_types_and_blob_chains(self) -> None:
        db = cr.Database(database(), 'test')
        clips = {c['CLIP_GUID']: c for c in db.clips()}
        self.assertEqual(set(clips), {'{G1}', '{G3}'})                  # the deleted record is left out
        c = clips['{G1}']
        self.assertEqual((c['TITLE'], c['TIMESTAMP'], c['ENCRYPTED'], c['MACRO'], c['SOURCEURL']),
                         ('café', WHEN, False, True, None))
        self.assertEqual([(f['name'], f['data']) for f in c['formats']], [('TEXT', b'hello\x00')])
        by_name = {f['name']: f for f in clips['{G3}']['formats']}
        self.assertEqual(by_name['TEXT']['data'], LONG)
        self.assertEqual((by_name['HTML Format']['data'], by_name['HTML Format']['error']), (None, 'no blob row'))
        self.assertEqual([c['TITLE'] for c in db.clips(deleted=True)], ['gone'])
        self.assertEqual(db.schema_from, 'header')

    def test_empty_field_definitions_fall_back_to_the_known_layout(self) -> None:
        db = cr.Database(database(clip_names=False), 'test')
        self.assertEqual(db.schema_from, 'known-layout')
        self.assertEqual(sorted(c['TITLE'] for c in db.clips()), ['café', 'long'])

    def test_a_broken_chain_is_an_error_on_that_format_only(self) -> None:
        files = database()
        blb = bytearray(files['BLOBTXT.blb'])
        struct.pack_into('<I', blb, 512 + 256 + 4, 99)                  # blob 2's first block points nowhere
        files['BLOBTXT.blb'] = bytes(blb)
        clips = {c['CLIP_GUID']: c for c in cr.Database(files, 'test').clips()}
        self.assertEqual(clips['{G1}']['formats'][0]['data'], b'hello\x00')
        bad = next(f for f in clips['{G3}']['formats'] if f['name'] == 'TEXT')
        self.assertIsNone(bad['data'])
        self.assertIn('bad block chain', bad['error'])

    def test_no_clip_table_is_refused(self) -> None:
        with self.assertRaises(cr.FormatError):
            cr.Database({'ClipData.dat': database()['ClipData.dat']}, 'test')


if __name__ == '__main__':
    unittest.main()
