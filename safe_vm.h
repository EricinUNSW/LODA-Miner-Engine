// Int64 subset shared byte-for-byte by CUDA and host tests.
#ifdef __CUDACC__
#define DEVICE __device__
#else
#define DEVICE
#endif
typedef long long i64;
const i64 LO = (-9223372036854775807LL - 1);
const i64 HI = 9223372036854775807LL;
struct Op { i64 opcode, dest, direct, source; };

DEVICE bool safe_op(i64 op, i64 a, i64 b, i64* out) {
  switch (op) {
    case 0: *out = b; return true;
    case 1:
      if ((b > 0 && a > HI - b) || (b < 0 && a < LO - b)) return false;
      *out = a + b; return true;
    case 2:
      if ((b < 0 && a > HI + b) || (b > 0 && a < LO + b)) return false;
      *out = a - b; return true;
    case 3:
      if (a > 0) {
        if ((b > 0 && a > HI / b) || (b < 0 && b < LO / a)) return false;
      } else if (a < 0) {
        if ((b > 0 && a < LO / b) || (b < 0 && a < HI / b)) return false;
      }
      *out = a * b; return true;
    default:
      return false;
  }
}

DEVICE bool safe_eval(const Op* ops, int length, i64 input, i64* result) {
  if (length < 0 || length > 32) return false;
  i64 cells[8] = {};
  cells[0] = input;
  for (int n = 0; n < length; ++n) {
    Op op = ops[n];
    if (op.dest < 0 || op.dest >= 8 || op.direct < 0 || op.direct > 1) return false;
    if (op.direct && (op.source < 0 || op.source >= 8)) return false;
    i64 operand = op.direct ? cells[op.source] : op.source;
    if (!safe_op(op.opcode, cells[op.dest], operand, &cells[op.dest])) return false;
  }
  *result = cells[0];
  return true;
}
