#!/usr/bin/env python3
"""Location ledger for Z:\\Harvest: one row per file on disk, joined to its harvest record.

Reads a Windows-side listing of Z:\\Harvest (robocopy /L /E /BYTES /FP /NC /NDL /NJH /NJS
/XJ /UNILOG:<file>) and every harvest progress file, and writes data/harvest-ledger.db:

    ledger(rel_path, label, size, src, hash, progress_file, status)

rel_path is the path under Z:\\Harvest as it is today; it is the column a reorganization
updates. src/hash are NULL for a file no progress record explains. Read-only on Z.

    python3 python/harvest_ledger.py --listing <listing.txt> [--db data/harvest-ledger.db] [--json-output]
"""
import argparse
import collections
import glob
import json
import os
import re
import sqlite3
import sys

HARVESTER = os.environ.get('DA_HARVEST_DATA', '/mnt/c/Tools/DataArchive/Harvester')
LINE = re.compile(r'^\s*(\d+)\s+[A-Za-z]:\\Harvest\\(.+)$')


def rel_from_dst(dst: str):
    """'W:\\POCL\\a', 'F:\\DVRC\\a', 'Z:\\Harvest\\RSTV\\a' -> 'POCL\\a' etc."""
    m = re.match(r'^[A-Za-z]:[\\/](.*)$', dst)
    if not m:
        return None
    rel = m.group(1).replace('/', '\\')
    if rel.lower().startswith('harvest\\'):
        rel = rel[8:]
    return rel


def read_listing(path):
    files = {}
    with open(path, encoding='utf-16', errors='replace') as fh:
        for line in fh:
            m = LINE.match(line.rstrip('\r\n'))
            if m:
                files[m.group(2).lower()] = (m.group(2), int(m.group(1)))
    return files


def read_progress():
    """Latest good record per destination path, across all progress files."""
    recs, statuses = {}, collections.Counter()
    for pf in sorted(glob.glob(os.path.join(HARVESTER, 'progress', '*.progress.jsonl'))):
        name = os.path.basename(pf)
        with open(pf, encoding='utf-8-sig', errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    statuses['unparseable'] += 1
                    continue
                st = r.get('status', '?')
                statuses[st] += 1
                if st not in ('done', 'covered') or not r.get('dst'):
                    continue
                rel = rel_from_dst(r['dst'])
                if rel:
                    recs[rel.lower()] = (r.get('src'), (r.get('hash') or '').lower() or None,
                                         r.get('bytes'), name, st)
    return recs, statuses


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--listing', required=True)
    ap.add_argument('--db', default='data/harvest-ledger.db')
    ap.add_argument('--json-output', action='store_true')
    a = ap.parse_args()

    files = read_listing(a.listing)
    recs, statuses = read_progress()

    tmp = a.db + '.tmp'
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    db.execute('''CREATE TABLE ledger (rel_path TEXT PRIMARY KEY, label TEXT, size INTEGER,
                  src TEXT, hash TEXT, progress_file TEXT, status TEXT)''')
    per = collections.defaultdict(lambda: collections.Counter())
    rows = []
    for key, (rel, size) in files.items():
        label = rel.split('\\', 1)[0]
        r = recs.get(key)
        c = per[label]
        c['files'] += 1
        c['bytes'] += size
        if r is None:
            c['no_record'] += 1
            c['no_record_bytes'] += size
            rows.append((rel, label, size, None, None, None, 'no-record'))
            continue
        src, h, nbytes, pf, st = r
        if nbytes is not None and nbytes != size:
            c['size_mismatch'] += 1
            st = 'size-mismatch'
        if not h:
            c['no_hash'] += 1
        rows.append((rel, label, size, src, h, pf, st))
    db.executemany('INSERT INTO ledger VALUES (?,?,?,?,?,?,?)', rows)
    db.execute('CREATE INDEX idx_ledger_hash ON ledger(hash)')
    db.execute('CREATE INDEX idx_ledger_label ON ledger(label)')
    db.commit()
    db.close()
    os.replace(tmp, a.db)

    gone = collections.Counter(k.split('\\', 1)[0] for k in recs if k not in files)
    out = {'files_on_disk': len(files), 'progress_records': len(recs),
           'progress_statuses': dict(statuses),
           'per_label': {k: dict(v) for k, v in sorted(per.items())},
           'recorded_but_not_on_disk': dict(gone), 'db': a.db}
    if a.json_output:
        json.dump(out, sys.stdout)
        return
    print(f"{'label':8}{'files':>9}{'GB':>8}{'no record':>11}{'GB':>8}{'no hash':>9}{'size diff':>10}{'rec, gone':>11}")
    for k, v in sorted(per.items()):
        print(f"{k:8}{v['files']:9}{v['bytes']/1e9:8.1f}{v['no_record']:11}{v['no_record_bytes']/1e9:8.1f}"
              f"{v['no_hash']:9}{v['size_mismatch']:10}{gone.get(k.lower(), 0):11}")
    t = collections.Counter()
    for v in per.values():
        t.update(v)
    print(f"{'TOTAL':8}{t['files']:9}{t['bytes']/1e9:8.1f}{t['no_record']:11}{t['no_record_bytes']/1e9:8.1f}"
          f"{t['no_hash']:9}{t['size_mismatch']:10}{sum(gone.values()):11}")
    print('progress statuses:', dict(statuses))


if __name__ == '__main__':
    main()
