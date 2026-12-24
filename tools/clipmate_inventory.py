#!/usr/bin/env python3
"""ClipMate reader, Phase 0: inventory every ClipMate database on Z. [da-u5m]

Finds every ClipMate7_DB_*.zip backup and every live database folder (a folder holding
CLIP.dat) under Z:\\Harvest from the location ledger, and for each one records:

  - its files (name, size, CRC-32)
  - for every DBISAM table (.dat): the header numbers, the table's field list
    (name, type, length, offset in the record) and how many records the file holds
  - a content signature (same tables, byte for byte -> same signature), so identical
    databases in different zips are found
  - a schema signature (same field lists -> same signature), so a change of ClipMate or
    DBISAM layout over 2007-2026 is found
  - with --test, whether every member of the zip decompresses to its CRC

Read-only on Z. Output: one JSON line per source, and a summary on stdout.

    python3 tools/clipmate_inventory.py [--test] [--out data/reports/clipmate-inventory-YYYYMMDD.jsonl]

DBISAM .dat layout as far as Phase 0 needs it (checked on the 2016 ASUS database):
  0x000  dword   a counter (not the record count: BLOBBLOB says 40, holds 37)
  0x02d  word    record size
  0x02f  word    field count
  0x048  char[]  table name, NUL padded
  0x200  field definitions, 768 bytes each:
           +0x000 word  field number      +0x002 byte  name length   +0x003 name
           +0x0a4 byte  type              +0x0a5 word  string length
           +0x0a9 word  data length       +0x0ac word  offset in record
  then fixed-size records to the end of the file.
"""
import argparse
import collections
import datetime
import hashlib
import io
import json
import os
import re
import sqlite3
import struct
import sys
import zipfile
import zlib

LEDGER = 'data/harvest-ledger.db'
Z_HARVEST = '/mnt/z/Harvest'
FIELD_DEF = 768
HDR = 0x200
STAMP = re.compile(r'(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})')


def parse_dat_header(head: bytes, total_size: int) -> dict:
    """head: at least the first HDR + field_count * FIELD_DEF bytes of a .dat."""
    if len(head) < HDR:
        return {'error': f'short file ({len(head)} bytes)'}
    counter = struct.unpack_from('<I', head, 0)[0]
    rec_size, n_fields = struct.unpack_from('<HH', head, 0x2d)
    table = head[0x48:0x48 + 0x70].split(b'\0', 1)[0].decode('latin1')
    out = {'counter': counter, 'record_size': rec_size, 'field_count': n_fields,
           'table': table, 'head16': head[0x08:0x18].hex(), 'ver': head[0xb8:0xc8].hex(),
           'head_0x18_0x48': head[0x18:0x48].hex()}
    need = HDR + n_fields * FIELD_DEF
    if n_fields == 0 or n_fields > 200 or rec_size == 0:
        out['error'] = 'implausible header'
        return out
    if len(head) < need:
        out['error'] = f'header truncated: need {need}, have {len(head)}'
        return out
    fields = []
    for i in range(n_fields):
        p = HDR + i * FIELD_DEF
        num = struct.unpack_from('<H', head, p)[0]
        nlen = head[p + 2]
        name = head[p + 3:p + 3 + nlen].decode('latin1')
        ftype = head[p + 0xa4]
        str_len = struct.unpack_from('<H', head, p + 0xa5)[0]
        data_len = struct.unpack_from('<H', head, p + 0xa9)[0]
        offset = struct.unpack_from('<H', head, p + 0xac)[0]
        fields.append([num, name, ftype, str_len, data_len, offset])
    out['fields'] = fields
    out['header_size'] = need
    body = total_size - need
    out['records_in_file'] = body // rec_size if body >= 0 else None
    out['slack_bytes'] = body % rec_size if body >= 0 else None
    out['schema_sig'] = hashlib.sha1(json.dumps([rec_size, fields]).encode()).hexdigest()[:12]
    return out


def inventory_zip(path: str, test: bool) -> dict:
    rec = {'kind': 'zip', 'members': [], 'tables': {}}
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        rec['error'] = f'cannot open: {e}'
        return rec
    with zf:
        for zi in zf.infolist():
            if zi.is_dir():
                continue
            rec['members'].append([zi.filename, zi.file_size, f'{zi.CRC:08x}'])
            if zi.filename.lower().endswith('.dat'):
                try:
                    with zf.open(zi) as fh:
                        head = fh.read(HDR)
                        if len(head) >= HDR:
                            n = struct.unpack_from('<H', head, 0x2f)[0]
                            if 0 < n <= 200:
                                head += fh.read(n * FIELD_DEF)
                    rec['tables'][os.path.basename(zi.filename)] = parse_dat_header(head, zi.file_size)
                except Exception as e:   # a damaged member is a finding, not a crash
                    rec['tables'][os.path.basename(zi.filename)] = {'error': f'{type(e).__name__}: {e}'}
        if test:
            try:
                bad = zf.testzip()
                rec['zip_test'] = 'ok' if bad is None else f'bad member: {bad}'
            except Exception as e:
                rec['zip_test'] = f'failed: {type(e).__name__}: {e}'
    return rec


def inventory_folder(path: str) -> dict:
    rec = {'kind': 'folder', 'members': [], 'tables': {}}
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        if not os.path.isfile(full):
            continue
        crc = 0
        with open(full, 'rb') as fh:
            data = fh.read()
        crc = zlib.crc32(data)
        rec['members'].append([name, len(data), f'{crc:08x}'])
        if name.lower().endswith('.dat'):
            rec['tables'][name] = parse_dat_header(data[:HDR + 200 * FIELD_DEF], len(data))
    return rec


def content_sig(members) -> str:
    """Signature over the database files proper (tables, indexes, blobs), not backups or locks."""
    keep = sorted((os.path.basename(n).lower(), s, c) for n, s, c in members
                  if os.path.splitext(n)[1].lower() in ('.dat', '.blb'))
    return hashlib.sha1(json.dumps(keep).encode()).hexdigest()[:16]


def sources(ledger_path: str):
    db = sqlite3.connect(ledger_path)
    for rel, size, h in db.execute(
            "SELECT rel_path, size, hash FROM ledger WHERE lower(rel_path) LIKE '%clipmate7_db_%.zip' ORDER BY rel_path"):
        yield 'zip', rel, size, h
    for (rel,) in db.execute(
            "SELECT rel_path FROM ledger WHERE lower(rel_path) LIKE '%\\clip.dat' ORDER BY rel_path"):
        yield 'folder', rel.rsplit('\\', 1)[0], None, None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--ledger', default=LEDGER)
    ap.add_argument('--root', default=Z_HARVEST)
    ap.add_argument('--test', action='store_true', help='decompress every zip member and check its CRC')
    ap.add_argument('--out', default=f"data/reports/clipmate-inventory-{datetime.date.today():%Y%m%d}.jsonl")
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()

    rows = []
    with open(args.out, 'w', encoding='utf-8') as out:
        for i, (kind, rel, size, h) in enumerate(sources(args.ledger), 1):
            path = os.path.join(args.root, rel.replace('\\', '/'))
            if not os.path.exists(path):
                rec = {'kind': kind, 'error': 'in the ledger, not on Z', 'members': [], 'tables': {}}
            elif kind == 'zip':
                rec = inventory_zip(path, args.test)
            else:
                rec = inventory_folder(path)
            rec.update(rel_path=rel, label=rel.split('\\', 1)[0], zip_size=size, zip_sha256=h)
            m = STAMP.search(rel.rsplit('\\', 1)[-1]) if kind == 'zip' else None
            rec['backup_stamp'] = '%s-%s-%sT%s:%s' % m.groups() if m else None
            name = re.match(r'(?i)ClipMate7_DB_(.+?)_\d{4}-', rel.rsplit('\\', 1)[-1])
            rec['db_name'] = name.group(1) if name else None
            rec['content_sig'] = content_sig(rec['members']) if rec['members'] else None
            out.write(json.dumps(rec) + '\n')
            rows.append(rec)
            if i % 50 == 0:
                print(f'  {i} sources read...', file=sys.stderr)

    summary = summarize(rows)
    summary['out'] = args.out
    if args.json_output:
        print(json.dumps(summary))
    else:
        report(summary)
    return 0


def summarize(rows) -> dict:
    zips = [r for r in rows if r['kind'] == 'zip']
    s = {'sources': len(rows), 'zips': len(zips), 'folders': len(rows) - len(zips)}
    s['errors'] = [[r['rel_path'], r['error']] for r in rows if r.get('error')]
    s['zip_test_failures'] = [[r['rel_path'], r['zip_test']] for r in zips
                              if r.get('zip_test') not in (None, 'ok')]
    s['zip_tested'] = sum(1 for r in zips if 'zip_test' in r)
    s['table_errors'] = [[r['rel_path'], t, d['error']] for r in rows
                         for t, d in r['tables'].items() if d.get('error')]
    by_sig = collections.defaultdict(list)
    for r in rows:
        if r['content_sig']:
            by_sig[r['content_sig']].append(r['rel_path'])
    s['distinct_databases'] = len(by_sig)
    s['identical_groups'] = sum(1 for v in by_sig.values() if len(v) > 1)
    s['sources_that_repeat_another'] = sum(len(v) - 1 for v in by_sig.values())
    s['by_year'] = dict(sorted(collections.Counter(
        r['backup_stamp'][:4] for r in zips if r['backup_stamp']).items()))
    s['by_db_name'] = dict(collections.Counter(r['db_name'] for r in zips).most_common())
    s['by_label'] = dict(collections.Counter(r['label'] for r in rows).most_common())
    s['table_sets'] = dict(collections.Counter(
        ','.join(sorted(t.lower() for t in r['tables'])) for r in rows).most_common())
    # schema per table: signature -> count, first and last backup that has it
    schemas = collections.defaultdict(lambda: collections.defaultdict(list))
    for r in rows:
        for t, d in r['tables'].items():
            if d.get('schema_sig'):
                schemas[t.lower()][d['schema_sig']].append(r.get('backup_stamp') or r['rel_path'])
    s['schemas'] = {t: {sig: {'sources': len(v), 'first': min(v), 'last': max(v)}
                        for sig, v in sigs.items()} for t, sigs in sorted(schemas.items())}
    s['header_versions'] = dict(collections.Counter(
        d['ver'] for r in rows for d in r['tables'].values() if d.get('ver')).most_common(8))
    clip = [(r['tables'][t]['records_in_file'], r['rel_path']) for r in rows
            for t in r['tables'] if t.lower() == 'clip.dat' and r['tables'][t].get('records_in_file') is not None]
    s['clip_rows_max'] = max(clip) if clip else None
    s['slack'] = sum(1 for r in rows for d in r['tables'].values() if d.get('slack_bytes'))
    # fixtures: earliest, latest, largest zip, one live folder per machine
    dated = sorted((r['backup_stamp'], r['rel_path']) for r in zips if r['backup_stamp'] and not r.get('error'))
    s['fixtures'] = {
        'earliest': dated[0] if dated else None,
        'latest': dated[-1] if dated else None,
        'largest': max(((r['zip_size'] or 0, r['rel_path']) for r in zips), default=None),
        'folders': [r['rel_path'] for r in rows if r['kind'] == 'folder'],
    }
    return s


def report(s: dict) -> None:
    print(f"ClipMate inventory: {s['zips']} zip backups, {s['folders']} live folders -> {s['out']}")
    print(f"  distinct databases by content: {s['distinct_databases']} "
          f"({s['sources_that_repeat_another']} sources repeat another, in {s['identical_groups']} groups)")
    print(f"  zips by year: {s['by_year']}")
    print(f"  database names: {s['by_db_name']}")
    print(f"  by drive: {s['by_label']}")
    print(f"  table sets: ")
    for k, n in s['table_sets'].items():
        print(f"    {n:4}  {k}")
    print("  schemas per table (signature: sources, first..last):")
    for t, sigs in s['schemas'].items():
        for sig, d in sigs.items():
            print(f"    {t:14} {sig}  {d['sources']:4}  {d['first']} .. {d['last']}")
    print(f"  header version bytes: {s['header_versions']}")
    print(f"  most CLIP rows: {s['clip_rows_max']}")
    print(f"  tables whose size is not header + n * record size: {s['slack']}")
    print(f"  zips CRC-tested: {s['zip_tested']}; failures: {len(s['zip_test_failures'])}")
    for rel, why in s['zip_test_failures'] + s['errors']:
        print(f"    PROBLEM {rel}: {why}")
    for rel, t, why in s['table_errors'][:20]:
        print(f"    TABLE {rel} {t}: {why}")
    print(f"  fixtures: {json.dumps(s['fixtures'], indent=2)}")


if __name__ == '__main__':
    sys.exit(main())
