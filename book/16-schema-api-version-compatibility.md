# RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换

> **一句话**：滚动发布期间 v1 与 v2 同时在线，共用同一份 RPC 协议、缓存、消息队列和数据库，一次数据格式变更是否安全，取决于老代码能否读新数据、新代码能否读老数据，以及这种混跑状态持续多久；把破坏性变更拆成扩展、迁移、收缩三次发布，每一次都能单独回滚。
>
> 🎯 **这篇文档解决什么问题**：① 单实例测试和预发环境全部通过，发布到一半错误率上升，全部发完后又自己消失；② 回滚之后报错反而更多，因为从回滚那一刻起，老代码开始读新代码写进缓存的数据；③ 只给枚举加了一个值，下游消费者在同一条消息上反复抛异常，整个分区停住；④ 几组节点同时开始发布，完成时间相差几十分钟，混跑窗口比任何一组的发布时间都长。
>
> 使用方式：第 1 章算混跑窗口和跨版本交互占比；第 2 章逐类列出 Protobuf、JSON、原生序列化与枚举在混跑期的兼容规则；第 3 章把混跑期的反序列化失败折算成错误预算；第 4 章是扩展—迁移—收缩三阶段发布、回滚窗口与 Schema 门禁；第 5 章是公开事故与示意案例。值班排障可直接翻到第 6 章。文中公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **混跑是滚动发布的常态**：GitLab 的开发文档写明，一次升级不是原子操作，滚动部署时同一组节点会暂时运行不同版本，这类过渡状态在生产环境里常常持续数小时[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)；Kubernetes Deployment 的 `maxSurge` 与 `maxUnavailable` 默认都是 25%[[2]](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/)，100 个副本按默认值滚动时，任一时刻最多有 125 个 Pod、最少 75 个可用，新旧版本必然并存。
- **跨版本交互占比在 v2 过半时到 50%**：写方和读方各自独立地落在 v1 或 v2 上时，跨版本交互占比是 $`2p(1-p)`$；100 个实例、每批 10%、每批 2 分钟（示意）的 20 分钟窗口里，峰值 50.0%，时间平均 33.0%。GitLab.com 2020-07-21 的事故中，几组节点同时开始更新，API 节点 54 分钟、Sidekiq 21 分钟、K8S 8 分钟才完成，新 Sidekiq 写、旧 API 读的窗口在 33 到 46 分钟之间[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)[[3]](https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442)。
- **四类改动在混跑期最常出错**：Protobuf 复用字段号或修改字段类型会让解码产生无法检测的歧义，64 位整数按 `int32` 读会截断到 32 位[[4]](https://protobuf.dev/programming-guides/proto3/)；Jackson 2.x 默认遇到未知属性抛异常，遇到未知枚举值也抛异常[[5]](https://github.com/FasterXML/jackson-databind/wiki/Deserialization-Features)；Java 原生序列化与 Python pickle 把类定义当作格式的一部分，类一变，另一个版本就读不回来（第 2 章）。
- **反序列化失败直接消耗错误预算**：99.9% 的 SLO 对应 0.1% 的错误预算[[6]](https://sre.google/workbook/error-budget-policy/)。示意服务 2000 req/s，v1 读到 v2 写的缓存对象时 100% 失败，20 分钟发布期累计 396,000 次错误，占 30 天预算 5,184,000 次的 7.6%；在 50% 处停 1 小时观察是 34.7%；全量后回滚、缓存 TTL 60 分钟是 69.4%，为发布期的 9.1 倍。
- **扩展—迁移—收缩把一次破坏性变更拆成三次可回滚发布**：先让读方同时认识新旧格式，再切换写方，最后删除旧路径[[7]](https://martinfowler.com/bliki/ParallelChange.html)。Wikimedia 2021-11-05 回滚 MediaWiki 版本后，所有 wiki 上被新版本写过解析缓存的页面目录消失，因为回滚版本不认识新版本留在 ParserCache 里的目录标记；复盘把「先发一个能处理未来缓存内容的补丁」列为整改项[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。

本篇落在全书「执行与幂等」维度与「连接与协议」维度的交界处。RT-11 讲单个进程怎样编解码一条载荷，RT-13 讲一条解不开的消息怎样停住消费组；本篇把时间轴拉长到一次发布：编解码规则在两个版本之间不一致的那段时间有多长，期间有多少请求跨版本，失败了消耗多少错误预算，怎样把一次不兼容的改动拆成几次各自兼容的改动。

![v1 与 v2 在发布窗口里经四种介质互相读写](assets/16-schema-api-version-compatibility/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 混跑窗口有多长，期间多少交互跨版本 | 发布时长、节点组偏差与数据驻留时间之和；$`2p(1-p)`$ | `kubectl rollout status`、`python3 calc/16.py` |
| 第 2 章 | 哪些改动在老代码读新数据或新代码读老数据时出错 | 字段号与字段名的身份规则、未知字段策略、枚举开放与封闭、类定义耦合 | `protoc`、Jackson / `encoding/json` 配置 |
| 第 3 章 | 混跑期一次反序列化失败要耗掉多少错误预算 | 单向失败率 $`p(1-p)`$；暂停与回滚拉长失败时间 | `python3 calc/16.py`、按版本拆分的错误率 |
| 第 4 章 | 破坏性变更怎样拆步发布、每一步能回滚到哪 | 扩展—迁移—收缩；Schema Registry 兼容模式与升级顺序；CI 门禁 | `buf breaking`、Schema Registry 兼容性接口 |
| 第 5 章 | 公开事故里兼容性是怎样被破坏的 | 节点组偏差、缓存跨版本、框架默认值变化、枚举新增值 | 复盘原文与本篇算例 |
| 第 6 章 | 发布前、发布中、回滚前分别查什么 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 混跑窗口比发布时长更长：发布节奏、节点组偏差与数据驻留

一次滚动发布在控制台上显示 20 分钟，v1 写出的数据和 v2 写出的数据在系统里共存的时间却常常以小时甚至天计。决定兼容要求的是后一个数字。

### 1.1 单位与口径：前向兼容、后向兼容与跨版本交互

先统一术语。本篇用 v1 表示正在被替换的版本，v2 表示新版本，v0 表示 v1 之前的版本。前向兼容（forward compatibility）指老代码能读新代码写出的数据，后向兼容（backward compatibility）指新代码能读老代码写出的数据。Confluent Schema Registry 的定义与此一致：BACKWARD 指使用新 Schema 的消费者能读用上一个 Schema 写出的数据，FORWARD 指用新 Schema 写出的数据能被使用上一个 Schema 的消费者读取，FULL 指两个方向同时成立[[9]](https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html)。两个方向容易记反，本篇在需要时直接写「老读新」「新读老」。

一次「交互」指一次写和一次读配成的对：RPC 里调用方写请求、被调方读请求，响应方向相反；缓存里一个实例写入、另一个实例读出；消息队列里生产者写、消费者读；数据库里一行由某个版本写入，再被某个版本读出。跨版本交互占比是写方与读方版本不同的交互占全部交互的比例，用小数或百分比表示。时间单位一律用分钟（min）和小时（h），流量用 req/s，错误预算按请求数计。

### 1.2 预算式：兼容窗口等于发布时长、节点组偏差与数据驻留时间之和

新旧格式需要同时被理解的时间，本篇记作兼容窗口：

$$W_{\text{compat}} = T_{\text{rollout}} + \Delta_{\text{skew}} + T_{\text{data}}$$

三项各有来源。

$`T_{\text{rollout}}`$ 是单个工作负载从第一个新实例启动到最后一个旧实例退出的时间。Kubernetes Deployment 的滚动更新由两个参数控制：`maxSurge` 是允许超出期望副本数的 Pod 数，按百分比换算时向上取整；`maxUnavailable` 是更新期间允许不可用的 Pod 数，按百分比换算时向下取整；两者默认都是 25%[[2]](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/)。期望 100 个副本时，任一时刻最多有 125 个 Pod、最少 75 个可用，新旧 ReplicaSet 一边扩一边缩，混跑从第一个新 Pod 就绪时就开始了。

$`\Delta_{\text{skew}}`$ 是不同组件之间的版本偏差。同一次发布往往要更新多个节点组：Web、API、后台任务、定时任务各自滚动，完成时间不同。GitLab 的文档列出了一个实例：一次发布中所有节点同时开始更新，API 节点 54 分钟、Sidekiq 节点 21 分钟、K8S 节点 8 分钟后完成，新版本 Sidekiq 写入、旧版本 API 读取的窗口因此在 33 到 46 分钟之间，比任何一组 Sidekiq 节点的发布时间都长[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。金丝雀阶段把偏差拉得更长：GitLab.com 的金丝雀运行下一个要部署到生产的版本，所以多个版本会长时间同时运行；文档提醒，这些过渡状态在生产环境里常常持续数小时，要像对待永久状态一样对待[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。分布式系统本身也按版本偏差来设计：Kubernetes 规定高可用集群里最新和最老的 kube-apiserver 实例相差不超过一个次版本[[10]](https://kubernetes.io/releases/version-skew-policy/)。

![同时开始更新，API 节点晚 33–46 分钟才换完](assets/16-schema-api-version-compatibility/fig-02.svg)

$`T_{\text{data}}`$ 是数据的驻留时间，通常是三项里最长的。发布结束时，v1 写出的缓存条目要等 TTL 过期，v1 写出的消息要等消费完或过了保留期，v1 写出的数据库行要等回填改写，否则一直存在。Apache Kafka 4.4 的 `log.retention.hours` 默认 168 小时[[11]](https://kafka.apache.org/44/configuration/broker-configs/)，在默认保留期内，任何能把位点重置到早期的消费者都可能读到一周前的格式。回滚让这一项更难估计：回滚之后，所有读方都变回 v1，而 v2 写出的数据还在缓存、队列和数据库里，此时需要的是前向兼容。

所以兼容窗口里有两段不同性质的时间：发布进行中，两个方向的兼容都需要；发布结束后，新读老（后向兼容）还要维持 $`T_{\text{data}}`$；一旦回滚，老读新（前向兼容）要维持 v2 写出的数据的驻留时间。`python3 calc/16.py` 的 `gitlab_skew()` 复算 GitLab 的 33 到 46 分钟，`expand_contract_matrix()` 在第 4 章用 168 小时安排收缩时间。

### 1.3 跨版本交互占比：$`2p(1-p)`$ 与 50% 峰值

设某一时刻 v2 实例占比为 $`p`$，写方与读方各自独立、按实例数比例落在两个版本上（负载均衡把请求均匀分到所有实例，缓存键也均匀分布）。写方是 v2、读方是 v1 的概率是 $`p(1-p)`$，反过来也是 $`(1-p)p`$，跨版本交互占比为：

$$P_{\text{cross}}(p) = 2p(1-p)$$

它在 $`p = 0.5`$ 时取最大值 0.5。也就是说，发布到一半时，每两次交互就有一次是跨版本的，单实例测试和预发环境（通常只有一个版本）对这一半交互没有任何覆盖。

示意参数：100 个实例，每批替换 10 个，每批 2 分钟，共 10 批、20 分钟。`rolling_mix()` 假设第 k 批在第 k 个 2 分钟开始时就绪，第 k 个 2 分钟内的 v2 占比是 k/10，第 10 个 2 分钟里已经全部是 v2，所以真正混跑的是前 18 分钟。下表的第三列在第 3 章用到：只有老读新一个方向失败时，失败交互占比是 $`p(1-p)`$，恰好是跨版本占比的一半。

| v2 占比 $`p`$ | 跨版本交互 $`2p(1-p)`$ | 老读新失败 $`p(1-p)`$ |
|---|---|---|
| 10% | 18.0% | 9.0% |
| 20% | 32.0% | 16.0% |
| 30% | 42.0% | 21.0% |
| 40% | 48.0% | 24.0% |
| 50% | 50.0% | 25.0% |
| 60% | 48.0% | 24.0% |
| 70% | 42.0% | 21.0% |
| 80% | 32.0% | 16.0% |
| 90% | 18.0% | 9.0% |

![v2 占一半时跨版本交互达到 50% 峰值](assets/16-schema-api-version-compatibility/fig-03.svg)

20 分钟窗口内跨版本占比的时间平均是 33.0%；把发布看成连续过程（$`p`$ 从 0 线性升到 1），平均值是 $`\int_0^1 2p(1-p)\,dp = 1/3`$，即 33.3%，两者接近。按 Kubernetes 默认的 25% 步长，p 在 25%、50%、75% 三个台阶上的跨版本占比分别是 37.5%、50.0%、37.5%，`k8s_default_waves()` 给出这组数。

这个模型有三个前提，实际系统里任何一个不成立都会改变曲线形状：

- 读写独立。会话亲和（同一用户总落到同一实例）会降低 RPC 的跨版本占比，但对共享缓存和消息队列没有作用，因为那里的写方和读方本来就不是同一个请求。
- 写方读方同属一次发布。跨服务调用时，调用方和被调方分别发布，跨版本占比取决于两边各自的进度，最坏情况是一方已经 100% 是 v2，另一方还是 100% 的 v1，此时 100% 跨版本。GitLab 文档里金丝雀前端调用主集群旧 API 的例子就是这种形态：浏览器从金丝雀节点拿到新版 JavaScript，再把带新字段的 GraphQL 请求发到旧的主节点[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。
- 数据介质没有驻留。缓存和队列里的数据让读方看到的写方版本分布滞后于实例分布，回滚时这种滞后决定错误持续多久，见第 3 章。

### 1.4 控制面也会跨版本写数据

跨版本的不只是业务实例。Azure Front Door 2025-10-29 的事后复盘写道，一组客户配置变更先后在两个不同的控制面构建版本上执行，生成了不兼容的客户配置元数据；这些变更本身合法，但元数据部署到边缘节点后触发了数据面里一个潜伏的缺陷，在异步处理中崩溃；复盘还写明，预发布验证没有覆盖所有功能在不同控制面构建版本之间的组合，整改项之一是让测试框架验证由此前各个控制面构建版本生成的配置能否向后兼容[[12]](https://azure.status.microsoft/en-us/status/history/?trackingId=YKYN-BWZ)。这起事故的扩散与恢复过程见 [CTL-20｜算力与流量护栏｜全局切流作为控制器：切流速率、缓存冷启动、惊群与切回的迟滞](https://zyaochen.github.io/sre-control/20-global-traffic-shift-control/) 第 5.3 节。对本篇而言，它说明 $`\Delta_{\text{skew}}`$ 里要算上生成数据的控制面，而不只是读数据的服务。

## 第 2 章 · 哪些改动会在混跑期出错：字段身份、未知字段、枚举与类定义

同一个「加一个字段」的改动，在 Protobuf 二进制格式上是安全的，在默认配置的 Jackson 2.x 上会让老代码抛异常，在 Go 的 `encoding/json` 上又被静默忽略。判断一个改动是否兼容，先看编解码器用什么识别字段，再看它怎样处理不认识的东西。

![同一个改动在四种解码器上结果不同](assets/16-schema-api-version-compatibility/fig-04.svg)

### 2.1 Protobuf 二进制：字段号是身份，字段名不上线路

Protobuf 二进制编码里每个字段以字段号和类型开头，字段名不出现在线路上，所以字段可以改名，字段号永远不能改[[13]](https://martin.kleppmann.com/2012/12/05/schema-evolution-in-avro-protocol-buffers-thrift.html)。官方语言指南把兼容规则写得很具体[[4]](https://protobuf.dev/programming-guides/proto3/)：

- 新增字段是安全的。新代码能解析老代码写出的消息，老代码解析新代码写出的消息时直接忽略新字段；proto3 消息会保留未知字段，并在重新序列化时带上，所以 v1 作为中间节点转发 v2 消息时不会把新字段弄丢。
- 删除字段是安全的，但同一个字段号不能再用于新字段，做法是把它放进 `reserved` 列表。复用字段号会让线路格式的解码产生歧义，Protobuf 线路格式没有办法检测一个字段是按一种定义编码、按另一种定义解码的。
- 改字段类型大多不安全。`int32`、`uint32`、`int64`、`uint64` 与 `bool` 之间线路兼容，但效果相当于 C++ 里的强制类型转换，64 位数按 `int32` 读会截断到 32 位；`sint32` 与 `sint64` 只彼此兼容，不与其他整数类型兼容。

截断是一类不报错的损坏。`int32_truncation()` 算的例子：v2 把一个 ID 字段从 `int32` 扩成 `int64` 并写入 5,000,000,000，v1 仍按 `int32` 解码，读到的是 705,032,704，既不抛异常也不打日志。官方最佳实践把这两条写成规则：永远不要复用字段号，即使认为没人在用这个字段，因为日志里可能还有旧版本序列化的消息，另一台服务器上也可能还有旧代码；几乎不要改字段类型，它和复用字段号一样会弄乱反序列化[[14]](https://protobuf.dev/best-practices/dos-donts/)。复用的危险不限于字段号。[CTL-14｜变更控制｜渐进发布控制器：Argo Rollouts 与 Flagger 分析阶段、自动回滚判据与回滚本身的风险](https://zyaochen.github.io/sre-control/14-progressive-delivery-controllers/) 第 5.2 节讲的 Knight Capital 2012 事故里，新代码复用了一个曾经用来激活旧功能的标志位，漏部署的那台服务器按旧含义执行，回滚又让其余 7 台也走上旧路径。

### 2.2 JSON：字段名是身份，未知字段的默认策略各不相同

JSON 以字段名识别字段，加字段不会撞号，兼容性取决于读方怎样处理不认识的键：

- ProtoJSON：官方文档写明 ProtoJSON 格式不支持未知字段，并把字段名和枚举值名写进消息，事后很难改名；删除字段是破坏性改动，会触发解析错误；解析器默认拒收未知字段，可以提供忽略未知字段的选项[[15]](https://protobuf.dev/programming-guides/json/)。所以在 ProtoJSON 上，二进制格式里安全的「新增字段」，也要等所有读方都升级或都打开忽略未知字段之后，写方才能开始写。
- Jackson 2.x：`DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES` 默认开启，遇到没有 setter、也没有 `@JsonAnySetter` 兜底的属性时抛 `JsonMappingException`[[5]](https://github.com/FasterXML/jackson-databind/wiki/Deserialization-Features)，2.19 分支源码里的声明是 `FAIL_ON_UNKNOWN_PROPERTIES(true)`[[16]](https://github.com/FasterXML/jackson-databind/blob/2.19/src/main/java/com/fasterxml/jackson/databind/DeserializationFeature.java)。Jackson 3.0 把它改成默认关闭，源码注释写明 3.0 起默认禁用、2.x 中默认启用；同一个文件里 `FAIL_ON_NULL_FOR_PRIMITIVES` 反过来从 2.x 的默认关闭改为 3.0 的默认开启[[17]](https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/DeserializationFeature.java)。Spring Framework 的 `Jackson2ObjectMapperBuilder` 创建的 `ObjectMapper` 会关闭 `FAIL_ON_UNKNOWN_PROPERTIES`[[18]](https://docs.spring.io/spring-framework/docs/current/javadoc-api/org/springframework/http/converter/json/Jackson2ObjectMapperBuilder.html)。同一份 Java 代码，用 `new ObjectMapper()` 还是框架注入的 mapper，混跑期的行为不同。
- Go `encoding/json`：默认解码忽略结构体里没有的键；`Decoder.DisallowUnknownFields()` 在 go1.10 加入，打开后，目标是结构体且输入里有对应不上任何导出字段的键时返回错误[[19]](https://pkg.go.dev/encoding/json)。

删除字段在 Jackson 2.x 上同样有风险，方向相反：v2 删掉一个字段后，v1 写出的数据里仍带着它，v2 按默认配置读这些老数据时会把它当作未知属性抛异常（推断，依据是上面 `FAIL_ON_UNKNOWN_PROPERTIES` 的定义），新读老方向也会失败。

Avro 的做法介于两者之间：读方同时拿到写方 Schema 和读方 Schema，按解析规则转换。写方记录里有、读方记录里没有的字段被忽略；读方有、写方没有的字段，读方有默认值就用默认值，否则报错[[20]](https://avro.apache.org/docs/1.12.0/specification/)。新增字段时给默认值，就同时满足两个方向[[13]](https://martin.kleppmann.com/2012/12/05/schema-evolution-in-avro-protocol-buffers-thrift.html)。

把 2.1 到 2.3 节合起来看，上图的三行改动在四种解码器上的结果各不相同。判断一个改动是否兼容，要逐个列出线上实际使用的解码器和它们的实际配置，只看 IDL 文件得不出结论。

### 2.3 枚举：新增一个值，老代码读到的是什么

新增枚举值在 Protobuf 线路上是安全的，但对穷举 `switch` 的代码是编译期破坏[[15]](https://protobuf.dev/programming-guides/json/)。运行时老代码读到新值时的行为，取决于枚举是开放的还是封闭的[[21]](https://protobuf.dev/programming-guides/enum/)：

- 开放枚举（proto3 默认）：未知值被保留在消息里，C++、Go 这类支持枚举取值范围外的值的语言直接存它的底层整数[[4]](https://protobuf.dev/programming-guides/proto3/)。老代码拿到一个不在 `switch` 分支里的整数，后果由业务代码的 `default` 分支决定。
- 封闭枚举（proto3 出现之前所有枚举都是封闭的）：未知值被放进未知字段集合，访问器报告该字段未设置，返回枚举的默认值[[21]](https://protobuf.dev/programming-guides/enum/)。老代码读到的是默认值，业务逻辑按默认值继续执行，同样没有任何报错。

官方最佳实践建议枚举的第一个值是 `FOO_UNSPECIFIED`：新增值时，老客户端会把该字段看作未设置，getter 返回默认值[[14]](https://protobuf.dev/best-practices/dos-donts/)。有了显式的「未指定」，老代码至少能区分「对方没填」和「对方填了一个我认识的值」。

JSON 侧更严格。Jackson 的 `READ_UNKNOWN_ENUM_VALUES_AS_NULL` 默认关闭，关闭时未知枚举值抛异常；`READ_UNKNOWN_ENUM_VALUES_USING_DEFAULT_VALUE` 从 2.8 起提供，配合 `@JsonEnumDefaultValue` 把未知值映射到一个预先定义的值，默认同样关闭[[5]](https://github.com/FasterXML/jackson-databind/wiki/Deserialization-Features)[[16]](https://github.com/FasterXML/jackson-databind/blob/2.19/src/main/java/com/fasterxml/jackson/databind/DeserializationFeature.java)。Jackson 3.0 把这两项移到了 `EnumFeature`，默认仍是关闭[[22]](https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/cfg/EnumFeature.java)。也就是说，v2 生产者往消息里写一个新枚举值，所有用默认配置 Jackson 反序列化的 v1 消费者都会抛异常，而且每次重新拉取都抛同一个异常，这就是 [RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md) 第 3.2 节说的反序列化永远失败的记录。Go 没有内置的枚举类型，枚举通常定义成具名的整数或字符串类型，`encoding/json` 按底层类型照常解码，值是否合法由业务代码校验。Avro 的规则是：写方的枚举符号不在读方枚举里时，读方有默认值就用默认值，否则报错[[20]](https://avro.apache.org/docs/1.12.0/specification/)。

### 2.4 原生序列化：类定义就是格式

Java `Serializable` 与 Python pickle 不分离 Schema 和代码，类的结构本身就是格式，混跑期的风险最高。

Java 用 `serialVersionUID` 校验收发两端加载的类是否兼容，接收方加载的类的 `serialVersionUID` 与发送方不同时，反序列化抛 `InvalidClassException`。不显式声明时，JVM 按类的各个细节计算默认值，这个计算对类的细节高度敏感，可能随编译器实现而变，Javadoc 因此强烈建议所有可序列化类显式声明它[[23]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/io/Serializable.html)。显式声明之后，兼容规则由序列化规范第 5 章决定：删除字段时，旧版本的类读新数据，该字段被设为默认值，这可能破坏旧版本类的不变量；改变基本类型字段的声明类型时，旧版本的类读取该字段会失败，因为流里的数据类型与字段类型不符[[24]](https://docs.oracle.com/en/java/javase/21/docs/specs/serialization/version.html)。

pickle 按完整限定名记录类，类的代码和数据都不进 pickle，所以反序列化端要能导入同一个模块，并且该模块里要有同名的类，否则抛异常[[25]](https://docs.python.org/3/library/pickle.html)。把一个类从 `models.py` 挪到 `models/user.py` 这样的重构，在单个进程里完全正常，混跑期 v1 读 v2 写进缓存的对象时就找不到类。协议版本也会变：pickle 文档写明，协议版本越高，读取它所需的 Python 版本越新；协议 4 是 Python 3.8 到 3.13 的默认协议，协议 5 在 3.8 加入、从 3.14 起成为默认协议[[25]](https://docs.python.org/3/library/pickle.html)。只升级解释器、业务代码一行不改，写出的字节也变了。

## 第 3 章 · 混跑期的反序列化失败会耗掉多少错误预算

第 1 章给出了跨版本交互的占比，第 2 章给出了哪些改动会失败。本章把两者相乘，换算成用户看得到的错误数和错误预算。

### 3.1 单向失败率 $`p(1-p)`$ 与模型假设

场景（示意）：v2 改了缓存对象的序列化格式，v2 能读新旧两种格式，v1 读到 v2 格式时 100% 抛异常，请求返回 5xx。服务流量 2000 req/s，SLO 99.9%，按 30 天计算错误预算。

`cache_error_budget()` 的假设是热点键被频繁改写，缓存里 v2 格式条目的占比跟随 v2 实例占比 $`p`$。于是一次请求失败的概率是「落在 v1 实例上」乘以「读到 v2 条目」：

$$f(p) = (1-p) \cdot p$$

峰值是 $`p = 0.5`$ 时的 25.0%，是跨版本交互峰值的一半，因为新读老方向不失败。按 1.3 节的分批模型，20 分钟内的时间平均失败率是 16.5%。

错误预算按请求数计。Google SRE Workbook 的错误预算策略把错误预算定义为 1 减去 SLO，99.9% 的 SLO 对应 0.1% 的错误预算，书中的例子是四周内 1,000,000 次请求对应 1,000 次错误[[6]](https://sre.google/workbook/error-budget-policy/)。本篇按 30 天：

$$B = (1 - 0.999) \times 2000\ \text{req/s} \times 30 \times 86400\ \text{s} = 5{,}184{,}000$$

### 3.2 四种情形：发布、暂停、回滚、按未命中处理

$$E = R \cdot \int f\big(p(t)\big)\,dt$$

- 情形 A，20 分钟正常发布：20 分钟共 2,400,000 次请求，乘以平均失败率 16.5%，累计 396,000 次错误，占月度预算的 7.6%。
- 情形 B，在 50% 处暂停 1 小时观察：渐进发布控制器常在中途停下看指标，停在 $`p = 0.5`$ 恰好是失败率最高的位置，1 小时内 $`0.25 \times 2000 \times 3600`$ = 1,800,000 次错误，占 34.7%。观察期越长，消耗越多。
- 情形 C，全量发布后发现别的问题而回滚：所有读方变回 v1，缓存里此时 100% 是 v2 格式；若 v1 把解码失败当作错误返回，不重新回源写入，v2 条目只能等 TTL 过期，按 TTL 60 分钟（示意）、条目均匀过期，v2 占比从 1 线性降到 0，平均 0.5，1 小时内 3,600,000 次错误，占 69.4%，是情形 A 的 9.1 倍。
- 情形 D，与 A 相同的发布，但 v1 把解不开的缓存条目当作未命中：错误数为 0，代价是同样数量的请求改为回源，20 分钟多出 396,000 次源站读，平均 330 次/s，峰值在 $`p = 0.5`$ 时为 500 次/s。

![回滚耗掉的错误预算是发布期的 9.1 倍](assets/16-schema-api-version-compatibility/fig-05.svg)

情形 C 的数字说明，前向兼容决定的是回滚的代价。v2 自己读得懂老格式，所以向前发布只在混跑期出错；但 v1 读不懂新格式，回滚把所有读方都变成了读不懂的一方。这一点和第 5.2 节 Wikimedia 的事故是同一个机制。

### 3.3 失败落在哪个版本上：金丝雀分析可能看反

情形 A 里还有一个容易被忽视的细节：报错的是 v1 实例，v2 实例一个错也没有。按 `canary_attribution()` 的示意，金丝雀阶段 v2 占 5% 时，v1 实例的错误率是 5.0%（它们读到 v2 条目的概率），v2 实例是 0.0%，全站是 4.75%。

渐进发布控制器通常比较金丝雀（v2）与基线（v1）的错误率，金丝雀不比基线差就继续推进。在这个场景里，基线比金丝雀差，比较的结论是「新版本更健康」（推断，依据是上述错误归属；具体判据取决于控制器的分析模板，见 [CTL-14｜变更控制｜渐进发布控制器：Argo Rollouts 与 Flagger 分析阶段、自动回滚判据与回滚本身的风险](https://zyaochen.github.io/sre-control/14-progressive-delivery-controllers/)）。混跑期的兼容故障适合用全站错误率和按「写方版本 × 读方版本」拆分的错误率判断，而不是只比较两个版本各自的错误率。

### 3.4 换成未命中之后：把错误变成负载

情形 D 是缓存场景里最便宜的护栏：读方解码失败时，记一个计数器，删掉或忽略这个条目，按未命中回源。它把错误变成源站负载，峰值 500 次/s 的额外读取需要源站有余量；如果源站本身容量紧张，额外回源会把一个兼容问题变成过载问题，缓存击穿与回源保护见 [DATA-15｜缓存与流存储｜缓存与数据库一致性：Cache-Aside 并发脏写、延迟双删盲区、CDC 异步失效与 Lease 租约护栏](https://zyaochen.github.io/sre-data/15-cache-db-consistency/)。

更省事的做法是让格式进入缓存键：键里带上格式版本号，v1 和 v2 各读各写，互不干扰，代价是发布期间缓存命中率下降、内存占用暂时翻倍。Wikimedia 的复盘提到，DiscussionTools 此前把自己写入的内容放在一个单独键的 ParserCache 里，在一次发布里改变键就能保证新旧内容不混在一起，这是一种最基本的版本化；后来为了运维需要合并了缓存，同样的回滚风险随之出现[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。

消息队列没有「未命中」可以退回：一条解不开的消息不能当作不存在，只能跳过、隔离或停住。所以消息格式的变更比缓存格式更依赖读方先升级，这正是第 4 章的内容。

## 第 4 章 · 扩展—迁移—收缩：把一次不兼容的改动拆成三次兼容的发布

一个改动不兼容时，通常不必让它变兼容，而是把它拆开。Martin Fowler 网站上 Danilo Sato 2014 年的文章把这种做法称为 Parallel Change，也叫 expand and contract：把对接口的不兼容改动拆成扩展、迁移、收缩三个阶段，扩展阶段让接口同时支持新旧两种形式，迁移阶段逐个把使用方切到新形式，所有使用方迁移完之后收缩，删掉旧形式[[7]](https://martinfowler.com/bliki/ParallelChange.html)。

### 4.1 三个阶段各做什么，为什么不能合并

GitLab 的开发文档把这个模式作为零停机升级的规则：每个破坏性改动都拆成扩展、迁移、收缩三个阶段，三个阶段放在不同的里程碑[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。它给的 Sidekiq 例子说明了为什么不能合并前两步：给后台任务加一个参数时，扩展阶段让 worker 接受带默认值的新参数，迁移阶段让所有调用方传入新参数，收缩阶段去掉默认值；把扩展和迁移放进同一个里程碑看起来没问题，但如果 Puma（Web 进程）先于 Sidekiq 重启，Puma 入队的任务带着旧 Sidekiq 处理不了的额外参数，就会造成故障[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。这正是 1.2 节的 $`\Delta_{\text{skew}}`$：写方先升级、读方后升级，中间的窗口里新数据只有老读方。

套到数据格式上，三个阶段是：

1. 扩展：发布能读新旧两种格式、仍然只写旧格式的版本。读方先具备前向兼容。
2. 迁移：所有读方都已具备新格式的解析能力后，打开开关，让写方开始写新格式，可以按比例分几步打开；需要时回填存量数据。
3. 收缩：旧格式的数据全部消失后，发布删除旧格式读写路径的版本。

Rails 的升级指南对缓存格式给出了同样的两步做法。Rails 7.0 引入更快、更紧凑的缓存序列化格式，Rails 6.1 读不了它，所以要先以 `cache_format_version = 6.1` 发布 Rails 7.0 升级，等所有 Rails 进程都更新完再改成 7.0；Rails 7.0 能读两种格式，升级期间缓存不会失效。7.1 格式同理：要做滚动发布，第一次发布保持缓存格式不变，下一次发布再启用 7.1 格式[[26]](https://guides.rubyonrails.org/upgrading_ruby_on_rails.html)。

### 4.2 时间与回滚窗口矩阵

三个阶段的日历时间由最慢的数据介质决定。`expand_contract_matrix()` 的示意参数是：每次发布 20 分钟，扩展后观察 24 小时，迁移开关分 4 步、每步 30 分钟，缓存 TTL 60 分钟，消息保留期取 Kafka 默认的 168 小时[[11]](https://kafka.apache.org/44/configuration/broker-configs/)。

| 阶段 | 时长（示意） | 累计 |
|---|---|---|
| 扩展：发布 + 观察 | 20 min + 24 h = 1460 min | 约第 24 小时 |
| 迁移：开关 4 步 × 30 min | 120 min | 约第 26 小时 |
| 等待旧格式数据过期：max(60 min, 168 h) | 10080 min | 约第 194 小时 |
| 收缩：发布 | 20 min | 11680 min = 194.7 h = 8.1 天 |

![一次破坏性变更拆成三步，日历上要 8.1 天](assets/16-schema-api-version-compatibility/fig-06.svg)

8.1 天里绝大部分是等待旧数据过期的 168 小时。缩短它的办法是缩短数据驻留：对消息主题做一次显式的位点检查（所有消费组都已越过迁移开始时的位点，且没有重置需求），对数据库做回填。没有这类证据时，按保留期等待是唯一不依赖推断的选择。

每个阶段能回滚到哪里不同，这是拆分的意义：

![写出第一条新格式后，只能回滚到 v1](assets/16-schema-api-version-compatibility/fig-07.svg)

- 扩展阶段：还没有任何新格式数据，回滚到 v0 是安全的。
- 迁移阶段：从写出第一条新格式数据开始，二进制只能回滚到 v1（扩展版本），回到 v0 就是第 3 章的情形 C。迁移本身的回滚是关开关，写方恢复写旧格式，读方不需要变。
- 收缩阶段：v2 删除了旧格式路径，回滚到 v1 是安全的，因为 v1 两种格式都认识。

Wikimedia 2021-11 复盘的整改项写的就是第一步：给 ParserCache 内容加上「未来兼容」处理的补丁先落地，随发布列车上线，之后才改变 ParserCache 的内容，并为回滚时遇到「来自未来的缓存内容」的行为写测试[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。

### 4.3 Schema Registry：兼容模式决定谁先升级

消息系统里，Schema Registry 在注册新版本时检查兼容性，Confluent 的默认兼容类型是 BACKWARD，每个新版本只和上一个版本比较；带 `_TRANSITIVE` 后缀的模式和之前所有版本比较[[9]](https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html)。兼容模式直接决定升级顺序[[9]](https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html)：

- BACKWARD 或 BACKWARD_TRANSITIVE：不保证用旧 Schema 的消费者能读新数据，所以先升级所有消费者，再开始写新事件。BACKWARD 是默认且推荐的模式，原因是这样可以把消费者回退到主题开头重新消费。
- FORWARD 或 FORWARD_TRANSITIVE：不保证用新 Schema 的消费者能读旧数据，所以先升级所有生产者，并确认用旧 Schema 写的数据已经不会再被消费，再升级消费者。
- FULL 或 FULL_TRANSITIVE：两个方向都有保证，生产者和消费者可以按任意顺序升级。
- 需要做不兼容改动时，例如把字段类型从数字改成字符串，要么同时升级所有生产者和消费者，要么更现实地新建一个主题，让应用逐个迁移到新主题和新 Schema，避免在同一个主题里处理两种不兼容的版本。

![兼容模式决定先升级生产者还是消费者](assets/16-schema-api-version-compatibility/fig-08.svg)

注册中心的检查只覆盖 Schema 本身，覆盖不到第 2 章的读方配置。Schema 层面 BACKWARD 兼容的新增可选字段，遇到用默认配置 Jackson 2.x 解析 JSON 的老消费者仍会抛异常。注册前可以用兼容性接口单独测试：`POST /compatibility/subjects/{subject}/versions/latest`，返回体里的 `is_compatible` 给出结论，加 `verbose=true` 时附上不兼容的原因[[27]](https://docs.confluent.io/platform/current/schema-registry/develop/api.html)。

### 4.4 CI 门禁与混跑测试

Protobuf 侧可以在 CI 里用 Buf 对比当前分支与主干的 Schema。Buf 的破坏性变更规则分四类，从严到松依次是 FILE、PACKAGE、WIRE_JSON、WIRE，FILE 是默认值；WIRE_JSON 检测会破坏二进制线路编码或 JSON 编码的改动，文档称 JSON 在各种传输中都很常见，所以把它作为推荐的最低级别[[28]](https://buf.build/docs/breaking/rules/)。与本篇相关的规则包括 `FIELD_NO_DELETE_UNLESS_NUMBER_RESERVED`（删除字段时要保留字段号）、`FIELD_SAME_TYPE` 与 `FIELD_WIRE_COMPATIBLE_TYPE`[[28]](https://buf.build/docs/breaking/rules/)。`--against` 参数接受 Git 输入，可以指定分支、标签等引用[[29]](https://buf.build/docs/breaking/quickstart/)：

```bash
# compare the working tree with the main branch; non-zero exit on breaking changes
buf breaking --against '.git#branch=main'
```

静态检查发现不了第 2 章里依赖运行时配置的那一半问题，需要再加一层混跑测试：

- 黄金样本：每个版本发布时，把它写出的典型消息、缓存对象、API 响应存成样本文件提交到仓库；新版本的 CI 用自己的读路径解析上一个版本的样本（新读老），再把自己写出的样本交给上一个版本的读路径（老读新）。
- 回滚方向单列：Wikimedia 的复盘提到，当时有覆盖前滚情形的解析缓存测试，所以没有陷入「既不能前进也不能后退」的局面，但回滚方向的测试缺失[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。
- 预发环境混跑：在预发环境里让 v1 与 v2 各跑一半实例，共用同一个缓存和队列，跑一遍回归用例，再整体回滚到 v1 跑一遍。

## 第 5 章 · 典型故障与公开事故：节点组偏差、回滚读未来数据、框架默认值与枚举新增值

### 5.1 【公开事故】GitLab.com 2020-07-21：新 Sidekiq 写 Hash，旧 API 节点把它当整数返回

GitLab 基础设施团队的生产事故单标题是「2020-07-21: Pipelines using "parallel" are broken」[[3]](https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442)。使用 `parallel` 关键字、依赖 `CI_NODE_TOTAL` 为整数的 CI 构建失败，事故单贴出的错误是：

```text
RuntimeError: PartialBuild: If you want to enable parallel builds, please use exactly 9 parallel jobs. (CI_NODE_TOTAL='{:number=>9, :total=>9}')
```

GitLab 的多版本兼容文档复述了经过[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)：用户推送提交后，已经是新代码的 Sidekiq 创建流水线和构建，新代码里 `build.options[:parallel]` 是一个 Hash；Runner 向一个仍运行旧版本的 API 节点请求作业，旧代码没有处理这种结构的逻辑，返回 `CI_NODE_TOTAL` 时发出的是序列化的 Hash `{:number=>9, :total=>9}`，而不是整数 9。

![新 Sidekiq 写、旧 API 读，CI 变量变成了 Hash](assets/16-schema-api-version-compatibility/fig-09.svg)

时间线（UTC）按事故单原文[[3]](https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442)：19:14 宣布事故，19:19 定位到有问题的合并请求，19:29 关闭特性开关，问题看起来解除。文档补充了窗口的来历：所有节点同时开始更新，API 54 分钟、Sidekiq 21 分钟、K8S 8 分钟完成，由于 K8S 上也运行 Sidekiq Pod，窗口最长 46 分钟、最短 33 分钟；文档的结论是，如果有一个在部署完成之后才打开的特性开关，这次故障不会发生[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。

对照本篇的机制：

- 这是一次数据库里的跨版本交互，写方是新 Sidekiq，读方是旧 API。新代码改变了 `options[:parallel]` 的结构，这在单个版本内部是一致的。
- 窗口由 $`\Delta_{\text{skew}}`$ 决定，与单组节点的发布时长无关，33 到 46 分钟都长于 Sidekiq 自身 21 分钟的发布时间。
- 止血手段是特性开关，它就是 4.1 节的迁移开关：新代码先上线、新结构的写入后打开，扩展与迁移分开。
- 同一篇文档还列了几起同类问题：改变一个 GraphQL 字段的数据类型后，新服务器上打开的页面把请求发到旧服务器，类型不匹配让侧边栏无法加载；提升 Markdown 缓存版本后，不同版本的用户会在后台把同一份缓存刷新成另一个版本，编辑时生成的 HTML 不正确[[1]](https://docs.gitlab.com/development/multi_version_compatibility/)。

### 5.2 【公开事故】Wikimedia 2021-11-05：回滚版本读不懂新版本写进解析缓存的目录标记

Wikimedia 的事故报告记录了一次 MediaWiki 版本列车（train）的问题[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。一个修改页面目录（Table of Contents）生成方式的补丁随 1.38.0-wmf.7 上线后，在启用多种语言变体的 wiki 上（中文维基百科等），目录没有按读者选择的语言变体转换。11 月 5 日 20:17 UTC，列车在全部三组 wiki 上回滚到 1.38.0-wmf.6，问题随之扩大：任何被新版本写入解析缓存的页面在回滚后完全没有目录，至少要等到页面被手动清除缓存，原因是回滚版本的 MediaWiki 不知道怎样处理新版本留在 ParserCache 内容里的目录标记。

报告记载的处置：22:19 到 22:32 UTC 列车重新前滚到 wmf.7，报告称之为两害相权取其轻；11 月 6 日 01:43 UTC 部署修复补丁，解决了语言变体问题。11 月 5 日 20:17 到 22:32 UTC 之间，所有 wiki 项目的目录都消失了，例外是 11 月 3 日以来一直留在 ParserCache 里、没被编辑或清除过的页面。中文维基百科等 Wikipedia 项目的目录变体显示错误从 11 月 4 日 19:29 UTC 持续到 11 月 6 日 01:43 UTC。检测方面，问题首先由中文维基百科的用户发现，没有自动监控；回滚导致的目录消失同样没有被任何监控发现[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。

报告的分析与本篇机制直接对应：

- ParserOutput 没有任何版本化的概念，这类改动的风险在代码里不明显[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。缓存内容的格式就是一种协议，但没有协议版本号。
- 这是 3.2 节的情形 C。v2（wmf.7）能读 v1 写的缓存，v1（wmf.6）读不懂 v2 写的缓存，回滚把所有读方都变成了 v1。
- 有前滚方向的测试，所以前滚可以作为出路；没有回滚方向的测试。
- 整改项是 4.2 节的扩展阶段：先让「未来兼容」的补丁随列车上线，再改变缓存内容，两者分在不同的列车里，并为遇到「来自未来的缓存内容」写回滚测试[[8]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)。

同一组织的另一类兼容事故，2019-06-19 某个版本去掉任务参数 `page_title` 后执行端点返回 400 且被忽略、任务 12 小时没有执行，已在 [RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md) 第 5.2 节完整讲过。

### 5.3 【厂商公告】框架与运行时升级会改默认序列化行为

升级框架或解释器的版本，在发布单上常被视为与业务逻辑无关的改动，但官方文档记载了几处会直接改变线上字节或解析行为的默认值：

- Rails：7.0 引入新的缓存序列化格式，6.1 读不了；7.1 又引入新格式。升级指南要求滚动发布时第一次发布保持旧的 `cache_format_version`，等全部进程更新后再切换[[26]](https://guides.rubyonrails.org/upgrading_ruby_on_rails.html)。这是框架作者写进升级文档的扩展—迁移两步。
- Python：协议 5 从 3.14 起成为 pickle 的默认协议，3.8 到 3.13 的默认是协议 4[[25]](https://docs.python.org/3/library/pickle.html)。把一部分实例的解释器从 3.13 升到 3.14、共用同一个缓存时，写入的协议版本随实例不同；按文档「协议越高，读取所需的 Python 版本越新」，更早的解释器读不了新协议。显式传入 `protocol` 参数可以让写出的字节与解释器版本解耦。
- Jackson：3.0 把 `FAIL_ON_UNKNOWN_PROPERTIES` 从默认开启改为默认关闭，把 `FAIL_ON_NULL_FOR_PRIMITIVES` 从默认关闭改为默认开启[[17]](https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/DeserializationFeature.java)。前一项让老读新更宽松；后一项让 JSON 里 `null` 落到基本类型字段时从静默取零值变为抛异常，原来能读的数据可能读不了（推断，依据是源码注释对该特性的说明）。

这三处的共同点是：变化写在官方文档或源码里，但不在业务代码的 diff 里，代码评审看不到。对这类升级，第 6 章的检查项要求列出升级前后序列化相关默认值的差异。

### 5.4 【示意】订单状态枚举加了一个值，消费组停在同一个位点

以下为按机制构造的示意场景，数字为算例。

一个订单服务把状态变更写进消息主题，下游有 6 个消费服务，都用 Jackson 2.x 默认配置把 JSON 反序列化成带 `OrderStatus` 枚举字段的对象。v2 在 `OrderStatus` 里加了 `PARTIALLY_REFUNDED`，生产者按 1.3 节的节奏滚动发布，消费者没有任何改动。

- 发布开始后，第一条带 `PARTIALLY_REFUNDED` 的消息到达。消费者在反序列化时抛异常（未知枚举值，`READ_UNKNOWN_ENUM_VALUES_AS_NULL` 默认关闭[[5]](https://github.com/FasterXML/jackson-databind/wiki/Deserialization-Features)）。按 RT-13 第 3.2 节的机制，如果反序列化发生在框架的 poll 循环里，每次重新拉取都抛同一个异常，该分区的位点不再前进。
- 生产者的错误率为 0，发布看板上 v2 一切正常；告警来自下游的消费积压，往往在发布完成之后才触发。
- 生产者回滚无济于事：已经写进主题的那条消息还在，消费者依然卡在它上面。止血要在消费端做：跳过或隔离这条消息（死信队列），或者紧急发布一个打开 `READ_UNKNOWN_ENUM_VALUES_USING_DEFAULT_VALUE` 并加上 `@JsonEnumDefaultValue UNKNOWN` 的消费者版本。

按扩展—迁移—收缩重新安排：扩展阶段先让 6 个消费服务都能处理未知枚举值（映射到 `UNKNOWN` 并按业务规则降级），并在 Schema 或接口文档里登记新值；迁移阶段才让生产者写 `PARTIALLY_REFUNDED`；收缩阶段可以省略，因为枚举值通常只增不删。如果主题接了 Schema Registry，加枚举值在 Avro 里需要读方 Schema 带枚举默认值才能被旧读方处理[[20]](https://avro.apache.org/docs/1.12.0/specification/)，这一点可以在注册前用 4.3 节的兼容性接口验证。

## 第 6 章 · Runbook：发布前、混跑中与回滚前的兼容性检查

- [ ] **算兼容窗口**：`kubectl rollout status deploy/<name>` 记录每个工作负载的发布时长，再列出同一次发布涉及的所有节点组；按 $`W_{\text{compat}} = T_{\text{rollout}} + \Delta_{\text{skew}} + T_{\text{data}}`$ 用 `python3 calc/16.py` 估算；窗口长于 30 分钟（示意阈值）时，把格式变更改为由特性开关在全部发布完成后打开。
- [ ] **列出所有读方及其解码配置**：对改动涉及的消息、缓存对象和接口，列出每个读方服务、语言、解码库版本和未知字段 / 未知枚举策略（Jackson 的 `FAIL_ON_UNKNOWN_PROPERTIES`、`READ_UNKNOWN_ENUM_VALUES_*`，Go 的 `DisallowUnknownFields`）；有任何一个读方对未知字段或未知枚举值抛异常 → 先发读方。
- [ ] **Protobuf 静态检查**：`buf breaking --against '.git#branch=main'`；退出码非 0 → 阻断合并；类别至少设为 WIRE_JSON（Buf 文档推荐的最低级别），删除的字段号要放进 `reserved`。
- [ ] **Schema Registry 预检**：`curl -s -m 20 -X POST -H 'Content-Type: application/vnd.schemaregistry.v1+json' --data @schema.json "$SR/compatibility/subjects/<subject>/versions/latest?verbose=true"`；`is_compatible` 为 false → 不注册，按返回的原因修改；兼容模式为 BACKWARD 时确认消费者已先升级。
- [ ] **混跑样本测试**：CI 里用 v2 读路径解析 v1 黄金样本、用 v1 读路径解析 v2 黄金样本，两个方向都跑；任一方向失败 → 按扩展—迁移—收缩拆分改动，不要放进同一次发布。
- [ ] **类型与字段号审查**：diff 中出现字段号复用、整数宽度变化（`int32` ↔ `int64`）、`sint` 与 `int` 互换 → 视为不兼容；64 位值经 `int32` 读会截断（5,000,000,000 读成 705,032,704），不会报错，只能靠审查发现。
- [ ] **原生序列化排查**：`grep -rn 'implements Serializable' src/ | xargs grep -L serialVersionUID` 列出没有显式声明 UID 的类；Python 侧检查进缓存或队列的对象是否用 pickle、是否显式指定 `protocol`；有改动的类出现在跨进程数据里 → 换成带 Schema 的格式，或先发能读两种结构的版本。
- [ ] **框架与解释器升级的默认值差异**：对照升级说明列出序列化相关默认值（Rails `cache_format_version`、pickle 默认协议、Jackson 3.0 的 `FAIL_ON_UNKNOWN_PROPERTIES` 与 `FAIL_ON_NULL_FOR_PRIMITIVES`）；有变化 → 第一次发布锁住旧值，全部实例升级后再切换。
- [ ] **按版本对拆分错误率**：发布期间看板按「读方版本 × 写方版本」拆分反序列化错误；若无法拆分，至少按实例版本拆分；v1 实例错误率随 v2 占比上升（金丝雀 5% 时约 5.0%）而 v2 为 0 → 判为老读新失败，暂停或回退前先看 3.2 节的回滚代价。
- [ ] **暂停的代价**：发布在中途暂停观察时，按 $`p(1-p)`$ 估算失败率，在 $`p = 0.5`$ 暂停 1 小时（示意 2000 req/s）消耗 34.7% 月度预算；兼容故障已确认时不要停在 50% 观察，向前完成或按下一条判断回滚。
- [ ] **回滚前检查前向兼容**：回滚前确认 v1 能否读 v2 已写出的缓存、消息和行；不能且 v1 把解码失败当错误时，回滚 1 小时（TTL 60 分钟示意）消耗 69.4% 月度预算 → 优先前滚修复、关特性开关，或先清除 / 换键 v2 写出的缓存条目再回滚。
- [ ] **收缩前确认旧数据已消失**：`kafka-consumer-groups.sh --bootstrap-server <broker> --describe --all-groups` 确认所有消费组位点越过迁移开始时的位点，并核对主题保留期（Kafka 默认 168 小时）与缓存 TTL；任一消费组仍可能读到旧格式 → 推迟收缩。

## 延伸阅读

- 本书上一篇：[RT-15｜异步与工作流｜长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进](./15-durable-execution-workflows.md)，工作流代码的版本演进是混跑问题在重放场景下的形态。
- 本书下一篇：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，滚动发布中每个实例的上线与下线。
- 本书：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md)，单个进程内的编解码开销与上限。
- 本书：[RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md)，解不开的消息怎样停住分区，以及死信隔离。
- 本书：[RT-18｜韧性与诊断｜热配置加载、SDK 依赖与进程内故障半径：动态配置撕裂、传递依赖回归与日志阻塞业务线程](./18-runtime-config-reload-sdk-bloat.md)，传递依赖升级带来的行为变化。
- [DATA-11｜数据库与多活｜水平分片与无锁变更：一致性哈希与双写迁移、gh-ost 在线 DDL 与元数据锁（MDL）阻塞链](https://zyaochen.github.io/sre-data/11-sharding-online-ddl/)：数据库层的在线 DDL 与双写迁移，本篇只讲应用进程之间的数据格式。
- [CTL-14｜变更控制｜渐进发布控制器：Argo Rollouts 与 Flagger 分析阶段、自动回滚判据与回滚本身的风险](https://zyaochen.github.io/sre-control/14-progressive-delivery-controllers/)：控制器怎样分批推进、分析与自动回滚。
- [CTL-20｜算力与流量护栏｜全局切流作为控制器：切流速率、缓存冷启动、惊群与切回的迟滞](https://zyaochen.github.io/sre-control/20-global-traffic-shift-control/)：Azure Front Door 2025-10-29 的完整经过。
- [DATA-15｜缓存与流存储｜缓存与数据库一致性：Cache-Aside 并发脏写、延迟双删盲区、CDC 异步失效与 Lease 租约护栏](https://zyaochen.github.io/sre-data/15-cache-db-consistency/)：解码失败按未命中处理之后的回源保护。
- [DATA-16｜缓存与流存储｜分布式消息与流存储：Kafka ISR 水位与 Unclean 选主、页缓存污染、Rebalance 风暴与积压追赶](https://zyaochen.github.io/sre-data/16-kafka-pulsar-log-stream/)：消息保留与积压追赶，决定 $`T_{\text{data}}`$ 的那一侧。

## 参考文献

[1] GitLab. Backwards compatibility across updates, GitLab Development Documentation (2026) [https://docs.gitlab.com/development/multi_version_compatibility/](https://docs.gitlab.com/development/multi_version_compatibility/)

[2] Kubernetes. Deployments (2026) [https://kubernetes.io/docs/concepts/workloads/controllers/deployment/](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/)

[3] GitLab Infrastructure. 2020-07-21: Pipelines using "parallel" are broken (production issue #2442) (2020) [https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442](https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442)

[4] Protocol Buffers. Language Guide (proto 3) (2026) [https://protobuf.dev/programming-guides/proto3/](https://protobuf.dev/programming-guides/proto3/)

[5] FasterXML. Deserialization Features, jackson-databind Wiki (2026) [https://github.com/FasterXML/jackson-databind/wiki/Deserialization-Features](https://github.com/FasterXML/jackson-databind/wiki/Deserialization-Features)

[6] Google SRE. Example Error Budget Policy, The Site Reliability Workbook (2018) [https://sre.google/workbook/error-budget-policy/](https://sre.google/workbook/error-budget-policy/)

[7] Danilo Sato. ParallelChange (2014) [https://martinfowler.com/bliki/ParallelChange.html](https://martinfowler.com/bliki/ParallelChange.html)

[8] Wikimedia. Incidents/2021-11-05 TOC language converter (2021) [https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)

[9] Confluent. Schema Evolution and Compatibility for Schema Registry on Confluent Platform (2026) [https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html](https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html)

[10] Kubernetes. Version Skew Policy (2026) [https://kubernetes.io/releases/version-skew-policy/](https://kubernetes.io/releases/version-skew-policy/)

[11] Apache Kafka. Broker Configs (4.4) (2026) [https://kafka.apache.org/44/configuration/broker-configs/](https://kafka.apache.org/44/configuration/broker-configs/)

[12] Microsoft Azure. Post Incident Review (PIR) – Azure Front Door – Connectivity issues across multiple regions (Tracking ID YKYN-BWZ) (2025) [https://azure.status.microsoft/en-us/status/history/?trackingId=YKYN-BWZ](https://azure.status.microsoft/en-us/status/history/?trackingId=YKYN-BWZ)

[13] Martin Kleppmann. Schema evolution in Avro, Protocol Buffers and Thrift (2012) [https://martin.kleppmann.com/2012/12/05/schema-evolution-in-avro-protocol-buffers-thrift.html](https://martin.kleppmann.com/2012/12/05/schema-evolution-in-avro-protocol-buffers-thrift.html)

[14] Protocol Buffers. Proto Best Practices (2026) [https://protobuf.dev/best-practices/dos-donts/](https://protobuf.dev/best-practices/dos-donts/)

[15] Protocol Buffers. ProtoJSON Format (2026) [https://protobuf.dev/programming-guides/json/](https://protobuf.dev/programming-guides/json/)

[16] FasterXML. DeserializationFeature.java, jackson-databind 2.19 branch (2025) [https://github.com/FasterXML/jackson-databind/blob/2.19/src/main/java/com/fasterxml/jackson/databind/DeserializationFeature.java](https://github.com/FasterXML/jackson-databind/blob/2.19/src/main/java/com/fasterxml/jackson/databind/DeserializationFeature.java)

[17] FasterXML. DeserializationFeature.java, jackson-databind 3.0 branch (2025) [https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/DeserializationFeature.java](https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/DeserializationFeature.java)

[18] Spring. Jackson2ObjectMapperBuilder, Spring Framework Javadoc (2026) [https://docs.spring.io/spring-framework/docs/current/javadoc-api/org/springframework/http/converter/json/Jackson2ObjectMapperBuilder.html](https://docs.spring.io/spring-framework/docs/current/javadoc-api/org/springframework/http/converter/json/Jackson2ObjectMapperBuilder.html)

[19] Go. Package encoding/json (2026) [https://pkg.go.dev/encoding/json](https://pkg.go.dev/encoding/json)

[20] Apache Avro. Specification 1.12.0 (2024) [https://avro.apache.org/docs/1.12.0/specification/](https://avro.apache.org/docs/1.12.0/specification/)

[21] Protocol Buffers. Enum Behavior (2026) [https://protobuf.dev/programming-guides/enum/](https://protobuf.dev/programming-guides/enum/)

[22] FasterXML. EnumFeature.java, jackson-databind 3.0 branch (2025) [https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/cfg/EnumFeature.java](https://github.com/FasterXML/jackson-databind/blob/3.0/src/main/java/tools/jackson/databind/cfg/EnumFeature.java)

[23] Oracle. Interface Serializable, Java SE 21 API (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/io/Serializable.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/io/Serializable.html)

[24] Oracle. Java Object Serialization Specification, Chapter 5: Versioning of Serializable Objects (2023) [https://docs.oracle.com/en/java/javase/21/docs/specs/serialization/version.html](https://docs.oracle.com/en/java/javase/21/docs/specs/serialization/version.html)

[25] Python Software Foundation. pickle — Python object serialization (2026) [https://docs.python.org/3/library/pickle.html](https://docs.python.org/3/library/pickle.html)

[26] Ruby on Rails. Upgrading Ruby on Rails, Rails Guides (2026) [https://guides.rubyonrails.org/upgrading_ruby_on_rails.html](https://guides.rubyonrails.org/upgrading_ruby_on_rails.html)

[27] Confluent. Schema Registry API Reference (2026) [https://docs.confluent.io/platform/current/schema-registry/develop/api.html](https://docs.confluent.io/platform/current/schema-registry/develop/api.html)

[28] Buf. Rules and categories, Breaking change detection (2026) [https://buf.build/docs/breaking/rules/](https://buf.build/docs/breaking/rules/)

[29] Buf. Breaking change detection quickstart (2026) [https://buf.build/docs/breaking/quickstart/](https://buf.build/docs/breaking/quickstart/)

---

上一篇：[RT-15｜异步与工作流｜长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进](./15-durable-execution-workflows.md) · [目录](./README.md) · 下一篇：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)
