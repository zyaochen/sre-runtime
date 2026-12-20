# RT-00｜索引｜SRE-Runtime：地图、篇目与阅读路径

> 🎯 **这本书解决什么问题**：机房、网络、容器集群和数据库监控全绿时，线上服务仍会大面积超时、雪崩、反复被 `OOMKilled` 或留下重复扣款与错乱状态——根因常常藏在应用进程内部。语言运行时的内存模型与容器限额错位，GC 停顿或分配速率压垮尾延迟预算，线程池、协程、事件循环、Tokio 工作窃取与 GIL 在阻塞调用下发生隐蔽死锁或饥饿，C++ 堆踩踏与异常栈展开全局锁让多核吞吐断崖跌落，HTTP/2 与 gRPC 长连接失衡放大热点，序列化与正则回溯耗尽 CPU，异步任务与长工作流在缺少幂等、续期与异常载荷隔离时把一次偶发抖动放大成持续故障。这本书把 JVM、Go、Python、Node.js/V8 及 C++/Rust 等主流在线微服务的进程内故障放进一套可复算的工程语言，每篇讲清机制、算术、公开案例和一份能直接照做的 Runbook 清单。
>
> 使用方式：想系统建立进程级稳定性框架，从 RT-01 按顺序读，前四篇内存与回收和中间并发与过载篇章（含正传补篇 RT-23）是后面各篇的基础设施；带着线上问题来的，按下面的症状表跳读，或者先翻 RT-21 的六组 Runbook 总表与案例库、RT-22 与 `tools/arith.py` 的 43 个公式子命令速查。文中公开资料核对于 2026 年 12 月。

## 一句话主张

基础组件与数据库都健康时，线上服务仍会超时、卡死或无声重启，因为进程内部自带一套与容器、内核和协议耦合的运行时机制：堆与堆外内存如何与 cgroup 硬限额交互，用户态线程、协程、事件循环与锁如何把局部阻塞放大成整进程过载，客户端连接池、DNS/TLS 复用与编解码如何制造热点与 CPU 耗尽，异步消费、工作流与启停如何在混跑和重试下保证状态不重复、不撕裂。全书用四个维度检查每一个线上应用进程：内存与回收、并发与调度、连接与协议、执行与幂等。

![设施与库都健康时，故障常藏在应用进程内部](assets/00-overview/fig-01.svg)

图里从下往上是六个阶段，按篇号排列：内存与回收 01–04、并发与过载 05–08、客户端与协议 09–12、异步与工作流 13–16、韧性与诊断 17–20 各 4 篇；索引 21–22 共 2 篇，收全书 273 项检查、59 个公开案例、18 个示意场景和 39 个可复算子命令。每篇正文统一按「先给预算式与核心机制 → 算例与失效边界 → 公开事故与示意案例 → Runbook 清单」展开。

| 维度 | 回答的问题 | 典型量与工具 | 首次重点展开 |
|---|---|---|---|
| 内存与回收 | 堆内存、堆外内存与分配器怎样与 cgroup 硬限额交互并影响尾延迟 | Allocation Rate、STW / Mutator CPU、RSS vs Working Set、`GOMEMLIMIT`、JFR / pprof | RT-01、RT-02、RT-03、RT-04 |
| 并发与调度 | 用户态线程、协程、事件循环与锁怎样把阻塞放大成进程内过载 | 队列深度、Event Loop Lag、Thread Starvation、GIL 争用、调度延迟 | RT-05、RT-06、RT-07、RT-08 |
| 连接与协议 | 客户端连接池、HTTP/2 多路复用、DNS 缓存与序列化怎样引发长尾与放大 | Streams/Conn、连接倾斜、Head-of-Line、载荷放大倍数、Keepalive | RT-09、RT-10、RT-11、RT-12 |
| 执行与幂等 | 异步任务、定时调度、长工作流与进程启停怎样保证至少一次不变成重复副作用 | 幂等键、租约超时、DLQ 积压、优雅排空窗口、Replay 确定性 | RT-13、RT-14、RT-15、RT-17 |

## 篇目

全书 23 篇：21 篇正文分五个阶段（含正传补篇 RT-23，合计约 74.2 万字符、188 张配图、261 项 Runbook），外加 RT-21、RT-22 两篇索引卷（合计约 8.1 万字符、18 张配图、24 项 Runbook），全书 23 篇合计约 82.3 万字符、206 张配图，加上本篇 2 张共 208 张配图、285 项检查。RT-21 把基础 20 篇正文清单按六组重排并收了公开案例与示意场景；配套的 `tools/arith.py` 现收全书 43 个可靠性算术子命令（含 RT-22 速查的 39 个公式与 RT-23 的 4 个原生编译服务公式），仅依赖 Python 标准库，可逐条复算。

| # | 阶段 | 篇目 | 图 | 字符 |
|---|---|---|---|---|
| 01 | 内存与回收 | [JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md) | 9 | 3.8 万 |
| 02 | 内存与回收 | [Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md) | 9 | 3.8 万 |
| 03 | 内存与回收 | [Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md) | 9 | 3.8 万 |
| 04 | 内存与回收 | [原生内存分配器与容器 OOM 谜题：glibc malloc、jemalloc、tcmalloc 与 RSS 虚高](./04-native-allocators-offheap.md) | 9 | 3.8 万 |
| 05 | 并发与过载 | [线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md) | 9 | 3.5 万 |
| 06 | 并发与过载 | [事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md) | 9 | 3.5 万 |
| 07 | 并发与过载 | [锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md) | 9 | 3.2 万 |
| 08 | 并发与过载 | [进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md) | 9 | 3.6 万 |
| 09 | 客户端与协议 | [HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md) | 9 | 3.3 万 |
| 10 | 客户端与协议 | [客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md) | 9 | 3.6 万 |
| 11 | 客户端与协议 | [序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md) | 9 | 3.5 万 |
| 12 | 客户端与协议 | [正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md) | 9 | 3.6 万 |
| 13 | 异步与工作流 | [消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md) | 9 | 3.8 万 |
| 14 | 异步与工作流 | [异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md) | 9 | 3.6 万 |
| 15 | 异步与工作流 | [长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进](./15-durable-execution-workflows.md) | 9 | 3.4 万 |
| 16 | 异步与工作流 | [滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md) | 9 | 3.5 万 |
| 17 | 韧性与诊断 | [优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md) | 9 | 3.5 万 |
| 18 | 韧性与诊断 | [热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md) | 9 | 3.1 万 |
| 19 | 韧性与诊断 | [线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md) | 9 | 3.6 万 |
| 20 | 韧性与诊断 | [进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md) | 9 | 3.6 万 |
| 21 | 索引 | [应用运行时 Runbook 总表与公开事故案例库](./21-runtime-runbook-index.md) | 9 | 4.6 万 |
| 22 | 索引 | [应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式](./22-runtime-arithmetic.md) | 9 | 3.5 万 |
| 23 | 并发与过载 | [原生编译服务（C++/Rust）线上排障：Tokio 执行器饥饿、内存踩踏与 Core Dump 工程](./23-cpp-rust-native-service-sre.md) | 8 | 3.2 万 |

## 阅读路径

![按进程的线上怪现象定位维度，再直达对应篇目](assets/00-overview/fig-02.svg)

先判断故障落在内存越界、调度卡顿、连接与协议放大，还是异步执行与启停错乱四个维度的哪一条，再按下表直接跳到对应篇目。表里的症状均取自各篇开头列出的线上反直觉现象和公开事故。

| 你手上的问题 | 先读 | 再读 |
|---|---|---|
| 容器报 `OOMKilled`（137），但语言堆监控远低于限额，RSS 持续上涨不回落 | RT-01、RT-04 | RT-19、RT-22 第 2.1/2.6 节 |
| Go 服务固定每 2 分钟出现延迟与 CPU 尖峰，或开启 `GOMEMLIMIT` 后长时间高 GC CPU 降级 | RT-02 | RT-06、RT-19 |
| Python 多进程 `preload` 后内存翻倍，或 Node.js 服务出现秒级 `Mark-Compact` 停顿与堆外增长 | RT-03 | RT-04、RT-06 |
| 一个慢依赖把整个服务的健康接口拖死，或 Java 21 虚拟线程实例停止接流而 `jstack` 看似空闲 | RT-05 | RT-08、RT-19 |
| Node.js / Python 异步网关突发全部接口 P99 抬升，或 Go 服务 goroutine 与 RSS 缓慢爬升 | RT-06 | RT-12、RT-19 |
| 迁到更大核数机型后吞吐反而下降，或锁争用导致高 CPU 低 QPS | RT-07 | RT-05、RT-22 第 2.12 节 |
| 进程内异步队列或对象池在高流量毛刺后内存高水位不降，崩溃还丢数据 | RT-08 | RT-17、RT-18 |
| 扩容或滚动发布后新 Pod 几乎无流量，或 gRPC 频繁报 `GOAWAY ENHANCE_YOUR_CALM` | RT-09 | RT-10、RT-17 |
| 下游换 IP 后流量仍打旧地址，或 CoreDNS / VPC 解析器被打满、出现半开连接黑洞 | RT-10 | RT-09、RT-22 第 2.16 节 |
| 少量大请求或压缩报文瞬间打爆容器内存，或单条异常输入把 CPU 钉满到 100% | RT-11、RT-12 | RT-01、RT-06 |
| Kafka 消费组反复再均衡、单个分区 Lag 停滞不前，或后台任务整点惊群与重复发送 | RT-13、RT-14 | RT-16、RT-22 第 2.19–2.24 节 |
| 长周期工作流发版后大面积报 `NonDeterminismError`，或历史事件超限被终止 | RT-15 | RT-16、RT-22 第 2.25 节 |
| 滚动发布混跑或紧急回滚时出现反序列化报错、枚举异常或缓存读不懂 | RT-16 | RT-13、RT-17 |
| 每次发版、缩容都有一串 502 / `Connection Reset`，或 `livenessProbe` 把单依赖抖动放大成全量重启 | RT-17 | RT-20、RT-22 第 2.28–2.31 节 |
| 日志盘抖动把业务吞吐压垮，热配置更新引发 panic，或传递依赖升级让新构建全挂 | RT-18 | RT-07、RT-08 |
| 濒临 OOM 的大堆进程不敢直接 `jmap`，或 20 个副本在同一分钟集体 OOM | RT-19、RT-20 | RT-21 第 4 章、RT-22 第 2.34–2.39 节 |
| Rust Tokio 服务 CPU 不高却全接口 P99 飙升，或 `spawn_blocking` 线程暴涨冲垮容器 | RT-23 | RT-04、RT-06 |
| C++ 服务崩溃栈总指无辜业务代码、高错误率下吞吐十倍暴跌，或 64 GiB 进程写 Core 拖满宿主机磁盘 | RT-23 | RT-04、RT-07、RT-19 |
| 值班需要快速按症状定界、检索清单或评审整套运行时参数 | RT-21、RT-22 | 对应篇目第 6 章 Runbook |

## 与系列其他书的分工

本书只聚焦在线应用进程内部：语言运行时、进程内并发、客户端 SDK 与编解码、异步消费与工作流、以及单进程启停、在线真实取证与防共振自保。下表是正文明确交给系列其他书展开的边界。

| 主题 | 在这里 | 在别处 |
|---|---|---|
| SLO、变更管理、容量规划、演练与故障指挥方法论 | 引用 SLO 错误预算与演练框架，只讲进程内运行时与算术 | [SRE-RunBook](https://zyaochen.github.io/sre-runbook/) |
| Linux 进程调度器、虚拟内存页表、cgroup v2/PSI 与 kubelet 驱逐内核实现 | RT-01–04、RT-17 只写 JVM/Go/Python/Node.js 如何感知或误判容器边界 | [SRE-System](https://zyaochen.github.io/sre-system/) SYS-02、SYS-03、SYS-11、SYS-15 |
| TCP/QUIC/DNS/TLS 协议机制、Linux 网络栈与 Envoy/Nginx 服务端网关 | RT-09–12 站在应用客户端 SDK 与进程内编解码视角写连接池、粘滞与解析防线 | [SRE-Network](https://zyaochen.github.io/sre-network/) NET-03、NET-04、NET-05、NET-16 |
| 跨服务自适应并发、弃载、重试预算、熔断与 HPA 反馈控制理论 | RT-05–08 只写单进程内部线程池、事件循环、锁与内存队列背压 | [SRE-Control](https://zyaochen.github.io/sre-control/) CTL-05、CTL-06、CTL-07、CTL-08 |
| 数据库连接池与慢查询、分布式事务（2PC/Saga/Outbox）、在线 DDL 与 Kafka/Pulsar 服务端引擎 | RT-13–16 只写应用消费端反压、异步任务幂等、工作流重放与混跑 Schema 兼容 | [SRE-Data](https://zyaochen.github.io/sre-data/) DATA-04、DATA-09、DATA-11、DATA-16 |
| 集群级 eBPF 持续剖析平台、日志与追踪管线建设 | RT-19–20 只讲值班 SRE 对单个故障进程的在线真实安全取证与火焰图判读 | [SRE-Observability](https://zyaochen.github.io/sre-observability/) OBS-03、OBS-14 |
| WAF 边缘正则保护机制与供应链签名安全 | RT-12、RT-18 只讲进程内正则引擎选型、热配置与传递依赖故障半径 | [SRE-Security](https://zyaochen.github.io/sre-security/) SEC-16、SEC-17 |
| 供电链、制冷与热余量、物理故障域与硬件机群失效率 | 本书聚焦在线服务进程内部，底层物理机房与硬件故障外链 | [SRE-Facility](https://zyaochen.github.io/sre-facility/) |
| GPU 算力池化、万卡训练容错、LLM 在线推理与 Agent 运行时 | 本书聚焦通用语言服务进程（JVM/Go/Python/Node.js），AI 推理与训练平台外链 | [SRE-AI Infra](https://zyaochen.github.io/sre-ai-infra/) |
| IaC 状态与漂移、CI/CD 自依赖、GitOps 多集群、容量压测与区域冷启动 | RT-16、RT-17 只写单服务优雅启停与混跑兼容，集群与交付平台外链 | [SRE-Platform](https://zyaochen.github.io/sre-platform/) |
| 全球 Anycast/多 CDN 编排、边缘多级缓存、V8 Isolate/Wasm 边缘函数与移动端弱网/离线韧性 | RT-09、RT-10 聚焦后端服务进程内的客户端连接池与重试，浏览器/移动端与全球边缘分发外链 | [SRE-Edge](https://zyaochen.github.io/sre-edge/) |
| 分布式算法演进史、22 起跨层大停机逐分钟解剖、50 道开放架构推演题与 TLA+/DES 形式化仿真 | 本书聚焦一线值班排障、定量算术与 Runbook，协议理论、跨层全栈事故、评审推演与形式化仿真外链五卷编外体系 | [分布式算法演进录](https://zyaochen.github.io/distributed-algorithms/)、[世界级生产事故解剖录](https://zyaochen.github.io/outage-anatomy/)、[SRE 架构评审与故障推演](https://zyaochen.github.io/sre-review-drills/)、[可靠性形式化验证与故障仿真](https://zyaochen.github.io/reliability-verification/)、[生产故障现场取证与排障实录](https://zyaochen.github.io/sre-debugging-labs/) |

## 限制

- 事实、默认值与版本号只取公开一手资料：语言运行时官方文档与源码（OpenJDK、Go、CPython、Node.js/V8）、IETF RFC、开源项目 Issue/PR 与各组织公开发布的事故复盘。正文每条事实带内联引用，可直接点开核对。
- 第 5 章案例标题严格标注【公开事故】、【公开事件·审计报告】、【厂商公告】或【示意】。示意场景按机制构造，数字是算例，不对应任何具名组织。
- 算例与 `tools/arith.py` 的 43 个子命令给出的是理论边界和示意参数，正文写明了前提和失效条件；它们不代表任何特定生产系统的实测读数，也不能替代真实流量的压测。
- Runbook 里的命令、参数默认值与内核/运行时行为会随版本演进；涉及摘流、转储、修改 `MALLOC_ARENA_MAX`、调整 `GOMEMLIMIT` 或重启的写操作，上线前先在测试或灰度单副本验证。

---

[目录](./README.md) · 下一篇：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)
