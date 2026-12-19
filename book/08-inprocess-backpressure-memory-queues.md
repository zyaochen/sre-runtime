# RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮

> 进程内的队列、缓冲和对象池都在用内存换时间：无界时 5% 的速率差即可把短时毛刺变成持续内存增长，0.1% 的大请求可把对象池长期撑在高水位，确认点之后的每一级缓冲都会扩大崩溃丢失窗口。
> 本文以速率差积分与利特尔定律为主线，拆解无界队列积压、满队列处理与背压断链、对象池高水位以及多级缓冲丢失窗口四类现场，给出可复算算术与值班排查表。

## 核心结论

- **生产比消费快 5%，60 秒囤下 187.5 MiB**：消费 2000 msg/s、生产 2100 msg/s、每条 32 KiB（均为示意）时，无界队列在 60 s 末积压 6000 条、排队 3.0 s；容量 1024 的有界队列 10.24 s 填满后封顶 32 MiB，代价是丢 3.95% 或让生产方慢 4.76%。LMAX 的论文把这件事写得很直接：无界的内存队列在生产者快过消费者时会一直增长，直到耗尽内存[[1]](https://lmax-exchange.github.io/disruptor/disruptor.html)。
- **有界只是第一步，满了怎么办决定代价落在谁身上**：`ArrayBlockingQueue.put` 满时阻塞[[2]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ArrayBlockingQueue.html)。Kafka 生产者在 32 MiB 的 `buffer.memory` 用完后阻塞至多 `max.block.ms`（默认 60000 ms）再抛异常[[3]](https://kafka.apache.org/41/configuration/producer-configs/)。Logback 的 `AsyncAppender` 默认在队列只剩 20% 时丢掉 TRACE、DEBUG 和 INFO[[4]](https://logback.qos.ch/manual/appenders-async-sift.html)，`DiscardOldestPolicy` 则丢弃最老的任务[[5]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.DiscardOldestPolicy.html)。
- **一次无界 request 就关掉了背压**：Reactive Streams 用 `request(n)` 传递需求，规范要求缓冲有界且由订阅方掌控[[6]](https://github.com/reactive-streams/reactive-streams-jvm/blob/master/README.md)；Reactor 的 `subscribe()` 及其多数 lambda 变体会请求 `Long.MAX_VALUE`，文档称这基本等于关闭背压[[7]](https://projectreactor.io/docs/core/release/reference/coreFeatures/simple-ways-to-create-a-flux-or-mono-and-subscribe-to-it.html)。
- **对象池把偶发的大请求变成常驻内存**：`sync.Pool` 自 Go 1.13 起在 GC 之后保留一部分对象[[8]](https://go.dev/doc/go1.13)，大小不一的缓冲在池里会被一直钉住，golang/go#23199 的复现里 2.5GiB 的大缓冲要约 35 轮 GC 才释放[[9]](https://github.com/golang/go/issues/23199)。示意算例中 0.1% 的 16 MiB 请求两分钟把 64 个缓冲的池子撑到 1000 MiB，归还时丢掉超过 64 KiB 的缓冲后只占 6.9 MiB。
- **确认点之后的每一级缓冲都在崩溃丢失窗口里**：5000 msg/s 入队即回 202 时（示意），平时崩溃丢 1750 条、约 0.35 s 的流量；队列被下游拖满时丢 11000 条、2.2 s；换成无界队列、数据库慢一半持续 60 s，丢 152000 条、30.4 s。

本篇是「并发与调度」维度在内存一侧的延伸。[RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md) 已经算过线程池前面那条无界队列；这里处理线程池之外的进程内队列、批处理缓冲和对象池，它们的积压同样计入容器内存，却往往没有队列深度指标。

![进程内三处囤积内存：队列、缓冲与对象池](assets/08-inprocess-backpressure-memory-queues/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 下游只慢一点，内存为什么一直涨 | 速率差的积分；无界队列与突发 | 队列深度指标、`python3 calc/08.py` |
| 第 2 章 | 队列满了该阻塞、丢新还是丢旧；背压在哪一跳断掉 | 三种满时处理；channel、Reactive Streams、Disruptor | 丢弃计数、阻塞时长、框架配置 |
| 第 3 章 | 流量回落后堆和直接内存为什么不回落 | `sync.Pool` 的 victim 缓存与大缓冲钉住；Netty arena 与 chunk | `pprof` heap、Netty 分配器指标 |
| 第 4 章 | 多级缓冲里在途多少数据，崩溃会丢多少 | 利特尔定律；确认点与丢失窗口 | 各级深度、确认时机审查 |
| 第 5 章 | 公开事故里队列和缓冲是怎样失控的 | 会话邮箱膨胀、HTTP/2 控制帧队列、分配器默认值调整 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 生产只比消费快 5%，无界队列也会把毛刺变成持续增长

进程内的队列多数是为了让请求线程少等一会儿：日志调用把事件放进队列就返回，指标打点先进缓冲再批量上报，写库前先凑一批。它们平时几乎是空的，所以容易被当成没有成本。问题出在消费方慢下来的时候。

### 1.1 单位与口径：每项大小、速率与内存

本篇内存一律写 KiB、MiB、GiB（1 KiB = 1024 字节，1 MiB = 1024 KiB）；Kubernetes 里 `Mi` 与 `M` 的差别见 [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md) 第 1.1 节。速率写 `msg/s` 或 `req/s`，时长写 s 或 ms。算例里的量都是确定性流体模型下的均值，不含随机波动，真实队列会比算例更早开始积压；写到「峰值」时指的是模型里的最大值。

「每项大小」指一个排队元素让多少内存保持可达，包括载荷本身、它引用的请求对象和闭包。同一条 2 KiB 的 JSON 日志，进了 Java 堆之后会变成字符串、字段映射和事件对象，可达内存通常比序列化后的字节数大（推断，依据是对象头和引用都占空间）。所以估算时用堆分析里单个元素的保留大小（retained size），不要用网络上的字节数。

语言堆（Heap）、堆外内存（Off-Heap）和进程 RSS 是三个口径。队列元素在 Java 或 Go 的堆里，Netty 的直接缓冲区在堆外，容器 OOM 看的是 cgroup 统计的总量，三者的关系见 [RT-04｜内存与回收｜原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md)。

### 1.2 进程内的队列藏在哪里

把一个典型服务拆开，至少能数出下面几类队列，它们的默认上限各不相同：

- **异步日志**：Logback 的 `AsyncAppender` 默认 `queueSize` 为 256，满时默认阻塞[[4]](https://logback.qos.ch/manual/appenders-async-sift.html)；Log4j 2 的异步日志用 Disruptor 环形缓冲，默认 256 × 1024 个槽位，启动时预分配，之后不扩不缩[[10]](https://logging.apache.org/log4j/2.x/manual/async.html)。日志阻塞业务线程的问题在 [RT-18｜韧性与诊断｜热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md) 展开。
- **消息生产者的发送缓冲**：Kafka 生产者用 `buffer.memory` 限定等待发送的记录占用的总字节数，默认 33554432 字节（32 MiB）；文档同时说明这不是硬上限，压缩和在途请求还要额外内存[[3]](https://kafka.apache.org/41/configuration/producer-configs/)。
- **语言内置的通道和邮箱**：Go 的 channel 容量在 `make` 时给定，容量为 0 时收发双方都就绪才算完成[[11]](https://go.dev/ref/spec)。Tokio 的 `unbounded_channel` 文档写明，接收方落后时消息会被任意缓冲，唯一上限是系统内存，用完时进程会被终止[[12]](https://docs.rs/tokio/latest/tokio/sync/mpsc/fn.unbounded_channel.html)。Erlang/Elixir 进程的邮箱同样没有上限，第 5 章的 Discord 案例就出在这里。
- **业务自建的批处理缓冲**：攒满 N 条或等满 T 毫秒再写库、再上报，写的人往往只考虑凑批，没考虑下游慢时缓冲往哪里放。
- **可观测 SDK 的导出队列**：OpenTelemetry 批处理器的有界队列与满时丢弃在 [OBS-02｜信号与采集｜OpenTelemetry 埋点与上下文传播：W3C TraceContext、异步跨线程断链、有界队列与零侵入自动注入](https://zyaochen.github.io/sre-observability/02-otel-sdk-context/) 讲过。采集网关一侧的背压在 [OBS-03｜信号与采集｜采集网关流水线与背压控制：OTel Collector 批处理、memory_limiter 防 OOM、本地磁盘队列与一致性路由](https://zyaochen.github.io/sre-observability/03-collector-pipeline-backpressure/)。

这些队列有一个共同点：它们藏在库里，服务本身的监控通常只看得到请求延迟和堆大小，看不到深度。Google SRE 书讲级联故障时把「队列过长」列为资源耗尽的一种表现：稳态容量不够时队列会被填满，延迟上升，队列本身也占用更多内存[[13]](https://sre.google/sre-book/addressing-cascading-failures/)。

### 1.3 算例：多 5% 的 60 秒突发

设消费方处理能力 μ = 2000 msg/s，一次突发让生产速率 λ 升到 2100 msg/s，持续 60 s，每条 32 KiB，有界队列容量 C = 1024；突发结束后生产降到 1800 msg/s（均为示意）。流体模型下队列长度是速率差的积分：

$$
Q(t) = (\lambda - \mu)\,t,\qquad M(t) = Q(t)\times s_{\text{item}},\qquad W(t) = Q(t)/\mu
$$

`python3 calc/08.py` 的 `burst_queue()` 给出：

- 无界队列：每秒多积压 100 条，60 s 末积压 6000 条、187.5 MiB，新到的消息要排 3.0 s。突发结束后净排空速率只有 2000 − 1800 = 200 msg/s，还要 30 s 才能排空，内存高位持续的时间比突发本身长一半。
- 按 10 s 取点，无界队列的内存在 0–60 s 依次是 0、31.25、62.5、93.75、125、156.25、187.5 MiB，突发结束后在 70、80、90 s 降到 125、62.5、0 MiB。
- 有界队列：在 $`t_f = C/(\lambda-\mu)`$ = 10.24 s 时填满，此后内存封顶在 1024 × 32 KiB = 32 MiB，排队最长 1024 / 2000 = 0.512 s，突发结束后 5.12 s 排空。

![多 5% 的 60 秒突发，无界队列囤下 187.5 MiB](assets/08-inprocess-backpressure-memory-queues/fig-02.svg)

187.5 MiB 看起来不大，问题在于两点。第一，5% 是很小的速率差，下游一次慢查询、一次 GC、一次网络抖动都可能造成；同一个容器里往往有好几条这样的队列同时积压。第二，排队 3.0 s 意味着队尾的数据已经过时：日志晚到 3 s 还能接受，限流计数或会话状态晚到 3 s 就可能做出错误决定。

### 1.4 突发不结束：从 5% 到 OOM 的时间

如果「突发」其实是下游长期变慢，速率差就变成持续的内存增长：

$$
\frac{dM}{dt} = (\lambda - \mu)\times s_{\text{item}} = 100 \times 32\ \text{KiB/s} = 3.125\ \text{MiB/s}
$$

一小时就是 10.99 GiB。容器里给这条队列留出的余量若是 1 GiB（示意），327.7 s、约 5.46 min 后就会被 OOMKilled。这条曲线在监控上是一条平稳上扬的直线，和内存泄漏长得一样，区别在于流量回落、下游恢复后它会回到零，堆转储里的大头是队列元素而不是业务对象。

RT-05 第 1.3 节用同样的模型算过线程池前的无界队列：超载 10% 时，9.8 s 后排队就超过 1 s 超时。两处的差别在于，线程池队列满了会先表现为超时，日志、指标、批写这类异步队列没有调用方在等，超时不会出现，内存会一直涨到 OOM。

## 第 2 章 · 队列满了怎么办：阻塞、丢新、丢旧，以及背压在哪一跳断掉

给队列设上限只是把问题从「内存会不会爆」换成「满了怎么办」。满时的处理只有三类：让生产方等、丢掉新来的、丢掉排在最前面的旧的。另外还有一种不处理：无界缓冲，把代价留给内存。

### 2.1 三种满时处理与各自的代价

![同一次突发，四种处理把代价推给不同的一方](assets/08-inprocess-backpressure-memory-queues/fig-03.svg)

第一种是阻塞生产者。`ArrayBlockingQueue` 是经典的有界缓冲，往满队列 `put` 会阻塞；改用 `offer` 则立即返回 false，带超时的 `offer` 会等待一段时间[[2]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ArrayBlockingQueue.html)。Kafka 生产者在发送缓冲用完时让 `send()` 阻塞，阻塞时长受 `max.block.ms` 约束，默认 60000 ms，超时后抛异常[[3]](https://kafka.apache.org/41/configuration/producer-configs/)。Log4j 2 异步日志的默认满时策略 `Default` 同样阻塞调用线程，直到事件能放进队列[[10]](https://logging.apache.org/log4j/2.x/manual/async.html)。在 1.3 节的算例里，阻塞把生产方的有效速率压到 2000 msg/s，相当于让它慢了 4.76%，内存封顶 32 MiB，不丢数据。

阻塞的代价是背压会继续往上游传。如果生产方是处理在线请求的线程，阻塞就变成请求延迟和线程占用，线程池那一侧会出现 RT-05 讲的排队和饥饿。Log4j 2 的文档还记录了一个副作用：环形缓冲满、应用线程数远多于核数时，Disruptor 3.4.2 下的阻塞入队曾造成很高的 CPU 占用，所以 `log4j2.asyncLoggerSynchronizeEnqueueWhenQueueFull` 默认为 true，把满时的入队串行化[[10]](https://logging.apache.org/log4j/2.x/manual/async.html)。

第二种是丢弃新项。Logback 的 `AsyncAppender` 把 `neverBlock` 设为 true 后，满队列时直接丢消息，不阻塞应用；默认的 `discardingThreshold` 让队列只剩 20% 容量时先丢 TRACE、DEBUG、INFO，只保留 WARN 和 ERROR[[4]](https://logback.qos.ch/manual/appenders-async-sift.html)。Log4j 2 的 `Discard` 策略类似，满时丢掉级别不高于 `log4j2.discardThreshold`（默认 INFO）的事件[[10]](https://logging.apache.org/log4j/2.x/manual/async.html)。算例里有界队列填满后的 49.76 s 内每秒丢 100 条，共丢 4976 条，占 126000 条的 3.95%。

第三种是丢弃最老项。`ThreadPoolExecutor.DiscardOldestPolicy` 丢掉最老的未处理任务再重试提交；JDK 文档自己也提醒，这个策略在有其他线程等待任务结束、或失败需要记录时很少适用[[5]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.DiscardOldestPolicy.html)。丢旧适合「只要最新值」的数据，例如配置推送、位置上报、仪表盘刷新；对每条都要处理的数据，丢旧和丢新一样是丢。丢弃数量与丢新相同，差别是保住的是哪一部分。

还有一种是不处理，交给内存。这就是 1.3 节的无界队列：不丢、不阻塞，代价是 187.5 MiB 和 3.0 s 的排队，在突发不结束时变成 OOM。OOM 之后整个进程重启，队列里的 6000 条一条不剩，比任何一种丢弃策略丢得都多。

选择的依据是「这份数据谁更输不起」：上游请求不能等时丢，数据不能丢时阻塞并让上游感知，只关心最新状态时丢旧。无论选哪种，丢弃计数和阻塞时长都要作为指标暴露出来，否则有界队列只是把 OOM 换成了静默丢数据。Google SRE 书的建议是，流量平稳的系统用相对线程池较小的队列（例如 50% 或更少），尽早拒绝；流量突发明显的系统，按当前线程数、单请求处理时间以及突发的大小与频率来定队列长度[[13]](https://sre.google/sre-book/addressing-cascading-failures/)。

### 2.2 Go channel 与 Tokio：容量写在声明里

Go 的 channel 容量在 `make(chan T, n)` 时固定，满了以后发送方阻塞，这就是阻塞生产者策略；`select` 带 `default` 分支时，如果没有可以进行的通信就走 `default`[[11]](https://go.dev/ref/spec)，用它可以实现丢新：

```go
select {
case events <- ev:
default:
	dropped.Add(1) // channel full: drop the new event and count it
}
```

channel 本身不会无界增长，Go 里的无界积压通常换了一种形态出现：每来一条消息就起一个 goroutine 去发送，channel 满了以后 goroutine 一个个阻塞在发送上，积压从 channel 转移到 goroutine 的栈和它们引用的数据上。这和 [RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md) 讲的 goroutine 泄漏是同一个现象，只是这里的触发条件是消费方慢，而不是消费方退出。

Tokio 把选择写进了 API：`channel(n)` 有界，容量满时发送被拒绝，任务在有空位时被唤醒，文档称之为提供背压；`unbounded_channel` 没有背压，只要接收端没关闭，发送总会成功[[14]](https://docs.rs/tokio/latest/tokio/sync/mpsc/index.html)[[12]](https://docs.rs/tokio/latest/tokio/sync/mpsc/fn.unbounded_channel.html)。代码评审时看到 `unbounded` 字样，就要问一句「消费方慢的时候，这里最多会存多少」。

### 2.3 Reactive Streams：request(n) 与 Long.MAX_VALUE

Reactive Streams 规范开宗明义：目标是在异步边界上交换数据流，同时保证接收方不被迫缓冲任意多的数据；所有缓冲都要有界，边界由订阅方知道并控制[[6]](https://github.com/reactive-streams/reactive-streams-jvm/blob/master/README.md)。机制是需求信号：订阅方调用 `request(n)` 声明还能接收 n 个元素，发布方最多发这么多。规范允许请求累计到 `Long.MAX_VALUE`（2^63 − 1），并说明发布方可以把这样的需求视为「实际上无界」[[6]](https://github.com/reactive-streams/reactive-streams-jvm/blob/master/README.md)。

![一次无界 request，背压在第一跳就失效](assets/08-inprocess-backpressure-memory-queues/fig-04.svg)

问题出在默认值。Reactor 的参考文档写明，需求以 `Long.MAX_VALUE` 为上限，表示无界请求，意思是「尽快生产」，基本等于关闭背压；`subscribe()` 及其多数基于 lambda 的变体、以及 `block()` 都会发出无界请求[[7]](https://projectreactor.io/docs/core/release/reference/coreFeatures/simple-ways-to-create-a-flux-or-mono-and-subscribe-to-it.html)。于是链路上只要有一个环节用了这些便捷方法，它上游所有的有界设计都失效，积压会落在离它最近的异步边界上。

Reactor 给溢出准备了几种显式处理：`onBackpressureBuffer` 可以有界也可以无界，`onBackpressureDrop`、`onBackpressureLatest` 和 `onBackpressureError` 分别对应丢新、保留最新和报错。有界缓冲满时还可以用 `BufferOverflowStrategy` 指定丢哪一端[[15]](https://projectreactor.io/docs/core/release/reference/apdx-operatorChoice.html)。RxJava 2 的 wiki 记录了这段历史：经典的 Rx.NET 和早期 RxJava 里，异步算子的内部缓冲是无界的，数据量大时会导致 `OutOfMemoryError` 和 GC 开销过大带来的整体变慢。如今多数异步算子改为有界内部缓冲，溢出时用 `MissingBackpressureException` 终止整个序列；无参数的 `onBackpressureBuffer()` 会重新引入无界缓冲，`BUFFER` 策略默认先分配 128 个元素、按需增长的缓冲[[16]](https://github.com/ReactiveX/RxJava/wiki/Backpressure-%282.0%29)。

对运维来说，`MissingBackpressureException` 是好消息：它说明有界缓冲生效了，只是满了。真正需要排查的是另一种情况：没有异常，内存一直涨，这时去找链路里哪一步发出了无界请求，或者哪一个 `onBackpressureBuffer()` 没有给容量。

### 2.4 Disruptor：预分配的环形缓冲

LMAX Disruptor 论文从队列的问题讲起：无界的内存队列在生产者快于消费者时会一直增长直到耗尽内存；有界队列要么基于数组要么基于链表，实际运行中通常不是接近满就是接近空，很少停在中间[[1]](https://lmax-exchange.github.io/disruptor/disruptor.html)。Disruptor 的做法是启动时预分配环形缓冲的全部内存，生产者跟踪消费者的序号，以免绕回覆盖还没被消费的槽位[[1]](https://lmax-exchange.github.io/disruptor/disruptor.html)。论文报告的一组延迟对比中，三级流水线的平均延迟 Disruptor 为 52 ns，`ArrayBlockingQueue` 为 32,757 ns[[1]](https://lmax-exchange.github.io/disruptor/disruptor.html)。

从内存角度看，预分配有两层含义。好的一面是上限在启动时就确定，不会被流量撑大；另一面是这份内存一直占着。Log4j 2 的环形缓冲默认 256 × 1024 个槽位，文档提醒它在首次使用时预分配，之后不扩不缩[[10]](https://logging.apache.org/log4j/2.x/manual/async.html)，如果每个槽位持有的事件对象较大，几十万个槽位本身就是一笔可观的常驻内存（推断，依据是槽位数与每个事件的保留大小相乘）。异步日志环形缓冲的采集侧问题见 [OBS-10｜日志与链路｜高吞吐日志采集与结构化治理：容器 stdout 阻塞陷阱、文件轮转丢行、正则解析灾难与字段膨胀校验机制](https://zyaochen.github.io/sre-observability/10-log-collection-schema/)。

背压在这里通过生产者等待空槽传递，效果等同于阻塞生产者；Log4j 2 的 `Discard` 策略则在它前面加了一道按级别丢弃[[10]](https://logging.apache.org/log4j/2.x/manual/async.html)。

## 第 3 章 · 对象池把一次大请求变成长期高水位

队列积压的内存在下游恢复后会还回来，对象池里的不一定。池的目的就是不还：把用完的对象留着，下次直接复用，减少分配和 GC。池里放的东西大小一致时这很划算，大小不一时，池会按见过的最大尺寸保留。

### 3.1 sync.Pool 的回收语义

Go 源码对 `sync.Pool` 的说明有三句话值得记住：池中的任何对象都可能在任何时刻被自动移除且不通知；池的用途是缓存已分配但暂未使用的对象以便复用，减轻 GC 压力；`fmt` 包维护的一个动态大小的临时输出缓冲池是好的用法示例，负载高时扩大，空闲时收缩[[17]](https://github.com/golang/go/blob/go1.27.5/src/sync/pool.go)。

「可能被移除」的具体时机由 GC 决定。Go 1.13 的发布说明写道，池不再需要在每次 GC 后完全重新填充，而是跨 GC 保留一部分对象，以降低重度使用者的负载尖峰[[8]](https://go.dev/doc/go1.13)。实现上，每次 GC 时 `poolCleanup` 先丢掉所有池的 victim 缓存，再把主缓存挪到 victim 缓存[[17]](https://github.com/golang/go/blob/go1.27.5/src/sync/pool.go)。所以一个对象放回池后，如果连续两轮 GC 都没有被取走，才会被释放；只要它一直在被取用、归还，就永远不会被释放。

这对内存的含义是：池的常驻量取决于并发峰值和对象大小，GC 只在池闲置时帮你收缩。流量高峰过后，池会在两轮 GC 内缩回来；但如果流量一直在，池里的大对象就一直在。

### 3.2 大小不一的缓冲：golang/go#23199 与 64 KiB 上限

golang/go#23199 是 2017 年 12 月提出、至今仍开放的议题，标题是「sync: Pool example suggests incorrect usage」[[9]](https://github.com/golang/go/issues/23199)。议题指出，用池保存动态增长、没有上限的缓冲，会在一种活锁状态下钉住大量内存，永不释放：池里的缓冲在每一轮 GC 之间都被取用过，于是没有一个会被回收。作者给出的复现先写 10 次 256 MiB，然后只写 1 KiB，最初那批 2.5GiB 的大缓冲要约 35 轮 GC 才最终释放，尽管后面每次写入只用约 1KiB[[9]](https://github.com/golang/go/issues/23199)。

标准库自己的做法是在归还时截断。`fmt` 包的 `free()` 注释写道，正确使用 `sync.Pool` 要求每个条目的内存开销大致相同，偶尔打印超长字符串时缓冲会被撑大，所以对放回池中的缓冲设一个硬上限：容量超过 64 KiB 就丢掉这块缓冲、只回收打印器对象，并引用了 #23199[[18]](https://github.com/golang/go/blob/go1.27.5/src/fmt/print.go)。`log` 包的 `putBuffer` 用同样的 64 KiB 判断[[19]](https://github.com/golang/go/blob/go1.27.5/src/log/log.go)。需要说明的是，`bytes.Buffer` 类型本身没有这样的归还上限，它的 `Reset` 保留已有容量，截断要由使用池的代码自己做。

### 3.3 算例：0.1% 的 16 MiB 请求

设服务 2000 req/s，每个请求从池里借一个字节缓冲，持有 32 ms；平时响应 8 KiB，0.1% 的请求需要 16 MiB（例如导出或批量查询），大请求处理 200 ms（均为示意）。`python3 calc/08.py` 的 `pool_retention()` 按下面的模型计算：

- 池里的缓冲数取同时在用的数量，按利特尔定律 N = 2000 × 0.032 = 64 个；每个缓冲每秒被借用 2000 / 64 = 31.25 次。
- 一个缓冲只要服务过一次大请求就长到 16 MiB，并保留这个容量。t 秒后它已经长大的概率是 $`1-(1-p)^{31.25\,t}`$，特征时间 1 /(31.25 × 0.001) = 32 s。
- 缓冲一直在流转，按 3.1 节的回收语义不会被 GC 清掉。

![0.1% 的 16 MiB 请求两分钟把池子撑到 1000 MiB](assets/08-inprocess-backpressure-memory-queues/fig-05.svg)

结果：启动时池子只有 64 × 8 KiB = 0.5 MiB。30 s 后 60.9% 的缓冲已经长大，常驻 623.4 MiB；60 s 时 867.2 MiB。120 s 时 97.7% 的缓冲都是 16 MiB，常驻 1000.0 MiB；180 s 时 1020.3 MiB，300 s 时 1023.9 MiB，逼近稳态的 64 × 16 MiB = 1024 MiB。每秒只有 2 个大请求，池子却按「每个缓冲都可能碰上大请求」的最坏情况常驻。

按 `fmt` 的做法在归还时丢掉超过 64 KiB 的缓冲：池里只剩 64 个 8 KiB 的小缓冲，大缓冲只在使用期间存在，平均同时有 2 × 0.2 = 0.4 个，合计常驻约 6.9 MiB。代价是每秒多分配 2 × 16 MiB = 32 MiB，交给 GC 回收；对 Go 来说，32 MiB/s 的额外分配速率会让 GC 更频繁，具体影响用 [RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md) 的 GOGC 模型估算。多数服务宁可接受这份分配，也不接受 1 GiB 的常驻；如果大请求比例更高，可以按尺寸分档建两个池，大的那个设数量上限。

钉住的 1024 MiB 还有一层间接影响：它是存活堆的一部分，Go 的 GC 目标堆按存活堆的倍数设定，存活堆多出 1 GiB，下一轮 GC 的触发点也跟着上移（推断，依据是 RT-02 的 GOGC 目标堆公式）。

### 3.4 Netty 的池化分配器：arena、chunk 与线程缓存

Netty 4.1 的 `PooledByteBufAllocator` 把直接内存组织成 arena，每个 arena 按 chunk 向系统申请内存。源码里的默认值：页大小 8192 字节，`maxOrder` 为 9，注释写着「8192 << 9 = 4 MiB per chunk」；arena 数取 2 × 核数与「最大内存 / chunk 大小 / 2 / 3」中较小的一个，注释解释说假设每个 arena 有 3 个 chunk，池子不应占用超过最大内存的 50%[[20]](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PooledByteBufAllocator.java)。线程本地缓存的默认值是小规格 256 个、普通规格 64 个，`useCacheForAllThreads` 默认 false[[20]](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PooledByteBufAllocator.java)。

4 MiB 是 2022 年才改的。Netty 4.1.75.Final（2022-03-10）的发布说明提醒有两项改动可能改变内存占用：默认 chunk 从 16 MiB 降到 4 MiB，`useCacheForAllThreads` 默认改为 false[[21]](https://netty.io/news/2022/03/10/4-1-75-Final.html)。对应 PR 的动机写得很具体：默认每核 2 个 arena，每个被用到的 arena 至少分配一个 chunk，而每个 chunk 是 16 MiB[[22]](https://github.com/netty/netty/pull/12108)。发布说明对第二项的解释是，线程本地缓存在应用从很多不同线程分配缓冲时会占用大量内存，此后只在配置为总是使用、分配线程是 `FastThreadLocalThread` 或线程绑定到 `EventExecutor` 时才使用这类缓存[[21]](https://netty.io/news/2022/03/10/4-1-75-Final.html)。

`netty_arena_floor()` 按源码公式算了两种机器（最大直接内存 2 GiB，示意）：

![chunk 缩到 4 MiB，8 核默认基础设施降到 64 MiB](assets/08-inprocess-backpressure-memory-queues/fig-06.svg)

- 8 核：arena 数都是 16；16 MiB chunk 时常驻底线 256 MiB，按源码注释的每 arena 3 个 chunk 估算是 768 MiB，占 2 GiB 的 37.5%；4 MiB chunk 时常驻底线 64 MiB，3 个 chunk 是 192 MiB。
- 32 核：16 MiB chunk 时 arena 数被内存项限制在 21 个，常驻底线 336 MiB；4 MiB chunk 时 arena 数是 64 个，常驻底线 256 MiB。核数越多，「每个 arena 至少一个 chunk」这一项占比越高。

这里的常驻底线是流量来过之后不再回落的那部分。原因有两层，都来自源码：超过 chunk 大小的分配（huge）不走缓存，直接单独分配[[23]](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolArena.java)；chunk 按使用率挂在 qInit、q000、q025 等几个链表上，q000 的前一个链表为空，使用率降到 0 的 chunk 会被销毁，而 qInit 的前一个链表是它自己[[23]](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolArena.java)。按这个结构读，使用率从未超过 25% 的 chunk 一直留在 qInit，空了也不会释放。这一推断基于 `qInit.prevList(qInit)` 的定义，以及 `PoolChunkList` 在无前驱链表时才返回 false 销毁 chunk 的源码注释[[24]](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolChunkList.java)。

Netty 4.2 又改了一次默认值：默认分配器换成 adaptive。迁移指南建议先升级到 4.2 并显式配置 `io.netty.allocator.type=pooled`，确认无误后再去掉这项配置；指南也说明 adaptive 对一些工作负载更好、对另一些更差，切换时要盯住堆内存、直接内存和 GC 活动[[25]](https://netty.io/wiki/netty-4.2-migration-guide.html)。排查直接内存不回落时，先确认实际在用的是哪个分配器、哪组默认值。JVM 直接内存上限与容器限额的关系见 RT-01 第 1.2 节。

## 第 4 章 · 多级缓冲串联：在途数据量与崩溃丢失窗口

一条写入链路上往往串着好几级缓冲。每一级单独看都很合理，合起来要回答两个问题：此刻有多少数据在路上，进程崩溃时会丢多少。

### 4.1 确认点决定丢失窗口

数据在缓冲里不等于会丢。决定会不会丢的是「确认点」：客户端什么时候收到成功的回复。确认之前进程崩溃，客户端收到错误，可以重试；确认之后、持久化之前崩溃，客户端以为成功了，数据却没了。

以一条常见链路为例：Nginx 反向代理 → 应用内存队列 → 批写缓冲 → 数据库。

- Nginx 默认 `proxy_request_buffering on`，先读完整个请求体再转给上游[[26]](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。这一级的数据还没有被确认，应用崩溃时客户端收到的是网关错误，数据不会被当作成功。Nginx 对响应方向同样默认开启 `proxy_buffering on`，每连接配置 `proxy_buffers 8 4k|8k`，放不下时写临时文件且默认上限 1024m[[26]](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。这部分影响的是响应，不在本节的写入丢失窗口里。
- 应用收到请求、放进内存队列后立即回 202，确认点就在这里。从这一刻起，数据在内存队列、批写缓冲和写往数据库的在途批次里，任何一处崩溃都会丢。
- 批写缓冲攒满 500 条或等满一段时间再写；写请求发出后、数据库返回前，这一批也还没有持久化。

![确认之后、落库之前的缓冲会随崩溃丢失](assets/08-inprocess-backpressure-memory-queues/fig-07.svg)

Kafka 生产者本身就是这样一级缓冲：`send()` 返回时记录只是进了 `buffer.memory` 管理的发送缓冲，文档说明记录在两次请求之间会被攒成批，`linger.ms` 给出攒批等待的上限[[3]](https://kafka.apache.org/41/configuration/producer-configs/)。如果应用在 `send()` 返回后就回复客户端，确认点同样早于持久化。

### 4.2 算例：三种状态下的丢失窗口

设写入 5000 msg/s，每条 2 KiB；客户端上传请求体平均 20 ms，应用队列平时排队 200 ms，容量 10000；批大小 500 条（均为示意）。按利特尔定律 L = λ × W 计算每一级的在途条数，`python3 calc/08.py` 的 `buffer_chain()` 给出：

| 级 | 平时在途 | 内存 | 相当于多少时间的流量 |
|---|---|---|---|
| Nginx 请求体（未确认） | 100 条 | 0.20 MiB | 0.02 s |
| 应用队列 | 1000 条 | 1.95 MiB | 0.20 s |
| 批写缓冲（平均半批） | 250 条 | 0.49 MiB | 0.05 s |
| 在途批次 | 500 条 | 0.98 MiB | 0.10 s |
| 合计在途 | 1850 条 | 3.61 MiB | 0.37 s |

批在 0.10 s 内就能攒满，所以批写缓冲平均存半批。崩溃丢失窗口只算确认点之后的三级：

- 平时：1000 + 250 + 500 = 1750 条，3.42 MiB，约 0.35 s 的流量。
- 数据库变慢、队列被拖满：10000 + 500 + 500 = 11000 条，21.48 MiB，2.2 s 的流量。
- 换成无界队列，数据库吞吐降到一半持续 60 s：队列多积压 2500 × 60 = 150000 条，丢失窗口变成 152000 条、296.88 MiB、30.4 s 的流量。

内存和丢失窗口在这里是同一个数：缓冲越深，崩溃时丢得越多。无界队列的情况更糟，因为它让崩溃更可能发生，OOMKilled 本身就是一次崩溃。

收窄窗口有三种做法，按代价从低到高：一是给每一级设上限，让下游变慢时上游感知（阻塞或返回 503），把丢失窗口封在 2.2 s 这个量级；二是把确认点后移到持久化之后，客户端多等平均半个批的攒批时间，算例里约 0.05 s，加上一次写库；三是在确认点之前写本地日志或消息系统，把内存缓冲变成可重放的缓冲。客户端收到错误后重试会带来重复写入，幂等的做法见 [RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md)；优雅停机时把这几级缓冲排空的预算见 [RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)。OOMKilled 是 SIGKILL，不会给排空的机会。

### 4.3 观测：先分清是队列、池子还是堆外

内存上涨时，三类原因的曲线形态不同，可以先用三条曲线分流：

![内存上涨先分三类：队列、池子、堆外](assets/08-inprocess-backpressure-memory-queues/fig-08.svg)

- 队列深度在涨：生产快于消费，看消费方的处理耗时和下游延迟。这一类需要队列深度指标，库自带的队列通常要自己包一层计数；没有指标时，堆分析里排在前面的是队列元素类型。
- 队列不涨、语言堆在涨，流量回落后也不降：看对象池。Go 用 `go tool pprof` 看 inuse 空间的分配点，如果大块内存的分配栈落在池的 `New` 或缓冲扩容上，就是 3.3 节的情形。
- 堆平稳、RSS 在涨：看堆外。Netty 服务先确认分配器类型和 arena 数，再看 chunk 的使用率分布；排除了池化分配器之后，转 RT-04 查分配器碎片。

几个值得常设的指标：每条队列的深度与容量之比、丢弃计数、生产方阻塞时长、池里对象的尺寸分布。深度与容量之比长期高于 80% 说明消费方已经跟不上，这时有界队列丢数据或阻塞只是时间问题。线上取证的成本与做法见 [RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)。

排查慢消费者与传输层背压堆积时，先看内核套接字的 Recv-Q 与 Send-Q：

```bash
# Inspect TCP Recv-Q/Send-Q buildup and pacing info on service sockets
ss -nti '( sport = :<port> or dport = :<port> )' | head -n 30
# Rank established connections with non-zero Send-Q bytes to spot slow peers
ss -ntH '( sport = :<port> )' | awk '$1=="ESTAB" && $3>0 {print $3, $5}' | sort -nr | head -n 10
```

再对照进程内的队列水位、丢弃计数、对象池驻留与阻塞发送栈：

```bash
# Scrape local queue depth, capacity, drop counters, and pool metrics
curl -sS -m 5 'http://127.0.0.1:9090/metrics' | grep -E '(queue_depth|queue_capacity|dropped_total|pool_inuse)'
# Check Go inuse heap for oversized sync.Pool buffers and blocked channel senders
go tool pprof -top -sample_index=inuse_space 'http://127.0.0.1:6060/debug/pprof/heap'
curl -sS -m 15 'http://127.0.0.1:6060/debug/pprof/goroutine?debug=1' | grep -E 'chan send|semacquire' -B 1 -A 4 | head -n 25
```

## 第 5 章 · 典型故障与公开事故：会话邮箱膨胀、HTTP/2 控制帧队列与池化分配器默认值

本章第一个案例是运营方的复盘，第二个是协议实现被攻击时的内部队列，第三个是分配器默认值的调整，第四个是示意。全系列已经完整写过一起相关事故，这里只带过。Discord 2026 年 3 月 25 日的语音故障中，连接池监管进程的无界邮箱堵住了向 `etcd` 续约的请求，15 台语音同步器全部掉出哈希环，事后改为分片监管并补上邮箱监控[[27]](https://discord.com/blog/behind-the-scenes-of-the-3-25-26-voice-outage)。完整经过见 [CTL-06｜过载与准入｜弃载：自适应 LIFO 与 CoDel、优先级与按成本弃载、弃载点选在哪一层](https://zyaochen.github.io/sre-control/06-load-shedding/) 第 5.3 节。

### 5.1 【公开事故】Discord 2017：超时请求留在队列里，会话进程的邮箱膨胀到 Erlang VM OOM

Discord 工程博客 2017 年 7 月的文章回顾了 Elixir 服务扩展到 500 万并发用户的过程，其中两段与进程邮箱有关[[28]](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)。

第一段是单个进程跟不上自己的消息队列。Discord 上出现了像 /r/Overwatch 这样同时在线达 30,000 人的服务器，高峰时负责这些服务器的进程处理不完消息队列，团队一度要人工介入，关掉会产生消息的功能来扛住负载[[28]](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)。

第二段是本节的主体。团队优化了节点查找的热路径之后，各个服务节点上负责查找服务进程的注册进程开始积压。文章写道，原来较慢的节点查找本身起到了背压作用，保护了这些注册进程；查找变快以后，近 500 万个会话进程涌向 10 个注册进程（每个服务节点一个）[[28]](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)。

![超时请求留在队列里，重试把会话邮箱撑到 OOM](assets/08-inprocess-backpressure-memory-queues/fig-09.svg)

文章对失控过程的描述：会话进程调用注册进程超时后，请求仍然留在注册进程的队列里；会话进程退避后重试，请求越堆越多，进入无法恢复的状态；会话进程阻塞在这些调用上直到超时，期间其他服务发来的消息照常进入它们的邮箱，邮箱不断膨胀，最终整个 Erlang VM OOM，引发级联的服务中断[[28]](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)。

处置是在调用方限制并发。团队不想用熔断器，因为不希望一阵超时让系统进入一段完全不尝试的状态；他们用 `:ets.update_counter/4` 的原子条件自增实现了一个信号量库，在注册进程的未完成请求过多时让会话进程直接放弃调用。文章说，就在上周发生了一次类似的情形：在线状态服务因无关问题崩溃，会话服务完全没受影响，在线状态服务几分钟内就重建完毕[[28]](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)。

与本篇机制的对应：注册进程的队列和会话进程的邮箱都是无界队列，超时只让调用方放弃等待，没有把请求从队列里撤回，所以重试直接放大了积压（第 1 章的 λ 被重试抬高）。信号量把「无界排队」换成了「超过上限就放弃」，属于 2.1 节的丢弃新项，丢在调用方，内存就不会在被调用方堆积。文章提到的「慢查找起到背压作用」也值得记下：优化掉一个慢环节，可能同时拿掉了一道隐含的限流。

### 5.2 【厂商公告】2019 年 HTTP/2 拒绝服务漏洞：对端不读，服务端的内部队列就一直长

Netflix 在 2019-08-13 发布安全公告 NFLX-2019-002，披露了多个 HTTP/2 实现中的拒绝服务漏洞，除 CVE-2019-9518 外都由 Netflix 的 Jonathan Looney 发现[[29]](https://github.com/Netflix/security-bulletins/blob/master/advisories/third-party/2019-002.md)。公告概括说，其中许多攻击是同一个主题的变体：恶意客户端让服务器做会产生响应的事，自己却不读响应，这会考验服务器的队列管理代码；取决于服务器怎样处理队列，客户端可以迫使它消耗过多的内存和 CPU[[29]](https://github.com/Netflix/security-bulletins/blob/master/advisories/third-party/2019-002.md)。

几个与本篇直接相关的向量包括：Ping Flood（CVE-2019-9512）持续发送 PING，让对端为响应建立内部队列；Reset Flood（CVE-2019-9514）诱使对端回复大量 RST_STREAM 帧。Internal Data Buffering（CVE-2019-9517）则打开 HTTP/2 窗口却让 TCP 窗口保持关闭，对端写不出去，再请求大响应对象[[29]](https://github.com/Netflix/security-bulletins/blob/master/advisories/third-party/2019-002.md)。公告的影响评估是，少量低带宽的恶意会话就可能耗尽资源，同一台机器上的其他连接或进程也可能受影响甚至崩溃[[29]](https://github.com/Netflix/security-bulletins/blob/master/advisories/third-party/2019-002.md)。

修复都是给内部队列加上限。Go 的议题 golang/go#33606 写明，`net/http` 与 `x/net/http2` 可以被远程诱导分配无上限的内存直到程序崩溃，修复后发送队列里积累过多控制帧时服务器会关闭连接[[30]](https://github.com/golang/go/issues/33606)，修复随 2019-08-13 发布的 Go 1.12.8 发出[[31]](https://go.dev/doc/devel/release)。`x/net/http2` 的服务端代码里这个上限是 `maxQueuedControlFrames = 10000`，注释说明它是为了防止内存耗尽攻击[[32]](https://github.com/golang/net/blob/master/http2/server.go)。Netty 4.1.39.Final（2019-08-13）的发布说明写道，基于 Netty 的 HTTP/2 服务器在被需要自动回复的控制帧淹没时会缓冲无上限的内存，修复方式是统计待写出的控制帧数量，达到上限就关闭连接，上限可配置[[33]](https://netty.io/news/2019/08/13/4-1-39-Final.html)；默认值 `DEFAULT_MAX_QUEUED_CONTROL_FRAMES` 同样是 10000[[34]](https://github.com/netty/netty/blob/4.1/codec-http2/src/main/java/io/netty/handler/codec/http2/Http2CodecUtil.java)。

这个案例的价值在于说明慢消费者不一定是自己的下游，也可能是对端：一个故意不读的客户端就是一个消费速率为零的消费者。两处修复选的都是「超过上限就断开连接」，相当于丢弃这个生产方的全部后续数据。协议层面的细节见 [NET-05｜基础｜Linux 内核网络栈：Ring Buffer、NAPI、软中断、conntrack 与 Socket 队列](https://zyaochen.github.io/sre-network/05-linux-netstack/) 与 RT-09 的 HTTP/2 客户端部分。

### 5.3 【厂商公告】Netty 4.1.75：chunk 从 16 MiB 降到 4 MiB

3.4 节已经用到这份公告，这里补全它对运维的意义。Netty 4.1.75.Final 在 2022-03-10 发布，说明里写明这是一个修复版本，但包含两项可能改变应用内存占用或性能特征的改动。其一是默认 chunk 从 16 MiB 降到 4 MiB（#12108），其二是 `io.netty.allocator.useCacheForAllThreads` 默认改为 false（#12109）[[21]](https://netty.io/news/2022/03/10/4-1-75-Final.html)。关于第一项，说明写道降低 chunk 是为了减少池化分配器的内存开销，对绝大多数用户的性能没有不良影响，若性能下降可按 #12108 调回配置[[21]](https://netty.io/news/2022/03/10/4-1-75-Final.html)。

按 3.4 节的算例，8 核、2 GiB 直接内存上限时，这次调整把默认常驻底线从 256 MiB 降到 64 MiB。对运维的启示有两点。第一，同一份代码，依赖升级一个补丁版本，内存曲线就可能变化，升级 Netty 或间接依赖 Netty 的库之后要对比直接内存的基线。第二，「池化」的默认值是厂商权衡过的，它会变：4.2 又把默认分配器换成了 adaptive[[25]](https://netty.io/wiki/netty-4.2-migration-guide.html)，跨大版本升级时要分两步做，先显式固定分配器，确认无误后再放开。

### 5.4 【示意】批写服务下游变慢 60 秒：内存曲线像泄漏，此时崩溃会丢 30.4 秒的数据

以下为按机制构造的示意场景，数字为算例。

一个事件写入服务按 4.2 节的参数运行：5000 msg/s，每条 2 KiB，入队即回 202，后台线程攒 500 条一批写数据库。应用队列用的是无界的 `LinkedBlockingQueue`，开发时觉得「反正平时只有 1000 条」。

某天数据库做在线索引变更，写吞吐降到一半，持续 60 s。值班看到的是：容器内存一条直线往上走，形态和泄漏一样；P99 写入延迟没有变化，因为接口在入队后就返回了。按 `buffer_chain()`，60 s 后队列多积压 150000 条，加上平时的 1000 条和两批在途，内存里有 152000 条、296.88 MiB 尚未落库的数据，相当于 30.4 s 的流量。

如果容器的内存余量不够，OOMKilled 会在这期间发生，这 152000 条全部丢失；即使没有 OOM，此时做一次滚动发布，SIGTERM 之后的排空时间若短于排空这批积压所需的时间，也会丢掉一部分（推断，依据是排空速率受同一个变慢的数据库限制）。

把队列换成容量 10000 的有界队列、满时返回 503 后，同样的下游变慢最多让 11000 条、21.48 MiB 的已确认数据留在内存里，丢失窗口封在 2.2 s；客户端收到 503 会重试，前提是写接口做了幂等。如果这类数据一条都不能丢，就把确认点挪到落库之后，接受约 0.05 s 的平均攒批等待。

## 第 6 章 · Runbook：进程内队列、缓冲与对象池

- [ ] **列出进程内的队列**：在代码与依赖配置里搜索 `LinkedBlockingQueue`、`unbounded`、`onBackpressureBuffer`、`AsyncAppender`、`buffer.memory`、`make(chan`。逐条记录容量、满时处理和是否有深度指标，容量写作 `Integer.MAX_VALUE` 或未设置的列为高风险。
- [ ] **算无界队列的增长速率**：取消费方处理能力 μ 与高峰生产速率 λ 和每项保留大小，代入 `python3 calc/08.py` 的 `burst_queue()`；按容器内存余量算出的 OOM 时间短于 10 min（示意阈值）则加上限。
- [ ] **看队列深度与容量之比**：从队列指标或堆分析取深度；长期高于 80%（示意阈值）说明消费方跟不上，先查下游延迟与消费线程数，再决定扩消费方还是在入口限流。
- [ ] **检查满时处理是否可见**：查丢弃计数、阻塞时长指标是否存在；有界队列没有丢弃计数时先补指标，否则满了只会表现为静默丢数据或延迟上升。
- [ ] **核对异步日志的满时策略**：Logback 看 `queueSize`、`discardingThreshold`、`neverBlock`，Log4j 2 看 `log4j2.asyncQueueFullPolicy` 与 `log4j2.discardThreshold`；审计日志等不能丢的类别改为同步写或单独配置阻塞策略。
- [ ] **查 Reactive 链路的无界请求**：搜索裸 `subscribe()`、`block()` 和不带容量的 `onBackpressureBuffer()`；出现 `MissingBackpressureException` 说明有界缓冲在起作用，按溢出点调容量或选丢弃策略；没有异常但内存持续上涨，则查无界请求。
- [ ] **查 Go 里阻塞在发送上的 goroutine**：执行 `curl -s -m 20 localhost:6060/debug/pprof/goroutine?debug=1` 并按栈聚合。若同一个 channel 发送点堆积的 goroutine 数随时间单调上升，在发送处加 `select` 与 `default` 丢弃计数，或给生产方加并发上限。
- [ ] **查对象池的常驻**：`go tool pprof -sample_index=inuse_space http://localhost:6060/debug/pprof/heap`；大块分配落在池的 `New` 或缓冲扩容栈上，且流量回落后不降，则在归还处加尺寸上限（标准库用 64 KiB），超过的直接丢弃。
- [ ] **核对 Netty 分配器与默认值**：从启动日志或 `-Dio.netty.allocator.type` 确认分配器，4.1 低于 4.1.75 的版本按 16 MiB chunk 估算常驻底线，用 `netty_arena_floor()` 算 2 × 核数个 arena 乘 chunk。若常驻底线超过直接内存上限的 25%（示意阈值），升级版本或显式设置 `io.netty.allocator.numDirectArenas`。
- [ ] **依赖升级后对比内存基线**：升级 Netty、gRPC、数据库驱动后对比直接内存与 RSS 的稳态值；变化超过 20%（示意阈值）则查对应版本的发布说明中分配器相关条目。
- [ ] **算崩溃丢失窗口**：画出写入链路上的每级缓冲和确认点，用 `buffer_chain()` 算确认点之后的在途条数；丢失窗口超过业务可接受的秒数，则加上限、后移确认点或在确认前写可重放的日志。
- [ ] **核对停机排空**：确认 `terminationGracePeriodSeconds` 大于各级缓冲在下游正常时的排空时间；OOMKilled 不会排空，内存余量不足时优先处理第 2 条的增长速率。

## 延伸阅读

- 本书上一篇：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md)，Disruptor 一类无锁结构的另一面。
- 本书下一篇：[RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md)，HTTP/2 流控与客户端连接池。
- 本书：[RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md)，跨进程的消费端反压。
- 本书：[RT-22｜索引｜应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式](./22-runtime-arithmetic.md)，本篇三个算例的公式汇总。
- [CTL-02｜控制论基础｜排队论给控制器的约束：利特尔定律、利用率拐点、尾延迟放大与滞后信号](https://zyaochen.github.io/sre-control/02-queueing-for-controllers/)：利特尔定律与利用率拐点。
- [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)：队列积压与重试形成的维持效应。
- [CTL-05｜过载与准入｜自适应并发限制：AIMD、Vegas、Gradient 算法、最小 RTT 估计与并发上限漂移](https://zyaochen.github.io/sre-control/05-adaptive-concurrency/)：队列上限之外的另一种做法，动态并发上限。
- [SRE-10｜地基｜容量与过载：排队论、利用率与压测](https://zyaochen.github.io/sre-runbook/10-capacity-overload/)：排队论的入门推导。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：OOM Killer 的内核侧机制。
- [NET-16｜云原生｜南北网关与东西网格：Gateway API、Envoy、Sidecar 与 Ambient Mesh](https://zyaochen.github.io/sre-network/16-gateway-service-mesh/)：网关一级的缓冲与转发。
- [DATA-16｜缓存与流存储｜分布式消息与流存储：Kafka ISR 水位与 Unclean 选主、页缓存污染、Rebalance 风暴与积压追赶](https://zyaochen.github.io/sre-data/16-kafka-pulsar-log-stream/)：把内存缓冲换成可重放的日志之后，服务端要承担什么。

## 参考文献

[1] Martin Thompson et al.. Disruptor: High performance alternative to bounded queues for exchanging data between concurrent threads (2011) [https://lmax-exchange.github.io/disruptor/disruptor.html](https://lmax-exchange.github.io/disruptor/disruptor.html)

[2] Oracle. ArrayBlockingQueue (Java SE 21 API) (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ArrayBlockingQueue.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ArrayBlockingQueue.html)

[3] Apache Software Foundation. Kafka 4.1 Producer Configs (2026) [https://kafka.apache.org/41/configuration/producer-configs/](https://kafka.apache.org/41/configuration/producer-configs/)

[4] QOS.ch. Logback Manual: AsyncAppender (2026) [https://logback.qos.ch/manual/appenders-async-sift.html](https://logback.qos.ch/manual/appenders-async-sift.html)

[5] Oracle. ThreadPoolExecutor.DiscardOldestPolicy (Java SE 21 API) (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.DiscardOldestPolicy.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.DiscardOldestPolicy.html)

[6] Reactive Streams. Reactive Streams for the JVM: Specification (README) (2026) [https://github.com/reactive-streams/reactive-streams-jvm/blob/master/README.md](https://github.com/reactive-streams/reactive-streams-jvm/blob/master/README.md)

[7] Project Reactor. Simple Ways to Create a Flux or Mono and Subscribe to It, Reactor Core Reference Guide (2026) [https://projectreactor.io/docs/core/release/reference/coreFeatures/simple-ways-to-create-a-flux-or-mono-and-subscribe-to-it.html](https://projectreactor.io/docs/core/release/reference/coreFeatures/simple-ways-to-create-a-flux-or-mono-and-subscribe-to-it.html)

[8] The Go Authors. Go 1.13 Release Notes (2019) [https://go.dev/doc/go1.13](https://go.dev/doc/go1.13)

[9] Joe Tsai (dsnet). sync: Pool example suggests incorrect usage, golang/go#23199 (2017) [https://github.com/golang/go/issues/23199](https://github.com/golang/go/issues/23199)

[10] Apache Software Foundation. Asynchronous loggers, Log4j 2 Manual (2026) [https://logging.apache.org/log4j/2.x/manual/async.html](https://logging.apache.org/log4j/2.x/manual/async.html)

[11] The Go Authors. The Go Programming Language Specification (2026) [https://go.dev/ref/spec](https://go.dev/ref/spec)

[12] Tokio Contributors. tokio::sync::mpsc::unbounded_channel (tokio 1.54.2) (2026) [https://docs.rs/tokio/latest/tokio/sync/mpsc/fn.unbounded_channel.html](https://docs.rs/tokio/latest/tokio/sync/mpsc/fn.unbounded_channel.html)

[13] Google. Addressing Cascading Failures, Site Reliability Engineering (2016) [https://sre.google/sre-book/addressing-cascading-failures/](https://sre.google/sre-book/addressing-cascading-failures/)

[14] Tokio Contributors. Module tokio::sync::mpsc (tokio 1.54.2) (2026) [https://docs.rs/tokio/latest/tokio/sync/mpsc/index.html](https://docs.rs/tokio/latest/tokio/sync/mpsc/index.html)

[15] Project Reactor. Which operator do I need?, Reactor Core Reference Guide (2026) [https://projectreactor.io/docs/core/release/reference/apdx-operatorChoice.html](https://projectreactor.io/docs/core/release/reference/apdx-operatorChoice.html)

[16] RxJava Contributors. Backpressure (2.0), RxJava Wiki (2026) [https://github.com/ReactiveX/RxJava/wiki/Backpressure-%282.0%29](https://github.com/ReactiveX/RxJava/wiki/Backpressure-%282.0%29)

[17] The Go Authors. src/sync/pool.go (go1.27.5) (2026) [https://github.com/golang/go/blob/go1.27.5/src/sync/pool.go](https://github.com/golang/go/blob/go1.27.5/src/sync/pool.go)

[18] The Go Authors. src/fmt/print.go (go1.27.5) (2026) [https://github.com/golang/go/blob/go1.27.5/src/fmt/print.go](https://github.com/golang/go/blob/go1.27.5/src/fmt/print.go)

[19] The Go Authors. src/log/log.go (go1.27.5) (2026) [https://github.com/golang/go/blob/go1.27.5/src/log/log.go](https://github.com/golang/go/blob/go1.27.5/src/log/log.go)

[20] Netty Project. PooledByteBufAllocator.java, 4.1 branch (2026) [https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PooledByteBufAllocator.java](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PooledByteBufAllocator.java)

[21] Norman Maurer. Netty 4.1.75.Final released (2022) [https://netty.io/news/2022/03/10/4-1-75-Final.html](https://netty.io/news/2022/03/10/4-1-75-Final.html)

[22] Chris Vest. Reduce the default PooledByteBufAllocator chunk size from 16 MiB to 4 MiB, netty/netty#12108 (2022) [https://github.com/netty/netty/pull/12108](https://github.com/netty/netty/pull/12108)

[23] Netty Project. PoolArena.java, 4.1 branch (2026) [https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolArena.java](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolArena.java)

[24] Netty Project. PoolChunkList.java, 4.1 branch (2026) [https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolChunkList.java](https://github.com/netty/netty/blob/4.1/buffer/src/main/java/io/netty/buffer/PoolChunkList.java)

[25] Netty Project. Netty 4.2 Migration Guide (2026) [https://netty.io/wiki/netty-4.2-migration-guide.html](https://netty.io/wiki/netty-4.2-migration-guide.html)

[26] nginx. Module ngx_http_proxy_module (2026) [https://nginx.org/en/docs/http/ngx_http_proxy_module.html](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)

[27] Discord. You’ve Got (Too Much) Mail: Behind the Scenes of the 3/25/26 Voice Outage (2026) [https://discord.com/blog/behind-the-scenes-of-the-3-25-26-voice-outage](https://discord.com/blog/behind-the-scenes-of-the-3-25-26-voice-outage)

[28] Stanislav Vishnevskiy (Discord). How Discord Scaled Elixir to 5,000,000 Concurrent Users (2017) [https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)

[29] Netflix. NFLX-2019-002: HTTP/2 Denial of Service Advisory (2019) [https://github.com/Netflix/security-bulletins/blob/master/advisories/third-party/2019-002.md](https://github.com/Netflix/security-bulletins/blob/master/advisories/third-party/2019-002.md)

[30] Filippo Valsorda. net/http, x/net/http2: Denial of Service vulnerabilities in the HTTP/2 implementation, golang/go#33606 (2019) [https://github.com/golang/go/issues/33606](https://github.com/golang/go/issues/33606)

[31] The Go Authors. Release History (2026) [https://go.dev/doc/devel/release](https://go.dev/doc/devel/release)

[32] The Go Authors. golang.org/x/net/http2/server.go (2026) [https://github.com/golang/net/blob/master/http2/server.go](https://github.com/golang/net/blob/master/http2/server.go)

[33] Netty Project. Netty 4.1.39.Final released (2019) [https://netty.io/news/2019/08/13/4-1-39-Final.html](https://netty.io/news/2019/08/13/4-1-39-Final.html)

[34] Netty Project. Http2CodecUtil.java, 4.1 branch (2026) [https://github.com/netty/netty/blob/4.1/codec-http2/src/main/java/io/netty/handler/codec/http2/Http2CodecUtil.java](https://github.com/netty/netty/blob/4.1/codec-http2/src/main/java/io/netty/handler/codec/http2/Http2CodecUtil.java)

---

上一篇：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md) · [目录](./README.md) · 下一篇：[RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md)
