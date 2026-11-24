#!/usr/bin/env python3
# Usage (from repo root, after harvest_plan.py, before the Windows run):
#   python3 Harvester/precover-onedrive.py <LABEL>           report
#   python3 Harvester/precover-onedrive.py <LABEL> --write   append covered records
# Executors (harvest-execute.ps1 / harvest-execute-wsl.py) treat covered as finished. [da-nfk]
# For OneDrive copy entries without a hash: find an identical-path+size twin already on Z, via
# (1) any progress 'done' record, (2) catalog twin on a harvested drive at Z:\Harvest\<code>\<path>,
# (3) catalog twin's sha256 -> any progress 'done' dst. Optionally append 'covered' records.
import json,glob,os,sys,sqlite3,collections
LABEL=sys.argv[1]; H='/mnt/c/Tools/DataArchive/Harvester'
def wsl(p): return '/mnt/'+p[0].lower()+p[2:].replace('\\','/')
def ok(q,s): return os.path.isfile(q) and os.path.getsize(q)==s
byrel={}; byhash={}
for pf in glob.glob(f'{H}/progress/harvest-*.progress.jsonl'):
    if pf.endswith(f'harvest-{LABEL}.progress.jsonl'): continue
    for l in open(pf,encoding='utf-8-sig',errors='replace'):
        try: r=json.loads(l)
        except: continue
        if r.get('status')!='done': continue
        d=r['dst']; i=d.lower().find('\\onedrive\\')
        if i>=0: byrel.setdefault((d[i+10:].lower(),r.get('bytes')),d)
        if r.get('hash'): byhash.setdefault(r['hash'].lower().replace('sha256:',''),d)
db=sqlite3.connect('file:data/archive.db?mode=ro',uri=True)
cat=collections.defaultdict(list)
for code,path,size,h in db.execute("""SELECT d.drive_code,f.path,f.size_bytes,lower(replace(fh.hash_value,'sha256:','')) FROM files f JOIN scans s USING(scan_id) JOIN drives d USING(drive_id)
   LEFT JOIN file_hashes fh ON fh.file_id=f.file_id AND fh.hash_type='sha256' WHERE lower(f.path) LIKE '%onedrive/%' AND d.drive_code!=?""",(LABEL,)):
    p=path.replace('\\','/'); i=p.lower().find('onedrive/'); cat[(p[i+9:].lower(),size)].append((code,p,h))
man=[json.loads(l) for l in open(f'{H}/manifests/harvest-{LABEL}.jsonl')]
out=[]; miss=[]
for m in man:
    if m['action']!='copy' or m.get('hash'): continue
    i=m['src'].lower().find('\\onedrive\\')
    if i<0: continue
    rel=m['src'][i+10:].replace('\\','/').lower(); s=m['size']; hit=None
    d=byrel.get((rel.replace('/','\\'),s))
    if d and ok(wsl(d),s): hit=('path',d)
    if not hit:
        for code,p,h in cat.get((rel,s),[]):
            q=f'/mnt/z/Harvest/{code}/{p}'
            if ok(q,s): hit=('path','Z:\\Harvest\\'+code+'\\'+p.replace('/','\\')); break
            if h and h in byhash and ok(wsl(byhash[h]),s): hit=('twin-hash',byhash[h]); break
    (out if hit else miss).append((m,hit))
print(LABEL,'OneDrive no-hash copy entries:',len(out)+len(miss),'covered',len(out),f'{sum(m["size"] for m,_ in out)/1e9:.2f}GB',collections.Counter(h[0] for _,h in out),'uncovered',len(miss),f'{sum(m["size"] for m,_ in miss)/1e9:.2f}GB')
c=collections.Counter('\\'.join(m['src'].split('\\')[3:6]) for m,_ in miss)
for k,v in c.most_common(10): print('  uncovered',v,k)
if '--write' in sys.argv:
    P=f'{H}/progress/harvest-{LABEL}.progress.jsonl'
    with open(P,'a',encoding='utf-8',newline='\n') as w:
        for m,(how,d) in out:
            w.write(json.dumps({'src':m['src'],'dst':m['dst'],'status':'covered','covered_by':d,'match':how,'bytes':m['size'],
              'note':f'OneDrive file not hashed on {LABEL} (likely cloud placeholder); same path+size already on Z (pre-run check)'})+'\n')
    print('appended',len(out),'to',P)
