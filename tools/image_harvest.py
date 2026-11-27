#!/usr/bin/env python3
"""Harvest only what the archive lacks from a mounted (read-only) backup image.

  image_harvest.py <mount_root> <label> <source_description> [top ...]

Hashes every file under the given top folders (default: Users, $Recycle.Bin; AppData and
node_modules skipped), compares with the harvest ledgers and catalog claims, and copies files
whose content is not on Z to Z:\\Harvest\\Tera1A\\_image-contents\\<label>\\, re-hashing each copy.
Appends to harvest-Tera1A-images.progress.jsonl so later plans see them as archived.
"""
import sys, os, json, hashlib, shutil, sqlite3, collections
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'python'))
import harvest_plan as hp

def sha(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 22), b''): h.update(b)
    return h.hexdigest()

def main():
    root, label, srcdesc = sys.argv[1:4]; tops = sys.argv[4:] or ['Users', '$Recycle.Bin']
    dest = f'/mnt/z/Harvest/Tera1A/_image-contents/{label}'
    claimed = hp.load_claimed_hashes(hp.HARVESTER_ROOT_WSL / 'progress')
    db = sqlite3.connect('file:data/archive.db?mode=ro', uri=True)
    for code, prefix in hp.CATALOG_CLAIM_DRIVES.items():
        for h, z in hp.load_catalog_claims(db, code, prefix).items(): claimed.setdefault(h, z)
    stats = collections.defaultdict(lambda: collections.defaultdict(lambda: [0, 0])); seen = set(); err = 0
    ledger = hp.HARVESTER_ROOT_WSL / 'progress' / 'harvest-Tera1A-images.progress.jsonl'
    with open(ledger, 'a') as w:
        for top in tops:
            for dp, dn, fn in os.walk(os.path.join(root, top)):
                dn[:] = [d for d in dn if d.lower() not in ('appdata', 'node_modules') and not os.path.islink(os.path.join(dp, d))]
                for f in fn:
                    p = os.path.join(dp, f); low = f.lower()
                    try:
                        if os.path.islink(p) or not os.path.isfile(p): continue
                        size = os.path.getsize(p)
                        if size == 0 or low.startswith('ntuser.') or low.endswith(('.regtrans-ms', '.blf')) or low in ('thumbs.db', 'desktop.ini'): continue
                        h = sha(p)
                    except OSError: err += 1; continue
                    rel = os.path.relpath(p, root); key = '/'.join(rel.split('/')[:3])
                    if h in claimed or h in seen:
                        v = stats[key]['onZ']; v[0] += 1; v[1] += size; continue
                    out = os.path.join(dest, rel)
                    try:
                        os.makedirs(os.path.dirname(out), exist_ok=True); shutil.copyfile(p, out)
                        mt = os.path.getmtime(p); os.utime(out, (mt, mt))
                        if sha(out) != h: raise OSError('hash mismatch after copy')
                    except OSError as e: err += 1; print('ERROR', rel, e, file=sys.stderr); continue
                    seen.add(h); v = stats[key]['NEW']; v[0] += 1; v[1] += size
                    w.write(json.dumps({'src': srcdesc + '::' + rel.replace('/', '\\'), 'dst': 'Z:\\Harvest\\Tera1A\\_image-contents\\' + label + '\\' + rel.replace('/', '\\'), 'status': 'done', 'bytes': size, 'hash': h}) + '\n')
    tot = collections.defaultdict(lambda: [0, 0])
    for k, v in stats.items():
        for s, n in v.items(): tot[s][0] += n[0]; tot[s][1] += n[1]
    print('errors', err, {s: (n[0], round(n[1] / 1e9, 2)) for s, n in tot.items()})
    for k, v in sorted(stats.items(), key=lambda kv: -kv[1]['NEW'][1])[:20]:
        print(f"  {k:40} " + '  '.join(f"{s}:{n[0]} files {n[1]/1e6:.0f}MB" for s, n in v.items() if n[0]))

if __name__ == '__main__':
    main()
