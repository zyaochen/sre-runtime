# RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌

> 线程池是进程内的有限资源，任何任务只要能无限排队、长期占住线程，或在池内同步等待同池子任务，都会让整个进程停止服务。
> 本文用利特尔定律算清池大小与线程需求，拆解无界队列超载、父子任务同池饥饿死锁、进程内舱壁隔离与虚拟线程载体钉住四类现场，给出可复算算术与值班排查清单。

## 核心结论

- **无界队列把超载变成全量超时**：`Executors.newFixedThreadPool` 建出的池共用一个无界队列[[1]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/Executors.html)，`LinkedBlockingQueue` 不指定容量时上限是 `Integer.MAX_VALUE`[[2]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/LinkedBlockingQueue.html)，这时 `maximumPoolSize` 不起作用[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)。示意算例里 16 个线程、每个任务 20 ms，到达率比处理率高 10%，9.8 s 后新请求的排队时间就超过 1 s 的客户端超时，队列每秒多 80 个任务、内存每秒多 1.25 MiB，进程仍在满负荷地处理调用方早已放弃的请求。
- **父任务在同一个池里等子任务，线程数就是死锁阈值**：《Java Concurrency in Practice》（下称 JCIP）的 Listing 8.1 是单线程池里的最小例子[[4]](https://jcip.net/listings/ThreadDeadlock.java)，Python 文档也给出 `max_workers=1` 时永远不会完成的例子[[5]](https://docs.python.org/3/library/concurrent.futures.html)。示意算例里 16 线程的池、父任务 100 req/s，子任务从 50 ms 变成 200 ms 时，任一时刻并发父任务达到 16 的概率从 0.0069% 升到 84.35%（泊松近似），而池一旦被父任务占满就不会自己恢复。
- **一个慢下游能拖住共享池里的所有接口**：示意算例里 200 线程的共享池，慢依赖从 10 ms 变成 2 s 后线程需求从 10 升到 408；有界队列加拒绝时健康接口只剩 49.0% 成功，无界队列时 0.96 s 后健康接口的排队就超过 1 s。给慢依赖单独 10 个线程的舱壁，健康接口保持 100%。Hystrix 按依赖拆线程池，每个 API 实例有 40 多个池、每池 5–20 个线程[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。
- **虚拟线程把「线程池满」换成「载体线程被钉住」**：JDK 21 的虚拟线程在 `synchronized` 内阻塞时会钉住载体线程，调度器不会为此扩大并行度[[7]](https://openjdk.org/jeps/444)；Netflix 2024 年公开的排查里，4 vCPU 实例的 4 个载体线程全被等同一把锁的虚拟线程钉住，Tomcat 停止处理请求[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。JDK 24 的 JEP 491 让 `synchronized` 不再钉住，native 帧与类初始化中的阻塞仍会[[9]](https://openjdk.org/jeps/491)。
- **线程过多时 CPU 花在切换上**：2007 年的一次测量里，单次上下文切换的直接开销是 3.8 µs，计入缓存失效等间接开销后从几微秒到一千多微秒不等[[10]](https://www.usenix.org/legacy/events/expcs07/papers/2-li.pdf)；示意的每秒 5 万次切换，按每次 100 µs 计要吃掉 5 个核。

本篇是全书「并发与调度」维度的起点。这个维度关心的量是队列深度、Thread Starvation、Event Loop Lag、GIL 争用与调度延迟，本篇先把前两个算清：一个线程池里有多少线程在忙、多少任务在排队、它们在等谁。后面 [RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md) 把同样的问题搬到事件循环和协程上。[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md) 讲锁，[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md) 讲池外的进程内队列与背压。跨服务的自适应并发上限与弃载不在本篇，见 [CTL-05｜过载与准入｜自适应并发限制：AIMD、Vegas、Gradient 算法、最小 RTT 估计与并发上限漂移](https://zyaochen.github.io/sre-control/05-adaptive-concurrency/) 与 [CTL-06｜过载与准入｜弃载：自适应 LIFO 与 CoDel、优先级与按成本弃载、弃载点选在哪一层](https://zyaochen.github.io/sre-control/06-load-shedding/)。

![进程内过载沿提交、排队、执行三层传开](assets/05-thread-pools-bulkheads/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 线程池开多大，超载 10% 时会发生什么 | 利特尔定律、三种排队策略、无界队列的线性积压 | `getActiveCount()`、`getQueue().size()`、`python3 calc/05.py` |
| 第 2 章 | 为什么扩池只能让挂死变少 | 父子任务同池的饥饿死锁；commonPool、Tokio 阻塞池、Python 默认池 | 线程转储里的 `Future.get` 栈 |
| 第 3 章 | 一个慢下游怎样拖垮所有接口，舱壁怎么拆 | 按依赖的线程需求；线程池舱壁与信号量舱壁 | 按池拆分的活跃数、队列与拒绝计数 |
| 第 4 章 | 虚拟线程为什么会让 JVM「看似空闲」地挂住 | 载体线程、钉住、JEP 491 | `jcmd Thread.dump_to_file`、JFR `jdk.VirtualThreadPinned` |
| 第 5 章 | 公开事故里池是怎样被耗尽的 | 虚拟线程钉住、嵌套交换同池、Hystrix 舱壁实践 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 池的大小由利特尔定律决定，队列的边界决定超载时谁先倒下

线程池的两个参数各管一件事：线程数决定池能同时处理多少任务，队列决定处理不过来时多出的任务去哪里。前者可以用利特尔定律和 CPU 占比算出来，后者决定了超载时是一部分请求被快速拒绝，还是所有请求一起变慢。

### 1.1 单位与口径：线程需求、均值与分位数

利特尔定律说的是：系统里的平均在制数 $`L`$ 等于平均到达率 $`\lambda`$ 乘以每个对象在系统里的平均停留时间 $`W`$[[11]](https://people.cs.umass.edu/~emery/classes/cmpsci691st/readings/OS/Littles-Law-50-Years-Later.pdf)。放到线程池里，$`L`$ 是平均忙碌的线程数，$`\lambda`$ 是任务到达率（req/s），$`W`$ 是一个任务占住线程的时间，包括它在线程上等待下游的部分。本篇的「线程需求」都指这个乘积。JEP 444 用同一条定律举例：平均延迟 50 ms 的服务，并发处理 10 个请求能做到 200 req/s，要做到 2000 req/s 就要并发处理 100 个[[7]](https://openjdk.org/jeps/444)。

口径有两点要先讲清。第一，利特尔定律里的 $`W`$ 是均值，用它算出的是平均忙碌线程数；给池留余量时按 P99 算，Hystrix 的池大小公式就是「健康时的峰值 req/s × P99 延迟（秒）+ 一些余量」[[12]](https://github.com/Netflix/Hystrix/wiki/Configuration)。本篇写「延迟」时默认是均值，用分位数时写明 P90、P99。第二，内存一律写 KiB、MiB、GiB（1 MiB = 1024 KiB），时间写 µs、ms、s。

从 CPU 的角度也能推出池大小。设一个任务在 CPU 上计算 $`C`$ 秒、在线程上等待（I/O、下游、锁）$`W_{wait}`$ 秒，机器有 $`N_{cpu}`$ 个核，目标 CPU 利用率为 $`U`$，要让 CPU 一直有活干，需要的线程数是

```math
N_{threads} = N_{cpu} \times U \times \left(1 + \frac{W_{wait}}{C}\right)
```

这是由「每个线程只有 $`C / (C + W_{wait})`$ 的时间在用 CPU」直接推出的（推导，不引自特定文献）。示意参数：8 核、每个请求 10 ms CPU 加 90 ms 等待，$`W_{wait}/C = 9`$，$`U = 1`$ 时需要 80 个线程。换成利特尔定律：CPU 能撑的吞吐上限是 $`8 / 0.01 = 800`$ req/s，每个请求占线程 0.1 s，忙碌线程数 $`800 \times 0.1 = 80`$，两种算法一致（`python3 calc/05.py` 的 `little_pool_size()`）。超过 80 个线程不会多出吞吐，多出来的线程只是在内核的运行队列里排队。

还有一条上限来自串行部分。Amdahl 定律用于估计多处理器下的理论加速比[[13]](https://en.wikipedia.org/wiki/Amdahl%27s_law)，若每个请求有 5% 的时间在一把全局锁里串行执行（示意），8 个线程的加速比是 5.93，80 个线程是 16.16，无论加多少线程都到不了 20（`amdahl()`）。锁本身的问题留给 RT-07。

### 1.2 ThreadPoolExecutor 的三种排队策略

Java 的 `ThreadPoolExecutor` 收到任务时按固定顺序决策：线程数少于 `corePoolSize` 就新建线程；否则先放进队列；队列放不下且线程数少于 `maximumPoolSize` 才再建线程；都不行就交给拒绝策略。javadoc 把队列分成三类[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)：

- 直接交接（`SynchronousQueue`）：队列不存任务，每个任务要么立刻交给一个线程，要么触发新建线程。文档说这种方式能避免处理「可能有内部依赖的请求集合」时的锁死，代价是 `maximumPoolSize` 通常要设成无界，任务持续来得比处理得快时线程数会无限增长[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)。
- 无界队列（不指定容量的 `LinkedBlockingQueue`）：线程数永远不会超过 `corePoolSize`，`maximumPoolSize` 的值不起任何作用；任务平均到达得比处理得快时，队列可以无限增长[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)。
- 有界队列（如 `ArrayBlockingQueue`）：配合有限的 `maximumPoolSize` 防止资源耗尽，但更难调。文档的原话是：大队列配小池减少 CPU、系统资源与上下文切换开销，却可能让吞吐人为偏低；小队列需要更大的池，CPU 更忙，可能遇到不可接受的调度开销[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)。

`Executors.newFixedThreadPool(n)` 的文档写的是「复用固定数量的线程，从一个共享的无界队列取任务」[[1]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/Executors.html)，`LinkedBlockingQueue` 不指定容量时上限是 `Integer.MAX_VALUE`[[2]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/LinkedBlockingQueue.html)，即 2147483647 个任务。实际进程在到达这个数之前早已因为内存或超时出事，所以这个池等同于没有边界。

![无界队列让 maximumPoolSize 失效](assets/05-thread-pools-bulkheads/fig-02.svg)

队列满了以后由拒绝策略决定任务的去向。默认的 `AbortPolicy` 抛出 `RejectedExecutionException`；`CallerRunsPolicy` 让提交任务的线程自己执行这个任务，文档说它提供了「一种简单的反馈控制机制，会减慢新任务的提交速度」[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)。JCIP 第 8 章的 Listing 8.3 就是「有界队列加 caller-runs 饱和策略的固定大小线程池」，Listing 8.4 用信号量限制任务提交[[14]](https://jcip.net/listings.html)。在请求线程里用 `CallerRunsPolicy` 时要注意：执行任务的是 Tomcat 或 Netty 的线程，慢任务会反过来占住接入层（推断，依据是该策略在调用者线程里运行任务）。

### 1.3 算例三：到达率高出 10% 的无界队列

示意参数：16 个线程，每个任务占线程 20 ms，处理率 $`\mu = 16 / 0.02 = 800`$ req/s；到达率比处理率高 10%，$`\lambda = 880`$ req/s；客户端超时 1 s。用不计方差的流体模型（真实到达有波动，排队会更早开始）：

```math
Q(t) = (\lambda - \mu)\,t, \qquad \text{wait}(t) = \frac{Q(t)}{\mu}, \qquad t^{*} = \frac{T_{timeout} - S}{(\lambda-\mu)/\mu}
```

队列每秒增加 80 个任务，排队等待每过 10 s 增加 1 s：t = 0、10、20、30、40、50、60 s 时分别是 0.0、1.0、2.0、3.0、4.0、5.0、6.0 s。新请求的排队时间加上 20 ms 的处理时间在 $`t^{*} = 0.98 / 0.1 = 9.8`$ s 时越过 1 s 的超时，这时队列里有 784 个任务。从这一刻起，按 FIFO 排进来的每个新请求在轮到它之前，调用方就已经放弃了。线程池的吞吐仍是 800 req/s，CPU 和活跃线程数看上去都正常，有效吞吐却趋于零（推断，依据是 FIFO 下新请求的等待时间单调增长，且池不知道调用方已放弃）。

![超载 10%，9.8 秒后排队就超过 1 秒超时](assets/05-thread-pools-bulkheads/fig-03.svg)

内存是第二条线。假设每个排队任务连同它捕获的请求对象与载荷占 16 KiB 堆（示意），队列每秒多占 1.25 MiB；持续 1 小时，队列里有 288000 个任务、4.39 GiB；如果堆里只剩 2 GiB 空闲，27.3 分钟后就是 `OutOfMemoryError`，或者先进入 GC 频繁回收却回收不出空间的状态（`unbounded_queue()`）。上面几个数字里，「超时」在 10 s 内出现，「内存耗尽」要半小时，所以无界队列的第一个症状通常是延迟，不是内存。

调用方超时以后如果重试，到达率会在原来的 880 req/s 上再叠一层，积压更快。Google SRE 书把这一类现象归入级联故障：稳态下处理不过来时队列会被占满，请求排得更久、延迟上升，队列本身也用掉更多内存[[15]](https://sre.google/sre-book/addressing-cascading-failures/)。重试放大与恢复需要多深的降载，见 [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)；排队论在利用率接近 1 时的拐点，见 [CTL-02｜控制论基础｜排队论给控制器的约束：利特尔定律、利用率拐点、尾延迟放大与滞后信号](https://zyaochen.github.io/sre-control/02-queueing-for-controllers/)。

把同样的参数换成有界队列：队列容量取 80 个任务（示意，约等于处理率乘 0.1 s），排队时间最多约 0.1 s，超出的 10% 被立刻拒绝，其余 90% 多的请求在 1 s 内完成（推断，依据是排队上限为容量除以处理率）。有界队列把「所有人一起超时」换成「一小部分人马上失败」，后者能被调用方重试或降级，前者不能。

### 1.4 线程开多了，CPU 花在切换上

扩大线程数常被当成解决排队的办法，但线程本身有成本。JCIP 第 6 章列了无限制创建线程的三个代价：线程创建与销毁有开销；活跃线程占内存，可运行线程多于处理器时多出的线程只能闲着，还给 GC 增加压力；线程数有平台上限，撞到上限最可能的结果是 `OutOfMemoryError`。书中的结论是，线程多到一定程度以后再加只会让应用变慢[[16]](https://jcip.net/jcip-sample.pdf)。

上下文切换的开销分两部分。Li、Ding、Shen 2007 年在双路 2.0 GHz Xeon、Linux 2.6.17 上测得单次切换的直接开销平均 3.8 µs；计入切换后重建缓存的间接开销，总开销从几微秒到一千多微秒不等，取决于程序的数据量和访问步长[[10]](https://www.usenix.org/legacy/events/expcs07/papers/2-li.pdf)。这是近二十年前的硬件，绝对值只作量级参考。示意算例：一台 8 核机器每秒发生 5 万次切换，按直接开销算是 0.19 个核；按 100 µs 的总开销（落在论文的区间内）算是 5.0 个核，占 8 核的 62.5%（`context_switch_overhead()`）。线程数从几十涨到几千时，切换次数和每次切换的缓存损失一起上升，这就是标题里的「上下文切换崩塌」。内核侧怎样测切换次数与调度延迟，见 [SYS-05｜内核｜系统调用、锁与性能剖析：上下文切换、Futex/RCU、perf 与 eBPF 追踪](https://zyaochen.github.io/sre-system/05-syscall-lock-ebpf/) 和 [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](https://zyaochen.github.io/sre-system/02-process-scheduler/)。

## 第 2 章 · 父任务在同一个池里等子任务，线程数就是死锁阈值

线程饥饿死锁不需要任何锁。只要一个任务在池里同步等待另一个提交到同一个池的任务，池里的线程数就成了一道门槛：同时等待的父任务数一旦达到线程数，子任务就没有线程可用，父任务也永远等不到结果。

### 2.1 死锁的条件

JCIP 的 Listing 8.1 名为「在单线程 Executor 里死锁的任务」：一个任务往同一个单线程池提交两个子任务，然后等它们的结果，代码注释写的是「会死锁，任务在等子任务的结果」[[4]](https://jcip.net/listings/ThreadDeadlock.java)。Python 的 `concurrent.futures` 文档说得更直白：当与 Future 关联的可调用对象等待另一个 Future 的结果时会发生死锁；它的第二个例子在 `max_workers=1` 的池里提交一个函数，函数内再提交一个任务并等待结果，文档注释是「这永远不会完成，因为只有一个工作线程，而它正在执行这个函数」[[5]](https://docs.python.org/3/library/concurrent.futures.html)。

推广到 N 个线程：FIFO 队列里，N 个父任务先拿走全部线程，各自把子任务提交到队尾，再调用 `get()` 阻塞。子任务排在队列里等空闲线程，而唯一能释放线程的是子任务完成。只要同时在跑的父任务数达到 N，这个状态就会一直保持下去，没有异常，没有超时，CPU 使用率接近零。

![父任务占满线程后，子任务永远排在队尾](assets/05-thread-pools-bulkheads/fig-04.svg)

同时在跑的父任务少于 N 时，至少有一个线程能执行子任务，系统会慢慢往前走。这就是扩池只能让挂死变少的原因：N 从 16 改成 32，只是把门槛抬高了，到达率或子任务延迟一升，门槛照样会被碰到。

### 2.2 算例一：子任务变慢，潜伏的死锁就变成必然

示意参数：16 线程的池，父任务 100 req/s，每个父任务并行提交子任务并等待，父任务占线程的时间约等于子任务的延迟。按利特尔定律，平均并发父任务数是 $`100 \times T_{child}`$。在池没有被占满之前，并发父任务数近似服从均值为 $`\lambda T`$ 的泊松分布（无限服务台近似），任一时刻达到 16 的概率是

```math
P(L \ge 16) = 1 - \sum_{k=0}^{15} e^{-\lambda T}\frac{(\lambda T)^k}{k!}
```

`starvation_threshold()` 的结果：子任务 50 ms 时平均 5 个父任务，概率 0.0069%；100 ms 时平均 10 个，4.87%；150 ms 时平均 15 个，43.19%；200 ms 时平均 20 个，84.35%。

![子任务慢到 200 ms，池被父任务占满的概率达 84%](assets/05-thread-pools-bulkheads/fig-05.svg)

这里的概率要按「吸收态」理解：一旦某个时刻 16 个线程全被父任务占住，后面的时刻就不再服从这个分布，池永远停在那里。所以 0.0069% 也不是安全，它只说明平时要很久才撞上一次；下游一变慢，平均父任务数接近或超过线程数，几乎立刻就会撞上。这也解释了为什么这类故障常在「下游变慢」的告警之后出现，而且下游恢复后服务仍然不恢复，要重启（推断，依据是吸收态不随下游恢复而解除）。

嵌套更深时门槛更低。第 5.2 节的开源项目调查给出了一个精确的规律：每一层交换在同一个共享池里占 3 个线程，其中监督任务阻塞等待另外两个；嵌套 $`d`$ 层需要 $`3d-1`$ 个线程才能推进，池大小 $`P \le 3d-2`$ 时就会挂死[[17]](https://github.com/xorq-labs/xorq/issues/2243)。代入 Python 的默认池大小：48 核机器上 `max_workers` 是 32，嵌套 12 层挂死、11 层通过（11 层需要 32 个线程，12 层需要 35 个）；4 核机器上默认是 8，嵌套 4 层就会挂死。

### 2.3 各运行时自带的共享池

很多死锁和拖垮来自没有意识到自己在用共享池。几个常见运行时的默认值如下：

- Java `ForkJoinPool.commonPool()`：JDK 21 源码里公共池的默认并行度是 `Math.max(1, availableProcessors() - 1)`，默认的备用线程上限 `DEFAULT_COMMON_MAX_SPARES` 是 256[[18]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/util/concurrent/ForkJoinPool.java)。javadoc 明确说，池会尝试通过动态增减线程维持足够的活跃线程，但遇到阻塞 I/O 或其他非托管同步时「不保证有这样的调整」，需要用 `ForkJoinPool.ManagedBlocker` 告诉池自己要阻塞[[19]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ForkJoinPool.html)。也就是说，在公共池里调用阻塞的 HTTP 客户端，池并不知道该补线程。
- `CompletableFuture`：所有不带 Executor 参数的 async 方法都在 `ForkJoinPool.commonPool()` 上执行，除非公共池的并行度小于 2，那时会为每个任务新建一个线程[[20]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CompletableFuture.html)。结合上一条，2 核的容器里公共池并行度是 1（`fjp_common()`），`supplyAsync` 会变成每个任务一个新线程，线程数没有上限；4 核是 3，8 核是 7。同一份代码在不同规格的容器里会落到两种完全不同的行为上（推断，依据是上述两处官方说明的组合）。
- Tokio：`worker_threads` 默认等于系统可用的核数；`max_blocking_threads` 默认是 512[[21]](https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html)。阻塞任务先进队列，有空闲线程就交给它，没有且没到上限就新建线程，到了上限就留在队列里，文档说这个队列「不施加任何背压，可能无界增长」[[21]](https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html)。`spawn_blocking` 的任务一旦开始运行就不能被 abort，跑大量 CPU 密集计算时文档建议用信号量之类的同步原语限制并行数[[22]](https://docs.rs/tokio/latest/tokio/task/fn.spawn_blocking.html)。
- Python `ThreadPoolExecutor`：3.8 起 `max_workers` 默认是 `min(32, os.cpu_count() + 4)`，3.13 起改为 `min(32, (os.process_cpu_count() or 1) + 4)`[[5]](https://docs.python.org/3/library/concurrent.futures.html)。

这些默认池的共同点是：一个进程里所有没有显式指定执行器的代码都在共享它，其中任何一段阻塞代码都会占住别人的线程。

### 2.4 解法：父子分池，或者不在池里阻塞等待

饥饿死锁的根源是「在池内同步等待同池的结果」，解法围绕这一点：

- 父子分池：父任务与子任务用不同的池，嵌套几层就几个池。xorq 的修复是让每次交换的监督任务与读任务各用一个线程，不再共享模块级的池[[23]](https://github.com/xorq-labs/xorq/pull/2687)。
- 不阻塞等待：用 `thenCompose`、`thenCombine` 这类组合把「等子任务」写成回调，父任务提交完就释放线程（推断，依据是组合式 API 不占用调用线程等待）。
- 直接交接：`SynchronousQueue` 加足够大的 `maximumPoolSize`，文档说它能避免有内部依赖的请求集合锁死[[3]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)，代价是第 1.2 节说的线程数膨胀。
- 给等待加超时：`get(timeout)` 不消除死锁的条件，但把永久挂起变成可观测的错误。xorq 的调查也把消费端加超时与完成检查列为独立的改进方向[[17]](https://github.com/xorq-labs/xorq/issues/2243)。

扩池只能抬高门槛。第 2.2 节的算例里，池从 16 扩到 32，子任务 200 ms 时平均 20 个父任务，碰到门槛的概率会明显下降，但下游再慢一倍，平均就是 40 个。

## 第 3 章 · 舱壁把一个慢下游的损失关在它自己的线程里

共享池在下游都健康时最省线程，在一个下游变慢时最危险。舱壁（Bulkhead）把线程按下游或关键度拆开，让慢下游只能耗尽属于它的那一小份。

### 3.1 共享池为什么会被一个慢下游拖死

按利特尔定律，每个下游占用的线程数是它的调用率乘以调用延迟。下游 D 从 10 ms 变成 2 s，调用率不变时它占的线程数放大 200 倍；共享池不区分任务来自哪个下游，D 的任务会占住越来越多的线程，其他接口的任务只能排队。Hystrix 的设计文档描述过这个过程：高流量下，单个后端依赖变慢可以在几秒内让所有服务器上的全部资源饱和[[24]](https://github.com/Netflix/Hystrix/wiki)。同一份文档还算了依赖数量的影响：一个应用依赖 30 个服务，每个服务的可用性是 99.99%，整体只有 99.7%，每月停机两个多小时[[24]](https://github.com/Netflix/Hystrix/wiki)。

Hystrix 列出的设计目标之一就是「防止任何单个依赖用光容器（如 Tomcat）的全部用户线程」[[24]](https://github.com/Netflix/Hystrix/wiki)。这正是进程内舱壁要解决的问题。

### 3.2 算例二：慢依赖从 10 ms 变成 2 s

示意参数：一个服务有一组健康接口，合计 800 req/s，每次调用 10 ms；还有一个依赖 D，200 req/s，延迟从 10 ms 变成 2 s；共享池 200 个线程；客户端超时 1 s。

变慢之前的线程需求是 $`800 \times 0.01 + 200 \times 0.01 = 10`$ 个，变慢之后是 $`800 \times 0.01 + 200 \times 2 = 408`$ 个，是池大小的两倍多。三种配置的结果（`bulkhead_vs_shared()`）：

- 共享池加有界队列与拒绝：按到达比例分配线程，所有请求都只有 $`200 / 408 = 49.0\%`$ 能被接纳，健康接口和 D 一样损失一半。
- 共享池加无界队列：平均占线程时间是 $`408 / 1000 = 0.408`$ s，池的吞吐是 $`200 / 0.408 = 490`$ req/s，每秒积压 510 个请求，0.96 s 后新请求的排队时间就超过 1 s，健康接口的可用性趋于零。
- 舱壁：D 单独 10 个线程，健康接口用另一个 40 线程的池。D 最多完成 $`10 / 2 = 5`$ req/s，即 D 的调用里 2.5% 成功，其余被快速拒绝；健康接口的线程需求是 8 个，远低于 40，可用性 100%。两个池合计 50 个线程，比共享池少 150 个。

![舱壁把慢依赖的损失关在 10 个线程里](assets/05-thread-pools-bulkheads/fig-06.svg)

D 的池为什么是 10：按 Hystrix 的公式，D 健康时 200 req/s 乘以 10 ms 是 2 个线程，再加余量到 10（示意）。Hystrix 的配置文档说，多数时候默认的 10 个线程就够用，通常还可以更小；文档里的示例池也是 10 个线程，用来扛住一阵 P99 请求，而一切健康时只有 1 到 2 个线程在忙[[12]](https://github.com/Netflix/Hystrix/wiki/Configuration)。池要尽量小，因为它是用来弃载、防止下游变慢时资源被占住的主要手段[[12]](https://github.com/Netflix/Hystrix/wiki/Configuration)。

### 3.3 线程池舱壁与信号量舱壁

舱壁有两种做法，区别在于调用到底在谁的线程上执行。

线程池舱壁把对每个依赖的调用放进该依赖专属的池，Hystrix 文档的原话是：用每个依赖独立的线程池约束它，让底层执行的延迟只会占满这个池里的线程[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。Netflix API 每天用线程隔离执行 100 多亿次 Hystrix 命令，每个 API 实例有 40 多个线程池，每池 5–20 个线程，多数是 10 个[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)；配置文档给出的分布是 30 多个池设为 10，两个设为 20，一个设为 25[[12]](https://github.com/Netflix/Hystrix/wiki/Configuration)。代价是每次调用多一次排队、调度和上下文切换。Hystrix 测过一个 60 req/s 的命令：中位数及以下没有额外开销，P90 多 3 ms，P99 多 9 ms，同一命令的网络请求本身从中位数的 2 ms 涨到 P99 的 28 ms，额外开销的增幅远小于请求本身[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)（原文这组数没有写单位，按上下文是毫秒）。

信号量舱壁只限制并发数，调用仍在调用者的线程上执行。它几乎没有开销，但有一个限制，Hystrix 文档写得很清楚：用信号量隔离的依赖变慢时，父线程会一直阻塞到底层网络调用超时[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。也就是说，信号量能挡住「太多」，挡不住「太久」；下游的超时设置决定了调用方线程被占多久。

Hystrix 本身已不再活跃开发，处于维护模式[[25]](https://github.com/Netflix/Hystrix)。Resilience4j 提供两种实现：基于信号量的 `SemaphoreBulkhead`，以及用有界队列加固定线程池的 `FixedThreadPoolBulkhead`[[26]](https://resilience4j.readme.io/docs/bulkhead)。默认值值得记住：信号量舱壁 `maxConcurrentCalls` 为 25、`maxWaitDuration` 为 0。线程池舱壁 `maxThreadPoolSize` 为可用处理器数，`coreThreadPoolSize` 为可用处理器数减 1，`queueCapacity` 为 100，`keepAliveDuration` 为 20 ms[[26]](https://resilience4j.readme.io/docs/bulkhead)。线程池舱壁默认带一个 100 的队列，第 1.3 节的算术同样适用：容量 100、处理率很低时，排队时间可能已经超过调用方的超时。

![按下游和关键度拆池，满了就快速失败](assets/05-thread-pools-bulkheads/fig-07.svg)

### 3.4 怎样拆：按下游、按关键度、按阻塞类型

拆池的维度按优先级大致是：

1. 按下游拆。延迟波动大、或对端容量不归自己管的依赖，各给一个池；同一个下游的不同接口一般共用。
2. 按关键度拆。登录、下单这类核心接口与报表、导出这类后台任务不共享线程，后者的池更小、队列更短。
3. 按阻塞类型拆。文件 I/O、旧的同步驱动、`spawn_blocking` 里的 CPU 计算，与网络调用分开。Tokio 的阻塞任务开始后不能 abort[[22]](https://docs.rs/tokio/latest/tokio/task/fn.spawn_blocking.html)，混在一个池里时一个卡住的文件读能占住线程直到它自己结束。

拆池之后有三件事要一起做。一是超时要真的能释放线程：Hystrix 文档提醒，底层客户端代码也要有超时或响应线程中断，否则会无限阻塞并占满线程池[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。二是池满时的去向要定义好，快速拒绝之后走缓存或默认值，而不是把任务转给另一个池（那样舱壁就漏了）。三是池的数量要有上限，每个池都有自己的空闲线程，几十个池加起来的线程数和切换成本同样要按第 1.4 节核算。数据库连接池是另一种舱壁，按利特尔定律算连接数的方法见 [DATA-04｜存储引擎｜连接池、执行计划与雪崩保护：Little 定律算池容量、统计失真、计划跳变与 SQL 熔断](https://zyaochen.github.io/sre-data/04-pool-slowquery-overload/)；熔断器与舱壁的配合见 [CTL-08｜过载与准入｜熔断与异常摘除的动态行为：半开探测、恢复振荡、摘除上限与负载均衡联动](https://zyaochen.github.io/sre-control/08-circuit-breaker-outlier/)。

## 第 4 章 · 虚拟线程去掉了池的上限，把瓶颈移到载体线程上

虚拟线程让「每个请求一个线程」重新变得便宜，第 1–3 章里「线程数」这个约束被大大放宽。但虚拟线程要挂在载体线程（carrier thread）上才能运行，载体线程的数量很少，第 2 章的饥饿问题会在这一层换个样子再出现。

### 4.1 载体线程与调度器

JEP 444 在 JDK 21 交付。JDK 的虚拟线程调度器是一个以 FIFO 模式工作的工作窃取 `ForkJoinPool`，并行度（可用于调度的平台线程数）默认等于可用处理器数，可以用系统属性 `jdk.virtualThreadScheduler.parallelism` 调整；它和以 LIFO 模式工作的公共池是两个不同的池[[7]](https://openjdk.org/jeps/444)。虚拟线程阻塞在 I/O 或 `java.util.concurrent` 的锁上时会卸载（unmount），载体线程转去运行别的虚拟线程。

JEP 444 对池化有一条明确的建议：不要为了限制并发而池化虚拟线程，应当用信号量这类专门的构造[[7]](https://openjdk.org/jeps/444)。它还用旧做法举例：`newFixedThreadPool(200)` 的池里每个任务耗时 1 s 时，吞吐最多 200 个任务每秒[[7]](https://openjdk.org/jeps/444)。所以切到虚拟线程后，第 3 章的舱壁要从「每个下游一个池」改成「每个下游一个信号量」，而第 3.3 节说的信号量的局限（挡不住太久）也一起带了过来。

### 4.2 钉住：synchronized 与 native 帧

JEP 444 列出两种虚拟线程在阻塞时无法卸载、被「钉住」（pinned）在载体上的情况：在 `synchronized` 块或方法里执行代码时；执行 native 方法或外部函数时[[7]](https://openjdk.org/jeps/444)。钉住本身不影响正确性，但调度器不会通过扩大并行度来补偿钉住[[7]](https://openjdk.org/jeps/444)。与之对照，`Object.wait()` 和多数文件系统操作会让调度器临时扩大并行度来补偿，上限由 `jdk.virtualThreadScheduler.maxPoolSize` 控制[[7]](https://openjdk.org/jeps/444)。

这样一来，载体线程数就是第 2 章里的 N。4 vCPU 的实例默认有 4 个载体线程，只要有 4 个虚拟线程在 `synchronized` 里阻塞，其他所有虚拟线程都无法运行（`vt_carriers()`）。第 5.1 节的 Netflix 事故就是这样：4 个被钉住的虚拟线程在等一把锁，而能释放这把锁的虚拟线程没有载体线程可用。

定位手段两个。JFR 的 `jdk.VirtualThreadPinned` 事件在虚拟线程被钉住超过阈值时记录，默认开启，阈值 20 ms[[7]](https://openjdk.org/jeps/444)；Oracle 的虚拟线程指南给出同样的说明[[27]](https://docs.oracle.com/en/java/javase/21/core/virtual-threads.html)。JDK 21 还有系统属性 `jdk.tracePinnedThreads`，在虚拟线程被钉住时打印栈[[7]](https://openjdk.org/jeps/444)。Oracle 指南建议修改频繁执行的 `synchronized` 块，并用 `ReentrantLock` 保护可能很长的 I/O[[27]](https://docs.oracle.com/en/java/javase/21/core/virtual-threads.html)。

### 4.3 JEP 491 之后还剩什么

JEP 491 在 JDK 24 交付，目标是让在 `synchronized` 方法和语句里阻塞的虚拟线程释放底层平台线程，消除几乎所有钉住的情况[[9]](https://openjdk.org/jeps/491)。它对问题的描述也说明了严重性：长时间、频繁的钉住会损害可伸缩性，可能导致饥饿甚至死锁，即调度器可用的平台线程全部被虚拟线程钉住或阻塞在 JVM 里，没有虚拟线程能运行[[9]](https://openjdk.org/jeps/491)。

JDK 24 之后的变化与剩余场景：

- `synchronized` 内阻塞、等待获取 monitor、`Object.wait()` 都会卸载虚拟线程[[9]](https://openjdk.org/jeps/491)。
- `jdk.tracePinnedThreads` 不再需要，在命令行上设置它不会有任何效果[[9]](https://openjdk.org/jeps/491)。
- 仍会钉住的情况：虚拟线程调用 native 代码（native 方法或 FFM API），native 代码又回调到执行阻塞操作的 Java 代码；解析符号引用时阻塞在类加载上；在类初始化器里阻塞；等待另一个线程完成类初始化[[9]](https://openjdk.org/jeps/491)。JFR 的 `jdk.VirtualThreadPinned` 事件保留下来，用于这些场景，并会带上钉住原因和载体线程的身份[[9]](https://openjdk.org/jeps/491)。

![JDK 24 起 synchronized 不再钉住载体](assets/05-thread-pools-bulkheads/fig-08.svg)

对运维的含义是：JDK 21 到 23 上启用虚拟线程，要先用 JFR 扫一遍依赖库里在 `synchronized` 内做 I/O 或等锁的路径；升到 JDK 24 及以上能去掉大部分风险，但调用 native 库的路径（压缩、加密、JNI 驱动）仍要看 JFR 事件。

### 4.4 观测：jstack 看不到虚拟线程

传统的 `jstack` 线程转储不包含虚拟线程的调用栈，Netflix 的排查一开始就因此看到了「完全空闲的 JVM」[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。要看虚拟线程，用 `jcmd <pid> Thread.dump_to_file -format=text <file>` 或 `-format=json`，它列出平台线程和虚拟线程，但不包含对象地址、锁、JNI 统计等传统转储里的信息[[27]](https://docs.oracle.com/en/java/javase/21/core/virtual-threads.html)。Netflix 的文章也指出，JDK 21 的 jcmd 转储里没有加锁、park 与等待的信息，他们最后是从堆转储里读出锁的状态[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。这意味着「谁持有锁」这个问题在 JDK 21 上可能要靠堆转储回答，堆转储本身的停顿与内存代价见 [RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)。

现场取证时，可先用 `jstack` 与 `jcmd` 同时抓取平台线程、虚拟线程与钉住事件：

```bash
# Dump platform threads with lock owners and export virtual threads as JSON
jstack -l <pid> > /tmp/threads.txt
jcmd <pid> Thread.dump_to_file -format=json /tmp/vthreads.json
# Record 60 s of JFR and inspect virtual thread pinning events
jcmd <pid> JFR.start name=pin settings=default duration=60s filename=/tmp/pin.jfr
jfr print --events jdk.VirtualThreadPinned /tmp/pin.jfr
```

再对照操作系统侧的线程状态分布与上下文切换速率，确认池是否过载或频繁抢核：

```bash
# Inspect per-thread state, CPU, and names for the target process
ps -eLo pid,tid,stat,pcpu,comm | awk -v p=<pid> '$1==p' | head -n 30
# Count threads by OS state and sample voluntary/involuntary context switches
ps -L -p <pid> -o stat= | sort | uniq -c
pidstat -w -p <pid> 1 10
```

## 第 5 章 · 典型故障与公开事故：载体线程被钉死、嵌套任务耗尽共享池与慢依赖拖垮共享池

全系列此前没有写过以线程池为主角的公开事故。本章第一个案例是运营方一手复盘，第二个是开源项目的缺陷调查，第三个是 Hystrix 公开的舱壁工程实践，第四个是示意场景。四个案例的共同症状都是「接口超时但 CPU 不高」，排查时先取线程转储，看等待点集中在哪里，再决定是改投独立池、拆舱壁、换有界队列，还是改用 jcmd 与 JFR 看虚拟线程；第 6 章的检查项按这个顺序排列。

![先看线程在等什么，再决定扩池还是拆池](assets/05-thread-pools-bulkheads/fig-09.svg)

### 5.1 【公开事故】Netflix 2024：4 个载体线程被同一把锁钉住，Tomcat 停止处理请求

Netflix 技术博客 2024 年 7 月 29 日的文章记录了迁移到 Java 21 虚拟线程途中的一类故障[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。多个团队独立报告了间歇性超时和实例挂起，受影响的应用都运行在 Java 21、SpringBoot 3 和内嵌 Tomcat 上，提供 REST 接口。实例停止服务流量，JVM 仍在运行。一个明显的症状是处于 closeWait 状态的套接字持续增加：对端已经关闭连接，本地应用没有关闭[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。

排查的第一步落空：团队定期采集所有 JVM 的线程转储，但转储显示 JVM 完全空闲。受影响的服务最近启用了虚拟线程，而虚拟线程的调用栈不会出现在 `jstack` 的转储里；改用 `jcmd Thread.dump_to_file` 后看到了数千个「空白」的虚拟线程，它们已创建但从未开始运行，数量与 closeWait 套接字大致相同[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。Tomcat 为每个请求创建一个虚拟线程，交给执行器调度，这些虚拟线程没有载体线程可以挂上去。

载体线程被谁占了：有 4 个虚拟线程在 Brave 追踪库的 `RealSpan.finish()` 里进入 `synchronized`，然后在 zipkin 上报队列的 `ReentrantLock` 上等待；它们被钉住，占着载体线程等锁。实例有 4 个 vCPU，支撑虚拟线程的 fork-join 池也就只有 4 个平台线程，全部被占满[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。一共 6 个线程在争同一把锁：这 4 个被钉住的虚拟线程，一个没有走 `synchronized`、因而没有被钉住的虚拟线程，以及一个普通平台线程（zipkin 的 AsyncReporter）[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。

堆转储里锁的状态显示，锁已被释放、下一个等待者已被唤醒，唤醒的正是那个没有被钉住的虚拟线程。它被通知可以获取锁，却没有空闲的载体线程可以运行；4 个被钉住的虚拟线程又要先拿到这把锁才能离开 `synchronized` 释放载体。文章的概括是：这是经典死锁的变体，只不过两把锁换成了一把锁和一个有 4 个许可的信号量，后者就是 fork-join 池[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)。

和本篇机制的对应：载体线程数就是第 2.1 节的 N；被钉住的虚拟线程相当于在池内阻塞等待的父任务，被唤醒却无处运行的虚拟线程相当于排在队尾的子任务。文章结尾说团队期待 Java 23 及以后的版本改进虚拟线程与锁原语的集成[[8]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)，后来 JDK 24 交付的 JEP 491 正是去掉了 `synchronized` 的钉住[[9]](https://openjdk.org/jeps/491)。复盘原文没有给出影响时长和实例数量，这里也不补。

### 5.2 【公开事件·审计报告】xorq #2243：嵌套交换在 32 线程的共享池里静默挂死

开源数据处理项目 xorq 的 issue #2243 是一份带复现的缺陷调查，2026 年 8 月提交，11 月随修复关闭[[17]](https://github.com/xorq-labs/xorq/issues/2243)。它的 Flight 客户端在模块级创建了一个 `ThreadPoolExecutor()`，默认 `max_workers = min(32, cpu+4)`，进程里所有客户端共享。每次数据交换要占这个池的 3 个线程：一个监督任务把写任务和读任务提交到同一个池，然后阻塞等待两者的结果。Flight 服务端也在同一进程里，嵌套的交换都从这个池取线程，每层嵌套钉住 3 个阻塞任务[[17]](https://github.com/xorq-labs/xorq/issues/2243)。

调查者事先从代码推出规律：嵌套 $`d`$ 层需要 $`3d-1`$ 个线程，池大小 $`P \le 3d-2`$ 时挂死，而且什么都不抛出，是静默的永久挂起。在 48 核机器（默认池 32）上两次独立复现结果一致：池为 3、嵌套 2 层挂死；池扩到 6 通过；不嵌套通过；默认池嵌套 12 层挂死、11 层在约 1 s 内通过[[17]](https://github.com/xorq-labs/xorq/issues/2243)。挂死时的线程转储正好是 32 个池线程全部阻塞，第 33 个任务永远留在工作队列里[[17]](https://github.com/xorq-labs/xorq/issues/2243)。

调查里有一句话和第 2.4 节的结论一致：扩大池只是把死锁门槛挪了位置（$`P > 3d-2`$），结构性的修法是不让监督任务和它的子任务跑在同一个有界池里[[17]](https://github.com/xorq-labs/xorq/issues/2243)。合入的修复 PR #2687 去掉了模块级的共享池，监督任务和读任务各用一个线程，测试在子进程里以 60 s 超时跑 12 层嵌套；PR 也写明了代价：线程数变成无界，每个并发交换一对线程，不再在 32 个线程的池里排队[[23]](https://github.com/xorq-labs/xorq/pull/2687)。用 `starvation_threshold()` 复算，池 32 时最小的挂死深度是 12；同样的代码放到 4 核机器上，默认池是 8，嵌套 4 层就会挂死。

### 5.3 【厂商公告】Netflix Hystrix：按依赖拆线程池的工程实践

Hystrix 的设计文档是一份公开的工程实践，可以当作舱壁的参考配置[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。它的出发点是第 3.1 节的问题：单个依赖变慢能在几秒内让所有服务器的资源饱和[[24]](https://github.com/Netflix/Hystrix/wiki)。做法是每个依赖一个线程池，每个 API 实例 40 多个池，每池 5–20 个线程，多数为 10；线程隔离的额外开销在 P90 是 3 ms、P99 是 9 ms，Netflix 认为这个代价换来的隔离值得[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。池大小用「健康时峰值 req/s × P99 延迟 + 余量」估算，原则是池尽量小[[12]](https://github.com/Netflix/Hystrix/wiki/Configuration)。

队列的默认值也体现了同样的取向。`maxQueueSize` 设为 -1 时用 `SynchronousQueue`，设为正数时用 `LinkedBlockingQueue`[[12]](https://github.com/Netflix/Hystrix/wiki/Configuration)，默认不排队，池满就拒绝。两个限制要一起记住：信号量隔离挡不住慢调用对父线程的占用[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)；被隔离的客户端代码要能超时或响应中断，否则会占满舱壁池[[6]](https://github.com/Netflix/Hystrix/wiki/How-it-Works)。Hystrix 现处于维护模式[[25]](https://github.com/Netflix/Hystrix)，新项目一般改用 Resilience4j，按第 3.3 节核对它的默认值。

### 5.4 【示意】共享池加无界队列：一个报表依赖拖垮下单接口

以下为按机制构造的示意场景，数字为算例。

一个订单服务用一个 200 线程的共享池处理所有下游调用，池由 `newFixedThreadPool(200)` 创建。平时下单相关的调用合计 800 req/s、每次 10 ms，另一个报表依赖 200 req/s、每次 10 ms，线程需求合计 10 个，池里大部分线程空闲。

某天报表依赖的存储变慢，调用延迟升到 2 s。按第 3.2 节的算例，线程需求变成 408 个，池的吞吐降到 490 req/s，队列每秒积压 510 个请求；0.96 s 后，新到的下单请求排队就超过调用方 1 s 的超时。监控上 CPU 不到两成，活跃线程数恒为 200，队列长度一路上升；下单接口的错误率接近 100%，而下单依赖本身一切正常。值班同学把池扩到 400，线程需求仍是 408，几分钟后情况依旧。

修复按第 3 章的顺序：报表调用单独一个 10 线程、`SynchronousQueue` 的池，池满直接返回「报表稍后生成」；下单调用用另一个 40 线程的池，队列改成容量 80 的 `ArrayBlockingQueue`，拒绝策略为 `AbortPolicy`。同样的慢依赖再出现时，报表调用每秒只完成 5 个（2.5%），下单接口不受影响。

## 第 6 章 · Runbook：线程池、饥饿死锁与舱壁

- [ ] **池的饱和度**：Java 用 `ThreadPoolExecutor.getActiveCount()` 与 `getPoolSize()` 导出指标；活跃数持续等于池大小超过 1 分钟（示意阈值），而 CPU 低于 50%，则先取线程转储看线程在等什么，不要先扩池。
- [ ] **队列长度与趋势**：`getQueue().size()`（javadoc 说明该方法仅用于监控和调试）；队列长度单调上升超过 30 s（示意阈值），按 `python3 calc/05.py` 的 `unbounded_queue()` 估算何时越过调用方超时，立即把无界队列换成有界队列并启用拒绝。
- [ ] **找出无界队列**：在代码里搜 `Executors.newFixedThreadPool`、`newSingleThreadExecutor` 与不带容量参数的 `new LinkedBlockingQueue<>()`；对外请求路径上出现任一，则改成显式容量的 `ThreadPoolExecutor`。
- [ ] **饥饿死锁特征**：运行 `jstack <pid> | grep -A 20 'pool-'`，或 `jcmd <pid> Thread.dump_to_file -format=json /tmp/td.json`。若池内全部线程停在 `FutureTask.get`、`CompletableFuture.join` 或 `Future.result()`，且 CPU 接近 0，则判定为父子同池死锁，重启止血后把子任务改投独立池。
- [ ] **算死锁门槛**：用 `starvation_threshold()` 代入实际的池大小、父任务速率和子任务延迟；下游 P99 变慢时平均并发父任务超过池大小的 50%（示意阈值），则在下游恢复前先限流父任务。
- [ ] **公共池上的阻塞调用**：搜 `supplyAsync(`、`runAsync(`、`parallelStream()` 未传 Executor 的调用；其中有阻塞 I/O，则传入专用执行器；容器只有 2 个 CPU 时，公共池并行度为 1，`CompletableFuture` 会为每个任务新建线程，线程数要单独监控。
- [ ] **按下游拆的线程需求**：对每个下游算「调用率 × P99 延迟」；单个下游的需求超过共享池的 20%（示意阈值），则给它独立的舱壁池或信号量，池大小按「峰值 req/s × P99 + 余量」取。
- [ ] **舱壁拒绝计数**：Resilience4j 的 bulkhead 指标或自定义的 `RejectedExecutionHandler` 计数；某个舱壁的拒绝率上升而其他舱壁的延迟不变，说明隔离生效，按降级处理；其他舱壁也开始变慢，检查是否有池满后转投别的池的代码。
- [ ] **超时能否释放线程**：检查被隔离的客户端是否设置了连接与读超时、是否响应中断；没有超时则先补超时，否则舱壁池会被慢调用占满不放。
- [ ] **虚拟线程钉住**：先跑 `jcmd <pid> JFR.start settings=default duration=60s filename=/tmp/pin.jfr`，再执行 `jfr print --events jdk.VirtualThreadPinned /tmp/pin.jfr`。若出现超过 20 ms 的钉住事件，JDK 21–23 上把对应 `synchronized` 改为 `ReentrantLock` 或升级到 JDK 24+；JDK 24+ 上看事件里的原因字段，多为 native 回调或类初始化。
- [ ] **虚拟线程「空闲」挂死**：`jstack` 看似空闲但 closeWait 套接字持续增加（`ss -tan state close-wait | wc -l`）时，用 `jcmd <pid> Thread.dump_to_file -format=json` 取虚拟线程转储，统计未启动的空白虚拟线程数与被钉住的载体数。载体全被占用时临时调大 `jdk.virtualThreadScheduler.parallelism` 只能缓解，根治要去掉钉住点。
- [ ] **线程总数与切换**：`ps -o nlwp <pid>` 与 `pidstat -w -p <pid> 1`；线程数超过核数的 50 倍或每秒非自愿切换超过 1 万次（均为示意阈值），则合并或缩小池，按第 1.1 节的 $`N_{cpu} \times U \times (1 + W/C)`$ 重算池大小。

## 延伸阅读

- 本书下一篇：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，同样的阻塞传染发生在事件循环与协程上。
- 本书：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md)，第 1.1 节 Amdahl 串行部分背后的锁争用。
- 本书：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)，线程池之外的进程内队列与背压。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，线程转储、堆转储与死锁的线上取证。
- [CTL-05｜过载与准入｜自适应并发限制：AIMD、Vegas、Gradient 算法、最小 RTT 估计与并发上限漂移](https://zyaochen.github.io/sre-control/05-adaptive-concurrency/)：舱壁的上限从固定值变成自适应值。
- [CTL-06｜过载与准入｜弃载：自适应 LIFO 与 CoDel、优先级与按成本弃载、弃载点选在哪一层](https://zyaochen.github.io/sre-control/06-load-shedding/)：队列满了以后丢哪些请求、在哪一层丢。
- [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)：积压加重试让系统停在坏状态。
- [SRE-10｜地基｜容量与过载：排队论、利用率与压测](https://zyaochen.github.io/sre-runbook/10-capacity-overload/)：利用率与排队延迟的基础。
- [SRE-15｜韧性｜依赖治理：超时、重试预算、熔断、降级与亚稳态故障](https://zyaochen.github.io/sre-runbook/15-dependency-governance/)：舱壁与超时、熔断、降级的整体配合。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：容器 CPU 配额与运行时看到的处理器数。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：持续剖析里的 off-CPU 等待与锁剖面。

## 参考文献

[1] Oracle. Executors, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/Executors.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/Executors.html)

[2] Oracle. LinkedBlockingQueue, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/LinkedBlockingQueue.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/LinkedBlockingQueue.html)

[3] Oracle. ThreadPoolExecutor, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html)

[4] Brian Goetz et al.. Java Concurrency in Practice, Listing 8.1 ThreadDeadlock (2006) [https://jcip.net/listings/ThreadDeadlock.java](https://jcip.net/listings/ThreadDeadlock.java)

[5] Python Software Foundation. concurrent.futures — Launching parallel tasks, Python 3 documentation (2026) [https://docs.python.org/3/library/concurrent.futures.html](https://docs.python.org/3/library/concurrent.futures.html)

[6] Netflix. Hystrix Wiki: How it Works (2017) [https://github.com/Netflix/Hystrix/wiki/How-it-Works](https://github.com/Netflix/Hystrix/wiki/How-it-Works)

[7] Ron Pressler, Alan Bateman. JEP 444: Virtual Threads (2023) [https://openjdk.org/jeps/444](https://openjdk.org/jeps/444)

[8] Vadim Filanovsky, Mike Huang, Danny Thomas, Martin Chalupa. Java 21 Virtual Threads - Dude, Where’s My Lock?, Netflix Technology Blog (2024) [https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)

[9] Patricio Chilano Mateo, Alan Bateman. JEP 491: Synchronize Virtual Threads without Pinning (2024) [https://openjdk.org/jeps/491](https://openjdk.org/jeps/491)

[10] Chuanpeng Li, Chen Ding, Kai Shen. Quantifying the Cost of Context Switch, ExpCS (2007) [https://www.usenix.org/legacy/events/expcs07/papers/2-li.pdf](https://www.usenix.org/legacy/events/expcs07/papers/2-li.pdf)

[11] John D. C. Little. Little’s Law as Viewed on Its 50th Anniversary, Operations Research (2011) [https://people.cs.umass.edu/~emery/classes/cmpsci691st/readings/OS/Littles-Law-50-Years-Later.pdf](https://people.cs.umass.edu/~emery/classes/cmpsci691st/readings/OS/Littles-Law-50-Years-Later.pdf)

[12] Netflix. Hystrix Wiki: Configuration (2017) [https://github.com/Netflix/Hystrix/wiki/Configuration](https://github.com/Netflix/Hystrix/wiki/Configuration)

[13] Wikipedia. Amdahl’s law (2026) [https://en.wikipedia.org/wiki/Amdahl%27s_law](https://en.wikipedia.org/wiki/Amdahl%27s_law)

[14] Brian Goetz et al.. Java Concurrency in Practice: Code Listings (2006) [https://jcip.net/listings.html](https://jcip.net/listings.html)

[15] Mike Ulrich, Google. Site Reliability Engineering, Chapter 22: Addressing Cascading Failures (2016) [https://sre.google/sre-book/addressing-cascading-failures/](https://sre.google/sre-book/addressing-cascading-failures/)

[16] Brian Goetz et al.. Java Concurrency in Practice, sample chapter (2006) [https://jcip.net/jcip-sample.pdf](https://jcip.net/jcip-sample.pdf)

[17] xorq-labs. Issue #2243: Flight client's shared ThreadPoolExecutor silently deadlocks nested exchanges: pool P hangs forever iff P <= 3*depth-2 (depth 12 on defaults) (2026) [https://github.com/xorq-labs/xorq/issues/2243](https://github.com/xorq-labs/xorq/issues/2243)

[18] OpenJDK. ForkJoinPool.java, jdk21u source (2023) [https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/util/concurrent/ForkJoinPool.java](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/util/concurrent/ForkJoinPool.java)

[19] Oracle. ForkJoinPool, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ForkJoinPool.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ForkJoinPool.html)

[20] Oracle. CompletableFuture, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CompletableFuture.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CompletableFuture.html)

[21] Tokio Contributors. tokio::runtime::Builder, tokio 1.x documentation (2026) [https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html](https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html)

[22] Tokio Contributors. tokio::task::spawn_blocking, tokio 1.x documentation (2026) [https://docs.rs/tokio/latest/tokio/task/fn.spawn_blocking.html](https://docs.rs/tokio/latest/tokio/task/fn.spawn_blocking.html)

[23] xorq-labs. PR #2687: fix(flight): run each exchange task on its own thread (2026) [https://github.com/xorq-labs/xorq/pull/2687](https://github.com/xorq-labs/xorq/pull/2687)

[24] Netflix. Hystrix Wiki: Home (2017) [https://github.com/Netflix/Hystrix/wiki](https://github.com/Netflix/Hystrix/wiki)

[25] Netflix. Hystrix README (2023) [https://github.com/Netflix/Hystrix](https://github.com/Netflix/Hystrix)

[26] Resilience4j. Bulkhead, Resilience4j documentation (2026) [https://resilience4j.readme.io/docs/bulkhead](https://resilience4j.readme.io/docs/bulkhead)

[27] Oracle. Virtual Threads, Java Platform Standard Edition 21 Core Libraries (2023) [https://docs.oracle.com/en/java/javase/21/core/virtual-threads.html](https://docs.oracle.com/en/java/javase/21/core/virtual-threads.html)

---

上一篇：[RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md) · [目录](./README.md) · 下一篇：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)
