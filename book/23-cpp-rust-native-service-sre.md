# RT-23｜并发与过载｜原生编译服务（C++/Rust）线上排障：Tokio 执行器饥饿、内存踩踏与 Core Dump 工程

> 摆脱垃圾回收停顿后，原生编译服务把风险转移到四条更隐蔽的故障线上：Tokio 工作窃取执行器的同步阻塞与 `spawn_blocking` 池膨胀、C++ 堆越界与 UAF 导致的延迟崩溃、异常栈展开路径上的 `dl_iterate_phdr` 全局互斥锁争用，以及大内存进程崩溃时的 Core Dump 写盘冻结与本地盘打满。
> 本篇承接原生内存分配器（[RT-04](./04-native-allocators-offheap.md)）、线程池与工作窃取（[RT-05](./05-thread-pools-bulkheads.md)）、事件循环阻塞传染（[RT-06](./06-event-loop-async-gil.md)）、锁争用退化（[RT-07](./07-lock-contention-false-sharing.md)）与在线剖析（[RT-19](./19-online-leak-deadlock-profiling.md)），把 C++/Rust 线上排障收束进四组可复算算术（`python3 calc/23.py`）与 12 项值班清单。公开资料核对于 2026 年 12 月。

## 核心结论

- **Tokio 怕的不是高并发，而是少数 Worker 被同步代码钉死**：Tokio 多线程运行时默认启动与 CPU 核数相等的 Worker，协作抢占预算 `coop` 默认 128 次资源轮询[[2]](https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html)[[4]](https://tokio.rs/blog/2020-04-preemption)，但只对异步叶子资源生效，对同步 CPU 或阻塞系统调用完全失效[[1]](https://ryhl.io/blog/async-what-is-blocking/)。16 核示意算例（10,000 req/s、异步 1.0 ms）中，5 个 Worker 被占住即可令 P99 排队从 0.291 ms 升至 4.223 ms（14.51×），占住 6 核即失稳；`spawn_blocking` 默认上限 512 线程且无队列背压，满载时在 4 GiB 容器里多吃 2,176 MiB RSS，越限 280 MiB 触发 OOMKilled。
- **C++ 堆踩踏让污染点与崩溃点相距数百万条指令，异常热路径会被一把全局锁串行化**：无边界检查的原生堆上，请求 A 越界写或 UAF 改坏空闲链表后仍可返回 200 OK，毫秒级之后由无辜请求 B 触发 `SIGSEGV`；并发错误路径上，传统栈展开通过 `dl_iterate_phdr` 获取全局互斥锁[[10]](https://man7.org/linux/man-pages/man3/dl_iterate_phdr.3.html)[[11]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2544r0.html)。64 核示意算例里，异常率升至 7.75% 时整机吞吐即从 640,000 req/s 腰斩至 320,000 req/s，全错风暴下跌至 46,043 req/s（13.90× 崩塌），改用 `std::expected` 返回错误全程稳在 636,816 req/s 以上。
- **64 GiB 进程写完整 Core Dump 会把单实例崩溃放大成整节点瘫痪**：内核执行 `do_coredump` 期间进程冻在不可中断 `D` 状态，内存与端口均不释放[[14]](https://man7.org/linux/man-pages/man5/core.5.html)。64 GiB 匿名 RSS、800 MiB/s 本地盘、200 GiB 余量示意算例里，原始完整 Core 单次冻结 81.920 s、连崩 3 次打满磁盘，毒丸风暴命中 30 台节点时 30 台全部触发 `DiskPressure`；单核 zstd 压缩把冻结拉长到 262.144 s；切至 16 MiB Minidump + `debuginfod` 离线符号还原后，写盘缩至 0.020 s，体积与耗时双双缩小 4,096 倍。
- **Sanitizer 应按固定容量隔离进影子池，而非按流量直扩**：200 节点生产集群（8 vCPU / 16 GiB）示意模型里，全集群开 ASan 让综合成本暴涨 120.0%；把 2% 影子流量按 CPU 倍率直扩给 32 台 TSan 节点会因工作集内存不缩水多吞 96.0% 全集群内存；固定 5 节点混合影子池（2 ASan + 2 TSan + 1 MSan）仅增 2.5% CPU、10.0% 内存、4.0% 综合成本，日检 712.8 万次真实请求。
- **Rust 所有权消除了多数内存安全崩溃，但未消除四类残余风险**：Safe Rust 编译期拦住 UAF、越界与数据竞争[[25]](https://doc.rust-lang.org/reference/behavior-considered-undefined.html)，但 Tokio 阻塞饥饿、`Arc` 循环引用与无界 channel 逻辑泄漏[[26]](https://doc.rust-lang.org/nomicon/leaking.html)、`unsafe`/FFI 边界踩踏及 `panic=abort` 级联重启仍需严格设防。

本篇落在全书「并发与过载」阶段，专门拆解没有 GC 托管对象图的 C++ 与 Rust 原生编译服务，与 RT-04（原生分配器）、RT-05/06（线程池与事件循环）和 RT-19（在线剖析）衔接。

![无 GC 原生服务把停顿换成了四类更隐蔽的失效](assets/23-cpp-rust-native-service-sre/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制与定量模型 | 首选工具 |
|---|---|---|---|
| 第 1 章 | Tokio 为什么 CPU 不满却全接口超时或 OOMKilled | 256 槽队列、LIFO 槽、`coop` 128、`spawn_blocking` 512 上限（Model 1） | `tokio-console`、`RuntimeMetrics`、`calc/23.py` |
| 第 2 章 | C++ 崩溃栈为何指向无辜代码，高错误率下为何吞吐暴跌 | UAF/越界延迟崩塌、Dual ABI、静态初始化、`dl_iterate_phdr` 锁（Model 2） | `perf`、`nm`/`ldd`、`std::expected` |
| 第 3 章 | 64 GiB 进程怎么安全取证，线上如何低成本跑 ASan/TSan | `coredump_filter`、Minidump、Split DWARF/`debuginfod`、影子池（Model 3 & 4） | `coredumpctl`、`gdb`/`eu-stack`、`perf --call-graph fp` |
| 第 4 章 | 迁到 Rust 后哪些线上故障还会照样发生 | Safe Rust vs `unsafe`/FFI、`Arc` 环、无界 channel、`panic=abort` | `Miri`、`clippy`、jemalloc 剖析 |
| 第 5 章 | 业界公开实践与排障场景踩过哪些真实坑 | Discord Go→Rust、Cloudflare Pingora、ScyllaDB 异常改造与示意推演 | 公开复盘与本篇复算 |
| 第 6 章 | 值班接到告警时按什么顺序动手 | 12 项线上排障、取证与门禁检查清单 | 命令行清单 |

## 第 1 章 · Rust Tokio 执行器：工作窃取饥饿、协作抢占与阻塞池爆炸

异步 Rust 的执行模型是协作式的：操作系统只调度 Tokio 创建的有限个 OS 线程，运行在其上的海量 `Future` 能否公平推进，取决于每次 `poll()` 是否在微秒级交回控制权。一旦少数同步调用霸占工作线程，服务就会呈现「CPU 不高、下游全绿、全接口 P99 突然拉爆」的异步饥饿症状。

### 1.1 调度器结构：256 槽本地队列、LIFO 槽与 coop 128 预算

Tokio `multi_thread` 运行时默认按逻辑 CPU 核数启动 $`M`$ 个 Worker。每个 Worker 维护三个任务源：256 槽无锁本地环形队列、单槽 LIFO（后进先出）快路径槽，以及所有 Worker 共享的全局注入队列[[3]](https://tokio.rs/blog/2019-10-scheduler)。任务 A 唤醒任务 B 时，B 优先落入当前 Worker 的 LIFO 槽以复用 CPU 缓存；本地队列满时迁出一半到全局队列；空闲 Worker 定期轮询全局队列并随机从繁忙 Worker 窃取半数本地任务[[3]](https://tokio.rs/blog/2019-10-scheduler)。

为防止某任务持续轮询永远就绪的异步流而饿死同线程其他任务，Tokio 引入协作预算 `tokio::task::coop`：每次任务进入调度周期获得 128 点初始预算，每次成功消费 Tokio 异步叶子资源（socket、channel、mutex、semaphore、timer）扣减 1 点，归零后强制返回 `Poll::Pending` 让出线程[[4]](https://tokio.rs/blog/2020-04-preemption)。

线上最高发的误区在于：`coop` 只在触及 Tokio 异步叶子资源时扣减，对纯 CPU 计算（大 JSON 解析、压缩、复杂正则、PBKDF2/Argon2 哈希）和同步系统调用（`std::fs`、阻塞 DNS）完全无效。Alice Ryhl 的阻塞指南指出，异步上下文里两次 `.await` 间连续执行超过 10–100 微秒即需警惕，毫秒级同步代码绝不能留在异步 Worker 上[[1]](https://ryhl.io/blog/async-what-is-blocking/)。另一类死锁来自把同步锁 `std::sync::Mutex` 或开启 `send_guard` 的 `parking_lot::Mutex` 跨越 `.await` 持有：当持锁任务挂起等待异步事件、而负责唤醒该事件的任务恰在同一池子里争抢同一把同步锁时，阻塞迅速占满全部 Worker，进程吞吐与 CPU 同时归零。

### 1.2 定量模型 1：M 核工作窃取池的异步饥饿算术

与 RT-06 的单线程事件循环不同，Tokio 的 $`M`$ 个 Worker 可通过窃取分摊待执行任务，但被同步阻塞钉死的 $`k`$ 个 OS 线程在阻塞窗口内退出服务台集合，等效并发度从 $`M`$ 跌至 $`M_{\mathrm{eff}} = M - k`$。

设泊松到达率 $`\lambda`$，正常异步请求累计 CPU 耗时均值 $`s_{\mathrm{async}}`$，单 Worker 处理率 $`\mu_1 = 1 / s_{\mathrm{async}}`$，供给话务量 $`a = \lambda / \mu_1`$ Erlang[[7]](https://en.wikipedia.org/wiki/Erlang_%28unit%29)。当 $`M_{\mathrm{eff}} > a`$ 时，等效利用率 $`\rho(k) = a / (M - k)`$；由 M/M/c Erlang-C 公式得排队概率 $`C(M_{\mathrm{eff}}, a)`$，平均排队 $`W_q`$ 与精确 99 分位排队 $`W_{q,\mathrm{P99}}`$ 为：

$$
W_q = \frac{C(M_{\mathrm{eff}}, a)\, s_{\mathrm{async}}}{M_{\mathrm{eff}} - a}, \qquad
W_{q,\mathrm{P99}} = \frac{\ln\!\bigl(C(M_{\mathrm{eff}}, a) / 0.01\bigr)}{(M_{\mathrm{eff}} - a)\, \mu_1}
\quad \bigl(C(M_{\mathrm{eff}}, a) > 0.01\bigr)
$$

当 $`k \ge M - \lceil a \rceil`$（$`M_{\mathrm{eff}} \le a`$）时，有效容量跌破到达率，队列按 $`\lambda - (M - k)\mu_1`$ 发散。代入 `calc/23.py` 示意参数（$`M = 16`$ 核、$`\lambda = 10{,}000`$ req/s、$`s_{\mathrm{async}} = 1.0`$ ms，基线容量 16,000 req/s、$`a = 10.0`$ Erlang、利用率 62.5%）：

| 被阻塞核数 $`k`$ | 有效核数 $`M_{\mathrm{eff}}`$ | 有效容量（req/s） | 利用率 $`\rho`$ | $`P(\mathrm{wait})`$ | 平均排队 $`W_q`$ | P99 排队 $`W_{q,\mathrm{P99}}`$ | 较基线倍数 |
|---|---|---|---|---|---|---|---|
| 0（基线） | 16 | 16,000 | 0.625 | 0.0573 | 0.010 ms | 0.291 ms | 1.00× |
| 1 | 15 | 15,000 | 0.667 | 0.1020 | 0.020 ms | 0.465 ms | 1.60× |
| 2 | 14 | 14,000 | 0.714 | 0.1741 | 0.044 ms | 0.714 ms | 2.45× |
| 3 | 13 | 13,000 | 0.769 | 0.2853 | 0.095 ms | 1.117 ms | 3.84× |
| 4 | 12 | 12,000 | 0.833 | 0.4494 | 0.225 ms | 1.903 ms | 6.54× |
| 5 | 11 | 11,000 | 0.909 | 0.6821 | 0.682 ms | 4.223 ms | 14.51× |
| 6（临界） | 10 | 10,000 | 1.000 | 1.0000 | 发散 | 发散 | 失稳 |
| 8（过载） | 8 | 8,000 | 1.250 | 1.0000 | 发散 | 10 s 积压 20,000 任务 | 积压雪崩 |

![16 核 Tokio 被阻塞占掉 5 核时，P99 排队暴涨 14.5 倍](assets/23-cpp-rust-native-service-sre/fig-02.svg)

5 个 Worker 卡在同步 I/O 时整机 CPU 仅约 62%–68%，远未触发 CPU 告警，但全接口 P99 排队已放大 14.51 倍；再多卡 1 核即彻底失稳。注意模型边界：现实中 256 槽本地队列与 LIFO 槽存在任务黏滞，若阻塞落在持有 epoll 驱动权的 Worker 上，网络事件就绪通知本身还会叠加额外停滞，真实尾延迟往往高于解析下界。

### 1.3 spawn_blocking 池膨胀与容器 OOM 算术

把阻塞操作简单丢进 `tokio::task::spawn_blocking` 常会引出第二类事故。`Builder::max_blocking_threads` 默认上限为 512 线程（不含异步 Worker），`tokio::fs` 与标准库 DNS 解析均共用该池；满 512 线程后新任务仍无界入队、不施加背压[[2]](https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html)。Linux 上 Rust/Tokio 默认线程栈虚拟保留 2 MiB，叠加每线程实际触碰的栈脏页、TLS 缓冲及原生分配器线程缓存（见 [RT-04](./04-native-allocators-offheap.md)），512 线程足以冲爆中小规格容器。

按 `calc/23.py` 示意预算：4,096 MiB（4 GiB）容器内，服务稳态基础 RSS 2,200 MiB，每条阻塞线程触碰 0.25 MiB 栈页 + 4.0 MiB TLS 与分配器私有缓存（合计 4.25 MiB RSS）：

| `max_blocking_threads` 配置 | 线程栈 VSZ | 额外 RSS | 总 RSS | 占 4 GiB 限额 | 容器状态 |
|---|---|---|---|---|---|
| 默认 512 线程 | 1,024 MiB | +2,176 MiB | 4,376 MiB | 106.8% | OOMKilled（超限 +280 MiB） |
| 收紧至 128 线程 | 256 MiB | +544 MiB | 2,744 MiB | 67.0% | 安全（余量 1,352 MiB） |
| 收紧至 64 线程 | 128 MiB | +272 MiB | 2,472 MiB | 60.4% | 安全（余量 1,624 MiB） |

![Tokio 工作窃取与阻塞池失控把 4 GiB 容器推过限额](assets/23-cpp-rust-native-service-sre/fig-03.svg)

工程治理分三步：第一，纯 CPU 密集计算迁移到独立固定核数的 `rayon` 池并通过 `oneshot` 回传，不占用 `spawn_blocking`；第二，显式将 `max_blocking_threads` 收紧至 32–64 并前置 `tokio::sync::Semaphore::try_acquire` 施加有界背压；第三，长循环异步逻辑主动插入 `tokio::task::coop::consume_budget().await` 配合让出。

### 1.4 观测 Tokio：RuntimeMetrics 与 tokio-console

生产集群应常驻采集 `Handle::current().metrics()` 暴露的稳定 `RuntimeMetrics`[[5]](https://docs.rs/tokio/latest/tokio/runtime/struct.RuntimeMetrics.html)：用 `worker_total_busy_duration(i)` 对比各核均衡度，用 `global_queue_depth()` 捕获全局注入队列滞留，用 `num_alive_tasks()` 识别悬空任务泄漏。若需更细粒度的每核本地队列与阻塞池水位指标（`worker_local_queue_depth(i)`、`num_blocking_threads()`、`num_idle_blocking_threads()` 与 `blocking_queue_depth()`），须在编译期显式开启 `--cfg tokio_unstable`[[5]](https://docs.rs/tokio/latest/tokio/runtime/struct.RuntimeMetrics.html)；遇疑难饥饿时亦可在同配置灰度实例挂载 `tokio-console`[[6]](https://github.com/tokio-rs/console)，直接按任务查看 `busy`/`idle`/`scheduled` 耗时和锁等待者——因 `tracing` 事件采集有额外开销，不建议在全量高 QPS 生产池常开明细采集。

## 第 2 章 · C++ 原生服务：内存踩踏、ABI 混链与异常栈展开全局锁

高性能 C++ 服务的线上排障痛点集中在两处：缺少运行期内存护栏导致的延迟崩溃，以及多核高错误率下异常栈展开引发的全局锁串行化。

### 2.1 UAF 与堆越界踩踏：污染点与崩溃点的空间时间错位

生产 Release 构建（`-O2`/`-O3`）不插边界检查，原生分配器将 chunk 头或空闲链表指针放在用户块旁。堆越界或 UAF 分为两个解耦阶段：

1. **静默污染阶段**：请求 A 向已释放指针写入或越界写 16 字节，覆盖相邻 chunk 的 `size`/`prev_inuse` 或 freelist `next` 指针。只要目标地址仍在已映射可写页内，MMU 不报错，请求 A 正常返回 200 OK 并销毁调用栈。
2. **延迟崩溃阶段**：数毫秒甚至数分钟（数百万条指令）后，无辜请求 B 执行普通 `malloc`/`free` 或容器扩容时解引用脏指针，触发 `SIGSEGV` 或 glibc 堆校验失败 `SIGABRT`（`corrupted size vs. prev_size`）。

![堆越界与 UAF 的污染点和崩溃点常相距数百万条指令](assets/23-cpp-rust-native-service-sre/fig-04.svg)

识别延迟堆踩踏的三个强信号是：多份 Core 栈顶全落在 `malloc`/`free`/`operator new` 或标准库析构内但业务入口各不相同；寄存器里混入可读 ASCII 字符或极小偏移；调整编译优化级别后崩溃点随机漂移。命中这些信号时不要死磕生产 Core 的无辜业务栈，应立即切向第 3 章的 ASan 影子流量节点，用红区与隔离释放队列把故障抓回污染当条指令。

### 2.2 Dual ABI 混链与静态初始化顺序惨案

构建与链接期另有两类高发未定义行为：

- **GCC Dual ABI 混链**：GCC 5 起 `libstdc++` 为满足 C++11 对 `std::string` 与 `std::list` 的要求并行维护新旧两套 ABI（`_GLIBCXX_USE_CXX11_ABI=1` 与 `0`）[[8]](https://gcc.gnu.org/onlinedocs/libstdc++/manual/using_dual_abi.html)。若主程序与旧预编译静态库/动态库混用两套 ABI，且对象作为成员跨 `extern "C"`、虚接口或 `void*` 回调传递，链接器无法拦截，运行期两边按错误偏移读写内部指针直接酿成堆踩踏。混链 `libstdc++` 与 `libc++` 或对齐宏不一致会触发同类故障。
- **静态初始化顺序惨案**：C++ 不保证跨翻译单元的全局静态对象构造顺序[[9]](https://isocpp.org/wiki/faq/ctors#static-init-order)，启动时可能读到未构造的全局注册表；退出阶段 `SIGTERM` 优雅停机时，后台监控线程访问已被逆序析构的全局对象，造成每次滚动发版都报假 `SIGSEGV` 并落盘无用 Core。治理手段是禁用跨文件依赖的非平凡全局对象，改用函数内局部静态对象（首次使用构造）或显式托管生命周期，退出期高频访问的单例必要时采用受控不析构设计。

### 2.3 异常栈展开全局锁与定量模型 2

Linux Itanium C++ ABI 的表驱动异常在 `throw` 时动态分配异常对象，再经 `_Unwind_RaiseException` 两阶段回溯调用栈[[12]](https://maskray.me/blog/2020-11-08-stack-unwinding)。为定位 `PC` 所属共享对象并二分查找 `.eh_frame_hdr` FDE 表，传统 `libgcc` 调用 glibc `dl_iterate_phdr(3)` 遍历模块列表[[10]](https://man7.org/linux/man-pages/man3/dl_iterate_phdr.3.html)，该接口内部持有一把全进程全局互斥锁防止并发 `dlopen`/`dlclose`，连替换成读写锁都会因回调共享状态引发数据竞争[[11]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2544r0.html)。

工具链演进边界需说清：glibc 2.35+ 新增的无锁 `_dl_find_object` 搭配 GCC 12+ 大幅缓解了常规共享库查找的全局锁竞争；但在存量旧版 glibc 环境、静态/JIT 代码表注册、或使用带全局锁 `DwarfFDECache` 的 LLVM `libunwind` 链路里，多核异常展开仍受全局互斥锁与动态内存分配掣肘[[11]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2544r0.html)。一旦业务把鉴权失败、参数错、超时、限流拒绝这类过载期会冲到 10%–100% 的热路径错误写成 `throw`，就会触发恶性雪崩。

按 `calc/23.py` 的 `cpp_unwind_contention_model()` 建立串并行吞吐边界：$`N`$ 核服务器，正常请求并行 CPU 耗时 $`t_{\mathrm{ok}}`$，异常触发比例 $`p`$，单次异常持全局展开锁 $`t_{\mathrm{lock}}`$ 并额外消耗并行清理 $`t_{\mathrm{exc,par}}`$。Amdahl 流水模型下整机吞吐 $`Q_{\mathrm{unwind}}(p)`$ 与吞吐腰斩拐点 $`p_{50}`$ 为：

$$
Q_{\mathrm{unwind}}(p) = \frac{1}{\dfrac{t_{\mathrm{ok}} + p\, t_{\mathrm{exc,par}}}{N} + p\, t_{\mathrm{lock}}}, \qquad
p_{50} = \frac{t_{\mathrm{ok}}}{t_{\mathrm{exc,par}} + N\, t_{\mathrm{lock}}}
$$

对照采用 `std::expected` / `StatusOr` 按值返回错误（无全局锁，增加 $`t_{\mathrm{err}} = 0.5`$ us 并行判断）：$`Q_{\mathrm{expected}}(p) = N / (t_{\mathrm{ok}} + p\, t_{\mathrm{err}})`$。代入示意参数 $`N = 64`$ 核、$`t_{\mathrm{ok}} = 100`$ us（基线 640,000 req/s）、$`t_{\mathrm{lock}} = 20`$ us、$`t_{\mathrm{exc,par}} = 10`$ us，得腰斩拐点 $`p_{50} = 7.75\%`$，十倍崩塌点（跌去 90%）$`p_{90} = 69.77\%`$（由 `python3 calc/23.py` 复算）：

| 异常比例 $`p`$ | `try/throw` 吞吐（req/s） | 占基线比例 | 跌落倍数 | 全局锁占用率 | `std::expected` 吞吐（req/s） | 占基线比例 |
|---|---|---|---|---|---|---|
| 0.00% | 640,000.0 | 100.0% | 1.00× | 0.0% | 640,000.0 | 100.00% |
| 0.10% | 631,849.1 | 98.7% | 1.01× | 1.3% | 639,996.8 | 100.00% |
| 1.00% | 566,873.3 | 88.6% | 1.13× | 11.3% | 639,968.0 | 100.00% |
| 5.00% | 389,057.8 | 60.8% | 1.65× | 38.9% | 639,840.0 | 99.98% |
| 7.75%（腰斩） | 320,000.0 | 50.0% | 2.00× | 49.6% | 639,752.0 | 99.96% |
| 10.00% | 279,476.0 | 43.7% | 2.29× | 55.9% | 639,680.2 | 99.95% |
| 25.00% | 151,479.3 | 23.7% | 4.22× | 75.7% | 639,201.0 | 99.88% |
| 50.00% | 85,906.0 | 13.4% | 7.45× | 85.9% | 638,404.0 | 99.75% |
| 100.00% | 46,043.2 | 7.2% | 13.90× | 92.1% | 636,815.9 | 99.50% |

![C++ 异常率升到 7.75% 时，64 核服务吞吐已腰斩](assets/23-cpp-rust-native-service-sre/fig-05.svg)

公式里的 $`N \times t_{\mathrm{lock}}`$ 把单核下不起眼的 20 us 放大成 64 核上的 1,280 us 等效串行时间；实际加上 64 核 futex 缓存行乒乓（见 RT-07 USL 模型），真实退化更剧烈，表现为 `sys%` 飙高、线程齐聚 `futex_wait` / `dl_iterate_phdr` 而有效 QPS 骤降。因此热路径可预期错误必须一律改用错误值返回。

## 第 3 章 · 生产级 Core Dump、符号化与低开销在线取证工程

原生进程崩溃默认不输出业务堆栈，但若在 64 GiB RSS 服务上放开未限流的完整 Core Dump，一次毒丸风暴就会把宿主机本地盘与进程恢复时间彻底拖死。

### 3.1 64 GiB 进程 Core Dump 写盘停摆与盘满算术（模型 3）

进程收到带 Core 动作的致命信号时，内核冻结全部线程（不可中断 `D` 态），执行 `do_coredump` 按 `core_pattern` 写盘或管道送给 `systemd-coredump`[[14]](https://man7.org/linux/man-pages/man5/core.5.html)。写完之前物理内存与监听端口均不释放。

按 `calc/23.py` 的 `coredump_storm_model()` 示意预算：单进程 64 GiB 匿名 RSS（默认 `0x33` 全量落盘，其中 48 GiB 为共享匿名段或大块只读匿名特征表缓存、16 GiB 为私有堆与栈），本地 NVMe 剩余空间 200 GiB、持续写带宽 800 MiB/s；`systemd-coredump` 单核流式 zstd 压缩比 3:1、输入吞吐 250 MiB/s；裁剪模式通过清除 `coredump_filter` 共享匿名位（bit 1）及对只读匿名缓冲调用 `MADV_DONTDUMP` 剔除 48 GiB 后留 16 GiB 私有堆与栈；Minidump 仅留全线程栈、寄存器与 Build-ID（16 MiB）。若毒丸请求在 100 台节点中击中 30 台、灰度回滚前每台崩溃 4 次：

| Core Dump 策略 | 单次落盘体积 | 单次 `D` 态冻结 | 填满 200 GiB 次数 | 4 次占盘（占比） | 4 次累计冻结 | 30 命中节点盘满数 |
|---|---|---|---|---|---|---|
| 原始完整 Core（`0x33`） | 64.00 GiB | 81.920 s | 3 次 | 256.00 GiB（128.0%） | 327.7 s | 30 台（100%） |
| 压缩完整 Core（zstd 3:1） | 21.33 GiB | 262.144 s | 9 次 | 85.33 GiB（42.7%） | 1,048.6 s | 0 台（每机瘫 17.5 min） |
| `filter`/`DONTDUMP` 裁剪未压缩（16 GiB） | 16.00 GiB | 20.480 s | 12 次 | 64.00 GiB（32.0%） | 81.9 s | 0 台 |
| `filter`/`DONTDUMP` 裁剪 + zstd（16 GiB） | 5.33 GiB | 65.536 s | 37 次 | 21.33 GiB（10.7%） | 262.1 s | 0 台 |
| Minidump（16 MiB） | 0.0156 GiB | 0.020 s | 12,800 次 | 0.06 GiB（0.03%） | 0.1 s | 0 台 |

![64 GiB 进程写完整 Core 卡死 82 秒，Minidump 只要 0.02 秒](assets/23-cpp-rust-native-service-sre/fig-06.svg)

结果击碎两个常见误区：第一，单核流式压缩虽省下磁盘，却把 64 GiB 进程的单次 `D` 态冻结从 81.920 s 拉长到 262.144 s（4.4 分钟），击穿各类存活探针与摘流窗口；第二，原始全量 Core 仅 4 次崩溃便写满 200 GiB 本地盘，令 30 台宿主机集体触发 `DiskPressure` 驱逐同机无辜 Pod。

### 3.2 coredump_filter 裁剪、systemd-coredump 限流与 Minidump

大内存服务取证按三层设防：

1. **按位裁剪与 `MADV_DONTDUMP`**：`/proc/<pid>/coredump_filter` 默认 `0x33`（私有匿名、共享匿名、ELF 头、私有大页）[[14]](https://man7.org/linux/man-pages/man5/core.5.html)[[15]](https://man7.org/linux/man-pages/man5/proc.5.html)；严禁对大映射服务打开文件映射位（bit 2/3），并对数十 GiB 纯数据只读缓存区显式调用 `madvise(addr, len, MADV_DONTDUMP)`，让内核写 Core 时自动跳过。
2. **`systemd-coredump` 硬配额**：在 `/etc/systemd/coredump.conf` 设置 `ProcessSizeMax=2G`、`ExternalSizeMax=2G`、`MaxUse=20G`、`KeepFree=15%`[[16]](https://www.freedesktop.org/software/systemd/man/latest/coredump.conf.html)，超额崩溃只记内核日志与栈摘要而不落巨型文件。
3. **默认走 Minidump**：采用 Breakpad、Crashpad 或 `minidump-writer` 在信号处理阶段仅抓线程栈、寄存器与模块 Build-ID（16 MiB、20 ms，相比 64 GiB 原始 Core 体积与耗时双双缩小 4,096 倍）并异步上传对象存储，只在单台灰度机临时放开完整 Core。

### 3.3 Split DWARF、Build-ID 与 debuginfod 符号工程

线上发布二进制通常经 `strip` 去掉数 GiB 的调试信息以缩小镜像。要避免半夜拿到 Core 却对不上行号，CI 构建链必须固化三步：编译 C++ 加 `-g -gsplit-dwarf` 分离 `.dwo` 加速链接[[17]](https://gcc.gnu.org/wiki/DebugFission)，链接启用 `--build-id=sha1` 写入 `.note.gnu.build-id`（Linux Rust 在 `[profile.release]` 配 `debug = true`，构建后以 `objcopy --only-keep-debug` + `strip --strip-debug` 剥离独立 `.debug` 文件；macOS 等平台可用 `split-debuginfo = "packed"`）；把剥离的 `.debug` 符号按 Build-ID 归档并部署 `elfutils` 的 `debuginfod` 服务[[18]](https://sourceware.org/elfutils/Debuginfod.html)；值班在隔离排障机配置 `DEBUGINFOD_URLS` 后运行 `gdb`、`lldb` 或 `eu-stack`，自动按 Build-ID 精确拉取符号与行号，杜绝手工下错版本。

### 3.4 低开销在线剖析：perf、Frame Pointer 与内核 ORC

在线排查 Tokio 同步热点与 C++ 异常锁争用依赖 99 Hz 连续火焰图。Linux `perf record` 的栈回溯选型决定线上能否常开[[19]](https://www.brendangregg.com/perf.html)：用户态编译强制打开 `-fno-omit-frame-pointer`（Rust 设 `RUSTFLAGS="-C force-frame-pointers=yes"`）后，`--call-graph fp` 只需沿 `RBP`/`X29` 指针跳走，纳秒级完成、无需拷贝用户栈，CPU 代价仅约 1%–2%；`--call-graph dwarf,8192` 每次采样拷贝 8 KiB 用户栈，仅适合作 10–30 秒应急采样。内核态则由 Linux 4.14+ x86-64 引入的 ORC（Oops Rewind Capability）展开表保障低开销、可靠的内核栈回溯[[20]](https://docs.kernel.org/arch/x86/orc-unwinder.html)，二者配合可一次性看透用户态业务函数到内核 `futex`/I/O 锁的完整调用链。

### 3.5 ASan / TSan / MSan 与 Miri 影子流量灰度代价（模型 4）

各类动态与静态校验工具的公开开销边界差异极大：

- **ASan**：1/8 影子内存 + 红区 + 隔离释放队列，在越界/UAF 当条指令报错；USENIX ATC 2012 论文测得平均 ~73% CPU 开销（工程常预留 ~2×）、2×–3.37× 内存[[21]](https://www.usenix.org/conference/atc12/technical-sessions/presentation/serebryany)。
- **TSan**：追踪向量时钟与锁集合捕获数据竞争；LLVM 文档标明 5×–15× CPU、5×–10× 内存[[22]](https://clang.llvm.org/docs/ThreadSanitizer.html)。
- **MSan**：检测未初始化内存读取；LLVM 文档标明约 3× CPU（原论文 ~2.5× CPU、2× 内存），且要求包括 `libc++` 在内的全部依赖库全量 MSan 插桩重编[[23]](https://clang.llvm.org/docs/MemorySanitizer.html)。
- **Miri**：Rust MIR 级解释器，确定性捕获 `unsafe` 别名与未初始化 UB，慢数十至数百倍，专用于 CI 离线扫雷[[24]](https://github.com/rust-lang/miri)。

用 `calc/23.py` 的 `sanitizer_shadow_cost_model()` 核算 200 节点生产集群（每节点 8 vCPU、16 GiB RAM，共 1,600 vCPU / 3,200 GiB、10,000 QPS）的灰度代价。取论文典型区间内示意倍率（ASan 2.0× CPU / 3.0× RAM、TSan 8.0× CPU / 6.0× RAM、MSan 2.5× CPU / 2.0× RAM），按无量纲单价比例（0.04 美元/vCPU·h 与 0.005 美元/GiB·h，基线 80.00 美元/h）对比五种形态：

| 部署方案 | 额外 CPU（占比） | 额外内存（占比） | 综合成本增幅 | 日检真实请求数 | 评估 |
|---|---|---|---|---|---|
| 全集群开 ASan（200 节点） | +1,600 核（+100.00%） | +6,400 GiB（+200.00%） | +120.00% | 8.64 亿 | 成本翻倍且毁 SLA |
| 2% 流量直跑 ASan（8 节点） | +64 核（+4.00%） | +384 GiB（+12.00%） | +5.60% | 1,728 万 | 可行，需高配内存 |
| 2% 流量直跑 TSan（32 节点） | +256 核（+16.00%） | +3,072 GiB（+96.00%） | +32.00% | 1,728 万 | 工作集内存暴涨陷阱 |
| 固定 2 节点 ASan（0.5% 流量） | +16 核（+1.00%） | +96 GiB（+3.00%） | +1.40% | 432 万 | 轻量高性价比 |
| 固定 5 节点混合池（2 ASan + 2 TSan + 1 MSan） | +40 核（+2.50%） | +320 GiB（+10.00%） | +4.00% | 712.8 万 | 推荐：三合一零 SLA 影响 |

![固定 5 节点影子池仅多花 4% 成本，全集群开 ASan 成本翻倍](assets/23-cpp-rust-native-service-sre/fig-07.svg)

关键容量洞察在于「工作集内存不随 QPS 缩水」：若把 2% 流量直接按 CPU 8× 扩给 32 台 TSan 节点，每台仍需 96 GiB 内存，额外内存直冲全集群的 96.0%。正确做法是固定 5 节点混合影子池反推采样率（ASan 0.50%、TSan 0.125%、MSan 0.20%，共 82.5 QPS），经网关异步镜像只读/幂等流量并丢弃响应，仅多花 4.0% 综合成本即可每天用 712.8 万次真实请求给二进制做三道体检。

## 第 4 章 · 无 GC 原生服务的内存安全边界：Rust 解决了什么，没解决什么

迁至 Rust 后，很多团队把「无内存安全漏洞」误读为「线上不再崩溃、不再漏内存」。下表划清了 C++、Safe Rust 与 `unsafe`/FFI Rust 的真实边界。

![Rust 消除了多数内存安全崩溃，但未消除四类残余风险](assets/23-cpp-rust-native-service-sre/fig-08.svg)

Safe Rust 靠借用检查器与 `Send`/`Sync` 在编译期根除了悬垂指针、UAF、越界读写与数据竞争[[25]](https://doc.rust-lang.org/reference/behavior-considered-undefined.html)，但以下三类生产风险照常发生：

- **`unsafe` 与 FFI 边界踩踏**：加密库、压缩库、嵌入式引擎（RocksDB/SQLite）与遗留 C++ SDK 经 `extern "C"` 接入后，编译期内存安全护栏即告失效[[25]](https://doc.rust-lang.org/reference/behavior-considered-undefined.html)。典型事故包括 Rust 提前 `drop` 缓冲区而 C 回调滞后写入造成延迟 UAF、跨 `extern "C"` 边界传播 Rust panic 触发未定义行为（须在入口用 `std::panic::catch_unwind` 转错误码），以及跨不同分配器（如 glibc malloc 与 jemalloc）交叉释放破坏堆头。
- **合法的逻辑内存泄漏**：The Rustonomicon 明确写明内存泄漏在 Safe Rust 中合法（`std::mem::forget` 为 safe 函数）[[26]](https://doc.rust-lang.org/nomicon/leaking.html)。线上最常见的是 `Arc` 强引用环（须将反向引用降级为 `Weak`）、网络热路径误用 `tokio::sync::mpsc::unbounded_channel` 在下游变慢时无限堆叠直至 OOM，以及永不退出的 `tokio::spawn` 后台任务持续锚定大缓冲区。
- **`panic=abort` 触发毒丸级联重启**：部分服务为缩减体积与省去展开表在 `[profile.release]` 配 `panic = "abort"`。这会把任意热路径上的 `.unwrap()` 或切片越界从「单请求 500」升级为整进程 `SIGABRT` 退出；叠加网关自动重试，一条边界异常请求会在数分钟内把全组无状态副本依次打入 `CrashLoopBackOff`。多租户在线服务默认应保持 `panic = "unwind"` 搭配 `CatchPanicLayer` 将单请求 panic 隔离为 500 告警。

## 第 5 章 · 公开工程实证与典型排障场景

本节收录四项权威公开工程实证（保留原文数字口径）与两则紧扣前文算例的【示意】排障场景。

### 5.1 【公开工程实践】Discord：Go 迁 Rust 压平 2 分钟 GC 尖峰与析构阻塞提醒

2020 年 Discord 工程博客复盘了其核心高并发服务 Read States 从 Go 迁至 Rust 的过程[[27]](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)。Go 版本即便深度调优，仍因运行时每 2 分钟强制 GC 扫描巨型 LRU 缓存而周期性抖动（见 [RT-02](./02-go-runtime-gc-scheduler.md)）；迁至 Rust 后内存随作用域确定性释放，延迟与 CPU 曲线全面压平，得以进一步放大单机缓存容量[[27]](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)。与此同时，Rust 确定性 `Drop` 也带来新约束：在异步 Worker 上同步释放包含百万元素的 `HashMap` 或 `Vec` 会造成数十毫秒卡顿，超大结构体的回收必须异步移交后台线程。

### 5.2 【公开工程实践】Cloudflare Pingora：Rust + Tokio 替代 Nginx 的运行时纪律

2022 年 Cloudflare 披露其自研 Rust 异步代理 Pingora 每日承载超过 1 万亿次请求，替代传统 C/Nginx 多进程架构[[28]](https://blog.cloudflare.com/how-we-built-pingora-the-proxy-that-connects-cloudflare-to-the-internet/)。多线程共享进程打破了 Nginx 跨 Worker 无法复用上游连接池的瓶颈，原文披露相比旧架构节省约 70% CPU 与 67% 内存，并用 Rust 类型系统把大量 C 越界/UAF 缺陷拦在编译期[[28]](https://blog.cloudflare.com/how-we-built-pingora-the-proxy-that-connects-cloudflare-to-the-internet/)。工程实践同样证明，高吞吐代理必须精细定制异步运行时与任务隔离，而非依赖默认池配置一揽子承载全部同步与异步负载。

### 5.3 【公开工程实证】ScyllaDB 消除过载异常与 WG21 P2544R0 多核基准

2024 年 5 月 ScyllaDB 工程博客复盘了按分区限流开发期遭遇的 C++ 异常过载崩塌[[13]](https://www.scylladb.com/2024/05/14/better-goodput-performance-through-c-exception-handling/)：系统过载时超时与限流路径疯狂抛异常，导致处理一个失败请求的 CPU 代价高于成功请求，引发雪崩正反馈。尽管 ScyllaDB 基于无共享 Seastar 且绕开了 `libstdc++` 全局锁，异常自身代价仍把 3 节点 AWS `i3.4xlarge` 单分区写压测（10 ms 服务端超时）里的旧版 5.0.3 压垮在约 60k writes/sec；协调节点改用 `boost::result` 返回超时、副本侧采用非重抛工具检查 `std::exception_ptr` 后，5.1.0-rc1 撑到了 100k writes/sec[[13]](https://www.scylladb.com/2024/05/14/better-goodput-performance-through-c-exception-handling/)。

WG21 论文 P2544R0 从更广泛的通用基准给出佐证：在传统带全局锁的栈展开实现上，12 线程并发下 1% 失败率即显著退化、10% 失败率严重失速；即便原型化无锁 B 树展开表，256 线程 10% 错误率下仍因动态异常分配与其他全局状态出现扩展性拐点[[11]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2544r0.html)。

### 5.4 【示意】场景一：Tokio 网关同步正则与 spawn_blocking 膨胀触发双阶段雪崩

按 `calc/23.py` Model 1 构造的【示意】场景：16 核 Rust API 网关稳态 10,000 req/s（CPU 62.5%）。发版新增了同步路径校验与经 `tokio::fs` 写本地审计日志。同宿主机批处理拉高本地盘延迟后，异常长 URL 同步计算等效占住 5 个异步 Worker，全接口 P99 排队从 0.291 ms 涨至 4.223 ms（14.51×）；毛刺期阻塞达 8 核，10 秒积压 20,000 任务引发全线 504。同时 `tokio::fs` 把未限流的 `spawn_blocking` 撑满 512 线程，在 2,200 MiB 基础 RSS 上叠加 2,176 MiB 达到 4,376 MiB，越过 4 GiB 限额 280 MiB 触发 OOMKilled。整改将 `max_blocking_threads` 压至 64（总 RSS 封顶 2,472 MiB，占 60.4%），审计改有界环形缓冲单线程批写，计算迁入独立 `rayon` 池。

### 5.5 【示意】场景二：64 GiB C++ 特征服务毒丸崩溃叠写 Core 拖垮 30 台宿主机

按 `calc/23.py` Model 3 & 4 构造的【示意】场景：100 节点 C++ 特征服务单进程 64 GiB RSS，宿主机可用盘 200 GiB，全集群开着未裁剪原始 Core（`0x33`）。特征编码库升级引入稀疏字段越界写，毒丸请求命中 30 台节点触发延迟 `SIGSEGV`：每次写 Core 冻住 `D` 态 81.920 s，上游重试驱动每台连崩 4 次累计写盘 256.00 GiB，30 台宿主机全部报 `DiskPressure` 驱逐同机混部在线业务。整改落地 `systemd-coredump` 硬配额（`ProcessSizeMax=2G`、`MaxUse=20G`）+ `MADV_DONTDUMP` + 16 MiB Minidump（写盘 0.020 s）与 `debuginfod` 自动符号化，并在集群外挂载固定 5 节点混合影子池（+4.0% 综合成本）前置扫雷。

## 第 6 章 · 值班与线上排障 Runbook 清单

以下 12 项检查覆盖 Tokio 饥饿、C++ 异常锁、Core Dump 限流、符号还原与 Sanitizer 影子池；涉及修改系统配置或切流的操作均须先在单台灰度节点验证。

- [ ] **核查 Tokio 队列滞留与 Worker 饥饿**：检查 `RuntimeMetrics` 的稳定指标 `global_queue_depth`、`worker_total_busy_duration` 与 `num_alive_tasks`（开启 `--cfg tokio_unstable` 的实例一并核查 `worker_local_queue_depth` 与 `blocking_queue_depth`）；若整机 CPU 不高却全接口 P99 飙升且队列深度非零，在单台灰度实例采 CPU 火焰图或挂载 `tokio-console`，排查单次 `poll` 超 1 ms 的同步函数（大 JSON、正则、加解密、`std::fs`、`std::sync::Mutex`）。
- [ ] **收紧 `spawn_blocking` 上限并加入口背压**：审阅 `tokio::runtime::Builder`，严禁在小内存容器沿用默认 `max_blocking_threads = 512`；按「基础 RSS + 阻塞线程数 × 单线程驻留 RSS ≤ 0.8 × memory.max」收紧至 32–64 线程，入口前置 `Semaphore::try_acquire` 有界准入，并将纯 CPU 计算迁往固定核数 `rayon` 池。
- [ ] **定位 C++ 高错误率下的异常栈展开全局锁**：伴随错误率上升出现 `sys%` 暴涨、QPS 断崖下跌时，运行 15 秒 `perf` 采样确认 `_Unwind_RaiseException`、`_Unwind_Find_FDE`、`dl_iterate_phdr` 与 `futex_wait` 热点，核查生产 glibc 是否低于 2.35 或链接了带全局锁的 `libunwind`，并将热路径超时/校验/限流全部重构为 `std::expected` / `StatusOr` 返回值。

```bash
perf record -F 99 -p <PID> --call-graph fp -g -- sleep 15
perf report --stdio --no-children | grep -E "_Unwind|dl_iterate_phdr|futex|malloc|free" | head -n 30
```

- [ ] **校验 Frame Pointer 与 `eu-stack` 低开销取证能力**：确认所有 C++/Rust Release 构建均带 `-fno-omit-frame-pointer`（Rust 设 `RUSTFLAGS="-C force-frame-pointers=yes"`）以支撑 99 Hz `--call-graph fp` 连续火焰图；进程疑死锁时优先用 `eu-stack -p <PID>` 配合 `/proc/<PID>/task/*/wchan` 快速抓全线程栈并区分自旋与内核阻塞。
- [ ] **校验 `coredump_filter`、`MADV_DONTDUMP` 与 `systemd-coredump` 配额**：检查 `/proc/<PID>/coredump_filter`、`kernel.core_pattern` 与 `/etc/systemd/coredump.conf`，对 > 8 GiB RSS 服务禁止无配额完整 Core，确认 `ProcessSizeMax`、`ExternalSizeMax`、`MaxUse` 与 `KeepFree` 生效，且超大只读映射区已调用 `MADV_DONTDUMP`。

```bash
cat /proc/<PID>/coredump_filter
sysctl kernel.core_pattern
grep -E "^(Storage|Compress|ProcessSizeMax|ExternalSizeMax|MaxUse|KeepFree)=" /etc/systemd/coredump.conf
```

- [ ] **默认启用 Minidump 并走 Build-ID + `debuginfod` 离线还原**：生产全量使用 Breakpad/Crashpad 或 `minidump-writer`（16 MiB、20 ms 写盘），CI 按 GNU Build-ID 归档 `-g -gsplit-dwarf` 剥离出的 `.debug` 包至 `debuginfod`；在隔离排障机校验 Build-ID 后执行 `gdb`/`lldb` 还原行号，禁止在生产节点本地用 `gdb` 加载数十 GiB Core。

```bash
readelf -n /path/to/service-bin | grep -A2 "Build ID"
export DEBUGINFOD_URLS="https://debuginfod.example.internal"
gdb -batch -ex "thread apply all bt full" /path/to/service-bin /path/to/core.dump
```

- [ ] **识别延迟内存踩踏并立即切 ASan 影子实例**：若多份 Core 栈顶全落在 `malloc`/`free`/容器析构、业务入口杂乱且寄存器含 ASCII 脏数据，判定为 UAF/堆越界延迟崩溃；停止手工猜无辜栈，立即拉起 `-fsanitize=address -fno-omit-frame-pointer` 影子实例并镜像 0.5% 只读/幂等线上流量，直抓越界写源头。
- [ ] **按固定容量池规划 ASan/TSan/MSan 影子节点并隔离写权限**：按 `calc/23.py` Model 4 预留单机内存（ASan 3×、TSan 6×、MSan 2×），用固定 5 节点混合影子池反推采样率而非按 2% 流量直扩 32 台 TSan 冲爆内存；网关侧配置异步镜像、丢弃响应并严格切断写生产主库权限。

```bash
export ASAN_OPTIONS="detect_leaks=0:abort_on_error=1:disable_coredump=1:symbolize=1:print_stats=1:quarantine_size_mb=256"
./service-bin-asan --shadow-readonly --port=18080
```

- [ ] **CI 门禁拦截 C++ Dual ABI 混链与静态初始化风险**：扫描成品二进制与依赖库符号表，确认无 `std::basic_string` 新旧 ABI 跨接口混用；开启 `-Werror=global-constructors` / `-Wexit-time-destructors` 审查跨文件全局对象，杜绝优雅停机阶段逆序析构假崩溃。

```bash
nm -C /path/to/service-bin | grep -E "std::__cxx11::basic_string|std::basic_string<" | head -n 20
ldd /path/to/service-bin | awk '{print $3}' | grep -E "^/" | xargs -r -I{} sh -c 'echo "=== {} ==="; nm -D --defined-only "{}" 2>/dev/null | grep -c "__cxx11"'
```

- [ ] **审计 Rust 逻辑泄漏与禁用无界通道**：通过 `clippy.toml` 的 `disallowed-methods` 禁止热路径引入 `mpsc::unbounded_channel` 与 `std::mem::forget`；配合 jemalloc 堆剖析（`MALLOC_CONF="prof:true,lg_prof_interval:30"`）与 `num_alive_tasks()` 排查 `Arc` 环与悬空任务，大容器析构移交后台线程异步 `drop`。
- [ ] **对 Rust `unsafe`/FFI 建立 Miri 与跨界 Panic 拦截门禁**：将 `unsafe` 与 `extern "C"` 胶水收拢至独立最小 crate，CI 必跑 `cargo +nightly miri test` 扫除别名与对齐 UB；逐一核对暴露给 C/C++ 的回调是否外包 `std::panic::catch_unwind` 并保持分配释放同侧配对。
- [ ] **核查 Rust `panic` 策略与毒丸级联防线**：多租户在线服务优先保持 `panic = "unwind"` 配 `CatchPanicLayer` 将单请求 panic 隔离为 500 告警；若确需 `panic = "abort"`，必须配合网关禁用无条件立刻重试与容器退避重启防共振策略（见 [RT-20](./20-service-degradation-self-healing.md)），并在 `clippy` 启用 `unwrap_used` / `expect_used` 拦截热路径裸解包。

## 参考文献

[1] Alice Ryhl. Async: What is blocking? (2020) [https://ryhl.io/blog/async-what-is-blocking/](https://ryhl.io/blog/async-what-is-blocking/)

[2] Tokio Project. tokio::runtime::Builder, Tokio API Documentation (2026) [https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html](https://docs.rs/tokio/latest/tokio/runtime/struct.Builder.html)

[3] Carl Lerche. Making the Tokio scheduler 10x faster, Tokio Blog (2019) [https://tokio.rs/blog/2019-10-scheduler](https://tokio.rs/blog/2019-10-scheduler)

[4] Jon Gjengset, Carl Lerche. Reducing tail latencies with automatic cooperative task yielding, Tokio Blog (2020) [https://tokio.rs/blog/2020-04-preemption](https://tokio.rs/blog/2020-04-preemption)

[5] Tokio Project. tokio::runtime::RuntimeMetrics, Tokio API Documentation (2026) [https://docs.rs/tokio/latest/tokio/runtime/struct.RuntimeMetrics.html](https://docs.rs/tokio/latest/tokio/runtime/struct.RuntimeMetrics.html)

[6] Tokio Project. tokio-console: A debugger for async Rust, GitHub (2026) [https://github.com/tokio-rs/console](https://github.com/tokio-rs/console)

[7] Wikipedia. Erlang (unit) (2026) [https://en.wikipedia.org/wiki/Erlang_%28unit%29](https://en.wikipedia.org/wiki/Erlang_%28unit%29)

[8] GNU Compiler Collection. Dual ABI (_GLIBCXX_USE_CXX11_ABI), libstdc++ Manual (2026) [https://gcc.gnu.org/onlinedocs/libstdc++/manual/using_dual_abi.html](https://gcc.gnu.org/onlinedocs/libstdc++/manual/using_dual_abi.html)

[9] Standard C++ Foundation. What's the "static initialization order 'fiasco'"?, C++ FAQ (2026) [https://isocpp.org/wiki/faq/ctors#static-init-order](https://isocpp.org/wiki/faq/ctors#static-init-order)

[10] Linux man-pages project. dl_iterate_phdr(3), Linux manual page (2026) [https://man7.org/linux/man-pages/man3/dl_iterate_phdr.3.html](https://man7.org/linux/man-pages/man3/dl_iterate_phdr.3.html)

[11] Thomas Neumann. P2544R0: C++ exceptions are becoming more and more problematic, ISO/IEC JTC1/SC22/WG21 (2022) [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2544r0.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2544r0.html)

[12] Fangrui Song (MaskRay). Stack unwinding (2020) [https://maskray.me/blog/2020-11-08-stack-unwinding](https://maskray.me/blog/2020-11-08-stack-unwinding)

[13] Piotr Dulikowski. Better "Goodput" Performance through C++ Exception Handling, ScyllaDB Engineering Blog (2024) [https://www.scylladb.com/2024/05/14/better-goodput-performance-through-c-exception-handling/](https://www.scylladb.com/2024/05/14/better-goodput-performance-through-c-exception-handling/)

[14] Linux man-pages project. core(5), Linux manual page (2026) [https://man7.org/linux/man-pages/man5/core.5.html](https://man7.org/linux/man-pages/man5/core.5.html)

[15] Linux man-pages project. proc(5), Linux manual page (2026) [https://man7.org/linux/man-pages/man5/proc.5.html](https://man7.org/linux/man-pages/man5/proc.5.html)

[16] systemd project. coredump.conf(5), systemd Manual (2026) [https://www.freedesktop.org/software/systemd/man/latest/coredump.conf.html](https://www.freedesktop.org/software/systemd/man/latest/coredump.conf.html)

[17] GNU Compiler Collection. DebugFission (Split DWARF), GCC Wiki (2026) [https://gcc.gnu.org/wiki/DebugFission](https://gcc.gnu.org/wiki/DebugFission)

[18] elfutils project. debuginfod: HTTP server for ELF/DWARF debugging information (2026) [https://sourceware.org/elfutils/Debuginfod.html](https://sourceware.org/elfutils/Debuginfod.html)

[19] Brendan Gregg. Linux perf Examples (2026) [https://www.brendangregg.com/perf.html](https://www.brendangregg.com/perf.html)

[20] The Linux Kernel documentation. ORC unwinder (2026) [https://docs.kernel.org/arch/x86/orc-unwinder.html](https://docs.kernel.org/arch/x86/orc-unwinder.html)

[21] Konstantin Serebryany, Derek Bruening, Alexander Potapenko, Dmitry Vyukov. AddressSanitizer: A Fast Address Sanity Checker, USENIX ATC (2012) [https://www.usenix.org/conference/atc12/technical-sessions/presentation/serebryany](https://www.usenix.org/conference/atc12/technical-sessions/presentation/serebryany)

[22] LLVM Project. ThreadSanitizer, Clang Documentation (2026) [https://clang.llvm.org/docs/ThreadSanitizer.html](https://clang.llvm.org/docs/ThreadSanitizer.html)

[23] LLVM Project. MemorySanitizer, Clang Documentation (2026) [https://clang.llvm.org/docs/MemorySanitizer.html](https://clang.llvm.org/docs/MemorySanitizer.html)

[24] Rust Project. Miri: An interpreter for Rust's mid-level intermediate representation, GitHub (2026) [https://github.com/rust-lang/miri](https://github.com/rust-lang/miri)

[25] The Rust Reference. Behavior considered undefined (2026) [https://doc.rust-lang.org/reference/behavior-considered-undefined.html](https://doc.rust-lang.org/reference/behavior-considered-undefined.html)

[26] The Rustonomicon. Leaking (2026) [https://doc.rust-lang.org/nomicon/leaking.html](https://doc.rust-lang.org/nomicon/leaking.html)

[27] Jesse Howarth. Why Discord is switching from Go to Rust, Discord Engineering Blog (2020) [https://discord.com/blog/why-discord-is-switching-from-go-to-rust](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)

[28] Yuchen Wu, Andrew Galloni. How we built Pingora, the proxy that connects Cloudflare to the Internet, Cloudflare Blog (2022) [https://blog.cloudflare.com/how-we-built-pingora-the-proxy-that-connects-cloudflare-to-the-internet/](https://blog.cloudflare.com/how-we-built-pingora-the-proxy-that-connects-cloudflare-to-the-internet/)

---

上一篇：[RT-22｜索引｜应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式](./22-runtime-arithmetic.md) · [目录](./README.md) · 关联：[RT-04｜原生内存分配器](./04-native-allocators-offheap.md) · [RT-06｜事件循环、协程与 GIL](./06-event-loop-async-gil.md)
