"""Optional CUDA Driver API + NVRTC prefix backend. No context in CPU mode."""
from collections import defaultdict
import ctypes as C
import os
import re
import sys
import time

from backend import ROOT

OPS = {"mov":0, "add":1, "sub":2, "mul":3}
INSTRUCTION = re.compile(r"([a-z]+)\s+\$([0-9]+)\s*,\s*(\$?)(-?[0-9]+)")
I64 = C.c_longlong


def encode(code):
    ops = []
    for line in code.splitlines():
        line = line.partition(";")[0].strip()
        if not line or line.startswith("#offset "):
            continue
        match = INSTRUCTION.fullmatch(line)
        if not match:
            return None
        op, dest, direct, source = match.groups()
        dest, source = int(dest), int(source)
        if (op not in OPS or not 0 <= dest < 8 or (direct and not 0 <= source < 8)
                or not -(2**63) <= source < 2**63):
            return None
        ops.append((OPS[op], dest, bool(direct), source))
    return ops if len(ops) <= 32 else None


def array(values):
    values = list(values)
    return (I64 * len(values))(*values)


class HostFilter:
    def __init__(self):
        self.lib = C.CDLL(str(ROOT / "bin/safe_host.so"))
        self.lib.filter_host.argtypes = (C.POINTER(I64), C.c_int, I64, C.c_int, C.POINTER(I64))

    def filter(self, programs, count):
        results = []
        for code, offset in programs:
            ops = encode(code)
            out = (I64 * count)()
            if ops is None or not self.lib.filter_host(
                    array(x for op in ops for x in op), len(ops), offset, count, out):
                results.append(None)
            else:
                results.append(tuple(out))
        return results


class CUDAFilter:
    def __init__(self, cfg):
        self.batch = cfg["gpu_batch"]
        self.limit = cfg["gpu_max_mib"] * 2**20
        self.duty = cfg["gpu_duty"]
        self.max_steps = cfg["max_steps"]
        self.max_cells = cfg["max_cells"]
        self.driver = C.CDLL("libcuda.so.1")
        if hasattr(self.driver, "cuGetErrorName"):
            self.driver.cuGetErrorName.argtypes = (C.c_int, C.POINTER(C.c_char_p))
        self.context = C.c_void_p()
        self.module = C.c_void_p()
        self.function = C.c_void_p()
        self.call("cuInit", 0)
        device = C.c_int()
        self.call("cuDeviceGet", C.byref(device), 0)
        try:
            self.call("cuCtxCreate_v2", C.byref(self.context), 0, device)
            ptx = self.compile()
            self.call("cuModuleLoadData", C.byref(self.module), C.cast(ptx, C.c_void_p))
            self.call("cuModuleGetFunction", C.byref(self.function), self.module,
                      C.c_char_p(b"prefix_filter"))
        except Exception:
            self.close()
            raise

    def call(self, name, *args):
        result = getattr(self.driver, name)(*args)
        if result:
            message = C.c_char_p()
            self.driver.cuGetErrorName(result, C.byref(message))
            raise RuntimeError(f"{name}: {message.value or result}")

    @staticmethod
    def compile():
        path = os.environ.get("LODA_NVRTC")
        if not path:
            candidates = [ROOT / ".cuda/nvidia/cuda_nvrtc/lib/libnvrtc.so.12"]
            from pathlib import Path
            candidates.extend(Path(p) / "nvidia/cuda_nvrtc/lib/libnvrtc.so.12" for p in sys.path)
            path = next((str(p) for p in candidates if p.is_file()), "libnvrtc.so.12")
        lib = C.CDLL(path)
        program = C.c_void_p()
        source = (ROOT / "safe_vm.h").read_bytes() + b"\n" + (ROOT / "filter.cu").read_bytes()
        if lib.nvrtcCreateProgram(C.byref(program), C.c_char_p(source),
                                  C.c_char_p(b"filter.cu"), 0, None, None):
            raise RuntimeError("nvrtcCreateProgram failed")
        try:
            options = (C.c_char_p * 2)(b"--std=c++17", b"--gpu-architecture=compute_75")
            if lib.nvrtcCompileProgram(program, len(options), options):
                size = C.c_size_t()
                lib.nvrtcGetProgramLogSize(program, C.byref(size))
                log = C.create_string_buffer(size.value)
                lib.nvrtcGetProgramLog(program, log)
                raise RuntimeError(log.value.decode(errors="replace"))
            size = C.c_size_t()
            if lib.nvrtcGetPTXSize(program, C.byref(size)):
                raise RuntimeError("nvrtcGetPTXSize failed")
            ptx = C.create_string_buffer(size.value)
            if lib.nvrtcGetPTX(program, ptx):
                raise RuntimeError("nvrtcGetPTX failed")
            return ptx
        finally:
            lib.nvrtcDestroyProgram(C.byref(program))

    def close(self):
        if self.context.value:
            self.driver.cuCtxDestroy_v2(self.context)
            self.context = C.c_void_p()

    def _batch(self, group, count, length):
        ops = array(x for _, program, _ in group for op in program for x in op)
        offsets = array(off for _, _, off in group)
        n = len(group) * count
        out, flags = (I64*n)(), (C.c_ubyte*n)()
        buffers = []
        host = (ops, offsets, out, flags)
        if sum(max(1, C.sizeof(buf)) for buf in host) > self.limit:
            return [None] * len(group)
        started = time.monotonic()
        try:
            for i, buf in enumerate(host):
                ptr = C.c_uint64()
                self.call("cuMemAlloc_v2", C.byref(ptr), C.c_size_t(max(1, C.sizeof(buf))))
                buffers.append(ptr)
                if i < 2 and C.sizeof(buf):
                    self.call("cuMemcpyHtoD_v2", ptr, C.byref(buf), C.c_size_t(C.sizeof(buf)))
            args = [*buffers, C.c_int(length), C.c_int(len(group)), C.c_int(count)]
            pointers = (C.c_void_p * len(args))(*(C.addressof(x) for x in args))
            self.call("cuLaunchKernel", self.function, (n+127)//128, 1, 1, 128, 1, 1,
                      0, C.c_void_p(), pointers, C.c_void_p())
            self.call("cuCtxSynchronize")
            for ptr, buf in zip(buffers[2:], (out, flags)):
                self.call("cuMemcpyDtoH_v2", C.byref(buf), ptr, C.c_size_t(C.sizeof(buf)))
        finally:
            for ptr in buffers:
                self.driver.cuMemFree_v2(ptr)
        elapsed = time.monotonic() - started
        if self.duty < 1:
            time.sleep(elapsed * (1/self.duty - 1))
        return [tuple(out[i:i+count]) if all(flags[i:i+count]) else None
                for i in range(0, n, count)]

    def filter(self, programs, count):
        results = [None] * len(programs)
        groups = defaultdict(list)
        for i, (code, off) in enumerate(programs):
            ops = encode(code)
            if (ops is not None and len(ops) <= self.max_steps and self.max_cells >= 16
                    and -10_000_000 <= off <= 10_000_000):
                # Buckets share length and arithmetic instruction footprint.
                groups[(len(ops), tuple(sorted({o[0] for o in ops})))].append((i, ops, off))
        for (length, _), group in groups.items():
            for i in range(0, len(group), self.batch):
                chunk = group[i:i+self.batch]
                for (position, _, _), result in zip(chunk, self._batch(chunk, count, length)):
                    results[position] = result
        return results
