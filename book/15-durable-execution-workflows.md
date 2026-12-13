# RT-15｜异步与工作流｜长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进

> **一句话**：持久执行引擎把工作流的每一步写成一条只追加的事件历史，Worker 崩溃或换机后靠重跑工作流代码恢复状态。它在线上的三类故障都出在「代码重放出的命令」与「历史里的事件」的比对上：代码改了调度顺序，或用了系统时间、随机数、map 遍历，重放对不上，执行卡在原地反复重试；长循环不做 Continue-As-New，历史在 51,200 条事件或 50 MiB 处被服务端终止；粘性缓存未命中时每个工作流任务都从第 1 条事件重放，Worker CPU 随历史长度上涨。对应的做法是用补丁或 Worker Versioning 发版、按服务端的续新建议切分历史、按缓存命中率和历史长度给 Worker 定规格。
>
> 🎯 **这篇文档解决什么问题**：① 发布新版本 Worker 后，几千个运行中的工作流同时报 `[TMPRL1100] nondeterministic workflow`，新启动的却全部正常；② 一个每 5 分钟轮询一次的工作流跑到第 16 天被服务端终止，事件历史最后一条写着 `Workflow history count exceeds limit.`；③ 滚动重启 Worker 之后 CPU 涨了十几倍，`temporal_sticky_cache_miss` 一起上涨；④ 改一行工作流代码要不要加 `GetVersion`，旧分支什么时候能删，Pinned 和 Auto-Upgrade 怎么选。
>
> 使用方式：第 1 章讲长流程为什么要把进度落在事件历史里，并算无状态重试与持久检查点的差距；第 2 章讲确定性破坏的来源、爆炸半径和 CI 里的拦截；第 3 章算历史增长、Continue-As-New 的切分和重放代价；第 4 章讲补丁、Worker Versioning 与 Worker 的缓存规格；第 5 章是公开事故与示意案例。值班排障可直接翻到第 6 章。文中公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **事件历史有硬上限，到了就终止**：Temporal 服务端默认在 10,240 条事件时告警，超过 51,200 条或 50 MiB 时终止执行[[1]](https://docs.temporal.io/workflow-execution/event)[[2]](https://github.com/temporalio/temporal/blob/main/common/dynamicconfig/constants.go)；AWS Step Functions 标准工作流的上限是 25,000 条，到了执行直接失败[[3]](https://docs.aws.amazon.com/step-functions/latest/dg/service-quotas.html)。每 5 分钟轮询一次、每步 11 条事件（实测），第 4,655 步、第 16.16 天撞上 51,200 条；实测一个不带定时器的活动循环在第 51,201 条事件处被服务端终止，原因是 `Workflow history count exceeds limit.`（`python3 calc/15.py`）。
- **每 1,000 步续新一次仍然越过告警线**：带定时器的轮询每 1,000 步做一次 Continue-As-New，每个 run 有 11,005 条事件，超过 10,240；要压在服务端 4,096 条的续新建议线以下，每个 run 至多 371 步，更稳的做法是读 SDK 暴露的续新建议[[2]](https://github.com/temporalio/temporal/blob/main/common/dynamicconfig/constants.go)[[4]](https://docs.temporal.io/workflow-execution/continue-as-new)。
- **重放代价随历史长度超线性上涨**：实测重放 6,005 条事件用 14.7 ms，48,005 条用 236.7 ms，事件多 8 倍、时间多 16.1 倍；解码后的历史在 Go 堆里约 792 B/条，是序列化体积的 6.7 倍。关掉粘性缓存后，同一个 1,000 步工作流的 Worker CPU 从 1.88 s 涨到 25.10 s，多 13.4 倍。
- **一次 map 遍历让 200 次重放失败 176 次**：Go 规范不保证 map 的遍历顺序[[5]](https://go.dev/ref/spec)，Temporal Go SDK 文档把「用 range 遍历 map」列为工作流代码的禁忌[[6]](https://github.com/temporalio/sdk-go/blob/main/workflow/doc.go)，Azure Durable Functions 的 Go 文档也写了同一条[[7]](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-code-constraints)。Go SDK 默认的 BlockWorkflow 策略下，非确定性错误不会让执行失败，服务端会一直重试工作流任务，直到代码修好或工作流超时[[8]](https://github.com/temporalio/sdk-go/blob/main/internal/internal_task_handlers.go)。
- **代码演进有两条路**：补丁（Go 的 `GetVersion`）在同一份代码里保留新旧分支，旧执行全部离开保留期后才能删旧分支[[9]](https://docs.temporal.io/develop/go/versioning)；Worker Versioning 让 Pinned 工作流整个生命周期都留在同一个 Worker 部署版本上，代价是旧版本 Worker 要一直留到它排空[[10]](https://docs.temporal.io/worker-versioning)。

本篇落在全书「执行与幂等」维度上。这个维度在 [RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md) 首次展开，关心至少一次投递怎样不变成重复的副作用，典型量是幂等键、租约超时、DLQ 积压、排空窗口和 Replay 确定性。上一篇 [RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md) 讲单个任务的租约和幂等键，本篇讲由几十上百个任务串成、要跑几小时到几十天的流程：进度怎样落在事件历史里，代码怎样在历史上重放，以及重放带来的确定性、历史长度和发版问题。Saga 补偿与跨服务事务见 [DATA-09｜共识与协调｜跨服务数据一致性：2PC 阻塞窗口、Transactional Outbox、Saga 补偿、幂等键与实时对账](https://zyaochen.github.io/sre-data/09-2pc-saga-outbox/)；Agent 场景的步数与 token 预算、工具调用循环见 [AI-18｜Agent 与 AI 经济性｜Agent 运行时可靠性与防失控：工具调用循环、步数/成本熔断、状态持久化与沙箱池化](https://zyaochen.github.io/sre-ai/18-agent-runtime-reliability/)，本篇只写通用的持久执行引擎。

文中的例子以 Temporal 为主，因为它的上限、默认值和指标都能在源码里逐个核对；Cadence、Azure Durable Functions、Restate 和 AWS Step Functions 用同一套机制，差别在上限的数值。实测环境在这里写一次：Apple M4 Pro、macOS 15（Darwin 24.6.0）、Go 1.26.1、Temporal Go SDK v1.53.0、Temporal CLI 1.10.2 内置的开发服务器（Server 1.32.3，内存 SQLite），单个 Worker 进程。复测入口是 `python3 calc/15.py --measure`，它会生成 Go 测试程序并对着本地开发服务器重跑全部测量，结果随机器不同会有出入。

下图把三类故障画在同一条处理链路上：Worker 拿到一个工作流任务，缓存命中时只处理新事件，未命中时从第 1 条事件重放，两条路都要让代码产出的命令和历史对上。

![三类故障都卡在历史与代码的比对上](assets/15-durable-execution-workflows/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 多日流程为什么不能放在内存协程或状态表里 | 在途流程数（Little 定律）；事件溯源加确定性重放；检查点的期望耗时 | `python3 calc/15.py` |
| 第 2 章 | 发版后几千个执行为什么同时卡住 | 命令与事件比对；时间、随机数、map 遍历；BlockWorkflow | `WorkflowReplayer`、`workflowcheck` |
| 第 3 章 | 工作流为什么在第 16 天被终止，续新怎么切 | 4,096 / 10,240 / 51,200 三条线；Continue-As-New；重放代价 | `temporal workflow describe`、`GetContinueAsNewSuggested()` |
| 第 4 章 | 改代码怎样不打断在途执行，Worker 要多大 | 补丁生命周期；Pinned 与 Auto-Upgrade；粘性缓存命中率 | `GetVersion`、Worker 部署版本、`temporal_sticky_cache_*` |
| 第 5 章 | 公开事故里历史超限和重放失败是怎样发生的 | 大载荷撑爆历史；SDK 升级改变本地活动的分组 | issue、PR 与发行说明原文 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 多日流程的进度要落在只追加的事件历史里

订单履约、计费周期、数据回填、人工审批，这类流程从几分钟跑到几十天，中间要调用十几个外部系统、等待外部信号。它们的难点在于跨越进程寿命：一次发版、一次节点回收、一次 OOM，流程都要能从中断处接着走，并且已经做过的外部动作不再做第二次。

### 1.1 内存协程：进程重启时，在途的流程一起消失

最直接的写法是在服务进程里起一个协程或线程，按顺序调用各步，中间用 `sleep` 等待。按 Little 定律 $`L = \lambda W`$，每秒发起 1 个流程、每个流程跑 1 h，任一时刻在途的流程是 3,600 个；流程跑 30 天，在途数就是到达率乘以 30 天。进程一重启，这些流程的局部变量、已经走到第几步、等待中的定时器全部丢失。

优雅停机解决不了这个问题。[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md) 讲的排空预算以秒计，一个还要等 20 天的流程排不空；发版频率越高，跑完全程的流程越少。

### 1.2 状态表加定时扫描：半完成的僵尸状态

第二种写法把每个流程存成数据库里的一行，`status` 列记录走到哪一步，定时任务扫表推进。它扛得住进程重启，问题出在每一步的「调用外部系统」和「更新状态行」不在同一个事务里：

- 调用成功、更新前进程崩溃：状态行还停在上一步，下次扫描重做一遍，外部动作执行两次。
- 先把状态改成 `processing` 再调用，调用中途崩溃：这一行永远停在 `processing`，既没有失败也不会推进，就是半完成的僵尸状态。要救它，就得给每个中间状态加超时扫描、加「超时后到底做没做」的查询分支。
- 等待外部信号、定时器、分支和重试都要变成表里的列和扫描规则，流程逻辑散落在调度器、扫描任务和回调处理里。

第一种情况就是 [RT-14](./14-job-queues-cron-idempotency.md) 里租约到期后的重复执行，第二种是它的幂等表里卡住的 `processing` 键。状态表方案把每一步都变成一个需要自己设计租约、幂等和超时的任务，流程越长，这样的状态越多。

### 1.3 事件溯源加确定性重放

持久执行引擎换了一种保存进度的方式。事件溯源的定义是把应用状态的每一次变化记录成一串事件，状态可以从事件序列重建[[11]](https://martinfowler.com/eaaDev/EventSourcing.html)。Temporal 把它用在工作流上：服务端为每个工作流执行保存一份只追加的事件历史，活动被调度、开始、完成，定时器启动、触发，信号到达，各是一条事件[[1]](https://docs.temporal.io/workflow-execution/event)。

Worker 拿到一个工作流任务时，从头运行工作流代码。代码每次调用 `ExecuteActivity`、`Sleep` 这类 API，SDK 产出一条命令；如果历史里已经有对应的事件，SDK 不再真正执行，直接把历史里记下的结果交还给代码，代码就这样「快进」到上次中断的位置，再往后执行新的步骤[[12]](https://docs.temporal.io/workflow-definition)。Cadence 把这种性质称为 fault-oblivious stateful workflow：工作流代码的局部变量和它创建的线程，不受进程和服务端故障影响[[13]](https://cadenceworkflow.io/docs/concepts/workflows)。Restate 用 journal 记录每一步及其结果，崩溃后重放 journal、跳过已完成的步骤[[14]](https://docs.restate.dev/concepts/durable_execution)；Azure Durable Functions 的编排函数同样用事件溯源，每次从头重放[[7]](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-code-constraints)。

这套机制对工作流代码提出一个硬要求：同样的历史喂进去，代码要产出同样的命令序列。Temporal 的文档写得很直接，工作流定义要是确定性的才能支持重放[[12]](https://docs.temporal.io/workflow-definition)；Azure 的说法是编排函数会被重放多次，每次都要产出相同的结果[[7]](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-code-constraints)。第 2 章讲这个要求被打破时会发生什么。

外部动作放在活动里执行，结果写进历史。活动仍然是至少一次的：活动执行完、结果还没写进历史时 Worker 崩溃，活动会按重试策略再跑一次。实测的历史里，每个活动都带着 SDK 填的默认重试策略，`MaximumAttempts:0` 表示不限次数。所以活动本身要按 RT-14 的方法做幂等，持久执行省掉的是流程层面的状态表、扫描任务和超时分支。

### 1.4 算例：10 步流程每小时重启一次，从头重试与断点续跑差多少

设流程有 10 个等长步骤，进程重启服从泊松过程、平均每小时一次（示意），重启后重启耗时忽略不计。一段长为 $`t`$ 的工作，中途每遇到一次重启就从这一段开头重来，由泊松过程的无记忆性，完成它的期望耗时是

$$
E(t) = \frac{e^{\lambda t} - 1}{\lambda}
$$

无状态重试每次从第 1 步重来，期望耗时是 $`E(T)`$；持久检查点每次只重做没完成的那一步，期望耗时是 $`10 \cdot E(T/10)`$。`python3 calc/15.py` 的结果，括号里是 20 万次蒙特卡洛模拟：

| 流程总长 $`T`$ | 一次跑完的概率 | 无状态重试 | 持久检查点 |
|---|---|---|---|
| 60 min（每步 6 min） | 36.8% | 103.1 min（+72%，模拟 103.3） | 63.1 min（+5.2%，模拟 63.1） |
| 180 min（每步 18 min） | 5.0% | 1,145.1 min（+536%，模拟 1,133.9） | 209.9 min（+16.6%，模拟 210.1） |

流程长度到了重启间隔的 3 倍，从头重试的期望耗时是 1,145.1 min，约 19.1 h；断点续跑只多出 16.6%。这里只算了时间，从头重试还会把前面已经成功的外部动作再做一遍，每一次都依赖 RT-14 的幂等键挡住。

![3 小时流程从头重试要 19.1 小时](assets/15-durable-execution-workflows/fig-02.svg)

## 第 2 章 · 确定性破坏：一处 map 遍历能让发版后的在途执行全部卡住

重放的前提是代码在同一份历史上产出同样的命令。破坏它的来源有两类：工作流代码里本身有不确定的输入（时间、随机数、map 遍历顺序、直接起的 goroutine），以及发版时改了已有步骤的顺序或类型。

### 2.1 重放怎样比对：命令和事件逐条对上

Worker 重放时，SDK 把代码产出的每一条命令和历史里对应位置的事件比较。对不上时，Go SDK 报 `[TMPRL1100] nondeterministic workflow`。下面是实测里的报错开头，历史第 5 条事件调度的是活动 `d`，这次重放代码先产出的是调度活动 `e`：

```text
[TMPRL1100] nondeterministic workflow: history event is ActivityTaskScheduled:
(ActivityId:5, ActivityType:(Name:d) ...), replay command is ScheduleActivityTask:
(ActivityId:5, ActivityType:(Name:e) ...)
```

这个比对的粒度有限。Temporal 的 Go 版本控制文档说明，Go SDK 的运行时检查只覆盖增加、删除、调换 `ExecuteActivity`、`NewTimer`、`SideEffect` 等调用，不检查活动的输入参数和定时器时长，各 SDK 的实现也不一样，不能代替重放测试[[9]](https://docs.temporal.io/develop/go/versioning)。sdk-go 有一个 2026-11-19 提交、到 12 月仍未关闭且没有维护者回复的 issue：Worker 重启后加载了调换两个活动顺序的代码，等在最后一个活动上的执行没有报非确定性错误，而是把两个活动的结果对调后完成了，报告者称 Java、Python SDK 在同样步骤下会报错[[15]](https://github.com/temporalio/sdk-go/issues/2908)。这条尚未被确认，但它说明运行时检查只是兜底。

### 2.2 时间、随机数和 map 遍历

Temporal Go SDK 在包文档里列出了工作流代码的约束：只通过 SDK 的函数和时间交互（`workflow.Now`、`workflow.Sleep`），不直接起 goroutine，不用 range 遍历 map，因为 map 的遍历顺序是随机的[[6]](https://github.com/temporalio/sdk-go/blob/main/workflow/doc.go)。

- 时间：`time.Now()` 在首次执行和一周后的重放里返回不同的值，用它决定分支，重放就会走另一条路。`workflow.Now(ctx)` 返回的是历史里记录的时间。Azure 的对应 API 是 `CurrentUtcDateTime`[[7]](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-code-constraints)。
- 随机数和 UUID：用 `SideEffect` 包起来，首次执行时的结果写进历史，重放时直接返回记录的值，不再执行[[16]](https://docs.temporal.io/develop/go/workflows/side-effects)[[1]](https://docs.temporal.io/workflow-execution/event)。
- map 遍历：Go 语言规范写明 map 的遍历顺序不确定，两次遍历之间也不保证相同[[5]](https://go.dev/ref/spec)。用 range 遍历 map 去调度活动，调度顺序每次重放都可能不同。

map 的影响可以直接量出来。实测工作流用 `for k := range m` 遍历 5 个键的 map，依次调度 5 个活动，首次执行记录下的顺序是 d、e、a、b、c；用 `WorkflowReplayer` 把这份历史重放 200 次，176 次报 TMPRL1100，失败率 88%。改成先对键排序再遍历，200 次全部通过。失败率取决于键的个数和运行时的随机化方式，88% 只对这个例子成立；可以确定的是，只要顺序有一次不同，那次重放就失败。

![map 遍历换序，200 次重放失败 176 次](assets/15-durable-execution-workflows/fig-03.svg)

### 2.3 执行卡在原地，不会自己失败

非确定性错误在线上的表现是「卡住」。Go SDK 的 Worker 选项 `WorkflowPanicPolicy` 默认是 BlockWorkflow，源码注释写的是默认行为会阻塞工作流执行，直到问题被修复[[17]](https://github.com/temporalio/sdk-go/blob/main/internal/internal_worker.go)；处理这一分支的代码注释进一步说明，第一次返回的错误会变成 WorkflowTaskFailed，之后的尝试被忽略、引发工作流任务超时，服务端会一直重试，直到问题修复或工作流超时[[8]](https://github.com/temporalio/sdk-go/blob/main/internal/internal_task_handlers.go)。另一个选项 FailWorkflow 会直接让执行失败。

BlockWorkflow 的好处是可以修：回滚代码或补上版本分支，卡住的执行在下一次重试时就能继续。代价是爆炸半径大且没有自然的终点。按 `python3 calc/15.py` 的示意参数，20,000 个在途执行均匀分布在一个 10 步流程的各步上，发版改动了第 3 步之后产出的命令：已经走过第 3 步的执行，历史里有旧命令对应的事件，重放全部对不上，占 70%，即 14,000 个执行卡住；还没走到的 30% 不受影响，新启动的执行也全部正常。这就是开头第 ① 个问题的现象：报错只出现在老执行上，新执行的指标一片正常。

发版本身会放大它。滚动重启清空了每个 Worker 的粘性缓存，所有在途执行的下一个工作流任务都要从头重放，比对在同一时间段集中发生；缓存命中的执行只处理新事件，代码改动要等它被换出缓存才暴露，于是同一个问题在发版后的几小时里陆续冒出来。

### 2.4 在 CI 里拦：重放测试和静态检查

能在发版前拦住非确定性问题的只有两样东西。

第一是重放测试。Temporal 的 Go 测试文档给出的做法是：从生产导出一批真实的事件历史（`temporal workflow show --workflow-id <id> --output json`），在 CI 里用 `WorkflowReplayer` 加载新代码逐个重放，重放出错就让 CI 失败[[18]](https://docs.temporal.io/develop/go/testing-suite)。历史要覆盖每种工作流类型、各个分支和各个阶段，尤其是长时间等待在某一步上的执行，它们最可能在发版时撞上改动。

第二是静态检查。sdk-go 附带的 `workflowcheck` 分析工作流函数的调用图，标出 map 遍历、`time.Now`、直接起 goroutine 这类调用；README 写明它抓不到全局变量修改之类的所有情况，只是辅助[[19]](https://github.com/temporalio/sdk-go/tree/main/contrib/tools/workflowcheck)。实测它对 map 遍历的报告是 `rt15bench.MapFanout is non-deterministic, reason: iterates over map`；先排序再遍历的版本同样被报出来，这是误报，确认无误后可以用 `//workflowcheck:ignore` 注释压掉。静态检查发现的是代码模式，重放测试发现的是对真实历史的破坏，两者互补。

## 第 3 章 · 历史膨胀：5 分钟轮询一次的工作流在第 16 天被服务端终止

只追加的历史解决了进度保存，也带来了历史长度问题：工作流里每做一步，历史就多几条事件，循环不停，历史就不停变长。

### 3.1 三条线：续新建议、告警和终止

Temporal 服务端的默认限制在 `constants.go` 里按命名空间配置，事件数和字节数各有三条线[[2]](https://github.com/temporalio/temporal/blob/main/common/dynamicconfig/constants.go)：

| 动态配置项 | 事件数 | 历史大小 | 到线后的行为 |
|---|---|---|---|
| `limit.historyCount/historySize.suggestContinueAsNew` | 4,096 | 4 MiB | 在 WorkflowTaskStarted 事件里给出续新建议 |
| `limit.historyCount/historySize.warn` | 10,240 | 10 MiB | 服务端记告警日志 |
| `limit.historyCount/historySize.error` | 51,200 | 50 MiB | 终止执行 |

文档的说法是服务端在 10,240 条事件后记告警，超过 51,200 条事件或 50 MB 时终止执行[[1]](https://docs.temporal.io/workflow-execution/event)[[20]](https://docs.temporal.io/self-hosted-guide/defaults)。单位说明：源码里的大小写作 `50*1024*1024` 字节，本篇统一写 MiB（1 MiB = 1,048,576 B），事件数指 `temporal workflow describe` 返回的 `historyLength`。

其他引擎的上限不同，机制相同。AWS Step Functions 标准工作流单个执行至多 25,000 条历史事件，到了执行直接失败[[3]](https://docs.aws.amazon.com/step-functions/latest/dg/service-quotas.html)；Cadence 文档举的例子是单个工作流跑不了 10 万个活动，建议用子工作流分片[[13]](https://cadenceworkflow.io/docs/concepts/workflows)；Azure Durable Functions 说一个永远循环、不做 continue-as-new 的编排，历史会随每个调度的任务累积，最终导致性能问题和过度的内存占用[[21]](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-eternal-orchestrations)。

### 3.2 算例：每 5 分钟轮询一次，跑 30 天

设一个工作流每 5 分钟调用一次活动查询外部状态，查完用定时器等下一次（示意场景），计划跑 30 天。每一步在历史里留下 11 条事件：活动的调度、开始、完成 3 条，定时器的启动、触发 2 条，活动完成和定时器触发各唤醒一次工作流任务，每次 3 条（调度、开始、完成）。实测 100 步的历史正好是 1,105 条，即每步 11 条、外加开头结尾固定的 5 条。（开发服务器上的定时器按约 1 s 粒度触发，所以这项实测用的是 100 步，30 天的数字由每步事件数推算。）

`python3 calc/15.py` 的结果：

- 每天 288 次，30 天 8,640 步、95,045 条事件，是终止线 51,200 的 1.86 倍。
- 第 372 步（第 1.29 天，31.0 h）越过 4,096 条的续新建议线；第 931 步（第 3.23 天，77.6 h）越过 10,240 条的告警线；第 4,655 步（第 16.16 天，387.9 h）越过 51,200 条，执行被终止。第 10 天时历史约 31,685 条，第 30 天计划值 95,045 条。
- 实测载荷 64 B 时每步约 1,127.7 B，到第 4,655 步历史只有 5.01 MiB，先撞上的是事件数。每步载荷超过约 11.0 KiB 时，50 MiB 的大小限制会先到；第 5 章的公开事故就是这一种。
- 同样的事件数若放在 Step Functions 上，第 2,273 步就到 25,000 条。

![5 分钟轮询 16.2 天后被终止](assets/15-durable-execution-workflows/fig-04.svg)

为了确认终止的行为，实测跑了一个 9,000 步、每步只有一个活动（6 条事件）的循环，不做续新。执行在第 8,533 个活动完成后被服务端终止，历史停在 51,201 条（5.86 MiB），最后一条事件是 `WorkflowExecutionTerminated`，原因 `Workflow history count exceeds limit.`，身份是 `history-service`。按模型 $`(51{,}200 - 5) / 6 = 8{,}532.5`$，和实测的 8,533 一致。

### 3.3 Continue-As-New 怎么切

Continue-As-New 让工作流在某一步主动结束当前 run，同时用新参数启动一个新 run：新执行的 Workflow Id 不变、Run Id 不同，从一份空的历史开始[[4]](https://docs.temporal.io/workflow-execution/continue-as-new)。需要跨 run 保留的状态放进新 run 的参数里。Azure 把这类永不结束的编排叫 eternal orchestration，用的是同一个办法[[21]](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-eternal-orchestrations)。

切多大一段，要拿每步事件数去对三条线。按每步 11 条：

| 续新间隔 | run 数（30 天） | 每个 run 的事件数 | 越过告警线 10,240 | 越过续新建议线 4,096 |
|---|---|---|---|---|
| 每 1,000 步 | 9 | 11,005 | 是 | 是 |
| 每 300 步 | 29 | 3,305 | 否 | 否 |

每 1,000 步续新一次，每个 run 仍会越过告警线；要压在续新建议线以下，每个 run 至多 371 步，压在告警线以下至多 930 步。只有活动、没有定时器的循环每步 6 条，每 1,000 步续新时每个 run 是 6,005 条。实测这样一个 9,000 步、每 1,000 步续新的工作流，共 9 个 run，最后一个 run 的历史是 6,005 条、0.68 MiB，正常完成。

更稳的做法是让服务端来判断。服务端在 WorkflowTaskStarted 事件里给出续新建议[[2]](https://github.com/temporalio/temporal/blob/main/common/dynamicconfig/constants.go)，Go SDK 用 `workflow.GetInfo(ctx).GetContinueAsNewSuggested()` 读出，同时还有 `GetCurrentHistoryLength()` 和 `GetCurrentHistorySize()`。实测第一次出现建议是在第 4,101 条事件处。按建议续新，事件数和字节数两条线都照顾到了，载荷变大时不用改步数。

续新之后还有两处要注意。一是排障工具要跟着变：`temporal workflow reset` 支持 `--type LastContinuedAsNew`，从最近一次续新的位置重置[[22]](https://docs.temporal.io/cli/workflow)；按 Workflow Id 查到的是当前 run，旧 run 的历史要带 Run Id 查。二是外部调用方如果按 Run Id 发信号或查询，续新后会找不到执行，应用里统一按 Workflow Id 寻址。

### 3.4 重放代价随历史长度超线性上涨

历史长了，每次缓存未命中时的重放也变贵。实测用 `WorkflowReplayer` 重放三份只有活动的历史，每份 5 次取最短：

| 历史 | 序列化大小 | 解码后的 Go 堆 | 重放耗时 | 累计分配 |
|---|---|---|---|---|
| 1,000 步，6,005 条 | 0.67 MiB（118 B/条） | 4.5 MiB（792 B/条） | 14.7 ms（2.45 µs/条） | 34 MiB |
| 4,000 步，24,005 条 | 2.73 MiB（119 B/条） | 18.1 MiB（791 B/条） | 82.9 ms（3.45 µs/条） | 422 MiB |
| 8,000 步，48,005 条 | 5.50 MiB（120 B/条） | 36.3 MiB（792 B/条） | 236.7 ms（4.93 µs/条） | 1,570 MiB |

口径说明：「序列化大小」是服务端报告的 `historySizeBytes`；「解码后的 Go 堆」是把历史反序列化成对象后、两次 GC 之后 `runtime.MemStats.HeapAlloc` 的增量，不是进程 RSS；「累计分配」是重放过程中的 `TotalAlloc`，表示分配压力，不是驻留峰值；耗时是 5 次中的最小值，不是分位数。

从 6,005 条到 48,005 条，事件多 8.0 倍，解码后的堆也多 8.0 倍，是线性的；重放时间多 16.1 倍，累计分配多 45.9 倍，是超线性的。每条事件的重放成本从 2.45 µs 涨到 4.93 µs。超线性的具体来源本篇没有定位，累计分配的增长说明重放过程中有随历史长度变长的中间结构。对运维的含义是：同样的事件总数，切成短 run 重放更便宜；一份历史在 Go 堆里大约是序列化体积的 6.7 倍，估内存时不能拿 `historySizeBytes` 直接用。

![事件多 8 倍，重放慢 16.1 倍](assets/15-durable-execution-workflows/fig-05.svg)

## 第 4 章 · 发版是重放最集中的时刻：补丁、Worker Versioning 与缓存规格

前三章的问题在发版时同时出现：代码变了，缓存清空了，每个在途执行都要在新代码上重放一遍自己的历史。本章讲怎样改代码不打断在途执行，以及 Worker 要按什么规格准备。

### 4.1 补丁：同一份代码里保留新旧分支

补丁是 Temporal 的第一种版本控制方式，文档把它比作功能开关：为一处改动定义一个逻辑分支，新执行走新代码，在途执行重放时仍走旧代码[[9]](https://docs.temporal.io/develop/go/versioning)。Go SDK 里写作：

```go
v := workflow.GetVersion(ctx, "use-sorted-keys", workflow.DefaultVersion, 1)
if v == workflow.DefaultVersion {
    // old path: kept until every execution that took it has left retention
} else {
    // new path
}
```

`DefaultVersion` 的值是 -1[[23]](https://github.com/temporalio/sdk-go/blob/main/internal/workflow.go)。首次执行到这里的新执行，会在历史里写一个版本标记，之后重放都返回 1；在途的旧执行历史里没有这个标记，重放时返回 -1，走旧分支。

补丁的生命周期有五步，见下图。关键在最后一步什么时候能做：文档的说法是，等版本 1 之前的工作流执行都离开保留期之后，才能删掉对应版本的代码[[9]](https://docs.temporal.io/develop/go/versioning)。删之前把最小支持版本从 `DefaultVersion` 改成 1，这时如果还有旧历史被重放，会直接报错，而不是悄悄走错分支。已经关闭的执行在保留期内仍可能因为查询被重放，所以「没有 Running 的旧执行」还不够，要等保留期过去。

![补丁分支要等旧执行离开保留期才能删](assets/15-durable-execution-workflows/fig-06.svg)

一个跑 30 天的工作流配上 7 天的保留期（示意），一个补丁分支至少要在代码里留 37 天。补丁多了，工作流函数里就是一层层的版本判断，这是补丁方案的长期成本。

### 4.2 Worker Versioning：Pinned 与 Auto-Upgrade

第二种方式把版本放到 Worker 部署上。每个 Worker 部署版本由部署名加 Build ID 标识[[10]](https://docs.temporal.io/worker-versioning)，工作流类型声明自己的版本行为：

- Pinned：工作流保证在同一个 Worker 部署版本上跑完[[10]](https://docs.temporal.io/worker-versioning)。代码可以随意改，不用补丁；代价是旧版本的 Worker 要一直留着，直到钉在它上面的执行全部结束。版本在这期间处于 Draining 状态，全部关闭后变为 Drained；文档还提醒，已关闭的执行在保留期内被查询时，仍可能在该版本的 Worker 上重跑部分代码[[10]](https://docs.temporal.io/worker-versioning)。
- Auto-Upgrade：工作流跟随当前版本迁移到新 Worker 上，不受单一版本限制，要靠补丁手动保持重放安全[[10]](https://docs.temporal.io/worker-versioning)。

新版本可以先作为 Ramping Version 接一部分新工作流，比例在 0 到 100 之间[[10]](https://docs.temporal.io/worker-versioning)。可见性里有 `TemporalWorkerDeploymentVersion` 这类搜索属性，用来查某个版本上还有多少执行[[24]](https://docs.temporal.io/search-attribute)。

怎么选取决于执行时长。几分钟到几小时的工作流用 Pinned，旧版本很快排空，发版几乎不需要补丁；跑几十天的工作流用 Pinned，就意味着每发一次版就多一组要留几十天的旧 Worker，这时 Auto-Upgrade 配合补丁通常更省资源。确实要把钉住的执行挪到新版本时，文档给的入口是 `temporal workflow update-options`[[10]](https://docs.temporal.io/worker-versioning)，挪过去之前同样要过重放测试。两种方式都需要第 2.4 节的重放测试兜底。

### 4.3 缓存命中率决定 CPU，历史长度决定重放时的内存

Worker 会把执行中的工作流状态缓存在内存里，后续的工作流任务优先派给同一个 Worker，Worker 只需处理新事件[[25]](https://docs.temporal.io/sticky-execution)。这就是粘性执行。Worker 如果没有在 5 s（默认）内从自己的粘性队列取走任务，服务端就关闭这个执行的粘性，把任务放回普通队列，任何 Worker 都可以取走，取走的 Worker 要从头重放[[25]](https://docs.temporal.io/sticky-execution)。Go SDK 的缓存默认容纳 10,000 个执行[[8]](https://github.com/temporalio/sdk-go/blob/main/internal/internal_task_handlers.go)[[26]](https://github.com/temporalio/sdk-go/blob/main/worker/worker.go)，单个 Worker 默认最多并发处理 1,000 个工作流任务[[17]](https://github.com/temporalio/sdk-go/blob/main/internal/internal_worker.go)。

实测分三部分：

- 缓存里的执行占多少内存：让 100 个执行各跑 10、100、500 步后停在等信号上，测每个执行的堆加栈。结果是 28.8 KiB、47.2 KiB、32.2 KiB，在这个范围内波动，没有随历史长度增长。从测量看，缓存里留下的是工作流的协程和局部状态，历史处理完没有常驻。按默认 10,000 个的容量，缓存占 282–461 MiB。
- 一次全量重放占多少内存：按实测的 792 B/条，重放一份 51,200 条的历史，解码后的对象约 38.7 MiB；同时有 20 个执行在重放（示意），约 773 MiB。这部分是瞬时的，和历史长度、并发重放数成正比。
- 未命中让 CPU 涨多少：同一个 1,000 步工作流，缓存开着时 Worker 进程 CPU 1.88 s，缓存容量设为 1（每个工作流任务都从头重放）时 25.10 s，多 13.4 倍；墙钟时间从 50.03 s 到 63.03 s。这期间共重放了 3,006,003 条事件，折合每条事件多花约 7.7 µs CPU。

把这三部分合起来，Worker 的规格可以这样估：

$$
\text{CPU}_{\text{replay}} \approx R_{\text{wft}} \times p_{\text{miss}} \times N_{\text{events}} \times c_{\text{event}}
$$

取 500 个工作流任务/s、每份历史 10,000 条（示意），$`c_{\text{event}}`$ 用实测的 7.7 µs：未命中率 1% 时额外 0.39 核，5% 时 1.93 核，50% 时 19.31 核，100% 时 38.62 核。

![缓存未命中把 CPU 放大 13.4 倍](assets/15-durable-execution-workflows/fig-07.svg)

两个直接的运维结论：缓存容量小于活跃执行数时，执行会被强制驱逐（`temporal_sticky_cache_total_forced_eviction`），稳态下就有未命中，CPU 和历史长度一起涨；续新把 $`N_{\text{events}}`$ 压住，同时也压住了未命中时的代价。

### 4.4 滚动发布：缓存清空和代码变更叠在一起

把 4.1–4.3 放回发版过程：每重启一个 Worker，它缓存里的执行都失去粘性，下一个工作流任务被别的 Worker 取走并从头重放。滚动发布越快，同一时间段内的未命中率越高；按上面的公式，未命中率从 1% 涨到 50%，同样的流量要多出约 19 核 CPU。如果这次发版恰好带着非确定性改动，重放出来的就是大面积的 TMPRL1100。

对应的做法是：发版前跑重放测试；Worker 留出 CPU 余量或分批重启，让未命中摊开；看 `temporal_workflow_task_replay_latency` 和 `temporal_sticky_cache_miss` 判断重放风暴何时过去[[27]](https://github.com/temporalio/sdk-go/blob/main/internal/common/metrics/constants.go)。

## 第 5 章 · 典型故障与公开事故：历史超限、SDK 升级后重放失败与发版卡死

### 5.1 【公开事故】fishsense-services 2026-10：每页 500 个预签名 URL 撑爆历史，回填在 15,000 张处被终止

这起事故的原始材料是项目维护者在自己仓库里写的 issue 和修复 PR[[28]](https://github.com/UCSD-E4E/fishsense-services/issues/169)[[29]](https://github.com/UCSD-E4E/fishsense-services/pull/205)。

经过：2026-10-20 10:48 PDT，Temporal 的 history service 终止了缩略图回填工作流 `thumbnail-backlog-20261020`（v0.19.0），原因是 `Workflow history size exceeds limit.`。这时它已经记录了约 15,000 张缩略图，运行了约 50 分钟，还有约 50,000 张没有做[[28]](https://github.com/UCSD-E4E/fishsense-services/issues/169)。

原因：这个工作流在单个执行里按页处理一个租户积压的渲染任务，每页活动的输入和结果都带着至多 500 个预签名 GET 和 PUT URL，每个约 600 个字符；每一页的载荷都留在同一份历史里，issue 估计每页让历史增长约 1 MB 或更多，直到撞上大小上限[[28]](https://github.com/UCSD-E4E/fishsense-services/issues/169)。对照第 3.2 节，这是「每步载荷超过约 11.0 KiB 时，大小限制先到」的情形：终止原因写的是 history size，不是 history count，约 30 页的载荷先撞上了大小上限。同一个仓库里的另一个回填流程把每个任务放进各自的子工作流，父工作流的历史只存小的结果报告，没有这个问题。

处置：当天的临时办法是手动重启回填（`thumbnail-backlog-20261020-2`，…），它跳过已经记录的缩略图，每次能再做约 15,000 张[[28]](https://github.com/UCSD-E4E/fishsense-services/issues/169)。修复 PR 于 2026-10-21 06:08 UTC 合入：每处理 10 页（`PAGES_PER_RUN = 10`）调用一次 `continue_as_new`，把剩余租户、已有报告和是否已唤醒下游处理器放进 carry 对象传给新 run；这个切换放在 `workflow.patched("thumbnail-backlog-continue-as-new")` 后面，让已经在跑的 run 能正常重放[[29]](https://github.com/UCSD-E4E/fishsense-services/pull/205)。PR 描述里写，完成 67,431 张缩略图之前要靠手动重启循环推进；测试覆盖了一个 23 页加另一个租户的积压跨越至少 3 个 run、每个 run 至多 12 页[[29]](https://github.com/UCSD-E4E/fishsense-services/pull/205)。

![一次回填在 15,000 张处被终止](assets/15-durable-execution-workflows/fig-08.svg)

从这起事故里能带走三点。大载荷不进历史，传对象存储的键或在活动里现取，历史大小和每步载荷成正比；续新按页数切的同时，也可以按 `get_current_history_size()` 切，issue 里列了这两种做法[[28]](https://github.com/UCSD-E4E/fishsense-services/issues/169)；修复本身也是一次工作流代码改动，它和续新一起放在补丁后面，避免修复引发第二轮非确定性错误。

### 5.2 【公开事件·审计报告】Temporal TypeScript 与 Python SDK 2026-09：升级 SDK 后，新记录的历史在同一版本上重放失败

这是两个 SDK 仓库里由用户提交、维护者修复的 issue。

TypeScript SDK：2026-09-28，一位用户报告从 1.22.0 升级到 1.23.0 及以上后，由 1.23.0 及以上版本的 Worker 写下的工作流历史，无法被同样 1.23.0 及以上版本的 Worker 重放，报错是 `[TMPRL1100] Nondeterminism error: Activity type of scheduled event 'EXTRACT_FOO' does not match activity type of activity command 'GENERATE_BAR'`[[30]](https://github.com/temporalio/sdk-typescript/issues/2455)。最小复现是两个并发的本地活动，各自完成后再调度一个普通活动；后调度的本地活动先完成，并且它的分支在调度下一个活动前多一次微任务跳转，生产代码里这次跳转来自并发限制器 p-limit。报告者认为问题来自 sdk-rust 的一个改动，issue 注明部分内容由 AI 协助撰写[[30]](https://github.com/temporalio/sdk-typescript/issues/2455)。

Python SDK：更早的 2026-09-17，另一位用户报告 1.32.0 和 1.33.0 上，一个启动多个本地活动、等待其中最先完成者的工作流，历史在记录它的同一 SDK 版本上重放失败：一个本地活动记录下的结果被交给了另一个本地活动的句柄，类型不符而报错；1.31.0 上重放正常[[31]](https://github.com/temporalio/sdk-python/issues/1881)。

修复在共享的 Rust Core 里：sdk-rust PR #1616 于 2026-09-30 合入，在本地活动的标记里记录每个结果是在哪一次激活里交付的，重放时保持同样的分组；PR 写明无法回溯修复在此之前产生的历史，只能防止以后的工作流出问题[[32]](https://github.com/temporalio/sdk-rust/pull/1616)。TypeScript SDK v1.25.0（2026-10-27）的发行说明写的是：对新记录的历史，重放会保留哪些本地活动结果是一起交付的，旧的标记保持原有行为[[33]](https://github.com/temporalio/sdk-typescript/releases/tag/v1.25.0)。

这起事件和第 2 章的区别是，用户的工作流代码没有改，改的是 SDK 内部把事件分组交给代码的方式，结果和改代码一样：命令和事件对不上。可操作的结论有两条：升级 SDK 也是一次发版，重放测试要包含「新版本 SDK 写下的历史在新版本上重放」；修复只对新历史生效，升级前写下的、受影响版本写下的历史要单独确认能否重放，必要时用 `temporal workflow reset` 处理。

### 5.3 【示意】发版引入 map 遍历，滚动重启后 14,000 个执行卡住、Worker CPU 打满

以下为按机制构造的示意场景，数字为算例。

一个 10 步的开户流程平均在途 20,000 个执行。某次发版把第 3 步之后的「通知各下游系统」从固定列表改成遍历一个 map 调度活动。滚动重启开始后：

1. 每个 Worker 重启时，它缓存里的执行失去粘性，转到其他 Worker 上从头重放；Worker 集群的未命中率在发版窗口里接近 50%，按第 4.3 节的估算多出约 19.31 核 CPU，`temporal_workflow_task_replay_latency` 和 `temporal_sticky_cache_miss` 一起上涨。
2. 已经走过第 3 步的执行，历史里有旧的调度顺序，重放到这里对不上，约 70%、14,000 个执行报 `NonDeterminismError`，`temporal_workflow_task_execution_failed{failure_reason="NonDeterminismError"}` 持续增长。
3. 默认的 BlockWorkflow 策略下，这些执行不失败，服务端反复重试它们的工作流任务，每次重试又是一次全量重放，CPU 一直下不来。
4. 没走到第 3 步的执行和新启动的执行一切正常，订单入口的成功率没有变化，问题最先在「开户完成数」这个业务指标上显现。

处置顺序：先回滚 Worker 代码，卡住的执行在下一次重试时自动恢复；再把 map 遍历改成按键排序，并把「第 3 步之后改为排序遍历」放进 `GetVersion` 分支；最后把一批走过第 3 步的生产历史加进重放测试。如果回滚前已有执行在新代码上记录了新的顺序，回滚后它们会反过来对不上，这批执行用 `temporal workflow reset` 重置到改动之前的工作流任务。

## 第 6 章 · Runbook：非确定性、历史膨胀与重放风暴

先按下图确定是哪一类问题，再进入对应的检查项。

![先看失败原因，再决定重置还是补丁](assets/15-durable-execution-workflows/fig-09.svg)

- [ ] **非确定性错误计数**：看 `temporal_workflow_task_execution_failed{failure_reason="NonDeterminismError"}`（Prometheus 导出时计数器名可能带 `_total` 后缀）；发版后 10 min 内从 0 变为持续增长 → 判为代码与历史不符，先回滚 Worker，再查改动，不要先重置执行。
- [ ] **确认卡住的执行和报错位置**：`temporal workflow describe --workflow-id <id> --output json` 看 `pendingWorkflowTask.attempt`，`temporal workflow show --workflow-id <id> --output json` 导出历史；报错里 `history event is ...` 与 `replay command is ...` 不同 → 按 2.1 节的报错定位改动的代码行。
- [ ] **按版本圈定爆炸半径**：`temporal workflow list --query "ExecutionStatus='Running' AND WorkflowType='<type>'"` 统计在途执行；用了 Worker Versioning 时加 `TemporalWorkerDeploymentVersion='<deployment>:<build-id>'` 条件 → 受影响的执行数超过在途数的 1%（示意阈值）时按事故处理。
- [ ] **重置已写坏的执行**：回滚后仍报错的执行（已在新代码上记录了新事件），先用 `temporal workflow describe --workflow-id <id> --reset-points true` 看自动重置点，再 `temporal workflow reset --workflow-id <id> --type LastWorkflowTask --reason <text>`；批量用 `--query`，批量时只能用 FirstWorkflowTask、LastWorkflowTask 或 BuildId 类型 → 先对 1 个执行试，确认后再批量。
- [ ] **历史长度巡检**：对长时间运行的类型抽查 `temporal workflow describe --workflow-id <id> --output json` 的 `historyLength` 与 `historySizeBytes`（`HistoryLength` 搜索属性只对已关闭的执行可用）；超过 10,240 条或 10 MiB → 加续新；超过 4,096 条或 4 MiB 而代码里没有读续新建议 → 改为按 `GetContinueAsNewSuggested()` 续新。
- [ ] **续新间隔核对**：用 `python3 calc/15.py` 的 `can_plan()` 代入每步事件数和计划步数；每个 run 的事件数超过 4,096 → 缩短续新间隔；每步载荷超过 11.0 KiB → 大小限制先到，大载荷改存对象存储，历史里只放键。
- [ ] **被终止的执行**：`temporal workflow list --query "ExecutionStatus='Terminated' AND CloseTime > '<ISO 时间>'"`，逐个看最后一条事件的原因；原因是 `Workflow history count exceeds limit.` 或 `Workflow history size exceeds limit.` → 判为历史膨胀，补续新后从中断位置重新启动，已完成的外部动作靠活动的幂等键跳过。
- [ ] **粘性缓存命中率**：`temporal_sticky_cache_miss / (temporal_sticky_cache_hit + temporal_sticky_cache_miss)` 稳态超过 5%（示意阈值），或 `temporal_sticky_cache_total_forced_eviction` 持续增长 → 缓存容量小于活跃执行数，调大 `worker.SetStickyWorkflowCacheSize()` 或加 Worker；用 4.3 节的公式估 CPU。
- [ ] **重放耗时**：看 `temporal_workflow_task_replay_latency` 的 P99；P99 超过 1 s（示意阈值）→ 查对应工作流类型的历史长度，长历史的类型优先续新；发版期间上涨属于预期，发版后 30 min 仍不回落 → 查是否有执行在反复重试（上一条非确定性检查）。
- [ ] **工作流任务排队**：`temporal_workflow_task_schedule_to_start_latency` P99 超过 1 s（示意阈值）→ Worker 处理不过来，对照默认 1,000 的并发工作流任务上限和 CPU 使用率，加 Worker 或错开滚动发布的批次。
- [ ] **发版前门禁**：CI 里跑 `WorkflowReplayer` 重放从生产导出的历史，每种工作流类型、每个长等待阶段至少一份；跑 `workflowcheck ./...`（sdk-go `contrib/tools/workflowcheck`）；任一失败 → 不发版；SDK 升级同样走这道门禁。
- [ ] **补丁清理**：列出代码里的 `GetVersion` 调用及其引入日期；某个补丁的旧分支对应的执行已全部关闭、且关闭时间早于命名空间保留期 → 先把最小版本改成 1 发一版，观察一个保留期无报错后再删旧分支；用 Pinned 时看旧部署版本是否已 Drained，Drained 后再下线旧 Worker。

## 延伸阅读

- 本书上一篇：[RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md)，活动层面的租约、幂等键和对账。
- 本书下一篇：[RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md)，新旧版本混跑时载荷与 Schema 的兼容，和工作流参数、活动载荷的演进是同一类问题。
- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，Worker 停机时怎样交还在处理的任务。
- [DATA-09｜共识与协调｜跨服务数据一致性：2PC 阻塞窗口、Transactional Outbox、Saga 补偿、幂等键与实时对账](https://zyaochen.github.io/sre-data/09-2pc-saga-outbox/)：Saga 补偿与 Outbox，工作流里跨服务的回滚逻辑。
- [AI-18｜Agent 与 AI 经济性｜Agent 运行时可靠性与防失控：工具调用循环、步数/成本熔断、状态持久化与沙箱池化](https://zyaochen.github.io/sre-ai/18-agent-runtime-reliability/)：Agent 的步数与成本熔断、检查点与工具循环。
- [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)：活动重试策略对下游的放大。

## 参考文献

[1] Temporal Technologies. Events and Event History, Temporal Docs (2026) [https://docs.temporal.io/workflow-execution/event](https://docs.temporal.io/workflow-execution/event)

[2] Temporal Technologies. common/dynamicconfig/constants.go, temporalio/temporal (2026) [https://github.com/temporalio/temporal/blob/main/common/dynamicconfig/constants.go](https://github.com/temporalio/temporal/blob/main/common/dynamicconfig/constants.go)

[3] Amazon Web Services. Step Functions service quotas, AWS Step Functions Developer Guide (2026) [https://docs.aws.amazon.com/step-functions/latest/dg/service-quotas.html](https://docs.aws.amazon.com/step-functions/latest/dg/service-quotas.html)

[4] Temporal Technologies. Continue-As-New, Temporal Docs (2026) [https://docs.temporal.io/workflow-execution/continue-as-new](https://docs.temporal.io/workflow-execution/continue-as-new)

[5] The Go Authors. The Go Programming Language Specification (2026) [https://go.dev/ref/spec](https://go.dev/ref/spec)

[6] Temporal Technologies. workflow/doc.go, temporalio/sdk-go (2026) [https://github.com/temporalio/sdk-go/blob/main/workflow/doc.go](https://github.com/temporalio/sdk-go/blob/main/workflow/doc.go)

[7] Microsoft. Durable orchestrator code constraints, Azure Durable Functions documentation (2026) [https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-code-constraints](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-code-constraints)

[8] Temporal Technologies. internal/internal_task_handlers.go, temporalio/sdk-go (2026) [https://github.com/temporalio/sdk-go/blob/main/internal/internal_task_handlers.go](https://github.com/temporalio/sdk-go/blob/main/internal/internal_task_handlers.go)

[9] Temporal Technologies. Versioning - Go SDK, Temporal Docs (2026) [https://docs.temporal.io/develop/go/versioning](https://docs.temporal.io/develop/go/versioning)

[10] Temporal Technologies. Worker Versioning, Temporal Docs (2026) [https://docs.temporal.io/worker-versioning](https://docs.temporal.io/worker-versioning)

[11] Martin Fowler. Event Sourcing (2005) [https://martinfowler.com/eaaDev/EventSourcing.html](https://martinfowler.com/eaaDev/EventSourcing.html)

[12] Temporal Technologies. Temporal Workflow Definition, Temporal Docs (2026) [https://docs.temporal.io/workflow-definition](https://docs.temporal.io/workflow-definition)

[13] Cadence Project. Workflows, Cadence Docs (2026) [https://cadenceworkflow.io/docs/concepts/workflows](https://cadenceworkflow.io/docs/concepts/workflows)

[14] Restate. Durable Execution, Restate Docs (2026) [https://docs.restate.dev/concepts/durable_execution](https://docs.restate.dev/concepts/durable_execution)

[15] temporalio/sdk-go. Issue #2908: Reordered activities are not detected as non-determinism after a worker restart (2026) [https://github.com/temporalio/sdk-go/issues/2908](https://github.com/temporalio/sdk-go/issues/2908)

[16] Temporal Technologies. Side Effects - Go SDK, Temporal Docs (2026) [https://docs.temporal.io/develop/go/workflows/side-effects](https://docs.temporal.io/develop/go/workflows/side-effects)

[17] Temporal Technologies. internal/internal_worker.go, temporalio/sdk-go (2026) [https://github.com/temporalio/sdk-go/blob/main/internal/internal_worker.go](https://github.com/temporalio/sdk-go/blob/main/internal/internal_worker.go)

[18] Temporal Technologies. Testing - Go SDK, Temporal Docs (2026) [https://docs.temporal.io/develop/go/testing-suite](https://docs.temporal.io/develop/go/testing-suite)

[19] Temporal Technologies. workflowcheck, temporalio/sdk-go contrib/tools (2026) [https://github.com/temporalio/sdk-go/tree/main/contrib/tools/workflowcheck](https://github.com/temporalio/sdk-go/tree/main/contrib/tools/workflowcheck)

[20] Temporal Technologies. Self-hosted Temporal Service defaults, Temporal Docs (2026) [https://docs.temporal.io/self-hosted-guide/defaults](https://docs.temporal.io/self-hosted-guide/defaults)

[21] Microsoft. Eternal orchestrations in Durable Functions, Azure Durable Functions documentation (2026) [https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-eternal-orchestrations](https://learn.microsoft.com/en-us/azure/azure-functions/durable/durable-functions-eternal-orchestrations)

[22] Temporal Technologies. Temporal CLI workflow command reference, Temporal Docs (2026) [https://docs.temporal.io/cli/workflow](https://docs.temporal.io/cli/workflow)

[23] Temporal Technologies. internal/workflow.go, temporalio/sdk-go (2026) [https://github.com/temporalio/sdk-go/blob/main/internal/workflow.go](https://github.com/temporalio/sdk-go/blob/main/internal/workflow.go)

[24] Temporal Technologies. Search Attributes, Temporal Docs (2026) [https://docs.temporal.io/search-attribute](https://docs.temporal.io/search-attribute)

[25] Temporal Technologies. Sticky Execution, Temporal Docs (2026) [https://docs.temporal.io/sticky-execution](https://docs.temporal.io/sticky-execution)

[26] Temporal Technologies. worker/worker.go, temporalio/sdk-go (2026) [https://github.com/temporalio/sdk-go/blob/main/worker/worker.go](https://github.com/temporalio/sdk-go/blob/main/worker/worker.go)

[27] Temporal Technologies. internal/common/metrics/constants.go, temporalio/sdk-go (2026) [https://github.com/temporalio/sdk-go/blob/main/internal/common/metrics/constants.go](https://github.com/temporalio/sdk-go/blob/main/internal/common/metrics/constants.go)

[28] UCSD-E4E/fishsense-services. Issue #169: ThumbnailBacklogWorkflow is terminated by Temporal: history size exceeds limit (2026) [https://github.com/UCSD-E4E/fishsense-services/issues/169](https://github.com/UCSD-E4E/fishsense-services/issues/169)

[29] UCSD-E4E/fishsense-services. Pull request #205: fix(thumbnails): continue the backlog as new before its history fills (2026) [https://github.com/UCSD-E4E/fishsense-services/pull/205](https://github.com/UCSD-E4E/fishsense-services/pull/205)

[30] temporalio/sdk-typescript. Issue #2455: [Bug] >=1.23.0: replaying concurrent local activities fails with a nondeterminism error on histories (2026) [https://github.com/temporalio/sdk-typescript/issues/2455](https://github.com/temporalio/sdk-typescript/issues/2455)

[31] temporalio/sdk-python. Issue #1881: [Bug] Local activity resolutions regrouped on replay since 1.32.0, delivering the wrong payload (2026) [https://github.com/temporalio/sdk-python/issues/1881](https://github.com/temporalio/sdk-python/issues/1881)

[32] temporalio/sdk-rust. Pull request #1616: Record which activations LAs are resolved in (2026) [https://github.com/temporalio/sdk-rust/pull/1616](https://github.com/temporalio/sdk-rust/pull/1616)

[33] temporalio/sdk-typescript. Release v1.25.0 (2026) [https://github.com/temporalio/sdk-typescript/releases/tag/v1.25.0](https://github.com/temporalio/sdk-typescript/releases/tag/v1.25.0)

---

上一篇：[RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md) · [目录](./README.md) · 下一篇：[RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md)
