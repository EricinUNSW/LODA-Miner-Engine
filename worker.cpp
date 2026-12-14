#include <chrono>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>

#include "eval/interpreter.hpp"
#include "eval/optimizer.hpp"
#include "gen/generator_v1.hpp"
#include "lang/parser.hpp"
#include "lang/program_util.hpp"
#include "sys/log.hpp"
#include "sys/setup.hpp"

using Type = Operation::Type;

std::string hex(const std::string& value) {
  const std::string digits = "0123456789abcdef";
  std::string result;
  for (unsigned char c : value) {
    result += digits[c >> 4];
    result += digits[c & 15];
  }
  return result.empty() ? "-" : result;
}

std::string unhex(const std::string& value) {
  std::string result;
  for (size_t i = 0; i + 1 < value.size(); i += 2) {
    result += static_cast<char>(std::stoi(value.substr(i, 2), nullptr, 16));
  }
  return result;
}

Program parse(const std::string& text) {
  std::istringstream stream(unhex(text));
  auto program = Parser().parse(stream);
  ProgramUtil::removeOps(program, Type::NOP);
  for (auto& op : program.ops) op.comment.clear();
  return program;
}

std::string render(const Program& program) {
  std::ostringstream buffer;
  ProgramUtil::print(program, buffer);
  return hex(buffer.str());
}

void check(const Program& program) {
  int depth = 0;
  for (const auto& op : program.ops) {
    if (op.type == Type::DBG) throw std::runtime_error("debug operation disabled");
    if (op.type == Type::LPB) ++depth;
    if (op.type == Type::LPE && --depth < 0) throw std::runtime_error("loop syntax");
  }
  if (depth) throw std::runtime_error("loop syntax");
}

void weight_stats(Stats& stats) {
  // Prior for the upstream generator when aggregate upstream statistics
  // aren't installed. Prefer arithmetic and favor generation of loops.
  for (int i = -3; i <= 16; ++i) {
    stats.num_constants.emplace(Number(i), i >= 0 && i <= 4 ? 30 : 3);
  }
  for (auto type : {Type::MOV, Type::ADD, Type::SUB, Type::MUL, Type::DIV,
                    Type::POW, Type::BIN, Type::MIN, Type::MAX, Type::LPB}) {
    stats.num_ops_per_type.at(static_cast<size_t>(type)) = type == Type::LPB ? 7000 : 5000;
  }
}

int main(int argc, char** argv) {
  if (argc != 4) return 2;
  Log::get().silent = true;
  Setup::setProgramsHome(argv[3]);
  Settings limits;
  limits.max_cycles = std::stoll(argv[1]);
  limits.max_memory = std::stoll(argv[2]);
  Stats stats;
  weight_stats(stats);
  Generator::Config a;
  a.length = 14;
  a.max_constant = 7;
  a.max_index = 7;
  a.calls = false;
  Generator::Config b = a;
  b.length = 24;
  GeneratorV1 local(a, stats), global(b, stats);
  Mutator mutator(stats);
  Optimizer optimizer(limits);
  std::string line;
  while (std::getline(std::cin, line)) {
    try {
      std::istringstream request(line);
      std::string action, code;
      request >> action >> code;
      if (action == "g") {
        uint32_t low, high;
        int mode;
        std::string donor;
        request >> low >> high >> mode >> donor;
        std::seed_seq seed{low, high};
        Random::get().gen.seed(seed);
        Program program;
        if (mode < 2) {
          program = mode == 0 ? local.generateProgram() : global.generateProgram();
        } else {
          program = parse(code);
          if (mode == 2 && !program.ops.empty()) {
            mutator.mutateRandom(program);
          } else if (mode == 3) {
            optimizer.optimize(program);
          } else if (mode == 4) {
            auto fragment = parse(donor);
            // Append the whole block to preserve loop boundaries.
            program.ops.insert(program.ops.end(), fragment.ops.begin(), fragment.ops.end());
          } else if (mode == 5 && !program.ops.empty()) {
            auto index = Random::get().gen() % program.ops.size();
            auto type = program.ops[index].type;
            if (type != Type::LPB && type != Type::LPE) {
              program.ops.erase(program.ops.begin() + index);
            }
          }
        }
        check(program);
        std::cout << "g " << render(program) << '\n';
      } else if (action == "c") {
        auto program = parse(code);
        check(program);
        std::cout << "g " << render(program) << '\n';
      } else if (action == "e") {
        auto program = parse(code);
        check(program);
        int64_t offset;
        int count, repeats;
        if (!(request >> offset >> count >> repeats) || count < 1 || count > 512 ||
            repeats < 1 || repeats > 30 || offset < -10000000 || offset > 10000000) {
          throw std::runtime_error("invalid evaluation range");
        }
        std::vector<Number> expected;
        for (std::string value; request >> value;) expected.emplace_back(value);
        if (!expected.empty() && expected.size() != static_cast<size_t>(count)) {
          throw std::runtime_error("invalid expected vector");
        }
        Interpreter interpreter(limits);
        Memory memory;
        size_t steps = 0;
        std::ostringstream values;
        auto started = std::chrono::steady_clock::now();
        bool mismatch = false;
        for (int j = 0; j < repeats && !mismatch; ++j) {
          for (int i = 0; i < count; ++i) {
            memory.clear();
            memory.set(Program::INPUT_CELL, offset + i);
            auto work = interpreter.run(program, memory);
            if (j == 0) {
              steps += work;
              const auto cell = memory.get(Program::OUTPUT_CELL);
              if (!expected.empty() && cell != expected[i]) {
                mismatch = true;
                break;
              }
              auto value = cell.to_string();
              if (value.size() > 2048) throw std::runtime_error("output limit");
              values << ' ' << value;
            }
          }
        }
        if (mismatch) {
          std::cout << "m\n" << std::flush;
          continue;
        }
        const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - started).count() / repeats;
        std::cout << "e " << program.ops.size() << ' ' << steps << ' ' << ns
                  << values.str() << '\n';
      } else {
        throw std::runtime_error("unknown request");
      }
    } catch (const std::exception& error) {
      std::cout << "x " << hex(error.what()) << '\n';
    }
    std::cout << std::flush;
  }
}
