"""Run from LODA-Miner-2.0. Offline, read-only. --compare uses one local worker."""
import argparse, json, os, re, sqlite3, subprocess, sys
from collections import Counter
from pathlib import Path

def probe(repo,rev,uid):
    def git(*args):
        p=subprocess.run(['git','-C',str(repo),*args],capture_output=True,
            timeout=8,env=dict(os.environ,GIT_NO_LAZY_FETCH='1',GIT_ALLOW_PROTOCOL=''))
        if p.returncode:
            raise RuntimeError(p.stderr.decode(errors='replace').strip()[:220])
        return p.stdout.strip()
    try:
        if not (repo/'.git').exists(): return '缺本地仓库'
        if not re.fullmatch('[0-9a-f]{40}',rev): return '快照版本无效'
        git('cat-file','-e',rev+'^{commit}')
        for path,limit in [(f'seq/{uid[:4]}/{uid}.seq',262144),
                           (f'files/{uid[:4]}/b{uid[1:]}.txt',16777216)]:
            line=git('ls-tree',rev,'--',path)
            if not line: return '该提交无路径 '+path
            oid=line.split()[2].decode()
            if int(git('cat-file','-s',oid))>limit: return '超限 '+path
            git('cat-file','blob',oid)
        return '两个 Git 对象现可读，建议原验证器复试'
    except (RuntimeError, subprocess.SubprocessError,OSError,ValueError) as e:
        return 'Git 读取失败 '+str(e)

def compare(worker,r,ev):
    ref=(ev.get('reference') or {}).get('code')
    if ref is None: return '无上游参考'
    terms=tuple(map(int,ev['terms']))
    for start in range(0,len(terms)+256,32):
        n=ev['offset']+start
        size=min(32,len(terms)+256-start)
        outputs=[]
        for label,code in [('参考',ref),('候选',r['code'])]:
            out=worker.evaluate(code,n,size)
            if not hasattr(out,'values') or len(out.values)!=size:
                return f'{label}未完成 n={n} {str(out)[:70]}'
            outputs.append(out.values)
        for j,(a,b) in enumerate(zip(*outputs)):
            if start+j<len(terms) and a!=terms[start+j]:
                return f'参考与索引冲突 n={n+j}'
            if a!=b: return f'分歧 n={n+j} 参考={str(a)[:80]} 候选={str(b)[:80]}'
    return '与参考额外256项一致（非独立认证）'

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compare',action='store_true')
    args=parser.parse_args()
    cfg=json.loads(Path('config.json').read_text())
    snap=Path(cfg['snapshot']).resolve()
    manifest=json.loads((snap/'manifest.json').read_text())
    db=sqlite3.connect((Path(cfg['state_dir'])/'search.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    rows=db.execute("SELECT * FROM review_queue WHERE status='needs_data' AND reason='pinned_blob_missing' ORDER BY uid,ticket").fetchall()
    db.close()
    worker=None
    if args.compare:
        sys.path.insert(0,str(Path.cwd()))
        from backend import Worker
        worker=Worker(cfg,snap)
    seen={}
    try:
        for r in rows:
            uid=r['uid']
            if not re.fullmatch('A[0-9]{6,}',uid): continue
            ev=json.loads(r['evidence'])
            if ev['snapshot']!=manifest:
                print(uid,'快照不一致');continue
            if uid not in seen:
                seen[uid]=probe(snap/'sources/oeis',manifest['oeis_revision'],uid)
                print(uid,seen[uid],flush=True)
            if worker:
                print(' ',r['hash'][:12],compare(worker,r,ev),flush=True)
    finally:
        if worker: worker.close()
    print(len(rows),'条记录',len(seen),'个已检查数列',dict(Counter(v.split()[0] for v in seen.values())))
if __name__=='__main__': main()
