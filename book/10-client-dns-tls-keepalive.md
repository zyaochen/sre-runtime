# RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏

> 出站调用要依次经过名字解析、握手建连、连接池复用与回收：进程内 DNS 缓存时长、连接寿命和空闲超时顺序，直接决定后端换 IP 后的跟随窗口、握手 CPU 代价与半开连接挂起时间。
> 本文拆解 JVM DNS 固化、`ndots:5` 查询放大、关掉 Keep-Alive 引发的握手风暴与中间设备静默丢弃导致的半开黑洞四类现场，给出可复算算术与排查清单。

## 核心结论

- **JVM 默认缓存解析结果 30 s，跟随新 IP 还要再加上连接寿命**：`networkaddress.cache.ttl` 的默认值由实现决定，-1 表示永久缓存[[1]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/net/InetAddress.html)。JDK 21 源码里没有安全管理器时取 30 s，装了安全管理器则永久缓存[[2]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/sun/net/InetAddressCachePolicy.java)；AWS 建议把 JVM 的 TTL 设为 5 s，并提醒有些 Java 配置在 JVM 重启前一直不刷新[[3]](https://docs.aws.amazon.com/sdk-for-java/latest/developer-guide/jvm-ttl-dns.html)。示意算例里集群 DNS 缓存 30 s、JVM 缓存 30 s、连接最长寿命 300 s，摘掉旧 IP 后流量最多还要 360 s 才离开；忙连接不设最长寿命时，这个窗口没有上限。
- **`ndots:5` 让一次外部域名解析发出 8 个查询**：Pod 默认带 3 个搜索域和 `ndots:5`[[4]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)，名字里的点少于 ndots 时先逐个拼上搜索域，最后才查原名[[5]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)。查 `api.example.com` 时前 6 个查询都是 NXDOMAIN，第 7、8 个才有结果，是名字末尾加点时的 4 倍；200 个 Pod 每秒共 2000 次未缓存的外部解析，CoreDNS 要处理 16,000 个查询/s，其中 75% 是 NXDOMAIN（示意）。
- **关掉 Keep-Alive，握手次数多出 15000 倍**：10,000 req/s 的客户端每个请求都要做一次完整 TLS 握手。HAProxy 2025 年在 64 核 Graviton4 上测得 OpenSSL 1.1.1 完整握手约 48000 连接/s[[6]](https://www.haproxy.com/blog/state-of-ssl-stacks)，按每核 750 次线性折算，被调方要多花约 13.3 核（推断）；同样的流量走 200 条、最长寿命 300 s 的连接池，只需 0.67 次握手/s（示意）。每个请求还要多等 2 个 RTT：TCP 1 个，TLS 1.3 完整握手 1 个[[7]](https://www.rfc-editor.org/rfc/rfc8446)。
- **池空闲比防火墙长时，最多 25% 的复用撞上黑洞**：防火墙空闲 300 s 就静默删表项、连接池要 600 s 才回收，平均复用间隔 432.8 s 的连接每次复用都有 25.0% 的概率已经失效（示意模型）。没有读超时的请求要等内核重传 15 次后放弃，至少 924.6 s[[8]](https://docs.kernel.org/networking/ip-sysctl.html)，Cloudflare 的抓包里是 939.5 s[[9]](https://blog.cloudflare.com/when-tcp-sockets-refuse-to-die/)。把池空闲压到 240 s（防火墙的 0.8 倍，示意），这个概率降为 0。
- **两起公开事件对应两类机制**：Stripe 2019 年每小时出现几分钟的 SERVFAIL，60 s 抓包里发往 VPC 解析器的 257,430 个包只回了 61,385 个，平均 1,023 个/s，正好顶在每个网络接口 1,024 包/s 的上限上，客户端与 DNS 服务器两层重试把请求量平均放大了 7 倍[[10]](https://stripe.com/blog/secret-life-of-dns)。kubernetes#87615 里网卡 21 s 就恢复，kubelet 却一直复用失效的连接，直到约 9 点人工重启[[11]](https://github.com/kubernetes/kubernetes/issues/87615)；后来的修复是给所有 client-go 客户端默认打开 HTTP/2 健康检查[[12]](https://github.com/kubernetes/kubernetes/pull/95981)。

本篇是「连接与协议」维度的第二篇。RT-09 讲了连接池该多大、HTTP/2 长连接怎样在后端之间倾斜、保活探测怎样被服务端执法；本篇看同一批连接从生到死的另外三段：建连之前的名字解析（进程内 DNS 缓存与搜索域放大），建连时的握手（Keep-Alive 与 TLS 会话复用），以及连接空闲之后由谁先发现它已经失效（中间设备空闲超时、TCP Keepalive 与读超时）。这几段用到的观测量是 DNS 查询率与 NXDOMAIN 占比、每秒新建连接数与握手数、连接在池里的空闲时长和 Keepalive 探测间隔。DNS 与 TLS 的协议细节见 [NET-04｜基础｜UDP、QUIC 与应用层握手：DNS 全链路、TLS 1.3 与 HTTP/3](https://zyaochen.github.io/sre-network/04-udp-quic-dns-tls/)，本篇只写应用客户端的缓存、复用与清理。

![一次调用要过解析、握手、复用、回收四关](assets/10-client-dns-tls-keepalive/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 后端换了 IP，流量多久才离开旧地址 | 集群缓存、进程缓存与连接寿命叠加；三种解析器的差异 | `GODEBUG=netdns=go+1`、`java.security`、`python3 calc/10.py` |
| 第 2 章 | CoreDNS 的查询为什么是解析次数的好几倍 | `ndots` 与搜索域的查询顺序 | CoreDNS 指标、`tcpdump port 53`、Pod `dnsConfig` |
| 第 3 章 | 关掉 Keep-Alive 后多出多少 CPU 和时延 | 完整握手、会话恢复与 0-RTT 的代价 | 每秒新建连接数、`ss -s`、TLS 库指标 |
| 第 4 章 | 空闲后的第一个请求为什么挂十几分钟 | 中间设备空闲超时、重传上限、`TCP_USER_TIMEOUT`、HTTP/2 ping | `ss -tio`、`conntrack -L`、客户端超时配置 |
| 第 5 章 | 公开事故里解析与连接问题是怎样发生的 | VPC 解析器限速、失效连接复用、JVM TTL、握手风暴 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 解析结果在进程里活多久：DNS 缓存、解析器差异与跟随窗口

摘掉一个后端实例之后，DNS 记录通常很快就更新了，客户端的流量却还会在旧地址上停留一段时间。这段时间由三层缓存决定：集群 DNS 的缓存、进程内的解析缓存，以及已经建好的连接本身。前两层有 TTL，最后一层只要一直有请求就不会过期。

### 1.1 单位与口径：一次解析与一个查询

本篇区分两种计数。一次解析指应用调用一次 `getaddrinfo` 或 `InetAddress.getByName`，速率写 lookups/s；一个查询指线上发出的一个 DNS 问题，A 与 AAAA 各算一个，速率写 查询/s。Stripe 案例里的数字是网络接口上的包数，写 包/s。时间一律写 s 或 ms；RTT 指客户端到服务端的往返时间，示意取同可用区 0.5 ms、跨可用区 2 ms、跨地域 30 ms。概率都是所给模型下的均值。本篇的算例都来自 `python3 calc/10.py`，函数名在正文里点名。

### 1.2 跟随窗口：集群缓存、进程缓存与连接寿命之和

把从端点摘除到流量全部离开旧 IP 的时间叫跟随窗口，它是三项之和：

$$
T_{\text{follow}} = T_{\text{srv}} + T_{\text{app}} + T_{\text{conn}}
$$

$`T_{\text{srv}}`$ 是集群 DNS 让答案最多旧多少秒。Kubernetes 默认的 Corefile 里，`kubernetes` 插件给记录的 TTL 是 30，`cache` 插件也写 30[[13]](https://kubernetes.io/docs/tasks/administer-cluster/dns-custom-nameservers/)；CoreDNS 的 `cache` 参数只限制缓存时长的上限，不会延长记录本身的 TTL，不写参数时成功应答最多缓存 3600 s、否定应答 1800 s，最短缓存 5 s[[14]](https://coredns.io/plugins/cache/)。所以默认集群里这一项不超过 30 s。

$`T_{\text{app}}`$ 是进程内的缓存。JVM 由 `networkaddress.cache.ttl` 控制，文档只说默认值由实现决定，-1 表示永久缓存，解析失败的结果另由 `networkaddress.cache.negative.ttl` 控制，默认 10 s[[1]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/net/InetAddress.html)。JDK 21 的 `InetAddressCachePolicy` 源码给出了实际行为：常量 `DEFAULT_POSITIVE = 30`，没有设置属性且没有安全管理器时用 30 s，装了安全管理器时保持永久缓存[[2]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/sun/net/InetAddressCachePolicy.java)。同一份文档还列出 `networkaddress.cache.stale.ttl`，名字服务查询失败时继续使用过期的记录，值为 0 或不设置时不使用[[1]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/net/InetAddress.html)。纯 Go 解析器的源码里看不到结果缓存，按 `net/dnsclient_unix.go` 直接发包、未按名字缓存应答的路径推断，每次建连都会重新查询[[15]](https://github.com/golang/go/blob/master/src/net/dnsclient_unix.go)，这一项可以记为 0。

$`T_{\text{conn}}`$ 是一条忙连接能活多久。连接池的空闲回收只作用于空闲连接：Go `DefaultTransport` 的 `IdleConnTimeout` 是 90 s，0 表示不限[[16]](https://pkg.go.dev/net/http)；OkHttp 默认最多保留 5 条空闲连接、空闲 5 分钟后关闭[[17]](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt)。一条连接只要每隔几秒就有请求，它就永远不会空闲，也就永远不会被回收，DNS 换了多少次都与它无关。

`follow_window()` 把几种组合算了一遍：

| 组合 | DNS 部分 | 连接寿命 | 跟随窗口 |
|---|---|---|---|
| JVM 30 s，不设最长寿命 | 60 s | 不限 | 无上限 |
| JVM 30 s，max-age 300 s（示意） | 60 s | 300 s | 360 s |
| JVM 5 s，max-age 300 s | 35 s | 300 s | 335 s |
| 纯 Go 解析器，max-age 300 s | 30 s | 300 s | 330 s |
| JVM 5 s，max-age 60 s | 35 s | 60 s | 95 s |

这张表说明了两件事。第一，把 JVM 的 TTL 从 30 s 降到 5 s，跟随窗口只从 360 s 缩到 335 s，因为大头在连接寿命上；第二，不给忙连接设最长寿命，前两项调得再小，窗口也没有上限。

![摘掉旧 IP 后，流量最多还要 360 s 才离开](assets/10-client-dns-tls-keepalive/fig-02.svg)

这个窗口影响的范围比直觉小一些。Kubernetes Service 的 ClusterIP 在扩缩容时不变，端点变化由 kube-proxy 或 eBPF 在节点上处理，详见 [NET-15｜云原生｜Kubernetes 服务转发：从 iptables、IPVS、nftables 到 eBPF Socket LB](https://zyaochen.github.io/sre-network/15-k8s-service-ebpf/)，客户端解析到的地址根本不变。跟随窗口真正起作用的是另外三类目标：Headless Service（DNS 直接返回 Pod IP）、集群外的域名（云数据库、负载均衡器、第三方 API），以及靠改 DNS 做故障切换的服务。

### 1.3 同一份 resolv.conf，三种解析器的行为不同

容器里常见三种解析器：glibc（Go 在 cgo 模式下也走它）、纯 Go 解析器、Alpine 镜像里的 musl。它们读同一份 `/etc/resolv.conf`，行为却有几处不同。

Go 在 Unix 上优先用纯 Go 解析器，理由是阻塞的 DNS 请求只占一个 goroutine，而阻塞的 C 调用要占一个系统线程。以下情况会改用 cgo 解析器：系统不允许程序直接发 DNS 请求（OS X）、设置了 `LOCALDOMAIN` 环境变量（哪怕为空）、`RES_OPTIONS` 或 `HOSTALIASES` 非空、`resolv.conf` 或 `nsswitch.conf` 用到了 Go 解析器没实现的功能。cgo 模式下同时进行的查询限制在 500 个；用 `GODEBUG=netdns=go` 或 `netdns=cgo` 强制选择，`GODEBUG=netdns=go+1` 还会打印选择过程[[18]](https://pkg.go.dev/net)。纯 Go 解析器读 `resolv.conf` 时的默认值是 `ndots` 1、`timeout` 5 s、`attempts` 2，支持 `rotate`、`single-request` 与 `single-request-reopen`[[19]](https://github.com/golang/go/blob/master/src/net/dnsconfig_unix.go)，并且最多每 5 s 检查一次文件是否变化[[15]](https://github.com/golang/go/blob/master/src/net/dnsclient_unix.go)。

glibc 的行为见 `resolv.conf(5)`：最多 3 个 nameserver，按列出的顺序查询；从 2.9 起 A 与 AAAA 并行查询，2.10 起可以用 `single-request` 改为串行；2.25 及以前搜索列表最多 6 个域、共 256 个字符，2.26 起不限[[5]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)。

musl 的差异由它自己的 wiki 列出[[20]](https://wiki.musl-libc.org/functional-differences-from-glibc.html)：

- 多个 nameserver 全部并行查询，取最先到达的应答。这样提高了可靠性，代价是查询量乘以 nameserver 个数（最多 3 个）。
- A 与 AAAA 并行，不能像 glibc 那样用 `single-request` 改为串行。
- 1.1.13 起支持 `search`；点数少于 ndots 的名字和 glibc 一样先拼搜索域，点数不少于 ndots 的名字只查原名，查不到也不回头试搜索域。
- `search` 行超过 256 个字符时整行被忽略。
- 1.2.4 以前不支持 DNS over TCP。

最后一条在 Kubernetes 的排障文档里有对应的提醒：Alpine 3.17 及以前的镜像缺少 TCP 回退，超过 512 字节的 DNS 应答会失败，建议升级到 Alpine 3.18 或以上[[21]](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/)。Go 纯解析器在应答被截断时会改用 TCP 重查[[15]](https://github.com/golang/go/blob/master/src/net/dnsclient_unix.go)。

![同一份 resolv.conf，三种解析器行为不同](assets/10-client-dns-tls-keepalive/fig-03.svg)

这些差异在排障时的用处是：同一个镜像换了基础镜像（Debian 换成 Alpine）或换了构建方式（`CGO_ENABLED=0` 与否），解析行为就可能改变。遇到「只有某几个服务解析慢」的现象，先确认它们用的是哪一种解析器。

### 1.4 忙连接不会空闲过期：给连接一个最长寿命

第 1.2 节的表说明，跟随窗口要有上限，就得给连接一个最长寿命（max-age）。常见做法有三种：

- 服务端主动关。gRPC 服务端的 `MAX_CONNECTION_AGE` 到期后发 GOAWAY，客户端重新解析、重新建连，细节与算例见 [RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md) 第 2.2 节。HTTP/1.1 服务端可以在响应里带 `Connection: close`。服务端统一设置的好处是不依赖每种客户端库都支持。
- 客户端按时间重建。Go 的 `http.Transport` 字段里没有最长寿命一项（推断，依据是 `net/http` 文档列出的 Transport 字段[[16]](https://pkg.go.dev/net/http)），常见替代是定时调用 `CloseIdleConnections()` 或在请求上设置 `Close`；Java 的客户端库多数有连接存活时间的配置项，以所用版本的文档为准。
- 缩短进程缓存，同时保证连接会重建。只把 JVM 的 TTL 调到 5 s 而连接不重建，效果只是第 1.2 节表里 360 s 到 335 s 的差别。

最长寿命越短，重建连接越频繁，握手也越多。第 3 章的算例里 200 条连接、max-age 300 s 时每秒只有 0.67 次握手，可以忽略；max-age 设到几秒量级，就开始接近第 3 章的握手风暴。

## 第 2 章 · 搜索域放大：ndots:5 让一次外部解析变成 8 个查询

第 1 章讲的是缓存让解析太少，本章讲的是搜索域让查询太多。两者经常同时出现：Go 纯解析器不缓存，每次建连都要解析，每次解析在 `ndots:5` 下又会变成 8 个查询。

### 2.1 搜索顺序：点数少于 ndots 时先拼搜索域

Kubernetes 给 Pod 生成的 `resolv.conf` 是这样的[[4]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)：

```
nameserver 10.32.0.10
search <namespace>.svc.cluster.local svc.cluster.local cluster.local
options ndots:5
```

`resolv.conf(5)` 的规则是：点数少于 ndots 的名字，依次拼上每个搜索域去查，直到有一个命中；ndots 默认是 1[[5]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)。Go 的 `nameList` 实现了同样的顺序：点数不少于 ndots 时先查原名再试搜索域，少于 ndots 时先试全部搜索域再查原名；末尾带点的名字只查它自己；超过 254 个字符的候选名直接跳过[[15]](https://github.com/golang/go/blob/master/src/net/dnsclient_unix.go)。每个候选名都同时发 A 与 AAAA，有一个候选名命中就停。

`api.example.com` 只有 2 个点，少于 5，于是先拼 3 个搜索域，每个都得到 NXDOMAIN，最后才查原名：

![查一个外部域名，前 6 个查询都是 NXDOMAIN](assets/10-client-dns-tls-keepalive/fig-04.svg)

一次外部解析的查询数可以写成：

$$
Q = f \times (n_{\text{search}} + 1)
$$

其中 $`f`$ 是地址族个数（A 与 AAAA 时为 2），$`n_{\text{search}}`$ 是搜索域个数。名字末尾加点时 $`Q = f`$，所以放大倍数就是 $`n_{\text{search}} + 1`$。

### 2.2 放大倍数与 CoreDNS 的负载

`ndots_amplification()` 按上面的规则算了几种名字：

| 名字（示例） | 点数 | 搜索域 | 查询数 | 倍数 |
|---|---|---|---|---|
| `api.example.com.`（末尾加点） | 2 | 3 | 2 | 1× |
| `api.example.com`，Pod 设 `ndots:2` | 2 | 3 | 2 | 1× |
| `api.example.com` | 2 | 3 | 8 | 4× |
| `api.example.com`，再多 1 个搜索域 | 2 | 4 | 10 | 5× |
| `api.example.com`，云厂商示例的 5 个搜索域 | 2 | 5 | 12 | 6× |
| `orders`（同命名空间的 Service） | 0 | 3 | 2 | 1× |
| `orders.prod`（另一个命名空间） | 1 | 3 | 4 | 2× |
| `orders.prod.svc.cluster.local`（不加点） | 4 | 3 | 8 | 4× |

5 个搜索域的例子来自 Kubernetes 的排障文档，在 3 个集群搜索域之后又多了 `google.internal` 和 `c.gce_project_id.internal` 两个，文档注明搜索路径因云厂商而异[[21]](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/)。最后一行容易被忽略：集群内的完整域名有 4 个点，仍然少于 5，不加点照样先走 3 轮 NXDOMAIN。

![默认 ndots:5 让外部域名解析放大 4 倍](assets/10-client-dns-tls-keepalive/fig-05.svg)

换算到集群 DNS 上（示意）：200 个 Pod，每个 Pod 每秒 10 次没有命中本地缓存的外部解析，共 2000 lookups/s。`ndots:5` 下 CoreDNS 收到 16,000 个查询/s，末尾加点时只有 4000 个查询/s，多出来的查询全是 NXDOMAIN，占总数的 75%。CoreDNS 会缓存否定应答，所以转发到上游的量没有放大这么多[[14]](https://coredns.io/plugins/cache/)，但 CoreDNS 自己仍要处理每一个查询，客户端也要串行等完前 3 轮才能拿到结果。

如果客户端是关掉了 Keep-Alive 的 Go 服务，每个请求都新建连接，每次建连都解析一次。10,000 req/s 打向一个外部域名，就是 80,000 个查询/s（推断，依据是纯 Go 解析器没有结果缓存，见第 1.2 节）。这个数字在第 3 章的握手算例里还会出现。

串行的几轮查询还放大了丢包的代价。glibc 与 Go 的默认超时都是 5 s、重试 2 次[[5]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)[[19]](https://github.com/golang/go/blob/master/src/net/dnsconfig_unix.go)，8 个查询里任何一个丢了，这次解析就至少多等 5 s。默认超时怎样把单个 DNS 节点的故障变成全站的秒级卡顿，见 NET-04 第 1.2 节。

### 2.3 降低放大：从改名字到改集群

按改动范围从小到大：

- **名字末尾加点**：外部域名写成 `api.example.com.`，只查原名，查询数从 8 个降到 2 个。改之前在测试环境确认 HTTP 客户端怎样处理 Host 头和 TLS SNI 里的末尾点（推断，依据是这个点会随 URL 进入主机名字段，部分服务端或证书校验不接受）。
- **Pod 设 `dnsConfig`**：Kubernetes 允许在 Pod 上用 `dnsConfig.options` 覆盖 `ndots`，文档的例子就是 `ndots:2`[[4]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)。设为 2 之后 `api.example.com` 先查原名；`orders.prod` 这类只有 1 个点的跨命名空间短名仍走搜索域，不受影响。
- **CoreDNS `autopath`**：在服务端补全搜索路径，第一个带搜索域的查询到达时，CoreDNS 自己沿搜索路径找到第一个非 NXDOMAIN 的应答，并加一条 CNAME 指回原名[[22]](https://coredns.io/plugins/autopath/)。客户端少走几轮往返，但 CoreDNS 要为每个查询确认来源 Pod 的命名空间，文档的 Bugs 一节列了已知问题，上线前先读。
- **NodeLocal DNSCache**：每个节点跑一个本地缓存。Kubernetes 文档列出的好处包括绕过 iptables DNAT 和 conntrack、减少 conntrack 竞态，以及避免 UDP DNS 表项占满 conntrack 表；UDP 表项默认要等 `nf_conntrack_udp_timeout` 的 30 s 才过期。此外，节点缓存到 CoreDNS 可以改用 TCP，减少由丢包导致的 30 s（3 次重试加 10 s 超时）DNS 超时[[23]](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/)。conntrack 竞态造成的 5 s 解析毛刺是一起完整的公开案例，见 [NET-21｜索引｜网络排障 Runbook 总表与公开网络事故案例库](https://zyaochen.github.io/sre-network/21-runbook-outage-index/) 第 5.3 节。

还有一处上游限额要记住。AWS 对使用链路本地地址的服务有每秒 1024 个包的限制，Route 53 Resolver 的 DNS 查询、实例元数据服务（IMDS）请求、Amazon Time Sync 的 NTP 请求和 Windows 许可证激活流量合在一起计数，这个配额不能提高[[24]](https://docs.aws.amazon.com/vpc/latest/userguide/AmazonDNS-concepts.html)。集群 DNS 把未命中的查询全部转发给 VPC 解析器时，放大后的查询量就直接压在这个上限上，第 5.1 节是一起真实的例子。

现场核对容器搜索域、`ndots` 配置、解析耗时与节点 conntrack 压力，可执行：

```bash
# Inspect container resolv.conf search domains, ndots, and timeout options
cat /etc/resolv.conf
# Measure DNS query latency and answer TTL directly with dig
dig +stats +noall +answer <upstream-host>
# Check kernel conntrack table occupancy and drop counters on the node
sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max
conntrack -S
```

## 第 3 章 · 握手风暴：关掉 Keep-Alive 后每个请求一次完整握手

连接复用省下的是建连成本：一次 TCP 握手、一次 TLS 握手（含服务端的证书签名和双方的密钥交换），以及建连前的一次解析。Keep-Alive 一关，这些成本按请求数计。

### 3.1 算例：10,000 req/s 的握手 CPU

`handshake_storm()` 的参数：客户端 10,000 req/s，调用一个 TLS 1.3 服务；开 Keep-Alive 时连接池 200 条、每条最长寿命 300 s（示意）。

服务端 CPU 用 HAProxy 2025 年公开的测试做参照：AWS r8g.16xlarge（64 个 Graviton4 核）上，RSA 证书的完整握手，OpenSSL 1.1.1 约 48000 连接/s，OpenSSL 3.0.x 约 21000 连接/s，在 32 线程左右进入平台期[[6]](https://www.haproxy.com/blog/state-of-ssl-stacks)。

- 每核 48000 / 64 = 750 次完整握手/s，10,000 次/s 需要约 13.3 核。这一估算假设握手吞吐随核数线性增长（推断），实测里 OpenSSL 3.0 在 32 线程后已不再增长。
- 如果服务端用的是 OpenSSL 3.0.x，整台 64 核机器的上限约 21000 次/s，10,000 次/s 占掉其中的 47.6%。OpenSSL 3.0 为什么在多核上扩展不上去，见 [RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md) 第 5.2 节。
- 开着 Keep-Alive 时，新建连接只来自到期重建：200 / 300 = 0.67 次/s。两者相差 15000 倍。

调用方同样付出代价：每次握手都要做密钥交换和证书链校验，用的还是业务进程自己的 CPU。纯 Go 解析器下每次建连还要解析一次，第 2.2 节算过，外部域名在 `ndots:5` 下就是 80,000 个查询/s。

![关掉 Keep-Alive，握手次数多出 15000 倍](assets/10-client-dns-tls-keepalive/fig-06.svg)

Keep-Alive 被关掉的方式往往很隐蔽：Go 的 `Transport.DisableKeepAlives` 设为 true 时每条连接只发一个请求[[16]](https://pkg.go.dev/net/http)，请求或响应头里带了 `Connection: close` 也会立即断连。Node.js 的 `http.globalAgent` 从 v19.0.0 起才默认启用 Keep-Alive 并带 5 s 超时[[25]](https://nodejs.org/api/http.html)，更早版本需要显式打开。还有一种情况是 Keep-Alive 开着但连接用不上，见第 3.4 节。

### 3.2 额外时延：每个请求多等 2 到 3 个 RTT

新连接在发出第一个请求之前要等的往返数：TCP 握手 1 个；TLS 1.3 完整握手 1 个；TLS 1.2 完整握手 2 个；TLS 1.3 用 PSK 恢复会话但不发早期数据时仍是 1 个；TLS 1.3 的 0-RTT 把请求放在第一个 TLS 报文里，只剩 TCP 的 1 个[[7]](https://www.rfc-editor.org/rfc/rfc8446)。复用连接是 0。`handshake_storm()` 按三档 RTT（示意）算出：

| RTT | TLS 1.3 完整握手 | TLS 1.2 完整握手 | TLS 1.3 0-RTT |
|---|---|---|---|
| 0.5 ms（同可用区） | +1.0 ms | +1.5 ms | +0.5 ms |
| 2 ms（跨可用区） | +4.0 ms | +6.0 ms | +2.0 ms |
| 30 ms（跨地域） | +60 ms | +90 ms | +30 ms |

同可用区里多出的 1 ms 看起来不多，但它加在每一个请求上，P50 会整体右移；跨地域调用每个请求多 60 ms 以上，通常已经超过了一次调用本身的处理时间。这个模型没有算握手的计算时间，服务端 CPU 吃紧时（第 3.1 节）排队时间会再叠加上去。

超时也要按新连接来算。Go `DefaultTransport` 的拨号超时是 30 s、TLS 握手超时 10 s[[16]](https://pkg.go.dev/net/http)，都比多数请求的截止时间长；请求级的截止时间怎样向下游传递，见 [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)。

### 3.3 会话恢复与 0-RTT：省下签名，省不下往返

会话恢复让客户端带着上次握手得到的票据（TLS 1.3 里叫 PSK）重新连接，服务端不用再做证书签名。它的边界有四条。

第一，客户端要有地方存票据。Go `crypto/tls` 只有在 `Config.ClientSessionCache` 不为 nil 且没有设置 `SessionTicketsDisabled` 时才尝试恢复[[26]](https://github.com/golang/go/blob/master/src/crypto/tls/handshake_client.go)，缓存用 `NewLRUClientSessionCache(capacity)` 创建[[27]](https://pkg.go.dev/crypto/tls)；不显式配置，就每次都是完整握手。JDK 的 JSSE 默认有会话缓存，`javax.net.ssl.sessionCacheSize` 默认 20480 条；客户端在 TLS 1.2 及以前默认发送会话票据扩展；服务端缓存的会话和无状态票据默认 86400 s（24 小时）内可用[[28]](https://docs.oracle.com/en/java/javase/21/security/java-secure-socket-extension-jsse-reference-guide.html)。

第二，票据有寿命。RFC 8446 规定服务端给出的票据寿命不超过 604800 s（7 天），客户端也不得缓存超过 7 天[[7]](https://www.rfc-editor.org/rfc/rfc8446)。

第三，恢复省的是签名，不一定省密钥交换，也不省往返。RFC 8446 定义了两种 PSK 模式：`psk_ke` 只用 PSK，`psk_dhe_ke` 仍要做一次 (EC)DHE 交换[[7]](https://www.rfc-editor.org/rfc/rfc8446)。无论哪种，不发早期数据时都还是 1 个 RTT。所以在图 6 里，「关闭 + 会话恢复」一列的额外时延仍是 2 RTT。

第四，0-RTT 有重放风险。RFC 8446 写明 0-RTT 数据不具备前向安全，并且不保证跨连接不被重放[[7]](https://www.rfc-editor.org/rfc/rfc8446)，只适合幂等请求。服务端怎样用 `425 Too Early` 和单次消费窗口挡住重放，多实例之间怎样轮换票据密钥，见 [SEC-02｜密码与证书｜TLS 1.3 与双向 mTLS 工程：握手时延与 CPU 开销、Session Ticket 轮换、0-RTT 重放与密码套件治理](https://zyaochen.github.io/sre-security/02-tls-mtls-handshake/)。

这四条合起来的结论是：会话恢复能缓解握手风暴的 CPU，解决不了时延，而且依赖客户端配置和服务端票据密钥的共享。握手风暴的根治办法还是让连接被复用。

### 3.4 Keep-Alive 开着，连接也可能用不上

四个常见原因：

- **响应体没读完就关**：Go 的文档写明，响应体既没有读到 EOF 又没有关闭时，底层 Transport 可能无法复用这条连接[[16]](https://pkg.go.dev/net/http)。只看状态码、不读响应体的代码，在错误响应上最容易漏掉。
- **服务端先关**：Node.js 服务端的 `server.keepAliveTimeout` 默认 5000 ms[[25]](https://nodejs.org/api/http.html)，而 OkHttp 客户端的空闲连接默认保留 5 分钟[[17]](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt)，Go 是 90 s[[16]](https://pkg.go.dev/net/http)。客户端从池里取出一条服务端正在关闭的连接，请求就会收到 RST 或 EOF。规则是客户端的池空闲时长短于服务端的 Keep-Alive 时长，服务端的又短于中间设备的空闲超时，让关闭总是从最内层先发生。
- **池太小**：并发超过池的空闲上限时，多出来的连接用完就关，留下大量 TIME_WAIT，见 RT-09 第 1.4 节。
- **协议不支持**：HTTP/1.0 客户端、某些代理和健康检查器默认每个请求一条连接。

第 4 章还会讲到一个反方向的原因：为了躲开空闲后的失效连接，有人直接关掉 Keep-Alive，结果把问题换成了第 3.1 节的握手风暴。

## 第 4 章 · 半开连接：空闲超时错位让复用撞进黑洞

半开连接指一端已经不认这条连接，另一端还以为它连着。对客户端最危险的一种，是连接路径上的 NAT 或防火墙因为空闲超时删掉了表项，两端的进程都正常，但之后的报文被静默丢弃，不会有 RST 回来。

### 4.1 中间设备的空闲超时：静默丢弃与回 RST

RFC 5382 要求 NAT 在无法判断 TCP 连接两端是否还活着时，已建立连接的空闲超时不得小于 2 小时 4 分钟[[29]](https://www.rfc-editor.org/rfc/rfc5382)。这个数字是配合 TCP Keepalive 的默认间隔定的：RFC 的理由是应用按默认频率每 2 小时发一次 Keepalive，NAT 就能被动确认连接还活着，多出的 4 分钟留给在途报文穿过 NAT。Linux 的默认值正是这样：`tcp_keepalive_time` 2 小时，之后每 75 s 探测一次，共 9 次[[8]](https://docs.kernel.org/networking/ip-sysctl.html)，从最后一个报文到判定连接失效要 7200 + 9 × 75 = 7875 s。

云上的设备往往短得多。AWS NAT 网关上空闲 350 s 及以上的连接会超时，之后再用这条连接的一方会收到 RST（不是 FIN）；AWS 给的办法是保持流量，或在实例上把 TCP Keepalive 设到 350 s 以下[[30]](https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-troubleshooting.html)。回 RST 的设备反而好处理：请求立刻失败，客户端重试一次就换了新连接。真正麻烦的是静默丢弃的设备，报文进去没有任何回音。

TCP Keepalive 要在 socket 上打开才生效，开了之后的默认间隔又是 7200 s，远长于 AWS NAT 的 350 s 和下面算例里的 300 s。Go 是例外：`net.Dialer` 的 `KeepAlive` 为 0 时用默认的 15 s，负数才关闭[[18]](https://pkg.go.dev/net)，`DefaultTransport` 设的是 30 s[[16]](https://pkg.go.dev/net/http)。用默认配置的 Go 客户端，空闲连接每 30 s 就有探测报文经过中间设备，会刷新多数有状态设备的空闲计时（推断，依据是这类设备按报文刷新表项的空闲时间）。

### 4.2 黑洞概率：防火墙 300 s 对连接池 600 s

`idle_blackhole()` 的设定（示意）：防火墙空闲 300 s 后静默删表项；客户端连接池空闲 600 s 才回收；连接上没有 TCP Keepalive，或者探测间隔长于 300 s；同一条连接两次使用之间的间隔服从均值为 $`g`$ 的指数分布。

复用时撞上黑洞，等价于这次间隔落在 300 s 与 600 s 之间：间隔短于 300 s，表项还在；长于 600 s，连接池已经先把连接关了，会新建连接。

$$
P_{\text{dead}} = e^{-300/g} - e^{-600/g}
$$

![防火墙先删了表项，无读超时的请求至少挂 924.6 s](assets/10-client-dns-tls-keepalive/fig-07.svg)

| 平均复用间隔 g | 复用时已失效的概率 | 每条连接每小时使用次数 | 每小时撞上次数 |
|---|---|---|---|
| 60 s | 0.7% | 60 | 0.4 |
| 200 s | 17.3% | 18 | 3.1 |
| 1000 s | 19.2% | 3.6 | 0.7 |
| 3600 s | 7.4% | 1 | 0.1 |

对 $`g`$ 求导，概率在 $`g^* = (600 - 300) / \ln 2 = 432.8`$ s 时最大，为 25.0%。这个形状解释了第 4 个问题里「流量高的时段一切正常」：忙连接（间隔 60 s）几乎碰不到 300 s 的空闲，流量很低的连接（间隔 3600 s）大多已被池回收；风险集中在间隔几百秒的中间地带，也就是夜间、周末或低频调用的下游。

把池的空闲上限压到防火墙的 0.8 倍，即 240 s（示意），任何间隔下概率都是 0：连接在防火墙删表项之前就被池关掉了。另一条路是让 TCP Keepalive 的间隔短于 300 s，在空闲期内持续刷新表项。

![池空闲比防火墙长时，最多 25% 的复用撞上黑洞](assets/10-client-dns-tls-keepalive/fig-08.svg)

### 4.3 撞上之后挂多久：重传上限与 TCP_USER_TIMEOUT

撞上黑洞的请求，报文会一直重传。Linux 的 `tcp_retries2` 默认 15，按指数退避，假设的超时是 924.6 s，这是实际超时的下界[[8]](https://docs.kernel.org/networking/ip-sysctl.html)。Cloudflare 2019 年的实验里，数据报文重传 15 次，在 15:39.500 处报 `ETIMEDOUT`，即 939.5 s[[9]](https://blog.cloudflare.com/when-tcp-sockets-refuse-to-die/)。kubernetes PR #95981 的描述里也写了同一个量级：一条断掉的 TCP 连接可能停留 15 分钟才被关闭[[12]](https://github.com/kubernetes/kubernetes/pull/95981)。

应用如果没有读超时，这个请求就挂满十五分钟以上，占着一个线程或协程。Go 的 `http.Client.Timeout` 为 0 时表示不设超时[[16]](https://pkg.go.dev/net/http)，`DefaultClient` 就是这样。

内核层面的办法是 `TCP_USER_TIMEOUT`。它从 Linux 2.6.37 起可用，单位是毫秒，规定已发送的数据最多可以多长时间未被确认，超过就强制关闭连接并向应用返回 `ETIMEDOUT`[[31]](https://man7.org/linux/man-pages/man7/tcp.7.html)。Cloudflare 的实验确认，设置了它之后 `tcp_retries2` 被忽略；它也会和 Keepalive 相互作用，设置它以后 `TCP_KEEPCNT` 不再起作用。Cloudflare 的建议是打开 TCP Keepalive，并把 `TCP_USER_TIMEOUT` 设为 `TCP_KEEPIDLE + TCP_KEEPINTVL × TCP_KEEPCNT`[[9]](https://blog.cloudflare.com/when-tcp-sockets-refuse-to-die/)。取 30 s（示意）时，撞上黑洞的请求最多挂 30 s，而不是至少 924.6 s。

把三种情况放在一起，一次撞上黑洞的代价是：没有任何超时，至少 924.6 s；设了 `TCP_USER_TIMEOUT` 30 s（示意），约 30 s；设了更短的请求级读超时，就是那个读超时，之后客户端丢弃这条连接、新建一条重试。第 4.2 节的表里，间隔 200 s 的连接每小时撞上 3.1 次，每次的代价落在哪一档，取决于这里的设置。

### 4.4 HTTP/2 与 gRPC：在应用层探测连接

HTTP/2 和 gRPC 让很多请求共用一条连接，一条失效连接会拖住所有请求，所以它们有自己的 ping。Go 的 `net/http` 在 `HTTP2Config` 里提供两项：`SendPingTimeout` 指连接上多久收不到任何帧就发 ping 做健康检查，为 0 时不检查；`PingTimeout` 指 ping 多久没有回应就关闭连接，为 0 时用默认的 15 s[[16]](https://pkg.go.dev/net/http)。也就是说，健康检查默认是关着的。client-go 在 PR #95981 之后默认 `ReadIdleTimeout` 30 s、`PingTimeout` 15 s[[12]](https://github.com/kubernetes/kubernetes/pull/95981)，失效连接大约 45 s 内被发现，第 5.2 节是它要修的那起事件。gRPC keepalive 的参数和服务端执法规则见 RT-09 第 4 章。

把本章与第 3.4 节的几条超时合起来，从内到外的顺序是：

1. 客户端连接池的空闲回收，短于服务端的 Keep-Alive 时长；
2. 服务端的 Keep-Alive 时长，短于路径上所有中间设备的空闲超时；
3. 如果做不到第 1、2 条，就让 TCP Keepalive 或 HTTP/2 ping 的间隔短于中间设备的空闲超时；
4. 无论前面怎样，每个请求都有读超时，socket 上有 `TCP_USER_TIMEOUT` 或等价的应用层探测，让撞上黑洞的代价有上限。

验证对端 TLS 会话恢复是否生效以及核对内核 TCP 重传与保活默认值，可直接运行：

```bash
# Probe TLS session resumption across 5 consecutive handshakes (look for Reused)
openssl s_client -connect <upstream-host>:443 -servername <upstream-host> -reconnect </dev/null 2>/dev/null \
  | grep -E 'New,|Reused,|Protocol|Cipher'
# Inspect kernel TCP retransmission limit and keepalive sysctl defaults
sysctl net.ipv4.tcp_retries2 net.ipv4.tcp_keepalive_time net.ipv4.tcp_keepalive_intvl net.ipv4.tcp_keepalive_probes
```

## 第 5 章 · 典型故障与公开事故：VPC 解析器限速、kubelet 复用失效连接、JVM 不刷新 DNS 与握手风暴

本章四个案例分别对应前四章的机制：查询放大与上游限额、失效连接复用、进程内 DNS 缓存、关掉 Keep-Alive 后的握手风暴。全系列已写过的相邻案例这里只带过：Kubernetes UDP DNS 的 conntrack 竞态 5 s 毛刺见 NET-21 第 5.3 节；HTTP Keep-Alive 把连接钉在最先就绪的 Pod 上（Tinder 2019）见 RT-09 第 5.1 节；OpenSSL 3.0 的锁让 TLS 握手吞吐减半见 RT-07 第 5.2 节。

### 5.1 【公开事故】Stripe 2019：反向解析把 VPC 解析器顶到每接口 1,024 包/s 的上限

Stripe 的 Jeff Jo 在 2019 年 5 月的博客里复盘了这次问题[[10]](https://stripe.com/blog/secret-life-of-dns)。Stripe 运行一组 Unbound DNS 服务器，按域名把查询转发到不同上游，其中一部分转给 AWS 的 VPC 解析器；每台主机上也跑一个本地 Unbound，多一层缓存。

现象：每小时有几分钟，集群的 DNS 服务器对一小部分内部请求返回 SERVFAIL。`unbound-control dump_requestlist` 显示大量 PTR 查询在等 VPC 解析器 `10.0.0.2`。按 60 s 一个文件持续抓包后发现，每小时的尖峰期间，发往 VPC 解析器的请求里 90% 是对 `104.16.0.0/12` 网段 IP 的反向解析，大多返回 SERVFAIL。对照 Hadoop 作业的起止时间，来源是一个分析网络活动日志、对其中 IP 做反向解析的作业。

关键数字：一个 60 s 的抓包周期里，DNS 服务器向 VPC 解析器发了 257,430 个包，只收到 61,385 个回复，平均 1,023 个/s；AWS 对 VPC 解析器的限制是每个网络接口 1,024 包/s。`stripe_vpc_resolver()` 复算：发送 4290.5 包/s，回复 1023.1 包/s，76.2% 的请求没有回应，发送量是上限的 4.2 倍。

放大来自两层重试：每台主机上的本地缓存解析器等不到回复就超时重试，客户端对每个失败的反向解析发了 5 次请求；DNS 服务器自己也在重试，请求量平均被放大 7 倍。为了看见这个上限，Stripe 在 iptables 的 OUTPUT 链上加了一条匹配 VPC 解析器地址的规则，跳到单独的 `VPC_RESOLVER` 链，每秒读一次包计数上报为 `vpc_resolver.packet_count`，确认了 SERVFAIL 的尖峰与发包过多的时段重合。

修复利用了「限额按网络接口计」这一点：在 Hadoop 节点的本地 Unbound 上加两条转发规则，`10.in-addr.arpa.`（私网地址）和 `.in-addr.arpa.`（其余反向解析）都直接发给 VPC 解析器，不再全部经过 DNS 服务器那几个接口。两条规则分开，是因为 Unbound 按转发规则分别计算重试超时，私网反向解析快、公网反向解析慢，分开后互不影响。改完之后每小时的尖峰消失了。

和本篇机制的对应：这是第 2 章「查询放大压在上游限额上」的真实形态，放大的来源是重试而不是搜索域，但落点相同，都是 AWS 每秒 1024 个包的链路本地服务限额[[24]](https://docs.aws.amazon.com/vpc/latest/userguide/AmazonDNS-concepts.html)。教训有两条：把上游限额做成指标（Stripe 用的是 iptables 计数）；客户端的解析超时与重试次数决定了上游变慢时的放大倍数。

### 5.2 【公开事件·审计报告】kubernetes#87615（2020）：网卡 21 s 恢复，kubelet 的连接坏到人工重启

这是一份社区 issue 及其修复 PR，不是厂商复盘，以下事实都取自原帖、维护者回复和 PR 描述[[11]](https://github.com/kubernetes/kubernetes/issues/87615)[[12]](https://github.com/kubernetes/kubernetes/pull/95981)。

报告者刚把生产集群升级到 1.17.2。1 月 28 日 01:31:16，一台裸金属节点的 bond 网卡被内核判定为断开，01:31:37 重新获得载波，前后 21 s。01:31:44 起，kubelet 的所有 watch 关闭，随后开始出现 `write tcp ...: use of closed network connection` 错误，请求一直发不出去。网络早已恢复，apiserver 和其他节点都正常，但 kubelet 一直没有自愈，直到约 9 点人工重启 kubelet。原帖按小时统计了这条错误：01 点 9757 条，02 到 08 点每小时 20,600 多条（约 2 万条），09 点 16655 条，10 点 3 条。

维护者的判断是，如果根因是「HTTP/2 复用失效的连接」，重启 kubelet 就能解决，这与报告相符；他提到早先有 PR 建议调小 `TCP_USER_TIMEOUT` 来缓解，并在 Go 的 `x/net/http2` 里提交了客户端连接健康检查。最终的修复是 PR #95981「Enables HTTP/2 health check」，2020 年 11 月 17 日合入，维护者说明它进入 1.20 并回合到 1.19。PR 让所有通过 client-go 创建的客户端默认打开 HTTP/2 健康检查：连接上 30 s 没有收到任何帧就发 ping，15 s 内没有回应就关闭连接；可以用环境变量 `HTTP2_READ_IDLE_TIMEOUT_SECONDS` 和 `HTTP2_PING_TIMEOUT_SECONDS` 调整，前者设为 0 即关闭。PR 描述给出的动机是：没有健康检查时，断掉的传输层连接可能在 HTTP/2 连接池里停留很久，发往同一主机的请求都失败，一条断掉的 TCP 连接可能停留 15 分钟。

![网卡 21 s 就恢复，kubelet 却坏到人工重启](assets/10-client-dns-tls-keepalive/fig-09.svg)

和本篇机制的对应：这是第 4 章的应用层版本。HTTP/2 客户端把所有请求压在一条连接上，这条连接失效后池子不知道，请求就不断落在它上面；网络恢复不会让旧连接复活。修复方式正是第 4.4 节的第 4 条，在应用层加探测，让失效的发现时间有上限（30 s + 15 s）。用 Go `net/http` 自己写 HTTP/2 客户端的服务，`SendPingTimeout` 默认为 0，同样需要显式打开。

### 5.3 【厂商公告】AWS SDK for Java：把 JVM 的 DNS TTL 设为 5 s

AWS SDK for Java 的开发者指南专门有一节讲 JVM 的 DNS 缓存[[3]](https://docs.aws.amazon.com/sdk-for-java/latest/developer-guide/jvm-ttl-dns.html)：JVM 会把 DNS 解析结果缓存一段时间；AWS 资源的 DNS 记录会不时变化，建议把 JVM 的 TTL 设为 5 s，这样资源换了 IP 之后应用能重新查询拿到新地址。指南还说，有些 Java 配置里 JVM 的默认 TTL 是永不刷新，直到 JVM 重启，在此期间资源换了 IP，应用就一直用不了，只能手动重启。设置位置是 Java 8 的 `$JAVA_HOME/jre/lib/security/java.security` 或 Java 11 及以上的 `$JAVA_HOME/conf/security/java.security`，属性是 `networkaddress.cache.ttl`。

「永不刷新」对应第 1.2 节的源码行为：装了安全管理器时，JDK 的默认值是永久缓存[[2]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/sun/net/InetAddressCachePolicy.java)。按 `follow_window()` 算，TTL 从 30 s 改到 5 s，配合 300 s 的连接最长寿命，跟随窗口从 360 s 降到 335 s；连接最长寿命也降到 60 s，才降到 95 s。只改 TTL 不管连接，收益有限。

### 5.4 【示意】为躲开失效连接关掉 Keep-Alive，换来一场握手风暴

以下为按机制构造的示意场景，数字为算例。

一个服务调用外部的 TLS 1.3 API，流量 10,000 req/s，客户端是用纯 Go 解析器的 Go 程序，跑在 `ndots:5` 的 Pod 里。夜间偶尔有请求卡住十几分钟，排查后怀疑是连接复用出了问题，于是有人在共享的 HTTP 客户端配置里把 `DisableKeepAlives` 设为 true。

第二天高峰，被调方的 CPU 比前一天多出约 13 核，接近第 3.1 节算出的 13.3 核；集群 DNS 的查询量多出约 80,000 个/s，大半是 NXDOMAIN；调用方的 P50 跨可用区多了约 4 ms（TLS 1.3 完整握手 2 RTT，RTT 2 ms）。夜间卡住的问题仍然存在，只是换了形式：每个新连接的 TCP 握手偶尔也会遇到丢包。

排查顺序：先看每秒新建连接数（`ss -s` 的连接计数变化或客户端库指标）与请求数之比，接近 1 就是没有复用；再看 CoreDNS 的查询率和 NXDOMAIN 占比。恢复的做法是重新打开 Keep-Alive，然后按第 4.4 节处理原来的问题：池空闲改到 240 s，短于路径上 300 s 的防火墙空闲超时；请求设读超时；HTTP/2 打开 ping 健康检查。

和本篇机制的对应：第 4 章的问题用第 3 章的代价去换，是这一类改动最常见的路径。半开连接的根治在超时对齐，关掉复用只是把偶发的长尾换成了持续的 CPU 和时延开销。

## 第 6 章 · Runbook：DNS 缓存、握手与连接生命周期检查表

- [ ] **确认解析器类型**：Go 服务设 `GODEBUG=netdns=go+1` 启动一次看日志，或检查构建参数 `CGO_ENABLED`；镜像基础是 Alpine 时 `ldd --version` 确认 musl 版本。musl 早于 1.2.4（Alpine 3.17 及以前）且 DNS 应答可能超过 512 字节 → 升级基础镜像。
- [ ] **JVM 的 DNS TTL**：`jcmd <pid> VM.system_properties | grep networkaddress` 并检查 `java.security`；值为 -1，或启用了安全管理器且未设置 → 显式设为 5 到 30 s（AWS 建议 5 s），同时处理第 1.4 节的连接寿命。
- [ ] **跟随窗口**：把集群 DNS 缓存、进程缓存和连接最长寿命填入 `python3 calc/10.py` 的 `follow_window()`；结果超过后端摘流排空时间，或为「无上限」→ 给连接设最长寿命，如服务端 `MAX_CONNECTION_AGE` 或 `Connection: close`。
- [ ] **旧 IP 仍有流量**：在被摘除的实例或其所在节点上 `ss -tn state established '( sport = :<port> )'`；摘除超过跟随窗口后仍有连接 → 找到对端进程，检查它的 DNS 缓存与连接复用。
- [ ] **ndots 放大**：先执行 `kubectl exec <pod> -- cat /etc/resolv.conf`，再用 CoreDNS 的 `coredns_dns_requests_total` 与 `coredns_dns_responses_total{rcode="NXDOMAIN"}` 算 NXDOMAIN 占比。占比超过 50%（示意阈值）时，外部域名末尾加点，或给该工作负载设 `dnsConfig` 的 `ndots:2`。
- [ ] **上游解析器限额**：在 AWS 上按网络接口统计发往 VPC 解析器的包速率（可仿照 Stripe 用 iptables 计数）；超过 1024 包/s 的 70%（示意阈值）→ 打开 NodeLocal DNSCache 或按反向解析等类型分散到各节点直连。
- [ ] **握手率**：对比每秒新建连接数与每秒请求数（客户端库指标，或 `ss -s` 两次采样之差）；新建连接数超过请求数的 1%（示意阈值）→ 检查 `DisableKeepAlives`、`Connection: close`、未读完的响应体和池的空闲上限。
- [ ] **握手 CPU**：服务端火焰图里签名与密钥交换函数占比超过 20%（示意阈值）→ 先恢复客户端复用；无法恢复时再考虑会话恢复（Go 显式设置 `ClientSessionCache`）和 ECDSA 证书，握手库版本按 RT-07 第 5.2 节核对。
- [ ] **空闲时长顺序**：逐一列出客户端池空闲（如 Go `IdleConnTimeout`、OkHttp keepAlive）、服务端 Keep-Alive（如 Node.js `keepAliveTimeout`）和路径上 NAT 或防火墙的空闲超时。顺序不是「客户端 < 服务端 < 中间设备」时，把客户端池空闲压到中间设备空闲的 0.8 倍以下（示意）。
- [ ] **半开连接现场**：`ss -tio state established dst <ip>` 看 `retrans`、`timer:(on,...)`；对端或中间设备上 `conntrack -L -d <ip>` 查表项是否还在。本端有重传、中间设备已无表项 → 按第 4.2 节确认空闲超时错位。
- [ ] **重传上限与 TCP_USER_TIMEOUT**：`sysctl net.ipv4.tcp_retries2 net.ipv4.tcp_keepalive_time`；`tcp_retries2` 为 15 且客户端没有请求级读超时 → 先加读超时，再按 Cloudflare 的建议设置 `TCP_USER_TIMEOUT`（示意 30 s）。
- [ ] **HTTP/2 健康检查**：Go 客户端检查 `HTTP2Config.SendPingTimeout`，client-go 检查 `HTTP2_READ_IDLE_TIMEOUT_SECONDS` 是否被设为 0；为 0 或未设置，且连接经过有空闲超时的设备 → 打开 ping 健康检查（client-go 默认 30 s + 15 s）。

## 延伸阅读

- 本书上一篇：[RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md)，连接池大小、`MAX_CONNECTION_AGE` 与 gRPC keepalive 执法。
- 本书下一篇：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md)，连接上传输的载荷本身。
- 本书：[RT-07｜并发与过载｜锁争用、死锁与并发退化：互斥锁护航、读写锁饥饿、原子伪共享与无锁陷阱](./07-lock-contention-false-sharing.md)，OpenSSL 3.0 握手吞吐的锁问题。
- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，摘流排空时间与本篇跟随窗口的对齐。
- [NET-04｜基础｜UDP、QUIC 与应用层握手：DNS 全链路、TLS 1.3 与 HTTP/3](https://zyaochen.github.io/sre-network/04-udp-quic-dns-tls/)：DNS 与 TLS 1.3 的协议机制，默认解析超时的放大。
- [NET-03｜基础｜TCP 传输与拥塞控制：握手挥手、BDP、重传、CUBIC 与 BBR](https://zyaochen.github.io/sre-network/03-tcp-congestion/)：重传与 RTO 退避。
- [NET-05｜基础｜Linux 内核网络栈：Ring Buffer、NAPI、软中断、conntrack 与 Socket 队列](https://zyaochen.github.io/sre-network/05-linux-netstack/)：conntrack 表项与超时。
- [NET-15｜云原生｜Kubernetes 服务转发：从 iptables、IPVS、nftables 到 eBPF Socket LB](https://zyaochen.github.io/sre-network/15-k8s-service-ebpf/)：ClusterIP 背后的端点更新。
- [NET-21｜索引｜网络排障 Runbook 总表与公开网络事故案例库](https://zyaochen.github.io/sre-network/21-runbook-outage-index/)：conntrack 竞态导致的 DNS 5 s 毛刺。
- [SEC-02｜密码与证书｜TLS 1.3 与双向 mTLS 工程：握手时延与 CPU 开销、Session Ticket 轮换、0-RTT 重放与密码套件治理](https://zyaochen.github.io/sre-security/02-tls-mtls-handshake/)：票据密钥轮换与 0-RTT 防重放。
- [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)：重试放大与截止时间传递。

## 参考文献

[1] Oracle. InetAddress, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/net/InetAddress.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/net/InetAddress.html)

[2] OpenJDK. InetAddressCachePolicy.java, jdk21u source (2023) [https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/sun/net/InetAddressCachePolicy.java](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/sun/net/InetAddressCachePolicy.java)

[3] Amazon Web Services. Set the JVM TTL for DNS name lookups, AWS SDK for Java 2.x Developer Guide (2026) [https://docs.aws.amazon.com/sdk-for-java/latest/developer-guide/jvm-ttl-dns.html](https://docs.aws.amazon.com/sdk-for-java/latest/developer-guide/jvm-ttl-dns.html)

[4] The Kubernetes Authors. DNS for Services and Pods (2026) [https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)

[5] Michael Kerrisk et al.. resolv.conf(5), Linux manual page (2026) [https://man7.org/linux/man-pages/man5/resolv.conf.5.html](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)

[6] Willy Tarreau, William Lallemand. The state of SSL stacks, HAProxy Blog (2025) [https://www.haproxy.com/blog/state-of-ssl-stacks](https://www.haproxy.com/blog/state-of-ssl-stacks)

[7] E. Rescorla. RFC 8446: The Transport Layer Security (TLS) Protocol Version 1.3 (2018) [https://www.rfc-editor.org/rfc/rfc8446](https://www.rfc-editor.org/rfc/rfc8446)

[8] The Linux Kernel Documentation. IP Sysctl (2026) [https://docs.kernel.org/networking/ip-sysctl.html](https://docs.kernel.org/networking/ip-sysctl.html)

[9] Marek Majkowski. When TCP sockets refuse to die, Cloudflare Blog (2019) [https://blog.cloudflare.com/when-tcp-sockets-refuse-to-die/](https://blog.cloudflare.com/when-tcp-sockets-refuse-to-die/)

[10] Jeff Jo. The secret life of DNS packets: investigating complex networks, Stripe Blog (2019) [https://stripe.com/blog/secret-life-of-dns](https://stripe.com/blog/secret-life-of-dns)

[11] kubernetes/kubernetes. (1.17) Kubelet won't reconnect to Apiserver after NIC failure (use of closed network connection), Issue #87615 (2020) [https://github.com/kubernetes/kubernetes/issues/87615](https://github.com/kubernetes/kubernetes/issues/87615)

[12] Chao Xu. Enables HTTP/2 health check, kubernetes/kubernetes PR #95981 (2020) [https://github.com/kubernetes/kubernetes/pull/95981](https://github.com/kubernetes/kubernetes/pull/95981)

[13] The Kubernetes Authors. Customizing DNS Service (2026) [https://kubernetes.io/docs/tasks/administer-cluster/dns-custom-nameservers/](https://kubernetes.io/docs/tasks/administer-cluster/dns-custom-nameservers/)

[14] CoreDNS Authors. cache plugin (2026) [https://coredns.io/plugins/cache/](https://coredns.io/plugins/cache/)

[15] The Go Authors. net/dnsclient_unix.go, Go source (2026) [https://github.com/golang/go/blob/master/src/net/dnsclient_unix.go](https://github.com/golang/go/blob/master/src/net/dnsclient_unix.go)

[16] The Go Authors. Package net/http (2026) [https://pkg.go.dev/net/http](https://pkg.go.dev/net/http)

[17] Square. ConnectionPool.kt, OkHttp source (2026) [https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt](https://github.com/square/okhttp/blob/master/okhttp/src/commonJvmAndroid/kotlin/okhttp3/ConnectionPool.kt)

[18] The Go Authors. Package net (2026) [https://pkg.go.dev/net](https://pkg.go.dev/net)

[19] The Go Authors. net/dnsconfig_unix.go, Go source (2026) [https://github.com/golang/go/blob/master/src/net/dnsconfig_unix.go](https://github.com/golang/go/blob/master/src/net/dnsconfig_unix.go)

[20] musl libc. Functional differences from glibc (2026) [https://wiki.musl-libc.org/functional-differences-from-glibc.html](https://wiki.musl-libc.org/functional-differences-from-glibc.html)

[21] The Kubernetes Authors. Debugging DNS Resolution (2026) [https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/)

[22] CoreDNS Authors. autopath plugin (2026) [https://coredns.io/plugins/autopath/](https://coredns.io/plugins/autopath/)

[23] The Kubernetes Authors. Using NodeLocal DNSCache in Kubernetes Clusters (2026) [https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/)

[24] Amazon Web Services. Understanding Amazon DNS, Amazon VPC User Guide (2026) [https://docs.aws.amazon.com/vpc/latest/userguide/AmazonDNS-concepts.html](https://docs.aws.amazon.com/vpc/latest/userguide/AmazonDNS-concepts.html)

[25] OpenJS Foundation. HTTP, Node.js Documentation (2026) [https://nodejs.org/api/http.html](https://nodejs.org/api/http.html)

[26] The Go Authors. crypto/tls/handshake_client.go, Go source (2026) [https://github.com/golang/go/blob/master/src/crypto/tls/handshake_client.go](https://github.com/golang/go/blob/master/src/crypto/tls/handshake_client.go)

[27] The Go Authors. Package crypto/tls (2026) [https://pkg.go.dev/crypto/tls](https://pkg.go.dev/crypto/tls)

[28] Oracle. Java Secure Socket Extension (JSSE) Reference Guide, Java SE 21 Security Developer's Guide (2023) [https://docs.oracle.com/en/java/javase/21/security/java-secure-socket-extension-jsse-reference-guide.html](https://docs.oracle.com/en/java/javase/21/security/java-secure-socket-extension-jsse-reference-guide.html)

[29] S. Guha et al.. RFC 5382: NAT Behavioral Requirements for TCP (2008) [https://www.rfc-editor.org/rfc/rfc5382](https://www.rfc-editor.org/rfc/rfc5382)

[30] Amazon Web Services. Troubleshoot NAT gateways, Amazon VPC User Guide (2026) [https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-troubleshooting.html](https://docs.aws.amazon.com/vpc/latest/userguide/nat-gateway-troubleshooting.html)

[31] Michael Kerrisk et al.. tcp(7), Linux manual page (2026) [https://man7.org/linux/man-pages/man7/tcp.7.html](https://man7.org/linux/man-pages/man7/tcp.7.html)

---

上一篇：[RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md) · [目录](./README.md) · 下一篇：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md)
