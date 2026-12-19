# RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高

> 语言堆只是容器内存的一项，堆外还有原生库在用内存、分配器持有未还给内核的空闲页，以及计入进程或容器的 LazyFree 与 tmpfs。
> 本文把四层内存口径放进同一条预算式，拆解 glibc arena 膨胀、堆顶碎片、jemalloc/TCMalloc 归还策略与 `MADV_FREE`/tmpfs 读数偏差，给出可复算的突发高水位估算与排查清单。

## 核心结论

- **堆可能只有 RSS 的三分之一**：Cloudflare 把配置分发系统 Quicksilver 的存储引擎迁到 RocksDB 后，进程内存启动时约 15GB，几天内涨到约 30GB 才稳定。堆剖析显示堆大小比操作系统报告的 RSS 小将近三倍，约 25 个线程对应 60–80 个 arena，换成 TCMalloc 后内存用量降为原来的 1/2.5[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。
- **arena 上限跟着核数走**：64 位 glibc 的 arena 上限是在线 CPU 数的 8 倍[[2]](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)，32 核节点上是 256 个；mallopt(3) 写明 arena 越多，线程间争用越少，内存用量越高[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)。示意算例里 48 个工作线程，`MALLOC_ARENA_MAX=2` 把稳态驻留从 1920 MiB 降到 960 MiB，代价是锁争用。
- **主堆只能从顶端收缩**：mallopt(3) 说明 heap 只有在顶端的内存被释放时才能收缩[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)；示意算例里仍在用的对象只有 8 MiB，brk 堆却驻留 1032.5 MiB。glibc 2.8 起 `malloc_trim` 会释放所有 arena 里整页空闲的内存[[4]](https://man7.org/linux/man-pages/man3/malloc_trim.3.html)，同一例子降到 72.5 MiB。
- **jemalloc 和 TCMalloc 用时间换内存**：jemalloc 的 dirty 页默认衰减时间是 10 秒[[5]](https://jemalloc.net/jemalloc.3.html)，示意算例里每 10 s 一次的 512 MiB 突发正好落在最差的位置：平均多占 256 MiB，下一次突发时这些页又全部重新缺页；TCMalloc 的调优文档说明按速率释放只会让内存从峰值慢慢降下来，不会让峰值变小[[6]](https://google.github.io/tcmalloc/tuning.html)。
- **RSS 偏高不一定会 OOM**：Go 1.12 在 Linux 上改用 `MADV_FREE` 归还内存，发行说明提示这会让报告的 RSS 偏高[[7]](https://go.dev/doc/go1.12)，Go 1.16 又改回默认用 `MADV_DONTNEED` 及时释放[[8]](https://go.dev/doc/go1.16)；反过来，tmpfs 类型的 `emptyDir` 不在任何进程的私有匿名内存里，kubelet 却把它算作容器内存[[9]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。

本篇落在全书「内存与回收」维度：RT-01 把 JVM 的堆与非堆对到 cgroup limit，RT-02 处理 Go 的 `GOGC` 与 `GOMEMLIMIT`，RT-03 讲 Python 与 Node.js 的引用计数和原生扩展；三篇都会遇到同一块盲区，即语言运行时看不见的原生内存。本篇只讲用户态分配器怎样持有这块内存、怎样把它还给内核；内核的页回收与 OOM Killer 选杀见 [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)。

![堆外多出来的内存分属四个去处](assets/04-native-allocators-offheap/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 堆只有 1 GiB，4 GiB 容器为什么会满 | 应用、分配器、内核、cgroup 四层口径；预算式 | `memory.stat`、`smaps_rollup`、`python3 calc/04.py` |
| 第 2 章 | 线程一多 RSS 就涨，free 之后也不降 | glibc arena 的创建规则；堆顶收缩与 `malloc_trim` | `pmap`、`MALLOC_ARENA_MAX`、`malloc_trim` |
| 第 3 章 | 换 jemalloc 或 TCMalloc 能省多少，代价是什么 | size class、dirty/muzzy 衰减、per-CPU 缓存与后台释放 | `MALLOC_CONF`、jemalloc 统计、TCMalloc 释放速率 |
| 第 4 章 | RSS 高但没 OOM，或 RSS 不高却 OOM | `MADV_FREE` 与 `MADV_DONTNEED`；tmpfs、共享内存与页缓存 | `LazyFree`、`pglazyfree`、`emptyDir.sizeLimit` |
| 第 5 章 | 公开案例里分配器问题是怎样被发现的 | RocksDB 碎片、Flink TaskManager、Ruby 进程膨胀 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 堆只有 1 GiB、容器到了 4 GiB：多出来的内存分属四层口径

容器因内存被终止时，判定依据是 cgroup 的用量能否压回 `memory.max` 之下，语言堆只是其中一项。堆外各项里最容易漏看的是分配器自己持有的空闲内存：应用已经调用了 `free`，分配器没有把页还给内核，内核就仍然把这些页记在进程和 cgroup 名下。

### 1.1 单位与口径：MiB、Heap、RSS 与 memory.current

单位先统一。本篇自己的算例一律用二进制单位：1 KiB = 1024 字节，1 MiB = 1024 KiB，1 GiB = 1024 MiB，页大小按 x86-64 的 4 KiB 计，`python3 calc/04.py` 用同一套单位。引用公开资料时保留原文写法，Cloudflare 的 15GB、Hadoop 议题里的 14GB 与 300M、Redis 文档里的 5GB 都照抄，原文没有说明是十进制还是二进制，本篇不做换算。

口径分四个名字。Heap 指语言运行时用 GC 管理的堆，JVM 由 `-Xmx` 限定，Go 由 `GOGC` 和 `GOMEMLIMIT` 调节，JFR、pprof 能看到它。原生内存指绕过 GC、直接经 `malloc` 或 `mmap` 拿到的内存，RocksDB、JNI 库、cgo 代码、Python 的 C 扩展都在这里；RT-01 已经说明 JVM 的 NMT 不跟踪第三方原生代码。RSS 是进程驻留在物理内存里的页，`/proc/<pid>/smaps` 逐个映射列出 `Rss`、`Anonymous`、`LazyFree` 等字段，`smaps_rollup` 是全部映射的合计[[10]](https://docs.kernel.org/filesystems/proc.html)。`memory.current` 是 cgroup 及其子孙当前使用的内存总量[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，它的分项在 `memory.stat` 里：`anon` 是 `brk()`、`sbrk()`、`mmap(MAP_ANONYMOUS)` 这类匿名映射的用量，`file` 是文件系统缓存，包括 tmpfs 与共享内存[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。

还有一对口径要分开：稳态与高水位。本篇的「稳态驻留」指突发过去之后长期保持的水平，「高水位」指突发那一刻的峰值。cgroup 文档写明，用量达到 `memory.max` 且无法压低时，cgroup 内会触发 OOM killer[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，所以决定进程生死的是高水位；按 1 分钟取均值的监控曲线会把几秒长的突发抹平。cgroup v2 另有 `memory.peak`，记录 cgroup 创建或上次重置以来的最大用量[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，排障时比均值曲线可靠。kubelet 驱逐判断用的 WorkingSet 是另一种扣减口径，见 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)。

### 1.2 同一块内存在四层里的四种叫法

一块原生内存从申请到被 cgroup 计量，会经过四层，每层用自己的名字称呼它。应用层只知道自己申请了多少、还在用多少。分配器层把应用释放的块留在自己的空闲链表或缓存里，准备给下一次分配复用，这部分在应用看来已经释放，在内核看来仍是进程的驻留页。内核层按映射统计 RSS，其中被 `madvise(MADV_FREE)` 标记过的页单独记作 `LazyFree`，内存压力出现之前不会真正释放[[10]](https://docs.kernel.org/filesystems/proc.html)。cgroup 层把匿名页、文件页（含 tmpfs）一起算进 `memory.current`，到 `memory.max` 时先回收，回收不动就 OOM[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。

![同一块内存在四层里有四种叫法](assets/04-native-allocators-offheap/fig-03.svg)

四层的差值各有含义。应用在用与分配器持有之差，是碎片和缓存；分配器持有与内核 RSS 之差，是已经 `MADV_DONTNEED` 归还、或从未触碰过的地址空间；RSS 与 `memory.current` 之差，是 tmpfs、页缓存这类不归某个进程的页。排障时逐层求差，比盯着一个 RSS 数字有用。

### 1.3 预算式：把分配器保留写进 limit

RT-01 第 1 章给过 JVM 的预算式，这里在它的基础上把原生内存拆成两项：原生在用 $`N_{live}`$，和分配器在突发时额外持有的高水位 $`R_{alloc}`$。

$$M_{peak} = H + N_{JVM} + T \times S + F_{tmpfs} + N_{live} + R_{alloc} \le L$$

其中 $`H`$ 是语言堆上限，$`N_{JVM}`$ 是 JVM 自己的非堆（Metaspace、CodeCache 等，非 JVM 服务取 0），$`T \times S`$ 是线程数乘每线程实际触及的栈，$`F_{tmpfs}`$ 是计入容器内存的 tmpfs，$`L`$ 是 limit。前四项由配置决定，后两项由原生库和分配器决定。`calc/04.py` 里的 `container_budget()` 就是这条式子。

示意服务：一个 Java 服务通过 JNI 调用 RocksDB，运行在 32 核节点上 4096 MiB limit 的容器里，`-Xmx` 为 1024 MiB，JVM 非堆 256 MiB，48 个工作线程每个实际触及 2 MiB 栈，合计 96 MiB，本地临时目录是 512 MiB 的 tmpfs，原生库在用 768 MiB（均为示意）。前四项与原生在用相加是 2656 MiB，看上去余量充足。问题在 $`R_{alloc}`$：按第 2 章的模型，glibc 默认配置下 48 个线程各自占一个 arena，突发时额外持有 1536 MiB，六项合计 4192 MiB，比 limit 多 96 MiB，占 limit 的 102.3%；突发过去后稳态合计 3808 MiB，占 93.0%，监控上看是「偶尔贴近 limit」。

![突发高水位让合计 4192 MiB 越过限额](assets/04-native-allocators-offheap/fig-02.svg)

同一服务设 `MALLOC_ARENA_MAX=2` 后，高水位合计 2912 MiB，占 limit 的 71.1%，离 limit 还有 1184 MiB；稳态 2848 MiB，占 69.5%。两组数字只差在 $`R_{alloc}`$ 一项，下一章说明它为什么随线程数增长。

## 第 2 章 · glibc malloc：线程越多 arena 越多，空闲内存只能从堆顶还回去

glibc 的 malloc 源自 ptmalloc2，`malloc.c` 开头的注释说它是 Doug Lea 的 malloc 经 Wolfram Gloger 改造成多线程、多 arena 的版本[[2]](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)。多 arena 用来降低锁争用。每个 arena 独立管理自己的空闲块，一个 arena 里的空闲内存不能拿去满足绑定在另一个 arena 上的线程。线程数一多，空闲内存就分散在几十个互不相通的池子里。

### 2.1 arena 怎样增长：加锁失败就开新的

glibc 源码 `arena.c` 的注释描述了选择顺序：线程先用上次用过的 arena，没有现成可用的 arena 就新建一个[[12]](https://github.com/bminor/glibc/blob/master/malloc/arena.c)。Cloudflare 的文章把这段逻辑写得更直白：线程先尝试锁住上次用的 arena，锁被别的线程持有就试下一个，全部被锁就新建 arena 并从中分配[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。新建停在上限处。`arena_get2()` 里，设置了 `arena_max` 就用它作上限；否则在 arena 数超过 `arena_test` 后，用 `__get_nprocs()` 取 CPU 数，乘上 `NARENAS_FROM_NCORES` 的系数[[12]](https://github.com/bminor/glibc/blob/master/malloc/arena.c)。这个系数在 64 位上是 8，在 32 位上是 2[[2]](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)。到达上限后，线程改为复用已有的 arena。

![抢不到锁的线程会新开一个 arena](assets/04-native-allocators-offheap/fig-04.svg)

按这条公式，64 位 32 核节点的上限是 256，2 核是 16，32 位 4 核是 8，设了 `MALLOC_ARENA_MAX=2` 就是 2。容器的 CPU limit 不改变这个上限：源码里取核数用的是 `__get_nprocs()`，没有读取 cgroup 的 CPU 配额（推断，依据是 `arena.c` 的 `arena_get2()` 实现），所以一个 2 核 limit 的容器跑在 32 核节点上，上限仍按节点的核数计算。`MALLOC_ARENA_MAX` 环境变量对应 mallopt 的 `M_ARENA_MAX` 参数；mallopt(3) 记载这个参数从 glibc 2.10 起可通过 `--enable-experimental-malloc` 使用，从 2.15 起默认可用，有些旧版本的分配器对 arena 数没有上限[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)。

主 arena 用 `brk` 扩展的进程堆，其余 arena 各自用 `mmap` 申请独立的 heap。heap 的最大尺寸 `HEAP_MAX_SIZE` 是 `DEFAULT_MMAP_THRESHOLD_MAX` 的 2 倍[[12]](https://github.com/bminor/glibc/blob/master/malloc/arena.c)，后者在 64 位上是 4 × 1024 × 1024 × `sizeof(long)` 字节[[2]](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)，即 32 MiB，所以每个 heap 最多 64 MiB。这 64 MiB 先作为地址空间保留，被写到的页才计入 RSS。arena 一多，虚拟内存（VSZ）先涨：Hadoop 的 HADOOP-7154 议题记录过一个 DataNode 进程用了 14GB 虚拟内存，驻留集只有 300M，并建议用 `MALLOC_ARENA_MAX` 限制 arena 数[[13]](https://issues.apache.org/jira/browse/HADOOP-7154)，按 1 GB = 1024 MB 粗算两者相差约 48 倍。VSZ 本身不计入 cgroup 内存，但会让按虚拟内存做检查的系统误报。

### 2.2 算例一：默认 arena 与 MALLOC_ARENA_MAX=2

`calc/04.py` 的 `arena_rss_model()` 用一个简化模型比较两种配置。示意参数：32 核节点，48 个工作线程，原生在用 768 MiB；每个线程不定期做一次 32 MiB 的突发分配，用完即释放；同一时刻最多有 8 个线程在突发；突发释放后有 0.75 的比例因碎片和堆顶规则留在 RSS 里（空闲滞留比例）。

模型的关键假设：默认配置下每个线程最终各占一个 arena，各 arena 的突发高水位互不复用，所以额外持有量是 arena 数乘单次突发；限到 2 个 arena 后，不同线程的突发轮流使用这 2 个 arena，彼此复用已释放的块，额外持有量取决于同时突发的线程数，与总线程数无关。

$$R_{default} = A \times B, \quad A = \min(T,\ 8 \times n_{cpu})$$

$$R_{capped} = C \times B$$

其中 $`A`$ 是 arena 数，$`B`$ 是单次突发，$`C`$ 是同时突发的线程数，$`R_{capped}`$ 对应 `MALLOC_ARENA_MAX=2`。代入后：默认配置的 arena 上限 256，实际 48 个；突发高水位 768 + 48 × 32 = 2304 MiB；稳态驻留 768 + 0.75 × 1536 = 1920 MiB，其中 1152 MiB 是空闲滞留。限到 2 个 arena 后，高水位 768 + 8 × 32 = 1024 MiB，稳态 960 MiB，空闲滞留 192 MiB。稳态之比 2.0 倍，高水位之比 2.25 倍。地址空间方面，默认配置的 47 个非主 arena 各保留一个 64 MiB 的 heap，合计 3008 MiB；2 个 arena 只有 64 MiB。

![arena 限到 2 个后稳态驻留减半](assets/04-native-allocators-offheap/fig-05.svg)

模型里「每线程一个 arena」偏保守。Cloudflare 观察到的是约 25 个线程对应 60–80 个 arena[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)，即每个线程 2.4–3.2 个 arena。按上文的选择顺序推断，线程在不同时刻抢锁失败，会依次落到不同的 arena 上，此时额外持有量比本模型还大。

这个模型也解释了 mallopt(3) 那句取舍：arena 越多，每个线程的争用越低，内存用量越高[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)。Speedshop 的文章转述过 Heroku 工程师在 Cedar-14 栈（glibc 2.19）上的测试：以 arena 引入前的内存为 1 倍，不限 arena 时为 1.73 倍，`MALLOC_ARENA_MAX=1` 为 0.86，`MALLOC_ARENA_MAX=2` 为 0.87。文章转述默认 arena 行为让执行时间减少 10%，内存增加 75%[[14]](https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html)。这组数字是二手转述，原始测试没有公开，引用时按此标注。

### 2.3 算例二：堆顶一个小对象锁住整段空洞

第二种滞留与线程数无关，单线程也会发生。glibc 的主堆通过 `brk` 向上增长，归还时只能把堆顶的连续空闲部分用负的 `sbrk` 还回去：`malloc.c` 里 `systrim` 的注释写的是「如果 malloc 池的高端有未用内存」才归还[[2]](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)，mallopt(3) 也写明 heap 只有在顶端的内存被释放时才能收缩[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)。Cloudflare 的文章举过一个具体例子：堆顶一个 1kb 的块，挡住了下面 140kb 的空闲内存[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。

`top_lock_model()` 把这个现象放大成一个批处理场景（示意）：一批任务交替分配 16384 对内存，每对是一个 64 KiB 的临时缓冲和一个 512 B 的常驻对象，然后释放全部缓冲，只留常驻对象。64 KiB 小于 `M_MMAP_THRESHOLD` 的初始值 128 × 1024 字节，所以缓冲也从堆上分配[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)。

计算：仍在用的只有 16384 × 512 B = 8 MiB；堆的占用是 16384 × (64 KiB + 512 B + 两个块头)，合计 1032.50 MiB，其中 1024 MiB 是空洞，占用是在用量的 129 倍。堆顶是最后一个常驻对象，`systrim` 一页也还不回去。`malloc_trim` 不受这条限制：glibc 2.8 起它会释放所有 arena 中所有含整页空闲的块，2.8 之前只释放主 arena 堆顶的内存[[4]](https://man7.org/linux/man-pages/man3/malloc_trim.3.html)。每个空洞两端各有一部分不足整页，模型按每个空洞损失约一页估算，`malloc_trim` 能还回 960 MiB，之后驻留 72.50 MiB。

![堆顶一个小对象让 1024 MiB 空洞留在 RSS](assets/04-native-allocators-offheap/fig-06.svg)

Cloudflare 的文章还纠正了一个流传很久的说法：`free` 不会自动调用 `malloc_trim`，man page 里的相关描述是一个存在了 15 年以上的错误，现已修正[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。所以应用不主动调用，就只有堆顶收缩这一条路。

### 2.4 旋钮与代价：arena 上限、mmap 阈值与 malloc_trim

glibc 有三类旋钮，每个都有代价。

第一类是 arena 上限。`MALLOC_ARENA_MAX=2` 或 4 是最常见的处置，HADOOP-7154 建议在 `hadoop-env.sh` 里设为 4[[13]](https://issues.apache.org/jira/browse/HADOOP-7154)，Heroku 从 2019 年起对新应用默认设为 2[[15]](https://devcenter.heroku.com/articles/tuning-glibc-memory-behavior)。代价是锁争用，2.2 节的 Speedshop 转述里，执行时间的收益基本被抵消[[14]](https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html)。服务对分配延迟敏感时，先在一个实例上比较 P99。

第二类是 mmap 阈值与收缩阈值。`M_MMAP_THRESHOLD` 初始值 128 × 1024 字节，但默认是动态的：释放一个大于当前阈值、不超过 `DEFAULT_MMAP_THRESHOLD_MAX` 的块时，阈值上调到这个块的大小，收缩阈值同时调到 mmap 阈值的 2 倍。只要显式设置了 `M_TRIM_THRESHOLD`、`M_TOP_PAD`、`M_MMAP_THRESHOLD`、`M_MMAP_MAX` 中的任一个，动态调整就关闭[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)。动态上调的后果是：程序释放过一次 1 MiB 的 mmap 块后，后续的 1 MiB 分配改从堆上拿，堆顶问题随之扩大（推断，依据是上述动态规则）。固定 `MALLOC_MMAP_THRESHOLD_` 能让大块始终走 `mmap`、释放即归还，代价是每次分配都是系统调用和缺页。`malloc.c` 里收缩阈值的默认值是 128 × 1024 字节[[2]](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)。

第三类是定期 `malloc_trim(0)`。它能还回空洞里的整页，但要遍历各 arena 并持锁，调用频率和时机由应用决定；被还回去的页下次再用时要重新缺页。Cloudflare 把定期调用 `malloc_trim` 列为改善 glibc 内存用量的手段之一[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。

## 第 3 章 · jemalloc 与 TCMalloc：用时间和缓存上限换碎片

替换分配器是第 2 章问题的另一条出路。jemalloc 和 TCMalloc 都按大小分级管理对象、都有线程或 CPU 级缓存，区别在于怎样把空闲页还给内核：jemalloc 按时间衰减，TCMalloc 由后台线程按速率释放。两者都把「还多快」做成了可调参数，也都在文档里写明这是 CPU 与内存之间的取舍。

### 3.1 jemalloc：size class、arena 与 dirty/muzzy 两段衰减

jemalloc 最早是 Jason Evans 在 2005 年为一个语言运行时写的分配器，后来并入 FreeBSD 的 libc；2007 年底被 Firefox 3.0 用来解决 Windows 上的碎片问题，2009 年起在 Facebook 的服务器上演进[[16]](https://github.com/jemalloc/jemalloc/wiki/Background)。Facebook 2011 年的文章说明了碎片在运维上的分量：碎片让内存每天增长 1 GiB 的话，只留少量余量的应用几天内就会失败[[17]](https://engineering.fb.com/2011/01/03/core-infra/scalable-memory-allocation-using-jemalloc/)。

三个设计点决定了 jemalloc 的碎片行为。size class 方面，每翻一倍大小设 4 个级别，除最小的几级外，内部碎片被限制在约 20% 以内[[5]](https://jemalloc.net/jemalloc.3.html)。arena 方面，默认 arena 数是 CPU 数的 4 倍，单 CPU 时为 1[[5]](https://jemalloc.net/jemalloc.3.html)，32 核节点上是 128 个，是 glibc 上限 256 的一半；jemalloc 的调优指南同样提醒，arena 各自独立管理内存，数量多会增加整体碎片，并行度不高时可以调小[[18]](https://github.com/jemalloc/jemalloc/blob/dev/TUNING.md)。归还方面，jemalloc 5.0.0（2017 年 6 月 13 日）引入两段衰减：空闲页从 dirty 变成 muzzy，再变成 clean，第一段依赖 `madvise(MADV_FREE)` 语义[[19]](https://github.com/jemalloc/jemalloc/blob/dev/ChangeLog)；5.2.0（2019 年 4 月 2 日）把 muzzy 衰减默认关闭[[19]](https://github.com/jemalloc/jemalloc/blob/dev/ChangeLog)。

当前的 5.4.0 手册对 `dirty_decay_ms` 的定义是：从一批未用的 dirty 页产生，到等量 dirty 页被清除或复用的大致时间，默认 10 秒；清除按一条起点和终点速率都为零的 S 形衰减曲线逐步进行，设为 0 表示立即清除，-1 表示不清除[[5]](https://jemalloc.net/jemalloc.3.html)。muzzy 衰减默认关闭，即衰减时间为 0，muzzy 页一产生就被清除[[5]](https://jemalloc.net/jemalloc.3.html)。这条 S 形曲线在源码里是 smoothstep 族中的 smootherstep 变体，即 $`6x^5 - 15x^4 + 10x^3`$，在 $`0 \le x \le 1`$ 上从 0 增长到 1[[20]](https://github.com/jemalloc/jemalloc/blob/dev/include/jemalloc/internal/smoothstep.h)。

![dirty_decay_ms 决定空闲页还能留多久](assets/04-native-allocators-offheap/fig-08.svg)

`decay_curve()` 按这条曲线算出释放后仍驻留的 dirty 页比例（x 取 0 s、5 s、10 s … 30 s）。衰减时间 1000 ms 时，5 s 后已降到 0；默认 10000 ms 时，5 s 时还剩 50%，10 s 时归零；30000 ms 时，5 s 剩 96.5%，10 s 剩 79%，15 s 剩 50%，20 s 剩 21%，25 s 剩 3.5%，30 s 归零。0 时刻三条曲线都是 100%。

衰减由谁推进也有讲究。不开后台线程时，清除工作夹在应用线程的分配调用里完成；jemalloc 的调优指南说明，开启 `background_thread` 能把清除挪到专门的后台线程，一般会改善应用线程的尾延迟，也避免应用空闲时清除被意外推迟[[18]](https://github.com/jemalloc/jemalloc/blob/dev/TUNING.md)。手册里 `opt.background_thread` 默认关闭[[5]](https://jemalloc.net/jemalloc.3.html)。

### 3.2 算例三：dirty_decay_ms 与缺页开销

`decay_tradeoff()` 把衰减时间换算成两项代价。示意负载：每 10 s 一次突发，分配 512 MiB 并写满，随即释放。释放后的页按上面的曲线衰减；下一次突发到来时，已被清除的页要重新缺页，未清除的直接复用。缺页次数是被清除的比例乘 512 MiB 除以 4 KiB，单次缺页的内核开销按 1 µs 计（示意）。muzzy 衰减按默认关闭处理。

| dirty_decay_ms | 平均多占内存 | 下次突发前已清除 | 每次突发缺页数 | 缺页耗时/次突发 | 折合 CPU |
|---|---|---|---|---|---|
| 0 | 0.0 MiB | 100.0% | 131072 | 131.1 ms | 13.11 ms/s |
| 1000 | 25.6 MiB | 100.0% | 131072 | 131.1 ms | 13.11 ms/s |
| 10000（默认） | 256.0 MiB | 100.0% | 131072 | 131.1 ms | 13.11 ms/s |
| 30000 | 481.4 MiB | 21.0% | 27509 | 27.5 ms | 2.75 ms/s |
| -1 | 512.0 MiB | 0.0% | 0 | 0.0 ms | 0.00 ms/s |

这张表的读法是看衰减时间与突发周期之比。默认的 10 s 恰好等于示意的突发周期：页在下一次突发前一刻被清除干净，平均多占 256.0 MiB 内存，缺页一次也没省，两头都吃亏。衰减时间远小于周期（1000 ms）时，缺页数相同，多占的内存只有 25.6 MiB；衰减时间取周期的 3 倍（30000 ms）时，下次突发前只清除了 21.0%，缺页降到 27509 次，代价是平均多占 481.4 MiB。jemalloc 调优指南给的方向与此一致：衰减时间是 CPU 与内存之间相当直接的取舍，偏重 CPU 的应用可以放宽衰减，例如 `dirty_decay_ms:30000,muzzy_decay_ms:30000`[[18]](https://github.com/jemalloc/jemalloc/blob/dev/TUNING.md)。

模型的局限：jemalloc 的实际实现按 epoch 离散推进，清除量取决于后台线程或分配调用的时机，表中数字是连续曲线下的近似（推断，依据是手册把衰减时间称为「大致时间」）。1 µs 的缺页开销是示意值，大页、NUMA 和内存清零成本都会改变它。放进预算式时，用 `dirty_decay_ms` 对应的平均多占内存修正 $`R_{alloc}`$，用峰值时刻的值修正高水位。

### 3.3 TCMalloc：per-CPU 缓存与后台释放

TCMalloc 的设计文档回顾了早期的每线程缓存：内存占用随线程数增长，线程多时要么总缓存很大，要么每个线程的缓存小得没用；后来 TCMalloc 支持 per-CPU 模式，每个逻辑 CPU 一份缓存，依赖 Linux 的可重启序列 rseq 实现[[21]](https://google.github.io/tcmalloc/design.html)。小对象映射到 60–80 个 size class，例如 12 字节的请求向上取整到 16 字节[[21]](https://google.github.io/tcmalloc/design.html)。per-CPU 缓存让缓存总量跟着 CPU 数走，不再跟着线程数走，这正是第 2 章 arena 模型里缺的那一点。

TCMalloc 的碎片来自另一个地方。调优文档举例：申请 512 字节时，整页都会划给 512 字节的对象，页大小 4KiB 时一页放 8 个，256KiB 时放 512 个，这一页在全部对象释放前不能挪作他用[[6]](https://google.github.io/tcmalloc/tuning.html)。文档还说明，CentralFreeList 等内部结构里的内存不能被释放[[6]](https://google.github.io/tcmalloc/tuning.html)。

归还由后台线程完成：运行 `ProcessBackgroundActions()` 的后台线程按设定的速率从页堆释放内存[[6]](https://google.github.io/tcmalloc/tuning.html)。文档列出过快释放的两个缺点：被释放的内存可能马上又要用，重新缺页有成本；小粒度释放会拆散大页，带来 TLB 未命中的性能损失[[6]](https://google.github.io/tcmalloc/tuning.html)。文档同时提醒，释放速率解决不了内存用量问题，作业要按峰值配置内存以避免 OOM，按速率释放只会让应用的占用从峰值逐渐降下来，不会让峰值本身变小[[6]](https://google.github.io/tcmalloc/tuning.html)。

大页这一点在 TCMalloc 后来的演进里成了重点。OSDI 2021 的 TEMERAIRE 论文给 TCMalloc 加入了感知大页的内存布局，在 8 个应用上把每秒请求数提高 7.7%，RAM 用量降低 2.4%[[22]](https://www.usenix.org/conference/osdi21/presentation/hunter)。对容器内存预算来说，这说明分配器的目标不只有省内存，大页覆盖率与碎片之间也要权衡。

### 3.4 替换分配器的注意事项

替换的常见做法是用 `LD_PRELOAD` 预加载分配器的共享库，Flink 在 FLINK-19125 里验证 jemalloc 的方式就是安装 `libjemalloc-dev` 后设置 `LD_PRELOAD`[[23]](https://issues.apache.org/jira/browse/FLINK-19125)。jemalloc 的参数可以通过 `MALLOC_CONF` 环境变量传入[[5]](https://jemalloc.net/jemalloc.3.html)。三点风险值得在灰度时盯住。

- **兼容性**：Mike Perham 2018 年的文章提到 jemalloc 与 Alpine Linux 有过兼容问题，基于 Alpine 的 Ruby 镜像可能出现段错误或栈溢出，建议上线前充分测试[[24]](https://www.mikeperham.com/2018/04/25/taming-rails-memory-bloat/)。
- **统计口径变化**：换分配器后，`malloc_stats`、`mallinfo` 一类 glibc 接口不再反映真实情况（推断，依据是它们统计的是 glibc 自己的 arena），要改看新分配器的统计。jemalloc 的 `stats.resident` 包括分配器元数据、在用页和未用的 dirty 页[[5]](https://jemalloc.net/jemalloc.3.html)，所以它与 `stats.allocated` 之差就是 jemalloc 持有的空闲与元数据；`opt.stats_print` 打开后会在进程退出时打印统计[[5]](https://jemalloc.net/jemalloc.3.html)。
- **峰值不变**：Redis 文档对 jemalloc 下的行为说得很清楚：写入 5GB 数据再删掉 2GB，RSS 大概仍在 5GB 左右，Redis 自己报告的用量约 3GB；内存要按峰值配置；峰值远大于当前用量时，碎片率这个指标不可靠[[25]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)。

![三种分配器用不同办法归还空闲页](assets/04-native-allocators-offheap/fig-07.svg)

三种分配器的默认取舍可以这样对照：glibc 靠堆顶收缩和 `malloc_trim`，多线程扩展靠 arena，上限 8 × 核数；jemalloc 默认 arena 数为 4 × CPU 数，空闲页按 10 s 的 `dirty_decay_ms` 衰减；TCMalloc 用 per-CPU 缓存，后台线程按速率释放页堆。图中的数字都是默认配置，不是推荐值。哪种更省，取决于负载的分配模式；Ruby 社区的公开文章里，Perham 转引的一个例子是 40GB 的 Sidekiq 进程换 jemalloc 后降到 9GB[[24]](https://www.mikeperham.com/2018/04/25/taming-rails-memory-bloat/)，这是单个用户的报告，不能当作一般结论。

核对进程当前加载的分配器，以及在灰度实例上带统计开关预加载 jemalloc，可执行：

```bash
# Check which allocator shared library and malloc env vars a live process uses
grep -E 'jemalloc|tcmalloc' /proc/<pid>/maps | head -n 3
tr '\0' '\n' < /proc/<pid>/environ | grep -E '^(LD_PRELOAD|MALLOC_)'
# Launch a canary with jemalloc decay tuning and exit stats enabled
LD_PRELOAD=/usr/lib/x86_64-linux-gnu/libjemalloc.so.2 \
  MALLOC_CONF="dirty_decay_ms:5000,muzzy_decay_ms:0,background_thread:true,stats_print:true" ./app
```

## 第 4 章 · RSS 的口径陷阱：MADV_FREE、tmpfs 与页缓存

前三章讨论的是分配器持有多少内存。本章讨论另一类偏差：分配器已经归还的页，内核可能还记在 RSS 里；进程 RSS 里根本没有的页，cgroup 可能照样计入。前者让人误以为泄漏，后者让人找不到 OOM 的原因。

### 4.1 MADV_FREE 与 MADV_DONTNEED：已释放的页仍在 RSS 里

分配器把空闲页还给内核主要靠 `madvise`。`MADV_DONTNEED` 立即解除映射，之后再访问这段地址会得到按需填零的新页[[26]](https://man7.org/linux/man-pages/man2/madvise.2.html)。`MADV_FREE` 从 Linux 4.5 开始提供，含义是应用不再需要这些页，内核可以释放它们，但释放可以推迟到出现内存压力时[[26]](https://man7.org/linux/man-pages/man2/madvise.2.html)。在没有 swap 的系统上，Linux 4.12 之前 `MADV_FREE` 会立即释放，不论有没有内存压力[[26]](https://man7.org/linux/man-pages/man2/madvise.2.html)，所以不开 swap 的节点要到 4.12 起才会出现推迟释放。

推迟的页记在 `smaps` 的 `LazyFree` 字段：被 `MADV_FREE` 标记的内存不会在 `madvise` 时立即释放，内存压力下如果页是干净的才被释放[[10]](https://docs.kernel.org/filesystems/proc.html)。cgroup v2 的 `memory.stat` 有两个对应计数，`pglazyfree` 是推迟到内存压力时再释放的页数，`pglazyfreed` 是已被回收的 lazyfree 页数[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。

![MADV_FREE 让已释放的页留在 RSS 里](assets/04-native-allocators-offheap/fig-09.svg)

Go 运行时在这件事上来回改过一次。Go 1.12 在 Linux 上改用 `MADV_FREE` 释放未用内存，发行说明写明这样更高效，但报告的 RSS 可能偏高，内核会在需要时回收，想恢复 1.11 的行为可以设 `GODEBUG=madvdontneed=1`[[7]](https://go.dev/doc/go1.12)。golang/go#42330 议题（2020 年 11 月）总结了这个选择的代价：`top` 等监控工具的统计让人困惑，按内存用量做决策的管理系统也配合不好[[27]](https://github.com/golang/go/issues/42330)。Go 1.16 随后把默认改回用 `MADV_DONTNEED` 及时归还，发行说明说这样 RSS 等进程级统计能更准确地反映实际用量[[8]](https://go.dev/doc/go1.16)。Go 运行时内存本身的机制见 [RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)。

`MADV_FREE` 的页会不会导致 OOM？cgroup 到达 `memory.max` 时先回收，干净的 lazyfree 页可以被回收，`pglazyfreed` 正是这类回收的计数，按 proc 与 cgroup v2 文档对 `LazyFree`、`pglazyfreed` 的说明推断，它们本身一般不会把进程推过 limit。它们造成的问题在监控侧：按 RSS 告警、按内存扩容或驱逐的系统会把这部分当成真实占用。jemalloc 的 muzzy 阶段同样依赖 `MADV_FREE`[[19]](https://github.com/jemalloc/jemalloc/blob/dev/ChangeLog)，muzzy 衰减在 5.2.0 起默认关闭[[19]](https://github.com/jemalloc/jemalloc/blob/dev/ChangeLog)，所以默认配置下 jemalloc 的这部分偏差较小（推断，依据是默认配置不经过 muzzy 阶段）。

### 4.2 tmpfs、共享内存与页缓存怎样进入 memory.current

另一类偏差方向相反。cgroup v2 的 `file` 分项包括 tmpfs 与共享内存，`shmem` 分项专门统计 tmpfs、shm 段和共享匿名映射这类以 swap 为后备的缓存数据[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。这些页不属于任何一个进程的私有匿名内存，进程的 `Anonymous` 里看不到，却实实在在算进 `memory.current`。

Kubernetes 的资源管理文档写明，kubelet 把 tmpfs 类型的 `emptyDir` 卷计为容器的内存用量，不计为本地临时存储[[9]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)；`emptyDir` 不设 `sizeLimit` 时，内存型卷最多可以用到 Pod 的内存上限[[9]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。第 1 章示意服务里 512 MiB 的 tmpfs 就是这一项：它在任何进程的 RSS 里都不出现，却占了 4096 MiB limit 的 12.5%。

普通页缓存的情况不同。按 cgroup 文档对 `memory.max` 的说明（用量无法压低时才触发 OOM）推断，干净的文件页在 cgroup 压力下可以回收，一般不是 OOM 的直接原因。已修改尚未回写的部分记在 `memory.stat` 的 `file_dirty`[[11]](https://docs.kernel.org/admin-guide/cgroup-v2.html)，要先回写才能回收。页缓存与回收的内核机制见 SYS-03，cgroup 水线见 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)。

### 4.3 一张对照表：从 smaps_rollup 到 memory.current

把前面四层口径落到具体文件和字段上：

| 想知道的量 | 读哪里 | 读数里包括 | 读数里不包括 |
|---|---|---|---|
| 语言堆 | JFR、NMT、pprof | GC 管理的对象 | 原生库、分配器空闲 |
| 分配器持有 | jemalloc `stats.resident`；glibc `malloc_stats` | 在用、空闲、元数据 | tmpfs、其他分配器 |
| 进程驻留 | `/proc/<pid>/smaps_rollup` 的 `Rss` | 匿名页、文件映射、`LazyFree` | 未映射的 tmpfs 文件 |
| 待回收 | `smaps_rollup` 的 `LazyFree`（当前未回收量）；`memory.stat` 的 `pglazyfree` / `pglazyfreed`（累计页事件计数） | `LazyFree` 含 `MADV_FREE` 后当前尚未回收的页；`pglazyfree` 为累计推迟页数 | 已 `MADV_DONTNEED` 的页 |
| cgroup 用量 | `memory.current`、`memory.peak` | `anon`、`file`（含 tmpfs）、内核内存 | 别的 cgroup |
| tmpfs | `memory.stat` 的 `shmem`；`df` 看挂载点 | tmpfs、shm 段、共享匿名映射 | 进程私有匿名页 |

排障顺序与这张表从下往上对应：先看 `memory.peak` 是否贴近 limit，再看 `memory.stat` 里 `anon` 与 `shmem` 各占多少；`anon` 是大头时，比较进程 `Rss` 与语言堆，差值减去已知的非堆，剩下的就是原生在用加分配器持有，最后用分配器的统计或 `malloc_trim` 实验把两者分开。

现场把进程 `smaps_rollup`、`pmap` 汇总与 cgroup v2 分项拉齐时，可用下面这组命令：

```bash
# Compare process RSS/LazyFree/Shmem against cgroup v2 peak and memory.stat
grep -E '^(Rss|Pss|Anonymous|LazyFree|Shmem):' /proc/<pid>/smaps_rollup
cat /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.current
grep -E '^(anon|file|shmem|file_dirty|pglazyfree|pglazyfreed) ' /sys/fs/cgroup/memory.stat
# Inspect extended mapping summary totals via pmap
pmap -X <pid> | tail -n 5
```

## 第 5 章 · 典型故障与公开事故：RocksDB 碎片、Flink TaskManager 与 Ruby 进程膨胀

本章三个公开案例都指向 glibc 多 arena 碎片，分别来自运营方博客、开源社区议题和平台厂商公告，第四个是示意。三者的共同点是：先被当作内存泄漏排查，堆剖析或语言堆指标都正常，换分配器或限 arena 后问题消失。

### 5.1 【公开事故】Cloudflare 2021：Quicksilver 迁到 RocksDB 后，堆只有 RSS 的三分之一

Cloudflare 工程博客 2021 年 2 月 3 日的文章记录了配置分发系统 Quicksilver 迁移存储引擎到 RocksDB 时发现的内存问题：迁移后内存用量明显上升，启动后约 15GB，之后连续多天稳定增长，直到约 30GB 才不再上涨[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)，涨到启动时的 2.0 倍。团队先按内存泄漏排查，堆剖析的结果是堆大小比操作系统报告的 RSS 小将近三倍[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。应用没有用到的内存「丢」在系统和应用之间，指向分配器。团队有多个服务用 TCMalloc，于是在几个实例上换成 TCMalloc 测试，内存用量明显改善[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。

文章随后解释了原因。服务通常约有 25 个线程，观察到 malloc 分配了 60–80 个 arena；arena 彼此独立，一个 arena 里释放的内存不能被另一个 arena 复用；主堆又只能从顶端归还[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。文章的结论是多 arena 带来的碎片可能让内存用量高出 2–3 倍[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)。部署 TCMalloc 后内存用量降为原来的 1/2.5[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)，按 30GB 计约为 12GB。

两处细节与本篇其他来源有出入，引用时要注意。其一，文章把 `MALLOC_ARENA_MAX` 描述为每个核的 arena 数上限[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)，mallopt(3) 的说明是它直接设定 arena 数的上限，默认值 0 时才按 `M_ARENA_TEST` 的规则推算[[3]](https://man7.org/linux/man-pages/man3/mallopt.3.html)，本篇按 mallopt(3) 的口径。其二，文章开头说换分配器让内存消耗改善了将近三倍，结论部分写的是 2.5 倍[[1]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)，本篇取结论部分的数字。

这个案例对应第 2 章的两种机制：arena 数随线程争用增长，空闲内存困在各个 arena 和堆顶之下。RSS 在几天内缓慢上升然后趋平，也与 Speedshop 文章描述的特征一致：碎片带来的增长呈对数形状，泄漏是线性的[[14]](https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html)。这条区分在排障时很实用：曲线趋平的多半先查分配器，持续线性上涨的先查泄漏，后者见 [RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)。

### 5.2 【公开事件·审计报告】Apache Flink 2020：TaskManager 反复提交作业后内存增长至 OOM

Apache Flink 的 FLINK-18712 议题创建于 2020 年 7 月 25 日，影响版本 1.10.0，优先级 Critical。报告者使用 RocksDB 状态后端，复现步骤是把 RocksDB 的 block cache 调到例如 1G，启动作业，等 block cache 到达上限后重启作业，同时观察 TaskManager 的 k8s Pod working set；重复几次，内存持续上涨[[28]](https://issues.apache.org/jira/browse/FLINK-18712)。这个议题 2020 年 11 月 18 日以 Information Provided 关闭[[28]](https://issues.apache.org/jira/browse/FLINK-18712)。

后续调查在 FLINK-19125 里（创建于 2020 年 9 月 2 日）。描述写明：用户在 k8s session 集群上一次次提交使用 RocksDB 状态后端的作业，TaskManager 的内存持续增长，直到被 OOM killed。维护者用官方 Flink 镜像复现了这个问题，不论是否启用 managed memory；原因是 glibc 造成的内存碎片，不能顺利把内存还给内核。把 `MALLOC_ARENA_MAX` 限制为 2 可以缓解，改用 jemalloc 重新构建镜像后问题消失[[23]](https://issues.apache.org/jira/browse/FLINK-19125)。这个改进在 1.12.0 中修复，影响版本列为 1.11.1 与 1.12.0，2020 年 11 月 20 日解决[[23]](https://issues.apache.org/jira/browse/FLINK-19125)。发布说明写的是：Flink 的 docker 镜像改为默认使用 jemalloc 以减少内存碎片，用户可以给 `docker-entrypoint.sh` 传 `disable-jemalloc` 回到 glibc[[23]](https://issues.apache.org/jira/browse/FLINK-19125)。

Flink 文档里留下了两处对应的说明。内存排障页写道，开启内存控制后，若非堆内存在 savepoint 或全量 checkpoint 期间增长，可能是 glibc 内存分配器造成的，可以给 TaskManager 加环境变量 `MALLOC_ARENA_MAX=1`[[29]](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/memory/mem_trouble/)。Docker 部署页写道，Flink 引入 jemalloc 作为默认内存分配器来解决内存碎片问题，并说明可以用 `DISABLE_JEMALLOC=true` 切回 glibc[[30]](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/resource-providers/standalone/docker/)。

这起事件与第 1 章的预算式直接对应：RocksDB 的 block cache 是原生在用 $`N_{live}`$，作业每重启一次，RocksDB 实例关闭又重建，释放的内存留在 glibc 各个 arena 里，$`R_{alloc}`$ 逐次累积。这一推断来自复现步骤里每次重启后内存上涨、限 arena 或换 jemalloc 后消失的现象。它也说明了社区的处置顺序：先用环境变量限制 arena 数缓解，再把默认分配器换掉，并保留回退开关。

### 5.3 【厂商公告】Heroku 2019：新应用默认 MALLOC_ARENA_MAX=2

Heroku 的文档《Tuning glibc Memory Behavior》写道，自 2019 年 9 月 24 日起，新部署到 Heroku 的应用默认设置 `MALLOC_ARENA_MAX=2`；文档同时说明 64 位系统上 glibc 默认的内存池数是 CPU 核数的 8 倍，dyno 能看到的核数随 dyno 类型变化[[15]](https://devcenter.heroku.com/articles/tuning-glibc-memory-behavior)。

这条默认值的背景是 Ruby 生态多年的内存膨胀问题。Speedshop 2017 年的文章记录了一个客户的 Sidekiq 进程：启动时每个约 300MB，几个小时内慢慢涨到接近 1GB 后趋平；设置 `MALLOC_ARENA_MAX=2` 重启后，内存稳定在约 512MB[[14]](https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html)。Mike Perham 2018 年的文章说常见到 RSS 1–2GB 的 Sidekiq 进程，其中很大一部分是碎片，并建议在启动 Sidekiq 的地方都设 `MALLOC_ARENA_MAX=2`[[24]](https://www.mikeperham.com/2018/04/25/taming-rails-memory-bloat/)。

平台把这个值设成默认，意味着平台上的新应用都接受了 2.2 节提到的锁争用代价，换来更可预测的内存；依据 Speedshop 转述的测试推断，arena 限到 2 后速度收益基本消失[[14]](https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html)。对自建容器平台而言，这提供了一个可借鉴的做法：在基础镜像里设定 arena 上限，并在文档里写清楚怎样覆盖。

### 5.4 【示意】JNI 调用 RocksDB 的 Java 服务：堆 1 GiB、容器 4 GiB，流量高峰时 OOMKilled

以下为按机制构造的示意场景，数字为算例。

一个 Java 服务通过 JNI 使用 RocksDB 存放本地索引，部署参数沿用第 1 章。容器 limit 为 4096 MiB，`-Xmx` 为 1024 MiB，JVM 非堆 256 MiB，48 个工作线程，另有 512 MiB 内存型 `emptyDir` 存放临时文件；RocksDB 等原生库在用 768 MiB，节点 32 核，基础镜像未设 `MALLOC_ARENA_MAX`。

服务上线后，容器内存曲线在 3808 MiB 附近趋平，占 limit 的 93.0%。值班人员看到 JVM 堆监控一切正常，判断与内存无关。某天流量高峰，多个线程同时做大批量合并，`memory.peak` 记录到的峰值顶到 limit，容器被内核终止，退出码 137，`reason` 为 `OOMKilled`，没有堆转储。按 `container_budget()` 复算，突发时的合计是 4192 MiB，比 limit 多 96 MiB。

复盘按第 4 章的对照表进行。`memory.stat` 里 `shmem` 约 512 MiB，`anon` 占其余大部分。进程 `Rss` 约 3296 MiB，减去堆 1024 MiB、JVM 非堆 256 MiB 和线程栈 96 MiB 后剩下 1920 MiB，比原生库报告的 768 MiB 多出 1152 MiB，与 `arena_rss_model()` 的空闲滞留一致。`pmap` 里约 48 段 64 MiB 的匿名映射，与线程数接近。在一个实例上 `MALLOC_ARENA_MAX=2` 重启后，按 `arena_rss_model()` 的预期，稳态降到 2848 MiB，峰值 2912 MiB，占 limit 的 71.1%。

处置分三步：基础镜像设 `MALLOC_ARENA_MAX=2`，压测比较 P99 是否因锁争用变差；`emptyDir` 设 `sizeLimit`，并把它写进预算式的 $`F_{tmpfs}`$；监控增加 `memory.peak` 与 `shmem` 两条曲线，告警按峰值设。

## 第 6 章 · Runbook：堆外 RSS、分配器碎片与容器 OOM

- [ ] **确认被谁终止**：执行 `kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`。`reason` 为 `OOMKilled`、`exitCode` 为 137 时按本 Runbook 继续，日志里有语言层的 OOM 错误时先按 RT-01 至 RT-03 处理。
- [ ] **看峰值不看均值**：`cat /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.current`（在容器内）；峰值超过 limit 的 90%（示意阈值）而均值曲线不到 80%，则问题出在突发高水位，后续计算都用峰值。
- [ ] **拆 cgroup 分项**：`grep -E '^(anon|file|shmem|file_dirty) ' /sys/fs/cgroup/memory.stat`；`shmem` 超过 limit 的 10%（示意阈值）先查 tmpfs 与共享内存，`anon` 占大头再往下查进程。
- [ ] **查 tmpfs 卷**：`df -h -t tmpfs` 与 Pod 规格里 `emptyDir.medium: Memory`；没有 `sizeLimit` 的内存型卷，补上 `sizeLimit` 并计入预算式的 $`F_{tmpfs}`$。
- [ ] **进程驻留拆分**：`grep -E '^(Rss|Anonymous|LazyFree|Shmem)' /proc/<pid>/smaps_rollup`；`LazyFree` 超过 `Rss` 的 10%（示意阈值）转 4.1 节，先确认是否只是监控口径问题。
- [ ] **语言堆对照**：JVM 用 `jcmd <pid> VM.native_memory summary`，Go 用 `runtime/metrics`；`Rss` 减去语言堆与已知非堆后的差值超过 limit 的 25%（示意阈值），或几天内持续上涨后趋平，按分配器碎片处理；持续线性上涨按泄漏转 RT-19。
- [ ] **识别分配器**：`grep -E 'jemalloc|tcmalloc' /proc/<pid>/maps | head -1` 与 `tr '\0' '\n' < /proc/<pid>/environ | grep -E 'LD_PRELOAD|MALLOC_'`；两者都没有则是 glibc，继续下一条。
- [ ] **数 arena**：用 `ls /proc/<pid>/task | wc -l` 取线程数、`nproc` 取节点 CPU 数，`pmap -x <pid> | awk '$2>=60000 && $2<=65536' | wc -l` 粗估 64 MiB heap 段数（按 `HEAP_MAX_SIZE` 64 MiB 推断）。段数接近或超过线程数且未设 `MALLOC_ARENA_MAX` 时，先在一个实例上设为 2 或 4，比较 `memory.peak` 与 P99。
- [ ] **验证堆顶碎片**：在摘流的单个实例上 `gdb -p <pid> -batch -ex 'call (int)malloc_trim(0)'`，比较前后的 `Rss`；下降超过 30%（示意阈值）说明有大量整页空闲困在堆中，考虑定期 `malloc_trim` 或固定 `MALLOC_MMAP_THRESHOLD_`。gdb 附加期间进程暂停，不在承接流量的实例上做。
- [ ] **jemalloc 统计**：用 `MALLOC_CONF=stats_print:true` 在退出时打印统计，或在应用内读 `stats.resident` 与 `stats.allocated`。两者之比超过 1.5（示意阈值）时，把实测突发周期代入 `python3 calc/04.py` 的 `decay_tradeoff()`；衰减时间接近周期时改为远小于或约 3 倍于周期，并考虑 `background_thread:true`。
- [ ] **TCMalloc 释放速率**：确认是否设置了后台释放速率；峰值超过 limit 时调释放速率无效，按峰值提高 limit 或削峰，文档原话是作业要按峰值配置内存。
- [ ] **Go 的 RSS 偏高**：`go version` 低于 1.16 且 `LazyFree` 明显时，设 `GODEBUG=madvdontneed=1` 让 RSS 反映真实用量；1.16 及以后默认已是 `MADV_DONTNEED`。
- [ ] **复算预算**：把实测的堆、非堆、线程栈、tmpfs、原生在用和分配器高水位代入 `python3 calc/04.py` 的 `container_budget()`；峰值合计超过 limit，或稳态超过 limit 的 85%（示意阈值），先限 arena 或换分配器，再考虑提高 limit。

## 延伸阅读

- 本书上一篇：[RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md)，Python 与 Node.js 的原生扩展同样经过本篇的分配器。
- 本书：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，JVM 堆与非堆的预算式和 NMT 用法。
- 本书：[RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)，Go 运行时的内存归还与 `GOMEMLIMIT`。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，区分泄漏与碎片之后的取证方法。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：内核侧的页回收、大页与 OOM Killer。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：`memory.current`、`memory.max` 与内存水线。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)：WorkingSet 口径与容器 OOM 归因。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：持续剖析基础设施，可用于定位原生分配热点。
- [DATA-14｜缓存与流存储｜内存缓存高可用：Redis 单线程阻塞、大 Key/热 Key、穿透击穿雪崩、fork 写时拷贝与槽迁移](https://zyaochen.github.io/sre-data/14-redis-cache-anomalies/)：Redis 在 jemalloc 之上的内存行为与 fork 写时拷贝。

## 参考文献

[1] Dmitry Vorobev. The effect of switching to TCMalloc on RocksDB memory use, The Cloudflare Blog (2021) [https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)

[2] GNU C Library. malloc/malloc.c source (2026) [https://github.com/bminor/glibc/blob/master/malloc/malloc.c](https://github.com/bminor/glibc/blob/master/malloc/malloc.c)

[3] Linux man-pages project. mallopt(3), Linux manual page (2026) [https://man7.org/linux/man-pages/man3/mallopt.3.html](https://man7.org/linux/man-pages/man3/mallopt.3.html)

[4] Linux man-pages project. malloc_trim(3), Linux manual page (2026) [https://man7.org/linux/man-pages/man3/malloc_trim.3.html](https://man7.org/linux/man-pages/man3/malloc_trim.3.html)

[5] Jason Evans et al. JEMALLOC(3), jemalloc 5.4.0 manual (2026) [https://jemalloc.net/jemalloc.3.html](https://jemalloc.net/jemalloc.3.html)

[6] Google. Performance Tuning TCMalloc (2026) [https://google.github.io/tcmalloc/tuning.html](https://google.github.io/tcmalloc/tuning.html)

[7] The Go Authors. Go 1.12 Release Notes (2019) [https://go.dev/doc/go1.12](https://go.dev/doc/go1.12)

[8] The Go Authors. Go 1.16 Release Notes (2021) [https://go.dev/doc/go1.16](https://go.dev/doc/go1.16)

[9] Kubernetes. Resource Management for Pods and Containers (2026) [https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)

[10] The Linux Kernel documentation. The /proc Filesystem (2026) [https://docs.kernel.org/filesystems/proc.html](https://docs.kernel.org/filesystems/proc.html)

[11] The Linux Kernel documentation. Control Group v2 (2026) [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[12] GNU C Library. malloc/arena.c source (2026) [https://github.com/bminor/glibc/blob/master/malloc/arena.c](https://github.com/bminor/glibc/blob/master/malloc/arena.c)

[13] Todd Lipcon. HADOOP-7154: Should set MALLOC_ARENA_MAX in hadoop-config.sh, Apache JIRA (2011) [https://issues.apache.org/jira/browse/HADOOP-7154](https://issues.apache.org/jira/browse/HADOOP-7154)

[14] Nate Berkopec. Malloc Can Double Multi-threaded Ruby Program Memory Usage, Speedshop (2017) [https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html](https://www.speedshop.co/2017/12/04/malloc-doubles-ruby-memory.html)

[15] Heroku. Tuning glibc Memory Behavior, Heroku Dev Center (2025) [https://devcenter.heroku.com/articles/tuning-glibc-memory-behavior](https://devcenter.heroku.com/articles/tuning-glibc-memory-behavior)

[16] jemalloc project. Background, jemalloc wiki (2026) [https://github.com/jemalloc/jemalloc/wiki/Background](https://github.com/jemalloc/jemalloc/wiki/Background)

[17] Jason Evans. Scalable memory allocation using jemalloc, Engineering at Meta (2011) [https://engineering.fb.com/2011/01/03/core-infra/scalable-memory-allocation-using-jemalloc/](https://engineering.fb.com/2011/01/03/core-infra/scalable-memory-allocation-using-jemalloc/)

[18] jemalloc project. TUNING.md (2026) [https://github.com/jemalloc/jemalloc/blob/dev/TUNING.md](https://github.com/jemalloc/jemalloc/blob/dev/TUNING.md)

[19] jemalloc project. ChangeLog (2026) [https://github.com/jemalloc/jemalloc/blob/dev/ChangeLog](https://github.com/jemalloc/jemalloc/blob/dev/ChangeLog)

[20] jemalloc project. include/jemalloc/internal/smoothstep.h source (2026) [https://github.com/jemalloc/jemalloc/blob/dev/include/jemalloc/internal/smoothstep.h](https://github.com/jemalloc/jemalloc/blob/dev/include/jemalloc/internal/smoothstep.h)

[21] Google. TCMalloc : Thread-Caching Malloc, design notes (2026) [https://google.github.io/tcmalloc/design.html](https://google.github.io/tcmalloc/design.html)

[22] A.H. Hunter, Chris Kennelly, Paul Turner, Darryl Gove, Tipp Moseley, Parthasarathy Ranganathan. Beyond malloc efficiency to fleet efficiency: a hugepage-aware memory allocator, OSDI (2021) [https://www.usenix.org/conference/osdi21/presentation/hunter](https://www.usenix.org/conference/osdi21/presentation/hunter)

[23] Yun Tang. FLINK-19125: Avoid memory fragmentation when running flink docker image, Apache JIRA (2020) [https://issues.apache.org/jira/browse/FLINK-19125](https://issues.apache.org/jira/browse/FLINK-19125)

[24] Mike Perham. Taming Rails memory bloat (2018) [https://www.mikeperham.com/2018/04/25/taming-rails-memory-bloat/](https://www.mikeperham.com/2018/04/25/taming-rails-memory-bloat/)

[25] Redis. Memory optimization, Redis documentation (2026) [https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/)

[26] Linux man-pages project. madvise(2), Linux manual page (2026) [https://man7.org/linux/man-pages/man2/madvise.2.html](https://man7.org/linux/man-pages/man2/madvise.2.html)

[27] Austin Clements. runtime: default to MADV_DONTNEED on Linux, golang/go#42330 (2020) [https://github.com/golang/go/issues/42330](https://github.com/golang/go/issues/42330)

[28] Apache Flink. FLINK-18712: Flink RocksDB statebackend memory leak issue, Apache JIRA (2020) [https://issues.apache.org/jira/browse/FLINK-18712](https://issues.apache.org/jira/browse/FLINK-18712)

[29] Apache Flink. Troubleshooting (memory), Flink documentation (2026) [https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/memory/mem_trouble/](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/memory/mem_trouble/)

[30] Apache Flink. Docker Setup, Flink documentation (2026) [https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/resource-providers/standalone/docker/](https://nightlies.apache.org/flink/flink-docs-stable/docs/deployment/resource-providers/standalone/docker/)

---

上一篇：[RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md) · [目录](./README.md) · 下一篇：[RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md)
