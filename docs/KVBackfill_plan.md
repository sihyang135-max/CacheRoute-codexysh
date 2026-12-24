# KVBackfill 研究与实施计划

目标是在 CacheRoute Proxy 中验证 SLO 感知的请求回填能否提高首 Token 按时返回率。2027 年 1 月 7 日前准备可投稿版本，NNICE 2027 的 1 月 8 日新稿截止时间待会务确认。

## 版本与范围

- 开发仓库 `sihyang135-max/CacheRoute-codexysh`，分支 `experiment/kvbackfill-20261224`。
- 起点 [AstraNetLab/CacheRoute main](https://github.com/AstraNetLab/CacheRoute/commit/83ba386d638face63f143f03ee709cab709f50c4)，固定 SHA `83ba386d638face63f143f03ee709cab709f50c4`。保留个人 main 和历史实验分支。旧分支脚本按需核对兼容性，不整支合入。
- 沿用资源池选择、实例选择和注入方式。优先只改 Proxy 的就绪放行逻辑，复用队列、worker 和转发路径。暂缓 LinUCB、IWS 重建模及资源异构实验。
- 每次开工先读本文件。开发机在干净工作区执行以下命令，已有本地分支时直接切换并仅快进更新。

```bash
git remote -v
git fetch origin experiment/kvbackfill-20261224
git switch experiment/kvbackfill-20261224
git merge --ff-only origin/experiment/kvbackfill-20261224
git status --short --branch
git rev-parse HEAD
```

确认 origin 指向上述开发仓库。每轮实验记录完整提交号、镜像、模型、配置、请求序列和随机种子。核对开发机、远端分支和服务器实际运行源码的版本，避免容器挂载旧代码。同一轮各策略使用同一提交，仅切换策略配置。

## 1. 12 月 24–26 日｜先验证问题

- [x] 建立独立分支，确认上游 `proxy/queue/manager.py` 包含 `ordered` 和 `text_bypass`。
- [x] 从实际启动入口追到 `_flush_prepared_to_ready`，核对策略配置、默认值、绕行限制及失败清理。确认远端 KV 等待发生在哪一步、是否阻挡同实例后续请求。核实 ordered 的排序依据，勿直接等同端到端 FIFO。
- [ ] 恢复单 Proxy、单推理实例、单卡 7B 与 KDN。先复用已有日志，再补最少时间戳。按请求关联到达、准备开始与完成、进入 ready、实际转发、首 Token 和异常，区分排队与后端耗时。
- [ ] 将 A、B 路由到同一实例。A 先到并等待远端 KV，B 后到且文本先就绪。改变到达间隔与 B 长度，分别跑两种已有策略，加入无等待对照。再用混合流量统计此类机会占比。
- [ ] 输出 A/B 时间线、绕行率、两类请求的 TTFT 和超时情况。核对已有调度与相关论文，明确新增贡献。

**决策点** 若 B 早放行确实能获益，但现有绕行会拖慢 A 或错过机会，继续验证。若等待发生在放行之后、机会罕见或现有策略已足够，记录原因并重新评估，避免直接投入大规模实现。

## 2. 12 月 26–28 日｜最小策略实现

- [ ] 仅考虑已到达、同实例、已准备完成的候选。估计 A 剩余准备时间及后端首 Token 耗时，用历史观测估计 B 提前放行给 A 带来的额外延迟，考虑批处理重叠。禁止使用未来实测值决策。
- [ ] 初版规则为预计 A 首 Token 时间加额外延迟及安全余量不超过 A 截止时间时，优先放行有机会避免超时的 B。限制连续绕行，A 就绪后优先恢复顺序。估计缺失时保守按序放行。用独立预实验校准参数。
- [ ] 新增可选策略 kvbackfill，保留原有策略和默认值，记录决策原因。测试无候选、余量不足、允许绕行、连续绕行、取消和失败，验证无丢失、重复转发或长期等待。

## 3. 12 月 29 日–1 月 2 日｜对照实验

- [ ] 主对照为 ordered、text_bypass、KVBackfill。若能在相同候选集公平实现，补充就绪短任务优先。固定模型、路由、缓存初态、预热和到达序列，每组至少重复 3 次。
- [ ] 分别改变到达负载、实测网络带宽和 KV 复用请求占比（0% 至 100%）。每次只改一个因素，记录实际路径比例，保留无回填机会的对照。
- [ ] 预先固定首 Token 时限。主指标为按时收到首 Token 的请求数除以全部发出请求数，失败、超时计未达标。报告平均及 P99 TTFT、吞吐量、样本数和重复波动，分列 KV 与文本请求。检查改进是否来自牺牲某类请求。

## 4. 1 月 3–8 日｜写作与投稿

- [ ] 1 月 3–4 日整理机制图、时间线、负载与带宽结果，说明适用边界和负面结果。
- [ ] 1 月 5–6 日完成约 4 页英文稿，区分团队已有成果和新增策略，核对引用、署名与实验可复现性。
- [ ] 1 月 7 日导师审核后按确认的会务节点投稿，1 月 8 日预留。提前核实毕业认定、投稿截止及参会要求。

## 进度维护

每完成一步，在本分支更新勾选项并附提交号、测试命令、结果位置及结论。首轮只做第 1 阶段。没有实测数据时将性能提升标为待验证假设。

## 第一阶段记录 · 2026-12-24

源码基准 9d7fcff，工具提交 b892b3c50c97bd13d06e3be8426bcfc95bdad0ba。已完成源码追踪和 CPU 隔离检查，未接入实验服务器，未验证性能。未修改业务逻辑。

### 机制与证据

1. [v1 示例](../doc/quickstart_v1.md) 显式指定 text_bypass，test/demo_proxy.py 在导入 Proxy 前设置策略。无参数及环境覆盖时 QueueManager 默认 ordered。实际策略以启动日志为准。不要混用旧版和 v1 部署命令。
2. [Proxy](../proxy/proxy.py) 两个入口都调用 enqueue_prepare。[manager.py](../proxy/queue/manager.py) 在同实例内分配 prepare_seq，然后异步准备，PREPARE_CONCURRENCY 默认 8。KV 就绪条目触发链路等待及 Instance 控制面 9002 的 /v1/kv/inject_ready，等待 ACK 后才放行。ACK 耗时包含控制面处理，不能当纯网络时延。失败或无就绪 KV 可能回退文本，需查成功 ACK 和实际注入数量。
3. 第 377–477 行按准备序号处理。ordered 遇缺号停止，不等于全局到达顺序。text_bypass 选后方准备好的最小序号文本，按请求字段判断，不检查队首是否为 KV，也不检查 SLO。每次刷新重置计数，上限默认 1。连续完成可多次越过同一队首。
4. ready 放行时才分配 reservation_seq。第 834–849、1206–1308 行显示后序转发需等待前序未见首块的请求退出 pending。另有 20 ms 出队间隔参数，不能把所有等待归因于 KV。首个非空响应块可能是元数据，正式 TTFT 需客户端以首个有效生成内容计时，分开记录 Proxy 指标。
5. 准备普通异常仍尝试放行，转发普通异常走清理。取消路径未见同等的完整清理，需另测缺号与 pending 残留，不能据此断言生产死锁。

### 可复现检查

仓库根目录运行 `python3 scripts/kvbackfill_probe.py`。脚本抽取当前源码的四个真实方法，模拟准备完成事件、预约及外部依赖，独立检查转发门控，不运行 KDN 或 GPU。A、B、C 按序入队，K 为 KV，T 为文本。

|模式|准备完成顺序|策略|实测 ready 顺序|
|---|---|---|---|
|KTT|BCA|ordered|ABC|
|KTT|BCA|text_bypass|BCA|
|KTT|ABC|text_bypass|ABC|
|KKT|BCA|text_bypass|CAB|
|TT|BA|text_bypass|BA|

5 组断言通过。另用源码日志格式生成两条合成记录，解析出 2 次绕行、1 个被连续绕行的队首。均非真实性能数据。

### 下一步真机验证

- 先核对服务器容器、GPU、挂载路径、代码 SHA 和策略，保留旧环境。单实例、同一模型、固定注入策略与缓存初态。按当前环境启动，分别追加 `--ready-release-policy ordered` 或 `--ready-release-policy text_bypass`。每次进程单独保存 INFO 日志。
- 用流式 chat 请求，先校准 A 确有 KV 注入、B/C 为文本。回放 A 单独、A+B、A+B+C，短长文本各测，间隔取预测量 A 准备时长的 25%、50%，另设 A 就绪后再发的对照。每条件先重复 10 次排查现象，另以自然混合流量测频率。保留未形成目标组合的记录并区分原因。
- `python3 scripts/kvbackfill_probe.py proxy.log > timeline.csv`。按实例、序号和 rid 关联原始日志。forward 和 first_chunk 由日志耗时反推。计数仅覆盖 Timing 行，失败、取消和未返回请求从客户端台账补齐。用 B/C 的 blocked 序号定位 A，检查 B/C 的转发是否早于 A 就绪、首块是否晚于 A 就绪，比较两策略 A 的额外等待及全体按时数。
- [Mooncake FAST 25](https://www.usenix.org/conference/fast25/presentation/qin) 已研究 KV 感知调度与时延约束。待验证的贡献聚焦于同实例准备阶段的累计绕行代价。加入固定每队首最多一次的简单对照，区分限次和动态时限判断的价值。若无明显冲突或机会罕见，先重新评估选题。
