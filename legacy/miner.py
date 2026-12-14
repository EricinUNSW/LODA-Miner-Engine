"""Offline search with an upstream LODA interpreter and a SQLite archive."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import sqlite3
from statistics import median
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parent
OPS = ("mov", "add", "sub", "mul", "div", "pow", "mod", "bin", "trn")
SOURCES = tuple(map(str, range(-2, 9))) + ("$0", "$1", "$2")
STOP = False
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counts(kind TEXT PRIMARY KEY, count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS history(
    uid TEXT NOT NULL, ticket INTEGER PRIMARY KEY, hash TEXT NOT NULL,
    utc TEXT NOT NULL, code TEXT NOT NULL, length INTEGER NOT NULL,
    steps INTEGER NOT NULL, evidence TEXT NOT NULL,
    UNIQUE(uid, hash)
);
CREATE INDEX IF NOT EXISTS history_uid ON history(uid, ticket);
"""


def canonical(code):
    lines = (line.split(";", 1)[0].strip() for line in code.splitlines())
    return "".join(re.sub(r"\s*,\s*", ",", " ".join(line.split())) + "\n"
                   for line in lines if line)


def length(code):
    return sum(not line.startswith("#") for line in canonical(code).splitlines())


def digest(data):
    return hashlib.sha256(data.encode()).hexdigest()


def fibonacci(n):
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return a


ORACLES = {
    "identity": lambda n: n,
    "fibonacci": fibonacci,
    "powers2": lambda n: 2**n,
    "triangular": lambda n: n * (n + 1) // 2,
    "squares": lambda n: n*n,
    "mersenne": lambda n: 2**n - 1,
    "pentagonal": lambda n: n * (3*n - 1) // 2,
}


def load(path):
    cfg = json.loads(path.read_text())
    for key, low, high in [
        ("workers", 1, 32), ("batch", 1, 256), ("max_steps", 1, 10**8),
        ("max_cells", 1, 10**6), ("max_address_mib", 64, 4096),
    ]:
        if type(cfg[key]) is not int or not low <= cfg[key] <= high:
            raise ValueError(f"Invalid {key}: expected integer {low}–{high}")
    if not 0.1 <= cfg["timeout_seconds"] <= 60 or not 0 <= cfg["pause_seconds"] <= 60:
        raise ValueError("Invalid timeout or pause")
    if type(cfg["seed"]) is not int:
        raise ValueError("seed must be an integer")
    manifest = path.parent / cfg["targets"]
    targets = {}
    for entry in json.loads(manifest.read_text()):
        uid = entry["id"]
        start = entry["offset"]
        if not re.fullmatch(r"A[0-9]{6,}", uid) or uid in targets:
            raise ValueError(f"Invalid or duplicate OEIS ID {uid}")
        if type(start) is not int or not -10**7 <= start <= 10**7:
            raise ValueError("Invalid offset")
        prefix = entry.get("prefix", 8)
        if "bfile" in entry:
            cases = []
            count = entry.get("terms", 64)
            if not 4 <= count <= 256:
                raise ValueError("terms must be 4–256")
            with (manifest.parent / entry["bfile"]).open() as stream:
                for line in stream:
                    columns = line.partition("#")[0].split()
                    if columns:
                        index, value = map(int, columns)
                        cases.append((index, value))
                    if len(cases) >= count:
                        break
            source = entry["source"]
        else:
            count = entry.get("terms", 64)
            if not 0 <= start <= 256 or not 4 <= count <= 256:
                raise ValueError("Built-in oracle range exceeded")
            oracle = ORACLES[entry["oracle"]]
            cases = [(i, oracle(i)) for i in range(start, start + count)]
            source = "独立 Python 公式或递推 " + entry["oracle"]
        if (type(prefix) is not int or not 2 <= prefix <= len(cases)-2
                or [i for i, _ in cases] != list(range(start, start + len(cases)))):
            raise ValueError(f"{uid}: expected contiguous prefix and holdout")
        ref = (manifest.parent / entry["reference"]).read_text() if entry.get("reference") else None
        targets[uid] = dict(name=entry["name"], offset=start, prefix=prefix, cases=cases,
                            source=source, reference=ref)
    if not targets:
        raise ValueError("No targets")
    return cfg, targets, (path.parent / cfg["state_dir"]).resolve()


def sandbox(args, cfg, data=""):
    command = [
        "prlimit", f"--as={cfg['max_address_mib'] * 2**20}",
        f"--cpu={math.ceil(cfg['timeout_seconds']) + 1}", "--core=0",
        "--", *map(str, args),
    ]
    try:
        proc = subprocess.run(command, text=True, input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=cfg["timeout_seconds"],
                              cwd=ROOT, env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        return "timeout", ""
    if proc.returncode:
        output = proc.stdout.lower()
        if (proc.returncode in (-signal.SIGXCPU, -signal.SIGKILL)
                or any(word in output for word in
                       ("maximum number of steps", "maximum memory", "bad_alloc",
                        "cannot allocate memory", "address out of bounds",
                        "maximum number of used memory"))):
            return "resource", proc.stdout
        return "error", proc.stdout
    return "ok", proc.stdout


def probe(path, cases, cfg, early=True, repeats=1):
    expected = "".join(f"{i} {v}\n" for i, v in cases)
    status, output = sandbox(
        [ROOT / "bin/probe", path, cfg["max_steps"], cfg["max_cells"],
         "early" if early else "full", repeats], cfg, expected)
    if status != "ok":
        return status, 0, 0, 0
    match, steps, terms, elapsed = output.split()
    return match, int(steps), int(terms), int(elapsed)


def stock(path, cases, cfg):
    status, output = sandbox(
        [ROOT / "bin/loda", "eval", path, "-b", "-t", len(cases),
         "-c", cfg["max_steps"], "-m", cfg["max_cells"]], cfg)
    if status != "ok":
        return status
    try:
        got = [tuple(map(int, line.split())) for line in output.splitlines()]
    except ValueError:
        return "error"
    return "match" if got == cases else "holdout_mismatch"


def evaluate(code, target, cfg):
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=cfg["_tmp"]) as folder:
        path = Path(folder) / "program.asm"
        path.write_text(code)
        prefix = target["cases"][:target["prefix"]]
        status, _, _, _ = probe(path, prefix, cfg)
        if status != "match":
            return status, None
        status = stock(path, target["cases"], cfg)
        if status != "match":
            return "holdout_" + status.removeprefix("holdout_"), None
        status, steps, _, _ = probe(path, target["cases"], cfg, early=False)
        if status != "match":
            return "holdout_probe_" + status, None
        return status, (length(code), steps)


def random_op(rng):
    return f"{rng.choice(OPS)} ${rng.randrange(3)},{rng.choice(SOURCES)}"


def candidate(ticket, seed, offset, parent=None):
    rng = random.Random(f"{seed}:{ticket}")
    if parent is None or rng.randrange(5) == 0:
        forms = [
            [random_op(rng) for _ in range(rng.randint(1, 5))],
            [f"pow $0,{rng.randint(2, 8)}", f"add $0,{rng.randint(-2, 3)}"],
            [f"mov $1,{rng.randint(2, 8)}", "pow $1,$0", "mov $0,$1",
             f"add $0,{rng.randint(-3, 3)}"],
            ["mov $1,$0", f"mul $1,{rng.randint(1, 6)}",
             f"add $1,{rng.randint(-3, 3)}", "mul $0,$1",
             f"div $0,{rng.randint(1, 5)}"],
            [f"mul $0,{rng.randint(1, 8)}", f"add $0,{rng.randint(-3, 3)}"],
        ]
        lines, origin = rng.choice(forms), None
    else:
        lines = [line for line in canonical(parent).splitlines() if not line.startswith("#")]
        mutable = [i for i, line in enumerate(lines) if line.split()[0] not in ("lpb", "lpe")]
        if not mutable:
            lines.insert(0, random_op(rng))
        else:
            pos = rng.choice(mutable)
            action = rng.randrange(6)
            if action < 2:
                del lines[pos]
            elif action == 2:
                lines.insert(pos, random_op(rng))
            elif action == 3:
                lines[pos] = random_op(rng)
            else:
                opcode, _, args = lines[pos].partition(" ")
                if opcode in OPS and "," in args:
                    dst, _ = args.split(",", 1)
                    lines[pos] = f"{opcode} {dst},{rng.choice(SOURCES)}"
                else:
                    del lines[pos]
        origin = parent
    header = f"#offset {offset}\n" if offset else ""
    body = "\n".join(lines) if lines else "; Identity: output cell keeps the input"
    return header + body + "\n", origin


def connect(state):
    db = sqlite3.connect(state / "search.sqlite3")
    db.row_factory = sqlite3.Row
    return db


def latest(db):
    rows = db.execute("""
        SELECT h.* FROM history h JOIN
        (SELECT uid, max(ticket) AS t FROM history GROUP BY uid) k
        ON h.uid=k.uid AND h.ticket=k.t
    """)
    return {row["uid"]: row for row in rows}


def report(db, targets, state):
    lines = ["# 本地 LODA 搜索报告", "",
             "候选通过前缀及保留项校验后标为高可信。严格等价证明尚未生成。",
             "长度为指令条数，步数为固定输入集的上游解释器实测值。", "",
             "| 状态 | 数量 |", "|---|---:|"]
    lines.extend(f"| {key} | {count} |" for key, count in
                 db.execute("SELECT kind,count FROM counts ORDER BY kind"))
    best = latest(db)
    for uid, target in targets.items():
        mode = "优化" if target["reference"] else "发现"
        values = ", ".join(str(v) for _, v in target["cases"][:target["prefix"]])
        lines.extend(["", f"## {uid} {target['name']} · {mode}",
                      f"首批数列项为 {values}。数据来源为 {target['source']}。"])
        if uid not in best:
            lines.append("等待通过保留项验证的发现或改进。")
            continue
        row = best[uid]
        lines.extend([f"当前候选 {row['hash'][:12]}。", "~~~asm", row["code"].rstrip(),
                      "~~~", "", "| UTC | 工单 | 候选 | 上一实现长度/步数 | 新长度/步数 |",
                      "|---|---:|---|---:|---:|"])
        for item in db.execute("SELECT * FROM history WHERE uid=? ORDER BY ticket", (uid,)):
            previous = json.loads(item["evidence"])["previous_score"]
            before = "/".join(map(str, previous)) if previous else "无"
            lines.append(f"| {item['utc']} | {item['ticket']} | {item['hash'][:12]} "
                         f"| {before} | {item['length']}/{item['steps']} |")
    temp = state / "report.tmp"
    temp.write_text("\n".join(lines) + "\n")
    temp.replace(state / "report.md")


def request_stop(*_):
    global STOP
    STOP = True


def search(cfg, targets, state, limit):
    binaries = [ROOT / "bin" / name for name in ("loda", "probe")]
    if not all(path.is_file() for path in binaries):
        raise ValueError("Run ./install.sh first")
    checksums = [hashlib.sha256(path.read_bytes()).hexdigest() for path in binaries]
    settings = {k: v for k, v in cfg.items() if k not in ("workers", "pause_seconds")}
    fingerprint = digest(json.dumps([settings, targets, checksums,
                         hashlib.sha256(Path(__file__).read_bytes()).hexdigest()]))
    cfg["_tmp"] = str(state)
    db = connect(state)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    row = db.execute("SELECT value FROM meta WHERE key='fingerprint'").fetchone()
    if row and row[0] != fingerprint:
        raise ValueError("Search inputs changed. Choose a fresh state_dir")
    scores = {}
    for uid, target in targets.items():
        ref = target["reference"]
        if ref is not None:
            status, score = evaluate(ref, target, cfg)
            if status != "match":
                raise ValueError(f"{uid}: reference failed validation ({status})")
            scores[uid] = score
    with db:
        db.execute("INSERT OR IGNORE INTO meta VALUES ('fingerprint',?)", (fingerprint,))
        db.execute("INSERT OR IGNORE INTO meta VALUES ('cursor','0')")
    cursor = int(db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
    best = latest(db)
    report(db, targets, state)
    last_report = time.monotonic()
    ids = tuple(targets)
    recent = {}
    end = cursor + limit if limit is not None else None
    ready = state / "ready"
    ready.touch()
    with ThreadPoolExecutor(max_workers=cfg["workers"]) as pool:
        while not STOP and not (state / "stop").exists() and (end is None or cursor < end):
            batch_end = cursor + cfg["batch"] if end is None else min(cursor + cfg["batch"], end)
            counts = Counter()
            jobs = []
            for ticket in range(cursor, batch_end):
                uid = ids[ticket % len(ids)]
                target = targets[uid]
                parent = best[uid]["code"] if uid in best else target["reference"]
                code, origin = candidate(ticket, cfg["seed"], target["offset"], parent)
                key = uid, digest(canonical(code))
                if length(code) > max(48, length(parent or "") + 1):
                    counts["filtered"] += 1
                    continue
                if key in recent:
                    counts["duplicate"] += 1
                    continue
                recent[key] = None
                if len(recent) > 4096:
                    recent.pop(next(iter(recent)))
                jobs.append((ticket, uid, code, origin,
                             pool.submit(evaluate, code, target, cfg)))
            with db:
                for ticket, uid, code, origin, job in jobs:
                    status, score = job.result()
                    counts[status] += 1
                    if status != "match":
                        continue
                    prior = best.get(uid)
                    old = (prior["length"], prior["steps"]) if prior else scores.get(uid)
                    if old and (score == old or any(a > b for a, b in zip(score, old))):
                        continue
                    target = targets[uid]
                    evidence = dict(target=target, cfg=settings, parent=origin,
                                    previous=prior["code"] if prior else target["reference"],
                                    previous_score=old, baseline_score=scores.get(uid),
                                    status="verified_finite", proof=None, engines=checksums)
                    utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    db.execute("INSERT INTO history VALUES (?,?,?,?,?,?,?,?)",
                               (uid, ticket, digest(code), utc, code, *score,
                                json.dumps(evidence, ensure_ascii=False)))
                    best[uid] = dict(code=code, length=score[0], steps=score[1])
                    counts["saved"] += 1
                for kind, count in counts.items():
                    db.execute("""INSERT INTO counts VALUES (?,?)
                                 ON CONFLICT(kind) DO UPDATE SET count=count+excluded.count""",
                               (kind, count))
                db.execute("UPDATE meta SET value=? WHERE key='cursor'", (str(batch_end),))
            cursor = batch_end
            if counts["saved"] or time.monotonic() - last_report >= 15:
                report(db, targets, state)
                last_report = time.monotonic()
            if end is None:
                until = time.monotonic() + cfg["pause_seconds"]
                while time.monotonic() < until and not STOP and not (state / "stop").exists():
                    time.sleep(min(0.1, max(0, until-time.monotonic())))
    report(db, targets, state)
    print(f"checkpoint={cursor}", flush=True)


def result(state, uid, selected):
    db = connect(state)
    if selected:
        if not re.fullmatch(r"[0-9a-f]{1,64}", selected):
            raise ValueError("Invalid digest")
        rows = db.execute("SELECT * FROM history WHERE uid=? AND hash LIKE ?",
                          (uid, selected + "%")).fetchall()
        if len(rows) != 1:
            raise ValueError("Digest must select exactly one candidate")
        row = rows[0]
    else:
        row = latest(db).get(uid)
    if row is None:
        raise ValueError("No saved implementation")
    return row


def replay(state, row):
    uid = row["uid"]
    evidence = json.loads(row["evidence"])
    target, cfg = evidence["target"], evidence["cfg"]
    target["cases"] = [tuple(case) for case in target["cases"]]
    cfg["_tmp"] = str(state)
    print(f"{uid} {row['hash']} | {target['source']}")
    variants = [("reference", target["reference"], evidence["baseline_score"]),
                ("previous", evidence["previous"], evidence["previous_score"]),
                ("candidate", row["code"], [row["length"], row["steps"]])]
    variants = [variant for variant in variants if variant[1] is not None]
    samples = {label: [] for label, _, _ in variants}
    for label, code, saved in variants:
        status, score = evaluate(code, target, cfg)
        if status != "match" or list(score) != saved:
            raise ValueError(f"{label}: replay differs from archived result ({status}, {score})")
    with tempfile.TemporaryDirectory(dir=state) as folder:
        path = Path(folder) / "replay.asm"
        repeats = 20
        for trial in range(6):
            ordered = variants if trial % 2 == 0 else reversed(variants)
            for label, code, _ in ordered:
                path.write_text(code)
                status, _, _, elapsed = probe(path, target["cases"], cfg, False, repeats)
                if status != "match":
                    raise ValueError(f"timing {label}: {status}")
                samples[label].append(elapsed / repeats / 1000)
    for label, code, (size, steps) in variants:
        print(f"\n{label}: instructions={size} steps={steps} "
              f"median_us_per_suite={median(samples[label]):.2f}\n{code.rstrip()}")


def main():
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("state")
    commands.add_parser("status")
    run = commands.add_parser("search")
    run.add_argument("--count", type=int)
    for command in ("replay", "export"):
        show = commands.add_parser(command)
        show.add_argument("id")
        show.add_argument("--digest")
    args = parser.parse_args()
    cfg, targets, state = load(args.config.resolve())
    if args.command == "state":
        print(state)
    elif args.command == "status":
        if (state / "search.sqlite3").exists():
            db = connect(state)
            print(dict(db.execute("SELECT kind,count FROM counts")))
            row = db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()
            print(f"checkpoint={row[0] if row else 0}  {state / 'report.md'}")
    elif args.command in ("replay", "export"):
        if not (state / "search.sqlite3").is_file():
            raise ValueError("No saved search state")
        row = result(state, args.id, args.digest)
        if args.command == "export":
            print(row["code"], end="")
        else:
            replay(state, row)
    else:
        if args.count is not None and args.count < 1:
            raise ValueError("count must be positive")
        state.mkdir(parents=True, exist_ok=True)
        with (state / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (state / "stop").unlink(missing_ok=True)
            (state / "ready").unlink(missing_ok=True)
            try:
                search(cfg, targets, state, args.count)
            finally:
                (state / "ready").unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        raise SystemExit(str(error)) from error
