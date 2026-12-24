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
- [x] 恢复单 Proxy、单推理实例、单卡 7B 与 KDN。
- [ ] 先复用已有日志，再补最少时间戳。按请求关联到达、准备开始与完成、进入 ready、实际转发、首 Token 和异常，区分排队与后端耗时。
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

## IWS 标定复核 · 2026-12-24

以下结果来自单卡 RTX 5090、DeepSeek-R1-Distill-Qwen-7B、TP=1、vLLM 0.25.1、LMCache 0.5.2，服务启动时用临时配置覆盖模型与 E5 路径。一次真实请求已命中知识，原始 kvcache 被 IWS 改为 text。非流式的 728 ms 不用于 TTFT 拟合。单文档、无排队，尚未证明回填收益。

### 评分与运行路径

核查 proxy/proxy.py 的两个入口、proxy/queue/manager.py 的 estimate_iws_costs、预约和实际准备、proxy/metrics/queue_predictor.py、KDN 和 Instance 注入路径。W 是预计 ready 等待，Q 是预计 KV 链路排队。单位毫秒。

- 文本分数 = max(W, 活跃链路等待 + RTT + 固定获取开销) + 全长服务时间。
- KV 分数 = max(W, Q + 传输预测) + Redis 加载估计 + 剩余服务时间 + 0.5 Q。仅在可用知识条件满足且 KV 分数 + 100 < 文本分数时建议 KV。100 ms 与 0.5 是策略参数，保留原值；敏感性分析单列。
- 单次预测 1078 tokens 对实际 1075，36 token 模板开销待跨问题核验。冷启动额外 600 ms 影响预测日志，不直接计入上述比较。20 ms 出队间隔与 5 ms 转发轮询属于执行机制。等待估计需用实际队列日志验证，不通过回归系数吸收。
- 同一传输预测还用于链路预约及 sleep。检查预测结束与实际 ACK 提前结束时剩余的预约时间。KDN 模拟关闭时的回环 ACK 包含请求、读取及 Redis 写入，不能当作跨机带宽。另测不同大小的文档，核实带宽来源、固定开销、有效利用率和模拟器单位，避免重复施加延迟。
- 先前 KDN 文件 58,720,256 bytes / (4 × 256) = 57,344 bytes/token，按该布局相当于 0.057344 MB 或 0.000057344 GB。代码 0.096 MB 与 0.0000381 GB 不是同一大小。区分存储载荷和实际线速，变更自变量后重拟合 Redis 项，不能直接复用旧斜率。
- 当前服务与预约预测都用 B=1。实测候选 T_ms=0.0635508373 L+12.8216767，留出 1078 和 1792 的误差分别为 2.405、0.039 ms。仅用于本部署单请求，不能独立识别四项。旧短文本锚点在 ≤115 时直接替代，116–345 时充当下限。残余 54 也受影响。TPOT 文件为零，仅影响一 token 解码尾部及部分预测记录，非 IWS 直接比较项。

### 操作和边界

1. 在实验容器仓库根目录，确认 Redis 为独立实验库、256 token 分块、vLLM 无其他流量。运行 `python3 -u scripts/kvbackfill_iws_audit.py`。使用 /tmp/kvbackfill-doc-path 指向的已有文档。脚本重复写入该文档的缓存，生成新前缀，可能淘汰测试缓存，不清库、不停服务。保留 OUTPUT 目录及日志。
2. 核对 local.json、prefix.json、text.json、decode.json。单点 ACK 和 Python GET 只做诊断。短文本验证 54/192、长文本验证 1078/1792。检查实际外部命中、KDN 心跳和拆批。不把合成 token 的服务端 TTFT 当端到端实测。
3. seeds.jsonl 完整后，保持 Redis 与容器不变，另行有序重启 vLLM 和 LMCache 清除进程内缓存，恢复相同启动参数。服务就绪且空闲后仅执行一次 `python3 -u scripts/kvbackfill_iws_audit.py --cold /tmp/实际输出目录`。仅接纳 L2 完成块数与外部命中相符的样本。1/2/6/8 块拟合，4 块验证。相对 54 token 基线的额外 TTFT 含长上下文影响，并非独立 Redis 读耗时。若缺样、出现负斜率或误差大，查因后再决定使用范围。
4. 两阶段均不修改线上参数。根据真实结果再配置同一套 IWS 预测与队列预约参数，先重放原始请求，再以并发混合流量核实 W、Q、实际 ACK 和 KV 命中。全部策略固定相同 IWS 配置。若缺乏两类路径，单独报告受控混合流量结果，不能声称原始 IWS 自然触发。

工具提交 e379eac。已做模拟响应流程测试，服务器测量待完成。

## 第一阶段决策更新 · 2026-12-24

- [x] 25 次合成前缀冷回放均通过 L2 加载块数及外部命中检查，回放前后 Redis 淘汰数 439 不变。4 块的额外 TTFT 为 112.26 ms，留出误差 2.28 ms。单文档注入已单独测通。端到端 rid=2 的 IWS 配置生效，文本 82 ms、KV 703 ms，仍走文本。
- [x] [离线可行性分析](../scripts/kvbackfill_feasibility.py) 用知识 ID 匹配 Excel 与压缩包。100 篇正文归一化后均与文件名一致，100 对匹配，另 99 行无匹配。用 Excel 的 question_len 与 actual_doc_len 做长度代理，1 篇不足 256，99 对进入评分，其中 87 对在已测块数与总长度范围内。没有逐篇构建 KV。模型结果不等同于真实并发实验。
- 带宽取 1/5/10/25/100 Gbps 和理想零传输，ready 等待取 0/100/500/2000 ms，固定无链路排队及额外 RTT，按当前 Proxy 服务估计函数交叉检查，全部 2376 组均选文本。可在已安装 openpyxl 的环境执行以下命令，移除 --model-dir 可复现表格长度版本。

```bash
python3 scripts/kvbackfill_feasibility.py experiment_artifacts/iws-audit-3ppgc5sy \
  --model-dir "$MODEL_DIR" --csv /tmp/iws-grid.csv
```

即使更换分词长度，当前 B=1 冷加载估计中，设 W 为同实例 ready 等待，X 为非负传输耗时。max(W,X)−max(W,3) ≥ −3 ms。穷举总输入不超过 4096、模板 36、至少 1 个 256-token 块的 30195 个状态，KV 服务耗时减文本服务耗时再减 3 的最小值为 15 ms，限于已测范围仍为 15 ms。仅增加 W、提高带宽或去掉 100 ms 裕量无法使 KV 胜出。该结论不涵盖其他硬件、真实热缓存开销、文本额外阻塞或不同预测模型。禁止把 569 ms 默认带宽估计当作实测网络时间。

下一步先用 default 验证完整调度路径的 KV ACK 和实际复用，明确区分 L1 与 L2。若只在指定路径能形成混合流量，则将其标为受控机制实验。正式评价前必须确认目标部署能自然产生足够多的混合请求，否则调整论文场景或停止这条实验线。不要为制造 KV 请求而调低估计成本。

## 受控双请求验证 · 2026-12-24

[脚本 376d7ce](../scripts/kvbackfill_hol.py) 在独立进程创建原版 QueueManager，每组使用新队列避免上组的链路预约残留。固定单实例、准备并发 2、ready 并发 8，跳过 Scheduler、在线 Proxy 入口及 IWS，沿用原有准备、放行、转发代码。仅限空闲的单卡 7B 实验栈。保留 KVBACKFILL_AUDIT_DIR 指向已测四块文档的目录，在已激活环境的仓库根目录运行 `python3 -u scripts/kvbackfill_hol.py`。会重写该文档的 Redis 缓存并预热前缀，不清库。使用同一文档及固定问题，1031/11 仅为预约长度代理。首轮顺序对照后，2 和 20 ms 两档各做四次交替策略对照，实际间隔看 gap。输出 experiment_artifacts/hol-*/pairs.jsonl，随结果另存 git rev-parse HEAD。

- ordered_held_ms 是 B 准备完成至放行与 A 等待 ACK 的重叠。bypass_early_forward 和 bypass_early_content 分别统计 ACK 前 B 开始转发和收到首个非空生成片段的组数。仅提前转发不能证明 GPU 已执行。
- 差值取同轮 text_bypass 减 ordered 的中位数。A、B 从各自入队计至非空生成片段（含 reasoning），A_end 计至转发结束。另查 ready 到 forward 的门控等待。每组核对 ACK 和 vLLM 两次 TTFT 计数。缓存指标为双请求合计，不能据此认定 A 的缓存层级或 B 全量重算。
- 原有 `python3 scripts/kvbackfill_probe.py` 五项通过。临时模拟后端跑通 18 组，真实服务器数据待测。此步骤不引入公共 API、配置或运行路径变更。

## 队头阻塞实测与边界实验 · 2026-12-24

- [x] 服务器反馈 experiment_artifacts/hol-cjow72a9/pairs.jsonl，脚本对应 8ac8cbf 分支版本，运行时 HEAD 未独立核实。除顺序对照外，ordered 8/8 有阻塞，等待与 ACK 的重叠均值 99.875 ms。text_bypass 8/8 在 ACK 前收到 B 的有效内容。配对首内容差值中位数 B −178.5 ms、A +7 ms。实际入队间隔 2–3、39–55 ms。保留 ACK 376 ms 样本。两请求合计外部命中均为 2048，未分请求。未证明 A 有稳定损失或 SLO 违约。
- [x] [受控负载脚本](../scripts/kvbackfill_sweep.py) 9b7ea62。原五项检查通过。临时模拟后端验证两模式 76 组 240 请求，另测无缓存明细分支。无生产代码、公共接口或部署配置变更。
- [ ] 在同一空闲实验栈、原有标定环境运行 `python3 -u scripts/kvbackfill_sweep.py`。固定 A，B 真实查询同一 KDN 文档后仅在实验进程替换为合成正文，使用随机前缀并记录标签。按完整 chat 输入 128/512/1024/2048/3072 tokens 定长并复核 usage。两策略各一组预热，再各四轮，2 ms 目标间隔，准备并发 2。会写入测试缓存，可能淘汰旧键。输出 experiment_artifacts/sweep-*/trials.jsonl。缓存明细缺失记未知，不能用组计数直接认定 B 无缓存。每轮检查实际间隔、A 缓存、ACK、A 从 ready 至转发的等待及其中的门控等待，区分首块和非空内容。pending 为 A 就绪时已绕行且首块时间晚于该时刻的 B 数量。
- [ ] 检查长度结果后选固定输入长度，使用同一脚本的 --burst-tokens 参数测试 1/2/4/8 个连续文本，准备并发 8。仅在同一模式内比较策略。记录实际绕行个数。两模式均为机制诊断，不推断自然 IWS 比例。
