# RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证

> 对已经在泄漏、卡死或接近句柄上限的线上进程取证时，取证动作本身会带来停顿和额外内存开销。操作顺序应先摘流，再按代价由低到高依次读计数、抓线程转储、做低开销采样，最后才考虑全量堆转储，并提前算清每一步的停顿、内存峰值和漏检概率。

## 核心结论

- **堆转储的停顿随存活对象量线性增长**：JDK 文档把 `GC.heap_dump` 的影响标为 High，并注明不加 `-all` 时会先请求一次 Full GC[[1]](https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html)。实测存活 2 GiB 时，不压缩转储让 VM 在安全点停了 1086 ms，加 `-gz=1` 后增至 6584 ms；按实测速率线性外推，64 GiB 满堆需停约 34.8 s，写出 65.8 GiB 文件。
- **V8 堆快照的内存代价可能远超文档里的两倍**：Node.js 文档写明生成快照需要约两倍于当时堆大小的内存，且为同步操作、会阻塞事件循环[[2]](https://nodejs.org/api/v8.html)。实测 heapUsed 748 MiB 的进程写快照时，RSS 峰值达 8740 MiB（heapUsed 的 11.7 倍），事件循环停顿 18.59 s。
- **句柄泄漏是慢变量，按斜率告警比按比例告警早**：打开的文件描述符（FD）数达到 `RLIMIT_NOFILE` 后，`open()` 等调用返回 `EMFILE`[[3]](https://man7.org/linux/man-pages/man2/getrlimit.2.html)。示意算例中软限制 65535、每分钟漏 20 个 socket，53.4 h 后耗尽；80% 比例告警在 42.4 h 才触发（剩余 10.9 h），若增速升至每分钟 2000 个，同一告警仅剩 6.6 min。
- **低开销剖析用漏检换 CPU**：JFR 开销低于 1%，可常开，但必须在泄漏发生时已处于录制状态[[4]](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)；Go CPU 剖析固定 100 Hz 采样[[5]](https://github.com/golang/go/blob/go1.26.1/src/runtime/pprof/pprof.go)。每 10 min 采 6 s 的策略平均仅占 0.01% CPU，但持续 60 s 的瞬态有 89% 概率落在窗口外。
- **最常见的失败是现场没有留下证据**：Wikimedia 2018 年 Kafka 事故里，`OutOfMemoryError` 未留下可分析堆转储，FD 上限调整前也未保留 FD 数量快照[[6]](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)；2014 年 CirrusSearch 事故中，堆满到 JVM 无法完成堆转储，团队尝试未果后只能重启[[7]](https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch)。

本篇在全书的「内存与回收」和「并发与过载」两个维度之间：RT-01 到 RT-07 讲堆、RSS、线程池与锁为什么会出问题，本篇讲问题已经发生、进程还活着的时候，用哪些手段拿到证据而不把进程弄死。取证顺序见下图，越往右停顿越长；RT-20 讲怎样把其中一部分做成自动化的「转储后重启」。

![先摘流保住现场，再按代价从低到高取证](assets/19-online-leak-deadlock-profiling/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 抓一份堆转储或堆快照会停多久、多占多少内存 | 安全点内写堆、快照图结构、转储文件落在哪里 | `jcmd GC.heap_dump`、`v8.writeHeapSnapshot()`、`python3 calc/19.py` |
| 第 2 章 | 常开的低开销剖析花多少 CPU、会漏掉什么 | 采样频率、占空比与泊松漏检 | JFR、`/debug/pprof`、py-spy、memray |
| 第 3 章 | 句柄什么时候耗尽、泄漏的是哪类句柄 | `RLIMIT_NOFILE`、FD 增长斜率 | `/proc/<pid>/fd`、`/proc/<pid>/limits`、`lsof` |
| 第 4 章 | 线程卡住时谁在等谁；发布后多出来的分配在哪里 | 等待环、锁持有链、差分剖析 | `jstack -l`、`goroutine?debug=2`、`pprof -diff_base` |
| 第 5 章 | 公开事故里证据是怎样丢失或被找到的 | FD 与堆同时耗尽、堆满无法转储、RSS 与运行时统计背离 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序取证 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 取证本身要停顿和占内存：先给每种手段定价

一份全量堆转储是诊断泄漏最直接的证据，也是对进程伤害最大的操作。它要冻结整个进程把所有存活对象写出来，写出来的文件还要找地方放。值班时先回答两个问题：进程要停多久，内存峰值会到多少。本篇用一条预算式把它们写在一起：

$$
M_{\text{peak}} = M_{\text{RSS}} + \Delta M_{\text{tool}} + F_{\text{tmpfs}} \le L_{\text{limit}},\qquad T_{\text{STW}} \approx r \cdot S_{\text{live}}
$$

$`M_{\text{RSS}}`$ 是取证前进程的常驻内存，$`\Delta M_{\text{tool}}`$ 是工具在进程内额外分配的内存，$`F_{\text{tmpfs}}`$ 是写到内存盘的文件大小（写普通磁盘时为 0），$`L_{\text{limit}}`$ 是容器内存上限。$`S_{\text{live}}`$ 是存活对象量，$`r`$ 是每 GiB 存活对象的停顿时间。`python3 calc/19.py` 里的 `dump_budget()` 按实测的 $`r`$ 外推不同堆大小，`tmpfs_oom()` 算内存盘的峰值，`node_snapshot_ratio()` 给出 V8 快照的 $`\Delta M_{\text{tool}}`$。后面各章和第 6 章的 Runbook 都回到这条式子上。

### 1.1 单位、口径与实测环境

本篇内存一律写 MiB 与 GiB（1 MiB = $`2^{20}`$ 字节）。Heap 指语言运行时管理的堆：JVM 的 Java 堆、V8 的 `heapUsed`、Go 的堆；RSS 是进程实际驻留在物理内存里的页；容器的 cgroup 统计还包括页缓存，cgroup v2 文档把用户态内存列为页缓存和匿名内存两类[[8]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。三者的差别在本篇会反复出现：堆转储量的是 Heap，OOMKilled 看的是 cgroup，而第 5 章的 Go 1.24 案例里 RSS 涨了、运行时统计没动。

停顿写作 STW（Stop-The-World），在 HotSpot 上指一次 VM 操作在安全点内的时长，即 `-Xlog:safepoint` 输出的 `At safepoint` 一项，不含操作之前那次 Full GC。实测值取 3 次运行的中位数，不是均值。

本篇的实测环境：Apple M4 Pro（14 核、48 GiB 内存），macOS 15.6.1，本地 SSD；OpenJDK 26.0.2（G1）、Node.js v26.7.0、Go 1.26.1。复测入口是 `python3 calc/19.py --measure`，它会生成指定大小的存活对象，分别做堆转储、写 V8 快照、开关 Go CPU 剖析，并每 20 ms 读一次 RSS 取峰值。笔记本上的数字只能当量级参考：Linux 容器里的磁盘、页缓存回写和 CPU 配额都不同，用在自己的服务上之前，在同规格的实例上重跑一遍。

### 1.2 HotSpot 堆转储：停顿在安全点里，压缩也在安全点里

`jcmd <pid> GC.heap_dump` 生成 HPROF 格式的堆转储。JDK 26 文档列出四个选项：`-all` 连不可达对象一起写，不加时先请求一次 Full GC；`-gz` 指定 gzip 压缩级别，1 最快；`-overwrite` 覆盖同名文件；`-parallel` 指定并行写的线程数，默认 1[[1]](https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html)。JDK 21 文档里 `GC.heap_dump` 还没有 `-parallel`[[9]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)，JDK 22 的文档里出现了这个选项[[10]](https://docs.oracle.com/en/java/javase/22/docs/specs/man/jcmd.html)。

JDK 26 源码注释把转储分成两段：第一段由 `VM_HeapDumper` 在安全点内执行，多个线程把堆数据直接写进多个文件；第二段由 `DumpMerger` 在安全点外把这些文件合并成一个完整的转储，每多一个并行写线程要多占几 MB 的内部内存[[11]](https://raw.githubusercontent.com/openjdk/jdk/jdk-26-ga/src/hotspot/share/services/heapDumper.cpp)。所以进程真正冻结的只是第一段。

实测用随机字节数组填满存活对象，这是 gzip 的最坏情况。结果如下（STW 为 3 次中位数）：

| 存活对象 | 不压缩 | `-parallel=4` | `-gz=1` | `-gz=1 -parallel=4` |
|---|---|---|---|---|
| 1 GiB | 520 ms | 249 ms | 3208 ms | 4013 ms |
| 2 GiB | 1086 ms | 992 ms | 6584 ms | 8371 ms |

![加 -gz=1 后 2 GiB 堆转储停顿从 1086 ms 拉到 6584 ms](assets/19-online-leak-deadlock-profiling/fig-02.svg)

四点读法：

- 不压缩时，2 GiB 的转储文件是 2106 MiB，是存活量的 1.028 倍；jcmd 报告的总耗时是 4.13 s，其中安全点内 1086 ms，其余时间进程照常运行。转储前的 Full GC 在 58–79 ms 之间。
- `-gz=1` 让停顿变成不压缩时的 6.1 倍，文件只小了 5%（2002 MiB）。这说明压缩发生在安全点之内（推断，依据是源码注释里第一段在安全点内直接写文件，以及压缩前后停顿的差距）。真实业务堆里字符串和对象头多，压缩率会好得多，但 CPU 时间同样花在停顿里。
- `-parallel=4` 在 1 GiB 时把停顿从 520 ms 降到 249 ms，2 GiB 时只从 1086 ms 降到 992 ms；与 `-gz=1` 一起用反而更慢。同一组参数在另一轮测量里，2 GiB 不压缩的中位数是 752 ms，轮次之间的波动与 `-parallel` 带来的差别同一量级，所以不能指望它把停顿缩短一半。
- 转储期间 RSS 只涨了一点：1 GiB 时从 1361 MiB 到峰值 1419 MiB（多 58 MiB），2 GiB 时从 2212 MiB 到 2326 MiB（多 114 MiB）。文件写进的是页缓存，不在进程 RSS 里；在 Linux 容器里，这部分页缓存会记到 cgroup 上（见 1.4 节）。

`-XX:+HeapDumpOnOutOfMemoryError` 是同一套机制在抛出 `OutOfMemoryError` 时自动执行，默认关闭，文件默认写到当前目录，名为 `java_pid<pid>.hprof`，路径用 `-XX:HeapDumpPath` 改[[12]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。它只在 JVM 自己抛出错误时触发；被内核 OOM Killer 终止的进程不会留下转储，这一点 RT-01 第 4 章已经讲过。

### 1.3 按存活量外推：4 GiB、16 GiB 与 64 GiB

`dump_budget()` 用 2 GiB 的实测速率外推：不压缩约 0.54 s/GiB，`-gz=1` 约 3.29 s/GiB，文件大小取存活量的 1.028 倍，写盘速度按 250 MiB/s（示意）。存活率按 100% 取上界，即满堆都是存活对象：

| 堆存活 | 文件 | STW 不压缩 | STW `-gz=1` | 写盘 | 写到内存盘的额外占用 |
|---|---|---|---|---|---|
| 4 GiB | 4.1 GiB | 2.2 s | 13 s | 17 s | 4.1 GiB |
| 16 GiB | 16.5 GiB | 8.7 s | 53 s | 67 s | 16.5 GiB |
| 64 GiB | 65.8 GiB | 34.8 s | 211 s | 270 s | 65.8 GiB |

![64 GiB 满堆转储要停 34.8 s，写出 65.8 GiB](assets/19-online-leak-deadlock-profiling/fig-03.svg)

线性外推是推断，依据是转储第一段要遍历并写出每个存活对象，工作量与存活量成正比；更大的堆在真实机器上还会碰到磁盘吞吐和缺页，实际停顿只会更长。这张表决定了取证顺序：16 GiB 的堆停 8.7 s，这段时间里在途请求全部挂起，负载均衡和健康检查看到的都是一个不响应的实例。所以全量转储放在最后一步，而且是在实例已经摘流之后做。

### 1.4 文件写到哪里：内存盘会把文件算进容器内存

转储文件的位置决定 $`F_{\text{tmpfs}}`$。Kubernetes 文档说明，kubelet 把 tmpfs 类型的 emptyDir 卷按容器内存使用量计算，不算作本地临时存储[[13]](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)。如果 `HeapDumpPath` 指向一个 `medium: Memory` 的 emptyDir，转储写出的每一个字节都叠加在进程原有的内存上。

`tmpfs_oom()` 的示意参数：堆 16 GiB 且全部存活，非堆 2 GiB，容器 limit 20 GiB。转储前占用 18 GiB，文件 16.5 GiB，写完时合计 34.5 GiB，超出 limit 14.5 GiB；实际上写到一半就会越过 limit，进程被终止，转储文件也随 Pod 的内存卷一起消失。第 5.4 节把这个场景展开。

写到磁盘卷时，文件经过页缓存。cgroup v2 把一块内存记在实例化它的 cgroup 上，直到这块内存被释放[[8]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，页缓存也不例外。页缓存可以回收，不会像 tmpfs 那样直接把容器推过 limit，但会抬高 `memory.current`，大文件写入期间可能触发回收（推断，依据是 cgroup v2 把页缓存也算进口径）。稳妥的做法是给转储准备一个独立的、容量大于堆的磁盘卷。

执行全量堆转储前，先做卷类型与可用空间预检，确认不是 `tmpfs` 且余量大于堆大小后再落盘：

```bash
# Pre-flight check: confirm target mount is real disk (not tmpfs) with enough free space
df -hT /var/dumps
jcmd <pid> GC.heap_info
# After draining traffic from the Pod, capture a live-object heap dump
jcmd <pid> GC.heap_dump /var/dumps/heap-<pid>.hprof
```

### 1.5 V8 堆快照：比 HotSpot 慢一个量级，内存更贵

Node.js 的 `v8.writeHeapSnapshot()` 文档写得很直接：生成快照需要约两倍于当时堆大小的内存，有被 OOM Killer 终止的风险；生成过程是同步的，阻塞事件循环的时间取决于堆大小[[2]](https://nodejs.org/api/v8.html)。命令行参数 `--heapsnapshot-near-heap-limit` 在堆接近上限时自动写快照，文档提醒快照同时消耗 V8 堆内和堆外的原生内存，堆越大消耗越多[[14]](https://nodejs.org/api/cli.html)；`--heapsnapshot-signal` 让进程收到指定信号时写快照，默认关闭[[14]](https://nodejs.org/api/cli.html)。

实测用大量小对象（每个对象带一个字符串和一个两元素数组）填满堆，结果如下，每档测 1 次：

| heapUsed | 快照前 RSS | 快照峰值 RSS | 峰值 / heapUsed | 增量 / heapUsed | 阻塞 | 快照文件 |
|---|---|---|---|---|---|---|
| 170 MiB | 250 MiB | 2766 MiB | 16.3 倍 | 14.8 倍 | 4.26 s | 289 MiB |
| 362 MiB | 485 MiB | 4820 MiB | 13.3 倍 | 12.0 倍 | 8.95 s | 630 MiB |
| 748 MiB | 851 MiB | 8740 MiB | 11.7 倍 | 10.5 倍 | 18.59 s | 1319 MiB |

![V8 堆快照把 RSS 推到 heapUsed 的 11.7–16.3 倍](assets/19-online-leak-deadlock-profiling/fig-04.svg)

实测的额外内存是 heapUsed 的 10.5–14.8 倍，远高于文档的两倍。快照要为每个对象和每条引用建一个图节点或边，小对象越多，图结构相对堆越大（推断，依据是文件大小也达到 heapUsed 的 1.7 倍，且倍数随对象平均大小变化）。以大对象为主的堆倍数会低一些。值班时的读法是：不要按文档的两倍预留，按自己服务实测的倍数预留；拿不到实测数据时，heapUsed 超过容器剩余内存的十分之一就先别在原实例上写快照。

阻塞时间约 25 s/GiB，是 HotSpot 不压缩转储的 40 多倍。对单线程事件循环来说，这 18.59 s 里没有任何请求能被处理。

Go 有类似的接口 `debug.WriteHeapDump`，文档写明它会暂停所有 goroutine 直到转储写完[[15]](https://pkg.go.dev/runtime/debug)；日常排查 Go 泄漏用的是第 2 章的堆剖面，很少用到它。

## 第 2 章 · 低开销采样：用 1% 的 CPU 能看到什么，漏掉什么

全量转储贵，所以日常靠采样。采样的成本低到可以常开，代价是统计上的漏检：采样窗口没覆盖到的瞬态看不到，占比太小的热点可能一个样本都没有。

### 2.1 JFR：常开才能抓到泄漏

JEP 328 给 JFR 定的目标是在 SPECjbb2015 上开箱即用时开销最多 1%，不开启时没有可测量的开销[[16]](https://openjdk.org/jeps/328)。JDK 21 的内存泄漏排查文档写明，JFR 开销低于 1%，设计上可以在生产常开；要用它查泄漏，泄漏发生时 JFR 必须正在运行[[4]](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)。泄漏排查用的是老对象采样事件，命令如下（导出与查看两步取自该文档[[4]](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)）：

```bash
# 启动或运行中开启录制（JFR.start 的影响级别为 Low）
jcmd <pid> JFR.start name=leak settings=profile
# 泄漏持续一段时间后导出，带上到 GC Root 的引用路径
jcmd <pid> JFR.dump name=leak filename=recording.jfr path-to-gc-roots=true
# 查看老对象样本：分配栈、对象年龄、到 GC Root 的路径
jfr print --events OldObjectSample recording.jfr
```

`JFR.start` 在 jcmd 文档里的影响级别是 Low；文档对保存 GC Root 路径这个选项的说明是，路径信息对查泄漏有用，但收集它很耗时，在 `JFR.dump` 时打开可能让应用短暂暂停，只在怀疑有泄漏时打开[[9]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)。与堆转储相比，JFR 给出的是被采样对象的分配栈和引用链，不是完整的对象图，但它不需要停顿几秒，也不需要放下一份与堆同样大的文件。

### 2.2 Go pprof：heap、allocs 与 100 Hz 的 CPU 剖析

Go 的 `runtime/pprof` 预定义了 `heap`、`allocs`、`goroutine`、`block`、`mutex` 等剖面。堆剖面报告的是最近一次完成的 GC 时的统计；`allocs` 剖面与 `heap` 相同，只是默认显示自程序启动以来的累计分配量 `alloc_space`[[17]](https://pkg.go.dev/runtime/pprof)。分配采样的粒度由 `runtime.MemProfileRate` 控制，默认 512 KiB，目标是平均每分配这么多字节记一次样本[[18]](https://pkg.go.dev/runtime)。

`net/http/pprof` 把这些剖面挂到 HTTP 上，两个参数在线上很有用：`seconds=N` 对 `allocs`、`heap`、`goroutine` 等剖面返回 N 秒内的增量；`gc=N` 在取堆剖面前先跑一次 GC[[19]](https://pkg.go.dev/net/http/pprof)。

```bash
# 60 s 内的分配增量，直接看这段时间是谁在分配
go tool pprof 'http://127.0.0.1:6060/debug/pprof/allocs?seconds=60'
# 先 GC 再取堆剖面，看存活对象
curl -s -o heap.pb.gz 'http://127.0.0.1:6060/debug/pprof/heap?gc=1'
```

CPU 剖析的采样频率写死在源码里：注释说 100 Hz 足够产生有用的数据，又不会拖慢系统，常量为 `hz = 100`[[5]](https://github.com/golang/go/blob/go1.26.1/src/runtime/pprof/pprof.go)。Go 的诊断文档说在生产上剖析是安全的，但有的剖面（例如 CPU）有开销，建议定期随机选一个副本来剖析[[20]](https://go.dev/doc/diagnostics)。实测一个纯 CPU 的 sha256 循环，开与不开 CPU 剖析各跑 9 次取中位数，两轮的差值是 -0.47% 和 +1.78%，在测量噪声之内。

### 2.3 Python 与 Node.js：进程外采样与启动时开关

py-spy 用 Rust 写成，不在被剖析的 Python 进程里运行，README 据此说它可以安全地用在生产代码上[[21]](https://github.com/benfred/py-spy)。两个线上要注意的点：它需要 `SYS_PTRACE` 能力读取目标进程的内存，Kubernetes 默认不给这个能力；默认会短暂暂停目标进程读取解释器状态，加 `--nonblocking` 可以完全不暂停，代价是偶尔采到不完整的栈[[21]](https://github.com/benfred/py-spy)。

memray 可以挂到运行中的进程上，但只能看到挂上之后的分配，之前分配的内存看不到；挂接通过 gdb 或 lldb 完成，同样需要 `CAP_SYS_PTRACE`，文档专门警告允许任意进程被跟踪是不安全的[[22]](https://bloomberg.github.io/memray/attach.html)。所以 memray 适合在已经摘流、确认还在泄漏的实例上挂一段时间，不适合指望它解释过去的增长。

Node.js 的 `--heap-prof` 在启动时打开 V8 的采样堆剖析器，退出前把剖面写到磁盘；`--heap-prof-interval` 指定平均采样间隔，默认 512 × 1024 字节[[14]](https://nodejs.org/api/cli.html)。它是启动参数，适合放在灰度副本上常开，与 1.5 节的全量快照相比不会阻塞事件循环几秒。

对 JVM 热点与原生代码做低开销采样时，可用 `async-profiler` 或 Linux `perf` 生成火焰图与栈排行：

```bash
# Sample JVM CPU and allocation hotspots for 30 s with async-profiler
asprof -e cpu -d 30 -f /tmp/cpu-flame.html <pid>
asprof -e alloc -d 30 -f /tmp/alloc-flame.html <pid>
# Sample native call stacks at 99 Hz via Linux perf and print top frames
perf record -F 99 -g -p <pid> -- sleep 30
perf report --stdio --no-children | head -n 40
```

### 2.4 占空比、开销与漏检的算术

把「1% 采样率」落到一个具体策略上：每 600 s 采一个 6 s 的窗口，占空比 $`d = w/T = 1\%`$。窗口开启时的开销取 JFR 和 Go 文档量级的 1%（示意），平均 CPU 开销是 $`d \times o`$ = 0.01%。`sampling_overhead_miss()` 计算这个策略会漏掉什么。

瞬态的命中概率：一个持续 $`e`$ 秒、在随机时刻出现的瞬态，与某个窗口有重叠的概率是

$$
p_{\text{hit}} = \min\!\left(1, \frac{e + w}{T}\right),\qquad P_{\text{全漏}} = (1 - p_{\text{hit}})^{N}
$$

$`N`$ 是同时出现该瞬态、且各自独立随机安排窗口的副本数。热点的漏检：一个占 CPU 比例为 $`s`$ 的函数在窗口内的样本数近似服从泊松分布，均值 $`\lambda = \text{hz} \times s \times w \times \text{cores}`$，一个样本都没有的概率是 $`e^{-\lambda}`$。分配采样同理，某个调用点累计分配 $`A`$ 字节、采样间隔为 $`R`$ 时，一次都没采到的概率是 $`e^{-A/R}`$（`heap_sample_miss()`）。

| 被测对象 | 单副本命中 | 单副本漏检 | 补救 |
|---|---|---|---|
| 60 s 瞬态 | 11% | 89% | 20 副本同时出现，全漏 9.7% |
| 300 s 瞬态 | 51% | 49% | 20 副本全漏 0.0% |
| 600 s 持续 | 100% | 0% | — |
| 占 1% CPU 的热点 | 期望 6.0 个样本 | 0.25% | — |
| 占 0.1% CPU 的热点 | 期望 0.6 个样本 | 54.88% | 合并 5 个窗口降到 5% 以下 |
| 累计分配 1 MiB 的调用点 | — | 13.5% | 累计 4 MiB 时 0.0% |

![1% 占空比剖析几乎不花 CPU，但 60 s 瞬态会漏掉 89%](assets/19-online-leak-deadlock-profiling/fig-06.svg)

三条结论。第一，泄漏是持续过程，任何占空比都迟早能采到；累计分配 0.5 MiB 的调用点漏检 36.8%，到 4 MiB 时已经是 0.0%。第二，瞬态卡顿靠单副本的周期采样抓不住，60 s 的瞬态单副本漏检 89%，靠 20 个副本同时出现才把全漏概率降到 9.7%，所以瞬态问题要用触发式采样：延迟或 CPU 越过阈值时立即开一个窗口。第三，比较发布前后的小热点时，单个窗口的样本数不够，`windows_needed()` 算出占 0.1% CPU 的热点要合并 5 个窗口，零样本概率才降到 5% 以下；4.4 节的差分剖析要用合并后的剖面。

## 第 3 章 · 句柄耗尽：FD 是慢变量，按斜率告警

FD 泄漏的曲线通常是一条直线，斜率很小，比例告警要等到很晚才触发。一旦到达上限，新连接、新文件、甚至写日志都会失败，故障面比内存泄漏更广。

### 3.1 上限从哪里来：RLIMIT_NOFILE 与运行时的自动调整

`getrlimit(2)` 对 `RLIMIT_NOFILE` 的定义是：比进程能打开的最大 FD 编号大 1 的值，`open`、`pipe`、`dup` 等调用试图超过这个上限时返回 `EMFILE`[[3]](https://man7.org/linux/man-pages/man2/getrlimit.2.html)；`open(2)` 对 `EMFILE` 的说明是进程打开的 FD 数达到了上限[[23]](https://man7.org/linux/man-pages/man2/open.2.html)。进程实际生效的软、硬限制在 `/proc/<pid>/limits` 的 `Max open files` 一行[[24]](https://man7.org/linux/man-pages/man5/proc_pid_limits.5.html)。

看这一行，不要看自己 shell 里的 `ulimit -n`，因为运行时会自己调整：Go 1.19 起，导入 `os` 包的程序启动时自动把软限制提到硬限制[[25]](https://go.dev/doc/go1.19)；HotSpot 默认也会把软限制设为硬限制，可用 `-XX:-MaxFDLimit` 关闭，macOS 上最多提到 10240[[12]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。同一个容器里，Go 或 Java 进程的有效上限可能是硬限制，而由 shell 拉起的 Python 子进程仍是软限制。

### 3.2 倒计时：比例告警与斜率告警

$$
t_{\text{exhaust}} = \frac{L - B}{r},\qquad t_{\text{alert}} = \frac{\alpha L - B}{r},\qquad \text{提前量} = \frac{(1-\alpha) L}{r}
$$

$`L`$ 是上限，$`B`$ 是正常运行时的基线 FD 数，$`r`$ 是每分钟净泄漏数，$`\alpha`$ 是比例告警线。`fd_countdown()` 的示意参数：软限制 65535，基线 1500，每分钟漏 20 个 socket，告警线取 80% 即 52428 个。

![每分钟漏 20 个 Socket，53.4 h 后 FD 耗尽](assets/19-online-leak-deadlock-profiling/fig-05.svg)

- 每分钟 20 个：每 6 小时净增 7200 个，3202 min（53.4 h）耗尽；80% 告警在 2546 min（42.4 h）触发，提前量 655.3 min（10.9 h）。
- 每分钟 2000 个（例如每个请求漏一个连接）：25 min（0.4 h）触发告警，32 min（0.5 h）耗尽，提前量只有 6.6 min（0.1 h）。
- 软限制 1024、基线 200，每分钟 20 个：41.2 min 耗尽，80% 告警的提前量 10.24 min。

比例告警的提前量只取决于 $`(1-\alpha)L/r`$，与泄漏开始了多久无关。慢泄漏时提前量很充裕，但告警要等 42.4 h 才响；快泄漏时告警几乎和故障同时到。斜率告警解决前一种：`fd_slope_alert()` 按 1 h 窗口算，每分钟漏 20 个对应 1 h 净增 1200 个。把「1 h 净增超过某个数且持续 3 个窗口」作为告警条件，在泄漏开始后几个小时内就能发现，与上限多大无关。快泄漏靠斜率告警也来不及，只能靠第 6 章的连接池上限和超时兜住。

### 3.3 漏的是什么：/proc/<pid>/fd 与 lsof

`/proc/<pid>/fd` 目录下每个打开的 FD 是一个以编号命名的符号链接，指向实际的文件；socket 显示为 `socket:[inode]` 的形式[[26]](https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html)。按链接目标的类型分组计数，就知道漏的是 socket、普通文件还是管道：

```bash
# 总数与上限
ls /proc/<pid>/fd | wc -l
grep 'Max open files' /proc/<pid>/limits
# 按类型分组：socket:[...]、pipe:[...]、anon_inode:[...] 或文件路径
ls -l /proc/<pid>/fd | awk '{print $NF}' | sed -E 's/:\[[0-9]+\]$//' | sort | uniq -c | sort -rn | head
# socket 的对端：按远端地址聚合，找出连到同一个下游的大量连接
lsof -nP -p <pid> -a -i | awk 'NR>1{print $9}' | sort | uniq -c | sort -rn | head
# 已删除但仍被打开的文件：磁盘空间不会释放
lsof -nP +L1 -p <pid>
```

`lsof` 的 `+L1` 选择链接数小于 1 的文件，即已经被删除、但仍被进程打开的文件[[27]](https://man7.org/linux/man-pages/man8/lsof.8.html)。临时文件泄漏常常同时表现为 FD 增长和磁盘空间不释放：`df` 显示磁盘快满，`du` 却找不到大文件。

一个实测的小例子：一个 Go 程序在本机回环上建了 40 个连接后一直不关闭，`lsof` 列出 82 条 IPv4 记录，即 40 个客户端连接、40 个服务端接受的连接和 2 个监听 socket。自己连自己的泄漏会成对出现，看到 FD 数是连接数的两倍时，先确认对端是不是同一个进程。

FD 数量要定期采集保存，不能只在出事时看一眼。第 5.1 节的 Kafka 事故里，复盘承认当时没有留下 FD 数量的快照，事后只能按比例推算。

## 第 4 章 · 死锁与卡死：在线程转储里找等待环，找不到环就找持有者

线程转储是代价最低的在线真实证据之一：jcmd 文档把 `Thread.print` 的影响级别标为 Medium，取决于线程数[[9]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)，实际停顿通常远小于堆转储。死锁和锁争用的等待关系都在里面，区别在于运行时有没有替你把环找出来。

### 4.1 Java：jstack 会直接报告等待环

`jstack` 连接到指定进程，打印所有线程的栈，并做死锁检测；在 Linux 上，Java 进程收到 QUIT 信号时也会把线程转储打印到标准输出，所以 `kill -QUIT <pid>` 是另一条路[[28]](https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html)。`jstack` 的手册页注明它是实验性、不受支持的工具[[29]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstack.html)，同样的内容可以用 `jcmd <pid> Thread.print -l` 取得，`-l` 会额外打印 `java.util.concurrent` 的锁[[9]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)。

实测构造一个最简单的环：线程 `refresh-1` 先进入 `synchronized (cacheLock)` 再请求 `ReentrantLock poolLock`，线程 `request-7` 顺序相反。在 OpenJDK 26.0.2 上执行 `jstack -l <pid>`，末尾输出（地址保留原样）：

```text
Found one Java-level deadlock:
=============================
"refresh-1":
  waiting for ownable synchronizer 0x0000000500015c90, (a java.util.concurrent.locks.ReentrantLock$NonfairSync),
  which is held by "request-7"

"request-7":
  waiting to lock monitor 0x0000600001f08540 (object 0x0000000500015ba8, a java.lang.Object),
  which is held by "refresh-1"

Java stack information for the threads listed above:
===================================================
"refresh-1":
	...
	at java.util.concurrent.locks.ReentrantLock.lock(java.base@26.0.2/ReentrantLock.java:323)
	at Dl.lambda$main$0(Dl.java:6)
	- locked <0x0000000500015ba8> (a java.lang.Object)
	...
"request-7":
	at Dl.lambda$main$1(Dl.java:7)
	- waiting to lock <0x0000000500015ba8> (a java.lang.Object)
	...
Found 1 deadlock.
```

![两把锁顺序相反，jstack 直接画出等待环](assets/19-online-leak-deadlock-profiling/fig-07.svg)

两种锁混用时，环仍然能被找出来：监视器锁显示为 `waiting to lock monitor`，`ReentrantLock` 显示为 `waiting for ownable synchronizer`，后者的持有者来自 `-l` 打印的 `Locked ownable synchronizers`。读转储时沿 `which is held by` 一路跟下去，回到起点即形成死锁环；若跟到状态为 `RUNNABLE` 的线程，则说明是持锁线程正在做慢操作，接着看其栈顶在等 I/O 还是做计算。死锁的形成条件和锁顺序的治理见 RT-07，本篇只讲读证据。

单份转储分不清「死锁」与「很慢」。间隔 5 s 连取 3 份，同一组线程始终停在同一行，才说明它们是真的不动。

### 4.2 Go：goroutine 转储里没有持有者

Go 的 `goroutine` 剖面用 `debug=2` 输出时，格式与程序因未恢复的 panic 退出时打印的栈相同[[17]](https://pkg.go.dev/runtime/pprof)。实测用两个全局 `sync.Mutex` 构造与 4.1 节同样的环，`/debug/pprof/goroutine?debug=2` 里的相关片段（源码路径已省略）：

```text
goroutine 3 [sync.Mutex.Lock]:
internal/sync.runtime_SemacquireMutex(0x0?, 0x0?, 0x0?)
internal/sync.(*Mutex).lockSlow(0x104dc7f80)
sync.(*Mutex).Lock(...)
main.refresh()
	main.go:16 +0xec
created by main.main in goroutine 1

goroutine 4 [sync.Mutex.Lock]:
internal/sync.runtime_SemacquireMutex(0x0?, 0x0?, 0x0?)
internal/sync.(*Mutex).lockSlow(0x104dc7f78)
sync.(*Mutex).Lock(...)
main.handle()
	main.go:17 +0xec
created by main.main in goroutine 1
```

转储只说明谁在等哪把锁，`lockSlow` 的参数是锁的地址：goroutine 3 在等 `...f80`，goroutine 4 在等 `...f78`。没有一行说明这两把锁被谁持有。要补上持有关系，只能回到源码：`main.go:16` 之前 `refresh()` 已经拿了哪把锁，`main.go:17` 之前 `handle()` 拿了哪把。线上的做法是把等待同一地址的 goroutine 分组计数，数量最多的那组锁就是瓶颈，再到代码里找所有对它加锁的路径。

两个 Go 特有的陷阱。其一，`os/signal` 文档写明 SIGQUIT 会让 Go 程序带着栈转储退出[[30]](https://pkg.go.dev/os/signal)，与 JVM 打印后继续运行不同；对 Go 服务发 `kill -QUIT` 能拿到全部栈，进程也就没了，适合放在 RT-20 讲的「转储后重启」流程里，不适合用来在线真实取证。其二，`mutex` 剖面在锁被释放（`Unlock`）时才记录争用[[17]](https://pkg.go.dev/runtime/pprof)，死锁的锁永远不会被释放，所以 `mutex` 剖面里看不到它们（推断，依据是文档对记录时机的说明）。Go 1.26 以实验形式加入的 `goroutineleak` 剖面靠 GC 可达性判断泄漏：goroutine 阻塞的并发原语从任何可运行的 goroutine 都不可达时才报告，发行说明也写了，经由全局变量可达的原语上的阻塞可能识别不出来[[31]](https://go.dev/doc/go1.26)。上面这种两把全局锁的死锁正属于这一类；它的用法与后续版本的状态见 RT-06。

Python 进程卡住时，`py-spy dump --pid <pid>` 打印每个线程当前的调用栈[[21]](https://github.com/benfred/py-spy)，不需要进程事先做任何准备；能看到线程停在哪个 `acquire()` 上，但同样看不到锁的持有者。

### 4.3 工具连不上的时候

转储工具本身也会失败。Wikimedia 2019 年 3 月 27 日的 Gerrit 故障中，服务在 18:39 停止响应。18:47 值班工程师用 `jstack` 取栈，收到 `Unable to open socket file: target process not responding or HotSpot VM not loaded`；改用 `-F` 后调试器挂上了，死锁检测却报 `Can't print deadlocks`。18:48 重启服务、18:51 恢复，期间 800 个请求返回 5xx。复盘待办包含补写取栈文档，并承认对根因的判断尚未确认[[32]](https://wikitech.wikimedia.org/wiki/Incidents/2019-03-27_gerrit)。

从这个案例能推出三条准备（推断：jstack 依赖 attach 机制，QUIT 信号不依赖）。第一，提前确认 `kill -QUIT` 的输出去向，容器里默认写进标准输出即容器日志。第二，把取栈命令和权限写进 Runbook，避免故障时翻聊天记录。第三，工具镜像缺少 `jcmd` 或 `py-spy` 时，用临时容器 `kubectl debug -it <pod> --image=<工具镜像> --target=<容器名>` 进入目标进程命名空间。临时容器自 v1.25 稳定，`--target` 依赖运行时支持[[33]](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/)，py-spy 和 memray 还需 2.3 节说的 ptrace 能力。

### 4.4 差分剖析：发布前后多出来的分配在哪里

泄漏常常在一次发布之后出现。把发布前后的剖面相减，比单独看新版本的火焰图更快找到新增的路径。火焰图由 Brendan Gregg 提出，他在 ACMQ 文章《The Flame Graph》（同时刊于 Communications of the ACM 第 59 卷第 6 期）里完整解释了这种可视化[[34]](https://www.brendangregg.com/flamegraphs.html)。差分火焰图用新剖面的形状画，红色表示增长、蓝色表示减少；`difffolded.pl -n` 把第一份剖面按第二份的总量归一化，避免负载不同导致整张图偏红或偏蓝；只在旧剖面里出现的路径在新剖面上看不到，要交换顺序并用 `--negate` 再画一张[[35]](https://www.brendangregg.com/blog/2014-11-09/differential-flame-graphs.html)。他举的场景是追查小于 5% 的细微回退。

pprof 内置了同样的操作：`-diff_base` 比较两份剖面，百分比相对基准剖面的总量；`-base` 用来从后取的累计剖面里减去先取的一份，例如 Go 的 block 剖面；`-normalize` 先把两份剖面的总量缩放到相同再相减[[36]](https://github.com/google/pprof/blob/main/doc/README.md)。

```bash
# 发布前后各取一份 60 s 的分配增量（按 2.4 节，小热点要合并多个窗口）
go tool pprof -proto 'http://old-replica:6060/debug/pprof/allocs?seconds=60' > old.pb.gz
go tool pprof -proto 'http://new-replica:6060/debug/pprof/allocs?seconds=60' > new.pb.gz
# 以旧版为基准看差值，按总量归一化
go tool pprof -diff_base=old.pb.gz -normalize -top new.pb.gz
# 同一进程的累计剖面：用 -base 减掉早先的一份
go tool pprof -base=heap_t0.pb.gz heap_t1.pb.gz
```

两份剖面的采集条件要对齐：同样的时长、同样的流量时段、同样的副本规格，否则差值里大半是负载差异。集群范围的常开剖析、符号化和存储在 OBS-14 里讲，本篇只用到它产出的两份剖面。

## 第 5 章 · 典型故障与公开事故：没留下的堆转储、耗尽的 FD 与看不见的 RSS

前两个案例来自同一个组织公开的事故复盘，共同点是故障时没能留下关键证据；第三个是运行时统计与 RSS 背离时，靠低开销手段一步步缩小范围；第四个是示意。

### 5.1 【公开事故】Wikimedia Kafka 2018：FD 与堆同时耗尽，没有堆转储

2018 年 7 月 11 日，Wikimedia 的 Kafka main-eqiad 集群故障[[6]](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)。一个开发环境的 ChangeProp 实例从生产 Kafka 读取样本事件，它缺少一个已有的缺陷修复。14:16 生产 ChangeProp 的一次配置部署让这个开发实例触发再均衡，误以为有新 topic 加入；由于缺陷，它订阅了全部 topic，并为每个 topic 自动创建重试 topic，陷入不断创建「重试的重试」topic 的循环。

复盘时间线（UTC）：14:37 Kafka 日志出现新 topic 创建；14:44 kafka1002 报 `java.io.IOException: Too many open files`；14:45 kafka1001 报 `java.lang.OutOfMemoryError: Java heap space`。14:47 kafka1001 也开始报 `Too many open files`，14:50 重启 kafka1001 和 kafka1002。15:22 第二次修改 open files 上限的配置生效，这时才看到 puppet 日志里 `LimitNOFILE` 是 65536，而且只应用到了 kafka1002；kafka1001 到 16:52 重启后才用上新上限。17:03 起把堆从 1G 调到 2G 并逐台重启，kafka1001 的最后一次 OOM 记录在 17:57。三台 broker 当天分别重启了 11、10、6 次。

复盘对 FD 的估算如下。kafka1001 稳态约 15500 个 FD（约 11000 个 socket、4200 个文件）。新增 2086 个 topic，每个 3 分区、每分区至少 3 个文件，复盘估约 12500 个，加基线为 28k+；socket 几乎全来自 ChangeProp，按 10000 : 460 = x : 2086 得到 x = 45300，合计 73300，超过 65k 上限。

![复盘估算 73300 个 FD，越过 65536 的上限](assets/19-online-leak-deadlock-profiling/fig-08.svg)

`kafka_fd_estimate()` 复算这几项：比例式的精确值是 45348，复盘取 45300；合计 73300 与复盘一致。有一处对不上：按字面「2086 × 3 分区 × 3 个文件」是 18774，不是 12500，12500 更接近 2086 × 6 = 12516。按 18774 计，合计是 79622，结论不变，只是越限更多。

这起事故与本篇直接相关的是证据。复盘写道，`OutOfMemoryError` 没有可以分析的堆转储，日志也说不清触发原因；调整 FD 上限时没有用 `lsof` 之类的工具留下 FD 数量的快照[[6]](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)。OOM 的原因最后是用事后实验推断的：在测试集群上逐个添加约 1500 个 topic，broker 堆使用增加 100–120 MB，生产 broker 的 1G 堆平时峰值已在 800 MB 以上。FD 的数字也是按比例推算的。整改项里有「为 Kafka 集群设置合适的 open files 上限」（T200177，已完成）和把堆调到 2G（已完成）。

用本篇的方法对照：两个资源同时耗尽时，FD 计数是最便宜的证据，按第 3 章每分钟采一次 `/proc/<pid>/fd` 的数量就足够事后还原曲线；堆这一侧，`-XX:+HeapDumpOnOutOfMemoryError` 加上一块容量大于堆的磁盘，第一次 OOM 时就能留下转储。1G 的堆按 1.3 节的速率不压缩转储约停 0.5 s，代价很小。

### 5.2 【公开事故】Wikimedia CirrusSearch 2014：堆满到连转储都做不出来

2014 年 10 月 27 日 12:26:43 UTC，Wikimedia 的 CirrusSearch 搜索在 Elasticsearch 一侧开始失败[[7]](https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch)。约 13:00 值班工程师判断原因是 Java 堆使用量出现巨大尖峰，JVM 释放不出足够的堆去做任何事，包括为分析而做的堆转储。13:47 搜索回退到旧的 lsearchd；14:54 在多次尝试获取堆转储未果后，团队放弃并重启了所有卡住的机器，Elasticsearch 立即恢复。约 17:00 集群以相同症状再次卡死，团队又花了时间尝试获取堆转储；约 18:00 修改 Elasticsearch 配置，让它在再次崩溃时留下可用的堆转储，然后重启。10 月 28 日 1:01 在集群稳定后重新全量启用 CirrusSearch。10 月 31 日 10:10 Elasticsearch 在堆完全占满的状态下再次失败，11:25 完全恢复。复盘说几天后的这次复发让团队了解到更多，结论是 Lucene 用 O(2^n) 的算法编译某些正则查询。整改项包括在 OOM 时转储堆（已完成）、临时禁用正则查询（已完成），以及为正则编译加熔断器。

这个案例说明了第 1 章的前提：在堆已满的进程上临时发起转储，成功率很低（推断：JVM 已腾不出堆空间，且不加 `-all` 需先做 Full GC）。复盘没有写 10 月 31 日是否拿到了堆转储，但整改的第一项就是在 OOM 时转储堆：自动转储要在第一次故障之前配好，第一次故障才会留下证据。正则回溯耗尽资源的机制见 RT-12。

### 5.3 【公开事件·审计报告】Go 1.24 升级后 RSS 增加约 20%，运行时统计看不出来

Datadog 工程博客 2025 年 7 月的文章记录了一次升级调查[[37]](https://www.datadoghq.com/blog/engineering/go-memory-regression/)。一个数据处理服务升级到 Go 1.24 后，多个环境里内存使用增加约 20%，团队暂停了发布；在预发环境做二分，指向 Go 1.24 升级本身。问题在于，增加的内存没有出现在 Go 运行时的指标和存活堆剖面里，从运行时的角度看服务并没有多用内存。

他们转向 `/proc/[pid]/smaps` 逐个映射区域对照：Go 1.24 进程的 Go 堆映射区 RSS 与虚拟大小几乎相等，而 Go 1.23 下同一区域的 RSS 比虚拟大小低约 300 MiB，其他区域没有变化。结合存活堆剖面（缓冲 channel 约占 50%、map 约占 20%）构造复现，发现包含指针的大对象（超过 32 KiB）在 Go 1.24 下 RSS 明显更高。Go 社区成员用复现程序二分到 `mallocgc` 的重构，并提交了 Go 仓库的 issue #72991，标题是「runtime: RSS seems to have increased in Go 1.24 while the runtime accounting has not」[[38]](https://github.com/golang/go/issues/72991)。原因是重构丢掉了一项优化：从操作系统新拿到的内存本来就是清零的，旧版本对这类大指针对象不再重复清零，1.24 无条件清零，把原本未提交的虚拟内存页变成了常驻页。文章说修复会进入 Go 1.25，向 1.24 的回移植在 issue #73800 跟踪。

对照本篇的预算式：运行时堆统计与 RSS 是两个口径，当 RSS 增长而堆剖面不动时，堆转储和堆剖面都给不出答案，下一步是 `smaps` 按映射区域拆 RSS，确认增长落在哪一段。整个过程没有用到任何全量转储。

### 5.4 【示意】把 16 GiB 的堆转储写进内存盘，容器在转储途中被终止

以下为按机制构造的示意场景，数字为算例。

一个 Java 服务运行在 limit 20 GiB 的容器里，堆 16 GiB，非堆约 2 GiB。为了「转储快」，团队把 `-XX:HeapDumpPath` 指向一个 `medium: Memory` 的 emptyDir。某天服务出现泄漏，堆被存活对象占满，抛出 `OutOfMemoryError`，JVM 开始自动转储。

![转储写进内存盘，18 GiB 的容器冲到 34.5 GiB](assets/19-online-leak-deadlock-profiling/fig-09.svg)

按 `tmpfs_oom()`：转储前容器占用 18 GiB，转储文件 16.5 GiB 全部计入容器内存[[13]](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)，写完时需要 34.5 GiB，超出 limit 14.5 GiB。实际在文件写到约 2 GiB 时容器就碰到 limit，进程被内核终止；内存卷随 Pod 重建被清空，转储没有留下来。按 1.3 节，这次转储即使写到磁盘，也要在安全点内停约 8.7 s。

修复分三步：转储目录换成容量大于堆的磁盘卷；第一次 OOM 自动转储之后，用第 1.3 节的停顿估算决定是否保留自动转储，16 GiB 的堆停约 8.7 s 是可以接受的，因为进程已经抛出 OOM；平时排查泄漏改用第 2 章的 JFR 老对象采样，只在摘流后的实例上手工转储。

## 第 6 章 · Runbook：线上泄漏、句柄耗尽与死锁的在线真实取证

- [ ] **先摘流再取证**：`kubectl label pod <pod> app=<app>-debug --overwrite`（标签名按本服务的 Service 与 ReplicaSet 选择器替换）；Pod 脱离 Service 和 ReplicaSet 后控制器会自动补一个新副本[[39]](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)。摘流后该 Pod 的 liveness 探针仍会运行，取证期间单次停顿超过探针容忍时间时，先放宽或移除探针，取证结束后删除这个 Pod。
- [ ] **确认有效的 FD 上限**：`grep 'Max open files' /proc/<pid>/limits`；软限制低于 65535（示意阈值）且进程是 Python 或经 shell 拉起的子进程时，按第 3.1 节检查启动方式，Go 1.19+ 与 HotSpot 默认已提到硬限制。
- [ ] **FD 斜率告警**：每分钟采一次 `ls /proc/<pid>/fd | wc -l` 并保存；1 h 净增超过 1200 个（示意阈值，对应每分钟 20 个）且连续 3 个窗口，则按 3.3 节分组定位；已用超过上限的 80% 时，先扩容或重启一个副本保住服务，留一个实例取证。
- [ ] **分清漏的是什么**：运行 `ls -l /proc/<pid>/fd | awk '{print $NF}' | sed -E 's/:\[[0-9]+\]$//' | sort | uniq -c | sort -rn | head`。socket 占多数时用 `lsof -nP -p <pid> -a -i` 按远端地址聚合；`lsof -nP +L1 -p <pid>` 有输出且 `df` 与 `du` 相差超过 10%（示意阈值），则是已删除未关闭的临时文件。
- [ ] **线程转储，连取 3 份**：Java 用 `jcmd <pid> Thread.print -l`，间隔 5 s 取 3 次；出现 `Found ... deadlock` 则按环找加锁顺序；同一组线程 3 次都停在同一行但没有环，则找 `which is held by` 指向的持锁线程在做什么。
- [ ] **jstack 连不上**：报 `Unable to open socket file` 时，改用 `kill -QUIT <pid>`，到容器标准输出里取转储；仍无输出，说明 JVM 已无法响应信号，按 RT-20 的流程留下 core 或日志后重启。
- [ ] **Go 卡死**：先抓栈 `curl -s 'http://127.0.0.1:6060/debug/pprof/goroutine?debug=2' > g.txt`。按 `lockSlow(0x...)` 地址分组计数，同一地址等待的 goroutine 超过 100 个（示意阈值）则回源码查该锁的所有加锁路径；不要对 Go 进程发 SIGQUIT，它会退出。
- [ ] **Go 泄漏**：`go tool pprof 'http://127.0.0.1:6060/debug/pprof/allocs?seconds=60'` 看增量分配，`heap?gc=1` 看存活对象；RSS 持续增长而 `inuse_space` 不涨，则按 5.3 节读 `/proc/<pid>/smaps` 拆分映射区域。
- [ ] **Java 泄漏先用 JFR**：执行 `jcmd <pid> JFR.start name=leak settings=profile`，泄漏持续 30 min 以上后 `JFR.dump ... path-to-gc-roots=true`。再用 `jfr print --events OldObjectSample` 查看样本；JFR 能指出分配栈和引用链时，不做全量转储。
- [ ] **全量堆转储前算预算**：把存活量代入 `python3 calc/19.py` 的 `dump_budget()`；不压缩 STW 超过 5 s（示意阈值）或文件超过目标磁盘剩余空间的 80%，则只在已摘流的实例上做；不加 `-gz`，压缩放到转储完成之后；目录不在 tmpfs 上，按 `tmpfs_oom()` 核对。
- [ ] **Node.js 堆快照前算内存**：`node -p` 之外，用服务自身的 `process.memoryUsage()` 读 heapUsed；heapUsed 乘以 12（本篇实测的增量倍数，示意）超过容器剩余内存，则不在原实例上写快照，改在灰度副本上用 `--heap-prof` 做采样剖析。
- [ ] **发布后的回退**：发布前后各取一份同时长的 `allocs` 或 CPU 剖面，`go tool pprof -diff_base=old.pb.gz -normalize -top new.pb.gz`；占比小于 1% 的差异，按 2.4 节合并至少 5 个窗口再下结论。
- [ ] **事先配置 OOM 自动转储**：确认启动参数含 `-XX:+HeapDumpOnOutOfMemoryError -XX:HeapDumpPath=<磁盘卷>`；卷容量小于堆上限的 1.1 倍时扩大，转储文件约为存活量的 1.028 倍。

## 延伸阅读

- 本书上一篇：[RT-18｜韧性与诊断｜热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md)，日志阻塞业务线程时线程转储的样子。
- 本书下一篇：[RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md)，把本篇的取证动作接进自动转储与安全重启。
- 本书：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，OOMKilled 与 `OutOfMemoryError` 的分诊、NMT 与 `memory.current` 的对照。
- 本书：[RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md)，Heap 与 RSS 在 Python 与 V8 上的差别。
- 本书：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，goroutine 泄漏与 `goroutineleak` 剖面。
- 本书：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md)，死锁的形成条件与锁顺序治理。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：集群级常开剖析平台、差分火焰图与开销证明。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：RSS、缺页与 OOM Killer 的内核侧机制。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：`memory.current` 中的页缓存与回收。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)：WorkingSet 口径与容器 OOM 归因。

## 参考文献

[1] Oracle. The jcmd Command, Java SE 26 Tool Specifications (2026) [https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html](https://docs.oracle.com/en/java/javase/26/docs/specs/man/jcmd.html)

[2] Node.js. V8, Node.js Documentation (2026) [https://nodejs.org/api/v8.html](https://nodejs.org/api/v8.html)

[3] Linux man-pages project. getrlimit(2), Linux manual page (2026) [https://man7.org/linux/man-pages/man2/getrlimit.2.html](https://man7.org/linux/man-pages/man2/getrlimit.2.html)

[4] Oracle. Troubleshoot Memory Leaks, Java SE 21 Troubleshooting Guide (2023) [https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)

[5] The Go Authors. src/runtime/pprof/pprof.go, Go go1.26.1 (2026) [https://github.com/golang/go/blob/go1.26.1/src/runtime/pprof/pprof.go](https://github.com/golang/go/blob/go1.26.1/src/runtime/pprof/pprof.go)

[6] Wikimedia Foundation. Incidents/2018-07-11 kafka-eqiad, Wikitech (2018) [https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)

[7] Wikimedia Foundation. Incidents/20141027-CirrusSearch, Wikitech (2014) [https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch](https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch)

[8] The Linux Kernel Documentation. Control Group v2 (2026) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[9] Oracle. The jcmd Command, Java SE 21 Tool Specifications (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)

[10] Oracle. The jcmd Command, Java SE 22 Tool Specifications (2024) [https://docs.oracle.com/en/java/javase/22/docs/specs/man/jcmd.html](https://docs.oracle.com/en/java/javase/22/docs/specs/man/jcmd.html)

[11] OpenJDK. heapDumper.cpp source, jdk-26-ga (2026) [https://raw.githubusercontent.com/openjdk/jdk/jdk-26-ga/src/hotspot/share/services/heapDumper.cpp](https://raw.githubusercontent.com/openjdk/jdk/jdk-26-ga/src/hotspot/share/services/heapDumper.cpp)

[12] Oracle. The java Command, Java SE 21 Tool Specifications (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)

[13] Kubernetes. Local ephemeral storage (2026) [https://kubernetes.io/docs/concepts/storage/ephemeral-storage/](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)

[14] Node.js. Command-line API, Node.js Documentation (2026) [https://nodejs.org/api/cli.html](https://nodejs.org/api/cli.html)

[15] The Go Authors. Package runtime/debug (2026) [https://pkg.go.dev/runtime/debug](https://pkg.go.dev/runtime/debug)

[16] Markus Grönlund, Erik Gahlin. JEP 328: Flight Recorder (2018) [https://openjdk.org/jeps/328](https://openjdk.org/jeps/328)

[17] The Go Authors. Package runtime/pprof (2026) [https://pkg.go.dev/runtime/pprof](https://pkg.go.dev/runtime/pprof)

[18] The Go Authors. Package runtime (2026) [https://pkg.go.dev/runtime](https://pkg.go.dev/runtime)

[19] The Go Authors. Package net/http/pprof (2026) [https://pkg.go.dev/net/http/pprof](https://pkg.go.dev/net/http/pprof)

[20] The Go Authors. Diagnostics (2026) [https://go.dev/doc/diagnostics](https://go.dev/doc/diagnostics)

[21] Ben Frederickson. py-spy: Sampling profiler for Python programs (2026) [https://github.com/benfred/py-spy](https://github.com/benfred/py-spy)

[22] Bloomberg. Attaching to a running process, memray documentation (2026) [https://bloomberg.github.io/memray/attach.html](https://bloomberg.github.io/memray/attach.html)

[23] Linux man-pages project. open(2), Linux manual page (2026) [https://man7.org/linux/man-pages/man2/open.2.html](https://man7.org/linux/man-pages/man2/open.2.html)

[24] Linux man-pages project. proc_pid_limits(5), Linux manual page (2026) [https://man7.org/linux/man-pages/man5/proc_pid_limits.5.html](https://man7.org/linux/man-pages/man5/proc_pid_limits.5.html)

[25] The Go Authors. Go 1.19 Release Notes (2022) [https://go.dev/doc/go1.19](https://go.dev/doc/go1.19)

[26] Linux man-pages project. proc_pid_fd(5), Linux manual page (2026) [https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html](https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html)

[27] lsof authors. lsof(8), Linux manual page (2026) [https://man7.org/linux/man-pages/man8/lsof.8.html](https://man7.org/linux/man-pages/man8/lsof.8.html)

[28] Oracle. Diagnostic Tools, Java SE 21 Troubleshooting Guide (2023) [https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html](https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html)

[29] Oracle. The jstack Command, Java SE 21 Tool Specifications (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstack.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstack.html)

[30] The Go Authors. Package os/signal (2026) [https://pkg.go.dev/os/signal](https://pkg.go.dev/os/signal)

[31] The Go Authors. Go 1.26 Release Notes (2026) [https://go.dev/doc/go1.26](https://go.dev/doc/go1.26)

[32] Wikimedia Foundation. Incidents/2019-03-27 gerrit, Wikitech (2019) [https://wikitech.wikimedia.org/wiki/Incidents/2019-03-27_gerrit](https://wikitech.wikimedia.org/wiki/Incidents/2019-03-27_gerrit)

[33] Kubernetes. Debug Running Pods (2026) [https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/)

[34] Brendan Gregg. Flame Graphs (2011) [https://www.brendangregg.com/flamegraphs.html](https://www.brendangregg.com/flamegraphs.html)

[35] Brendan Gregg. Differential Flame Graphs (2014) [https://www.brendangregg.com/blog/2014-11-09/differential-flame-graphs.html](https://www.brendangregg.com/blog/2014-11-09/differential-flame-graphs.html)

[36] Google. pprof README, google/pprof (2026) [https://github.com/google/pprof/blob/main/doc/README.md](https://github.com/google/pprof/blob/main/doc/README.md)

[37] Nayef Ghattas. How we tracked down a Go 1.24 memory regression across hundreds of pods, Datadog Engineering (2025) [https://www.datadoghq.com/blog/engineering/go-memory-regression/](https://www.datadoghq.com/blog/engineering/go-memory-regression/)

[38] golang/go. Issue #72991: runtime: RSS seems to have increased in Go 1.24 while the runtime accounting has not (2025) [https://github.com/golang/go/issues/72991](https://github.com/golang/go/issues/72991)

[39] Kubernetes. ReplicaSet (2026) [https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)

---

上一篇：[RT-18｜韧性与诊断｜热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md) · [目录](./README.md) · 下一篇：[RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md)
