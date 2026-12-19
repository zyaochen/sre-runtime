# RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿

> Go 的垃圾回收只在两段很短的 STW 里停住整个程序，线上卡顿多半来自三处：`GOGC` 与 `GOMEMLIMIT` 决定的回收频率、分配过快时被拉去标记的请求 goroutine，以及 `GOMAXPROCS` 与容器 CPU 配额错配引起的 CFS 节流。
> 本文围绕小堆高频 GC、`GOMEMLIMIT` 下的长时间高 CPU 降级、多核宿主机上的配额节流与阻塞系统调用引发的线程膨胀四类现场，给出可复算的边界算术与值班排查表。

## 核心结论

- **GOGC 是一个用内存换 CPU 的旋钮**：目标堆等于存活堆加上（存活堆 + 根集合）× GOGC / 100，默认 `GOGC=100` [[1]](https://pkg.go.dev/runtime)；GOGC 翻倍，堆的额外开销翻倍、GC CPU 大约减半 [[2]](https://go.dev/doc/gc-guide)。本篇示意算例里，GOGC 从 100 调到 200，GC 平均占用从 0.125 核降到 0.0625 核，堆峰值从 2112 MiB 涨到 3200 MiB。
- **GOMEMLIMIT 用 CPU 换 OOM，最多换到一半**：Go 1.19 加入软内存上限 [[3]](https://go.dev/doc/go1.19)；存活堆逼近上限时 GC 越跑越密，运行时用一个约 50%、窗口为 2 × GOMAXPROCS CPU·s 的限流器兜住 GC 的 CPU 占用 [[2]](https://go.dev/doc/gc-guide)。示意算例里存活堆占上限 92% 时，GC 频次是不设上限时的 47.5 倍；公开议题 golang/go#58106 记录了一个慢泄漏服务在 OOM 前以 75% 的容器 CPU 降级 5–8 小时以上 [[4]](https://github.com/golang/go/issues/58106)。
- **尾延迟主要不来自 STW**：Go GC 每轮 STW 的设计目标是 500 µs [[5]](https://go.dev/blog/ismmkeynote)，拖慢请求的是标记期占用的 25% CPU 和分配过快时的 Mark Assist [[2]](https://go.dev/doc/gc-guide)；CPU profile 里 `runtime.gcAssistAlloc` 累计超过 5%，说明分配已经跑在 GC 前面 [[2]](https://go.dev/doc/gc-guide)。
- **GOMAXPROCS 高于配额，GC 一启动就可能节流**：CFS 带宽控制的默认周期是 100 ms [[6]](https://docs.kernel.org/scheduler/sched-bwc.html)；2 核配额下 64 个线程同时就绪，3.125 ms 就用完一个周期的配额（示意）。Go 1.25 起运行时默认按 cgroup 的 CPU 上限设 GOMAXPROCS [[7]](https://go.dev/doc/go1.25)，前提是 `go.mod` 的 go 行不低于 1.25 [[1]](https://pkg.go.dev/runtime)；automaxprocs 公布的测量里，2 核配额下 GOMAXPROCS 从 24 改成 2，P99.9 从 76.19 ms 降到 26.38 ms [[8]](https://github.com/uber-go/automaxprocs)。
- **线程数不归 GOMAXPROCS 管**：阻塞在系统调用里的线程数没有上限 [[1]](https://pkg.go.dev/runtime)，`runtime/debug` 默认的线程上限是 10,000，超过即崩溃 [[9]](https://pkg.go.dev/runtime/debug)；空闲线程不退出的议题从 2016 年开到现在仍未关闭 [[10]](https://github.com/golang/go/issues/14592)。

本篇落在全书「内存与回收」维度：用 Allocation Rate、存活堆、目标堆和 `GOMEMLIMIT` 解释 Go 堆怎样与 cgroup 内存硬限交互；第 3、4 章跨到「并发与调度」维度，讨论 P、M 与 CPU 配额的错配。下图把三个旋钮和它们各自出问题时的线上表现放在一起。

![三个运行时旋钮错配，分别引出 OOM、GC 抖动与节流](assets/02-go-runtime-gc-scheduler/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | GC 多久跑一次、每次花多少 CPU、为什么请求会被拉去干活 | 三色并发标记、目标堆公式、Mark Assist、大对象与 2 分钟强制 GC | `GODEBUG=gctrace=1`、CPU profile |
| 第 2 章 | 设了 `GOMEMLIMIT` 为什么 CPU 被吃满、什么时候还是会 OOM | 软上限目标堆、3% 余量、50% GC CPU 限流器、死亡螺旋 | `/gc/heap/goal:bytes`、`/gc/limiter/last-enabled:gc-cycle` |
| 第 3 章 | 容器里 GOMAXPROCS 该是多少、为什么 GC 时请求停几十毫秒 | GMP、sysmon 抢占、CFS 配额与周期、Go 1.25 容器感知 | `cpu.max`、`cpu.stat`、`/sched/gomaxprocs:threads` |
| 第 4 章 | 线程为什么越来越多、怎样从 gctrace 和指标分出根因 | 阻塞系统调用与 cgo 占住 M、SetMaxThreads、gctrace 字段 | `/sched/threads/total:threads`、threadcreate profile |
| 第 5 章 | 公开案例里这些机制怎样组合成事故 | 强制 GC 扫大缓存、小堆高频 GC、软上限下慢泄漏、配额错配 | 原文复盘与算例 |
| 第 6 章 | 值班时按什么顺序查、阈值是多少 | 12 条检查项 | 命令清单 |

## 第 1 章 · GC 节奏：GOGC 决定两轮之间能分配多少

Go 的回收器停住程序的时间很短，代价摊在并发标记期。要估算一个服务的 GC 成本，先搞清三件事：一轮 GC 分几段、下一轮什么时候触发、触发后谁来干活。

### 1.1 三色并发标记：两段 STW 很短，代价在标记期

Go 用的是非移动、不分代的并发标记-清除回收器 [[2]](https://go.dev/doc/gc-guide)。它把对象分成白、灰、黑三色：从根集合（goroutine 栈、全局变量）出发，把可达对象逐步染灰再染黑，标记结束时仍是白色的对象就是垃圾。Go 团队在 2018 年的 ISMM 主题演讲里回顾过这个设计：写屏障只在 GC 期间打开，2015 年 8 月的版本把停顿从 300–400 ms 降到 30–40 ms，之后降到亚毫秒级，当时的目标是每轮 STW 不超过 500 µs [[5]](https://go.dev/blog/ismmkeynote)。

`GODEBUG=gctrace=1` 打印的每一行把一轮 GC 拆成三段：STW 的清扫终止、并发标记与扫描、STW 的标记终止，之后是与程序并发的清扫 [[1]](https://pkg.go.dev/runtime)。GC 指南列出了 GC 影响延迟的五个来源 [[2]](https://go.dev/doc/gc-guide)：

1. 标记与清扫阶段切换时的短暂 STW；
2. 标记期 GC 占用 25% 的 CPU 造成的调度延迟；
3. 分配速率高时，用户 goroutine 被拉去协助标记（Mark Assist）；
4. 标记期写指针要多做写屏障工作；
5. 正在运行的 goroutine 要被暂停，才能扫描它的栈。

STW 的时长与堆大小基本无关，指南的说法是它更接近与 GOMAXPROCS 成比例，实际多由停住所有 goroutine 所需的时间决定 [[2]](https://go.dev/doc/gc-guide)。Go 1.14 之前，没有函数调用的紧循环无法被抢占，会推迟 STW；引入异步抢占后不再如此 [[11]](https://go.dev/doc/go1.14)。

![一轮 GC 只有两段短 STW，代价主要落在并发标记](assets/02-go-runtime-gc-scheduler/fig-02.svg)

所以只看 STW 判断不了 GC 对延迟的影响：STW 只有 0.1 ms 的服务，P99 照样可能被标记期的 Mark Assist 和 CPU 争抢拉高。

### 1.2 目标堆公式与 GOGC 的帕累托曲线（算例 1）

Go GC 的触发由目标堆决定。GC 指南给出的公式是 [[2]](https://go.dev/doc/gc-guide)：

$$
H_{goal} = L + (L + G) \times \frac{GOGC}{100}
$$

其中 $`L`$ 是上一轮标记结束时的存活堆，$`G`$ 是根集合（goroutine 栈与全局变量中的指针）。把根集合计入公式是 Go 1.18 的改动，release note 的原话是 GC 在决定多久运行一次时，开始把栈扫描等非堆来源的工作也算进去 [[12]](https://go.dev/doc/go1.18)。指南的例子：存活堆 8 MiB、栈 1 MiB、全局变量 1 MiB，GOGC=100 时两轮之间能新分配 10 MiB，堆峰值 18 MiB [[2]](https://go.dev/doc/gc-guide)。

这里的 MiB 是 2 的 20 次方字节（1,048,576 字节），本篇所有内存数字都用 MiB / GiB；后文 `gctrace` 里写作 MB 的值其实也是 MiB，见 4.2 节。

公式里的 $`(L+G) \times GOGC/100`$ 是两轮之间可以新分配的量，本篇叫它「跑道」。设分配速率为 $`R`$，标记扫描速率为 $`S`$（每 CPU·s 扫多少 MiB），按指南的稳态模型（存活堆不变、忽略每轮固定开销）[[2]](https://go.dev/doc/gc-guide)：

$$
T = \frac{(L+G) \cdot GOGC/100}{R}, \qquad C_{GC} = \frac{(L+G)/S}{T}
$$

$`T`$ 是 GC 周期，$`C_{GC}`$ 是 GC 的平均 CPU 占用，单位是「核」（每秒消耗的 CPU·s）。注意它是一段时间上的平均值，单轮标记期间的瞬时占用要高得多，延迟问题要看分位数（P99），不能只看这个均值。

取一组示意参数：$`L`$ = 1024 MiB，$`G`$ = 64 MiB，$`R`$ = 256 MiB/s，$`S`$ = 2048 MiB/CPU·s。每轮标记工作量是 (1024 + 64) / 2048 = 0.53125 CPU·s，与 GOGC 无关。`python3 calc/02.py` 的输出：

| GOGC | 跑道 | GC 周期 | 每分钟轮数 | 堆峰值 | GC 平均占用 |
|---|---|---|---|---|---|
| 50 | 544 MiB | 2.125 s | 28.2 | 1568 MiB | 0.25 核 |
| 100 | 1088 MiB | 4.25 s | 14.1 | 2112 MiB | 0.125 核 |
| 200 | 2176 MiB | 8.5 s | 7.1 | 3200 MiB | 0.0625 核 |

![GOGC 每翻一倍，GC CPU 减半而堆峰值上涨](assets/02-go-runtime-gc-scheduler/fig-03.svg)

三行落在同一条曲线上：沿着 GOGC 只能用内存换 CPU，或反过来。想让曲线本身往原点移，只有三条路：降低存活堆 $`L`$（少缓存、少常驻大结构）、降低分配速率 $`R`$（逃逸分析、复用缓冲区），或提高扫描效率 $`S`$。最后一条主要靠运行时升级：Go 1.25 以实验方式引入的 Green Tea 回收器在 Go 1.26 默认开启，release note 预计重度使用 GC 的真实程序 GC 开销降低 10–40% [[7]](https://go.dev/doc/go1.25)[[13]](https://go.dev/doc/go1.26)。

公开工程实践里，这条曲线被反复利用过。Cloudflare 在 2017 年的一篇博客里用 24 核 48 线程的机器跑 ECDSA 基准：默认设置下 10 秒内触发了 6,790 轮 GC，直接 `GOGC=off` 时是 413,740.30 op/s。把 GOGC 调到 2400，吞吐达到 671,538.90 op/s；作者扫下来的最优值是 GOGC=11300，达到 691,054 次签名/秒 [[14]](https://blog.cloudflare.com/go-dont-collect-my-garbage/)。2021 年 Uber 发现 GC 是绝大多数关键服务里 CPU 占用最高的部分，于是做了动态调 GOGC 的 GOGCTuner：默认让堆用到容器内存上限的 70%，存活对象超过上限时把目标设成存活对象的 1.25 倍；文章报告这一组服务累计节省约 70K 核，其中一个可观测性服务的 P99 CPU 使用率下降约 65% [[15]](https://www.uber.com/us/en/blog/how-we-saved-70k-cores-across-30-mission-critical-services/)。两篇文章说的是同一件事：有内存余量的地方，把余量换成 CPU 是划算的；GOMEMLIMIT 出现之后，这类动态调参可以交给运行时（第 2 章）。

### 1.3 Mark Assist：分配越快，请求 goroutine 越多地替 GC 干活

并发标记期间，程序还在分配。如果分配速度快到标记跟不上，堆会在标记完成前冲过目标。Go 的对策是让正在分配的 goroutine 自己去还债：`mallocgc` 在 GC 标记期调用 `deductAssistCredit(size)`，按本次分配的字节数扣减协助额度，额度不够就先去做一段标记工作再回来分配 [[16]](https://github.com/golang/go/blob/go1.27.5/src/runtime/malloc.go)。ISMM 演讲的描述更直白：Pacer 会停下分配最多的那个 goroutine，让它去做标记 [[5]](https://go.dev/blog/ismmkeynote)。

后台标记的目标占用是 GOMAXPROCS 的 25%（源码常量 `gcBackgroundUtilization = 0.25`）[[17]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcpacer.go)。2021 年的 Pacer 重设计文档回顾过：旧版目标是 30%（25% 后台加 5% assist），新设计把目标降回 25%，并以稳态下消除 assist 为目标；文档也承认 assist 机制在不稳定的负载下保住内存稳定，代价是用户 CPU 时间和延迟 [[18]](https://github.com/golang/proposal/blob/master/design/44167-gc-pacer-redesign.md)。

Assist 落在正在处理请求的 goroutine 身上：一个请求在标记期分配一块大缓冲区，要先替 GC 做完相应的标记工作才能拿到内存；突发流量下分配速率翻倍，被拉去标记的请求也更多。判定标准见 GC 指南 [[2]](https://go.dev/doc/gc-guide)：

- `runtime.gcAssistAlloc` 在 CPU profile 里累计超过 5%，说明应用的分配速度很可能跑在 GC 前面；
- `runtime.mallocgc` 累计超过 15%，通常说明分配量很大，应从减少分配入手。

`runtime/metrics` 里对应的计数器是 `/cpu/classes/gc/mark/assist:cpu-seconds`，即 goroutine 协助 GC 花掉的 CPU 时间估计 [[19]](https://pkg.go.dev/runtime/metrics)。`gctrace` CPU 字段里的 assist 一段（4.2 节）持续偏高，是同一件事的另一种读法。

### 1.4 大对象与两分钟强制 GC

两个与堆大小无关的触发因素，在线上经常被忽略。

第一个是大对象。`malloc.go` 的注释写明：不超过 32 kB 的小对象按大约 70 个规格类（size class）取整分配，大于 32 kB 的对象直接从堆上分配 [[16]](https://github.com/golang/go/blob/go1.27.5/src/runtime/malloc.go)。GC 指南提醒，目标堆只是目标，一次足够大的堆分配可以直接越过它 [[2]](https://go.dev/doc/gc-guide)。实际影响有两点：一是一个请求一次性分配几百 MiB 的切片（读整个文件、拼大 JSON），堆峰值会在单次分配中冲过按存活堆算出来的目标，容器 OOM 发生在 GC 来得及反应之前；二是大对象的扫描成本。为了不让一个巨型对象长时间霸占标记线程，运行时把大于 128 KB 的对象切成 oblet 分段扫描，源码注释说 128 KB 能把扫描的抢占粒度控制在约 100 µs [[20]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcmark.go)。

第二个是强制 GC。`proc.go` 里 `forcegcperiod` 定义为 2 分钟，注释是两次垃圾回收之间的最长间隔 [[21]](https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go)。一个分配很少的服务可能几分钟都攒不满一条跑道，这时就由这个定时器每 2 分钟触发一轮。每轮标记的工作量与存活堆（含其中的指针）成正比，与垃圾多少无关：一个存着几千万条记录的大缓存，哪怕几乎不产生垃圾，每 2 分钟也要被整个扫一遍。第 5 章 Discord 的案例就是这个机制。

## 第 2 章 · GOMEMLIMIT：把 OOM 换成 CPU，以及换过头的时候

`GOMEMLIMIT` 防住的是瞬时尖峰导致的 OOM；存活堆持续增长时，它会把 OOM 推迟成一段长时间的高 CPU 降级。用之前要先算清它管哪部分内存、在什么时候开始压低目标堆、能压到什么程度。

### 2.1 软上限管的是哪部分内存

Go 1.19 加入软内存上限，可以通过环境变量 `GOMEMLIMIT` 或 `runtime/debug.SetMemoryLimit` 设置；即使 `GOGC=off`，这个上限也会被遵守 [[3]](https://go.dev/doc/go1.19)。它限制的是 Go 运行时使用的内存总量，口径是 `runtime.MemStats` 的 `Sys - HeapReleased` [[2]](https://go.dev/doc/gc-guide)。几个口径差别要先讲清：

- **Heap 与 RSS 不是一回事**：`GOMEMLIMIT` 管的是 Go 运行时映射且未归还的内存，包括堆、栈和运行时元数据；容器 OOM 依据的是 cgroup 统计的内存，Kubernetes 文档写明内存上限由内核以 OOM kill 的方式被动执行 [[22]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。GC 指南建议看 RSS 一类的物理内存指标，不要看 VSS [[2]](https://go.dev/doc/gc-guide)。
- **cgo 分配的内存不在里面**：runtime 文档说软上限不包括 Go 二进制之外的内存，例如其他语言管理的内存 [[1]](https://pkg.go.dev/runtime)；`/memory/classes/total:bytes` 同样不含 cgo 分配的内存 [[19]](https://pkg.go.dev/runtime/metrics)。
- **单位是 2 的幂**：`GOMEMLIMIT` 接受 B、KiB、MiB、GiB、TiB 后缀，按 2 的幂解释，默认值是 `math.MaxInt64`，即不设上限 [[1]](https://pkg.go.dev/runtime)。这份后缀列表里没有 Kubernetes 资源清单常用的 `Gi` 写法，从清单抄数字时要换成 `GiB` 或直接写字节数。
- **小上限不可靠**：Go 1.19 的 release note 说，几十 MB 及以下的小上限受操作系统调度等外部延迟因素影响，不太容易被遵守；几百 MB 以上的上限是稳定、可用于生产的 [[3]](https://go.dev/doc/go1.19)。

运行时不会自动从 cgroup 读取内存上限，相关提案 golang/go#75164 在 2025 年 8 月提出，截至核对时仍是开放状态 [[23]](https://github.com/golang/go/issues/75164)。容器里的常见做法是用 Kubernetes Downward API 的 `resourceFieldRef` 把 `limits.memory` 注入环境变量 [[24]](https://kubernetes.io/docs/tasks/inject-data-application/environment-variable-expose-pod-information/)，启动代码读出这个值、乘以 0.9 左右再调用 `debug.SetMemoryLimit`。系数取 0.9 到 0.95，对应 GC 指南的建议：为运行时看不见的内存来源再留 5–10% 的余量 [[2]](https://go.dev/doc/gc-guide)。

上限怎样变成目标堆？`mgcpacer.go` 的 `memoryLimitHeapGoal` 先从上限里减去所有不能装堆对象的内存（栈、元数据、碎片等非堆开销），再减去已超出上限的部分，然后扣掉 3% 的余量（最少 1 MiB），对应常量 `memoryLimitHeapGoalHeadroomPercent = 3`，结果不低于上一轮标记出的存活堆 [[17]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcpacer.go)。最终生效的目标堆是 GOGC 算出的目标与这个上限目标中较小的那个 [[2]](https://go.dev/doc/gc-guide)：

$$
H_{goal} = \min\Big(L + (L+G)\cdot\frac{GOGC}{100},\ (M - N)\times 0.97\Big)
$$

$`M`$ 是 `GOMEMLIMIT`，$`N`$ 是非堆开销。

### 2.2 算例 2：存活堆占 92% 时，GC 频次放大多少

沿用算例 1 的示意参数：$`G`$ = 64 MiB，$`R`$ = 256 MiB/s，$`S`$ = 2048 MiB/CPU·s。再设 `GOMEMLIMIT` = 4096 MiB、非堆开销 $`N`$ = 128 MiB（示意）、GOGC=100、GOMAXPROCS=4。上限目标是 (4096 − 128) × 0.97 = 3848.96 MiB。GOGC 目标是 $`2L + 64`$，两者相等时 $`L`$ = 1892.5 MiB，即存活堆超过上限的 46.2% 之后，就由软上限决定 GC 节奏。

`python3 calc/02.py` 对不同存活堆占比的输出如下。「倍数」是与同样存活堆、不设上限的 GOGC=100 相比的 GC 频次；「GC 需求」是按 1.2 节模型算出的平均 CPU 占用，「限流上限」是 GOMAXPROCS 的 50%，即 2 核。

| 存活堆 / 上限 | 存活堆 | 跑道 | GC 次数 / s | 倍数 | GC 需求 |
|---|---|---|---|---|---|
| 40% | 1638.40 MiB | 1702.40 MiB | 0.150 | 1.0 | 0.12 核 |
| 50% | 2048.00 MiB | 1800.96 MiB | 0.142 | 1.2 | 0.15 核 |
| 70% | 2867.20 MiB | 981.76 MiB | 0.261 | 3.0 | 0.37 核 |
| 80% | 3276.80 MiB | 572.16 MiB | 0.447 | 5.8 | 0.73 核 |
| 90% | 3686.40 MiB | 162.56 MiB | 1.575 | 23.1 | 2.88 核 |
| 92% | 3768.32 MiB | 80.64 MiB | 3.175 | 47.5 | 5.94 核 |
| 93% | 3809.28 MiB | 39.68 MiB | 6.452 | 97.6 | 12.20 核 |
| 95% | 3891.20 MiB | 0 | 连续 GC | — | 由限流器封顶 |

存活堆占 92% 时，跑道只剩 80.64 MiB，GC 每 0.315 s 一轮，频次是不设上限时的 47.5 倍；这时 GC 想要 5.94 核，而 4 核的进程最多给它 2 核。存活堆到 3848.96 MiB（上限的 93.97%）时跑道归零，目标堆被压到存活堆本身，GC 首尾相接。

![存活堆过九成，GC 需求越过 50% 限流线](assets/02-go-runtime-gc-scheduler/fig-04.svg)

曲线的形状比具体数字重要：80% 之前，软上限让 GC 多跑几倍；过了 90%，跑道按 $`(M-N)\times0.97 - L`$ 线性缩短，GC 频次按它的倒数增长。真实服务的非堆开销和扫描速率与示意值不同，拐点位置要用自己的 `gctrace` 重算。

### 2.3 50% 限流器与死亡螺旋

GOMEMLIMIT 的设计文档预见了这个局面：存活堆逼近上限时，GC 会越来越频繁地触发以达成目标，不加约束的话最终会连续运行、跑道消失、程序无法前进，文档把这个过程称为死亡螺旋（death spiral）[[25]](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)。GC 指南把同一现象叫作 thrashing：程序因为 GC 一轮接一轮而无法取得合理进展 [[2]](https://go.dev/doc/gc-guide)。

运行时的对策是给 GC 的 CPU 占用设上限。设计文档提议默认取 50%，实现借鉴了 Netflix 为 JVM 写的 jvmquake 的漏桶思路 [[25]](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)。`mgclimit.go` 里的漏桶注释写得很具体：效果上是一个很保守的 50% 上限，即在最近 2 CPU·s 的窗口里 GC 最多用满 1 CPU·s [[26]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgclimit.go)。GC 指南的表述是约 50%、窗口为 2 × GOMAXPROCS CPU·s，最坏情况下程序最多慢 2 倍 [[2]](https://go.dev/doc/gc-guide)。限流器触发后 GC 让出 CPU，堆随之越过软上限；`/gc/limiter/last-enabled:gc-cycle` 记录限流器最近一次启用时的 GC 轮次，文档说它适合用来诊断 OOM 的根因 [[19]](https://pkg.go.dev/runtime/metrics)。

![软上限把 OOM 换成 CPU，限流器只封顶一半](assets/02-go-runtime-gc-scheduler/fig-05.svg)

「最多慢 2 倍」有两个前提，线上经常不成立。

其一，50% 封顶管不到空闲 CPU。golang/go#58106 里运行时维护者解释：上限按运行时认为可用的全部 CPU 计算，但不阻止 GC 吸收空闲 CPU，GC 用掉应用本身 3–10 倍的 CPU 完全可能 [[4]](https://github.com/golang/go/issues/58106)。由此推断，平时只用一半 CPU 的服务进入抖动后，空着的那一半也会被 GC 拿走。

其二，慢 2 倍对延迟敏感的服务已经是故障。#58106 的报告者在 1000 RPS 的压测里看到，降级时 P99 是 612.5 ms，正常时 33.98 ms，相差 18.0 倍；实际完成的 RPS 是 869.55 对 996.16，少了 12.7% [[4]](https://github.com/golang/go/issues/58106)。吞吐看起来只降了一成多，尾延迟已经不可用。

GC 指南因此建议：程序内存已经接近环境上限时，不要靠设置内存上限来避免 OOM，更有效的做法是提高环境的内存上限（再酌情设置软上限），或降低 GOGC [[2]](https://go.dev/doc/gc-guide)。落到配置上：

- 独占容器的在线服务：`GOMEMLIMIT` 取容器上限的 90–95%，GOGC 保持 100，按 2.2 节的表在监控里盯「存活堆 / 上限」；
- `GOGC=off` 加软上限只适合内存不和其他程序共享的场景，指南不建议共享内存时这样配 [[2]](https://go.dev/doc/gc-guide)；
- 存活堆随输入线性增长（缓存无上限、慢泄漏）的服务，软上限只会把 OOM 换成降级，要先治增长本身，或者在 `/gc/limiter/last-enabled:gc-cycle` 有值时让实例尽快退出重启。

## 第 3 章 · GMP 与容器配额：GOMAXPROCS 错配怎样变成节流停顿

GOMAXPROCS 决定的是同时执行 Go 代码的线程数，它不限制线程总数，也不知道容器的 CPU 配额（Go 1.25 之前）。错配的后果在 GC 期间最明显：标记线程按 P 的数量派发，一次就能把一个周期的配额用完。

### 3.1 G、M、P 各管什么

`proc.go` 开头的注释定义了三者：G 是 goroutine；M 是工作线程（machine）；P 是执行 Go 代码所需的资源（processor）。M 要持有一个 P 才能执行 Go 代码，但 M 可以在没有 P 的情况下阻塞或停在系统调用里 [[21]](https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go)。runtime 文档对 GOMAXPROCS 的说明是：它限制能同时执行用户态 Go 代码的线程数，代表 Go 代码阻塞在系统调用里的线程数没有上限，这些线程不计入 GOMAXPROCS [[1]](https://pkg.go.dev/runtime)。

调度之外还有一个不占 P 的后台线程 sysmon。它的休眠间隔从 20 µs 开始，空闲时逐步拉长到 10 ms [[21]](https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go)。sysmon 做两件与本篇有关的事 [[21]](https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go)：

- 一个 goroutine 连续运行超过 `forcePreemptNS`（10 ms）就发起抢占；Go 1.14 起这种抢占可以异步完成，不再依赖函数调用点 [[11]](https://go.dev/doc/go1.14)；
- 一个 P 停在系统调用里超过一个 sysmon 周期（至少 20 µs），sysmon 会把它夺回（retake）并交给别的 M，必要时新建线程。

![P 决定并行度，阻塞中的 M 可以远多于 P](assets/02-go-runtime-gc-scheduler/fig-06.svg)

第二点是第 4 章线程膨胀的根源：每一个卡在系统调用或 cgo 里的 goroutine 都带走一个 M，P 被夺回后又需要新的 M 去跑其他 goroutine。

### 3.2 算例 3：CFS 100 ms 周期里的节流停顿

容器的 CPU 上限靠 CFS 带宽控制实现，Kubernetes 文档写明 CPU limit 由 CPU 节流执行 [[22]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。cgroup v2 的 `cpu.max` 格式是 `$MAX $PERIOD`，默认 `max 100000`，即不限额、周期 100,000 µs [[27]](https://docs.kernel.org/admin-guide/cgroup-v2.html)；内核文档说，一个周期内配额用完的线程要等到下个周期配额补满后才能再运行 [[6]](https://docs.kernel.org/scheduler/sched-bwc.html)。Go 团队的博客举过例子：「8 CPU」的上限是每 100 ms 墙钟时间内最多 800 ms CPU 时间，可以是 16 个线程各跑 50 ms [[28]](https://go.dev/blog/container-aware-gomaxprocs)。CFS 的内核实现（slice 分发、跨 CPU 的配额池）见 [SYS-11](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)，这里只算 Go 运行时会怎样触发它。

设配额 2 核（每 100 ms 周期 200 ms CPU 时间），宿主机核数充足，$`N`$ 个线程同时就绪并行运行。配额在 $`200/N`$ ms 后用完，剩下的时间整组停顿：

$$
t_{run} = \min\Big(100,\ \frac{200}{N}\Big)\ \text{ms}, \qquad t_{stall} = 100 - t_{run}\ \text{ms}
$$

| 同时就绪的线程 | 运行 | 节流停顿 |
|---|---|---|
| 2 | 100 ms | 0 ms |
| 4 | 50 ms | 50 ms |
| 8 | 25 ms | 75 ms |
| 16 | 12.5 ms | 87.5 ms |
| 64 | 3.125 ms | 96.875 ms |

![并行线程越多，2 核配额越早用完、停得越久](assets/02-go-runtime-gc-scheduler/fig-07.svg)

平时请求处理未必能让 64 个线程同时就绪，GC 却可以。`mgcpacer.go` 在每轮开始时按 GOMAXPROCS × 0.25 四舍五入算出专职标记线程数，GOMAXPROCS=64 时是 16 个；同时允许空闲的 P 跑低优先级的空闲标记线程，最多 64 − 16 = 48 个 [[17]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcpacer.go)。一个配额 2 核、GOMAXPROCS=64 的服务，GC 一开始，单是 16 个专职标记线程就会在 12.5 ms 内用完配额，如果空闲 P 也被标记线程填满，就是 3.125 ms 用完、停顿 96.875 ms。此时所有请求 goroutine 和 GC 一起停住，一次本该 5 ms 的请求会多等近一个周期。

这不是推演出来的担忧。Go 团队的博客写道，即使应用本身的并行度不高，GC 这类运行时任务仍可能造成触发节流的 CPU 尖峰 [[28]](https://go.dev/blog/container-aware-gomaxprocs)；2019 年提出的 golang/go#33803 写的是：并发 GC 这类后台工作特别容易耗尽配额 [[29]](https://github.com/golang/go/issues/33803)；2025 年的 golang/go#73193 也写明，cgroup 超出配额后，组内所有线程都被移出调度，直到周期结束 [[30]](https://github.com/golang/go/issues/73193)。GOMAXPROCS 小于等于 3 时，0.25 × GOMAXPROCS 凑不成整数个专职线程，运行时改用分时的 fractional worker [[17]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcpacer.go)，标记期的并行度也就小得多。

### 3.3 Go 1.25 的容器感知与 automaxprocs 的差异

Go 1.25 起，Linux 上的运行时按 cgroup 的 CPU 带宽上限计算默认 GOMAXPROCS，并在上限变化时周期性更新；CPU requests 不在考虑之内；手动设置 GOMAXPROCS，或设 `GODEBUG=containermaxprocs=0` / `updatemaxprocs=0`，会关闭这些行为 [[7]](https://go.dev/doc/go1.25)。runtime 文档补充：默认值综合逻辑 CPU 数、CPU 亲和掩码和 cgroup 配额；配额不是整数时向上取整；除非逻辑 CPU 数或亲和掩码本身小于 2，否则不低于 2；最多每秒检查一次 [[1]](https://pkg.go.dev/runtime)。

有一个升级陷阱：GODEBUG 的默认值由主模块 `go.mod` 里的 go 行决定 [[31]](https://go.dev/doc/godebug)。runtime 文档写明，go 行为 1.24 及更早的程序，`containermaxprocs` 与 `updatemaxprocs` 默认都是 0 [[1]](https://pkg.go.dev/runtime)。也就是说，只把构建工具链升到 1.25 而不改 go 行，容器感知不会生效。`runtime/metrics` 的 `/sched/gomaxprocs:threads` 可以直接读到当前值，`/godebug/non-default-behavior/containermaxprocs:events` 统计因非默认设置而走了旧行为的次数 [[19]](https://pkg.go.dev/runtime/metrics)。

在此之前，社区的通行做法是 Uber 开源的 `go.uber.org/automaxprocs`，Go 团队的博客在致谢里提到了它 [[28]](https://go.dev/blog/container-aware-gomaxprocs)。两者的取整方式不同：automaxprocs 的默认取整函数向下取整 [[32]](https://github.com/uber-go/automaxprocs/blob/master/internal/runtime/runtime.go)，最小值为 1；Go 1.25 向上取整、最小为 2 [[1]](https://pkg.go.dev/runtime)。`python3 calc/02.py` 在 64 核宿主机上的对照：

| 容器配额 | Go 1.25 默认 | automaxprocs 默认 |
|---|---|---|
| 0.5 核 | 2 | 1 |
| 2 核 | 2 | 2 |
| 2.5 核 | 3 | 2 |

配额为小数时，Go 1.25 的并行度会略高于配额，换来的是不浪费配额的小数部分；对节流敏感的服务可以手动设成向下取整的值。automaxprocs 的 README 给出了它的动机数据：一个负载均衡服务跑在 24 核机器上，配额 200%（2 核），不同 GOMAXPROCS 下的结果如下 [[8]](https://github.com/uber-go/automaxprocs)：

| GOMAXPROCS | RPS | P50 | P99.9 |
|---|---|---|---|
| 1 | 28,893.18 | 1.46 ms | 19.70 ms |
| 2 | 44,715.07 | 0.84 ms | 26.38 ms |
| 3 | 44,212.93 | 0.66 ms | 30.07 ms |
| 4 | 41,071.15 | 0.57 ms | 42.94 ms |
| 8 | 33,111.69 | 0.43 ms | 64.32 ms |
| 24（默认） | 22,191.40 | 0.45 ms | 76.19 ms |

吞吐在 GOMAXPROCS 与配额相等时最高，默认 24 时只有它的一半左右；P99.9 随 GOMAXPROCS 单调变差，P50 反而略好，均值和中位数看不出问题。README 还贴了节流计数：`nr_throttled` 131923、`throttled_time` 88613212216618 ns，并写明把 GOMAXPROCS 降到与配额一致后没有再看到 CPU 节流 [[8]](https://github.com/uber-go/automaxprocs)。

## 第 4 章 · 线程膨胀与诊断信号：从 gctrace 到 runtime/metrics

GOMAXPROCS 管不住线程数，GOMEMLIMIT 看不见 cgo 内存，两者之外的这部分资源要单独盯。本章先讲线程怎样膨胀，再讲怎样从 `gctrace` 和指标把第 1–3 章的问题分开。

### 4.1 cgo 与阻塞系统调用：M 的数量没有上限

`runtime/debug.SetMaxThreads` 的文档写得很完整 [[9]](https://pkg.go.dev/runtime/debug)：Go 程序只在一个 goroutine 就绪、而现有线程都阻塞在系统调用、cgo 调用里，或者因 `runtime.LockOSThread` 被锁给其他 goroutine 时，才会新建线程；初始上限是 10,000 个线程，超过即崩溃。runtime 文档补充，goroutine 在 `LockOSThread` 后不解锁就退出，它占的线程会被终止 [[1]](https://pkg.go.dev/runtime)。golang/go#73193 也提醒，GOMAXPROCS 不约束由 C 代码创建并在其中运行的线程，也不约束阻塞的系统调用和 cgo 调用 [[30]](https://github.com/golang/go/issues/73193)。

阻塞中的线程数可以用 Little 定律估算：$`N_{blocked} = \lambda \times W`$，$`\lambda`$ 是每秒发起的阻塞调用数，$`W`$ 是每次阻塞的时长。示意：服务每秒发起 2,000 次会阻塞线程的 cgo 调用（例如同步 DNS 解析或调用 C 库做压缩）。

| 单次阻塞时长 | 同时阻塞的线程 | 占 10,000 上限 |
|---|---|---|
| 50 ms | 100 | 1% |
| 0.5 s | 1000 | 10% |
| 5 s | 10000 | 100% |

平时 50 ms 的调用只占 100 个线程，下游变慢到 5 s 时就会顶到 10,000 的上限，进程崩溃。监控上看到的是线程数先爬升、随后进程退出。还有两个放大因素：

- 线程不会自动退出。golang/go#14592 在 2016 年提出，原文举例说一个只用 7 个 goroutine 的程序可能留着 40 多个 OS 线程，这个议题到 2026 年 12 月仍未关闭 [[10]](https://github.com/golang/go/issues/14592)。一次下游抖动攒下的线程会一直留在进程里。
- cgo 侧的内存也不在软上限里（2.1 节）。C 库自己 malloc 的内存涨上去，Go 的 GC 不会因此提前触发。

Go 1.26 把 cgo 调用的基础开销降低了约 30% [[13]](https://go.dev/doc/go1.26)，但阻塞时照样占住线程。观测手段：`/sched/threads/total:threads` 是 Go 运行时持有的存活线程数 [[19]](https://pkg.go.dev/runtime/metrics)；`runtime/pprof` 的 `threadcreate` profile 记录导致新建 OS 线程的调用栈 [[33]](https://pkg.go.dev/runtime/pprof)。

### 4.2 读懂 gctrace：MB 其实是 MiB

`gctrace` 每行的格式是 [[1]](https://pkg.go.dev/runtime)：

```text
gc # @#s #%: #+#+# ms clock, #+#/#/#+# ms cpu, #->#-># MB, # MB goal, # MB stacks, #MB globals, # P
```

字段依次是：GC 轮次、程序启动以来的秒数、启动以来 GC 占用的时间百分比、三段墙钟时间（STW 清扫终止 + 并发标记 + STW 标记终止）、对应的 CPU 时间（标记段拆成 assist / background / idle）、GC 开始时的堆 → 结束时的堆 → 存活堆、目标堆、可扫描的栈、可扫描的全局变量、P 的数量 [[1]](https://pkg.go.dev/runtime)。单位上的坑：`mgc.go` 打印这些值时是把字节数右移 20 位再标上 “MB” [[34]](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgc.go)，所以这里的 MB 实际是 MiB（1,048,576 字节），与本篇口径一致。

下面三行取自 golang/go#58106 里报告者贴出的一个 3 核预发服务的 trace，他在第 107 轮附近把配置切换成 `GOGC=-1`（即关闭 GOGC）加 `GOMEMLIMIT=3GiB` [[4]](https://github.com/golang/go/issues/58106)：

```text
gc 107 @956.854s 6%: 0.099+1393+0.007 ms clock, 0.29+2133/1052/871+0.023 ms cpu, 2176->2182->1863 MB, 1875 MB goal, 48 MB stacks, 0 MB globals, 3 P
gc 108 @958.364s 6%: 0.066+1672+0.005 ms clock, 0.20+338/1270/2203+0.015 ms cpu, 1863->1918->1910 MB, 1863 MB goal, 48 MB stacks, 0 MB globals, 3 P
gc 109 @960.144s 6%: 0.085+2056+0.013 ms clock, 0.25+1270/1561/1013+0.040 ms cpu, 1910->2097->2039 MB, 1910 MB goal, 48 MB stacks, 0 MB globals, 3 P
```

逐项读第 108 轮：两段 STW 是 0.066 ms 和 0.005 ms，与停顿无关。并发标记持续了 1672 ms 墙钟时间，标记段 CPU 里 assist 338 ms、background 1270 ms、idle 2203 ms。GC 开始时堆是 1863 MiB，目标也是 1863 MiB，说明上一轮刚结束，堆就已经站在目标上，这一轮是立即触发的。三轮的开始时间间隔是 1.51 s 和 1.78 s，而每轮标记本身要 1.4–2.1 s，GC 基本首尾相接，这就是 2.3 节说的抖动。帖子里运行时维护者也指出一个尚未解释的现象：设的是 3 GiB，目标堆却只有 1.9 GiB 左右，意味着运行时认为有约 1 GiB 的非堆开销，他认为这出乎意料 [[4]](https://github.com/golang/go/issues/58106)。读 trace 时把目标堆和自己设的上限对照一下，差得多就要查非堆开销（栈、碎片、未归还的内存）。

在预发或单实例灰度上采集 `gctrace` 并对照容器配额时，可直接执行：

```bash
# Enable gctrace with explicit GOGC and GOMEMLIMIT on a canary instance
GODEBUG=gctrace=1 GOGC=100 GOMEMLIMIT=3GiB ./app 2>&1 | grep '^gc '
# Inspect cgroup v2 CPU quota/throttling and memory limits side by side
cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat
cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.current
```

### 4.3 runtime/metrics 与 profile：把三类问题分开

第 1–3 章的问题在指标上各有特征。`runtime/metrics` 里值得长期采集的几项 [[19]](https://pkg.go.dev/runtime/metrics)：

- `/gc/heap/live:bytes` 与 `/gc/heap/goal:bytes`：两者的比值就是 2.2 节的跑道。goal 长期贴着 live，说明软上限在主导节奏；
- `/gc/gogc:percent` 与 `/gc/gomemlimit:bytes`：线上实际生效的配置；
- `/cpu/classes/gc/total:cpu-seconds` 与 `/cpu/classes/total:cpu-seconds`：后者是 GOMAXPROCS 在墙钟时间上的积分，两者相除就是 GC 占运行时可用 CPU 的比例；
- `/cpu/classes/gc/mark/assist:cpu-seconds`：Mark Assist 的 CPU；
- `/gc/limiter/last-enabled:gc-cycle`：限流器最近一次启用的轮次；
- `/sched/latencies:seconds`：goroutine 就绪后等待运行的时间分布，节流和 GC 抢 CPU 都会拉长它；
- `/sched/gomaxprocs:threads`、`/sched/threads/total:threads`、`/sched/goroutines:goroutines`：并行度、线程数、goroutine 数；
- `/sched/pauses/total/gc:seconds`：GC 造成的 STW 停顿分布。

配合容器侧 `cpu.stat` 中的 `nr_periods`、`nr_throttled` 和 `throttled_usec` [[27]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，一次 P99 变差可以按下图分流。先看是分配过快（assist 高）、软上限过紧（goal 贴 live、limiter 有值）、配额节流（`nr_throttled` 增长且 GOMAXPROCS 高于配额），还是线程堆积（线程数远超 GOMAXPROCS）。

![先分清是 GC、配额还是线程，再动旋钮](assets/02-go-runtime-gc-scheduler/fig-08.svg)

分流之后再动旋钮：分配过快先降分配，再调高 GOGC；软上限过紧先加内存或修增长；配额节流先对齐 GOMAXPROCS；线程堆积先给阻塞调用加超时和并发上限。

定位高分配点与调度器卡顿时，可以配合 `pprof` 和 `go tool trace` 取证：

```bash
# Rank top live heap and cumulative allocation sites via pprof
go tool pprof -top -sample_index=inuse_space 'http://127.0.0.1:6060/debug/pprof/heap'
go tool pprof -top -sample_index=alloc_space 'http://127.0.0.1:6060/debug/pprof/allocs'
# Capture a 5-second execution trace to inspect mark assist and scheduler stalls
curl -sS -o trace.out 'http://127.0.0.1:6060/debug/pprof/trace?seconds=5'
go tool trace -http=127.0.0.1:8081 trace.out
```

## 第 5 章 · 典型故障与公开事故：强制 GC、小堆高频回收与软上限下的长期降级

四个案例依次对应强制 GC、Mark Assist、死亡螺旋和配额错配。前两个是运营方的一手工程复盘，第三个是开源社区议题里的公开调查，第四个是示意。

### 5.1 【公开事故】Discord 已读状态服务：每 2 分钟一次的延迟与 CPU 尖峰（2020）

Discord 在 2020 年 2 月的博客里说明了为什么把 Read States 服务从 Go 改写为 Rust [[35]](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)。这个服务记录每个用户在每个频道里读到了哪条消息，处在连接、发消息、读消息的热路径上。Go 版本大部分时间很快，但延迟和 CPU 大约每 2 分钟出现一次尖峰。

原文的排查过程与第 1 章的机制一一对应：

- 团队确认代码分配很少、产生的垃圾不多，随后在 Go 源码里找到原因：Go 至少每 2 分钟强制运行一次 GC，与堆增长无关（即 1.4 节的 `forcegcperiod`）；
- 他们加了一个运行时调整 GC 百分比的接口，结果怎么调都没有变化，原因是分配速度不足以让 GC 更早触发（跑道根本攒不满，GOGC 不起作用）；
- 尖峰大的原因在于 GC 要扫描整个 LRU 缓存，才能确认哪些内存真正没有被引用（每轮工作量与存活堆成正比）；
- 把 LRU 缓存调小后，尖峰确实变小，但缓存命中率下降、更多请求要去数据库加载，99 分位延迟反而变高。

原文注明图表来自 Go 1.9.2，并试过 1.8、1.9、1.10，都没有改善；改写为 Rust 后缓存容量提高到 800 万条 Read States [[35]](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)。

这起事故的教训落在 1.2 节的帕累托曲线之外：GOGC 只能调跑道长短，调不了每轮要扫的存活堆。`forcegcperiod` 在 go1.27.5 里仍是 2 分钟 [[21]](https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go)，今天用 Go 写同样的服务，强制 GC 仍会发生。以下为推断，原文没有评估这些方案：可行的方向是降低每轮的扫描成本，例如让缓存条目不含指针（GC 指南说不含指针的值与其他值分开存放 [[2]](https://go.dev/doc/gc-guide)），或把缓存移出 Go 堆。

### 5.2 【公开事故】Twitch Visage：450 MiB 的小堆每秒 8–10 轮 GC（2019）

Twitch 在 2019 年 4 月的博客里复盘了 API 前端 Visage 的一次 GC 调优 [[36]](https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/)。Visage 是所有外部 API 流量的入口，当时用 Go 1.11 构建。profile 显示的现象是：

- 稳态下每秒约 8–10 轮 GC（每分钟 400–600 轮）；
- 30% 的 CPU 周期花在 GC 相关函数上；
- 平均堆很小，不到 450 MiB；流量尖峰时 GC 轮数还会增加。

原文解释了延迟从哪来：GC 期间，除了 4 个专职跑 GC 的 P，其他 goroutine 被延迟并被迫做 MARK ASSIST（即 `runtime.gcAssistAlloc`）；GC 的 STW 停顿在改动前后差别不大，都在个位数毫秒 [[36]](https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/)。这与 1.3 节一致：小堆意味着跑道短，高分配速率下 GC 频繁，标记期内请求 goroutine 不断被拉去协助。

他们的做法是在启动时分配一个 10 GiB 的字节切片作为 ballast：不被读写就不占物理内存（原文的 100 MiB 测试程序 VSZ 108M、RSS 4.8M），却让 GC 以为存活堆有 10 GiB 以上，跑道随之拉长；字节数组不含指针，标记成本很低。上线后 GC 轮数减少约 99%，Mark Assist 工作也减少接近 99%，API 前端 CPU 使用率降低约 30%，高峰期整体 99 分位 API 延迟降低约 45% [[36]](https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/)。

这个方案在今天有官方替代。GOMEMLIMIT 设计文档把 heap ballast 列为要取代的非官方调优手段，理由是它不可跨平台移植、不保证在运行时演进后继续有效，而且用户要自己估算运行时开销来定 ballast 大小 [[25]](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)。等价的现代配置是调高 GOGC 或 `GOGC=off`，再用 `GOMEMLIMIT` 设一个留足 5–10% 余量的上限 [[2]](https://go.dev/doc/gc-guide)：小堆时跑道很长，堆涨上来时由软上限接管，正是 ballast 想要的效果。

### 5.3 【公开事件·审计报告】golang/go#58106：软上限下的慢泄漏，OOM 前降级 5–8 小时（2023）

2023 年 1 月，一位贡献者在 Go 仓库提交了 golang/go#58106，标题是 GOMEMLIMIT 在容器 OOM 之前长时间占用高 GC CPU [[4]](https://github.com/golang/go/issues/58106)。报告者用 go1.19.5、`GOGC=-1` 加 `GOMEMLIMIT` 运行一个缓慢泄漏内存的应用。他的预期是：几天后 CPU 逐渐小幅上升，然后被内核 OOM。实际看到的是：在最初预期内的 GC CPU 上升之后，CPU 占用攀升到容器可用 CPU 的 75%，应用在降级状态下停留了很长时间（5–8 小时以上）。

报告里的生产实验是一个延迟敏感的代理，容器为 4 个 GOMAXPROCS（cgroup 限 4 核）、10 GB 内存，测试时 cgroup 报告的 RSS 是 9.2 GiB [[4]](https://github.com/golang/go/issues/58106)：

- 从 10 GiB 开始一档一档下调 `GOMEMLIMIT`（原文写每档 100MiB）：9563676416 字节时正常，9463676416 时 CPU 升到 150%，9363676416 时升到 300%。用 `python3 calc/02.py` 换算分别为 8.907、8.814、8.721 GiB，实际每档差 1 亿字节，即 95.37 MiB；
- 报告者的观察是 CPU 上升并不渐进，而是突变（从 1.5 核到 3.8 核），`GOMEMLIMIT` 相差 200 MB 就足以触发降级；
- RSS 每小时增长约 40 MB，按此速度在 `GOMEMLIMIT` 为 95% 时要约 10 小时才会 OOM。

50% 上限为什么没有兜住，维护者的解释见 2.3 节。截至 2026 年 12 月，这个议题仍处于开放状态，在 Backlog 里程碑下 [[4]](https://github.com/golang/go/issues/58106)。

可以用 2.2 节的模型理解这个案例（推断，原帖没有给出存活堆曲线）：存活堆缓慢爬过上限的九成，跑道越来越短，GC 频次上一个数量级，把能拿到的 CPU 都拿走；内存不会马上越过容器上限，所以 OOM 被推迟了几个小时。对应的处置写在第 6 章：给「存活堆 / 软上限」设告警，限流器启用后让实例主动退出，而不是等内核来杀。

### 5.4 【示意】64 核宿主机上的 2 核容器：GC 一启动就节流

以下为按机制构造的示意场景，数字为算例。

一个用 Go 1.24 构建的网关服务跑在 64 核宿主机上，Pod 的 CPU limit 是 2 核，没有引入 automaxprocs，GOMAXPROCS 默认等于 64。服务平时 P50 3 ms、P99 20 ms（示意），CPU 用量约 1.2 核，监控上没有异常。

某天流量上涨，分配速率随之上升，GC 从每分钟几轮变成每秒一轮。每轮 GC 开始时，运行时按 GOMAXPROCS=64 派出 16 个专职标记线程，空闲的 P 上还会跑空闲标记线程。按 3.2 节的算例，16 个线程并行时 12.5 ms 就用完 200 ms 的配额，64 个线程并行时只要 3.125 ms，之后整组停顿到周期结束，最长 96.875 ms。表现是：

- P99 从 20 ms 变成 100 ms 以上，P50 几乎不变；
- `cpu.stat` 的 `nr_throttled` 每秒增加约 10（每个 100 ms 周期都被节流）；
- `/sched/latencies:seconds` 的高分位与 GC 轮次对齐；
- 服务同时用 cgo 调一个同步压缩库，节流期间这些调用的耗时被拉长，线程数从 80 涨到 400（示意），`/sched/threads/total:threads` 远超 GOMAXPROCS。

处置按影响从大到小：把 GOMAXPROCS 设为 2，或者升级到 Go 1.25 并把 `go.mod` 的 go 行改到 1.25 以上，让运行时自动读配额；给 cgo 压缩调用加并发上限；最后再看是否要降低分配速率。

下表把四个案例放在一起：

![四个案例四种机制，共同点是回收与限额错位](assets/02-go-runtime-gc-scheduler/fig-09.svg)

## 第 6 章 · Runbook：Go 服务 GC、软上限与调度器卡顿的值班检查表

以下命令假定服务开启了 `net/http/pprof` 并监听在本机 6060 端口，容器内使用 cgroup v2；路径按实际环境调整。阈值凡未注明出处的，都是建议的起步值，按自己服务的基线校准。

- [ ] **确认生效的 GC 配置**：读进程环境变量 `tr '\0' '\n' < /proc/<pid>/environ | grep -E 'GOGC|GOMEMLIMIT|GOMAXPROCS|GODEBUG'`，或采集 `/gc/gogc:percent`、`/gc/gomemlimit:bytes`。`GOMEMLIMIT` 为 `math.MaxInt64` 表示未设置；后缀不是 B/KiB/MiB/GiB/TiB 之一的，按配置错误处理。
- [ ] **打开 gctrace 采样一段**：`GODEBUG=gctrace=1` 重启一个实例，`grep '^gc '` 取 5 分钟。相邻两轮开始时间间隔小于单轮标记墙钟时间的 2 倍，或 `# MB goal` 与 GC 开始时的堆相等，判为 GC 首尾相接，转第 3 条和第 5 条。
- [ ] **GC CPU 占比**：`/cpu/classes/gc/total:cpu-seconds` ÷ `/cpu/classes/total:cpu-seconds` 的 5 分钟增量比。超过 25% 时先看分配（第 4 条），超过 50% 且 `/gc/limiter/last-enabled:gc-cycle` 有新值，判为软上限抖动（第 5 条）。
- [ ] **Mark Assist 与分配热点**：`curl -s -m 20 'localhost:6060/debug/pprof/profile?seconds=30' > cpu.pb.gz && go tool pprof -top cpu.pb.gz | grep -E 'gcAssistAlloc|mallocgc'`。`gcAssistAlloc` 累计超过 5% 或 `mallocgc` 超过 15% 时，用 `go tool pprof -sample_index=alloc_space` 看 heap profile 的分配热点，先降分配，再考虑调高 GOGC。
- [ ] **存活堆占软上限的比例**：`/gc/heap/live:bytes` ÷ `/gc/gomemlimit:bytes`。超过 80% 告警，超过 90% 页面通知；按 `python3 calc/02.py` 的算例，这一区间 GC 频次从约 6 倍升到 20 倍以上。处置是加容器内存或修增长，不继续压低软上限。
- [ ] **软上限与容器上限的间隔**：对比 `GOMEMLIMIT` 与 `cat /sys/fs/cgroup/memory.max`。软上限高于容器上限的 95%，或者进程有 cgo 大量分配却仍按 95% 设置，按 GC 指南的 5–10% 余量原则下调到 90% 左右。
- [ ] **限流器启用即止损**：`/gc/limiter/last-enabled:gc-cycle` 在最近 10 分钟有新值且存活堆持续上涨，判为慢泄漏进入死亡螺旋。摘流并重启实例，重启前用 `curl -s -m 20 localhost:6060/debug/pprof/heap > heap.pb.gz` 留一份 heap profile，再交给 RT-19 的泄漏排查流程。
- [ ] **GOMAXPROCS 与配额对齐**：`cat /sys/fs/cgroup/cpu.max` 得到配额与周期，配额 ÷ 周期即核数；对比 `/sched/gomaxprocs:threads`。GOMAXPROCS 大于配额核数向上取整的值，按错配处理：Go 1.25 以上确认 `go.mod` 的 go 行不低于 1.25 且未手动设置 GOMAXPROCS，否则显式设为配额核数。
- [ ] **CFS 节流计数**：`cat /sys/fs/cgroup/cpu.stat`，隔 60 秒取两次。`nr_throttled` 增量 ÷ `nr_periods` 增量超过 5%，或 `throttled_usec` 每分钟增长超过 1 秒，判为节流影响延迟；先查上一条的 GOMAXPROCS，再看 GC 轮次是否与节流时刻对齐。
- [ ] **调度等待**：`/sched/latencies:seconds` 的 P99 超过 1 ms，说明就绪的 goroutine 排队等 P；与 GC 轮次对齐则归因 GC 抢 CPU 或节流，不对齐则看 goroutine 数（`/sched/goroutines:goroutines`）是否在涨，转 RT-06。
- [ ] **线程数**：`grep Threads /proc/<pid>/status` 或 `/sched/threads/total:threads`。超过 GOMAXPROCS 的 10 倍或超过 1,000 时，抓 `curl -s -m 20 'localhost:6060/debug/pprof/threadcreate?debug=1'` 和 goroutine profile，找阻塞在 cgo 或系统调用里的调用栈。按 $`\lambda \times W`$ 估算距 10,000 上限的余量，给阻塞调用加超时与并发上限。
- [ ] **大对象与 2 分钟尖峰**：延迟尖峰间隔约 2 分钟，且 gctrace 里相邻两轮的开始时间相差接近 120 s（`forcegcperiod` 触发），查存活堆中的大缓存与指针密度。单次请求分配超过几十 MiB 的路径（heap profile 中 `alloc_space` 的头部），改为流式处理或分块，避免一次分配越过目标堆触发 OOM。

## 延伸阅读

- [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](https://zyaochen.github.io/sre-runtime/01-jvm-memory-gc-sre/)：JVM 侧的同类问题。
- [RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](https://zyaochen.github.io/sre-runtime/04-native-allocators-offheap/)：cgo 侧不在 `GOMEMLIMIT` 口径内的内存与 RSS 虚高。
- [RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](https://zyaochen.github.io/sre-runtime/06-event-loop-async-gil/)：goroutine 泄漏与调度等待。
- [RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](https://zyaochen.github.io/sre-runtime/19-online-leak-deadlock-profiling/)：第 6 章止损后的泄漏取证流程。
- [RT-22｜索引｜应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式](https://zyaochen.github.io/sre-runtime/22-runtime-arithmetic/)：本篇算例的公式汇总。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：CFS 配额与 `memory.max` 的内核实现。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)：容器内存口径与 OOM 归因。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：RSS 与 OOM Killer 的内核视角。
- [OBS-03｜信号与采集｜采集网关流水线与背压控制：OTel Collector 批处理、memory_limiter 防 OOM、本地磁盘队列与一致性路由](https://zyaochen.github.io/sre-observability/03-collector-pipeline-backpressure/)：采集组件的内存防线。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：持续剖析。
- [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)：GC 死亡螺旋可以按亚稳态的维持效应来分析。

## 参考文献

[1] Go Team. Package runtime: Environment Variables (go1.27.5 文档) [https://pkg.go.dev/runtime](https://pkg.go.dev/runtime)

[2] Go Team. A Guide to the Go Garbage Collector (在线文档，核对于 2026-12) [https://go.dev/doc/gc-guide](https://go.dev/doc/gc-guide)

[3] Go Team. Go 1.19 Release Notes (2022) [https://go.dev/doc/go1.19](https://go.dev/doc/go1.19)

[4] golang/go. Issue #58106: runtime/debug: GOMEMLIMIT prolonged high GC CPU utilization before container OOM (2023) [https://github.com/golang/go/issues/58106](https://github.com/golang/go/issues/58106)

[5] Rick Hudson. Getting to Go: The Journey of Go's Garbage Collector (2018) [https://go.dev/blog/ismmkeynote](https://go.dev/blog/ismmkeynote)

[6] The Linux Kernel documentation. CFS Bandwidth Control (在线文档，核对于 2026-12) [https://docs.kernel.org/scheduler/sched-bwc.html](https://docs.kernel.org/scheduler/sched-bwc.html)

[7] Go Team. Go 1.25 Release Notes (2025) [https://go.dev/doc/go1.25](https://go.dev/doc/go1.25)

[8] Uber. automaxprocs README (在线文档，核对于 2026-12) [https://github.com/uber-go/automaxprocs](https://github.com/uber-go/automaxprocs)

[9] Go Team. Package runtime/debug: SetMaxThreads 与 SetMemoryLimit (go1.27.5 文档) [https://pkg.go.dev/runtime/debug](https://pkg.go.dev/runtime/debug)

[10] golang/go. Issue #14592: runtime: let idle OS threads exit (2016) [https://github.com/golang/go/issues/14592](https://github.com/golang/go/issues/14592)

[11] Go Team. Go 1.14 Release Notes (2020) [https://go.dev/doc/go1.14](https://go.dev/doc/go1.14)

[12] Go Team. Go 1.18 Release Notes (2022) [https://go.dev/doc/go1.18](https://go.dev/doc/go1.18)

[13] Go Team. Go 1.26 Release Notes (2026) [https://go.dev/doc/go1.26](https://go.dev/doc/go1.26)

[14] Cloudflare Blog. Go, don't collect my garbage (2017) [https://blog.cloudflare.com/go-dont-collect-my-garbage/](https://blog.cloudflare.com/go-dont-collect-my-garbage/)

[15] Cristian Velazquez. How We Saved 70K Cores Across 30 Mission-Critical Services (2021) [https://www.uber.com/us/en/blog/how-we-saved-70k-cores-across-30-mission-critical-services/](https://www.uber.com/us/en/blog/how-we-saved-70k-cores-across-30-mission-critical-services/)

[16] The Go Authors. src/runtime/malloc.go (go1.27.5 标签) [https://github.com/golang/go/blob/go1.27.5/src/runtime/malloc.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/malloc.go)

[17] The Go Authors. src/runtime/mgcpacer.go (go1.27.5 标签) [https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcpacer.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcpacer.go)

[18] Michael Knyszek. GC Pacer Redesign (2021) [https://github.com/golang/proposal/blob/master/design/44167-gc-pacer-redesign.md](https://github.com/golang/proposal/blob/master/design/44167-gc-pacer-redesign.md)

[19] Go Team. Package runtime/metrics (go1.27.5 文档) [https://pkg.go.dev/runtime/metrics](https://pkg.go.dev/runtime/metrics)

[20] The Go Authors. src/runtime/mgcmark.go (go1.27.5 标签) [https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcmark.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgcmark.go)

[21] The Go Authors. src/runtime/proc.go (go1.27.5 标签) [https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/proc.go)

[22] Kubernetes. Resource Management for Pods and Containers (在线文档，核对于 2026-12) [https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)

[23] golang/go. Issue #75164: proposal: runtime: cgroup memory limit aware GOMEMLIMIT default (2025) [https://github.com/golang/go/issues/75164](https://github.com/golang/go/issues/75164)

[24] Kubernetes. Expose Pod Information to Containers Through Environment Variables (在线文档，核对于 2026-12) [https://kubernetes.io/docs/tasks/inject-data-application/environment-variable-expose-pod-information/](https://kubernetes.io/docs/tasks/inject-data-application/environment-variable-expose-pod-information/)

[25] Michael Knyszek. Proposal: Soft memory limit (2021) [https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)

[26] The Go Authors. src/runtime/mgclimit.go (go1.27.5 标签) [https://github.com/golang/go/blob/go1.27.5/src/runtime/mgclimit.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgclimit.go)

[27] The Linux Kernel documentation. Control Group v2 (在线文档，核对于 2026-12) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[28] Michael Pratt, Carlos Amedee. Container-aware GOMAXPROCS (2025) [https://go.dev/blog/container-aware-gomaxprocs](https://go.dev/blog/container-aware-gomaxprocs)

[29] golang/go. Issue #33803: runtime: make GOMAXPROCS cfs-aware on GOOS=linux (2019) [https://github.com/golang/go/issues/33803](https://github.com/golang/go/issues/33803)

[30] golang/go. Issue #73193: runtime: CPU limit-aware GOMAXPROCS default (2025) [https://github.com/golang/go/issues/73193](https://github.com/golang/go/issues/73193)

[31] Go Team. Go, Backwards Compatibility, and GODEBUG (在线文档，核对于 2026-12) [https://go.dev/doc/godebug](https://go.dev/doc/godebug)

[32] Uber. automaxprocs internal/runtime/runtime.go (master 分支，核对于 2026-12) [https://github.com/uber-go/automaxprocs/blob/master/internal/runtime/runtime.go](https://github.com/uber-go/automaxprocs/blob/master/internal/runtime/runtime.go)

[33] Go Team. Package runtime/pprof (go1.27.5 文档) [https://pkg.go.dev/runtime/pprof](https://pkg.go.dev/runtime/pprof)

[34] The Go Authors. src/runtime/mgc.go (go1.27.5 标签) [https://github.com/golang/go/blob/go1.27.5/src/runtime/mgc.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/mgc.go)

[35] Jesse Howarth. Why Discord is switching from Go to Rust (2020) [https://discord.com/blog/why-discord-is-switching-from-go-to-rust](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)

[36] Ross Engers. Go memory ballast: How I learnt to stop worrying and love the heap (2019) [https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/](https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/)

---

上一篇：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md) · [目录](./README.md) · 下一篇：[RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md)
