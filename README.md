# LODA-Miner Engine 2.0

2026-12-14 本地源码基线。使用 LODA 搜索整数数列程序，默认双进程 CPU、离线验证。有限样本匹配不等于数学证明。

先阅读 [中文说明](README.zh-CN.md) 和 [依赖与许可](DEPENDENCIES.md)。新目录首次使用时执行

```bash
cp -n config.example.json config.json
./install.sh
./test.sh
./init-data.sh
./start.sh
```

数据初始化需联网。已有部署请保留原目录、二进制、配置和数据库，勿将新编译的 worker 直接覆盖到旧运行环境。旧版检查会话身份，重编译可能改变身份哈希。

本仓库只跟踪源码和示例。个人配置、实际搜索状态、CUDA 本机路径和数据快照均不纳入版本控制。
