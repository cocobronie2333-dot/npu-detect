# D2H 硬件路径对照

用户要求进一步定位模块时，由 Agent 执行。在已有并发组合与绑页证据的基础上复查设备。此脚本只用于 [D2H 专项](d2h-numa.md) 核验通过的双插槽 950PR 布局。保持相同的独占、告警、温度与释放检查。承接已获授权的降级专项时才给第一个命令加 --diagnose-voltage。

```powershell
$python = 'D:\workspace\NPUDetect\.venv\Scripts\python.exe'
$out = Join-Path $HOME ('.npu-detect\bandwidth\pmu-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
& $python -B scripts/numa_d2h.py --target 192.0.2.11 --suite path --execute --out $out
if ($LASTEXITCODE -eq 0) { & $python -B scripts/path_review.py $out }
```

- 先查目标端 /usr/bin/ubctl ls 和 sysfs PMU 的 cpumask、events、format/ch。在本布局核对 chip 0、1 的 die 1，BA pkt_stats 的端口参数用 0、2、4、6。验证相邻的奇偶口是否共享计数。不得凭该参数认定物理连线。脚本的 allocations 记录对比两侧 16 个查询口的可见 QoS 字段与 8 卡 0/0 的 credit 分配字段，查询失败记未知。字段相同不能证明内部仲裁相同。查询工具版本可能不同，不写寄存器，不调整仲裁、信用、QoS 或链路。读不到的层列为缺测。
- 每组同步三轮。quiet 和 quiet0 保持 PMU、关闭 BA 轮询。另起进程在逻辑核 100 轮询，避开拷贝提交核。对照相同负载，单卡与八卡合计偏移超过 5% 时复核采样干扰。这是探针自检线。另看逐卡偏移。确认同组现象复现后再分析。
- one0 至 one7 逐卡标定，以 dfx_rxdma_wr_req_cnt 增量识别主响应的 BA 查询口，要求三轮一致、次大不超过最大一成且一一对应。单卡按实际 NoC ingress_flow_sum 观察输入路径和分流，不把同时活跃的所有入口归给一张卡。组内三升四、跨组 2+2、八卡、限流、恢复、固定内存换源和分流依次测试。cap 后的数字为按 16 GB/s 软件目标节流的卡号。quiet 期间 BA 未测。
- NoC 每个监测点每次只读四个事件。path 采集数据通道入口和出口流量及缓冲满，ring、fail、request 分别复测环上流量、双向进出失败事件、请求通道。每次切换采 0.6 秒背景，后面三组分别比较两边各三卡和八卡。事件运行占比低于 99% 或计数倒退留空。按 [内核文档](https://docs.kernel.org/admin-guide/perf/hisi-pmu.html) 区分数据通道 7 和请求通道 2。计算每秒事件数，不能未经校准换算 GB/s、链路利用率或丢包率。
- BA 按两路 AMB 的 curr_ava_wr_latency 原始字段作同时段对照，wdata_bkpr 是采样时为 1 的比例。两者均按每轮均值再取三轮平均。不能直接解释为纳秒或硬件阻塞周期比例。HHA retry、DDR 和 PA 辅助划分范围。若有多个活跃点，区分各硬件观察点和根因，不能仅凭流量、反压或排序判定特定仲裁算法。
- 成功后保留 result.json、windows.jsonl、windows.csv、path.csv 和 path-events.csv。检查前后指纹、计数器缺项、采样扰动和跨组一致性。按主报告列出未参与卡、未测、原始巡检和本轮时间。在线只放脱敏的统计和逐轮数据。诊断不覆盖原巡检，降级设备不能作健康验收。
