# RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱

> 发版和缩容期的 502 毛刺集中在进程启停的两个窗口：新 Pod 就绪时 JIT、连接池和缓存仍处于冷态，旧 Pod 收到 `SIGTERM` 时转发代理尚未摘完流量。将端点收敛、在途排空与遥测刷出串联落入 `terminationGracePeriodSeconds` 预算，让新 Pod 按预热节奏慢启动接流，并严格隔离三种探针语义，即可把这两个窗口算清楚。

## 核心结论

- **SIGTERM 与摘流同时出发，preStop 也占 grace**：kubelet 启动优雅停机时，控制面并行评估是否将 Pod 从 EndpointSlice 摘除[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。grace 倒计时在 `preStop` 执行前就开始，默认 30 s[[2]](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)。示意算例中，最慢代理收敛 P99 为 10 s，`preStop` 下界取 12 s，加排空 5 s 与遥测刷出 3 s 共串联 20 s，默认 30 s 仍余 10 s。
- **应用框架的停机默认值会和 Pod 的默认值叠加**：Go `Server.Shutdown` 第一步即关闭全部监听[[3]](https://pkg.go.dev/net/http)。Spring Boot 默认开启优雅停机[[4]](https://docs.spring.io/spring-boot/reference/web/graceful-shutdown.html)，每阶段默认最多等 30 s[[5]](https://docs.spring.io/spring-boot/appendix/application-properties/index.html)，与 Pod 默认 grace 相同。叠上 12 s 的 `preStop` 后最坏达 45 s，超出的 15 s 会被 `SIGKILL` 截断。
- **就绪不等于跑得动**：HotSpot 从解释执行经 C1 到 C2 依次走过启动、预热与峰值三阶段[[6]](https://openjdk.org/jeps/544)。示意算例中新 Pod 冷容量为稳态 30%，瞬时接满 80 req/s 会过载 42.9 s、6.9% 请求超时。60 s 线性慢启动能将失败降至 0，但慢启动短于 120 s 预热时仍有 2.2% 失败；且全部端点同为新实例时，Envoy 慢启动不生效[[7]](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/slow_start)。
- **liveness 只回答「这个进程要不要重启」**：Kubernetes 文档写明设计不当的 liveness 探针会引发级联故障[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)，Spring Boot 文档也写明 liveness 不应依赖外部系统健康检查[[9]](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html)。示意算例中 liveness 查数据库把 45 s 数据库中断拉长到 89.3 s，丢请求数是只查自身时的 1.44 倍。
- **两类失败在公开复盘里都出现过**：GitLab Pages 在每次部署、缩容和 Pod 终止时均返回 502，根因是 Dockerfile 用了 shell 形式 `CMD`，Workhorse 收不到 `SIGTERM` 并在第 30 s 被 `SIGKILL`[[10]](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/)。NRE Labs 的 etcd 静态 Pod 因 liveness 探针失败被反复重启，累计达 183 次[[11]](https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/)。

本篇落在全书「执行与幂等」维度的「有效排空窗口」上。RT-13 把这个窗口用在消息消费者的再均衡上，本篇把它用在每一次发版和缩容上：进程退出前要把手上的请求、连接和遥测处理完，进程启动后要等运行时和缓存热起来再接满流量。窗口算错的后果与幂等缺失相同，都是一次例行变更变成一串用户可见的错误。

![零中断发布要让进程依次走完五步，每步都有时间上限](assets/17-graceful-shutdown-startup-probes/fig-01.svg)

图中第 2 步的「权重从 10% 爬坡」是 Envoy 慢启动的最小权重默认值，第 3.3 节展开；停机侧三步共用默认 30 s 的 grace，第 1.3 节给出预算式。

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 滚动发布时 502 窗口从哪来、`preStop` 和 grace 设多大 | 终止链与摘流链并行；停机预算式 | `kubectl get endpointslice`、`python3 calc/17.py` |
| 第 2 章 | 收到 `SIGTERM` 后进程按什么顺序停 | `Connection: close`、`GOAWAY`、各框架停机接口、遥测刷出 | 框架停机日志、`ps -o pid,cmd` |
| 第 3 章 | 新 Pod 刚就绪为什么超时集中 | 分层 JIT、冷连接池与缓存、慢启动权重 | Envoy `slow_start_config`、`python3 calc/17.py --measure` |
| 第 4 章 | 探针怎样把一次下游抖动放大成全量重启 | 三种探针的失败动作、默认判定时间、重启退避 | `kubectl describe pod`、`RESTARTS` 计数 |
| 第 5 章 | 公开事故里这些机制怎样出现 | PID 1 收不到信号、liveness 重启循环 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 停机时序：SIGTERM 与端点摘除并行，502 窗口由最慢的代理决定

删除一个 Pod 时，Kubernetes 同时启动两条互不等待的链：kubelet 这条负责让容器退出，EndpointSlice 这条负责让流量不再进来。应用收到 `SIGTERM` 的时刻和最后一个代理停止转发的时刻之间没有先后保证，这段差值就是 502 窗口。

### 1.1 两条链同时出发

先统一本章口径。时间单位用 s；分位数写成 P99、P99.9，指 100 次、1000 次里只有 1 次超过该值；「收敛时间」指从 Pod 进入终止状态到最后一个转发方（kube-proxy、Ingress 控制器、Service Mesh 边车、外部负载均衡）不再向它发新请求的时间，取各转发方中最慢者的 P99。

Kubernetes 文档描述的终止过程是：API Server 把 Pod 标记为终止，kubelet 看到后开始本地停机，先执行 `preStop`，再向容器内 1 号进程发 `TERM` 信号。与此同时，控制面评估是否将该 Pod 从 EndpointSlice 中摘除[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。grace 到期仍有容器运行时，运行时直接发 `SIGKILL`；若 `preStop` 到期仍未结束，kubelet 仅一次性多给 2 s[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。生命周期钩子文档补充了两处细节：grace 倒计时在 `PreStop` 执行前就开始，而 `PreStop` 执行完才会发 `TERM`[[2]](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)。因此 `preStop` 时长直接从 grace 中扣除，没有额外时间。

摘流这条链也有版本差异。终止中的端点在 EndpointSlice 中的 `ready` 恒为 `false`，这是为兼容 1.26 之前的版本。需要在终止期继续排空流量的转发方，可读取 `serving` 条件判断它是否仍能服务[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。提供 `terminating` 与 `serving` 字段的特性门 `EndpointSliceTerminatingCondition` 于 1.26 进入 GA；kube-proxy 处理终止中端点的 `ProxyTerminatingEndpoints` 于 1.28 进入 GA[[12]](https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates-removed/)。kube-proxy、IPVS 与 eBPF 数据面消费这些字段的细节见 [NET-15｜云原生｜Kubernetes 服务转发：从 iptables、IPVS、nftables 到 eBPF Socket LB](https://zyaochen.github.io/sre-network/15-k8s-service-ebpf/)，本篇只聚焦应用进程侧。

![SIGTERM 与端点摘除同时出发，代理收敛前新请求照样到达](assets/17-graceful-shutdown-startup-probes/fig-02.svg)

公开资料对这件事的描述并不一致。Google Cloud 博客 2018 年的「terminating with grace」把终止过程写成顺序列表，第 1 步写 Pod 摘除后不再收新流量；但同篇又写明 grace 倒计时与 `preStop`、`SIGTERM` 并行，Kubernetes 不等 `preStop` 跑完[[13]](https://cloud.google.com/blog/products/containers-kubernetes/kubernetes-best-practices-terminating-with-grace)。按 2026 年官方文档[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)，第 1 步的「不再收新流量」仅在全部转发方收敛后才成立。Learnk8s 2024 年文章直接指出删除 Pod 后各事件并行开始，建议开头留 15 s 照常服务，让端点移除传遍 kube-proxy、Ingress 控制器与 CoreDNS，必要时加到 20–25 s，且这段等待计入 30 s grace[[14]](https://learnk8s.io/graceful-shutdown)。Ravelin 工程师在 2019 年也记录了 API 层迁入 GKE 后偶发 502 的排查：Ingress 收敛慢于 Service，Pod 在 Ingress 摘除前已收到 `SIGTERM`[[15]](https://philpearl.github.io/post/k8s_ingress/)。

### 1.2 一收到 SIGTERM 就关监听会怎样

Go 标准库的 `Server.Shutdown` 文档写得很直接：它先关闭全部打开的监听，再关闭全部空闲连接，然后无限期等待活跃连接变空闲再关闭[[3]](https://pkg.go.dev/net/http)。在信号处理函数里直接调用它，监听套接字在第 0 s 即关闭，未收敛转发方发来的新连接收到 `connection refused`，代理将其译为 502 或 503。同一文档还提醒：调用 `Shutdown` 后 `ListenAndServe` 立即返回 `ErrServerClosed`，主函数必须等待 `Shutdown` 返回再退出，否则在途请求也会被截断[[3]](https://pkg.go.dev/net/http)。

Spring Boot 的情况类似。Actuator 文档停机阶段表明确，进入优雅停机后 Readiness 变为 `REFUSING_TRAFFIC`，新请求被拒，在途请求继续处理[[9]](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html)。Jetty、Reactor Netty 与 Tomcat 会在网络层停止接受新请求[[4]](https://docs.spring.io/spring-boot/reference/web/graceful-shutdown.html)。因此框架的「优雅停机」只管在途请求，管不了收敛窗口，收敛窗口必须靠 `preStop` 在信号前补足。

立即关监听会丢多少请求，可以粗算。设单个 Pod 承接 $`\lambda_{pod}`$ = 200 req/s（req/s 指每秒请求数），各转发方在 0 到 $`T_{converge}`$ = 10 s 之间均匀完成摘除，尚未收敛的比例从 1 线性降到 0：

$$
N_{fail} \approx \lambda_{pod}\int_0^{T_{converge}}\Big(1-\frac{t}{T_{converge}}\Big)dt = \frac{\lambda_{pod}\,T_{converge}}{2} = \frac{200\times 10}{2} = 1000
$$

单个 Pod 终止丢约 1000 个请求，20 个副本滚动一轮约 20000 个（示意，见 `calc/17.py` 的 `naive_close_errors()`）。实际分布取决于最慢转发方，Ingress 和外部负载均衡通常拖在最后（推断，依据是上面 Ravelin 与 Learnk8s 的描述）。

### 1.3 停机预算式：三段串联落进同一个 grace

把停机拆成三段串联：`preStop` 等收敛，进程排空在途请求，排空后刷出遥测、关闭连接池。三段都从同一个 grace 里扣，于是有：

$$
T_{preStop} \ge 1.2\,T_{converge,P99},\qquad T_{grace} \ge \big(T_{preStop} + T_{drain,P99.9} + T_{flush}\big)\times(1+m)
$$

其中 $`T_{drain,P99.9}`$ 取在途请求时长的 P99.9，$`T_{flush}`$ 是遥测导出与连接池关闭的上限，$`m`$ 是余量，示意取 20%，grace 结果向上取整到 5 s。`shutdown_budget()` 给出两组示意参数的结果：

| 场景（示意） | 收敛 P99 | preStop 下界 | 排空 P99.9 | flush | 串联 | ×1.2 | grace 取值 |
|---|---|---|---|---|---|---|---|
| A：普通 API | 10 s | 12 s | 5 s | 3 s | 20 s | 24 s | 25 s，默认 30 s 够用 |
| B：大文件上传 | 10 s | 12 s | 20 s | 3 s | 35 s | 42 s | 45 s，需显式调大 |

场景 A 在默认 30 s 下还余 10 s。场景 B 的串联已经超过 30 s，不调大 grace 时，最长的那批上传请求会在第 30 s 被 `SIGKILL` 截断。

框架默认值叠加的问题出在场景 A 上。Spring Boot 的 `spring.lifecycle.timeout-per-shutdown-phase` 默认 30 s[[5]](https://docs.spring.io/spring-boot/appendix/application-properties/index.html)，即框架愿意等待在途请求的上限。`preStop` 睡 12 s 后框架才收到信号，若真有请求拖满上限，最坏耗时达 12 + 30 + 3 = 45 s，超出默认 grace 15 s；框架实际可用的排空窗口只有 30 − 12 = 18 s（`spring_default_overrun()`）。从时间线看，第 12 s 开始的排空要到第 42 s 才会被框架放弃，第 30 s 的 `SIGKILL` 会先到。可行做法是把框架排空上限设成 $`T_{drain,P99.9}`$，再按上式反推 grace，让三个参数出自同一条式子。

![preStop 12 s、排空 5 s、flush 3 s 串联，落在默认 30 s 之内](assets/17-graceful-shutdown-startup-probes/fig-03.svg)

`preStop` 写法也有版本边界。`sleep` 动作由 kubelet 执行，不依赖镜像内是否有 `sleep` 二进制[[2]](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)。特性门 `PodLifecycleSleepAction` 在 1.29 为 Alpha，1.30 起 Beta 默认开启，1.34 进入 GA[[16]](https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates/)。钩子投递语义为至少一次[[2]](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)，`exec` 形式的 `preStop` 若带副作用（如向注册中心注销）必须支持重入。缩容期 grace 与 HPA 稳定窗口、节点缩容的配合见 [CTL-09｜伸缩与编排｜自动扩缩控制环：HPA 算法与稳定窗口、KEDA 事件驱动、节点扩缩时延与冷启动](https://zyaochen.github.io/sre-control/09-autoscaling-loops/)。

## 第 2 章 · 排空：停接新请求、送走在途请求、刷出遥测

`preStop` 结束、`SIGTERM` 到达时，大部分转发方已经收敛，剩下的风险在长连接上：连接还开着，客户端会继续往上面发请求，与 Service 的端点列表无关。

### 2.1 HTTP/1.1：Connection: close 与空闲连接的竞态

RFC 9112 定义的 `close` 连接选项表示发送方会在这个响应完成后关闭连接；发出 `close` 的服务端不再处理这个连接上的后续请求[[17]](https://www.rfc-editor.org/rfc/rfc9112.html)。排空期给每个响应带上 `Connection: close`，客户端会在下一次请求时重新建连，重新经过已经收敛的负载均衡。Ravelin 那篇文章的建议也是这样：收到 `SIGTERM` 后继续服务，在响应头里设置 `Connection: close`，并让 grace 长于负载均衡重新编程的时间[[15]](https://philpearl.github.io/post/k8s_ingress/)。

空闲的 keep-alive 连接没有响应可带，只能由服务端直接关闭。RFC 9112 承认这里有竞态：客户端可能恰好在服务端决定关闭空闲连接的同时开始发送新请求[[17]](https://www.rfc-editor.org/rfc/rfc9112.html)。这类请求在客户端看来是连接被重置，非幂等请求不能自动重试。由此可以推出一个配置约束（推断，依据是上述竞态）：上游代理的空闲连接超时要短于后端服务器的 keep-alive 超时，让关闭总由代理一侧先发起。Node.js 的 `server.keepAliveTimeout` 默认 5000 ms[[18]](https://nodejs.org/api/http.html)，若前面的代理把空闲连接留得更久，竞态窗口就落在后端关闭的那一刻。

Node.js 的 `server.close()` 停止接受新连接，并关闭没有在发请求、也没有在等响应的连接；v19.0.0 起它在返回前就关闭空闲连接，`closeIdleConnections()` 在 v18.2.0 加入[[18]](https://nodejs.org/api/http.html)。客户端一侧同样要看：Node.js 从 v19.0.0 起 `http.globalAgent` 默认开启 keep-alive[[18]](https://nodejs.org/api/http.html)，Go 的 `http.Client` 在响应体关闭后复用 TCP 连接。GitLab 在复盘里写到，正是 Go 客户端的连接复用让问题更严重[[10]](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/)。长连接导致的负载倾斜见 [RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md)。

### 2.2 HTTP/2 与 gRPC：GOAWAY 两段式

HTTP/2 一条连接上跑多个流，不能靠单个响应头通知关闭。RFC 9113 第 6.8 节给出的做法分两段：服务端先发一个 `GOAWAY`，最后流标识设为 $`2^{31}-1`$、错误码 `NO_ERROR`，等至少一个往返时间，再发第二个 `GOAWAY`，带上真实的最后流标识[[19]](https://www.rfc-editor.org/rfc/rfc9113.html)。第一段告诉客户端别再开新流，第二段划定哪些流会被处理完。只发一次带真实标识的 `GOAWAY`，正在路上的新流会被拒绝，客户端能否重试取决于它的实现。

gRPC-Go 把这两种行为分成两个方法：`GracefulStop` 停止接受新连接和新 RPC，阻塞到所有待处理 RPC 完成；`Stop` 立即关闭全部连接和监听，取消所有活跃 RPC[[20]](https://pkg.go.dev/google.golang.org/grpc)。`GracefulStop` 没有超时参数，常见写法是另起一个计时器，到 $`T_{drain,P99.9}`$ 仍未返回就调用 `Stop`。流式 RPC 和 WebSocket 是排空里最难处理的部分：Go 的 `Shutdown` 不会关闭也不会等待被劫持的连接（如 WebSocket），需要用 `RegisterOnShutdown`（go1.9 加入）注册回调自己通知[[3]](https://pkg.go.dev/net/http)。

![四种服务端停机接口对新连接、空闲连接与在途请求的处理各不相同](assets/17-graceful-shutdown-startup-probes/fig-04.svg)

表里 Go `Shutdown` 的等待不设上限，gRPC `GracefulStop` 的阻塞也没有超时参数，两者都要调用方自己加超时，超时值取 1.3 节预算式里的 $`T_{drain,P99.9}`$。Spring Boot 的默认 30 s 是唯一自带上限的，但它和 Pod 默认 grace 一样长，1.3 节已经算过叠加后的结果。

### 2.3 刷出遥测、关闭连接池，并确认进程收得到信号

排空之后还有第三段：把内存里的遥测数据发出去，关闭数据库和下游连接池。OpenTelemetry 规范中，批处理 Span 处理器的 `scheduledDelayMillis` 默认 5000、`exportTimeoutMillis` 默认 30000、`maxQueueSize` 默认 2048。处理器的 `Shutdown` 应包含 `ForceFlush` 效果，并在超时内完成或放弃[[21]](https://opentelemetry.io/docs/specs/otel/trace/sdk/)。结合两个默认值看：进程退出时队列中最多滞留约 5 s 的 Span，而单次导出最长可等 30 s，恰好等于默认 grace。导出端不可达时，flush 会吃光整个 grace（推断，依据上述默认值）。因此 $`T_{flush}`$ 应在 SDK 里显式设为几秒，超时直接放弃，避免遥测拖死退出。SDK 有界队列与导出器见 [OBS-02｜信号与采集｜OpenTelemetry 埋点与上下文传播：W3C TraceContext、异步跨线程断链、有界队列与零侵入自动注入](https://zyaochen.github.io/sre-observability/02-otel-sdk-context/)；消息消费者排空顺序见 [RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md)。

以上步骤都有一个前提：应用进程必须收得到 `SIGTERM`。kubelet 让容器运行时将 `TERM` 发给容器内 1 号进程[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。Dockerfile 文档明确指出，shell 形式的 `ENTRYPOINT` 会通过 `/bin/sh -c` 启动子命令，`sh` 不转发信号，应用不是 1 号进程，因此收不到 Unix 信号[[22]](https://docs.docker.com/reference/dockerfile/)。启动脚本未用 `exec` 替换自身也会导致相同结果。此时应用写的优雅停机根本不会执行，进程会在 grace 耗尽时被强杀，第 5.1 节 GitLab 复盘即是典型。检查方法是进容器执行 `ps -o pid,cmd`：若 1 号进程是 `sh -c ...` 或启动脚本，立即改为 exec 形式。

发布前核查容器 1 号进程、优雅停机配置，并在停机演练中观察 `EndpointSlice` 收敛：

```bash
# Confirm PID 1 is the application binary rather than a shell wrapper
kubectl exec <pod> -c <container> -- cat /proc/1/cmdline | tr '\0' ' '; echo
# Inspect terminationGracePeriodSeconds and preStop lifecycle hook on the Deployment
kubectl get deploy <deploy> \
  -o jsonpath='{.spec.template.spec.terminationGracePeriodSeconds}{"\n"}{.spec.template.spec.containers[*].lifecycle.preStop}{"\n"}'
# Watch EndpointSlice serving/terminating states converge during a pod deletion
kubectl get endpointslices -l kubernetes.io/service-name=<svc> -w
```

## 第 3 章 · 启动与预热：就绪不等于跑得动

新 Pod 的 readiness 探针通过只说明它能处理请求，不说明它能以稳态速度处理。运行时的 JIT、连接池、本地缓存都要靠真实流量热起来，这段时间的容量低于稳态，负载均衡却按稳态份额给它分流。

### 3.1 分层 JIT：启动、预热、峰值三个阶段

JEP 544 对 HotSpot 的描述是：Java 应用依次经过启动、预热、峰值三个阶段。启动期由字节码解释器执行，解释器顺带统计方法调用和循环次数，热点方法先交给 C1 编译，生成的代码只做了适度优化；预热期继续采集更丰富的剖析数据，最终把最热的方法交给 C2 编译成高度优化的代码[[6]](https://openjdk.org/jeps/544)。这套分层编译在 Java SE 7 引入并默认开启，开启后代码缓存的默认大小乘以 5[[23]](https://docs.oracle.com/en/java/javase/21/vm/java-hotspot-virtual-machine-performance-enhancements.html)。JEP 515 写得更直白：预热期间应用跑得更慢，直到 JIT 把热点方法编译成本地代码[[24]](https://openjdk.org/jeps/515)。

近几个 JDK 版本在把这段时间往前挪。JEP 483（JDK 24 交付）用 AOT 缓存提前加载和链接类，Spring PetClinic 加载约 21000 个类，启动从 4.486 s 降到 2.604 s，缩短 42%[[25]](https://openjdk.org/jeps/483)。JEP 515（JDK 25 交付）把方法剖析数据也放进缓存，示例程序从 90 ms 降到 73 ms，缩短 19%[[24]](https://openjdk.org/jeps/515)。JEP 544（状态为 Completed，标注 Release 28，JDK 28 尚未正式发布）进一步把 AOT 编译代码放进缓存。它在双核微服务模拟环境下测得：不带 AOT 代码时启动缩短约 50% 到 70%，带 AOT 代码时缩短约 65% 到 80%；javac 基准中带 AOT 代码的缓存到第 4 轮迭代已近稳态[[6]](https://openjdk.org/jeps/544)。这说明两点：在 CPU 配额偏小的容器里，JIT 本身就在和业务抢核；AOT 缓存只能缩短启动与预热，不能消除预热。CodeCache 增长期的 JVM 内存口径见 [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)。

V8 同样是分层架构：Ignition 解释器、2021 年加入的基线编译器 Sparkplug、Chrome M117 引入的 Maglev，以及峰值优化编译器 TurboFan，Maglev 位于 Sparkplug 和 TurboFan 之间[[26]](https://v8.dev/blog/maglev)。实测环境为 Apple M4 Pro、Node v26.7.0；该环境另含 Go 1.26.1 与 Python 3.9.6、未装 Java，因此本篇 JVM 数据全部引自 JEP 原文。两种小负载（解析查询串并排序的处理函数、整数循环）各跑 60 批、每批 500 次调用并重复 5 次取中位数：仅用解释器（`--jitless`）时吞吐为稳态的 33%–43%，冷进程第 1 批吞吐为稳态的 44%–72%，多次复测在该区间波动（复测入口 `python3 calc/17.py --measure`）。这两个函数很小，V8 在数毫秒内即可完成分层；真实服务热点代码多得多，冷期会更长（推断，依据分层编译按方法逐个触发）。下文算例中「冷容量为稳态 30%」为示意参数，量级接近解释执行实测比例，实际值以自家服务压测为准。V8 堆与内存运维见 [RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md)。

冷的不只是 JIT。Kubernetes 文档在介绍 readiness 探针时举的例子就是建立网络连接、加载文件和预热缓存[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。连接池在第一批请求到来时才建连，每次建连要付 TCP 与 TLS 握手；本地缓存命中率从 0 开始爬升，未命中的请求全部落到下游。客户端握手风暴见 [RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md)；冷启动时线程池排队的放大见 [RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md)。

### 3.2 瞬时接满还是慢启动：一个流体队列算例

用一个流体队列模型比较两种接流方式（示意参数，`slow_start_vs_instant()`）：

- 新 Pod 稳态容量 $`\mu`$ = 100 req/s，负载均衡给它的稳态份额 $`\lambda`$ = 80 req/s；
- 冷容量为稳态的 30%，即 30 req/s，在预热时长 $`W`$ 内线性升到 100 req/s；
- 到达多于容量时请求排队，排队时间超过 1 s 记为超时失败；统计新 Pod 加入后 180 s 内的结果。

瞬时接满时，容量追上到达率的时刻满足 $`0.3 + 0.7\,t/W = \lambda/\mu`$：

$$
t^{*} = W\cdot\frac{\lambda/\mu - 0.3}{0.7} = 60\times\frac{0.8-0.3}{0.7} = 42.9\ \text{s}
$$

这 42.9 s 里队列一直顶在 1 s 的上限，到达的 14400 个请求中有 992 个超时，失败率 6.9%。换成 Envoy 的 60 s 线性慢启动，新 Pod 的到达率从 8 req/s 起步，第 10 s 为 13 req/s、第 30 s 为 40 req/s，第 60 s 爬到 80 req/s；同一时刻冷容量分别为 30、42、65、100 req/s，到达曲线全程低于容量曲线，180 s 内到达 12024 个请求，失败为 0。

![冷容量 30% 时瞬时接 80 req/s 会过载 42.9 s，60 s 慢启动全程不过载](assets/17-graceful-shutdown-startup-probes/fig-05.svg)

慢启动窗口要覆盖预热时长。把预热时长改成 120 s（例如本地缓存要靠流量填满），五种组合的结果如下：

| 接流方式（示意） | 预热时长 | 失败 / 到达 | 失败率 | 过载时长 |
|---|---|---|---|---|
| 瞬时 100% | 60 s | 992 / 14400 | 6.9% | 42.9 s |
| 慢启动 60 s | 60 s | 0 / 12024 | 0% | 0 s |
| 瞬时 100% | 120 s | 2063 / 14400 | 14.3% | 85.7 s |
| 慢启动 60 s | 120 s | 263 / 12024 | 2.2% | 45.7 s |
| 慢启动 120 s | 120 s | 0 / 9648 | 0% | 0 s |

60 s 慢启动碰上 120 s 预热，到达率在第 40.0 s 就超过冷容量、第 60 s 爬满 80 req/s，容量要到第 85.7 s 才重新追上，总共过载 45.7 s；慢启动窗口拉到 120 s，失败回到 0。

![慢启动窗口短于预热时长时，仍有 2.2% 的请求超时](assets/17-graceful-shutdown-startup-probes/fig-06.svg)

这个模型把预热简化成只随时间推进。实际上 JIT 和缓存都靠流量预热，慢启动给的流量越少，预热也越慢（推断，依据是 JIT 按调用计数触发编译、缓存按访问填充），所以慢启动窗口宜按压测得到的「接满流量后容量回到稳态所需时间」取值，并留余量。

### 3.3 慢启动的公式与边界

Envoy 的慢启动按时间缩放端点权重[[7]](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/slow_start)：

$$
w_{new} = w\cdot\max\!\Big(\text{MinWeightPercent},\ \text{TimeFactor}^{1/\text{Aggression}}\Big),\qquad \text{TimeFactor}=\frac{\max(t,1)}{\text{SlowStartWindow}}
$$

`MinWeightPercent` 默认 10%，所以第 0 s 的到达率是 80 × 10% = 8 req/s；`Aggression` 为 1 时线性爬坡，第 30 s 的系数是 0.5，取 2 时同一时刻的系数是 0.71，早期爬得更快（`envoy_weight()`）。文档列出的几条边界直接决定它能不能用[[7]](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/slow_start)：

- 只在 Round Robin、Least Request 和客户端加权轮询这几种负载均衡策略里生效；
- 端点在加入集群时进入慢启动；配置了主动健康检查时，端点从不健康转为健康也会重新进入；
- 所有端点都比较新时（例如 Kubernetes 里的一次新部署），慢启动不太有效，因为大家得到的请求量一样。

第三条最容易被忽略：权重是相对的，全体端点同时爬坡等于没有爬坡。滚动发布时一次替换的比例（`maxSurge`）越大，新 Pod 在端点里的占比越高，慢启动的效果越弱（推断，依据是上述边界）。全量替换或新集群首次上线时，要靠进程自己预热：在 readiness 置真之前回放一批采样请求或合成请求，把热点路径、连接池和缓存先跑一遍。

启动本身的时长交给 startupProbe。Kubernetes 文档的做法是把 `failureThreshold × periodSeconds` 设得足以覆盖最坏启动时间，示例是 30 × 10 = 300 s[[27]](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)；配置了 startupProbe 时，它成功之前不会执行 liveness 和 readiness[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。示意：压测得到最坏启动 90 s，乘 1.5 的余量，`periodSeconds` 取默认 10 s，`failureThreshold` 取 14（`startup_probe_threshold()`）。把启动等待放在 liveness 的 `initialDelaySeconds` 里也能工作，代价是启动变慢时（例如 CPU 被限流）liveness 在启动完成前就开始判死。

## 第 4 章 · 探针语义：liveness 判死的代价是一次冷启动

三种探针失败后的动作完全不同，readiness 失败只是摘流，liveness 失败是重启。一次重启的代价是第 3 章的整个冷启动过程，所以 liveness 检查的范围越宽，一次误判付出的容量越多。

### 4.1 三种探针各管什么

Kubernetes 文档给出的探针默认值是：`initialDelaySeconds` 0 s，`periodSeconds` 10 s，`timeoutSeconds` 1 s，`successThreshold` 1（liveness 和 startup 只能是 1），`failureThreshold` 3[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。连续失败 3 次、每次间隔 10 s，从开始失败到动作发生约 10 × 3 = 30 s（`liveness_detect_time()`）。readiness 失败时，EndpointSlice 控制器把 Pod 的 IP 从匹配 Service 的 EndpointSlice 中移除，readiness 在容器整个生命周期里持续执行；HTTP 探针以 200 到 399 之间的状态码为成功[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。文档还专门提示 readiness 与 liveness 互不依赖[[27]](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)，以及 `exec` 探针每次都要创建进程，Pod 密度高时有开销[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。

![三种探针失败后的动作不同，只有 liveness 和 startup 会杀容器](assets/17-graceful-shutdown-startup-probes/fig-07.svg)

readiness 可以随生命周期翻转：预热完成之前置假，进入停机时置假。它在停机里的作用常被高估：按默认值，readiness 要连续失败 3 次、约 30 s 才摘流，而 Pod 进入终止状态时端点已经被标为不就绪[[1]](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)。停机期让 readiness 返回失败不会加快摘流，`preStop` 的等待仍然要有。

readiness 要不要检查共享下游，Spring Boot 文档的说法比较克制：所有实例共享的外部系统放不放进 readiness，需要权衡后决定[[9]](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html)。同一份文档也写了放进去的后果：所有实例都不就绪时，`ClusterIP` 或 `NodePort` 类型的 Service 不再接受连接，前面有负载均衡或 Ingress 时大概率返回 503[[9]](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html)。也就是说，共享下游一抖，readiness 会把全部实例同时摘掉，用户看到的从「部分请求慢」变成「全部请求 503」。熔断与异常摘除的动态行为见 [CTL-08｜过载与准入｜熔断与异常摘除的动态行为：半开探测、恢复振荡、摘除上限与负载均衡联动](https://zyaochen.github.io/sre-control/08-circuit-breaker-outlier/)。

### 4.2 liveness 查下游：把一次抖动放大成全量重启

liveness 在两份官方文档里都有明确的警告。Kubernetes 文档写明 liveness 探针要真正指示不可恢复的故障（例如死锁），实现不当会导致级联故障[[8]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。Spring Boot 文档写明 liveness 不该依赖外部系统的健康检查，数据库、Web API 或外部缓存出故障时，Kubernetes 可能重启全部应用实例并引发级联故障[[9]](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html)。

用一个算例看放大有多大（示意参数，`liveness_storm()`）：20 个 Pod，每个稳态 100 req/s，合计 2000 req/s，需求 1400 req/s；数据库在 0 到 45 s 不可用，这段时间依赖数据库的请求在两种配置下都失败。重启后的冷容量为稳态 30%，60 s 线性预热，与第 3 章同口径。

- 配置 A，liveness 查数据库：第 30 s 全部 Pod 同时判死并重启，重启加启动用 25 s，第 55 s 回到端点时冷容量只有 600 req/s，第 70 s 为 950 req/s，到第 89.3 s 才追上 1400 req/s 的需求。
- 配置 B，liveness 只查进程自身：Pod 不重启，数据库在第 45 s 恢复，容量一直是 2000 req/s。

![liveness 查数据库，把 45 s 的数据库中断拉长到 89.3 s](assets/17-graceful-shutdown-startup-probes/fig-08.svg)

按丢失的请求数算，配置 A 丢 90718 个，配置 B 丢 63000 个，前者是后者的 1.44 倍。曲线上第 90 s 容量为 1417 req/s，第 105 s 为 1767 req/s，第 120 s 回到 2000 req/s。这还是乐观情形。冷启动期 Pod 过载变慢，若 liveness 的 1 s 超时也落在同一个打满的线程池或事件循环上，探针会再次失败并触发第二轮重启（推断，依据是探针与业务共用处理线程）。容器反复退出后 kubelet 按 10 s、20 s、40 s 指数退避重启（上限 300 s），连续正常运行 10 分钟后才重置退避[[28]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)，每多一轮恢复就更晚一截。

### 4.3 liveness 太弱也会出事，修法本身也可能制造重启风暴

liveness 也不能只检查「进程还活着」。Cloudflare 在 2023 年 1 月的工程博文里写到，传统 liveness 只查与 Broker 的连接，但他们的 Kafka 消费者会报告健康却实际闲置：重平衡时未确认分区已被收回的消费者，会一直等待已不属于自己的分区。他们改成检查已提交位点是否前进，不前进即判 liveness 失败。上线后却出现新问题：分区重分配后实例内存中的分区表过期，导致误判自己不健康、触发重启，重启又引发新一轮重平衡并波及其他副本[[29]](https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/)。该案例在 RT-13 已完整展开，这里提炼探针设计要点：liveness 应检查进程自身进展（死锁、事件循环卡死、工作线程全阻塞），且在重平衡、重连或配置热加载等状态切换期不能误判。

另一类误判来自停顿。超时 1 s 的探针碰上超过 1 s 的 GC 停顿就会失败一次；按默认值连续失败 3 次才重启，单次停顿一般不触发，但持续 GC 抖动或 CPU 限流会触发（推断，依据默认阈值）。GC 停顿见 RT-01，kubelet 退出码与资源归因见 [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)。进程级看门狗与防群体共振重启见 [RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md)。

排查探针误杀与排空期间的就绪翻转，可同时核对探针规格并直接探测 Pod 端点：

```bash
# Dump startup, readiness, and liveness probe definitions on a running Pod
kubectl get pod <pod> \
  -o jsonpath='{.spec.containers[0].startupProbe}{"\n"}{.spec.containers[0].readinessProbe}{"\n"}{.spec.containers[0].livenessProbe}{"\n"}'
# Verify /ready and /live status codes and latency directly against the Pod IP during preStop
curl -sS -m 2 -o /dev/null -w 'ready=%{http_code} time=%{time_total}s\n' "http://<pod-ip>:<port>/ready"
curl -sS -m 2 -o /dev/null -w 'live=%{http_code} time=%{time_total}s\n' "http://<pod-ip>:<port>/live"
```

## 第 5 章 · 典型故障与公开事故：PID 1 收不到 SIGTERM、探针重启循环与冷启动过载

本章两个公开事故分别落在停机侧和探针侧，两个示意场景对应第 3、4 章的算例。

### 5.1 【公开事故】GitLab Pages 2022：Workhorse 收不到 SIGTERM，每次 Pod 终止都返回 502

GitLab 的 Steve Azzopardi 在 2022 年 5 月 17 日发表复盘[[10]](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/)。现象是 GitLab Pages 服务在每次部署、缩容或 Pod 终止时都让用户遇到 502，值班 SRE 每天都因为 SLO 消耗被呼叫。

链路是这样的：Pages 请求 GitLab Workhorse，Workhorse 是 Go 写的服务，与运行 Puma 的 webservice 容器部署在同一个 Pod 里。502 请求带着 `dial tcp 127.0.0.1:8080: connect: connection refused`，即 Workhorse 连不上已经退出的 Puma。复盘里一段 2022-04-05 的时间线：06:03:49 readiness 探针失败，06:03:51 Puma 开始停机，06:04:04 Puma 停机完成，此后 06:04:04 到 06:04:46 Workhorse 持续返回 502，共 42 s。

排查走了三轮。第一轮怀疑一个 Geo 相关的后台轮询，结果与这批 502 无关。第二轮把怀疑放在摘流太慢：webservice 的 readiness 是 `periodSeconds` 10、`failureThreshold` 3，连续失败要 30 s，于是缩短探测周期，502 少到不再每天触发 SLO 告警，但没有全部消失。第三轮注意到 Workhorse 每次都要 30 s 才终止，这正是默认 grace 的长度。查下来是 Dockerfile 用了 shell 形式的 `CMD`，`/bin/sh` 是 1 号进程，Workhorse 收不到 `TERM`，等满 30 s 后被 `SIGKILL`。

修复是改成 exec 形式的 `CMD`，放在环境变量 `GITLAB_WORKHORSE_EXEC` 控制的特性开关后面，按 3 个可用区逐个开启；复盘原话是第一个可用区开启后 502 全部消失。复盘还写到，Go 的 HTTP 客户端在响应体关闭后复用 TCP 连接，这让问题更严重。后续他们审查了 Dockerfile，找到并修复了 10 个同类问题。复盘的结论之一是 Pod 从 Service 和 Endpoint 中摘除是异步的。

对照本篇的预算式，这起事故里出问题的是信号这一环：应用的停机逻辑没有机会执行，进程按「收不到信号、等满 grace 被杀」的路径退出，而客户端的连接复用又让终止中的 Pod 继续收到请求。第二轮缩短 readiness 周期能减少 502，原因是摘流加快了，但没有触及信号这个根因。

### 5.2 【公开事故】NRE Labs 2018：etcd 的 liveness 探针把集群控制面变成周期性重启

NRE Labs 当时是处于技术预览阶段的社区项目，没有 SLA，跑在 GCP 上一个用 kubeadm 搭的单主节点集群里。2018 年 12 月 4 日，项目维护者 Matt Oswalt 发现服务不可用[[11]](https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/)。

`kubectl get pods -n kube-system` 显示 etcd 和 kube-apiserver 的 Pod 已经各重启 183 次。他先重启 kubelet，看到恢复后过早宣布了恢复，问题随即再现；随后用 Terraform 销毁并重建整个集群，约 30 分钟后重建完成，问题在新集群上照样出现。etcd 每次运行约 1.5 到 2 分钟后，日志里出现 `received terminated signal`。

kubeadm 生成的 etcd 清单里有一个 `exec` 形式的 liveness 探针，用 `etcdctl` 读一个键，`failureThreshold` 8，`timeoutSeconds` 15。作者把两者相乘得到 2 分钟，与观察到的重启周期吻合，据此判定是 liveness 失败导致重启。他复现不出探针失败，最后删掉了 liveness 探针，重启停止；探针为什么失败，复盘里没有给出答案。

这起事故的教训落在第 4 章的语义上：在单副本的关键组件上，liveness 把一个原因不明的探针失败变成了周期性的硬重启，而重启本身无法修复探针失败的原因。

### 5.3 【示意】liveness 查数据库：45 s 的数据库抖动变成全量重启

以下为按机制构造的示意场景，数字为算例。某服务 20 个副本，健康检查接口同时被 liveness 和 readiness 使用，接口里执行一条 `SELECT 1` 检查数据库。一次数据库主备切换让数据库 45 s 不可用。

按第 4.2 节的算例：第 30 s 前后 20 个 Pod 的 liveness 连续失败 3 次，被同时重启；第 55 s 新进程回到端点，冷容量合计 600 req/s，需求 1400 req/s，排队和超时一直持续到第 89.3 s。值班人员在第 45 s 看到数据库已经恢复，服务却仍在报错，所有 Pod 的 `RESTARTS` 同时加 1，日志里只有启动日志，看不出与数据库有关。若冷启动期的过载让健康检查超时，第二轮重启会接着发生（推断，依据同 4.2 节）。

拆开之后的配置：liveness 只检查进程内的死锁和事件循环卡死，不访问任何下游；readiness 只反映本实例能否接流（预热是否完成、是否在停机）；数据库可用性交给调用路径上的超时、熔断和降级。拆开后同一次数据库抖动的影响回到 45 s，丢失请求从 90718 降到 63000。

### 5.4 【示意】全量替换时慢启动不起作用

以下为按机制构造的示意场景，数字为算例。某服务为了加快发布，把 `maxSurge` 设为 100%，一次拉起全部新 Pod，再整体切换。负载均衡已经配了 60 s 慢启动，团队预期新 Pod 会平滑接流。

实际情况：所有端点同时进入慢启动，权重同步爬坡，相对比例不变，每个新 Pod 从第 0 s 起就分到稳态份额。按第 3.2 节的参数，冷容量 30%、预热 60 s，每个新 Pod 都要过载 42.9 s，整个服务在切换后的前 180 s 里有 6.9% 的请求超时，与单个 Pod 瞬时接满的失败率相同。Envoy 文档对这种情况写得很清楚：端点都比较新时慢启动不太有效[[7]](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/slow_start)。可行的改法有两个：把 `maxSurge` 降到让新 Pod 在端点中占少数，或者在 readiness 置真之前由进程自己回放流量完成预热。发布控制器层面的分批与暂停见 [CTL-14｜变更控制｜渐进发布控制器：Argo Rollouts 与 Flagger 分析阶段、自动回滚判据与回滚本身的风险](https://zyaochen.github.io/sre-control/14-progressive-delivery-controllers/)。

把错误时间戳和 Pod 事件对齐，是区分这两类问题最快的办法：502 集中在旧 Pod 的 `Killing` 事件之后，查停机侧，其中容器恰好等满 30 s 被 `SIGKILL` 的，先查 1 号进程；超时集中在新 Pod 的 Readiness 变为真之后的一两分钟，查启动侧；`RESTARTS` 在发版之外的时间增长，查探针。

![发版期 502 先按出现时刻分到启动侧或停机侧，再查五类原因](assets/17-graceful-shutdown-startup-probes/fig-09.svg)

## 第 6 章 · Runbook：发版期 502、冷启动超时与探针重启

- [ ] **确认 1 号进程是应用本身**：`kubectl exec <pod> -c <container> -- cat /proc/1/cmdline | tr '\0' ' '`；输出是 `/bin/sh -c ...` 或启动脚本 → Dockerfile 改 exec 形式 `CMD ["..."]`，脚本最后一行用 `exec` 启动应用。
- [ ] **确认进程收到了 SIGTERM**：删除一个 Pod 后在日志里找框架的停机日志；没有停机日志且容器恰好在 grace 到期（默认 30 s）时退出 → 按上一条处理。
- [ ] **测最慢转发方的收敛时间**：删除一个 Pod，在 Ingress 或网关访问日志里找到该 Pod IP 收到的最后一个新请求，与 `kubectl get pod -w` 看到的 `Terminating` 时刻相减，重复 10 次取最大值。若 `preStop` 的 sleep 短于该值的 1.2 倍 → 调大 `preStop`。
- [ ] **重算停机预算**：把收敛 P99、请求时长 P99.9、遥测导出上限填入 `python3 calc/17.py` 的 `shutdown_budget()`。若结果大于 `kubectl get pod <pod> -o jsonpath='{.spec.terminationGracePeriodSeconds}'` → 调大 grace。
- [ ] **对齐框架排空上限**：Spring Boot 查 `spring.lifecycle.timeout-per-shutdown-phase`（默认 30 s），Go 查传给 `Shutdown` 的 context 超时，gRPC 查 `GracefulStop` 外的计时器。若 `preStop` + 框架上限 + flush 大于 grace → 把框架上限降到请求时长 P99.9。
- [ ] **确认 preStop 的写法**：执行 `kubectl get pod <pod> -o jsonpath='{.spec.containers[*].lifecycle.preStop}'`。若 `exec` 调用镜像内 `sleep` 而镜像不含 shell，或事件出现 `FailedPreStopHook` → 集群 1.30+ 改用 `sleep` 动作。
- [ ] **长连接排空**：排空期抓取终止中 Pod 的响应头。若 HTTP/1.1 缺 `Connection: close`，或 HTTP/2 未先发最后流标识为 $`2^{31}-1`$ 的 `GOAWAY` → 在停机路径补齐；若终止后同一客户端持续出现 `connection reset` → 查客户端连接复用。
- [ ] **代理与后端的空闲超时**：对比代理的上游空闲超时与后端 keep-alive 超时（Node.js 默认 5000 ms）；代理一侧大于或等于后端 → 把代理一侧调小，让关闭由代理先发起。
- [ ] **遥测导出上限**：查 OpenTelemetry SDK 的 `exportTimeoutMillis` 与 `Shutdown` 超时；仍为默认 30000 ms → 设成几秒（示意 3 s），并确认停机路径里调用了 `Shutdown` 或 `ForceFlush`。
- [ ] **新 Pod 冷启动超时**：把网关按上游 Pod 分组的 P99 与 Pod 的 Ready 时刻对齐。若就绪后 120 s 内 P99 超稳态 2 倍（示意阈值）→ 配置慢启动，窗口取压测预热时长并用 `slow_start_vs_instant()` 估算收益；冷容量比例参照 `python3 calc/17.py --measure` 在本服务实测。
- [ ] **慢启动是否生效**：查负载均衡策略与 `kubectl get deploy <name> -o jsonpath='{.spec.strategy}'`。若策略不是 Round Robin、Least Request 或客户端加权轮询，或 `maxSurge` 使新 Pod 在端点中占多数 → 调低 `maxSurge`，或改用进程内预热后再置 readiness。
- [ ] **探针检查范围**：读 liveness 与 readiness 对应接口实现。若 liveness 含数据库、缓存或下游 HTTP 调用 → 移出 liveness 并用 `liveness_storm()` 估算放大倍数；readiness 含共享下游时，先评估全实例同时摘流的影响再决定是否保留。
- [ ] **探针引起的重启**：非发版时段 `RESTARTS` 增长、`kubectl describe pod` 见 `Liveness probe failed` 且退出原因非 `OOMKilled` → 先查失败时刻的 GC 停顿与 CPU 限流，再看探针超时（默认 1 s）是否过短。启动期被杀 → 配置 startupProbe，使 `failureThreshold × periodSeconds` 达最坏启动时间的 1.5 倍。

## 延伸阅读

- 本书上一篇：[RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md)，同一个发布窗口里新旧版本的数据兼容。
- 本书：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，CodeCache 与 GC 停顿对探针超时的影响。
- 本书：[RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md)，客户端连接复用与长连接失衡。
- 本书：[RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md)，消费者的排空顺序与 Cloudflare 位点 liveness 的完整案例。
- 本书：[RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md)，进程级看门狗与重启策略。
- [NET-15｜云原生｜Kubernetes 服务转发：从 iptables、IPVS、nftables 到 eBPF Socket LB](https://zyaochen.github.io/sre-network/15-k8s-service-ebpf/)：终止中端点在数据面的处理。
- [CTL-09｜伸缩与编排｜自动扩缩控制环：HPA 算法与稳定窗口、KEDA 事件驱动、节点扩缩时延与冷启动](https://zyaochen.github.io/sre-control/09-autoscaling-loops/)：缩容与冷启动在扩缩控制环里的时延。
- [CTL-14｜变更控制｜渐进发布控制器：Argo Rollouts 与 Flagger 分析阶段、自动回滚判据与回滚本身的风险](https://zyaochen.github.io/sre-control/14-progressive-delivery-controllers/)：发布控制器层面的分批与回滚。
- [SRE-18｜云原生｜Kubernetes 时代的 SRE：控制循环、声明式与工作负载生命周期](https://zyaochen.github.io/sre-runbook/18-kubernetes-sre/)：工作负载生命周期的总览。
- [OBS-02｜信号与采集｜OpenTelemetry 埋点与上下文传播：W3C TraceContext、异步跨线程断链、有界队列与零侵入自动注入](https://zyaochen.github.io/sre-observability/02-otel-sdk-context/)：SDK 有界队列与导出器。

## 参考文献

[1] Kubernetes Documentation. Pod Lifecycle: Termination of Pods (2026) [https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/](https://kubernetes.io/docs/concepts/workloads/pods/pod-termination/)

[2] Kubernetes Documentation. Container Lifecycle Hooks (2026) [https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)

[3] The Go Authors. net/http package documentation (2026) [https://pkg.go.dev/net/http](https://pkg.go.dev/net/http)

[4] Spring. Spring Boot Reference: Graceful Shutdown (2026) [https://docs.spring.io/spring-boot/reference/web/graceful-shutdown.html](https://docs.spring.io/spring-boot/reference/web/graceful-shutdown.html)

[5] Spring. Spring Boot Common Application Properties (2026) [https://docs.spring.io/spring-boot/appendix/application-properties/index.html](https://docs.spring.io/spring-boot/appendix/application-properties/index.html)

[6] John Rose (owner). JEP 544: Ahead-of-Time Code Compilation, OpenJDK (2026) [https://openjdk.org/jeps/544](https://openjdk.org/jeps/544)

[7] Envoy Project. Slow start mode, Envoy Documentation (2026) [https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/slow_start](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/slow_start)

[8] Kubernetes Documentation. Liveness, Readiness, and Startup Probes (2026) [https://kubernetes.io/docs/concepts/workloads/pods/probes/](https://kubernetes.io/docs/concepts/workloads/pods/probes/)

[9] Spring. Spring Boot Reference: Actuator Endpoints, Kubernetes Probes (2026) [https://docs.spring.io/spring-boot/reference/actuator/endpoints.html](https://docs.spring.io/spring-boot/reference/actuator/endpoints.html)

[10] Steve Azzopardi. How we reduced 502 errors by caring about PID 1 in Kubernetes, GitLab Blog (2022) [https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/)

[11] Matt Oswalt. December 4 - NRE Labs Outage Post-Mortem (2018) [https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/](https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/)

[12] Kubernetes Documentation. Feature Gates (removed) (2026) [https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates-removed/](https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates-removed/)

[13] Sandeep Dinesh. Kubernetes best practices: terminating with grace, Google Cloud Blog (2018) [https://cloud.google.com/blog/products/containers-kubernetes/kubernetes-best-practices-terminating-with-grace](https://cloud.google.com/blog/products/containers-kubernetes/kubernetes-best-practices-terminating-with-grace)

[14] Daniele Polencic. Graceful shutdown in Kubernetes, Learnk8s (2024) [https://learnk8s.io/graceful-shutdown](https://learnk8s.io/graceful-shutdown)

[15] Phil Pearl. Kubernetes' dirty endpoint secret and Ingress (2019) [https://philpearl.github.io/post/k8s_ingress/](https://philpearl.github.io/post/k8s_ingress/)

[16] Kubernetes Documentation. Feature Gates (2026) [https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates/](https://kubernetes.io/docs/reference/command-line-tools-reference/feature-gates/)

[17] R. Fielding, M. Nottingham, J. Reschke. RFC 9112: HTTP/1.1, IETF (2022) [https://www.rfc-editor.org/rfc/rfc9112.html](https://www.rfc-editor.org/rfc/rfc9112.html)

[18] Node.js. HTTP, Node.js API Documentation (2026) [https://nodejs.org/api/http.html](https://nodejs.org/api/http.html)

[19] M. Thomson, C. Benfield. RFC 9113: HTTP/2, IETF (2022) [https://www.rfc-editor.org/rfc/rfc9113.html](https://www.rfc-editor.org/rfc/rfc9113.html)

[20] gRPC Authors. grpc package documentation, gRPC-Go (2026) [https://pkg.go.dev/google.golang.org/grpc](https://pkg.go.dev/google.golang.org/grpc)

[21] OpenTelemetry. Tracing SDK Specification (2026) [https://opentelemetry.io/docs/specs/otel/trace/sdk/](https://opentelemetry.io/docs/specs/otel/trace/sdk/)

[22] Docker. Dockerfile reference (2026) [https://docs.docker.com/reference/dockerfile/](https://docs.docker.com/reference/dockerfile/)

[23] Oracle. Java HotSpot Virtual Machine Performance Enhancements, Java SE 21 Virtual Machine Guide (2023) [https://docs.oracle.com/en/java/javase/21/vm/java-hotspot-virtual-machine-performance-enhancements.html](https://docs.oracle.com/en/java/javase/21/vm/java-hotspot-virtual-machine-performance-enhancements.html)

[24] Igor Veresov, John Rose. JEP 515: Ahead-of-Time Method Profiling, OpenJDK (2025) [https://openjdk.org/jeps/515](https://openjdk.org/jeps/515)

[25] Ioi Lam, Dan Heidinga, John Rose. JEP 483: Ahead-of-Time Class Loading & Linking, OpenJDK (2025) [https://openjdk.org/jeps/483](https://openjdk.org/jeps/483)

[26] V8 Team. Maglev - V8's Fastest Optimizing JIT (2023) [https://v8.dev/blog/maglev](https://v8.dev/blog/maglev)

[27] Kubernetes Documentation. Configure Liveness, Readiness and Startup Probes (2026) [https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)

[28] Kubernetes Documentation. Pod Lifecycle (2026) [https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)

[29] Chris Shepherd, Andrea Medda. Intelligent, automatic restarts for unhealthy Kafka consumers, Cloudflare Blog (2023) [https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/](https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/)

---

上一篇：[RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md) · [目录](./README.md) · 下一篇：[RT-18｜韧性与诊断｜热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md)
