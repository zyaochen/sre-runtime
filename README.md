# SRE-Runtime

我写的一本面向 SRE 的应用运行时与服务可靠性电子书。JVM、Go、Python、Node.js 与 C++/Rust 的内存、分配器与 GC 行为，线程池、工作窃取执行器、事件循环与异常栈展开的并发缺陷，HTTP/gRPC 与 DNS/TLS 客户端的隐藏陷阱，消息消费者、任务队列与持久化执行的幂等设计，以及线上进程的自愈防护、Core Dump 工程与低开销取证——在书里都按同一种结构来读：先讲运行时的机制，再讲它怎么坏、坏了怎么量、怎么复算、怎么防。每篇都配公开事故复盘、五类标签区分的案例来源、可复算的算术，和一份能照做的 Runbook 清单。

全书 23 篇，分内存与回收、并发与过载、客户端与协议、异步与工作流、韧性与诊断五个阶段（含正传补篇 RT-23 专讲 C++/Rust 原生编译服务线上排障），另有两篇索引卷：RT-21 汇总全书核心 Runbook 检查、公开案例和进程级排障决策树，RT-22 与 `tools/arith.py` 汇总 43 个子命令的可靠性算术速查，只依赖 Python 标准库。

正文在 [`book/`](book/README.md)，从总览 RT-00 读起，里面有篇目表和按线上症状跳读的路径；各篇末尾有上一篇、目录、下一篇的链接。

在线阅读：<https://zyaochen.github.io/sre-runtime/>，带侧边目录、全文搜索、深浅色切换和公式渲染。站点由 `mkdocs.yml` 从 `book/` 生成，推送到 `main` 后由 CI 发布；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

交互游乐场：<https://zyaochen.github.io/sre-runtime/playground/>，纯浏览器绘制的手绘风格交互演示，把 JVM 容器内存预算、GOGC 内存对 CPU 对换、glibc malloc arena 碎片、事件环 PK 阻塞、线程池无界队列 OOM、Little 定律定池、连接池超时重试风暴、Rust Tokio 执行器阻塞饥饿与 C++ 原生服务排障（RT-23）等八个运行时问题做成可拖参数、可回放的实验，另有时间剧场当全书结构总览；附通关徽章与单幅图导出。入口与电子书一致：免装依赖、深浅色初始化、分享链接直达具体实验。

## SRE 系列

这本书讲运行时进程本身，和下面几本错开写、互相链接：

- [SRE-RunBook](https://zyaochen.github.io/sre-runbook/)：可靠性目标、度量、事故、变更与切流指挥
- [SRE-Network](https://zyaochen.github.io/sre-network/)：从协议栈到万卡集群的网络工程
- [SRE-System](https://zyaochen.github.io/sre-system/)：Linux 内核、容器运行时与 Kubernetes 节点
- [SRE-Data](https://zyaochen.github.io/sre-data/)：存储引擎、共识、数据库多活与缓存
- [SRE-Security](https://zyaochen.github.io/sre-security/)：证书、零信任、供应链与边界防护
- [SRE-Observability](https://zyaochen.github.io/sre-observability/)：遥测采集、时序与日志、变更感知
- [SRE-Control](https://zyaochen.github.io/sre-control/)：限流、重试、HPA、配置推送与功率封顶等控制器
- [SRE-Facility](https://zyaochen.github.io/sre-facility/)：机房供电、制冷与硬件机群的物理面
- [SRE-AI Infra](https://zyaochen.github.io/sre-ai-infra/)：GPU 池化调度、万卡训练、在线推理与 Agent 平台
- [SRE-Platform](https://zyaochen.github.io/sre-platform/)：IaC、CI/CD、多集群治理、混沌工程与区域级冷启动
- [SRE-Edge](https://zyaochen.github.io/sre-edge/)：全球 Anycast/DNS/多 CDN 调度、多级缓存护源、边缘计算与抗 DDoS、移动端弱网/离线韧性与 95 计费 FinOps

延伸编外体系（4 卷独立手绘插画专著，不写值班 Runbook，与十二卷正传互补互链）：

- [分布式算法演进录](https://zyaochen.github.io/distributed-algorithms/)：1978–2026 分布式共识、复制、事务与形式化验证算法的理论推演、企业魔改与仿真
- [世界级生产事故解剖录](https://zyaochen.github.io/outage-anatomy/)：22 起跨层公开生产大停机的逐分钟全栈解剖、级联分类学与 12 书反查表
- [SRE 架构评审与故障推演](https://zyaochen.github.io/sre-review-drills/)：覆盖全部 12 层的 50 道生产级开放推演题、快速量级估算与三档评估标尺
- [可靠性形式化验证与故障仿真](https://zyaochen.github.io/reliability-verification/)：9 套 CI 实跑 TLA+ 双配置反例与 10 个纯标准库离散事件仿真相变实验
- [生产故障现场取证与排障实录](https://zyaochen.github.io/sre-debugging-labs/)：18 起六大故障域现场破案实录、干扰假线索证伪与确定性取证引擎 `tools/forensics.py`

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | RT-00 总览：全书地图、23 篇篇目、按症状跳读的路径和与其他书的分工 |
| `book/NN-slug.md` | 第 NN 篇，文件名编号与标题里的 `RT-NN` 一致 |
| `book/assets/NN-slug/fig-KK.svg` | 配图，共 208 张，已提交在仓库里，克隆即可离线看 |
| `figures/NN-slug/KK.json` | 配图 spec：只写一句判断标题、要素、数字和来源，版式由排版引擎生成 |
| `book.json` | 篇号前缀、阶段名与校验机制阈值，由 `tools/check_book.py` 读取；检查脚本、配图构建、站点钩子和 CI 与我的其他书稿仓库共用同一份 |
| `tools/check_book.py` | 全书校验机制：标题格式、开篇与导读、内联引用与参考文献一一对应、配图标题与 spec 对齐、Runbook 清单、篇幅和禁用词 |
| `tools/build_figures.py` | 从 spec 生成 SVG；`--check` 校验已提交的 SVG 与 spec 是否一致 |
| `tools/arith.py` | 复算书里的内存、并发、客户端、异步、诊断与原生运行时算术（43 个子命令），只依赖 Python 标准库 |
| `calc/NN.py` | 每篇一个复算脚本（RT-01～RT-20 与 RT-23），正文里注明「按 `calc/NN.py` 复算」的数字和代码块输出由它打印，只依赖 Python 标准库，在仓库根目录用 `python3 calc/NN.py` 运行 |
| `tools/test_check_book.py`、`tools/test_arith.py` | 上面两个脚本的单测 |
| `mkdocs.yml`、`docs-site/` | 在线阅读站的配置、构建钩子、样式和锁定依赖 |
| `.github/workflows/` | `check.yml` 跑 ruff、单测和校验机制；`pages.yml` 构建在线版并在推送 `main` 后发布 |

## 怎么检查

```bash
python3 -m unittest discover -s tools      # check_book 与 arith 的单测
python3 -m unittest discover -s docs-site  # MkDocs 构建钩子的单测
python3 tools/check_book.py --all          # 23 篇加总览，共 24 份 Markdown 的门禁
python3 calc/01.py                         # 复算 RT-01 正文里的全部算例
python3 tools/arith.py jvmheap 4096 250    # 复算示例：4 GiB 容器、250 线程，-Xmx 上限 2109 MiB
```

最后一行输出 `non-heap fixed 1514 MiB, largest -Xmx 2109 MiB (51.5% of limit)`。它是 RT-01 里把堆上限设在容器限额以下的完整算式：先把固定开销——250 线程每线程 1 MiB 栈、元空间、代码缓存、直接内存和 GC 自身的簿记——扣掉，再留 10% 的余量。`tools/arith.py` 共收 43 个子命令（含 RT-22 速查的 39 个基础公式与 RT-23 原生编译服务 4 个公式），相同的公式也可以在你自己的容量评审里逐条复用。

CI 在每次推送和 PR 上运行 `ruff`、单测和 `check_book.py --all`，并用 `mkdocs build --strict` 构建在线版。

## 限制

- 事实只用公开来源：JDK 与运行时源码、论文、开源项目的文档与缺陷追踪，以及各家公开发布的事故复盘，正文每个事实带内联引用。书里不包含任何私有系统的未公开信息。
- 算例是示意：没有公开出处的参数都标明了「示意」，算式写在正文里，可以用 `tools/arith.py` 或该篇的 `calc/NN.py` 复算。它们不代表任何特定生产系统的读数，也不能代替压测。
- Runbook 命令上线前先演练：JVM、Go、Node.js、Envoy 与 Kubernetes 的默认值和指标名随版本变化，驱逐、转储、重启、切流这类写操作要先在测试环境核验。
- 配图的排版引擎没有随本仓开源，`tools/build_figures.py` 需要它才能重新生成 SVG；渲染好的 SVG 已全部提交在 `book/assets/` 下，阅读不受影响。

## 许可

[MIT](LICENSE)。正文引用的标准、论文和公开技术报告，版权归原作者所有。
