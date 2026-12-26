#!/usr/bin/env python3
r"""
Harvest reconcile: does Z:\Harvest hold what the plans said it would?

Run after every harvest, and on demand. For each drive label it reads every manifest
(harvest-<LABEL>.jsonl and its supplements harvest-<LABEL>-*.jsonl) and every progress
file, and checks each planned file against a listing of what is on the archive disk:

  copy        the file is at its destination at the planned size; or its hash is on Z
              somewhere else; or it was recorded 'covered' and the covering file is there
  skip:dupe   the twin is on Z: by hash, or at the dupe_of path at the same size

Two kinds of unsettled row are not exceptions:

  zero-filled  the planned file's hash is that of all-zero bytes (a cloud placeholder);
               there was never anything to keep (SVNK: 11,512 such copies deleted from Z)
  accepted     a rule in Harvester/configs/reconcile-accepted.json covers it: Steve has
               ruled that this file stays behind. Each rule names label, problem, a
               src_glob, the reason and when it was decided. Accepted rows stay in the
               exceptions file, marked, and are counted apart.

A source file that appears in several manifests (a drive planned twice) is settled if
any of its rows is settled. Everything else is an exception, written by name to
<harvester>/reconcile/reconcile-<LABEL>.jsonl with the reason and the last copy error.
Nothing on Z or on a source drive is written or read; only the listing is.

"On Z by hash" uses recorded hashes (progress 'done' rows, the catalog, and the hashes
harvest_ledger.py --hash-missing read from Z) of files the listing shows at the recorded
size. It does not re-read file content.

Usage:
    python3 python/harvest_reconcile.py                 # every label, fresh listing of Z:\Harvest
    python3 python/harvest_reconcile.py --label DTJX
    python3 python/harvest_reconcile.py --listing <robocopy listing> --json-output

Exit code: 0 no exceptions, 1 exceptions found, 2 could not run.
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harvest_plan as hp  # noqa: E402

LISTING_LINE = re.compile(r'^\s*(\d+)\s+[A-Za-z]:\\Harvest\\(.+)$')
HARVEST_WIN = 'Z:\\Harvest'
HARVESTER_WIN = hp.HARVESTER_ROOT_WIN

# Outcomes that settle a planned file, best first.
SETTLED = ('at-destination', 'on-z-by-hash', 'covered', 'twin-on-z-by-hash', 'twin-on-z-by-path')
# Unsettled, but not a problem: nothing to keep, or ruled on (see the module docstring).
EXCUSED = ('zero-filled', 'accepted')
ACCEPTED_PATH = Path(__file__).resolve().parent.parent / 'Harvester' / 'configs' / 'reconcile-accepted.json'


def load_accepted(path: Path = ACCEPTED_PATH) -> list[dict]:
    """Rules for exceptions Steve has accepted. A rule without a reason is refused.

    A rule names its files by `src_glob`, or by `src_list`: a text file beside the rules
    file with one source path per line, for a ruling on a set no pattern describes.
    """
    if not path.exists():
        return []
    rules = json.loads(path.read_text(encoding='utf-8'))
    for r in rules:
        missing = [k for k in ('label', 'problem', 'reason', 'decided') if not r.get(k)]
        if not (r.get('src_glob') or r.get('src_list')):
            missing.append('src_glob or src_list')
        if missing:
            raise ValueError(f"{path}: rule {r} lacks {', '.join(missing)}")
        if r.get('src_list'):
            lines = (path.parent / r['src_list']).read_text(encoding='utf-8').splitlines()
            r['_srcs'] = {ln.strip().lower() for ln in lines if ln.strip()}
    return rules


def accepted_reason(rules: list[dict], label: str, problem: str, src: str) -> str | None:
    low = (src or '').lower()
    for r in rules:
        if r['label'] != label or r['problem'] != problem:
            continue
        if (r.get('src_glob') and fnmatch.fnmatchcase(low, r['src_glob'].lower())) \
                or low in r.get('_srcs', ()):
            return f"{r['reason']} ({r['decided']})"
    return None


def is_zero_filled(h: str | None, size: int) -> bool:
    return bool(h) and 0 < size <= hp.ZERO_CHECK_MAX and h == hp.zero_hash(size)


def rel_key(p: str | None) -> str | None:
    """'W:\\POCL\\a', 'Z:\\Harvest\\POCL\\a', '[DVRC] x/y' -> lower-case path under Z:\\Harvest."""
    if not p:
        return None
    m = re.match(r'^\[([^\]]+)\]\s*(.+)$', p)          # older dupe_of spelling: "[DVRC] Users/..."
    if m:
        p = f"{m.group(1)}\\{m.group(2)}"
    p = p.replace('/', '\\')
    if len(p) > 1 and p[1] == ':':
        p = p[2:]
    p = p.lstrip('\\')
    if p.lower().startswith('harvest\\'):
        p = p[8:]
    return p.lower()


def make_listing(out_win: str) -> None:
    """List every file under Z:\\Harvest with its size (robocopy /L copies nothing)."""
    cmd = (f"robocopy {HARVEST_WIN} C:\\__reconcile_no_such_folder__ /L /E /BYTES /NJH /NJS /NDL /NC "
           f"/FP /R:0 /W:0 /XJ /UNILOG:{out_win} | Out-Null")
    subprocess.run(['powershell.exe', '-NoProfile', '-Command', cmd], check=False, cwd='/mnt/c',
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def read_listing(path: str) -> dict[str, int]:
    on_z: dict[str, int] = {}
    with open(path, encoding='utf-16', errors='replace') as fh:
        for line in fh:
            m = LISTING_LINE.match(line.rstrip('\r\n'))
            if m:
                on_z[m.group(2).lower()] = int(m.group(1))
    return on_z


def read_progress(progress_dir: Path, on_z: dict[str, int]):
    """-> (hashes of files really on Z, last record per src)."""
    z_hashes: set[str] = set()
    last: dict[str, dict] = {}
    for pf in sorted(glob.glob(str(progress_dir / '*.progress.jsonl'))):
        with open(pf, encoding='utf-8-sig', errors='replace') as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                src = r.get('src')
                if not src:
                    continue
                # a later 'error' must not hide an earlier success for the same file
                if r.get('status') in ('done', 'covered') or src not in last \
                        or last[src].get('status') not in ('done', 'covered'):
                    last[src] = r
                h = hp.norm_hash(r.get('hash'))
                if h and r.get('status') == 'done':
                    k = rel_key(r.get('dst'))
                    if k in on_z and (r.get('bytes') is None or on_z[k] == r['bytes']):
                        z_hashes.add(h)
    return z_hashes, last


def add_catalog_hashes(db_path: str, on_z: dict[str, int], z_hashes: set[str]) -> None:
    """Drives harvested without a full progress file: catalog hash counts when the file is on Z."""
    if not os.path.exists(db_path):
        return
    db = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    for code, prefix in hp.CATALOG_CLAIM_DRIVES.items():
        rows = db.execute("""
            SELECT f.path, f.size_bytes, fh.hash_value FROM file_hashes fh
            JOIN files f ON fh.file_id = f.file_id
            JOIN scans s ON f.scan_id = s.scan_id
            JOIN drives d ON s.drive_id = d.drive_id
            WHERE d.drive_code = ? AND fh.hash_type = 'sha256'""", (code,))
        for path, size, hv in rows:
            k = f"{code}\\{prefix}{path}".replace('/', '\\').lower()
            if on_z.get(k) == size:
                h = hp.norm_hash(hv)
                if h:
                    z_hashes.add(h)
    db.close()


def add_hashed_on_z(cache_path: str, on_z: dict[str, int], z_hashes: set[str]) -> int:
    """Hashes harvest_ledger.py --hash-missing took by reading the files on Z; one counts
    while the listing still shows the file at the size it was hashed at."""
    if not os.path.exists(cache_path):
        return 0
    db = sqlite3.connect(f'file:{cache_path}?mode=ro', uri=True)
    n = 0
    for rel, size, h in db.execute('SELECT rel_path, size, sha256 FROM z_hashes'):
        if on_z.get(rel.lower()) == size and h:
            z_hashes.add(h)
            n += 1
    db.close()
    return n


def judge(rec: dict, on_z: dict[str, int], z_hashes: set[str], last: dict[str, dict]):
    """-> (outcome, detail) for one manifest row, or None when the row needs no check."""
    action = rec.get('action')
    size = rec.get('size') or 0
    h = hp.norm_hash(rec.get('hash'))
    if action == 'copy':
        if on_z.get(rel_key(rec.get('dst'))) == size:
            return 'at-destination', None
        if h and h in z_hashes:
            return 'on-z-by-hash', None
        p = last.get(rec.get('src')) or {}
        st = p.get('status')
        if st == 'covered' and on_z.get(rel_key(p.get('covered_by'))) == size:
            return 'covered', None
        if st == 'covered':
            return 'covered-but-cover-not-on-z', p.get('covered_by')
        if st == 'error':
            return 'copy-failed', (p.get('error') or '').strip()[:200]
        if st == 'done':
            return 'copied-then-gone', p.get('dst')
        return 'never-copied', None
    if action == 'skip:dupe':
        if h and h in z_hashes:
            return 'twin-on-z-by-hash', None
        if on_z.get(rel_key(rec.get('dupe_of'))) == size:
            return 'twin-on-z-by-path', None
        return 'dupe-without-twin', rec.get('dupe_of')
    if action == 'review:large':
        return 'held-for-review', None
    return None


def labels_from_manifests(manifest_dir: Path) -> dict[str, list[Path]]:
    known = sorted((p.stem for p in (Path(__file__).resolve().parent.parent / 'Harvester' / 'configs').glob('*.json')),
                   key=len, reverse=True)
    out: dict[str, list[Path]] = collections.defaultdict(list)
    for mf in sorted(manifest_dir.glob('harvest-*.jsonl')):
        stem = mf.stem[len('harvest-'):]
        label = next((k for k in known if stem == k or stem.startswith(k + '-')), stem.split('-')[0])
        out[label].append(mf)
    return out


def reconcile_label(label, manifests, on_z, z_hashes, last, out_dir: Path, accepted=()):
    best: dict[str, tuple] = {}      # src -> (outcome, detail, size, manifest, hash)
    for mf in manifests:
        with open(mf, encoding='utf-8-sig', errors='replace') as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                verdict = judge(rec, on_z, z_hashes, last)
                if verdict is None:
                    continue
                src = rec.get('src')
                prev = best.get(src)
                if prev and prev[0] in SETTLED:
                    continue
                if prev is None or verdict[0] in SETTLED:
                    best[src] = (verdict[0], verdict[1], rec.get('size') or 0, mf.name,
                                 hp.norm_hash(rec.get('hash')))
    counts = collections.Counter()
    nbytes = collections.Counter()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f'reconcile-{label}.jsonl'
    with open(out_path, 'w', encoding='utf-8') as w:
        for src, (outcome, detail, size, mname, h) in best.items():
            row = {'src': src, 'size': size, 'problem': outcome, 'detail': detail, 'manifest': mname}
            if outcome not in SETTLED:
                if outcome != 'held-for-review' and is_zero_filled(h, size):
                    outcome = 'zero-filled'
                else:
                    why = accepted_reason(accepted, label, outcome, src)
                    if why:
                        row['accepted'] = why
                        outcome = 'accepted'
            counts[outcome] += 1
            nbytes[outcome] += size
            if outcome not in SETTLED and outcome != 'zero-filled':
                w.write(json.dumps(row) + '\n')
    return counts, nbytes, out_path


def main() -> int:
    ap = argparse.ArgumentParser(description='Check Z:\\Harvest against the harvest plans')
    ap.add_argument('--label', action='append', help='drive label; repeat for several (default: all)')
    ap.add_argument('--listing', help='existing robocopy listing of Z:\\Harvest (default: make a fresh one)')
    ap.add_argument('--db', default=hp.DB_PATH)
    ap.add_argument('--hash-cache', default='data/z-hashes.db',
                    help='hashes read from Z by harvest_ledger.py --hash-missing')
    ap.add_argument('--json-output', action='store_true')
    args = ap.parse_args()

    root = hp.HARVESTER_ROOT_WSL
    listing = args.listing
    if not listing:
        name = f"listing-ZHarvest-{datetime.now():%Y%m%d-%H%M%S}.txt"
        (root / 'reconcile').mkdir(parents=True, exist_ok=True)
        listing = str(root / 'reconcile' / name)
        if not args.json_output:
            print(f"Listing {HARVEST_WIN} (a few minutes) ...", file=sys.stderr)
        make_listing(f"{HARVESTER_WIN}\\reconcile\\{name}")
    if not os.path.exists(listing):
        print(f"ERROR: no listing at {listing}; is Z: attached?", file=sys.stderr)
        return 2
    on_z = read_listing(listing)
    if not on_z:
        print(f"ERROR: listing {listing} names no files under {HARVEST_WIN}", file=sys.stderr)
        return 2

    z_hashes, last = read_progress(root / 'progress', on_z)
    add_catalog_hashes(args.db, on_z, z_hashes)
    add_hashed_on_z(args.hash_cache, on_z, z_hashes)
    by_label = labels_from_manifests(root / 'manifests')
    wanted = args.label or sorted(by_label)
    missing = [w for w in wanted if w not in by_label]
    if missing:
        print(f"ERROR: no manifest for {', '.join(missing)}", file=sys.stderr)
        return 2

    accepted = load_accepted()
    report = {'listing': listing, 'files_on_z': len(on_z), 'labels': {}}
    problems = 0
    for label in wanted:
        counts, nbytes, out_path = reconcile_label(label, by_label[label], on_z, z_hashes, last,
                                                   root / 'reconcile', accepted)
        bad = {k: {'files': counts[k], 'bytes': nbytes[k]} for k in counts if k not in SETTLED + EXCUSED}
        problems += sum(v['files'] for k, v in bad.items() if k != 'held-for-review')
        report['labels'][label] = {
            'settled': {'files': sum(counts[k] for k in SETTLED), 'bytes': sum(nbytes[k] for k in SETTLED)},
            'excused': {k: {'files': counts[k], 'bytes': nbytes[k]} for k in EXCUSED if counts[k]},
            'exceptions': bad, 'exceptions_file': str(out_path)}

    if args.json_output:
        json.dump(report, sys.stdout)
        print()
    else:
        print(f"{len(on_z):,} files on Z (listing {listing})\n")
        print(f"{'label':8}{'settled':>10}{'GB':>9}   exceptions")
        for label, r in report['labels'].items():
            ex = ', '.join(f"{k} {v['files']:,} ({v['bytes']/1e9:.2f} GB)"
                           for k, v in sorted(r['exceptions'].items(), key=lambda kv: -kv[1]['bytes']))
            exc = ', '.join(f"{k} {v['files']:,} ({v['bytes']/1e9:.2f} GB)" for k, v in r['excused'].items())
            print(f"{label:8}{r['settled']['files']:>10,}{r['settled']['bytes']/1e9:>9.1f}   {ex or 'none'}"
                  + (f"   [not counted: {exc}]" if exc else ''))
        print(f"\nException lists: {root / 'reconcile'}/reconcile-<LABEL>.jsonl")
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
