# 版本、来源和许可

| 项目 | 固定来源或沙箱版本 |
|---|---|
| LODA 解释器、生成器、变异器、优化器 | loda-cpp 04dc0f3337f5894562f1b8724d3268f1721e7e53，Apache-2.0 |
| LODA Programs | f1b383b2344ab03ae8f79f41289360a6bd4394bd，Apache-2.0 |
| OEIS 语料 | oeis/oeisdata 1adc65f9f1fda16f4c380b63a2d49e283518ee11，CC BY-SA 4.0，快照时间 2026-11-28T03:00:18-05:00 |
| Git 仓库地址 | https://github.com/loda-lang/loda-cpp · https://github.com/loda-lang/loda-programs · https://github.com/oeis/oeisdata |
| CUDA 可选用户态编译 | nvidia-cuda-nvrtc-cu12 12.8.93，从 NVIDIA 发布的 PyPI wheel 安装，受其许可约束，未打入 ZIP |
| 沙箱 CPU | Debian 13 x86_64、Linux 6.18.57、GCC 14.2、GNU Make 4.4.1、Python 3.12.14、SQLite 3.53.1、libcurl 8.14.1、zlib 1.3.1、util-linux 2.41.5 |

包内 vendor/src 为未修改的上游 C++ 源码，连同 vendor/LICENSE 和原生构建文件。项目代码与 1.0 回放代码使用根目录 Apache-2.0。data 的示例程序有相应许可。系统依赖由发行版安装和动态链接。生产索引的构建输入用 Git 对象 ID 固定，索引生成后计算独立 SHA-256。SQLite 文件布局可能随 SQLite 版本变化，因此另一台机器的索引 SHA-256 可能不同；本机启动核验本机构建时写入的校验值。数据下载后包含 OEIS 许可及生成时间。

原生数列匹配沿用上游解释语义，再以 Python/SQLite 对绝对值前缀做索引。上游 LODA 矿工还支持参数化匹配、线性变换归约、更广泛的生成器及程序依赖统计。2.0 的 SQLite 索引、长驻调度器、GPU 过滤和本地图鉴独立实现，匹配范围与上游矿工有所不同。
