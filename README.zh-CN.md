# Σ LODA-Miner 2.0

面向长期运行的本地整数数列程序挖掘器。默认使用两个低优先级 CPU 工作进程。每批使用常驻上游 LODA 计算内核，先找指纹匹配，再做原生解释器复验。SQLite 保存去重窗口、参考审计、搜索轮次、种群和成果。静态 HTML 图鉴无需 Web 服务。

## Linux 安装与数据初始化

需要 Python 3.10+（含 sqlite3）、C++17 编译器、GNU Make、libcurl/zlib 开发库、Bash、Git、util-linux 的 prlimit/flock 及 coreutils。Ubuntu 常见开发包名为 build-essential、libcurl4-openssl-dev、zlib1g-dev。编译默认两个任务，可选 BUILD_JOBS=4。依赖版本和许可证见 DEPENDENCIES.md。

~~~bash
./install.sh
./init-data.sh
./test.sh --index snapshot
python3 engine.py audit --batches 25
./start.sh
./status.sh
./report.sh
./stop.sh
~~~

init-data.sh 显式联网，从两个固定 Git 提交取数据，建议留出至少 2 GB。使用已有仓库时可传 --oeis-repo 和 --program-repo。默认快照含数列名、整数项和明示 offset。安装 curl 后，可在初始化时重复给出 --bfile A000290 选择目标。下载的 b-file 必须与固定 OEIS 提交的 LFS SHA-256 一致，并与数列记录的重叠项一致，只有真正延长样本才用于复验。当前配置最多读取 64 项。常规搜索、审计、重放和导出均离线。--fixture 可建立小型独立公式快照供离线测试。

audit 命令预先逐批审计已知参考，保存长度、步骤、时间、直接依赖和校验状态。搜索也会渐进审计尚未覆盖的参考。参考未审计、超限或无法按快照复验时，对应候选暂不进入主库。动态调用的完整依赖树没有单独展开报告，执行时从固定程序快照加载。定期审计耗时可另行计入搜索预算。

### 将旧成果保留在 2.0

先安全停止 1.0。在单独目录解压 2.0，它会创建自己的 run。可重复运行导入工具；同一旧程序只保留一条历史记录。

~~~bash
./import-v1.sh /你的路径/LODA-Miner/run/search.sqlite3
~~~

工具只读打开 1.0 数据库。旧成果经 1.0 存档样本和当前快照样本重新核对，显示在图鉴的历史区。导入不延续 1.0 工单，两个版本的生成过程不同。

### CUDA 可选模式

~~~bash
./install-gpu.sh
./test-gpu.sh --index snapshot
./start.sh config.json --gpu
./stop.sh
~~~

install-gpu.sh 使用 pip 把固定版本 NVRTC 装进项目的 .cuda。驱动已提供 CUDA Driver API 时无需安装系统 Toolkit，也无需调整驱动、内核或电源。默认 ./start.sh 使用 config.json 中的 cpu 模式，也可显式传 --cpu。CUDA 初始化失败或执行出错时，待筛程序回退到原生 CPU。CUDA 上下文随安全停止销毁。gpu_batch、gpu_max_mib、gpu_duty 分别调整批大小、批次缓冲区用量上限和活动后的休眠比例。缓冲区上限不含驱动自身的上下文内存。需要实测整卡显存或 Runtime D3 时，在目标机的测试脚本执行前后观察 nvidia-smi 和现有电源状态；搜索本身不会周期轮询显卡。

GPU 只计算八个直接寄存器、最多 32 条 mov/add/sub/mul 指令的有符号 Int64 子集。按指令数和指令组合分批。检测任意中间溢出，越界和不支持的指令走 CPU。GPU 只参与前缀阶段，GPU 或 CPU 前缀命中都由同一个原生 LODA 内核重算并复验保留项。没有真实 CUDA 设备时，test.sh 会测试同一份整数运算源码的主机版本和 CPU 回退，test-gpu.sh 则要求实际启动 CUDA。

## 搜索和证据

- 全索引程序优先和参考程序定向搜索交替。上游 GeneratorV1、Mutator 和 Optimizer 提供生成、常数和结构变异。程序重组拼接闭合块，局部删减保留循环边界。四个种群槽位独立跟踪近期种子。近期去重默认保存 150,000 条记录。
- 定向任务按尝试次数调度。反复失败的任务进入冷却，随后重访。只有参考源码足以证明是恒等函数且发现零指令实现时，常规定向优化才因达到计数下界停止。其他冷却状态没有最优性含义。
- 默认前缀 8 项，另需至少 12 个不参与生成和前缀匹配的保留项。缺少可靠 offset 或足够样本的记录保留在快照，跳过指纹索引。缺少 b-file 的保留项来自同一条官方数列记录，在检验流程上留出，来源并未独立。未发现上游实现的归档还需至少 32 项，拒绝固定等差及短周期差分的低信息结果。
- absent_from_snapshot 表示固定 LODA 快照里没有文件，不能据此推断数学或全球首创。improvement 表示通过当前参考的独立样本重算，且指令数或解释器步数达到改善门槛，另一项无退步。已有本地发现的改进可继续归档。与参考同形或等同常规上游优化的结果、已知重发现与零指令例子不入主库。毫秒计时作为证据显示，当前排序由长度和步数决定。
- 大碰撞指纹桶按工单种子轮换访问，每次至多 12 个复验目标。CPU 有界并行处理，不会积累跨批次的未处理队列。检查耗时接近配置上限时工作进程会重建。搜索工单、去重、成果历史和计数在 SQLite 内按批原子提交。固定工作负载下运行时限可能影响候选结果，手动切断批次还可能改变生成时的父代选择。已归档成果可独立重放。
- report/atlas 展示最近 250 条主库记录、历史导入区与阶段指标。数据库保留完整归档。离线报告中的队列数字是最近批次各阶段的入队量，冷却任务比例是已跟踪任务的指标。

~~~bash
python3 engine.py replay A123456
python3 engine.py export A123456 > candidate.asm
bin/loda eval candidate.asm -b -t 16
~~~

候选调用上游程序库时，独立用 bin/loda 执行前需让该 CLI 的 LODA_HOME 中的 programs 指向同一快照；内置 replay 自动使用快照。归档证据记录来源、工单种子、父代、快照、输入项、指标及有限样本状态。proof 为空表示没有严格证明。

可选 ./install-desktop.sh 安装当前用户的 GNOME Sigma 启动器。主入口打开图鉴，右键动作提供启动、停止、状态和图鉴。可在未注册桌面入口的环境直接打开 run/atlas.html。不同实验通过自定义 config 和 state_dir 隔离。修改数据、引擎或决定搜索的设置时需新状态目录。备份时先停止，再保存 run、config.json 和快照 manifest。项目没有提交公共计算结果的入口。
