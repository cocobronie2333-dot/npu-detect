---
name: npu-bandwidth
description: 为 npu-detect 中指定的 Atlas 850E 超节点（8 × Ascend 950DT）生成离线 UB 拓扑与六项带宽巡检 HTML，展示 H2D、D2H、最慢卡与 Mesh AlltoAll，标记未达阈值的卡。用于按 IP、机器名或唯一尾号出报告，也能按要求刷新实测数据。
---

# NPU 带宽巡检

使用本技能目录下的 `scripts/report.py`。技能自带 UB 采集和 HTML 模板。使用 [npu-detect](https://github.com/cocobronie2333-dot/npu-detect) 的机器配置和解析器，需 Python 3.10+ 和项目 requirements.txt 中的依赖。在仓库内直接运行会定位到项目根目录，独立安装时默认项目目录为 `D:\workspace\npu-detect`，其他目录用 `--project`。配置沿用项目默认位置或 `NPU_CONFIG_FILE`。在线查询和实测使用本机 SSH known_hosts 校验目标主机。首次连接请先核实主机指纹，使用有权执行 npu-smi 和 hccn_tool 的账号。不要输出凭据。仅支持 Atlas 850E、Ascend950DT、主板 0x27 的 8 卡机器。

## 选择运行方式

将示例的机器参数替换为指定 IP、IP:端口、唯一名称或唯一 IPv4 尾号。若不唯一，向用户确认目标。PowerShell 示例中使用绝对路径，在其他安装位置按实际修改。

```powershell
$python = 'D:\workspace\npu-detect\.venv\Scripts\python.exe'
$report = "$HOME\.codex\skills\npu-bandwidth\scripts\report.py"
& $python -B $report --target 192.0.2.51
```

- 只要求生成机器报告时，默认实时只读查询拓扑，匹配本机缓存的历史实测结果。带宽时间和端口时间分开看。目标无记录时输出未测项，并说明补测需占用 8 卡。
- 指定历史数据、机器已让出、禁止联网或只改阈值时，用 `--offline` 读取该机器上次快照，不连接远程服务器。
- 用户要求实测且已允许占用目标 8 卡时，加 `--measure`。需要与样例一样补齐所有 Mesh 单口峰值时，加 `--measure --port-peaks`。后者增加 28 对双向测量的时间。仅在有授权的短测窗口执行，明确要求测带宽且目标、范围清楚时无需重复确认。禁止自行停止其他作业或覆盖配置。遇到已有作业、设备故障、拓扑不匹配、超时或错误时停止并说明原因。可另用 `--offline` 给出已标注时间的历史报告，不把历史值当成新结果。
- 默认输出到用户目录的 `.npu-detect/bandwidth/`。可用 `--out <绝对路径.html>` 指定输出。HTML 仅嵌入该目标的数据，按内部资料管理。收到报告后提供本地 Markdown 链接，概括告警场景、卡号、数值、阈值及缺测项，说明是否本次实测。

## 测量与告警

`assets/thresholds.json` 的六个利用率百分数依次对应单卡 H2D、单卡 D2H、8 卡 H2D、8 卡 D2H、8 卡 D2H 最慢卡、Mesh AlltoAll。用 `--limits '90,90,85,80,70,75'` 一次性覆盖。默认值是自定义巡检线，不能据此宣称通过或未通过厂商验收。低于阈值才告警，等于阈值通过。页面可以临时改动，刷新恢复生成时设置。

单卡按每张卡 0/0 的 RX、TX 峰值判定，紧凑表同时展示 Rank 0–7（本探针用同编号逻辑 NPU），点击 Rank 可查看拓扑。单卡汇总取 8 卡峰值中的最低值。并发按同一时间窗口求吞吐，取三轮均值。逐卡 D2H 均值低于最慢卡阈值时全部列出。AlltoAll 用每对端 64 MiB 的三轮最佳有效吞吐，排除自拷贝。每 Rank 均摊按最佳轮整机吞吐除以 8 计算。标称理论带宽按端口 Gbps 除以 8 计算。未测、未连通、低带宽分别显示。

主动测量依赖目标机已有 CANN、hccn_tool、npu-smi、HCCL 和 Python 3。脚本以 SSH 标准输入运行临时探针，单阶段限时 200 秒，不安装远端依赖。主机端用 4 条流、每条 64 MiB，按照 npu-smi 报告的亲和性绑定 CPU。只有 `--port-peaks` 会逐对单独拷贝；8 卡全互传使用 HCCL AlltoAll。运行后核对输出和释放状态。
