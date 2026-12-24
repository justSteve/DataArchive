#!/usr/bin/env python3
"""ClipMate reader, Phase 4: read every ClipMate database on Z and merge into one store. [da-u5m]

Reads every source the Phase 0 inventory lists (ClipMate7_DB_*.zip backups and live
folders) with tools/clipmate_read.py and builds, under --store (default data/clipmate):

    clipmate.db           SQLite, tables below
    blobs/ab/<sha256>     every clipboard format's bytes, stored once by content

  clips      one row per clip, keyed by CLIP_GUID: the version with the newest LASTMODIFIED
             (ties: the later backup). first_seen/last_seen/backups say which backups held
             it; in_trash is ClipMate's own DEL flag. text holds the TEXT format decoded.
  formats    the clipboard formats of the kept version: name, size, sha256 of the bytes
  versions   every distinct (guid, lastmodified, content) met, with the backup it was
             first seen in: an edited clip keeps its earlier states
  sources    one row per backup or folder: clips, formats, unread formats, problems.
             A source that could not be read is a row with an error, never a silent skip.

The store is local on purpose: ClipMate held passwords and keys. Nothing here leaves the
machine; moving it to Z:\\Harvest\\ClipMate is a separate step.

    python3 tools/clipmate_merge.py [--inventory data/reports/clipmate-inventory-*.jsonl]
                                    [--store data/clipmate] [--workers 6] [--limit N]

Rebuilds clipmate.db from scratch each run; blobs already on disk are kept and reused.
"""
from __future__ import annotations

import argparse
import datetime
import glob
import hashlib
import json
import multiprocessing
import os
import sqlite3
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clipmate_read import Database, FormatError  # noqa: E402

Z_HARVEST = '/mnt/z/Harvest'
PNG_MAGIC = b'\x89PNG\r\n\x1a\n'

SCHEMA = """
CREATE TABLE sources (rel_path TEXT PRIMARY KEY, kind TEXT, label TEXT, stamp TEXT,
    schema_from TEXT, clips INTEGER, in_trash INTEGER, formats INTEGER, formats_unread INTEGER,
    format_bytes INTEGER, problems TEXT, error TEXT);
CREATE TABLE clips (guid TEXT PRIMARY KEY, title TEXT, creator TEXT, timestamp TEXT,
    lastmodified TEXT, sourceurl TEXT, collection TEXT, coll_guid TEXT, locale INTEGER,
    icons INTEGER, encrypted INTEGER, macro INTEGER, viewtab INTEGER, shortcut TEXT,
    in_trash INTEGER, deldate TEXT, size INTEGER, text TEXT, content_sig TEXT,
    kept_from TEXT, first_seen TEXT, last_seen TEXT, backups INTEGER, versions INTEGER);
CREATE TABLE formats (guid TEXT, name TEXT, kind TEXT, size INTEGER, sha256 TEXT, error TEXT);
CREATE INDEX idx_formats_guid ON formats(guid);
CREATE INDEX idx_formats_sha ON formats(sha256);
CREATE TABLE versions (guid TEXT, lastmodified TEXT, content_sig TEXT, title TEXT,
    first_source TEXT, first_stamp TEXT, PRIMARY KEY (guid, lastmodified, content_sig));
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""


def kind_of(name: str, data: bytes | None) -> str:
    if data is None:
        return 'unread'
    if data.startswith(PNG_MAGIC):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    return {'TEXT': 'text', 'HTML Format': 'html', 'Rich Text Format': 'rtf', 'HDROP': 'filelist',
            'FileName': 'filename', 'BITMAP': 'bitmap', 'PICTURE': 'metafile'}.get(name or '', 'other')


def iso(dt) -> str | None:
    return dt.isoformat(sep=' ', timespec='milliseconds') if dt else None


def read_source(job):
    """Worker: read one source, store its blobs, return its clips without their bytes."""
    rel, kind, stamp, label, store = job
    path = os.path.join(Z_HARVEST, rel.replace('\\', '/'))
    out = {'rel_path': rel, 'kind': kind, 'label': label, 'stamp': stamp, 'clips': [],
           'error': None, 'problems': [], 'schema_from': None}
    try:
        db = Database.open(path)
    except (FormatError, zipfile.BadZipFile, OSError, KeyError, ValueError) as e:
        out['error'] = f'{type(e).__name__}: {e}'
        return out
    out['schema_from'] = db.schema_from
    out['problems'] = db.problems
    if kind == 'folder' and not stamp:
        mt = max((os.path.getmtime(os.path.join(path, n)) for n in os.listdir(path)
                  if n.lower().endswith('.dat')), default=0)
        out['stamp'] = datetime.datetime.fromtimestamp(mt).strftime('%Y-%m-%dT%H:%M')
    blob_root = os.path.join(store, 'blobs')
    try:
        for c in db.clips():
            fmts = []
            text = None
            for f in c['formats']:
                data = f['data']
                sha = None
                if data is not None:
                    sha = hashlib.sha256(data).hexdigest()
                    d = os.path.join(blob_root, sha[:2])
                    target = os.path.join(d, sha)
                    if not os.path.exists(target):
                        os.makedirs(d, exist_ok=True)
                        tmp = f'{target}.{os.getpid()}.tmp'
                        with open(tmp, 'wb') as fh:
                            fh.write(data)
                        os.replace(tmp, target)
                    if f['name'] == 'TEXT' and text is None:
                        text = data.rstrip(b'\0').decode('cp1252', 'replace')
                fmts.append({'name': f['name'], 'kind': kind_of(f['name'], data),
                             'size': len(data) if data is not None else f['size'],
                             'sha256': sha, 'error': f.get('error')})
            sig = hashlib.sha1(json.dumps(
                [c.get('TITLE'), sorted((x['name'] or '', x['sha256'] or '') for x in fmts)]).encode()).hexdigest()[:16]
            guid = c.get('CLIP_GUID') or 'noguid:' + hashlib.sha1(
                f"{c.get('TITLE')}|{iso(c.get('TIMESTAMP'))}|{sig}".encode()).hexdigest()[:24]
            out['clips'].append({
                'guid': guid, 'title': c.get('TITLE'), 'creator': c.get('CREATOR'),
                'timestamp': iso(c.get('TIMESTAMP')),
                'lastmodified': iso(c.get('LASTMODIFIED') or c.get('TIMESTAMP')),
                'sourceurl': c.get('SOURCEURL'), 'collection': c.get('collection'),
                'coll_guid': c.get('COLL_GUID'), 'locale': c.get('LOCALE'), 'icons': c.get('ICONS'),
                'encrypted': int(bool(c.get('ENCRYPTED'))), 'macro': int(bool(c.get('MACRO'))),
                'viewtab': c.get('VIEWTAB'), 'shortcut': c.get('shortcut'),
                'in_trash': int(bool(c.get('DEL'))), 'deldate': iso(c.get('DELDATE')),
                'size': c.get('SIZE'), 'text': text, 'content_sig': sig, 'formats': fmts})
    except Exception as e:   # a database that breaks part-way is named with what it gave
        out['error'] = f'stopped after {len(out["clips"])} clips: {type(e).__name__}: {e}'
    return out


def load_jobs(inventory: str, store: str):
    jobs = []
    with open(inventory, encoding='utf-8') as fh:
        for line in fh:
            r = json.loads(line)
            jobs.append((r['rel_path'], r['kind'], r.get('backup_stamp'), r['label'], store))
    return jobs


CLIP_COLS = ('guid', 'title', 'creator', 'timestamp', 'lastmodified', 'sourceurl', 'collection',
             'coll_guid', 'locale', 'icons', 'encrypted', 'macro', 'viewtab', 'shortcut',
             'in_trash', 'deldate', 'size', 'text', 'content_sig')


def merge(results, db: sqlite3.Connection) -> None:
    kept: dict[str, dict] = {}     # guid -> clip (the version kept) + bookkeeping
    versions: dict[tuple, tuple] = {}
    for res in sorted(results, key=lambda r: (r['stamp'] or '', r['rel_path'])):
        clips = res['clips']
        db.execute("INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
            res['rel_path'], res['kind'], res['label'], res['stamp'], res['schema_from'], len(clips),
            sum(c['in_trash'] for c in clips), sum(len(c['formats']) for c in clips),
            sum(1 for c in clips for f in c['formats'] if f['sha256'] is None),
            sum(f['size'] or 0 for c in clips for f in c['formats'] if f['sha256']),
            '; '.join(res['problems']) or None, res['error']))
        for c in clips:
            g = c['guid']
            vkey = (g, c['lastmodified'] or '', c['content_sig'])
            versions.setdefault(vkey, (c['title'], res['rel_path'], res['stamp']))
            k = kept.get(g)
            if k is None:
                kept[g] = dict(c, kept_from=res['rel_path'], first_seen=res['stamp'],
                               last_seen=res['stamp'], backups=1)
                continue
            k['backups'] += 1
            k['last_seen'] = res['stamp']
            # newest LASTMODIFIED wins; on a tie the later backup, unless it lost format bytes
            newer = (c['lastmodified'] or '') >= (k['lastmodified'] or '')
            lost = (sum(1 for f in c['formats'] if f['sha256'] is None)
                    > sum(1 for f in k['formats'] if f['sha256'] is None))
            if newer and not lost:
                keep = {x: k[x] for x in ('first_seen', 'last_seen', 'backups')}
                kept[g] = dict(c, kept_from=res['rel_path'], **keep)
    per_guid: dict[str, int] = {}
    for (g, _lm, _sig) in versions:
        per_guid[g] = per_guid.get(g, 0) + 1
    for g, k in kept.items():
        db.execute(f"INSERT INTO clips VALUES ({','.join('?' * 24)})",
                   tuple(k[c] for c in CLIP_COLS) + (k['kept_from'], k['first_seen'], k['last_seen'],
                                                     k['backups'], per_guid[g]))
        db.executemany("INSERT INTO formats VALUES (?,?,?,?,?,?)",
                       [(g, f['name'], f['kind'], f['size'], f['sha256'], f['error']) for f in k['formats']])
    db.executemany("INSERT INTO versions VALUES (?,?,?,?,?,?)",
                   [(g, lm, sig, t, src, st) for (g, lm, sig), (t, src, st) in versions.items()])


def main() -> int:
    ap = argparse.ArgumentParser(description='Merge every ClipMate database on Z into one clip store')
    ap.add_argument('--inventory', help='Phase 0 inventory (default: newest data/reports/clipmate-inventory-*.jsonl)')
    ap.add_argument('--store', default='data/clipmate')
    ap.add_argument('--workers', type=int, default=6)
    ap.add_argument('--limit', type=int, help='read only the first N sources (a trial)')
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()
    inventory = args.inventory or max(glob.glob('data/reports/clipmate-inventory-*.jsonl'), default=None)
    if not inventory:
        print('ERROR: no inventory; run tools/clipmate_inventory.py first', file=sys.stderr)
        return 2
    os.makedirs(os.path.join(args.store, 'blobs'), exist_ok=True)
    jobs = load_jobs(inventory, args.store)[:args.limit]
    results = []
    with multiprocessing.Pool(args.workers) as pool:
        for i, res in enumerate(pool.imap_unordered(read_source, jobs), 1):
            results.append(res)
            if res['error']:
                print(f"  PROBLEM {res['rel_path']}: {res['error']}", file=sys.stderr)
            if i % 25 == 0:
                print(f'  {i}/{len(jobs)} sources read', file=sys.stderr)
    db_path = os.path.join(args.store, 'clipmate.db')
    tmp_path = db_path + '.building'
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
    db = sqlite3.connect(tmp_path)
    db.executescript(SCHEMA)
    merge(results, db)
    db.execute("INSERT INTO meta VALUES ('built', ?)", (datetime.datetime.now().isoformat(timespec='seconds'),))
    db.execute("INSERT INTO meta VALUES ('inventory', ?)", (inventory,))
    db.commit()
    q = lambda sql: db.execute(sql).fetchone()
    summary = {
        'store': args.store, 'sources': len(results),
        'sources_with_error': [[r['rel_path'], r['error']] for r in results if r['error']],
        'sources_known_layout': sum(1 for r in results if r['schema_from'] == 'known-layout'),
        'clip_rows_read': sum(len(r['clips']) for r in results),
        'clips': q("SELECT count(*) FROM clips")[0],
        'clips_in_trash': q("SELECT count(*) FROM clips WHERE in_trash")[0],
        'clips_encrypted': q("SELECT count(*) FROM clips WHERE encrypted")[0],
        'clips_without_guid': q("SELECT count(*) FROM clips WHERE guid LIKE 'noguid:%'")[0],
        'clips_with_more_than_one_version': q("SELECT count(*) FROM clips WHERE versions > 1")[0],
        'timestamp_range': q("SELECT min(timestamp), max(timestamp) FROM clips WHERE timestamp > '1990'"),
        'formats': q("SELECT count(*) FROM formats")[0],
        'formats_unread': q("SELECT count(*) FROM formats WHERE sha256 IS NULL")[0],
        'distinct_blobs': q("SELECT count(DISTINCT sha256) FROM formats")[0],
        'blob_bytes_kept_versions': q("SELECT sum(size) FROM (SELECT DISTINCT sha256, size FROM formats WHERE sha256 IS NOT NULL)")[0],
        'by_kind': dict(db.execute("SELECT kind, count(*) FROM formats GROUP BY 1 ORDER BY 2 DESC").fetchall()),
    }
    db.close()
    os.replace(tmp_path, db_path)
    print(json.dumps(summary) if args.json_output else json.dumps(summary, indent=2))
    return 1 if summary['sources_with_error'] else 0


if __name__ == '__main__':
    sys.exit(main())
