# RT-22｜索引｜应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式

> **一句话**：全书 20 篇正文里用于容量边界、GC 停顿、排队过载、载荷放大、消费反压、幂等存储、停机排空与活体取证的算式，统一收拢为 `tools/arith.py` 里的 39 个子命令；每个子命令列出数学表达式、适用条件、失效边界与可复跑的真实终端输出。更细的 per-命令索引见 RT-22 正文第 2 章。
>
> 🎯 **这篇文档解决什么问题**：评审在线服务运行时配置时常见四个反直觉现象。4 GiB 容器跑 250 个 JVM 线程，扣除固定非堆、GC 元数据与 10% 余量后安全 `-Xmx` 只有 2109 MiB（占限额 51.5%）；500 req/s 的单事件循环只要混入 1% 耗时 50 ms 的同步阻塞任务，均值等待时间就从 0.500 ms 抬到 25.48 ms（51.0 倍）；任务执行时间中位数 20 s、租约设 30 s 时，对数正态长尾下仍有 34.3% 的任务被重投，带来 3.49 倍工作量放大；把 16 GiB 堆转储写进 20 GiB 容器的内存盘，会直接超出 cgroup 限额 14.4 GiB。
>
> 使用方式：第 1 章交代 `tools/arith.py` 的调用约定、参数签名总表与常见前提误用；第 2 章按 39 个子命令逐一给出公式、适用条件与终端复算样例；上线前和事故评审直接翻到第 3 章的 12 条核对清单。文中公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **内存与回收按容器硬限额倒推，不只看语言堆**：JVM 4 GiB 容器 250 线程的安全 `-Xmx` 为 2109 MiB[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)；Go `GOGC=100` 下 1024 MiB 存活堆配合 64 MiB 根与 256 MiB/s 分配率每 4.25 s 回收一次[[2]](https://go.dev/doc/gc-guide)，`GOMEMLIMIT=4096` 扣 128 MiB 非堆后目标堆 3849.0 MiB[[3]](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)；8 个 Python Worker 预加载 600 MiB 共享底座若触发一次全量 GC，内存会从 1800 MiB 涨到 5160 MiB[[5]](https://github.com/python/cpython/issues/75739)。
- **并发与协议瓶颈多呈非线性突变**：USL 参数 $`\alpha=0.05`$、$`\beta=0.001`$ 在 30.8 核达到峰值 9.04 倍，64 核反而回落到 7.82 倍[[8]](https://www.perfdynamics.com/Manifesto/USLscalability.html)；HTTP/2 65535 B 窗口在 40 ms RTT 下单流封顶 13.11 Mbit/s[[10]](https://www.rfc-editor.org/rfc/rfc9113.html)；Kubernetes `ndots:5` 下外部域名 1 次查询会变成 8 次[[11]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)；病态正则 `^(a+)+$` 每多 5 个字符，回溯时间放大 32 倍[[13]](https://swtch.com/~rsc/regexp/regexp1.html)。
- **异步与工作流的边界由长尾和混跑决定**：Kafka 500 条一批、单条退化到 1.5 s 需要 750 s，击穿 300 s `max.poll.interval.ms`，安全批上限是 100 条[[14]](https://kafka.apache.org/44/configuration/consumer-configs/)；5,000 TPS 保留 7 天的幂等表占 563.3 GiB 数据与 112.7 GiB 索引；每 5 分钟轮询的 Temporal 工作流第 16.2 天（第 4,655 步）即撞穿 51,200 事件上限[[16]](https://docs.temporal.io/workflow-execution/event)。
- **启停、取证与自愈都靠时间与空间预算卡死**：端点收敛 10 s、排空 5 s、刷出 3 s 时，`preStop` 至少 12 s、宽限期至少 25 s[[18]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)；16 GiB 堆转储写盘 67 s、明文 STW 8.6 s、写进内存盘直接超限 14.4 GiB[[20]](https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html)；kubelet 崩溃退避从 10 s 翻倍到第 7 次起封顶 300 s[[19]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。

全书四条维度在 `tools/arith.py` 中一一落到可执行算式：内存与回收（2.1–2.7 与 2.34–2.35）、并发与调度（2.8–2.13）、连接与协议（2.14–2.18）、执行与幂等（2.19–2.33 与 2.36–2.39）。

![39 个子命令覆盖全书五个阶段，韧性与诊断占 12 个](assets/22-runtime-arithmetic/fig-01.svg)

| 章节 | 内容 | 覆盖子命令 | 对应正文篇 |
|---|---|---|---|
| 第 1 章 · `tools/arith.py` 约定 | 标准库约定、单测、39 子命令签名总表、五类误用 | 全部 39 个 | [RT-01](./01-jvm-memory-gc-sre.md)–[RT-20](./20-service-degradation-self-healing.md) |
| 第 2 章 · 39 个子命令速查 | 内存 7、并发 6、协议 5、异步 9、韧性 12，逐命令一节 | `jvmheap`..`crashdelay` | 各篇第 1–4 章与第 6 章 |
| 第 3 章 · Runbook | 上线前容量与参数评审 12 条核对清单 | 高频核心子命令 | [RT-21](./21-runtime-runbook-index.md) 联用 |

## 第 1 章 · `tools/arith.py` 约定

### 1.1 运行环境、单位与错误处理

`tools/arith.py` 仅使用 Python 标准库（`math`、`sys`、`statistics.NormalDist`），无需安装第三方包。所有数值参数按浮点读入，计数类参数内部取整；不带子命令运行会打印 39 条带注释的用法示例并退出码 0；未知子命令、缺少位置参数或违背稳态前提（如 `pk` 利用率达到 1）会向标准错误输出诊断并以退出码 2 退出。

仓库内附带 9 个测试函数、27 个方法级单测 `tools/test_arith.py`，把各篇核心算例钉死在正文数字上。修改或复用脚本前先跑单测：

```text
$ python3 -m unittest discover -s tools -p 'test_arith.py'
...........................
----------------------------------------------------------------------
Ran 27 tests in 0.002s

OK
$ python3 tools/arith.py pk 2000 1 0 1
pk: utilization must be below 1
$ python3 tools/arith.py nope
unknown subcommand 'nope'
```

### 1.2 39 个子命令参数签名总表

位置参数中，方括号内为源码写死的默认值；单位严格遵循输入，例如 `MiB`、`GiB`、`ms`、`s`、`Mbit/s`：

| 阶段 | 子命令与参数签名 |
|---|---|
| 内存与回收（7） | `jvmheap <limit_MiB> <threads>`、`gogc <live> <roots> <alloc_MiB_s> <GOGC>`、`memlimit <limit_MiB> <nonheap_MiB>`、`v8old <physical_MiB>`、`cow <shared_MiB> <private_MiB> <workers>`、`arenas <cores>`、`decay <x>` |
| 并发与过载（6） | `little <lambda> <W>`、`amdahl <serial_s> <N>`、`overflow <threads> <service_s> <overload> <task_KiB> <timeout_s>`、`pk <rate_s> <normal_ms> <block_share> <block_ms>`、`usl <N> <alpha> <beta>`、`burst <mu_s> <overload> <burst_s> <cap>` |
| 客户端与协议（5） | `bdp <Mbit_s> <rtt_ms>`、`window <window_B> <rtt_ms>`、`ndots <dots> [ndots=5] [search=3]`、`bomb <wire_MiB> <ratio> <limit_MiB> <base_MiB>`、`backtrack <n> <ns_per_path>` |
| 异步与工作流（9） | `poll <records> <s_per_rec> <interval_s>`、`poison <rate_s> <hours> <capacity_s>`、`lease <median_s> <sigma> <lease_s>`、`renew <lease_s> <every_s>`、`herd <tenants> <window_s> <job_s>`、`idemtable <TPS> <days> <row_B> <idx_B>`、`history <interval_min> <days>`、`skew <v2_share>`、`skewbudget <rps> <minutes> <fail_share>` |
| 韧性与诊断（12） | `shutdown <converge_s> <drain_s> <flush_s>`、`envoy <t_s> <window_s>`、`naiveclose <rps_per_pod> <converge_s>`、`startprobe <worst_s> [period=10] [factor=1.5]`、`configwindow <replicas> <batch_s> <prop_s>`、`depbump <rebuilds> <deps>`、`dumpbudget <heap_GiB>`、`tmpfsdump <heap_GiB> <limit_GiB> <nonheap_GiB>`、`fdestimate <fd_per_topic> <topics> <baseline>`、`watchdog <replicas> <brake_share>`、`cruelty <timeouts> <each_min>`、`crashdelay <n>` |

### 1.3 评审中五类常见前提误用

算式是封闭模型下的界，不会替代压测。实测与算术偏差较大时，先对照下表检查哪条前提在线上已经失效：

![算术输出和线上读数对不上时，先检查五条常见前提](assets/22-runtime-arithmetic/fig-02.svg)

## 第 2 章 · 39 个子命令速查：公式、适用条件与复算输出

本节严格按 `tools/arith.py` 源码顺序逐一展开全部 39 个子命令。每个小节包含公式、出处与正文篇目、适用条件和真实运行输出。

### 2.1 `jvmheap`：JVM 容器安全最大堆上限

$$\text{fixed} = N_{\text{thread}} X_{\text{ss}} + \text{Metaspace} + \text{CodeCache} + \text{Direct} + \text{other}, \qquad \text{Xmx}_{\max} = \frac{L(1-m) - \text{fixed}}{1 + g_{\text{meta}}}$$

出处：Oracle JDK 容器内存与非堆构成[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)；正文见 [RT-01](./01-jvm-memory-gc-sre.md) 第 1 章。CLI 内部采用默认参数：`xss=1 MiB`、`metaspace=256 MiB`、`codecache=240 MiB`、`direct=512 MiB`、`other=256 MiB`、`gc_meta=3%`、`margin=10%`。

适用条件：容器 cgroup 限额按二进制 `MiB` 传入（若 YAML 误写成 `4G` 须先折算为 `3814.7 MiB`）。进程内若有 JNI/RocksDB 或 Netty 超大直接内存池，实际固定非堆高于默认值，需先用 NMT 实测后再留余量。

```text
$ python3 tools/arith.py jvmheap 4096 250
non-heap fixed 1514 MiB, largest -Xmx 2109 MiB (51.5% of limit)
$ python3 tools/arith.py jvmheap 8192 250
non-heap fixed 1514 MiB, largest -Xmx 5688 MiB (69.4% of limit)
```

![4 GiB 容器 250 线程下，安全 -Xmx 仅占限额 51.5%](assets/22-runtime-arithmetic/fig-03.svg)

### 2.2 `gogc`：Go GC 目标堆、周期与并发标记核数

$$\text{runway} = (L + G)\cdot\frac{\text{GOGC}}{100}, \qquad H_{\text{peak}} = L + \text{runway}, \qquad T_{\text{gc}} = \frac{\text{runway}}{R_{\text{alloc}}}, \qquad C_{\text{gc}} = \frac{(L+G)/S_{\text{scan}}}{T_{\text{gc}}}$$

出处：Go 官方 GC 指南[[2]](https://go.dev/doc/gc-guide)；正文见 [RT-02](./02-go-runtime-gc-scheduler.md) 第 1 章。CLI 内置扫描速率 `scan=2048 MiB/s`。

适用条件：稳态存活堆 $`L`$ 与稳定分配速率 $`R_{\text{alloc}}`$，且未触发 `GOMEMLIMIT` 压低目标堆或 `forcegcperiod` 2 分钟强制 GC。若容器遭遇 CFS 节流，实际并发标记墙钟时间会被拉长并触发 Mutator Mark Assist。

```text
$ python3 tools/arith.py gogc 1024 64 256 100
peak heap 2112 MiB, one cycle every 4.25 s, GC 0.125 cores
$ python3 tools/arith.py gogc 1024 64 256 50
peak heap 1568 MiB, one cycle every 2.12 s, GC 0.250 cores
$ python3 tools/arith.py gogc 1024 64 256 200
peak heap 3200 MiB, one cycle every 8.50 s, GC 0.062 cores
```

### 2.3 `memlimit`：Go `GOMEMLIMIT` 堆目标上限

$$\text{goal}_0 = L_{\text{mem}} - M_{\text{nonheap}}, \qquad H_{\text{goal}} = \text{goal}_0 - \max(0.03\,\text{goal}_0,\; 1\text{ MiB})$$

出处：Go Soft Memory Limit 设计提案与 `runtime/mgcpacer.go`[[3]](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)；正文见 [RT-02](./02-go-runtime-gc-scheduler.md) 第 2 章。

适用条件：反映 Go 1.19+ pacer 计算出的软目标堆上限；仅靠该值无法消除慢泄漏——当存活堆贴近 $`H_{\text{goal}}`$ 时，GC 周期急剧缩短直到撞上 50% CPU 限流器，进程在被 OOMKilled 前可能长时间处于高 CPU 降级状态。

```text
$ python3 tools/arith.py memlimit 4096 128
heap goal 3849.0 MiB
```

### 2.4 `v8old`：Node.js / V8 64 位默认老生代上限

$$H_{\text{old}} = \min\!\Big(\max\!\big(0.5\,M_{\text{phys}},\; 256\big),\; 2048 \times \mathbf{1}_{<15\text{ GiB}} + 4096 \times \mathbf{1}_{\ge 15\text{ GiB}}\Big)$$

出处：Node.js / V8 `deps/v8/src/heap/heap.cc` 默认堆尺寸配置[[4]](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc)；正文见 [RT-03](./03-python-node-memory-gc.md) 第 2 章。

适用条件：适用于 64 位 Node.js 未显式传入 `--max-old-space-size` 的情形。外部缓冲（`Buffer`/`ArrayBuffer`）与原生 C++ Addon 不计入 V8 老生代，大容器或高堆外负载需手动测算并显式设置上限。

```text
$ python3 tools/arith.py v8old 2048
default old space 1024 MiB
$ python3 tools/arith.py v8old 4096
default old space 2048 MiB
$ python3 tools/arith.py v8old 16384
default old space 4096 MiB
```

### 2.5 `cow`：Python Pre-fork 多进程写时复制内存对照

$$M_{\text{no}} = N(S+w), \quad M_{\text{ideal}} = S + Nw, \quad M_{\text{sum}} = (N+1)S + Nw, \quad M_{\text{gc}} = S + N(w + 0.7S)$$

出处：CPython `gc.freeze()` 写时复制议题[[5]](https://github.com/python/cpython/issues/75739)；正文见 [RT-03](./03-python-node-memory-gc.md) 第 1 章。

适用条件：估算 Gunicorn 等 `preload_app` 模型在理想共享、未做 `gc.freeze()` 触发一次全量循环 GC（假设 70% 共享页因改写引用计数变脏）与各进程 RSS 简单相加之间的差异。线上真实物理占用应以 `/proc/<pid>/smaps_rollup` 的 PSS 之和为准。

```text
$ python3 tools/arith.py cow 600 150 8
no_preload 6000 MiB, ideal 1800 MiB, sum_rss 6600 MiB, gc_full 5160 MiB
```

![8 个 Python Worker 预加载后，一次全量 GC 让内存涨到 5160 MiB](assets/22-runtime-arithmetic/fig-04.svg)

### 2.6 `arenas`：glibc 64 位默认 malloc arena 上限

$$A_{\max} = 8 \times N_{\text{cpu}}$$

出处：glibc `malloc/arena.c` 中 `NARENAS_FROM_NCORES` 宏（64 位为核数 × 8，32 位为核数 × 2）[[6]](https://github.com/bminor/glibc/blob/master/malloc/arena.c)；正文见 [RT-04](./04-native-allocators-offheap.md) 第 2 章。

适用条件：未设置 `MALLOC_ARENA_MAX` 时按宿主机或容器可见在线核数计算。高核宿主机上运行的低配额容器往往继承宿主机全部核数，导致 arena 过多并放大内存碎片。

```text
$ python3 tools/arith.py arenas 32
arena cap 256
```

### 2.7 `decay`：jemalloc 脏页归还的 smootherstep 进度

$$f(x) = 6x^5 - 15x^4 + 10x^3 \qquad (x \in [0, 1])$$

出处：`JEMALLOC(3)` 衰减曲线定义[[7]](https://jemalloc.net/jemalloc.3.html)；正文见 [RT-04](./04-native-allocators-offheap.md) 第 3 章。

适用条件：$`x = t / T_{\text{decay}}`$ 为已过去时间占 `dirty_decay_ms`（或 `muzzy_decay_ms`）的比例，超出 `[0, 1]` 会被截断。函数两头平缓、中间陡峭：衰减周期走过四分之一时仅归还 10.4%，走到一半归还 50.0%。

```text
$ python3 tools/arith.py decay 0.25
purged 10.4%
$ python3 tools/arith.py decay 0.5
purged 50.0%
$ python3 tools/arith.py decay 0.75
purged 89.6%
```

### 2.8 `little`：利特尔定律在途并发估算

$$L = \lambda W$$

出处：队列理论基础关系；正文见 [RT-05](./05-thread-pools-bulkheads.md) 第 3 章。

适用条件：$`\lambda`$ 与 $`W`$ 处于同一时间窗口且时间单位互逆（如 `req/s` 配 `s`），$`W`$ 须取包含长尾的算术平均响应时间。用 P50 代入会在长尾场景下严重低估所需线程或连接数。

```text
$ python3 tools/arith.py little 800 0.1
in flight 80.00
```

### 2.9 `amdahl`：阿姆达尔并行加速比与上限

$$S(N) = \frac{1}{s + (1-s)/N}, \qquad \lim_{N\to\infty} S(N) = \frac{1}{s}$$

出处：并发扩展经典界；正文见 [RT-05](./05-thread-pools-bulkheads.md) 第 4 章与 [RT-07](./07-lock-contention-false-sharing.md) 第 1 章。

适用条件：仅计入串行占比 $`s`$，假设并发核之间无额外一致性与锁争用损耗（即 USL 的 $`\beta = 0`$ 特例）。存在热点锁或缓存行乒乓时，实际加速比低于本式且会出现倒退，应改用 `usl`。

```text
$ python3 tools/arith.py amdahl 0.05 80
speed-up x16.16 (limit x20.0)
```

### 2.10 `overflow`：无界队列超载增长、首超时与内存增速

$$g = \delta \cdot \frac{N_{\text{thr}}}{t_{\text{svc}}}, \qquad t_{\text{first}} = \frac{T_{\text{out}} - t_{\text{svc}}}{\delta}, \qquad R_{\text{mem}} = \frac{g \cdot B_{\text{task}}}{1024}\text{ MiB/s}$$

出处：[RT-05](./05-thread-pools-bulkheads.md) 第 1 章对固定线程池加无界 FIFO 队列在超载比例 $`\delta`$ 下的流体推导。

适用条件：到达率恒为服务率的 $`(1+\delta)`$ 倍、任务按 FIFO 出队且未提前取消超时任务。若调用方超时后继续重试，实际超载比例 $`\delta`$ 会迅速放大，首超时与 OOM 会比本式预测更早到来。

```text
$ python3 tools/arith.py overflow 16 0.02 0.1 16 1
queue grows 80/s, first timeout after 9.8 s, memory +1.25 MiB/s
```

### 2.11 `pk`：单事件循环混入同步阻塞的 M/G/1 均值等待

$$E[S] = (1-p)s + pt, \qquad E[S^2] = (1-p)s^2 + pt^2, \qquad W_q = \frac{\lambda E[S^2]}{2(1-\rho)}$$

出处：Pollaczek–Khinchine 公式[[9]](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)；正文见 [RT-06](./06-event-loop-async-gil.md) 第 1 章。

适用条件：泊松到达、单线程事件循环 FIFO 服务、稳态 $`\rho = \lambda E[S] < 1`$（$`\rho \ge 1`$ 时报错退出）。即便同步阻塞占比 $`p`$ 只有 1%，其耗时 $`t`$ 的平方项仍主导 $`E[S^2]`$，令普通请求的均值排队延迟放大数十倍。

```text
$ python3 tools/arith.py pk 500 1 0.01 50
rho 0.745, mean wait 25.48 ms (no blocking 0.500 ms, x51.0)
$ python3 tools/arith.py pk 500 1 0.005 50
rho 0.623, mean wait 8.94 ms (no blocking 0.500 ms, x17.9)
```

### 2.12 `usl`：通用可扩展定律与吞吐倒退拐点

$$C(N) = \frac{N}{1 + \alpha(N-1) + \beta N(N-1)}, \qquad N^* = \sqrt{\frac{1-\alpha}{\beta}}$$

出处：Neil J. Gunther 通用可扩展定律（USL）[[8]](https://www.perfdynamics.com/Manifesto/USLscalability.html)；正文见 [RT-07](./07-lock-contention-false-sharing.md) 第 1 章。

适用条件：$`\alpha`$ 为串行争用系数、$`\beta`$ 为核间一致性（缓存失效/锁护航）开销系数；$`\beta = 0`$ 时退化为阿姆达尔定律（输出 `no peak`）。当线程或核数越过 $`N^*`$ 后，盲目扩核或加线程反而让总吞吐下降。

```text
$ python3 tools/arith.py usl 16 0.05 0.001
C(16) 8.04, N* 30.8, C(N*) 9.04
$ python3 tools/arith.py usl 31 0.05 0.001
C(31) 9.04, N* 30.8, C(N*) 9.04
$ python3 tools/arith.py usl 64 0.05 0.001
C(64) 7.82, N* 30.8, C(N*) 9.04
$ python3 tools/arith.py usl 128 0.05 0.001
C(128) 5.42, N* 30.8, C(N*) 9.04
```

![USL 拐点在 30.8 核，64 核吞吐反跌回 7.82 倍](assets/22-runtime-arithmetic/fig-05.svg)

### 2.13 `burst`：突发流量下有界队列 vs 无界队列的峰值与丢弃

$$Q_{\text{unb}} = \delta\mu T, \qquad t_{\text{fill}} = \frac{C}{\delta\mu}, \qquad N_{\text{drop}} = \max\!\big(0,\; \delta\mu(T - t_{\text{fill}})\big), \qquad W_{\max} = \frac{C}{\mu}$$

出处：[RT-08](./08-inprocess-backpressure-memory-queues.md) 第 1 章的流体突发模型。

适用条件：突发期长度为 $`T`$ 秒、到达率超出消费率 $`\mu`$ 的比例为 $`\delta`$，有界队列容量为 $`C`$ 且满时丢弃新项。若满时策略为阻塞上游，则不产生 $`N_{\text{drop}}`$，而会在 $`t_{\text{fill}}`$ 后把背压传回上游线程池。

```text
$ python3 tools/arith.py burst 2000 0.05 60 1024
unbounded peak 6000, bounded fills at 10.2 s, drops 4976, max wait 0.512 s
```

### 2.14 `bdp`：链路带宽时延积

$$\text{BDP} = \frac{\text{Bandwidth}_{\text{Mbit/s}} \times 10^6 \times \text{RTT}_{\text{ms}}}{1000 \times 8}$$

出处：TCP / HTTP/2 流控基础量；正文见 [RT-09](./09-http-grpc-client-pooling.md) 第 3 章。

适用条件：用于校核单条 TCP 或 HTTP/2 流需要多大在途窗口才能打满链路。实际吞吐同时受拥塞窗口、丢包率与服务端接收缓冲上限约束。

```text
$ python3 tools/arith.py bdp 1000 40
BDP 5,000,000 B (4.77 MiB)
```

### 2.15 `window`：HTTP/2 流控窗口决定的单流吞吐上限

$$R_{\text{stream}} = \frac{W_{\text{bytes}} \times 8}{\text{RTT}_{\text{ms}} / 1000} \times 10^{-6}\text{ Mbit/s}$$

出处：RFC 9113 HTTP/2 流量控制（默认初始流窗口 65,535 字节）[[10]](https://www.rfc-editor.org/rfc/rfc9113.html)；正文见 [RT-09](./09-http-grpc-client-pooling.md) 第 3 章。

适用条件：客户端或服务端未开启自动 BDP 窗口扩展，且零丢包。若存在跨区高 RTT 与大文件上传/下载，固定 64 KiB 或 128 KiB 窗口会把吞吐锁死在远低于链路带宽的水平。

```text
$ python3 tools/arith.py window 65535 40
per-stream cap 13.11 Mbit/s
$ python3 tools/arith.py window 131072 40
per-stream cap 26.21 Mbit/s
```

### 2.16 `ndots`：Kubernetes `ndots` 搜索域引发的 DNS 查询放大

$$Q = \begin{cases} 2 & \text{if } d \ge \text{ndots} \\ 2(S_{\text{search}} + 1) & \text{if } d < \text{ndots} \end{cases}$$

出处：Kubernetes Pod DNS 文档（默认 `ndots:5`，3 个搜索域）[[11]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)；正文见 [RT-10](./10-client-dns-tls-keepalive.md) 第 1 章。

适用条件：双栈（A + AAAA，即 2 个地址族）且解析外部域名时未在末尾加 `.`（FQDN）。高频短连接或外部 API 解析叠加 `ndots:5`，极易把 CoreDNS 或云厂商 VPC 解析器推到每接口包速率上限。

```text
$ python3 tools/arith.py ndots 1 5 3
8 queries for one external lookup
$ python3 tools/arith.py ndots 5 5 3
2 queries for one external lookup
```

### 2.17 `bomb`：高压缩比解压炸弹的内存击穿请求数

$$M_{\text{dec}} = M_{\text{wire}} \cdot r, \qquad N_{\text{oom}} = \left\lceil \frac{L - B}{M_{\text{dec}}} \right\rceil, \qquad N_{\text{cap}} = \left\lfloor \frac{L - B}{4\text{ MiB}} \right\rfloor$$

出处：压缩炸弹安全分析[[12]](https://www.bamsoftware.com/hacks/zipbomb/)；正文见 [RT-11](./11-serialization-payload-amplification.md) 第 3 章。CLI 内置对比的解压后输出上限为 `cap=4 MiB`。

适用条件：仅算单次解压后的原始字节流，尚未乘入后续 JSON DOM 树放大系数（3×–10×）。如果网关只限制压缩前报文大小而不限制解压后输出字节数，区区几个 1 MiB 请求即可打爆 4 GiB 容器。

```text
$ python3 tools/arith.py bomb 1 1000 4096 512
decoded 1000 MiB per request, 4 requests fill the headroom, 896 with a 4 MiB cap
```

### 2.18 `backtrack`：病态正则 `^(a+)+$` 的指数回溯路径与耗时

$$P(n) = 2^n, \qquad T(n) = P(n)\cdot t_{\text{path}} \times 10^{-9}\text{ s}$$

出处：Russ Cox 正则引擎原理[[13]](https://swtch.com/~rsc/regexp/regexp1.html)；正文见 [RT-12](./12-regex-parsers-cpu-dos.md) 第 1 章。

适用条件：适用于 NFA 回溯引擎（PCRE、Java `java.util.regex`、JS `RegExp`、Python `re`）面对嵌套量词与末尾失配字符的最坏情形；线性时间引擎（RE2、Go `regexp`、Rust `regex`）保持 $`O(n)`$，不遵循本式。

```text
$ python3 tools/arith.py backtrack 20 10
1,048,576 paths, 0.01 s
$ python3 tools/arith.py backtrack 25 10
33,554,432 paths, 0.34 s
$ python3 tools/arith.py backtrack 30 10
1,073,741,824 paths, 10.74 s
$ python3 tools/arith.py backtrack 35 10
34,359,738,368 paths, 343.60 s
```

![病态正则多加 5 个字符，回溯耗时放大 32 倍](assets/22-runtime-arithmetic/fig-06.svg)

### 2.19 `poll`：Kafka 消费单批耗时与 `max.poll.interval.ms` 安全批上限

$$T_{\text{batch}} = R \cdot t_{\text{rec}}, \qquad R_{\text{safe}} = \left\lfloor \frac{0.5 \cdot I_{\text{poll}}}{t_{\text{rec}}} \right\rfloor$$

出处：Apache Kafka Consumer 配置文档（`max.poll.records` 默认 500，`max.poll.interval.ms` 默认 300 s）[[14]](https://kafka.apache.org/44/configuration/consumer-configs/)；正文见 [RT-13](./13-message-consumer-rebalance.md) 第 1 章。CLI 内置 50% 余量系数。

适用条件：单线程串行处理 `poll()` 返回的一整批消息。当 $`T_{\text{batch}} > I_{\text{poll}}`$ 时，消费者会被踢出组并触发连续再均衡死循环；若切到多线程解耦消费，需另行处理乱序位点提交。

```text
$ python3 tools/arith.py poll 500 1.5 300
batch 750 s vs interval 300 s, safe batch 100 records
```

### 2.20 `poison`：毒丸消息阻塞分区后的积压与追平耗时

$$\text{Lag} = 3600\,r\,h, \qquad T_{\text{catch}} = \frac{\text{Lag}}{3600\,(C - r)}\text{ h}$$

出处：[RT-13](./13-message-consumer-rebalance.md) 第 3 章单分区毒丸阻塞流体算术。

适用条件：单个分区被毒丸完全阻塞 $`h`$ 小时、上游以恒定速率 $`r`$ 写入、解除阻塞后以净余量 $`(C - r) > 0`$ 追平。若消费端上限 $`C \le r`$，不扩容分区或提升单条处理速度就永远无法追平。

```text
$ python3 tools/arith.py poison 200 6 1000
lag 4,320,000, catch-up 1.50 h
```

### 2.21 `lease`：对数正态耗时下的租约重投率与工作量放大

$$P(D > v_t) = 1 - \Phi\!\left(\frac{\ln(v_t / m)}{\sigma}\right), \qquad E[\text{execs}] = 1 + \sum_{k=1}^{\infty} P(D > k v_t)$$

出处：AWS SQS 可见性超时机制[[15]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html) 与 [RT-14](./14-job-queues-cron-idempotency.md) 第 1 章对固定租约的积分推导。

适用条件：任务耗时服从以 $`m`$ 为中位数、$`\sigma`$ 为对数标准差的对数正态分布，且未启用心跳续期。若外部副作用无幂等保护，`executions per job` 超出 1 的部分即直接转化为重复扣款或重复发送。

```text
$ python3 tools/arith.py lease 20 1 30
P(redelivered) 34.3%, executions per job 1.654, work x3.488
$ python3 tools/arith.py lease 20 1 60
P(redelivered) 13.6%, executions per job 1.202, work x2.021
$ python3 tools/arith.py lease 20 1 120
P(redelivered) 3.7%, executions per job 1.046, work x1.351
```

![租约 30 s 略大于中位数 20 s，仍带来 3.49 倍工作量放大](assets/22-runtime-arithmetic/fig-07.svg)

### 2.22 `renew`：租约心跳续期允许的最大停顿窗口

$$T_{\text{stall}} = T_{\text{lease}} - T_{\text{renew}}$$

出处：[RT-14](./14-job-queues-cron-idempotency.md) 第 1 章租约心跳安全边界。

适用条件：Worker 刚续期成功即发生 GC STW、CPU 节流或网络分区时，在丢失租约前最多能承受的停顿时间。若续期网络调用本身超时，实际可容忍停顿还需再减去续期请求超时。

```text
$ python3 tools/arith.py renew 30 15
tolerable stall 15 s
```

### 2.23 `herd`：定时任务整点惊群 vs 窗口散列峰值

$$R_{\text{herd}} = \frac{N}{1\text{ s}}, \qquad R_{\text{spread}} = \frac{N}{W}, \qquad L_{\text{inflight}} = R_{\text{spread}} \cdot t_{\text{job}}$$

出处：[RT-14](./14-job-queues-cron-idempotency.md) 第 2 章确定性哈希散列算术。

适用条件：将 $`N`$ 个原本集中在整点 1 秒内触发的租户任务均匀散列到 $`W`$ 秒窗口内，单任务平均耗时 $`t_{\text{job}}`$ 秒。若多个大租户权重极端偏斜，需在散列之外叠加按租户限流。

```text
$ python3 tools/arith.py herd 100000 300 2
herd 100,000/s vs spread 333/s (x300), 667 in flight
```

### 2.24 `idemtable`：幂等表行数、数据量与唯一索引空间预算

$$\text{rows} = \text{TPS} \times 86400 \times D, \qquad V_{\text{data}} = \frac{\text{rows}\cdot B_{\text{row}}}{2^{30}}, \qquad V_{\text{idx}} = \frac{\text{rows}\cdot B_{\text{idx}}}{2^{30}}$$

出处：[RT-14](./14-job-queues-cron-idempotency.md) 第 3 章幂等存储规划。

适用条件：估算原始逻辑体积，不含 B-Tree 填充因子、MVCC 膨胀与 WAL 写入放大；数据库规划时通常按计算值留出 1.5–2 倍冗余，并按天分区以便直接 `DROP PARTITION` 回收。

```text
$ python3 tools/arith.py idemtable 5000 7 200 40
3,024,000,000 rows, data 563.3 GiB, unique index 112.7 GiB
```

### 2.25 `history`：轮询式 Durable 工作流事件历史膨胀与越限天数

$$E = 11 \cdot \frac{1440\,D}{I_{\min}} + 5, \qquad \text{step}_{\text{cross}} = \left\lceil \frac{51200 - 5}{11} \right\rceil$$

出处：Temporal 事件历史硬限额（51,200 事件 / 50 MiB）[[16]](https://docs.temporal.io/workflow-execution/event)；正文见 [RT-15](./15-durable-execution-workflows.md) 第 2 章。CLI 内置每步 11 条事件、固定头尾 5 条事件。

适用条件：未调用 `Continue-As-New` 的固定周期轮询工作流。若单步活动输入包含大体积载荷（如数百个预签名 URL），工作流会先撞上 50 MiB 体积上限，比按条数算出的天数更早被终止。

```text
$ python3 tools/arith.py history 5 30
95,045 events, count limit crossed at step 4,655 (day 16.2)
```

### 2.26 `skew`：滚动发布混跑期跨版本交互与单向不兼容失败占比

$$P_{\text{cross}} = 2p(1-p), \qquad P_{\text{v1}\leftarrow\text{v2}} = p(1-p)$$

出处：[RT-16](./16-schema-api-version-compatibility.md) 第 1 章二项均匀混跑算术。

适用条件：新版本 v2 占比为 $`p`$，请求或读写缓存/消息在 v1 与 v2 实例间均匀独立分布。若某类缓存键或热点用户被反复读取，实际失败占比会高于均摊值 $`p(1-p)`$。

```text
$ python3 tools/arith.py skew 0.5
cross-version 50.0%, v1-reads-v2 failures 25.0%
```

### 2.27 `skewbudget`：混跑期不兼容报错对月度错误预算的消耗

$$E = 60\,\lambda\,T_{\min}\,f, \qquad \text{share} = \frac{E}{(1-\text{SLO})\cdot \lambda \cdot 30 \cdot 86400}$$

出处：Google SRE Workbook 错误预算口径[[17]](https://sre.google/workbook/error-budget-policy/)；正文见 [RT-16](./16-schema-api-version-compatibility.md) 第 1 章。CLI 默认按 30 天 99.9% SLO 计算。

适用条件：故障持续 $`T_{\min}`$ 分钟且期间失败占比恒为 $`f`$。该式说明在半数混跑下暂停发布 60 分钟，单次前向不兼容就会烧掉超过三分之一的整月错误预算。

```text
$ python3 tools/arith.py skewbudget 2000 60 0.25
1,800,000 errors = 34.7% of a 30-day 99.9% budget
```

### 2.28 `shutdown`：优雅停机 `preStop`、串行时长与宽限期预算

$$T_{\text{pre}} = \lceil 1.2\,T_{\text{conv}} \rceil, \qquad T_{\text{ser}} = T_{\text{pre}} + T_{\text{drain}} + T_{\text{flush}}, \qquad T_{\text{grace}} = 5\left\lceil \frac{1.2\,T_{\text{ser}}}{5} \right\rceil$$

出处：Kubernetes Pod 终止生命周期[[18]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)；正文见 [RT-17](./17-graceful-shutdown-startup-probes.md) 第 1 章。

适用条件：应用本身为 PID 1 且正确响应 `SIGTERM`，`preStop` 期间监听端口保持开放接收尚未收敛完毕的流量。$`T_{\text{conv}}`$ 应取最慢转发方（kube-proxy、Ingress、Envoy 或客户端缓存）的 P99 收敛耗时。

```text
$ python3 tools/arith.py shutdown 10 5 3
preStop 12 s, serial 20.0 s, grace 25 s
```

![零中断停机串行 20 s，宽限期须留 20% 余量到 25 s](assets/22-runtime-arithmetic/fig-08.svg)

### 2.29 `envoy`：新副本慢启动相对权重系数

$$w(t) = \begin{cases} 1 & t \ge W \\ \max\!\big(0.10,\; (\max(t,1)/W)^{1/\text{aggression}}\big) & t < W \end{cases}$$

出处：Envoy Slow Start 配置模型；正文见 [RT-17](./17-graceful-shutdown-startup-probes.md) 第 3 章。CLI 默认 `aggression=1.0`、`min_weight=0.10`。

适用条件：集群里存在已过预热期的稳态旧副本作为权重分母。若用 `maxSurge=100%` 一次性替换全部副本，所有端点同时按同一系数爬坡，相对权重互相抵消，慢启动会完全失效。

```text
$ python3 tools/arith.py envoy 15 60
slow-start coefficient 0.25 (arrival lambda scaled by it)
$ python3 tools/arith.py envoy 30 60
slow-start coefficient 0.50 (arrival lambda scaled by it)
$ python3 tools/arith.py envoy 60 60
slow-start coefficient 1.00 (arrival lambda scaled by it)
```

### 2.30 `naiveclose`：收到 `SIGTERM` 立刻关监听时的请求损失估算

$$N_{\text{lost}} = \frac{\lambda_{\text{pod}} \cdot T_{\text{conv}}}{2}$$

出处：[RT-17](./17-graceful-shutdown-startup-probes.md) 第 1 章线性收敛三角形近似。

适用条件：Pod 收到 `SIGTERM` 瞬间关闭监听且未设 `preStop`，而前端转发方在 $`T_{\text{conv}}`$ 秒内将发往该 Pod 的流量从 $`\lambda_{\text{pod}}`$ 近似线性降到 0。

```text
$ python3 tools/arith.py naiveclose 200 10
~1000 requests lost per pod closed at SIGTERM
```

### 2.31 `startprobe`：`startupProbe` 的 `failureThreshold` 下界

$$\text{failureThreshold} = \left\lceil \frac{T_{\text{start,worst}} \cdot k}{T_{\text{period}}} \right\rceil$$

出处：Kubernetes 探针配置规范[[19]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)；正文见 [RT-17](./17-graceful-shutdown-startup-probes.md) 第 4 章。CLI 默认 `period=10 s`、`factor=1.5`。

适用条件：在冷节点拉镜、JIT 初始化或慢加载本地词表期间保护启动过程不被 `livenessProbe` 提前误杀。$`T_{\text{start,worst}}`$ 应取高负载节点上的最坏启动耗时而非空闲测试机均值。

```text
$ python3 tools/arith.py startprobe 90 10 1.5
failureThreshold 14 (period 10 s)
```

### 2.32 `configwindow`：热配置分批推送的全局撕裂窗口

$$T_{\text{rollout}} = N\cdot T_{\text{batch}} + T_{\text{prop}}, \qquad T_{\text{split}} = T_{\text{prop}} + \max(N-1,\,0)\cdot T_{\text{batch}}$$

出处：[RT-18](./18-runtime-config-reload-sdk-bloat.md) 第 1 章集群配置生效时间窗估算。

适用条件：集群 $`N`$ 个副本按每批 $`T_{\text{batch}}`$ 间隔滚动接收、单节点传播耗时 $`T_{\text{prop}}`$。凡两个强耦合字段在撕裂窗口内混用就会破坏不变量的，均需合并成原子版本快照或采用两阶段开关切换。

```text
$ python3 tools/arith.py configwindow 40 2 5
rollout 85 s, split-config window 83 s
```

### 2.33 `depbump`：单个无上界传递依赖回归的最大构建受影响面

$$N_{\text{broken}} = N_{\text{rebuilds}} \times D_{\text{per\_service}}$$

出处：[RT-18](./18-runtime-config-reload-sdk-bloat.md) 第 2 章依赖传递扇出上界估算。

适用条件：表达无 lockfile 且未设主/次版本上界时，一条基础库回归在新构建窗口内可波及的依赖引用上限；实际受损服务数取决于有多少服务直接或间接引用了该受影响包。

```text
$ python3 tools/arith.py depbump 200 50
worst case 10,000 broken builds from one unbounded dep
```

### 2.34 `dumpbudget`：全量堆转储的文件体积、STW 停顿与写盘耗时

$$V_{\text{file}} = 1.028\,H, \qquad T_{\text{stw}} = 0.54\,H, \qquad T_{\text{stw,gz}} = 3.29\,H, \qquad T_{\text{write}} = \frac{1024\,V_{\text{file}}}{250}$$

出处：Oracle `jcmd` 堆转储机制[[20]](https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html) 与 [RT-19](./19-online-leak-deadlock-profiling.md) 第 3 章实测基准斜率（明文 0.54 s/GiB、`-gz=1` 压缩 3.29 s/GiB、写速 250 MiB/s）。

适用条件：用于全量 `HeapDump` 行动前的量级估测，不同硬件磁盘吞吐与存活对象指针密度会让系数上下浮动；执行前仍应先将 Pod 摘流。

```text
$ python3 tools/arith.py dumpbudget 16
file 16.4 GiB, STW 8.6 s plain / 53 s -gz=1, write 67 s at 250 MiB/s
```

### 2.35 `tmpfsdump`：把堆转储写进容器内存盘的 cgroup 超限值

$$\Delta_{\text{over}} = \big(H + M_{\text{nonheap}} + 1.028\,H\big) - L_{\text{cgroup}}$$

出处：[RT-19](./19-online-leak-deadlock-profiling.md) 第 3 章与第 5.4 节 `tmpfs` 计入 cgroup 匿名/共享内存上限的算术。

适用条件：转储路径落在内存盘（如 `emptyDir.medium: Memory` 或 `/dev/shm`）且未限制转储大小时。只要输出超限值为正，容器就会在堆转储写完前被内核直接 OOMKilled，既丢现场又丢实例。

```text
$ python3 tools/arith.py tmpfsdump 16 20 2
file 16.4 GiB counted in-container; peak overshoots limit by 14.4 GiB (STW 8.6 s plain)
```

### 2.36 `fdestimate`：新增资源后的进程文件描述符总量

$$\text{FD}_{\text{total}} = \text{FD}_{\text{base}} + k_{\text{per\_topic}} \cdot N_{\text{new}}$$

出处：Wikimedia 2018-07-11 Kafka FD 耗尽复盘[[21]](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)；正文见 [RT-19](./19-online-leak-deadlock-profiling.md) 第 5.1 节。

适用条件：估算批量新增 topic、分区或下游连接池后进程打开句柄数是否逼近 `/proc/<pid>/limits` 的 `Max open files` 软硬上限。

```text
$ python3 tools/arith.py fdestimate 6 2086 15500
28,016 FDs open
```

### 2.37 `watchdog`：看门狗组级刹车允许退出与保底副本数

$$N_{\text{exit}} = \lfloor N \cdot f_{\text{brake}} \rfloor, \qquad N_{\text{kept}} = N - N_{\text{exit}}$$

出处：[RT-20](./20-service-degradation-self-healing.md) 第 1 章副本组级自愈护栏。

适用条件：多个副本同时遇到共模故障触发自检失败时，租约或协调层最多放行 $`N_{\text{exit}}`$ 个副本自杀重启，剩余 $`N_{\text{kept}}`$ 个只摘 Readiness 等待人工研判，避免看门狗把全集群重启空。

```text
$ python3 tools/arith.py watchdog 20 0.25
brake allows 5 exits, keeps 15 replicas
```

### 2.38 `cruelty`：连续超时触发硬件故障判定的窗口时长

$$T_{\text{verdict}} = N_{\text{timeouts}} \times T_{\text{each}}$$

出处：Windows Azure 2012-02-29 闰日故障复盘[[22]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)；正文见 [RT-20](./20-service-degradation-self-healing.md) 第 5.1 节。

适用条件：衡量自动服务修复在连续重试同一共模软件缺陷多少分钟后会误触发底层硬件隔离阈值（HI）；修复逻辑须把软件启动异常与宿主机硬件异常分流。

```text
$ python3 tools/arith.py cruelty 3 25
75 min to the HARDWARE fault verdict
```

### 2.39 `crashdelay`：kubelet `CrashLoopBackOff` 退避序列

$$d_1 = 0, \qquad d_k = \min\!\big(300,\; 10 \times 2^{k-2}\big)\text{ s} \quad (k \ge 2)$$

出处：Kubernetes Pod 生命周期与重启退避文档[[19]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)；正文见 [RT-20](./20-service-degradation-self-healing.md) 第 4 章。

适用条件：容器进程在重置窗口（默认运行满 10 分钟清零退避）之前反复异常退出。第 7 次重启起进入 300 s 封顶等待，与 Heroku 最长 320 min 崩溃冷却形成鲜明对照。

```text
$ python3 tools/arith.py crashdelay 8
restart delays [0, 10, 20, 40, 80, 160, 300, 300] s
```

![kubelet 崩溃退避在 10 s 到 300 s 间指数拉长，第 7 次封顶](assets/22-runtime-arithmetic/fig-09.svg)

## 第 3 章 · Runbook：上线前与故障评审参数核对清单

下面 12 条把 `tools/arith.py` 接入上线前评审与故障后参数校准，全部阈值均为起点建议。

- [ ] **1. JVM 容器堆边界核对**：代入容器 `MiB` 限额与峰值线程数跑 `python3 tools/arith.py jvmheap <limit> <threads>`；配置 `-Xmx` 超过输出值时下调堆或提高限额（2.1 节）。
- [ ] **2. Go GC 周期与软上限核对**：跑 `python3 tools/arith.py gogc <live> <roots> <alloc> <GOGC>` 与 `memlimit <limit> <nonheap>`；存活堆超过 `heap goal` 的 85% 或 GC 核数超过配额 25% 时先加内存或降分配（2.2、2.3 节）。
- [ ] **3. Node.js 与 Python 多进程内存核对**：Node 跑 `v8old <limit>` 对照 `--max-old-space-size`；Python `preload_app` 跑 `cow <shared> <private> <workers>`，核对 `gc_full` 最坏值不超容器限额（2.4、2.5 节）。
- [ ] **4. 线程池与无界队列评审**：用 `little <lambda> <W>` 核对池大小，用 `overflow` 与 `burst` 核算 5%–10% 短期超载时的队列填满与首超时时长；无界队列一律改有界（2.8、2.10、2.13 节）。
- [ ] **5. 单事件循环与多核锁上限核对**：异步服务跑 `pk <rate> <normal> <share> <block>`，均值等待放大超过 5 倍时将同步阻塞移出事件循环；多核压测后跑 `usl`，并发配置不超过拐点 $`N^*`$（2.11、2.12 节）。
- [ ] **6. HTTP/2 窗口与 DNS `ndots` 核对**：跨区高 RTT 流跑 `bdp` 与 `window`，默认 64 KiB 锁死吞吐时调大窗口；外部域名跑 `ndots`，放大达到 8 次时加尾点或调低 `ndots`（2.14–2.16 节）。
- [ ] **7. 载荷解压与正则安全评审**：跑 `bomb <wire> <ratio> <limit> <base>` 确保网关与应用层均设解压后硬上限；含嵌套量词的正则跑 `backtrack 30 10` 超过 1 s 时换 RE2 / Go `regexp`（2.17、2.18 节）。
- [ ] **8. Kafka 批大小与毒丸追平评审**：按退化后单条耗时跑 `poll <records> <s_per_rec> <interval>`，批处理时间大于间隔一半时下调 `max.poll.records`；跑 `poison` 验证追平余量（2.19、2.20 节）。
- [ ] **9. 任务租约、定时散列与幂等表容量**：跑 `lease` 使重投率低于 5% 或启用 `renew` 心跳；整点定时跑 `herd` 散列峰值；跑 `idemtable` 确认数据与唯一索引留足 2 倍冗余（2.21–2.24 节）。
- [ ] **10. 工作流续新与滚动混跑预算**：长周期轮询工作流跑 `history` 确定 `Continue-As-New` 步数（留足 51,200 事件余量）；破坏前向兼容的变更跑 `skewbudget`，预算消耗超 10% 时改扩展-迁移-收缩两阶段发布（2.25–2.27 节）。
- [ ] **11. 优雅停机与启动探针核对**：跑 `shutdown <converge> <drain> <flush>` 与 `startprobe <worst> 10 1.5`，确认 YAML 中的 `preStop`、`terminationGracePeriodSeconds` 与 `startupProbe.failureThreshold` 不低于输出值（2.28、2.31 节）。
- [ ] **12. 活体取证与看门狗刹车核对**：大堆转储前必跑 `dumpbudget` 与 `tmpfsdump`，超限为正时改写磁盘卷；自动重启看门狗跑 `watchdog` 确认保底副本数满足峰值可用性，并核对 `crashdelay` 退避节奏（2.34、2.35、2.37、2.39 节）。

## 延伸阅读

- 📎 [RT-21｜索引｜应用运行时 Runbook 总表与公开事故案例库](./21-runtime-runbook-index.md)：249 项六组 Runbook 总表、59 个公开案例编号清单与进程级排障决策树。
- 📎 [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)：`jvmheap` 的完整拆解与 LinkedIn/hsperfdata 案例。
- 📎 [RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)：`shutdown`、`envoy`、`naiveclose` 与 `startprobe` 的推导与实测。
- 📎 [SRE-28｜索引｜可靠性算术速查：七组公式、适用条件与复算脚本](https://zyaochen.github.io/sre-runbook/28-reliability-arithmetic/)：SLO 错误预算、串并联可用性与通用尾延迟算术。
- 📎 [SYS-22｜索引｜Linux 与容器系统算术速查](https://zyaochen.github.io/sre-system/22-system-arithmetic/)：CFS 配额、页表、PSI 与存储 IO 算术。
- 📎 [CTL-22｜索引｜控制工程算术速查：七组公式、适用条件与复算脚本](https://zyaochen.github.io/sre-control/22-control-arithmetic/)：跨服务重试预算、自适应限流、HPA 与金丝雀样本量算术。

## 参考文献

[1] Oracle. The java Command, Java SE 21 Tool Specifications (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)

[2] Go Team. A Guide to the Go Garbage Collector (2026) [https://go.dev/doc/gc-guide](https://go.dev/doc/gc-guide)

[3] Michael Knyszek. Proposal: Soft memory limit (2021) [https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md](https://github.com/golang/proposal/blob/master/design/48409-soft-memory-limit.md)

[4] Node.js / V8. deps/v8/src/heap/heap.cc (Node.js v26.x) (2026) [https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc)

[5] CPython. gh-75739: Add gc.freeze() to the gc module (copy-on-write and GC) (2017) [https://github.com/python/cpython/issues/75739](https://github.com/python/cpython/issues/75739)

[6] GNU C Library. malloc/arena.c source (2026) [https://github.com/bminor/glibc/blob/master/malloc/arena.c](https://github.com/bminor/glibc/blob/master/malloc/arena.c)

[7] Jason Evans et al. JEMALLOC(3), jemalloc 5.4.0 manual (2026) [https://jemalloc.net/jemalloc.3.html](https://jemalloc.net/jemalloc.3.html)

[8] Neil J. Gunther. How to Quantify Scalability: The Universal Scalability Law (USL) (2020) [https://www.perfdynamics.com/Manifesto/USLscalability.html](https://www.perfdynamics.com/Manifesto/USLscalability.html)

[9] Wikipedia. Pollaczek–Khinchine formula (2026) [https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)

[10] M. Thomson, C. Benfield (Eds.), IETF. RFC 9113: HTTP/2 (2022) [https://www.rfc-editor.org/rfc/rfc9113.html](https://www.rfc-editor.org/rfc/rfc9113.html)

[11] The Kubernetes Authors. DNS for Services and Pods (2026) [https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)

[12] David Fifield. A better zip bomb (2019) [https://www.bamsoftware.com/hacks/zipbomb/](https://www.bamsoftware.com/hacks/zipbomb/)

[13] Russ Cox. Regular Expression Matching Can Be Simple And Fast (2007) [https://swtch.com/~rsc/regexp/regexp1.html](https://swtch.com/~rsc/regexp/regexp1.html)

[14] Apache Kafka. Consumer Configs, Apache Kafka 4.4 Documentation (2026) [https://kafka.apache.org/44/configuration/consumer-configs/](https://kafka.apache.org/44/configuration/consumer-configs/)

[15] Amazon Web Services. Amazon SQS visibility timeout, Amazon SQS Developer Guide (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html)

[16] Temporal Technologies. Events and Event History, Temporal Docs (2026) [https://docs.temporal.io/workflow-execution/event](https://docs.temporal.io/workflow-execution/event)

[17] Google SRE. Example Error Budget Policy, The Site Reliability Workbook (2018) [https://sre.google/workbook/error-budget-policy/](https://sre.google/workbook/error-budget-policy/)

[18] Kubernetes Documentation. Pod Lifecycle: Termination of Pods (2026) [https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)

[19] Kubernetes. Liveness, Readiness, and Startup Probes (2026) [https://kubernetes.io/docs/concepts/workloads/pods/probes/](https://kubernetes.io/docs/concepts/workloads/pods/probes/)

[20] Oracle. The jcmd Command, Java SE 26 Tool Specifications (2026) [https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html](https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html)

[21] Wikimedia Foundation. Incidents/2018-07-11 kafka-eqiad, Wikitech (2018) [https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)

[22] Bill Laing. Summary of Windows Azure Service Disruption on Feb 29th, 2012, Microsoft Azure Blog (2012) [https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)

---

上一篇：[RT-21｜索引｜应用运行时 Runbook 总表与公开事故案例库](./21-runtime-runbook-index.md) · [目录](./README.md)
