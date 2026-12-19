# RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐

> 容器里的 JVM 同时受三条边界约束：堆与非堆的满额合计落在 cgroup limit 之内，并发回收所需的堆余量和 CPU 落在配额之内，安全点停顿装进下游的 P99 预算。
> 本文拆解堆只用一半却被 OOMKilled（137）、ZGC 亚毫秒停顿下的 Allocation Stall、写日志把 0.12 s GC 拖成 1.59 s 停顿，以及均值不动而 P99 越过 SLA 四类现场，给出可复算的边界算术与排查清单。

## 核心结论

- **堆上限只占 limit 的一半左右**：4 GiB 容器扣掉 250 个线程栈、Metaspace、CodeCache、直接内存、其他 Native 与 10% 预留（均为示意预算）后，堆上限约 2109 MiB，占 limit 的 51.5%。JDK 默认的 `MaxRAMPercentage` 是 25%[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，不少容器镜像把它调到 50% 或 80%[[2]](https://developers.redhat.com/articles/2023/03/07/overhauling-memory-tuning-openjdk-containers-updates)；在同样的非堆预算下，90% 的满额合计会超出 limit 1215 MiB。
- **直接内存的默认上限等于最大堆**：不设 `-XX:MaxDirectMemorySize` 时，NIO 直接缓冲区的上限取 `Runtime.getRuntime().maxMemory()`[[3]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/jdk/internal/misc/VM.java)，`-Xmx` 设为 limit 的 90% 时，堆与直接内存的上限之和是 limit 的 1.8 倍。
- **ZGC 用余量和 CPU 换停顿**：分代 ZGC 的设计目标是停顿不超过 1 ms[[4]](https://openjdk.org/jeps/439)，代价是堆里要留出余量，让回收进行期间的分配有处可放，余量大小取决于分配速率与存活集[[5]](https://docs.oracle.com/en/java/javase/24/gctuning/z-garbage-collector.html)；示意算例中并发标记线程从 2 个减到 1 个，不发生分配停顿的临界堆从 3.3 GiB 升到 5.1 GiB。
- **安全点停顿按最慢的线程计时**：长时间到达安全点（TTSP）由缺页、CPU 超卖和长时间运行的计数循环引起[[6]](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html)；示意算例里每秒 1.2 次、每次 20 ms 的 Young GC，TTSP 从 0.5 ms 拉到 30 ms 时，P99 从 42.2 ms 升到 71.7 ms，越过 50 ms 的 SLA。
- **停顿不全是 GC 本身**：LinkedIn 2016 年的复盘里，一次 Young GC 只用了 0.12 s，JVM 在停顿内写 GC 日志的 `write()` 被后台 I/O 阻塞 1.47 s，应用停顿共 1.59 s[[7]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)。

本篇是全书「内存与回收」维度的起点：先把一个运行时进程的内存拆成能逐项对照 cgroup 的组成部分，再把 GC 的停顿与并发 CPU 换算成延迟分位数和配额。后面 RT-02 用同样的方法处理 Go 的 `GOGC` 与 `GOMEMLIMIT`，RT-04 接着讲本篇 NMT 看不到的那部分原生内存。

![一个 JVM 同时撞三条边界：内存、CPU 与停顿](assets/01-jvm-memory-gc-sre/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 4 GiB 容器里 `-Xmx` 设多大不会被 OOMKilled | 堆、非堆与 cgroup limit 的满额合计 | NMT、`memory.current`、`python3 calc/01.py` |
| 第 2 章 | G1 与 ZGC 各在什么条件下出现长停顿或分配停顿 | Region 与疏散失败；并发回收的余量与 CPU 模型 | `-Xlog:gc*`、GC 日志中的 Full GC 与 Allocation Stall |
| 第 3 章 | 一次 20 ms 的 GC 为什么让 P99 超 SLA | TTSP、停顿与分位数的叠加、扇出放大 | `-Xlog:safepoint`、HdrHistogram |
| 第 4 章 | 重启或卡顿时先查什么、参数怎样与容器对齐 | 三类症状分诊；JVM 口径与 cgroup 口径对照 | `jcmd`、`-XshowSettings:system`、kubelet 状态 |
| 第 5 章 | 公开事故里停顿和内存问题是怎样发生的 | GC 日志阻塞、hsperfdata 写回、旧 JDK 误判 cgroup v2 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 堆只是 Java 进程内存的一部分：在 4 GiB 容器里拆出安全的 -Xmx

容器被 OOMKilled 时，堆往往并没有用满。cgroup 计量的是整个进程的内存，堆之外的线程栈、类元数据、JIT 代码、直接缓冲区和 GC 自己的数据结构都算在里面，而这些部分里有两项在 JDK 默认配置下没有独立上限。

### 1.1 单位与口径：MiB、committed 与 memory.current

先统一单位。本篇内存一律写 MiB 与 GiB（1 MiB = 1024 × 1024 字节）。JVM 参数里的 `k`、`m`、`g` 后缀按 1024 进位，`java` 命令文档用 `-Xmx83886080`、`-Xmx81920k`、`-Xmx80m` 三种写法表示同一个 80 MB 上限[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，所以 JVM 文档里的 MB 就是 MiB。Kubernetes 的内存数量两种后缀都支持，`M` 是十进制，`Mi` 是二进制，文档举的例子是 129M 与 123Mi 大致相等[[8]](https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/)；`limits.memory: 4Gi` 是 4096 MiB，写成 4G 只有 3814.7 MiB，两者相差 281.3 MiB，在下面的算例里足以改变结论。

再统一口径。Heap 指 Java 堆，由 `-Xmx` 或 `MaxRAMPercentage` 限定。RSS 是进程实际驻留在物理内存里的页。cgroup 的 `memory.current` 还包含该 cgroup 产生的页缓存，详见 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)。kubelet 判断驱逐时用的 WorkingSet 则是另一种扣减口径，见 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)。本篇只关心一件事：JVM 的哪些内存会变成 cgroup 里的匿名页。

JVM 区分 reserved 与 committed 两种量。Oracle 的诊断工具文档说明，只有 committed 的内存才真正被使用，例如用 `-Xms100m -Xmx1000m` 启动时 JVM 会为堆保留 1000 MB 的地址空间[[9]](https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html)。reserved 只是地址空间，committed 的页被写入后才会出现在 RSS 里。所以 NMT 报告里 reserved 很大不说明问题，需要盯的是 committed 的增长。

### 1.2 七块内存与它们的默认上限

一个 HotSpot 进程的内存可以拆成七块，表里的默认值都来自 JDK 21 的 `java` 命令文档或源码：

| 组成 | 由谁限定 | JDK 21 默认 | 满额时的特点 |
|---|---|---|---|
| Java 堆 | `-Xmx` / `MaxRAMPercentage` | 可用内存的 25%[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html) | 用满后抛 `Java heap space`[[10]](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html) |
| 线程栈 | `-Xss`，按线程数线性增长 | Linux/x64 每线程 1024 KB[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html) | 线程越多越大，按需提交 |
| Metaspace | `-XX:MaxMetaspaceSize` | 不设上限[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html) | 类加载泄漏时一直长 |
| CodeCache | `-XX:ReservedCodeCacheSize` | 最大 240 MB（分层编译开启时）[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html) | JIT 编译的代码，到上限后不再增长 |
| 直接内存 | `-XX:MaxDirectMemorySize` | 未设置时等于最大堆[[3]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/jdk/internal/misc/VM.java) | 用满后抛 `direct buffer memory`[[11]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java) |
| GC 元数据 | 随收集器与堆大小变化 | 无单独参数 | 记忆集、标记位图等 |
| 其他 Native | 无统一参数 | 无 | JNI、压缩库、malloc 碎片，NMT 不跟踪第三方原生代码[[12]](https://docs.oracle.com/en/java/javase/21/vm/native-memory-tracking.html) |

最后两块最难估。GC 元数据的比例随收集器和堆大小变化很大：Oracle 文档里的 NMT 样例中，约 254.0 MiB 已提交的堆对应约 51.6 MiB 的 GC 内存，占堆的 20.3%[[9]](https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html)。同一个样例里 24 个线程的栈 reserved 共 24576 KB、committed 只有 1096 KB，每线程 reserved 1024 KiB、committed 约 45.7 KiB。栈按需提交，线程栈按 `-Xss` 满额计算是保守的上界。

### 1.3 安全 -Xmx 的算术

把 limit 写成各部分满额之和，再留一块预留（给探针、诊断命令拉起的子进程和统计误差）：

$$
\text{limit} \ge \text{Heap}\times(1+g) + N_{\text{thr}}\times\text{Xss} + \text{Meta} + \text{Code} + \text{Direct} + \text{Native} + m\times\text{limit}
$$

移项得到堆上限：

$$
\text{Heap}_{\max} = \frac{\text{limit}\times(1-m) - \text{fixed}}{1+g}
$$

示意参数取 limit = 4096 MiB，250 个线程 × 1 MiB 栈，Metaspace 显式限到 256 MiB，CodeCache 按默认最大 240 MiB，直接内存显式限到 512 MiB，其他 Native 256 MiB，GC 元数据比例 $`g`$ 取 3%，预留 $`m`$ 取 10%。除栈大小与 CodeCache 来自文档默认值，其余都是示意值，读者用自己服务的 NMT 输出替换。`python3 calc/01.py` 的结果：

- 非堆固定部分 fixed = 250 + 256 + 240 + 512 + 256 = 1514 MiB；预留 409.6 MiB。
- 堆上限 2109.1 MiB，占 limit 的 51.5%；此时 GC 元数据 63.3 MiB。
- 如果 GC 元数据比例按上面 NMT 样例的 20.3% 计，堆上限降到 1805.8 MiB。

![4 GiB 容器里堆上限只有约 2109 MiB](assets/01-jvm-memory-gc-sre/fig-02.svg)

这个结果对应的是「各项同时满额」的最坏情况。平时线程栈和直接内存远没有用满，所以按 70% 或 80% 配置的服务可以长期运行无事，直到某次流量高峰同时推高堆、连接数（线程数）和网络缓冲区。算例的作用是找出这个最坏情况，并把超出 limit 的部分逐项列出来。

### 1.4 堆占 limit 的 90% 时差多少

保持 1514 MiB 的非堆预算不变，只改堆占 limit 的比例，满额合计按「堆 × 1.03 + 非堆」计算：

| 堆占 limit | 堆上限 | limit − 堆 | 满额合计 | 与 limit 的差 |
|---|---|---|---|---|
| 25%（`MaxRAMPercentage` 默认） | 1024 MiB | 3072 MiB | 2568.7 MiB | 余 1527.3 MiB |
| 50%（`-Xmx2048m`） | 2048 MiB | 2048 MiB | 3623.4 MiB | 余 472.6 MiB |
| 80% | 3276.8 MiB | 819.2 MiB | 4889.1 MiB | 超 793.1 MiB |
| 90%（`-Xmx3686m`） | 3686.4 MiB | 409.6 MiB | 5311.0 MiB | 超 1215.0 MiB |

![堆占 limit 的 90% 时满额合计超出 1215 MiB](assets/01-jvm-memory-gc-sre/fig-03.svg)

90% 一档留给非堆的只有 409.6 MiB，而 250 个线程的栈上限加上 CodeCache 默认上限就有 490 MiB。90% 时 GC 元数据按 3% 计是 110.6 MiB，满额合计 5311.0 MiB，超出 limit 1215.0 MiB。如果直接内存没有显式设上限，它的上限就是 3686.4 MiB，堆与直接内存的上限加起来是 7372.8 MiB，为 limit 的 1.8 倍。这时越界的是内核对 cgroup 的内存计量，JVM 自己不会先抛 `OutOfMemoryError`，进程直接被终止。

25% 一档的问题方向相反。Red Hat 的 OpenJDK 容器团队认为 25% 对容器场景太低，会让容器分到的内存有 3/4 用不上，他们的 UBI 镜像长期默认 50%，并在 2023 年宣布把默认值提到 80%；同一篇文章也提醒，堆以外的部分 JVM 仍然需要内存，就绪探针等短命进程也要占用[[2]](https://developers.redhat.com/articles/2023/03/07/overhauling-memory-tuning-openjdk-containers-updates)。在本篇的示意预算下，80% 也会超出 limit 793.1 MiB，Red Hat 的取值适合非堆占比小得多的服务（推断）。比例没有通用值，按 1.3 节用自己的非堆数据算一遍。

`MaxRAMPercentage` 的 25% 换算到 4096 MiB 是 1024 MiB，`InitialRAMPercentage` 默认 1.5625%[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，换算是 64 MiB。初始堆很小会让堆在启动后多次扩张，压测前后看到的 RSS 不一样；`java` 文档提到，服务端部署常把 `-Xms` 与 `-Xmx` 设成相同值[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。

### 1.5 JVM 怎样知道自己在容器里

JDK 10 起 JVM 能识别自己运行在 Docker 容器里，从容器配置读取内存与 CPU 限额，同时引入 `InitialRAMPercentage`、`MaxRAMPercentage`、`MinRAMPercentage` 取代旧的 Fraction 参数[[13]](https://www.oracle.com/java/technologies/javase/10-relnote-issues.html)。JDK 21 中 `UseContainerSupport` 默认开启，`-Xlog:os+container=trace` 可以打印检测过程；`MaxRAM` 的默认值取 JVM 可用内存与 128 GB 中的较小者，可用内存考虑了容器限额[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。

cgroup v2 是后来的事。Kubernetes 文档列出完整支持 cgroup v2 的 OpenJDK 版本：jdk8u372、11.0.16、15 及更高[[14]](https://kubernetes.io/docs/concepts/architecture/cgroups/)。Red Hat 的说明更具体：8u372 于 2023 年 4 月发布，共回移植 30 个补丁；在 cgroup v2 系统上运行 8u362，`-XshowSettings:system` 显示 `No metrics available for this platform`，看起来就像容器检测失败[[15]](https://developers.redhat.com/articles/2023/04/19/openjdk-8u372-feature-cgroup-v2-support)。检测失败时，JVM 按宿主机的物理内存计算默认堆（推断，依据是上面 `MaxRAM` 的定义），64 GiB 的节点（示意）上默认堆会是 16 GiB，远大于 4 GiB 的 limit。升级节点操作系统或 Kubernetes 版本时 cgroup 版本可能一起变，这类问题可能在应用没有任何改动时出现（推断）。

## 第 2 章 · G1 用堆空间换停顿目标，ZGC 用余量和 CPU 换亚毫秒停顿

两个收集器的失败方式不同。G1 在空闲 Region 不够时会退到整堆压缩的 Full GC，停顿以秒计；ZGC 的停顿始终很短，但回收跟不上分配时，分配线程会被挂起等待，日志里记为 Allocation Stall。前者在 GC 停顿统计里一目了然，后者不算 GC 停顿，只看停顿统计会漏掉。

### 2.1 G1：Region、Mixed GC 与疏散失败

G1 把堆分成大小相等的 Region，每个 Region 是一段连续的虚拟内存，也是分配和回收的单位[[16]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)。Region 大小是 2 的幂，范围 1 MB 到 32 MB，默认按约 2048 个 Region 的目标自动选取[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。按这个目标推算（推断：向下取 2 的幂），2109.1 MiB 的堆除以 2048 约 1.03 MiB，Region 为 1 MiB，共约 2109 个。

一次 Young GC 把 Eden 里的存活对象复制到 Survivor 或老年代 Region。老年代占用越过 IHOP 阈值后，G1 启动并发标记，标记完成后的 Mixed GC 在回收年轻代的同时顺带回收一部分老年代 Region；`G1UseAdaptiveIHOP` 让这个阈值随运行情况自动调整[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。`MaxGCPauseMillis` 是软目标，G1 默认 200 ms[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，G1 通过调整每次回收的 Region 数去接近它。

大对象是 G1 的薄弱点。大于等于半个 Region 的对象叫 Humongous 对象[[16]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)，1 MiB 的 Region 下，512 KiB 及以上的数组或缓冲区都会单独占用一段连续 Region。G1 只在一次很慢的最后手段式回收里移动 Humongous 对象[[16]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)。调优指南写道，大量 Humongous 分配会提高遇到 Full GC 的概率，日志中的 `Humongous regions: X->Y` 可以看到它们的数量变化[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。

复制需要空闲 Region 作为目的地。找不到时发生疏散失败，日志里标记为 `(Evacuation Failure)`；调优指南指出，Full GC 之前通常有这类疏散失败，可以在日志里搜索 `Pause Full (G1 Compaction Pause)` 找到 Full GC[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。G1 文档对 Full GC 的描述是对整堆做原地压缩，可能很慢[[16]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)。`G1ReservePercent` 默认留出 10% 的堆作为假天花板来降低晋升失败的可能[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。JEP 439 对比两种收集器时写道，G1 的停顿从毫秒到秒不等[[4]](https://openjdk.org/jeps/439)，秒级的那一端多数来自这条路径。

![G1 的秒级停顿多由疏散失败滑向 Full GC](assets/01-jvm-memory-gc-sre/fig-04.svg)

### 2.2 Young GC 的频率与停顿：Eden 大小不改变停顿占比

设分配速率 $`A`$ 为 1.2 GiB/s。Young GC 的工作量主要是复制存活对象，再设存活率 $`s`$ 为 2%、复制速率 $`R_{\text{copy}}`$ 为 1 GiB/s（三者均为示意），则：

$$
\text{间隔} = \frac{\text{Eden}}{A},\quad \text{停顿} \approx \frac{s\times\text{Eden}}{R_{\text{copy}}},\quad \text{STW 占比} = \frac{\text{停顿}}{\text{间隔}} = \frac{A\times s}{R_{\text{copy}}}
$$

| Eden | 间隔 | 每秒次数 | 单次停顿 | STW 占比 |
|---|---|---|---|---|
| 0.5 GiB | 0.42 s | 2.4 | 10.0 ms | 2.4% |
| 1.0 GiB | 0.83 s | 1.2 | 20.0 ms | 2.4% |
| 2.0 GiB | 1.67 s | 0.6 | 40.0 ms | 2.4% |

Eden 加大一倍，GC 次数减半，单次停顿翻倍，STW 总占比都是 2.4%。对吞吐来说 Eden 大小无所谓，对尾延迟来说单次停顿才是关键：一个 40 ms 的停顿会直接出现在 P99 里，而 STW 占比在这个模型里只由分配速率、存活率和复制速率决定。降低分配速率或存活率才能同时降低两者。真实的 G1 在 Young GC 里还有根扫描、记忆集处理等与 Eden 大小无关的固定开销，这个线性模型只用来说明方向。

### 2.3 分代 ZGC：染色指针、屏障与三个 JDK 版本

ZGC 在应用线程运行的同时完成标记、转移和引用更新。为了让应用看到一致的对象图，它使用染色指针、读屏障和写屏障：染色指针在对象地址之外编码对象的已知状态；读屏障是 ZGC 注入到每一处「读取引用字段」代码的一小段逻辑，在应用使用被引用对象之前解释这些元数据并在需要时采取动作；分代模式另外用写屏障跟踪跨代引用[[4]](https://openjdk.org/jeps/439)。

版本线索如下，都来自 JEP 与官方文档：

- **JDK 21**：JEP 439 引入分代 ZGC，用 `-XX:+UseZGC -XX:+ZGenerational` 开启，不加 `ZGenerational` 时仍是单代模式[[4]](https://openjdk.org/jeps/439)。
- **JDK 23**：JEP 474 把 ZGC 的默认模式改为分代[[18]](https://openjdk.org/jeps/474)。
- **JDK 24**：JEP 490 删除单代模式，分代成为 ZGC 的唯一模式[[19]](https://openjdk.org/jeps/490)；JDK 24 的 GC 调优指南也写明 ZGC 已是分代收集器，停顿不超过 1 ms[[5]](https://docs.oracle.com/en/java/javase/24/gctuning/z-garbage-collector.html)。

分代的意义在于回收成本。JEP 439 指出，单代 ZGC 把所有对象放在一起，每次运行都要回收全部对象；只要有足够的内存和 CPU 让 ZGC 回收得比应用分配得快，这种做法就能工作[[4]](https://openjdk.org/jeps/439)。分代模式的目标里明确列出降低分配停顿的风险、降低所需的堆内存开销和 GC 的 CPU 开销[[4]](https://openjdk.org/jeps/439)。

还有一个与 RSS 相关的差别。单代 ZGC 用多重映射内存降低读屏障开销，同一块堆被映射到三段虚拟地址，`ps` 这类工具报告的堆用量约为实际的三倍；分代 ZGC 不再使用多重映射[[4]](https://openjdk.org/jeps/439)。在 JDK 21 上还开着单代 ZGC 的服务，按 RSS 设置告警会产生误报，看 cgroup 的 `memory.current` 更可靠。

### 2.4 并发回收的余量与 CPU：一个可复算的临界点

ZGC 文档要求最大堆既能容纳存活集，又留出足够余量，让 GC 运行期间的分配有处可放，余量大小取决于分配速率与存活集大小[[5]](https://docs.oracle.com/en/java/javase/24/gctuning/z-garbage-collector.html)。余量不够时，HotSpot 源码里分配线程进入 `alloc_page_stall`，这段时间计入名为 `Allocation Stall` 的统计阶段[[20]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/gc/z/zPageAllocator.cpp)。下面用一个单代近似把这句话变成数字。

设分配速率 $`A`$、存活集 $`L`$、堆 $`H`$、并发 GC 线程数 $`N_c`$、每个线程的标记转移速率 $`r`$、CPU 核数 $`C`$。一轮回收要处理完存活集：

$$
T_{\text{cycle}} = \frac{L}{N_c \times r}
$$

回收进行期间应用继续分配，余量 $`H-L`$ 要撑过一轮回收，否则发生分配停顿；由此得到临界堆和并发 GC 的 CPU 占比：

$$
H^{*} = L + A \times T_{\text{cycle}},\qquad \text{CPU}_{\text{GC}} = \frac{A}{H-L}\times T_{\text{cycle}} \times \frac{N_c}{C}
$$

示意参数：$`A`$ = 1.2 GiB/s，$`L`$ = 1.5 GiB，$`r`$ = 0.5 GiB/s，4 核。`java` 文档对 `ConcGCThreads` 的描述是默认约为并行 GC 线程数的 1/4、取决于可用 CPU 数[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，这里对比 2 个与 1 个并发线程两种情况。`python3 calc/01.py` 的结果：

- 2 个并发线程：一轮回收 1.5 s，临界堆 3.3 GiB。3 GiB 的堆余量 1.5 GiB，按 1.2 GiB/s 只能撑 1.25 s，短于一轮回收，发生分配停顿，此时两个 GC 线程全程忙碌，占 4 核的 50%。4 GiB 的堆余量 2.5 GiB 撑 2.08 s，每秒约 0.48 轮回收，GC 占 CPU 36%。6 GiB 的堆余量 4.5 GiB 撑 3.75 s，每秒约 0.27 轮，GC 占 CPU 20%。
- 1 个并发线程：一轮回收 3.0 s，临界堆 5.1 GiB。3 GiB 与 4 GiB 都发生分配停顿，6 GiB 时 GC 占 CPU 20%。

![并发线程减半，临界堆从 3.3 GiB 升到 5.1 GiB](assets/01-jvm-memory-gc-sre/fig-05.svg)

同一组数换个角度：堆为 4 GiB、2 个并发线程时，可持续的最大分配速率是 1.67 GiB/s，1 个线程时只有 0.83 GiB/s。CPU 配额收紧、或者节点上 CPU 被超卖，让 GC 线程拿不到 CPU，效果等同于并发线程变少，临界堆随之上移。这就是 ZGC 与容器配额交互的地方：内存余量和 CPU 预算是同一个不等式的两边，只加内存不加 CPU 也能避开分配停顿，代价是更大的 limit。

这个模型忽略了分代：分代 ZGC 大部分回收只处理年轻代，$`L`$ 实际上接近年轻代的存活量，临界堆会比单代近似低。模型的用处是给出量纲和方向，生产上以 GC 日志里的 Allocation Stall 次数为准。

## 第 3 章 · 安全点：一个迟到的线程让全部线程陪等

GC 日志里的停顿时间只是 STW 的后半段。HotSpot 在执行 GC 等全局操作前，要等所有 Java 线程到达安全点，这段等待叫 TTSP（Time To Safepoint），等待期间已经停下的线程什么也做不了，停顿时长由最后一个到达的线程决定。

### 3.1 TTSP 为什么会长

Java 线程只在特定位置检查是否需要进入安全点：解释执行时在字节码之间，编译后的代码在非计数循环的回边和方法退出处[[6]](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html)。Nitsan Wakart 在同一篇安全点剖析文章里总结，TTSP 过长可能主导停顿时间，常见原因有缺页、CPU 超卖和长时间运行的计数循环[[6]](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html)。

计数循环指 JIT 能确定次数的整数下标循环，编译器为了性能可能省掉其中的安全点轮询。JDK 21 的 `java` 文档列出两个相关参数：`UseCountedLoopSafepoints` 在计数循环里保留安全点，默认值取决于所选收集器是否需要低延迟安全点；`LoopStripMiningIter` 把计数循环变换为两层嵌套，安全点保留在外层，内层默认 1,000 次迭代[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。缺页和 CPU 超卖则与代码无关：一个线程在到达轮询点前触发缺页，或者在 CPU 配额用尽后被节流，其他线程都要陪它等。

HotSpot 也在减少全局安全点的使用。JDK 10 的 JEP 312 引入线程本地握手，可以在单个线程上执行回调，不必让所有线程一起停下[[21]](https://openjdk.org/jeps/312)。

下图是一个示意：0 ms 时 VM 线程发起安全点，线程 A 和 B 在 0.5 ms 内到达，线程 C 在没有轮询点的循环里跑到 30 ms 才到达，随后 GC 再停 20 ms，所有线程一共停了 50 ms，GC 日志只记录其中 20 ms。

![一个线程迟到 30 ms，全部线程一起停 50 ms](assets/01-jvm-memory-gc-sre/fig-06.svg)

### 3.2 从日志里读出 TTSP

统一日志用 `-Xlog:safepoint` 取代了旧参数 `PrintGCApplicationStoppedTime`[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。JDK 21 的 `safepoint.cpp` 在每次安全点结束时输出一行，字段依次是 `Reaching safepoint`、`Cleanup`、`At safepoint`、`Leaving safepoint` 和 `Total`，单位是纳秒[[22]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/safepoint.cpp)。第一个字段就是 TTSP，第三个字段是安全点内操作（例如 GC）本身的耗时。

```text
# 示意格式，字段名来自 HotSpot 源码，数值为本篇 3.1 节的示意场景
[info][safepoint] Safepoint "G1CollectForAllocation", Time since last: ... ns,
  Reaching safepoint: 30000000 ns, Cleanup: 0 ns, At safepoint: 20000000 ns,
  Leaving safepoint: 0 ns, Total: 50000000 ns
```

另一个线索在 GC 日志的时间分解里。G1 调优指南给出的样例是 `User=0.19s Sys=0.00s Real=0.01s`，并说明 real 远大于 user 与 sys 之和时，可能是 VM 在过载的机器上没有拿到足够的 CPU 时间[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。user + sys 是 GC 线程消耗的 CPU，多线程并行时它通常大于 real；反过来 real 更大，说明停顿里有一段时间 GC 线程没在干活，可能在等 CPU，也可能在等 I/O，第 5 章的两个公开案例都属于后者。

### 3.3 停顿怎样叠到下游 P99

均值与分位数在这里差别很大。P99 是把一段时间内的请求延迟从小到大排序后第 99% 位置的值，只要超过 1% 的请求受到停顿影响，停顿就会出现在 P99 里，而均值几乎不受影响。

模型：GC 以 $`\lambda`$ 次/秒发生，每次应用停顿 $`P`$ = TTSP + GC；请求均匀到达，落进停顿的比例为 $`p = \lambda P`$，落进去的请求额外等待的时间在 0 到 $`P`$ 之间均匀分布。当 $`p`$ > 1% 时，额外等待的第 99 百分位为：

$$
x_{99} = P - \frac{0.01}{\lambda},\qquad \text{P99} \approx \text{P99}_{\text{base}} + x_{99}
$$

示意参数沿用 2.2 节 Eden 1 GiB 的情况：每秒 1.2 次 Young GC，每次 20 ms；无停顿时的基线 P99 为 30 ms，下游 SLA 为 50 ms。`python3 calc/01.py` 的结果：

| 情况 | 应用停顿 $`P`$ | 落入停顿的请求 | $`x_{99}`$ | P99 | 平均额外延迟 |
|---|---|---|---|---|---|
| TTSP 0.5 ms | 20.5 ms | 2.46% | 12.2 ms | 42.2 ms | 0.25 ms |
| TTSP 30 ms | 50.0 ms | 6.00% | 41.7 ms | 71.7 ms | 1.50 ms |

![TTSP 从 0.5 ms 拉到 30 ms，P99 越过 50 ms](assets/01-jvm-memory-gc-sre/fig-07.svg)

GC 本身没有变化，TTSP 从 0.5 ms 拉到 30 ms 后，P99 从 42.2 ms 升到 71.7 ms，越过 50 ms 的 SLA；平均额外延迟只从 0.25 ms 变成 1.50 ms，看均值的看板上几乎看不出来。基线 P99 30 ms 留给停顿的预算是 20 ms，按这个模型，单次应用停顿超过 28.3 ms 时 P99 就会越过 SLA。

扇出会把这个比例继续放大。Dean 与 Barroso 在《The Tail at Scale》里说明，周期性的垃圾回收会造成延迟尖刺；如果单台服务器有 1% 的请求超过 1 s，一个用户请求并行访问 100 台服务器，就有 63% 的用户请求超过 1 s；即使只有万分之一的请求慢，扇出到 2,000 台时也有接近五分之一的用户请求变慢[[23]](https://www.barroso.org/publications/TheTailAtScale.pdf)。按同一公式 $`1-(1-p)^N`$，本篇的示意服务被扇出 10 路调用时，至少碰上一次停顿的用户请求在两种情况下分别是 22.0% 与 46.1%。

### 3.4 压测工具会漏掉停顿

停顿还会骗过测量。HdrHistogram 的 README 构造了一个例子：每 10 ms 采一次响应时间，系统前 100 s 每次都是 1 ms，共 10,000 个样本；随后停顿 100 s，这期间只记下一个 100 s 的样本。原始直方图显示约 99.99% 的结果在 1 ms 以内；按 10 ms 的期望间隔补上停顿期间漏掉的样本后，只有约 50% 在 1 ms 以内[[24]](https://github.com/HdrHistogram/HdrHistogram)。按固定间隔发请求、但要等上一个请求返回才发下一个的压测工具，在 JVM 停顿期间也会停止发请求，测出的 P99 会明显好于真实用户的体验。HdrHistogram 为此提供 `recordValueWithExpectedInterval()`，README 说按期望间隔修正后的数据更接近随机到达、互不协调的请求实际经历的分布[[24]](https://github.com/HdrHistogram/HdrHistogram)。

## 第 4 章 · 观测与对齐：先分清是谁终止了进程，再把 JVM 口径对到 cgroup

重启和卡顿要先分类。内核终止进程、JVM 抛出错误、进程不退出但停顿，这三类症状的证据在三个不同的地方，用错了地方会一直找不到原因。

### 4.1 三类症状三套证据

![先分清是内核杀进程、JVM 抛错还是停顿](assets/01-jvm-memory-gc-sre/fig-08.svg)

- **OOMKilled，退出码 137**：容器的内存持续超过 limit 时会被终止，Kubernetes 文档的示例状态里 `exitCode` 为 137，`reason` 为 `OOMKilled`[[8]](https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/)。进程是被内核直接终止的，JVM 没有机会执行 `-XX:+HeapDumpOnOutOfMemoryError`（该参数只在抛出 `OutOfMemoryError` 时生效，默认关闭[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)），所以现场没有堆转储。线索要从 NMT 的历史基线、cgroup 内存曲线和线程数里找。
- **JVM 抛出 `OutOfMemoryError`**：详细信息决定方向。`Java heap space` 表示对象无法在堆中分配[[10]](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)，先看堆转储；`Metaspace` 表示类元数据空间用尽[[10]](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)，多见于反复加载类的场景。直接内存用尽时，`Bits.reserveMemory` 会先调用 `System.gc()`，再以 1、2、4 直到 256 ms 指数退避重试，累计约 511 ms（约 0.5 s）后抛出 `Cannot reserve … bytes of direct buffer memory`[[11]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java)，所以这类错误之前常有一串显式 GC。
- **不重启但卡顿**：GC 日志里找 `Pause Full` 与它之前的 `(Evacuation Failure)`[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。ZGC 找 Allocation Stall[[20]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/gc/z/zPageAllocator.cpp)。安全点日志里看 `Reaching safepoint` 是否远大于 `At safepoint`[[22]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/safepoint.cpp)。GC 时间分解里看 real 是否远大于 user + sys[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。

### 4.2 用 NMT 对照 memory.current

NMT（Native Memory Tracking）按类别报告 JVM 自己的内存。用 `-XX:NativeMemoryTracking=summary` 启动，运行中用 `jcmd <pid> VM.native_memory baseline` 记下基线，之后用 `summary.diff` 看各类别的增长[[12]](https://docs.oracle.com/en/java/javase/21/vm/native-memory-tracking.html)。开启 NMT 有 5%–10% 的性能开销[[12]](https://docs.oracle.com/en/java/javase/21/vm/native-memory-tracking.html)，生产上可以只在一部分实例上开。

```bash
# 启动参数（示意）：开启 NMT 摘要级跟踪
java -XX:NativeMemoryTracking=summary -Xmx2048m ... 
# 运行中：先记基线，高峰后看差值
jcmd <pid> VM.native_memory baseline
jcmd <pid> VM.native_memory summary.diff scale=MB
# 同一时刻 cgroup 的口径（cgroup v2）
cat /sys/fs/cgroup/memory.current
```

对照时看两个差值。NMT 的 committed 总量与 `memory.current` 的差，是 NMT 看不到的部分：第三方原生代码与 JDK 类库的分配（NMT 不跟踪[[12]](https://docs.oracle.com/en/java/javase/21/vm/native-memory-tracking.html)）、malloc 的碎片，以及 cgroup 计入的页缓存。如果这个差值随时间增长，转到 [RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md)。NMT 内部各类别的变化指向具体模块：Thread 随线程数变化，Class 随类加载变化；直接缓冲区经 `Unsafe.allocateMemory` 分配，HotSpot 把这类分配记在 Other 类别下[[25]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/prims/unsafe.cpp)。

### 4.3 GC 与安全点日志放在哪里

统一日志可以把 GC 和安全点写到同一个滚动文件，例如 `-Xlog:gc*,safepoint:file=gc.log:time,uptime:filecount=5,filesize=20M`，`filecount` 与 `filesize` 是 `-Xlog` 的输出选项[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。

日志放在哪里会影响停顿。G1 调优指南提醒，如果日志所在磁盘的 I/O 带宽被后台任务间歇性占满，写日志可能卡住一段时间，可以把日志放到单独的磁盘或基于内存的文件系统上[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。第 5 章的 LinkedIn 案例就是这个机制。同一份指南还指出，Linux 的透明大页（THP）把小页合并成大页时容易让随机的进程卡住，不只发生在 GC 停顿期间[[17]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)。JVM 默认通过 mmap 一个 `/tmp` 下的 hsperfdata 文件导出统计，Evan Jones 发现修改这个映射文件可能要等磁盘 I/O 完成，耗时数百毫秒，建议加 `-XX:+PerfDisableSharedMem`，代价是 `jstat` 等读取该文件的工具不能用[[26]](https://www.evanjones.ca/jvm-mmap-pause.html)。

上线前与排障时，可以先用下面这组命令核对容器限额识别、最终生效参数与日志中的停顿线索：

```bash
# Verify cgroup detection and effective heap/off-heap limits inside the container
java -XshowSettings:system -version
java -XX:+PrintFlagsFinal -version 2>&1 \
  | grep -E 'MaxHeapSize|MaxDirectMemorySize|MaxMetaspaceSize|UseG1GC|UseZGC'
# Inspect recent Full GC, evacuation failure, allocation stall, and TTSP lines
grep -E 'Pause Full|Evacuation Failure|Allocation Stall|Reaching safepoint' gc.log | tail -n 20
```

### 4.4 CPU 侧的对齐

GC 线程数由 JVM 看到的 CPU 数决定。开启容器支持时，JVM 从容器配置推算可用的处理器数[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)；`-XX:ActiveProcessorCount` 可以覆盖这个数，用于 GC 和 ForkJoinPool 等线程池的规模计算，即使关闭容器支持也生效[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。推算出的 CPU 数偏少，并发 GC 线程偏少，第 2.4 节的临界堆随之上移；偏多时，并发阶段的 GC 线程会和业务线程一起把 CPU 配额用尽，触发 CFS 节流，被节流的线程到不了安全点，TTSP 被拉长。CFS 节流的机制见 SYS-11。

`-XX:+AlwaysPreTouch` 让 JVM 在启动时触碰堆的每一页，默认关闭，关闭时页在应用使用时才提交[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。打开后启动变慢，RSS 从一开始就等于堆的大小，但运行中不再因为首次触碰堆页而缺页，缺页是 3.1 节列出的 TTSP 来源之一。容器里打开它还有一个好处：堆设得过大时，进程在启动阶段就会被 OOMKilled，而不是等到流量高峰。

运行中对照 GC 占比、有效启动参数与容器 CPU 节流计数，可直接执行：

```bash
# Sample live GC occupancy and cumulative pause time every 2 seconds
jstat -gcutil <pid> 2000 10
# Check live JVM flags and cgroup v2 CPU quota/throttling counters together
jcmd <pid> VM.flags
cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat
```

## 第 5 章 · 典型故障与公开事故：GC 日志写阻塞、hsperfdata 写回与旧 JDK 误判 cgroup v2

本章两个公开案例都是「停顿比 GC 本身长」，第三个是容器检测，第四个是示意。全系列已经写过两起与 JVM GC 相关的事故，这里只带过。Twitter 峰值压测中，队列变长带来内存压力和更多 GC，GC 又拖慢处理。第二轮降载期间负载比第 40 分钟时低 20% 以上，GC 却更忙，成功率一直低于 SLO，直到重启服务[[27]](https://www.usenix.org/system/files/osdi22-huang-lexiang.pdf)，完整分析见 [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/) 第 3.4 节。Discord 在 Cassandra 时期花了大量时间调 JVM 的 GC 与堆参数，因为 GC 停顿会造成明显的延迟尖刺[[28]](https://discord.com/blog/how-discord-stores-trillions-of-messages)，完整案例见 [DATA-03｜存储引擎｜后台回收与尾延迟雪崩：RocksDB Compaction 写停顿、PostgreSQL XID 回卷与 InnoDB Purge](https://zyaochen.github.io/sre-data/03-compaction-gc-stall/) 第 5.2 节。

### 5.1 【公开事故】LinkedIn 2016：GC 只用 0.12 s，写 GC 日志让应用停了 1.59 s

LinkedIn 工程博客 2016 年 2 月的文章记录了生产上的异常停顿：一个使用 G1、堆只有 8GB 的服务出现 4.17 s 的 STW 停顿，GC 做的工作量解释不了这么长的停顿；另一个使用 CMS 的服务停顿 11.45 s，日志里 user 与 sys 时间可以忽略，real 却超过 11 s[[7]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)。

团队在实验室复现：用脚本反复复制大文件，产生 150MB/s 的后台写入，足以占满一块机械硬盘，`sar` 显示平均 await 为 421 ms。没有后台 I/O 时，没有一次停顿超过 250 ms；有后台 I/O 时，5 分钟内出现 1 次超过 3.6 s 和 3 次超过 0.5 s 的停顿[[7]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)。

用 strace 对齐 GC 日志后，原因很清楚。最长的一次停顿 1.59 s 中，Young GC 用了 0.12 s，结束后 JVM 发出 `write()` 写 GC 统计，这次 `write()` 阻塞了 1.47 s，返回后 JVM 记录的 STW 是两者之和 1.59 s[[7]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)。缓冲写也会在内核里卡住，文章给出两个原因：一是 stable page write，正在回写的页被锁住，写这一页的 `write()` 要等回写完成；二是文件系统的日志提交[[7]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)。

![GC 只用 0.12 s，写日志让 STW 变成 1.59 s](assets/01-jvm-memory-gc-sre/fig-09.svg)

处置：把 GC 日志放到 SSD 或 tmpfs 上，在同样的后台 I/O 下所有停顿都在 0.25 s 以内，与无后台 I/O 时相当；tmpfs 的代价是系统崩溃后日志丢失且占用物理内存，文章也讨论了给 GC 日志单独一块盘的成本[[7]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)。

对容器环境的推断：容器日志目录与镜像层常与节点上其他容器共享磁盘，邻居的批量写入就是这里的「后台 I/O」。用 3.2 节的判据，real 远大于 user + sys 且对应时刻节点磁盘繁忙，就值得检查 GC 日志的位置。容器里放到 tmpfs 时，tmpfs 写入的页会计入容器内存（推断，依据是 tmpfs 占用物理内存），要按第 1 章把 `filecount × filesize` 算进非堆预算。

### 5.2 【公开事件·审计报告】Evan Jones 2015：hsperfdata 的 mmap 写回把 GC 停顿拉到数百毫秒

Evan Jones 在 2015 年 3 月发表的调查里，先注意到一些 GC 日志的 real 时间远大于 CPU 时间：一次 ParNew 回收 `user=0.36 sys=0.01, real=0.77 secs`，GC 线程只消耗了 370 ms CPU，墙钟却过了 770 ms[[26]](https://www.evanjones.ca/jvm-mmap-pause.html)。按本篇的口径，real 是 user + sys（0.37 s）的 2.1 倍，而多线程并行回收时通常是 user + sys 大于 real。

他最终定位到 JVM 默认把统计数据 mmap 到 `/tmp` 下的 hsperfdata 文件。在 Linux 上修改内存映射的文件可能要等磁盘 I/O 完成，可达数百毫秒；JVM 在 GC 和安全点期间会修改这些统计，于是停顿被拉长数百毫秒[[26]](https://www.evanjones.ca/jvm-mmap-pause.html)。他公开了复现程序，复现环境为 Ubuntu 14.10、内核 3.16。处置是加 `-XX:+PerfDisableSharedMem` 关闭共享内存统计，代价是 `jstat` 等工具失效；文章写到 Twitter 的若干服务正在试验这个参数，最坏情况的 JVM 停顿明显下降[[26]](https://www.evanjones.ca/jvm-mmap-pause.html)。

这起事件与 5.1 节机制相同：停顿内的一次文件写操作被磁盘 I/O 卡住。区别是入口：5.1 节是显式的 `write()`，这里是对 mmap 页的普通内存写，strace 看不到系统调用，只能从 real 与 CPU 时间的差距里发现。

### 5.3 【厂商公告】cgroup v2 上的 OpenJDK 8u362：容器检测失效

Red Hat 在 2023 年 4 月的说明中写道，cgroup v2 支持随 OpenJDK 8u372 回移植到 JDK 8，共 30 个补丁。在 cgroup v2 系统上运行 8u362，`-XshowSettings:system` 输出 `No metrics available for this platform`，看起来就像容器检测失败[[15]](https://developers.redhat.com/articles/2023/04/19/openjdk-8u372-feature-cgroup-v2-support)。Kubernetes 的 cgroup v2 文档建议 Java 应用优先使用完整支持 cgroup v2 的版本，列出的 OpenJDK 版本是 jdk8u372、11.0.16、15 及以后[[14]](https://kubernetes.io/docs/concepts/architecture/cgroups/)。

后果的推导（推断）：检测失败后，`MaxRAM` 退回到宿主机物理内存[[1]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，默认堆按宿主机内存的 25% 计算。示意：64 GiB 的节点上默认堆为 16 GiB，容器 limit 为 4 GiB；堆在用满之前就会让容器越过 limit，表现为没有 `OutOfMemoryError`、没有堆转储的 OOMKilled。显式写 `-Xmx` 的服务不受堆这一项影响，但 GC 线程数与 `availableProcessors()` 仍按宿主机 CPU 计算。

处置：节点升级 cgroup 版本之前，在目标节点上对每个基础镜像跑一次 `java -XshowSettings:system -version`，确认输出里 Provider 为 `cgroupv2`、限额与容器配置一致。

### 5.4 【示意】-Xmx 设为 limit 的 90%：直接内存与线程把容器推过 limit

以下为按机制构造的示意场景，数字为算例。

一个网关服务运行在 4 GiB limit 的容器里，团队把 `-Xmx` 设为 3686m，即 limit 的 90%，没有设置 `MaxDirectMemorySize`。平时堆用到 2048 MiB，线程 150 个，直接缓冲区约 200 MiB，Metaspace、CodeCache 与其他 Native 沿用第 1 章的示意预算，按满额口径合计 3211.4 MiB，在 limit 之内。

某次下游变慢，请求在网关堆积：线程池扩到 250 个，每个连接的读写缓冲区让直接内存涨到 512 MiB，非堆合计回到第 1 章的 1514 MiB，堆因为在途请求增多继续上涨。按第 1 章的算例，堆用满时合计 5311.0 MiB，比 limit 多 1215.0 MiB；实际上远没到这一步，堆用到 2506.8 MiB 时合计就碰到 limit，进程被内核终止，退出码 137。现场没有堆转储，GC 日志最后一条是正常的 Young GC，监控上堆使用率只有 `-Xmx` 的 68.0%，容易被误判为与内存无关。重启后的实例收到同样的流量，几分钟后再次被终止。

用第 4 章的方法复盘：NMT 基线对比显示 Thread 与 Other 类别都在终止前明显增长；cgroup 的 `memory.current` 曲线在终止前贴近 4096 MiB。修复分三步：`-Xmx` 降到 2048m（limit 的 50%，按 1.4 节余 472.6 MiB）；显式设置 `-XX:MaxDirectMemorySize=512m` 与 `-XX:MaxMetaspaceSize=256m`，让这两块在越界时由 JVM 抛出可诊断的错误；给线程池设上限。

## 第 6 章 · Runbook：容器里的 JVM 内存、GC 停顿与安全点

- [ ] **确认单位**：`kubectl get pod <pod> -o jsonpath='{.spec.containers[*].resources.limits.memory}'`；写成 `G` 而不是 `Gi` 时，按 4G = 3814.7 MiB 重算，差值超过非堆预算的 10% 则改为 `Gi`。
- [ ] **确认 JVM 看到的限额**：`java -XshowSettings:system -version`；Provider 不是 `cgroupv1`/`cgroupv2`，或显示 `No metrics available`，则 JDK 8 低于 8u372 或 JDK 11 低于 11.0.16，先升级 JDK 再调参数。
- [ ] **确认实际生效的堆与非堆上限**：`jcmd <pid> VM.flags`；`MaxHeapSize` 超过 limit 的 75%（示意阈值），或 `MaxDirectMemorySize`、`MaxMetaspaceSize` 未显式设置，则按第 1 章重算。
- [ ] **重算安全 -Xmx**：把本服务 NMT 各类别的高峰 committed 值填入 `python3 calc/01.py` 的 `container_budget()`；配置的堆超过算出的 Heap_max 则下调，或提高 limit。
- [ ] **分清 OOMKilled 与 OutOfMemoryError**：执行 `kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`。`exitCode` 为 137 且 `reason` 为 `OOMKilled` 时查 NMT 与 cgroup 曲线，不要等堆转储。日志里有 `OutOfMemoryError` 时按详细信息分流。
- [ ] **NMT 差值**：`jcmd <pid> VM.native_memory summary.diff scale=MB`；单个类别 24 小时内持续增长超过 100 MiB（示意阈值）则定位该类别；NMT committed 总量与 `memory.current` 之差持续增长则转 RT-04。
- [ ] **直接内存告警**：日志出现 `Cannot reserve … bytes of direct buffer memory` 或 GC 原因中有成串的 `System.gc()`，则直接内存已到上限；临时处置是扩大 `MaxDirectMemorySize` 并相应下调 `-Xmx`，保持满额合计不超过 limit。
- [ ] **G1 Full GC**：`grep -E 'Pause Full|Evacuation Failure' gc.log`；出现任一则看之前的 `Humongous regions` 变化，Humongous 占比上升时增大 `G1HeapRegionSize` 或改小大数组，其余情况增大堆或提前并发标记。
- [ ] **ZGC 分配停顿**：`grep -i 'Allocation Stall' gc.log`；每小时出现 1 次以上（示意阈值）则按 2.4 节估算临界堆，先确认 GC 线程是否被 CPU 节流，再决定加堆还是加 CPU。
- [ ] **TTSP**：`-Xlog:safepoint` 中 `Reaching safepoint` 超过 `At safepoint`，或超过 10 ms（示意阈值），则查 CPU 节流（`cpu.stat` 的 `nr_throttled`）、缺页和长计数循环。
- [ ] **real 远大于 user + sys**：GC 日志中 real 大于 user + sys 的 2 倍且绝对值超过 100 ms，则检查 GC 日志所在磁盘的 await 与 hsperfdata；GC 日志移到独立磁盘或 tmpfs（tmpfs 计入内存预算），必要时加 `-XX:+PerfDisableSharedMem`。
- [ ] **停顿对 P99 的预算**：用 `python3 calc/01.py` 的 `pause_vs_p99()` 代入实测的 GC 频率、单次停顿与基线 P99；单次应用停顿超过算出的上限（示意服务为 28.3 ms），或扇出后受影响的用户请求超过 SLA 允许的比例，则先缩短单次停顿（减小 Eden、换收集器）再谈吞吐。
- [ ] **压测口径**：压测工具如果在等待响应时停发请求，P99 会被低估；用按固定速率发请求的工具，或用 HdrHistogram 的 `recordValueWithExpectedInterval()` 修正后再与 SLA 比较。

## 延伸阅读

- 本书下一篇：[RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)，同一套内存与停顿算术用到 Go 上。
- 本书：[RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md)，NMT 看不到的原生内存。
- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，JIT 预热与 CodeCache 增长期的探针设置。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，堆转储本身的停顿与内存代价。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：缺页、透明大页与 OOM Killer 的内核侧机制。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：`memory.current`、`memory.max` 与 CFS 节流。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)：WorkingSet 口径与容器 OOM 归因。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：JIT 代码的符号化与持续剖析。
- [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)：GC 作为容量退化放大机制。
- [DATA-07｜共识与协调｜物理时钟、租约与脑裂防护：NTP/PTP 跃变、GC 停顿越界、Fencing Token 与 TrueTime 误差界](https://zyaochen.github.io/sre-data/07-clock-lease-fencing/)：GC 停顿越过租约时的正确性问题。

## 参考文献

[1] Oracle. The java Command, Java SE 21 Tool Specifications (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)

[2] Jonathan Dowland. Overhauling memory tuning in OpenJDK containers updates, Red Hat Developer (2023) [https://developers.redhat.com/articles/2023/03/07/overhauling-memory-tuning-openjdk-containers-updates](https://developers.redhat.com/articles/2023/03/07/overhauling-memory-tuning-openjdk-containers-updates)

[3] OpenJDK. jdk.internal.misc.VM source, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/jdk/internal/misc/VM.java](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/jdk/internal/misc/VM.java)

[4] Stefan Karlsson. JEP 439: Generational ZGC (2023) [https://openjdk.org/jeps/439](https://openjdk.org/jeps/439)

[5] Oracle. The Z Garbage Collector, Java SE 24 HotSpot Virtual Machine Garbage Collection Tuning Guide (2025) [https://docs.oracle.com/en/java/javase/24/gctuning/z-garbage-collector.html](https://docs.oracle.com/en/java/javase/24/gctuning/z-garbage-collector.html)

[6] Nitsan Wakart. Safepoints: Meaning, Side Effects and Overheads (2015) [https://psy-lob-saw.blogspot.com/2015/12/safepoints.html](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html)

[7] Zhenyun Zhuang, Cuong Tran. Eliminating Large JVM GC Pauses Caused by Background IO Traffic, LinkedIn Engineering (2016) [https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)

[8] Kubernetes. Assign Memory Resources to Containers and Pods (2026) [https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/](https://kubernetes.io/docs/tasks/configure-pod-container/assign-memory-resource/)

[9] Oracle. Diagnostic Tools, Java SE 21 Troubleshooting Guide (2023) [https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html](https://docs.oracle.com/en/java/javase/21/troubleshoot/diagnostic-tools.html)

[10] Oracle. Troubleshoot Memory Leaks, Java SE 21 Troubleshooting Guide (2023) [https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html](https://docs.oracle.com/en/java/javase/21/troubleshoot/troubleshooting-memory-leaks.html)

[11] OpenJDK. java.nio.Bits source, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java)

[12] Oracle. Native Memory Tracking, Java SE 21 Java Virtual Machine Guide (2023) [https://docs.oracle.com/en/java/javase/21/vm/native-memory-tracking.html](https://docs.oracle.com/en/java/javase/21/vm/native-memory-tracking.html)

[13] Oracle. JDK 10 Release Notes (2018) [https://www.oracle.com/java/technologies/javase/10-relnote-issues.html](https://www.oracle.com/java/technologies/javase/10-relnote-issues.html)

[14] Kubernetes. About cgroup v2 (2026) [https://kubernetes.io/docs/concepts/architecture/cgroups/](https://kubernetes.io/docs/concepts/architecture/cgroups/)

[15] Severin Gehwolf. OpenJDK 8u372 to feature cgroup v2 support, Red Hat Developer (2023) [https://developers.redhat.com/articles/2023/04/19/openjdk-8u372-feature-cgroup-v2-support](https://developers.redhat.com/articles/2023/04/19/openjdk-8u372-feature-cgroup-v2-support)

[16] Oracle. Garbage-First (G1) Garbage Collector, Java SE 21 HotSpot Virtual Machine Garbage Collection Tuning Guide (2023) [https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)

[17] Oracle. Garbage-First Garbage Collector Tuning, Java SE 21 HotSpot Virtual Machine Garbage Collection Tuning Guide (2023) [https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html)

[18] Axel Boldt-Christmas. JEP 474: ZGC: Generational Mode by Default (2024) [https://openjdk.org/jeps/474](https://openjdk.org/jeps/474)

[19] Axel Boldt-Christmas. JEP 490: ZGC: Remove the Non-Generational Mode (2024) [https://openjdk.org/jeps/490](https://openjdk.org/jeps/490)

[20] OpenJDK. ZGC zPageAllocator.cpp source, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/gc/z/zPageAllocator.cpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/gc/z/zPageAllocator.cpp)

[21] Robbin Ehn. JEP 312: Thread-Local Handshakes (2018) [https://openjdk.org/jeps/312](https://openjdk.org/jeps/312)

[22] OpenJDK. HotSpot safepoint.cpp source, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/safepoint.cpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/safepoint.cpp)

[23] Jeffrey Dean, Luiz André Barroso. The Tail at Scale, Communications of the ACM 56(2) (2013) [https://www.barroso.org/publications/TheTailAtScale.pdf](https://www.barroso.org/publications/TheTailAtScale.pdf)

[24] Gil Tene, Michael Barker, Matt Warren. HdrHistogram README (2026) [https://github.com/HdrHistogram/HdrHistogram](https://github.com/HdrHistogram/HdrHistogram)

[25] OpenJDK. HotSpot unsafe.cpp source, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/prims/unsafe.cpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/prims/unsafe.cpp)

[26] Evan Jones. The Four Month Bug: JVM statistics cause garbage collection pauses (2015) [https://www.evanjones.ca/jvm-mmap-pause.html](https://www.evanjones.ca/jvm-mmap-pause.html)

[27] Lexiang Huang et al. Metastable Failures in the Wild, OSDI (2022) [https://www.usenix.org/system/files/osdi22-huang-lexiang.pdf](https://www.usenix.org/system/files/osdi22-huang-lexiang.pdf)

[28] Bo Ingram. How Discord Stores Trillions of Messages, Discord Blog (2023) [https://discord.com/blog/how-discord-stores-trillions-of-messages](https://discord.com/blog/how-discord-stores-trillions-of-messages)

---

[目录](./README.md) · 下一篇：[RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)
