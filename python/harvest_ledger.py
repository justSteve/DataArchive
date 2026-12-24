#!/usr/bin/env python3
"""Location ledger for Z:\\Harvest: one row per file on disk, joined to its harvest record.

Reads a Windows-side listing of Z:\\Harvest (robocopy /L /E /BYTES /FP /NC /NDL /NJH /NJS
/XJ /UNILOG:<file>) and every harvest progress file, and writes data/harvest-ledger.db:

    ledger(rel_path, label, size, src, hash, progress_file, status)

rel_path is the path under Z:\\Harvest as it is today; it is the column a reorganization
updates. Read-only on Z.

Where a file's hash comes from, in this order (status says which):
  done / covered   the progress record of the copy
  catalog          drives harvested without a progress file (DVRC, Tera1A, NASR): the
                   catalog's hash for the same path at the same size
  hashed-on-z      with --hash-missing: the file is read on Z and hashed here. Those
                   hashes are kept in data/z-hashes.db (rel_path, size, sha256) and reused
                   by later runs while the size is unchanged.
  no-record        none of the above: src and hash are NULL

    python3 python/harvest_ledger.py --listing <listing.txt> [--hash-missing] [--db data/harvest-ledger.db] [--json-output]
"""
import argparse
import collections
import glob
import hashlib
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


# Drives whose catalog stands in for a progress file; value: the folder their catalog
# paths sit under inside Z:\\Harvest\\<code> (same table as harvest_plan.CATALOG_CLAIM_DRIVES).
CATALOG_DRIVES = {'DVRC': '', 'Tera1A': '', 'NASR': 'OldNAS\\'}


def read_catalog(archive_db):
    """lower-case rel_path -> (catalog path, hash, size) for the catalog-claim drives."""
    out = {}
    if not os.path.exists(archive_db):
        return out
    db = sqlite3.connect(f'file:{archive_db}?mode=ro', uri=True)
    for code, prefix in CATALOG_DRIVES.items():
        for path, size, hv in db.execute("""
                SELECT f.path, f.size_bytes, fh.hash_value FROM file_hashes fh
                JOIN files f ON fh.file_id = f.file_id
                JOIN scans s ON f.scan_id = s.scan_id
                JOIN drives d ON s.drive_id = d.drive_id
                WHERE d.drive_code = ? AND fh.hash_type = 'sha256' AND length(fh.hash_value) >= 64""", (code,)):
            h = hv.strip().lower()
            h = h[7:] if h.startswith('sha256:') else h
            rel = f"{code}\\{prefix}{path}".replace('/', '\\')
            out[rel.lower()] = (path, h, size)
    db.close()
    return out


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def hash_missing(rows, z_root, cache_path, quiet=False):
    """Fill the hash of every row that has none by reading the file on Z. -> (hashed, reused, failed)."""
    cache = sqlite3.connect(cache_path)
    cache.execute('CREATE TABLE IF NOT EXISTS z_hashes (rel_path TEXT PRIMARY KEY, size INTEGER, sha256 TEXT, hashed_at TEXT)')
    known = {r[0].lower(): (r[1], r[2]) for r in cache.execute('SELECT rel_path, size, sha256 FROM z_hashes')}
    hashed = reused = 0
    failed = []
    todo = [i for i, r in enumerate(rows) if not r[4]]
    for n, i in enumerate(todo, 1):
        rel, label, size, src, _h, pf, st = rows[i]
        k = known.get(rel.lower())
        if k and k[0] == size:
            h = k[1]
            reused += 1
        else:
            try:
                h = sha256_file(os.path.join(z_root, rel.replace('\\', '/')))
            except OSError as e:
                failed.append((rel, e.strerror or str(e)))
                continue
            cache.execute("INSERT OR REPLACE INTO z_hashes VALUES (?,?,?,datetime('now'))", (rel, size, h))
            hashed += 1
            if hashed % 2000 == 0:
                cache.commit()
                if not quiet:
                    print(f'  hashed {hashed:,} on Z ({n:,}/{len(todo):,})', file=sys.stderr)
        rows[i] = (rel, label, size, src, h, pf, 'hashed-on-z' if st == 'no-record' else st)
    cache.commit()
    cache.close()
    return hashed, reused, failed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--listing', required=True)
    ap.add_argument('--db', default='data/harvest-ledger.db')
    ap.add_argument('--archive-db', default='data/archive.db', help='the catalog (read-only)')
    ap.add_argument('--hash-missing', action='store_true',
                    help='read every file on Z that still has no hash and hash it')
    ap.add_argument('--z-root', default='/mnt/z/Harvest')
    ap.add_argument('--hash-cache', default='data/z-hashes.db')
    ap.add_argument('--json-output', action='store_true')
    a = ap.parse_args()

    files = read_listing(a.listing)
    recs, statuses = read_progress()
    catalog = read_catalog(a.archive_db)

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
            cat = catalog.get(key)
            if cat and cat[2] == size:
                c['from_catalog'] += 1
                rows.append((rel, label, size, f'[{label}] {cat[0]}', cat[1], None, 'catalog'))
                continue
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
    hash_stats = None
    if a.hash_missing:
        hashed, reused, failed = hash_missing(rows, a.z_root, a.hash_cache, a.json_output)
        hash_stats = {'hashed_now': hashed, 'reused': reused, 'failed': failed}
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
           'recorded_but_not_on_disk': dict(gone), 'db': a.db,
           'without_hash': sum(1 for r in rows if not r[4]), 'hash_missing': hash_stats}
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
    print(f"files on Z still without a hash: {out['without_hash']:,}")
    if hash_stats:
        print(f"hashed on Z now: {hash_stats['hashed_now']:,}; reused: {hash_stats['reused']:,}; "
              f"could not read: {len(hash_stats['failed'])}")
        for rel, why in hash_stats['failed'][:20]:
            print(f"  UNREADABLE {rel}: {why}")


if __name__ == '__main__':
    main()
