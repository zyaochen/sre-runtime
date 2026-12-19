# RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏

> 事件循环、libuv 线程池和 GIL 都是大量请求共用的少数执行者，同步阻塞的代价按阻塞时长的平方计入平均排队；协程泄漏不占执行者，却会持续吞噬内存直至 OOMKilled。
> 本文以单执行者排队公式与内存到达时间为骨架，拆解 Event Loop Lag、异步 API 背后的隐藏线程池、GIL 护航效应与 goroutine 泄漏四类现场，给出可复算算术与值班排查清单。

## 核心结论

- **1% 的长任务决定了所有请求的排队时间**：M/G/1 队列的平均排队时间与服务时间的二阶矩成正比[[1]](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)，单个事件循环在 500 req/s 下，只要 1% 的请求在循环上同步执行 50 ms，其余请求的平均排队就从 0.5 ms 变成 25.48 ms，约 51 倍；按示意参数模拟，普通请求的 P99 从 4.3 ms 升到 160.6 ms。Node.js 官方文档的说法是：事件循环在任何一处停留太久，所有现有和新来的客户端都轮不到[[2]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)。
- **「异步」API 也可能在 4 个线程里同步执行**：`dns.lookup()` 在 JavaScript 看来是异步的，实际是在 libuv 线程池里同步调用 `getaddrinfo(3)`[[3]](https://nodejs.org/api/dns.html)，这个线程池默认只有 4 个线程，`fs` 操作也在里面[[4]](https://docs.libuv.org/en/v1.x/threadpool.html)。示意算例里上游 DNS 不应答、每次解析占住线程 5 s 时，4 个线程 0.2 s 内被占满，整个池子每秒只能完成 40 个任务，而每秒到达 1020 个。
- **GIL 让 I/O 线程排在 CPU 线程后面**：Python 3.2 重写的 GIL 默认切换间隔是 5 ms[[5]](https://docs.python.org/3/whatsnew/3.2.html)。2010 年的 bpo-7946 里，同一个回显服务器旁边有一个 CPU 线程时，Python 2.6.4 用 1.064 s，Python 3.2 用 12.34 s[[6]](https://github.com/python/cpython/issues/52194)；按每次 I/O 调用后最多等一个切换间隔估算，上界与实测相差不到 4%（推断）。
- **free-threading 已正式支持，仍是可选构建**：Python 3.14 起无 GIL 构建不再是实验性的，单线程代价约 5%–10%，是否成为默认构建尚未决定[[7]](https://docs.python.org/3/whatsnew/3.14.html)；它解决的是多线程 CPU 并行，单线程的 asyncio 事件循环照样会被同步代码卡住。
- **goroutine 不会被垃圾回收**：Go 官方博客明确写道，goroutine 只能自己退出[[8]](https://go.dev/blog/pipelines)。每个请求漏掉一个保留 4 KiB 的 goroutine，在 1000 req/s 下 1048.576 s 写满 4 GiB；Uber 公开的一个生产服务修复泄漏后，RSS 从 6 GiB 降到 650 MiB[[9]](https://arxiv.org/abs/2312.12002)。

本篇属于全书的「并发与调度」维度，这个维度在 RT-05 首次展开。RT-05 讨论的是一组 OS 线程如何共享一个任务队列；本篇讨论更窄的情形：执行者只有一个（事件循环、GIL），或者少到可以被几次慢调用全部占满（libuv 的 4 个线程），以及用户态协程不退出时留下的内存。第 1 章给出的单执行者预算式贯穿全篇，第 2、3 章分别把它用到线程池和 GIL 上，第 4 章换成内存的到达时间，第 6 章的检查项都回到这两条式子上。

![一段同步代码卡住同一执行者上的全部请求](assets/06-event-loop-async-gil/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 为什么少数慢请求让所有接口的 P99 一起变差 | M/G/1 排队、二阶矩、一次长停顿后的积压与消化 | `monitorEventLoopDelay`、asyncio 调试模式、`python3 calc/06.py` |
| 第 2 章 | 为什么文件读写会被 DNS 拖慢 | libuv 线程池与 asyncio 默认执行器的共享与饱和 | `UV_THREADPOOL_SIZE`、`dns.resolve()`、`resolv.conf` |
| 第 3 章 | 为什么加线程不加吞吐，I/O 还变慢 | GIL 切换间隔、护航效应、free-threaded 构建 | `sys.getswitchinterval()`、`sys._is_gil_enabled()` |
| 第 4 章 | goroutine 数只涨不降时离 OOM 还有多久 | 部分死锁、取消传播、Timer 回收规则 | `goleak`、`/debug/pprof/goroutineleak` |
| 第 5 章 | 公开事故里阻塞和泄漏是怎样出现的 | 磁盘 `open()` 卡住 NGINX、生产 goroutine 泄漏、新 GIL 护航 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 一个事件循环只有一个执行者：1% 的长任务怎样拖慢其余 99%

事件循环把成千上万个连接交给一个线程轮流处理，前提是每个回调都很短。只要有一段代码在这个线程上同步运行几十毫秒，排在它后面的所有回调都要等它结束，而这些回调属于哪个接口、哪个用户并不重要。

### 1.1 单位与口径：Event Loop Lag、ELU 与分位数

本篇时间单位用 ms 与 s，内存用 KiB、MiB、GiB（1 KiB = 1024 字节，1 MiB = 1024 KiB）；引用原文里的 MB 保持原样。延迟一律写明是均值还是分位数：均值用来做排队公式的推导，P99 用来对照 SLA，两者在长尾分布下可以差一个数量级。

Event Loop Lag 指一个本该按时触发的回调实际被推迟了多久。Node.js 的 `perf_hooks.monitorEventLoopDelay()` 自 v11.10.0 起提供，它用一个定时器按 `resolution`（默认 10 ms）采样，把延迟记进直方图，单位是纳秒，可以直接取 `percentile(99)`[[10]](https://nodejs.org/api/perf_hooks.html)。同一模块的 `eventLoopUtilization()` 返回事件循环处于活跃与空闲的累计时间，其比值就是 ELU[[10]](https://nodejs.org/api/perf_hooks.html)。两者回答的问题不同：ELU 是平均忙碌程度，对应下面公式里的利用率 $`\rho`$；Lag 的分位数反映单次阻塞有多长，ELU 不高时它也可以很大。

Python 的 asyncio 在调试模式下会记录执行超过 100 ms 的回调，阈值由 `loop.slow_callback_duration` 设置（单位秒）；调试模式可以用 `PYTHONASYNCIODEBUG=1`、Python 开发模式、`debug=True` 或 `loop.set_debug()` 打开[[11]](https://docs.python.org/3/library/asyncio-dev.html)。CPython 3.15.0 源码里这个属性的初值就是 0.1[[12]](https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/base_events.py)。文档对后果的描述很直接：一个函数做 1 秒 CPU 计算，所有并发的 asyncio Task 和 I/O 操作都会被推迟 1 秒[[11]](https://docs.python.org/3/library/asyncio-dev.html)。Netty 的模型相同：一个 Channel 注册到 EventLoop 之后，它的全部 I/O 操作都由这个 EventLoop 处理，一个 EventLoop 通常同时服务多个 Channel[[13]](https://netty.io/4.1/api/io/netty/channel/EventLoop.html)。

### 1.2 预算式：排队时间与服务时间的平方成正比

把事件循环看作单服务台队列。请求按泊松过程到达，速率 $`\lambda`$；每个请求在循环上占用的时间 $`S`$ 服从任意分布。Pollaczek-Khinchine 公式给出先到先服务时的平均排队时间[[1]](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)：

$$
W_q = \frac{\lambda\,E[S^2]}{2\,(1-\rho)},\qquad \rho = \lambda\,E[S]
$$

设 99% 的请求在循环上用 $`s`$，比例为 $`p`$ 的请求同步执行 $`T`$，则

$$
E[S] = (1-p)\,s + p\,T,\qquad E[S^2] = (1-p)\,s^2 + p\,T^2
$$

这就是本篇的单执行者预算式。它说明两件事。第一，$`p\,T^2`$ 这一项随长任务时长平方增长，1% 的请求执行 50 ms 时这一项是 25 ms²，而 99% 的 1 ms 请求合起来只贡献 0.99 ms²；排队时间由那 1% 决定。第二，所有请求共用同一个 $`W_q`$，接口之间看不出差别，这就是「所有接口一起变慢」。calc 里对应的函数是 `pk_mixed_blocking()`。

公式的假设要说清楚：泊松到达、先到先服务、服务时间互相独立。真实的事件循环按阶段轮询，计时器、I/O 回调和微任务各有队列，并不严格先到先服务；把一个大任务拆成多段时也不再独立。所以这里的数字用来比较量级和趋势，不用来预测某台机器的确切延迟。

### 1.3 算例 1：500 req/s 下混入 1% 的 50 ms 同步任务

示意参数：500 req/s，普通请求在循环上执行 1 ms（固定），1% 的请求同步执行 50 ms（比如一次大对象的序列化）。代入：

- $`E[S] = 0.99 \times 1 + 0.01 \times 50 = 1.49`$ ms，$`\rho = 0.5 \times 1.49 = 0.745`$；
- $`E[S^2] = 0.99 + 25 = 25.99`$ ms²；
- $`W_q = 0.5 \times 25.99 / (2 \times 0.255) \approx 25.48`$ ms。

对照组是同样 500 req/s、全部请求 1 ms：$`\rho = 0.5`$，$`W_q = 0.50`$ ms。平均排队变成原来的约 51 倍，而利用率只从 0.5 升到 0.745，CPU 监控上看不出异常。

均值之外还要看 P99。排队公式只给均值，所以用 Lindley 递推 $`W_{n+1} = \max(0,\ W_n + S_n - A_{n+1})`$ 做蒙特卡洛模拟[[14]](https://en.wikipedia.org/wiki/Lindley_equation)（100 万个请求，随机种子 6，只统计普通请求的响应时间，即排队加自身 1 ms）。结果如下：

| 1% 长任务的耗时 T | 利用率 ρ | 平均排队 Wq（公式） | 普通请求 P99（模拟） |
|---|---|---|---|
| 无长任务 | 0.50 | 0.5 ms | 4.3 ms |
| 10 ms | 0.545 | 1.1 ms | 11.8 ms |
| 20 ms | 0.595 | 3.1 ms | 30.8 ms |
| 50 ms | 0.745 | 25.5 ms | 160.6 ms |
| 80 ms | 0.895 | 154.7 ms | 666.5 ms |

![1% 的长任务越长，P99 涨得比均值快](assets/06-event-loop-async-gil/fig-02.svg)

T = 50 ms 时，P99 是无长任务时的 37 倍；换随机种子 1、2、3，P99 分别为 171.1 ms、161.7 ms、167.3 ms，量级稳定。T = 80 ms 时利用率接近 0.9，模拟结果对种子很敏感，四个种子给出 666.5 ms 到 882.3 ms，这本身说明系统已经接近不稳定区。

这张表给出的处置顺序是：先缩短 T，再降低 p，最后才是加实例。把 50 ms 的任务拆成 50 段 1 ms 并在段间让出循环，$`E[S]`$ 不变，$`E[S^2]`$ 从 25.99 降到约 1.49，排队回到对照组的量级（推断，依据是上面的公式，且假设拆分后各段之间穿插了其他请求）。Node.js 官方文档给出的两条路就是拆分（partitioning）和移出（offloading）到 Worker Pool，后者要接受线程池本身的排队[[2]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)，这一点是第 2 章的主题。

### 1.4 一次长停顿：1.3 s 的 JSON 解析会影响多少请求

第二类阻塞是偶发的单次长停顿。Node.js 官方文档举过一个例子：一个对象 `JSON.stringify` 后是 50MB 的字符串，序列化用 0.7 s，在这个字符串上 `indexOf` 用 0.03 s，再解析回来用 1.3 s[[2]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)。

沿用 1.3 节的参数（500 req/s，每个请求 1 ms，事件循环的处理能力 1000 req/s），用流体近似计算 `stall_backlog()`：

- 解析期间新请求只能排队，1.3 s 后积压 $`500 \times 1.3 = 650`$ 个；
- 解析结束后，循环每秒处理 1000 个、新到 500 个，净消化 500 个/s，650 个积压需要 1.3 s 清空；
- 从解析开始到恢复共约 2.6 s，期间到达约 1300 个请求都要排队，最早到的那批等了约 1.3 s。

![一次 1.3 s 解析，2.6 s 内的请求都受影响](assets/06-event-loop-async-gil/fig-03.svg)

利用率越高，消化越慢：同样的 1.3 s 停顿，如果平时利用率是 0.9，净消化只有每秒 100 个（推断，依据是同一流体近似）。调用方的超时如果短于 1.3 s，这批请求会被重试，重试又进入同一个积压队列，跨服务的重试放大见 [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)。正则表达式的灾难性回溯也属于这一类单次长停顿，机制与防护见 [RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md)；V8 回收造成的周期性卡顿见 [RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md) 第 3.2 节。

## 第 2 章 · 线程池藏在异步 API 后面：libuv 的 4 个线程与 asyncio 的默认执行器

把阻塞工作从事件循环移走，通常是移进一个小线程池。这个线程池往往由运行时隐式创建、被多种看似无关的 API 共用，而且很小。第 1 章的预算式在这里换成多服务台版本，结论变成：正常抖动下线程池很宽裕，一旦有一类调用长时间占住线程，同池的其他调用全部跟着排队。

### 2.1 哪些调用进了 libuv 线程池

libuv 文档写明，它的线程池用来执行全部文件系统操作以及 `getaddrinfo`、`getnameinfo` 请求，默认 4 个线程，可以用 `UV_THREADPOOL_SIZE` 环境变量调整，绝对上限 1024[[4]](https://docs.libuv.org/en/v1.x/threadpool.html)。Node.js 列出的 Worker Pool API 包括 `dns.lookup()` 与 `dns.lookupService()`，以及除 `FSWatcher` 和显式同步版本之外的全部 `fs` API。加密与压缩侧还包括 `crypto.pbkdf2()`、`scrypt()`、`randomBytes()`、`randomFill()`、`generateKeyPair()`，以及除显式同步版本外的全部 `zlib` API[[2]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)。

其中最容易被忽略的是 `dns.lookup()`。Node.js 的 dns 文档说明，它在 JavaScript 看来是异步的，实现上是在 libuv 线程池里同步调用 `getaddrinfo(3)`，多种网络 API 内部都会调用它解析主机名。`dns.resolve()` 系列函数总是走网络查询、不使用 libuv 线程池，但也不读取 `/etc/hosts` 这类 `dns.lookup()` 使用的配置[[3]](https://nodejs.org/api/dns.html)。所以一个发 HTTP 请求的服务，即使代码里一行 `fs` 都没写，也在和文件操作共用这 4 个线程。

Node.js 的 CLI 文档对后果的描述是：因为线程池大小固定，其中任何一个 API 耗时过长，线程池里其他看似无关的 API 都会变慢；缓解办法之一是把 `UV_THREADPOOL_SIZE` 设得大于 4（当前默认值），但在进程内用 `process.env.UV_THREADPOOL_SIZE` 设置不保证生效，因为线程池可能已经创建[[15]](https://nodejs.org/api/cli.html)。这个变量要在启动命令或容器环境里设置。

![fs、dns.lookup 与 crypto 共用 4 个线程](assets/06-event-loop-async-gil/fig-04.svg)

### 2.2 算例 3（上）：正常抖动下 4 个线程够不够

示意负载：`fs` 操作 1000 次/s，每次 2 ms；`dns.lookup()` 20 次/s，正常每次 20 ms，抖动时 50 ms 或 80 ms。用 M/M/c 近似（把混合后的平均服务时间当作指数分布，这是简化假设），提供负载 $`a = \lambda E[S]`$ 以 Erlang 计，排队概率用 Erlang C 公式[[16]](https://en.wikipedia.org/wiki/Erlang_%28unit%29)，平均排队 $`W_q = C(c,a)\,E[S]/(c-a)`$。`uv_pool_mmc()` 的结果：

| 线程数 c | DNS 每次耗时 | 提供负载 a | 利用率 | 需要排队的概率 | 平均排队 Wq |
|---|---|---|---|---|---|
| 4 | 20 ms | 2.4 | 0.600 | 0.287 | 0.42 ms |
| 4 | 50 ms | 3.0 | 0.750 | 0.509 | 1.50 ms |
| 4 | 80 ms | 3.6 | 0.900 | 0.788 | 6.95 ms |
| 8 | 80 ms | 3.6 | 0.450 | 0.035 | 0.03 ms |

DNS 从 20 ms 抖到 80 ms，每秒只有 20 次查询，却让 4 线程池的利用率从 0.6 升到 0.9，排队时间涨到约 17 倍。线程数加到 8 后，同样的抖动只带来 0.03 ms 的平均排队。正常 4 线程、DNS 20 ms 时，池子每秒最多能完成约 1700 个任务。

### 2.3 算例 3（下）：上游 DNS 不应答时线程池怎样被占满

抖动之外还有一种情形：解析器等不到应答。`resolv.conf(5)` 规定，解析器等待一个名字服务器应答的默认超时是 5 s，默认发送 2 次（attempts），而且一次解析 API 调用的总耗时不一定只等一个超时[[17]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)。所以上游 DNS 不应答时，每次 `dns.lookup()` 至少占住一个线程 5 s。

沿用 2.2 节的负载，`uv_pool_saturation()` 按先进先出、长期平均来算：

- 20 次/s 的查询，4 个线程在 0.2 s 内就全部被 DNS 占住；
- 到达流里 98.0% 是 `fs`，但按工作量计，平均每个任务要占线程 $`(1000 \times 2\ \text{ms} + 20 \times 5\ \text{s}) / 1020 \approx 100.0`$ ms；
- 4 个线程每秒只能完成 $`4 / 0.1 = 40`$ 个任务，每秒到达 1020 个，队列每秒增长 980 个；DNS 故障持续 30 s，积压约 29400 个任务。

![DNS 超时占住线程，池子每秒只完成 40 个](assets/06-event-loop-async-gil/fig-05.svg)

扩大线程池在这里不起决定作用：16 个线程每秒完成 160 个，64 个线程 640 个，都低于到达速率；要稳定需要约 102 个线程，几乎全部用来等超时。有效的做法是让 DNS 不占线程池，例如改用 `dns.resolve()` 系列或在应用里缓存解析结果，并把解析器超时调到与请求预算相称；客户端 DNS 缓存的 TTL 与刷新问题见 [RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md)。

还有一个观测上的困难：libuv 线程池没有现成的队列长度指标，事件循环的 Lag 在这种场景下可能完全正常，因为 JS 线程只是在等回调。症状表现为 `fs` 回调整体变慢、健康检查读文件超时、日志写入延迟，看上去像磁盘问题。

### 2.4 asyncio 的默认执行器与 Netty 的业务线程组

asyncio 有同样的结构。CPython 3.15.0 的 `loop.getaddrinfo()` 通过 `run_in_executor(None, ...)` 在默认执行器里执行[[12]](https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/base_events.py)，`asyncio.to_thread()` 也是 `run_in_executor(None, ...)`[[18]](https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/threads.py)，两者共用同一个 `ThreadPoolExecutor`。这个执行器的默认线程数自 3.8 起是 `min(32, os.cpu_count() + 4)`，3.13 改为 `min(32, (os.process_cpu_count() or 1) + 4)`，文档的解释是至少给 I/O 任务留 5 个线程[[19]](https://docs.python.org/3/library/concurrent.futures.html)。在 2 核容器里，如果 `process_cpu_count()` 返回 2，按上述公式推断默认执行器只有 6 个线程；该函数返回的是进程可用的 CPU 数，与容器 CPU 配额的关系见 RT-05。把耗时几秒的同步调用大量丢给 `to_thread()`，DNS 解析就会排在它们后面。

Netty 的 `ChannelPipeline` 文档给出了标准做法：添加业务处理器时传入一个 `EventExecutorGroup`（示例是 `new DefaultEventExecutorGroup(16)`），让耗时的业务逻辑在 I/O 线程之外执行，避免阻塞 I/O 线程。文档同时提醒，这样仍按每个 `ChannelHandlerContext` 串行处理以保证顺序，因此仍可能成为瓶颈；不需要顺序时可以考虑 `UnorderedThreadPoolEventExecutor`[[20]](https://netty.io/4.1/api/io/netty/channel/ChannelPipeline.html)。换成本篇的语言：同一个连接上的请求仍然共用一个执行者，第 1 章的预算式按连接适用。

## 第 3 章 · GIL：同一时刻只有一个线程执行 Python 字节码

GIL 是 CPython 默认构建里的全局解释器锁。它让多个线程共用一个执行者，因此第 1 章的预算式在这里同样成立，只是排队的单位从回调变成线程，阻塞时长的上限由切换间隔决定。

### 3.1 切换间隔：5 ms 与 drop request

Python 3.2 重写了 GIL，线程切换改由一个时间参数控制，可以用 `sys.setswitchinterval()` 调整，默认 5 ms[[5]](https://docs.python.org/3/whatsnew/3.2.html)。CPython 3.15.0 的 `ceval_gil.c` 里仍是 `DEFAULT_INTERVAL 5000`（微秒），注释写明：想拿 GIL 的线程先等待 `interval` 微秒，之后才设置 `gil_drop_request` 要求持有者释放[[21]](https://github.com/python/cpython/blob/v3.15.0/Python/ceval_gil.c)。`sys` 文档提醒，这个值是分配给并发 Python 线程的「时间片」的理想长度，实际可能更长，而且解释器没有自己的调度器，由操作系统决定哪个线程接着运行[[22]](https://docs.python.org/3/library/sys.html)。

由此可以读出两个数量：一个纯 Python 的 CPU 线程每次持有 GIL 最多大约 5 ms 才会被要求让出（C 扩展在长时间计算中不释放 GIL 时更长）；另一个线程从想要 GIL 到拿到 GIL，最多要等大约 5 ms 再加上操作系统的唤醒延迟。

### 3.2 护航效应：I/O 线程每次系统调用都要重新排队

I/O 线程的问题在于它频繁释放 GIL。bpo-7946 的分析是：I/O 线程执行 I/O 调用时总会释放 GIL，CPU 线程随即拿走；如果 I/O 调用立即完成（这很常见），I/O 线程从系统调用返回后马上停住，要等超时过程迫使 CPU 线程让出 GIL 才能继续[[6]](https://github.com/python/cpython/issues/52194)。

用预算式的语言：I/O 线程每次重新获取 GIL 都可能等一个切换间隔，处理一个请求需要 $`k`$ 次系统调用时，额外延迟的上界约为

$$
\Delta \le k \times 5\ \text{ms}
$$

一个请求做 10 次读写，上界就是 50 ms，而这个请求本身的 CPU 时间可能不到 1 ms。`gil_convoy()` 用 bpo-7946 的实验检查这个上界：客户端发 640 条 16384 B 的消息，共 10485760 字节，服务器每次 `recv(8192)`，至少需要 1280 次 `recv` 加 1280 次 `sendall`，约 2560 次重新获取。乘以 5 ms 得 12.8 s，实测是 12.34 s；这一上界按每次重新获取等满一个完整间隔推断，未计入 `recv` 返回不足 8192 字节的情形。

处置方向有三个：CPU 计算移到进程池或不持有 GIL 的扩展里；I/O 密集部分改用单线程 asyncio，避免与 CPU 线程混跑；或者确认 CPU 部分可以在 free-threaded 构建上运行（3.4 节）。调小 `sys.setswitchinterval()` 能缩短每次等待，代价是 CPU 线程被打断得更频繁，效果取决于负载，本篇没有找到可引用的公开量化数据。

### 3.3 CPU 线程：加线程不加吞吐

在 GIL 构建上，纯 Python 的 CPU 计算即使分给多个线程，同一时刻也只有一个在执行。`gil_cpu_threads()` 的示意算例：4 个线程各需 1 s CPU，墙钟时间约 4.0 s；在 free-threaded 构建上、核数足够且线程之间不争用共享对象时，理想情况约 1.1 s（按 3.14 文档单线程代价的上限 10% 计）[[7]](https://docs.python.org/3/whatsnew/3.14.html)，约 3.6 倍。这是上界，共享对象的内部锁和引用计数争用会让实际加速更低。

线上更常见的问题是混跑：一个 Web 进程里，几个线程处理请求，另一个线程做周期性的 CPU 计算（比如重建缓存或批量序列化）。按 3.2 节的上界，后者运行期间，所有请求线程的每次 I/O 都可能多等一个切换间隔，表现为周期性的全接口延迟上升，与后台任务的周期对齐。

### 3.4 free-threading 的现状：3.13 实验、3.14 正式支持、3.15 补齐稳定 ABI

PEP 703 提出给 CPython 增加 `--disable-gil` 构建配置[[23]](https://peps.python.org/pep-0703/)。各版本的状态：

- 3.13：实验性支持 free-threaded 模式，默认不启用，需要另一个可执行文件，通常叫 `python3.13t`[[24]](https://docs.python.org/3/whatsnew/3.13.html)；
- 3.14：按 PEP 779 进入第二阶段，free-threaded 构建正式支持但仍是可选的，单线程代价降到约 5%–10%，视平台与编译器而定；是否进入第三阶段（成为默认或唯一构建）尚未决定[[7]](https://docs.python.org/3/whatsnew/3.14.html)[[25]](https://peps.python.org/pep-0779/)；
- 3.15：2026 年 10 月 9 日发布，PEP 803 为 free-threaded 构建提供稳定 ABI（abi3t），C 扩展可以编译一次同时兼容 free-threaded 构建，但通常需要修改源码[[26]](https://docs.python.org/3.15/whatsnew/3.15.html)。

当前文档给出的单线程开销是：pyperformance 上平均约 1%（macOS aarch64）到 8%（x86-64 Linux）[[27]](https://docs.python.org/3/howto/free-threading-python.html)。运维上更要紧的是 GIL 可能被悄悄打开：free-threaded 构建可以用环境变量 `PYTHON_GIL` 或 `-X gil` 在运行时启用 GIL；导入一个没有声明支持 free threading 的 C 扩展时，GIL 也会自动启用并打印警告[[27]](https://docs.python.org/3/howto/free-threading-python.html)。确认方法是 `sys._is_gil_enabled()` 看运行中的进程是否真的关闭了 GIL，`sysconfig.get_config_var("Py_GIL_DISABLED")` 看构建本身是否支持[[27]](https://docs.python.org/3/howto/free-threading-python.html)。

![无 GIL 构建已正式支持，但仍是可选项](assets/06-event-loop-async-gil/fig-06.svg)

还有一条边界：free-threading 去掉的是多线程之间的串行化，单线程 asyncio 事件循环里的同步阻塞不受影响，第 1 章的预算式照样适用。

现场排查 GIL 护航、Node.js 事件循环卡顿与 libuv 线程池规模，可直接运行：

```bash
# Capture three Python thread dumps to spot GIL contention across threads
for i in 1 2 3; do py-spy dump --pid <pid> --nonblocking; sleep 1; done
# Profile a Node.js event loop and verify its effective libuv threadpool size
UV_THREADPOOL_SIZE=16 node --cpu-prof --cpu-prof-dir=/tmp/prof server.js
tr '\0' '\n' < /proc/<pid>/environ | grep '^UV_THREADPOOL_SIZE='
```

## 第 4 章 · 协程泄漏：不卡延迟，先吃内存

前三章的问题都是执行者被占住，症状是延迟。协程泄漏相反：泄漏的协程永久阻塞，不占执行者，延迟往往正常；它们占的是栈和栈上引用的堆对象，症状是 goroutine 数和 RSS 随请求量单调增长。

### 4.1 goroutine 为什么不会被回收

Go 官方博客《Pipelines and cancellation》的原话是：这是一种资源泄漏，goroutine 消耗内存和运行时资源，goroutine 栈上的堆引用让数据无法被回收；goroutine 不会被垃圾回收，只能自己退出[[8]](https://go.dev/blog/pipelines)。Uber 的论文对部分死锁给出同样的判断：卡住的 goroutine 的栈，以及经由栈可达的堆资源（包括它阻塞的那个 channel）都无法回收[[9]](https://arxiv.org/abs/2312.12002)。

一个 goroutine 至少占多少？Go 1.27.5 的 `runtime/stack.go` 里，Go 代码使用的最小栈 `stackMin` 是 2048 字节，新 goroutine 的起始栈大小 `startingStackSize` 在每次 GC 时按扫描到的栈的平均大小更新[[28]](https://github.com/golang/go/blob/go1.27.5/src/runtime/stack.go)。这是 Go 1.19 引入的行为，代价是低于平均的 goroutine 最多浪费 2 倍空间[[29]](https://go.dev/doc/go1.19)。所以一个泄漏的 goroutine 的实际占用取决于本服务的栈分布和它引用的对象，第 4.3 节的 4 KiB 是示意值。

数量级上，Uber 对约 20 万个生产进程的剖析显示，每个进程 goroutine 数的中位数约 2000，而 Java 程序的线程数约 256[[9]](https://arxiv.org/abs/2312.12002)。goroutine 数本身大不说明泄漏，要看它是否随请求数单调增长。

### 4.2 三种常见形态：提前返回、缺少取消、永不停止的 Ticker

第一种是无缓冲 channel 的发送方没人接收。Uber 统计的发送侧部分死锁里，57% 是接收方因为超时或错误提前返回，11% 是库的调用方没有创建或误用接收方[[9]](https://arxiv.org/abs/2312.12002)。典型的「超时泄漏」是：处理函数起一个 goroutine 往无缓冲 channel 发结果，自己在 `select` 里同时等结果和 `ctx.Done()`；上下文先被取消时处理函数返回，那个 goroutine 永远卡在发送上。论文给出的最简修复是把 channel 的容量设为 1，让发送无论有没有接收方都不阻塞[[9]](https://arxiv.org/abs/2312.12002)。

```go
func handler(ctx context.Context) error {
	ch := make(chan result, 1) // capacity 1: the sender never blocks
	go func() { ch <- slowCall() }()
	select {
	case r := <-ch:
		return use(r)
	case <-ctx.Done():
		return ctx.Err()
	}
}
```

第二种是没有取消信号。流水线的下游提前退出时，上游 goroutine 还在往 channel 里写；Go 博客给出的模式是传入一个 `done` channel，下游退出时关闭它，上游在每次发送时同时 `select` 它[[8]](https://go.dev/blog/pipelines)。现在的代码通常用 `context.Context` 承担同样的角色，规则相同：每个启动 goroutine 的地方，都要说清它在什么条件下退出。

第三种与 Timer 和 Ticker 有关，规则在 Go 1.23 变过。Go 1.23 起，不再被程序引用的 Timer 和 Ticker 即使没有调用 `Stop` 也可以立即被回收；更早的版本要等未停止的 Timer 触发后才回收，未停止的 Ticker 则从不回收。新行为只在主模块 `go.mod` 的 go 行不低于 1.23.0 时启用，`asynctimerchan=1` 可以退回旧的 channel 行为[[30]](https://go.dev/doc/go1.23)；Go 1.27 永久移除了 `asynctimerchan`，time 包创建的 channel 一律无缓冲[[31]](https://go.dev/doc/go1.27)。所以「忘了 Stop」本身在新版本里不再泄漏，泄漏的是那个 `for range ticker.C` 且没有退出条件的 goroutine，它一直引用着 Ticker。

其他语言有对应的形态。Kotlin 把 `GlobalScope` 标为 delicate API：它没有 Job，无法取消在其中启动的全部协程，也无法等待它们结束；文档举的例子是一个在 `GlobalScope` 里循环接收 channel 的协程，没人再往 channel 里发数据时，它永远不会恢复也不会取消，持有的 socket 也不会关闭[[32]](https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines/-global-scope/)。Python asyncio 的方向相反：事件循环只持有 Task 的弱引用，`create_task()` 的返回值不保存时，任务可能在执行中途消失[[33]](https://docs.python.org/3/library/asyncio-task.html)，结构化的写法是用 `TaskGroup` 让任务的生命周期跟随作用域。

### 4.3 算例 2：每请求漏一个 goroutine，多久写满 4 GiB

示意参数：1000 req/s，每个请求漏一个 goroutine，每个保留 4 KiB（栈加上它引用的对象），容器 limit 4 GiB。`goroutine_leak_ttl()` 计算：

$$
r = 1000 \times 4\ \text{KiB/s} = 4096000\ \text{B/s} = 3.90625\ \text{MiB/s}
$$

$$
t_{\text{full}} = \frac{4096\ \text{MiB}}{3.90625\ \text{MiB/s}} = 1048.576\ \text{s} \approx 17.5\ \text{min}
$$

这是从零开始的理论值，期间累计 1048576 个 goroutine。实际进程有基线内存，示意取 1 GiB：剩余 3072 MiB 在 786.4 s（约 13.1 min）后写满，此时累计 786432 个泄漏的 goroutine。80% 告警线是 3276.8 MiB，在第 576.7 s 触发，离 OOMKilled 只有 209.7 s。

![每请求漏 4 KiB，13.1 分钟后被杀](assets/06-event-loop-async-gil/fig-07.svg)

单个 goroutine 保留的内存越多，窗口越短：

| 每个泄漏保留 | 增长速率 | 从零写满 4 GiB | 基线 1 GiB 时到 OOM | 80% 告警到 OOM |
|---|---|---|---|---|
| 4 KiB | 3.91 MiB/s | 1048.6 s | 786.4 s | 209.7 s |
| 8 KiB | 7.81 MiB/s | 524.3 s | 393.2 s | 104.9 s |
| 64 KiB | 62.50 MiB/s | 65.5 s | 49.2 s | 13.1 s |

反过来，泄漏只发生在 1% 的请求上（10 次/s）时，到 OOM 要约 21.8 h。这正是泄漏难以被发现的原因：Uber 的论文指出，服务在快速开发周期里每隔几天就重新部署一次，泄漏被掩盖了；资源框架也可能自动扩容，用更多主机、CPU 和内存吸收它[[9]](https://arxiv.org/abs/2312.12002)。每日发布的服务，到 OOM 需要 20 多小时的泄漏在监控上只是一条锯齿。

泄漏的 goroutine 处于阻塞状态，不进运行队列，但 GC 仍要扫描它们的栈。Uber 公开的一个服务修复部分死锁后，平均 CPU 利用率从 12.29% 降到 10.36%，峰值从 26.8% 降到 17.7%[[9]](https://arxiv.org/abs/2312.12002)。CPU 的下降与内存的回落同时出现，说明泄漏的代价不止内存（推断，论文没有拆分 CPU 下降的来源）。

### 4.4 检测：测试里拦、生产里找

测试阶段用 Uber 的 `goleak`：在测试函数里 `defer goleak.VerifyNone(t)`，或在 `TestMain` 里 `goleak.VerifyTestMain(m)`，测试结束时仍有多余 goroutine 就失败；它与 `t.Parallel` 一起使用时无法区分是哪个测试泄漏的，并且只支持 Go 最近的两个小版本[[34]](https://github.com/uber-go/goleak)。Uber 在一年部署期里用它在存量代码中发现 857 个泄漏，并拦下约 260 个新泄漏[[9]](https://arxiv.org/abs/2312.12002)。

生产环境里，Go 1.26 以实验形式加入 `goroutineleak` profile（构建时设 `GOEXPERIMENT=goroutineleakprofile`），Go 1.27 正式可用，`net/http/pprof` 的端点是 `/debug/pprof/goroutineleak`[[35]](https://go.dev/doc/go1.26)[[31]](https://go.dev/doc/go1.27)。它的判定基于 GC 可达性：goroutine 阻塞在某个并发原语上，而这个原语从任何可运行的 goroutine 都不可达，就判为泄漏；反过来，阻塞在全局变量或可运行 goroutine 的局部变量可达的原语上时，它可能识别不出来[[35]](https://go.dev/doc/go1.26)。

没有这个 profile 时，退回到计数和分组：`runtime/metrics` 的 `/sched/goroutines:goroutines` 给出总数，`/debug/pprof/goroutine?debug=1` 按调用栈分组计数。完整指标清单见 [RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md) 第 4.3 节。Uber 的 LeakProf 用的就是后一种思路：同一源码位置阻塞的 goroutine 超过 1 万个才报告，这个阈值是从大值逐步调小、在真阳性比例保持较高时确定的[[9]](https://arxiv.org/abs/2312.12002)。

线上定位 Go 协程泄漏时，可依次抓取分组调用栈、pprof 排行与 `goroutineleak` 剖面：

```bash
# Fetch grouped goroutine stacks to find the top leaking call sites
curl -sS -m 15 'http://127.0.0.1:6060/debug/pprof/goroutine?debug=1' | head -n 40
go tool pprof -top 'http://127.0.0.1:6060/debug/pprof/goroutine'
# On Go 1.27+ (or 1.26 with GOEXPERIMENT=goroutineleakprofile), inspect unreachable blocked goroutines
curl -sS -m 15 'http://127.0.0.1:6060/debug/pprof/goroutineleak?debug=1' | head -n 40
```

## 第 5 章 · 典型故障与公开事故：磁盘 open() 卡住 NGINX 事件循环、生产服务的 goroutine 泄漏与新 GIL 的护航效应

全系列此前没有写过事件循环阻塞、GIL 或 goroutine 泄漏的完整案例。下面三起公开资料分别对应第 1、4、3 章的机制，第四个是示意场景，对应第 2 章。

![四个案例，阻塞都落在别人共用的执行者上](assets/06-event-loop-async-gil/fig-09.svg)

### 5.1 【公开事故】Cloudflare 2018：磁盘 open() 卡住 NGINX 事件循环，峰值 p99 TTFB 改善 6 倍

Cloudflare 博客 2018 年 7 月的文章记录了一次针对慢请求的优化。当时 Cloudflare 峰值每秒处理超过 1000 万个请求，分布在 151 个数据中心[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。

文章先讲机制：NGINX 同一时刻只运行一个事件处理函数；事件处理函数需要读磁盘时，会阻塞事件循环直到读完，后面的处理函数都被推迟。缓存盘都是 SSD，延迟通常是几十微秒，但同事的基准测试看到读延迟尖峰最高 1 秒；作者的表述是，不希望一次 1 秒的 I/O 挡住同一秒内收到的 1000 个其他请求[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。团队加了一个指标 `event_loop_blocked`，测量事件从就绪到被处理之间的阻塞时间，它的 p99 超过 TTFB 的 50%，而且这个指标只覆盖了大约一半的阻塞[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。

处置分三步。第一步，每台机器运行 15 个 worker 进程，一次慢 I/O 理论上最多挡住约 6% 的请求，但请求分布不均，最忙的 worker 承担了 11%；启用 `SO_REUSEPORT` 后峰值 p99 改善 33%[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。第二步，开启上游 NGINX 的 `aio threads` 把 `read()` 放进线程池，p99 反而略有上升，差异在误差范围内；原因之一是 90% 的缓存命中文件小于 60KB，读的次数少，而 `open()` 在最坏情况下要做 6 次目录查找，仍在事件循环上[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。第三步，把大部分 `open()` 也移进线程池：6 月 26 日先部署到 5 个最繁忙的数据中心，次日全球上线，整体峰值 p99 TTFB 改善为原来的 1/6；按每秒 800 万个请求累计，每天为用户节省 54 年的等待时间[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。文章也写明，首次缓存文件时的 `open(O_CREAT)` 和 `rename()` 仍会阻塞事件循环[[36]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)。

与本篇的对应：一次 1 s 的读挡住 1000 个请求，就是 1.4 节单次长停顿的算术；`SO_REUSEPORT` 降低了最忙 worker 的到达率，相当于降低预算式里的 $`\lambda`$；把 `read()` 移走而不移 `open()` 效果有限，说明要先测出到底是哪一个系统调用贡献了 $`p\,T^2`$。

### 5.2 【公开事故】Uber 2023：生产服务的 goroutine 泄漏，RSS 从 6 GiB 降到 650 MiB

Uber 的 Vlad Saioc 等人在 2023 年 12 月公开的论文里，报告了在约 7500 万行 Go 单仓、约 2500 个微服务上检测 goroutine 泄漏的经验[[9]](https://arxiv.org/abs/2312.12002)。

论文的图 1 是一个生产微服务修复一处部分死锁前后的 RSS：从 6 GiB 降到 650 MiB，约为 1/9.2；图 2 是一个生产微服务修复部分死锁前后的 CPU，平均利用率下降 16.5%，峰值下降 34%[[9]](https://arxiv.org/abs/2312.12002)。论文的表 V 列出 13 个服务修复后全服务的峰值内存，例如有 18 个实例的 S9 从 30 GB 降到 6.5 GB，单实例内存配额从 32 GB 调到 8 GB[[9]](https://arxiv.org/abs/2312.12002)。另一张图记录了一次新引入的泄漏：约 3 百万个 goroutine 阻塞在 channel 操作上，分布在 800 个实例里，一个代表性实例在同一源码位置最多有 1.6 万个；超过阈值后 LeakProf 报警，团队很快修复[[9]](https://arxiv.org/abs/2312.12002)。一年里 LeakProf 报告 33 个疑似缺陷，开发者确认 24 个，修复 21 个[[9]](https://arxiv.org/abs/2312.12002)。

论文归纳的三种模式里，提前返回有 4 例，超时泄漏有 5 例，NCast（多个发送方只接收一次）有 4 例[[9]](https://arxiv.org/abs/2312.12002)，前两种正是 4.2 节的第一种形态。论文对「为什么发现得晚」的解释是频繁重新部署和自动扩容[[9]](https://arxiv.org/abs/2312.12002)，与 4.3 节「1% 请求泄漏要 21.8 h 才 OOM」的算术一致。这项工作后来进入 Go 运行时：Go 1.26 发行说明把 `goroutineleak` profile 归功于 Uber 的 Vlad Saioc，理论基础是 Saioc 等人的论文[[35]](https://go.dev/doc/go1.26)。

### 5.3 【公开事件·审计报告】CPython bpo-7946（2010）：新 GIL 让回显服务器慢了 12 倍

David Beazley 在 2010 年 2 月 16 日提交 bpo-7946「Convoy effect with I/O bound threads and New GIL」，迁移到 GitHub 后编号为 #52194[[6]](https://github.com/python/cpython/issues/52194)。实验是一个回显服务器线程加一个空转的 CPU 线程，客户端发送 640 条 16384 B 的消息（共 10MB）并读回，在运行 OS X Snow Leopard 的双核 MacBook 上测得[[6]](https://github.com/python/cpython/issues/52194)：

- Python 2.6.4 用 1.064 s，Python 3.2 用 12.34 s，作者称性能相差 12 倍；
- 再加一个 CPU 线程，Python 2.6.4 降到 0.358 s，Python 3.2 升到 59.545 s；
- 关掉一个核只留单核，Python 3.2 用 0.120 s，作者称比双核快约 500 倍。

![同样一个 CPU 线程，新 GIL 让回显慢了 12 倍](assets/06-event-loop-async-gil/fig-08.svg)

作者给出的原因就是 3.2 节引用的那段：I/O 调用立即完成时，I/O 线程从系统调用返回后要等超时过程才能拿回 GIL[[6]](https://github.com/python/cpython/issues/52194)。单核反而快，是因为单核上两个线程本来就不能并行，CPU 线程释放 GIL 后 I/O 线程更容易被立即调度（推断，原帖没有展开这一点）。这个议题在 2021 年 1 月 2 日以 wont fix 关闭[[6]](https://github.com/python/cpython/issues/52194)，切换间隔的机制沿用至今：3.15.0 源码里默认间隔仍是 5000 微秒[[21]](https://github.com/python/cpython/blob/v3.15.0/Python/ceval_gil.c)。

对线上服务的含义：在 GIL 构建上，把 I/O 线程与 CPU 线程放进同一个进程时，按 3.2 节的上界估算每个请求的系统调用次数乘以 5 ms，超过延迟预算就把 CPU 部分拆到进程池或单独的服务里。

### 5.4 【示意】Node.js 网关：上游 DNS 不应答，健康检查读文件超时

以下为按机制构造的示意场景，数字为算例。

一个 Node.js 网关运行在容器里，没有设置 `UV_THREADPOOL_SIZE`，线程池为默认的 4 个线程。它每秒发起约 20 次需要解析主机名的出站连接（走默认的 `dns.lookup()`），同时每秒有约 1000 次 `fs` 操作：异步写访问日志和读本地模板缓存，每次约 2 ms。就绪探针的处理函数会读一个本地状态文件，超时 1 s。

某天集群里一个 DNS 服务实例停止应答，部分解析请求等满 5 s 超时。按 2.3 节的算术，4 个线程在约 0.2 s 内全部被 `getaddrinfo` 占住，线程池每秒只能完成约 40 个任务，队列每秒增长约 980 个，30 s 后积压约 29400 个任务。就绪探针读状态文件的那次 `fs` 调用排在队尾，超过 1 s，网关被摘流；与此同时事件循环的 Lag 指标正常，CPU 利用率反而下降，值班人员先去查了磁盘。

用第 2 章的方法复盘：`fs` 回调延迟与 DNS 故障时间对齐，事件循环 Lag 正常，说明卡住的是线程池。修复分三步。第一步，出站连接改用缓存的解析结果，缓存未命中时用 `dns.resolve()` 系列（不进线程池，但不读 `/etc/hosts`，上线前要核对依赖 hosts 的地址）。第二步，在容器环境里设置 `UV_THREADPOOL_SIZE=16`，吸收正常的 DNS 抖动；2.2 节算过，80 ms 抖动下 8 个线程的平均排队已降到 0.03 ms。第三步，就绪探针不读文件，改为返回内存中的状态。

## 第 6 章 · Runbook：事件循环、线程池、GIL 与协程泄漏

- [ ] **事件循环 Lag**：在 Node.js 里启用 `const h = require('perf_hooks').monitorEventLoopDelay({ resolution: 10 }); h.enable();`，定期输出 `h.percentile(99) / 1e6`（毫秒）。P99 超过 50 ms（示意阈值）时用 `node --cpu-prof` 采样，找出同步执行时间最长的函数。
- [ ] **ELU 与 Lag 对照**：`performance.eventLoopUtilization()` 取两次差值；ELU 低于 0.7 而 Lag 的 P99 高，说明是少数长任务（预算式里的 $`p\,T^2`$），优先拆分或移出；ELU 高于 0.9（示意阈值）且 Lag 普遍高，则是容量不足，加实例。
- [ ] **asyncio 慢回调**：设置 `PYTHONASYNCIODEBUG=1` 或 `loop.set_debug(True)`，并将 `loop.slow_callback_duration` 设为 0.05。日志里出现 `Executing ... took` 时，把对应代码移到 `asyncio.to_thread()` 或进程池，CPU 密集任务优先用进程池。
- [ ] **预算式复算**：用 `python3 calc/06.py` 的 `pk_mixed_blocking()` 代入实测的请求速率、长任务比例 p 与耗时 T；算出的 Wq 超过 P99 预算的 10%（示意阈值）时，先缩短 T，再降低 p。
- [ ] **线程池大小**：`tr '\0' '\n' < /proc/<pid>/environ | grep UV_THREADPOOL_SIZE`；没有输出即为默认 4；进程同时做大量 `fs`、`crypto`、`zlib` 或出站连接时，在启动环境里设为 16（示意值），不要在代码里改 `process.env`。
- [ ] **DNS 是否占线程池**：在容器内执行 `time getent ahosts <上游主机名>`，或在代码里给 `dns.lookup()` 计时。单次超过 1 s 或与 `fs` 变慢时间对齐时，改用缓存加 `dns.resolve()`，并用 `python3 calc/06.py` 的 `uv_pool_saturation()` 估算故障期间的积压。
- [ ] **解析器超时**：`cat /etc/resolv.conf`；没有 `options timeout:` 与 `attempts:` 时按默认 5 s、2 次计算最坏等待；最坏等待超过请求超时，则在 Pod 的 `dnsConfig.options` 里调小（示意：`timeout:1`、`attempts:2`）。
- [ ] **asyncio 默认执行器**：3.13 及以上用 `python3 -c "import os; print(min(32, (os.process_cpu_count() or 1) + 4))"` 确认线程数。`to_thread()` 的并发量接近该值时，为长任务单独建 `ThreadPoolExecutor`，避免与 `getaddrinfo()` 共用。
- [ ] **GIL 争用**：`py-spy dump --pid <pid>` 连续抓 3 次；多数线程停在等 GIL 的位置、只有一个线程在执行 Python 代码，且 I/O 接口延迟与某个后台 CPU 线程的周期对齐，则把 CPU 部分移到进程池；按 3.2 节用「系统调用次数 × 5 ms」估算上界。
- [ ] **free-threaded 构建是否真的无 GIL**：执行 `python3 -c "import sys, sysconfig; print(sysconfig.get_config_var('Py_GIL_DISABLED'), sys._is_gil_enabled())"`。输出 `1 True` 说明构建支持但 GIL 被打开，检查 `PYTHON_GIL`、`-X gil` 与启动日志里关于扩展模块重新启用 GIL 的警告。
- [ ] **goroutine 计数**：`curl -s -m 20 localhost:6060/debug/pprof/goroutine?debug=1 | head -n 30`；总数随请求量单调增长、某一调用栈的计数持续增加，则该位置是泄漏候选；同一位置超过 1 万个（LeakProf 的阈值）优先处理。
- [ ] **goroutineleak profile**：Go 1.27 及以上运行 `go tool pprof http://localhost:6060/debug/pprof/goroutineleak`，Go 1.26 需以 `GOEXPERIMENT=goroutineleakprofile` 构建。有输出即为确定泄漏，按 4.2 节的三种形态修复；为空也不排除阻塞在全局变量可达原语上的泄漏。
- [ ] **到 OOM 的时间**：用 `python3 calc/06.py` 的 `goroutine_leak_ttl()` 代入 RSS 增长速率与 limit；算出的时间短于两次发布间隔，则不能依赖发布掩盖，当天修复；同时在测试里加 `goleak.VerifyTestMain(m)` 防止回归。

## 延伸阅读

- 本书上一篇：[RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md)，OS 线程池的排队、舱壁与 CPU 配额。
- 本书下一篇：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md)，锁上的护航与饥饿，与 GIL 的护航效应同源。
- 本书：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)，线程池积压之后的内存与背压。
- 本书：[RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)，GMP 调度、异步抢占与 runtime/metrics。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，泄漏与死锁的线上取证。
- [CTL-06｜过载与准入｜弃载：自适应 LIFO 与 CoDel、优先级与按成本弃载、弃载点选在哪一层](https://zyaochen.github.io/sre-control/06-load-shedding/)：事件循环积压时按排队时间弃载。
- [CTL-05｜过载与准入｜自适应并发限制：AIMD、Vegas、Gradient 算法、最小 RTT 估计与并发上限漂移](https://zyaochen.github.io/sre-control/05-adaptive-concurrency/)：用延迟信号限制进入单执行者的并发。
- [SYS-02｜内核｜进程线程与调度器：CFS 到 EEVDF、负载计算、抢占毛刺与 D 状态进程](https://zyaochen.github.io/sre-system/02-process-scheduler/)：GIL 交接时线程唤醒的内核侧延迟。
- [NET-04｜基础｜UDP、QUIC 与应用层握手：DNS 全链路、TLS 1.3 与 HTTP/3](https://zyaochen.github.io/sre-network/04-udp-quic-dns-tls/)：DNS 解析链路与超时。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：持续剖析找出事件循环上的长任务。

## 参考文献

[1] Wikipedia. Pollaczek–Khinchine formula (2026) [https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula](https://en.wikipedia.org/wiki/Pollaczek%E2%80%93Khinchine_formula)

[2] OpenJS Foundation. Don't Block the Event Loop (or the Worker Pool), Node.js Learn (2026) [https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)

[3] OpenJS Foundation. DNS: Implementation considerations, Node.js documentation (2026) [https://nodejs.org/api/dns.html](https://nodejs.org/api/dns.html)

[4] libuv project. Thread pool work scheduling, libuv v1.x documentation (2026) [https://docs.libuv.org/en/v1.x/threadpool.html](https://docs.libuv.org/en/v1.x/threadpool.html)

[5] Python Software Foundation. What's New In Python 3.2 (2011) [https://docs.python.org/3/whatsnew/3.2.html](https://docs.python.org/3/whatsnew/3.2.html)

[6] David Beazley. Convoy effect with I/O bound threads and New GIL, CPython issue #52194 (bpo-7946) (2010) [https://github.com/python/cpython/issues/52194](https://github.com/python/cpython/issues/52194)

[7] Python Software Foundation. What's new in Python 3.14 (2025) [https://docs.python.org/3/whatsnew/3.14.html](https://docs.python.org/3/whatsnew/3.14.html)

[8] Sameer Ajmani. Go Concurrency Patterns: Pipelines and cancellation, The Go Blog (2014) [https://go.dev/blog/pipelines](https://go.dev/blog/pipelines)

[9] Georgian-Vlad Saioc, Dmitriy Shirchenko, Milind Chabbi. Unveiling and Vanquishing Goroutine Leaks in Enterprise Microservices: A Dynamic Analysis Approach, arXiv:2312.12002 (CGO 2024) (2023) [https://arxiv.org/abs/2312.12002](https://arxiv.org/abs/2312.12002)

[10] OpenJS Foundation. Performance measurement APIs (perf_hooks), Node.js v26 documentation (2026) [https://nodejs.org/api/perf_hooks.html](https://nodejs.org/api/perf_hooks.html)

[11] Python Software Foundation. Developing with asyncio, Python 3 documentation (2026) [https://docs.python.org/3/library/asyncio-dev.html](https://docs.python.org/3/library/asyncio-dev.html)

[12] Python Software Foundation. Lib/asyncio/base_events.py, CPython v3.15.0 (2026) [https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/base_events.py](https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/base_events.py)

[13] The Netty Project. Interface EventLoop, Netty 4.1 API (2026) [https://netty.io/4.1/api/io/netty/channel/EventLoop.html](https://netty.io/4.1/api/io/netty/channel/EventLoop.html)

[14] Wikipedia. Lindley equation (2026) [https://en.wikipedia.org/wiki/Lindley_equation](https://en.wikipedia.org/wiki/Lindley_equation)

[15] OpenJS Foundation. Command-line API: UV_THREADPOOL_SIZE, Node.js documentation (2026) [https://nodejs.org/api/cli.html](https://nodejs.org/api/cli.html)

[16] Wikipedia. Erlang (unit) (2026) [https://en.wikipedia.org/wiki/Erlang_%28unit%29](https://en.wikipedia.org/wiki/Erlang_%28unit%29)

[17] Michael Kerrisk (maintainer). resolv.conf(5), Linux manual page (2026) [https://man7.org/linux/man-pages/man5/resolv.conf.5.html](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)

[18] Python Software Foundation. Lib/asyncio/threads.py, CPython v3.15.0 (2026) [https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/threads.py](https://github.com/python/cpython/blob/v3.15.0/Lib/asyncio/threads.py)

[19] Python Software Foundation. concurrent.futures — Launching parallel tasks, Python 3 documentation (2026) [https://docs.python.org/3/library/concurrent.futures.html](https://docs.python.org/3/library/concurrent.futures.html)

[20] The Netty Project. Interface ChannelPipeline, Netty 4.1 API (2026) [https://netty.io/4.1/api/io/netty/channel/ChannelPipeline.html](https://netty.io/4.1/api/io/netty/channel/ChannelPipeline.html)

[21] Python Software Foundation. Python/ceval_gil.c, CPython v3.15.0 (2026) [https://github.com/python/cpython/blob/v3.15.0/Python/ceval_gil.c](https://github.com/python/cpython/blob/v3.15.0/Python/ceval_gil.c)

[22] Python Software Foundation. sys — System-specific parameters and functions, Python 3 documentation (2026) [https://docs.python.org/3/library/sys.html](https://docs.python.org/3/library/sys.html)

[23] Sam Gross. PEP 703 – Making the Global Interpreter Lock Optional in CPython (2023) [https://peps.python.org/pep-0703/](https://peps.python.org/pep-0703/)

[24] Python Software Foundation. What's New In Python 3.13 (2024) [https://docs.python.org/3/whatsnew/3.13.html](https://docs.python.org/3/whatsnew/3.13.html)

[25] Thomas Wouters, Matt Page, Sam Gross. PEP 779 – Criteria for supported status for free-threaded Python (2025) [https://peps.python.org/pep-0779/](https://peps.python.org/pep-0779/)

[26] Python Software Foundation. What's new in Python 3.15 (2026) [https://docs.python.org/3.15/whatsnew/3.15.html](https://docs.python.org/3.15/whatsnew/3.15.html)

[27] Python Software Foundation. Python support for free threading, Python HOWTOs (2026) [https://docs.python.org/3/howto/free-threading-python.html](https://docs.python.org/3/howto/free-threading-python.html)

[28] The Go Authors. src/runtime/stack.go, Go go1.27.5 (2026) [https://github.com/golang/go/blob/go1.27.5/src/runtime/stack.go](https://github.com/golang/go/blob/go1.27.5/src/runtime/stack.go)

[29] The Go Authors. Go 1.19 Release Notes (2022) [https://go.dev/doc/go1.19](https://go.dev/doc/go1.19)

[30] The Go Authors. Go 1.23 Release Notes (2024) [https://go.dev/doc/go1.23](https://go.dev/doc/go1.23)

[31] The Go Authors. Go 1.27 Release Notes (2026) [https://go.dev/doc/go1.27](https://go.dev/doc/go1.27)

[32] JetBrains. GlobalScope, kotlinx.coroutines API reference (2026) [https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines/-global-scope/](https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines/-global-scope/)

[33] Python Software Foundation. Coroutines and Tasks, Python 3 documentation (2026) [https://docs.python.org/3/library/asyncio-task.html](https://docs.python.org/3/library/asyncio-task.html)

[34] Uber Technologies. goleak: Goroutine leak detector (2026) [https://github.com/uber-go/goleak](https://github.com/uber-go/goleak)

[35] The Go Authors. Go 1.26 Release Notes (2026) [https://go.dev/doc/go1.26](https://go.dev/doc/go1.26)

[36] Ka-Hing Cheung. How we scaled nginx and saved the world 54 years every day, The Cloudflare Blog (2018) [https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)

---

上一篇：[RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md) · [目录](./README.md) · 下一篇：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md)
