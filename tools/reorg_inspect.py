#!/usr/bin/env python3
"""Verdicts for the reorg move map on files a folder rule cannot settle [da-plp].

Steve's rulings of 2026-12-26:
  * Downloads: only media is kept. Program files are never retained. A file that cannot
    be told apart is opened (archive listing, first bytes); if that does not settle it,
    its path is surfaced for him.
  * Containers (archives, disk images, backup sets) are not kept in the archive: each is
    harvested (its contents filed), then the container goes.

Reads the ledger and the rules (to learn where each file is headed), opens archives on Z
read-only, and writes Harvester/configs/reorg-verdicts.jsonl for python/reorg_plan.py:
    {"path": <under Z:\\Harvest>, "out": keep|drop|unpack|review, "why": <heading>}
Nothing on Z is changed.

    python3 tools/reorg_inspect.py [--root /mnt/z/Harvest] [--out <verdicts.jsonl>]
"""
import argparse
import collections
import json
import os
import sqlite3
import sys
import tarfile
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'python'))
import reorg_plan as rp  # noqa: E402

VIDEO = {'mp4', 'mov', 'avi', 'wmv', 'mpg', 'mpeg', 'divx', 'm4v', 'flv', 'mkv', 'webm', '3gp', 'mts', 'vob'}
AUDIO = {'mp3', 'wma', 'm4a', 'wav', 'flac', 'aac', 'ogg', 'm4b'}
PHOTO = {'jpg', 'jpeg', 'png', 'gif', 'bmp', 'tif', 'tiff', 'heic', 'cr2', 'nef', 'dng', 'raw', 'psd', 'webp'}
MEDIA = VIDEO | AUDIO | PHOTO
PROGRAM = {'exe', 'msi', 'msix', 'msp', 'appimage', 'dll', 'so', 'sys', 'inf', 'cat', 'cab', 'pak', 'vsix',
           'application', 'deb', 'rpm', 'apk', 'jar', 'bin', 'ocx', 'drv', 'lnk', 'crdownload', 'chm', 'com',
           'scr', 'cpl', 'node', 'pyd', 'manifest', 'nupkg'}
ARCHIVE = {'zip', 'rar', '7z', 'tar', 'gz', 'tgz', 'bz2'}
IMAGE = {'iso', 'vhd', 'vhdx', 'vmdk', 'pbf', 'pfi', 'tib', 'gho', 'wim', 'esd', 'bkf', 'v2i', 'dmg', 'nrg'}
# what the harvest planner protects wherever it sits: never dropped without Steve seeing it
GUARDED = {'pem', 'p12', 'pfx', 'key', 'ppk', 'kdbx', 'asc', 'publishsettings', 'bacpac', 'bak', 'mdf',
           'ldf', 'db', 'sqlite', 'mdb', 'accdb', 'pst', 'ost', 'mbox', 'ofx', 'qfx', 'qdf', 'qbw', 'one'}
KEYS = {'pem', 'p12', 'pfx', 'key', 'ppk', 'kdbx', 'asc', 'publishsettings'}
# folders whose archives are part of a code tree, not containers to open
CODE_TOPS = ('Code\\', 'Career\\TTSTrain\\Code\\', 'Career\\TTSTrain\\Web sites\\')
INSTALLER_ISO = ('en_windows', 'en_sql_server', 'en_visual_studio', 'en_office', 'ubuntu', 'debian', 'win10', 'windows')

W_PROGRAM = 'Downloads: program files'
W_OTHER = 'Downloads: documents and other files that are not media'
W_ASSET = 'Downloads: pictures and sounds that belong to a program or a saved web page'
W_GUARDED = 'Downloads: keys, database exports and financial files (not media, but never dropped unseen)'
W_UNKNOWN = 'Could not tell what this is'
W_ARC_MEDIA = 'Archive holding photos, video or music'
W_ARC_PERSONAL = 'Archive holding documents or other personal files'
W_ARC_PROGRAM = 'Archive holding only programs, drivers or code'
W_ARC_NOMEDIA_DL = 'Downloads: archive with no media inside'
W_ARC_BAD = 'Archive that could not be opened'
W_IMG_INSTALL = 'Installer disc image'
W_IMG = 'Disk image or backup set'


def ext_of(name):
    base = name.replace('/', '\\').rsplit('\\', 1)[-1]
    return base.rsplit('.', 1)[-1].lower() if '.' in base else ''


def is_personal_media(name, size):
    """Same thresholds as the harvest planner: any video from 2 MB, photo from 500 KB, raw at any size."""
    e = ext_of(name)
    if e in VIDEO:
        return size >= 2_000_000
    if e in AUDIO:
        return size >= 500_000
    if e in ('heic', 'cr2', 'nef', 'dng', 'raw'):
        return True
    return e in PHOTO and size >= 500_000


def sniff(head):
    """First bytes -> 'media' | 'program' | 'archive' | 'document' | 'text' | None."""
    if head[:3] == b'\xff\xd8\xff' or head[:8] == b'\x89PNG\r\n\x1a\n' or head[:4] in (b'GIF8', b'OggS', b'fLaC') \
            or head[:3] in (b'ID3', b'FLV') or head[:2] in (b'\xff\xfb', b'\xff\xf3') \
            or head[4:8] == b'ftyp' or head[:4] in (b'\x1aE\xdf\xa3', b'0&\xb2u', b'\x00\x00\x01\xba', b'\x00\x00\x01\xb3') \
            or (head[:4] == b'RIFF' and head[8:12] in (b'AVI ', b'WAVE', b'WEBP')):
        return 'media'
    if head[:2] == b'MZ' or head[:4] == b'\x7fELF':
        return 'program'
    if head[:4] in (b'PK\x03\x04', b'Rar!') or head[:6] == b"7z\xbc\xaf'\x1c" or head[:2] == b'\x1f\x8b':
        return 'archive'
    if head[:5] == b'%PDF-' or head[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
        return 'document'
    if head and all(b in b'\t\n\r' or 32 <= b < 127 for b in head):
        return 'text'
    return None


def archive_verdict(members, downloads):
    """members: [(name, size)] -> (out, why). What the archive holds decides."""
    total = sum(s for _, s in members) or 1
    media = [(n, s) for n, s in members if is_personal_media(n, s)]
    media_bytes = sum(s for _, s in media)
    if media_bytes >= 0.10 * total or len(media) >= 20:
        return 'unpack', W_ARC_MEDIA
    guarded = [(n, s) for n, s in members if ext_of(n) in GUARDED and not n.lower().endswith('thumbs.db')]
    if guarded and not downloads:
        return 'unpack', W_ARC_PERSONAL
    # in Downloads a course or sample zip often carries a small sample database: only a key,
    # or guarded files that make up a real share of the archive, send it to Steve
    if guarded and (any(ext_of(n) in KEYS for n, _ in guarded) or sum(s for _, s in guarded) >= 0.2 * total):
        return 'review', W_GUARDED
    if downloads:
        return 'drop', W_ARC_NOMEDIA_DL
    prog = sum(s for n, s in members if ext_of(n) in PROGRAM)
    docs = sum(1 for n, _ in members if ext_of(n) in ('doc', 'docx', 'xls', 'xlsx', 'xlsm', 'ppt', 'pptx',
                                                      'pdf', 'rtf', 'pub', 'vsd', 'msg', 'eml', 'txt', 'csv'))
    if prog >= 0.5 * total and not docs:
        return 'drop', W_ARC_PROGRAM
    return 'unpack', W_ARC_PERSONAL


def downloads_verdict(below, size, siblings_have_program, head_reader):
    """A file headed for Downloads. below: its path under the Downloads folder."""
    e = ext_of(below)
    sub = below.split('\\')[0] if '\\' in below else ''
    if e in VIDEO or e in AUDIO or e in PHOTO:
        if sub and (siblings_have_program or sub.lower().endswith('_files')):
            return 'drop', W_ASSET
        return 'keep', 'media'
    if below.lower().endswith('thumbs.db'):
        return 'drop', W_OTHER
    if e in GUARDED:
        return 'review', W_GUARDED
    if e in PROGRAM:
        return 'drop', W_PROGRAM
    if e in ('', 'tmp', 'dat', 'download', 'part', 'file'):
        if sub and siblings_have_program:
            return 'drop', W_PROGRAM
        kind = sniff(head_reader())
        if kind == 'media':
            return 'review', 'Downloads: looks like media under a name that does not say so'
        if kind == 'program':
            return 'drop', W_PROGRAM
        if kind in ('document', 'text'):
            return 'drop', W_OTHER
        return 'review', W_UNKNOWN
    return 'drop', W_OTHER


def zip_members(path):
    with zipfile.ZipFile(path) as z:
        return [(i.filename, i.file_size) for i in z.infolist() if not i.is_dir()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default='/mnt/z/Harvest')
    ap.add_argument('--rules', default='Harvester/configs/reorg-rules.json')
    ap.add_argument('--ledger', default='data/harvest-ledger.db')
    ap.add_argument('--out', default='Harvester/configs/reorg-verdicts.jsonl')
    args = ap.parse_args()

    rules = rp.load_rules(args.rules)
    con = sqlite3.connect(f'file:{args.ledger}?mode=ro', uri=True)
    rows = con.execute('select rel_path, label, size from ledger').fetchall()
    con.close()

    def on_z(rel):
        return os.path.join(args.root, rel.replace('\\', '/'))

    headed = []
    prog_subs = set()        # (downloads folder, first subfolder) that hold program files
    for rel, label, size in rows:
        rule, dest = rp.classify(rel, label, rules)
        if rule is not None and (rule['stay'] or rule['out']):
            continue
        headed.append((rel, size, dest))
        if dest.startswith('Downloads\\'):
            parts = dest.split('\\')
            if len(parts) > 3 and ext_of(rel) in PROGRAM | {'js', 'json', 'html', 'css'}:
                prog_subs.add((parts[1].lower(), parts[2].lower()))

    out, tally = [], collections.Counter()
    for rel, size, dest in headed:
        e = ext_of(rel)
        downloads = dest.startswith('Downloads\\')
        verdict = None
        if e in ARCHIVE or e in IMAGE:
            if dest.startswith(CODE_TOPS) or (dest.startswith(rp.UNSORTED) and size < 20_000_000):
                continue
            if e in IMAGE:
                low = rel.rsplit('\\', 1)[-1].lower()
                verdict = ('drop', W_IMG_INSTALL) if e == 'iso' and low.startswith(INSTALLER_ISO) else ('unpack', W_IMG)
            elif e == 'zip':
                try:
                    verdict = archive_verdict(zip_members(on_z(rel)), downloads)
                except (OSError, zipfile.BadZipFile, NotImplementedError) as err:
                    verdict = ('review', f'{W_ARC_BAD} ({type(err).__name__})')
            elif e in ('tar', 'tgz') or rel.lower().endswith(('.tar.gz', '.tar.bz2')):
                try:
                    with tarfile.open(on_z(rel)) as t:
                        verdict = archive_verdict([(m.name, m.size) for m in t if m.isfile()], downloads)
                except (OSError, tarfile.TarError) as err:
                    verdict = ('review', f'{W_ARC_BAD} ({type(err).__name__})')
            elif e in ('gz', 'bz2'):
                continue        # one compressed file, not a container
            else:
                verdict = ('review', f'{W_ARC_BAD} (.{e}: no reader here)')
        elif downloads:
            parts = dest.split('\\')
            below = '\\'.join(parts[2:])
            has_prog = len(parts) > 3 and (parts[1].lower(), parts[2].lower()) in prog_subs

            def head(rel=rel):
                try:
                    with open(on_z(rel), 'rb') as fh:
                        return fh.read(64)
                except OSError:
                    return b''
            verdict = downloads_verdict(below, size, has_prog, head)
        if verdict:
            tally[verdict] += 1
        if verdict and verdict[0] != 'keep':     # keep changes nothing: not written
            out.append({'path': rel, 'out': verdict[0], 'why': verdict[1]})

    out.sort(key=lambda v: v['path'].lower())
    with open(args.out, 'w', encoding='utf-8') as fh:
        for v in out:
            fh.write(json.dumps(v, ensure_ascii=False) + '\n')
    for (o, why), n in sorted(tally.items()):
        print(f'{o:7} {n:6}  {why}')
    print(f'verdicts: {args.out} ({len(out)})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
