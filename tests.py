"""Native correctness, persistent state, CUDA differential and paired benchmark."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from backend import Evaluation, Pool, ROOT
from corpus import build, fingerprint
from engine import corpus_db, find, good, Job, terms
from gpu import CUDAFilter, HostFilter
from legacy import miner as v1


def run(*args):
    return subprocess.check_output(args,cwd=ROOT,text=True,timeout=120).strip()


def make_config(folder, **changes):
    cfg = json.loads((ROOT/"config.json").read_text())
    cfg.update(snapshot=str(folder/"snapshot"),state_dir=str(folder/"state"))
    cfg.update(changes)
    config = folder/"config.json"
    config.write_text(json.dumps(cfg))
    return cfg,config


def differential(cfg, snapshot, cuda=False):
    rng = random.Random(44111)
    programs = []
    boundary = [-2**63, -2**63+1,-2**62,-8,-2,-1,0,1,2,8,2**62,2**63-2,2**63-1]
    for operation in ("add","sub","mul"):
        for left in boundary:
            for right in boundary:
                programs.append((f"mov $0,{left}\n{operation} $0,{right}\n",0))
    for _ in range(3800):
        instructions = []
        for _ in range(rng.randint(1,12)):
            op = rng.choice(("add","sub","mul","mov"))
            source = f"${rng.randrange(8)}" if rng.random()<0.4 else str(rng.randint(-150,150))
            instructions.append(f"{op} ${rng.randrange(8)},{source}")
        programs.append(("\n".join(instructions)+"\n",rng.randint(-400,400)))
    programs.extend([("div $0,0\n",0),("div $0,-2\n",-4),("mod $0,0\n",0),
                     ("mov $8,1\n",0),("mul $0,9223372036854775808\n",0),
                     ("mov $$1,0\n",0),("lpb $0\nsub $0,1\nlpe\n",0)])
    host = HostFilter()
    started = time.monotonic()
    host_out = host.filter(programs,8)
    host_s = time.monotonic()-started
    vul = [(code,off) for code,off in programs]
    with Pool(cfg,snapshot) as pool:
        native = pool.batch(lambda w,j:w.evaluate(j[0],j[1],8),vul)
    for i,(got, ref) in enumerate(zip(host_out,native)):
        if got is not None:
            assert isinstance(ref,Evaluation) and ref.values == got, (i,programs[i],got,ref)
    assert all(value is None for value in host_out[-7:])
    assert isinstance(native[-6],Evaluation) and native[-6].values[:4] == (2,1,1,0)
    for i in range(len(boundary)**2*3):
        op = ("add","sub","mul")[i//(len(boundary)**2)]
        left,right = (boundary[(i//len(boundary))%len(boundary)], boundary[i%len(boundary)])
        exact = {"add":left+right,"sub":left-right,"mul":left*right}[op]
        if -(2**63) <= exact < 2**63:
            assert host_out[i] == (exact,)*8, (op,left,right,host_out[i])
        else:
            assert host_out[i] is None, (op,left,right)
            assert isinstance(native[i],Evaluation) and native[i].values == (exact,)*8
    print(f"PASS differential host/native: {len(programs)} programs × 8 inputs; "
          f"safe={sum(x is not None for x in host_out)} fallback={host_out.count(None)}; "
          f"host_filter_s={host_s:.3f}",flush=True)
    if cuda:
        gpu = CUDAFilter({**cfg,"gpu_duty":1})
        try:
            elapsed = time.monotonic()
            device = gpu.filter(programs,8)
            print(f"CUDA differential seconds={time.monotonic()-elapsed:.3f}")
            assert device == host_out
            query = shutil.which("nvidia-smi")
            if query:
                out = subprocess.run([query,"--query-compute-apps=pid,used_gpu_memory",
                                      "--format=csv,noheader"],capture_output=True,text=True)
                print("Active CUDA PID/resources",out.stdout.strip())
        finally:
            gpu.close()
        print("PASS CUDA device differential",flush=True)


def legacy_import(folder,snapshot,cfg_path):
    old = folder/"v1.sqlite"
    prior = ROOT/"examples/v1-evidence.json"
    with sqlite3.connect(old) as db:
        db.execute("""CREATE TABLE history(uid,hash,ticket,utc,code,evidence)""")
        for row in json.loads(prior.read_text()):
            db.execute("INSERT INTO history VALUES(?,?,?,?,?,?)",
                       tuple(row[key] for key in ("uid","hash","ticket","utc","code","evidence")))
    output = run(sys.executable,"engine.py","--config",str(cfg_path),"import-v1",str(old))
    assert output.count("reverified_known legacy_terms_verified=True")==3,output
    print(output,flush=True)


def search_test(folder,cfg,cfg_path):
    snap = Path(cfg["snapshot"])
    rng = random.Random(901)
    with Pool(cfg,snap) as pool:
        generated = pool.batch(lambda w,s:w.generate(s,0 if s%2 else 1),list(range(500)))
        loops = [code for code in generated if code and "lpb " in code]
        assert loops
        vals = pool.batch(lambda w,c:w.evaluate(c,0,8),loops)
        assert any(isinstance(v,Evaluation) for v in vals)
        seed_code = "mov $1,$0\nmul $0,$1\n"
        outcome = pool.workers[0].evaluate(seed_code,0,32)
        assert isinstance(outcome,Evaluation) and outcome.values[-1]==961
        offset = pool.workers[0].evaluate("add $0,5\n",-4,8)
        assert offset.values == tuple(range(1,9))
        limit = pool.workers[0].evaluate("mov $1,999999\nlpb $1\nsub $1,1\nlpe\n",0,8)
        assert limit == "resource",limit
        bad = pool.workers[0].evaluate("div $0,0\n",0,8)
        assert bad == "error",bad
    print(f"PASS generator: {len(loops)}/500 balanced loop programs, including executable loops",flush=True)

    command = [sys.executable,"engine.py","--config",str(cfg_path),"search"]
    assert run(*command,"--count","240") == "checkpoint=240"
    assert run(*command,"--count","241") == "checkpoint=481"
    try:
        print(run("./start.sh",str(cfg_path)),flush=True)
        assert "已经运行" in run("./start.sh",str(cfg_path))
        time.sleep(0.4)
    finally:
        assert "已停止" in run("./stop.sh",str(cfg_path))
    state = Path(cfg["state_dir"])
    db_path = state/"search.sqlite3"
    child = subprocess.Popen(command,cwd=ROOT,stdout=subprocess.DEVNULL)
    try:
        with sqlite3.connect(db_path) as db:
            cursor = int(db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
        for _ in range(100):
            time.sleep(0.04)
            with sqlite3.connect(db_path) as db:
                before = int(db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
            if before>cursor:
                break
        else:
            raise AssertionError("No committed batch before forced kill")
    finally:
        child.kill()
        child.wait()
    with sqlite3.connect(db_path) as db:
        current = int(db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
        assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert db.execute("SELECT n FROM counters WHERE kind='tickets'").fetchone()[0] == current
        assert db.execute("SELECT count(*) FROM seen").fetchone()[0] <= cfg["dedup_limit"]
        assert db.execute("SELECT count(*) FROM legacy").fetchone()[0]==3
    assert run(*command,"--count","17")==f"checkpoint={current+17}"
    # Simulate an explicit GPU request on a site where CUDA may be missing.
    outcome = run(*command,"--count","12","--gpu")
    assert outcome.endswith(f"checkpoint={current+29}")
    print(f"PASS clean stop & forced kill recovery {current} → {current+29} (17 CPU + 12 GPU-requested)",flush=True)
    print(outcome,flush=True)


def benchmark(cfg,snapshot,cuda=False):
    """Same fixed candidates, same A000290 samples, old and new vetting."""
    rng = random.Random(14)
    data = corpus_db(snapshot)
    row = data.execute("SELECT * FROM data WHERE uid='A000290'").fetchone()
    expected = terms(row)
    candidates = ["pow $0,2\n","mul $0,$0\n"]
    for _ in range(240):
        n = rng.randint(-9,9)
        if rng.randrange(5):
            candidates.append(f"mov $1,$0\nmul $0,$1\nadd $0,{n}\n")
        else:
            candidates.append(f"mov $1,$0\nlpb $1\nsub $1,1\nadd $2,{n}\nlpe\nmov $0,$2\n")
    v1.ROOT = ROOT
    v1_cfg = dict(cfg, _tmp=str(snapshot.parent))
    target = dict(row)
    target["cases"] = list(enumerate(expected,start=row["off"]))
    target["prefix"] = cfg["prefix"]
    timers = {}
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=cfg["workers"]) as executor:
        old_ok = list(executor.map(lambda code:v1.evaluate(code,target,v1_cfg)[0]=="match",
                                   candidates))
    timers["v1 subprocess"] = time.monotonic()-started

    def pipeline(pool, backend):
        outcomes = []
        bits = []
        fallback_count = 0
        peak = 0
        for start in range(0,len(candidates),cfg["batch"]):
            batch = candidates[start:start+cfg["batch"]]
            gpu_values = backend.filter([(c,0) for c in batch],target["prefix"]) if backend else [None]*len(batch)
            missing = [(index,code) for index,(code,val) in enumerate(zip(batch,gpu_values)) if val is None]
            fallback_count += len(missing)
            for (i,_),result in zip(missing,pool.batch(
                        lambda w,item:w.evaluate(item[1],0,target["prefix"]),missing)):
                if isinstance(result,Evaluation):
                    gpu_values[i] = result.values
            hits = [(i,c) for i,(c,p) in enumerate(zip(batch,gpu_values))
                    if p==expected[:target["prefix"]]]
            peak = max(peak,len(hits))
            verified = pool.batch(lambda w,it:good(w.evaluate(it[1],0,len(expected)),expected),hits)
            truth = dict(zip((i for i,_ in hits),verified))
            bits.extend(truth.get(i,False) for i in range(len(batch)))
        assert bits==old_ok
        return fallback_count,peak

    with Pool(cfg,snapshot) as pool:
        time_started = time.monotonic()
        cpu_fallback,peak = pipeline(pool,None)
        timers["v2 persistent CPU"] = time.monotonic()-time_started
        if cuda:
            device = CUDAFilter({**cfg,"gpu_duty":1})
            try:
                time_started = time.monotonic()
                gpu_fallback,gpu_peak = pipeline(pool,device)
                timers[f"v2 CUDA ({gpu_fallback} fallback; peak {gpu_peak})"] = time.monotonic()-time_started
            finally:
                device.close()
    print(f"BENCH same {len(candidates)} candidates: {sum(old_ok)} true finite matches; "
          f"peak verification batch={peak}; max submitted={cfg['batch']}",flush=True)
    for label,elapsed in timers.items():
        print(f"{label}: {elapsed:.3f} s, {len(candidates)/elapsed:.1f} candidates/s",flush=True)


def controlled_discovery(folder):
    folder.mkdir()
    cfg,path = make_config(folder)
    snap = Path(cfg["snapshot"])
    (snap/"oeis").mkdir(parents=True)
    # Local, independently calculated extended terms in a pinned test git object.
    from validation_test import fixture_source
    rev=fixture_source(snap,"A000290",[n*n for n in range(768)])
    build(snap,[("A000290","controlled holdout",0,[n*n for n in range(64)])],
          {"source":"independently computed square numbers; upstream reference withheld",
           "oeis_revision":rev,"fixture":True})
    command = [sys.executable,"engine.py","--config",str(path)]
    assert run(*command,"search","--count","480") == "checkpoint=480"
    run(*command,"validate","--limit","32","--retry")
    with sqlite3.connect(folder/"state/search.sqlite3") as db:
        discovered = db.execute("SELECT category,length,steps FROM results ORDER BY ticket").fetchall()
        assert discovered and discovered[0][0]=="absent_from_snapshot",discovered
    assert run(*command,"export","A000290")
    assert "candidate" in run(*command,"replay","A000290")
    print("PASS controlled CPU discovery and native replay",discovered,flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gpu",action="store_true")
    parser.add_argument("--index",type=Path)
    args = parser.parse_args()
    print(f"Python {sys.version.split()[0]}",flush=True)
    with tempfile.TemporaryDirectory(prefix="v2-test-",dir=ROOT) as tmp:
        folder=Path(tmp)
        cfg,cfg_path=make_config(folder)
        snap=Path(cfg["snapshot"])
        run("./init-data.sh","--fixture","--snapshot",str(snap))
        db=corpus_db(snap)
        assert db.execute("SELECT count(fp) FROM data").fetchone()[0]==7
        test_sql = folder/"bulk"
        records = ((f"A{i:06}",str(i),i%3-1,list(range(i,i+40))) for i in range(900000,935000))
        build(test_sql,records,{"source":"synthetic index stress test"})
        with corpus_db(test_sql) as large:
            assert large.execute("SELECT count(fp) FROM data").fetchone()[0]==35000
            row=large.execute("SELECT * FROM data WHERE uid='A900001'").fetchone()
            job=Job(0,0,0,None,row["off"],0,"","")
            assert [m["uid"] for m in find(large,job,terms(row)[:8])]==[row["uid"]]
        if args.index:
            with corpus_db(args.index.resolve()) as production:
                count=production.execute("SELECT count(fp) FROM data").fetchone()[0]
                row=production.execute("SELECT * FROM data WHERE uid='A000040'").fetchone()
                assert count>=20000 and row["off"]==1 and row["fp"]
                assert production.execute("SELECT uid FROM data WHERE off=? AND fp=?",
                                           (row["off"],fingerprint(terms(row)[:8]))).fetchall()
                print(f"PASS real OEIS index {count:,}, prime sequence offset=1")
        controlled_discovery(folder/"controlled")
        legacy_import(folder,snap,cfg_path)
        search_test(folder,cfg,cfg_path)
        differential(cfg,snap,args.gpu)
        benchmark(cfg,snap,args.gpu)
    print("PASS all requested local tests",flush=True)


if __name__=="__main__":
    main()
