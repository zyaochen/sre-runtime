# RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振

> 进程进入无法自恢复的状态时，留存现场后主动退出，比带病继续接流量危害更小。前提是三件事同时到位：看门狗能区分进程卡死与下游变慢，转储赶在 kubelet 终止前写完并由容器外进程带走，副本组重启具备抖动、并发上限和组级刹车。

## 核心结论

- **一个卡住的副本就能把 P99 拉到超时值**：20 个副本里卡住 1 个即分走 5% 请求，越过 P99 的 1% 门槛，窗口 P99 直接等于客户端超时 5 s（示意）。卡住 10% 时，要让 5 分钟窗口的 P99 不落在超时值上，摘流必须在 30 s 内完成。Kubernetes readiness 默认每 10 s 探一次、连续 3 次失败判定[[1]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)，恰好卡在 30 s 线上，且前提是探针真能感知卡死。
- **看门狗分两段，外加组级刹车**：第一段只改就绪状态摘流，卡死超过阈值才进第二段留现场并退出。Google SRE 书把进程内看门狗列为 CPU 饥饿时诱发崩溃的来源之一，也指出了健康检查本身拖垮服务的失效模式[[2]](https://sre.google/sre-book/addressing-cascading-failures/)。示意刹车线取 25% 时，20 个副本在一个窗口内最多自退 5 个。
- **转储与退出有固定顺序，默认文件名会撞车**：HotSpot 仅在首次 OOM 时触发处理，依次写堆转储、执行 `OnOutOfMemoryError`，最后按 `ExitOnOutOfMemoryError` 以退出码 3 退出[[3]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/utilities/debug.cpp)。默认文件名 `java_pid<pid>.hprof` 以独占方式创建[[4]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/services/heapDumper.cpp)。容器内 Java 常为 PID 1，且 emptyDir 跨容器崩溃保留[[5]](https://kubernetes.io/docs/reference/storage/volume-types/)，同一 Pod 二次 OOM 的转储会因同名文件已存在而失败（推断）。
- **同时发版的副本会同时 OOM**：示意 20 个副本按 2 MiB/min 泄漏，512 min 后在同一步全部 OOM，24 h 内最低可用数为 0。加 ±20% 随机寿命后最低值升至 16；再加同时最多 2 个的重启令牌，最低值升至 18 且全天零 OOM。Heroku 让每个 dyno 每 24 小时另加最多 216 分钟随机量轮换，正是为避免同应用 dyno 同时重启[[6]](https://devcenter.heroku.com/articles/dyno-restarts)。
- **每次活不过 10 分钟，退避就不会清零**：kubelet 重启退避从 10 s 起翻倍至 300 s 封顶，容器连续稳定运行 10 分钟才重置[[7]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)。示意启动耗时 60 s 时，每 9.9 分钟崩溃一次的副本仅 59.7% 时间在线，每 10 分钟崩溃一次则跳到 90.0%。

本篇横跨全书两个维度。「执行与幂等」管进程的启停：RT-17 讲了一次计划内的停机怎样排空，本篇讲计划外的退出怎样不丢现场、不拖垮同组副本。「并发与调度」提供卡死的判据：RT-06 的 Event Loop Lag 和 RT-07 的死锁，在这里成为看门狗的输入。转储本身的停顿和内存代价放在 RT-19，本篇只算它和 kubelet 的时间预算是否相容。

![进程判死，副本组限速，平台只做备用保障](assets/20-service-degradation-self-healing/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 一个卡住的副本对整组 P99 有多大影响，摘流多快才够 | 超时请求占比与分位数门槛 | `python3 calc/20.py`、探针配置 |
| 第 2 章 | 看门狗看什么、什么时候只摘流、什么时候退出 | 进程内外看门狗、两段式、组级刹车、降级开关 | `monitorEventLoopDelay`、`findDeadlockedThreads`、systemd `WatchdogSec=` |
| 第 3 章 | OOM 之后为什么没有转储，转储为什么写一半 | HotSpot 的 OOM 处理顺序、独占创建、kubelet 的终止预算 | `jcmd VM.flags`、emptyDir、上传边车 |
| 第 4 章 | 为什么整组副本会在同一分钟死掉，自动重启的安全边界在哪里 | 相位锁定、随机寿命、重启令牌、PDB 的覆盖范围、CrashLoopBackOff | descheduler、PDB、kubelet 退避 |
| 第 5 章 | 公开事故里自愈机制怎样放大了故障 | 超时重启被误判为硬件故障，服务修复把缺陷带到更多服务器 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 半死不活的副本比死掉的副本更伤尾延迟：摘流时限的算术

死掉的副本连接被拒，客户端几毫秒内就能换一个副本重试；卡住的副本接受连接却不回包，每个落到它身上的请求都要等满客户端超时。负载均衡把流量平均分给每个副本，所以卡住的副本占多少比例，就有多少比例的请求等满超时。

### 1.1 单位与口径

本篇延迟写 ms 与 s，P99 指一个观测窗口内逐请求延迟的第 99 百分位，窗口取 5 分钟（示意）；「占比」指请求数的比例，不是时间比例。内存写 MiB 与 GiB（1 MiB = 1024 × 1024 字节），与 Kubernetes 的 `Mi`、`Gi` 后缀一致。全篇没有实测数据，也就没有 `--measure` 复测入口，数字都来自公式或固定随机种子的模拟，`python3 calc/20.py` 在任何机器上输出相同；标「示意」的参数是为算例假设的值，读者换成自己服务的数字重算。

「卡住」指进程仍在、端口仍在监听，但请求得不到响应或要等到超时，下文称僵尸副本。「死掉」指进程已退出，连接被拒或被重置。两者对客户端的代价差别在于等待时间：前者等满超时，后者立刻失败并重试。

### 1.2 僵尸副本的算术

设副本数为 $`n`$，僵尸数为 $`k`$，均衡策略按副本平分请求，则僵尸分走的请求占比 $`z = k/n`$。只要 $`z`$ 超过 1%，P99 就落在等满超时的那一段里，窗口 P99 等于超时值本身：

$$
\text{P99} = T_{\text{timeout}}\quad\text{当}\quad z = \frac{k}{n} > 1\%
$$

示意参数：20 个副本，2 个僵尸，客户端超时 5 s，健康时 P99 为 80 ms。`python3 calc/20.py` 的 `zombie_p99()` 给出：僵尸占比 10%，窗口 P99 为 5 s。只卡住 1 个时占比是 5%，P99 同样是 5 s。要让 1 个僵尸的影响留在 P99 之外，副本数要超过 100。

扇出会把问题放大。一个用户请求如果并行访问同一组的 10 个副本，并取最慢的那个作为完成时间，那么碰到至少一个僵尸的概率是 $`1-(1-z)^{10}`$：僵尸占 10% 时为 65.1%，20 个里卡住 1 个时为 40.1%（假设各次选择相互独立）。这时连 P50 都会落在超时值上。

所以僵尸副本的伤害几乎与副本数无关：中小规模的服务里，一个卡住的实例就足以让整组的尾延迟等于超时值。能改变结果的只有一件事，即僵尸在流量里待多久。

### 1.3 摘流时限：30 s 是怎样来的

设僵尸在窗口开始时出现，$`D`$ 秒后被摘出流量，窗口长度为 $`W`$，则窗口内等满超时的请求占比为 $`z \cdot D / W`$。要让窗口 P99 不落在超时值上，需要：

$$
z\cdot\frac{D}{W} \le 1\% \quad\Longrightarrow\quad D \le \frac{W}{100\,z}
$$

代入 $`W`$ = 300 s、$`z`$ = 10%，得 $`D`$ ≤ 30 s。`detection_share()` 对四种摘流方式给出 5 分钟窗口内的超时占比：进程内看门狗 3 s 内自退为 0.1%；Kubernetes readiness 默认参数约 30 s 为 1.0%，恰在 1% 线上；把探针调宽到 90 s 为 3.0%；靠人工发现、300 s 后处理为 10.0%。后两种情况下窗口 P99 都等于 5 s。

readiness 的 30 s 来自默认值：`periodSeconds` 默认 10 s，`failureThreshold` 默认 3，`timeoutSeconds` 默认 1 s；readiness 失败后，EndpointSlice 控制器把这个 Pod 的地址从所有匹配 Service 的端点里移除[[1]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。10 s × 3 = 30 s 是一个近似上界，没有计入单次探测的 1 s 超时和端点变更传播到各个代理的时间，后者的竞态在 RT-17 第 1 章展开。

![摘流慢过 30 s，5 分钟 P99 就等于超时值](assets/20-service-degradation-self-healing/fig-02.svg)

这张图有一个隐含前提：探针看得见卡死。很多服务的 `/ready` 由一个独立的轻量线程或框架内置的管理端口应答，业务线程池全部阻塞时它照样返回 200。这时 readiness 永远不会失败，摘流时间退化成人工发现的 300 s 一档。图里最左边的 3 s 也有前提：进程退出后，在途请求立刻收到连接重置，新请求连接被拒，客户端可以马上重试别的副本，死副本的代价是一次快速失败，不是 5 s 的等待（推断，依据是 1.1 节对两种状态的区分；客户端是否在连接被拒时重试取决于其配置）。看门狗的价值就在于把僵尸变成死副本，或者至少让探针看见它。

### 1.4 哪些状态值得进程自己了断

重启能解决的是「进程状态坏了、负载降下来也回不去」的问题。Google SRE 书在级联故障一章列出值得尝试重启的情形：Java 服务陷入 GC 死亡螺旋，有些在途请求没有截止时间却一直占着资源、堵住线程，以及服务已经死锁；同一节紧接着提醒，重启前要先找到级联故障的源头，要确认重启不只是把负载挪来挪去，先金丝雀、再慢慢推开；如果故障是冷缓存一类问题，重启会放大已有的级联故障[[2]](https://sre.google/sre-book/addressing-cascading-failures/)。

按这条界线，本篇把下面四种状态当作进程级自保的对象：

- **持续贴着内存上限**：GC 每次都只能回收很少的内存，CPU 几乎全花在回收上，堆曲线贴在上限附近横走。它会以 OOM 收场，提前退出只是把结局提前并留下现场。
- **事件循环永久卡死**：Node.js 或 asyncio 的单个执行者陷在一段同步代码或死循环里，Event Loop Lag 只涨不降，机制见 RT-06。
- **死锁**：两个以上线程互相等待对方持有的锁，没有外力不会解开，机制见 RT-07。
- **连接池完全耗尽**：池里的连接全部泄漏或停在半开状态，每个请求都卡在取连接超时。若它反过来表现为立刻报错，按在途请求数选副本的负载均衡会因其在途数最少而送去更多流量（推断：最少请求策略的选择规则），此类摘除见 CTL-08。

不在这张清单上的是瞬时过载：队列长、延迟高，但负载降下来就能恢复。这时重启会丢掉已经预热的缓存和 JIT 代码，把负载转移到剩下的副本上，处理办法是弃载与限流（CTL-06），不是退出。第 2 章的看门狗要能区分这两类情况。

## 第 2 章 · 看门狗：进程内看卡死，进程外看沉默，组级刹车管住共模故障

看门狗的定义很朴素。SRE 书的脚注写道：看门狗通常实现为一个周期性醒来的线程，检查自上次检查以来是否有工作完成[[2]](https://sre.google/sre-book/addressing-cascading-failures/)。难点在于放在哪里、看什么，以及判定之后做什么。

### 2.1 外部看门狗：只看得见沉默

进程外的看门狗只能看见进程是否按时发出心跳，看不见心跳之外的东西。

- **kubelet 探针**：liveness 失败超过容忍次数，kubelet 重启该容器；readiness 失败只摘流不重启[[1]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。文档同时提醒，liveness 实现不当会导致级联故障：高负载下容器被重启，客户端请求失败，剩下的 Pod 负担更重[[1]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。liveness 查下游依赖造成全量重启的算例见 RT-17 第 4 章。
- **Gunicorn 主进程**：`timeout` 默认 30 s，超过这么多秒没有动静的 worker 会被杀掉并重启；主进程检查每个 worker 的心跳文件，worker 在这段时间内没有更新就被视为沉默[[8]](https://gunicorn.org/reference/settings/)。同一份文档注明，当前的心跳机制对临时文件调用 `os.fchmod`，如果目录在磁盘文件系统上，可能让 worker 阻塞任意长时间[[8]](https://gunicorn.org/reference/settings/)。看门狗自己的心跳路径被磁盘卡住，健康的 worker 也会被判死。
- **systemd**：`WatchdogSec=` 默认 0，即关闭；开启后服务要定期通过 `sd_notify` 发送 `WATCHDOG=1`，两次间隔超过配置时间，服务被置为失败并收到 `SIGABRT`（或 `WatchdogSignal=` 指定的信号），`Restart=` 设为 `on-watchdog` 等值时自动重启[[9]](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)。服务也可以主动发送 `WATCHDOG=trigger`，告诉服务管理器自己检测到了内部错误，效果等同于没有按时发心跳，而且不需要开启 `WatchdogSec=`[[10]](https://www.freedesktop.org/software/systemd/man/latest/sd_notify.html)。

SRE 书把两类检查分开：进程健康检查回答「这个二进制还能不能响应」，服务健康检查回答「它现在能不能响应这一类请求」；前者与集群调度器有关，后者与负载均衡器有关[[2]](https://sre.google/sre-book/addressing-cascading-failures/)。映射到 Kubernetes，liveness 是进程健康检查，readiness 是服务健康检查。外部看门狗天然只能做前者，它收到心跳就认为进程活着，而发心跳的那个线程未必是卡住的那个。

### 2.2 进程内看门狗：看得见卡死

进程内看门狗能读到运行时自己的状态，可以判断业务执行者是否在推进。

- **Node.js**：`perf_hooks.monitorEventLoopDelay()` 自 v11.10.0 起提供，按 `resolution`（默认 10 ms）采样事件循环延迟并生成直方图[[11]](https://nodejs.org/api/perf_hooks.html)。直方图由事件循环之外的定时器更新，但读取它的代码运行在事件循环上：循环永久卡死时，同一线程里的看门狗也读不到结果（推断，依据是 JavaScript 回调只在事件循环上执行）。卡死的判定因此要交给 worker 线程或外部进程，常见做法是主线程定期写一个时间戳到共享内存，由 worker 线程检查它多久没变。
- **JVM**：`ThreadMXBean.findDeadlockedThreads()` 查找因等待对象监视器或可拥有同步器而形成死锁环的平台线程[[12]](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/ThreadMXBean.html)。看门狗线程周期调用它，返回非空即可判定死锁，这是少数无需阈值的判据。
- **Go**：运行时没有内置业务看门狗，但 Go 1.23 起 `debug.SetCrashOutput` 可指定额外文件，把未处理的 panic 与不可恢复错误同步写入该文件[[13]](https://pkg.go.dev/runtime/debug)。`GOTRACEBACK=crash` 按操作系统方式崩溃，在 Unix 上触发 `SIGABRT` 生成 core dump[[14]](https://pkg.go.dev/runtime)。业务卡死仍需自写判定：由独立 goroutine 检查工作计数器在两次采样间是否增长。

![进程内看门狗看得见卡死，外部看门狗只看得见沉默](assets/20-service-degradation-self-healing/fig-03.svg)

进程内看门狗也有代价：它和业务共享同一个进程的 CPU 与内存。SRE 书在 CPU 饥饿一节写道，服务器里的内部看门狗发现服务器没有进展，就让服务器崩溃；如果看门狗事件是从远端触发、和请求排在同一个队列里，崩溃原因还会变成请求饥饿[[2]](https://sre.google/sre-book/addressing-cascading-failures/)。CPU 被节流时，看门狗线程自己也拿不到时间片，它看到的「没有进展」可能只是整体变慢。所以看门狗的判据最好是相对量（业务计数器是否推进，事件循环延迟是否持续高于阈值），再配合第 2.3 节的刹车，避免在全组过载时集体自杀。

### 2.3 两段式与组级刹车

把摘流和退出拆成两段，可以把误判的代价降到最低。

第一段只摘流。看门狗每秒采样一次心跳与延迟，事件循环延迟的 P99 超过 1 s（示意阈值）时，把 `/ready` 改为返回 503；kubelet 连续 3 次探测失败后，把 Pod 从端点里摘出。这一段可逆：卡顿消失后 `/ready` 恢复 200，Pod 重新接流量，没有丢任何状态。

第二段才退出。卡死持续超过 30 s（示意阈值）且没有触到组级刹车时，看门狗先写线程栈和堆快照到交给边车的目录，再以约定的退出码退出，由 kubelet 按退避规则重启容器。退出码要和其他退出原因区分开：Kubernetes v1.35 起 beta 并默认开启的 `ContainerRestartRules` 允许在单个容器上用 `restartPolicyRules` 按退出码决定是否重启，文档的例子只在退出码为 42 时重启[[7]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)。看门狗的退出码重启，配置错误一类的退出码不重启，可以少进几次无意义的崩溃循环。

![看门狗先摘流，卡死不退才转储自杀](assets/20-service-degradation-self-healing/fig-04.svg)

组级刹车针对共模故障。下游依赖变慢、一份错误配置下发到所有副本时，每个副本的看门狗都会同时判定卡死。没有刹车，整组会同时退出、同时冷启动，可用副本降到 0。刹车的做法是让看门狗在退出前先取一个组级配额：一个窗口内自退的副本超过组的 25%（示意），后来者只保留第一段的摘流并告警，不再退出。`watchdog_brake()` 给出：20 个副本、刹车线 25% 时，一个窗口内最多自退 5 个，至少保留 15 个副本（75%）。配额可以放在 Kubernetes 的 Lease 对象或任何支持原子比较并交换的存储里，存储不可达时按「不退出」处理，让刹车失效的方向偏保守。

这道刹车有公开的先例。第 5.1 节的 Windows Azure 2012 年闰日故障里，Fabric Controller 设有 HI 阈值，被判定故障的服务器过多时，整个集群进入类似 HI 的状态，停止内部发起的软件更新并关闭自动服务修复，复盘写明它是为了防止一个级联的软件缺陷让整个集群停机[[15]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)。SRE 书也给了同样的处置：一半任务在启动、另一半因过载探测失败即将被杀时，临时关掉健康检查，可能让系统稳定下来[[2]](https://sre.google/sre-book/addressing-cascading-failures/)。

### 2.4 降级开关：先关富字段，备用保障数据要一直在用

退出是最后一步。更早的一步是在进程内关掉非核心功能，把 CPU 和连接留给核心路径。示意：一个请求的核心路径耗 6 ms CPU，个性化推荐、富文本渲染等富字段再耗 4 ms；关掉富字段后，单核容量从 100 req/s 升到 166.7 req/s，提高 66.7%（`degrade_capacity()`）。这部分容量可以抵消一个僵尸副本被摘掉后其余副本多承担的负载。

降级路径有一个常见陷阱：平时从不执行。AWS Builders' Library 的文章总结了回退逻辑的几个问题：它难以测试；文中的例子是各台 Web 服务器的本地缓存最终在差不多同一时间失效，所有服务器同时直接访问数据库；平时不执行的回退在故障时触发，很可能失败或扩大影响范围[[16]](https://aws.amazon.com/builders-library/avoiding-fallback-in-distributed-systems/)。文章给出的改法是把回退变成故障转移，服务持续运行回退与非回退两套逻辑，以及主动把数据推到服务所在处，减少响应请求时的活动部件；结论是偏爱在生产中持续执行的代码路径，而不是很少执行的那些[[16]](https://aws.amazon.com/builders-library/avoiding-fallback-in-distributed-systems/)。

落到进程内：「降级到本地静态备用保障」的那份数据，最好由后台任务定期刷新并在正常路径上也被读取（例如作为远程配置不可用时的默认值，平时每次启动都加载并校验），这样它坏掉的时候在平时就能发现。AWS 的静态稳定性文章给出同一个方向：在静态稳定的设计里，依赖受损时整个系统仍能继续工作[[17]](https://aws.amazon.com/builders-library/static-stability-using-availability-zones/)。全站级的功能开关与熔断开关架构（开关评估一致性、开关系统自身故障）在 CTL-16，本篇只讨论单个进程在本地能做的降级。

值班期间核查看门狗、熔断器状态以及 OOM 转储与退出参数是否就位，可执行：

```bash
# Inspect local circuit-breaker state, degradation flags, and watchdog stall counters
curl -sS -m 5 'http://127.0.0.1:9090/metrics' | grep -E '(circuit_breaker_state|degrade_mode|watchdog_stall)'
# Verify JVM OOM dump-and-exit flags and confirm the dump directory is not tmpfs
jcmd <pid> VM.flags | tr ' ' '\n' | grep -E 'HeapDump|ExitOnOutOfMemoryError'
df -hT /var/dumps
```

## 第 3 章 · 转储后重启：先留现场，再让平台重启，现场交给容器外的进程带走

自动重启的代价是现场消失：进程退出后，堆里的泄漏对象、卡死线程的栈都随之丢失，下一次故障还会重来。转储后重启要解决三个问题：转储有没有写出来，写完之前进程有没有被杀，写出来的文件在 Pod 删除之前有没有被带走。

### 3.1 HotSpot 在第一次 OOM 时做什么

HotSpot 的 `report_java_out_of_memory()` 用一个原子标志保证只处理一次：多个线程差不多同时报告 OOM 时，只有第一个线程进入处理流程，源码注释说明这是为了避免重复转储或重复执行数据收集命令[[3]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/utilities/debug.cpp)。处理顺序是固定的：

1. `HeapDumpOnOutOfMemoryError` 开启时写堆转储，注释写明转储在 `OnOutOfMemoryError` 命令之前；
2. 执行 `OnOutOfMemoryError` 指定的命令；
3. `CrashOnOutOfMemoryError` 开启时以不可恢复错误终止，生成错误日志与 core 文件；
4. `ExitOnOutOfMemoryError` 开启时调用 `os::_exit(3)` 退出，注释写明这是不运行任何清理钩子的快速退出[[3]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/utilities/debug.cpp)。

几个由此推出的操作要点。第一，后续 OOM 不再转储，也不再执行命令；如果没有开 `ExitOnOutOfMemoryError`，进程会带着可能已经死掉若干线程的状态继续运行，这正是第 1 章的僵尸副本。第二，退出码是 3，不是被内核 OOM Killer 终止时的 137，两者在 `lastState.terminated` 里一眼可分。第三，关闭钩子不运行，RT-17 讲的排空逻辑不会执行，在途请求直接中断。

`ExitOnOutOfMemoryError` 与 `CrashOnOutOfMemoryError` 两个参数是 JDK 8u92 加入的[[18]](https://www.oracle.com/java/technologies/javase/8u92-relnotes.html)。`HeapDumpOnOutOfMemoryError`、`HeapDumpPath`、`HeapDumpGzipLevel` 在 `globals.hpp` 里标记为 `MANAGEABLE`，可以在运行中用 `jcmd <pid> VM.set_flag` 打开，不用重启；`ExitOnOutOfMemoryError` 没有这个标记[[19]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/globals.hpp)。

参数说明还有一个限定词：这几个参数都只作用于「从 JVM 抛出」的 OOM[[19]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/globals.hpp)。直接缓冲区耗尽时的 `Cannot reserve … bytes of direct buffer memory` 由 `java.nio.Bits` 的 Java 代码用 `new OutOfMemoryError(...)` 构造并抛出[[20]](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java)。它不经过虚拟机内部分配失败触发的 `report_java_out_of_memory()` 路径，因此不会触发转储与退出（推断）。这类 OOM 的自保只能靠应用自行捕获退出，或由看门狗检测吞吐停滞。

### 3.2 文件名、PID 1 与第二次 OOM

转储文件名的规则在 `heapDumper.cpp` 里：默认在工作目录写 `java_pid<pid>.hprof`，开了 gzip 则是 `.hprof.gz`；`HeapDumpPath` 指向已存在的目录时在其下使用默认文件名，否则当作完整文件名；同一个进程里后续的转储在文件名后加 `.1`、`.2` 这样的序号；OOM 路径的转储不先做 GC[[4]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/services/heapDumper.cpp)。写文件调用的是 `dump(..., overwrite=false)`，在 Linux 上对应 `open()` 加 `O_CREAT | O_EXCL`，文件已存在就失败；失败时 JVM 打印 `Unable to create <path>: <原因>`，不写转储[[4]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/services/heapDumper.cpp)[[21]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/os/linux/os_linux.cpp)。

容器里这条规则会出问题。入口直接 `exec java` 时，Java 进程是容器里的 PID 1，每次启动的默认文件名都是 `java_pid1.hprof`；`java` 命令文档给出的 `-XX:HeapDumpPath=./java_pid%p.hprof` 写法里 `%p` 代表进程号[[22]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)，展开后同样是 1。转储目录如果放在 emptyDir 上，它在容器崩溃后仍然保留，这正是选它的理由[[5]](https://kubernetes.io/docs/reference/storage/volume-types/)；可是第一次 OOM 留下的 `java_pid1.hprof` 还没被移走时，重启后的进程第二次 OOM 会因为同名文件已存在而无法创建转储（推断，依据是上面的序号只在同一进程内递增，新进程的序号从头开始，而文件以独占方式创建）。

修法是让每次启动的路径不同：入口脚本用启动时间和 Pod 名建一个子目录，把它传给 `-XX:HeapDumpPath`；或者让上传边车在上传成功后删除本地文件。后一种做法还顺带解决了空间问题。

### 3.3 时间与空间：转储要赶在 kubelet 动手之前写完

转储期间 Java 线程停在安全点，由 JVM 自己应答的 HTTP liveness 探针也就没有响应（推断，依据是 HotSpot 的堆转储作为虚拟机操作执行）。从第一次探测失败算起，kubelet 的终止预算是：

$$
\text{预算} = \text{periodSeconds}\times\text{failureThreshold} + \text{terminationGracePeriodSeconds} = 10\times3+30 = 60\ \text{s}
$$

三个默认值分别来自探针文档[[1]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)与 Pod 生命周期文档（优雅终止期默认 30 s）[[7]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)。`dump_budget()` 假设转储文件约等于已用堆大小、本地盘写入 200 MiB/s（示意）：堆 4 GiB 时转储约 20.48 s，在 60 s 之内；堆 16 GiB 时约 81.92 s，超出预算，kubelet 会在文件写完之前终止容器，留下一个截断的文件。对大堆服务，可以把 liveness 的 `failureThreshold × periodSeconds` 放宽到大于转储时间，或者干脆不给它配 liveness，交给 `ExitOnOutOfMemoryError` 和第 2 章的看门狗；探针文档也写明，进程能在出问题时自行崩溃的话，不一定需要 liveness 探针[[1]](https://kubernetes.io/docs/concepts/workloads/pods/probes/)。

空间同样要预先算。emptyDir 在容器崩溃后保留，但 Pod 因任何原因从节点上移除时，其中的数据被永久删除[[5]](https://kubernetes.io/docs/reference/storage/volume-types/)。kubelet 把 emptyDir（tmpfs 类型除外）计入本地临时存储，Pod 用量超过允许值时，kubelet 设置驱逐信号并驱逐该 Pod[[23]](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)。一份转储把 Pod 推过临时存储上限，结果是整个 Pod 连同这份转储一起被删除。示意临时存储上限 10 GiB：4 GiB 的堆能放下 2 份转储，16 GiB 的堆一份也放不下。tmpfs 类型的 emptyDir 不是出路，它写入的文件计入容器的内存上限[[5]](https://kubernetes.io/docs/reference/storage/volume-types/)，kubelet 也把它记为容器内存用量[[23]](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)，在 OOM 现场再往内存里写一份堆的副本只会更糟。`HeapDumpGzipLevel` 可取 1 到 9，默认 0 不压缩[[19]](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/globals.hpp)，能减小文件，代价是转储期间更多的 CPU。

![OOM 转储先于退出，上传交给容器外的边车](assets/20-service-degradation-self-healing/fig-05.svg)

图中 1→4 四步由 JVM 按固定顺序完成，第 5 步由同一 Pod 里的上传边车在主容器退出后执行：边车监听转储目录，文件大小稳定后上传到对象存储，确认上传成功再删本地文件。主容器的重启不等上传完成。按示意的上行带宽 100 MiB/s，4 GiB 的转储上传约 40.96 s，16 GiB 约 163.84 s；这段时间里如果 Pod 被删除，没传完的文件就丢了，所以发布系统在删除带有未上传转储的 Pod 前最好先等边车完成。

### 3.4 Node.js 与 Go 的对应做法

Node.js 的 `--heapsnapshot-near-heap-limit=max_count` 在 V8 堆接近上限时写堆快照，最多写 `max_count` 份；该参数在 v15.1.0 与 v14.18.0 加入，在 v25.4.0、v24.13.1、v22.22.1 中去掉了实验标记[[24]](https://nodejs.org/api/cli.html)。文档同时提醒，生成快照本身要占用时间和内存，堆越大需要的资源越多；进程用掉的内存超过系统认为合适的量时，可能被系统直接终止[[24]](https://nodejs.org/api/cli.html)。容器里这意味着快照可能正好把进程推过 cgroup 上限，换来一个 137 而不是一份快照，所以 `--max-old-space-size` 要给快照留出余量（推断）。

Go 没有类似的 OOM 转储开关。可用的现场有两样：`debug.SetCrashOutput` 把崩溃错误输出另写一份到 emptyDir 上的文件，重启后仍能读到上次崩溃栈[[13]](https://pkg.go.dev/runtime/debug)；`GOTRACEBACK=crash` 在 Unix 上触发 `SIGABRT` 生成 core dump[[14]](https://pkg.go.dev/runtime)。core 文件落盘路径由节点 `core_pattern` 决定，容器内通常无权修改，需要提前与节点运维约定（推断）。

## 第 4 章 · 防群体共振：同时上线的副本会同时死，错峰靠抖动、令牌与退避边界

同一个版本、同样的流量、同样的泄漏速率，意味着同样的寿命。一次全量发布把所有副本的启动时间对齐，泄漏就会让它们在同一时刻到达上限。本章把这种现象称为相位锁定，并计算三种错峰手段各能保住多少副本。

### 4.1 相位锁定：512 min 后整组同时 OOM

示意参数：20 个副本同时上线，预热后内存 1024 MiB，容器上限 2048 MiB，每分钟泄漏 2 MiB，从退出到重新就绪需要 90 s。到达上限的时间是：

$$
T_{\text{oom}} = \frac{\text{limit} - \text{base}}{\text{leak}} = \frac{2048 - 1024}{2} = 512\ \text{min}
$$

即 8 h 32 min（`t_oom()`）。`simulate()` 以 3 s 为步长模拟 24 h：没有任何错峰时，20 个副本在第 512.0 min 同一步 OOM，同时重启，90 s 后又同时就绪，于是第二次同时 OOM 发生在第 1025.5 min。24 h 内共 40 次 OOM，最低可用副本数为 0，而且每次持续 90 s。

重启本身不会打散相位。kubelet 对第一次崩溃立即重启[[7]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)，所有副本又一起从零开始泄漏。定时轮换如果没有随机量，效果也一样：给所有副本配同一个固定寿命，等于把 OOM 换成同时轮换，可用副本照样在同一时刻降到 0。

### 4.2 随机寿命：±20% 的抖动够不够

第一个手段是给每个进程一个随机的计划寿命，到期后主动优雅退出。示意取计划寿命为 $`T_{\text{oom}}`$ 的 75%，即 384 min，再加 ±20% 的均匀抖动（`lifetime_window()`）：

$$
L \sim U[0.8\,L_0,\ 1.2\,L_0] = [307.2,\ 460.8]\ \text{min},\qquad T_{\text{oom}} - 1.2\,L_0 = 51.2\ \text{min}
$$

最长寿命距 OOM 还有 51.2 min 的余量。20 个副本在 384 min 的平均寿命里均匀错开的话，相邻两次轮换间隔 19.2 min。

成熟的运行时都提供这类开关，而且大多带随机量：

- Heroku 的 dyno 每 24 小时轮换一次，外加最多 216 分钟的随机量，文档写明目的是防止同一应用的所有 dyno 同时重启，所以 dyno 最长运行 24 小时加 216 分钟[[6]](https://devcenter.heroku.com/articles/dyno-restarts)。
- Gunicorn 的 `max_requests` 默认 0，用于限定 worker 处理请求数后重启（文档称之为限制内存泄漏损害的简单办法）。`max_requests_jitter` 默认 0（19.2 版加入），给每个 worker 上限加上 `randint(0, max_requests_jitter)` 以错开重启，避免所有 worker 同时重启[[8]](https://gunicorn.org/reference/settings/)。
- systemd 的 `RuntimeMaxSec=` 设置服务的最长运行时间，默认 `infinity`；`RuntimeRandomizedExtraSec=` 在它之上再加 0 到指定值之间均匀分布的时长，250 版加入[[9]](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)。
- uWSGI 的 `max-worker-lifetime` 在指定秒数后重载 worker（默认关闭），`reload-on-rss` 在 RSS 超过指定兆字节数时重载；选项说明里这两项都只有阈值，没有随机量[[25]](https://uwsgi-docs.readthedocs.io/en/latest/Options.html)。

只靠抖动还不够。`simulate()` 的结果：抖动之后全天没有 OOM，但最低可用副本数是 16，出现在 6 h 起的那个区间。原因是 20 个独立的随机时刻落在 153.6 min 宽的区间里，难免有几个挤在同一个 90 s 的重启窗口内。`first_wave_overlap()` 用 10,000 次蒙特卡洛试验估计第一轮轮换：至少 2 个副本同时重启的概率为 98.2%，至少 3 个为 23.8%。

### 4.3 重启令牌与 PDB：并发上限交给谁来管

第二个手段是给主动重启加并发上限：进程到期后先取一个组级令牌，拿到才退出，同时最多 2 个（示意，相当于 PDB 的 `maxUnavailable: 2`）。`simulate()` 的结果：抖动加令牌，24 h 内最低可用副本数为 18，没有 OOM，最长的一次等令牌只等了 1.30 min，远小于 51.2 min 的余量。

![无抖动时整组同时 OOM，抖动加令牌最低保住 18 个](assets/20-service-degradation-self-healing/fig-06.svg)

图中每 90 min（1.5 h）取一次最低可用副本数，横轴是 16 个区间的起点，依次为 0、1.5、3、4.5、6、7.5、9、10.5、12、13.5、15、16.5、18、19.5、21、22.5 h。无抖动的曲线在 7.5 h 与 16.5 h 两个区间降到 0；只抖动的曲线最低 16，此后在 18 到 20 之间波动；抖动加令牌的曲线最低 18，多数区间是 19 或 20。

令牌在 Kubernetes 里有现成的实现：PodDisruptionBudget。集群管理方用调用驱逐 API 的工具下线 Pod，而不是直接删除，PDB 才能生效；`kubectl drain` 提交的驱逐请求可能被暂时拒绝，工具会周期重试，直到 Pod 全部终止或超时[[26]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)。可是 PDB 只管经过驱逐 API 的那部分下线。Kubernetes 的中断文档写明：非自愿中断无法被 PDB 阻止，但会计入预算；直接删除 Deployment 或 Pod 会绕过 PDB；滚动升级中被删除或不可用的 Pod 计入预算，但 Deployment、StatefulSet 等工作负载在滚动升级时不受 PDB 限制[[26]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)。

![PDB 只拦驱逐，拦不住崩溃、删除和滚动发布](assets/20-service-degradation-self-healing/fig-07.svg)

因此，让 PDB 承担重启令牌，轮换就要由一个调用驱逐 API 的外部控制器发起，而不是进程自己退出。descheduler 的 `PodLifeTime` 策略按 Pod 年龄等条件驱逐，从最老的 Pod 开始处理，驱逐通过 eviction 子资源完成，从而遵守 PDB，年龄上限用 `maxPodLifeTimeSeconds` 设置[[27]](https://github.com/kubernetes-sigs/descheduler)。它本身不加随机量：同时创建的 Pod 会同时超龄，这时 PDB 把它们排成每次 2 个的队列，效果接近上面的令牌。进程自己按随机寿命退出、OOM、看门狗自退都不经过驱逐 API，PDB 拦不住，只能靠寿命错开和第 2 章的组级刹车。还有一个配合：OOM 等非自愿中断计入预算，会让 PDB 暂时拒绝新的驱逐，主动轮换在故障期间自动暂停，这是想要的行为。中断文档建议把 `unhealthyPodEvictionPolicy` 设为 `AlwaysAllow`，以便节点排空时能驱逐行为异常的应用[[26]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)，否则一个已经不就绪的 Pod 可能卡住整个排空流程，PDB 与节点排空的死锁见姊妹书 [PLT-10｜多集群平台｜Kubernetes 舰队升级与 API 弃用治理：原地升级 vs 蓝绿重建、节点滚动排空与 PDB 死锁](https://zyaochen.github.io/sre-platform/10-k8s-fleet-upgrades-lifecycle/)。

### 4.4 CrashLoopBackOff：自动重启的安全边界

最后一个边界来自 kubelet 的退避。Pod 生命周期文档描述了顺序：第一次崩溃时按 `restartPolicy` 立即重启；之后的重启施加指数退避，延迟 10 s、20 s、40 s……封顶 300 s（5 分钟）；容器连续运行 10 分钟没有问题，kubelet 就重置它的退避计时[[7]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)。`backoff_sequence()` 据此给出第 1 到第 8 次重启前的延迟：0、10、20、40、80、160、300、300 s，第 7 次重启首次碰到封顶，此前累计等待 310 s。

退避与「每运行多久崩溃一次」叠加，会形成一个断崖。设每次从启动到就绪 60 s（示意），每运行 $`U`$ 分钟崩溃一次。$`U`$ 小于 10 min 时退避不清零，稳态下每次都等 300 s；$`U`$ 不小于 10 min 时每次都从立即重启开始：

$$
A = \begin{cases} \dfrac{U - 1}{U + 5}, & U < 10\ \text{min} \\[2ex] \dfrac{U - 1}{U}, & U \ge 10\ \text{min} \end{cases}
$$

`crashloop_availability()` 的结果：U = 2 min 时服务时间占比 14.3%，U = 5 min 为 40.0%，U = 8 min 为 53.8%，U = 9.9 min 为 59.7%；U = 10 min 跳到 90.0%，U = 20 min 为 95.0%，U = 60 min 为 98.3%。20 个副本都每 2 分钟崩溃一次时，整组只剩 2.86 个副本的容量。

![每次活不过 10 分钟，退避把可用度压到六成以下](assets/20-service-degradation-self-healing/fig-08.svg)

这给自动重启划了一条线：计划寿命、看门狗退出间隔都要远大于 10 分钟；一个刚启动不到 10 分钟就被看门狗判死的进程，再次退出只会进入更长的等待，此时看门狗应退回第一段的摘流，而不是继续退出。这条线也有版本差异：`ReduceDefaultCrashLoopBackOffDecay` 自 v1.33 为 alpha 且默认关闭，开启后退避从 1 s 起、封顶 60 s。`KubeletCrashLoopBackOffMax` 自 v1.35 为 beta 并默认开启，允许用 kubelet 配置 `crashLoopBackOff.maxContainerRestartPeriod` 改写 300 s 上限[[7]](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)。不同节点的封顶值可能不同，算例里的 300 s 要换成集群的实际配置。

对照 Heroku：dyno 第一次崩溃立即重启，之后的冷却期依次最多 20、40、60、180、320 分钟，此后每 320 分钟尝试一次[[6]](https://devcenter.heroku.com/articles/dyno-restarts)。320 分钟是 kubelet 300 s 封顶的 64 倍。两者的取舍不同：kubelet 的短封顶让偶发崩溃很快恢复，代价是持续崩溃的进程每 5 分钟冷启动一次，每次都会给依赖方带来一轮连接与缓存预热的冲击。

核查 Pod 探针失败与重启退避事件，并在触发主动轮换前确认 PDB 允许的中断预算，可执行：

```bash
# Inspect Pod termination state, probe failures, and CrashLoopBackOff events
kubectl describe pod <pod> | grep -A 15 -E 'Last State:|Events:'
# Check PodDisruptionBudget allowed disruptions before voluntary pod eviction
kubectl get pdb \
  -o custom-columns='NAME:.metadata.name,MIN:.spec.minAvailable,MAX_UNAVAIL:.spec.maxUnavailable,ALLOWED:.status.disruptionsAllowed'
```

## 第 5 章 · 典型故障与公开事故：闰日缺陷沿自愈路径扩散、随机寿命的厂商实践与同步 OOM

本章第一个案例是自愈机制把一个处处相同的软件缺陷当成独立硬件故障处理，第二个是厂商公开的随机寿命与退避参数，第三个是示意。全系列已记录一起同步动作打满云厂商限额的事故：Datadog 2023 年 3 月 8 日因基础镜像遗留安全更新通道，systemd 更新在多区域同时自动生效，systemd-networkd 重启删掉了 Cilium 路由。数万节点同时替换形成惊群并触发区域速率限制[[28]](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)，完整分析见 [SRE-18｜云原生｜Kubernetes 时代的 SRE：控制循环、声明式与工作负载生命周期](https://zyaochen.github.io/sre-runbook/18-kubernetes-sre/) 第 10 节。liveness 探针查下游导致全量重启的示意与 NRE Labs 的探针重启循环见 RT-17 第 5 章。

### 5.1 【公开事故】Windows Azure 2012：闰日缺陷沿服务修复路径扩散

Windows Azure 在 2012 年 3 月 9 日发布的复盘交代了机制[[15]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)。每台服务器上的主机代理（HA）与虚拟机里的来宾代理（GA）之间要交换一张传输证书，GA 生成证书时把有效期的结束日期写成「当前日期的年份加一」。2 月 29 日生成的证书结束日期是 2013 年 2 月 29 日，这个日期不存在，证书生成失败。缺陷在太平洋时间 2 月 28 日 16:00（世界时 2 月 29 日 0 点）立即触发，影响所有新建 VM 的 GA。

接下来是自愈链条。HA 等待 GA 连接超时 25 分钟后会重新初始化 VM 操作系统并重启；从未运行过客户代码的干净 VM 连续三次超时后，HA 便判定为硬件故障（认为否则 GA 会上报错误）。HA 向 Fabric Controller 报告服务器故障，后者将服务器置为「Human Investigate」（HI），并按自动服务修复流程把该机上的 VM 迁往其他服务器。迁出的 VM 在 GA 初始化时再次触发同一缺陷，带动更多服务器进入 HI，形成级联[[15]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)。

![Azure 闰日：自愈把同一个缺陷搬遍集群](assets/20-service-degradation-self-healing/fig-09.svg)

时间线全部取自复盘原文，括号里是距 16:00 的分钟数，由 `azure_2012()` 复算：

- 17:15，服务器 HI 阈值被触发，复盘写明恰好是 75 分钟，即 3 × 25 分钟超时（+75）。阈值触发后整个集群进入类似 HI 的状态，停止内部发起的软件更新，关闭自动服务修复。
- 18:38，开发人员定位到缺陷（+158）。
- 18:55，为防止客户扩容、部署等操作造成更多影响，全球所有集群关闭服务管理功能，复盘称这是第一次采取这一步（+175）。
- 22:00 左右制订好修复版 GA 的测试与发布计划，23:20 修复代码就绪（+440），次日 01:50 在测试集群完成测试（+590）。
- 02:11，一个生产集群更新成功，随即推向所有集群（+611）。
- 05:23，宣布多数集群恢复服务管理（+803）。

第二阶段的故障来自修复本身，也是一次同步动作。七个集群在缺陷触发时刚开始滚动升级，处于新旧版本混跑的状态，团队决定把它们的 HA 退回旧版并配上修复后的 GA。平时 HA 与 GA 的更新遵守名为 Update Domain 的可用性约束，要花好几个小时；这一次在单台服务器上测试通过后，团队选择了「blast」更新，让所有服务器同时换上旧版 HA。更新包里带着为新版 HA 写的网络插件，两者不兼容，而单台服务器的测试没有检查 VM 的网络连通性。02:47 推送之后，这七个集群里的每一台 VM，包括原本健康的，全部断网；集群到 08:00 才基本恢复[[15]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)。绕开 Update Domain 的同时更新，相当于第 4 章里拿掉了重启令牌。微软向 Windows Azure Compute、Access Control、Service Bus 与 Caching 的所有客户提供受影响计费月 33% 的服务抵扣，不论其服务是否受到影响。

复盘列出的改进与本篇的防护措施一一对应[[15]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)：

- **故障隔离**：复盘写明系统错误地认为是硬件出了问题，而不是 GA。连续超时被当成独立的硬件故障，而这其实是一个处处相同的软件缺陷，相当于第 2 章的看门狗没有区分共模故障。
- **优雅降级**：要有更细粒度的控制，以便关掉服务的某些部分而让其他部分继续运行。对应进程内的降级开关。
- **快速失败的检测**：GA 失败要等一个长超时后的 75 分钟才暴露出来。对应第 1 章的摘流时限。

HI 阈值本身就是组级刹车，它在 17:15 生效，止住了服务修复的继续扩散，复盘说这让运维人员有机会在问题继续发展前接手修复。没有它的话会怎样，复盘没有写；按机制推断，以大约 1000 台服务器为一个集群的规模[[15]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)，服务修复会持续把 VM 迁向尚未受影响的服务器，直到集群里能接收 VM 的服务器都进入 HI（推断）。

### 5.2 【厂商公告】Heroku 的 216 分钟随机寿命与 320 分钟冷却

Heroku 的 dyno 重启文档把两条防共振的规则写成了平台默认行为[[6]](https://devcenter.heroku.com/articles/dyno-restarts)。

一是轮换：所有 dyno（包括一次性 dyno）每 24 小时轮换一次，外加最多 216 分钟的随机量；一个应用有多个 dyno 时，各自按 0 到 216 分钟的随机差在不同时间轮换。文档直接给出理由：防止同一应用的所有 dyno 同时重启。这与第 4 章的 ±20% 抖动是同一个思路，区别是 Heroku 只在固定的 24 小时上单向加随机量。

二是崩溃退避：第一次崩溃立即重启，再崩溃就进入冷却期，依次最多 20、40、60、180、320 分钟，之后每 320 分钟尝试一次。它比 kubelet 的 300 s 封顶长 64 倍，换来的是持续崩溃的应用不会每 5 分钟冷启动一次去冲击依赖方。

放在一起看，三类平台的默认值是：Heroku 的轮换随机量默认开启；Gunicorn 的 `max_requests` 与 `max_requests_jitter` 默认都是 0[[8]](https://gunicorn.org/reference/settings/)；systemd 的 `RuntimeMaxSec=` 默认 `infinity`，随机量要另配 `RuntimeRandomizedExtraSec=`[[9]](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)。在后两者上启用定期重启却不配随机量，就回到了 4.1 节的相位锁定。

### 5.3 【示意】20 个副本在同一分钟 OOM

以下为按机制构造的示意场景，数字为算例。

一个 Java 服务部署 20 个副本，容器上限 2048 MiB，预热后内存 1024 MiB，`-XX:+HeapDumpOnOutOfMemoryError -XX:+ExitOnOutOfMemoryError` 都已开启，转储目录挂在 emptyDir 上。一次全量发布在 09:00 完成，新版本引入一个每分钟泄漏 2 MiB 的缓存。

17:32，也就是上线后 512 min，20 个副本在同一分钟内 OOM。每个副本按第 3.1 节的顺序先写 `java_pid1.hprof`、再以退出码 3 退出。kubelet 对第一次崩溃立即重启，20 个副本同时冷启动，90 s 内没有可用副本；上游的重试在这 90 s 里全部失败。值班人员看到的是一次持续 90 s 的全量不可用，以及 20 份转储。

第二个问题在 8 h 32 min 之后出现。上传边车只负责上传，不删本地文件，重启后的进程第二次 OOM 时，`java_pid1.hprof` 已经存在，转储创建失败，日志里只有一行 `Unable to create`（按 3.2 节的推断）。如果堆再大一些，emptyDir 里的旧转储还会把 Pod 推过临时存储上限，整个 Pod 被驱逐，旧转储也一起丢失。

修复分三步，对应前几章的算例。第一，给每个进程配随机计划寿命 [307.2, 460.8] min，到期优雅退出；第二，退出前取组级令牌，同时最多 2 个，由 PDB 加 descheduler 实现，或者在应用里用 Lease 实现；第三，转储路径加启动时间子目录，边车上传成功后删除本地文件。按 `simulate()`，这样做之后 24 h 内没有 OOM，最低可用副本数从 0 升到 18。泄漏本身仍要修，随机寿命只是在修好之前不让它变成全组同时下线；修复的线索就在第一份转储里，分析方法见 RT-19。

## 第 6 章 · Runbook：看门狗、OOM 转储与防共振重启

- [ ] **探针能否看见卡死**：`kubectl get pod <pod> -o jsonpath='{.spec.containers[*].readinessProbe}'`；`/ready` 由独立线程或管理端口应答、不经过业务线程池或事件循环 → 改为由看门狗驱动就绪状态（第 2.3 节）。
- [ ] **摘流时限**：用 `python3 calc/20.py` 的 `detection_share()` 代入本服务的副本数与窗口；`periodSeconds × failureThreshold` 大于算出的 $`W/(100z)`$（示意服务为 30 s）→ 收紧 readiness，或由进程内看门狗提前摘流。
- [ ] **事件循环卡死**：Node.js 用 `monitorEventLoopDelay()` 读延迟直方图；P99 连续 3 次采样超过 1 s（示意阈值）→ `/ready` 返回 503；主线程时间戳 30 s 不更新（示意阈值）→ 由 worker 线程写现场并退出。
- [ ] **JVM 死锁**：看门狗周期调用 `ThreadMXBean.findDeadlockedThreads()`，返回非空 → `jcmd <pid> Thread.print > <dump-dir>/threads.txt` 后按约定退出码退出。
- [ ] **组级刹车**：运行 `kubectl get pods -l app=<app> -o jsonpath='{range .items[*]}{.status.containerStatuses[0].lastState.terminated.exitCode}{"\n"}{end}' | sort | uniq -c`。单窗口内看门狗退出码副本超 25%（示意阈值）→ 看门狗切为只摘流，先查下游与配置等共模原因。
- [ ] **OOM 参数**：执行 `jcmd <pid> VM.flags -all | grep -E 'HeapDumpOnOutOfMemoryError|HeapDumpPath|ExitOnOutOfMemoryError'`。未开转储 → 用 `jcmd <pid> VM.set_flag HeapDumpOnOutOfMemoryError true` 临时打开；未开 `ExitOnOutOfMemoryError` → 下次发布补上，防首次 OOM 后带病运行。
- [ ] **退出码分流**：执行 `kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`。`exitCode=3` → JVM 堆 OOM，查转储；137 且 `OOMKilled` → 容器上限，转 RT-01/RT-04；看门狗约定退出码 → 查日志与刹车计数。
- [ ] **转储文件名**：`kubectl exec <pod> -c <sidecar> -- ls -l <dump-dir>`；存在未上传的 `java_pid1.hprof` → 下一次 OOM 的转储会失败（推断），把 `HeapDumpPath` 改为按启动时间分目录，边车上传后删除。
- [ ] **转储时间预算**：将「已用堆 MiB ÷ 转储盘写入 MiB/s」与 `periodSeconds × failureThreshold + terminationGracePeriodSeconds`（默认 60 s）对比，并用 `dump_budget()` 复算。转储时间更长 → 放宽 liveness 或移除由 JVM 应答的 liveness。
- [ ] **转储空间**：`kubectl get pod <pod> -o jsonpath='{.spec.containers[*].resources.limits.ephemeral-storage}'`；上限 ÷ 堆大小小于 1 → 提高上限或换独立卷；emptyDir 的 `medium` 为 `Memory` → 改回磁盘。
- [ ] **相位锁定**：执行 `kubectl get pods -l app=<app> -o custom-columns=NAME:.metadata.name,STARTED:.status.containerStatuses[0].state.running.startedAt`。超 25% 副本在同 5 分钟内启动（示意阈值）且内存同斜率上涨 → 加随机寿命，并用 `t_oom()` 估算下次同步 OOM 时刻。
- [ ] **轮换参数的随机量**：Gunicorn `max_requests` 大于 0 而 `max_requests_jitter` 为 0，或 systemd 配了 `RuntimeMaxSec=` 没配 `RuntimeRandomizedExtraSec=` → 补上随机量，取寿命的 20% 左右（示意）。
- [ ] **PDB 与退避**：执行 `kubectl get pdb -n <ns>`，若 `ALLOWED DISRUPTIONS` 持续为 0 → 检查 `unhealthyPodEvictionPolicy` 是否设为 `AlwaysAllow`。若 `kubectl get pods` 出现 `CrashLoopBackOff` 且重启间隔不足 10 分钟 → 退避在累积，用 `crashloop_availability()` 估剩余容量并修根因，勿靠放宽 liveness 掩盖。

## 延伸阅读

- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，探针语义、端点收敛与计划内停机的排空预算。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，转储本身的停顿代价与拿到转储之后怎样分析。
- 本书：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，看门狗所用的 Event Loop Lag 口径。
- 本书：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，退出码 137 与 `OutOfMemoryError` 的分流。
- [CTL-16｜变更控制｜功能开关与熔断开关：评估一致性、开关依赖、过期开关清理与开关系统自身故障](https://zyaochen.github.io/sre-control/16-feature-flags-kill-switch/)：全站级的开关与熔断开关架构。
- [CTL-06｜过载与准入｜弃载：自适应 LIFO 与 CoDel、优先级与按成本弃载、弃载点选在哪一层](https://zyaochen.github.io/sre-control/06-load-shedding/)：瞬时过载用弃载处理，不用重启。
- [CTL-08｜过载与准入｜熔断与异常摘除的动态行为：半开探测、恢复振荡、摘除上限与负载均衡联动](https://zyaochen.github.io/sre-control/08-circuit-breaker-outlier/)：客户端侧的异常摘除与摘除上限。
- [CTL-12｜伸缩与编排｜协调循环与自动化爆炸半径：选主、reconcile 风暴、级联驱逐与速率限制](https://zyaochen.github.io/sre-control/12-reconcile-automation-blast-radius/)：自动化动作的速率上限，组级刹车的控制面版本。
- [SYS-09｜硬件与虚拟化｜启动链路与内核韧性：UEFI、systemd、kpatch 热补丁、kdump 与 Watchdog](https://zyaochen.github.io/sre-system/09-boot-kpatch-kdump/)：系统级看门狗与内核崩溃转储。
- [SYS-15｜集群与混部｜Kubelet 资源治理：QoS 分级、WorkingSet 口径、驱逐水线与容器 OOM 归因](https://zyaochen.github.io/sre-system/15-kubelet-qos-eviction/)：临时存储与内存驱逐的 kubelet 侧机制。
- [PLT-10｜多集群平台｜Kubernetes 舰队升级与 API 弃用治理：原地升级 vs 蓝绿重建、节点滚动排空与 PDB 死锁](https://zyaochen.github.io/sre-platform/10-k8s-fleet-upgrades-lifecycle/)：Kubernetes 舰队升级、节点滚动排空与 PDB 死锁的平台侧治理。
- [PLT-17｜混沌与冷启动｜混沌工程实验设计与安全保护：稳态假说、故障注入层次、自动中止与演练真效度](https://zyaochen.github.io/sre-platform/17-chaos-engineering-game-days/)：混沌工程实验设计与自动中止的安全保护。

## 参考文献

[1] Kubernetes. Liveness, Readiness, and Startup Probes (2026) [https://kubernetes.io/docs/concepts/workloads/pods/probes/](https://kubernetes.io/docs/concepts/workloads/pods/probes/)

[2] Mike Ulrich. Addressing Cascading Failures, Site Reliability Engineering (2016) [https://sre.google/sre-book/addressing-cascading-failures/](https://sre.google/sre-book/addressing-cascading-failures/)

[3] OpenJDK. HotSpot debug.cpp, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/utilities/debug.cpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/utilities/debug.cpp)

[4] OpenJDK. HotSpot heapDumper.cpp, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/services/heapDumper.cpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/services/heapDumper.cpp)

[5] Kubernetes. Volume Types (2026) [https://kubernetes.io/docs/reference/storage/volume-types/](https://kubernetes.io/docs/reference/storage/volume-types/)

[6] Heroku. Dyno Restarts (2026) [https://devcenter.heroku.com/articles/dyno-restarts](https://devcenter.heroku.com/articles/dyno-restarts)

[7] Kubernetes. Pod Lifecycle (2026) [https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/)

[8] Gunicorn. Settings (2026) [https://gunicorn.org/reference/settings/](https://gunicorn.org/reference/settings/)

[9] systemd. systemd.service (2026) [https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)

[10] systemd. sd_notify (2026) [https://www.freedesktop.org/software/systemd/man/latest/sd_notify.html](https://www.freedesktop.org/software/systemd/man/latest/sd_notify.html)

[11] Node.js. Performance measurement APIs (2026) [https://nodejs.org/api/perf_hooks.html](https://nodejs.org/api/perf_hooks.html)

[12] Oracle. ThreadMXBean, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/ThreadMXBean.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/ThreadMXBean.html)

[13] Go. Package runtime/debug (2026) [https://pkg.go.dev/runtime/debug](https://pkg.go.dev/runtime/debug)

[14] Go. Package runtime (2026) [https://pkg.go.dev/runtime](https://pkg.go.dev/runtime)

[15] Bill Laing. Summary of Windows Azure Service Disruption on Feb 29th, 2012, Microsoft Azure Blog (2012) [https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)

[16] Jacob Gabrielson. Avoiding fallback in distributed systems, Amazon Builders' Library (2019) [https://aws.amazon.com/builders-library/avoiding-fallback-in-distributed-systems/](https://aws.amazon.com/builders-library/avoiding-fallback-in-distributed-systems/)

[17] Mike Furr. Static stability using Availability Zones, Amazon Builders' Library (2019) [https://aws.amazon.com/builders-library/static-stability-using-availability-zones/](https://aws.amazon.com/builders-library/static-stability-using-availability-zones/)

[18] Oracle. JDK 8u92 Update Release Notes (2016) [https://www.oracle.com/java/technologies/javase/8u92-relnotes.html](https://www.oracle.com/java/technologies/javase/8u92-relnotes.html)

[19] OpenJDK. HotSpot globals.hpp, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/globals.hpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/share/runtime/globals.hpp)

[20] OpenJDK. java.nio.Bits, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java](https://github.com/openjdk/jdk21u/blob/master/src/java.base/share/classes/java/nio/Bits.java)

[21] OpenJDK. HotSpot os_linux.cpp, jdk21u (2026) [https://github.com/openjdk/jdk21u/blob/master/src/hotspot/os/linux/os_linux.cpp](https://github.com/openjdk/jdk21u/blob/master/src/hotspot/os/linux/os_linux.cpp)

[22] Oracle. The java Command, Java SE 21 Tool Specifications (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)

[23] Kubernetes. Local ephemeral storage (2026) [https://kubernetes.io/docs/concepts/storage/ephemeral-storage/](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)

[24] Node.js. Command-line API (2026) [https://nodejs.org/api/cli.html](https://nodejs.org/api/cli.html)

[25] uWSGI. uWSGI Options (2026) [https://uwsgi-docs.readthedocs.io/en/latest/Options.html](https://uwsgi-docs.readthedocs.io/en/latest/Options.html)

[26] Kubernetes. Disruptions (2026) [https://kubernetes.io/docs/concepts/workloads/pods/disruptions/](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)

[27] Kubernetes SIGs. descheduler README (2026) [https://github.com/kubernetes-sigs/descheduler](https://github.com/kubernetes-sigs/descheduler)

[28] Alexis Lê-Quôc. 2023-03-08 Incident: Infrastructure connectivity issue affecting multiple regions, Datadog (2023) [https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/](https://www.datadoghq.com/blog/2023-03-08-multiregion-infrastructure-connectivity-issue/)

---

上一篇：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md) · [目录](./README.md) · 下一篇：[RT-21｜索引｜应用运行时 Runbook 总表与公开事故案例库](./21-runtime-runbook-index.md)
