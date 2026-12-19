# RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流

> HTTP 客户端的故障大多发生在请求之下的连接层：HTTP/1.1 的连接池由 Little 定律约束，HTTP/2 与 gRPC 把大量请求压进少数长连接，四层负载均衡只分连接，流控窗口与 TCP 重传也按连接生效。
> 本文拆解 TIME_WAIT 端口耗尽、扩容后新实例分不到请求、跨地域单流吞吐受限与 keepalive 触发 `ENHANCE_YOUR_CALM` 断流四类现场，给出可复算算术与排查清单。

## 核心结论

- **Go 默认每个主机只留 2 条空闲连接**：`net/http` 的 `DefaultMaxIdleConnsPerHost` 是 2，`MaxConnsPerHost` 默认 0 表示不限[[1]](https://pkg.go.dev/net/http)。示意算例里每秒 2000 个请求、并发 100 时，多出来的连接用完即关，约 1960 次/s 新建连接会在客户端留下约 117600 个 TIME_WAIT，是本机可用临时端口数的 4.17 倍。
- **四层负载均衡分的是连接，不是 RPC**：gRPC 的服务端连接管理提案写明，L4 负载均衡器平衡的是 TCP 连接，无法把负载快速挪到新节点[[2]](https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md)；示意算例从 10 台扩到 20 台，不设 `max_connection_age` 时新实例的请求数一直是 0，老实例利用率从 80% 升到 96%；设为 5 分钟后，约 6 分钟内两边都回到 48%。
- **默认流控窗口给单流设了吞吐上限**：HTTP/2 的初始流控窗口是 65,535 字节，窗口小于带宽时延积时接收吞吐受流控限制[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)；按窗口除以 RTT 算，RTT 40 ms 时单流上限 13.1 Mbit/s，200 ms 时 2.6 Mbit/s。grpc-go 默认用 BDP 估计动态放大窗口[[4]](https://github.com/grpc/grpc-go/blob/master/internal/transport/bdp_estimator.go)，手工设置窗口反而会关掉这项功能[[5]](https://github.com/grpc/grpc-go/blob/master/dialoptions.go)。
- **ping 比服务端允许的更勤，连接会被主动关掉**：gRPC 服务端默认要求两次 ping 至少间隔 5 分钟，超过 2 次违规就发送 `GOAWAY`（`ENHANCE_YOUR_CALM`，附带 `too_many_pings`）并立即关闭连接，连接上的在途 RPC 随之失败[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。按 grpc-go 的执法逻辑推算，客户端 `Time` 设 10 s、服务端无数据可发时，第 40 s 断开，客户端把间隔翻倍后仍每 80 s 断一次。
- **TCP 层的队头阻塞 HTTP/2 没有解决**：RFC 9113 明确写着 HTTP/2 不处理 TCP 队头阻塞[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)；示意算例里丢包率 1%、一条连接交织 100 条并发流时，单条流在自己 10 个包的传输期间碰上至少一次丢包等待的概率从独占连接时的 9.56% 升到 99.996%。

本篇是全书「连接与协议」维度的起点。前面八篇讲的是进程内的内存、线程和队列，从这里开始看进程与下游之间的那几条连接：每条连接承载多少并发流（Streams/Conn）、连接在后端之间是否倾斜、一次丢包会挡住多少流（Head-of-Line）、保活探测由谁发起和怎样被执法（Keepalive）。RT-10 接着讲同一批连接的 DNS 解析、TLS 握手与半开连接，RT-11 讲连接上传输的载荷本身。

![长尾与失衡多出在连接层，不在请求本身](assets/09-http-grpc-client-pooling/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | HTTP/1.1 连接池开多大，TIME_WAIT 为什么堆满 | Little 定律；空闲上限与连接关闭方 | `ss -s`、`python3 calc/09.py` |
| 第 2 章 | 扩容后新实例为什么分不到请求 | L4 只分连接；`max_connection_age`、客户端 L7 负载均衡 | 各实例 RPS 与连接数对比 |
| 第 3 章 | 跨地域单流吞吐为什么上不去，丢包为什么拖慢所有请求 | 流控窗口与 BDP；TCP 队头阻塞 | `ss -ti`、`nstat` |
| 第 4 章 | 长连接为什么每隔几十秒被踢一次 | keepalive 执法、ping strike、`GOAWAY` | 客户端日志中的 `too_many_pings` |
| 第 5 章 | 公开案例里这些机制怎样出现 | 连接钉死、滚动重启后不回平、保活误判、上传窗口 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · HTTP/1.1 连接池：一条连接同时只跑一个请求，池的大小由 Little 定律决定

HTTP/1.1 的连接在一个请求完成前不能发下一个，所以客户端要并发就得开多条连接。RFC 9113 在介绍 HTTP/2 的动机时就写明，HTTP/1.0 与 HTTP/1.1 客户端靠多条连接向同一服务器并发请求[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。池太小，请求在客户端排队；池的空闲上限太小，连接用完即关，建连与 TIME_WAIT 成本落在每个请求上；池不设上限，下游一变慢，连接数跟着成倍增长，压力转到服务端的文件描述符上。

### 1.1 单位与口径：KiB、Mbit/s 与均值

本篇的字节数写 KiB 与 MiB（1 KiB = 1024 字节）。HTTP/2 规范的默认窗口是 65,535 字节，比 64 KiB 少 1 字节，grpc-go 文档里写的「64KB」指的也是这个值[[5]](https://github.com/grpc/grpc-go/blob/master/dialoptions.go)，正文统一写 64 KiB 或 65,535 字节。链路带宽写 Mbit/s，按十进制（1 Mbit/s = 10^6 bit/s），与运营商和网卡标称一致。延迟与 RTT 写 ms，本篇的算例都用均值；涉及 P99 时会单独写明分位数。负载写 req/s，gRPC 场景下一个 RPC 记为一个请求。连接数是整数个，不做单位换算。标注「示意」的参数是为了算例假设的，读者用自己服务的观测值替换。

### 1.2 Little 定律：池的工作量是速率乘以延迟

稳态下在途请求数等于到达速率乘以平均停留时间，$`L = \lambda W`$。HTTP/1.1 每条连接同时只承载一个请求，忙碌连接数就等于 $`L`$。示意参数：某客户端每秒向同一个上游主机发 2000 个请求，平均延迟 50 ms。`python3 calc/09.py` 的 `little_pool()` 结果：

- 正常时在途请求 100 个，连接池至少要能同时提供 100 条连接；
- 上游变慢到 500 ms 时，在途请求升到 1000 个，是正常时的 10 倍。

第二个数字说明池的上限有两个作用：正常时够用，异常时止损。池上限定在 100 附近时，上游变慢会让请求在客户端排队，排队时间计入调用方的超时，调用方很快看到超时并触发熔断或降级；不设上限时，客户端会一直新开连接，直到上游被打满。数据库连接池的同类算术见 [DATA-04｜存储引擎｜连接池、执行计划与雪崩保护：Little 定律算池容量、统计失真、计划跳变与 SQL 熔断](https://zyaochen.github.io/sre-data/04-pool-slowquery-overload/)，本篇只讲 HTTP 客户端的差异。

### 1.3 默认值：每主机只留 2 到 5 条

常用 HTTP 客户端的每主机默认值都比上面算出的 100 小一个数量级。

![常用客户端的每主机默认上限只有 2 到 5](assets/09-http-grpc-client-pooling/fig-02.svg)

- Go `net/http`：`DefaultMaxIdleConnsPerHost = 2`；`DefaultTransport` 的 `MaxIdleConns` 为 100、`IdleConnTimeout` 为 90 s；`MaxConnsPerHost` 限制每主机的总连接数（拨号中、活跃、空闲合计），0 表示不限[[1]](https://pkg.go.dev/net/http)。也就是说活跃连接不封顶，空闲连接每主机只留 2 条。
- OkHttp：`Dispatcher` 的 `maxRequests` 默认 64、`maxRequestsPerHost` 默认 5，这两个上限只管异步调用，超出的请求在内存里排队[[7]](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/Dispatcher.kt)；`ConnectionPool` 默认最多保留 5 条空闲连接，空闲 5 分钟后回收[[8]](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt)。
- Apache HttpClient 5：`PoolingHttpClientConnectionManager` 的 `DEFAULT_MAX_CONNECTIONS_PER_ROUTE` 是 5，`DEFAULT_MAX_TOTAL_CONNECTIONS` 是 25[[9]](https://github.com/apache/httpcomponents-client/blob/master/httpclient5/src/main/java/org/apache/hc/client5/http/impl/io/PoolingHttpClientConnectionManager.java)。

OkHttp 与 Apache 的默认值会在客户端排队，症状是调用方延迟高而上游很闲；Go 的默认值不排队，代价落在连接的建立与关闭上，下一节单独算。

### 1.4 空闲上限太小：连接用完即关，TIME_WAIT 堆满临时端口

Go 的 `Transport` 每个主机最多保留 `MaxIdleConnsPerHost` 条空闲连接[[1]](https://pkg.go.dev/net/http)，空闲连接已满时归还的连接不再保留，会被关闭。客户端是主动关闭的一方，这条连接的本地端口要在 TIME_WAIT 里停留 `TCP_TIMEWAIT_LEN`，Linux 源码里这个常量是 60 秒[[10]](https://github.com/torvalds/linux/blob/master/include/net/tcp.h)；Linux 默认的临时端口范围是 32768 到 60999[[11]](https://www.kernel.org/doc/html/latest/networking/ip-sysctl.html)，共 28232 个。

沿用 1.2 节的示意负载（2000 req/s、并发 100），`time_wait_churn()` 按上界模型估算（推断，依据是并发远大于空闲上限时，绝大多数归还的连接都会被关闭，下一个请求就要新建）：

- 需要新建连接约 $`2000 \times (1 - 2/100) = 1960`$ 次/s；
- 每条关闭的连接停留 60 s，TIME_WAIT 约 117600 个，是 28232 个端口的 4.17 倍；
- 对同一个目的 IP 与端口，每秒最多能新建 $`28232 / 60 \approx 470.5`$ 条连接。

![建连需求是端口上限的 4.17 倍](assets/09-http-grpc-client-pooling/fig-03.svg)

需要的建连速率 1960 次/s 远超 470.5 次/s，端口耗尽后 `connect()` 返回 `EADDRNOTAVAIL`，Go 里显示为 `cannot assign requested address`。即使没到这一步，每个请求多出的三次握手（HTTPS 还有 TLS 握手）也会直接加在延迟上。处置顺序是先把 `MaxIdleConnsPerHost` 调到接近并发数（这里约 100），再考虑内核参数；内核文档对 `tcp_tw_reuse` 的说明是默认值 2（只对回环地址启用），并提示不要在没有专家建议时修改[[11]](https://www.kernel.org/doc/html/latest/networking/ip-sysctl.html)。

### 1.5 池不封顶：客户端的连接数变成服务端的文件描述符

另一头是池太大。Go 默认 `MaxConnsPerHost = 0`，OkHttp 的同步调用不受 `Dispatcher` 限制，上游变慢时客户端会按 Little 定律成比例开新连接。示意算例（`server_fd_fanin()`）：200 个客户端 Pod 访问 10 台后端，每个 Pod 正常时 100 条连接，每台后端承接 2000 条；上游延迟从 50 ms 变到 500 ms 时，每个 Pod 升到 1000 条，每台后端承接 20000 条。连接数涨了 10 倍，后端处理能力没变，多出来的连接只带来更多文件描述符、内存缓冲和排队。

所以连接池的上限要按「正常并发 × 可接受的放大倍数」设，超出时让请求在客户端排队并由超时截断。重试会进一步放大这个数，重试预算与 deadline 传播见 [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)。

## 第 2 章 · HTTP/2 与 gRPC 长连接：四层负载均衡只分连接，扩容后新实例分不到请求

HTTP/2 把并发从「多条连接」改成「一条连接上的多条流」，连接数一下降到个位数，连接寿命从秒级变成小时级甚至天级。前一章的建连成本消失了，换来的问题是负载均衡的粒度变粗：四层负载均衡器只在建连时做一次选择，之后这条连接上的所有请求都落到同一个后端。

### 2.1 多路复用：一条连接、上限 100 起步的并发流

RFC 9113 建议客户端对同一主机和端口不要打开多于一条 HTTP/2 连接；`SETTINGS_MAX_CONCURRENT_STREAMS` 初始不设限，规范建议这个值不小于 100[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。gRPC 文档说明，每个 gRPC 通道使用 0 条或多条 HTTP/2 连接，每条连接通常有并发流上限，活跃 RPC 达到上限后，新的 RPC 在客户端排队；高负载场景可以为不同调用开独立通道，或使用通道池[[12]](https://grpc.io/docs/guides/performance/)。Go 的 HTTP/2 客户端有一个开关 `StrictMaxConcurrentRequests`：为 false（默认）时，所有连接都达到并发上限后会新开一条连接；为 true 时新请求阻塞等待[[1]](https://pkg.go.dev/net/http)。

![协议换了，连接数和均衡粒度都跟着变](assets/09-http-grpc-client-pooling/fig-04.svg)

gRPC 的默认负载均衡策略是 `pick_first`，它不做负载均衡，只依次尝试名字解析返回的地址，用第一个连得上的；改用 `round_robin` 才会连接所有地址并轮流发送 RPC[[13]](https://grpc.io/docs/guides/custom-load-balancing/)。Kubernetes 博客 2018 年的文章用一个 Node.js 的 gRPC 示例说明了这一点：服务部署了多个 Pod，CPU 曲线显示只有一个 Pod 在干活，因为 HTTP/2 的所有请求复用一条长连接，建连之后不再有均衡可做。HTTP/1.1 的连接会不断关闭重建，按连接均衡大体可用，所以同样的部署换成 HTTP/1.1 不会出现这个现象[[14]](https://kubernetes.io/blog/2018/11/07/grpc-load-balancing-on-kubernetes-without-tears/)。

### 2.2 算例：从 10 台扩到 20 台，有无 `max_connection_age` 的负载演化

示意参数：客户端通过 L4 负载均衡器（Kubernetes ClusterIP、云厂商 NLB 一类）访问 gRPC 服务；扩容前 10 台实例，总负载 20000 req/s，每台 2000 req/s，单台容量 2500 req/s，利用率 80%。流量增长 20% 到 24000 req/s 后扩容到 20 台。客户端不重启，增长的流量走已有的连接。新连接由 L4 随机或轮询分配，落到老实例和新实例的概率各一半。

服务端连接管理提案定义了 `MAX_CONNECTION_AGE`：连接存活超过这个时长后，服务端发送带 `max_age` 调试数据的 `GOAWAY`，客户端随后重连，每条连接的时长会加上 ±10% 的随机抖动避免重连扎堆。同组参数还包括控制空闲断连的 `MAX_CONNECTION_IDLE` 和给在途 RPC 留收尾时间的 `MAX_CONNECTION_AGE_GRACE`，三者默认都是无限[[2]](https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md)。grpc.io 的 keepalive 指南给出的默认值表与此一致[[15]](https://grpc.io/docs/guides/keepalive/)。

扩容发生时，每条连接的剩余寿命在 0 到 5 分钟之间均匀分布（连接是在不同时刻建立的），到第 $`t`$ 分钟已经重连过一次的比例是 $`\min(t/A, 1)`$，$`A`$ 是带 ±10% 抖动的 5 分钟。`l4_rebalance()` 的结果：

- 不设 `max_connection_age`：老实例每台 2400 req/s，利用率 96%；新实例 0 req/s，直到客户端自己重启。
- 设为 5 分钟，扩容后第 1 分钟：20.1% 的连接重连过，老实例 2159 req/s（86.4%），新实例 241 req/s。
- 第 2 分钟：老实例 1918 req/s，新实例 482 req/s。
- 第 3 分钟：老实例 1678 req/s，新实例 722 req/s。
- 第 4 分钟：老实例 1437 req/s，新实例 963 req/s。
- 第 5 分钟：97.7% 的连接重连过，老实例 1228 req/s，新实例 1172 req/s。
- 第 6 分钟：全部重连过一次，两边都是 1200 req/s，利用率 48%。

![不设连接寿命，新实例一直分不到请求](assets/09-http-grpc-client-pooling/fig-05.svg)

代价是重连。1000 条连接、每条 5 分钟重连一次，整个集群每秒增加 $`1000/300 = 3.33`$ 次握手（`reconnect_cost()`），对大多数服务可以忽略。提案也提醒了两个副作用：大量连接同时关闭会引发重连风暴；连接上如果挂着长时间运行的流式 RPC，`GOAWAY` 只能阻止新 RPC，系统可能退化成很多「老但仍活跃、每条只有少量 RPC」的连接[[2]](https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md)。所以对订阅、watch 一类长流，`MAX_CONNECTION_AGE_GRACE` 要设成有限值，并让客户端在流被关闭后重新订阅。

### 2.3 重连之后仍然不均：连接数太少时的随机偏差

`max_connection_age` 解决的是「新实例永远分不到」，但重连后的分配仍然是按连接随机的。每台后端分到的连接数服从二项分布，`binom_spread()` 按 20 台后端计算：

- 1000 条连接：平均每台 50 条，变异系数 13.8%，最忙一台的期望值约 63.3 条，是平均值的 1.27 倍；
- 100 条连接：平均每台 5 条，变异系数 43.6%，最忙一台约 9.4 条，是平均值的 1.88 倍；
- 40 条连接：平均每台 2 条，变异系数 68.9%，最忙一台约 4.9 条，是平均值的 2.45 倍。

这里的「最忙一台」用独立近似 $`P(\max \le k) \approx P(X \le k)^{20}`$ 计算，是期望值。结论是：客户端实例少、每个客户端只有一条连接时，即使定期重连，单台后端仍可能承担 2 倍左右的平均负载。解决办法是增加每个客户端的连接数（通道池），或者把均衡从连接级移到请求级。

### 2.4 把均衡移到请求级：客户端 L7、代理与 GOAWAY 概率

请求级均衡有三种做法，Kubernetes 博客的文章都列过[[14]](https://kubernetes.io/blog/2018/11/07/grpc-load-balancing-on-kubernetes-without-tears/)：

- 客户端负载均衡：服务用 Headless Service 暴露，DNS 返回所有 Pod 地址，gRPC 客户端用 `round_robin` 对每个地址建连并逐个 RPC 轮转[[13]](https://grpc.io/docs/guides/custom-load-balancing/)。前提是客户端足够新、能感知地址变化，后者见 RT-10 的 DNS 缓存部分。
- 代理：在客户端旁边放一个能识别 HTTP/2 的 L7 代理（sidecar 或网格），由代理按请求均衡。代理侧的 Envoy 配置、空闲超时顺序与 `503 UC` 见 [NET-16｜云原生｜南北网关与东西网格：Gateway API、Envoy、Sidecar 与 Ambient Mesh](https://zyaochen.github.io/sre-network/16-gateway-service-mesh/)。
- 服务端主动断开：除了 `MAX_CONNECTION_AGE`，kube-apiserver 提供 `--goaway-chance`，按概率对请求回 `GOAWAY`，防止 HTTP/2 客户端粘在一台 apiserver 上；客户端其他在途请求不受影响；取值 0（关闭）到 0.02（每 50 个请求一次），建议从 0.001 起步[[16]](https://kubernetes.io/docs/reference/command-line-tools-reference/kube-apiserver/)。`goaway_chance()` 算出平均每 1000 个请求断开一次，一条每秒 20 个请求的连接（示意）平均寿命 50 s；取上限 0.02 时只有 2.5 s。

ClusterIP 在 iptables、IPVS 与 eBPF 实现下为什么都只能分连接，以及 Headless、`MAX_CONNECTION_AGE`、L7 网格三种方案的对比，见 [NET-15｜云原生｜Kubernetes 服务转发：从 iptables、IPVS、nftables 到 eBPF Socket LB](https://zyaochen.github.io/sre-network/15-k8s-service-ebpf/) 第 5 章。采集网关上用 `max_connection_age` 均衡 OTLP 长连接的做法，见 [OBS-03｜信号与采集｜采集网关流水线与背压控制：OTel Collector 批处理、memory_limiter 防 OOM、本地磁盘队列与一致性路由](https://zyaochen.github.io/sre-observability/03-collector-pipeline-backpressure/)。

## 第 3 章 · 流控窗口与 TCP 队头阻塞：一条连接上所有流共享的两道上限

多路复用让一条连接承载上百条流，这条连接的两个属性就成了所有流的公共上限：HTTP/2 的流控窗口决定一个 RTT 内最多有多少未确认的数据，TCP 的按序交付决定一个丢失的段会挡住多少流。

### 3.1 单流吞吐不超过窗口除以 RTT

HTTP/2 连接建立时，新流的初始流控窗口和连接级窗口都是 65,535 字节；流的初始窗口可以用 `SETTINGS_INITIAL_WINDOW_SIZE` 改，连接级窗口只能靠 `WINDOW_UPDATE` 帧放大[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。规范第 5.2.3 节写明：如果接收方不能保证对端的可用窗口始终大于这条连接的带宽时延积，接收吞吐就会被 HTTP/2 流控限制[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。

一个 RTT 里发送方最多发出一个窗口的数据，所以单流吞吐上限是 $`\text{window} / \text{RTT}`$。`window_cap()` 对 65,535 字节的结果：

- RTT 1 ms（同机房）：524.3 Mbit/s；
- RTT 10 ms（同城）：52.4 Mbit/s；
- RTT 40 ms：13.1 Mbit/s；
- RTT 100 ms：5.2 Mbit/s；
- RTT 200 ms（跨洋）：2.6 Mbit/s。

![窗口不变，RTT 越长单流越慢](assets/09-http-grpc-client-pooling/fig-06.svg)

反过来算需要的窗口，就是带宽时延积 BDP。`bdp_examples()`：1 Gbit/s、40 ms 的链路 BDP 是 5.0 MB，即 4.77 MiB，约为默认窗口的 76 倍；10 Gbit/s、100 ms 时是 119.2 MiB。同机房 RTT 在 1 ms 以内时默认窗口很少成为瓶颈，所以这个问题常在服务第一次跨地域部署时才暴露。TCP 本身的 BDP 与接收缓冲自动调节见 [NET-03｜基础｜TCP 传输与拥塞控制：握手挥手、BDP、重传、CUBIC 与 BBR](https://zyaochen.github.io/sre-network/03-tcp-congestion/)，HTTP/2 的窗口叠在 TCP 之上，两者取较小值。

### 3.2 grpc-go 的动态窗口与手工设置的陷阱

gRPC 的实现没有停在默认窗口上。2017 年的 gRPC-Go 性能文章介绍了 BDP 估计：接收方收到数据帧时发一个专用的 BDP ping，统计到收到确认为止收到的字节数，约等于 1.5 倍 BDP，接近当前窗口时就放大窗口；文章称这项改动补上了 gRPC 与 HTTP/1.1 在高延迟网络上的最后一段差距[[17]](https://grpc.io/blog/grpc-go-perf-improvements/)。现行源码里 BDP 估计器的窗口上限 `bdpLimit` 是 16 MiB[[4]](https://github.com/grpc/grpc-go/blob/master/internal/transport/bdp_estimator.go)，按 100 ms RTT 算，单流上限约 1342.2 Mbit/s。

陷阱在配置项上。grpc-go 的 `WithInitialWindowSize` 与 `WithInitialConnWindowSize` 会同时把 `StaticWindowSize` 设为 true，低于 64K 的值会被忽略。`WithStaticStreamWindowSize` 的注释写明，它会关闭连接级动态流控，连接级窗口回落到静态 64KB，除非再用 `WithStaticConnWindowSize` 单独放大；注释同时建议大多数用户不要配置静态窗口，除非运行在内存受限环境[[5]](https://github.com/grpc/grpc-go/blob/master/dialoptions.go)。客户端传输层只有在没设静态窗口时才创建 BDP 估计器[[18]](https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_client.go)。所以「把窗口调到 1 MiB」可能让跨地域吞吐变差：BDP 估计被关掉，连接级窗口停在 64 KiB。

连接级窗口是所有流共享的。`conn_window_share()`：连接级窗口 64 KiB、RTT 10 ms 时，整条连接上限 52.4 Mbit/s，10 条流同时传输时每条只有 5.24 Mbit/s。gRPC-Go 性能文章还记录过一个相关问题：早期实现里连接级窗口的更新依赖应用读取，一条读得慢或不读的流会拖慢甚至卡住同一连接上的其他流，后来把连接级流控与应用读取解耦[[17]](https://grpc.io/blog/grpc-go-perf-improvements/)。服务端也有同样的问题，第 5.4 节 Cloudflare 的上传案例就是接收方缓冲固定在 128 KiB 时发生的。

### 3.3 TCP 队头阻塞：一个段丢失，后面所有流一起等

TCP 按序交付字节流，一个段丢失后，它后面已经到达的数据也要留在内核里，等重传补齐才交给应用。HTTP/2 的多条流交织在同一条 TCP 连接里，所以一个段丢失会让所有数据排在它后面的流一起等待。RFC 9113 在引言里直说这个问题 HTTP/2 没有解决[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。QUIC 把流做进了传输层：丢包时只有数据在丢失包里的流需要等重传，其他流可以继续推进[[19]](https://www.rfc-editor.org/rfc/rfc9000.html)。

![一个段丢失，同连接的 100 条流一起等](assets/09-http-grpc-client-pooling/fig-07.svg)

`hol_stall()` 用一个简化模型估算影响（示意参数：丢包率 1%，每条流的响应 10 个包，一条连接上 100 条流完全交织并发）：

- 每条流独占一条连接（或使用 QUIC）时，只有自己的 10 个包丢失才需要等待，概率 $`1 - 0.99^{10} = 9.56\%`$，期望 0.1 次；
- 100 条流共享一条 TCP 连接时，这条流传输期间整条连接发出约 1000 个包，期望丢失 10 次，碰上至少一次等待的概率 $`1 - 0.99^{1000} = 99.996\%`$。

这是上界模型（推断，依据是完全交织时任何一个段丢失都会挡住其他流排在后面的数据），实际流的到达时间错开时影响更小。每次等待至少一个 RTT（快速重传），触发重传超时时更长。所以丢包高的链路上，把所有流压在一条连接里会让中位数延迟变好，尾部延迟变差。缓解方式在应用侧有两条：为大流量调用开多个通道分散到多条连接；或在客户端与服务端都支持时改用 HTTP/3。QUIC 与 HTTP/3 的协议细节见 [NET-04｜基础｜UDP、QUIC 与应用层握手：DNS 全链路、TLS 1.3 与 HTTP/3](https://zyaochen.github.io/sre-network/04-udp-quic-dns-tls/)。

## 第 4 章 · Keepalive 治理：客户端 ping 太勤，服务端用 GOAWAY 断流

长连接的另一个问题是怎样知道它还活着。TCP 没有写入时，操作系统发现不了对端失联；L4 代理也会断开它认为空闲的连接[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。gRPC 用 HTTP/2 的 PING 帧做保活，RFC 9113 把 PING 定义为测量最小往返时间、判断空闲连接是否仍然可用的机制[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。问题出在客户端与服务端各自的配置不一致。

### 4.1 默认值与执法规则

客户端保活提案（gRFC A8）讲了为什么要限制 ping 频率：一百万部手机每 10 秒发一次 PING，就是 10 万 QPS 的无效负载[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。它定义的默认值与执法规则：

- 客户端 `KEEPALIVE_TIME` 默认无限（不发 ping），低于 10 秒的配置会被提高到 10 秒；`KEEPALIVE_TIMEOUT` 默认 20 秒；`KEEPALIVE_WITHOUT_CALLS` 默认 false，即没有活跃调用时不发 ping[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。
- 服务端 `PERMIT_KEEPALIVE_TIME` 默认 5 分钟，`PERMIT_KEEPALIVE_WITHOUT_CALLS` 默认 false；没有活跃流时允许的 ping 间隔是 2 小时；服务端发出 HEADERS 或 DATA 后清零计数；违规次数超过 `MAX_PING_STRIKES`（2）就判定客户端行为不当[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。
- 对不当行为，服务端发送错误码为 `ENHANCE_YOUR_CALM`、调试数据为 `too_many_pings` 的 `GOAWAY` 并立即关闭连接，连接上进行中的 RPC 全部失败；客户端收到后记录日志，并把这个通道上新连接使用的 `KEEPALIVE_TIME` 翻倍[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。`ENHANCE_YOUR_CALM` 是 HTTP/2 的错误码 0x0b，表示对端的行为可能在制造过多负载[[3]](https://www.rfc-editor.org/rfc/rfc9113.html)。

grpc.io 的 keepalive 指南列出了同样的默认值，并建议避免启用无调用时的 keepalive，客户端的 keepalive 间隔不要配得远低于 1 分钟[[15]](https://grpc.io/docs/guides/keepalive/)。grpc-go 的源码与此一致：服务端默认 `MinTime` 5 分钟、服务端自身的 keepalive 间隔 2 小时、客户端默认超时 20 s[[20]](https://github.com/grpc/grpc-go/blob/master/internal/transport/defaults.go)；`keepalive` 包的文档写明客户端 `Time` 低于 10s 时按 10s 使用，并提醒服务端默认 `MinTime` 是 5 分钟，`Time` 会在服务端因执法断开连接时自动翻倍[[21]](https://pkg.go.dev/google.golang.org/grpc/keepalive)。

### 4.2 模型：服务端没有数据可发时，第 4 次 ping 触发断开

把 grpc-go 服务端 `handlePing` 的逻辑写成可复算的规则[[22]](https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_server.go)：

1. 服务端写出数据或头部后置一个清零标记；之后收到的第一个 ping 只把计数清零，不做检查。
2. 其余 ping 如果距上一个 ping 不足 `MinTime`，计数加 1；没有活跃流且未允许无流 ping 时，门槛换成 2 小时。
3. 计数超过 2（即第 3 次违规）时，发送 `GOAWAY`（`ENHANCE_YOUR_CALM`，`too_many_pings`）并关闭连接。

客户端这边，grpc-go 在 `Time` 时长内没有读到任何数据才发 ping，收到的 ping 确认也算一次读[[18]](https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_client.go)。所以服务端一直不写数据时，客户端每 `Time` 发一次 ping。`strike_sim()` 按上述规则逐个事件模拟（忽略 RTT），`Time` = 10 s、服务端默认 `MinTime` = 5 分钟：

- 第 10 s 的 ping 只清零，第 20 s、30 s、40 s 的 ping 依次计 1、2、3 次违规，第 40 s 收到 `GOAWAY`。一般地，服务端静默时连接在 $`4 \times \text{Time}`$ 时被关闭。
- `Time` = 60 s 也躲不过：服务端静默超过 240 s 就会断开，因为 60 s 小于 5 分钟的门槛。
- `Time` 恰好等于 300 s 时模型里不会违规，但第 5.3 节的社区调查说明，两边配置相等时网络抖动就足以让服务端判定违规。

![Time 10 s、服务端静默，第 40 s 断开](assets/09-http-grpc-client-pooling/fig-08.svg)

服务端定期写数据时，每次写都会让计数重新开始。设服务端每 $`W`$ 秒写一次，两次写之间客户端最多发 $`\lfloor W/\text{Time} \rfloor`$ 个 ping，其中第一个不计，所以断开的条件是 $`W > 4 \times \text{Time}`$。示意：一个订阅流每 60 s 推送一次，`Time` = 10 s 时在推送后第 40 s 断开；`Time` = 20 s 时 4 × 20 s = 80 s 超过 60 s，连接保住。这解释了一个常见现象：同一套配置，推送频繁的流一直正常，冷门的订阅流反复断开。

### 4.3 断流震荡：翻倍一次之后仍每 80 s 断一次

提案要求客户端收到 `too_many_pings` 后把间隔翻倍。grpc-go 的实现是 `2 * ac.dopts.copts.KeepaliveParams.Time`，基数是用户最初配置的值[[23]](https://github.com/grpc/grpc-go/blob/master/clientconn.go)，所以连续收到多次 `GOAWAY`，间隔也只会从 10 s 变到 20 s，不会继续翻倍。`keepalive_oscillation()`：

- 翻倍后 `Time` = 20 s，服务端静默时每 80 s 断开一次，每个通道每小时重连 45 次；
- 1000 个客户端（示意）时，服务端每秒多出 12.5 次建连，每次断开都让这条连接上的在途 RPC 失败、订阅流重新建立。

![翻倍一次后仍每 80 s 断一次流](assets/09-http-grpc-client-pooling/fig-09.svg)

客户端没开 keepalive 也可能触发。grpc/grpc#17667 里，一个没有配置 keepalive 的 Python 客户端（底层是 C-core）被 Java 服务端以 `too_many_pings` 断开[[24]](https://github.com/grpc/grpc/issues/17667)。维护者判断这些 ping 多半是用来估计 BDP 的 ping，可以把 `GRPC_ARG_HTTP2_BDP_PROBE` 设为 0 关掉，但 BDP ping 有助于确定流控窗口，不建议这样做；之后维护者在测试环境里确认，没有收到数据时 C-core 也会发出 BDP ping[[24]](https://github.com/grpc/grpc/issues/17667)。也就是说，第 3 章的动态窗口与本章的保活执法共用同一种帧，排查 `too_many_pings` 时要先确认 ping 来自哪个机制。

### 4.4 配置对齐顺序

按上面的模型，保活配置有四个约束，从容易出问题的一侧开始核对：

1. 客户端 `Time` 不小于服务端 `MinTime`，并留出余量；默认服务端 5 分钟，客户端要更勤，就先改服务端 `MinTime`，再改客户端。
2. 客户端开了 `PermitWithoutStream`（无调用时也 ping），服务端也要开，否则门槛是 2 小时，任何间隔的 ping 都计违规。
3. 客户端 `Time` 要小于链路上 L4 代理的空闲断开时间。A8 写作时引用的数字是 Google Cloud 负载均衡器 10 分钟、AWS ELB 60 秒[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)，现行值以各厂商当前文档为准。
4. 服务端 `MAX_CONNECTION_AGE` 与 keepalive 是两件事：前者用于均衡，后者用于探活，两者都会产生 `GOAWAY`，看日志时用调试数据 `max_age` 与 `too_many_pings` 区分[[2]](https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md)[[6]](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)。

半开连接（对端已失联、本端还以为连着）的发现时间与 `TCP_USER_TIMEOUT`、DNS 变更后的连接刷新放在 RT-10。

验证 HTTP/2 协议协商、握手耗时拆分以及 gRPC 端点健康状态时，可直接运行：

```bash
# Verify HTTP/2 negotiation and break down DNS, TCP, TLS, and TTFB timings
curl --http2 -sS -o /dev/null \
  -w 'http=%{http_version} dns=%{time_namelookup}s conn=%{time_connect}s tls=%{time_appconnect}s ttfb=%{time_starttransfer}s\n' \
  'https://<upstream-host>/<health-path>'
# List exposed gRPC services and probe standard health check over TLS
grpcurl <upstream-host>:443 list
grpcurl -d '{"service":""}' <upstream-host>:443 grpc.health.v1.Health/Check
```

核查客户端 `TIME_WAIT` 端口压力与多路复用连接是否钉在少数老后端上，可执行：

```bash
# Check overall socket state counts and local ephemeral port range
ss -s
sysctl net.ipv4.ip_local_port_range
# Count established connections per remote backend IP:port to detect L4 pinning
ss -tanp | awk '$1=="ESTAB" && $5 ~ /:<port>$/ {print $5}' | sort | uniq -c | sort -nr | head -n 15
```

## 第 5 章 · 典型故障与公开事故：连接钉在先就绪的实例、apiserver 负载不回流、保活误判与上传窗口过小

本章四个案例各对应一个机制：HTTP/1.1 keepalive 让连接钉在先就绪的 Pod 上，HTTP/2 长连接让滚动重启后的负载不再回流，保活参数相等导致误判断流，固定的 HTTP/2 接收缓冲限制上传吞吐。全系列已写过的相邻案例这里只带过。Miro 的 ALB 粘滞 Cookie 不断续期，长时间在线的用户一直钉在老实例上，部分实例承载的用户数是其他实例的 2–3 倍，完整分析见 [CTL-08｜过载与准入｜熔断与异常摘除的动态行为：半开探测、恢复振荡、摘除上限与负载均衡联动](https://zyaochen.github.io/sre-control/08-circuit-breaker-outlier/) 第 5.3 节，那起事故的粘滞来自 Cookie，与本篇的连接粘滞机制不同。HTTP/2 Rapid Reset（CVE-2023-44487）是服务端被流重置洪泛的问题，见 [NET-13｜多数据中心｜边界防护与变更保护机制：DDoS 清洗、SYN Proxy 与全球网络瘫痪复盘](https://zyaochen.github.io/sre-network/13-edge-ddos-outages/)。

### 5.1 【公开事故】Tinder 2019：HTTP keepalive 把连接钉在每轮发布最先就绪的 Pod 上

Tinder 工程博客 2019 年 4 月 17 日发表的迁移总结里记录了这个问题：后端服务迁到 Kubernetes 后，各 Pod 之间负载不均；排查发现，由于 HTTP keepalive，ELB 的连接粘在每次滚动发布中最先就绪的那几个 Pod 上，大部分流量只经过一小部分 Pod[[25]](https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44)。

团队先试了两种缓解：对最严重的服务在新发布时用 100% 的 `MaxSurge`，效果有限，且对大型部署不可持续；人为调高关键服务的资源请求，给同节点的重负载 Pod 留余量，但浪费资源，而且他们的 Node 应用是单线程的，实际只能用 1 个核[[25]](https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44)。最终方案是改用更好的负载均衡：每个 Pod 旁放一个 Envoy sidecar，每个可用区为每个服务部署一组前端 Envoy，前端 Envoy 用 `least_request` 向后端均衡；前端 Envoy 前面仍是 TCP ELB，即使上层的 keepalive 钉在某些 Envoy Pod 上，这些 Pod 也更能承受负载[[25]](https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44)。

这个案例是 HTTP/1.1，机制与第 2 章相同：L4 负载均衡器只在建连时选择一次，keepalive 让连接活得比发布周期还长。滚动发布时先就绪的 Pod 先接到连接，之后的 Pod 只能等新连接。文中没有给出失衡比例和持续时长，本篇不做补充。

### 5.2 【公开事件·审计报告】kubernetes#88567（2020）：滚动重启后最后一台 apiserver 一直偏轻

kube-apiserver 的 `--goaway-chance` 来自 2020 年 3 月 4 日合入、里程碑为 v1.18 的 PR #88567。PR 描述写明：apiserver 与客户端之间用 HTTP2 通信，客户端在不同请求之间总是打到同一台 apiserver，即使前面有负载均衡器请求也不均衡；合入后，新的 `goaway` 过滤器按概率向 HTTP2 客户端发送 `GOAWAY`，在途的 watch 请求不受影响，新请求走新的 TCP 连接[[26]](https://github.com/kubernetes/kubernetes/pull/88567)。

审阅中一位维护者描述了三台 apiserver 逐台重启时观察到的现象：第一台在优雅停机时卸掉全部负载，客户端重连到另外两台；第一台重新启动后几乎没有负载；第二台重启时重复这个过程；最后的结果是第三台承担的负载相对较低，并且永远不会真正回到平衡[[26]](https://github.com/kubernetes/kubernetes/pull/88567)。这是第 2.2 节算例的另一种形态：没有任何机制让已经建立的长连接重新选择后端，每次重启都在重新分配，且分配只取决于重启顺序。

处置就是现在的参数：取值 0 到 0.02，0.001 是建议起点；单台 apiserver 或没有负载均衡器的集群不要开启[[16]](https://kubernetes.io/docs/reference/command-line-tools-reference/kube-apiserver/)。按第 2.4 节的算术，0.001 意味着平均每 1000 个请求换一次连接。

### 5.3 【公开事件·审计报告】grpc-go#2202（2018）：客户端 ping 间隔与服务端门槛相等，抖动就触发 GOAWAY

2018 年 7 月 4 日提交的 grpc-go#2202 中，用户用 gRPC C++ v1.10.0 客户端连接 gRPC-Go v1.12.0 服务端，建立双向流后服务端发出 `GOAWAY`（`ENHANCE_YOUR_CALM`），断开流，客户端重连后又发生[[27]](https://github.com/grpc/grpc-go/issues/2202)。双方的配置是：客户端 keepalive 20 秒、允许无调用时 ping，`GRPC_ARG_HTTP2_MAX_PINGS_WITHOUT_DATA` 设为 0；服务端 `EnforcementPolicy.MinTime` 20 秒、允许无流 ping[[27]](https://github.com/grpc/grpc-go/issues/2202)。

维护者给出的解释是：两边恰好相等时，一点网络抖动就会让服务端认为客户端违规，例如客户端在第 0 s 发 ping、服务端第 0.5 s 收到，客户端第 20 s 再发、服务端第 20.4 s 收到，服务端看到的间隔是 19.9 s，小于 20 s，按违规处理[[27]](https://github.com/grpc/grpc-go/issues/2202)。用户把服务端 `MinTime` 改成 10 秒后不再出现 `GOAWAY`；另一组实验里，保持双方 20 秒、把 `GRPC_ARG_HTTP2_MAX_PINGS_WITHOUT_DATA` 改为 1，`GOAWAY` 也消失了，改回 0 又重现[[27]](https://github.com/grpc/grpc-go/issues/2202)。

对照第 4.2 节的规则：服务端判违规用的是收到 ping 的时刻，客户端发 ping 用的是自己的计时，两者之间的网络时延抖动会让「刚好等于门槛」的间隔落在门槛下方。服务端门槛设成客户端间隔的一半左右，是 issue 里实测有效的做法。

### 5.4 【厂商公告】Cloudflare 2020：HTTP/2 接收缓冲固定在 128 KiB，上传只有 HTTP/1.1 的一半左右

Cloudflare 2020 年 8 月 24 日的文章记录了测速站点上线后收到的反馈：少数上行带宽很高的用户测出的上传速度偏低，HTTP/2 上传有时比 HTTP/1.1 慢很多[[28]](https://blog.cloudflare.com/delivering-http-2-upload-speed-improvements/)。在 200 Mbit/s 带宽、40 ms RTT 的模拟网络上传 10 MB 文件，生产配置下 HTTP/2 的上传速度接近 HTTP/1.1 的一半；在 5 Mbit/s、20 ms 的家用网络上两者几乎相同[[28]](https://blog.cloudflare.com/delivering-http-2-upload-speed-improvements/)。

原因在接收方的流控。他们的 NGINX 里，HTTP/2 流的 `INITIAL_WINDOW_SIZE` 取 `http2_body_preread_size`（默认 64KB，即 RFC 默认值），请求体缓冲取 `client_body_buffer_size`（他们设为 128KB）。HTTP/1.1 的流控交给 TCP，操作系统会按 BDP 自动调节 TCP 接收缓冲；HTTP/2 在应用层用固定大小缓冲做流控，链路 BDP 大于缓冲时上传速度就被限制[[28]](https://blog.cloudflare.com/delivering-http-2-upload-speed-improvements/)。按 `bdp_examples()`，200 Mbit/s × 40 ms 的 BDP 是 1000000 字节，即 976.6 KiB，是 128 KiB 缓冲的 7.6 倍。

手工调大缓冲有效，但最优值随网络变化：40 ms 时 512KB 最好，10 ms 时 256KB 最好，过大又会损害性能。最终方案是仿照 TCP 做自动调节：每个 RTT 用 `tcp_info` 更新 BDP，当 BDP 大于接收窗口的四分之一时把缓冲翻倍；上线后在 7 ms RTT 的生产测试中上传速度提升接近 3 倍，补丁也提交给了 NGINX 上游[[28]](https://blog.cloudflare.com/delivering-http-2-upload-speed-improvements/)。

这是服务端接收方的案例，换到客户端下载方向机制相同：gRPC 客户端是接收方时，它的窗口决定了服务端推送大消息的速度，这也是第 3.2 节不建议手工固定窗口的原因。

## 第 6 章 · Runbook：连接池、长连接失衡与保活断流检查表

线上出现「扩容无效」「跨地域变慢」「长连接周期性断开」「端口耗尽」之一时，按顺序核查：

- [ ] **TIME_WAIT 与临时端口**：用 `ss -s` 看 `timewait`，用 `sysctl net.ipv4.ip_local_port_range` 算端口数。TIME_WAIT 超过端口数的 50%（示意阈值），或日志出现 `cannot assign requested address` 时，先调大客户端每主机空闲连接上限（如 Go 的 `MaxIdleConnsPerHost`）到接近并发数，不先改 `tcp_tw_reuse`。
- [ ] **池容量与排队**：用 `python3 calc/09.py` 的 `little_pool()` 代入实测 req/s 与平均延迟；配置的每主机上限小于算出的并发 → 调大上限；OkHttp 异步调用的 `queuedCallsCount()` 持续大于 0 → 检查 `maxRequestsPerHost`。
- [ ] **池上限与服务端文件描述符**：服务端 `ls /proc/<pid>/fd | wc -l` 对比 `ulimit -n`；客户端未设 `MaxConnsPerHost` 一类上限，且下游变慢时服务端连接数随延迟同比上涨 → 给客户端池设上限并配超时。
- [ ] **各实例负载偏差**：按实例拉 RPS 或 CPU，计算最大值与中位数之比；比值大于 1.5（示意阈值）且偏高的是老实例 → 确认协议是 HTTP/2 或 gRPC、前面是 L4 负载均衡，再看下一项。
- [ ] **连接寿命**：查服务端是否配置 `MaxConnectionAge`（grpc-go `keepalive.ServerParameters`）或等价参数；默认无限 → 设为分钟级（如 5 分钟，按 `l4_rebalance()` 估计恢复时间），同时给 `MaxConnectionAgeGrace` 设有限值。
- [ ] **客户端负载均衡策略**：检查 gRPC 服务配置里的 `loadBalancingConfig`；仍是默认 `pick_first` 且目标是 Headless Service 多地址 → 改用 `round_robin`；目标是单个 VIP → 改用多地址解析或 L7 代理。
- [ ] **连接数是否太少**：统计每个后端的入站连接数 `ss -tn state established '( sport = :<port> )' | wc -l`；平均每台不足 5 条 → 用 `binom_spread()` 估最忙一台的倍数，必要时让客户端开通道池。
- [ ] **单流吞吐与 BDP**：用 `ss -ti dst <ip>` 看 `rtt`，再用 `bdp_examples()` 算 BDP。若 BDP 大于当前流窗口（默认 65,535 字节）且吞吐接近 $`\text{window}/\text{RTT}`$，检查是否设置了 `WithInitialWindowSize` 等静态窗口，去掉后让 BDP 估计生效。
- [ ] **丢包与队头阻塞**：`nstat -az TcpRetransSegs TcpOutSegs` 算重传率；重传率高于 0.1%（示意阈值）且单连接承载大量并发流，尾延迟随之上升 → 把大流量调用拆到多个通道，或评估 HTTP/3。
- [ ] **`too_many_pings`**：客户端日志搜 `ENHANCE_YOUR_CALM` 与 `too_many_pings`；出现即对比客户端 `Time` 与服务端 `MinTime`，客户端更勤 → 先放宽服务端 `MinTime`（降至客户端间隔的一半左右），再调客户端。
- [ ] **无调用 ping 的许可**：客户端 `PermitWithoutStream` 为 true 而服务端为 false → 服务端同步开启，或客户端关闭；客户端没开 keepalive 仍收到 `too_many_pings` 时，按第 4.3 节排查 BDP 探测 ping。
- [ ] **代理空闲超时与重启后的回平**：客户端 keepalive 间隔要小于链路上 L4 代理的空闲断开时间；kube-apiserver 滚动重启后各实例请求量相差超过 1.5 倍（示意阈值）且持续不回平 → 评估 `--goaway-chance=0.001`，单实例或无负载均衡器时不开。

## 延伸阅读

- 本书上一篇：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)，连接池排队之后的进程内队列与背压。
- 本书下一篇：[RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md)，同一批连接的 DNS 刷新、TLS 握手与半开连接。
- 本书：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md)，连接上传输的消息本身。
- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，停机时 `GOAWAY` 与连接排空的顺序。
- [NET-03｜基础｜TCP 传输与拥塞控制：握手挥手、BDP、重传、CUBIC 与 BBR](https://zyaochen.github.io/sre-network/03-tcp-congestion/)：TIME_WAIT、BDP 与重传的协议侧机制。
- [NET-04｜基础｜UDP、QUIC 与应用层握手：DNS 全链路、TLS 1.3 与 HTTP/3](https://zyaochen.github.io/sre-network/04-udp-quic-dns-tls/)：QUIC 怎样去掉跨流的队头阻塞。
- [NET-15｜云原生｜Kubernetes 服务转发：从 iptables、IPVS、nftables 到 eBPF Socket LB](https://zyaochen.github.io/sre-network/15-k8s-service-ebpf/)：ClusterIP 只分连接的转发层原因。
- [NET-16｜云原生｜南北网关与东西网格：Gateway API、Envoy、Sidecar 与 Ambient Mesh](https://zyaochen.github.io/sre-network/16-gateway-service-mesh/)：Envoy 的 HTTP/2 均衡与空闲超时。
- [OBS-03｜信号与采集｜采集网关流水线与背压控制：OTel Collector 批处理、memory_limiter 防 OOM、本地磁盘队列与一致性路由](https://zyaochen.github.io/sre-observability/03-collector-pipeline-backpressure/)：采集网关上的 `max_connection_age`。
- [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)：连接池满时的重试与超时。
- [CTL-08｜过载与准入｜熔断与异常摘除的动态行为：半开探测、恢复振荡、摘除上限与负载均衡联动](https://zyaochen.github.io/sre-control/08-circuit-breaker-outlier/)：负载均衡与异常摘除的联动。
- [DATA-04｜存储引擎｜连接池、执行计划与雪崩保护：Little 定律算池容量、统计失真、计划跳变与 SQL 熔断](https://zyaochen.github.io/sre-data/04-pool-slowquery-overload/)：数据库连接池的同类算术。

## 参考文献

[1] The Go Authors. Package net/http (pkg.go.dev, 2026 年 12 月访问) [https://pkg.go.dev/net/http](https://pkg.go.dev/net/http)

[2] Eric Anderson, gRPC. A9: Server-side Connection Management (2017) [https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md](https://github.com/grpc/proposal/blob/master/A9-server-side-conn-mgt.md)

[3] M. Thomson, C. Benfield (Eds.), IETF. RFC 9113: HTTP/2 (2022) [https://www.rfc-editor.org/rfc/rfc9113.html](https://www.rfc-editor.org/rfc/rfc9113.html)

[4] gRPC Authors. grpc-go internal/transport/bdp_estimator.go (2026 年 12 月访问) [https://github.com/grpc/grpc-go/blob/master/internal/transport/bdp_estimator.go](https://github.com/grpc/grpc-go/blob/master/internal/transport/bdp_estimator.go)

[5] gRPC Authors. grpc-go dialoptions.go (2026 年 12 月访问) [https://github.com/grpc/grpc-go/blob/master/dialoptions.go](https://github.com/grpc/grpc-go/blob/master/dialoptions.go)

[6] Eric Anderson, gRPC. A8: Client-side Keepalive (2017) [https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md](https://github.com/grpc/proposal/blob/master/A8-client-side-keepalive.md)

[7] Square. OkHttp Dispatcher.kt (2026 年 12 月访问) [https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/Dispatcher.kt](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/Dispatcher.kt)

[8] Square. OkHttp ConnectionPool.kt (2026 年 12 月访问) [https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt)

[9] The Apache Software Foundation. HttpClient 5 PoolingHttpClientConnectionManager.java (2026 年 12 月访问) [https://github.com/apache/httpcomponents-client/blob/master/httpclient5/src/main/java/org/apache/hc/client5/http/impl/io/PoolingHttpClientConnectionManager.java](https://github.com/apache/httpcomponents-client/blob/master/httpclient5/src/main/java/org/apache/hc/client5/http/impl/io/PoolingHttpClientConnectionManager.java)

[10] Linux kernel. include/net/tcp.h (2026 年 12 月访问) [https://github.com/torvalds/linux/blob/master/include/net/tcp.h](https://github.com/torvalds/linux/blob/master/include/net/tcp.h)

[11] The Linux Kernel Documentation. IP Sysctl (2026 年 12 月访问) [https://www.kernel.org/doc/html/latest/networking/ip-sysctl.html](https://www.kernel.org/doc/html/latest/networking/ip-sysctl.html)

[12] gRPC Authors. Performance Best Practices (gRPC Guides, 2026 年 12 月访问) [https://grpc.io/docs/guides/performance/](https://grpc.io/docs/guides/performance/)

[13] gRPC Authors. Custom Load Balancing Policies (gRPC Guides, 2026 年 12 月访问) [https://grpc.io/docs/guides/custom-load-balancing/](https://grpc.io/docs/guides/custom-load-balancing/)

[14] William Morgan, Kubernetes Blog. gRPC Load Balancing on Kubernetes without Tears (2018) [https://kubernetes.io/blog/2018/11/07/grpc-load-balancing-on-kubernetes-without-tears/](https://kubernetes.io/blog/2018/11/07/grpc-load-balancing-on-kubernetes-without-tears/)

[15] gRPC Authors. Keepalive (gRPC Guides, 2026 年 12 月访问) [https://grpc.io/docs/guides/keepalive/](https://grpc.io/docs/guides/keepalive/)

[16] Kubernetes Authors. kube-apiserver command line reference (2026 年 12 月访问) [https://kubernetes.io/docs/reference/command-line-tools-reference/kube-apiserver/](https://kubernetes.io/docs/reference/command-line-tools-reference/kube-apiserver/)

[17] Mahak Mukhi, gRPC Blog. 2017-08-22 gRPC-Go performance Improvements (2017) [https://grpc.io/blog/grpc-go-perf-improvements/](https://grpc.io/blog/grpc-go-perf-improvements/)

[18] gRPC Authors. grpc-go internal/transport/http2_client.go (2026 年 12 月访问) [https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_client.go](https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_client.go)

[19] J. Iyengar, M. Thomson (Eds.), IETF. RFC 9000: QUIC: A UDP-Based Multiplexed and Secure Transport (2021) [https://www.rfc-editor.org/rfc/rfc9000.html](https://www.rfc-editor.org/rfc/rfc9000.html)

[20] gRPC Authors. grpc-go internal/transport/defaults.go (2026 年 12 月访问) [https://github.com/grpc/grpc-go/blob/master/internal/transport/defaults.go](https://github.com/grpc/grpc-go/blob/master/internal/transport/defaults.go)

[21] gRPC Authors. Package google.golang.org/grpc/keepalive (pkg.go.dev, 2026 年 12 月访问) [https://pkg.go.dev/google.golang.org/grpc/keepalive](https://pkg.go.dev/google.golang.org/grpc/keepalive)

[22] gRPC Authors. grpc-go internal/transport/http2_server.go (2026 年 12 月访问) [https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_server.go](https://github.com/grpc/grpc-go/blob/master/internal/transport/http2_server.go)

[23] gRPC Authors. grpc-go clientconn.go (2026 年 12 月访问) [https://github.com/grpc/grpc-go/blob/master/clientconn.go](https://github.com/grpc/grpc-go/blob/master/clientconn.go)

[24] ejona86, grpc/grpc. Issue #17667: c-core seems to send aggressive keepalive PING even when not enabled (2019) [https://github.com/grpc/grpc/issues/17667](https://github.com/grpc/grpc/issues/17667)

[25] Chris O'Brien et al., Tinder Tech Blog. Tinder's move to Kubernetes (2019) [https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44](https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44)

[26] answer1991, Kubernetes. PR #88567: add a new filter goaway which could send GOAWAY probabilistically to help balance HTTP2 requests (2020) [https://github.com/kubernetes/kubernetes/pull/88567](https://github.com/kubernetes/kubernetes/pull/88567)

[27] RahulMitra, grpc-go. Issue #2202: KeepAlive: Go bidi stream server sending GOAWAY, ENHANCE_YOUR_CALM to C++ client that has KeepAlive enabled (2018) [https://github.com/grpc/grpc-go/issues/2202](https://github.com/grpc/grpc-go/issues/2202)

[28] Junho Choi, Cloudflare Blog. Delivering HTTP/2 upload speed improvements (2020) [https://blog.cloudflare.com/delivering-http-2-upload-speed-improvements/](https://blog.cloudflare.com/delivering-http-2-upload-speed-improvements/)

---

上一篇：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md) · [目录](./README.md) · 下一篇：[RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md)
