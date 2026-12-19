# RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离

> Broker 健康时，消费端仍可能反复再均衡、丢消息、重复消费，或被一条坏消息停住整个分区。这些问题出在 poll、处理与位点提交之间，核心要看三条约束：批处理耗时是否装得进 `max.poll.interval.ms`，提交位点是否越过了已处理位置，以及失败记录的重投次数是否设有上限。

## 核心结论

- **一批 500 条、单条 1.5 s 就是 750 s**：Kafka 4.4 消费者默认 `max.poll.records` 为 500，`max.poll.interval.ms` 为 300000（300 s）[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)。单条下游调用从 50 ms 退化到 1.5 s（示意）时，串行处理一批从 25 s 变成 750 s，达到上限的 2.5 倍。两次 poll 间隔超时后消费者主动离组，随后的 `commitSync()` 抛 `CommitFailedException`[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。接手成员从旧位点重拉同一批记录，下游不恢复就陷入循环。
- **自动提交在下一次 poll 时提交上一批**：处理全在 poll 线程内完成时，自动提交提供至少一次语义。一旦把记录交给线程池，已提交位点可能跑到处理位置前面，官方文档指出这会导致丢记录[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。在 2,000 msg/s、提交间隔 5 s、交接队列 5,000 条的示意算例中，前者崩溃后最多重复约 10,000 条，后者最多丢失 5,000 条。
- **乱序完成时只能提交最小的未完成位点**：一批位点 1000–1499 里 1003 卡住，直接提交 1500 会丢掉 1003，停在 1003 则崩溃后要重放 497 条。Parallel Consumer 把超出「最高可提交位点」的已完成记录编码进提交元数据，重启后跳过它们[[3]](https://github.com/confluentinc/parallel-consumer)。
- **一条永远失败的记录让分区的有效吞吐变成 0**：反序列化抛异常后，下一次 poll 会无限次抛出同一个异常，KAFKA-4740 从 2017 年开到现在[[4]](https://issues.apache.org/jira/browse/KAFKA-4740)。Spring 的 `DefaultErrorHandler` 默认失败 10 次后记日志跳过，换成 `FixedBackOff.UNLIMITED_ATTEMPTS` 就变成无限重试[[5]](https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html)。示意算例中分区写入 200 msg/s，无限重试时积压每小时涨 72 万条，6 小时达 432 万条；重试 3 次转 DLQ 时峰值积压只有 600 条。
- **隔离的关键是给重投次数设上限**：Uber 把失败记录转入逐级加大延迟的重试主题，最后一级之后进 DLQ，主消费者转发完即提交位点[[6]](https://www.uber.com/blog/reliable-reprocessing/)。SQS、Pub/Sub、RabbitMQ 仲裁队列和 Kafka 共享组均内置了投递次数上限[[7]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)[[8]](https://cloud.google.com/pubsub/docs/handling-failures)[[9]](https://www.rabbitmq.com/docs/quorum-queues)[[10]](https://kafka.apache.org/44/configuration/group-configs/)。Wikimedia 2019 年 7 月的 Logstash 事故中，反复重试被 Elasticsearch 拒收的日志让 Kafka 积压超过 1800 万条，且没有任何自动告警[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)。

本篇是全书「执行与幂等」维度的起点。这一维度关注异步任务、定时调度、长工作流与进程启停如何防止至少一次投递演变为重复副作用，核心度量包括幂等键、租约超时、DLQ 积压、优雅排空窗口和 Replay 确定性。本篇聚焦离消息中间件最近的一段：消费端怎样提交位点、怎样处理失败记录。后续 [RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md) 讲租约与幂等键。[RT-15｜异步与工作流｜长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进](./15-durable-execution-workflows.md) 讲 Replay 确定性，[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md) 讲排空窗口。Broker 侧的副本、日志段和积压追赶见 [DATA-16｜缓存与流存储｜分布式消息与流存储：Kafka ISR 水位与 Unclean 选主、页缓存污染、Rebalance 风暴与积压追赶](https://zyaochen.github.io/sre-data/16-kafka-pulsar-log-stream/)，本篇只讨论消费者进程内部。

![消费端的四类故障都发生在 poll 与提交之间](assets/13-message-consumer-rebalance/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 消费组为什么每隔几分钟再均衡一次 | 一批处理时间对比 `max.poll.interval.ms`；四种分配协议 | `kafka-consumer-groups.sh`、`python3 calc/13.py` |
| 第 2 章 | 重启一次为什么丢了几条或重复了几百条 | 自动提交的时机；乱序完成与可提交位点 | 消费者配置、提交日志、`kafka-consumer-groups.sh` |
| 第 3 章 | 一个分区的位点为什么几个小时不动 | 反序列化失败与处理期永远失败的记录；重试次数 | 消费者异常日志、错误处理器配置 |
| 第 4 章 | 重试主题、DLQ 怎么分级，要多少磁盘，怎么监控 | 内存退避、多级重试主题、有界重投 | Burrow、DLQ 积压告警、`python3 calc/13.py` |
| 第 5 章 | 公开事故里消费端是怎样卡住的 | 重试被拒日志、静默吞掉 400、协作式再均衡卡在提交 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 一批记录处理得比 max.poll.interval.ms 还久，消费组就会反复再均衡

消费者组用两个计时器判断成员是否正常：会话超时看进程还在不在，poll 间隔看处理有没有进展。下游变慢时，进程活得好好的，心跳也照常发，被判失效的是处理进度。

### 1.1 两个计时器：会话超时看进程，poll 间隔看进度

KIP-62 在 0.10.1.0 把心跳挪到后台线程，同时引入 `max.poll.interval.ms`（即「process timeout」）。它限定两次调用 `poll()` 之间的最长间隔，到期后消费者停止发送心跳并发出显式的 LeaveGroup 请求，等应用再次调用 `poll()` 时重新入组[[12]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/63406974/KIP-62+Allow+consumer+to+send+heartbeats+from+a+background+thread)。KafkaConsumer 文档把进程一直发心跳、处理却停滞的状态叫作 livelock。为避免这类成员长期占住分区，超过 `max.poll.interval.ms` 未 poll 的客户端会主动离组，让别的成员接手。此时调用 `commitSync()` 会抛 `CommitFailedException`，确保只有组内活跃成员才能提交位点[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。

Kafka 4.4 经典协议下几个相关默认值如下[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)：

- `session.timeout.ms` 为 45000（45 s），心跳在这段时间内没有到达，Broker 把该成员移出组并发起再均衡。默认值原来是 10 s，KIP-735 认为瞬时的网络或负载抖动比真正的客户端故障常见得多，提到 45 s[[13]](https://cwiki.apache.org/confluence/display/KAFKA/KIP-735%3A+Increase+default+consumer+session+timeout)，随 3.0.0 发布[[14]](https://issues.apache.org/jira/browse/KAFKA-12874)。
- `heartbeat.interval.ms` 为 3000（3 s），一般不高于会话超时的 1/3。
- `max.poll.interval.ms` 为 300000（300 s）；`max.poll.records` 为 500。它只限制一次 `poll()` 返回多少条，不影响底层拉取，客户端会缓存拉回的数据再分批交出。
- 设置了 `group.instance.id` 的静态成员超过 poll 间隔时，分区不会马上被重新分配：成员停发心跳，等会话超时到期后才迁走分区。

`group.protocol` 设为 `consumer` 时，会话超时和心跳间隔改由 Broker 端的 `group.consumer.session.timeout.ms`、`group.consumer.heartbeat.interval.ms` 控制，客户端的这两个配置不再生效[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)。

KIP-62 还说明了一个在排障时常被忽略的细节：Java 客户端的再均衡超时就取 `max.poll.interval.ms`，协调器在组内成员里取最大值，作为等所有成员重新入组的上限。再均衡开始后，消费者要等当前处理结束、应用再次调用 `poll()` 才会重新入组[[12]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/63406974/KIP-62+Allow+consumer+to+send+heartbeats+from+a+background+thread)。所以调大 `max.poll.interval.ms` 虽然能让单个成员更难被踢出，但每次再均衡等待慢成员的时间也会跟着拉长，KafkaConsumer 文档同样提示这可能推迟再均衡[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。

### 1.2 预算式：一批记录的处理时间装进 poll 间隔

把一次 poll 返回的记录串行处理完，所需时间是条数乘单条耗时，它要留一部分余量装进 poll 间隔：

$$
T_{\text{batch}} = n \times \bar{t} \le \alpha \times T_{\text{poll}}
$$

其中 $`n`$ 是 `max.poll.records`，$`\bar{t}`$ 是单条记录的平均处理耗时，$`T_{\text{poll}}`$ 是 `max.poll.interval.ms`，$`\alpha`$ 是余量系数（示意取 0.5）。移项得到两个可调的量：

$$
n_{\text{safe}} = \left\lfloor \frac{\alpha \times T_{\text{poll}}}{\bar{t}} \right\rfloor, \qquad T_{\text{poll,need}} = \frac{n \times \bar{t}}{\alpha}
$$

单位口径：时间一律用 s（单条耗时写 ms），速率用 msg/s，积压按条数计；容量用 KiB、MiB、GiB，按 1024 进位。$`\bar{t}`$ 取均值，因为一批的总耗时是各条耗时之和；如果单条耗时偶发长尾（比如偶尔一次 30 s 的超时），要按长尾那几条单独加进总和（推断，依据是批耗时为逐条耗时之和）。

`python3 calc/13.py` 里的 `poll_budget()` 按默认值 $`n = 500`$、$`T_{\text{poll}} = 300`$ s 计算，单条耗时为示意值：

- 单条 50 ms 时，一批 25 s，占 300 s 的 8.3%。
- 单条 1.5 s 时，一批 750 s，是 300 s 的 2.5 倍，超出 450 s。计时器到期时只处理完 200 条，还剩 300 条。
- 不留余量时一批最多 200 条；留一半余量时是 100 条，一批 150 s。
- 想保留 500 条一批并留一半余量，`max.poll.interval.ms` 要提到 1500 s，即 25 min。

![单条 1.5 s 让 500 条一批拖到 750 s](assets/13-message-consumer-rebalance/fig-02.svg)

调小 `max.poll.records` 只解决成员资格问题，解决不了吞吐。单分区串行处理的上限是 $`1/\bar{t}`$：50 ms 时为 20 msg/s，1.5 s 时降到 0.67 msg/s。若分区写入速率取示意值 10 msg/s，下游退化后积压每秒增长 9.33 条，批次切得再小也追不上。要追上积压，必须在单分区内并行处理。按利特尔定律，并行处理时同时忙碌的工作线程数是到达率乘单条耗时。`worker_concurrency()` 算出 10 msg/s × 1.5 s 需要 15 个线程同时工作，按 0.7 的示意利用率目标需配置 22 个线程。KafkaConsumer 文档给出了两种并行方式：一是每线程一个消费者，总线程数受分区数限制；二是由消费线程把记录交给处理线程池，但跨线程顺序与手动提交都需要额外处理[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)，后者是第 2 章的主题。

### 1.3 循环怎样形成：离组、提交失败、同一批被重拉

![超时离组后同一批记录被反复重拉](assets/13-message-consumer-rebalance/fig-03.svg)

把上面的数字放进图 3 的五步：

1. 成员拉回 500 条，起点是上次提交的位点。
2. 串行处理需要 750 s，到第 300 s 时 poll 间隔计时器到期。
3. 后台线程停发心跳并发出 LeaveGroup[[12]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/63406974/KIP-62+Allow+consumer+to+send+heartbeats+from+a+background+thread)，协调器发起再均衡，分区交给别的成员。
4. 原成员处理完这一批后调用 `commitSync()`，抛 `CommitFailedException`[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)，前面处理完的记录一条都没有提交。它再次调用 `poll()` 时重新入组，又触发一次再均衡。
5. 接手的成员从旧位点拉回同一批 500 条，下游还是 1.5 s 一条，回到第 1 步。

每一轮都会触发两次再均衡：一次由成员离组引起，一次由它重新入组引起（推断，依据是 KIP-62 的离组与重新入组语义）。KIP-735 对会话超时误判的描述同样是「一次失效、一次回归」共两次再均衡[[13]](https://cwiki.apache.org/confluence/display/KAFKA/KIP-735%3A+Increase+default+consumer+session+timeout)。只要下游不恢复，已提交位点就停在原地，这一批的前 200 条每轮都被重复处理，下游持续收到重复写入，消费组则不断再均衡。

止血有三个方向，代价各不相同：

- 调小 `max.poll.records`：按 1.2 节，留一半余量时取 100。见效最快，吞吐问题仍在。
- 调大 `max.poll.interval.ms`：保留 500 条要 1500 s。代价是再均衡时协调器要等慢成员最多这么久，见 1.1 节。
- 把处理移出 poll 线程：poll 线程只负责拉取和提交，积压时对分区调用 `pause()`，让 `poll()` 继续返回、保持成员身份，但暂停拉取新数据[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。Spring for Apache Kafka 的 `ContainerPausingBackOffHandler` 在退避期间暂停监听容器，适用于退避时间长于 `max.poll.interval.ms` 的场景[[5]](https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html)。

### 1.4 分配协议决定一次再均衡停多少分区

![分配协议决定再均衡时停多少分区](assets/13-message-consumer-rebalance/fig-04.svg)

经典的 Eager 协议在再均衡开始时让全组吊销全部分区，等新的分配下来再恢复，KIP-429 把这种行为叫作 stop-the-world[[15]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/103090108/KIP-429+Kafka+Consumer+Incremental+Rebalance+Protocol)。KIP-429 引入协作式（Cooperative）再均衡，状态为 Accepted (2.4.0)，只停需要迁走的分区[[15]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/103090108/KIP-429+Kafka+Consumer+Incremental+Rebalance+Protocol)。Kafka 4.4 的 `partition.assignment.strategy` 默认是 `[RangeAssignor, CooperativeStickyAssignor]`，即默认仍按 Range 分配。从列表里去掉 `RangeAssignor` 并做一次滚动重启，即可切换到协作式[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)。

KIP-345 引入静态成员：每个实例带一个固定的 `group.instance.id`，在会话超时之内重启不会触发再均衡。KIP 里的例子是 MirrorMaker，原来每个进程重启都触发一次再均衡，静态成员下整轮滚动重启只需要常数次[[16]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/87300241/KIP-345+Introduce+static+membership+protocol+to+reduce+consumer+rebalances)。配置文档建议把它和较大的会话超时配合使用，避开进程短暂重启带来的再均衡[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)。

KIP-848 是新一代消费者协议，分配改由协调器增量下发。它的动机写得很直接：经典协议依赖全组范围的同步屏障，单个行为异常的消费者就能拖慢或扰乱整个组。协作式协议同样受制于这道屏障，消费者在等待再均衡完成期间无法提交位点[[17]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/217387038/KIP-848+The+Next+Generation+of+the+Consumer+Rebalance+Protocol)。KIP-848 在 Apache Kafka 4.0 进入 GA[[18]](https://kafka.apache.org/44/getting-started/upgrade/)，通过 `group.protocol=consumer` 启用，Kafka 4.4 中 `group.protocol` 默认值仍是 `classic`[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)。

协议只决定再均衡波及多大范围，不改变 1.2 节的预算式。750 s 一批的成员在任何协议下都会超时，协作式与新协议下停住的主要是慢成员手上的分区（推断，依据是 KIP-429 增量迁移与 KIP-848 无全组屏障）。静态成员在 poll 超时后要等会话超时才迁走分区[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)，这几个分区停摆的时间反而比动态成员更长。DATA-16 第 4.1 节用一个 12 分区的示意算例比较了 Eager 与协作式的停顿时长，这里不再重复。

## 第 2 章 · 提交位点与处理位置谁先谁后，决定了是丢还是重

消费者重启或分区换主人以后，从已提交位点开始读。所以已提交位点和真正处理完的位置之间的差，就是故障后要么重做、要么漏掉的那一段。

### 2.1 自动提交：在下一次 poll 时提交上一批

Kafka 4.4 中 `enable.auto.commit` 默认为 true，`auto.commit.interval.ms` 默认 5000，即每 5 s 在后台提交一次[[1]](https://kafka.apache.org/44/configuration/consumer-configs/)。KafkaConsumer 文档对自动提交的前提写得很清楚：每次 `poll()` 返回的数据必须在下一次调用或关闭消费者之前全部处理完，才能获得至少一次语义。如果做不到，已提交位点就会越过已处理位置，直接导致丢记录[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。

![提交与处理的先后决定丢还是重](assets/13-message-consumer-rebalance/fig-05.svg)

`autocommit_window()` 用示意参数算两种写法的后果：每个消费者 2,000 msg/s，提交间隔取默认 5 s，交给线程池的内存队列长 5,000 条。

- ① 自动提交 + 同步处理：只有处理完才会再 poll，提交的位点不会超过处理位置。崩溃时上次提交之后处理过的记录要重做，最多约 2,000 × 5 = 10,000 条（推断的上界，依据是提交发生在提交间隔到期后的那次 poll）。
- ② 自动提交 + 交给线程池：poll 线程把记录放进队列就继续 poll，下一次 poll 时提交的位点已经包含队列里还没处理的记录。崩溃时队列里的记录全部丢失，最多 5,000 条。
- ③ 手动提交，处理完再提交：崩溃后重做的是未提交的那部分，前提是下游能识别重复。

②平时没有症状，只在进程崩溃、被 OOMKilled 或发布时没排空队列才丢，丢的条数等于当时的队列积压；退出时怎样排空见 RT-17。

### 2.2 手动提交：处理完再提交，重复交给幂等键

关掉自动提交、处理完再调用 `commitSync()`，KafkaConsumer 文档把这种用法称为至少一次投递：每条记录大概率只投递一次，故障时可能重复。典型场景是写库后、提交前崩溃，接手的消费者会把最后一批再插入一次[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。文档还有两个操作要点：提交的位点应是下一条要读的位置，即处理完位点 $`k`$ 就提交 $`k+1`$，直接用 `ConsumerRecords.nextOffsets()` 最省事；同时建议把 leader epoch 放进提交元数据[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。需要更细粒度时，也可以按分区逐个提交。

至少一次意味着下游一定会遇到重复。一致性的做法是给每条消息一个幂等键，下游按键去重，或者让写操作本身幂等。这部分在 [DATA-09｜共识与协调｜跨服务数据一致性：2PC 阻塞窗口、Transactional Outbox、Saga 补偿、幂等键与实时对账](https://zyaochen.github.io/sre-data/09-2pc-saga-outbox/) 和 RT-14 里展开。先提交后处理换来的「不重复」是靠丢数据实现的。

再均衡也是提交的时机。分区被收走之前，`ConsumerRebalanceListener.onPartitionsRevoked()` 会被调用，文档建议在这里提交这些分区的位点，在 `onPartitionsAssigned()` 里初始化新分区的位置[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。如果处理在线程池里，回调里只能提交已经处理完的部分，还在处理中的记录要么等它做完，要么放弃并接受重做。

### 2.3 多线程乱序完成：可提交位点只能停在最小的未完成记录

KafkaConsumer 文档列出「消费与处理解耦」的两个缺点：多个处理线程各自执行，较早的数据可能晚于较晚的数据完成；手动提交位点需要跨线程协调，确认该分区之前的记录都已完成。文档给出的一种变体是按 `TopicPartition` 把记录哈希到各线程独立队列，既保证分区内有序，也简化位点提交[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。

![一条慢记录把可提交位点钉在 1003](assets/13-message-consumer-rebalance/fig-06.svg)

`commit_gap()` 的示意场景：一批 500 条，位点 1000–1499，交给 8 个工作线程；每条 50 ms，只有 1003 的下游调用卡住 1.5 s。

- 朴素提交：取已完成的最大位点加一，提交 1500。此时崩溃，1003 永远不会被重新读到，丢 1 条。
- 安全提交：按文档「提交下一条要读的位点」的规则[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)，只能提交最小的未完成位点 1003。此时崩溃，从 1003 读起，重放 1003–1499 共 497 条，其中 496 条已经处理过，是重复。

一条慢记录就让可提交位点停住，Lag 上看到的是已提交位点不动、末端位点继续增长；如果它是一条永远失败的记录，位点会一直停在这里，见第 3 章。

Confluent 的 Parallel Consumer 处理这个空洞的办法是：只有在之前所有记录都处理成功时才提交，称为「highest committable offset」。超出它但已处理成功的记录保存在内存位点表中，提交时序列化并编码为 base64 字符串写入提交元数据；恢复时解出该表，重拉后直接跳过已完成记录[[3]](https://github.com/confluentinc/parallel-consumer)。它还提供按键排序模式，同键记录顺序处理、不同键并行[[3]](https://github.com/confluentinc/parallel-consumer)。代价是提交元数据变大、恢复逻辑更复杂，换来崩溃后重复处理从 496 条降到只剩未完成的几条（推断，依据是其恢复跳过机制）。

## 第 3 章 · 异常载荷：一条永远失败的记录怎样停住整个分区

分区是有序日志，消费者组按位点前进；一条记录永远处理不了，这个分区就停在这里。

### 3.1 异常载荷的两类来源

Confluent 博客给异常载荷下的定义是：一条已经写进 Kafka 主题的记录，无论消费多少次都会失败[[19]](https://www.confluent.io/blog/spring-kafka-can-your-kafka-consumers-handle-a-poison-pill/)。本书的用词约定是，因格式畸形、数据边界或代码缺陷导致任意消费者反复崩溃且永不成功的消息或任务。按失败发生的位置分两类：

- 反序列化异常载荷：字节流解不开，比如格式损坏、与读端的 schema 不兼容。异常在 `poll()` 内部抛出，应用代码还没拿到记录。
- 处理期异常载荷：记录能解开，但业务处理必然失败，比如字段取值超出边界，或者下游对它永远返回 400。异常在应用代码里，重试多少次由错误处理器决定。

前者停在客户端库里，后者停在应用自己的重试逻辑里。

### 3.2 反序列化异常载荷：poll 自己反复抛异常

KAFKA-4740 记录了这一问题：新消费者 API 若搭配会抛 `SerializationException` 的反序列化器，从 0.10.1.0 起虽能捕获该异常，但下一次 `poll()` 仍会无限次抛出同一异常。问题单给出的变通办法是改用不抛异常的反序列化器（如字节数组或字符串），或包裹一层捕获异常后返回 null，再由应用层判断 null[[4]](https://issues.apache.org/jira/browse/KAFKA-4740)。这张问题单创建于 2017-02-06，至今仍为 Open[[4]](https://issues.apache.org/jira/browse/KAFKA-4740)。

后来的两个改动让「跳过」变得可行。KAFKA-12906 在 3.0.0 引入 `RecordDeserializationException`，附带分区和位点，让消费者可以自行决定关停还是跳过[[20]](https://issues.apache.org/jira/browse/KAFKA-12906)。KAFKA-16507 在 3.8.0 把原始记录也放入异常中，避免只有位点时无法写死信队列或留存坏数据[[21]](https://issues.apache.org/jira/browse/KAFKA-16507)。拿到分区和位点后，可调用 `seek()` 跳到位点加一越过该记录；这一推断基于 KafkaConsumer 支持手动指定读取位置[[2]](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)。跳过前务必把原始字节写入 DLQ，否则坏数据只剩一行日志。

框架层的做法是把异常挪出 `poll()`。Spring for Apache Kafka 提供 `ErrorHandlingDeserializer`，反序列化失败时把载荷置为 null，并把异常放进记录头，交给监听器和错误处理器决定怎么处理[[5]](https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html)。

### 3.3 处理期异常载荷：重试多少次由错误处理器决定

处理期永远失败的记录能否被隔离，取决于错误处理器的重试上限。Spring 的 `DefaultErrorHandler` 默认在失败 10 次后记 ERROR 日志并跳过。开发者也可配置自定义恢复器（如转入死信主题）和 `BackOff` 控制次数与间隔；但一旦设为 `FixedBackOff.UNLIMITED_ATTEMPTS`，就变成事实上的无限重试[[5]](https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html)。Kafka Connect 默认遇错即停（`errors.tolerance = none`），必须显式配置才会把坏消息转入死信主题[[22]](https://www.confluent.io/blog/kafka-connect-deep-dive-error-handling-dead-letter-queues/)。

Uber 2018 年的博客描述了没有隔离时的情形：最难处理的那些消息总是超过重试上限，花的时间最长、占的资源最多。拿不到成功响应时，Kafka 消费者不提交新位点，包含坏消息的批次被一遍遍重放，整个处理链随即堵死[[6]](https://www.uber.com/blog/reliable-reprocessing/)。

重试本身也要占 poll 间隔。如果每次重试前在 poll 线程里睡眠退避，退避时间要算进 1.2 节的 $`T_{\text{batch}}`$。一条记录重试 10 次、每次 30 s 就是 300 s，单条就耗光默认 poll 间隔（推断，依据是 1.2 节的预算式）。此时这条永远失败的记录会同时诱发第 1 章的再均衡循环，这也是 Spring 提供暂停容器式退避的原因[[5]](https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html)。

### 3.4 积压算术：分区吞吐为 0 时 Lag 线性增长

无限重试时，被异常载荷停住的分区有效吞吐为 0，积压随时间线性增长：$`L(t) = \lambda \times t`$。异常载荷被跳过以后，追平需要的时间是 $`L / (\mu - \lambda)`$，其中 $`\mu`$ 是消费能力。

`poison_lag()` 的示意参数：分区写入 $`\lambda`$ = 200 msg/s，消费能力 $`\mu`$ = 1000 msg/s。

- 无限重试：积压每小时增加 720,000 条，即 72 万条；逐小时为 0、72、144、216、288、360、432 万条。
- 6 小时后积压 4,320,000 条，即 432 万条，跳过异常载荷后追平要 5,400 s，即 1.5 h。
- 有界重试 3 次，两次退避 1 s + 2 s，分区只停 3 s，峰值积压 600 条，0.75 s 追平。

![异常载荷无限重试时积压每小时涨 72 万条](assets/13-message-consumer-rebalance/fig-07.svg)

两条曲线的差别全部来自重试次数有没有上限。有界重试下异常载荷仍然失败，只是被挪到别处处理，这是第 4 章的内容。

## 第 4 章 · 隔离与容量：内存退避、重试主题、DLQ 与有界重投

把失败记录移出主流水线有三个去处：在进程内存里排队退避，写进重试主题，或者直接进 DLQ。每个去处都有自己的容量上限，下游整体故障时，失败的不再是一条异常载荷，而是每一条记录。

### 4.1 内存里退避：下游一停，队列就和流量一样大

最省事的做法是在进程里维护一个延迟队列，失败的记录放进去，退避时间到了再试，主流程继续往后处理。按利特尔定律，队列里的记录数是失败速率乘退避时间。`inmem_retry_buffer()` 的示意参数是 2,000 msg/s、每条 2 KiB：

- 平时 5% 的记录失败，退避 30 s：队列里约 3,000 条，5.9 MiB。
- 下游整体故障，100% 失败，退避上限 300 s：队列里 600,000 条，1171.9 MiB。

这里只算载荷，对象开销没算，是下限。容器内存限额按平时用量设置时，下游故障期间就会被 OOMKilled。而且这些记录的位点往往已经提交（否则主流程无法前进），进程重启即丢失，与 2.1 节②属于同一种丢法。进程内队列的容量上限和背压设计见 [RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)。

### 4.2 多级重试主题：用磁盘换内存，用延迟控制重试速率

Uber 的方案把重试状态放进 Kafka 本身[[6]](https://www.uber.com/blog/reliable-reprocessing/)：

- 主消费者处理失败一定次数后，把消息发到对应的重试主题，然后向原主题提交位点，继续处理下一条。成功的定义因此变了：拿到预期结果，或者把消息放到了别处等待单独处理，都算处理完成。
- 每一级重试主题有自己的消费者，越往下一级延迟越长，作者把它们称为延迟处理队列，而不是立即重试的队列，以免对下游重复发送注定失败的请求。
- 最后一级仍然失败的消息进 DLQ，DLQ 是这条链的终点；DLQ 里的消息可以查看、清理，或者重新发回第一级重试主题再处理一遍。

代价有两个。一是顺序：同一个键的后续消息可能在主主题里先处理成功，而前一条还在重试主题里等，按键有序的语义不再成立（推断，依据是重试主题与主主题由不同的消费者独立消费）。二是磁盘：下游整体故障时，每一条记录都会走一遍重试链。

`retry_topic_disk()` 的示意场景：写入 2,000 msg/s，每条 2 KiB，下游停机 30 min，三级重试延迟分别为 1 min、10 min、60 min，副本数 3。一条记录在时刻 $`t`$ 失败，第 $`k`$ 级重试发生在 $`t`$ 加前 $`k`$ 级延迟之和，那时下游如果还没恢复就再次失败。

- 主主题上失败 3,600,000 条，全部进 retry-1：360 万条，6.87 GiB。
- retry-1 重试时下游仍未恢复的有 3,480,000 条，进 retry-2：348 万条，6.64 GiB。
- retry-2 重试时仍未恢复的有 2,280,000 条，进 retry-3：228 万条，4.35 GiB。
- 第三级延迟 60 min 已超过停机时长，retry-3 的重试全部成功，DLQ 为 0 条。
- 三级重试主题共 9,360,000 条，17.85 GiB；乘 3 副本为 53.6 GiB。

![下游停 30 分钟，三级重试主题写入 17.85 GiB](assets/13-message-consumer-rebalance/fig-08.svg)

这组数字有两层用处。一是重试主题的保留时间和磁盘配额要按下游最长停机时间来定，不能按平时的失败率定。二是 DLQ 为 0 说明这套延迟分级在 30 min 的停机里起到了作用。三级延迟之和是 1 + 10 + 60 = 71 min，停机超过 71 min 时，最早失败的记录才会落进 DLQ（推断，依据是 `retry_topic_disk()` 的分级规则），届时需要有人或工具将其重新投递回第一级[[6]](https://www.uber.com/blog/reliable-reprocessing/)。重试本身也会给刚恢复的下游带来额外流量，重试预算的算法见 [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)。

### 4.3 有界重投：各家中间件的投递次数上限

Kafka 经典消费者组没有逐条记录的投递计数，重试次数由应用或框架决定。其他中间件把这个上限做进了服务端：

- Amazon SQS 在重驱动策略里配置 `maxReceiveCount`，即一条消息从源队列被接收多少次后移到死信队列[[7]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)。
- Google Cloud Pub/Sub 的死信主题要设最大投递次数，取值范围 5 到 100；文档说明这个次数是近似的，超过大约这么多次投递以后，消息会被转发到死信主题[[8]](https://cloud.google.com/pubsub/docs/handling-failures)。
- RabbitMQ 仲裁队列从 4.0 起投递上限默认 20 次；可以用 `x-delivery-limit=-1` 恢复 3.13.x 不设上限的行为，官方不建议这样做，理由是反复重新入队会威胁队列乃至整个集群的稳定[[9]](https://www.rabbitmq.com/docs/quorum-queues)。
- Kafka 共享组（KIP-932，Queues for Kafka）在 4.2 达到生产可用[[18]](https://kafka.apache.org/44/getting-started/upgrade/)，提供逐条确认和投递次数计数。KIP 指出，把投递失败的记录复制到死信队列可以隔离异常载荷，避免永久卡住处理[[23]](https://cwiki.apache.org/confluence/display/KAFKA/KIP-932%3A+Queues+for+Kafka)。`share.delivery.count.limit` 默认 5 次[[10]](https://kafka.apache.org/44/configuration/group-configs/)。4.4 升级说明指出共享组按 KIP-1191 支持 DLQ：超过最大投递次数或被拒绝的记录可写入 DLQ，前提是将 `share.version` 升至 2 并配置 `errors.deadletterqueue.topic.name`[[18]](https://kafka.apache.org/44/getting-started/upgrade/)。

共享组的代价是放弃分区内有序，升级说明建议在逐条处理、不要求有序流的场景使用[[18]](https://kafka.apache.org/44/getting-started/upgrade/)。需要分区内有序的业务仍然用消费者组，在应用层实现第 4.2 节的重试链。

### 4.4 监控：位点是否前进，比 Lag 的绝对值更早报警

Lag 是日志末端位点减去已提交位点。`kafka-consumer-groups.sh --describe --group` 按分区列出 CURRENT-OFFSET、LOG-END-OFFSET 和 LAG[[24]](https://kafka.apache.org/44/operations/basic-kafka-operations/)。只看 Lag 的阈值容易漏报：流量低的分区，异常载荷停住几个小时 Lag 也不大；流量高的分区，正常抖动就能越过阈值。

LinkedIn 的 Burrow 按滑动窗口评估分区状态[[25]](https://github.com/linkedin/Burrow/wiki/Consumer-Lag-Evaluation-Rules)：

- 窗口内消费者提交的位点没有变化，Lag 固定或在增长，判为 ERROR，分区标为 STALLED。这正是永远失败记录停住分区和 2.3 节可提交位点被钉住时的样子。
- 位点在前进，但 Lag 每两次采样之间都不减，判为 WARNING，表示消费者太慢、在掉队。
- 距最近一次提交的时间，比窗口内最新与最旧提交之间的时间还长，判为 ERROR，分区标为 STOPPED，表示消费者最近没有提交。

存活探针也可以用同样的判据。Cloudflare 2023 年的博客提到，他们的消费库在再均衡时若未确认分区被收回，会一直等一个已不属于自己的分区而死锁，只查 Broker 连接的探针仍报告健康。后来改成按分区比较两次检查之间的已提交位点是否前进，不前进就让存活探针失败并由 Kubernetes 重启[[26]](https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/)，完整案例见 DATA-16 第 5.2 节。用位点前进做探针时需排除低流量空闲分区，必须同时检查日志末端位点有无变化；Burrow 在已提交位点等于末端位点时也不判错[[25]](https://github.com/linkedin/Burrow/wiki/Consumer-Lag-Evaluation-Rules)。

重试主题的写入速率、DLQ 的积压条数和最老消息的年龄也要监控，否则失败只是从 Lag 指标上挪走了（推断，依据是第 5.2 节的事故）。

巡检消费组各分区位点、Lag 与成员分配状态时，可直接执行：

```bash
# Inspect per-partition CURRENT-OFFSET, LOG-END-OFFSET, and LAG for a consumer group
kafka-consumer-groups.sh --bootstrap-server <broker>:9092 \
  --describe --group <group-id>
# Check active consumer group members and partition assignments
kafka-consumer-groups.sh --bootstrap-server <broker>:9092 \
  --describe --group <group-id> --members --verbose
```

确认是否存在再均衡循环并核对 DLQ 主题积压范围，可用：

```bash
# Count rebalance and commit-failure markers in consumer logs
grep -cE 'CommitFailedException|Revoke|LeaveGroup|rebalance' consumer.log
# Inspect earliest (-2) and latest (-1) offsets on the dead-letter topic
kafka-get-offsets.sh --bootstrap-server <broker>:9092 --topic <topic>.dlq --time -2
kafka-get-offsets.sh --bootstrap-server <broker>:9092 --topic <topic>.dlq --time -1
```

## 第 5 章 · 典型故障与公开事故：重试被拒日志、静默吞掉 400 与协作式再均衡卡在提交

两起 Wikimedia 事故正好落在永远失败记录处理的两个极端：一个对被拒记录无限重试，另一个直接丢弃且不留痕迹。第三个案例是 Kafka 客户端自身缺陷，第四个是示意场景。全系列已记录的两起消费端事故这里只简述：Cloudflare 2023 年 1 月的博客记录了再均衡死锁及按已提交位点探活的改进[[26]](https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/)，完整案例见 [DATA-16｜缓存与流存储｜分布式消息与流存储：Kafka ISR 水位与 Unclean 选主、页缓存污染、Rebalance 风暴与积压追赶](https://zyaochen.github.io/sre-data/16-kafka-pulsar-log-stream/) 第 5.2 节。Uber 的多级重试主题与 DLQ[[6]](https://www.uber.com/blog/reliable-reprocessing/) 在同一篇第 5.3 节已有详述，本篇第 4.2 节仅用它做容量算例。

### 5.1 【公开事故】Wikimedia 2019-07-15：Logstash 反复重试被拒日志，Kafka 积压超过 1800 万条

Wikimedia 的复盘[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)描述了起因：支撑 Logstash 的 Elasticsearch 因 `error` 字段类型冲突，开始拒收来自 cpjobqueue 和 changeprop 的日志。复盘日志摘录显示 Elasticsearch 返回 400 与 `illegal_argument_exception`，说明 `[error]` 在 cpjobqueue 映射中被定义为对象，而在其他类型里已是普通字段。Logstash 不断重试这些失败日志，无暇继续消费队列，MediaWiki 日志也随之受阻。Kafka 积压稳步升至 1800 万条以上，直到上线配置丢弃 changeprop 和 cpjobqueue 的全部日志才缓解[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)。

![反复重试被拒日志，积压超过 1800 万条](assets/13-message-consumer-rebalance/fig-09.svg)

时间线（UTC）[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)：12:27 之前故障开始；约 13:00 确认日志堆积在 Kafka、没有被 Logstash 消费；约 19:20 决定丢弃 cpjobqueue 和 changeprop 的日志；19:37 丢弃坏日志的配置生效；7 月 16 日约 00:00 Logstash 消费完积压，故障结束。

复盘的检测部分写的是「六小时后由人发现，没有自动告警」。做得不好的一节补充，两位志愿部署者都在 IRC 运维频道报告过该问题，但无人意识到严重性，6 小时内没有任何处置[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)。结合时间线里约 13:00 的记录可知，有人较早看到了积压，但约六小时后才升级为事故处理（推断，依据是复盘两处表述）。影响方面，发现后部署被暂停，但此前已有几次部署在故障期执行。期间 MediaWiki 错误几乎不可见，多数日志延迟数小时，复盘认为除刻意丢弃的两类日志外无永久丢失[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)。复盘还提到一处侥幸：部署工具 Scap 平时按金丝雀服务器与 Logstash 检查结果决定是否中止部署，此次因 Logstash 为空，检查反而返回「All OK」[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)。

对照本篇机制：这些被拒日志属于处理期永远失败的记录，Elasticsearch 始终返回 400。Logstash 对它们无限重试，单个下游输出阻塞后把背压传遍整条流水线，Wikimedia 在任务 T223483 里确认了这一点[[27]](https://phabricator.wikimedia.org/T223483)。整改项包括按 Kafka 队列深度告警（T228145）以及为 Logstash 启用死信队列，但复盘紧接着注明 DLQ 在这次事故里帮不上忙，根治需统一日志格式（T234565）[[11]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)。DLQ 只能把异常载荷挪开，根因在上游格式；当时若有 DLQ，被挪走的会是两类日志的全部流量（推断，依据是被拒的是这两类日志整体）。

### 5.2 【公开事故】Wikimedia 2019-06-19：change-prop 忽略 400，任务 12 小时没有执行

这起事故是 5.1 的反面[[28]](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue)。Wikimedia 的 Kafka 任务队列把任务序列化成 JSON，经 EventBus 和 ChangeProp 投递到任务执行机上的内部端点执行。MediaWiki 1.34.0-wmf.10 从任务描述里去掉了 `page_title` 字段，团队事先已从任务 JSON schema 中移除了它，却忘了内部端点仍在校验该字段，缺失即返回 400。校验位于代码路径很靠前的位置，未留日志，而 change-prop 忽略了 400，导致问题完全不可见[[28]](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue)。

影响是 group0 和 group1 两组 wiki 的任务 12 小时没有执行，像 `GlobalRename` 这样要遍历所有 wiki 的任务卡在了这两组上。监控、日志和图表都没有发现问题，是因为一个 `MassMessage` 任务卡住才被偶然发现[[28]](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue)。时间线[[28]](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue)：6 月 18 日 19:00–20:00 两组 wiki 部署 wmf.10；6 月 19 日 07:30 发现问题并建单，07:40 group1 回滚到 wmf.8，08:40 group0 回滚；6 月 24 日任务执行端的补丁上线。

整改项之一是 T229277「Change-Prop should report 400 errors from endpoints」。任务描述指出端点返回 400 多半意味着配置或传参错误，change-prop 应显式记录这类错误；对应修复提交标题为「Report 400 errors by default」[[29]](https://phabricator.wikimedia.org/T229277)。

对照本篇：这里消费端对永远失败记录的处理是「首次失败即丢弃」，分区未停，位点照常前进，Lag 指标一切正常，Burrow 一类按位点判断的规则也看不出异常。两起事故合看，有界重投后的记录必须落入带告警的 DLQ（推断，依据是两起复盘各自的检测缺口）。此次触发源于滚动发布期的任务格式变化，发送方与执行方 schema 不一致，同类兼容问题见 [RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md)。

### 5.3 【公开事件·审计报告】KAFKA-14024：3.2.0 协作式再均衡里的异步提交让消费者被踢出组

KAFKA-14024 是 Kafka 客户端 3.2.0 的一个 Blocker 级缺陷，2022-06-26 创建，2022-07-20 解决，修复版本为 3.2.1 和 3.3.0[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。

起因是另一个修复。KAFKA-13310 要解决的问题是 `poll(duration)` 可能在超过给定时长之后才返回：需要再均衡时，客户端会先同步提交当前位点，提交慢的话 poll 就超时。修复办法是把再均衡前（`onJoinPrepare`）的同步提交改成异步提交[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。

问题单描述的后果是：协作式再均衡下，由于异步提交来不及完成，每次 poll 都会发出新提交请求。已有消费者因此无法重新入组，最终在再均衡超时后被踢出组。问题单举例：组内原有消费者 A，B 加入后，再均衡结束时组里只剩 B[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。复现环境为单节点 3.2.0 集群与 3.2.0 客户端，主题 5 个分区：先启动协作式再均衡的 consumer1，再启动 consumer2，consumer1 在重新入组前长时间挂起，服务端日志显示其再均衡超时，随后以新 memberId 重入[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。根因在于协作式模式下异步提交未完成的标志始终为 false，客户端反复调用 `onJoinPrepare`；Eager 模式即使提交未完成也会吊销分区，因此不受影响[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。

修复过程中还发现了第二个缺陷：改成异步以后，失败重试发生在分区被吊销之后。即使重试成功，仍有部分分区位点未提交，再均衡后其他消费者会读到重叠记录[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。临时规避方案是把分配器换回 Eager 类，如 `StickyAssignor` 或 `RoundRobinAssignor`[[30]](https://issues.apache.org/jira/browse/KAFKA-14024)。

这起事件说明，1.4 节推荐的协作式再均衡在这个客户端版本上反而让成员被踢出组，协议选择必须和客户端版本绑定验证。客户端小版本升级后，应重点观察再均衡次数和位点提交失败率（推断，依据是该缺陷由一次 poll 超时修复引入）。按 1.1 节，再均衡超时等于 `max.poll.interval.ms`[[12]](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/63406974/KIP-62+Allow+consumer+to+send+heartbeats+from+a+background+thread)，默认配置下被卡住的成员约 300 s 后被移出（推断，问题单未写具体时长）。

### 5.4 【示意】下游从 50 ms 退化到 1.5 s：500 条一批的再均衡循环

以下为按机制构造的示意场景，数字为算例。一个订单事件消费服务有 12 个分区、12 个消费者实例，每实例单线程串行消费。配置均为 Kafka 4.4 默认值：`max.poll.records` 为 500，`max.poll.interval.ms` 为 300 s，关闭自动提交，每批处理完调用 `commitSync()`。每分区写入 10 msg/s，下游风控接口平时 50 ms 一次调用。

某天风控接口退化到每次 1.5 s。按 1.2 节，一批 500 条要 750 s。第 300 s 时第一个实例的 poll 计时器到期并离组再均衡。它处理完这一批后提交失败，重新 poll 入组时又触发再均衡。接手分区的实例从旧位点拉回同样 500 条，同样在第 300 s 离组。因为每分区每轮只处理 200 条且已提交位点原地踏步，Lag 按每分区每秒 10 条增长，下游风控接口则不断收到前 200 条的重复请求。

值班的处置顺序：

1. 确认日志有 `CommitFailedException`、没有 OOM 或重启，是 poll 间隔问题。
2. 止血：把 `max.poll.records` 调到 100，按 1.2 节一批 150 s，留了一半余量，循环停下，位点开始前进。
3. 算吞吐：串行上限 0.67 msg/s，分区写入 10 msg/s，积压仍以每秒 9.33 条增长，追不上。
4. 加并行：每个分区 15 个线程同时在忙，利用率目标 0.7 时配 22 个，用按键有序的并行消费（2.3 节）；并行度上不去就降级下游，或把慢请求转进重试主题（4.2 节）。
5. 下游恢复后，按 3.4 节的公式算追平时间，决定是否临时扩容消费者。

不建议直接把 `max.poll.interval.ms` 调到 1500 s，那样每次再均衡都可能等一个慢成员 25 min（1.1 节）。

## 第 6 章 · Runbook：消费端再均衡、提交位点与永远失败记录隔离

- [ ] **确认再均衡是否在循环**：`grep -cE 'CommitFailedException|LeaveGroup|Revoke' consumer.log`；10 min 内同一消费组再均衡超过 3 次（示意阈值）→ 按第 1 章算一批的处理时间，先调小 `max.poll.records` 止血。
- [ ] **算一批的处理时间**：从 trace 或指标取单条处理耗时均值 $`\bar{t}`$，填进 `python3 calc/13.py` 的 `poll_budget()`。若 $`n \times \bar{t}`$ 超过 `max.poll.interval.ms` 的 50%（示意阈值）→ 调小 `max.poll.records` 到 $`n_{\text{safe}}`$，或把处理移出 poll 线程。
- [ ] **核对超时配置**：打印消费者生效配置，核对 `session.timeout.ms`、`heartbeat.interval.ms`、`max.poll.interval.ms` 与 `group.protocol`。若 `heartbeat.interval.ms` 大于会话超时的 1/3，或 `max.poll.interval.ms` 被调到 20 min 以上（示意阈值）→ 回到默认值附近，改用小批次和并行处理。
- [ ] **看分配协议**：查 `partition.assignment.strategy` 与 `group.protocol`。若仍以 `RangeAssignor` 为首选且再均衡停摆明显 → 去掉 `RangeAssignor` 滚动重启切到协作式，或评估 `group.protocol=consumer`；滚动发布频繁则配 `group.instance.id`。
- [ ] **按分区看 Lag 和位点是否前进**：运行 `kafka-consumer-groups.sh --bootstrap-server <broker> --describe --group <group>`，间隔 5 min 跑两次。若某分区 CURRENT-OFFSET 不变而 LOG-END-OFFSET 增长 → 按永远失败记录或可提交位点被钉住处理，查该位点消费日志。
- [ ] **定位永远失败的记录**：在消费日志里找同一分区、同一位点反复出现的异常；同一位点失败超过 3 次（示意阈值）→ 取出原始字节写入 DLQ，对该分区 `seek()` 到位点加一，或用错误处理器的恢复器跳过。
- [ ] **反序列化异常**：日志中反复出现 `RecordDeserializationException` 或 `SerializationException` → 客户端低于 3.0.0 时先升级以拿到分区和位点。3.8.0 起异常自带原始记录可直接写 DLQ；框架内改用 `ErrorHandlingDeserializer`。
- [ ] **检查重试上限**：查错误处理器的 `BackOff` 配置与重试主题的级数；出现 `UNLIMITED_ATTEMPTS`、无上限的重试循环，或 Kafka Connect 为 `errors.tolerance = none` 且无人值守 → 改为有界重试 + 死信主题。
- [ ] **检查提交方式**：查 `enable.auto.commit`；为 true 且记录被交给线程池或异步队列处理 → 改为手动提交，或者保证每次 poll 前队列已处理完；崩溃后可能丢失的条数约等于队列长度。
- [ ] **估算内存退避和重试主题容量**：用 `inmem_retry_buffer()` 和 `retry_topic_disk()` 代入本服务速率、消息大小与下游最长停机时间。全失败时内存队列超过容器内存限额 25%（示意阈值）→ 改用重试主题；重试主题按副本数算出的写入量超保留空间 50%（示意阈值）→ 调保留时间或分级延迟。
- [ ] **DLQ 告警**：DLQ 主题的写入速率、积压条数与最老消息年龄；DLQ 每分钟写入超过 0（示意阈值，按业务调整）或最老消息超过 24 h → 告警并指派负责人，修复后从第一级重试主题重新投递。
- [ ] **存活探针**：确认存活探针看的是已提交位点是否前进；只检查 Broker 连接 → 改为按分区比较两次检查之间的已提交位点，同时排除已提交位点等于日志末端位点的空闲分区。

## 延伸阅读

- 本书上一篇：[RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md)，解析期的 CPU 耗尽也是一类处理期异常载荷。
- 本书下一篇：[RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md)，至少一次投递之后的幂等键与租约。
- 本书：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)，消费线程和处理线程池之间的有界队列。
- 本书：[RT-16｜异步与工作流｜滚动发布期的协议与 Schema 演进：前向/后向兼容破坏、灰度混跑反序列化故障与双写切换](./16-schema-api-version-compatibility.md)，反序列化异常载荷最常见的来源。
- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，停机时排空处理队列再提交位点。
- [DATA-16｜缓存与流存储｜分布式消息与流存储：Kafka ISR 水位与 Unclean 选主、页缓存污染、Rebalance 风暴与积压追赶](https://zyaochen.github.io/sre-data/16-kafka-pulsar-log-stream/)：Broker 侧的副本、积压追赶，以及 Cloudflare 与 Uber 的完整案例。
- [DATA-09｜共识与协调｜跨服务数据一致性：2PC 阻塞窗口、Transactional Outbox、Saga 补偿、幂等键与实时对账](https://zyaochen.github.io/sre-data/09-2pc-saga-outbox/)：幂等键与 Outbox。
- [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)：重试对恢复中下游的放大。
- [OBS-03｜信号与采集｜采集网关流水线与背压控制：OTel Collector 批处理、memory_limiter 防 OOM、本地磁盘队列与一致性路由](https://zyaochen.github.io/sre-observability/03-collector-pipeline-backpressure/)：日志与遥测流水线的背压，与 5.1 节同类。

## 参考文献

[1] Apache Kafka. Consumer Configs, Apache Kafka 4.4 Documentation (2026) [https://kafka.apache.org/44/configuration/consumer-configs/](https://kafka.apache.org/44/configuration/consumer-configs/)

[2] Apache Kafka. KafkaConsumer, kafka-clients 4.4 Javadoc (2026) [https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html](https://kafka.apache.org/44/javadoc/org/apache/kafka/clients/consumer/KafkaConsumer.html)

[3] Confluent. Confluent Parallel Consumer README (2026) [https://github.com/confluentinc/parallel-consumer](https://github.com/confluentinc/parallel-consumer)

[4] Apache Kafka JIRA. KAFKA-4740: Using new consumer API with a Deserializer that throws SerializationException can lead to infinite loop (2017) [https://issues.apache.org/jira/browse/KAFKA-4740](https://issues.apache.org/jira/browse/KAFKA-4740)

[5] Spring. Handling Exceptions, Spring for Apache Kafka Reference (2026) [https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html](https://docs.spring.io/spring-kafka/reference/kafka/annotation-error-handling.html)

[6] Ning Xia. Building Reliable Reprocessing and Dead Letter Queues with Apache Kafka, Uber Engineering Blog (2018) [https://www.uber.com/blog/reliable-reprocessing/](https://www.uber.com/blog/reliable-reprocessing/)

[7] Amazon Web Services. Using dead-letter queues in Amazon SQS, Amazon SQS Developer Guide (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)

[8] Google Cloud. Dead-letter topics, Pub/Sub Documentation (2026) [https://cloud.google.com/pubsub/docs/handling-failures](https://cloud.google.com/pubsub/docs/handling-failures)

[9] RabbitMQ. Quorum Queues, RabbitMQ Documentation (2026) [https://www.rabbitmq.com/docs/quorum-queues](https://www.rabbitmq.com/docs/quorum-queues)

[10] Apache Kafka. Group Configs, Apache Kafka 4.4 Documentation (2026) [https://kafka.apache.org/44/configuration/group-configs/](https://kafka.apache.org/44/configuration/group-configs/)

[11] Wikimedia Foundation. Incidents/2019-07-15 logstash, Wikitech (2019) [https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)

[12] Jason Gustafson. KIP-62: Allow consumer to send heartbeats from a background thread (2016) [https://cwiki.apache.org/confluence/spaces/KAFKA/pages/63406974/KIP-62+Allow+consumer+to+send+heartbeats+from+a+background+thread](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/63406974/KIP-62+Allow+consumer+to+send+heartbeats+from+a+background+thread)

[13] Jason Gustafson. KIP-735: Increase default consumer session timeout (2021) [https://cwiki.apache.org/confluence/display/KAFKA/KIP-735%3A+Increase+default+consumer+session+timeout](https://cwiki.apache.org/confluence/display/KAFKA/KIP-735%3A+Increase+default+consumer+session+timeout)

[14] Apache Kafka JIRA. KAFKA-12874: Increase default consumer session timeout to 45s (KIP-735) (2021) [https://issues.apache.org/jira/browse/KAFKA-12874](https://issues.apache.org/jira/browse/KAFKA-12874)

[15] Boyang Chen. KIP-429: Kafka Consumer Incremental Rebalance Protocol (2019) [https://cwiki.apache.org/confluence/spaces/KAFKA/pages/103090108/KIP-429+Kafka+Consumer+Incremental+Rebalance+Protocol](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/103090108/KIP-429+Kafka+Consumer+Incremental+Rebalance+Protocol)

[16] Boyang Chen. KIP-345: Introduce static membership protocol to reduce consumer rebalances (2019) [https://cwiki.apache.org/confluence/spaces/KAFKA/pages/87300241/KIP-345+Introduce+static+membership+protocol+to+reduce+consumer+rebalances](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/87300241/KIP-345+Introduce+static+membership+protocol+to+reduce+consumer+rebalances)

[17] David Jacot et al.. KIP-848: The Next Generation of the Consumer Rebalance Protocol (2026) [https://cwiki.apache.org/confluence/spaces/KAFKA/pages/217387038/KIP-848+The+Next+Generation+of+the+Consumer+Rebalance+Protocol](https://cwiki.apache.org/confluence/spaces/KAFKA/pages/217387038/KIP-848+The+Next+Generation+of+the+Consumer+Rebalance+Protocol)

[18] Apache Kafka. Upgrading, Apache Kafka 4.4 Documentation (2026) [https://kafka.apache.org/44/getting-started/upgrade/](https://kafka.apache.org/44/getting-started/upgrade/)

[19] Tim van Baarsen. Spring Kafka Beyond the Basics - How to Handle Failed Kafka Consumers, Confluent Blog (2020) [https://www.confluent.io/blog/spring-kafka-can-your-kafka-consumers-handle-a-poison-pill/](https://www.confluent.io/blog/spring-kafka-can-your-kafka-consumers-handle-a-poison-pill/)

[20] Apache Kafka JIRA. KAFKA-12906: Consumer should include partition and offset number in deserialization exception (2021) [https://issues.apache.org/jira/browse/KAFKA-12906](https://issues.apache.org/jira/browse/KAFKA-12906)

[21] Apache Kafka JIRA. KAFKA-16507: Add raw record into RecordDeserialisationException (2024) [https://issues.apache.org/jira/browse/KAFKA-16507](https://issues.apache.org/jira/browse/KAFKA-16507)

[22] Robin Moffatt. Kafka Connect Deep Dive – Error Handling and Dead Letter Queues, Confluent Blog (2019) [https://www.confluent.io/blog/kafka-connect-deep-dive-error-handling-dead-letter-queues/](https://www.confluent.io/blog/kafka-connect-deep-dive-error-handling-dead-letter-queues/)

[23] Andrew Schofield. KIP-932: Queues for Kafka (2026) [https://cwiki.apache.org/confluence/display/KAFKA/KIP-932%3A+Queues+for+Kafka](https://cwiki.apache.org/confluence/display/KAFKA/KIP-932%3A+Queues+for+Kafka)

[24] Apache Kafka. Basic Kafka Operations, Apache Kafka 4.4 Documentation (2026) [https://kafka.apache.org/44/operations/basic-kafka-operations/](https://kafka.apache.org/44/operations/basic-kafka-operations/)

[25] LinkedIn. Consumer Lag Evaluation Rules, Burrow Wiki (2026) [https://github.com/linkedin/Burrow/wiki/Consumer-Lag-Evaluation-Rules](https://github.com/linkedin/Burrow/wiki/Consumer-Lag-Evaluation-Rules)

[26] Chris Shepherd, Andrea Medda. Intelligent, automatic restarts for unhealthy Kafka consumers, Cloudflare Blog (2023) [https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/](https://blog.cloudflare.com/intelligent-automatic-restarts-for-unhealthy-kafka-consumers/)

[27] Wikimedia Phabricator. T223483: Logstash stops processing messages if a single output becomes blocked (2019) [https://phabricator.wikimedia.org/T223483](https://phabricator.wikimedia.org/T223483)

[28] Wikimedia Foundation. Incidents/2019-06-19 JobQueue, Wikitech (2019) [https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue)

[29] Wikimedia Phabricator. T229277: Change-Prop should report 400 errors from endpoints (2019) [https://phabricator.wikimedia.org/T229277](https://phabricator.wikimedia.org/T229277)

[30] Apache Kafka JIRA. KAFKA-14024: Consumer stuck during cooperative rebalance for Commit offset in onJoinPrepare (2022) [https://issues.apache.org/jira/browse/KAFKA-14024](https://issues.apache.org/jira/browse/KAFKA-14024)

---

上一篇：[RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制](./12-regex-parsers-cpu-dos.md) · [目录](./README.md) · 下一篇：[RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴](./14-job-queues-cron-idempotency.md)
