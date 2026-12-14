"""Offline, bounded, checkpointed heterogeneous search."""
import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import html
import json
from pathlib import Path
import random
import re
import signal
import sqlite3
from statistics import median
import time

from backend import Evaluation, Pool, ROOT
from corpus import fingerprint, program_path, sha
from gpu import CUDAFilter
import validation

STOP = False
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counters(kind TEXT PRIMARY KEY,n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS seen(key BLOB PRIMARY KEY,ticket INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS expiration ON seen(ticket);
CREATE TABLE IF NOT EXISTS audit(uid TEXT PRIMARY KEY,status TEXT NOT NULL,length INTEGER,
 steps INTEGER,ns INTEGER,deps TEXT,code TEXT,normalized TEXT,reason TEXT);
CREATE TABLE IF NOT EXISTS tasks(uid TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
 misses INTEGER NOT NULL, due INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS population(island INTEGER PRIMARY KEY,code TEXT NOT NULL,
 uid TEXT NOT NULL,ticket INTEGER NOT NULL,score INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS results(uid TEXT NOT NULL,hash TEXT NOT NULL,ticket INTEGER,
 category TEXT NOT NULL,length INTEGER NOT NULL,steps INTEGER NOT NULL,ns INTEGER NOT NULL,
 utc TEXT NOT NULL,code TEXT NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(uid,hash));
CREATE TABLE IF NOT EXISTS legacy(uid TEXT NOT NULL,hash TEXT NOT NULL,code TEXT NOT NULL,
 status TEXT NOT NULL,record TEXT NOT NULL,PRIMARY KEY(uid,hash));
"""


@dataclass(frozen=True)
class Job:
    ticket: int
    seed: int
    island: int
    uid: str | None
    offset: int
    mode: int
    parent: str
    donor: str


def config(path):
    cfg = json.loads(path.read_text())
    integer_limits = dict(workers=(1,32), batch=(1,1024), max_steps=(1,10**8),
        max_cells=(1,10**6), max_address_mib=(96,4096), dedup_limit=(256,2_000_000),
        audit_per_batch=(1,256), prefix=(4,32), min_holdout=(4,128), max_terms=(16,512),
        gpu_batch=(1,8192), gpu_max_mib=(1,256))
    for key, (lo, hi) in integer_limits.items():
        if type(cfg[key]) is not int or not lo <= cfg[key] <= hi:
            raise ValueError(f"Invalid {key}: {lo}–{hi}")
    for key, lo, hi in (("pause_seconds",0,60), ("timeout_seconds",0.1,60),
                        ("gpu_duty",0.01,1)):
        if not lo <= cfg[key] <= hi:
            raise ValueError(f"Invalid {key}")
    if type(cfg.get("validation_online",False)) is not bool:
        raise ValueError("validation_online must be boolean")
    if cfg["backend"] not in ("cpu","gpu") or type(cfg["seed"]) is not int:
        raise ValueError("Invalid backend or seed")
    return cfg, (path.parent / cfg["snapshot"]).resolve(), (path.parent / cfg["state_dir"]).resolve()


def disk_db(state):
    db = sqlite3.connect(state / "search.sqlite3", timeout=15)
    db.row_factory = sqlite3.Row
    return db


def init_state(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history'").fetchone():
        raise ValueError("This is a 1.0 database. Keep it separate and use import-v1.sh")
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA + validation.SCHEMA)


def corpus_db(path):
    db = sqlite3.connect((path / "index.sqlite3").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def put_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key,str(value)))


def terms(row):
    return tuple(map(int,json.loads(row["terms"])))


def good(result, expected):
    return isinstance(result, Evaluation) and result.values == expected


def h(code):
    return hashlib.sha256(code.encode()).hexdigest()


def adjusted(code, offset):
    lines = [line for line in code.splitlines() if not line.startswith("#offset ")]
    return (f"#offset {offset}\n" if offset else "") + "\n".join(line for line in lines if line.strip()) + "\n"


def reference_job(worker, item):
    row, code, repeats = item
    expected = terms(row)
    canonical = worker.canon(code)
    if canonical is None:
        return "parse_error", None, None
    declared = re.search(r"^#offset\s+(-?\d+)", canonical, re.M)
    if (int(declared.group(1)) if declared else 0) != row["off"]:
        return "offset_disagreement", None, None
    if not row["fp"]:
        return "insufficient_samples", None, None
    evaluation = worker.evaluate(canonical, row["off"], len(expected), repeats, expected)
    if not good(evaluation,expected):
        return evaluation if isinstance(evaluation,str) else "sample_mismatch", None, None
    normalized = worker.generate(0, 3, canonical)
    return "verified_finite", evaluation, normalized


def audit(db, data, pool, snapshot, cfg):
    marker = get_meta(db, "audit_cursor", "")
    if marker == "DONE":
        return 0
    rows = list(data.execute("SELECT * FROM data WHERE known=1 AND uid>? ORDER BY uid LIMIT ?",
                             (marker,cfg["audit_per_batch"])))
    if not rows:
        put_meta(db,"audit_cursor","DONE")
        return 0
    jobs = [(row,program_path(snapshot,row["uid"]).read_text(errors="replace"),3)
            for row in rows]
    for job, (status, score, normalized) in zip(jobs, pool.batch(reference_job,jobs)):
        row, code, _ = job
        deps = re.findall(r"^\s*(?:seq|prg)\s+[^,]+,\s*([^;\n\s]+)",code,re.M)
        db.execute("INSERT OR REPLACE INTO audit VALUES(?,?,?,?,?,?,?,?,?)",
                   (row["uid"],status,score.length if score else None,
                    score.steps if score else None,score.ns if score else None,
                    json.dumps(deps),code,normalized,None if score else status))
    put_meta(db,"audit_cursor",rows[-1]["uid"])
    return len(rows)


def plan(db, data, offsets, cursor, cfg, upper):
    peers = list(db.execute("""
        SELECT a.uid,a.code,a.length,due,attempts FROM audit a LEFT JOIN tasks t ON a.uid=t.uid
        WHERE a.status='verified_finite' AND a.length>0 AND coalesce(t.due,0)<=?
        ORDER BY coalesce(t.attempts,0),a.length DESC,a.uid LIMIT 512
    """,(cursor,)))
    population = {row["island"]:row for row in db.execute("SELECT * FROM population")}
    result = []
    for ticket in range(cursor,upper):
        rng = random.Random(f'{cfg["seed"]}:{ticket}')
        seed, island = rng.getrandbits(64), ticket%4
        target = rng.choice(peers) if peers and island in (1,3) else None
        uid, off, mode, parent, donor = None, 0, island//2, "", ""
        if target:
            uid = target["uid"]
            off = data.execute("SELECT off FROM data WHERE uid=?",(uid,)).fetchone()[0]
            best = best_result(db,uid)
            parent = best["code"] if best else target["code"]
            mode = rng.choice((2,2,2,3,4,5,5))
            if mode == 4:
                donor = rng.choice(peers)["code"]
        else:
            # Common offsets get frequent visits; every indexed offset gets a turn.
            off = offsets[(ticket//4) % len(offsets)] if ticket%5 == 0 else offsets[ticket%min(3,len(offsets))]
            if island in (0,2) and island in population and ticket%3 == 0:
                parent = population[island]["code"]
                mode = 2
        result.append(Job(ticket,seed,island,uid,off,mode,parent,donor))
    return result


def find(data, job, values):
    key = fingerprint(values)
    if job.uid:
        row = data.execute("SELECT * FROM data WHERE uid=? AND off=? AND fp=?",
                           (job.uid,job.offset,key)).fetchone()
        return [row] if row else []
    # Deterministically rotate within very large collision buckets. Page length
    # bounds the verification queue independently of the index size.
    count = data.execute("SELECT count(*) FROM data WHERE off=? AND fp=?",
                         (job.offset,key)).fetchone()[0]
    if not count:
        return []
    page = (job.seed % ((count+11)//12))*12
    return list(data.execute("SELECT * FROM data WHERE off=? AND fp=? ORDER BY uid LIMIT 12 OFFSET ?",
                             (job.offset,key,page)))


def best_result(db,uid):
    return db.execute("""SELECT * FROM results WHERE uid=? ORDER BY rowid DESC LIMIT 1""",
                      (uid,)).fetchone()


def check_job(worker, item):
    job, code, row = item
    expected = terms(row)
    result = worker.evaluate(code, row["off"],len(expected),3,expected)
    return result, good(result,expected)


def improve_task(db, uid, ticket, progressed):
    if not uid:
        return
    db.execute("""
      INSERT INTO tasks VALUES(?,1,0,?)
      ON CONFLICT(uid) DO UPDATE SET attempts=attempts+1,
        misses=CASE WHEN ? THEN 0 ELSE misses+1 END,
        due=CASE WHEN due>=4611686018427387904 THEN due WHEN ? THEN ? WHEN (misses+1)%24=0
                 THEN ? + min(100000,384*(1+misses/24)) ELSE due END
    """,(uid,ticket,progressed,progressed,ticket,ticket))


def informative(values):
    differences = tuple(b-a for a,b in zip(values,values[1:]))
    if len(set(differences)) < 2:
        return False
    for period in range(1,9):
        if differences[period:] == differences[:-period]:
            return False
    return True


def archive(db, job, code, row, measured, cfg, manifest, changes):
    uid = row["uid"]
    digest = h(code)
    if db.execute("SELECT 1 FROM results WHERE uid=? AND hash=?",(uid,digest)).fetchone():
        changes["already_archived"] += 1
        return False
    why = validation.preliminary(row["name"],measured.values,cfg["prefix"])
    if why:
        changes[why] += 1
        return False
    old = best_result(db,uid)
    ref = db.execute("SELECT * FROM audit WHERE uid=?",(uid,)).fetchone()
    if row["known"]:
        if not ref or ref["status"] != "verified_finite":
            changes["reference_pending"] += 1
            return False
        if measured.length == 0 and measured.steps == 0:
            # A sequence may look like the identity only on the holdout.
            # Freeze only if the verified reference is syntactically the
            # identity (bounded direct MOVs exclusively to non-output cells).
            lines = [line.partition(";")[0].strip() for line in ref["code"].splitlines()]
            body = [line for line in lines if line and not line.startswith("#offset ")]
            safe_move = re.compile(r"mov\s+\$[1-9][0-9]?,\s*\$[0-9]{1,2}")
            if all(safe_move.fullmatch(line) for line in body):
                db.execute("INSERT OR IGNORE INTO tasks VALUES(?,0,0,?)",(uid,2**62))
                db.execute("UPDATE tasks SET due=? WHERE uid=?",(2**62,uid))
                changes["proven_cost_floor"] += 1
            else:
                changes["uninformative_zero_ops"] += 1
            return False
        normalized = ref["normalized"] or ""
        if code.strip() == adjusted(normalized,row["off"]).strip():
            changes["routine_or_rediscovery"] += 1
            return False
        base = old or ref
        shorter = measured.length <= base["length"]-2 and measured.steps <= base["steps"]
        less_work = (measured.steps*100 <= 85*base["steps"]
                     and measured.length <= base["length"] and base["steps"]>0)
        if not (shorter or less_work):
            changes["routine_or_no_improvement"] += 1
            return False
        category = "improvement"
    else:
        if len(measured.values) < 32 or not informative(measured.values):
            changes["uninformative_holdout"] += 1
            return False
        if old:
            score = (measured.length,measured.steps)
            baseline = (old["length"],old["steps"])
            if score==baseline or any(a>b for a,b in zip(score,baseline)):
                changes["known_local"] += 1
                return False
            category = "local_improvement"
        else:
            category = "absent_from_snapshot"
    evidence = {
        "name":row["name"], "offset":row["off"], "terms":json.loads(row["terms"]),
        "prefix":cfg["prefix"], "data_source":row["source"],
        "proof":None, "status":"verified_finite", "seed":str(job.seed),
        "island":job.island, "mode":job.mode, "parent":job.parent, "donor":job.donor,
        "previous":old["code"] if old else None,
        "previous_metrics":{k:old[k] for k in ("length","steps","ns")} if old else None,
        "reference":dict(ref) if ref else None,
        "snapshot":manifest, "engine":"04dc0f3337f5894562f1b8724d3268f1721e7e53",
        "limits":{k:cfg[k] for k in ("max_steps","max_cells","max_address_mib","timeout_seconds")}
    }
    utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    evidence["status"] = "pending_extended_validation"
    return validation.queue(db,(uid,digest,job.ticket,category,measured.length,measured.steps,
                measured.ns,utc,code,json.dumps(evidence,ensure_ascii=False)),changes)


def counter(db, delta):
    db.executemany("""INSERT INTO counters VALUES(?,?)
                      ON CONFLICT(kind) DO UPDATE SET n=n+excluded.n""",delta.items())


def phase(delta, name, start):
    delta[name+"_ms"] += round((time.monotonic()-start)*1000)


def process_batch(db,data,pool,gpu,offsets,cursor,upper,cfg,snapshot,manifest,metrics):
    started = time.monotonic()
    delta = Counter(tickets=upper-cursor)
    tick = time.monotonic()
    delta["audited"] += audit(db,data,pool,snapshot,cfg)
    phase(delta,"audit",tick)
    tick = time.monotonic()
    jobs = plan(db,data,offsets,cursor,cfg,upper)
    codes = pool.batch(lambda w,j:w.generate(j.seed,j.mode,j.parent,j.donor),jobs)
    phase(delta,"generate",tick)
    unique = []
    for job, program in zip(jobs,codes):
        if program is None or len(program)>16000:
            delta["invalid_generation"] += 1
            improve_task(db,job.uid,job.ticket,False)
            continue
        code = adjusted(program,job.offset)
        delta["loops_generated"] += bool(re.search(r"^\s*lpb\b",code,re.M))
        key = hashlib.sha256((str(job.uid)+"\0"+code).encode()).digest()
        inserted = db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)",(key,job.ticket)).rowcount
        if not inserted:
            delta["duplicate"] += 1
            improve_task(db,job.uid,job.ticket,False)
            continue
        unique.append((job,code))
    delta["unique"] += len(unique)
    tick = time.monotonic()
    gpu_values = [None]*len(unique)
    if gpu:
        try:
            gpu_values = gpu.filter([(code,job.offset) for job,code in unique],cfg["prefix"])
        except (RuntimeError,OSError):
            delta["gpu_failures"] += 1
            gpu.close()
            gpu = None
        delta["gpu_safe"] += sum(v is not None for v in gpu_values)
        delta["gpu_fallback"] += sum(v is None for v in gpu_values)
    phase(delta,"gpu",tick)
    tick = time.monotonic()
    fallback = [(i,job,code) for i,((job,code),val) in enumerate(zip(unique,gpu_values))
                if val is None]
    prefixes = dict(enumerate(gpu_values))
    for (i,_,_), outcome in zip(fallback,pool.batch(
            lambda w,x:w.evaluate(x[2],x[1].offset,cfg["prefix"]),fallback)):
        if isinstance(outcome,Evaluation):
            prefixes[i] = outcome.values
        else:
            delta[f"prefix_{outcome}"] += 1
    phase(delta,"cpu_prefix",tick)
    tick = time.monotonic()
    verification = []
    for i,(job,code) in enumerate(unique):
        values = prefixes[i]
        matches = find(data,job,values) if values is not None else []
        if matches:
            verification.extend((job,code,row) for row in matches)
        else:
            improve_task(db,job.uid,job.ticket,False)
    delta["prefix_hits"] += len(verification)
    phase(delta,"index",tick)
    tick = time.monotonic()
    outcomes = pool.batch(check_job,verification)
    phase(delta,"verify",tick)
    advanced = {}
    tick = time.monotonic()
    for (job,code,row),(result,passed) in zip(verification,outcomes):
        progress = False
        if passed:
            delta["finite_matches"] += 1
            progress = archive(db,job,code,row,result,cfg,manifest,delta)
            if not validation.preliminary(row["name"],result.values,cfg["prefix"]):
                db.execute("""INSERT INTO population VALUES(?,?,?,?,?)
                    ON CONFLICT(island) DO UPDATE SET code=excluded.code,uid=excluded.uid,
                    ticket=excluded.ticket,score=excluded.score
                    WHERE excluded.score<population.score OR excluded.ticket-population.ticket>4096""",
                    (job.island,code,row["uid"],job.ticket,result.length))
        else:
            delta["holdout_"+(result if isinstance(result,str) else "mismatch")] += 1
        advanced[job] = advanced.get(job,False) or progress
    for job, progressed in advanced.items():
        improve_task(db,job.uid,job.ticket,progressed)
    seen_count = int(get_meta(db,"seen_count",0))+len(unique)
    excess = max(0,seen_count-cfg["dedup_limit"])
    if excess:
        db.execute("DELETE FROM seen WHERE key IN (SELECT key FROM seen ORDER BY ticket LIMIT ?)",
                   (excess,))
    put_meta(db,"seen_count",seen_count-excess)
    put_meta(db,"cursor",upper)
    phase(delta,"store",tick)
    phase(delta,"active",started)
    delta["worker_restarts"] = sum(w.restarts for w in pool.workers)-metrics.get("restarts",0)
    metrics["restarts"] += delta["worker_restarts"]
    metrics["queues"] = {"生成":len(jobs),"唯一":len(unique),"CPU 前缀":len(fallback),
                         "原生复验":len(verification),"归档":sum(delta[k] for k in
                                                        ("improvement","absent_from_snapshot","local_improvement"))}
    put_meta(db,"queues",json.dumps(metrics["queues"],ensure_ascii=False))
    counter(db,delta)
    return gpu


def report(db,state):
    esc = lambda x:html.escape(str(x))
    cards = []
    for row in db.execute("SELECT * FROM results ORDER BY ticket DESC LIMIT 250"):
        evidence = json.loads(row["evidence"])
        values = ", ".join(evidence["terms"][:12])
        uid = row["uid"]
        ref = evidence["reference"]
        stats = (f"{ref['length']} → {row['length']} 条，{ref['steps']} → {row['steps']} 步"
                 if ref else f"{row['length']} 条，{row['steps']} 步")
        previous = evidence.get("previous_metrics")
        prior = (f"<details><summary>上一版 · {previous['length']} 条 · {previous['steps']} 步"
                 f" · {previous['ns']/1000:.1f} µs / 验证组</summary>"
                 f"<pre>{esc(evidence['previous'])}</pre></details>" if previous else "")
        comparing = (f"<details><summary>上游参考源码 · {ref['ns']/1000:.1f} µs / 验证组</summary>"
                     f"<pre>{esc(ref['code'])}</pre></details>" if ref else "")
        download = row["hash"]+".asm"
        (state/"exports"/download).write_text(row["code"],encoding="utf-8")
        extended = evidence["extended"]
        details = f"扩展独立样本 {extended['count']} 项 · SHA-256 {esc(extended['sha256'])} · 扩展步数 {extended['metrics']['steps']}"
        if extended['baseline']:
            details += f"（基准 {extended['baseline']['steps']}）"
        cards.append(f"<article><h2>{esc(uid)} · {esc(evidence['name'])}</h2>"
            f"<p>{esc(row['category'])} · offset {evidence['offset']} · {esc(values)}</p>"
            f"<p>{stats} · {row['ns']/1000:.1f} µs / 验证组</p>"
            f"<pre>{esc(row['code'])}</pre>{comparing}{prior}<p>有限样本验证 · 未附严格证明 · "
            f"初筛 {len(evidence['terms'])} 项 · {details} · {esc(evidence['data_source'])} · "
            f"{esc(row['utc'])}</p><a download href='exports/{download}'>导出 ASM</a></article>")
    c = dict(db.execute("SELECT kind,n FROM counters"))
    cursor = int(get_meta(db,"cursor",0))
    queues = json.loads(get_meta(db,"queues","{}"))
    rate = c.get("unique",0)*1000/max(1,c.get("active_ms",0))
    duplicate = 100*c.get("duplicate",0)/max(1,cursor)
    cooling, total = db.execute("SELECT count(CASE WHEN due>? THEN 1 END),count(*) FROM tasks",
                                (cursor,)).fetchone()
    legacy = [f"<li>{esc(uid)} · {esc(status)}</li>"
              for uid,status in db.execute("SELECT uid,status FROM legacy ORDER BY uid LIMIT 250")]
    stages = " · ".join(f"{esc(k)} {v}" for k,v in queues.items())
    counters = "".join(f"<tr><td>{esc(k)}</td><td>{v:,}</td></tr>" for k,v in sorted(c.items()))
    review_counts = dict(db.execute("SELECT status,count(*) FROM review_queue GROUP BY status"))
    quarantined = db.execute("SELECT count(*) FROM quarantine").fetchone()[0]
    verified = db.execute("SELECT count(*) FROM results").fetchone()[0]
    pending_rows = "".join(f"<li>{esc(r['uid'])} · {esc(r['status'])} · {esc(r['reason'])}</li>"
                           for r in db.execute("SELECT uid,status,reason FROM review_queue ORDER BY ticket DESC LIMIT 50"))
    old_rows = "".join(f"<li>{esc(r['uid'])} · {esc(r['reason'])}</li>"
                       for r in db.execute("SELECT uid,reason FROM quarantine ORDER BY ticket DESC LIMIT 100"))
    title = "Σ 数学程序图鉴"
    body = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title><style>
    body{{max-width:960px;margin:3rem auto;padding:0 1rem;background:#f4f1e9;color:#242b29;
    font:17px/1.55 system-ui}}h1,h2{{line-height:1.2}}h1{{font-size:3rem}}
    article,section{{background:#fffdf8;border:1px solid #d8d2c4;border-radius:12px;
    margin:1rem 0;padding:1.2rem 1.5rem}}pre{{overflow:auto;padding:1rem;background:#eeeae0}}
    a{{color:#164b54}}td{{padding:.1rem 1rem .1rem 0}}.muted{{color:#5b6158}}</style>
    <main><h1>{title}</h1><section><p>工单 {cursor:,} · 活跃吞吐 {rate:.1f} 唯一候选/秒 ·
    重复率 {duplicate:.1f}% · 冷却任务 {cooling}/{total}</p>
    <p>扩展验证通过 {verified} · 待审 {review_counts.get('pending',0)} · 缺扩展数据 {review_counts.get('needs_data',0)} · 拒绝（当前记录） {review_counts.get('rejected',0)} · 旧成果隔离 {quarantined}</p>
    <p class="muted">所有新增结果均为有限样本证据，非数学证明。缺独立数据不予正式归档。</p>
    <details><summary>最近待审 / 拒绝记录</summary><ul>{pending_rows}</ul></details>
    <details><summary>旧版有限样本成果隔离区</summary><ul>{old_rows}</ul></details>
    <p class="muted">最近批次各阶段入队数 · {stages}</p>
    <details><summary>各阶段累计数据</summary><table>{counters}</table></details></section>
    {"".join(cards) or "<section>等待通过复验的新增成果。</section>"}
    <section><h2>旧成果复验存档</h2><ul>{"".join(legacy)}</ul></section></main></html>"""
    tmp = state/"atlas.tmp"
    tmp.write_text(body,encoding="utf-8")
    tmp.replace(state/"atlas.html")


def stop(*_):
    global STOP
    STOP = True


def init_session(db,snapshot,cfg):
    manifest = json.loads((snapshot/"manifest.json").read_text())
    for key in ("prefix","min_holdout","max_terms"):
        if cfg[key] != manifest[key]:
            raise ValueError(f"Snapshot configuration differs for {key}")
    if sha(snapshot/"index.sqlite3") != manifest["index_sha256"]:
        raise ValueError("Index checksum differs from snapshot manifest")
    identity = h(json.dumps([manifest,cfg["seed"],cfg["batch"],cfg["audit_per_batch"],
                             cfg["max_steps"],cfg["max_cells"],cfg["timeout_seconds"],cfg["max_address_mib"],
                             sha(ROOT/"bin/worker"),
                             sha(Path(__file__)),sha(ROOT/"backend.py"),sha(ROOT/"validation.py")],sort_keys=True))
    before = get_meta(db,"identity",identity)
    if before != identity:
        raise ValueError("Snapshot or search parameters changed; use fresh state_dir")
    put_meta(db,"identity",identity)
    return manifest


def search(cfg,snapshot,state,limit):
    if not (ROOT/"bin/worker").is_file():
        raise ValueError("先运行 ./install.sh")
    state.mkdir(parents=True,exist_ok=True)
    with (state/"worker.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for name in ("stop","ready"):
            (state/name).unlink(missing_ok=True)
        db = disk_db(state)
        init_state(db)
        data = corpus_db(snapshot)
        with db:
            manifest = init_session(db,snapshot,cfg)
        offsets = [off for off, in data.execute("SELECT off FROM offsets ORDER BY count DESC,off")]
        if not offsets:
            raise ValueError("No indexed sequences")
        (state/"exports").mkdir(exist_ok=True)
        gpu = None
        if cfg["backend"] == "gpu":
            try:
                gpu = CUDAFilter(cfg)
            except (RuntimeError,OSError) as error:
                print(f"GPU unavailable; CPU fallback ({error})",flush=True)
                with db:
                    counter(db,{"gpu_init_unavailable":1})
        with db:
            put_meta(db,"active_backend","gpu" if gpu else "cpu")
        cursor = int(get_meta(db,"cursor",0))
        end = cursor+limit if limit else None
        metrics = Counter()
        report(db,state)
        (state/"ready").touch()
        last_report = time.monotonic()
        next_review = 0.0
        try:
            with Pool(cfg,snapshot) as pool:
                while not STOP and not (state/"stop").exists() and (end is None or cursor<end):
                    boundary = cursor-cursor%cfg["batch"]+cfg["batch"]
                    upper = boundary if end is None else min(end,boundary)
                    with db:
                        gpu = process_batch(db,data,pool,gpu,offsets,cursor,upper,cfg,
                                            snapshot,manifest,metrics)
                        put_meta(db,"active_backend","gpu" if gpu else "cpu")
                    cursor = upper
                    if time.monotonic() >= next_review and not STOP and not (state/"stop").exists():
                        with db:
                            validation.validate_one(db,pool.workers[0],snapshot,state,manifest,
                                                    online=cfg.get("validation_online",False))
                        next_review = time.monotonic() + (30 if cfg.get("validation_online",False) else 5)
                    if time.monotonic()-last_report>=5:
                        report(db,state)
                        last_report = time.monotonic()
                    if end is None:
                        until = time.monotonic()+cfg["pause_seconds"]
                        while not STOP and not (state/"stop").exists() and time.monotonic()<until:
                            time.sleep(min(0.1,max(0,until-time.monotonic())))
        finally:
            if gpu:
                gpu.close()
            (state/"ready").unlink(missing_ok=True)
        report(db,state)
        print(f"checkpoint={cursor}",flush=True)


def audit_only(cfg,snapshot,state,batches):
    state.mkdir(parents=True,exist_ok=True)
    with (state/"worker.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db = disk_db(state)
        init_state(db)
        data = corpus_db(snapshot)
        total = 0
        with db:
            init_session(db,snapshot,cfg)
        with Pool(cfg,snapshot) as pool:
            for _ in range(batches):
                if STOP:
                    break
                with db:
                    n = audit(db,data,pool,snapshot,cfg)
                    counter(db,{"audited":n})
                total += n
                if not n:
                    break
        print(f"audited={total} audit_cursor={get_meta(db,'audit_cursor','')}")


def validate_only(cfg,snapshot,state,limit,online,retry):
    state.mkdir(parents=True,exist_ok=True)
    with (state/"worker.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db = disk_db(state)
        init_state(db)
        with db:
            manifest=init_session(db,snapshot,cfg)
        checked=set()
        with Pool(cfg,snapshot) as pool:
            for _ in range(limit):
                if STOP:
                    break
                with db:
                    outcome=validation.validate_one(db,pool.workers[0],snapshot,state,manifest,
                                                    online=online,retry=retry,exclude=checked)
                if outcome is None:
                    break
                key,status,reason=outcome
                checked.add(key)
                print(key[0],status,reason,flush=True)
                if online:
                    time.sleep(1)
        (state/"exports").mkdir(exist_ok=True)
        report(db,state)
        print(f"reviewed={len(checked)}")


def import_old(source,cfg,snapshot,state):
    old = sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True)
    old.row_factory = sqlite3.Row
    data = corpus_db(snapshot)
    db = disk_db(state)
    init_state(db)
    with Pool(cfg,snapshot) as pool, db:
        init_session(db,snapshot,cfg)
        for row in old.execute("SELECT * FROM history ORDER BY ticket"):
            target = data.execute("SELECT * FROM data WHERE uid=?",(row["uid"],)).fetchone()
            original = json.loads(row["evidence"])
            status = "missing_target"
            measured = None
            old_checked = False
            declared = re.search(r"^#offset\s+(-?\d+)", row["code"], re.M)
            if target and target["fp"] and target["off"] == (int(declared.group(1)) if declared else 0):
                old_target = original.get("target",{})
                old_cases = old_target.get("cases",[])
                offset = target["off"]
                if old_cases and old_cases[0][0] == offset:
                    old_out = pool.workers[0].evaluate(row["code"],offset,len(old_cases))
                    old_checked = good(old_out,tuple(value for _,value in old_cases))
                result = pool.workers[0].evaluate(row["code"],offset,len(terms(target)),3)
                if good(result,terms(target)):
                    status = "reverified_known" if target["known"] else "reverified_legacy"
                    measured = {k:getattr(result,k) for k in ("length","steps","ns")}
                else:
                    status = "revalidation_failed"
            record = {"legacy_evidence":original,"legacy_utc":row["utc"],"current":measured,
                      "legacy_terms_verified":old_checked,
                      "current_source":target["source"] if target else None}
            db.execute("INSERT OR REPLACE INTO legacy VALUES(?,?,?,?,?)",
                       (row["uid"],row["hash"],row["code"],status,json.dumps(record,ensure_ascii=False)))
            print(row["uid"],status,f"legacy_terms_verified={old_checked}")
    (state/"exports").mkdir(exist_ok=True)
    report(db,state)


def export_result(db,uid,selected):
    if selected:
        if not re.fullmatch("[0-9a-f]{1,64}",selected):
            raise ValueError("Invalid hash")
        rows = list(db.execute("SELECT * FROM results WHERE uid=? AND hash LIKE ?",
                               (uid,selected+"%")))
        if len(rows)!=1:
            raise ValueError("Hash must match exactly one result")
        return rows[0]
    row = best_result(db,uid)
    if row is None:
        raise ValueError("No primary result for this ID")
    return row


def main():
    signal.signal(signal.SIGINT,stop)
    signal.signal(signal.SIGTERM,stop)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config",type=Path,default=ROOT/"config.json")
    commands = parser.add_subparsers(dest="command",required=True)
    for name in ("state","status","report"):
        commands.add_parser(name)
    runner = commands.add_parser("search")
    runner.add_argument("--count",type=int)
    runner.add_argument("--gpu",action="store_true")
    runner.add_argument("--cpu",action="store_true")
    audit_cmd = commands.add_parser("audit")
    audit_cmd.add_argument("--batches",type=int,default=25)
    reviewer = commands.add_parser("validate")
    reviewer.add_argument("--limit",type=int,default=8)
    reviewer.add_argument("--online",action="store_true")
    reviewer.add_argument("--retry",action="store_true")
    importer = commands.add_parser("import-v1")
    importer.add_argument("database",type=Path)
    for name in ("export","replay"):
        sub = commands.add_parser(name)
        sub.add_argument("uid")
        sub.add_argument("--hash")
    args = parser.parse_args()
    cfg,snapshot,state = config(args.config.resolve())
    if args.command == "state":
        print(state)
    elif args.command == "status":
        if (state/"search.sqlite3").is_file():
            db = disk_db(state)
            print("backend="+get_meta(db,"active_backend","cpu"),
                  "checkpoint="+get_meta(db,"cursor","0"))
            print(dict(db.execute("SELECT kind,n FROM counters")))
            print("extended_verified="+str(db.execute("SELECT count(*) FROM results").fetchone()[0]))
            print("review="+str(dict(db.execute("SELECT status,count(*) FROM review_queue GROUP BY status"))))
            print("quarantine="+str(db.execute("SELECT count(*) FROM quarantine").fetchone()[0]))
            print(state/"atlas.html")
    elif args.command == "search":
        if args.count is not None and args.count<1:
            raise ValueError("Count must be positive")
        if args.gpu or args.cpu:
            cfg["backend"] = "cpu" if args.cpu else "gpu"
        search(cfg,snapshot,state,args.count)
    elif args.command == "audit":
        if args.batches<1:
            raise ValueError("Audit batches must be positive")
        audit_only(cfg,snapshot,state,args.batches)
    elif args.command == "validate":
        if not 1<=args.limit<=32:
            raise ValueError("Validation limit must be 1–32")
        validate_only(cfg,snapshot,state,args.limit,args.online,args.retry)
    elif args.command == "import-v1":
        state.mkdir(parents=True,exist_ok=True)
        with (state/"worker.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            import_old(args.database,cfg,snapshot,state)
    elif args.command == "report":
        print(state/"atlas.html")
    else:
        row = export_result(disk_db(state),args.uid,args.hash)
        if args.command=="export":
            print(row["code"],end="")
            return
        evidence = json.loads(row["evidence"])
        if json.loads((snapshot/"manifest.json").read_text()) != evidence["snapshot"]:
            raise ValueError("Replay requires the archived data snapshot")
        cfg.update(evidence["limits"])
        expected = tuple(map(int,evidence["terms"]))
        with Pool(cfg,snapshot) as pool:
            worker = pool.workers[0]
            for label,code in (("candidate",row["code"]),("previous",evidence["previous"]),
                    ("reference", (evidence["reference"] or {}).get("code"))):
                if code is None:
                    continue
                samples = [worker.evaluate(code,evidence["offset"],len(expected),5) for _ in range(5)]
                if not all(good(result,expected) for result in samples):
                    raise ValueError(label+" failed native replay")
                score = samples[0]
                if label=="candidate" and (score.length,score.steps)!=(row["length"],row["steps"]):
                    raise ValueError("Candidate metric mismatch")
                print(label,score.length,score.steps,f"{median(v.ns for v in samples)/1000:.2f} µs",
                      "\n"+code.rstrip())
            extended=evidence["extended"]
            metrics=validation.evaluate_cases(worker,row["code"],extended["cases"])
            if metrics!=extended["metrics"]:
                raise ValueError("Extended metrics mismatch")
            print("extended finite replay PASS",extended["count"],"terms; not a proof")


if __name__ == "__main__":
    try:
        main()
    except (OSError,ValueError,KeyError,sqlite3.Error) as e:
        raise SystemExit(str(e)) from e
