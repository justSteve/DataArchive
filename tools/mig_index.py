#!/usr/bin/env python3
"""Index or extract a Windows Easy Transfer .MIG store (unencrypted, 'Mig1' / STRM records).

Layout worked out from Tera1A's 2011 store: 24-byte file header ('1giM'), then records:
  'MRTS', u32 name_bytes, u64 stored_bytes (name + chunks), u64 original_bytes, UTF-16LE name,
  then chunks: u32 kind, u32 size, data.  kind & 0xFF: 3 = zlib, 4 = stored (data followed by a 4-byte trailer); kind & 0x100 = last chunk.
Usage:
  mig_index.py index  <store.mig> <out.jsonl>
  mig_index.py extract <store.mig> <picks.jsonl> <dest_dir>     (picks: lines from the index)
"""
import sys, os, json, struct, zlib, hashlib

def walk(f, size):
    pos = 24
    while pos + 24 <= size:
        f.seek(pos); h = f.read(24)
        if h[:4] != b'MRTS':
            yield None, pos, 0, 0, 0; return
        nlen, a, b = struct.unpack_from('<IQQ', h, 4)
        name = f.read(nlen).decode('utf-16le', 'replace')
        yield name, pos, nlen, a, b
        pos += 24 + a

def chunks(f, pos, nlen, a):
    f.seek(pos + 24 + nlen); left = a - nlen
    while left > 0:
        kind, cs = struct.unpack('<II', f.read(8)); data = f.read(cs); left -= 8 + cs
        k = kind & 0xFF
        if k == 3: yield zlib.decompress(data)
        elif k == 4: yield data[:-4]          # stored chunk: data + 4-byte trailer
        else: raise ValueError(f'unknown chunk kind {kind:#x}')

def main():
    mode, store = sys.argv[1], sys.argv[2]
    size = os.path.getsize(store); f = open(store, 'rb')
    if mode == 'index':
        n = 0
        with open(sys.argv[3], 'w') as w:
            for name, pos, nlen, a, b in walk(f, size):
                if name is None:
                    print(f'stopped: no record at {pos} of {size}', file=sys.stderr); break
                w.write(json.dumps({'name': name, 'pos': pos, 'nlen': nlen, 'a': a, 'size': b}) + '\n'); n += 1
                if n % 100000 == 0: print(n, f'{pos/size:.1%}', file=sys.stderr)
        print('records', n, file=sys.stderr)
    elif mode == 'extract':
        dest = sys.argv[4]; ok = bad = 0
        with open(sys.argv[3]) as picks, open(os.path.join(dest, '_extracted.jsonl'), 'a') as led:
            for line in picks:
                r = json.loads(line); rel = r['name'].split('\\', 1)[1].replace(':', '').replace('\\', '/')
                out = os.path.join(dest, rel); os.makedirs(os.path.dirname(out), exist_ok=True)
                h = hashlib.sha256(); n = 0
                try:
                    with open(out, 'wb') as o:
                        for c in chunks(f, r['pos'], r['nlen'], r['a']): o.write(c); h.update(c); n += len(c)
                    if n != r['size']: raise ValueError(f'size {n} != {r["size"]}')
                except Exception as e:
                    bad += 1; print('ERROR', r['name'], e, file=sys.stderr); continue
                ok += 1; led.write(json.dumps({'name': r['name'], 'rel': rel, 'size': n, 'hash': h.hexdigest()}) + '\n')
        print('extracted', ok, 'errors', bad, file=sys.stderr)

if __name__ == '__main__':
    main()
