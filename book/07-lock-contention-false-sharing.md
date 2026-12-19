# RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱

> 一把锁的吞吐上限是持锁时间的倒数，与核数无关；多个核反复写同一条缓存行，会让吞吐在核数增加后不升反降。
> 本文用 USL 与 1/S 上限拆解多核扩容倒退、互斥锁护航、读写锁饥饿、用户态死锁与伪共享问题，给出可复算算术、剖析工具选择与值班排查表。

## 核心结论

- **吞吐会倒退**：Gunther 的通用可扩展定律（USL）把并发损耗分成两项，争用项 $`\alpha`$ 来自排队等共享资源，一致性项 $`\beta`$ 来自数据在各处之间同步所需的延迟，$`\beta`$ 不为零时实测吞吐会出现倒退[[1]](https://www.perfdynamics.com/Manifesto/USLscalability.html)[[2]](https://arxiv.org/abs/0808.1431)。示意参数 $`\alpha = 0.05`$、$`\beta = 0.001`$ 下吞吐在 31 个线程处见顶，64 个线程比峰值低 13.5%。
- **一把锁的天花板是 1/S**：每次持锁 2 ms，无论机器有 32 核还是 64 核，这把锁每秒最多放行 500 次。32 个线程、锁外工作 8 ms 的示意场景里，每个线程每轮要等锁 54 ms，实际只用上 5 个核。Go 的 `sync.Mutex` 在等待者超过 1 ms 拿不到锁时切到饥饿模式，直接把锁交给队首[[3]](https://github.com/golang/go/blob/master/src/internal/sync/mutex.go)；Java 文档对公平锁的说法是吞吐可能低很多，换来的是等锁时间方差更小、不会饿死[[4]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantLock.html)。
- **读写锁总要饿死一方**：glibc 的读写锁默认读优先，文档原话是只要还有读者，写者就会饿死[[5]](https://man7.org/linux/man-pages/man3/pthread_rwlockattr_setkind_np.3.html)；Go 的 `RWMutex` 是写优先，一个写者在等，新的读者全部排在它后面，所以禁止递归读锁[[6]](https://pkg.go.dev/sync)。示意算例里读请求每秒 2 万个、每次持读锁 0.5 ms 时，读优先锁下写者平均要等 1.10 s 才等到锁内没有读者的空档。
- **伪共享的代价按数量级计**：LMAX 的测量里，一个 64 位计数器单线程自增每次约 0.6 ns，两个线程用锁争同一个计数器时每次约 448 ns，相差 746.7 倍[[7]](https://lmax-exchange.github.io/disruptor/disruptor.html)。Netflix 2022 年公开的复盘里，JVM 中两个相邻字段落在同一 64 B 缓存行，48 vCPU 实例的吞吐只比 16 vCPU 实例多约 25%；先后去掉伪共享和真共享后，吞吐到了迁移初期的 3.5 倍[[8]](https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822)。
- **库里的锁也会成为瓶颈**：HAProxy 2025 年的测试里，OpenSSL 3.0.14 在完整握手时把 27% 的时间花在获取和释放读锁上，另有 26% 花在原子操作上；把锁换成更轻的实现，吞吐从约 21000 连接/秒升到约 36000 连接/秒[[9]](https://www.haproxy.com/blog/state-of-ssl-stacks)。

本篇属于全书的「并发与调度」维度，这个维度在 [RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md) 首次展开。RT-05 讲一组线程怎样共享任务队列，RT-06 讲只有一个执行者的事件循环与 GIL；本篇讲线程拿到任务之后，在共享数据上互相等待的那一段：锁、读写锁、原子变量和缓存行。第 1 章的 USL 和第 2 章的天花板 $`X \le 1/S`$ 贯穿全篇，第 3、4 章分别把它们用到读写锁和原子操作上，第 6 章的检查项也按这两条式子排列。缓存一致性协议、内核自旋锁与 futex 的实现属于 [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](https://zyaochen.github.io/sre-system/01-cpu-cache-hw/) 和 [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](https://zyaochen.github.io/sre-system/05-syscall-lock-ebpf/)，本篇只写应用层的锁设计、退化与用户态死锁。

![线程加到一定数量后，吞吐不升反降](assets/07-lock-contention-false-sharing/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 再加线程还有没有收益，峰值在哪 | USL 的争用项与一致性项、拟合与峰值并发 | 压测、`python3 calc/07.py` 的 `usl_fit()` |
| 第 2 章 | 为什么加核不加吞吐，等锁时间从哪来 | 1/S 天花板、M/D/1 排队、持锁 I/O、公平交接与护航 | 锁剖面、线程转储 |
| 第 3 章 | 为什么配置更新卡住，为什么进程挂住不动 | 读优先与写优先的饥饿、递归读锁、循环等待 | `jcmd Thread.print -l`、goroutine 转储 |
| 第 4 章 | 两个无关的变量为什么互相拖慢 | 伪共享与真共享、填充、分片、写时复制、CAS 与 ABA | `perf c2c`、CPI、mutex profile |
| 第 5 章 | 公开事故里锁和缓存行是怎样拖垮吞吐的 | JVM 超类缓存的伪共享与真共享、OpenSSL 3.0 的锁滥用、持锁写日志 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 线程越多吞吐越低：USL 的两个系数

线程数翻倍而吞吐下降，在 USL 里有一个明确的位置：一致性项让吞吐在某个并发数之后倒退。拿压测数据拟合出两个系数，就能算出峰值在哪，以及超过峰值以后每多一个线程损失多少。

### 1.1 单位与口径

本篇时间单位用 ns、µs、ms 和 s，CPU 周期写作「周期」；吞吐用 ops/s 或 req/s，引用原文的 RPS、连接/秒保持原样；内存用 B、KiB、MiB（1 KiB = 1024 B，1 MiB = 1024 KiB）。延迟一律写明是均值还是分位数：排队公式给的是均值，P99 用固定种子的模拟得到，两者在锁争用下能差好几倍。

「持锁时间」S 指一次进入临界区到释放的时间，「等锁时间」指从请求锁到拿到锁的时间，两者之和才是一次加锁操作在请求延迟里的占比。线程数 N 指同时争同一把锁或同一份数据的线程数，与机器核数、线程池大小不一定相等。文中所有示意参数都写明「示意」，计算结果来自 `python3 calc/07.py`，函数名在正文里点出。

### 1.2 USL：争用项与一致性项

Gunther 把 N 个并发单元的相对吞吐写成一个有理函数[[2]](https://arxiv.org/abs/0808.1431)：

$$
C(N) = \frac{N}{1 + \alpha (N-1) + \beta N (N-1)}
$$

$`\alpha`$ 是争用项，按 Gunther 的定义来自排队等待共享资源；$`\beta`$ 是一致性项，来自数据在各处之间变得一致所需的延迟[[1]](https://www.perfdynamics.com/Manifesto/USLscalability.html)。落到一个应用进程里，$`\alpha`$ 对应临界区、单写者队列这类只能串行的部分；$`\beta`$ 对应每增加一个参与者、每对参与者之间都要多做一次的同步，例如一个被所有核反复写的原子计数器、一把读写锁内部的读者计数，它们所在的缓存行要在核之间来回迁移。

$`\beta = 0`$ 时公式退化为 Amdahl 定律，吞吐单调上升并趋近 $`1/\alpha`$。$`\beta > 0`$ 时吞吐在

$$
N^{*} = \sqrt{\frac{1 - \alpha}{\beta}}
$$

处见顶，之后下降[[1]](https://www.perfdynamics.com/Manifesto/USLscalability.html)。$`\alpha`$ 决定曲线多早变平，$`\beta`$ 决定它会不会掉头。

### 1.3 算例 1：同一个争用项，三种一致性项

取 $`\alpha = 0.05`$（示意，相当于每个请求有 5% 的时间在一把全局锁里），比较 $`\beta`$ 为 0、0.0002、0.001 三种情形（`usl_table()`）：

| N | β = 0 | β = 0.0002 | β = 0.001 |
|---|---|---|---|
| 1 | 1.0 | 1.0 | 1.0 |
| 8 | 5.93 | 5.88 | 5.69 |
| 16 | 9.14 | 8.9 | 8.04 |
| 32 | 12.55 | 11.64 | 9.03 |
| 48 | 14.33 | 12.63 | 8.56 |
| 64 | 15.42 | 12.91 | 7.82 |

$`\beta = 0`$ 一列与 RT-05 第 1 章的 Amdahl 算例一致：8 个线程 5.93，上限 20。$`\beta = 0.0002`$ 时 $`N^{*} = 68.9`$，64 个线程以内看不到倒退，曲线只是变平。$`\beta = 0.001`$ 时 $`N^{*} = 30.8`$，整数峰值在 31 个线程，相对吞吐 9.04；到 64 个线程降到 7.82，是峰值的 0.865，也就是比峰值低 13.5%。

![β 为 0.001 时，64 线程的吞吐比 31 线程低 13.5%](assets/07-lock-contention-false-sharing/fig-02.svg)

这张表说明了一个容易被忽略的事实：$`\beta`$ 小到 0.001 时，16 个线程以内三条曲线几乎重合，差异要到 32 个线程以上才显出来。在小规格机器上压测通过的配置，换到大规格机器上可能直接落在倒退区。第 5 章 Netflix 的案例就是从 16 vCPU 换到 48 vCPU 时暴露的。

### 1.4 从压测数据拟合 α 和 β

USL 的价值在于可以从少量压测点反推两个系数。设单线程吞吐为 $`X(1)`$，$`C(N) = X(N)/X(1)`$，把公式变形为

$$
\frac{N}{C(N)} - 1 = \alpha (N-1) + \beta N (N-1)
$$

右边对 $`\alpha`$、$`\beta`$ 是线性的，用不带截距的最小二乘即可求解。示意数据：单线程 1000 req/s，2、4、8、16、24、32 线程分别测得 1940、3610、6020、7900、8050、7600 req/s。`usl_fit()` 拟合得到 $`\alpha = 0.0315`$、$`\beta = 0.00226`$，$`N^{*} = 20.7`$，峰值约 8143 req/s；外推到 48 线程约 6336 req/s。

拟合结果有三个用处。第一，线程池上限、`GOMAXPROCS`、连接池上限可以按 $`N^{*}`$ 往下留余量设置，超过 $`N^{*}`$ 的并发只会排队。第二，$`\beta`$ 明显大于零时，优化方向是找被所有线程写的共享数据（第 4 章），缩短临界区只能降 $`\alpha`$。第三，换机型前可以先用旧机型的拟合结果外推，提前发现倒退。

拟合有前提：压测期间 CPU 配额、数据集和请求结构保持不变，每个点跑到稳态；点数太少或只覆盖峰值以前的区间时，$`\beta`$ 的误差很大。$`\alpha`$、$`\beta`$ 是拟合出来的系数，不对应某一把具体的锁，定位还要靠第 4.4 节的剖析工具。SYS-01 从 CPU 缓存一致性一侧解释过 USL 的硬件来源，本篇不重复。

## 第 2 章 · 一把互斥锁的天花板是 1/S：临界区、持锁 I/O 与护航

互斥锁同一时刻只放行一个持有者，所以它的吞吐上限只取决于平均持锁时间。核数、线程数只影响有多少人在门外排队。

### 2.1 算例 2：持锁 2 ms，32 核也只有 500 ops/s

设每次请求都要进入同一个临界区，平均持锁 S = 2 ms。这把锁每秒最多完成 $`1/S = 500`$ 次，这是吞吐的硬上限，和机器有几个核无关。

再看一个封闭系统：32 个工作线程，每个线程循环处理请求，锁外的工作 Z = 8 ms（示意）。按操作定律，吞吐上界是 $`X \le \min(N/(S+Z),\ 1/S)`$，拐点在 $`N^{*} = (S+Z)/S = 5`$ 个线程（`lock_ceiling()`）。32 个线程远超拐点，吞吐停在 500 ops/s，代入响应时间定律 $`R = N/X - Z`$：

- 每个线程跑完一轮要 32 / 500 s = 64 ms，其中锁外 8 ms，在锁这一侧 56 ms；
- 56 ms 里真正持锁 2 ms，等锁 54 ms；
- 先进先出交接时，一个线程赶上其余 31 个都在排队，最坏等 62 ms；
- 按利用率定律，500 ops/s × 10 ms = 5，32 核里平均只有 5 个核在干活。

监控上看到的是 CPU 利用率不高、线程池满、请求延迟里有一大段解释不了的等待。线程从 32 加到 64，吞吐还是 500 ops/s，每轮的等锁时间翻倍。

### 2.2 开放系统：等锁时间按 1/(1−ρ) 增长

请求按泊松到达、持锁时间固定为 2 ms 时，这把锁是一个 M/D/1 队列，平均等锁时间由 Pollaczek–Khinchine 公式给出[[10]](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)：

$$
W_q = \frac{\rho\, S}{2 (1 - \rho)}, \qquad \rho = \lambda S
$$

P99 用 Lindley 递推 $`W_{k+1} = \max(0,\ W_k + S_k - A_{k+1})`$ 做固定种子模拟（`md1()`）：

| 到达率 | ρ | 平均等锁 | P99 等锁 |
|---|---|---|---|
| 300 ops/s | 0.6 | 1.5 ms | 9.1 ms |
| 400 ops/s | 0.8 | 4.0 ms | 20.8 ms |
| 450 ops/s | 0.9 | 9.0 ms | 43.2 ms |
| 480 ops/s | 0.96 | 24.0 ms | 106.2 ms |

到达率从 400 涨到 480，只多了 20%，平均等锁从 4.0 ms 变成 24.0 ms，P99 从 20.8 ms 变成 106.2 ms。排队论的这条曲线在 [CTL-02｜控制论基础｜排队论给控制器的约束：利特尔定律、利用率拐点、尾延迟放大与滞后信号](https://zyaochen.github.io/sre-control/02-queueing-for-controllers/) 有完整推导；对锁来说，结论是一把利用率超过 0.8 的锁已经在主导尾延迟。

![持锁 2 ms 的临界区，每秒 480 次时 P99 等锁 106.2 ms](assets/07-lock-contention-false-sharing/fig-03.svg)

### 2.3 持锁做 I/O：1% 的慢操作决定所有人的等待

临界区里最常见的意外是 I/O：同步写日志、调用远端缓存、查一次 DNS、刷一次磁盘。它们大多数时候很快，偶尔很慢，而偶尔的那一次会让所有排队者一起等。

示意算例：每秒 300 次加锁，正常持锁 2 ms，其中 1% 的临界区里多做一次 50 ms 的同步 I/O（`io_under_lock()`）。平均持锁时间只从 2 ms 变成 2.5 ms，天花板从 500 降到 400 ops/s；但 M/G/1 的平均等待取决于持锁时间的二阶矩，$`E[S^2]`$ 从 4 ms² 变成 31.0 ms²：

$$
W_q = \frac{\lambda\, E[S^2]}{2 (1 - \rho)}
$$

结果是 ρ 从 0.6 变成 0.75，平均等锁从 1.5 ms 变成 18.6 ms，是原来的 12.4 倍；P99 等锁从 9.1 ms 变成 132.2 ms。到达率涨到 450 ops/s 时，ρ = 1.125，排队无界增长，这把锁已经过载，所有经过它的请求都会超时。

所以临界区里的 I/O 很少能用平均耗时评估。常见的改法有三种：把 I/O 挪到锁外，锁内只做内存操作；锁内复制出需要的数据后立刻释放，再在锁外处理；日志改为异步写入，并给异步队列设上限与丢弃策略，否则问题会从锁转移到队列和内存，见 [RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)。日志框架怎样阻塞业务线程，[RT-18｜韧性与诊断｜热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md) 会展开。

### 2.4 护航效应：公平交接把切换时间算进持锁时间

护航（Lock Convoy）指多个同优先级线程反复争同一把锁，形成一条持续不散的等待队列[[11]](https://en.wikipedia.org/wiki/Lock_convoy)。Joe Duffy 2006 年解释过公平锁为什么会加剧护航：锁释放时直接交给等待队列里的下一个线程，这个线程还在睡眠，要被唤醒、被调度，这段通信和上下文切换的时间实际上延长了持锁时间；他给的上下文切换成本是 4,000 到 10,000 个周期以上[[12]](https://joeduffyblog.com/2006/12/14/anticonvoy-locks-in-windows-server-2003-sp1-and-windows-vista/)。

他的算例是：每 2,000 周期来一个线程，每个线程持锁 1,000 周期，锁的利用率是 0.5，本来很宽松。一旦出现一次等待并按公平策略交接，下一个持有者要到 C = 4,000 周期后才开始运行，这期间平均又来了 2 个线程，它们也只能排队并等待交接；有效持锁时间变成 5,000 周期，利用率变成 2.5，队列再也消化不掉[[12]](https://joeduffyblog.com/2006/12/14/anticonvoy-locks-in-windows-server-2003-sp1-and-windows-vista/)（`convoy_handoff()`）。Duffy 的结论是去掉严格的公平策略，系统就能扩展。下图横轴是 CPU 周期，刻度为 0、4000、8000、12000、16000。

![公平交接让 1000 周期的持锁占用 5000 周期](assets/07-lock-contention-false-sharing/fig-04.svg)

主流运行时的做法都是默认不公平、必要时再公平：

- Go 的 `sync.Mutex` 有正常模式和饥饿模式。正常模式下被唤醒的等待者要和新到的 goroutine 竞争，新来的已经在 CPU 上，往往赢；一个等待者超过 1 ms 没拿到锁，锁切到饥饿模式，释放时直接交给队首，新来的不自旋、直接排到队尾。队首等待者等待不到 1 ms 或者已是最后一个时切回正常模式。源码注释写明正常模式性能好得多，饥饿模式用来防止尾延迟的病态情形[[3]](https://github.com/golang/go/blob/master/src/internal/sync/mutex.go)。这一机制随 Go 1.9 引入，发布说明的原话是「Mutex is now more fair」[[13]](https://go.dev/doc/go1.9)。
- Java 的 `ReentrantLock` 默认非公平。文档写明，多线程访问的公平锁整体吞吐可能更低，常常低很多，换来的是等锁时间方差更小、保证不饿死；不带超时的 `tryLock()` 不遵守公平设置，锁空闲就直接拿走[[4]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantLock.html)。

两种设计的取舍一致：允许插队换吞吐，等得太久时再保证队首能拿到锁。线上如果看到一把锁的等锁时间分布呈长尾、上下文切换次数随负载线性增长，先查是否开了公平锁，再查持锁时间里是否夹着会让出 CPU 的操作。护航在 GIL 上的同类问题见 RT-06 第 5.3 节；内核侧 futex 的唤醒路径见 SYS-05。

## 第 3 章 · 读写锁总要饿死一方，死锁靠顺序预防

读写锁允许多个读者同时持锁，看起来是读多写少场景的标准答案。但它的公平策略要在读者和写者之间二选一，选哪一边，另一边就可能被饿死；而读锁本身也是一个被所有读者写的计数器。

### 3.1 三个运行时的三种策略

| 实现 | 默认策略 | 文档里写明的后果 |
|---|---|---|
| glibc `pthread_rwlock_t` | 读优先 `PTHREAD_RWLOCK_PREFER_READER_NP` | 只要还有读者，写者就会饿死；`PREFER_WRITER_NP` 被 glibc 忽略，`PREFER_WRITER_NONRECURSIVE_NP` 在不递归加读锁时避免写者饿死 |
| Go `sync.RWMutex` | 写优先 | 有写者在等时，新的 `RLock` 阻塞到写者拿到并释放锁；因此禁止递归读锁，读锁不能升级为写锁 |
| Java `ReentrantReadWriteLock` | 非公平 | 持续争用下可能无限期推迟一个或多个读者或写者；读锁升级为写锁不可能成功 |

来源分别是 glibc 的 man page[[5]](https://man7.org/linux/man-pages/man3/pthread_rwlockattr_setkind_np.3.html)、Go `sync` 包文档[[6]](https://pkg.go.dev/sync)和 Java 文档[[14]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantReadWriteLock.html)。Java 的公平模式按近似到达顺序分配，释放时要么给等得最久的写者，要么给一组等得比所有写者都久的读者[[14]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantReadWriteLock.html)。

### 3.2 读优先：写者要等锁内无读者的空档

读优先时，只要读者一个接一个地来，写者就拿不到锁。把读者看成按泊松到达、各自持锁 S 的 M/G/∞ 系统，持续有读者在锁内的时段平均长 $`E[B] = (e^{\rho} - 1)/\lambda`$，$`\rho = \lambda S`$ 是平均同时在锁内的读者数。取每次读 0.5 ms（示意），`rw_writer_wait()` 给出：

| 读请求速率 | ρ | 一段连续有读者的时段平均长度 |
|---|---|---|
| 5000/s | 2.5 | 2.24 ms |
| 10000/s | 5 | 14.74 ms |
| 20000/s | 10 | 1.10 s |
| 30000/s | 15 | 约 109 s |

在随机时刻到达的写者，用 `rw_writer_wait_mc()` 模拟：读请求 5000/s 时 92.1% 的写者要等，平均 1.76 ms，P99 8.72 ms；10000/s 时平均 14.77 ms，P99 69.06 ms，与上表的量级一致。读速率每翻一倍，写者等待按 $`e^{\rho}`$ 增长，从毫秒级跳到秒级再到分钟级。线上的表现是配置热更新、缓存刷新这类写操作偶尔卡住几秒，读流量越高卡得越久，低峰期复现不出来。

### 3.3 写优先：一个慢读者挡住所有读者，递归读锁直接死锁

写优先解决了写者饥饿，代价转给了读者。示意算例（`writer_pref_block()`）：一个读者持读锁 200 ms（例如在读锁里遍历一个大集合），写者在第 10 ms 到达并开始等，持写锁 1 ms。从第 10 ms 到第 201 ms，所有新来的读请求都排在写者后面；读请求每秒 5000 个时，这 191 ms 里有 955 个读请求被挡住，最长等 191 ms。读操作本身只要几微秒，延迟却由最慢的那个读者和写者共同决定。下图横轴是时间，刻度为 0、40、80、120、160、200、240 ms。

![一个慢读者加一个写者，挡住随后 191 ms 的全部读请求](assets/07-lock-contention-false-sharing/fig-05.svg)

写优先还让递归读锁变成死锁：goroutine A 持有读锁，写者 W 开始等，A 在同一调用链里再次 `RLock`，这次排在 W 后面；W 等 A 释放，A 等 W 完成，两边都不动。Go 文档正是因此禁止递归读锁[[6]](https://pkg.go.dev/sync)。Java 这边的同类陷阱是在持有读锁时请求写锁，文档写明读者请求写锁永远不会成功[[14]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantReadWriteLock.html)。

读写锁还有一个与策略无关的问题：读锁要更新一个所有读者共享的计数器。Go 的 issue #17973 记录了这一点，`RLock`/`RUnlock` 在 1 个 goroutine 时每次 72.6 ns，256 个 goroutine、`-cpu 64` 时每次 602 ns，约 8.3 倍；对照组改调空函数则没有退化，作者推测原因是 `readerCount` 上的缓存争用[[15]](https://github.com/golang/go/issues/17973)。这个 issue 2016 年提出，截至 2026 年 12 月仍未关闭。讨论里 Dmitry Vyukov 给出的替代方案是读多写少的场景改用 `atomic.Value`，它对读者几乎没有额外开销[[15]](https://github.com/golang/go/issues/17973)。读锁能扩展的前提是临界区足够长、读者足够多，否则读写锁的开销可能比一把普通互斥锁还大。

### 3.4 用户态死锁：四个条件，破坏循环等待最便宜

死锁要同时满足四个条件：互斥、持有并等待、不可抢占、循环等待，统称 Coffman 条件，出自 1971 年 Coffman 的论文；多数预防手段针对第四个条件，例如给资源定一个偏序，所有线程按同一顺序加锁[[16]](https://en.wikipedia.org/wiki/Deadlock_%28computer_science%29)。应用代码里可落地的做法：

- 给锁编号或分层，跨多把锁时按编号从小到大获取，在代码评审和测试里检查顺序；
- 持锁时不调用外部代码：回调、监听器、日志 appender、远程调用都可能在内部加锁，顺序无法控制；
- 需要同时拿多把锁又无法定序时，用带超时的 `tryLock(timeout)`，超时后全部释放、退避重试，并对超时计数告警；
- 读写锁按 3.3 节的规则使用，不递归、不升级。

检测手段因运行时而异。Go 运行时只在所有 goroutine 都睡着时报 `fatal error: all goroutines are asleep - deadlock!`，判断依据是正在运行的 M 数量为零[[17]](https://github.com/golang/go/blob/master/src/runtime/proc.go)。服务进程里还有网络轮询、定时器等 goroutine 在跑，两个业务 goroutine 互相等待的部分死锁不会被报出来，只能看 goroutine 转储里长时间停在同一把锁上的栈。Java 的 `ThreadMXBean.findDeadlockedThreads()` 能找出在对象监视器或 `java.util.concurrent` 同步器上成环等待的平台线程，不包括虚拟线程，文档提醒它用于排障、开销可能较高[[18]](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/ThreadMXBean.html)。`jcmd <pid> Thread.print -l` 打印所有线程栈并附带 `java.util.concurrent` 锁信息，影响等级标为 Medium，随线程数增加[[19]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)。数据库里的锁等待与死锁检测见 [DATA-02｜存储引擎｜事务隔离与并发控制：MVCC 快照、间隙锁死锁、写偏序与长事务膨胀](https://zyaochen.github.io/sre-data/02-mvcc-locks-isolation/)，线上取证的风险控制见 RT-19。

## 第 4 章 · 原子操作不等于没有争用：伪共享、分片与快照

把锁换成原子操作，去掉的是阻塞和上下文切换，缓存行在核之间的迁移还在。多个核写同一个变量是真共享，写同一缓存行上的不同变量是伪共享，两者在 USL 里都计入一致性项 $`\beta`$。

### 4.1 算例 3：同一个计数器，从 0.6 ns 到 448 ns

Martin Thompson 对伪共享的定义是：多个核上的线程修改恰好位于同一缓存行的独立变量，导致缓存行在核之间反复失效；他写道最常见的缓存行大小是 64 B[[20]](https://mechanical-sympathy.blogspot.com/2011/07/false-sharing.html)。LMAX Disruptor 论文用一个更直接的实验量化了争用的代价：在 2.4 GHz 的 Westmere EP 上把一个 64 位计数器自增 5 亿次[[7]](https://lmax-exchange.github.io/disruptor/disruptor.html)。把论文表 1 的总耗时折成每次自增（`disruptor_per_op()`）：

| 方式 | 总耗时 | 每次 |
|---|---|---|
| 单线程 | 300 ms | 0.6 ns |
| 单线程 + volatile 写 | 4,700 ms | 9.4 ns |
| 单线程 + CAS | 5,700 ms | 11.4 ns |
| 单线程 + 锁 | 10,000 ms | 20 ns |
| 双线程 + CAS | 30,000 ms | 60 ns |
| 双线程 + 锁 | 224,000 ms | 448 ns |

两个线程用锁争同一个计数器，比单线程无锁慢 746.7 倍，比单线程加锁慢 22.4 倍；两个线程用 CAS 比单线程 CAS 慢 5.26 倍。这是 2011 年的硬件，绝对值只作量级参考，结构性结论没有变：无争用的锁和原子操作已经比普通写贵一个数量级，有争用时再贵一到两个数量级。

![两个线程争一把锁，每次自增从 0.6 ns 变成 448 ns](assets/07-lock-contention-false-sharing/fig-06.svg)

### 4.2 填充与分片：用内存换掉写争用

伪共享的直接解法是让每个高频写的变量独占一条缓存行。JEP 142 在 Java 8 中定义了一种方式，标注某些字段很可能在多核之间高度争用，让虚拟机把它们安排到不同的缓存行；它对内存争用的描述是两个核使用的两个内存位置落在同一缓存行、且至少一个核在写[[21]](https://openjdk.org/jeps/142)。Go 的 `golang.org/x/sys/cpu` 提供 `CacheLinePad`，注释写明用于填充结构体以避免伪共享[[22]](https://github.com/golang/sys/blob/master/cpu/cpu.go)。

填充只能去掉伪共享。所有核写同一个计数器是真共享，要靠分片：每个核或每个线程写自己的那一份，读的时候求和。Java 的 `LongAdder` 就是这样，更新有争用时内部变量的集合会动态增长；文档说低争用时它和 `AtomicLong` 特性相近，高争用时吞吐明显更高，代价是更多内存；`sum()` 返回的不是原子快照，求和期间的并发更新可能没有计入[[23]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/atomic/LongAdder.html)。所以分片计数器适合统计指标，不适合做「余额不能为负」这类需要精确判断的控制。

分片加填充的内存代价按核数乘缓存行算（`padding_cost()`，示意）：64 核、每份 64 B，一个计数器 64 × 64 B = 4 KiB；一个进程有 10,000 个这样的计数器（例如按接口、按租户打点）时是 39.1 MiB，而每个计数器只用一个 8 B 原子变量时只有 78.1 KiB，相差 512 倍。分片只给真正的热点用，按标签维度无限增长的指标不要分片。

![按核分片消掉写争用，代价是读要求和、内存变大](assets/07-lock-contention-false-sharing/fig-07.svg)

### 4.3 读多写少：写时复制快照，以及无锁结构的几个陷阱

配置、路由表、特征开关这类数据每秒被读几万次、几分钟才改一次，适合写时复制：写者复制一份、修改、用一次原子写把整个对象替换掉，读者只做一次原子读，拿到的是某个完整版本。Go `sync/atomic` 的示例就是这个模式，用写时复制维护频繁读、很少更新的数据结构[[24]](https://github.com/golang/go/blob/master/src/sync/atomic/example_test.go)。Java 的 `CopyOnWriteArrayList` 每次修改都复制底层数组，文档说这通常代价太高，但在遍历远多于修改时可能比其他方案更高效[[25]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CopyOnWriteArrayList.html)。Go 1.9 加入的 `sync.Map` 针对两种场景优化：键只写一次、读很多次的只增缓存，以及多个 goroutine 读写互不相交的键集合[[6]](https://pkg.go.dev/sync)[[13]](https://go.dev/doc/go1.9)。写时复制的代价是每次写都分配一份完整副本，写频率一高就变成分配速率和 GC 压力，内存侧的影响见 RT-01、RT-02。

无锁结构常见的几个陷阱：

- CAS 重试：争用时 CAS 失败要重读重试，上表里两个线程的 CAS 已经是单线程的 5.26 倍，线程更多时失败率和缓存行迁移一起增加。「无锁」保证的是有线程在前进，单个请求的延迟并无保证。
- ABA：一个位置被读两次、值相同，就推断中间没有变化，但其他线程可能已经把它改走又改回[[26]](https://en.wikipedia.org/wiki/ABA_problem)。Java 的 `AtomicStampedReference` 用一个整数戳和引用一起原子更新来区分这种情况[[27]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/atomic/AtomicStampedReference.html)。
- 真共享藏在库里：读写锁的读者计数、JVM 内部的类型检查缓存、TLS 库内部的锁，应用代码里看不到。第 5 章两个公开案例都属于这一类。

### 4.4 定位：先分清是在等锁还是在抢缓存行

锁争用和缓存行争用在 CPU 利用率上的表现相反。等锁的线程不在 CPU 上，CPU 剖析看不到它们，要用 off-CPU 分析，它测量线程阻塞的时间及其调用栈，与 CPU 剖析互补[[28]](https://www.brendangregg.com/offcpuanalysis.html)。抢缓存行的线程一直在 CPU 上，利用率很高，但每条指令要等很多周期，CPI 升高。

![先分清是在等锁还是在抢缓存行，再选工具](assets/07-lock-contention-false-sharing/fig-09.svg)

两类问题各有现成工具：

- Go：mutex profile 报告锁争用，block profile 报告阻塞在同步原语上的位置，两者默认都不开启，分别用 `runtime.SetMutexProfileFraction` 和 `runtime.SetBlockProfileRate` 打开[[29]](https://go.dev/doc/diagnostics)。
- JVM：async-profiler 的 `-e lock` 模式记录进入锁或监视器所花的纳秒数，`--nativelock` 拦截 `pthread_mutex_lock`、`pthread_rwlock_rdlock`、`pthread_rwlock_wrlock`，统计原生锁的等待时间[[30]](https://github.com/async-profiler/async-profiler/blob/master/docs/ProfilingModes.md)。
- 缓存行：`perf c2c` 做共享数据的 C2C/HITM 分析，用来追踪缓存行争用[[31]](https://man7.org/linux/man-pages/man1/perf-c2c.1.html)；它的输出解读见 SYS-01。JIT 代码和容器里的剖析开销见 [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)。

排查锁等待时，先取运行时的互斥/阻塞剖面或内核锁争用统计：

```bash
# Rank Go mutex contention and sync blocking stacks via pprof
go tool pprof -top 'http://127.0.0.1:6060/debug/pprof/mutex'
go tool pprof -top 'http://127.0.0.1:6060/debug/pprof/block'
# Record and summarize kernel lock contention for 10 seconds with perf lock
perf lock record -p <pid> -- sleep 10
perf lock report
```

若线程一直在 CPU 上而吞吐退化，再测 CPI 并抓跨核缓存行 HITM：

```bash
# Check CPI and cache misses to separate on-CPU coherence stalls from off-CPU waits
perf stat -e cycles,instructions,cache-misses -p <pid> -- sleep 15
# Capture cache-to-cache HITM transfers to pinpoint false sharing
perf c2c record -F 60000 -p <pid> -- sleep 10
perf c2c report --stdio -i perf.data | head -n 40
```

## 第 5 章 · 典型故障与公开事故：JVM 超类缓存的伪共享与真共享、OpenSSL 3.0 的锁滥用与持锁写日志的护航

三个案例分别对应第 4、2、3 章的机制：一次是 JVM 内部的缓存行争用，一次是第三方库内部的读写锁和原子操作，一次是应用代码在锁里做 I/O。GIL 上的护航效应已在 RT-06 第 5.3 节以 CPython bpo-7946 为例讲过，本章不重复。

### 5.1 【公开事故】Netflix 2022：JVM 超类缓存的伪共享与真共享，吞吐到了迁移初期的 3.5 倍

Netflix 2022 年 11 月在技术博客公开了这次排查[[8]](https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822)，以下事实均取自原文。

一个 CPU 密集的 Java 微服务（原文称 GS2）从 m5.4xl（16 vCPU）迁到 m5.12xl（48 vCPU），预期单实例吞吐大约翻三倍。实际在相同的 55% CPU 目标下，吞吐平均只增加约 25%，平均延迟变差超过 50%。节点分成两群：少数节点 CPU 和延迟都低而且稳定，其余节点高而且抖动，低的那一群只占约 12%，比例长期稳定。火焰图和 JFR 在两群节点之间看不出区别。

转折来自硬件计数器。用 PerfSpect 采集的 PMU 计数显示，慢节点的 CPI 接近快节点的 3 倍，`MACHINE_CLEARS` 计数是 4 倍；再用 Intel vTune 做微架构剖析，热点代码里有些指令的 CPI 超过 100。追到 JVM 源码，问题出在子类型检查：这类负载反复更新类元数据里的 `_secondary_super_cache` 字段，而它紧挨着被读取的 `_secondary_supers` 字段。缓存行 64 B、指针 8 B，两个字段落在不同缓存行的概率是 1/8，即 12.5%，正好对上快节点的比例（`netflix_cacheline()`）。

修复分两步。第一步在两个字段之间加填充，慢节点那一群消失了，但单节点吞吐仍然推不过约 150 RPS，目标是约 250 RPS。再次剖析发现瓶颈还在同一处，这次是真共享：同一个字段被多个线程读写。第二步关掉对这个超类缓存的写入，用命令行开关控制，吞吐在同样 55% 的 CPU 目标下到了约 350 RPS，原文称这是迁到 m5.12xl 后初始吞吐的 3.5 倍，平均延迟和尾延迟都下降。按 350 RPS 与 3.5 倍反推，迁移初期约 100 RPS（推算，原文没有直接给出这个数）。

![去掉伪共享只到约 150 RPS，再去掉真共享才到约 350 RPS](assets/07-lock-contention-false-sharing/fig-08.svg)

原文还提到，他们后来找到一个描述同一问题、搁置了五年多的缺陷 JDK-8180450。OpenJDK 社区随后由 Andrew Haley 提交 PR #18309「8180450: secondary_super_cache does not scale well」，描述是两个线程反复更新这个缓存时，缓存行在核之间来回迁移，导致严重变慢。该 PR 于 2024 年 4 月 16 日合入[[32]](https://github.com/openjdk/jdk/pull/18309)，对应提交在 `jdk-23-ga` 标签中、不在 `jdk-22-ga` 中（据 GitHub 标签比对）。

这个案例对 SRE 的启示有三点。第一，规格升级后的吞吐不按核数线性增长，要在新规格上压测，用第 1 章的 USL 拟合判断是否进入倒退区。第二，CPU 剖析、火焰图和 JFR 看不出伪共享，CPI 和硬件计数器才看得出。第三，去掉伪共享之后，同一处可能还有真共享，修复后要再测一次。

### 5.2 【公开事件·审计报告】HAProxy 2025：OpenSSL 3.0 的锁滥用让 TLS 握手吞吐减半

HAProxy 的 Willy Tarreau 与 William Lallemand 2025 年 5 月发表《The State of SSL Stacks》，测试了多个 TLS 库在 HAProxy 下的扩展性[[9]](https://www.haproxy.com/blog/state-of-ssl-stacks)。这是第三方对开源库的公开测试，以下数字均取自原文。

问题最早出现在压测工具上：负载生成机跑 Ubuntu 22.04 自带的 OpenSSL 3.0.2，48 核的机器每秒产生不了 400 个以上的连接，追踪显示线程在 libcrypto 里互相等待；改为链接 OpenSSL 1.1.1 后立即达到每秒 140,000 个连接，是原来的 350 倍。原文提到，服务端模式下读锁的数量是 OpenSSL 1.1.1 的 5 倍，客户端模式根本测不下去；作者的结论是锁的滥用是 OpenSSL 3.0 性能退化的主因，3.1 起用原子操作替换了部分锁。

正式测试在 AWS r8g.16xlarge（64 个 Graviton4 核）上进行。完整握手场景里，OpenSSL 1.1.1 约 48000 连接/秒，3.1 到 3.4-dev 约 42500 连接/秒，3.0.2 和 3.0.14 约 21000 连接/秒，在 32 线程左右进入平台期。剖析显示 OpenSSL 3.0.14 把 27% 的时间花在获取和释放读锁上，另有 26% 花在原子操作上，合计 53%；把 HAProxy 构建切到它自己的轻量锁之后，其他库的结果不变，只有 OpenSSL 3.0 升到约 36000 连接/秒，约为原来的 1.71 倍。会话恢复场景更严重：3.0.2 在 16 线程及以上只有每秒 1500–1600 个连接，3.0.14 最高 3700 个。

对照第 1 章，这是 $`\beta`$ 主导的曲线：12–16 个线程以前各个库表现相近，之后分化，OpenSSL 3.0 在 32 线程左右封顶。应用侧能做的事情有限，主要是三件：确认运行时实际加载的 TLS 库版本（容器基础镜像决定，不一定是代码里声明的那个）；压测时把线程数扫到生产核数以上，看握手吞吐是否在中途变平；在 `perf` 或 async-profiler 的 `--nativelock` 输出里看 `pthread_rwlock_*` 是否进入前几名。

### 5.3 【示意】持锁同步写日志：日志盘变慢，整个服务一起超时

以下为按机制构造的示意场景，数字为算例。

一个 Java 服务用 `synchronized` 方法保护一个本地缓存，每次读写缓存约 2 ms。某次需求在这个方法里加了一行审计日志，日志框架配置为同步写文件。平时写日志很快；日志盘被另一个进程的批量写占满时，约 1% 的调用要等 50 ms。

按第 2.3 节的算例，每秒 300 次调用时，这把锁的平均等待从 1.5 ms 变成 18.6 ms，P99 从 9.1 ms 变成 132.2 ms。上游的超时重试把到达率推到每秒 450 次，ρ = 1.125，队列不再收敛：业务线程池被等锁的线程占满，健康检查也排不上，实例被判为不健康，流量转到其他实例，它们的日志盘也在同一批共享存储上，于是一起变慢。

值班看到的现象：CPU 利用率不到三成，线程池活跃线程数顶满，`jcmd <pid> Thread.print -l` 里几十个线程是 `BLOCKED (on object monitor)`，等的是同一个对象，持有它的那个线程栈停在文件写入上。处置顺序：先把审计日志降级或改成带上限的异步 appender，再把日志调用移出 `synchronized`。事后用 async-profiler 的 `-e lock` 确认这把锁的等待时间回落，并把重试改为有预算的重试，做法见 [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)。

## 第 6 章 · Runbook：锁争用、读写锁、死锁与伪共享

- [ ] **加线程有无收益**：在固定 CPU 配额下压测 1、2、4、8、16、32 线程（直到生产核数以上），把结果代入 `python3 calc/07.py` 的 `usl_fit()`；当前并发超过拟合出的 N* 则调低线程池或 `GOMAXPROCS`，$`\beta`$ 明显大于 0 时转查第 4 章的共享写。
- [ ] **锁的天花板**：从锁剖面或埋点拿到热点锁的平均持锁时间 S，算 1/S；业务峰值到达率超过 1/S 的 80%（示意阈值）则先缩短临界区或拆锁，再考虑扩实例，扩线程无效。
- [ ] **Go 锁剖面**：启动时开启 `runtime.SetMutexProfileFraction(100)` 与 `runtime.SetBlockProfileRate(...)`（采样率为示意），随后用 `go tool pprof http://localhost:6060/debug/pprof/mutex` 查看。某个调用点占总等待时间一半以上时，列为首要治理对象。
- [ ] **JVM 锁剖面**：`asprof -e lock -t --lock 5ms -d 30 -f lock.html <pid>`；同一把锁的累计等待超过采样时长的 10%（示意阈值）则查它的临界区；`--nativelock` 用来看 JNI 和原生库里的 `pthread` 锁。
- [ ] **持锁做 I/O**：在线程转储里找持锁线程的栈，栈顶是 socket、文件写、DNS 或日志 appender 时，把这段移出锁；用 `io_under_lock()` 代入实测的慢操作比例与耗时，估算等待放大倍数。
- [ ] **公平锁与护航**：`grep -rn "new ReentrantLock(true)\|new ReentrantReadWriteLock(true)" src/`；有命中且该锁的上下文切换随负载线性上升，评估改回默认非公平；确需公平时保持临界区短于 1 µs 级别的内存操作（示意）。
- [ ] **读写锁写者饥饿**：给写锁加等待时间埋点；glibc 读写锁的写者等待 P99 超过 1 s（示意阈值），或配置更新耗时随读流量上升，则把属性改为 `PTHREAD_RWLOCK_PREFER_WRITER_NONRECURSIVE_NP`，或换成写时复制快照。
- [ ] **读写锁读者被挡**：Go `RWMutex` 的读延迟出现与写操作同步的尖刺时，检查读锁里是否有长遍历或 I/O；单次持读锁超过 10 ms（示意阈值）则拆小读临界区，或改用 `atomic.Value` 存快照。
- [ ] **递归读锁与锁升级**：`grep -rn "RLock()" --include=*.go` 后逐个检查调用链里是否会再次 `RLock` 同一把锁；Java 侧检查是否在持有读锁时请求写锁；发现即改，这两种在高负载下会直接死锁。
- [ ] **死锁检测**：JVM 运行 `jcmd <pid> Thread.print -l | grep -A 20 "Found one Java-level deadlock"`，有输出即确认死锁，保存转储后重启并按锁顺序修复。Go 用 `curl -s -m 20 'localhost:6060/debug/pprof/goroutine?debug=2'`，多个 goroutine 长时间停在 `sync.(*Mutex).Lock` 或 `sync.(*RWMutex).RLock` 且彼此持有对方要的锁即为部分死锁。
- [ ] **伪共享与真共享**：用 `perf stat -e cycles,instructions -p <pid> -- sleep 30` 算 CPI。若比同版本低并发实例高出 2 倍以上（示意阈值），跑 `perf c2c record -p <pid> -- sleep 10` 和 `perf c2c report --stdio`，定位 HITM 最多的缓存行落在哪个结构体字段，再决定填充还是分片。
- [ ] **共享计数器与库版本**：热点原子计数器改为 `LongAdder` 或按核分片前，用 `padding_cost()` 估算内存；同时确认实际加载的 TLS 等原生库版本（`ldd` 或 `/proc/<pid>/maps`），OpenSSL 3.0.x 且握手吞吐在中途变平时，按 5.2 节评估升级到 3.1 及以上或更换实现。

## 延伸阅读

- 本书上一篇：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，GIL 的护航效应与 goroutine 部分死锁。
- 本书下一篇：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)，锁外的异步队列与背压。
- 本书：[RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md)，Amdahl 串行部分与线程池大小。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，线上抓线程转储与锁剖面的风险控制。
- 本书：[RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md)，死锁后的自动转储与重启。
- [SYS-01｜内核｜CPU 微架构与硬件异常：流水线、IPC、Cache 一致性与 MCE/EDAC](https://zyaochen.github.io/sre-system/01-cpu-cache-hw/)：MESI、伪共享的硬件机制与 `perf c2c`。
- [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](https://zyaochen.github.io/sre-system/05-syscall-lock-ebpf/)：futex、内核锁与 RCU。
- [CTL-02｜控制论基础｜排队论给控制器的约束：利特尔定律、利用率拐点、尾延迟放大与滞后信号](https://zyaochen.github.io/sre-control/02-queueing-for-controllers/)：利用率拐点与尾延迟放大。
- [CTL-05｜过载与准入｜自适应并发限制：AIMD、Vegas、Gradient 算法、最小 RTT 估计与并发上限漂移](https://zyaochen.github.io/sre-control/05-adaptive-concurrency/)：用延迟信号把并发限制在 N* 附近。
- [DATA-02｜存储引擎｜事务隔离与并发控制：MVCC 快照、间隙锁死锁、写偏序与长事务膨胀](https://zyaochen.github.io/sre-data/02-mvcc-locks-isolation/)：数据库里的锁等待与死锁。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：PMU 采样与持续剖析。

## 参考文献

[1] Neil J. Gunther. How to Quantify Scalability: The Universal Scalability Law (USL) (2020) [https://www.perfdynamics.com/Manifesto/USLscalability.html](https://www.perfdynamics.com/Manifesto/USLscalability.html)

[2] Neil J. Gunther. A General Theory of Computational Scalability Based on Rational Functions, arXiv:0808.1431 (2008) [https://arxiv.org/abs/0808.1431](https://arxiv.org/abs/0808.1431)

[3] The Go Authors. src/internal/sync/mutex.go (2026) [https://github.com/golang/go/blob/master/src/internal/sync/mutex.go](https://github.com/golang/go/blob/master/src/internal/sync/mutex.go)

[4] Oracle. Class ReentrantLock, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantLock.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantLock.html)

[5] Linux man-pages. pthread_rwlockattr_setkind_np(3) (2024) [https://man7.org/linux/man-pages/man3/pthread_rwlockattr_setkind_np.3.html](https://man7.org/linux/man-pages/man3/pthread_rwlockattr_setkind_np.3.html)

[6] The Go Authors. Package sync (2026) [https://pkg.go.dev/sync](https://pkg.go.dev/sync)

[7] Martin Thompson, Dave Farley, Michael Barker, Patricia Gee, Andrew Stewart. Disruptor: High performance alternative to bounded queues for exchanging data between concurrent threads (2011) [https://lmax-exchange.github.io/disruptor/disruptor.html](https://lmax-exchange.github.io/disruptor/disruptor.html)

[8] Vadim Filanovsky, Harshad Sane. Seeing through hardware counters: a journey to threefold performance increase, Netflix Technology Blog (2022) [https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822](https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822)

[9] Willy Tarreau, William Lallemand. The State of SSL Stacks, HAProxy Technologies Blog (2025) [https://www.haproxy.com/blog/state-of-ssl-stacks](https://www.haproxy.com/blog/state-of-ssl-stacks)

[10] Wikipedia. Pollaczek–Khinchine formula (2026) [https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)

[11] Wikipedia. Lock convoy (2026) [https://en.wikipedia.org/wiki/Lock_convoy](https://en.wikipedia.org/wiki/Lock_convoy)

[12] Joe Duffy. Anti-convoy locks in Windows Server 2003 SP1 and Windows Vista (2006) [https://joeduffyblog.com/2006/12/14/anticonvoy-locks-in-windows-server-2003-sp1-and-windows-vista/](https://joeduffyblog.com/2006/12/14/anticonvoy-locks-in-windows-server-2003-sp1-and-windows-vista/)

[13] The Go Authors. Go 1.9 Release Notes (2017) [https://go.dev/doc/go1.9](https://go.dev/doc/go1.9)

[14] Oracle. Class ReentrantReadWriteLock, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantReadWriteLock.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/locks/ReentrantReadWriteLock.html)

[15] Bryan C. Mills. sync: RWMutex scales poorly with CPU count, golang/go issue #17973 (2016) [https://github.com/golang/go/issues/17973](https://github.com/golang/go/issues/17973)

[16] Wikipedia. Deadlock (computer science) (2026) [https://en.wikipedia.org/wiki/Deadlock_%28computer_science%29](https://en.wikipedia.org/wiki/Deadlock_%28computer_science%29)

[17] The Go Authors. src/runtime/proc.go (2026) [https://github.com/golang/go/blob/master/src/runtime/proc.go](https://github.com/golang/go/blob/master/src/runtime/proc.go)

[18] Oracle. Interface ThreadMXBean, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/ThreadMXBean.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/ThreadMXBean.html)

[19] Oracle. The jcmd Command, Java SE 21 Tools Reference (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)

[20] Martin Thompson. False Sharing, Mechanical Sympathy (2011) [https://mechanical-sympathy.blogspot.com/2011/07/false-sharing.html](https://mechanical-sympathy.blogspot.com/2011/07/false-sharing.html)

[21] Jesper Wilhelmsson, Tony Printezis. JEP 142: Reduce Cache Contention on Specified Fields (2011) [https://openjdk.org/jeps/142](https://openjdk.org/jeps/142)

[22] The Go Authors. golang.org/x/sys/cpu: cpu.go (2026) [https://github.com/golang/sys/blob/master/cpu/cpu.go](https://github.com/golang/sys/blob/master/cpu/cpu.go)

[23] Oracle. Class LongAdder, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/atomic/LongAdder.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/atomic/LongAdder.html)

[24] The Go Authors. src/sync/atomic/example_test.go (2026) [https://github.com/golang/go/blob/master/src/sync/atomic/example_test.go](https://github.com/golang/go/blob/master/src/sync/atomic/example_test.go)

[25] Oracle. Class CopyOnWriteArrayList, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CopyOnWriteArrayList.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CopyOnWriteArrayList.html)

[26] Wikipedia. ABA problem (2026) [https://en.wikipedia.org/wiki/ABA_problem](https://en.wikipedia.org/wiki/ABA_problem)

[27] Oracle. Class AtomicStampedReference, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/atomic/AtomicStampedReference.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/atomic/AtomicStampedReference.html)

[28] Brendan Gregg. Off-CPU Analysis (2017) [https://www.brendangregg.com/offcpuanalysis.html](https://www.brendangregg.com/offcpuanalysis.html)

[29] The Go Authors. Diagnostics (2026) [https://go.dev/doc/diagnostics](https://go.dev/doc/diagnostics)

[30] async-profiler. Profiling Modes (docs/ProfilingModes.md) (2026) [https://github.com/async-profiler/async-profiler/blob/master/docs/ProfilingModes.md](https://github.com/async-profiler/async-profiler/blob/master/docs/ProfilingModes.md)

[31] Linux man-pages. perf-c2c(1) (2026) [https://man7.org/linux/man-pages/man1/perf-c2c.1.html](https://man7.org/linux/man-pages/man1/perf-c2c.1.html)

[32] Andrew Haley. 8180450: secondary_super_cache does not scale well, openjdk/jdk PR #18309 (2024) [https://github.com/openjdk/jdk/pull/18309](https://github.com/openjdk/jdk/pull/18309)

---

上一篇：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md) · [目录](./README.md) · 下一篇：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)
