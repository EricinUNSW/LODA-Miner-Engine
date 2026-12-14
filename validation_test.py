"""Regression tests for the extended verification policy (CPU only)."""
import argparse
import hashlib
import json
import sqlite3
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from backend import ROOT,Pool
from corpus import build,program_path
import engine
import validation as v


def fixture_source(snap,uid,values,offset=0,pointer=False):
    repo=snap/'sources/oeis'
    repo.mkdir(parents=True,exist_ok=True)
    def git(*args):
        return subprocess.check_output(['git','-C',str(repo),*args],stderr=subprocess.DEVNULL).decode().strip()
    git('init','-q')
    seq=repo/'seq'/uid[:4]/(uid+'.seq')
    seq.parent.mkdir(parents=True,exist_ok=True)
    seq.write_text(f'%N {uid} test fixture\n%K {uid} nonn\n',encoding='utf-8')
    b=repo/'files'/uid[:4]/('b'+uid[1:]+'.txt')
    b.parent.mkdir(parents=True,exist_ok=True)
    raw=''.join(f'{i} {val}\n' for i,val in enumerate(values,offset)).encode()
    if pointer:
        digest=hashlib.sha256(raw).hexdigest()
        b.write_text(f'version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(raw)}\n')
        cache=snap/'bfiles';cache.mkdir(exist_ok=True)
        (cache/b.name).write_bytes(raw)
    else:
        b.write_bytes(raw)
    git('add','.')
    git('-c','user.email=test@example.invalid','-c','user.name=Fixture','commit','-qm','fixture')
    return git('rev-parse','HEAD')


def regression(dbpath=None):
    cfg=json.loads((ROOT/'config.json').read_text())
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp); snap=root/'snapshot';state=root/'state';state.mkdir()
        uid='A000290'; vals=[i*i for i in range(1024)]
        rev=fixture_source(snap,uid,vals,pointer=True)
        build(snap,[(uid,'square numbers',0,vals[:64])],{'source':'test fixture','fixture':True,'oeis_revision':rev})
        manifest=json.loads((snap/'manifest.json').read_text())
        raw,digest,source=v.source_bytes(snap,state,manifest,uid,False)
        cases=v.cases_from_bytes(raw,0,vals[:64]); assert len(cases)==25 and sum(len(a) for _,a in cases)==536
        assert cases[-1][0]==1023
        # Cached LFS payload must match the exact committed digest.
        bf=snap/'bfiles/b000290.txt'; saved=bf.read_bytes();bf.write_bytes(b'X'+saved[1:])
        try: v.source_bytes(snap,state,manifest,uid,False)
        except v.Unavailable as e: assert str(e)=='needs_pinned_bfile'
        else: raise AssertionError('tampered cache accepted')
        bf.write_bytes(saved)
        with Pool(cfg,snap) as pool:
            w=pool.workers[0]
            assert v.evaluate_cases(w,'mul $0,$0\n',cases)['length']==1
            # A program that fits the original 64 terms but fails outside them.
            bad='min $0,63\nmul $0,$0\n'
            assert engine.good(w.evaluate(bad,0,64),tuple(vals[:64]))
            try: v.evaluate_cases(w,bad,cases)
            except v.Rejected as e: assert str(e)=='native_mismatch'
            else: raise AssertionError('overfit accepted')
            # exercise actual queue -> reject and queue -> formal result
            db=engine.disk_db(state);engine.init_state(db)
            row=engine.corpus_db(snap).execute('select * from data').fetchone()
            j=engine.Job(1,1,0,None,0,0,'','')
            for code in (bad,'mul $0,$0\n'):
                measured=w.evaluate(code,0,64)
                engine.archive(db,j,code,row,measured,cfg,manifest,Counter())
            assert db.execute('select count(*) from results').fetchone()[0]==0
            assert v.validate_one(db,w,snap,state,manifest)[1]=='rejected'
            assert v.validate_one(db,w,snap,state,manifest)[1]=='verified'
            assert db.execute('select count(*) from results').fetchone()[0]==1
            assert json.loads(db.execute('select evidence from results').fetchone()[0])['extended']['count']==536
            print('PASS pinned LFS hash, sparse checkpoints, real native overfit rejection, correct program promotion')
        if dbpath:
            old=sqlite3.connect(Path(dbpath).resolve().as_uri()+'?mode=ro',uri=True)
            count=0; extended=[]
            for uid,code,evidence in old.execute('select uid,code,evidence from results'):
                ev=json.loads(evidence)
                why=v.preliminary(ev['name'],tuple(map(int,ev['terms'])),ev['prefix'])
                if why: count+=1
                else: extended.append((uid,code,ev))
            assert count==11 and [x[0] for x in extended]==['A015505'],(count,extended)
            uid,code,ev=extended[0]
            dep=old.execute("select code from audit where uid='A015648'").fetchone()[0]
            dest=program_path(snap,'A015648');dest.parent.mkdir(parents=True,exist_ok=True);dest.write_text(dep)
            # 1/Phi_1496 = (1+x^44)(1+x^68)/((1+x^4)(1+x^748))
            def coeff(n):
                return sum((-1)**((n-a-b-748*k)//4+k)
                    for a in (0,44) for b in (0,68) for k in range(max(0,(n-a-b)//748+1))
                    if n>=a+b+748*k and (n-a-b-748*k)%4==0)
            expected=tuple(coeff(i) for i in range(512))
            assert expected[:64]==tuple(map(int,ev['terms'])) and expected[68]==1
            with Pool(cfg,snap) as pool:
                w=pool.workers[0]
                assert engine.good(w.evaluate(code,0,64),expected[:64])
                assert w.evaluate(code,68,1).values==(0,)
                try: v.evaluate_cases(w,code,[[0,list(map(str,expected))]])
                except v.Rejected as e: assert str(e)=='native_mismatch'
                else: raise AssertionError('A015505 accepted')
            print('PASS uploaded database: 11/12 blocked by preliminary checks; A015505 native counterexample n=68')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--old-db');args=p.parse_args();regression(args.old_db)
