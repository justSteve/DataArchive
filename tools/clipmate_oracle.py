#!/usr/bin/env python3
"""ClipMate reader, Phase 3: check clipmate_read against ClipMate's own XML export. [da-u5m]

ClipMate wrote XML exports of "My Clips" on 2025-12-15 (Z:\\Harvest\\DVRC\\myStuff\\
ParseClipmate). This compares a database read by our code with one of them, clip for
clip by CLIP_GUID: title, creator, collection, timestamps, source URL, flags, shortcut,
the list of clipboard formats, and every format's bytes. Every difference is named.

    python3 tools/clipmate_oracle.py <zip-or-folder> <export.xml> [--json-output]

XML encoding: TEXT data and string fields are percent-encoded Windows-1252; every other
format is base64. Timestamps are local wall time with the export machine's UTC offset.

Two things the export does to a clip that the database does not, both allowed for here
and counted, not hidden:
  - binary formats are written with one NUL appended and every NUL byte turned into
    0xFF before the base64 step. That loses information (a PNG from the export is
    damaged); the database bytes are the true ones. The check is one-way: our bytes,
    put through the same rewrite, must equal the export's.
  - a screenshot stored as format BITMAP in table BLOBPNG (the bytes are a PNG file)
    is named PNG.
Exit code 0 when nothing differs, 1 otherwise.
"""
import argparse
import base64
import collections
import datetime
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote_to_bytes

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clipmate_read import Database  # noqa: E402


PNG_MAGIC = b'\x89PNG\r\n\x1a\n'


def as_exported(data: bytes) -> bytes:
    """What ClipMate's XML export makes of a binary format's bytes."""
    return (data + b'\0').replace(b'\0', b'\xff')


def export_name(name, data):
    return 'PNG' if name == 'BITMAP' and data and data.startswith(PNG_MAGIC) else name


def pct(text):
    return unquote_to_bytes(text or '').decode('cp1252', 'replace')


def wall(text):
    """'2006-06-29T11:57:36.000-06:00' -> naive local datetime."""
    return datetime.datetime.fromisoformat(text).replace(tzinfo=None) if text else None


def read_export(path):
    root = ET.parse(path).getroot()
    clips = {}
    for el in root.iter('Clip'):
        get = lambda tag: el.findtext(tag)
        formats = []
        for cd in el.iter('ClipData'):
            name = cd.findtext('FORMATNAME')
            raw = cd.findtext('DATA') or ''
            data = unquote_to_bytes(raw) if name == 'TEXT' else base64.b64decode(raw)
            formats.append((name, data))
        clips[get('ID')] = {
            'title': pct(get('TITLE')), 'creator': pct(get('CREATOR')), 'coll': get('COLLID'),
            'timestamp': wall(get('TIMESTAMP')), 'lastmodified': wall(get('LASTMODIFIED')),
            'sourceurl': pct(get('SOURCEURL')), 'shortcut': pct(get('SHORTCUT')),
            'locale': int(get('LOCALE') or 0), 'icons': int(get('ICONS') or 0),
            'encrypted': int(get('ENCRYPTED') or 0), 'macro': int(get('MACRO') or 0),
            'viewtab': int(get('VIEWTAB') or 0), 'formats': formats}
    return clips


def read_database(path):
    db = Database.open(path)
    clips = {}
    for c in db.clips():
        clips[c['CLIP_GUID']] = {
            'title': c['TITLE'] or '', 'creator': c['CREATOR'] or '', 'coll': c['COLL_GUID'],
            'timestamp': c['TIMESTAMP'], 'lastmodified': c.get('LASTMODIFIED'),
            'sourceurl': c['SOURCEURL'] or '', 'shortcut': c['shortcut'] or '',
            'locale': c['LOCALE'] or 0, 'icons': c['ICONS'] or 0,
            'encrypted': int(bool(c['ENCRYPTED'])), 'macro': int(bool(c['MACRO'])),
            'viewtab': c['VIEWTAB'] or 0,
            'formats': [(export_name(f['name'], f['data']), f['data']) for f in c['formats']]}
    return db, clips


def compare(ours, theirs):
    diffs = collections.defaultdict(list)     # kind -> [detail]
    offsets = collections.Counter()           # timestamp: ours - theirs, in whole hours
    for guid in theirs.keys() - ours.keys():
        diffs['in export, not read'].append(f"{guid} {theirs[guid]['title']!r}")
    for guid in ours.keys() - theirs.keys():
        diffs['read, not in export'].append(f"{guid} {ours[guid]['title']!r}")
    same_bytes = rewritten_bytes = total_bytes = 0
    for guid in ours.keys() & theirs.keys():
        a, b = ours[guid], theirs[guid]
        for k in ('title', 'creator', 'coll', 'sourceurl', 'shortcut', 'locale', 'icons',
                  'encrypted', 'macro', 'viewtab'):
            if a[k] != b[k]:
                diffs[k].append(f"{guid}: read {a[k]!r}, export {b[k]!r}")
        for k in ('timestamp', 'lastmodified'):
            if a[k] is None or b[k] is None:
                if a[k] != b[k]:
                    diffs[k].append(f"{guid}: read {a[k]}, export {b[k]}")
                continue
            delta = (a[k] - b[k]).total_seconds()
            offsets[(k, round(delta / 3600, 2))] += 1
        fa = sorted((n, d if d is not None else b'<unread>') for n, d in a['formats'])
        fb = sorted(b['formats'])
        if [n for n, _ in fa] != [n for n, _ in fb]:
            diffs['format list'].append(f"{guid}: read {[n for n, _ in fa]}, export {[n for n, _ in fb]}")
            continue
        for (n, da), (_, dbb) in zip(fa, fb):
            total_bytes += len(dbb)
            if da == dbb:
                same_bytes += len(dbb)
            elif n != 'TEXT' and as_exported(da) == dbb:
                rewritten_bytes += len(dbb)
            else:
                diffs[f'data {n}'].append(f"{guid} {a['title'][:40]!r}: read {len(da)} bytes, export {len(dbb)}; "
                                          f"read ends {da[-12:]!r}, export ends {dbb[-12:]!r}")
    return diffs, offsets, same_bytes, rewritten_bytes, total_bytes


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare our reading of a ClipMate database with ClipMate's XML export")
    ap.add_argument('database')
    ap.add_argument('export')
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()
    db, ours = read_database(args.database)
    theirs = read_export(args.export)
    diffs, offsets, same, rewritten, total = compare(ours, theirs)
    report = {'database': args.database, 'export': args.export, 'schema_from': db.schema_from,
              'clips_read': len(ours), 'clips_in_export': len(theirs),
              'guids_in_both': len(ours.keys() & theirs.keys()),
              'format_bytes_equal': same, 'format_bytes_equal_after_export_rewrite': rewritten,
              'format_bytes_in_export': total,
              'timestamp_offsets_hours': {f'{k} {h:+}': n for (k, h), n in sorted(offsets.items())},
              'differences': {k: {'count': len(v), 'examples': v[:5]} for k, v in sorted(diffs.items())}}
    if args.json_output:
        print(json.dumps(report))
    else:
        print(json.dumps(report, indent=2))
    return 1 if diffs else 0


if __name__ == '__main__':
    sys.exit(main())
