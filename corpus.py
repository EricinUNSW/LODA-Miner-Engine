"""Build or open an immutable local OEIS/LODA data snapshot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parent
LODA_REV = "f1b383b2344ab03ae8f79f41289360a6bd4394bd"
OEIS_REV = "1adc65f9f1fda16f4c380b63a2d49e283518ee11"
OEIS_URL = "https://github.com/oeis/oeisdata.git"
LODA_URL = "https://github.com/loda-lang/loda-programs.git"
UID = re.compile(r"A[0-9]{6,}")
DATA_SCHEMA = """
CREATE TABLE data(uid TEXT PRIMARY KEY, name TEXT NOT NULL, off INTEGER,
  terms TEXT NOT NULL, fp TEXT, source TEXT NOT NULL, known INTEGER NOT NULL);
CREATE INDEX fingerprints ON data(off, fp) WHERE fp IS NOT NULL;
CREATE TABLE offsets(off INTEGER PRIMARY KEY, count INTEGER NOT NULL);
"""


def fingerprint(values):
    return hashlib.sha256(",".join(map(str, values)).encode()).hexdigest()[:32]


def sha(path):
    with path.open("rb") as stream:
        result = hashlib.sha256()
        for chunk in iter(lambda: stream.read(2**20), b""):
            result.update(chunk)
        return result.hexdigest()


def program_path(snapshot, uid):
    return snapshot / "oeis" / f"{int(uid[1:]) // 1000:03}" / (uid + ".asm")


def source_repo(path, url, revision):
    if not (path / ".git").is_dir():
        subprocess.run(["git", "init", "-q", path], check=True)
    if subprocess.run(["git", "-C", path, "cat-file", "-e", revision],
                      stderr=subprocess.DEVNULL).returncode:
        subprocess.run(["git", "-C", path, "fetch", "--depth=1", url, revision], check=True)


def prepare_programs(snapshot, repo):
    source_repo(repo, LODA_URL, LODA_REV)
    if (snapshot / "OEIS-PROGRAMS-REV").exists():
        if (snapshot / "OEIS-PROGRAMS-REV").read_text().strip() != LODA_REV:
            raise ValueError("program revision differs")
        return
    with subprocess.Popen(["git", "-C", repo, "archive", LODA_REV, "oeis", "LICENSE"],
                          stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for item in archive:
                path = Path(item.name)
                if path.is_absolute() or ".." in path.parts or not (item.isdir() or item.isfile()):
                    raise ValueError("Invalid archive entry")
                archive.extract(item, snapshot)
        if process.wait():
            raise ValueError("Program extraction failed")
    (snapshot / "OEIS-PROGRAMS-REV").write_text(LODA_REV + "\n")


def read_bfile(path, offset, terms, limit):
    values = []
    with path.open() as stream:
        for line in stream:
            fields = line.partition("#")[0].split()
            if not fields:
                continue
            index, value = map(int, fields)
            if index < offset and not values:
                continue
            if index != offset + len(values):
                break
            values.append(value)
            if len(values) == limit:
                break
    overlap = min(len(values), len(terms))
    if not overlap or values[:overlap] != terms[:overlap]:
        raise ValueError(f"B-file does not agree with the primary source: {path}")
    return values if len(values) > len(terms) else terms


def records_from_git(repo, rev):
    """Stream official entry files, retaining their offset, name and listed terms."""
    with subprocess.Popen(["git", "-C", repo, "archive", rev, "seq"],
                          stdout=subprocess.PIPE) as process:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for item in archive:
                uid = Path(item.name).stem
                if not item.isfile() or not UID.fullmatch(uid):
                    continue
                terms, name, offset = [], "", None
                for raw in archive.extractfile(item):
                    line = raw.decode("utf-8", errors="replace").rstrip()
                    parts = line.split(" ", 2)
                    if len(parts) != 3 or parts[1] != uid:
                        continue
                    body = parts[2]
                    if line[:2] in ("%S", "%T", "%U"):
                        terms.extend(body.strip(",").split(","))
                    elif line[:2] == "%N":
                        name = body
                    elif line[:2] == "%O":
                        offset = int(body.split(",")[0])
                if terms:
                    yield uid, name, offset, terms
        if process.wait():
            raise ValueError("OEIS archive stream failed")


def fixture():
    old = json.loads((ROOT / "data/targets.json").read_text())
    a, b = 0, 1
    fib = []
    for _ in range(64):
        fib.append(a)
        a, b = b, a+b
    values = {
        "A000045":fib, "A000079":[2**n for n in range(64)],
        "A000217":[n*(n+1)//2 for n in range(64)],
        "A000290":[n*n for n in range(64)],
        "A000225":[2**n-1 for n in range(64)],
        "A000326":[n*(3*n-1)//2 for n in range(64)],
        "A001477":list(range(64)),
    }
    for row in old:
        uid = row["id"]
        yield uid, row["name"], row["offset"], values[uid]


def build(snapshot, records, provenance, prefix=8, minimum=12, maximum=64):
    snapshot.mkdir(parents=True, exist_ok=True)
    temp = snapshot / "index.pending"
    temp.unlink(missing_ok=True)
    with sqlite3.connect(temp) as db:
        db.executescript(DATA_SCHEMA)
        rows = []
        for uid, name, offset, values in records:
            if not UID.fullmatch(uid):
                continue
            try:
                terms = [int(x) for x in values[:maximum]]
            except ValueError:
                continue
            source = provenance["source"]
            b_file = snapshot / "bfiles" / ("b" + uid[1:] + ".txt")
            if offset is not None and b_file.is_file():
                extended = read_bfile(b_file, offset, terms, maximum)
                if len(extended) > len(terms):
                    source += f"; OEIS b-file sha256={sha(b_file)}; original_terms={len(terms)}"
                    terms = extended
            eligible = offset is not None and len(terms) >= prefix + minimum
            rows.append((uid, name, offset, json.dumps(list(map(str, terms))),
                         fingerprint(terms[:prefix]) if eligible else None,
                         source, program_path(snapshot, uid).is_file()))
            if len(rows) >= 2000:
                db.executemany("INSERT INTO data VALUES(?,?,?,?,?,?,?)", rows)
                rows.clear()
        db.executemany("INSERT INTO data VALUES(?,?,?,?,?,?,?)", rows)
        db.execute("INSERT INTO offsets SELECT off,count(*) FROM data WHERE fp IS NOT NULL GROUP BY off")
        totals = db.execute("SELECT count(*),count(fp),sum(off IS NULL),sum(known) FROM data").fetchone()
    os.replace(temp, snapshot / "index.sqlite3")
    meta = {**provenance, "prefix":prefix, "min_holdout":minimum, "max_terms":maximum,
            "index_sha256":sha(snapshot / "index.sqlite3"),
            "totals":dict(zip(("total","indexed","missing_offset","known"), totals))}
    (snapshot / "manifest.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(meta, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, default=ROOT / "snapshot")
    parser.add_argument("--program-repo", type=Path)
    parser.add_argument("--oeis-repo", type=Path)
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--bfile", action="append", default=[])
    args = parser.parse_args()
    root = args.snapshot.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / "manifest.json").exists():
        raise ValueError("Use a new snapshot directory; existing snapshot is immutable")
    if args.fixture:
        import shutil
        refs = {
            "A000225":"mov $1,2\npow $1,$0\nsub $1,1\nmov $0,$1\n",
            "A000326":"mul $0,3\nbin $0,2\ndiv $0,3\n",
        }
        for uid, code in refs.items():
            path = program_path(root, uid)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(code)
        for source in (ROOT / "data").glob("A*.asm"):
            path = program_path(root, source.stem)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, path)
        build(root, fixture(), {"source":"独立公式测试数据", "fixture":True,
                               "program_revision":LODA_REV})
        return
    repos = root / "sources"
    repos.mkdir(exist_ok=True)
    loda_repo = args.program_repo or repos / "loda"
    oeis_repo = args.oeis_repo or repos / "oeis"
    prepare_programs(root, loda_repo)
    source_repo(oeis_repo, OEIS_URL, OEIS_REV)
    for uid in args.bfile:
        if not UID.fullmatch(uid):
            raise ValueError("Invalid OEIS identifier")
        folder = root / "bfiles"
        folder.mkdir(exist_ok=True)
        dest = folder / ("b" + uid[1:] + ".txt")
        pointer = subprocess.check_output(["git","-C",oeis_repo,"show",
                                         f"{OEIS_REV}:files/{uid[:4]}/{dest.name}"])
        expected = re.search(rb"^oid sha256:([0-9a-f]{64})$",pointer,re.M)
        if expected is None:
            raise ValueError(f"No pinned OEIS b-file object for {uid}")
        temp = dest.with_suffix(".partial")
        try:
            subprocess.run(["curl","--fail","--silent","--show-error","--location",
                            "--retry","2","--max-time","60","--output",temp,
                            f"https://oeis.org/{uid}/{dest.name}"],check=True)
            if sha(temp) != expected[1].decode():
                raise ValueError(f"Live b-file has changed relative to snapshot for {uid}")
            temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)
    for filename in ("LICENSE","time.txt"):
        contents = subprocess.check_output(["git","-C",oeis_repo,"show",f"{OEIS_REV}:{filename}"])
        (root / ("OEIS-" + filename)).write_bytes(contents)
    build(root, records_from_git(oeis_repo, OEIS_REV),
          {"source":f"OEIS official data git {OEIS_REV}", "oeis_revision":OEIS_REV,
           "oeis_url":OEIS_URL, "program_revision":LODA_REV, "program_url":LODA_URL,
           "oeis_license":"CC BY-SA 4.0", "program_license":"Apache-2.0"})


if __name__ == "__main__":
    main()
