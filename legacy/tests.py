"""Deterministic integration tests and fixed-corpus early-exit measurement."""
import json
from pathlib import Path
import platform
import random
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
import time

from miner import ROOT, evaluate, load, probe, sandbox, stock


def invoke(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True, timeout=60).strip()


def cli(config, *args):
    return invoke(sys.executable, "miner.py", "--config", str(config), *args)


def fixture(root, cfg, targets):
    base = root / "slow.asm"
    base.write_text("pow $0,2\nadd $0,0\nmov $1,$0\n")
    (root / "tri.b").write_text("".join(
        f"{i} {i * (i + 1) // 2}\n" for i in range(1, 65)))
    manifest = [
        dict(id="A000290", name="平方数受控优化", oracle="squares", offset=0,
             reference=base.name),
        dict(id="A000225", name="2 的幂减一受控发现", oracle="mersenne", offset=0),
        dict(id="A000217", name="三角数偏移交叉校验", offset=1, bfile="tri.b",
             source="测试脚本独立生成的数据"),
    ]
    (root / "targets.json").write_text(json.dumps(manifest, ensure_ascii=False))
    config = root / "config.json"
    cfg = {**cfg, "targets": "targets.json", "state_dir": "state"}
    config.write_text(json.dumps(cfg))
    cfg, test_targets, state = load(config)
    cfg["_tmp"] = str(root)

    for target in targets.values():
        if target["reference"]:
            assert evaluate(target["reference"], target, cfg)[0] == "match"
    offset_program = root / "offset.asm"
    offset_program.write_text("#offset 1\nadd $0,1\nbin $0,2\n")
    assert stock(offset_program, test_targets["A000217"]["cases"], cfg) == "match"
    assert evaluate(offset_program.read_text(), test_targets["A000217"], cfg)[0] == "match"
    target = targets["A000290"]
    assert evaluate("min $0,7\npow $0,2\n", target, cfg)[0] == "holdout_mismatch"
    assert evaluate("add $0,1\n", target, cfg)[0] == "mismatch"
    assert evaluate("garbage $0,1\n", target, cfg)[0] == "error"
    assert evaluate("div $0,0\n", target, cfg)[0] == "error"
    assert evaluate("mov $10000,1\n", target, cfg)[0] == "resource"
    assert evaluate("mov $1,1000000\nlpb $1\nsub $1,1\nlpe\n", target, cfg)[0] == "resource"
    assert evaluate("seq $0,45\n", target, cfg)[0] == "error"
    assert sandbox(["sleep", "2"], {**cfg, "timeout_seconds": 0.1})[0] == "timeout"
    print("PASS: upstream refs, offset b-file, false prefix match, runtime errors, "
          "step/cell limits, external-call rejection, wall timeout", flush=True)

    assert cli(config, "search", "--count", "600") == "checkpoint=600"
    assert cli(config, "search", "--count", "2400") == "checkpoint=3000"
    with sqlite3.connect(state / "search.sqlite3") as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        rows = db.execute("SELECT uid,length,steps FROM history ORDER BY ticket").fetchall()
        assert ("A000290", 1, 64) in rows, rows
        assert any(uid == "A000225" for uid, _, _ in rows), rows
        print("PASS: discoveries and improvements", rows)
    assert cli(config, "export", "A000290") == "pow $0,2"
    print(cli(config, "replay", "A000290"), flush=True)

    try:
        print(invoke("./start.sh", str(config)), flush=True)
        assert "已经运行" in invoke("./start.sh", str(config))
        assert "正在运行" in invoke("./status.sh", str(config))
        time.sleep(0.4)
    finally:
        print(invoke("./stop.sh", str(config)), flush=True)
    status = invoke("./status.sh", str(config))
    assert "未运行" in status
    cursor = int(status.split("checkpoint=")[1].split()[0])
    assert cursor > 3000
    assert cli(config, "search", "--count", "12") == f"checkpoint={cursor + 12}"
    print(f"PASS: background start, duplicate start, clean stop and resume "
          f"(background checkpoint {cursor})")
    return cfg


def benchmark(root, cfg, target):
    rng = random.Random(123)
    corpus = ["pow $0,2\n"]
    operations = ("add", "sub", "mul", "min", "max")
    for _ in range(95):
        lines = [f"{rng.choice(operations)} $0,{rng.randint(-8, 8)}"
                 for _ in range(rng.randint(3, 9))]
        corpus.append("\n".join(lines) + "\n")
    cases = target["cases"][:target["prefix"]]
    totals = {True: [], False: []}
    summaries = {}
    path = root / "bench.asm"
    for trial in range(6):
        for early in ([False, True] if trial % 2 == 0 else [True, False]):
            statuses = []
            steps = terms = inner = 0
            start = time.perf_counter()
            for code in corpus:
                path.write_text(code)
                status, work, count, elapsed = probe(path, cases, cfg, early, repeats=100)
                statuses.append(status)
                steps += work
                terms += count
                inner += elapsed
            totals[early].append(((time.perf_counter() - start)*1000, inner/1e6))
            summaries[early] = statuses, steps, terms
    assert summaries[True][0] == summaries[False][0]
    assert summaries[True][0].count("match") == 1
    assert summaries[True][0].count("mismatch") == 95
    assert summaries[True][1] < summaries[False][1]
    print("BENCH: 96 candidates; 8 prefix terms; 100 repeats per process; 6 paired trials")
    print("mode   terms/pass   steps/pass   median_eval_ms   median_total_ms")
    for early in (False, True):
        _, steps, terms = summaries[early]
        wall, core = map(median, zip(*totals[early]))
        mode = "early" if early else "full"
        print(f"{mode:5} {terms:11} {steps:12} {core:16.2f} {wall:17.2f}")


if __name__ == "__main__":
    print(f"Platform: {platform.machine()} {platform.system()} {platform.release()} "
          f"Python {platform.python_version()}", flush=True)
    defaults, targets, _ = load(ROOT / "config.json")
    with tempfile.TemporaryDirectory(prefix="test-", dir=ROOT) as folder:
        root = Path(folder)
        cfg = fixture(root, defaults, targets)
        benchmark(root, cfg, targets["A000290"])
    print("PASS: all tests")
