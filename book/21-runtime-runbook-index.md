# RT-21｜索引｜应用运行时 Runbook 总表与公开事故案例库

> **一句话**：这一卷把前 20 篇正文收成三样能直接带进值班室的工具：一份按「语言运行时 / 内存·GC / 并发·过载 / 客户端·协议 / 异步·工作流 / 韧性·诊断」六组重排的 249 项正文 Runbook 总表（合并 5 处跨篇重合后为 244 项独立检查）；一张收录全书 59 个公开案例（28 个公开事故、17 个公开事件·审计报告、14 个厂商公告）的编号清单与 18 个示意场景独立索引；一套按六类起始症状分流的进程级排障决策树。
>
> 🎯 **这篇文档解决什么问题**：线上进程出事时常见四个反直觉现象。容器明明报 `OOMKilled`（退出码 137），语言堆监控却只有限额的三分之一，对在役实例仓促跑全量 `jmap` 反而触发数十秒停顿并打满内存盘；服务停止响应、TCP `CLOSE_WAIT` 不断上升，线程栈看上去却一片空闲，根因是 4 个载体线程全被同一把锁钉住；滚动发布时新旧版本混跑，单测全绿的枚举新增或缓存格式改动把消费组停在同一个位点，回滚旧版本反而扩大报错；20 个副本以相同速率慢泄漏内存，同一分钟集体 OOM 让集群出现 90 秒零可用。
>
> 使用方式：第 1 章用脚本数清全书清单并说明六组重排与四个使用时机；第 2 章是六组 Runbook 速查总表；第 3 章是 59 个公开案例编号清单、五类共性放大器与 18 个示意场景；第 4 章是进程级排障决策树；值班与评审时直接翻到第 5 章的 12 条使用清单。文中公开资料核对于 2026 年 12 月。

## 导读 · 先给结论

- **全书 20 份正文清单共 249 项，加上两篇索引卷各 12 项共 273 项**：内存与回收 51 项、并发与过载 49 项、客户端与协议 50 项、异步与工作流 48 项、韧性与诊断 51 项。按六组重排后，语言运行时占 55 项（JVM 14、Go 20、Python 9、Node.js/V8 12），异步·工作流 48 项，客户端·协议 43 项，韧性·诊断 40 项，并发·过载 33 项，内存·GC 30 项；合并 5 处跨篇重合条目后为 244 项独立检查。
- **77 个案例严格区分一手公开材料与机制示意**：全书收录 59 个公开案例（28 个【公开事故】占 47.5%、17 个【公开事件·审计报告】占 28.8%、14 个【厂商公告】占 23.7%），另单列 18 个【示意】场景。公开事故覆盖 LinkedIn 写 GC 日志阻塞 1.59 s[[1]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)、Discord Go 每 2 分钟延迟尖峰[[2]](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)、Cloudflare RocksDB 堆只有 RSS 三分之一[[5]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)、Netflix Java 21 虚拟线程锁钉住载体[[6]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)、Stack Overflow 单条帖子停机 34 分钟[[14]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016) 与 GitLab Pages PID 1 收不到 `SIGTERM` 致发版 502[[23]](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/)。
- **排障先按外层症状分流，再落到语言或协议细节**：容器 137 杀进程先看 `memory.stat` 与堆外差值再决定查 NMT、arena 还是 COW；单核 CPU 打满先拿线程栈看正则与解析器；假死与连接积压先查线程池、事件循环 Lag 与载体钉住；发版期报错先核对 PID 1、长连接偏斜与混跑 Schema 兼容。
- **线上活体取证守住「先摘流、再采样、算预算、留现场、后重启」五步**：直接对在役大堆进程跑全量转储或把堆转储写进内存盘，常在取证途中把容器推向二次 OOMKilled；先用低开销采样（JFR、pprof、py-spy）与 `tools/arith.py dumpbudget` 算清停顿和磁盘预算，再决定是否全量转储。

全书四条核心维度在本篇汇合：内存与回收落入第 2.1、2.2 节与第 4.1 节；并发与调度落入第 2.1、2.3 节与第 4.2–4.4 节；连接与协议落入第 2.4 节与第 4.3、4.5 节；执行与幂等落入第 2.5、2.6 节与第 4.5–4.6 节。

![正文 20 份清单共 249 项，五个阶段各 48 到 51 项](assets/21-runtime-runbook-index/fig-01.svg)

| 章节 | 回答的线上问题 | 核心内容 | 首选工具 |
|---|---|---|---|
| 第 1 章 · 清单统计与重排 | 全书有多少项检查，按六组与四个时机怎么查 | 计数脚本、六组映射、去重表、时机表 | 计数脚本 |
| 第 2 章 · 六组 Runbook 总表 | 不同语言和故障面分别先敲哪条命令、阈值是多少 | 249 项正文检查重排为六组速查表 | 各篇 Runbook |
| 第 3 章 · 公开案例库与示意索引 | 某类运行时机制在生产里出过什么事、共性在哪 | 59 个公开案例编号表、五类放大器、18 个示意 | 一手复盘与公告 |
| 第 4 章 · 进程级排障决策树 | 告警响了先查什么，怎么避免误操作扩大故障 | 六类起始症状分支、五步活体取证 | `jcmd` / `pprof` / `ss` |
| 第 5 章 · Runbook | 值班与评审时怎样把清单和案例库用起来 | 12 条使用与演练检查项 | `tools/arith.py` |

## 第 1 章 · 全书 249 项正文清单的实数统计与六组重排规则

清单条目数直接由脚本从 `book/` 目录实数得出，不靠手数。正文 20 篇中每篇第 6 章都是一份独立的 Runbook 清单，条目数在 12 到 13 项之间，五个阶段分布均衡。

### 1.1 用脚本数清全书清单

在仓库根目录执行下面这段脚本，会扫描 `book/01-*.md` 到 `book/22-*.md`，截取每篇最后一个含 `Runbook` 的二级标题并计数 `- [ ] ` 行：

```bash
python3 - <<'EOF'
import collections, pathlib, re
stage, row = collections.Counter(), collections.defaultdict(list)
for p in sorted(pathlib.Path("book").glob("[0-9][0-9]-*.md")):
    nn, t = p.name[:2], p.read_text(encoding="utf-8")
    name = t.splitlines()[0].split("｜")[1]
    heads = list(re.finditer(r"^## [^\n]*Runbook[^\n]*$", t, re.M))
    sec = re.split(r"^## ", t[heads[-1].end():], maxsplit=1, flags=re.M)[0] if heads else ""
    n = len(re.findall(r"^\s*- \[ \] ", sec, re.M))
    row[name].append(f"{nn}:{n}")
    stage[name] += n
for name, parts in row.items():
    print(name, " ".join(parts), "小计", stage[name])
body = sum(stage.values()) - stage["索引"]
print("正文", body, "索引卷", stage["索引"], "全书", sum(stage.values()))
EOF
```

```text
内存与回收 01:13 02:12 03:13 04:13 小计 51
并发与过载 05:12 06:13 07:12 08:12 小计 49
客户端与协议 09:12 10:12 11:13 12:13 小计 50
异步与工作流 13:12 14:12 15:12 16:12 小计 48
韧性与诊断 17:13 18:12 19:13 20:13 小计 51
索引 21:12 22:12 小计 24
正文 249 索引卷 24 全书 273
```

正文 249 项中，[RT-01](./01-jvm-memory-gc-sre.md)、[RT-03](./03-python-node-memory-gc.md)、[RT-04](./04-native-allocators-offheap.md)、[RT-06](./06-event-loop-async-gil.md)、[RT-11](./11-serialization-payload-amplification.md)、[RT-12](./12-regex-parsers-cpu-dos.md)、[RT-17](./17-graceful-shutdown-startup-probes.md)、[RT-19](./19-online-leak-deadlock-profiling.md) 与 [RT-20](./20-service-degradation-self-healing.md) 各为 13 项，其余 11 篇正文各为 12 项；本篇第 5 章与 [RT-22](./22-runtime-arithmetic.md) 第 3 章各 12 项，全书合计 273 项。

### 1.2 按六组重排与跨篇去重说明

正文按五个主题阶段编排，值班检索时往往更需要先按「正在排查的是哪门语言运行时」或「当前坏在内存、并发、协议、异步还是启停诊断」切入。下面把 249 项正文条目无遗漏地重排为六组：

![按六组重排后，语言运行时 55 项、异步工作流 48 项](assets/21-runtime-runbook-index/fig-02.svg)

| 组别 | 原始条目数 | 去重后净数 | 覆盖的篇目与条目范围 | 核心关注点 |
|---|---|---|---|---|
| 1. 语言运行时 | 55 | 55 | JVM 14 项、Go 20 项、Python 9 项、Node.js/V8 12 项（跨 RT-01..20 抽出） | 各语言专属 GC、调度、COW、事件循环、虚拟线程与剖析入口 |
| 2. 内存·GC | 30 | 28 | RT-01（5）、RT-02（1）、RT-03（2）、RT-04（12）、RT-06（1）、RT-08（3）、RT-11（3）、RT-19（3） | 容器单位与 OOM 分诊、cgroup 内存拆分、原生分配器、对象池与堆转储内存 |
| 3. 并发·过载 | 33 | 32 | RT-05（10）、RT-06（3）、RT-07（11）、RT-08（9） | 线程池饱和与饥饿死锁、舱壁隔离、USL 锁争用、进程内队列与背压 |
| 4. 客户端·协议 | 43 | 43 | RT-09（12）、RT-10（11）、RT-11（9）、RT-12（11） | HTTP/1.1/2 与 gRPC 连接池、DNS/TLS/保活、编解码与压缩、正则与解析器 |
| 5. 异步·工作流 | 48 | 48 | RT-13（12）、RT-14（12）、RT-15（12）、RT-16（12） | Kafka 消费组与永远失败的记录、任务队列租约与幂等、Durable 重放、Schema 混跑 |
| 6. 韧性·诊断 | 40 | 38 | RT-17（13）、RT-18（11）、RT-19（6）、RT-20（10） | PID 1 与排空窗口、热配置与同步日志阻塞、FD 与活体取证、防群体共振重启 |
| 合计 | 249 | 244 | 全书 20 篇正文全部覆盖 | 合并 5 处跨篇重合条目 |

5 处跨篇重合条目来自不同章节从各自视角重复核对的同一入口，在总表中保留主归属条目并注明关联篇目，避免值班时重复敲同一条命令：

1. **退出码 137（OOMKilled）与进程内 OOM 分流**：`kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'` 同时出现在 RT-01 #5、RT-03 #1、RT-04 #1 与 RT-20 #7（4 条合为 1 条通用入口，净减 3 项，其中 2 项在组 2 内部合并、1 项在组 6 与组 2 跨组合并）。
2. **异步日志 appender 满队列策略**：Logback `AsyncAppender` 的 `queueSize` / `discardingThreshold` / `neverBlock` 检查同时出现在 RT-08 #5 与 RT-18 #4（2 条合为 1 条，净减 1 项，保留在组 3，组 6 注明交叉引用）。
3. **JVM 死锁与活体线程转储**：`jcmd <pid> Thread.print -l` 同时出现在 RT-07 #10 与 RT-19 #5（2 条合为 1 条，净减 1 项，保留在组 6 活体取证入口，组 3 注明死锁关键字）。

249 减去这 5 处重合，正好是 244 项独立检查。

### 1.3 按四个使用时机调取清单

同样的检查项在不同工作阶段优先级不同。上线前侧重用算术卡住容器上限与协议上限；发布前盯住混跑兼容与优雅停机；告警响起时先摘流止血、后低开销采样；复盘后再补无界队列、死信队列和随机寿命抖动。

![按四个使用时机调取清单，故障中止血先摘流再取证](assets/21-runtime-runbook-index/fig-04.svg)

## 第 2 章 · 六组应用运行时 Runbook 总表

下面六节完整收拢全书 249 项正文检查。每条标注出处（如 `RT-01 #2`），命令里的 `<pid>`、`<pod>`、`<ns>` 为示例占位符；标注「示意」的数值是起点建议，上线前需按业务 SLO 校准。

### 2.1 第一组 · 语言运行时（55 项）

四门主流语言运行时的线上盲区彼此不同：JVM 常坏在堆外与安全点写盘，Go 常坏在软上限死亡螺旋与 CFS 节流，Python 常坏在 fork 写时复制与 GIL 护航，Node.js/V8 常坏在旧生代默认上限脱节与事件循环同步阻塞。

![四门主流运行时的头号线上盲区各不相同](assets/21-runtime-runbook-index/fig-03.svg)

- **JVM 专属（14 项：RT-01 #2/#3/#6–11、RT-05 #10/#11、RT-10 #2、RT-19 #9、RT-20 #4/#6）**：
  - `RT-01 #2/#3`：`java -XshowSettings:system -version` 核对 cgroup v1/v2 识别（低于 8u372 / 11.0.16 先升级）；`jcmd <pid> VM.flags` 查 `MaxHeapSize` 不超 limit 75%（示意）且显式设置 `MaxDirectMemorySize` 与 `MaxMetaspaceSize`。
  - `RT-01 #6/#7`：`jcmd <pid> VM.native_memory summary.diff scale=MB` 追 24 h 涨超 100 MiB（示意）的类别；日志报 `Cannot reserve … direct buffer memory` 或成串 `System.gc()` 时扩大直接内存并同步下调 `-Xmx`。
  - `RT-01 #8/#9`：`grep -E 'Pause Full|Evacuation Failure' gc.log` 查 G1 `Humongous regions` 增大 Region 或拆小数组；`grep -i 'Allocation Stall' gc.log` 每小时超 1 次（示意）时先查 `cpu.stat` 节流再加堆或加 CPU。
  - `RT-01 #10/#11`：`-Xlog:safepoint` 中 `Reaching safepoint` 超 10 ms（示意）查节流、缺页与长计数循环；GC 日志 `real > 2 × (user + sys)` 且超 100 ms 时迁移 GC 日志盘并评估 `-XX:+PerfDisableSharedMem`。
  - `RT-05 #10/#11`：`jcmd <pid> JFR.start settings=default duration=60s filename=/tmp/pin.jfr` 查超 20 ms 的 `jdk.VirtualThreadPinned`；`jstack` 看似空闲而 `CLOSE_WAIT` 上升即排查虚拟线程锁钉住载体，换 `ReentrantLock` 或升 JDK 24+（JEP 491）。
  - `RT-10 #2`、`RT-19 #9`、`RT-20 #4/#6`：`jcmd <pid> VM.system_properties | grep networkaddress` 显式设 `networkaddress.cache.ttl=5`；泄漏先用 `jcmd <pid> JFR.start name=leak settings=profile` 看 `OldObjectSample`；死锁自检调 `ThreadMXBean.findDeadlockedThreads()`；补全 `-XX:+HeapDumpOnOutOfMemoryError` 与 `-XX:+ExitOnOutOfMemoryError` 并把转储路径指向独立磁盘卷。
- **Go 专属（20 项：RT-02 #1–8/#10–12、RT-04 #12、RT-06 #11/#12、RT-07 #3、RT-11 #4、RT-12 #12、RT-18 #12、RT-19 #7/#8）**：
  - `RT-02 #1–4`：`tr '\0' '\n' < /proc/<pid>/environ | grep -E 'GOGC|GOMEMLIMIT|GOMAXPROCS|GODEBUG'` 核对生效配置；灰度开 `GODEBUG=gctrace=1` 查目标堆与 `(forced)` 标记；`/cpu/classes/gc/total:cpu-seconds` 占比超 25%（示意）或 pprof `gcAssistAlloc` 偏高时压低热路径堆分配。
  - `RT-02 #5–7`：`/gc/heap/live:bytes` 占 `GOMEMLIMIT` 长期超 85%–90%（示意）需扩容或查泄漏；`GOMEMLIMIT` 距 `memory.max` 留非堆与 10%–15% 余量；`/gc/limiter/last-enabled:gc-cycle` 非零即 GC 已触及 50% CPU 限流，立即止损。
  - `RT-02 #8/#10–12`：`cat /sys/fs/cgroup/cpu.max` 对齐 `GOMAXPROCS`；看 `/sched/latencies:seconds` 与 `grep Threads /proc/<pid>/status` 防 OS 线程逼近 10,000；固定每 2 分钟 `(forced)` 尖峰查 `forcegcperiod` 扫描大缓存。
  - `RT-04 #12`、`RT-06 #11/#12`、`RT-07 #3`：核对 `go version`（1.16+ 默认 `MADV_DONTNEED`）；`curl -s -m 20 localhost:6060/debug/pprof/goroutine?debug=1 | head -n 30` 与 Go 1.26+ `goroutineleak` 定位协程泄漏；`runtime.SetMutexProfileFraction(100)` 采锁剖面。
  - `RT-11 #4`、`RT-12 #12`、`RT-18 #12`、`RT-19 #7/#8`：结合 `go env GOGC` 核算解码峰值；日志检索 `goroutine stack exceeds` 防深嵌套解析触发 1 GiB 栈崩溃；`go list -m -f '{{.GoVersion}}'` 核对 `GODEBUG` 变更；卡死抓 `goroutine?debug=2`，泄漏跑 `pprof/allocs?seconds=60` 对比 `inuse_space` 与 `alloc_space`。
- **Python 专属（9 项：RT-03 #9–13、RT-06 #3/#8–10）**：
  - `RT-03 #9–13`：`for p in $(pgrep -f gunicorn); do grep -E '^(Pss|Private_Dirty)' /proc/$p/smaps_rollup; done` 看 PSS 而非 RSS 之和；预加载后、`fork` 前调 `gc.freeze()` 保 COW；`PYTHONMALLOCSTATS=1` 查 `pymalloc` 碎片；配 `gunicorn --max-requests 10000 --max-requests-jitter 1000` 错峰回收；`sys.version` 核对 CPython 3.14.5 等回收器补丁号。
  - `RT-06 #3/#8–10`：灰度开 `PYTHONASYNCIODEBUG=1` 抓超 100 ms 慢回调；核对 `asyncio` 默认池 `min(32, cpu+4)` 并按依赖拆分；`py-spy dump --pid <pid>` 查 GIL 争用；`sys._is_gil_enabled()` 核验 Free-Threaded 构建未被 C 扩展静默回退。
- **Node.js / V8 专属（12 项：RT-03 #2–7、RT-06 #1/#2/#5、RT-12 #6、RT-19 #11、RT-20 #3）**：
  - `RT-03 #2–7`：`node -e 'console.log(v8.getHeapStatistics().heap_size_limit/2**20)'` 核对旧生代上限，按容器 limit 扣除 `external` 与原生模块重算 `--max-old-space-size`（15 GiB 以下默认最高 2048 MiB）；`node --trace-gc` 盯连续 `Mark-Compact`；`grep -c MaxListenersExceededWarning` 查监听器泄漏；对比 `process.memoryUsage()` 的 `rss - heapTotal - external` 定位堆外增长。
  - `RT-06 #1/#2/#5`、`RT-12 #6`、`RT-19 #11`、`RT-20 #3`：用 `perf_hooks.monitorEventLoopDelay({ resolution: 10 })`（P99 超 50 ms 示意）对照 `performance.eventLoopUtilization()` 区分 CPU 饱和与单次同步阻塞（含正则回溯）；查 `UV_THREADPOOL_SIZE`（默认 4）避免文件/DNS/加密互堵；V8 堆快照需预留 1–2 倍堆内存，大堆改采样剖析；看门狗监控 Lag 持续超时先摘流再重启。

### 2.2 第二组 · 内存·GC（30 项，合并跨篇重合后 28 项）

- **容器单位与 OOM 通用分诊（RT-01 #1/#4/#5/#12/#13、RT-02 #9、RT-03 #1/#8、RT-04 #1；9 项，合重后 7 项）**：
  - `RT-01 #1/#4`：查 `limits.memory` 是否错写成十进制 `G`（4G = 3814.7 MiB）而非 `Gi`；用 `python3 tools/arith.py jvmheap` 重算安全 `-Xmx`，超预算即下调堆或加 limit。
  - `RT-01 #5`（合并 `RT-03 #1`、`RT-04 #1`、`RT-20 #7`）：`kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`；`exitCode=137` 且 `reason=OOMKilled` 走 cgroup 与堆外排查，语言级 `OutOfMemoryError` 再查堆。
  - `RT-01 #12/#13`、`RT-02 #9`、`RT-03 #8`：核对停顿对 P99 预算的侵蚀，压测开 `recordValueWithExpectedInterval()`；`cat /sys/fs/cgroup/cpu.stat` 查并发 GC 是否受 CFS 节流；按内存增长斜率算到 OOM 的剩余时间。
- **cgroup 拆分与原生分配器碎片（RT-04 #2–11/#13；11 项）**：
  - `RT-04 #2–5`：`cat /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.current` 看峰值；`grep -E '^(anon|file|shmem|file_dirty) ' /sys/fs/cgroup/memory.stat` 与 `df -h -t tmpfs` 排查页缓存和内存盘；`smaps_rollup` 区分 `Anonymous` 与可回收 `LazyFree`。
  - `RT-04 #6–9`：比对语言堆与 `anon` 差值锁定 JNI/CGO 或分配器；`grep -E 'jemalloc|tcmalloc' /proc/<pid>/maps | head -1` 识分配器；对比线程数与 `arith.py arenas`，必要时设 `MALLOC_ARENA_MAX=2` 或切换分配器；灰度用 `malloc_trim(0)` 验堆顶碎片。
  - `RT-04 #10/#11/#13`：`MALLOC_CONF=stats_print:true` 核对 jemalloc `decay` 曲线（`arith.py decay`）与 TCMalloc 释放速率，重算容器总内存预算。
- **泄漏倒计时、对象池、载荷与转储内存（RT-06 #13、RT-08 #8–10、RT-11 #2/#3/#11、RT-19 #10/#12/#13；10 项）**：
  - `RT-06 #13`、`RT-08 #8–10`：按协程泄漏速率与栈大小算到 OOM 耗时；`pprof -sample_index=inuse_space` 查 `sync.Pool` 大对象常驻；核对 `-Dio.netty.allocator.type` 与 chunk 大小（4.1.75 起默认 4 MiB），升级依赖后比对内存基线。
  - `RT-11 #2/#3/#11`、`RT-19 #10/#12/#13`：实测编解码放大倍数 $`k`$ 并用 `arith.py bomb` 核对并发上限与长连接压缩上下文内存；全量转储前跑 `arith.py dumpbudget` 与 `tmpfsdump`；发版回归比对 `allocs` 差分；预配 `-XX:+HeapDumpOnOutOfMemoryError` 到磁盘卷。

### 2.3 第三组 · 并发·过载（33 项，合并跨篇重合后 32 项）

- **线程池、舱壁与饥饿死锁（RT-05 #1–9/#12；10 项）**：
  - `RT-05 #1–3`：盯 `getActiveCount()` 与 `getQueue().size()` 趋势；清掉 `Executors.newFixedThreadPool` 无界队列，改有界队列加显式拒绝策略，用 `arith.py overflow` 估首请求超时。
  - `RT-05 #4–6`：`jstack <pid> | grep -A 20 'pool-'` 查全池卡在 `Future.get()` 的父子任务饥饿死锁；排查 `CompletableFuture.supplyAsync()` 误占 `ForkJoinPool.commonPool()`。
  - `RT-05 #7–9/#12`：按依赖拆舱壁池并用 `arith.py little` 算池大小，为 `RejectedExecutionHandler` 建告警；确认超时能释放线程；用 `ps -o nlwp <pid>` 控总线程数。
- **异步阻塞与共享池传染（RT-06 #4/#6/#7；3 项）**：
  - `RT-06 #4/#6/#7`：用 `arith.py pk` 复算 1% 50 ms 同步阻塞把事件循环均值等待放大 51 倍；用 `time getent ahosts` 与 `/etc/resolv.conf` 排查慢 DNS 占满 libuv 池。
- **锁争用、死锁与伪共享（RT-07 #1/#2/#4–12；11 项，RT-07 #10 关联组 6 RT-19 #5）**：
  - `RT-07 #1/#2/#4/#5`：多核压测后用 `arith.py usl` 拟合峰值核数 $`N^*`$（持锁 $`t`$ 上限为 $`1/t`$ ops/s）；`asprof -e lock -t --lock 5ms -d 30 -f lock.html <pid>` 采 JVM 锁剖面；移除临界区内磁盘、日志与网络 I/O。
  - `RT-07 #6–10`：审 `new ReentrantLock(true)` 公平锁护航；核对读写锁写者饥饿与 Go `RWMutex` 读者阻塞，禁止 `RLock()` 递归或升级；`jcmd <pid> Thread.print -l` 查死锁。
  - `RT-07 #11/#12`：`perf stat -e cycles,instructions -p <pid> -- sleep 30` 查 IPC 异常下跌；热点计数改 `LongAdder` / 64 B 填充，核对 JDK/OpenSSL 锁与共享修复版本。
- **进程内队列、背压与丢失窗口（RT-08 #1–7/#11/#12；9 项，合并 RT-18 #4）**：
  - `RT-08 #1–5`（合并 `RT-18 #4`）：盘点进程内队列并用 `arith.py burst` 算突发峰值与填满时间，深度比超 70%（示意）告警；满队阻塞/丢弃需独立计数；异步日志显式配 `queueSize`、`discardingThreshold` 与 `neverBlock`。
  - `RT-08 #6/#7/#11/#12`：查 Reactive 无参 `subscribe()` 无界拉取与 Go `chan send` 阻塞协程；累加多级缓冲算崩溃丢失窗口，并与 `terminationGracePeriodSeconds` 对齐排空。

### 2.4 第四组 · 客户端·协议（43 项）

- **HTTP/1.1、HTTP/2 与 gRPC 客户端（RT-09 #1–12；12 项）**：
  - `RT-09 #1–3`：`ss -s` 查 `TIME_WAIT` 与端口；核对连接池上限与服务端 FD，避免 Go `MaxIdleConnsPerHost` 默认 2 引发短连接风暴。
  - `RT-09 #4–7`：比对各 Pod QPS 与 `ss -tn state established` 连接数；L4 LB 下的 HTTP/2/gRPC 配 `MaxConnectionAge`（带抖动）或启用客户端 L7 `round_robin` / Envoy `least_request`。
  - `RT-09 #8–12`：`ss -ti` 结合 `arith.py bdp`/`window` 查 64/128 KiB 窗口限速；`nstat` 查重传引发的队头阻塞；查 `too_many_pings`/`ENHANCE_YOUR_CALM` 对齐客户端 ping 与服务端 `MinTime` 及 `PermitWithoutStream`；apiserver 类服务端评估 `--goaway-chance=0.001`。
- **客户端 DNS、TLS 复用与半开连接（RT-10 #1/#3–12；11 项）**：
  - `RT-10 #1/#3–6`：`GODEBUG=netdns=go+1` 识解析器并核算 TTL + 连接寿命的跟随窗口；下线旧 IP 后用 `ss` 验旧连接排空；`cat /etc/resolv.conf` 配合 `arith.py ndots` 查 `ndots:5` 放大并对齐 VPC 解析器包限额。
  - `RT-10 #7–12`：`ss -s` 与握手计数核对 `ClientSessionCache`/TLS 1.3 会话复用，勿关 Keep-Alive；保证 `IdleConnTimeout` 小于 NAT/LB 空闲超时；`ss -tio` 查半开重传，对齐 `tcp_retries2`、`TCP_USER_TIMEOUT` 与 HTTP/2 `SendPingTimeout`。
- **编解码、载荷上限与压缩防线（RT-11 #1/#5–10/#12/#13；9 项）**：
  - `RT-11 #1/#5–8`：入口与应用层均在字节流处设硬上限（如 `http.MaxBytesReader`），扫无上限 `MaxRecvMsgSize`；审 Protobuf 大 `repeated` 字段与 `optimize_for`；配 Jackson `StreamReadConstraints`。
  - `RT-11 #9/#10/#12/#13`：核对小载荷压缩拐点与 `nginx -T` 阈值；`pip show urllib3 brotli` 及清单核对解压炸弹与 `protobuf-java` 修复版；全链路多跳消息上限同步修改。
- **正则回溯与解析器 CPU 防线（RT-12 #1–5/#7–11/#13；11 项）**：
  - `RT-12 #1–5/#7/#8`：`pidstat -t -p <pid> 1` + 线程栈抓正则与解析热点，用 `arith.py backtrack` 判增长阶；平方级正则限长或改子串并估工作池占用；设 `pcre.backtrack_limit` 或切 RE2 / Go `regexp` / Rust `regex`。
  - `RT-12 #9–11/#13`：`curl -m 2` 验健康检查不走首页与不可信正则；禁 XML 实体扩展；用 `'[' * d + ']' * d` 测 JSON 最大深度；给模板与 GraphQL 设深度与 CPU 上限。

### 2.5 第五组 · 异步·工作流（48 项）

- **消息消费端再均衡与毒丸隔离（RT-13 #1–12；12 项）**：
  - `RT-13 #1–4`：`grep -cE 'CommitFailedException|LeaveGroup|Revoke' consumer.log` 判再均衡循环；`arith.py poll` 确保批耗时留 50% 余量低于 `max.poll.interval.ms`；核对 `session.timeout.ms` 与协作式分配协议（避开 Kafka 3.2.0）。
  - `RT-13 #5–12`：`kafka-consumer-groups.sh --describe` 按分区看 Lag 与位点；定位毒丸转 DLQ，捕获 `RecordDeserializationException` 并设有限 `BackOff`，禁无限重试或静默丢弃 400；关 `enable.auto.commit`、估重试容量、建 DLQ 告警、存活探针不查 Lag。
- **异步任务队列、定时调度与幂等工程（RT-14 #1–12；12 项）**：
  - `RT-14 #1–5`：查 SQS `ApproximateReceiveCount` 与 `VisibilityTimeout` 对比执行分位数（`arith.py lease`），按 `arith.py renew` 验心跳停顿预算；盯 BullMQ `stalled` 与过期句柄。
  - `RT-14 #6–12`：扫 Celery 长延迟 `countdown`/`eta`；按秒看定时启动数并用哈希散列整点惊群（`arith.py herd`）；核对 CronJob 并发与截止策略；固定幂等键、SQL 巡检僵尸 `processing` 锁、外部调用 `unknown` 走异步对账，用 `arith.py idemtable` 规划保留期容量。
- **长周期工作流与 Durable Execution（RT-15 #1–12；12 项）**：
  - `RT-15 #1–7`：盯 `NonDeterminismError` 并用 `temporal workflow describe` 定位事件，按版本圈定范围后用 `--reset-points true` 重置；巡检历史条数与体积，用 `arith.py history` 对齐 `Continue-As-New`（远低于 51,200 事件 / 50 MiB）并监控异常 `Terminated`。
  - `RT-15 #8–12`：盯粘性缓存命中率、重放延迟与 `schedule_to_start_latency`；CI 接 `WorkflowReplayer` 做生产历史回归；清过期 `GetVersion` 前确认旧版执行全结。
- **滚动发布期协议与 Schema 演进（RT-16 #1–12；12 项）**：
  - `RT-16 #1–6`：结合 `kubectl rollout status` 算混跑窗口，盘点全部读方未知字段策略（如 `FAIL_ON_UNKNOWN_PROPERTIES`）；CI 接 `buf breaking` 与 Schema Registry 预检，跑 v1↔v2 交叉反序列化测试，审字段号复用。
  - `RT-16 #7–12`：扫缺 `serialVersionUID` 的 `Serializable` 与 `pickle`，升级前查 `cache_format_version` 等默认变更；按版本对拆错误率并用 `arith.py skew`/`skewbudget` 算预算消耗；回滚前验前向兼容，收缩前确认消费位点与缓存旧格式清零。

### 2.6 第六组 · 韧性·诊断（40 项，合并跨组重合后 38 项）

- **优雅启停、预热与探针（RT-17 #1–13；13 项）**：
  - `RT-17 #1–6`：`cat /proc/1/cmdline` 验 PID 1 是应用而非 `/bin/sh` 且收到 `SIGTERM`；实测最慢端点收敛 P99；用 `arith.py shutdown` 重算 `preStop` 与 `terminationGracePeriodSeconds`（大于串行预算 1.2 倍）并对齐框架排空上限。
  - `RT-17 #7–13`：停机回 `Connection: close`/`GOAWAY`、对齐空闲超时并给遥测设 `exportTimeoutMillis`；用 `arith.py envoy` 核对冷启动慢启动（避开 `maxSurge=100%` 失效）；用 `arith.py startprobe` 配足启动探针，`livenessProbe` 只查进程自身。
- **热配置加载、旁路阻塞与 SDK 依赖（RT-18 #1–11；11 项，RT-18 #4 关联组 3 RT-08 #5）**：
  - `RT-18 #1–6`：`jstack` 与 `iostat -x 1` 查业务线程卡在同步日志锁与磁盘 `await`；核对异步日志满队列策略（关联 `RT-08 #5`）与可撑抖动时长；`docker inspect` 验 `stdout` 非阻塞模式。
  - `RT-18 #7–11`：审 `WatchConfig`/`OnConfigChange`/`@RefreshScope`，热配置改用不可变对象整体替换并用 `go test -race` 验并发安全；核对生效 `resourceVersion` 与失败告警；`go version -m` 与 lockfile 控传递依赖版本上界（`arith.py depbump`）。
- **摘流取证与 FD/线程诊断（RT-19 #1–6；6 项，RT-19 #5 合并组 3 RT-07 #10）**：
  - `RT-19 #1–6`：`kubectl label pod <pod> app=<app>-debug --overwrite` 先摘流保现场；查 `/proc/<pid>/limits` 的 `Max open files` 与 FD 增长斜率（`arith.py fdestimate`），按类型分清泄漏句柄；间隔数秒连取 3 份 `jcmd <pid> Thread.print -l`（合并 `RT-07 #10`），遇 `Unable to open socket file` 查权限与 `/tmp`。
- **进程级自保与防群体共振重启（RT-20 #1/#2/#5/#7–13；10 项，RT-20 #7 关联组 2 RT-01 #5）**：
  - `RT-20 #1/#2/#5/#7–10`：验 `readinessProbe` 能否看见死锁并算摘流时限；看门狗加组级刹车（`arith.py watchdog`）保底副本；按退出码分流（关联 `RT-01 #5`）；转储文件名带 Pod 防覆盖，确认耗时与空间落在探针宽限与 `ephemeral-storage` 内。
  - `RT-20 #11–13`：排查同 5 分钟内启动超 25%（示意）且同斜率上涨的相位锁定，定期轮换加 ±20% 随机寿命；核对 `PodDisruptionBudget` 与 `CrashLoopBackOff` 退避（`arith.py crashdelay`）。

## 第 3 章 · 全书 59 个公开案例编号清单与 18 个示意场景

第 5 章案例严格遵循全系列五类标签。本书 20 篇正文共收录 77 个案例，其中 59 个来自公开可核验的一手材料（28 个【公开事故】、17 个【公开事件·审计报告】、14 个【厂商公告】），18 个为按机制构造的【示意】场景。公开案例与示意场景严格分开编号，绝不混写。

### 3.1 59 个公开案例分类总览

![全书 77 个案例里，59 个来自公开材料，18 个为示意](assets/21-runtime-runbook-index/fig-05.svg)

从诊断隐蔽性与扩散速度两个维度看，59 个公开案例中最容易引发长时间全站事故的集中在右上象限：堆栈看似正常却已锁死（虚拟线程钉住、父子任务死锁）、探针把局部抖动放大成全量重启，以及滚动发布混跑期触发跨版本反序列化失败。

![按隐蔽性与扩散速度定位进程内高危故障象限](assets/21-runtime-runbook-index/fig-06.svg)

### 3.2 59 个公开案例编号总表

下表按篇号与小节顺序列出全书全部 59 个公开案例，包含 28 个【公开事故】、17 个【公开事件·审计报告】与 14 个【厂商公告】。全部 28 起【公开事故】在本表附一手复盘链接；其余公开事件、审计报告与厂商公告的完整来源见对应篇目第 5 章与参考文献。

| 编号 | 篇 | 小节名 |
|---|---|---|
| C01 | [RT-01](./01-jvm-memory-gc-sre.md) | 5.1 【公开事故】LinkedIn 2016：GC 只用 0.12 s，写 GC 日志让应用停了 1.59 s[[1]](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic) |
| C02 | [RT-01](./01-jvm-memory-gc-sre.md) | 5.2 【公开事件·审计报告】Evan Jones 2015：hsperfdata 的 mmap 写回把 GC 停顿拉到数百毫秒 |
| C03 | [RT-01](./01-jvm-memory-gc-sre.md) | 5.3 【厂商公告】cgroup v2 上的 OpenJDK 8u362：容器检测失效 |
| C04 | [RT-02](./02-go-runtime-gc-scheduler.md) | 5.1 【公开事故】Discord 已读状态服务：每 2 分钟一次的延迟与 CPU 尖峰（2020）[[2]](https://discord.com/blog/why-discord-is-switching-from-go-to-rust) |
| C05 | [RT-02](./02-go-runtime-gc-scheduler.md) | 5.2 【公开事故】Twitch Visage：450 MiB 的小堆每秒 8–10 轮 GC（2019）[[3]](https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/) |
| C06 | [RT-02](./02-go-runtime-gc-scheduler.md) | 5.3 【公开事件·审计报告】golang/go#58106：软上限下的慢泄漏，OOM 前降级 5–8 小时（2023） |
| C07 | [RT-03](./03-python-node-memory-gc.md) | 5.1 【公开事故】Netflix 2014：路由数组每小时多 10 个处理函数，延迟每小时涨 10 ms[[4]](https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4) |
| C08 | [RT-03](./03-python-node-memory-gc.md) | 5.2 【公开事件·审计报告】PyTorch DataLoader（2018 起）：Python 列表被每个 worker 复制一份 |
| C09 | [RT-03](./03-python-node-memory-gc.md) | 5.3 【公开事件·审计报告】Node.js #8871（2016）：zlib 并发压缩的内存不是泄漏，是碎片 |
| C10 | [RT-03](./03-python-node-memory-gc.md) | 5.4 【厂商公告】CPython 3.14.5（2026）：增量回收器因生产内存压力回退 |
| C11 | [RT-04](./04-native-allocators-offheap.md) | 5.1 【公开事故】Cloudflare 2021：Quicksilver 迁到 RocksDB 后，堆只有 RSS 的三分之一[[5]](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/) |
| C12 | [RT-04](./04-native-allocators-offheap.md) | 5.2 【公开事件·审计报告】Apache Flink 2020：TaskManager 反复提交作业后内存增长至 OOM |
| C13 | [RT-04](./04-native-allocators-offheap.md) | 5.3 【厂商公告】Heroku 2019：新应用默认 MALLOC_ARENA_MAX=2 |
| C14 | [RT-05](./05-thread-pools-bulkheads.md) | 5.1 【公开事故】Netflix 2024：4 个载体线程被同一把锁钉住，Tomcat 停止处理请求[[6]](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d) |
| C15 | [RT-05](./05-thread-pools-bulkheads.md) | 5.2 【公开事件·审计报告】xorq #2243：嵌套交换在 32 线程的共享池里静默挂死 |
| C16 | [RT-05](./05-thread-pools-bulkheads.md) | 5.3 【厂商公告】Netflix Hystrix：按依赖拆线程池的工程实践 |
| C17 | [RT-06](./06-event-loop-async-gil.md) | 5.1 【公开事故】Cloudflare 2018：磁盘 open() 卡住 NGINX 事件循环，峰值 p99 TTFB 改善 6 倍[[7]](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/) |
| C18 | [RT-06](./06-event-loop-async-gil.md) | 5.2 【公开事故】Uber 2023：生产服务的 goroutine 泄漏，RSS 从 6 GiB 降到 650 MiB[[8]](https://arxiv.org/abs/2312.12002) |
| C19 | [RT-06](./06-event-loop-async-gil.md) | 5.3 【公开事件·审计报告】CPython bpo-7946（2010）：新 GIL 让回显服务器慢了 12 倍 |
| C20 | [RT-07](./07-lock-contention-false-sharing.md) | 5.1 【公开事故】Netflix 2022：JVM 超类缓存的伪共享与真共享，吞吐到了迁移初期的 3.5 倍[[9]](https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822) |
| C21 | [RT-07](./07-lock-contention-false-sharing.md) | 5.2 【公开事件·审计报告】HAProxy 2025：OpenSSL 3.0 的锁滥用让 TLS 握手吞吐减半 |
| C22 | [RT-08](./08-inprocess-backpressure-memory-queues.md) | 5.1 【公开事故】Discord 2017：超时请求留在队列里，会话进程的邮箱膨胀到 Erlang VM OOM[[10]](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users) |
| C23 | [RT-08](./08-inprocess-backpressure-memory-queues.md) | 5.2 【厂商公告】2019 年 HTTP/2 拒绝服务漏洞：对端不读，服务端的内部队列就一直长 |
| C24 | [RT-08](./08-inprocess-backpressure-memory-queues.md) | 5.3 【厂商公告】Netty 4.1.75：chunk 从 16 MiB 降到 4 MiB |
| C25 | [RT-09](./09-http-grpc-client-pooling.md) | 5.1 【公开事故】Tinder 2019：HTTP keepalive 把连接钉在每轮发布最先就绪的 Pod 上[[11]](https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44) |
| C26 | [RT-09](./09-http-grpc-client-pooling.md) | 5.2 【公开事件·审计报告】kubernetes#88567（2020）：滚动重启后最后一台 apiserver 一直偏轻 |
| C27 | [RT-09](./09-http-grpc-client-pooling.md) | 5.3 【公开事件·审计报告】grpc-go#2202（2018）：客户端 ping 间隔与服务端门槛相等，抖动就触发 GOAWAY |
| C28 | [RT-09](./09-http-grpc-client-pooling.md) | 5.4 【厂商公告】Cloudflare 2020：HTTP/2 接收缓冲固定在 128 KiB，上传只有 HTTP/1.1 的一半左右 |
| C29 | [RT-10](./10-client-dns-tls-keepalive.md) | 5.1 【公开事故】Stripe 2019：反向解析把 VPC 解析器顶到每接口 1,024 包/s 的上限[[12]](https://stripe.com/blog/secret-life-of-dns) |
| C30 | [RT-10](./10-client-dns-tls-keepalive.md) | 5.2 【公开事件·审计报告】kubernetes#87615（2020）：网卡 21 s 恢复，kubelet 的连接坏到人工重启 |
| C31 | [RT-10](./10-client-dns-tls-keepalive.md) | 5.3 【厂商公告】AWS SDK for Java：把 JVM 的 DNS TTL 设为 5 s |
| C32 | [RT-11](./11-serialization-payload-amplification.md) | 5.1 【公开事故】Wikimedia 2017 与 2023：消息大小上限只改了一跳[[13]](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams) |
| C33 | [RT-11](./11-serialization-payload-amplification.md) | 5.2 【厂商公告】urllib3 2025–2026：流式 API 下的解压炸弹，五个月三次修补 |
| C34 | [RT-11](./11-serialization-payload-amplification.md) | 5.3 【厂商公告】protobuf-java CVE-2022-3171：解析期的对象来回转换引发长 GC 停顿 |
| C35 | [RT-12](./12-regex-parsers-cpu-dos.md) | 5.1 【公开事故】Stack Overflow 2016：一条帖子让全站停机 34 分钟[[14]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016) |
| C36 | [RT-12](./12-regex-parsers-cpu-dos.md) | 5.2 【公开事故】Cloudflare 2019：WAF 规则里的 `.*.*=.*`[[15]](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/) |
| C37 | [RT-12](./12-regex-parsers-cpu-dos.md) | 5.3 【公开事件·审计报告】Staicu 与 Pradel 2018：2,846 个网站里 339 个能被单请求卡住 |
| C38 | [RT-12](./12-regex-parsers-cpu-dos.md) | 5.4 【厂商公告】Go 1.18.4 / 1.17.12：一次发布修了 7 个栈耗尽 |
| C39 | [RT-13](./13-message-consumer-rebalance.md) | 5.1 【公开事故】Wikimedia 2019-07-15：Logstash 反复重试被拒日志，Kafka 积压超过 1800 万条[[16]](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash) |
| C40 | [RT-13](./13-message-consumer-rebalance.md) | 5.2 【公开事故】Wikimedia 2019-06-19：change-prop 忽略 400，任务 12 小时没有执行[[17]](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue) |
| C41 | [RT-13](./13-message-consumer-rebalance.md) | 5.3 【公开事件·审计报告】KAFKA-14024：3.2.0 协作式再均衡里的异步提交让消费者被踢出组 |
| C42 | [RT-14](./14-job-queues-cron-idempotency.md) | 5.1 【公开事故】Wikimedia 2012-12：任务确认失败，同一条翻译通知被送达三次[[18]](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications) |
| C43 | [RT-14](./14-job-queues-cron-idempotency.md) | 5.2 【公开事故】Slack 任务队列：Redis 内存打满后既不能入队也不能出队[[19]](https://slack.engineering/scaling-slacks-job-queue/) |
| C44 | [RT-14](./14-job-queues-cron-idempotency.md) | 5.3 【厂商公告】GitHub Actions：每小时开头是定时工作流的高负载时段 |
| C45 | [RT-15](./15-durable-execution-workflows.md) | 5.1 【公开事故】fishsense-services 2026-10：每页 500 个预签名 URL 撑爆历史，回填在 15,000 张处被终止[[20]](https://github.com/UCSD-E4E/fishsense-services/issues/169) |
| C46 | [RT-15](./15-durable-execution-workflows.md) | 5.2 【公开事件·审计报告】Temporal TypeScript 与 Python SDK 2026-09：升级 SDK 后，新记录的历史在同一版本上重放失败 |
| C47 | [RT-16](./16-schema-api-version-compatibility.md) | 5.1 【公开事故】GitLab.com 2020-07-21：新 Sidekiq 写 Hash，旧 API 节点把它当整数返回[[21]](https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442) |
| C48 | [RT-16](./16-schema-api-version-compatibility.md) | 5.2 【公开事故】Wikimedia 2021-11-05：回滚版本读不懂新版本写进解析缓存的目录标记[[22]](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter) |
| C49 | [RT-16](./16-schema-api-version-compatibility.md) | 5.3 【厂商公告】框架与运行时升级会改默认序列化行为 |
| C50 | [RT-17](./17-graceful-shutdown-startup-probes.md) | 5.1 【公开事故】GitLab Pages 2022：Workhorse 收不到 SIGTERM，每次 Pod 终止都返回 502[[23]](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/) |
| C51 | [RT-17](./17-graceful-shutdown-startup-probes.md) | 5.2 【公开事故】NRE Labs 2018：etcd 的 liveness 探针把集群控制面变成周期性重启[[24]](https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/) |
| C52 | [RT-18](./18-runtime-config-reload-sdk-bloat.md) | 5.1 【公开事故】Firefox 2022-01-13：一个遥测请求卡住了全部网络通信[[25]](https://hacks.mozilla.org/2022/02/retrospective-and-technical-details-on-the-recent-firefox-outage/) |
| C53 | [RT-18](./18-runtime-config-reload-sdk-bloat.md) | 5.2 【公开事件·审计报告】requests 2.32.0 与 docker-py：一个 minor 版本让新构建全部报错 |
| C54 | [RT-18](./18-runtime-config-reload-sdk-bloat.md) | 5.3 【公开事件·审计报告】viper 热加载：WatchConfig 与并发读写 map |
| C55 | [RT-19](./19-online-leak-deadlock-profiling.md) | 5.1 【公开事故】Wikimedia Kafka 2018：FD 与堆同时耗尽，没有堆转储[[26]](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad) |
| C56 | [RT-19](./19-online-leak-deadlock-profiling.md) | 5.2 【公开事故】Wikimedia CirrusSearch 2014：堆满到连转储都做不出来[[27]](https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch) |
| C57 | [RT-19](./19-online-leak-deadlock-profiling.md) | 5.3 【公开事件·审计报告】Go 1.24 升级后 RSS 增加约 20%，运行时统计看不出来 |
| C58 | [RT-20](./20-service-degradation-self-healing.md) | 5.1 【公开事故】Windows Azure 2012：闰日缺陷沿服务修复路径扩散[[28]](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/) |
| C59 | [RT-20](./20-service-degradation-self-healing.md) | 5.2 【厂商公告】Heroku 的 216 分钟随机寿命与 320 分钟冷却 |

注：C32 同时涵盖 Wikimedia 2017-08-29 EventStreams 与 2023-07-19 enrich 作业两起同机制事故，两份复盘链接均在 [RT-11](./11-serialization-payload-amplification.md) 第 5.1 节列出。

### 3.3 公开案例中的五类共性放大器

把 59 个公开案例横向拆开，真正把单点小故障拖成长时间生产事故的反复是五种机制：

- **运行时统计与内核统计错位**：应用监控只盯语言堆，看不到 glibc arena 碎片（C09、C11、C12）、COW 私有脏页（C08）、堆外/压缩缓冲或 Go 运行时外映射页（C57），直到 cgroup 直接发 SIGKILL（137）。
- **单点同步阻塞传染整进程**：安全点写盘阻塞（C01、C02）、虚拟线程锁钉住载体（C14）、事件循环同步 `open()`（C17）、GIL 护航（C19）、正则回溯（C35–C37）与唯一网络线程死循环（C52），共性都是一个慢操作霸占稀缺调度席位。
- **无界队列与无上限重试**：超时请求留在邮箱里叠加重试（C22）、对端不读撑爆控制帧队列（C23）、Logstash 无限重试 400（C39）、任务确认失败反复群发（C42）、工作流无 `Continue-As-New` 撞 50 MiB 历史墙（C45）。
- **混跑窗口与静默默认改动**：Sidekiq 与 API 混跑（C47）、回滚读不懂新缓存（C48）、运行时升级改默认 GC 或序列化协议（C10、C49、C53）、多跳消息上限只改一跳（C32）。
- **自愈与探针反而放大故障**：首页做健康检查遇 ReDoS 摘光全站（C35）、liveness 把单主 etcd 变成周期重启（C51）、闰日缺陷沿自动服务修复路径向其他服务器扩散（C58）。

### 3.4 【示意】全书 18 个按机制构造的算例场景

以下 18 个场景为各篇按机制构造的示意算例，数字均可在 `tools/arith.py` 或各篇算例中复算，不对应任何具名组织：

| 编号 | 篇 | 小节名 |
|---|---|---|
| S01 | [RT-01](./01-jvm-memory-gc-sre.md) | 5.4 【示意】-Xmx 设为 limit 的 90%：直接内存与线程把容器推过 limit |
| S02 | [RT-02](./02-go-runtime-gc-scheduler.md) | 5.4 【示意】64 核宿主机上的 2 核容器：GC 一启动就节流 |
| S03 | [RT-04](./04-native-allocators-offheap.md) | 5.4 【示意】JNI 调用 RocksDB 的 Java 服务：堆 1 GiB、容器 4 GiB，流量高峰时 OOMKilled |
| S04 | [RT-05](./05-thread-pools-bulkheads.md) | 5.4 【示意】共享池加无界队列：一个报表依赖拖垮下单接口 |
| S05 | [RT-06](./06-event-loop-async-gil.md) | 5.4 【示意】Node.js 网关：上游 DNS 不应答，健康检查读文件超时 |
| S06 | [RT-07](./07-lock-contention-false-sharing.md) | 5.3 【示意】持锁同步写日志：日志盘变慢，整个服务一起超时 |
| S07 | [RT-08](./08-inprocess-backpressure-memory-queues.md) | 5.4 【示意】批写服务下游变慢 60 秒：内存曲线像泄漏，此时崩溃会丢 30.4 秒的数据 |
| S08 | [RT-10](./10-client-dns-tls-keepalive.md) | 5.4 【示意】为躲开失效连接关掉 Keep-Alive，换来一场握手风暴 |
| S09 | [RT-11](./11-serialization-payload-amplification.md) | 5.4 【示意】批量导入接口：网关限 10 MiB，50 个并发让容器反复重启 |
| S10 | [RT-13](./13-message-consumer-rebalance.md) | 5.4 【示意】下游从 50 ms 退化到 1.5 s：500 条一批的再均衡循环 |
| S11 | [RT-14](./14-job-queues-cron-idempotency.md) | 5.4 【示意】00:00 账单任务：惊群拉长执行时间，租约到期，提醒短信发了两次 |
| S12 | [RT-15](./15-durable-execution-workflows.md) | 5.3 【示意】发版引入 map 遍历，滚动重启后 14,000 个执行卡住、Worker CPU 打满 |
| S13 | [RT-16](./16-schema-api-version-compatibility.md) | 5.4 【示意】订单状态枚举加了一个值，消费组停在同一个位点 |
| S14 | [RT-17](./17-graceful-shutdown-startup-probes.md) | 5.3 【示意】liveness 查数据库：45 s 的数据库抖动变成全量重启 |
| S15 | [RT-17](./17-graceful-shutdown-startup-probes.md) | 5.4 【示意】全量替换时慢启动不起作用 |
| S16 | [RT-18](./18-runtime-config-reload-sdk-bloat.md) | 5.4 【示意】日志盘抖动，吞吐从 5,000 req/s 掉到 199 req/s |
| S17 | [RT-19](./19-online-leak-deadlock-profiling.md) | 5.4 【示意】把 16 GiB 的堆转储写进内存盘，容器在转储途中被终止 |
| S18 | [RT-20](./20-service-degradation-self-healing.md) | 5.3 【示意】20 个副本在同一分钟 OOM |

## 第 4 章 · 进程级排障决策树：按六类起始症状分流

值班收到告警时，往往不知道是哪一层坏了。先按最外层的六类可观测症状进入对应分支，每一步只敲低开销只读命令；在进入全量堆转储或重启前，统一走五步活体取证流程。

![进程级排障决策树：先按六类症状分流，再直达对应篇目](assets/21-runtime-runbook-index/fig-07.svg)

![线上活体取证五步：先摘流、再采样、算预算、留现场、后重启](assets/21-runtime-runbook-index/fig-08.svg)

### 4.1 起始症状 A：容器 OOMKilled（137）或 RSS 持续上涨

1. **先判是谁杀的进程**：敲 `kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].lastState.terminated}'`。
   - 进程日志抛出语言级 `OutOfMemoryError` 或 V8 堆溢出的 → 留在语言堆排查（JVM 查 [RT-01](./01-jvm-memory-gc-sre.md) #8 与 [RT-19](./19-online-leak-deadlock-profiling.md) #9；Node 查 [RT-03](./03-python-node-memory-gc.md) #5；Go 查 [RT-02](./02-go-runtime-gc-scheduler.md) #5 与 [RT-19](./19-online-leak-deadlock-profiling.md) #8）。
   - `exitCode=137` 且 `reason=OOMKilled` 的 → 立即看 `cat /sys/fs/cgroup/memory.peak` 与 `grep -E '^(anon|file|shmem|file_dirty) ' /sys/fs/cgroup/memory.stat`。
2. **拆分匿名页与语言堆差值**：
   - `shmem` 占比高 → 敲 `df -h -t tmpfs`，排查堆转储、日志或缓存误写进内存盘（[RT-04](./04-native-allocators-offheap.md) #4、[RT-19](./19-online-leak-deadlock-profiling.md) #10）。
   - Python 多进程 `Private_Dirty` 持续攀升 → 查 `preload` 后未 `gc.freeze()` 或父进程 Python 列表写时复制（[RT-03](./03-python-node-memory-gc.md) #9–10）。
   - `anon` 远大于语言堆（如堆仅占 RSS 三分之一）→ 查 NMT（JVM）、`external`/`arrayBuffers`（Node）或 glibc arena 碎片（[RT-04](./04-native-allocators-offheap.md) #6–9）。
   - 瞬时尖峰随大请求同步出现 → 查 JSON/Protobuf 解码放大倍数与解压炸弹上限（[RT-11](./11-serialization-payload-amplification.md) #1–3）。
   - 多个副本几乎在同一分钟一起 OOM → 查同批上线相位锁定与同步泄漏，立即错峰重启并加随机寿命（[RT-20](./20-service-degradation-self-healing.md) #11–12）。

### 4.2 起始症状 B：尾延迟尖峰或周期性卡顿

1. **先区分「全局同时停顿」还是「请求排队拉长」**：
   - JVM 看 `-Xlog:gc,safepoint`：若 `real > 2 × (user + sys)` 且超 100 ms → 排查 GC 日志写盘与 `hsperfdata` 缺页阻塞（[RT-01](./01-jvm-memory-gc-sre.md) #10–11）；若 `Pause Full` 或 `Allocation Stall` → 查大对象与并发标记 CPU 节流（RT-01 #8–9）。
   - Go 看 `GODEBUG=gctrace=1` 与 `/cpu/classes/gc/total:cpu-seconds`：固定每 2 分钟尖峰查 `forcegcperiod` 大缓存（[RT-02](./02-go-runtime-gc-scheduler.md) #12）；GC CPU 逼近 50% 查 `GOMEMLIMIT` 软上限死亡螺旋（RT-02 #5–7）；伴随 `cpu.stat` 高节流查 `GOMAXPROCS` 错配（RT-02 #8–9）。
   - Node.js / Python 异步服务看 `monitorEventLoopDelay()` 或 `PYTHONASYNCIODEBUG=1`：Lag 升高且 ELU 不高 → 查同步文件/DNS/加密回调或正则回溯（[RT-06](./06-event-loop-async-gil.md) #1–7）；Python 多线程 I/O 变慢 → 用 `py-spy` 查 GIL 护航（RT-06 #9）。
   - 业务线程卡在写日志锁上 → 敲 `iostat -x 1` 与 `jstack`，确认磁盘 `await` 拖垮同步日志锁（[RT-18](./18-runtime-config-reload-sdk-bloat.md) #1–6）。

### 4.3 起始症状 C：CPU 100% 但 QPS 不高，或加核反而更慢

1. **先用 `pidstat -t -p <pid> 1` 看是单线程打满还是全核空转**：
   - 少数线程单核 100% 且持续数秒 → 抓栈顶（`py-spy`/`jstack`/`pprof`），若停在正则引擎或深嵌套 JSON/XML 解析器，按 [RT-12](./12-regex-parsers-cpu-dos.md) #1–8 隔离恶意输入并切线性正则引擎；若停在编解码与压缩函数，查 [RT-11](./11-serialization-payload-amplification.md) #7–10。
   - 全核 CPU 高、加线程或迁大规格机型后吞吐反而下降 → 跑锁剖面（Go `mutex` profile / JVM `asprof -e lock`）与 `perf stat` 看 IPC，按 [RT-07](./07-lock-contention-false-sharing.md) #1–12 排查热点锁、公平锁护航、读写锁饥饿与缓存行伪共享。
   - 短连接暴涨伴随加密函数占满 CPU → 用 `ss -s` 查 TLS 全量握手风暴，恢复 Keep-Alive 与会话复用（[RT-10](./10-client-dns-tls-keepalive.md) #7–8）。

### 4.4 起始症状 D：进程假死、连接堆积、线程栈看似空闲

1. **先看连接状态、FD 余量与队列深度**：
   - `ls /proc/<pid>/fd | wc -l` 接近 `/proc/<pid>/limits` 的 `Max open files` → 按 [RT-19](./19-online-leak-deadlock-profiling.md) #2–4 分清泄漏句柄类型。
   - Java 21+ 虚拟线程服务 `CLOSE_WAIT` 持续涨而 `jstack` 看似空闲 → 立即抓 JFR `jdk.VirtualThreadPinned`，排查载体线程被 `synchronized` 钉死（[RT-05](./05-thread-pools-bulkheads.md) #10–11）。
   - 线程池活跃数打满且队列持续涨 → 连取 3 份线程栈，全部停在 `Future.get()` 属于父子任务饥饿死锁（RT-05 #4–5）；停在单一慢下游属于缺舱壁隔离（RT-05 #7–8）；内存队列持续涨且无法背压转 [RT-08](./08-inprocess-backpressure-memory-queues.md) #1–7。
   - 仅特定下游请求挂起直到超长超时 → 用 `ss -tio` 排查 NAT/防火墙静默丢弃导致的半开连接（[RT-10](./10-client-dns-tls-keepalive.md) #9–12）。
   - 确认不可逆卡死且已保留采样现场 → 核对组级刹车后摘流并受控重启（[RT-20](./20-service-degradation-self-healing.md) #5–9）。

### 4.5 起始症状 E：发版、扩缩或配置推送期间 502、负载失衡或反序列化报错

1. **按报错形态切分四条子路径**：
   - 每次终止 Pod 都出现一串 502 / `Connection Reset` → 查 `/proc/1/cmdline` 是否是 `/bin/sh` 吞掉 `SIGTERM`，再核对 `preStop` 是否覆盖最慢端点收敛时间（[RT-17](./17-graceful-shutdown-startup-probes.md) #1–7）。
   - 扩容或滚动发布后新 Pod 几乎无流量、老 Pod 或最先就绪 Pod 被打爆 → 核对 L4 LB 下的 HTTP/2/gRPC 长连接粘滞，配置 `MaxConnectionAge`、客户端 L7 均衡或 `--goaway-chance`（[RT-09](./09-http-grpc-client-pooling.md) #4–7/#12）；若新 Pod 一上线就超时，查 JIT 冷启动与慢启动（RT-17 #10–11）。
   - 仅混跑或回滚期间出现解析异常、字段错位或缓存报错 → 按版本对拆分错误率，先停发布并核对前向兼容（[RT-16](./16-schema-api-version-compatibility.md) #1–2/#9–11），确认回滚不会让旧版读不懂新版写入的缓存或队列。
   - 配置热更新后随机 panic 或参数一半旧一半新 → 查 `WatchConfig` 并发写 map 与热配非原子替换（[RT-18](./18-runtime-config-reload-sdk-bloat.md) #7–10）；若新构建全部报错，查无上界传递依赖升级（RT-18 #11–12）。

### 4.6 起始症状 F：消费积压、任务重复执行或长工作流卡住

1. **按中间件类型直达对应条目**：
   - Kafka 消费组频繁 `CommitFailedException` / `Revoke` 且 Lag 飙高 → 用 `arith.py poll` 算单批耗时是否击穿 `max.poll.interval.ms`，立即降 `max.poll.records` 止血（[RT-13](./13-message-consumer-rebalance.md) #1–4）；单分区位点不动而其他分区正常，锁定永远失败的记录并转 DLQ（RT-13 #5–8）。
   - 后台任务重复扣款或重复发通知 → 查 `ApproximateReceiveCount` 与租约超时是否短于 P99 执行时间（[RT-14](./14-job-queues-cron-idempotency.md) #1–5），整点集中超时查定时惊群散列（RT-14 #7–8），外部调用超时查幂等表与异步对账（RT-14 #9–11）。
   - Temporal 等工作流引擎报 `NonDeterminismError` 或被 `Terminated` → 按版本圈定受影响执行并准备 `--reset-points` 回滚重置（[RT-15](./15-durable-execution-workflows.md) #1–4），历史超限立即补 `Continue-As-New`（RT-15 #5–7）。

## 第 5 章 · Runbook：值班与评审时怎样使用全书清单与案例库

下面 12 条面向团队落地：把前 20 篇的 249 项检查与 59 个公开案例接进告警卡片、上线评审与季度演练闭环。阈值均为起点建议。

![从公开事故到进程级演练的四步闭环](assets/21-runtime-runbook-index/fig-09.svg)

- [ ] **1. 告警卡片绑定决策树分支与首条命令**：运行 `grep -L 'RT-' alerts/*.yaml` 查出未挂 Runbook 的进程级告警；有命中则按第 4 章六类症状补上对应篇号与只读首条命令。
- [ ] **2. 服务注册表标明主语言与专属清单组**：核对每个核心服务的运行时（JVM / Go / Python / Node.js）与大版本；凡处于已知边界版本（如 OpenJDK 低于 8u372/11.0.16、Go 1.24 升级前、CPython 3.14 增量 GC 窗口、Kafka 客户端 3.2.0）先列升级排期。
- [ ] **3. 上线前过一遍 `tools/arith.py` 预算**：按 [RT-22](./22-runtime-arithmetic.md) 第 3 章对容器内存、优雅停机窗口、消费批大小与幂等表容量各跑一次；实配值超出安全边界时调整配置再放行。
- [ ] **4. 故障取证先执行摘流标签动作**：对濒临崩溃的 Pod 先执行 `kubectl label pod <pod> app=<app>-debug --overwrite` 脱离服务转发，再开始采火焰图、线程栈或转储；避免对在役大堆实例直接执行全量 `jmap`。
- [ ] **5. 转储与诊断落盘前核对内存盘**：敲 `df -h -t tmpfs` 并跑 `python3 tools/arith.py tmpfsdump <heap> <limit> <nonheap>`；输出出现正值超限时改用独立磁盘卷或低开销采样。
- [ ] **6. 发版门禁同时覆盖混跑兼容与 PID 1**：在 CI 加入 `buf breaking`（或 Schema 兼容性测试）与镜像 `ENTRYPOINT/CMD` exec 形式检查；出现 shell 形式启动或破坏前向兼容即阻断合入。
- [ ] **7. 探针配置独立审计**：扫描集群全部 `Deployment` 的 `livenessProbe` 与 `startupProbe`；凡 `livenessProbe` 穿透到数据库、Redis 或下游 HTTP 服务的，拆回 `readinessProbe` 或仅查进程自身。
- [ ] **8. 无界队列与同步日志全局盘点**：代码库检索 `newFixedThreadPool`、无参 `subscribe()`、同步 `FileAppender` 与未设上限的 `MaxRecvMsgSize`；核心链路每条队列均需有界且带满队指标。
- [ ] **9. 副本组防群体共振巡检**：核对核心服务是否同时满足三项：合理 `PodDisruptionBudget`、定期轮换带随机寿命抖动、自动自愈看门狗配组级刹车；缺任一项列入加固清单。
- [ ] **10. 本地化替换清单占位符**：将团队摘出的 Runbook 替换真实命名空间、端口与命令路径后执行 `grep -nE '<(pid|pod|ns|host|broker|group)>' runbooks/*.md`；保持 0 命中确保值班可直接粘贴。
- [ ] **11. 每季度从第 3 章抽 1 个公开案例做单副本演练**：按图 9 四步闭环（挑同语言案例 → `arith.py` 算预期 → 灰度单副本注入 → 回填告警与清单），实测耗时超预算即开整改项。
- [ ] **12. 新生产故障按五类标签归档**：每次进程级故障复盘完成后，按「标签 + 症状分支 + 放大器 + 对应 Runbook 条目」归档，并检查是否需新增或收紧对应检查项阈值。

## 延伸阅读

- 📎 [RT-22｜索引｜应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式](./22-runtime-arithmetic.md)：本篇多处引用的 `tools/arith.py` 39 个子命令与完整公式说明。
- 📎 [RT-01｜内存与回收｜JVM 内存模型与 GC 停顿 SRE：G1、ZGC、堆外内存与容器限额对齐](./01-jvm-memory-gc-sre.md)：全书样板篇与容器内存预算式起点。
- 📎 [RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销活体取证](./19-online-leak-deadlock-profiling.md)：第 4 章五步活体取证的完整操作细节。
- 📎 [SRE-27｜索引｜Runbook 清单总表与公开事故案例库](https://zyaochen.github.io/sre-runbook/27-runbook-index/)：SRE 方法论层的 Runbook 索引与故障案例库。
- 📎 [SYS-21｜索引｜Linux 与容器底层排障 Runbook 总表与案例库](https://zyaochen.github.io/sre-system/21-system-runbook-index/)：内核 cgroup、虚拟内存、调度器与 kubelet 驱逐侧的排障总表。
- 📎 [CTL-21｜索引｜控制面排障 Runbook 总表与控制器失效案例库](https://zyaochen.github.io/sre-control/21-control-runbook-index/)：跨服务限流、重试、HPA 与全局切流控制器的案例库。

## 参考文献

[1] Zhenyun Zhuang, Cuong Tran. Eliminating Large JVM GC Pauses Caused by Background IO Traffic, LinkedIn Engineering (2016) [https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic](https://engineering.linkedin.com/blog/2016/02/eliminating-large-jvm-gc-pauses-caused-by-background-io-traffic)

[2] Jesse Howarth. Why Discord is switching from Go to Rust (2020) [https://discord.com/blog/why-discord-is-switching-from-go-to-rust](https://discord.com/blog/why-discord-is-switching-from-go-to-rust)

[3] Ross Engers. Go memory ballast: How I learnt to stop worrying and love the heap (2019) [https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/](https://blog.twitch.tv/en/2019/04/10/go-memory-ballast-how-i-learnt-to-stop-worrying-and-love-the-heap/)

[4] Netflix Technology Blog. Node.js in Flames (Internet Archive snapshot) (2014) [https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4](https://web.archive.org/web/20201111235107/https://netflixtechblog.com/node-js-in-flames-ddd073803aa4)

[5] Dmitry Vorobev. The effect of switching to TCMalloc on RocksDB memory use, The Cloudflare Blog (2021) [https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/](https://blog.cloudflare.com/the-effect-of-switching-to-tcmalloc-on-rocksdb-memory-use/)

[6] Vadim Filanovsky, Mike Huang, Danny Thomas, Martin Chalupa. Java 21 Virtual Threads - Dude, Where’s My Lock?, Netflix Technology Blog (2024) [https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d](https://netflixtechblog.com/java-21-virtual-threads-dude-wheres-my-lock-3052540e231d)

[7] Ka-Hing Cheung. How we scaled nginx and saved the world 54 years every day, The Cloudflare Blog (2018) [https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/](https://blog.cloudflare.com/how-we-scaled-nginx-and-saved-the-world-54-years-every-day/)

[8] Georgian-Vlad Saioc, Dmitriy Shirchenko, Milind Chabbi. Unveiling and Vanquishing Goroutine Leaks in Enterprise Microservices: A Combined Static and Dynamic Analysis Approach, arXiv:2312.12002 (CGO 2024) (2023) [https://arxiv.org/abs/2312.12002](https://arxiv.org/abs/2312.12002)

[9] Vadim Filanovsky, Harshad Sane. Seeing through hardware counters: a journey to threefold performance increase, Netflix Technology Blog (2022) [https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822](https://netflixtechblog.com/seeing-through-hardware-counters-a-journey-to-threefold-performance-increase-2721924a2822)

[10] Stanislav Vishnevskiy (Discord). How Discord Scaled Elixir to 5,000,000 Concurrent Connections / Engineering Blog (2017) [https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users](https://discord.com/blog/how-discord-scaled-elixir-to-5-000-000-concurrent-users)

[11] Chris O'Brien et al., Tinder Tech Blog. Tinder's move to Kubernetes (2019) [https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44](https://medium.com/tinder/tinders-move-to-kubernetes-cda2a6372f44)

[12] Jeff Jo. The secret life of DNS packets: investigating complex networks, Stripe Blog (2019) [https://stripe.com/blog/secret-life-of-dns](https://stripe.com/blog/secret-life-of-dns)

[13] Wikimedia Foundation. Incidents/2017-08-29 EventStreams, Wikitech (2017) [https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams](https://wikitech.wikimedia.org/wiki/Incidents/2017-08-29_EventStreams)

[14] Stack Exchange. Outage Postmortem - July 20, 2016 (2016) [https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)

[15] John Graham-Cumming, Cloudflare. Details of the Cloudflare outage on July 2, 2019 (2019) [https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)

[16] Wikimedia Foundation. Incidents/2019-07-15 logstash, Wikitech (2019) [https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash](https://wikitech.wikimedia.org/wiki/Incidents/2019-07-15_logstash)

[17] Wikimedia Foundation. Incidents/2019-06-19 JobQueue, Wikitech (2019) [https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue](https://wikitech.wikimedia.org/wiki/Incidents/2019-06-19_JobQueue)

[18] Niklas Laxström. Incidents/20121211-TranslationNotifications, Wikitech (2012) [https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications](https://wikitech.wikimedia.org/wiki/Incidents/20121211-TranslationNotifications)

[19] Saroj Yadav, Matthew Smillie, Mike Demmer, Tyler Johnson. Scaling Slack's Job Queue, Slack Engineering (2017) [https://slack.engineering/scaling-slacks-job-queue/](https://slack.engineering/scaling-slacks-job-queue/)

[20] UCSD-E4E/fishsense-services. Issue #169: ThumbnailBacklogWorkflow is terminated by Temporal: history size exceeds limit (2026) [https://github.com/UCSD-E4E/fishsense-services/issues/169](https://github.com/UCSD-E4E/fishsense-services/issues/169)

[21] GitLab Infrastructure. 2020-07-21: Pipelines using "parallel" are broken (production issue #2442) (2020) [https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442](https://gitlab.com/gitlab-com/gl-infra/production/-/issues/2442)

[22] Wikimedia. Incidents/2021-11-05 TOC language converter (2021) [https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter](https://wikitech.wikimedia.org/wiki/Incidents/2021-11-05_TOC_language_converter)

[23] Steve Azzopardi. How we reduced 502 errors by caring about PID 1 in Kubernetes, GitLab Blog (2022) [https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/](https://about.gitlab.com/blog/how-we-removed-all-502-errors-by-caring-about-pid-1-in-kubernetes/)

[24] Matt Oswalt. December 4 - NRE Labs Outage Post-Mortem (2018) [https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/](https://keepingitclassless.net/2018/12/december-4-nre-labs-outage-post-mortem/)

[25] Christian Holler (Mozilla Hacks). Retrospective and Technical Details on the recent Firefox Outage (2022) [https://hacks.mozilla.org/2022/02/retrospective-and-technical-details-on-the-recent-firefox-outage/](https://hacks.mozilla.org/2022/02/retrospective-and-technical-details-on-the-recent-firefox-outage/)

[26] Wikimedia Foundation. Incidents/2018-07-11 kafka-eqiad, Wikitech (2018) [https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad](https://wikitech.wikimedia.org/wiki/Incidents/2018-07-11_kafka-eqiad)

[27] Wikimedia Foundation. Incidents/20141027-CirrusSearch, Wikitech (2014) [https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch](https://wikitech.wikimedia.org/wiki/Incidents/20141027-CirrusSearch)

[28] Bill Laing. Summary of Windows Azure Service Disruption on Feb 29th, 2012, Microsoft Azure Blog (2012) [https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/](https://azure.microsoft.com/en-us/blog/summary-of-windows-azure-service-disruption-on-feb-29th-2012/)

---

上一篇：[RT-20｜韧性与诊断｜进程级自保、局部降级与安全重启策略：看门狗设计、自动转储重启与防群体共振](./20-service-degradation-self-healing.md) · [目录](./README.md) · 下一篇：[RT-22｜索引｜应用运行时可靠性算术速查：GC、队列、排空窗口与幂等公式](./22-runtime-arithmetic.md)
