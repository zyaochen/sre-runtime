# RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏

> Python 与 Node.js 进程被 OOMKilled 时，语言堆读数常常平稳，真实增长落在三处：fork 后被引用计数写脏的共享页、V8 托管堆外的 Buffer 与原生扩展，以及分配器持有未归还的空闲内存。
> 本文用同一条容器预算式复算 Gunicorn `preload_app` 失效、Node 默认 Old Space 推算、老生代回收螺旋与堆外内存增长四类现场，给出分流方法与排查清单。

## 核心结论

- **Python 多进程的内存大头是被写脏的共享页**：CPython 的循环回收器在一次回收中会触碰每个被跟踪对象的 `PyGC_Head`，抵消写时复制带来的共享[[1]](https://github.com/python/cpython/issues/75739)。示意算例中 8 个 worker 预加载 600 MiB 共享数据，每次全量 GC 写遍全部小对象时合计 5160 MiB，理想共享只需 1800 MiB，可用 `python3 calc/03.py` 的 `cow_budget()` 复算。
- **pymalloc 的 arena 只在全部 pool 空闲时才归还**：64 位构建的 arena 是 1 MiB[[2]](https://docs.python.org/3/c-api/memory.html)，一个存活的小对象就能留住整个 arena[[3]](https://github.com/python/cpython/blob/v3.13.0/Objects/obmalloc.c)；释放 2 GiB 的 64 B 对象、只留 0.01% 时，示意算例里仍有约 1650 个 arena 留在进程里。
- **Node 的默认 Old Space 上限按 cgroup 限额的一半计算，并有封顶**：Node 把 cgroup 限额和物理内存取较小者交给 V8[[4]](https://github.com/nodejs/node/blob/v26.x/src/api/environment.cc)，V8 再按一半计算并夹在 256 MiB 与 2048 MiB 之间（物理内存 ≥15 GiB 时封顶翻倍）[[5]](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc)。2 GiB 容器默认 1024 MiB，8 GiB 容器只有 2048 MiB；读不到 cgroup v2 的旧版本会按宿主机内存计算（推断）。
- **存活堆贴近上限时，回收时间占比先缓后急**：示意算例里 Old Space 上限 1024 MiB、晋升 100 MiB/s，存活占 80% 时 GC 时间占 28.6%，占 95% 时 65.5%；V8 在连续 4 次低效 Mark-Compact 后主动退出[[5]](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc)。
- **堆外内存不进 heapUsed**：`process.memoryUsage()` 的 `external` 只统计绑定在 JS 对象上的 C++ 对象[[6]](https://nodejs.org/api/process.html)，`tracemalloc` 只跟踪 Python 分配器[[7]](https://docs.python.org/3/library/tracemalloc.html)。Node.js #8871 的复现里 `heapUsed` 为 96.8 MiB 时 RSS 为 667.9 MiB，换 jemalloc 后 RSS 为 47.3 MiB[[8]](https://github.com/nodejs/node/issues/8871)。

本篇在「内存与回收」维度里接在 JVM（RT-01）和 Go（RT-02）之后，处理两个没有显式堆上限或上限由运行时自己推算的语言。CPython 没有可配置的堆上限，内存问题几乎都以内核 OOMKilled 结束；V8 有 Old Space 上限，但上限之外的 Buffer 与原生内存同样会把容器推过 limit。图 1 把两条路径放在一起：左边是三种分配来源，中间是运行时自己能看到的指标，右边是内核与 cgroup 实际计量的口径。

![两个运行时只统计自己的堆，内核按 RSS 计量](assets/03-python-node-memory-gc/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 2 GiB 容器里 `--max-old-space-size` 设多少、Python 开几个 worker | 容器预算式；Node 从 cgroup 推出默认堆上限 | `v8.getHeapStatistics()`、`memory.current`、`python3 calc/03.py` |
| 第 2 章 | 释放了大量对象 RSS 不降；preload 之后内存不省 | 引用计数、分代循环回收、pymalloc arena、fork 写时复制 | `gc` 模块、`/proc/<pid>/smaps_rollup`、`PYTHONMALLOCSTATS` |
| 第 3 章 | 事件循环周期性卡顿、吞吐下降后进程退出 | 分代堆、Scavenge 与 Mark-Compact、低效回收判定 | `--trace-gc`、`--heapsnapshot-near-heap-limit` |
| 第 4 章 | 语言堆平稳、RSS 上涨到 OOMKilled | Buffer 与 ArrayBuffer、Node-API 外部内存、NumPy 与 libvips 原生分配 | `process.memoryUsage()`、`tracemalloc`、`python3 calc/03.py` |
| 第 5 章 | 公开事故里内存与延迟问题是怎样发生的 | 路由数组增长、DataLoader 复制、zlib 碎片、增量 GC 回退 | 复盘原文、议题与发行说明 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 先把一条预算式写清：语言堆、堆外内存与进程数一起落在 limit 之内

容器的 memory limit 只认整个 cgroup 的内存，语言运行时的「堆」只是其中一项。Python 与 Node.js 在这一点上的差别是：CPython 没有堆上限，内存不够时由内核在 cgroup 层面杀进程；V8 有自己推算的 Old Space 上限，会在越过之前以 JavaScript heap out of memory 退出。两种结局都要从同一条式子出发判断。

### 1.1 单位与口径：MiB、Heap、RSS 与 PSS

本篇内存一律写 MiB 与 GiB（1 MiB = 1024 × 1024 字节）。Node.js 的 `--max-old-space-size` 与 `--max-semi-space-size` 文档明确写的单位是 MiB[[9]](https://nodejs.org/api/cli.html)；引用公开资料时保留原文写法，例如 Netflix 博客写「1.2 Gb」、PyTorch 议题写「15GB」，不再换算。

四个口径要分开。Heap 指语言运行时托管的堆：V8 的 `heapUsed`/`heapTotal`，CPython 里大致对应 `tracemalloc` 看到的 Python 分配。RSS 是进程驻留在物理内存里的页，Node 文档的定义是包括所有 C++ 与 JavaScript 对象和代码的主存占用[[6]](https://nodejs.org/api/process.html)。多进程共享页时，RSS 会把共享部分在每个进程里各算一次；PSS 把共享页按共享进程数平摊，USS 只算进程独占的页，三者满足 RSS = USS + Shared[[10]](https://ppwwyyxx.com/blog/2022/Demystify-RAM-Usage-in-Multiprocess-DataLoader/)。cgroup 的 `memory.current` 是内核对整个容器的计量，内核按它和 `memory.max` 决定是否 OOM。口径细节见 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)，kubelet 的 WorkingSet 口径见 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)。

延迟口径要写明是分位数还是最大值。本篇 GC 算例给的是单次 Mark-Compact 的主线程时间与时间占比；公开复盘只写「latency」的，照原文转述，不补口径。

### 1.2 预算式：两个运行时共用一条不等式

全篇共用下面这条预算式，limit 记作 $`L`$，余量比例记作 $`h`$：

$$
M_{\text{peak}} \le L\,(1-h)
$$

Node.js 单进程的峰值内存按四项拆：

$$
M_{\text{node}} = H_{old} + H_{young} + E + X
$$

$`H_{old}`$ 是 Old Space 上限，$`H_{young}`$ 是年轻代上限，$`E`$ 是 `external`（含全部 Buffer 与 ArrayBuffer），$`X`$ 是代码、线程栈、libuv 与原生分配器的其余部分。Python 预加载后 fork 出 $`N`$ 个 worker 时：

$$
M_{\text{py}} = S + N\,(w + d)
$$

$`S`$ 是父进程预加载后与子进程共享的内存，$`w`$ 是每个 worker 自己分配的私有内存，$`d`$ 是每个 worker 把共享页写脏后复制出来的部分。第 2 章专门估算 $`d`$，第 4 章把 $`E`$ 与 $`X`$ 的增长换算成 OOM 的到达时间。

Node 一侧代入一组示意参数：limit 2048 MiB、余量 10%、$`E`$ = 300 MiB、$`X`$ = 150 MiB。$`H_{young}`$ 取文档给的上界：年轻代是 semi-space 的 3 倍，limit 不超过 2 GiB 时 64 位系统上默认 semi-space 小于 16 MiB[[9]](https://nodejs.org/api/cli.html)，所以 $`H_{young}`$ 小于 48 MiB。`python3 calc/03.py` 的 `container_budget()` 输出如下：

| Old Space 上限 | 满额合计 | 相对 limit | 设置来源 |
|---|---|---|---|
| 1024 MiB | 1522 MiB | 余 526 MiB | 2 GiB 容器的默认值 |
| 1536 MiB | 2034 MiB | 余 14 MiB | CLI 文档对 2 GiB 机器的建议值 |
| 2048 MiB | 2546 MiB | 超 498 MiB | 把 limit 原样抄进参数 |
| 4096 MiB | 4594 MiB | 超 2546 MiB | 读不到 cgroup v2 时按宿主机推算（推断） |

扣除余量后可用 1843.2 MiB，留给 Old Space 的上限是 1345.2 MiB。不管参数设多少，存活对象涨到 1550 MiB 时容器就碰到 limit，内核先于 V8 动手：进程以退出码 137 结束，没有 JavaScript 栈，也不会触发 `--heapsnapshot-near-heap-limit`。CLI 文档对 2 GiB 机器给的 1536[[9]](https://nodejs.org/api/cli.html)是针对整机内存、为避免交换写的建议，放进 2 GiB 容器时只剩 14 MiB 余量，$`E`$ 稍有上涨就越界。

Python 一侧没有 $`H`$ 的上限可设，控制量是 worker 数 $`N`$。Gunicorn 文档给的 worker 数起点是每核 2 到 4 个[[11]](https://gunicorn.org/reference/settings/)，它不知道容器 limit；第 2 章的算例显示，8 个 worker 在 4096 MiB 容器里是否越界，取决于 $`d`$ 有多大，而 $`d`$ 由 GC 与引用计数的写入模式决定。

### 1.3 Node 怎样从 cgroup 推出默认 Old Space

Node.js 启动时在 `SetIsolateCreateParamsForNode` 里调用 libuv：`uv_get_constrained_memory()` 返回大于 0 时取它与 `uv_get_total_memory()` 的较小值，再用 `ConfigureDefaults(total_memory, 0)` 交给 V8。源码注释写明，V8 自带的 700MB/1.4GB 默认值是按浏览器场景定的，所以改为按实际物理内存配置[[4]](https://github.com/nodejs/node/blob/v26.x/src/api/environment.cc)。libuv 文档说明这个函数在 Linux 上检查 cgroup 的内存限额，限额未知时返回 0，有限额机制但没设限额时返回 `UINT64_MAX`[[12]](https://docs.libuv.org/en/v1.x/misc.html)。

V8 拿到这个「物理内存」后的默认路径（Node v26.x 内置的 V8，64 位）是：Old Space 上限等于物理内存的四分之一乘以堆限倍数 2，即一半；下限 256 MiB，上限 2048 MiB，物理内存不小于 15 GiB 时上限翻倍为 4096 MiB[[5]](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc)。Node v24.x 内置的 V8 用同样的比例与倍数，源码注释写着「Increase the heap size from 2GB to 4GB for 64-bit systems with physical memory at least 16GB」[[13]](https://github.com/nodejs/node/blob/v24.x/deps/v8/src/heap/heap.cc)。`python3 calc/03.py` 的 `node_default_old_space()` 按这条规则给出图 2：容器在 4 GiB 以内时默认值是 limit 的 50%，8 GiB（8192 MiB）容器只有 25%，64 GiB 的机器也只有 4096 MiB，占 6.2%。

![容器越大，Node 默认堆上限占比越低](assets/03-python-node-memory-gc/fig-02.svg)

这张表有两条运维含义。第一，在 2 GiB 及以下的容器里，默认值本身是保守的，真正越界的配置多来自手工把 `--max-old-space-size` 设成接近 limit。第二，大容器里默认值反而偏小，8 GiB 容器的 Node 进程会在 Old Space 用到 2048 MiB 时以 heap out of memory 退出，此时容器还有大量空闲内存。

版本边界决定了「读得到 cgroup」这个前提是否成立。libuv 的 ChangeLog 在 1.45.0（2023-05-19）一节记录了「linux: teach uv_get_constrained_memory() cgroupsv2」[[14]](https://github.com/libuv/libuv/blob/v1.x/ChangeLog)，Node.js 20.3.0（2023-06-08）把内置 libuv 升到 1.45.0[[15]](https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V20.md)。由此推断，更早的 Node 版本在只挂 cgroup v2 的节点上拿不到限额，会按宿主机内存推算默认值（推断，依据是上面两条变更记录）：2 GiB 容器跑在 64 GiB 宿主机上，默认 Old Space 为 4096 MiB，是 limit 的 200%，满额合计 4594 MiB。

另一个版本边界是按百分比设置的参数。`--max-old-space-size-percentage` 的文档写的是「as a percentage of available system memory」，同时给出时以它为准、覆盖 `--max-old-space-size`[[9]](https://nodejs.org/api/cli.html)。这个参数随 v24.6.0（2025-08-14）[[16]](https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V24.md)与 v22.21.0（2025-10-20）[[17]](https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V22.md)发布。文档没有写明「available system memory」在容器里是否等于 cgroup 限额，上线前用 `node -e 'console.log(v8.getHeapStatistics().heap_size_limit/2**20)'` 在目标容器里核对一次。`heap_size_limit` 通常比 Old Space 上限略大（推断，依据是它同时计入年轻代）。

## 第 2 章 · CPython：引用计数让对象立即释放，pymalloc 与 fork 让 RSS 不跟着降

CPython 的内存行为可以拆成三层：引用计数决定对象何时被释放，pymalloc 决定释放后的内存是否还给操作系统，fork 之后的写时复制决定多个 worker 实际占用多少物理页。三层叠在一起，才会出现「对象都释放了，RSS 不降」「预加载了，内存不省」这两类现场。

### 2.1 引用计数是主机制，循环回收器只处理环

CPython 用引用计数管理对象，计数归零时立即释放；`gc` 模块文档的说法是，循环回收器是对已有引用计数机制的补充，确认程序不产生引用环时可以关闭它[[18]](https://docs.python.org/3/library/gc.html)。循环回收器把被跟踪的容器对象分成三代，新对象进第 0 代，活过一次回收进入下一代；分配数减去释放数超过 `threshold0` 时触发第 0 代回收[[18]](https://docs.python.org/3/library/gc.html)。

这个阈值在 3.13 改过：3.12.0 源码里的默认值是 700[[19]](https://github.com/python/cpython/blob/v3.12.0/Include/internal/pycore_runtime_init.h)，3.13.0 改为 2000[[20]](https://github.com/python/cpython/blob/v3.13.0/Include/internal/pycore_runtime_init.h)。最老一代的全量回收还有一个附加条件，等待进入最老一代的对象数要超过已在最老一代的对象数的 25%，以免大堆上每次都做全量扫描[[21]](https://github.com/python/cpython/blob/main/InternalDocs/garbage_collector.md)。对运维而言，3.13 起年轻代回收触发得更少，单次处理的对象更多。

3.14 的回收器经历过一次回退。发行说明写道，3.14.0 到 3.14.4 带的是新的增量回收器，「due to a number of reports of significant memory pressure in production environments」，3.14.5 起回退到 3.13 的分代回收器[[22]](https://docs.python.org/3/whatsnew/3.14.html)。`gc` 文档对应记录了「Changed in version 3.14.5: Generation 1 is reintroduced to maintain GC behavior from 3.13」，`threshold2` 也恢复生效[[18]](https://docs.python.org/3/library/gc.html)。线上跑 3.14.0 到 3.14.4 的服务，内存曲线与 3.13 或 3.14.5 不可直接比较，第 5.4 节记录了这次回退的公开讨论。

### 2.2 pymalloc：一个存活对象就能留住整块 arena

不超过 512 字节的分配走 pymalloc。C API 文档写明，它从称为 arena 的内存映射中分配，64 位平台上 arena 固定为 1 MiB，32 位平台为 256 KiB；更大的请求转给 `PyMem_RawMalloc()`[[2]](https://docs.python.org/3/c-api/memory.html)。3.13.0 的头文件里，64 位构建的 pool 是 16 KiB，一个 arena 含 64 个 pool[[23]](https://github.com/python/cpython/blob/v3.13.0/Include/internal/pycore_obmalloc.h)。每个 pool 只放同一尺寸类的对象，64 B 的对象一个 pool 约能放 256 个。

释放路径决定了 RSS 的走向。`obmalloc.c` 的注释写明，一个 arena 的所有 pool 都空闲时才把它还给系统，并且列表里最后一个全空的 arena 也会留下，避免反复分配释放[[3]](https://github.com/python/cpython/blob/v3.13.0/Objects/obmalloc.c)。该文件里没有对空闲 pool 调用 `madvise` 的代码，所以空 pool 的页在 arena 归还前一直驻留在 RSS 里（推断，依据是 3.13.0 的 `obmalloc.c` 源码）。这些空 pool 能被之后的 Python 分配复用，表现为 RSS 停在高水位，不是持续泄漏。

`python3 calc/03.py` 的 `pymalloc_retention()` 给出一个示意：进程分配了 2048 个 arena（2 GiB）的 64 B 对象，随后释放，存活对象随机散布。

| 存活比例 | pool 全空的概率 | arena 全空的概率 | 留下的 arena | 实际存活数据 |
|---|---|---|---|---|
| 0.01% | 0.9747 | 0.194 | 约 1650 个（1650 MiB） | 0.2 MiB |
| 0.1% | 0.7740 | 7.6e-08 | 2048 个 | 2.0 MiB |
| 1% | 0.0763 | 3.07e-72 | 2048 个 | 20.5 MiB |
| 10% | 0.0000 | 0 | 2048 个 | 204.8 MiB |

一个 arena 装 16384 个 64 B 对象，只要其中一个活着，这 1 MiB 就留在进程里。存活 0.01% 时 97.47% 的 pool 已空，可 arena 级别只有 19.4% 能归还。

![一个存活小对象就能留住整块 1 MiB arena](assets/03-python-node-memory-gc/fig-03.svg)

现场的典型形态是：批处理任务一次加载上百万个小对象，处理完后保留其中少量结果（缓存、索引），RSS 停在峰值附近。可以做的事有三件：用 `PYTHONMALLOCSTATS` 打印 pymalloc 的 arena 与 pool 统计确认是这一层；把大批量的短命数据放进子进程处理，子进程退出时内存整体归还；或用 `PYTHONMALLOC=malloc` 绕过 pymalloc[[2]](https://docs.python.org/3/c-api/memory.html)，代价是把问题交给 C 分配器的碎片行为，这一层见 RT-04。

### 2.3 fork 之后：引用计数把共享页写成私有页

Gunicorn 的 `preload_app` 默认关闭，文档说开启后在 fork worker 之前加载应用代码，可以省一些内存并加快启动[[11]](https://gunicorn.org/reference/settings/)。省下来的前提是子进程只读这些页。CPython 的对象头里就有引用计数，读取一个对象、把它传给函数都会改 `ob_refcnt`，被写的那一页随即在子进程里复制一份。

循环回收器让情况更糟。CPython 议题 gh-75739（2017 年提出 `gc.freeze()` 的那一条）写道，回收器在一次回收中会触碰每个对象的 `PyGC_Head`，即使对象仍然存活，写时复制的收益被全部抵消；Instagram 因此完全关闭了 GC，代价是新代码引入的引用环无人回收，内存持续增长。同一条议题也说明，`gc.freeze()` 只能让回收器不再扫描冻结的对象，引用计数本身的写入它解决不了[[1]](https://github.com/python/cpython/issues/75739)。PEP 683 在 3.12 引入「永生对象」，固定这类对象的引用计数，文中点名 Instagram、YouTube 这类先初始化再 fork 的用法受引用计数写入的影响；但 PEP 683 只把运行时全局对象（单例、静态类型、小整数）设为永生，应用自己加载的数据不在其中[[24]](https://peps.python.org/pep-0683/)。

把写脏的比例代入第 1 章的式子。示意参数：8 个 worker，预加载后共享 600 MiB，其中 70% 是 64 B 的小对象，每个 worker 私有 150 MiB，容器 limit 4096 MiB、余量 10%。一页 4 KiB 放 64 个对象，每个对象被独立触碰的概率为 $`p`$ 时，一页被写脏的概率是：

$$
P_{\text{dirty}} = 1 - (1-p)^{64}, \qquad d = 0.70 \times S \times P_{\text{dirty}}
$$

`python3 calc/03.py` 的 `cow_budget()` 输出：

| 场景 | 每页写脏概率 | 每个 worker 的 $`d`$ | 合计 |
|---|---|---|---|
| 不 preload | — | — | 6000 MiB |
| preload，理想共享 | 0 | 0 | 1800 MiB |
| 每个 worker 触碰 0.1% 对象 | 6.2% | 26.1 MiB | 2008 MiB |
| 触碰 0.5% | 27.4% | 115.3 MiB | 2722 MiB |
| 触碰 1% | 47.4% | 199.2 MiB | 3394 MiB |
| 触碰 5% | 96.2% | 404.2 MiB | 5034 MiB |
| 不冻结，全量 GC 扫过全部小对象 | 100% | 420 MiB | 5160 MiB |

容器扣掉余量可用 3686.4 MiB。理想共享时合计 1800 MiB，宽裕；可只要每个 worker 触碰 5% 的共享对象，合计 5034 MiB 就越过 limit，比不 preload 的 6000 MiB 只少 16%。因为一页里有 64 个对象，触碰比例从 0.5% 涨到 5%，写脏的页从 27.4% 涨到 96.2%，少量随机读就能把大部分共享页变成私有页。

![preload 省下的内存会被引用计数写回吃掉大半](assets/03-python-node-memory-gc/fig-04.svg)

观测口径也会误导。理想共享时每个 worker 的 RSS 都包含 600 MiB 共享页，9 个进程的 RSS 相加是 6600 MiB，比真实占用多出 4800 MiB；按 RSS 之和告警会在内存充足时误报，按单个 worker 的 RSS 又看不出共享页正在变成私有页。判断 COW 是否生效要看 `/proc/<pid>/smaps_rollup` 里的 PSS 与 Private 项：PSS 之和接近容器 `memory.current`，单个 worker 的 Private 随运行时间上涨，就是 $`d`$ 在增长。

### 2.4 缓解手段与各自的代价

`gc.freeze()`（3.7 加入）把当前被跟踪的对象移入永久代，之后的回收不再扫描它们。文档给的完整顺序是：在父进程早期调用 `gc.disable()`，fork 之前调用 `gc.freeze()`，子进程早期调用 `gc.enable()`；文档解释了前一步的用意：父进程里的回收会在内存页上留下释放后的空洞，子进程之后的分配填进这些空洞，同样会触发写时复制[[18]](https://docs.python.org/3/library/gc.html)。在 Gunicorn 里，前两步放在应用加载前与 `pre_fork` 钩子，第三步放在 `post_fork` 钩子[[11]](https://gunicorn.org/reference/settings/)。它消掉的是上表最后一行（全量 GC 扫描），引用计数的写入仍然存在。

把共享数据从大量 Python 对象改成少量大对象，是同时消掉两种写入的办法。PyTorch DataLoader 议题里的总结建议把 `__getitem__` 用到的列表、字典换成 NumPy 数组[[25]](https://github.com/pytorch/pytorch/issues/13246)；一个 NumPy 数组只有一个对象头，数据区不会因为读取被写（第 5.2 节有实测）。

worker 定期重启是备用保障。Gunicorn 的 `max_requests` 默认是 0，即不重启，文档称它是「limit the damage of memory leaks」的简单办法；配合 `max_requests_jitter`（19.2 加入）在 0 到设定值之间随机加一个数，避免全部 worker 同时重启[[11]](https://gunicorn.org/reference/settings/)。重启让 $`d`$ 周期性归零，代价是重启时的冷启动与连接中断，排空窗口见 RT-17。

换启动方式会放弃共享。3.14 起 Unix（macOS 除外）上 multiprocessing 与 `ProcessPoolExecutor` 的默认启动方式从 fork 改为 forkserver[[22]](https://docs.python.org/3/whatsnew/3.14.html)。spawn 与 forkserver 的子进程是全新进程，每个都要自己 import 依赖：同一篇 DataLoader 内存分析里，`import torch` 一项就让每个 worker 有约 160MB 的 USS，改用 spawn 后，序列化好的数组也不再共享，每个 worker 的 USS 约 672M[[10]](https://ppwwyyxx.com/blog/2022/Demystify-RAM-Usage-in-Multiprocess-DataLoader/)。从 fork 切到 forkserver 时，按第 1 章的式子把 $`S`$ 挪进每个 worker 的 $`w`$ 再算一遍。

## 第 3 章 · V8：分代堆让短命对象很便宜，存活堆贴近上限时 CPU 让给回收

V8 的回收器按对象年龄分区处理：年轻代用复制回收，代价与存活对象成正比；老生代用标记整理，代价与存活堆大小成正比。服务的延迟问题多出在老生代：存活对象接近 Old Space 上限时，每次 Mark-Compact 能腾出的空间越来越少，回收越来越频繁。

### 3.1 New Space 与 Old Space：活过两次 Scavenge 才晋升

V8 博客把年轻代描述为 nursery 与 intermediate 两段：新对象分配在 nursery，活过一次回收进入 intermediate，再活过一次就移入老生代；年轻代的回收器（Scavenger）用半空间复制，并行处理[[26]](https://v8.dev/blog/trash-talk)。Node.js 文档给出的形象是：New Space 放短命对象，回收频繁；在 New Space 活过多次回收的对象晋升到 Old Space[[27]](https://nodejs.org/en/learn/diagnostics/memory/understanding-and-tuning-memory)。年轻代的大小是 semi-space 的 3 倍，调大 `--max-semi-space-size` 每 1 MiB 让堆增加 3 MiB[[9]](https://nodejs.org/api/cli.html)。

老生代用 Mark-Compact。V8 的 Orinoco 项目把它做成「mostly parallel and concurrent collector with incremental fallback」[[26]](https://v8.dev/blog/trash-talk)，并发标记让主线程上的标记时间减少 60%–70%[[28]](https://v8.dev/blog/concurrent-marking)。并发不等于没有停顿：标记收尾、整理和指针更新仍有主线程阶段，并发线程的 CPU 也计入容器配额。

![对象活过两次 Scavenge 才进入 Old Space](assets/03-python-node-memory-gc/fig-05.svg)

### 3.2 上限附近的回收螺旋

`--max-old-space-size` 的文档原句是「As memory consumption approaches the limit, V8 will spend more time on garbage collection in an effort to free unused memory」[[9]](https://nodejs.org/api/cli.html)。这句话可以量化。设 Old Space 上限 $`H`$、存活数据 $`L_{live}`$、晋升速率 $`R`$（MiB/s）、主线程每 MiB 存活数据的 Mark-Compact 代价 $`c`$（ms/MiB）：

$$
P = c\,L_{live}, \qquad T = \frac{H - L_{live}}{R}, \qquad g = \frac{P}{P+T}, \qquad MU = 1 - g
$$

$`P`$ 是单次停顿，$`T`$ 是两次 Mark-Compact 之间的间隔，$`g`$ 是主线程花在回收上的时间占比，$`MU`$ 是留给业务代码（Mutator）的比例。示意参数：$`H`$ = 1024 MiB，$`c`$ = 1 ms/MiB，晋升速率取 20 MiB/s 与 100 MiB/s 两档。`python3 calc/03.py` 的 `v8_mark_compact_spiral()` 输出：

| 存活 / 上限 | 单次停顿 | 20 MiB/s：间隔 | 20 MiB/s：GC 占比 | 100 MiB/s：GC 占比 | 100 MiB/s：MU |
|---|---|---|---|---|---|
| 50% | 512 ms | 25.6 s | 2.0% | 9.1% | 0.909 |
| 70% | 717 ms | 15.36 s | 4.5% | 18.9% | 0.811 |
| 80% | 819 ms | 10.24 s | 7.4% | 28.6% | 0.714 |
| 90% | 922 ms | 5.12 s | 15.3% | 47.4% | 0.526 |
| 95% | 973 ms | 2.56 s | 27.5% | 65.5% | 0.345 |
| 98% | 1004 ms | 1.024 s | 49.5% | 83.1% | 0.169 |

两条曲线的形状说明问题出在分母：存活比例从 50% 到 90%，单次停顿只从 512 ms 涨到 922 ms，间隔却从 25.6 s 缩到 5.12 s。在 20 MiB/s 的晋升速率下，存活 98% 时主线程每 1.024 s 就要停约 1 s，GC 占比 49.5%。对外表现是事件循环每隔几秒卡近 1 s，期间所有请求一起排队，吞吐按 $`MU`$ 的比例下降。本模型把每次 Mark-Compact 的主线程代价都按存活数据线性计算，没有区分并发标记与主线程收尾，数字是示意。

![存活堆过九成，主线程近一半时间在回收](assets/03-python-node-memory-gc/fig-06.svg)

V8 自己有一条退出判据。Node v24.x 内置的 V8 中，一次 Mark-Compact 后老生代仍不低于上限的 80% 且 $`MU`$ 低于 0.4，记为一次低效回收，连续 4 次就以「Ineffective mark-compacts near heap limit」中止进程[[13]](https://github.com/nodejs/node/blob/v24.x/deps/v8/src/heap/heap.cc)。Node v26.x 内置的 V8 把大小阈值改为参数 `ineffective_gc_size_threshold`，默认 0.95，$`MU`$ 阈值仍是 0.4，开关 `detect_ineffective_gcs_near_heap_limit` 默认开启，说明是「to avoid GC storm near heap limit」[[29]](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/flags/flag-definitions.h)。$`MU`$ 低于 0.4 等价于 GC 占比超过 60%，图 6 的水平线就是这条线：晋升 100 MiB/s 时，存活比例超过 93.75% 就落进去；20 MiB/s 时要到 98.68%。V8 计算 $`MU`$ 用的是自己的平滑方法，与本模型的稳态公式不同，交叉点只用来判断量级。

这条判据决定了线上看到的两种结局：晋升快的服务在存活约九成时就因连续低效回收退出，日志里有 `Ineffective mark-compacts near heap limit`；晋升慢的服务会长时间停在 GC 占比 20% 到 50% 的区间，进程不退，延迟与吞吐一起变差。后一种更难发现，告警阈值放在「存活 / 上限」超过 80% 与 GC 时间占比超过 25%（均为示意阈值）比等 OOM 更早。

### 3.3 JS 层的泄漏：闭包、全局缓存与监听器

V8 堆内的泄漏都是「仍然可达」：对象被某个活着的引用链挂住，回收器没有理由释放。常见的三条链各有特征。

闭包把外层作用域里的变量一起留住。一个注册在长期对象上的回调，如果闭包里引用了请求对象或大缓冲区，请求结束后这些对象仍可达。堆快照里的表现是大量请求相关对象的保留路径（retainer）指向某个定时器或全局注册表里的函数。

全局缓存没有淘汰策略时，Map 的大小随键的基数增长。按用户 ID、URL 或请求参数做键的模块级缓存，在流量里遇到长尾键时只增不减；修复是加容量上限或 TTL，或者改用 `WeakMap`、`WeakRef` 让键随对象一起回收。

EventEmitter 的监听器每个事件默认上限是 10，文档写明「This is not a hard limit」：超过时照样添加，只在 stderr 打出「possible EventEmitter memory leak」的 `MaxListenersExceededWarning`[[30]](https://nodejs.org/api/events.html)。在长连接、数据库客户端这类长期对象上每次请求 `on()` 一次而从不 `off()`，监听器数量与请求数成正比。这条警告是最便宜的泄漏信号，第 6 章把它列为检查项。

第 5.1 节的 Netflix 事故是这一类的变体：泄漏的是 Express 路由数组里的处理函数，堆大小几乎不变，代价体现在每个请求遍历数组的 CPU 时间上。

取证工具里最直接的是 `--heapsnapshot-near-heap-limit=max_count`。它在 V8 堆接近上限时把快照写到磁盘，最多 `max_count` 份；生成快照本身可能触发回收、让堆用量下降，所以进程退出前可能写出多份，相邻两份可以对比增长的对象。该参数在 v15.1.0 与 v14.18.0 加入，v25.4.0、v24.13.1、v22.22.1 起不再标为实验性。在容器里用它要注意两点：文档说明生成快照既要 V8 堆内存也要堆外的原生内存，堆越大需要的越多[[9]](https://nodejs.org/api/cli.html)，第 1 章的 $`L(1-h)`$ 里要留出这一块；它只在 V8 自己接近上限时触发，被内核先行 OOMKilled 的进程不会留下快照。快照的停顿与内存代价见 RT-19。

## 第 4 章 · 堆外内存：Buffer、原生扩展和分配器碎片都不在堆统计里

第 1 章式子里的 $`E`$ 与 $`X`$ 是两个运行时都看不全的部分。它们的增长不触发 V8 的上限，不出现在 `tracemalloc` 里，最后以内核 OOMKilled 结束。

### 4.1 Node：external、arrayBuffers 与 Node-API 的上报

`process.memoryUsage()` 返回五个字段。`external` 是「the memory usage of C++ objects bound to JavaScript objects managed by V8」。`arrayBuffers` 是 ArrayBuffer 与 SharedArrayBuffer 的内存，包括所有 Node.js Buffer，并且已经计入 `external`[[6]](https://nodejs.org/api/process.html)。`rss` 是整个进程的驻留内存；用 Worker 线程时，`rss` 是整个进程的值，其他字段只属于当前线程[[6]](https://nodejs.org/api/process.html)。

`external` 只统计向 V8 报告过的部分。原生扩展通过 `napi_adjust_external_memory` 告诉运行时「有多少外部分配的内存由 JS 对象保持存活」，文档说这样做可能（但不保证）让全局回收更频繁[[31]](https://nodejs.org/api/n-api.html)。没有上报的扩展，其分配只出现在 RSS 里；JS 侧的包装对象很小，V8 不会因为它们背后挂着几十 MiB 原生内存而提早回收。

同一份文档还专门写了一条说明：在使用 glibc 的 Linux 上，应用可能出现 `heapTotal` 平稳而 `rss` 持续增长，原因是 glibc malloc 造成的碎片，并指向 nodejs/node#21973 关于更换分配器的讨论[[6]](https://nodejs.org/api/process.html)。分配器层面的机制（arena、`M_ARENA_MAX`、jemalloc 与 tcmalloc 的取舍）在 RT-04 展开，本篇只记住一条判据：`rss` 减去 `heapTotal` 与 `external` 之和仍在持续增长，增量就在 $`X`$ 里。

### 4.2 Python：tracemalloc 的边界与原生扩展

`tracemalloc` 是一个调试工具，跟踪的是 Python 分配的内存块；要覆盖大部分分配，需要尽早用 `PYTHONTRACEMALLOC=1` 或 `-X tracemalloc` 启动，保存更多栈帧会增加它自己的内存与 CPU 开销[[7]](https://docs.python.org/3/library/tracemalloc.html)。C API 文档举的例子更直接：用 C 库分配器申请的 I/O 缓冲区「completely escapes the Python memory manager」[[2]](https://docs.python.org/3/c-api/memory.html)。

NumPy 是少数主动对接的扩展：文档说明 NumPy 把数据区的 CPU 内存分配放进 `np.lib.tracemalloc_domain` 这个域，可以用 `tracemalloc` 的域过滤单独查看[[32]](https://numpy.org/doc/stable/reference/c-api/data_memory.html)。没有类似对接的扩展，其分配只能从 RSS 与 `/proc/<pid>/smaps_rollup` 推断。

图像处理库 sharp（Node 侧，底层是 libvips）把分配器问题写进了默认配置。安装文档说，多数基于 glibc 的 Linux 发行版上的默认分配器「unsuitable for long-running, multi-threaded processes that involve lots of small memory allocations」。因此检测到 glibc 时 sharp 会限制线程并发，并建议使用 jemalloc[[33]](https://sharp.pixelplumbing.com/install/)。API 文档给出具体值：并发默认等于 CPU 核数，在没有 jemalloc 的 glibc Linux 上默认是 1[[34]](https://sharp.pixelplumbing.com/api-utility/)。同一个镜像从 musl 基础镜像换到 glibc 基础镜像，吞吐与内存曲线都会变，这是原生扩展把分配器选择暴露给运维的例子。

排查 Python 进程的内存膨胀与多 worker 写时复制，可先核对回收器状态、`py-spy` 采样与进程 PSS：

```bash
# Sample a live Python worker without stopping traffic via py-spy
py-spy top --pid <pid> --nonblocking
# Print exact CPython patch version, GC thresholds, and current generation counts
python3 -c 'import gc, sys; print(sys.version); print(gc.get_threshold(), gc.get_count())'
# Rank forked worker processes by PSS to spot copy-on-write page expansion
grep -H '^Pss:' /proc/[0-9]*/smaps_rollup 2>/dev/null | sort -k2 -nr | head -n 10
```

### 4.3 堆外增长的到达时间与在途峰值

堆外泄漏的速度可以从请求量推出来。示意参数：limit 2048 MiB，起点 RSS 900 MiB，500 req/s 中 1% 的请求各留下 256 KiB 未释放的原生缓冲（例如异常路径上没有关闭的解压流）。`python3 calc/03.py` 的 `offheap_oom_eta()`：

$$
r = 500 \times 1\% \times 256\ \text{KiB} = 1.25\ \text{MiB/s}, \qquad t_{oom} = \frac{2048 - 900}{1.25} = 918.4\ \text{s}
$$

约 15.3 分钟后容器被杀。按 80% 的 limit（1638.4 MiB）告警，告警在 590.7 s（9.8 分钟）触发，离 OOM 还有 327.7 s，约 5.5 分钟。RSS 在 0 s、300 s、600 s 时分别是 900 MiB、1275 MiB、1650 MiB，这段时间里 `heapUsed` 可以完全持平，堆快照看不出变化。

![堆外每秒涨 1.25 MiB，约 15 分钟后被杀](assets/03-python-node-memory-gc/fig-07.svg)

另一类堆外压力是瞬时的。处理大 JSON 或大 Buffer 时，一个请求在峰值时刻同时持有原始字节、解码后的字符串和解析出的对象。示意：每个请求体 10 MiB，放大 3 倍，即每个在途请求 30 MiB，起点 RSS 900 MiB，可用 1843.2 MiB。`inflight_peak()` 算出最多容纳 31 个在途请求，31 个时峰值 1830 MiB；下游变慢让在途数涨到 40 个时，峰值 2100 MiB，越过 limit。这类越界没有泄漏，重启后在同样流量下会再次发生，限制并发或改为流式解析才有效；载荷放大的机制见 RT-11。

### 4.4 先认清谁杀的进程，再找哪一块在涨

三种退出方式对应三套证据。容器状态里 `exitCode` 为 137、`reason` 为 `OOMKilled`，是内核按 cgroup 杀进程，语言运行时来不及留下任何信息，要看 RSS、PSS 与各运行时指标的曲线。Node 日志里有 `JavaScript heap out of memory` 或 `Ineffective mark-compacts near heap limit`，是 V8 按自己的上限退出，先核对第 1.3 节的默认上限，再看近上限快照。Python 抛出 `MemoryError` 则是某次分配失败，常见于设置了 `RLIMIT_AS` 或单次请求巨大的情形。

![先认清谁杀的进程，再找哪一块在涨](assets/03-python-node-memory-gc/fig-08.svg)

在 OOMKilled 这一支里，按第 1 章的式子逐项比对：`heapUsed` 在涨是 JS 对象泄漏（3.3 节），`external` 在涨是 Buffer 或上报过的扩展（4.1 节）。只有 RSS 在涨、各运行时指标都平稳，是未上报的原生分配或分配器碎片（4.1、4.2 节与 RT-04）。多进程 Python 的 PSS 之和在涨，是 fork 后的写时复制（2.3 节）。

Node.js 侧核对实际堆上限、在灰度实例开启采样堆剖析并对照进程 RSS，可直接运行：

```bash
# Inspect the effective V8 heap statistics derived inside the container
node -e 'console.log(require("v8").getHeapStatistics())'
# Run a canary instance with explicit Old Space cap and low-overhead heap profiling
node --max-old-space-size=1536 --heap-prof --heap-prof-interval=524288 server.js
# Compare live process RSS/PSS/Anonymous against V8 heap metrics
grep -E '^(Rss|Pss|Anonymous):' /proc/<pid>/smaps_rollup
```

## 第 5 章 · 典型故障与公开事故：路由数组增长、DataLoader 复制、zlib 碎片与 GC 回退

四个案例里，有三个的增长不出现在运行时自己报的堆大小里：Netflix 的问题在 CPU 时间，PyTorch 的问题在子进程的私有页，zlib 的问题在分配器碎片。第四个是 CPython 在补丁版本里回退整个回收器的厂商公告。

![四个案例，三个的增长不在堆大小里](assets/03-python-node-memory-gc/fig-09.svg)

### 5.1 【公开事故】Netflix 2014：路由数组每小时多 10 个处理函数，延迟每小时涨 10 ms

Netflix 技术博客 2014 年 11 月 19 日的文章记录了新一代网站 Node.js 应用的性能问题：部分接口的请求延迟从 1ms 起步，每小时增加 10ms，在实例重启前达到约 60 ms；CPU 使用率同步上升，团队先用滚动重启作为临时措施。按每小时 10 ms 推断，从 1 ms 涨到 60 ms 约需 5.9 h，可用 `python3 calc/03.py` 的 `netflix_latency()` 复算。

团队最初怀疑请求处理函数里有内存泄漏。隔离压测时把 Node.js 堆调到 32Gb，发现处理函数自身的延迟始终是 1 ms，进程堆大小稳定在约 1.2 Gb，而总延迟与 CPU 仍在上升。CPU 火焰图显示栈非常深，满是 Express.js 的 `router.handle` 与 `router.handle.next`：Express 把所有路由处理函数放在一个全局数组里，每个请求递归遍历这个数组，而且允许同一路径注册多个相同的处理函数[[35]](https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4)。

定时打印路由数组后，团队发现数组每小时增加 10 个元素，都是相同的静态文件处理函数；遍历每个多出来的处理函数约耗 1 ms CPU，与延迟每小时涨 10 ms 吻合。根因是代码里一个每小时执行 10 次的函数，它从外部来源刷新路由，删除旧处理函数、添加新处理函数时，每次都顺带多加了一个同路径的静态处理函数，而且加在其他接口之前。修复后延迟回到 1 ms 并保持稳定[[35]](https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4)。

这起事故对本篇的意义在于观测口径：泄漏的对象只有每小时 10 个函数引用，堆大小看不出来，代价全部表现为每个请求的 CPU 时间。3.3 节的「全局注册表只增不减」在这里换成了路由表，取证用的是 CPU 火焰图，持续剖析的方法见 [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)。

### 5.2 【公开事件·审计报告】PyTorch DataLoader（2018 起）：Python 列表被每个 worker 复制一份

PyTorch 议题 #13246 于 2018 年 10 月提出，标题是「DataLoader num_workers > 0 causes CPU memory from parent process to be replicated in all worker processes」，至今仍开放。报告者把约 2400 万个图片路径放进一个 Python 列表，用 `num_workers=18` 迭代，内存从约 15GB 开始增长，最终占满机器的 128GB；`num_workers=0` 时内存不变。讨论中有人指出这是 copy-on-access：worker 读取列表元素时改写了引用计数，共享页随之被复制[[25]](https://github.com/pytorch/pytorch/issues/13246)。

Yuxin Wu 在 2022 年的分析文章里用 PSS 与 USS 复现并量化了这件事。父进程与 4 个 worker 读取同一个由大量 Python 对象组成的数据集，结束时 PSS 合计 10G，每个子进程复制出 1.8G 的 USS；把数据集序列化成一个 NumPy 数组后，PSS 合计降到 1.6G，是原来的 1/6.25（`ppwwyyxx_ratio()`）。他也写到尝试过 `gc.freeze`，没能让它在这个例子里生效[[10]](https://ppwwyyxx.com/blog/2022/Demystify-RAM-Usage-in-Multiprocess-DataLoader/)，这与 gh-75739 说的「freeze 管不了引用计数写入」一致。

文章还量化了改启动方式的代价：spawn 与 forkserver 不经过写时复制，序列化后的数组不再共享，每个 worker 的 USS 约 672M，其中 `import torch` 一项约 160MB[[10]](https://ppwwyyxx.com/blog/2022/Demystify-RAM-Usage-in-Multiprocess-DataLoader/)。这组数据对应第 2 章的 `cow_budget()`：把数据从「很多小对象」变成「少数大对象」，等于把 $`d`$ 压到接近 0，比冻结回收器或换启动方式的代价都小。

### 5.3 【公开事件·审计报告】Node.js #8871（2016）：zlib 并发压缩的内存不是泄漏，是碎片

Node.js 议题 #8871「zlib deflate results in a memory leak」提于 2016 年 9 月 30 日。复现代码对一个很小的 JSON 发起 30000 次并发 `zlib.deflate`：在 macOS 上内存冲到约 3GB 后回落到 600MB，在 Docker 里的 Node 镜像中冲到约 3GB 后不再回落。

Ben Noordhuis 次日的分析是，分配主要落在 `brk` 系统调用上，program break 上去之后，少数存活时间更长的分配让它降不下来：「There is no real memory leak, it's ordinary - but rather catastrophic - memory fragmentation」。他在 2020 年回复另一位用户时补充，这种碎片在堆转储里看不到。2020 年有贡献者测得每个 zlib 实例约占 87KB，按 30000 个并发实例粗算约 2.61 GB（`zlib_backlog()`，换算为推断），随后提交了延迟初始化 zlib 的 #34048，包含在 v14.7.0 中[[8]](https://github.com/nodejs/node/issues/8871)。

#34048 只是缓解。v14.7.0 上的复测输出里，`heapUsed` 为 101497112 字节（96.8 MiB），`rss` 为 700317696 字节（667.9 MiB）；同一脚本用 `LD_PRELOAD` 换成 jemalloc 后 `rss` 为 49631232 字节（47.3 MiB）[[8]](https://github.com/nodejs/node/issues/8871)。WebSocket 库 ws 的 README 至今提醒，Node.js 的高并发压缩在 Linux 上可能导致「catastrophic memory fragmentation」，生产启用 permessage-deflate 前要按真实负载测试内存[[36]](https://github.com/websockets/ws)。

对本篇的启示是第 4 章的判据：`heapUsed` 平稳、RSS 高且不回落，先怀疑 $`X`$ 里的碎片；处置按代价从低到高是限制压缩并发、复用压缩流、换分配器，分配器的取舍见 RT-04。

### 5.4 【厂商公告】CPython 3.14.5（2026）：增量回收器因生产内存压力回退

CPython 3.14.0 发布时带了新的增量循环回收器，发行说明称在较大的堆上最大停顿可降低一个数量级以上，同时代数从三代减为年轻、老两代[[22]](https://docs.python.org/3/whatsnew/3.14.html)。2026 年 4 月 16 日，核心开发者 Hugo van Kemenade 在 Python 社区论坛宣布，由于收到多份生产环境内存压力过高的报告，3.14 与 3.15 都回退到 3.13 的分代回收器；他也提到这个增量回收器没有走 PEP 流程，并且在 3.13 正式发布前就回退过一次[[37]](https://discuss.python.org/t/reverting-the-incremental-gc-in-python-3-14-and-3-15/107014)。发行说明随后写明 3.14.0 到 3.14.4 用的是增量回收器，3.14.5 及以后恢复为 3.13 的分代回收器[[22]](https://docs.python.org/3/whatsnew/3.14.html)。

讨论帖里核心开发者 Neil Schemenauer 给出的数据来自一个专门制造大量引用环的合成测试：增量回收器最坏情况下进程内存高到 5 倍，某次运行中最大停顿 1.3 ms 对比分代回收器的 26 ms，但峰值 RSS 是 2.7 倍[[37]](https://discuss.python.org/t/reverting-the-incremental-gc-in-python-3-14-and-3-15/107014)。这组数字说明了取舍的方向：缩短停顿的代价是回收跟不上分配，环状垃圾积压成内存。

对运维的含义有两条。第一，补丁版本也可能改变回收器行为，3.14.0 到 3.14.4 与 3.14.5 之间的内存曲线不可直接比较，升级与回滚都要带上 `sys.version` 的完整补丁号。第二，第 1 章预算式里 Python 的 $`w`$ 并不只由应用决定，回收器把环状垃圾留多久同样计入；在 3.14.0 到 3.14.4 上观察到 RSS 比 3.13 高很多的服务，升级到 3.14.5 是首选处置。

## 第 6 章 · Runbook：Python 与 Node.js 进程的内存、回收与堆外排查

- [ ] **分清谁杀的进程**：执行 `kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`。`exitCode` 为 137 且 `reason` 为 `OOMKilled` 时，按第 4.4 节比对 RSS、PSS 与各运行时指标。日志有 `JavaScript heap out of memory` 或 `Ineffective mark-compacts near heap limit` 时转第 3 章。
- [ ] **核对 Node 实际的堆上限**：在目标容器里执行 `node -e 'console.log(v8.getHeapStatistics().heap_size_limit/2**20)'`。结果明显大于 limit 的 50%，或与第 1.3 节按 limit 推出的值不符时，检查 Node 版本是否早于 20.3.0、节点是否只挂 cgroup v2，并显式设置 `--max-old-space-size`。
- [ ] **重算 Node 容器预算**：把实测的 `external` 高峰与 RSS 减去堆和 external 的余量填入 `python3 calc/03.py` 的 `container_budget()`。配置的 Old Space 上限超过算出的 $`H_{old}`$ 上限（示意算例为 1345.2 MiB）时，下调参数或提高 limit，不要把 limit 原样写进 `--max-old-space-size`。
- [ ] **大容器的默认值偏小**：limit 不小于 8 GiB 且未设参数时，默认 Old Space 只有 2048 MiB 或 4096 MiB；进程以 heap out of memory 退出而容器 `memory.current` 远低于 limit → 按预算式显式调大上限。
- [ ] **Old Space 贴近上限**：查 `node --trace-gc` 或监控里的 `heapUsed / heap_size_limit`。超过 80% 且 Mark-Compact 间隔缩到几秒（示意阈值）时，先通过 `--heapsnapshot-near-heap-limit=2` 留近上限快照并预留快照内存，确认是泄漏还是工作集变大，再决定修代码还是调上限。
- [ ] **EventEmitter 警告**：`grep -c MaxListenersExceededWarning <日志>`；出现即说明某个长期对象上的监听器超过 10 个 → 找到对应事件，确认每次 `on()` 都有配对的 `off()`，不要只调大 `setMaxListeners`。
- [ ] **Node 堆外增长**：每分钟采集 `process.memoryUsage()`；`external` 或 `arrayBuffers` 单调上涨 → 查 Buffer 持有方与流是否关闭；`rss - heapTotal - external` 单调上涨 → 原生分配或碎片，转 RT-04 评估 jemalloc。
- [ ] **OOM 到达时间**：取最近 10 分钟 RSS 斜率 $`r`$，算 $`(L - RSS)/r`$；结果小于 30 分钟（示意阈值）→ 立即摘流并保留一个实例做取证，其余实例滚动重启；算例见 `offheap_oom_eta()`（1.25 MiB/s 时 918.4 s）。
- [ ] **Python 多进程看 PSS**：执行 `for p in $(pgrep -f gunicorn); do grep -E '^(Pss|Private_Dirty)' /proc/$p/smaps_rollup; done`。PSS 之和接近 `memory.current` 且单个 worker 的 Private_Dirty 随运行时间上涨时，判定写时复制失效，按第 2.4 节处理，不要用 RSS 之和告警。
- [ ] **preload 与 gc.freeze 的顺序**：检查是否在加载前 `gc.disable()`、`pre_fork` 里 `gc.freeze()`、`post_fork` 里 `gc.enable()`；只在 fork 前调 `gc.freeze()` → 补齐前后两步；共享数据是大量列表或字典 → 改成 NumPy 数组等少量大对象。
- [ ] **Python 释放后 RSS 不降**：用 `PYTHONMALLOCSTATS=1` 启动一次批任务，或在进程里调 `sys._debugmallocstats()`。arena 数量多而使用中的块很少，说明是 pymalloc 高水位，把大批量短命数据移到子进程处理；`tracemalloc` 快照对比也平稳时，转 RT-04 查原生扩展或 C 分配器。
- [ ] **worker 定期重启备用保障**：`gunicorn --max-requests 10000 --max-requests-jitter 1000`（数值为示意）；重启后 PSS 回落且随时间重新上涨 → 说明存在泄漏或写时复制，重启只是止血，按上面两条定位；确认 jitter 不为 0，避免全部 worker 同时重启。
- [ ] **CPython 补丁号**：`python3 -c 'import sys; print(sys.version)'`；版本在 3.14.0 到 3.14.4 之间且内存明显高于 3.13 → 升级到 3.14.5 及以上，并在变更记录里写明补丁号。

## 延伸阅读

- 本书上一篇：[RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)，Go 的软上限与本篇 V8 上限附近的回收螺旋可以对照读。
- 本书：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，同样的容器预算式在 JVM 上的写法，以及旧 JDK 误判 cgroup v2 的案例。
- 本书下一篇：[RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md)，本篇第 4 章与 5.3 节留下的分配器碎片问题。
- 本书：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，GC 停顿之外让事件循环卡顿的原因。
- 本书：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md)，第 4.3 节在途峰值里放大倍数的来源。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，堆快照与 `tracemalloc` 在生产上的代价。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：写时复制、缺页与 OOM Killer 的内核侧机制。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：`memory.current`、`memory.max` 与 libuv 读取的限额从哪来。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)：WorkingSet 口径与容器 OOM 归因。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：V8 JIT 代码的符号化，对应 5.1 节的火焰图取证。
- [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)：第 3.2 节的回收螺旋与重试叠加时的维持效应。

## 参考文献

[1] CPython. gh-75739: gc.freeze() - an API to mark objects as uncollectable (2017) [https://github.com/python/cpython/issues/75739](https://github.com/python/cpython/issues/75739)

[2] Python Software Foundation. Memory Management (Python/C API Reference Manual) (2025) [https://docs.python.org/3/c-api/memory.html](https://docs.python.org/3/c-api/memory.html)

[3] CPython. Objects/obmalloc.c (v3.13.0) (2024) [https://github.com/python/cpython/blob/v3.13.0/Objects/obmalloc.c](https://github.com/python/cpython/blob/v3.13.0/Objects/obmalloc.c)

[4] Node.js. src/api/environment.cc (v26.x) (2026) [https://github.com/nodejs/node/blob/v26.x/src/api/environment.cc](https://github.com/nodejs/node/blob/v26.x/src/api/environment.cc)

[5] Node.js / V8. deps/v8/src/heap/heap.cc (Node.js v26.x) (2026) [https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/heap/heap.cc)

[6] Node.js. Process: process.memoryUsage() (2026) [https://nodejs.org/api/process.html](https://nodejs.org/api/process.html)

[7] Python Software Foundation. tracemalloc — Trace memory allocations (2025) [https://docs.python.org/3/library/tracemalloc.html](https://docs.python.org/3/library/tracemalloc.html)

[8] Node.js. Issue #8871: zlib deflate results in a memory leak (2016) [https://github.com/nodejs/node/issues/8871](https://github.com/nodejs/node/issues/8871)

[9] Node.js. Command-line API (2026) [https://nodejs.org/api/cli.html](https://nodejs.org/api/cli.html)

[10] Yuxin Wu. Demystify RAM Usage in Multi-Process Data Loaders (2022) [https://ppwwyyxx.com/blog/2022/Demystify-RAM-Usage-in-Multiprocess-DataLoader/](https://ppwwyyxx.com/blog/2022/Demystify-RAM-Usage-in-Multiprocess-DataLoader/)

[11] Gunicorn. Settings (2025) [https://gunicorn.org/reference/settings/](https://gunicorn.org/reference/settings/)

[12] libuv. Miscellaneous utilities: uv_get_constrained_memory (2025) [https://docs.libuv.org/en/v1.x/misc.html](https://docs.libuv.org/en/v1.x/misc.html)

[13] Node.js / V8. deps/v8/src/heap/heap.cc (Node.js v24.x) (2025) [https://github.com/nodejs/node/blob/v24.x/deps/v8/src/heap/heap.cc](https://github.com/nodejs/node/blob/v24.x/deps/v8/src/heap/heap.cc)

[14] libuv. ChangeLog (2023.05.19, Version 1.45.0) (2023) [https://github.com/libuv/libuv/blob/v1.x/ChangeLog](https://github.com/libuv/libuv/blob/v1.x/ChangeLog)

[15] Node.js. Node.js 20 ChangeLog (20.3.0) (2023) [https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V20.md](https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V20.md)

[16] Node.js. Node.js 24 ChangeLog (24.6.0) (2025) [https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V24.md](https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V24.md)

[17] Node.js. Node.js 22 ChangeLog (22.21.0) (2025) [https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V22.md](https://github.com/nodejs/node/blob/main/doc/changelogs/CHANGELOG_V22.md)

[18] Python Software Foundation. gc — Garbage Collector interface (2026) [https://docs.python.org/3/library/gc.html](https://docs.python.org/3/library/gc.html)

[19] CPython. Include/internal/pycore_runtime_init.h (v3.12.0) (2023) [https://github.com/python/cpython/blob/v3.12.0/Include/internal/pycore_runtime_init.h](https://github.com/python/cpython/blob/v3.12.0/Include/internal/pycore_runtime_init.h)

[20] CPython. Include/internal/pycore_runtime_init.h (v3.13.0) (2024) [https://github.com/python/cpython/blob/v3.13.0/Include/internal/pycore_runtime_init.h](https://github.com/python/cpython/blob/v3.13.0/Include/internal/pycore_runtime_init.h)

[21] CPython. Garbage collector design (InternalDocs) (2025) [https://github.com/python/cpython/blob/main/InternalDocs/garbage_collector.md](https://github.com/python/cpython/blob/main/InternalDocs/garbage_collector.md)

[22] Python Software Foundation. What's new in Python 3.14 (2026) [https://docs.python.org/3/whatsnew/3.14.html](https://docs.python.org/3/whatsnew/3.14.html)

[23] CPython. Include/internal/pycore_obmalloc.h (v3.13.0) (2024) [https://github.com/python/cpython/blob/v3.13.0/Include/internal/pycore_obmalloc.h](https://github.com/python/cpython/blob/v3.13.0/Include/internal/pycore_obmalloc.h)

[24] Eric Snow, Eddie Elizondo. PEP 683 – Immortal Objects, Using a Fixed Refcount (2022) [https://peps.python.org/pep-0683/](https://peps.python.org/pep-0683/)

[25] PyTorch. Issue #13246: DataLoader num_workers > 0 causes CPU memory from parent process to be replicated in all worker processes (2018) [https://github.com/pytorch/pytorch/issues/13246](https://github.com/pytorch/pytorch/issues/13246)

[26] V8. Trash talk: the Orinoco garbage collector (2019) [https://v8.dev/blog/trash-talk](https://v8.dev/blog/trash-talk)

[27] Node.js. Understanding and Tuning Memory (2025) [https://nodejs.org/en/learn/diagnostics/memory/understanding-and-tuning-memory](https://nodejs.org/en/learn/diagnostics/memory/understanding-and-tuning-memory)

[28] V8. Concurrent marking in V8 (2018) [https://v8.dev/blog/concurrent-marking](https://v8.dev/blog/concurrent-marking)

[29] Node.js / V8. deps/v8/src/flags/flag-definitions.h (Node.js v26.x) (2026) [https://github.com/nodejs/node/blob/v26.x/deps/v8/src/flags/flag-definitions.h](https://github.com/nodejs/node/blob/v26.x/deps/v8/src/flags/flag-definitions.h)

[30] Node.js. Events (2026) [https://nodejs.org/api/events.html](https://nodejs.org/api/events.html)

[31] Node.js. Node-API: napi_adjust_external_memory (2026) [https://nodejs.org/api/n-api.html](https://nodejs.org/api/n-api.html)

[32] NumPy. Memory management in NumPy (2025) [https://numpy.org/doc/stable/reference/c-api/data_memory.html](https://numpy.org/doc/stable/reference/c-api/data_memory.html)

[33] sharp. Installation (2025) [https://sharp.pixelplumbing.com/install/](https://sharp.pixelplumbing.com/install/)

[34] sharp. Global properties: concurrency (2025) [https://sharp.pixelplumbing.com/api-utility/](https://sharp.pixelplumbing.com/api-utility/)

[35] Netflix Technology Blog. Node.js in Flames (Internet Archive snapshot) (2014) [https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4](https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4)

[36] websockets. ws: a Node.js WebSocket library (README) (2025) [https://github.com/websockets/ws](https://github.com/websockets/ws)

[37] Hugo van Kemenade. Reverting the incremental GC in Python 3.14 and 3.15 (2026) [https://discuss.python.org/t/reverting-the-incremental-gc-in-python-3-14-and-3-15/107014](https://discuss.python.org/t/reverting-the-incremental-gc-in-python-3-14-and-3-15/107014)

---

上一篇：[RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md) · [目录](./README.md) · 下一篇：[RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md)
