# RT-14｜异步与工作流｜异步任务队列、分布式定时与幂等工程：租约续期、重入防抖与惊群定时风暴

> 后台任务队列只承诺至少一次投递，重复执行主要出在三个环节：租约短于执行时间尾部、整点定时集中触发拖慢下游，以及外部调用超时后结果未知又被重试。对应的防线是按分位数设租约并做心跳续期、按租户 ID 确定性散列触发时间、用幂等键加唯一约束挡住二次副作用，结果未知的分支交给对账收口。

## 核心结论

- **主流任务队列都只保证至少一次**：SQS 可见性超时默认 30 s、最长 12 h，文档明确指出在超时内也不绝对保证消息只投递一次[[1]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html)。Celery 用 Redis 做 Broker 时可见性超时默认 1 h[[7]](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)；BullMQ 锁默认 30 s、每 15 s 续期一次[[13]](https://docs.bullmq.io/api/interfaces/v5.WorkerOptions.html)；Sidekiq 直接说明任务至少执行一次，不保证恰好一次[[9]](https://github.com/sidekiq/sidekiq/wiki/Best-Practices)。
- **租约设在 P90，只有 10% 的任务被重投，Worker 时间却多出 79%**：执行时间取中位数 20 s 的长尾分布（示意），租约等于 P90（72.0 s）且不续期时，每 100 个任务多跑 14.1 次。超过 P90 的 10% 任务占了总工时的 38.9%，重复执行全落在最贵的任务上。同样 50 个/s 的到达率，忙碌 Worker 从 1649 个涨到 2946 个（`python3 calc/14.py`）。
- **整点惊群的峰值是散列窗口均值的 300 倍**：10 万个租户任务在 1 s 内触发，启动速率为 100,000 /s；按租户 ID 的 SHA-256 散列到 300 s 后，均值 333.3 /s、实测最大秒 386 个，峰值比 259 倍。Jenkins 文档指出十几个 `0 0 * * *` 任务会在午夜造成大尖峰[[16]](https://www.jenkins.io/doc/book/pipeline/syntax/)，GitHub Actions 也把每小时开头列为定时工作流高负载时段[[21]](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)。
- **幂等处理分四步**：调用方生成幂等键，IETF 草案推荐用 UUID[[22]](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)；服务端用唯一约束原子抢占[[25]](https://www.postgresql.org/docs/current/sql-insert.html)。处理中的键须带过期时间，同键并发返回 409、参数不同返回 422[[22]](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)；外部调用超时结果未知时先查下游，再决定重发还是补偿[[28]](https://stripe.com/blog/idempotency)。
- **幂等表的保留期要盖住最长的重投窗口**：5,000 TPS、保留 7 天、每行 200 B 对应 30.24 亿行、604.8 GB 数据，唯一索引约 121.0 GB（示意）。Sidekiq 默认 25 次重试约 20 天[[11]](https://github.com/sidekiq/sidekiq/wiki/Error-Handling)，按公式算出的期望值是 20.4 d，比 7 天保留期多出 13.4 d，第 8 天起的重试将查不到幂等记录。

本篇落在全书「执行与幂等」维度上。这个维度在 [RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md) 首次展开，关注如何防止至少一次投递演变为重复副作用，核心度量是幂等键、租约超时、DLQ 积压和排空窗口。RT-13 讨论消费端的位点提交与异常载荷隔离；本篇下探一层，讨论任务被领走后的租约、定时触发分布以及幂等键全生命周期。跨服务事务（2PC、Saga、Outbox）与 HTTP 写接口的五分支幂等状态机见 [DATA-09｜共识与协调｜跨服务数据一致性：2PC 阻塞窗口、Transactional Outbox、Saga 补偿、幂等键与实时对账](https://zyaochen.github.io/sre-data/09-2pc-saga-outbox/)，本篇只写应用进程内的任务队列、定时调度与幂等键工程。

下图把三处重复来源画在一条链路上：定时器把 10 万租户的任务在同一秒放进队列，Worker 领取后租约到期、同一任务被第二个 Worker 领走，两个副本都去调用外部接口。

![重复副作用出在触发、租约和外部调用三处](assets/14-job-queues-cron-idempotency/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 同一任务为什么被执行了两次，租约该设多长 | 可见性超时与执行时间分位数；过期接收句柄；ETA 越过租约 | `ApproximateReceiveCount`、任务耗时直方图、`python3 calc/14.py` |
| 第 2 章 | 开了心跳为什么还会被接走 | 续期间隔、停顿预算、Fencing Token | GC 日志、Event Loop Lag、BullMQ stalled 事件 |
| 第 3 章 | 为什么一到 00:00 下游就过载 | 惊群峰值与散列窗口；确定性抖动 | Jenkins `H`、systemd `FixedRandomDelay=`、按秒聚合的启动数 |
| 第 4 章 | 幂等键怎样生成、抢占、过期和对账，表要多大 | 唯一约束、处理中租约、结果未知分支、保留期 | `INSERT ... ON CONFLICT`、对账任务、`python3 calc/14.py` |
| 第 5 章 | 公开事故里重复和停摆是怎样发生的 | 确认失败加重试、Redis 内存打满、整点排队 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 12 条检查项与阈值 | 命令清单 |

## 第 1 章 · 租约短于执行时间，同一任务会被两个 Worker 同时执行

任务队列里的「正在执行」状态是一个带期限的承诺。Worker 领走任务时，队列只记住「这条消息在 T 秒内对别人不可见」，并不知道 Worker 是否还活着、做到了哪一步。期限一到，队列把消息重新交给下一个来拉取的 Worker，原来的 Worker 往往还在跑。

### 1.1 四种队列的租约：名字不同，机制相同

本篇把这段期限统称为租约（lease）。各家叫法和默认值如下：

- **Amazon SQS**：叫可见性超时，队列默认 30 s，单条消息可以用 `ChangeMessageVisibility` 改到 0 s 到 12 h 之间[[2]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ChangeMessageVisibility.html)。可见性超时从消息投递给消费者的那一刻开始计时；执行时间不确定时，官方指南建议实现心跳，周期性地延长可见性超时[[1]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html)。标准队列的至少一次投递页面给出的要求是把应用设计成幂等的，同一条消息处理多次不产生不良影响[[4]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues-at-least-once-delivery.html)。
- **Celery + Redis**：可见性超时默认 1 h，通过 `broker_transport_options` 设置。多个应用共用同一 Broker 且设置不同时，生效的是最短的那个[[7]](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)。Celery 默认在任务开始前确认消息；打开 `acks_late` 改为执行完才确认后，Worker 中途崩溃会导致任务被重复执行，因此文档要求任务幂等[[8]](https://docs.celeryq.dev/en/stable/userguide/tasks.html)。
- **BullMQ**：叫锁，`lockDuration` 默认 30000 ms，`lockRenewTime` 默认取它的一半，`stalledInterval` 默认 30000 ms，`maxStalledCount` 默认 1，超过后任务进入 failed[[13]](https://docs.bullmq.io/api/interfaces/v5.WorkerOptions.html)。锁没有续上的任务被判为 stalled，移回等待状态，由其他 Worker 再处理一次[[12]](https://docs.bullmq.io/guide/workers/stalled-jobs)。
- **Sidekiq 开源版**：没有租约。它用 `BRPOP` 从 Redis 取走任务，进程崩溃时任务永久丢失。重启时虽会尝试把未完成任务推回 Redis，但网络故障仍可能导致推回失败。Sidekiq Pro 的 super_fetch 改用 `LMOVE` 取任务，让任务始终留在 Redis 中[[10]](https://github.com/sidekiq/sidekiq/wiki/Reliability)。其最佳实践第二条同样要求任务幂等且事务化[[9]](https://github.com/sidekiq/sidekiq/wiki/Best-Practices)。

下图把四种队列的默认值和续期方式放在一起。

![四种队列的租约默认值从 30 s 到 1 h 不等](assets/14-job-queues-cron-idempotency/fig-02.svg)

没有租约的队列在崩溃时丢任务，有租约的队列在租约过期时重复执行任务。两种失败只能二选一，所以任务本身要能承受重复，这也是四家文档的共同要求。

### 1.2 预算式：租约对着执行时间的尾部定

记单个任务的执行时间为 $`D`$，租约为 $`T_{\text{lease}}`$。不续期时，一个任务被第二个 Worker 领走的概率就是执行时间超过租约的概率：

$$
P_{\text{redeliver}} = P(D > T_{\text{lease}})
$$

这里的 $`D`$ 是单个任务的墙钟执行时间，口径按分位数说（P50、P90、P99），均值单独写明。租约对着中位数定，一半任务会越过它；对着 P90 定，10% 的任务会越过它。

下图是越过租约时的时序：W1 领取后拿到句柄 h1，租约到期，W2 领取同一条消息拿到 h2，两个副本同时调用外部接口；W1 跑完用 h1 删除，请求返回成功，消息却可能没删掉。

![租约到期后两个 Worker 同时执行同一任务](assets/14-job-queues-cron-idempotency/fig-03.svg)

任务的耗时多半由输入决定（导出的数据量、要通知的人数），同一个任务被重投后再跑一遍，耗时还是 $`D`$，第二个副本同样会越过租约。于是执行次数与 Worker 时间倍数是

$$
N = \left\lceil D / T_{\text{lease}} \right\rceil,\qquad
E[N] = \sum_{k \ge 0} P(D > k\,T_{\text{lease}}),\qquad
\text{Worker 时间倍数} = \frac{E[D \cdot N]}{E[D]}
$$

这个模型是乐观的：它假设第一个跑完的副本能成功删除消息，之后不再投递。1.4 节说明这个假设在 SQS 上不一定成立。

### 1.3 算例：租约设在 P90 时的重复执行与并发放大

执行时间取对数正态分布，中位数 20 s，$`\sigma = 1.0`$（示意，代表「大多数任务十几秒、少数大租户几分钟」的长尾）。这组参数下 P90 为 72.0 s，P99 为 204.8 s，均值为 33.0 s。到达率取 50 个/s（示意），按 Little 定律，不重复时平均有 1649 个 Worker 在忙。`redelivery_amplification()` 对四种租约算出：

| 租约 | 被重投的比例 | 每任务执行次数 | 每 100 个任务多执行 | Worker 时间倍数 | 忙碌 Worker（50 个/s） |
|---|---|---|---|---|---|
| P50（20 s） | 50.0% | 2.17 | 117.0 次 | 4.98 | 8210 |
| 30 s（SQS 默认） | 34.3% | 1.65 | 65.4 次 | 3.49 | 5751 |
| P90（72.0 s） | 10.0% | 1.14 | 14.1 次 | 1.79 | 2946 |
| P99（204.8 s） | 1.0% | 1.01 | 1.2 次 | 1.13 | 1862 |

两列放大倍数差得很远。租约等于 P90 时，执行次数只多了 14%，Worker 时间却多了 79%，因为重复执行全落在最长的那 10% 任务上。在这组参数里，超过 P90 的任务占了总工时的 38.9%；超过 2 × P90 的占 2.4%，会被领走第三次；超过 3 × P90 的占 0.87%，会被领走第四次。只看任务数重复率（10%）的监控会低估真实资源消耗。

![租约设在 P90，Worker 时间多出 79%](assets/14-job-queues-cron-idempotency/fig-04.svg)

并发放大还会反过来拉长执行时间。Worker 池按无重复时的 1649 留余量配置时，2946 的并发需求会让任务排队。排队本身不消耗 SQS 可见性超时（计时从投递开始），但重复副本会同时冲击同一个下游，下游变慢后 $`D`$ 整体右移，越过租约的比例继续上升（推断，依据是上述预算式）。这是一个正反馈，[CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/) 讲了这类回路为什么在触发因素消失后还能自我维持。

SQS 默认的 30 s 落在中位数 20 s 和 P90 之间，34.3% 的任务会被重投。把租约直接改到 P99 的 204.8 s，Worker 时间倍数降到 1.13，但 Worker 真崩溃时，任务要等 204.8 s 才会被别人接手。Celery 文档对调大可见性超时给过同样的提醒：Worker 正常关闭时会重新投递消息，调长可见性超时只会推迟断电或强杀 Worker 后丢失任务的重新投递[[7]](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)。短租约加心跳续期（第 2 章）可以同时满足两头。

### 1.4 过期句柄与 ETA：两种让任务转圈的配置

SQS 每次接收都返回一个新的接收句柄（ReceiptHandle），删除消息要用最近一次接收拿到的句柄；用旧句柄删除，请求会返回成功，但消息可能并未删除[[3]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_DeleteMessage.html)。

如果每个副本都比租约跑得久，每个副本完成时手里的句柄都已经过期。最坏情况下消息一直删不掉，每过一个租约就被接收一次，直到接收次数达到重驱策略的 `maxReceiveCount`，被移入死信队列[[5]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)。`maxReceiveCount` 取 5（示意）时，`worst_case_receive_loop()` 的结果是任务成功执行了 5 次，最后还躺在死信队列里，值班人员容易把它当成失败任务再次重放。要识别这种情况，可在接收时请求 `ApproximateReceiveCount` 属性，它记录消息被接收但未被删除的次数[[6]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html)。一旦业务日志中同一消息出现「执行成功」且接收次数大于 1，问题就在租约，与任务逻辑无关。

Celery 的 ETA 与 countdown 任务是另一种转圈。Worker 提前拿到这类任务后不确认，等到点再执行；Celery 文档说明，ETA、countdown 或重试延迟超过可见性超时的任务会被再次投递并执行，一次又一次地循环[[7]](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)。默认 1 h 的可见性超时下，`countdown=7200` 的任务在到点前就已经被重新投递。文档给的缓解是把可见性超时调到最长 ETA 以上，同时提醒 Broker 不是数据库，更远的调度用数据库支持的周期任务更合适[[7]](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)。延迟一小时以上的调度交给定时器，到点再入队。

## 第 2 章 · 心跳续期把租约变成按进度延长，代价是停顿预算

短租约加心跳续期，把「任务要跑多久」和「崩溃多久后被发现」两个量分开：租约只需要盖住两次续期之间的间隔，任务本身可以跑任意长。剩下的风险是 Worker 在两次续期之间停住了。

### 2.1 续期怎么做：SQS 与 BullMQ

SQS 的续期是 Worker 自己调 `ChangeMessageVisibility`。新的超时从发出这次调用的时刻开始计时；改过的值不会保存在这条消息上，消息没删、下次再被接收时，超时恢复为队列的原始值[[2]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ChangeMessageVisibility.html)。续期有上限：从第一次接收算起最多 12 h，延长超时不会重置这 12 h[[1]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html)。超过 12 h 的任务需要拆分，或者改成「领取后写入数据库状态表、立刻删除消息」的模式，由状态表承担租约（见 2.4 节）。

BullMQ 的续期由 Worker 内部的定时器完成，每隔 `lockRenewTime`（默认 15 s）续一次 30 s 的锁[[13]](https://docs.bullmq.io/api/interfaces/v5.WorkerOptions.html)。它跑在 Node.js 的事件循环上，任务代码里长时间占用 CPU 的同步计算会把续期一起卡住。BullMQ 文档把这一点列为任务被判 stalled 的原因，要求处理函数经常把控制权交还事件循环[[12]](https://docs.bullmq.io/guide/workers/stalled-jobs)；CPU 密集的段落可以放进独立进程（BullMQ 的 sandboxed processor），让续期定时器不受影响。

### 2.2 停顿预算：GC、同步计算与事件循环阻塞

续期间隔为 $`T_{\text{renew}}`$ 时，最坏情况是停顿恰好从「该续期的那一刻」开始，此时上一次续期已经过去 $`T_{\text{renew}}`$，租约只剩 $`T_{\text{lease}} - T_{\text{renew}}`$：

$$
T_{\text{stall}} < T_{\text{lease}} - T_{\text{renew}}
$$

`lease_pause_budget()` 代入 BullMQ 默认值，30 s 的锁、15 s 续一次，能扛住的停顿只有 15 s。SQS 可见性超时 30 s、每 10 s 心跳一次（示意）时，预算是 20 s。

下图从 0 s 刚续期开始：15 s 该续期时，事件循环正被一段 18 s 同步计算（示意）占住，续期未能执行；30 s 时锁到期，任务到 33 s 才回到事件循环。stalled 检查每 30 s 跑一次，按 `lockDuration` 与 `stalledInterval` 默认值推算，从最后一次续期到任务移回等待最长约 60 s（推断，`stalled_detection_worst()`）。原来的 Worker 恢复后会继续执行，新 Worker 也已开始执行同一任务。

![续期间隔取租约一半，能扛的停顿只有 15 s](assets/14-job-queues-cron-idempotency/fig-05.svg)

能造成十几秒停顿的来源不止 CPU 计算。Kleppmann 在讨论分布式锁时指出，GC 停顿超过租约期限而客户端没有察觉时，会做出不安全的修改；他还列举了缺页、读 EBS 时变成的同步网络请求等让进程停住的原因[[14]](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html)。JVM 的停顿预算见 [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，事件循环阻塞的度量见 [RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)。落到配置上，续期线程与业务线程分开，GC 最大停顿和 Event Loop Lag 的 P99.9 都代入上面的不等式检查。

### 2.3 续期挡不住的僵尸副本：Fencing Token

续期只能降低租约过期的概率，Worker 停住期间租约照样会过期。停住的 Worker 醒来后并不知道自己已经失去租约，接着把结果写回去，就和新 Worker 的写入冲突。Kleppmann 给的修法是 fencing token：锁服务每次授予锁时发一个单调递增的编号，每个写请求都带上它，存储服务拒绝编号比已见过的更小的写入[[14]](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html)。时钟、租约与 fencing 的完整讨论在 [DATA-07｜共识与协调｜物理时钟、租约与脑裂防护：NTP/PTP 跃变、GC 停顿越界、Fencing Token 与 TrueTime 误差界](https://zyaochen.github.io/sre-data/07-clock-lease-fencing/)。

落到任务队列上，编号可以就是「第几次领取」。每次领取时把任务行的 `attempt` 加一并返回，Worker 写结果时带上它：

```sql
UPDATE jobs
   SET status = 'done', result = $1
 WHERE job_id = $2 AND attempt = $3;   -- 0 rows updated => lease was lost, discard result
```

更新行数为 0 说明租约已经被别人拿走，这个副本的结果直接丢弃。这一步只保护写回任务表；任务中途调用的外部系统不认识这个编号，要靠第 4 章的幂等键。

### 2.4 把数据库当队列：行锁就是租约

不少团队用 PostgreSQL 表当任务队列，多个 Worker 用 `SELECT ... FOR UPDATE SKIP LOCKED` 领任务。PostgreSQL 文档说明，跳过已加锁的行会得到不一致的数据视图，不适合通用场景，但可以用于多个消费者访问队列型表时避免锁争用[[15]](https://www.postgresql.org/docs/current/sql-select.html)。

这种做法有两种租约形态。一种是行锁随事务存在：Worker 在事务里执行整个任务，任务跑多久就占一条数据库连接多久，并发数受连接池上限约束；连接池容量算术见 [DATA-04｜存储引擎｜连接池、执行计划与雪崩保护：Little 定律算池容量、统计失真、计划跳变与 SQL 熔断](https://zyaochen.github.io/sre-data/04-pool-slowquery-overload/)。另一种是领取事务只把状态改为 running、写入 `locked_until` 和 `attempt` 后即提交，租约成为显式列：续期即更新 `locked_until`，过期回收由周期任务扫描 `locked_until < now()` 的行完成。后一种与 SQS 模型一致，第 1 章的预算式与第 2 章的停顿预算原样适用，`attempt` 同时充当 2.3 节的 fencing 编号。

## 第 3 章 · 整点惊群：同一秒触发 10 万个任务，峰值是散列到 300 s 的 300 倍

定时任务的总量通常不大，问题出在时间分布上。按天、按分钟聚合的监控看不到它，按秒看才会发现所有任务挤在 00:00:00 后的头几秒。

### 3.1 为什么都挤在整点

crontab 表达式最自然的写法是 `0 0 * * *`。Jenkins 的 Pipeline 文档专门提醒：十几个日任务都用 `0 0 * * *`，会在午夜造成一个大尖峰[[16]](https://www.jenkins.io/doc/book/pipeline/syntax/)。Brooker 在 Amazon Builders' Library 的文章里把范围扩大到所有定时器和周期任务，主张给它们都加抖动；他描述的尖峰出现在一分钟的头几秒，日任务则出现在午夜后的头几秒[[17]](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)。多租户系统里，「每个租户每天生成一次报表」「每天 00:00 结算」这类需求，最直接的实现就是一个循环在整点把所有租户的任务一次性入队。

### 3.2 算例：100,000 /s 与 333.3 /s

`cron_herd_peak()` 按 10 万个租户任务计算。全部在 1 s 内触发时，启动速率是 100,000 /s；均匀散列到 300 s 时是 333.3 /s，两者相差 300 倍。每个任务耗时 2 s（示意）时，按 Little 定律，整点触发要让所有任务不排队，需要 100,000 个并发槽位；散列到 300 s 只需要约 667 个。现实中没有人会配 10 万个 Worker，于是任务在队列里排队，从入队开始计时的超时（任务级 deadline、HTTP 调用的总超时）集中触发，执行时间被拉长后又回到第 1 章的租约问题。

散列的实际效果要用真实的哈希算。`hash_bucket_counts()` 用 `SHA-256(tenant_id) mod 300` 给 `tenant-000000` 到 `tenant-099999` 这 10 万个合成 ID 分配偏移秒，结果每秒最少 283 个、最多 386 个，均值 333.3 个。最大的一秒比均值高 16%，所以峰值比是 100,000 ÷ 386 ≈ 259 倍。300 倍是理想均匀分布的上限，容量规划按 386 /s 留余量。

![10 万任务散列到 300 s，峰值降到 1/259](assets/14-job-queues-cron-idempotency/fig-06.svg)

### 3.3 确定性散列：同一任务每天落在同一秒

加抖动有两种做法：每次触发时随机取一个偏移，或者按任务名、主机名算一个固定偏移。两者削峰的效果一样，区别在可排查性。Brooker 写道，给定时工作加抖动时，Amazon 不在每台主机上随机选值，而是用一种在同一主机上每次都得到同一个数的方法，这样服务过载或出现竞态时，问题会按固定的模式出现[[17]](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)。确定性偏移还有一个运维上的好处：某个租户的报表「每天 00:03:17 开始」，用户和值班人员都可以预期；随机偏移下同一个任务两次运行的间隔会在 24 h 上下浮动。

现成工具里的抖动选项：

- **Jenkins**：表达式里写 `H`，例如 `H H * * *`；`H` 实际是任务名的哈希，不是随机函数，同一个项目的值保持稳定；可以限定范围，`H H(0-7) * * *` 表示午夜到 7:59 之间的某个时间[[16]](https://www.jenkins.io/doc/book/pipeline/syntax/)。
- **systemd timer**：`AccuracySec=` 默认 1min，用于在该范围内合并定时事件以减少唤醒。`RandomizedDelaySec=` 默认 0（229 版加入），用途相反，用来拉开定时事件以削减负载尖峰。打开 `FixedRandomDelay=`（247 版加入）后，延迟由 machine ID、管理器用户标识和 timer 单元名导出，每次触发偏移固定[[18]](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)。
- **EventBridge Scheduler**：设置灵活时间窗口，服务在窗口内调用目标，文档的例子是每小时运行的任务配 15 min 窗口，目标在预定时间后的 15 min 内被调用[[19]](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-flexible-time-windows.html)。
- **Kubernetes CronJob**：没有内置抖动，需要在容器入口按任务名或租户 ID 的哈希先等待。它的文档说明，CronJob 大约在每个调度时刻创建一个 Job，某些情况下可能创建两个，也可能一个都不创建，因此 Job 要设计成幂等的[[20]](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)。

![确定性散列让同一任务每天落在同一秒](assets/14-job-queues-cron-idempotency/fig-07.svg)

### 3.4 散列的代价与补跑惊群

散列窗口不是免费的。300 s 窗口意味着最后一个租户晚 299 s 才开始；如果业务要求所有租户在 00:10 前出结果，就要满足「窗口 + 执行时间的 P99 + 排队时间 < 600 s」。窗口取多大，由这条不等式和下游能承受的速率共同决定，386 /s 乘以每个任务对下游的调用次数，就是下游要准备的峰值。

调度器自身停机恢复后的补跑，是另一种惊群。Kubernetes CronJob 控制器每 10 s 检查一次，统计从上次调度到现在错过了几次。错过超过 100 次时记一条 `TooManyMissedTimes` 告警事件，只为最近一次创建 Job，更早的不再补跑；不设 `startingDeadlineSeconds` 时，错过的 Job 没有截止时间[[20]](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)。几千个 CronJob 在控制面恢复时同时各补跑一次，又会形成整点惊群。不需要补跑的任务应设 `startingDeadlineSeconds` 跳过过期调度；需要补跑的也在任务入口做散列。`concurrencyPolicy` 默认是 `Allow`，上一次未跑完时新任务照样启动[[20]](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)；长任务在惊群中变慢后会与下一次重叠，改成 `Forbid` 即可跳过重叠调度。

巡检集群内定时任务的整点扎堆情况以及队列租约属性，可直接执行：

```bash
# Audit CronJob schedules and concurrency policies across all namespaces
kubectl get cronjobs -A \
  -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,SCHED:.spec.schedule,POLICY:.spec.concurrencyPolicy'
# Inspect SQS VisibilityTimeout, RedrivePolicy, and in-flight lease count
aws sqs get-queue-attributes --queue-url <queue-url> \
  --attribute-names VisibilityTimeout RedrivePolicy ApproximateNumberOfMessagesNotVisible
```

## 第 4 章 · 幂等处理：客户端生成键、唯一约束抢占、处理中租约与对账

前三章的手段只能降低重复的概率。租约会过期，定时器会多触发一次，客户端超时后会重试，所以最后一道防线放在副作用发生的地方：同一个幂等键的副作用只发生一次。

### 4.1 键从哪来：由业务身份生成，不用消息 ID

幂等键由调用方生成，重试时复用同一个键。IETF 的 `Idempotency-Key` 头字段草案（-09，2026 年 11 月）推荐用 UUID 或类似的随机标识[[22]](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)。Stripe 建议用 V4 UUID，键长最多 255 个字符[[23]](https://docs.stripe.com/api/idempotent_requests)；EC2 的同类参数叫 `ClientToken`，Featonby 在 Builders' Library 中将其描述为调用方提供的唯一请求标识[[24]](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)。

任务队列里的键要从业务身份推导。消息 ID 只能识别「同一条消息被重投」，生产者超时重发、定时器多触发一次、人工从死信队列重放，都会生成新的消息 ID。几种常见任务的键：

- 定时任务：`(任务名, 租户 ID, 计划触发时间)`。Kubernetes 从 v1.32 起给 CronJob 创建的 Job 加上注解 `batch.kubernetes.io/cronjob-scheduled-timestamp`，值是原定的创建时间[[20]](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)，可以直接拿来当键的一部分，同一调度时刻多创建的 Job 得到同一个键。
- 由用户操作触发的任务：在用户请求入口生成 UUID，随任务一路透传，不在 Worker 里重新生成。
- 通知类任务：`(通知 ID, 收件人 ID)`，按收件人粒度去重，部分发送后重试时只补发没发出去的。

队列自带的去重只管入队。SQS FIFO 队列在 5 min 的去重窗口内拦住重复的 `SendMessage`[[27]](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/FIFO-queues-exactly-once-processing.html)。GitLab 的 Sidekiq 去重在队列里已有同参数且尚未开始的任务时丢弃新任务：默认策略 `until_executing` 在任务开始前释放锁，`until_executed` 在任务结束后才释放[[26]](https://docs.gitlab.com/development/sidekiq/idempotent_jobs/)。两者都挡不住已经开始执行后的重投，GitLab 文档同样先要求 Worker 本身幂等，再谈去重。

### 4.2 原子抢占与处理中租约

服务端拿到键后的第一步是原子地抢占它。PostgreSQL 的 `INSERT ... ON CONFLICT DO NOTHING` 在违反唯一约束时不插入，也不报错[[25]](https://www.postgresql.org/docs/current/sql-insert.html)，插入成功的那个副本才继续执行：

```sql
INSERT INTO idem_keys (key, fingerprint, status, locked_until, attempt)
VALUES ($1, $2, 'processing', now() + interval '60 seconds', 1)
ON CONFLICT (key) DO NOTHING
RETURNING key;            -- no row returned => someone else owns this key
```

没抢到的副本读出已有记录，按状态分支：已完成则返回存档结果；指纹（请求参数哈希）不同说明键被误用，IETF 草案建议返回 422；原请求仍在处理时返回 409；缺少必需键时返回 400[[22]](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)。Featonby 同样主张对「同键不同参」返回参数校验错误，因此需把首次请求参数与键一并落库[[24]](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)。Stripe v1 API 在端点开始执行后保存首次响应状态码与响应体，重试时原样返回（包括 500）。参数校验失败或与正在执行的同键请求冲突时不保存结果，允许重试[[23]](https://docs.stripe.com/api/idempotent_requests)。HTTP 写接口完整的五分支状态机见 DATA-09 的 4.2 节。

下图是一个键的四个状态与分支：抢占成功进入处理中，重复请求按状态返回结果、409 或 422，外部调用超时的那一支进入结果未知，由对账收口。

![幂等键四个状态，结果未知的一支交给对账](assets/14-job-queues-cron-idempotency/fig-08.svg)

`processing` 状态本身也需要租约。持有键的 Worker 崩溃后，键会永远停在 `processing`，后来的重试全部得到 409，任务再也不会完成。所以抢占时写入 `locked_until`，长任务周期性地延长它；后来者发现 `locked_until < now()` 时用条件更新接管，并把 `attempt` 加一，作为 2.3 节的 fencing 编号：

```sql
UPDATE idem_keys
   SET locked_until = now() + interval '60 seconds', attempt = attempt + 1
 WHERE key = $1 AND status = 'processing' AND locked_until < now()
RETURNING attempt;        -- one row => takeover succeeded with a new fencing number
```

接管之前要回答一个问题：上一个持有者有没有已经把副作用做出去了？这就是 4.3 节。

### 4.3 结果未知的外部副作用：先查，再决定重发还是补偿

Stripe 2017 年的博客把客户端与服务端之间的失败分成几种：连接在请求到达服务端之前断开；服务端处理到一半失败；调用成功了，但连接在服务端告诉客户端之前断开[[28]](https://stripe.com/blog/idempotency)。第三种对调用方来说与前两种一样都是「超时」，副作用却已经发生了。调用短信网关、支付渠道、第三方 API 时，Worker 处于同样的位置。

处理分三种情况：

1. 下游支持幂等键，例如 Stripe 的 v1 POST 请求都接受幂等键[[23]](https://docs.stripe.com/api/idempotent_requests)：把本地的幂等键原样传给下游，超时后用同一个键重试，由下游去重。
2. 下游不支持幂等键，但支持按业务单号查询：调用前先把状态写成 `sending` 并带上本地生成的业务单号，超时后标记为 `unknown`，由对账任务按单号查询下游，查到成功就补写结果，查到不存在再重发，查询本身也失败就留在 `unknown` 等下一轮。
3. 下游既不去重也不可查询：重发就可能重复。这时要在产品层面决定「宁可漏发还是宁可重发」，提醒类可以重发，扣款类不自动重发，转人工核对。

已经造成重复的副作用要靠补偿收口，例如对重复扣款发起退款。补偿本身也是外部调用，同样要带幂等键；涉及资金的补偿在 DATA-09 的对账章节里有完整流程，本篇不重复。

### 4.4 算例：5,000 TPS、保留 7 天的幂等表要多大

本节容量用十进制 GB（$`10^9`$ 字节），括号里给出二进制 GiB（$`2^{30}`$ 字节）。`idempotency_table_budget()` 按 5,000 TPS、保留 7 天、每行 200 B 计算：

$$
\text{行数} = 5000 \times 86400 \times 7 = 3.024 \times 10^{9},\qquad
\text{数据} = 3.024 \times 10^{9} \times 200\ \text{B} = 604.8\ \text{GB}\ (563.3\ \text{GiB})
$$

唯一索引按每个索引项 40 B 估算（示意，16 B 的二进制 UUID 加上索引元组头与行指针的开销），约 121.0 GB（112.7 GiB），数据加索引约 725.8 GB（675.9 GiB）。这个数不含副本、页填充率、WAL 和表膨胀，实际磁盘占用要在此基础上再乘一个系数。只保留 24 h 时是 4.32 亿行、86.4 GB 数据、合计约 103.7 GB。

| 保留期 | 行数 | 数据 | 数据 + 索引（示意） |
|---|---|---|---|
| 24 h | 4.32 亿 | 86.4 GB | 103.7 GB |
| 7 d | 30.24 亿 | 604.8 GB（563.3 GiB） | 725.8 GB（675.9 GiB） |

保留期的下限由最长的重投窗口决定。Featonby 描述 EC2 的做法是保留到资源生命周期结束再加一段时间，之后可认为迟到请求要么已到达，要么已失效[[24]](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)。Stripe 在键至少存在 24 h 后自动删除[[23]](https://docs.stripe.com/api/idempotent_requests)。Sidekiq 默认重试 25 次，历时约 20 天，重试间隔公式为 `(retry_count ** 4) + 15 + (rand(10) * (retry_count + 1))` 秒[[11]](https://github.com/sidekiq/sidekiq/wiki/Error-Handling)。`sidekiq_retry_horizon()` 取 `rand(10)` 的期望 4.5，对第 0 到 24 次求和得 20.4 d（20 d 10 h 14 min）。幂等记录只留 7 天时，第 8 天后的重试查不到记录，会被当作新任务再跑一遍。对齐方式有两种：把保留期拉到 21 天（数据量为 7 天的 3 倍），或者调小 Sidekiq 重试次数，使最后一次重试落在 7 天内。

清理方式影响写入压力。用 `DELETE ... WHERE created_at < now() - interval '7 days'` 清理，稳态下每秒要删 5,000 行，和插入一样多，还会留下大量死元组。按天分区、整个分区 `DROP`，每天删除一个约 86.4 GB 数据的分区，几乎没有额外写入。

核查 Redis 幂等键 TTL 与内存余量，以及 PostgreSQL 幂等表体积与死元组状态，可用：

```bash
# Check Redis memory headroom and sample TTL on an idempotency key
redis-cli -h <redis-host> INFO memory | grep -E 'used_memory_human|maxmemory_human|maxmemory_policy'
redis-cli -h <redis-host> TTL 'idem:<business-key>'
# Inspect PostgreSQL idempotency table size and live/dead tuple counts
psql "$DATABASE_URL" -c "SELECT pg_size_pretty(pg_total_relation_size('idempotency_keys')), n_live_tup, n_dead_tup FROM pg_stat_user_tables WHERE relname = 'idempotency_keys';"
```

## 第 5 章 · 典型故障与公开事故：确认失败后的重试、队列内存打满与整点排队

本章两个公开事故分别对应「重复」和「停摆」：Wikimedia 的任务确认失败后被重试机制反复执行，Slack 的任务队列在下游变慢后内存打满、入队出队一起停。第三个是平台方对整点惊群的公告，第四个是把三处重复来源串在一起的示意。全系列已写过的消费端重复与永远失败记录事故见 RT-13 第 5 章。

### 5.1 【公开事故】Wikimedia 2012-12：任务确认失败，同一条翻译通知被送达三次

Wikimedia 的 TranslationNotifications 扩展通过 MediaWiki JobQueue 给翻译志愿者群发通知。复盘由 Niklas Laxström 于 2012-12-07 撰写[[29]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)，问题单是 Phabricator T44715[[30]](https://phabricator.wikimedia.org/T44715)。

时间线（取自复盘原文）：2012-11-14 合入失败任务重试，11-28 23:16 启用对超过 1 h 的任务重试。12-01 06:35 一条通知发给约 500 人，12-04 19:19 有人报告收到三份。12-04 23:56 另一条通知提交给约 1000 人，12-05 07:30 第二次送达，12-06 00:14 第三次送达。12-06 10:22 通知发起人在 Meta 上封禁自己，10:53 通知机器人账号被锁定，中午排查并清理坏任务。12-07 04:40 绕行补丁提交，05:25 部署，06:27 合入[[29]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)。

![确认失败加上 1 h 重试，同一通知送达三次](assets/14-job-queues-cron-idempotency/fig-09.svg)

根因：T44715 中，JobQueue 维护者说明 `runJobs` 即使在 `run()` 返回 false 时也会调用 `ack()`，不确认只发生在进程崩溃或 `ack()` 本身失败时。这次是后者：TranslationNotifications 的任务构造函数缺少 `$id` 参数，而其他任务类都有[[30]](https://phabricator.wikimedia.org/T44715)。复盘将其定性为扩展缺陷与 JobQueue 回归并存[[29]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)。未确认任务留在队列中，被新启用的重试机制反复执行；复盘注明单任务最多重试 3 次，最坏送达 4 份[[29]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)。排查时 metawiki 积压了 2213 个通知任务，来自 11-27、12-01、12-04 的三个任务 `job_attempts` 均已达 3，发起人也观察到任务做到一半停下又从头开始[[30]](https://phabricator.wikimedia.org/T44715)。按重试上限推算，约 1000 人的通知最多产生约 4,000 条消息（`wikimedia_upper_bound()` 推算值，复盘未记实际条数）。

处置与耗时：从首次报告到解决约 3 天。最初 14 h 因用户报告未进问题单系统也未通知 i18n 团队而耽误；问题单在约 24 h 后因有人直接找工程师才开始排查[[29]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)。复盘附带的任务类快照（未覆盖全部扩展）中 18 个正常、5 个有缺陷；代码评审未能拦住，原因是 JobQueue 文档不准确且缺失，没人意识到这一风险[[29]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)。

教训：这起事故串联了本篇多条机制。确认失败让任务停在「已领取未确认」状态，超过 1 h 即被重试，等效于一个 1 h 的租约（推断，依据是 11-28 启用的超时重试与小时级送达间隔）。群发通知是非幂等扇出任务，未按收件人记录已发送状态，每次重试只能从头再发。重试上限 3 次把重复封顶在 4 份，避免了无限循环。按 4.1 节的做法，用 `(通知 ID, 收件人 ID)` 作幂等键，重试只会补发未发出的部分。

### 5.2 【公开事故】Slack 任务队列：Redis 内存打满后既不能入队也不能出队

Slack 工程团队 2017 年的文章回顾了一次由任务队列引起的重大故障，时间只写了「大约一年前」[[31]](https://slack.engineering/scaling-slacks-job-queue/)。

机制：Slack 的消息发送、推送通知、链接展开、日历提醒和计费计算都走这套基于 Redis 的任务队列，最忙一天处理超 14 亿个任务，峰值 33,000 个/s。Worker 领取任务时，把它从待处理队列移入执行中列表，完成后删除；失败任务进入重试队列按配置次数重试，直到成功或转入人工修复的永久失败列表。入队时按任务 ID 做有限去重，队列里已有相同 ID 则丢弃新请求[[31]](https://slack.engineering/scaling-slacks-job-queue/)。

经过：数据库层的资源争用让任务执行变慢，Redis 达到配置的最大内存上限，新任务无法入队，依赖任务队列的 Slack 操作都失败了。出队也需要一点空闲内存，所以数据库争用解决后，队列仍然卡住，靠大量人工干预才恢复[[31]](https://slack.engineering/scaling-slacks-job-queue/)。

整改：在 Redis 前增加 Kafka 作持久缓冲，由 Go 无状态服务 Kafkagate 写入 Kafka，再由 JQRelay 搬入 Redis。JQRelay 仅在任务成功写入 Redis 后才推进分区位点，Redis 异常时持续重试直至恢复；单个任务出错则写回 Kafka 处理，不静默丢弃[[31]](https://slack.engineering/scaling-slacks-job-queue/)。

教训：执行中列表就是这类队列的租约表，它和待处理队列共用同一份内存。下游变慢时，执行中的任务和待处理的任务同时增长，内存上限一到，入队和出队一起停。对照第 1 章，执行变慢会让超过租约的任务变多，重投又往同一份内存里加任务（推断，Slack 的文章没有描述重投）。Slack 的做法是把「持久保存任务」和「调度执行」拆开，执行层出问题时入队层仍能接收；RT-13 讲的位点只在处理成功后推进，在这里同样适用。

### 5.3 【厂商公告】GitHub Actions：每小时开头是定时工作流的高负载时段

GitHub Actions 的事件文档对 `schedule` 触发器注明：高负载期间定时事件可能被延迟，高负载时段包含每小时开头。负载足够高时，部分排队任务甚至会被丢弃。为降低延迟概率，官方建议把工作流安排在一小时内的其他时间[[21]](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)。

机制：这是平台方对整点惊群的公开说明。大量用户把 cron 写在整点，平台在整点收到的调度请求远高于其他时刻，只能排队，排不下的丢弃。对使用方来说，定时工作流既不保证准点，也不保证一定触发，Kubernetes CronJob 文档里「两个 Job 或一个都没有」的说法是同一类问题[[20]](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)。

教训：依赖平台定时器的任务，必须能容忍晚到和漏跑。晚到靠任务内校验「数据是否到齐」，不假设准点；漏跑靠幂等补跑，即下次触发时检查上次是否完成，未完成就一并补做。键采用 4.1 节的「计划触发时间」，补跑与正常触发重叠时也只执行一次。自建调度系统同样会遇到这个问题，第 3 章的散列可在平台侧或业务侧实施。

### 5.4 【示意】00:00 账单任务：惊群拉长执行时间，租约到期，提醒短信发了两次

以下为按机制构造的示意场景，数字为算例。

背景：一个多租户系统每天 00:00 给 10 万个租户各生成一份账单并发送短信提醒。调度器在整点把 10 万个任务写入 SQS 标准队列，可见性超时保持默认 30 s，Worker 不做心跳。白天单个任务中位数 20 s，P90 为 72.0 s。

经过：整点的 100,000 /s 入队让数据库查询排队，任务执行时间整体右移。按 1.3 节的模型，即使分布不变，30 s 的租约也会让 34.3% 的任务被重投，Worker 时间变成 3.49 倍；惊群让执行变慢后，这个比例只会更高。被重投的任务重新查询数据库、重新生成账单，再调用短信网关。账单生成写的是带唯一约束的账单表，第二次插入冲突被吞掉，看不出异常；短信发送没有幂等键，用户收到两条甚至三条提醒。部分副本完成时手里是过期的接收句柄，删除请求返回成功，消息却没删掉，又被接收了几轮，最后在 `maxReceiveCount` 处进入死信队列。早上值班看到死信队列里有任务，按失败任务重放了一遍，又发出一批短信。

处置与改造：

1. 止血：暂停死信重放；按 `ApproximateReceiveCount > 1` 的日志统计受影响租户。
2. 租约：Worker 每 10 s 调一次 `ChangeMessageVisibility`，可见性超时保持 30 s，停顿预算 20 s（第 2 章）。
3. 触发：按 `SHA-256(tenant_id) mod 300` 把入队散列到 300 s，峰值从 100,000 /s 降到最大 386 /s（第 3 章）。
4. 副作用：短信任务以 `(账单 ID, 收件人)` 为幂等键，先插入幂等行再调网关；网关超时则标记为 `unknown`，由对账任务按网关回执查询后决定是否补发（第 4 章）。
5. 死信重放前，先按幂等键检查任务是否已经完成。

## 第 6 章 · Runbook：租约、定时惊群与幂等键

- [ ] **确认重复是否来自租约**：在任务日志里按任务 ID 统计「开始执行」次数，SQS 接收时请求 `--attribute-names ApproximateReceiveCount`；同一任务出现两次以上「执行成功」或接收次数大于 1 → 按第 1 章比较执行时间分位数与租约，先不查业务代码。
- [ ] **对比租约与执行时间分位数**：从任务耗时直方图取 P90、P99，对照 `aws sqs get-queue-attributes --attribute-names VisibilityTimeout`、Celery `visibility_timeout` 或 BullMQ `lockDuration`。若租约小于 P99 且无心跳 → 加心跳续期，或代入 `python3 calc/14.py` 的 `redelivery_amplification()` 估算 Worker 放大。
- [ ] **检查心跳与停顿预算**：确认续期间隔 $`T_{\text{renew}}`$，用 `lease_pause_budget()` 算 $`T_{\text{lease}} - T_{\text{renew}}`$。若 GC 最大停顿或 Event Loop Lag 的 P99.9 超出该预算的 50%（示意阈值） → 将续期迁至独立线程或进程，CPU 密集段改用 BullMQ sandboxed processor。
- [ ] **BullMQ stalled 计数**：监听 Worker 的 `stalled` 事件并按队列计数；10 min 内超过 0.1% 的任务被判 stalled（示意阈值） → 查任务里的同步计算和事件循环阻塞，`maxStalledCount` 保持默认 1，避免同一任务被反复回收。
- [ ] **过期句柄与死信**：死信队列里的消息先按业务键查是否已执行成功；已成功的比例超过 10%（示意阈值） → 判为租约问题，修租约，不整体重放死信队列。
- [ ] **Celery ETA 与共享 Broker**：运行 `grep -rnE "countdown=|eta=" <src>` 找出最大延迟，与 `visibility_timeout` 对比。若最大延迟超过可见性超时 → 改由定时器到点入队；多应用共用同一 Redis Broker 时逐个核对，生效的是最短配置。
- [ ] **定时任务按秒看启动数**：把任务启动时间按秒聚合，看 00:00:00 后 10 s 内的启动数。若超过全天秒均值的 100 倍（示意阈值） → 按租户 ID 或任务名做确定性散列，按「窗口 + P99 执行时间 < 业务截止时间」定窗口，用 `hash_bucket_counts()` 核对每秒最大值。
- [ ] **Kubernetes CronJob 配置**：运行 `kubectl get cronjob -A -o custom-columns=NAME:.metadata.name,POLICY:.spec.concurrencyPolicy,DEADLINE:.spec.startingDeadlineSeconds`。长任务为 `Allow` 且重叠 → 改 `Forbid`；不需补跑却未设 `startingDeadlineSeconds` → 补设截止时间，避免控制面恢复后补跑惊群。
- [ ] **幂等键来源**：抽查任务入队代码，看幂等键是否由业务身份或请求入口生成；用消息 ID 或在 Worker 里新生成 UUID 作键 → 改为 `(任务名, 业务 ID, 计划时间)` 一类的业务键，CronJob 用 `cronjob-scheduled-timestamp` 注解。
- [ ] **僵尸 processing 键**：运行 `SELECT count(*) FROM idem_keys WHERE status = 'processing' AND locked_until < now() - interval '5 minutes';`。结果大于 0（示意阈值） → 检查持有者是否崩溃，先按 4.3 节查下游确认副作用是否发生，再接管或标失败。
- [ ] **结果未知的外部调用**：统计 `unknown` 状态的数量与最老一条的年龄；最老一条超过 1 h（示意阈值） → 检查对账任务是否在跑、下游查询接口是否可用；不可查询的下游转人工，扣款类请求不自动重发。
- [ ] **幂等表保留期与容量**：对比保留期与最长重投窗口（Sidekiq 默认重试约 20 天、死信重放周期、客户端最长重试），用 `idempotency_table_budget()` 与 `sidekiq_retry_horizon()` 核算。保留期偏短 → 延长保留期或缩短重试；用 `DELETE` 清理且死元组持续增长 → 改按天分区 `DROP`。

## 延伸阅读

- 本书上一篇：[RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md)，位点提交、异常载荷隔离与有界重投。
- 本书下一篇：[RT-15｜异步与工作流｜长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进](./15-durable-execution-workflows.md)，跑几小时到几天的工作流怎样用事件历史保存进度。
- 本书：[RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)，GC 停顿是续期预算里最常见的一项。
- 本书：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，事件循环阻塞会把心跳一起卡住。
- 本书：[RT-08｜并发与过载｜进程内队列、缓冲与背压：Bounded Queue、对象池副作用与慢消费者内存拖垮](./08-inprocess-backpressure-memory-queues.md)，Worker 进程内的本地缓冲与背压。
- 本书：[RT-17｜韧性与诊断｜优雅启动、预热与零中断停机：JIT 预热、端点收敛竞态、SIGTERM 排空预算与探针陷阱](./17-graceful-shutdown-startup-probes.md)，停机时未确认的任务怎样排空或交还队列。
- [DATA-09｜共识与协调｜跨服务数据一致性：2PC 阻塞窗口、Transactional Outbox、Saga 补偿、幂等键与实时对账](https://zyaochen.github.io/sre-data/09-2pc-saga-outbox/)：HTTP 写接口的五分支幂等状态机、支付场景防重复扣款的案例、流批对账。
- [DATA-07｜共识与协调｜物理时钟、租约与脑裂防护：NTP/PTP 跃变、GC 停顿越界、Fencing Token 与 TrueTime 误差界](https://zyaochen.github.io/sre-data/07-clock-lease-fencing/)：租约与 fencing token 的完整推导。
- [DATA-04｜存储引擎｜连接池、执行计划与雪崩保护：Little 定律算池容量、统计失真、计划跳变与 SQL 熔断](https://zyaochen.github.io/sre-data/04-pool-slowquery-overload/)：数据库当队列时连接池的容量。
- [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)：重试对下游的放大与退避抖动。
- [CTL-03｜控制论基础｜亚稳态故障：触发与维持效应、迟滞环、重试放大与恢复所需的降载深度](https://zyaochen.github.io/sre-control/03-metastable-failures/)：执行变慢、重投增多、下游更慢的正反馈。

## 参考文献

[1] Amazon Web Services. Amazon SQS visibility timeout, Amazon SQS Developer Guide (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html)

[2] Amazon Web Services. ChangeMessageVisibility, Amazon SQS API Reference (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ChangeMessageVisibility.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ChangeMessageVisibility.html)

[3] Amazon Web Services. DeleteMessage, Amazon SQS API Reference (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_DeleteMessage.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_DeleteMessage.html)

[4] Amazon Web Services. Amazon SQS at-least-once delivery, Amazon SQS Developer Guide (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues-at-least-once-delivery.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues-at-least-once-delivery.html)

[5] Amazon Web Services. Using dead-letter queues in Amazon SQS, Amazon SQS Developer Guide (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)

[6] Amazon Web Services. ReceiveMessage, Amazon SQS API Reference (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/APIReference/API_ReceiveMessage.html)

[7] Celery Project. Using Redis, Celery 5.7 Documentation (2026) [https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)

[8] Celery Project. Tasks, Celery 5.7 User Guide (2026) [https://docs.celeryq.dev/en/stable/userguide/tasks.html](https://docs.celeryq.dev/en/stable/userguide/tasks.html)

[9] Sidekiq. Best Practices, Sidekiq Wiki (2026) [https://github.com/sidekiq/sidekiq/wiki/Best-Practices](https://github.com/sidekiq/sidekiq/wiki/Best-Practices)

[10] Sidekiq. Reliability, Sidekiq Wiki (2026) [https://github.com/sidekiq/sidekiq/wiki/Reliability](https://github.com/sidekiq/sidekiq/wiki/Reliability)

[11] Sidekiq. Error Handling, Sidekiq Wiki (2026) [https://github.com/sidekiq/sidekiq/wiki/Error-Handling](https://github.com/sidekiq/sidekiq/wiki/Error-Handling)

[12] BullMQ. Stalled Jobs, BullMQ Guide (2026) [https://docs.bullmq.io/guide/workers/stalled-jobs](https://docs.bullmq.io/guide/workers/stalled-jobs)

[13] BullMQ. Interface WorkerOptions, BullMQ API Reference (2026) [https://docs.bullmq.io/api/interfaces/v5.WorkerOptions.html](https://docs.bullmq.io/api/interfaces/v5.WorkerOptions.html)

[14] Martin Kleppmann. How to do distributed locking (2016) [https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html)

[15] PostgreSQL Global Development Group. SELECT, PostgreSQL Documentation (2026) [https://www.postgresql.org/docs/current/sql-select.html](https://www.postgresql.org/docs/current/sql-select.html)

[16] Jenkins Project. Pipeline Syntax, Jenkins User Handbook (2026) [https://www.jenkins.io/doc/book/pipeline/syntax/](https://www.jenkins.io/doc/book/pipeline/syntax/)

[17] Marc Brooker. Timeouts, retries, and backoff with jitter, Amazon Builders' Library (2019) [https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)

[18] systemd Project. systemd.timer — Timer unit configuration (2026) [https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)

[19] Amazon Web Services. Configuring flexible time windows in EventBridge Scheduler, EventBridge Scheduler User Guide (2026) [https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-flexible-time-windows.html](https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-flexible-time-windows.html)

[20] Kubernetes Project. CronJob, Kubernetes Documentation (2026) [https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/)

[21] GitHub. Events that trigger workflows, GitHub Actions Documentation (2026) [https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)

[22] J. Jena, S. Dalal, D. Tishkin. The Idempotency-Key HTTP Header Field, draft-ietf-httpapi-idempotency-key-header-09 (2026) [https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/)

[23] Stripe. Idempotent requests, Stripe API Reference (2026) [https://docs.stripe.com/api/idempotent_requests](https://docs.stripe.com/api/idempotent_requests)

[24] Malcolm Featonby. Making retries safe with idempotent APIs, Amazon Builders' Library (页面未标注发布日期，访问于 2026) [https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)

[25] PostgreSQL Global Development Group. INSERT, PostgreSQL Documentation (2026) [https://www.postgresql.org/docs/current/sql-insert.html](https://www.postgresql.org/docs/current/sql-insert.html)

[26] GitLab. Sidekiq idempotent jobs, GitLab Development Documentation (2026) [https://docs.gitlab.com/development/sidekiq/idempotent_jobs/](https://docs.gitlab.com/development/sidekiq/idempotent_jobs/)

[27] Amazon Web Services. Exactly-once processing in Amazon SQS, Amazon SQS Developer Guide (2026) [https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/FIFO-queues-exactly-once-processing.html](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/FIFO-queues-exactly-once-processing.html)

[28] Brandur Leach. Designing robust and predictable APIs with idempotency, Stripe Blog (2017) [https://stripe.com/blog/idempotency](https://stripe.com/blog/idempotency)

[29] Niklas Laxström. Incidents/20121211-TranslationNotifications, Wikitech (2012) [https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)

[30] Wikimedia Phabricator. T44715: Duplicate translation notifications are generated (2012) [https://phabricator.wikimedia.org/T44715](https://phabricator.wikimedia.org/T44715)

[31] Saroj Yadav, Matthew Smillie, Mike Demmer, Tyler Johnson. Scaling Slack's Job Queue, Slack Engineering (2017) [https://slack.engineering/scaling-slacks-job-queue/](https://slack.engineering/scaling-slacks-job-queue/)

---

上一篇：[RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md) · [目录](./README.md) · 下一篇：[RT-15｜异步与工作流｜长周期工作流与 Durable Execution 运维：事件溯源重放、确定性破坏与版本演进](./15-durable-execution-workflows.md)
