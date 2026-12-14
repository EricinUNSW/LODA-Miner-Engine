"""Bounded persistent worker pool. One process per lane, one request in flight."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import selectors
import subprocess
import time
from dataclasses import dataclass

ROOT = Path(__file__).resolve().parent


def packed(code):
    return code.encode().hex() or "-"


@dataclass
class Evaluation:
    length: int
    steps: int
    ns: int
    values: tuple


class Worker:
    def __init__(self, config, snapshot):
        self.config = config
        self.snapshot = snapshot
        self.process = None
        self.restarts = 0
        self.buffer = b""

    def start(self):
        cfg = self.config
        self.process = subprocess.Popen(
            ["prlimit", f"--as={cfg['max_address_mib'] * 2**20}", "--core=0",
             "--", ROOT / "bin/worker", str(cfg["max_steps"]), str(cfg["max_cells"]),
             str(self.snapshot)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, cwd=ROOT, env={**os.environ, "LC_ALL":"C",
                                     "LODA_HOME":str(self.snapshot)})
        os.set_blocking(self.process.stdin.fileno(), False)
        self.buffer = b""

    def close(self):
        if self.process:
            self.process.kill()
            self.process.wait()
            self.process.stdin.close()
            self.process.stdout.close()
            self.process = None

    def call(self, request):
        if self.process is None:
            self.start()
        process = self.process
        deadline = time.monotonic() + self.config["timeout_seconds"]
        payload = memoryview((request + "\n").encode())
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, "read")
                selector.register(process.stdin, selectors.EVENT_WRITE, "write")
                while b"\n" not in self.buffer:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    for key, _ in selector.select(remaining):
                        if key.data == "write":
                            try:
                                payload = payload[os.write(key.fd, payload):]
                            except BlockingIOError:
                                continue
                            if not payload:
                                selector.unregister(process.stdin)
                        else:
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                raise BrokenPipeError
                            self.buffer += chunk
                            if len(self.buffer) > 2**22:
                                raise BrokenPipeError
            row, self.buffer = self.buffer.split(b"\n", 1)
            return row.decode().split()
        except (TimeoutError, OSError):
            result = "timeout" if time.monotonic() >= deadline else "worker_failure"
            self.close()
            self.restarts += 1
            return [result]

    def generate(self, seed, mode, code="", donor=""):
        row = self.call(f"g {packed(code)} {seed & 0xffffffff} {seed >> 32} {mode} {packed(donor)}")
        if row[0] == "g":
            return bytes.fromhex(row[1]).decode() if row[1] != "-" else ""
        return None

    def canon(self, code):
        row = self.call("c " + packed(code))
        if row[0] == "g":
            return bytes.fromhex(row[1]).decode() if row[1] != "-" else ""
        return None

    def evaluate(self, code, offset, count, repeats=1, expected=()):
        matched = " ".join(map(str,expected))
        row = self.call(f"e {packed(code)} {offset} {count} {repeats} {matched}")
        if row[0] == "x":
            message = bytes.fromhex(row[1]).decode(errors="replace").lower()
            if any(word in message for word in ("exceeded", "out of bounds", "bad_alloc", "output limit")):
                return "resource"
            return "error"
        if row[0] == "m":
            return "mismatch"
        if row[0] != "e":
            return row[0]
        try:
            return Evaluation(*map(int, row[1:4]), tuple(map(int, row[4:])))
        except ValueError:
            return "non_integer"


class Pool:
    def __init__(self, cfg, snapshot):
        self.workers = [Worker(cfg, snapshot) for _ in range(cfg["workers"])]
        self.executor = ThreadPoolExecutor(max_workers=len(self.workers))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.executor.shutdown()
        for worker in self.workers:
            worker.close()

    def batch(self, function, jobs):
        n = len(self.workers)
        def lane(worker, chunk):
            return [function(worker, job) for job in chunk]
        futures = [self.executor.submit(lane, w, jobs[i::n])
                   for i, w in enumerate(self.workers)]
        results = [future.result() for future in futures]
        return [results[i % n][i // n] for i in range(len(jobs))]
