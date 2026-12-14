extern "C" __global__ void prefix_filter(const Op* code, const i64* offsets, i64* results,
                                         unsigned char* ok, int length, int count, int terms) {
  int position = blockIdx.x * blockDim.x + threadIdx.x;
  if (position >= count * terms) return;
  int program = position / terms;
  int input = position % terms;
  ok[position] = safe_eval(code + program * length, length, offsets[program] + input,
                           results + position);
}
