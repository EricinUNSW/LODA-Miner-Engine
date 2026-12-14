#include "safe_vm.h"
extern "C" int filter_host(const Op* code, int length, i64 offset, int count, i64* outputs) {
  for (int i = 0; i < count; ++i) {
    if (!safe_eval(code, length, offset + i, outputs + i)) return 0;
  }
  return 1;
}
