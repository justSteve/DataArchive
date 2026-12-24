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
import functools
import hashlib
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


# ── Protected content ─────────────────────────────────────────────────────────
# Files whose TYPE marks them as irreplaceable personal data. A drive config decides
# which folders are worth copying; it must never be the reason one of these is left
# behind. DTJX 2026-05: the 3.57 GB steve@ttstrain.com.ost sat under an excluded
# AppData and was skip:path, unnoticed among 288,404 others (da-rbn).
# A protected file outside the config's folders is still copied ("rescued"); one at
# or over the review size is not copied but listed as review:large for Steve to rule on.
PROTECTED_EXT = {
    # mail stores
    '.ost', '.pst', '.nst', '.mbox', '.mbx', '.dbx', '.nsf', '.olm', '.pab', '.wab',
    # databases and their backups
    '.mdf', '.ndf', '.ldf', '.bak', '.bacpac', '.mdb', '.accdb',
    # disk and backup images
    '.vhd', '.vhdx', '.vmdk', '.vdi', '.tib', '.gho',
    # keys, password vaults, finance, notebooks
    '.kdbx', '.pfx', '.p12', '.ppk', '.qdf', '.qbw', '.qbb', '.one',
}
# Even a protected type is not rescued from these top-level folders (OS-owned content).
PROTECTED_NEVER_PATHS = {
    'windows', '$recycle.bin', 'system volume information', '$windows.~bt',
    '$windows.~ws', '$winreagent', 'recovery', 'esd', 'config.msi', 'boot',
}
# SQL Server's own databases, present on every install.
PROTECTED_IGNORE_NAMES = {
    'master.mdf', 'mastlog.ldf', 'model.mdf', 'modellog.ldf', 'msdbdata.mdf',
    'msdblog.ldf', 'tempdb.mdf', 'templog.ldf', 'mssqlsystemresource.mdf',
    'mssqlsystemresource.ldf', 'model_msdbdata.mdf', 'model_msdblog.ldf',
    'model_replicatedmaster.mdf', 'model_replicatedmaster.ldf',
}
# Protected extensions worn by things that are not personal data: trace logs renamed
# .bak, Docker's stock Windows base layers.
PROTECTED_NOISE_SUFFIXES = ('.etl.bak', '.log.bak', '.txt.bak', '.xml.bak', '.json.bak', '.config.bak')
PROTECTED_NOISE_FOLDERS = ('/docker/windowsfilter/', '/package cache/', '/winsxs/')
PROTECTED_REVIEW_GB = 20   # config key protected_review_gb overrides
TOP_SKIPPED = 15           # largest skipped files printed with every plan


def is_protected(norm_path, ext_lower):
    """True when a file's type means its folder alone must not get it skipped."""
    if ext_lower not in PROTECTED_EXT:
        return False
    parts = norm_path.split('/')
    if parts[0].lower() in PROTECTED_NEVER_PATHS:
        return False
    name = parts[-1].lower()
    if name in PROTECTED_IGNORE_NAMES or name.startswith('tempdb'):
        return False
    if name.endswith(PROTECTED_NOISE_SUFFIXES):
        return False
    low = '/' + norm_path.lower()
    if any(folder in low for folder in PROTECTED_NOISE_FOLDERS):
        return False
    return True


# ── Photos and videos ─────────────────────────────────────────────────────────
# Pictures are what the archive is for (Steve, 2026-11-27), so a camera file is not left
# behind for the folder it sits in either. Sizes come from the 2026-12-24 look at every
# photo and video the plans had skipped by path with no twin on Z: 62,000 of 64,000 photos
# were under 100 KB (icons, web art, thumbnails); what is left above these floors is a few
# hundred files a drive. Raw and phone formats are taken at any size.
CAMERA_EXT = {'.cr2', '.cr3', '.nef', '.arw', '.dng', '.orf', '.rw2', '.raf', '.heic', '.heif'}
PHOTO_EXT = {'.jpg', '.jpeg', '.tif', '.tiff', '.png', '.bmp', '.psd'}
VIDEO_EXT = {'.mp4', '.mov', '.avi', '.mts', '.m2ts', '.wmv', '.mpg', '.mpeg', '.3gp', '.m4v',
             '.mkv', '.vob', '.asf'}
PHOTO_MIN_BYTES = 500 * 1024
VIDEO_MIN_BYTES = 2 * 1024 * 1024
# Store apps, editor extensions and packages ship large pictures and clips of their own.
MEDIA_NOISE_FOLDERS = ('/windowsapps/', '/appdata/local/packages/', '/extensions/',
                       '/node_modules/', '/package cache/', '/winsxs/')


def is_personal_media(norm_path, ext_lower, size_bytes):
    """True for a photo or video big enough to be someone's own, outside app folders."""
    if ext_lower in CAMERA_EXT:
        pass
    elif ext_lower in PHOTO_EXT:
        if size_bytes < PHOTO_MIN_BYTES:
            return False
    elif ext_lower in VIDEO_EXT:
        if size_bytes < VIDEO_MIN_BYTES:
            return False
    else:
        return False
    if norm_path.split('/')[0].lower() in PROTECTED_NEVER_PATHS:
        return False
    low = '/' + norm_path.lower()
    return not any(folder in low for folder in MEDIA_NOISE_FOLDERS)


# ── Low-value folders ─────────────────────────────────────────────────────────
# The scanners catalog these since 2026-12-24 (before, they dropped them unseen). Leaving
# them out is decided here and written to the manifest as skip:lowvalue, with the folder
# name in low_dir. A config can take one back with "keep_dir_names": [".git"].
LOW_VALUE_ANYWHERE = {'node_modules', '__pycache__', '.git', '.svn', 'venv', '.venv',
                      '$recycle.bin', '.trash'}
# Only inside an application-data tree: C:\Temp or a Logs folder among documents is someone's
# own and follows the config's include rules like any other folder.
LOW_VALUE_IN_APP = {'cache', 'temp', 'tmp', 'logs', 'cache2', 'code cache', 'gpucache',
                    'application cache', 'media cache', 'inetcache'}
APP_ROOTS = {'appdata', 'programdata', 'program files', 'program files (x86)'}


def low_value_dir(norm_path, keep=frozenset()):
    """Name of the low-value folder a file sits in, or None."""
    in_app = False
    for part in norm_path.split('/')[:-1]:
        p = part.lower()
        if p in keep:
            continue
        if p in LOW_VALUE_ANYWHERE:
            return p
        if in_app and p in LOW_VALUE_IN_APP:   # by name: Outlook's RoamCache is not a cache
            return p
        if p in APP_ROOTS:
            in_app = True
    return None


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
# and the verify root confirms each twin on disk. Value: the folder their catalog paths sit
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




ZERO_CHECK_MAX = 4 * 1073741824  # hashing zeros above this costs more than it saves


@functools.lru_cache(maxsize=None)
def zero_hash(size):
    """sha256 of `size` zero bytes. A file whose catalog hash equals this has no content:
    OneDrive placeholders on SVNK were stored on disk as all zeros (16,445 files, 34.9 GB).
    Copying them only puts empty files on Z. [da-83a]"""
    h = hashlib.sha256()
    chunk = bytes(min(size, 1 << 20))
    left = size
    while left:
        n = min(left, len(chunk))
        h.update(chunk[:n])
        left -= n
    return h.hexdigest()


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
    parser.add_argument('--staging', default='Z:\\Harvest', help='Archive folder the copies land in')
    parser.add_argument('--verify-root', default='/mnt/z',
                        help='the archive disk as WSL sees it. Always used: a file is skipped as a '
                             'duplicate only when its twin is on that disk at the same size; otherwise '
                             'it is copied and marked dupe_unverified. The plan refuses to run when '
                             '<verify-root>/Harvest is not there (2026-12-24: 3,600 files had been '
                             'skipped as duplicates of copies that were never on Z; da-rnq)')
    parser.add_argument('--rescue-only', action='store_true',
                        help='for a drive already harvested: leave harvest-<LABEL>.jsonl alone and '
                             'write harvest-<LABEL>-rescue.jsonl holding only the protected-type '
                             'files, photos and videos the folder rules skip (see PROTECTED_EXT, '
                             'is_personal_media)')
    parser.add_argument('--suffix', default=None,
                        help='write harvest-<LABEL>-<suffix>.jsonl instead of harvest-<LABEL>.jsonl: '
                             'a supplemental plan (e.g. after a rescan) that leaves the original alone')
    args = parser.parse_args()

    if not os.path.isdir(os.path.join(args.verify_root, 'Harvest')):
        print(f"ERROR: {args.verify_root}/Harvest is not there. The archive disk must be mounted: "
              f"a duplicate is only skipped when its twin is seen on it. "
              f"(sudo mount -t drvfs Z: /mnt/z, or pass --verify-root)")
        sys.exit(2)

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
    keep_dir_names = frozenset(d.lower() for d in config.get('keep_dir_names', []))

    staging_root = f"{args.staging}\\{label}"
    review_bytes = int(float(config.get('protected_review_gb', PROTECTED_REVIEW_GB)) * 1073741824)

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
    # Tera1A, NASR): pre-claim their catalog hashes. A claim is only a pointer to where
    # the twin should be; each one is checked on the archive disk before a skip.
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
    suffix = args.suffix or ("rescue" if args.rescue_only else None)
    manifest_name = f"harvest-{label}-{suffix}.jsonl" if suffix else f"harvest-{label}.jsonl"
    manifest_path = HARVESTER_ROOT_WSL / "manifests" / manifest_name
    stats = defaultdict(int)
    stats['total_copy_bytes'] = 0
    skipped_big = []     # (size, action, src) for every path/ext skip; top N printed
    low_dirs = defaultdict(lambda: [0, 0])   # low-value folder name -> [files, bytes]
    review = []          # (size, src) protected files held for a decision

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
                if not args.rescue_only:
                    mf.write(json.dumps(rec) + '\n')
                continue

            # Zero-filled: has a size but every byte is zero (cloud placeholders)
            if h and size_bytes <= ZERO_CHECK_MAX and h == zero_hash(size_bytes):
                rec["action"] = "skip:zero-filled"
                rec["dst"] = None
                stats['skip:zero-filled'] += 1
                if not args.rescue_only:
                    mf.write(json.dumps(rec) + '\n')
                continue

            # Excluded extension
            if ext_lower in exclude_ext:
                rec["action"] = "skip:ext"
                rec["dst"] = None
                stats['skip:ext'] += 1
                skipped_big.append((size_bytes, "skip:ext", src))
                if not args.rescue_only:
                    mf.write(json.dumps(rec) + '\n')
                continue

            # Inclusion logic
            if includes:
                # Check root-level extension includes
                is_root_file = '/' not in norm_path and '\\' not in path
                root_ext_match = is_root_file and ext_lower in include_root_ext
                path_skip = not root_ext_match and not path_matches_include(norm_path, includes)
            else:
                # No include list — use exclude paths
                path_skip = path_matches_exclude(norm_path, exclude_paths)

            low_dir = low_value_dir(norm_path, keep_dir_names)

            rescued = False
            if path_skip or low_dir:
                # the folder rules do not get to drop these
                if is_protected(norm_path, ext_lower):
                    rescued = True
                    rec["rescued"] = "protected-type"
                elif is_personal_media(norm_path, ext_lower, size_bytes):
                    rescued = True
                    rec["rescued"] = "media"
                else:
                    action = "skip:path" if path_skip else "skip:lowvalue"
                    rec["action"] = action
                    rec["dst"] = None
                    if action == "skip:lowvalue":
                        rec["low_dir"] = low_dir
                        low_dirs[low_dir][0] += 1
                        low_dirs[low_dir][1] += size_bytes
                    stats[action] += 1
                    skipped_big.append((size_bytes, action, src))
                    if not args.rescue_only:
                        mf.write(json.dumps(rec) + '\n')
                    continue
            elif args.rescue_only:
                continue                    # the drive's own manifest already covers it

            # Dedup
            if h and h in claimed:
                twin = claimed[h]
                verified = (h in claimed_this_run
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

            dst_path = f"{staging_root}\\{path.replace('/', chr(92))}"

            # Already brought over by an earlier run of this drive (same place, same size)?
            # Catches unhashed files, which the fingerprint check above cannot see.
            if _same_size(archive_path(dst_path, args.verify_root), size_bytes):
                rec["action"] = "skip:present"
                rec["dst"] = None
                stats['skip:present'] += 1
                if rescued or not args.rescue_only:
                    mf.write(json.dumps(rec) + '\n')
                continue

            if rescued:
                if size_bytes >= review_bytes:
                    rec["action"] = "review:large"
                    rec["dst"] = None
                    rec["would_dst"] = dst_path
                    stats['review:large'] += 1
                    stats['review_bytes'] += size_bytes
                    review.append((size_bytes, src))
                    mf.write(json.dumps(rec) + '\n')
                    continue
                stats['rescued'] += 1
                stats['rescued_bytes'] += size_bytes
                if rec["rescued"] == "media":
                    stats['rescued_media'] += 1

            # ── Copy ──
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
    print(f"  Windows: {HARVESTER_ROOT_WIN}\\manifests\\{manifest_name}")
    print(f"\nSummary:")
    print(f"  Copy:       {stats['copy']:>8} files  ({stats['total_copy_bytes']/1073741824:.1f} GB)")
    print(f"    of which shadow-flagged: {stats['shadow_flagged']:>6}  (name+size match on unhashed drives)")
    print(f"  Skip(ext):  {stats['skip:ext']:>8} files")
    print(f"  Skip(path): {stats['skip:path']:>8} files")
    print(f"  Skip(lowvalue): {stats['skip:lowvalue']:>4} files  (inside an included folder, in one of:)")
    for name, (n, b) in sorted(low_dirs.items(), key=lambda kv: -kv[1][1]):
        print(f"      {name:<16} {n:>8} files  {b/1073741824:8.2f} GB")
    print(f"  Skip(dupe): {stats['skip:dupe']:>8} files")
    print(f"    copied because the twin was not on the archive disk: {stats['dupe_unverified']:>6}")
    print(f"  Skip(zero): {stats['skip:zero']:>8} files")
    print(f"  Skip(zero-filled): {stats['skip:zero-filled']:>3} files  (every byte zero, e.g. cloud placeholders)")
    print(f"  Skip(present): {stats['skip:present']:>5} files  (same path and size already on the archive)")
    print(f"  Protected types outside the config's folders (mail, databases, images, keys, photos, videos):")
    print(f"    rescued into Copy:      {stats['rescued']:>6}  ({stats['rescued_bytes']/1073741824:.2f} GB), "
          f"{stats['rescued_media']} of them photos/videos")
    print(f"    held for review (>= {review_bytes/1073741824:.0f} GB each): {stats['review:large']:>4}  ({stats['review_bytes']/1073741824:.1f} GB)")
    not_files = ('total_copy_bytes', 'shadow_flagged', 'dupe_unverified', 'rescued',
                 'rescued_bytes', 'rescued_media', 'review_bytes')
    total = sum(v for k, v in stats.items() if k not in not_files)
    print(f"  Total:      {total:>8} files" + ("  (rescue-only: skips are counted, not written)" if args.rescue_only else ""))

    if review:
        print(f"\nHELD FOR REVIEW — not copied; say which to take:")
        for size, src in sorted(review, reverse=True):
            print(f"  {size/1073741824:8.1f} GB  {src}")
    if skipped_big:
        print(f"\nLargest files this plan leaves behind (look before running):")
        for size, action, src in sorted(skipped_big, reverse=True)[:TOP_SKIPPED]:
            print(f"  {size/1048576:10.1f} MB  {action:13}  {src}")

    print(f"\n── Execute in elevated PowerShell: ──")
    print(f'Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass')
    print(f'& "{WINDOWS_HOME_WIN}\\harvest-execute.ps1" -Manifest "{HARVESTER_ROOT_WIN}\\manifests\\{manifest_name}"')


if __name__ == '__main__':
    main()
