# RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍

> 进程为一个请求付出的内存，是线上字节依次乘以压缩比、解码放大倍数与 GC 余量后的结果；网关按线上字节限长，进程按解码后的对象树付内存，两者之间的倍数差决定了容器承载上限。
> 本文拆解 JSON 解码堆放大、Protobuf/gRPC 默认上限不对称、压缩的带宽与载荷拐点，以及解压炸弹四层上限，给出可复算算术与值班排查清单。

## 核心结论

- **10 MiB 的 JSON 解码后占 24 到 82 MiB**：同一份 10 MiB 的 JSON，在 1.2 节的实测环境里，Python `json.loads` 的堆峰值是输入的 7.2 倍，Go 解码到 `any` 是 4.9 倍，解码到结构体是 1.4 倍。响应侧也一样，Kubernetes 在 v1.33 引入流式 LIST 之前，10 个并发、各返回 1GB 的 LIST 请求要用 70–80GB 内存，流式编码后降到 3GB[[1]](https://kubernetes.io/blog/2025/05/09/kubernetes-v1-33-streaming-list-responses/)。
- **并发 50 个就超出 4 GiB**：把实测倍数代进预算公式，Python 需要 4612 MiB，超出 4096 MiB 的容器 516 MiB；Go 解码到 `any` 时还要乘上 `GOGC=100` 的堆目标系数[[2]](https://go.dev/doc/gc-guide)，需要 6924 MiB，并发上限只剩 26 个。
- **编解码与压缩是机群级的固定开销**：对一个大型机群的剖析显示，包括 Protocol Buffers 处理、RPC、压缩在内的「数据中心税」可占全部 CPU 周期的近 30%[[3]](https://research.google/pubs/profiling-a-warehouse-scale-computer/)；常被引用的「15%–40%」单服务经验口径缺少公开可核验出处，本篇只采用上述机群口径。
- **压缩只在慢链路和大载荷上划算**：按 lzbench 公布的单核速度，10 MB 载荷在 1 Gbps 链路上不压缩传输 80.0 ms，zlib -1 串行做完压缩、传输、解压要 175.2 ms，zstd -1 是 59.4 ms[[4]](https://raw.githubusercontent.com/inikep/lzbench/master/README.md)。对小块 JSON 实测，1 Gbps 上 gzip 要到 1048 B 与 2107 B 之间才开始省时间，10 Gbps 上测到的范围内都不划算。
- **上限要卡在解压之后**：DEFLATE 的压缩比最高约 1032:1[[5]](https://www.bamsoftware.com/hacks/zipbomb/)，1 MiB 线上字节按 1000:1 解开是 1000 MiB，4 个请求就填满 3584 MiB 的余量；gRPC 的 4 MiB 默认接收上限按解压后的大小计[[6]](https://raw.githubusercontent.com/grpc/grpc-java/master/core/src/main/java/io/grpc/internal/GrpcUtil.java)，urllib3 在 2025-12 到 2026-05 之间三次发版补流式解压的绕过路径[[7]](https://github.com/urllib3/urllib3/security/advisories/GHSA-2xpw-w6gg-jr37)。

本篇落在全书「连接与协议」维度上，观测量是载荷放大倍数：进程为一个请求付出的峰值内存除以它在线上的字节数。RT-09 和 RT-10 讲连接本身怎样失衡和泄漏，本篇讲连接上搬运的字节进了进程以后会变成多大；同一条路径上的 CPU 耗尽问题（正则回溯、深嵌套）在 RT-12，跨版本的 Schema 兼容在 RT-16。

![一个请求的内存是线上字节乘上三个倍数](assets/11-serialization-payload-amplification/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 请求体限了 10 MiB，为什么 50 个并发就 OOM | 对象树放大倍数 k、GC 余量 g、并发预算 | `tracemalloc`、`runtime.MemStats`、`python3 calc/11.py` |
| 第 2 章 | 换成 Protobuf 或 gRPC 后上限落在哪里 | 消息大小与嵌套深度的默认值、反射编解码、机群级开销 | 框架源码里的默认常量、`grpc` 错误码 |
| 第 3 章 | 开 gzip 为什么变慢，多大的载荷才值得压缩 | 串行模型的拐点带宽、小载荷的固定成本、压缩上下文内存 | lzbench、实测计时、`python3 calc/11.py` |
| 第 4 章 | 1 MiB 的限额为什么挡不住解压后上 GB | 压缩比上限、解压后计数、各层上限的作用对象 | `MaxBytesReader`、`maxOutputLength`、gRPC 接收上限 |
| 第 5 章 | 公开事故里载荷上限是怎样出问题的 | 多跳消息上限不一致、流式解压绕过、解析期 GC 停顿 | 复盘原文、安全公告与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 线上 10 MiB，堆里 82 MiB：JSON 解码的内存放大与并发预算

网关和 Web 框架限制的是请求体的字节数，进程付出的却是解码后整棵对象树的内存。两者的比值随语言、目标类型和数据形状变化，1.2 节对同一份数据测到的范围是 1.4 到 7.2 倍（图中写作 1.4–7.2），这个倍数乘上并发数，决定一个容器能同时接住多少个大请求。

### 1.1 单位与口径：MiB 与 MB、Heap 与 RSS、最小值与分位数

本篇内存一律写 MiB 与 GiB（1 MiB = 1024 × 1024 字节）。链路速率和压缩吞吐沿用基准测试的十进制写法：1 Gbps = 125 MB/s，1 MB = 1,000,000 字节，lzbench 与 zstd 的 MB/s 都按这个口径读；第 3 章的 10 MB 载荷是十进制的 10,000,000 字节，与第 1 章的 10 MiB（10,485,760 字节）不是同一个数。

本章测的是堆：Python 用 `tracemalloc` 统计解码期间 Python 分配器的峰值，Go 用 `runtime.MemStats` 读 GC 之后的存活堆（HeapAlloc 差值）和累计分配量（TotalAlloc 差值），Node 读 `process.memoryUsage().heapUsed` 的增量。RSS 是进程实际驻留的物理页，通常比堆大，多出的部分包括分配器碎片、运行时元数据和还没归还给操作系统的空闲页，cgroup 计的是后者这一侧；RSS 与容器限额的关系见 [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)。所以本章的倍数是下界，换算成容器预算时还要留出 RSS 与堆之间的差。

计时方面，第 3 章的小载荷计时取 7 轮、每轮 2000 次的最小值，代表没有排队和缓存失效时的单次成本，既不是均值也不是分位数；orjson README 给的是中位数延迟[[8]](https://raw.githubusercontent.com/ijl/orjson/master/README.md)。线上判断压缩是否拖慢请求，要看 P99，排队会把单次成本放大。

### 1.2 实测：同一份 JSON，四个放大倍数

测试数据由 `calc/11.py` 里的 `synthetic_json()` 生成：一个 JSON 数组，86,792 条小记录，每条有整数 id、两个短字符串、一个浮点数、一个布尔值和 1–3 个标签，共 10,485,853 字节（10.00 MiB）。环境是 Apple M4 Pro，Python 3.9.6、Go 1.26.1、Node 26.7.0。

| 解码方式 | 主口径 | 倍数 k | 另一口径 | 耗时 |
|---|---|---|---|---|
| Python 3.9.6 `json.loads` | 峰值 71.7 MiB | 7.2 | 解码结束时仍占 61.7 MiB（6.2 倍） | 239 ms |
| Go 1.26.1 `json.Unmarshal` 到 `any` | GC 后存活 48.9 MiB | 4.9 | 累计分配 56.0 MiB（5.6 倍） | 73 ms |
| Go 1.26.1 `json.Unmarshal` 到 `[]Rec` | GC 后存活 13.9 MiB | 1.4 | 累计分配 41.4 MiB（4.1 倍） | 78 ms |
| Node 26.7.0 `JSON.parse` | heapUsed 增量 19.2 MiB | 1.9 | GC 后仍为 19.2 MiB | 33 ms |

倍数 k 定义为解码新增的堆除以输入字节，不含请求体本身。差距来自目标类型。解码到 `any` 时，Go 文档说明 `Unmarshal` 会按需分配 map、slice 和指针[[9]](https://pkg.go.dev/encoding/json)，每条记录变成一个 `map[string]any`，每个值装进接口；解码到结构体时字段名不再逐条存储，存活堆降到 1.4 倍，但累计分配仍有 4.1 倍，这些临时分配要靠 GC 回收，峰值落在两者之间。Python 的每个 dict、str、float 都是独立的堆对象，所以倍数最高。V8 对同形对象共享隐藏类，倍数较低；这一点是对结果的解释，属于推断，没有逐项拆分 V8 的堆。

这组数字随数据形状变化很大。短字段、大量小对象的数组放大最多；以长字符串为主的文档，对象头占比低，倍数会接近 1。把它当作本服务的值之前，用 `python3 calc/11.py --measure` 或同样的方法对真实载荷测一次。

![同一份 10 MiB JSON，堆放大 1.4 到 7.2 倍](assets/11-serialization-payload-amplification/fig-02.svg)

Go 的 `json.Decoder` 还有一个容易误读的地方：文档写明解码器自带缓冲，可能从底层 Reader 读出超过当前 JSON 值所需的数据[[9]](https://pkg.go.dev/encoding/json)。它适合逐个读取流里的多个值，但单个值仍然整体解码进内存，流式读取不等于内存有界。

### 1.3 预算公式：每个请求的 F、GC 系数 g 与并发上限

一个 S MiB 的请求体在解码完成时同时持有原始字节和对象树：

$$F = S \times (1 + k)$$

N 个这样的请求并发，加上进程基线 $`M_{base}`$，再乘上 GC 余量系数 g，要落在容器上限 L 之内：

$$M_{peak} = g \times (M_{base} + N \times F) \le L$$

反解出并发上限：

$$N_{max} = \left\lfloor \frac{L / g - M_{base}}{F} \right\rfloor$$

g 对 Go 有明确来源：GC 指南给出的堆目标是 Target heap memory = Live heap + (Live heap + GC roots) × GOGC / 100[[2]](https://go.dev/doc/gc-guide)，忽略 GC roots、`GOGC=100` 时，堆可以长到存活量的 2 倍才触发下一轮回收，所以 Go 取 g = 2。Python 的峰值是 `tracemalloc` 直接测到的，Node 的 V8 堆有自己的扩容策略，本篇对两者取 g = 1，这会低估 RSS。`GOMEMLIMIT` 可以压低 Go 的这部分余量，代价是 GC 更频繁，见 [RT-02｜内存与回收｜Go 运行时内存、GC 与 GMP 调度：GOGC、GOMEMLIMIT、大对象与调度器卡顿](./02-go-runtime-gc-scheduler.md)。

`calc/11.py` 的 `json_heap_budget()` 取 S = 10 MiB、N = 50、L = 4096 MiB、$`M_{base}`$ = 512 MiB（L 与基线为示意）：

| 运行时与目标类型 | k | F | N × F | 合计需要 | 相对 4096 MiB | N_max |
|---|---|---|---|---|---|---|
| Python `json.loads` | 7.2 | 82 MiB | 4100 MiB | 4612 MiB | 超出 516 MiB | 43 |
| Go 解码到 `any` | 4.9 | 59 MiB | 2950 MiB | 6924 MiB | 超出 2828 MiB | 26 |
| Go 解码到结构体 | 1.4 | 24 MiB | 1200 MiB | 3424 MiB | 余 672 MiB | 64 |
| Node `JSON.parse` | 1.9 | 29 MiB | 1450 MiB | 1962 MiB | 余 2134 MiB | 123 |

Python 那一行里，50 个请求的对象树合计 4100 MiB，单这一项就超过了整个容器。Go 解码到 `any` 的存活堆比 Python 小，乘上 g = 2 之后反而需要最多的内存。同样是 Go，换成结构体就从 26 个并发变成 64 个。

![50 个 10 MiB JSON 并发，4 GiB 容器超出 516 MiB](assets/11-serialization-payload-amplification/fig-03.svg)

这个公式给出两个可以直接操作的旋钮。一是降低 k：解码到具体类型而不是通用容器，或者流式处理数组元素、处理完一条丢一条。二是限制 N：在解码之前按请求体大小申请一个内存配额（信号量的单位是 MiB 而不是请求数），总配额取 $`L / g - M_{base}`$。后一种做法与 [RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md) 的有界队列是同一个思路，只是计量单位从条数换成字节。

### 1.4 响应侧也会放大：Kubernetes 流式 LIST 省下的 20 倍

放大不只发生在解码。Kubernetes v1.33 的博客描述了 API server 的编码路径：原来的编码器把整个响应序列化进一块连续内存，再一次性调用 `ResponseWriter.Write`[[1]](https://kubernetes.io/blog/2025/05/09/kubernetes-v1-33-streaming-list-responses/)。大 LIST 请求因此要同时持有对象缓存、编码中间结果和完整的响应字节。博客给出的基准是 10 个并发 LIST 请求、每个返回 1GB，内存从 70–80GB 降到 3GB，作者称之为 20 倍的改进；流式编码之所以能让内存可预测，是因为单个 Kubernetes 对象通常受 etcd 限制在 1.5 MiB 以内[[1]](https://kubernetes.io/blog/2025/05/09/kubernetes-v1-33-streaming-list-responses/)，每次只需要缓冲一个对象。

`calc/11.py` 的 `k8s_streaming_list()` 把它换算成与 k 相同的口径：10 GB 数据，改造前内存是数据量的 7–8 倍，改造后是 0.3 倍。这个 7–8 倍与实测 Python 的 7.2 倍处在同一量级，说明一次性物化的放大在服务端编码侧同样存在。

Go 1.25 以 `GOEXPERIMENT=jsonv2` 提供了新的 JSON 实现，发布说明写的是编码性能与旧实现持平、解码明显更快[[10]](https://go.dev/doc/go1.25)。它改变的是速度，上面的预算公式依然适用：只要还是把整个文档解码成一棵树，F 就由数据形状决定。

## 第 2 章 · 二进制格式省字节不省上限：Protobuf、gRPC 与 JSON 库的默认边界

换成二进制格式能减少线上字节和解析 CPU，但各框架的默认上限多半管的是嵌套深度和单个值，很少管一次请求的总量；有几项默认值干脆是「不限」。

### 2.1 机群视角：编解码与压缩占了多少 CPU

常被提及的「序列化占微服务 15%–40% CPU」经验口径缺少公开可核验出处。能找到的一手数据来自机群剖析：ISCA 2015 的论文对一个仓储级计算机连续剖析，把 Protocol Buffers 处理、RPC、哈希、压缩、内存分配与数据搬运归为「数据中心税」，摘要写这部分可占全机群作业周期的近 30%[[3]](https://research.google/pubs/profiling-a-warehouse-scale-computer/)；正文里 11 个月的观察是这部分稳定在全部执行周期的 22–27%，其中约四分之一花在压缩和解压上。

MICRO 2021 的论文专门剖析了同一机群的 Protocol Buffers 用法，开篇判断序列化框架带来高占比的计算开销，并据此设计了硬件加速器，相对作为基线的 RISC-V SoC 平均快 6.2–11.2 倍，相对 Xeon 服务器平均快 3.8 倍[[11]](https://research.google/pubs/a-hardware-accelerator-for-protocol-buffers/)。这两篇给的是机群总量，落到单个服务上可能高得多，也可能低得多；判断本服务的比例，用持续剖析看编解码函数的 CPU 占比，方法见 [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)。

### 2.2 Protobuf：大消息、2 GiB 与反射编解码

Protobuf 官方文档对大消息的态度很直接：Protobuf 并不是为处理大消息设计的，经验上单条消息超过 1 MB 时，就该考虑换一种组织方式[[12]](https://protobuf.dev/programming-guides/techniques/)。常见的一种情况是超大的 repeated 字段：一条消息里装几十万个元素，解码时一次性分配，和第 1 章的 JSON 数组是同一种放大；二进制格式的 k 通常更小，这一点本篇没有实测，属于推断。拆成流式 RPC 的多条消息，或者分页返回，能把 F 压回到单条消息的量级。

硬上限写在 Proto Limits 页面里：任何消息的序列化形式都要小于 2GiB，因为这是所有实现都支持的最大值；文档同时建议对请求和响应的大小设界[[13]](https://protobuf.dev/programming-guides/proto-limits/)。同一页给出的反序列化嵌套深度上限是 Java 100 层、C++ 100 层、Go 10000 层（文档注明计划降到 100）[[13]](https://protobuf.dev/programming-guides/proto-limits/)。2 GiB 是格式能表示的上限，离单个请求合理的内存预算差了好几个数量级。

性能陷阱在代码生成选项里。`optimize_for` 可以取 `SPEED`、`CODE_SIZE` 或 `LITE_RUNTIME`，默认是 `SPEED`，影响 C++ 与 Java 的代码生成；选 `CODE_SIZE` 时，生成的代码依赖共享的、基于反射的实现，体积小得多，但操作会更慢[[14]](https://protobuf.dev/programming-guides/proto3/)。在大型代码库里为了缩小二进制而全局改成 `CODE_SIZE`，编解码热点会整体退到反射路径上；排查时先看 `.proto` 文件的选项，再看火焰图里是不是反射调用占了大头。

### 2.3 gRPC：接收 4 MiB，发送 MaxInt32

gRPC 把接收侧的默认上限定在 4 MiB，发送侧几乎不限。grpc-go 的服务端和客户端源码都定义了接收上限 1024 × 1024 × 4、发送上限 `math.MaxInt32`[[15]](https://raw.githubusercontent.com/grpc/grpc-go/master/server.go)[[16]](https://raw.githubusercontent.com/grpc/grpc-go/master/clientconn.go)；grpc-java 的 `DEFAULT_MAX_MESSAGE_SIZE` 同样是 4 MiB，注释明确这是入站消息的最大未压缩大小[[6]](https://raw.githubusercontent.com/grpc/grpc-java/master/core/src/main/java/io/grpc/internal/GrpcUtil.java)。

这种不对称带来一种常见的报错形态：服务端发出一个 20 MiB 的响应，发送端照常发出，接收端在解码前以 `ResourceExhausted` 拒绝。顺手把客户端的接收上限调成最大值，会同时拆掉解压后的那道检查。grpc-go 的 `decompress()` 在解压时最多读到上限加 1 字节，超出就报「message after decompression larger than max」；源码注释写明，上限等于 MaxInt64 时这个限制无法生效，于是不加限制[[17]](https://raw.githubusercontent.com/grpc/grpc-go/master/rpc_util.go)。按源码推断，在 64 位平台上把 `MaxCallRecvMsgSize` 设成 `math.MaxInt`，就落进这个分支。

更稳妥的改法是在调用侧按方法设上限：返回大列表的方法改成流式 RPC，或者给这一个方法单独调大接收上限，其余方法保持 4 MiB。

### 2.4 JSON 库的默认约束：深度和单值有限，总量常常不限

Jackson 从 2.15 起提供 `StreamReadConstraints`。2.19 的源码里，默认最大嵌套深度 1000，数字最长 1000 个字符，字段名最长 50,000，单个字符串最长 20,000,000 个字符（2000 万，注释说明 2.15.0 最初是 5,000,000），而文档总长度的默认值是 -1，也就是不限[[18]](https://raw.githubusercontent.com/FasterXML/jackson-core/2.19/src/main/java/com/fasterxml/jackson/core/StreamReadConstraints.java)。一个由大量正常大小字段组成的 500 MiB 文档可以通过所有默认检查。

Python 的 orjson 在数组或对象嵌套到 1024 层时抛 `JSONDecodeError`；它 README 里的基准以中位数延迟计，`twitter.json` 反序列化 orjson 0.5 ms、标准库 2.2 ms，相差 4.2 倍，序列化 0.1 ms 对 1.3 ms，相差 11.1 倍[[8]](https://raw.githubusercontent.com/ijl/orjson/master/README.md)。换库降低的是 CPU，对象树仍然是 Python 对象，第 1 章的 k 不会因此变小多少；这一点是推断，本篇没有对 orjson 测堆。

![默认上限多半限深度和单值，很少限总量](assets/11-serialization-payload-amplification/fig-04.svg)

把这些默认值放在一起看：限深度、限单个字符串的约束主要防的是解析器 CPU 和栈耗尽，那部分在 [RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md)；限总量的那一道，多数库默认留给调用方，需要在读请求体的地方自己设。

## 第 3 章 · 压缩是用 CPU 换带宽：1 Gbps 上的拐点与小载荷的反效果

压缩能不能缩短一次请求，取决于省下的传输时间是否大于压缩和解压的 CPU 时间。这个比较有一个拐点带宽，链路比它快时压缩就是净损失；对单核速度慢的算法，这个拐点可以低到几百 Mbit/s。

### 3.1 串行模型与拐点带宽

把一次传输拆成压缩、传输、解压三段串行执行，各用一个核。载荷 S、链路带宽 B、压缩比 r、压缩速度 $`C_c`$、解压速度 $`C_d`$：

$$T_{raw} = \frac{S}{B}, \qquad T_{comp} = \frac{S}{C_c} + \frac{S}{r B} + \frac{S}{C_d}$$

$`T_{comp} < T_{raw}`$ 的条件整理后是：

$$B < B^{*} = \frac{1 - 1/r}{1/C_c + 1/C_d}$$

`calc/11.py` 的 `compress_crossover()` 用 lzbench 2.4 README 的数据代入。这组数据是 AMD EPYC 9555P 单线程压 Silesia 语料（211,947,520 字节）：zlib 1.3.2 -1 压缩 89.0 MB/s、解压 297 MB/s、压缩后为原大小的 36.45%。同组测试里 zlib -6 为 26.8 MB/s、314 MB/s、32.19%，zstd 1.5.7 -1 为 411 MB/s、1351 MB/s、34.53%[[4]](https://raw.githubusercontent.com/inikep/lzbench/master/README.md)。zstd 自己的 README 在另一台机器（i7-9700K）上给出相近的排序：zstd 1.5.7 -1 压缩比 2.896、压缩 510 MB/s、解压 1550 MB/s，brotli 1.1.0 -1 是 2.883、290 MB/s、425 MB/s，zlib 1.3.1 -1 是 2.743、105 MB/s、390 MB/s[[19]](https://raw.githubusercontent.com/facebook/zstd/dev/README.md)。

10 MB 载荷的结果：

| 算法 | r | 拐点 B* | 1 Gbps 上压缩 / 传输 / 解压（ms） | 1 Gbps 合计 | 10 Gbps 合计 |
|---|---|---|---|---|---|
| 不压缩 | 1 | — | 0 / 80.0 / 0 | 80.0 ms | 8.0 ms |
| zlib -1 | 2.74 | 43.5 MB/s = 348 Mbit/s | 112.4 / 29.2 / 33.7 | 175.2 ms | 148.9 ms |
| zlib -6 | 3.11 | 16.7 MB/s = 134 Mbit/s | 373.1 / 25.8 / 31.8 | 430.7 ms | 407.6 ms |
| zstd -1 | 2.90 | 206.3 MB/s = 1651 Mbit/s | 24.3 / 27.6 / 7.4 | 59.4 ms | 34.5 ms |

在 1 Gbps 链路上，只有 zstd -1 比不压缩快；zlib -1 单是压缩就要 112.4 ms，已经超过不压缩的整段传输。到了 10 Gbps，三种算法都比不压缩慢。zlib -6 的压缩比只比 -1 高一点，压缩时间却是 3 倍多，在这个模型里要链路慢于 134 Mbit/s 才比不压缩快、慢于约 13 Mbit/s 才比 zlib -1 快，在数据中心常见链路上都不划算。

![1 Gbps 上只有 zstd -1 比不压缩快](assets/11-serialization-payload-amplification/fig-05.svg)

串行模型偏保守。实际的流式实现会让三段重叠，合计时间接近三段里最长的那段：zlib -1 在 1 Gbps 上是 112.4 ms，仍然慢于 80.0 ms；zstd -1 是 27.6 ms。另一方面，模型没算压缩占用的 CPU 本身也是容量：在 CPU 已经吃紧的服务上，压缩省下的带宽是用其他请求的排队时间换来的。

### 3.2 小载荷：固定成本让压缩得不偿失

第 3.1 节按每字节成本计算，没有固定成本。小载荷上固定成本占主导：gzip 格式的头和尾合计 18 字节（10 字节头加 8 字节的 CRC32 与 ISIZE）[[20]](https://www.rfc-editor.org/rfc/rfc1952.txt)，每次压缩还要初始化压缩器状态。下面以 Apple M4 Pro、Python 3.9.6 的 zlib 1.2.12（gzip level 1）从同一份合成 JSON 截取不同长度做实测，`calc/11.py` 的 `small_payload_threshold()` 按这组数据计算净节省，即少传字节在链路上省下的时间减去压缩与解压耗时：

| 压缩前 | gzip 后 | 压缩比 | 压缩 + 解压 | 1 Gbps 净节省 | 10 Gbps 净节省 |
|---|---|---|---|---|---|
| 107 B | 108 B | 0.99 | 5.0 µs | −5.0 µs | −5.0 µs |
| 348 B | 165 B | 2.11 | 5.9 µs | −4.4 µs | −5.8 µs |
| 574 B | 199 B | 2.88 | 6.6 µs | −3.6 µs | −6.3 µs |
| 1048 B | 267 B | 3.93 | 7.1 µs | −0.9 µs | −6.5 µs |
| 2107 B | 392 B | 5.38 | 8.3 µs | +5.4 µs | −6.9 µs |
| 4109 B | 623 B | 6.60 | 10.3 µs | +17.6 µs | −7.5 µs |
| 16420 B | 2095 B | 7.84 | 23.1 µs | +91.5 µs | −11.6 µs |
| 65545 B | 7966 B | 8.23 | 89.9 µs | +370.7 µs | −43.8 µs |

107 字节的载荷压缩后变成 108 字节，比原文还长。在 1 Gbps 上，净节省在 1048 B 与 2107 B 之间由负转正，也就是 1 到 2 KiB 之间；在 10 Gbps 上，测到的整个范围都是负数。用最大一行估算，实测环境每字节的压缩加解压成本是 1.37 ns/B，对这份数据的拐点带宽约 640 MB/s = 5124 Mbit/s。

![实测：1 Gbps 上 JSON 过了 1 到 2 KiB 压缩才划算](assets/11-serialization-payload-amplification/fig-06.svg)

这里的拐点比第 3.1 节的 zlib -1 高出一个数量级（5124 对 348 Mbit/s），原因有两个：合成 JSON 重复度高，压缩比到 8.23，而 Silesia 只有 2.74；实测用的笔记本核心也比服务器单线程快。结论因此不能直接搬用，拐点由数据的 r 和所在机器的 $`C_c`$、$`C_d`$ 共同决定，用 `python3 calc/11.py` 换成自己的数据和速度重算一次再定阈值。

两个常用组件的默认值已经体现了这种权衡。nginx 的 `gzip_comp_level` 默认是 1，`gzip_min_length` 默认只有 20 字节，而且只依据响应头里的 Content-Length 判断，没有这个头的响应不受它约束；官方示例配置把它设成 1000[[21]](https://nginx.org/en/docs/http/ngx_http_gzip_module.html)。gRPC 的压缩文档允许发送方在压缩收益很小或为负时不压缩，即使通道和调用都设置了压缩[[22]](https://grpc.io/docs/guides/compression/)。

### 3.3 压缩上下文的内存与安全代价

压缩器是有状态的。zlib 的 `zconf.h` 写明 deflate 的内存需求是 (1 << (windowBits+2)) + (1 << (memLevel+9)) 字节，默认 windowBits = 15、memLevel = 8 时为 128K + 128K[[23]](https://raw.githubusercontent.com/madler/zlib/develop/zconf.h)；解压侧的窗口是 32 KiB。`calc/11.py` 的 `deflate_context_memory()` 按每条连接保留一个压缩器算：每条 256 KiB，10000 条长连接（示意）就是 2500 MiB。对短请求，每次新建压缩器的初始化成本落在第 3.2 节的固定成本里；对长连接，常驻的上下文就是内存。

Discord 2024 年的工程博客完整记录了这种权衡。网关连接从 2017 年起用 zlib 压缩，消息缩小 2 到 10 倍。第一次试 zstd 时用的是非流式模式，结果比流式 zlib 还差：MESSAGE_CREATE 消息用 zlib 平均约 250 字节，用 zstd 超过 750 字节，user_guild_settings_update 的压缩比 zlib 为 13.95、zstd 为 12.26[[24]](https://discord.com/blog/how-discord-reduced-websocket-traffic-by-40-percent)。改成流式 zstd 之后，跨消息复用上下文，一类消息的压缩比从 6 升到接近 10，载荷从 270 字节降到 166 字节；博客写的每字节压缩耗时是 zlib 约 100 微秒、zstd 45 微秒。最终参数是压缩级别 6、chainlog 和 hashlog 为 16、windowlog 为 18[[24]](https://discord.com/blog/how-discord-reduced-websocket-traffic-by-40-percent)。

代价同样写在博客里：网关进程的大部分内存是 zstd 的流式上下文，调参时还碰上了 BEAM 的内存碎片问题[[24]](https://discord.com/blog/how-discord-reduced-websocket-traffic-by-40-percent)。他们试过字典压缩，READY 载荷从 2,517,725 字节压到 306,745 字节，加字典只到 306,098；TYPING_START 从 636 字节压到 466 字节，加字典能到 187 字节，但综合考虑后放弃了字典[[24]](https://discord.com/blog/how-discord-reduced-websocket-traffic-by-40-percent)。标题里的结果是 WebSocket 流量降低 40%。这个案例说明压缩上下文越大压缩比越好，内存也按连接数线性增长，windowlog 18 就是在这两者之间选的点。

压缩还有一个与性能无关的代价：压缩后的长度会泄露明文信息。gRPC 文档说明，为单条消息关闭压缩有助于防范 BEAST 和 CRIME 攻击[[22]](https://grpc.io/docs/guides/compression/)；nginx 文档提醒 TLS 下的压缩响应可能受 BREACH 攻击[[21]](https://nginx.org/en/docs/http/ngx_http_gzip_module.html)。响应里同时含有用户可控内容和密钥类字段时，这类接口不压缩。

用真实业务载荷样本对比 `gzip` 与 `zstd` 的压缩比与耗时，并在有界读取下校验解压体积：

```bash
# Benchmark gzip vs zstd size and wall-clock time on a representative payload
time gzip -c -6 payload.json > payload.json.gz
time zstd -q -3 -c payload.json > payload.json.zst
ls -lh payload.json payload.json.gz payload.json.zst
# Check decompressed byte size with a hard upper bound to avoid disk/RAM exhaustion
gzip -dc payload.json.gz | head -c 10485761 | wc -c
```

## 第 4 章 · 解压炸弹：上限设在线上字节还是解压之后

解压炸弹利用的是第 1 章公式里的 r：网关看到的线上字节很小，进程拿到的是乘上压缩比之后的字节，再乘上解码的 k。只在线上字节处设限，r 那一项就没有上界。

### 4.1 压缩比能有多大

单层 DEFLATE 的压缩比有理论上限。研究 zip 炸弹的论文指出，zip 解析器普遍支持的 DEFLATE 算法，压缩比不可能超过 1032[[5]](https://www.bamsoftware.com/hacks/zipbomb/)。实测验证：1 GiB 的全零数据，`gzip -9` 压到 1,043,656 字节，压缩比 1028.8:1，接近这个上限；`zstd -19` 压到 33,006 字节，压缩比 32532:1。zstd 没有 DEFLATE 那样的单块上限，同样 1 MiB 的线上字节，用 zstd 能解出 31.8 GiB，用 gzip 是 1029 MiB。

文件格式层面还能更大。经典的 42.zip 有一个 42 374 字节的旧版本，层层递归全部解开后约 4.5 PB；同一篇论文构造的非递归炸弹靠在 zip 容器内重叠文件，42 kB 解出 5.5 GB，10 MB 解出 281 TB，压缩比超过 2800 万[[5]](https://www.bamsoftware.com/hacks/zipbomb/)，这项工作发表在 USENIX WOOT 2019[[25]](https://www.usenix.org/conference/woot19/presentation/fifield)。HTTP 的 `Content-Encoding` 不会递归解 zip，但允许把多种编码串起来，例如 `gzip, zstd`，每多一层就多乘一次 r，urllib3 在 2.6.0 起把这条链限制在 5 层[[26]](https://github.com/urllib3/urllib3/security/advisories/GHSA-gm62-xv2j-4w53)。

zstd 还带来窗口内存的问题。RFC 8878 规定窗口最大可到 3.75 TB，同时建议解码器至少支持 8 MB 的窗口，各解码器可以自行选择支持更高或更低的上限[[27]](https://www.rfc-editor.org/rfc/rfc8878.txt)。窗口大小写在帧头里，由发送方决定，所以接收端除了限输出字节，还要限解码器愿意分配的窗口。

### 4.2 只限线上字节时的算术

`calc/11.py` 的 `bomb_budget()` 算一个示意场景：网关把请求体限在 1 MiB，压缩比 1000:1（略低于 DEFLATE 的上限），容器 4096 MiB，基线 512 MiB，余量 3584 MiB。

- 不设解压后上限：每个请求解出 1000 MiB（0.98 GiB），4 个并发请求就填满余量，还没算解码对象树的 k。
- 解压后上限 4 MiB（与 gRPC 默认接收上限相同）：每个请求最多占 4 MiB，同样的余量能容纳 896 个请求。

![解压后不设上限，4 个请求就填满 4 GiB 容器](assets/11-serialization-payload-amplification/fig-08.svg)

也不能靠格式自带的长度字段做预检。gzip 尾部的 ISIZE 只记录原始长度对 2^32 取模的值[[20]](https://www.rfc-editor.org/rfc/rfc1952.txt)，`isize_wrap()` 算出一个 5 GiB 的流会被读成 1 GiB；何况这个字段由发送方填写，伪造一个小值不需要任何技巧。可靠的做法只有一种：解压时边读边计数，计数超过上限就中止。

### 4.3 各层上限各管什么

把字节进入进程的路径分成四层，每层的上限只看得见自己那一层的字节。

第一层是线上字节。Go 的 `http.MaxBytesReader` 与 `io.LimitReader` 类似，专门用来限制入站请求体的大小[[28]](https://pkg.go.dev/net/http)；`ParseForm` 在请求体没有被 `MaxBytesReader` 限过时，把表单请求体限在 10MB[[28]](https://pkg.go.dev/net/http)。如果处理函数在 `MaxBytesReader` 之后再套一层 `gzip.NewReader`，被计数的是压缩后的字节，解压出来的字节不受它约束；这一点由 API 的组合方式推出，属于推断，排查时看包装顺序即可确认。Go 的 HTTP 客户端只在自己发出 `Accept-Encoding: gzip` 并收到 gzip 响应时才透明解压，调用方显式要求 gzip 时不会自动解压[[28]](https://pkg.go.dev/net/http)，所以客户端代码里手写的解压同样需要自己设上限。

第二层是编码链：限制 `Content-Encoding` 的层数，只接受白名单里的编码。

第三层是解压后的字节，这是解压炸弹真正要拦的地方。grpc-go 在解压时用 `io.LimitReader` 读到接收上限加 1 字节为止；对通过已废弃的 `Decompressor` 接口注册的解压器，源码注释写明内置 gzip 也加了同样的上限，避免高压缩比的小载荷在检查之前膨胀到 GB 级，第三方实现仍沿用原来先整体解压再比较的行为[[17]](https://raw.githubusercontent.com/grpc/grpc-go/master/rpc_util.go)。Node 的 zlib 提供 `maxOutputLength`，限制便捷方法的输出大小，默认值是 `buffer.kMaxLength`，从 v14.5.0 和 v12.19.0 开始支持[[29]](https://nodejs.org/api/zlib.html)；默认值接近不限，需要显式设小。Express 的 body-parser 默认 `inflate` 为 true，会自动解压 gzip、deflate 请求体，`limit` 默认 '100kb'[[30]](https://raw.githubusercontent.com/expressjs/body-parser/master/README.md)，从 `lib/read.js` 的实现看，`limit` 传给读取解压后数据流的 raw-body，所以计的是解压后的字节[[31]](https://raw.githubusercontent.com/expressjs/body-parser/master/lib/read.js)。body-parser 的 README 还提醒，超过默认值的上限（例如 5 MB 或更大）就开始带来风险[[30]](https://raw.githubusercontent.com/expressjs/body-parser/master/README.md)。

第四层是解析约束和消费方式：第 2.4 节的深度与单值上限，以及流式消费、不建整棵树。

![解压炸弹要在四层分别设上限](assets/11-serialization-payload-amplification/fig-07.svg)

四层里最容易缺的是第三层。在网关或负载均衡器上看到的请求体大小、在 Web 框架里配的上传上限，大多落在第一层；业务代码自己调用解压库时，第三层的上限就只能靠调用方自己写。

离线核验可疑 JSON 的元素数、最大嵌套深度以及 Protobuf 二进制载荷里的异常大字段，可执行：

```bash
# Inspect JSON byte size, top-level cardinality, and maximum nesting depth with jq
wc -c payload.json
jq 'length' payload.json
jq 'def depth: if type=="array" or type=="object" then 1 + ([.[] | depth] | max // 0) else 0 end; depth' payload.json
# Decode a captured binary Protobuf message against its schema to spot oversized repeated fields
protoc --decode=<pkg.MessageName> -I proto proto/service.proto < payload.pb | head -n 40
```

## 第 5 章 · 典型故障与公开事故：多跳消息上限不一致、流式解压绕过与解析期 GC 停顿

本章第一个案例是运营方一手复盘，讲多跳链路上消息大小上限的不一致；第二、三个是厂商安全公告，分别对应解压炸弹和解码期的 GC 放大；第四个是示意。全系列已经写过的 Cloudflare 2025-11-18 中断同样是载荷超出预设上限：Bot 管理的特征文件体积翻倍，超过了为预分配内存而设的 200 个特征上限（当时实际使用约 60 个），代理随之 panic[[32]](https://blog.cloudflare.com/18-november-2025-outage/)，完整分析见 [CTL-13｜变更控制｜配置秒级推送与异常载荷防护：分阶段推送、配置校验、最后已知良好版本与全局开关](https://zyaochen.github.io/sre-control/13-config-push-poison-pill/) 第 5.2 节。

### 5.1 【公开事故】Wikimedia 2017 与 2023：消息大小上限只改了一跳

2017 年 8 月，Wikimedia 的一个团队需要往主 Kafka 集群写入更大的 JobQueue 事件，于是调大了主集群 broker 允许的最大消息大小，变更合入后在 2017-08-28 19:24 UTC 开始重启主集群[[33]](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams)。这项改动没有同步到分析用的 Kafka 集群，也没有同步到 MirrorMaker 的生产者和消费者配置。MirrorMaker 在镜像一条超出自己上限的消息时进程退出，主集群的数据停止流向分析集群；EventStreams 的 topic 来源于主集群、却从分析集群消费，于是不再向客户端推送事件[[33]](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams)。

发现靠的是一位 IRC 用户在 2017-08-29 14:44 EST 的反馈。值班工程师在 MirrorMaker 日志里看到消息超出最大允许大小的报错，意识到这个参数要在所有相互镜像的集群之间，以及所有客户端上保持一致；2017-08-29 19:34 UTC 同步配置、重启分析集群和全部 MirrorMaker 后恢复[[33]](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams)。复盘的结论是，这些 topic 的消息量下降以及 EventStreams 停推，没有触发任何告警，后续行动是为 EventStreams 的 topic 消息量加监控与告警[[33]](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams)。从主集群重启到修复相隔约一天，EventStreams 停推的确切起点复盘没有写，时间线里还混有 EST 和未注明时区的时间，这个时长是推断。

2023-07-19 的另一份复盘是同一机制换了一跳。一条经过 enrich 作业加工后的消息超过了 Kafka 生产者的 `max.request.size`，生产者崩溃，连带 Flink TaskManager 关闭；自动重启超过了重启策略允许的次数，最终在 20:24 UTC 人工重启，复盘记录的影响区间是 18:50:30 到 20:30:00，2 名响应者，未触发呼叫[[34]](https://wikitech.wikimedia.org/wiki/Incidents/2023-07-19_enrich_job_outage)。后续行动有两条：调大 Kafka 允许的消息大小，以及过滤掉超过上限的消息[[34]](https://wikitech.wikimedia.org/wiki/Incidents/2023-07-19_enrich_job_outage)。

这两起放在一起看，问题出在上限的一致性上。消息大小在一条链路上要经过生产者、broker、镜像进程和消费者，每一跳都有自己的上限，只调大其中一跳，等于把超限消息送给下一跳处理。enrich 作业的情况还多了一层放大：加工之后的消息比输入大，输入侧没超限，输出侧超了。对照本篇的框架，这是第 1 章的放大倍数出现在消息管道里。Kafka 自身的上限与 ISR 机制见 [DATA-16｜缓存与流存储｜分布式消息与流存储：Kafka ISR 水位与 Unclean 选主、页缓存污染、Rebalance 风暴与积压追赶](https://zyaochen.github.io/sre-data/16-kafka-pulsar-log-stream/)，超限消息在消费端怎样隔离见 RT-13。

### 5.2 【厂商公告】urllib3 2025–2026：流式 API 下的解压炸弹，五个月三次修补

urllib3 是 Python 生态里使用面很广的 HTTP 客户端库，它的流式 API 本来就是为了按块读取大响应、避免一次性把响应体读进内存。2025-12-05 发布的公告 CVE-2025-66471 指出，读取压缩响应时，解压逻辑可能把一小段高压缩比的数据在一次操作里完整解开，即使应用只请求一小块，也会造成高 CPU 和大量内存分配（CWE-409）；受影响的是 2.5.0 及更早版本，2.6.0 修复，装了 Brotli 支持的环境还要升级到 Brotli 1.2.0 以上[[7]](https://github.com/urllib3/urllib3/security/advisories/GHSA-2xpw-w6gg-jr37)。同一天的 CVE-2025-66418 是第 4.1 节说的编码链：解压链的层数没有上限，恶意服务端可以插入几乎任意多层压缩，2.6.0 把层数限制在 5[[26]](https://github.com/urllib3/urllib3/security/advisories/GHSA-gm62-xv2j-4w53)。

修补并没有一次到位。2026-01-07 的 CVE-2026-21441 发现，对重定向响应，库会为了排空连接读完整个响应体并解压，这发生在任何读方法被调用之前，配置的读取上限也不起作用；2.6.3 起，`preload_content=False` 时不再解码重定向响应[[35]](https://github.com/urllib3/urllib3/security/advisories/GHSA-38jv-5279-wg99)。2026-05-07 的 CVE-2026-44432 又找到两条路径：使用官方 Brotli 库时第二次 `read(amt=N)` 调用，以及部分解压之后调用 `drain_conn()`，都可能把整个响应解开；2.7.0 修复[[36]](https://github.com/urllib3/urllib3/security/advisories/GHSA-mf9v-mfxr-j63j)。

![urllib3 五个月内三次补解压炸弹防线](assets/11-serialization-payload-amplification/fig-09.svg)

这组公告对运维的启示有两条。第一，「用了流式 API」不等于内存有界，解压炸弹的防线要覆盖所有会触发解压的路径，包括重定向、排空连接这类应用代码看不到的内部调用。第二，客户端同样是受害方：一个服务端被攻破或者配置出错，就能让所有调用它的客户端进程膨胀。对不受信任的上游，在客户端关闭自动解码，或者在读取时自己计数。

### 5.3 【厂商公告】protobuf-java CVE-2022-3171：解析期的对象来回转换引发长 GC 停顿

GitHub 安全公告 GHSA-h4h5-3hr4-j3g2 描述了 protobuf-java 的一个解析问题：当载荷里包含多个非 repeated 嵌入消息的实例、而这些嵌入消息又带有 repeated 字段或未知字段时，对象会在可变与不可变两种形式之间来回转换，可能导致长时间的垃圾回收停顿。该问题由 OSS-Fuzz 发现，Java 完整版与 lite 运行时都受影响[[37]](https://github.com/advisories/GHSA-h4h5-3hr4-j3g2)。修复版本包括 3.21.7、3.20.3、3.19.6 和 3.16.3[[37]](https://github.com/advisories/GHSA-h4h5-3hr4-j3g2)。

这个案例与第 1 章的公式对应的是另一项：载荷字节不大，k 却被特定的数据形状放大，而且放大体现为分配速率和 GC 停顿，不一定体现为存活堆。线上表现更像 [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md) 讨论的 GC 停顿问题，从 GC 日志很难联想到是某一类请求的载荷形状。排查思路是把 GC 停顿的时间点和请求日志里的载荷大小、来源对齐，再对可疑载荷离线重放解析。

### 5.4 【示意】批量导入接口：网关限 10 MiB，50 个并发让容器反复重启

以下为按机制构造的示意场景，数字为算例。一个 Python 写的批量导入服务部署在 4 GiB 的容器里，进程基线约 512 MiB，网关把请求体限在 10 MiB，服务的 worker 数是 50。平时导入请求零散到达，从未出问题。

某天上游的定时任务改成整点同时提交，50 个 10 MiB 的 JSON 请求几乎同时到达。按第 1.3 节的算例，每个请求占 F = 82 MiB，50 个合计 4100 MiB，加上基线需要 4612 MiB，超出容器上限 516 MiB。容器被 OOMKilled，上游的重试在重启后再次同时打进来，形成反复重启。日志里看不到异常的请求，每个请求都在 10 MiB 的限额以内。

处置按第 1.3 节的两个旋钮：短期把并发 worker 降到不超过 43（`json_heap_budget()` 算出的 N_max），或者按字节申请内存配额；中期改成逐条流式解析数组元素，k 从 7.2 降下来，F 接近原始字节本身。如果同一个接口还接受 gzip 请求体，网关的 10 MiB 只是线上字节，按第 4.2 节还要在解压处再设一道上限。

## 第 6 章 · Runbook：载荷放大、压缩与解压上限

- [ ] **确认限额作用在哪一层**：逐一核查网关、框架和代码里的请求体上限，标出计的是线上字节还是解压后字节；Go 检查 `MaxBytesReader` 与 `gzip.NewReader` 的包装顺序，Express 检查 body-parser 的 `limit` 与 `inflate`。凡接受压缩请求体且仅有线上字节上限的入口，必须在解压处补上限。
- [ ] **测本服务的放大倍数 k**：用真实载荷样本参照 `python3 calc/11.py --measure` 的方法测解码前后的堆；k 超过 3（示意阈值）→ 优先评估解码到具体类型或流式处理。
- [ ] **算并发上限**：把 k、请求体上限 S、容器 limit 和基线填入 `python3 calc/11.py` 的 `json_heap_budget()`；配置的 worker 或并发数大于 N_max → 降并发，或改成按字节计的内存配额。
- [ ] **核对 Go 服务的 GC 系数**：`go env GOGC` 与进程环境里的 `GOGC`、`GOMEMLIMIT`；`GOGC=100` 且未设 `GOMEMLIMIT` 时按 g = 2 预算，预算超出 limit → 设 `GOMEMLIMIT` 或降低并发。
- [ ] **查 gRPC 接收上限是否被调成最大值**：`grep -rn "MaxCallRecvMsgSize\|MaxRecvMsgSize\|maxInboundMessageSize" .`；出现 `math.MaxInt`、`math.MaxInt32` 或大于 64 MiB（示意阈值）的值 → 改成按方法设限或流式 RPC。
- [ ] **查 Protobuf 大消息**：在服务端记录请求与响应的序列化大小分布；P99 超过 1 MB → 拆分 repeated 字段为流式消息或分页。
- [ ] **查生成代码的优化选项**：`grep -rn "optimize_for" --include=*.proto .`；热点服务出现 `CODE_SIZE` 且火焰图里反射编解码占比超过 10%（示意阈值）→ 改回 `SPEED`。
- [ ] **查 JSON 库的总量约束**：Jackson 看 `StreamReadConstraints` 是否设了 `maxDocumentLength`（默认 -1 不限）；对外接口没有总量上限 → 在读请求体处设上限。
- [ ] **算压缩是否划算**：取接口响应大小的 P50 与 P99、链路带宽和所在机器的压缩速度，代入 `python3 calc/11.py` 的 `compress_crossover()` 与 `small_payload_threshold()`；P50 小于拐点载荷，或链路带宽高于 B* → 提高最小压缩长度或关闭该路径的压缩。
- [ ] **查 nginx 压缩阈值**：执行 `nginx -T 2>/dev/null | grep -n "gzip_min_length\|gzip_comp_level"`。`gzip_min_length` 仍是默认 20 时，按上一项算出的拐点调到 1000 左右（示意）；`gzip_comp_level` 大于 1 且 CPU 吃紧时，先降回 1 再看 P99。
- [ ] **估算长连接压缩上下文的内存**：按连接数乘以每连接上下文大小估算，zlib 默认 256 KiB，可用 `deflate_context_memory()` 复算；合计超过容器 limit 的 20%（示意阈值）→ 缩小窗口或对小消息关闭压缩。
- [ ] **核对 urllib3 与 protobuf-java 版本**：执行 `pip show urllib3 brotli` 与 `mvn dependency:tree | grep protobuf-java`。urllib3 低于 2.7.0 且读取不受信任压缩响应时立即升级（暂无法升级则关闭自动解码）；protobuf-java 低于各分支修复版本（3.21.7、3.20.3、3.19.6、3.16.3）时升级。
- [ ] **核对多跳消息上限一致**：列出生产者、broker、镜像进程、消费者的消息大小上限；任一下游小于上游 → 同一次变更里一起调整，并为下游的消息量下降加告警。

## 延伸阅读

- 本书上一篇：[RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md)，连接本身的生命周期。
- 本书：[RT-09｜客户端与协议｜HTTP/1.1、HTTP/2 与 gRPC 客户端运维：长连接失衡、多路复用队头阻塞与保活断流](./09-http-grpc-client-pooling.md)，大消息在 HTTP/2 多路复用连接上造成的队头阻塞。
- 本书下一篇：[RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md)，深嵌套与解析器 CPU 耗尽。
- 本书：[RT-03｜内存与回收｜Python 与 Node.js/V8 内存运维：引用计数、分代堆、碎片与原生扩展泄漏](./03-python-node-memory-gc.md)，Python 对象与 V8 堆的内存结构。
- 本书：[RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md)，Schema 演进与混跑期的反序列化故障。
- [SYS-03｜内核｜虚拟内存与回收：页表、TLB、HugePages、Direct Reclaim 与 OOM Killer](https://zyaochen.github.io/sre-system/03-virtual-memory-oom/)：解码峰值落到内核侧时的回收与 OOM Killer。
- [NET-16｜云原生｜南北网关与东西网格：Gateway API、Envoy、Sidecar 与 Ambient Mesh](https://zyaochen.github.io/sre-network/16-gateway-service-mesh/)：网关与网格上的请求体限制与压缩配置。
- [NET-03｜基础｜TCP 传输与拥塞控制：握手挥手、BDP、重传、CUBIC 与 BBR](https://zyaochen.github.io/sre-network/03-tcp-congestion/)：第 3 章拐点带宽里的 B 实际能跑到多少。
- [SEC-17｜云原生与供应链｜应用边界防护与规则安全变更：WAF 正则回溯（ReDoS）打满 CPU、令牌桶限流、机器人对抗与规则灰度熔断](https://zyaochen.github.io/sre-security/17-waf-bot-edge-guardrails/)：边界上的请求检查与限流。

## 参考文献

[1] Kubernetes. Kubernetes v1.33: Streaming List responses (2025) [https://kubernetes.io/blog/2025/05/09/kubernetes-v1-33-streaming-list-responses/](https://kubernetes.io/blog/2025/05/09/kubernetes-v1-33-streaming-list-responses/)

[2] The Go Authors. A Guide to the Go Garbage Collector (2026) [https://go.dev/doc/gc-guide](https://go.dev/doc/gc-guide)

[3] Svilen Kanev, Juan Darago, Kim Hazelwood, Parthasarathy Ranganathan, Tipp Moseley, Gu-Yeon Wei, David Brooks. Profiling a Warehouse-Scale Computer, ISCA (2015) [https://research.google/pubs/profiling-a-warehouse-scale-computer/](https://research.google/pubs/profiling-a-warehouse-scale-computer/)

[4] Przemyslaw Skibinski (inikep). lzbench README, version 2.4 benchmark results (2026) [https://raw.githubusercontent.com/inikep/lzbench/master/README.md](https://raw.githubusercontent.com/inikep/lzbench/master/README.md)

[5] David Fifield. A better zip bomb (2019) [https://www.bamsoftware.com/hacks/zipbomb/](https://www.bamsoftware.com/hacks/zipbomb/)

[6] gRPC Authors. grpc-java GrpcUtil.java (2026) [https://raw.githubusercontent.com/grpc/grpc-java/master/core/src/main/java/io/grpc/internal/GrpcUtil.java](https://raw.githubusercontent.com/grpc/grpc-java/master/core/src/main/java/io/grpc/internal/GrpcUtil.java)

[7] urllib3. GHSA-2xpw-w6gg-jr37 / CVE-2025-66471: Streaming API improperly handles highly compressed data (2025) [https://github.com/urllib3/urllib3/security/advisories/GHSA-2xpw-w6gg-jr37](https://github.com/urllib3/urllib3/security/advisories/GHSA-2xpw-w6gg-jr37)

[8] ijl. orjson README (2026) [https://raw.githubusercontent.com/ijl/orjson/master/README.md](https://raw.githubusercontent.com/ijl/orjson/master/README.md)

[9] The Go Authors. Package encoding/json (2026) [https://pkg.go.dev/encoding/json](https://pkg.go.dev/encoding/json)

[10] The Go Authors. Go 1.25 Release Notes (2025) [https://go.dev/doc/go1.25](https://go.dev/doc/go1.25)

[11] Sagar Karandikar, Chris Leary, Chris Kennelly, Jerry Zhao, Dinesh Parimi, Borivoje Nikolic, Krste Asanovic, Parthasarathy Ranganathan. A Hardware Accelerator for Protocol Buffers, MICRO-54 (2021) [https://research.google/pubs/a-hardware-accelerator-for-protocol-buffers/](https://research.google/pubs/a-hardware-accelerator-for-protocol-buffers/)

[12] Protocol Buffers Documentation. Techniques (2026) [https://protobuf.dev/programming-guides/techniques/](https://protobuf.dev/programming-guides/techniques/)

[13] Protocol Buffers Documentation. Proto Limits (2026) [https://protobuf.dev/programming-guides/proto-limits/](https://protobuf.dev/programming-guides/proto-limits/)

[14] Protocol Buffers Documentation. Language Guide (proto 3) (2026) [https://protobuf.dev/programming-guides/proto3/](https://protobuf.dev/programming-guides/proto3/)

[15] gRPC Authors. grpc-go server.go (2026) [https://raw.githubusercontent.com/grpc/grpc-go/master/server.go](https://raw.githubusercontent.com/grpc/grpc-go/master/server.go)

[16] gRPC Authors. grpc-go clientconn.go (2026) [https://raw.githubusercontent.com/grpc/grpc-go/master/clientconn.go](https://raw.githubusercontent.com/grpc/grpc-go/master/clientconn.go)

[17] gRPC Authors. grpc-go rpc_util.go (2026) [https://raw.githubusercontent.com/grpc/grpc-go/master/rpc_util.go](https://raw.githubusercontent.com/grpc/grpc-go/master/rpc_util.go)

[18] FasterXML. jackson-core StreamReadConstraints.java, branch 2.19 (2026) [https://raw.githubusercontent.com/FasterXML/jackson-core/2.19/src/main/java/com/fasterxml/jackson/core/StreamReadConstraints.java](https://raw.githubusercontent.com/FasterXML/jackson-core/2.19/src/main/java/com/fasterxml/jackson/core/StreamReadConstraints.java)

[19] Meta. Zstandard README (2026) [https://raw.githubusercontent.com/facebook/zstd/dev/README.md](https://raw.githubusercontent.com/facebook/zstd/dev/README.md)

[20] L. Peter Deutsch. RFC 1952: GZIP file format specification version 4.3 (1996) [https://www.rfc-editor.org/rfc/rfc1952.txt](https://www.rfc-editor.org/rfc/rfc1952.txt)

[21] nginx. Module ngx_http_gzip_module (2026) [https://nginx.org/en/docs/http/ngx_http_gzip_module.html](https://nginx.org/en/docs/http/ngx_http_gzip_module.html)

[22] gRPC Authors. Compression, gRPC Guides (2026) [https://grpc.io/docs/guides/compression/](https://grpc.io/docs/guides/compression/)

[23] Jean-loup Gailly, Mark Adler. zlib zconf.h (2026) [https://raw.githubusercontent.com/madler/zlib/develop/zconf.h](https://raw.githubusercontent.com/madler/zlib/develop/zconf.h)

[24] Austin Whyte. How Discord Reduced Websocket Traffic by 40%, Discord Blog (2024) [https://discord.com/blog/how-discord-reduced-websocket-traffic-by-40-percent](https://discord.com/blog/how-discord-reduced-websocket-traffic-by-40-percent)

[25] David Fifield. A better zip bomb, USENIX WOOT (2019) [https://www.usenix.org/conference/woot19/presentation/fifield](https://www.usenix.org/conference/woot19/presentation/fifield)

[26] urllib3. GHSA-gm62-xv2j-4w53 / CVE-2025-66418: Unbounded number of links in the decompression chain (2025) [https://github.com/urllib3/urllib3/security/advisories/GHSA-gm62-xv2j-4w53](https://github.com/urllib3/urllib3/security/advisories/GHSA-gm62-xv2j-4w53)

[27] Yann Collet, Murray Kucherawy. RFC 8878: Zstandard Compression and the application/zstd Media Type (2021) [https://www.rfc-editor.org/rfc/rfc8878.txt](https://www.rfc-editor.org/rfc/rfc8878.txt)

[28] The Go Authors. Package net/http (2026) [https://pkg.go.dev/net/http](https://pkg.go.dev/net/http)

[29] Node.js. Zlib, Node.js Documentation (2026) [https://nodejs.org/api/zlib.html](https://nodejs.org/api/zlib.html)

[30] Express. body-parser README (2026) [https://raw.githubusercontent.com/expressjs/body-parser/master/README.md](https://raw.githubusercontent.com/expressjs/body-parser/master/README.md)

[31] Express. body-parser lib/read.js (2026) [https://raw.githubusercontent.com/expressjs/body-parser/master/lib/read.js](https://raw.githubusercontent.com/expressjs/body-parser/master/lib/read.js)

[32] Cloudflare. Cloudflare outage on November 18, 2025 (2025) [https://blog.cloudflare.com/18-november-2025-outage/](https://blog.cloudflare.com/18-november-2025-outage/)

[33] Wikimedia Foundation. Incidents/2017-08-29 EventStreams, Wikitech (2017) [https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams)

[34] Wikimedia Foundation. Incidents/2023-07-19 enrich job outage, Wikitech (2023) [https://wikitech.wikimedia.org/wiki/Incidents/2023-07-19_enrich_job_outage](https://wikitech.wikimedia.org/wiki/Incidents/2023-07-19_enrich_job_outage)

[35] urllib3. GHSA-38jv-5279-wg99 / CVE-2026-21441: Decompression-bomb safeguards bypassed when following HTTP redirects (2026) [https://github.com/urllib3/urllib3/security/advisories/GHSA-38jv-5279-wg99](https://github.com/urllib3/urllib3/security/advisories/GHSA-38jv-5279-wg99)

[36] urllib3. GHSA-mf9v-mfxr-j63j / CVE-2026-44432: Decompression-bomb safeguards bypassed in parts of the streaming API (2026) [https://github.com/urllib3/urllib3/security/advisories/GHSA-mf9v-mfxr-j63j](https://github.com/urllib3/urllib3/security/advisories/GHSA-mf9v-mfxr-j63j)

[37] GitHub Advisory Database. GHSA-h4h5-3hr4-j3g2 / CVE-2022-3171: protobuf-java core and lite are vulnerable to Denial of Service (2022) [https://github.com/advisories/GHSA-h4h5-3hr4-j3g2](https://github.com/advisories/GHSA-h4h5-3hr4-j3g2)

---

上一篇：[RT-10｜客户端与协议｜客户端 DNS、TLS 复用与连接生命周期：TTL 缓存固化、握手风暴与半开连接泄漏](./10-client-dns-tls-keepalive.md) · [目录](./README.md) · 下一篇：[RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md)
