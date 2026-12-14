#include <chrono>
#include <iostream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "eval/interpreter.hpp"
#include "lang/parser.hpp"
#include "lang/program_util.hpp"
#include "sys/log.hpp"

int main(int argc, char** argv) {
  if (argc != 6) return 2;
  Log::get().silent = true;
  try {
    Settings settings;
    settings.max_cycles = std::stoll(argv[2]);
    settings.max_memory = std::stoll(argv[3]);
    const bool early = std::string(argv[4]) == "early";
    const int repeats = std::stoi(argv[5]);
    auto program = Parser().parse(argv[1]);
    int loop_depth = 0;
    for (const auto& op : program.ops) {
      using Type = Operation::Type;
      if (op.type == Type::SEQ || op.type == Type::PRG || op.type == Type::DBG) {
        throw std::runtime_error("External calls and debug operations are disabled");
      }
      if (op.type == Type::LPB) ++loop_depth;
      if (op.type == Type::LPE && --loop_depth < 0) {
        throw std::runtime_error("Unbalanced loops");
      }
    }
    if (loop_depth != 0) throw std::runtime_error("Unbalanced loops");

    std::vector<std::pair<int64_t, Number>> cases;
    int64_t index;
    std::string value;
    while (std::cin >> index >> value) cases.emplace_back(index, Number(value));
    if (cases.empty()) throw std::runtime_error("No inputs");
    if (cases.front().first != ProgramUtil::getOffset(program)) {
      throw std::runtime_error("Incorrect sequence offset");
    }

    Interpreter interpreter(settings);
    Memory memory;
    size_t steps = 0;
    size_t evaluated = 0;
    bool matched = true;
    const auto start = std::chrono::steady_clock::now();
    for (int repeat = 0; repeat < repeats; ++repeat) {
      steps = 0;
      evaluated = 0;
      matched = true;
      for (const auto& [input, expected] : cases) {
        memory.clear();
        memory.set(Program::INPUT_CELL, input);
        steps += interpreter.run(program, memory);
        ++evaluated;
        if (memory.get(Program::OUTPUT_CELL) != expected) {
          matched = false;
          if (early) break;
        }
      }
    }
    const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now() - start).count();
    std::cout << (matched ? "match" : "mismatch") << ' ' << steps << ' '
              << evaluated << ' ' << elapsed << '\n';
  } catch (const std::exception& error) {
    std::cout << error.what() << '\n';
    return 1;
  }
}
