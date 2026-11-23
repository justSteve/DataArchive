#!/usr/bin/env python3
r"""
Harvest Plan Generator — Stage 1 of the harvest engine.

Queries archive.db for files on a scanned drive, applies inclusion/exclusion
filters and cross-drive deduplication, outputs a JSONL manifest for the
PowerShell executor.

Usage:
    python harvest_plan.py --config Harvester/configs/WWYY.json
    python harvest_plan.py --config Harvester/configs/Tera1A.json

Configs are authored source and live in the repo (Harvester/configs/).
Manifests and progress logs are runtime data with one copy, in the Windows
home C:\Tools\DataArchive\Harvester (WSL: /mnt/c/Tools/DataArchive/Harvester),
so the elevated Windows executor never reads a \\wsl.localhost path.
"""

import os
import sys
import json
import sqlite3
import argparse
import fnmatch
from pathlib import Path
from collections import defaultdict

# Harvest runtime data (manifests/, progress/, smart/): one copy, in the Windows home.
HARVESTER_ROOT_WSL = Path(os.environ.get("DA_HARVEST_DATA", "/mnt/c/Tools/DataArchive/Harvester"))
HARVESTER_ROOT_WIN = r"C:\Tools\DataArchive\Harvester"
WINDOWS_HOME_WIN = r"C:\Tools\DataArchive"   # deployed scripts (scripts/shell/deploy-to-windows.sh)
DB_PATH = "data/archive.db"

DEFAULT_EXCLUDE_EXT = {
    '.exe', '.dll', '.msi', '.msp', '.ocx', '.sys', '.drv',
    '.com', '.scr', '.cpl', '.iso', '.cab', '.cat'
}

DEFAULT_EXCLUDE_PATHS = [
    'Boot', '$RECYCLE.BIN', 'System Volume Information', 'Windows',
    'ProgramData', 'Program Files', 'Program Files (x86)',
    'Recovery', 'PerfLogs', 'Config.Msi'
]


def load_config(config_path):
    with open(config_path) as f:
        return json.load(f)


def load_shadow_index(db, current_label):
    # (basename, size) index over every catalog file that lacks a sha256 hash,
    # so 'copy' decisions can flag potential dupes on unhashed files for telemetry.
    # Hashed files are already covered by hash-based dedup.
    idx = defaultdict(set)
    query = """
        SELECT d.drive_code, f.path, f.size_bytes
        FROM files f
        JOIN scans s ON f.scan_id = s.scan_id
        JOIN drives d ON s.drive_id = d.drive_id
        LEFT JOIN file_hashes fh
          ON fh.file_id = f.file_id AND fh.hash_type = 'sha256'
        WHERE fh.file_id IS NULL
          AND f.size_bytes > 0
          AND d.drive_code != ?
    """
    for drive_code, path, size_bytes in db.execute(query, (current_label,)):
        basename = path.replace('\\', '/').rsplit('/', 1)[-1].lower()
        idx[(basename, size_bytes)].add(drive_code)
    return idx


def norm_hash(h):
    """One spelling for a fingerprint. The catalog and the progress files hold some
    upper-case (PowerShell's Get-FileHash: WWYY, Tera1A) and some 'sha256:'-prefixed."""
    if not h:
        return None
    h = h.strip().lower()
    return h[7:] if h.startswith("sha256:") else h


# Drives harvested without a progress file: their catalog stands in for the copy record,
# and --verify-root confirms each twin on disk. Value: the folder their catalog paths sit
# under inside Z:\Harvest\<code> (NASR was scanned at M:\OldNAS, copied to ...\NASR\OldNAS).
CATALOG_CLAIM_DRIVES = {"DVRC": "", "Tera1A": "", "NASR": "OldNAS\\"}


def archive_path(dst, z_root):
    """Where a claimed copy sits on the archive disk. Older harvests staged to W: or F:
    (W:\\DTJX\\...) before landing in Z:\\Harvest\\<code>; newer ones name Z: directly."""
    p = dst.replace("\\", "/")
    if len(p) > 1 and p[1] == ":":
        p = p[2:]
    p = p.lstrip("/")
    if p.lower().startswith("harvest/"):
        p = p[len("harvest/"):]
    return f"{z_root.rstrip('/')}/Harvest/{p}"


def _same_size(path, size):
    try:
        return os.path.getsize(path) == size
    except OSError:
        return False


def load_catalog_claims(db, code, prefix):
    """hash -> Z:\\Harvest\\<code>\\<prefix><path> for every sha256 the catalog holds for code."""
    claims = {}
    rows = db.execute("""
        SELECT fh.hash_value, f.path
        FROM file_hashes fh
        JOIN files f ON fh.file_id = f.file_id
        JOIN scans s ON f.scan_id = s.scan_id
        JOIN drives d ON s.drive_id = d.drive_id
        WHERE d.drive_code = ? AND fh.hash_type = 'sha256'
    """, (code,))
    for hash_value, path in rows:
        h = norm_hash(hash_value)
        if h:
            claims.setdefault(h, f"Z:\\Harvest\\{code}\\{prefix}{path.replace('/', chr(92))}")
    return claims


def load_claimed_hashes(progress_dir):
    """Load hashes already claimed by prior harvests."""
    claimed = {}  # hash -> destination path
    progress_dir = Path(progress_dir)
    if not progress_dir.exists():
        return claimed

    for pf in progress_dir.glob("harvest-*.progress.jsonl"):
        with open(pf) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    if rec.get("status") == "done" and rec.get("hash"):
                        claimed[norm_hash(rec["hash"])] = rec.get("dst", rec.get("src", ""))
                except json.JSONDecodeError:
                    continue
    return claimed




def normalize_path(p):
    """Normalize separators to forward slash for matching."""
    return p.replace('\\', '/')


def path_matches_include(path, includes):
    """Check if a normalized path matches any include rule."""
    parts = path.split('/')
    top = parts[0] if parts else ''

    for inc in includes:
        inc = normalize_path(inc)

        # Exact top-level folder match: "Code" matches "Code/anything"
        if '/' not in inc and '*' not in inc:
            if top.lower() == inc.lower():
                return True

        # Subfolder match: "Backups/restore" matches "Backups/restore/anything"
        elif '*' not in inc:
            if path.lower().startswith(inc.lower() + '/') or path.lower() == inc.lower():
                return True

        # Glob pattern: "Downloads/*.pdf"
        else:
            if fnmatch.fnmatch(path.lower(), inc.lower()):
                return True

    return False


def path_matches_exclude(path, excludes):
    """Check if a normalized path starts with any excluded prefix."""
    parts = path.split('/')
    top = parts[0] if parts else ''
    for exc in excludes:
        if top.lower() == normalize_path(exc).lower():
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description='Generate harvest manifest')
    parser.add_argument('--config', required=True, help='Path to drive config JSON')
    parser.add_argument('--db', default=DB_PATH, help='Database path')
    parser.add_argument('--staging', default='W:', help='Staging drive letter')
    parser.add_argument('--verify-root', default=None,
                        help='the archive disk as WSL sees it (/mnt/z): a file is skipped as a '
                             'duplicate only when its twin is there at the same size; otherwise '
                             'it is copied and marked dupe_unverified')
    args = parser.parse_args()

    config = load_config(args.config)
    label = config['label']
    drive_letter = config['drive_letter']
    # A folder backup (W:\X1-backup) is catalogued relative to the folder, not the drive root.
    source_root = config.get('source_root') or f"{drive_letter}:"
    scan_id = config.get('scan_id')

    includes = config.get('include', [])
    include_root_ext = set(e.lower() for e in config.get('include_root_ext', []))
    exclude_ext = set(e.lower() for e in config.get('exclude_ext', list(DEFAULT_EXCLUDE_EXT)))
    exclude_paths = config.get('exclude_paths', DEFAULT_EXCLUDE_PATHS)

    staging_root = f"{args.staging}\\{label}"

    # Find scan_id if not specified
    db = sqlite3.connect(args.db)
    if not scan_id:
        row = db.execute("""
            SELECT s.scan_id FROM scans s
            JOIN drives d ON s.drive_id = d.drive_id
            WHERE d.label = ? OR d.drive_code = ?
            ORDER BY s.scan_id DESC LIMIT 1
        """, (label, label)).fetchone()
        if not row:
            print(f"ERROR: No scan found for {label}")
            sys.exit(1)
        scan_id = row[0]

    print(f"Generating manifest for {label} (scan {scan_id})")

    # Load claimed hashes from prior harvests
    progress_dir = HARVESTER_ROOT_WSL / "progress"
    claimed = load_claimed_hashes(progress_dir)
    print(f"  {len(claimed)} hashes claimed by prior harvests")

    # Drives whose catalog stands in for a progress file (DVRC, the canonical C: capture —
    # its 2026-04 progress log was recovered on 2026-11-23 and is now read too — and
    # Tera1A, NASR): pre-claim their catalog hashes. Without --verify-root these are
    # trusted as before; with it, each twin is checked on disk before a skip.
    for code, prefix in CATALOG_CLAIM_DRIVES.items():
        if code == label:
            continue
        pre_claimed = 0
        for h, z_path in load_catalog_claims(db, code, prefix).items():
            if h not in claimed:
                claimed[h] = z_path
                pre_claimed += 1
        print(f"  {code}: {pre_claimed} new pre-claims from the catalog")

    # Load file hashes for this scan
    file_hashes = {}
    for file_id, hash_value in db.execute(
        "SELECT file_id, hash_value FROM file_hashes WHERE scan_id = ? AND hash_type = 'sha256'",
        (scan_id,)
    ):
        file_hashes[file_id] = norm_hash(hash_value)
    claimed_this_run = set()   # copies planned in this manifest; not on disk yet, trusted

    print(f"  {len(file_hashes)} files have hashes")

    # Shadow-dupe index: (name,size) over every unhashed file in the catalog — weak
    # signal, telemetry only. Lets us detect if skipping older unhashed drives is
    # causing significant over-copy.
    shadow_idx = load_shadow_index(db, label)
    shadow_drives = sorted(set().union(*shadow_idx.values())) if shadow_idx else []
    print(f"  shadow index: {len(shadow_idx)} (name,size) keys across drives {shadow_drives}")

    # Query all files
    files = db.execute(
        "SELECT file_id, path, size_bytes, extension FROM files WHERE scan_id = ?",
        (scan_id,)
    ).fetchall()

    print(f"  {len(files)} total files in scan")

    # Build manifest
    manifest_path = HARVESTER_ROOT_WSL / "manifests" / f"harvest-{label}.jsonl"
    stats = defaultdict(int)
    stats['total_copy_bytes'] = 0

    with open(manifest_path, 'w') as mf:
        for file_id, path, size_bytes, ext in files:
            norm_path = normalize_path(path)
            ext_lower = (ext or '').lower()

            # Build record
            src = f"{source_root}\\{path.replace('/', chr(92))}"
            rec = {"src": src, "size": size_bytes or 0}

            # Check hash
            h = file_hashes.get(file_id)
            if h:
                rec["hash"] = h

            # --- Filters ---

            # Zero-byte
            if not size_bytes or size_bytes == 0:
                rec["action"] = "skip:zero"
                rec["dst"] = None
                stats['skip:zero'] += 1
                mf.write(json.dumps(rec) + '\n')
                continue

            # Excluded extension
            if ext_lower in exclude_ext:
                rec["action"] = "skip:ext"
                rec["dst"] = None
                stats['skip:ext'] += 1
                mf.write(json.dumps(rec) + '\n')
                continue

            # Inclusion logic
            if includes:
                # Check root-level extension includes
                is_root_file = '/' not in norm_path and '\\' not in path
                root_ext_match = is_root_file and ext_lower in include_root_ext

                if not root_ext_match and not path_matches_include(norm_path, includes):
                    rec["action"] = "skip:path"
                    rec["dst"] = None
                    stats['skip:path'] += 1
                    mf.write(json.dumps(rec) + '\n')
                    continue
            else:
                # No include list — use exclude paths
                if path_matches_exclude(norm_path, exclude_paths):
                    rec["action"] = "skip:path"
                    rec["dst"] = None
                    stats['skip:path'] += 1
                    mf.write(json.dumps(rec) + '\n')
                    continue

            # Dedup
            if h and h in claimed:
                twin = claimed[h]
                verified = (args.verify_root is None or h in claimed_this_run
                            or _same_size(archive_path(twin, args.verify_root), size_bytes))
                if verified:
                    rec["action"] = "skip:dupe"
                    rec["dst"] = None
                    rec["dupe_of"] = twin
                    stats['skip:dupe'] += 1
                    mf.write(json.dumps(rec) + '\n')
                    continue
                rec["dupe_unverified"] = twin   # the catalog says archived; the disk disagrees
                stats['dupe_unverified'] += 1

            # ── Copy ──
            dst_path = f"{staging_root}\\{path.replace('/', chr(92))}"
            rec["action"] = "copy"
            rec["dst"] = dst_path
            stats['copy'] += 1
            stats['total_copy_bytes'] += size_bytes or 0

            basename = norm_path.rsplit('/', 1)[-1].lower()
            shadows = shadow_idx.get((basename, size_bytes))
            if shadows:
                rec["shadow_candidates"] = sorted(shadows)
                stats['shadow_flagged'] += 1

            # Claim the hash
            if h:
                claimed[h] = dst_path
                claimed_this_run.add(h)

            mf.write(json.dumps(rec) + '\n')

    db.close()

    # Summary
    print(f"\nManifest: {manifest_path}")
    print(f"  Windows: {HARVESTER_ROOT_WIN}\\manifests\\harvest-{label}.jsonl")
    print(f"\nSummary:")
    print(f"  Copy:       {stats['copy']:>8} files  ({stats['total_copy_bytes']/1073741824:.1f} GB)")
    print(f"    of which shadow-flagged: {stats['shadow_flagged']:>6}  (name+size match on unhashed drives)")
    print(f"  Skip(ext):  {stats['skip:ext']:>8} files")
    print(f"  Skip(path): {stats['skip:path']:>8} files")
    print(f"  Skip(dupe): {stats['skip:dupe']:>8} files")
    print(f"    copied because the twin was not on the archive disk: {stats['dupe_unverified']:>6}")
    print(f"  Skip(zero): {stats['skip:zero']:>8} files")
    total = sum(v for k, v in stats.items() if k not in ('total_copy_bytes', 'shadow_flagged', 'dupe_unverified'))
    print(f"  Total:      {total:>8} files")

    print(f"\n── Execute in elevated PowerShell: ──")
    print(f'Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass')
    print(f'& "{WINDOWS_HOME_WIN}\\harvest-execute.ps1" -Manifest "{HARVESTER_ROOT_WIN}\\manifests\\harvest-{label}.jsonl"')


if __name__ == '__main__':
    main()
