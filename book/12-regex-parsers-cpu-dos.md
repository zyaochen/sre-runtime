# RT-12｜客户端与协议｜正则回溯、模板与解析器 CPU 耗尽：ReDoS 机制、深嵌套载荷与安全解析保护机制

> 回溯正则、XML 实体展开、深嵌套载荷与模板/查询扇出，都会让 CPU 耗时随输入超线性增长；几十个字符或几百字节就能占满一个核数秒甚至数小时。外层请求超时无法中止已经在跑的匹配，必须在进程内按增长阶配置线性引擎、回溯预算、深度上限或节点数上限。

## 核心结论

- **多 5 个字符，耗时乘 32**：`^(a+)+$` 匹配 n 个 a 加一个 `!` 时要试 2^n 条回溯路径[[1]](https://owasp.org/www-community/attacks/Regular_expression_Denial_of_Service_-_ReDoS)。实测 CPython 3.14 上 20 个 a 用 25.2 ms。按同一单价外推，30 个 a 要 25.8 s，40 个 a 要 7.3 h。Russ Cox 2007 年的测量里，Perl 匹配一个 29 字符的串要 60 多秒[[2]](https://swtch.com/~rsc/regexp/regexp1.html)。
- **平方级也能停掉整站**：Stack Overflow 2016 年 7 月 20 日停机 34 分钟。一条帖子里约 20,000 个连续空白让去首尾空白的正则做了约 2 亿次字符检查，导致首页变慢。负载均衡恰好用首页做健康检查，随后摘除了所有服务器[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。
- **外层超时不释放 CPU**：示意算例里 16 个 worker 承接 100 req/s 的正常流量，混入每秒 0.5 个、每个占用 30 s 的慢匹配。第 28 s 起正常请求开始排队，此后每过 1 s 排队等待加长 1 s。Node.js 只有一个事件循环，一个慢匹配就会挡住其他全部请求[[4]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)。
- **线性引擎有上界，回溯引擎靠预算**：RE2、Go `regexp`、Rust `regex` 保证匹配时间与输入长度成线性[[5]](https://github.com/google/re2/blob/main/README.md)[[6]](https://pkg.go.dev/regexp)，最坏为 O(m·n)[[7]](https://docs.rs/regex/latest/regex/)，代价是不支持反向引用和环视。回溯引擎的默认预算各不相同：PCRE2 是 1000 万次[[8]](https://www.pcre.org/current/doc/html/pcre2api.html)，PHP 是 100 万次[[9]](https://www.php.net/manual/en/pcre.configuration.php)，.NET 默认不超时[[10]](https://learn.microsoft.com/en-us/dotnet/standard/base-types/best-practices-regex)。
- **解析器的安全上限写在默认值里**：783 字节的 Billion Laughs 文档展开后是 2.79 GiB，旧版 Expat 2.2.8 在实测机器上算了 111.6 s CPU。新版在 140.2 ms 内报错，靠的是 2.4.0 起默认 100 倍的放大系数上限[[11]](https://libexpat.github.io/doc/api/latest/)。JSON 的默认深度上限从 serde_json 的 128 层[[12]](https://github.com/serde-rs/json/blob/master/src/de.rs)到 Node.js 实测 5000 万层仍不报错，相差 5 个数量级。

本篇属于全书「连接与协议」维度。RT-11 讲载荷在序列化和解压时怎样放大内存，本篇沿同一条入口看 CPU：每个输入字节换来多少 CPU 时间，单个请求占住 worker 多久，以及这段占用怎样经过工作池和重试变成全体请求的排队。WAF 与边缘规则的防护在 SEC-17，本篇只讲应用进程内的正则、解析器、模板与查询，以及线性引擎的选型。

![四条路径都让 CPU 随输入超线性增长](assets/12-regex-parsers-cpu-dos/fig-01.svg)

| 章节 | 回答的线上问题 | 核心机制 | 首选工具 |
|---|---|---|---|
| 第 1 章 | 几十个字符为什么能让一次匹配跑几秒到几小时 | 嵌套量词的 2^n 路径；量词加尾部锚点的 n² 扫描 | `python3 calc/12.py`、按长度翻倍计时 |
| 第 2 章 | 每秒不到 1 个慢请求，为什么整个服务排队 | Little 定律下的 worker 占用；事件循环独占；重试放大 | `worker_pool_pinning()`、线程级 CPU 采样 |
| 第 3 章 | 换引擎、设预算还是改写正则 | Thompson NFA 的 O(m·n) 上界；各语言回溯预算的默认值 | RE2 / Go / Rust、PCRE2 match limit、.NET 超时 |
| 第 4 章 | 几百字节的 XML、几十 KiB 的 JSON、一个查询为什么能拖垮进程 | 实体展开 10^层数；递归下降解析的栈深；查询节点数 k^d | Expat 放大系数、各库深度上限、节点数上限 |
| 第 5 章 | 公开事故里这些机制是怎样出现的 | 健康检查放大、规则全球推送、单线程阻塞、栈耗尽 | 复盘原文与本篇算例 |
| 第 6 章 | 值班时按什么顺序检查 | 13 条检查项与阈值 | 命令清单 |

## 第 1 章 · 回溯引擎的最坏情况：嵌套量词是 2^n，长空白加尾部锚点是 n²

PCRE、Java `java.util.regex`、JavaScript 的 `RegExp`、Python 的 `re` 都是回溯引擎：遇到量词或分支时先选一条路往下走，失败了退回上一个选择点换一条。多数正则只有一条可行路径，回溯很少；当同一段输入能被正则的不同部分以多种方式吃掉，而整体又匹配失败时，引擎会把这些方式逐个试完，次数随输入长度按指数或多项式增长。

### 1.1 单位与口径

本篇的耗时一律指单次匹配消耗的 CPU 时间，取多次运行的最小值，不是分位数。时间单位用 ns（10^-9 s）、µs（10^-6 s）、ms、s、min、h。路径指引擎在所有选择点上做出的一组完整选择；步数指引擎执行的基本操作次数，各引擎的步数定义不同，只在同一引擎内部比较。输入长度按字符计，对 ASCII 输入等于字节数；载荷大小用 B、KiB（1 KiB = 1024 B）、MiB、GiB（1 GiB = 1024^3 B），GB 指 10^9 字节。请求速率用 req/s；worker 指处理请求的一个线程或进程，同一时刻只在一个核上执行一个匹配。

本篇的实测都在一台 Apple M4 Pro 上完成，运行时版本是 CPython 3.14.7、Node.js 26.7.0、Go 1.26.1，比较旧版 Expat 时用了系统自带的 CPython 3.9.6。实测数字只代表这台机器，换一台机器的绝对值会变，增长阶不变；`python3 calc/12.py --measure` 可以在别的机器上重测 Python 一侧的常数。

### 1.2 嵌套量词：每多一个字符，路径翻倍

看 `^(a+)+$` 匹配 n 个 a 后跟一个 `!`。内层 `a+` 和外层 `+` 都能吃掉连续的 a，同一串 a 可以切成任意多段，每段交给外层的一次迭代；结尾的 `!` 让 `$` 永远失败，引擎只好把所有切法试完。外层组可以吃掉前 L 个 a（L 从 1 到 n），前 L 个 a 的切法有 2^(L−1) 种，合计 $`2^n - 1`$ 次 `$` 测试。`python3 calc/12.py` 里的 `count_backtrack_steps()` 是一个照这个顺序回溯的模拟器，n = 4、8、12、16 时分别数出 15、255、4,095、65,535 次，与 $`2^n - 1`$ 一致。OWASP 的 ReDoS 页面用同一类输入举例：`aaaaX` 有 16 条可能路径，16 个 a 加 X 有 65536 条[[1]](https://owasp.org/www-community/attacks/Regular_expression_Denial_of_Service_-_ReDoS)。

路径数乘以每条路径的单价就是耗时。在 n = 20 和 n = 24 上实测，CPython 3.14.7 的 `re` 每条路径约 24.05 ns，Node.js 26.7.0 的 `RegExp` 约 4.7 ns。`backtrack_paths()` 用这两个单价算出下表，n ≥ 25 的行是外推（Node.js 在 n = 26 实测 324 ms，与外推值相差 3%）。

![每多 5 个 a，回溯耗时乘 32](assets/12-regex-parsers-cpu-dos/fig-02.svg)

| n | 路径数 2^n | CPython 3.14 `re` | Node.js 26 `RegExp` |
|---|---|---|---|
| 10 | 1,024 | 24.6 µs | 4.8 µs |
| 20 | 1,048,576 | 25.2 ms | 4.9 ms |
| 25 | 33,554,432 | 807.0 ms | 157.7 ms |
| 30 | 1,073,741,824（约 1.07 × 10^9） | 25.8 s | 5.0 s |
| 35 | 34,359,738,368（约 3.44 × 10^10） | 13.8 min | 2.7 min |
| 40 | 1,099,511,627,776（约 1.10 × 10^12） | 7.3 h | 86.1 min |
| 50 | 1,125,899,906,842,624 | 313 天 | 61 天 |

读这张表只需要记住一个比例：每多 1 个字符耗时翻倍，每多 5 个字符乘 $`2^5 = 32`$，每多 10 个字符乘 1,024。所以引擎快几倍改变不了量级，Node.js 的单价只有 CPython 的五分之一，表上只相当于往后挪了 2 到 3 行。2018 年的一篇论文在 Node.js 上测 `/(a+)+b/`，30 个 a 约 15 s，35 个 a 超过 8 分钟[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)，两者之比同样约为 32。同一个模式在 Go 的线性引擎上，40 个 a 实测约 2 µs，100,000 个 a 也只用 2.17 ms。

这也是「几十字节的输入让服务 CPU 满载」的量级来源：按 CPython 的单价，50 个字符对应 313 天，40 个字符已经是 7.3 h。论文作者对真实漏洞的估算是 50–60 个字符就要以年计的 CPU 时间[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。

### 1.3 平方级：量词在前，失败点在后

指数级要求正则里有嵌套或重叠的量词，平方级的条件宽松得多：一个贪婪量词后面跟着一个在长输入末尾才失败的条件。Stack Overflow 2016 年的复盘给了一个清楚的例子：简化后的 `\s+$` 匹配 20,000 个空格后跟一个非空白字符。引擎从第 1 个空格起吃到第 20,000 个，遇到非空白字符后 `$` 失败。回溯无果后它再从第 2 个空格重新开始，检查 19,999 个字符再失败，依此类推[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。总检查次数是 $`n(n+1)/2`$，n = 20,000 时为 200,010,000。复盘里写的是 20,000 + 19,999 + … + 1 = 199,990,000[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)，这个值实际等于 $`n(n-1)/2`$，复盘页面下已有读者指出这处算术偏差，两者都约为 2 亿，不影响结论。

`quadratic_trim()` 把实测换算成每次检查的单价：

| 引擎（20,000 个空格加 1 个非空白） | 实测耗时 | 每次检查 |
|---|---|---|
| CPython 3.14.7 `re`，`\s+$` | 1102.9 ms | 5.51 ns |
| Node.js 26.7.0 `RegExp`，`\s+$` | 175.9 ms | 0.88 ns |
| Go 1.26.1 `regexp`，`\s+$` | 0.53 ms | 线性引擎，不按平方计 |

复盘里的原式 `^[\s\u200c]+|[\s\u200c]+$` 在同一输入上，实测 CPython 用 1099.7 ms，与简化式相同。

平方级的耗时随长度的平方增长：长度翻倍，耗时乘 4。按 CPython 的单价，单次匹配花 10 ms 对应 1,904 个字符，100 ms 对应 6,022 个，1 s 对应 19,045 个。这组数字决定了限长能否起作用：平方级正则在限长 2,000 字符时最坏约 10 ms，限长有效；指数级正则 30 个字符就要 25.8 s，限长没有意义。2018 年那篇论文做实验时假设请求头最大 81,750 个字符，这是 Express.js 的默认值[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。把这个长度的空白交给 CPython 上的 `\s+$`，算出来是 18.4 s（推断，依据是本节的单价与平方律，假设请求头原样进入此类正则）。

同样的平方级结构也出现在 Cloudflare 2019 年的事故里。导致事故的规则里有 `.*.*=.*`，复盘用 Perl 的调试器数步数：匹配 `x=x` 要 23 步，`=` 后面跟 20 个 x 要 555 步，输入里没有 `x=`、只有 20 个 x 时要 4,067 步才确认不匹配。复盘的原话是输入变长时匹配时间超线性增长[[14]](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)。这起事故在第 5.2 节简述。

### 1.4 哪些写法危险，各占多少

能触发超线性回溯的写法有几类共同特征：量词嵌套，如 `(a+)+`、`(a*)*`；分支之间能匹配同样的字符，如 `(a|a)*`、`(\w|\d)+`；相邻的两个量词能吃同样的字符，如 `.*.*`、`\S+@\S+\.\S+`；以及量词之后跟一个对长输入才失败的条件，如尾部锚点 `$` 或一个输入里不存在的字面量。最后一类最常见，因为写的人通常只想着匹配成功的输入。

Davis 等人 2018 年对 npm 和 pypi 做了一次生态级扫描：约 1% 的去重正则是超线性的。其中 npm 上有 3,589 个，影响 13,018 个模块，占 npm 模块的 3%；pypi 上有 704 个[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)。按增长阶分，npm 的 3,589 个里指数级只有 245 个（7%），$`O(n^2)`$ 有 2,638 个（74%），$`O(n^3)`$ 有 535 个（15%）[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)。教材里总拿指数级举例，线上更常遇到的是平方级：它需要几千到几万个字符才显出影响，测试用例里的短输入看不出来，到了生产遇上一条长文本才暴露。

真实漏洞所需的输入长度跨了三个数量级。2018 年对 JavaScript 网站的研究给出了各漏洞模块达到某个延迟需要的载荷字符数：Express 依赖的 `fresh` 与 `forwarded` 要 12,000 个字符才到 100 ms、53,500 个字符到 2 s；`ua-parser-js` 只要 38 到 42 个字符就从 100 ms 走到 2 s[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。该论文第 4.9 节正文把 38 到 42 个字符归给了 `useragent`，与它自己的 Figure 10 表格不一致，本篇按表格引用。前两者是平方级的典型，后者是指数级：每多 1 个字符耗时约翻倍。

## 第 2 章 · 慢匹配怎样占满工作池：外层超时停不下已经开始的 CPU

一个跑 30 s 的匹配本身只烧一个核。它变成全站故障，要经过三步：外层超时只放弃等待，被占的 worker 不会被释放；固定大小的工作池被慢请求一点点占满，正常请求开始排队；超时后的重试又把慢请求乘上去。

### 2.1 外层超时只放弃等待

HTTP 服务器、网关和客户端上的超时，作用是让调用方不再等待，然后返回 504 或抛出超时异常。匹配本身是一次原生调用，执行它的线程要等匹配自己结束才能拿回来。Node.js 的文档把这一点写得很直白：一个客户端的 ReDoS 请求会让其他所有客户端都轮不到执行，直到这次正则匹配结束[[4]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)。.NET 的超时设在引擎内部，引擎在匹配过程中检查时限并抛出 `RegexMatchTimeoutException`。文档同时写明默认值是 `Regex.InfiniteMatchTimeout`，也就是不超时[[10]](https://learn.microsoft.com/en-us/dotnet/standard/base-types/best-practices-regex)。OWASP 的 GraphQL 防护指南对查询也有同样的提醒：超时不一定有效，它生效时恶意查询可能已经消耗了过多资源[[16]](https://cheatsheetseries.owasp.org/cheatsheets/GraphQL_Cheat_Sheet.html)。

所以本篇说的超时，指能在匹配或解析内部中止计算的那一种：.NET 的 `matchTimeout`、Ruby 的 `Regexp.timeout`、PCRE2 的 match limit、PHP 的 `backtrack_limit`。请求级超时仍然有用，它决定客户端多久放弃，但不决定 CPU 多久释放（推断，依据是上面两份官方文档对事件循环和引擎内超时的描述）。

### 2.2 16 个 worker 的算例：28 秒后正常流量开始排队

以下参数均为示意。一个服务有 16 个 worker，正常流量 100 req/s，每个请求占用 worker 20 ms；混入的慢请求每秒 0.5 个，每个占用 worker 30 s。按 Little 定律 $`L = \lambda W`$（L 是同时在处理的请求数，λ 是到达速率，W 是每个请求的占用时间），正常流量平均占 $`100 \times 0.020 = 2`$ 个 worker，慢请求占 $`0.5 \times 30 = 15`$ 个。两者合计 17 个，利用率 $`\rho = 17/16 = 1.0625`$，超过 1。

`python3 calc/12.py` 的 `worker_pool_pinning()` 给出时间线。慢请求每 2 s 来一个，每个占 30 s，第 1 个要到 t = 30 s 才释放。因此在 t = 0、4、8、12、16、20、24、28 s 时，被慢请求占住的 worker 依次是 1、3、5、7、9、11、13、15 个，剩给正常流量的是 15、13、11、9、7、5、3、1 个。第 15 个慢请求在 t = 28 s 到达，只剩 1 个 worker，少于正常流量需要的 2 个，正常请求从这时开始排队。之后每释放一个慢请求就来一个新的，占用稳定在 15 个，t = 32、36、40 s 时仍然只剩 1 个。

![每秒 0.5 个慢请求，28 秒后正常流量开始排队](assets/12-regex-parsers-cpu-dos/fig-05.svg)

1 个 worker 每秒能处理 $`1/0.020 = 50`$ 个请求，正常流量来 100 个，积压每秒增加 50 个。过载 1 s、10 s、60 s 后分别积压 50、500、3,000 个请求，新到的正常请求要等 1 s、10 s、60 s。若客户端超时是 1 s，过载 1 s 之后几乎所有正常请求都超时，而此时 CPU 监控上看到的是 16 个核里有 15 个满载，看上去像「容量不够」。

常听到的说法是「16 核几秒内全部钉死」，按这组参数算并不成立：每秒 0.5 个慢请求时 16 个 worker 从来没有被全部占住，最多 15 个。但正常流量只需要 2 个，剩 1 个就已经不够。两个临界值是：慢请求速率超过 $`(16-2)/30 = 0.467`$ req/s 时正常流量开始饿死，超过 $`16/30 = 0.533`$ req/s 时 16 个 worker 全部被占。慢请求速率更高时才是「几秒内」：1 req/s 在第 15 s 占满，5 req/s 在第 3 s 占满。

反过来，如果引擎内部有 100 ms 的时限，每个慢请求最多占 worker 0.1 s，0.5 req/s 只占 $`0.5 \times 0.1 = 0.05`$ 个 worker；攻击者把速率提高 100 倍到 50 req/s，也只占 5 个。引擎内时限把单个请求的最坏代价从 30 s 压到 0.1 s，也就把占满工作池所需的慢请求速率提高了 300 倍。

### 2.3 单事件循环：一个慢匹配挡住全部请求

Node.js 在一个线程上跑事件循环，所有请求的 JavaScript 代码轮流在这个线程上执行，正则匹配也在这个线程上[[4]](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)。相当于上一节的工作池只有 1 个 worker：一个 30 s 的匹配期间，按 100 req/s 计有 3,000 个请求在等。

2018 年那篇论文把这一点和多线程服务器做了对比：一个要匹配一小时以上的正则，要完全卡住 Apache 需要几百个这样的请求，每个占一个线程；在 Node.js 上一个请求就能让服务器停一小时[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。论文还在一个商用托管环境里做了实验：小于 4,000 字符的 `forwarded` 载荷对响应时间没有明显影响，更大的载荷能让最多 8 个请求被延迟、最长 20 s。单个 4,000 字符载荷平均只要 5.73 ms CPU，几个叠加起来就能把受害请求延迟到 20 s[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。事件循环上的累积效应在 RT-06 里有专门的度量方法（Event Loop Lag）。

Python 的 asyncio 与此同构：一个协程里同步执行的 `re` 匹配会占住所在进程的事件循环，其他协程要等它返回（推断，依据是 asyncio 单线程调度协程的模型与 RT-06 的分析）。把匹配挪到线程池里只是把 1 个 worker 换成 N 个，2.2 节的算术照样适用。

### 2.4 重试把慢请求乘上去

客户端在超时后重试，每次重试都是一次完整的匹配。2.2 节的慢请求按 3 倍重试，速率从 0.5 req/s 变成 1.5 req/s，16 个 worker 在第 10 s 被全部占满。更糟的是，被放弃的那次匹配仍在服务端跑，重试请求和原请求同时占着 worker。重试预算的算法见 CTL-07；在工作池入口按 CPU 成本做弃载见 CTL-06。

另一种放大来自健康检查。若负载均衡的健康检查也走同一个工作池或同一个慢页面，检查超时会把实例摘除，流量压到剩下的实例上，剩下的实例更快被占满。第 5.1 节 Stack Overflow 的停机就是这条路径。

## 第 3 章 · 线性引擎与回溯预算：用表达力换最坏时间上界

进程内防护有三种手段：换成没有最坏指数时间的引擎；保留回溯引擎，给单次匹配设一个预算；改写正则或干脆不用正则。三者的代价不同，适用的增长阶也不同。

### 3.1 Thompson NFA：同时跟踪所有状态

Russ Cox 2007 年的文章对比了两类实现。回溯实现一次只走一条路，失败再退回；Thompson 1968 年的方法把正则编译成 NFA，读入每个字符时同时维护所有可能所处的状态集合，状态数不超过正则长度 m，于是每个字符的工作量有上界，总时间是 O(m·n)。文章里的测量是：Perl 匹配一个 29 字符的串要 60 多秒，Thompson NFA 只要 20 µs，快了大约一百万倍[[2]](https://swtch.com/~rsc/regexp/regexp1.html)。

这个上界有代价。反向引用（如 `(cat|dog)\1`）让正则不再属于正则语言，已知最好的实现在最坏情况下也要指数时间搜索[[2]](https://swtch.com/~rsc/regexp/regexp1.html)。RE2 的原则是不支持只有回溯解法的构造，所以不支持反向引用和环视断言。它的首要保证是匹配时间与输入长度成线性[[5]](https://github.com/google/re2/blob/main/README.md)。Go 的 `regexp` 采用 RE2 的语法，保证运行时间与输入大小成线性[[6]](https://pkg.go.dev/regexp)。Rust 的 `regex` 文档也写明所有搜索的最坏时间复杂度是 O(m * n)[[7]](https://docs.rs/regex/latest/regex/)。

实测对比：`\s+$` 在 20,000 个空格上，Go 用 0.53 ms，CPython 用 1102.9 ms，相差约 2,000 倍；`^(a+)+$` 在 40 个 a 上，Go 约 2 µs，CPython 按单价外推是 7.3 h。

![线性引擎用表达力换来 O(m·n) 上界](assets/12-regex-parsers-cpu-dos/fig-03.svg)

选型上的含义：对外部输入做的正则，凡是不用反向引用和环视的，都可以放到线性引擎上跑，Go 与 Rust 默认就是。非用反向引用不可的场景很少，多数可以拆成「线性正则匹配 + 代码里比较两个捕获组」。

### 3.2 回溯引擎的预算：各语言的默认值

留在回溯引擎上时，要知道当前语言有没有引擎内的预算、默认是多少、超限后怎样报告。

- **PCRE2**：`pcre2_match()` 的主匹配循环每转一轮计数加 1，到达 match limit 就返回 `PCRE2_ERROR_MATCHLIMIT`。默认值是 1000 万，文档说这能处理除最极端情况外的所有情况。对不带锚点的模式，计数在输入的每个起始位置从 0 重新开始[[8]](https://www.pcre.org/current/doc/html/pcre2api.html)。因此 `\s+$` 这类平方级模式每个起点都有 1000 万次额度，总量不受这个上限约束（推断，依据是计数按起始位置重置）。正则开头的 `(*LIMIT_MATCH=ddd)` 只有小于调用方设定值时才生效，正则作者只能调低、不能调高[[8]](https://www.pcre.org/current/doc/html/pcre2api.html)。
- **PHP**：`pcre.backtrack_limit` 默认 1000000，`pcre.recursion_limit` 默认 100000[[9]](https://www.php.net/manual/en/pcre.configuration.php)。超限时 `preg_match` 返回 `false`，要调用 `preg_last_error()` 才能看到 `PREG_BACKTRACK_LIMIT_ERROR`。手册的示例用 `/(?:\D+|<\d+>)*[!?]/` 触发，输出 `Backtrack limit was exhausted!`[[17]](https://www.php.net/manual/en/function.preg-last-error.php)。只判断返回值是否为真的代码会把「超限」当成「不匹配」，校验类正则因此可能被绕过（推断，依据是 `false` 与 0 在弱类型判断中同为假）。
- **.NET**：默认超时是 `Regex.InfiniteMatchTimeout`，不超时。调用方可以在构造或匹配时传入 `matchTimeout`，也可以用 `AppDomain` 的 `REGEX_DEFAULT_MATCH_TIMEOUT` 设进程级默认值，超时抛 `RegexMatchTimeoutException`。从 .NET 7 起新增 `RegexOptions.NonBacktracking`，保证与输入长度成线性。文档特别说明超时和非回溯模式用来防开发者自己写出的性能问题，不是针对恶意正则的安全边界[[10]](https://learn.microsoft.com/en-us/dotnet/standard/base-types/best-practices-regex)。
- **Ruby**：3.2 起用记忆化改写了匹配算法，作者的实验里约 90% 的匹配可以在线性时间内完成。`/^a*b?a*$/` 匹配 50,000 个 a 加 x，在 3.1 上要 10 s，3.2 上只要 0.003 s，代价是每次匹配最多约 10 倍于输入长度的内存。剩下的情况（如含反向引用 `\1` 的正则）由 `Regexp.timeout` 备用保障。它是全局设置，超时抛 `Regexp::TimeoutError`，单个正则可以用 `timeout` 关键字另设[[18]](https://www.ruby-lang.org/en/news/2022/12/25/ruby-3-2-0-released/)。
- **V8 / Node.js**：V8 从 v8.8 起带一个实验性的非回溯引擎，保证线性时间。打开 `--enable-experimental-regexp_engine-on-excessive-backtracks` 后，回溯超过 `--regexp-backtracks-before-fallback` 次（默认 50,000）就切到新引擎。也可以用非标准的 `l` 标志让某个正则始终用新引擎[[19]](https://v8.dev/blog/non-backtracking-regexp)。这些都在实验标志之后，默认不开。
- **Python**：`re` 模块没有超时或回溯预算参数（推断，依据是模块接口中没有这类参数）。3.11 起支持原子组 `(?>...)` 与占有量词 `*+`、`++`、`?+`、`{m,n}+`[[20]](https://docs.python.org/3/whatsnew/3.11.html)，它们匹配后不再交还字符，可以消除特定位置的回溯。实测把 `^(a+)+$` 改成占有或原子写法后，40 个 a 的耗时降到 1 ms 以下。
- **Java**：`java.util.regex.Pattern` 支持占有量词 `X?+`、`X*+`、`X++`、`X{n,m}+` 和独立非捕获组 `(?>X)`[[21]](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/regex/Pattern.html)，同样只能逐个消除回溯点。Pattern 本身没有超时参数（推断，依据是 Pattern 的 API 文档中没有超时相关方法）。

预算和超时有一个共同前提：超限后的处理逻辑要被测试过。PHP 的 `false`、.NET 的异常、Ruby 的 `Regexp::TimeoutError` 如果没有被显式处理，要么变成 500，要么被当成不匹配放行。

### 3.3 改写、限长还是换引擎

Davis 等人把开发者修复超线性正则的做法分成三类：Trim，保留正则并限制输入长度；Revise，改写正则；Replace，换成别的实现，比如手写解析[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)。他们收集的 37 个历史修复里 Trim 8 个、Revise 18 个、Replace 11 个。作者向维护者披露问题并说明三种做法后，48 个新修复里 Trim 只有 3 个、Revise 35 个、Replace 15 个，Revise 占比从 49% 升到 73%，Trim 从 22% 降到 6%[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)。历史修复里有 1 个 Trim 把长度上限定得太宽，正则仍然可被利用，过了两年才被发现并调低；Revise 有 2 个改完仍是超线性[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)。Django 的 CVE-2018-7536 是一个例子：原式 `^\S+@\S+\.\S+$`，最终换成了一段手写的检查逻辑[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)。Stack Overflow 2016 年也是 Replace，把正则换成了子串函数[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。

按增长阶选：

- 平方级正则可以 Trim，但上限要从单价倒推。1.3 节的数字是 CPython 上 10 ms 预算对应 1,904 个字符，限长写成 100,000 就和没限一样。
- 指数级正则不能靠 Trim，30 个字符已经要 25.8 s。可以 Revise，用占有量词或原子组去掉嵌套回溯；更稳妥的是换线性引擎。
- 改写之后要有测试。判断增长阶最直接的办法是计时：把可疑输入的「重复段」加长 5 个字符，耗时乘约 32 是指数级；长度翻倍，耗时乘约 4 是平方级，乘约 2 是线性。Davis 的统计里多数历史修复没有附带测试用例[[15]](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)，修复是否有效无从回归。

在独立子进程里配合 `timeout` 测量可疑正则的增长阶，并对照线性引擎 `re2` 的耗时：

```bash
# Measure suspect backtracking growth under a hard timeout across increasing lengths
for n in 20 25 30; do
  timeout 2s python3 -c "import re, time; s='a'*$n+'X'; t=time.perf_counter(); re.match(r'(a+)+$', s); print($n, round((time.perf_counter()-t)*1000, 2), 'ms')"
done
# Verify linear-time matching with google-re2 on a 10,000-character adversarial input
timeout 2s python3 -c "import re2, time; s='a'*10000+'X'; t=time.perf_counter(); re2.match(r'(a+)+$', s); print(round((time.perf_counter()-t)*1000, 2), 'ms')"
```

## 第 4 章 · 解析器、模板与查询：实体展开、深嵌套与扇出

正则之外，还有三类组件的计算量由输入结构决定，而不由输入字节数决定：XML 解析器展开实体，递归下降解析器按嵌套深度用栈，模板引擎和 GraphQL 执行器按循环次数或扇出生成输出。它们和正则一样，资源限制必须设在组件内部。

### 4.1 XML 实体展开：783 字节算 111.6 秒

Billion Laughs 文档在 DTD 里定义实体 `lol` 为字符串 `lol`，`lol1` 引用 10 次 `lol`，`lol2` 引用 10 次 `lol1`，一直到 `lol9`，共 9 层，每层乘 10，正文只引用一次 `&lol9;`。整份文档 783 B，展开后是 $`3 \times 10^9`$ 字节，即 2.79 GiB，放大 3,831,418 倍（`python3 calc/12.py` 的 `billion_laughs()`）。

Python 文档写明，低于 2.7.2 的 Expat 可能受 Billion Laughs、二次膨胀（quadratic blowup）和超大 token 三类问题影响[[22]](https://docs.python.org/3/library/xml.html)。Expat 从 2.4.0 起内置了防护：解析输出达到激活阈值（默认 8 MiB）后，按「直接输入加间接展开的字节数除以直接输入」计算放大系数，超过默认的 100.0 就报错。文档提醒激活阈值低于 4 MiB 会破坏 DITA 1.3 文档的解析，正常小文件也观察到过整体 15,000 倍、解析中途 30,000 倍的峰值放大，因此调低放大上限时要保留足够大的激活阈值[[11]](https://libexpat.github.io/doc/api/latest/)。

实测把同一份 783 B 的文档交给两个版本的 pyexpat，只注册字符数据回调，不建树：

![783 字节的 DTD 让旧版 Expat 算了 111.6 秒](assets/12-regex-parsers-cpu-dos/fig-07.svg)

- CPython 3.9.6 自带 Expat 2.2.8：完整展开，耗时 111.6 s CPU，进程最大 RSS 只有 8.5 MiB。
- CPython 3.14.7 自带 Expat 2.7.1：140.2 ms 后报错，报错前回调收到 2,903,469 个字符，CPU 时间少了 796 倍。

旧版的 RSS 只有 8.5 MiB，这一点值得注意：流式解析不保存展开结果，内存监控看不出异常，问题完全表现为一个核满载 111.6 s。如果应用把展开结果建成 DOM 树，同一份文档还会再带来 GiB 级的内存占用，那就进入 RT-11 讨论的内存放大。

二次膨胀用另一种结构绕开嵌套：定义一个 E = 50,000 B 的大实体，在正文里引用 r = 50,000 次。每次引用 `&a;` 占 3 B，文档约 200,000 B（195 KiB），展开后 $`E \times r = 2.5 \times 10^9`$ 字节（2.33 GiB），放大 12,500 倍。它没有嵌套，按嵌套层数设限的防护拦不住；Expat 的放大系数按总字节数算，也覆盖这种结构（推断，依据是上面的放大系数定义只看字节数，不看嵌套）。

对不需要 DTD 的接口，最直接的做法是拒绝带 DOCTYPE 的文档或关闭实体展开；需要 DTD 时，确认运行时里 Expat 的版本不低于 2.7.2。Python 的 `pyexpat.EXPAT_VERSION` 能看到实际链接的版本，它跟着 Python 的构建走，与系统包管理器装的 libexpat 可能不同。

### 4.2 深嵌套：栈深由输入决定

JSON、XML、YAML 的解析器多数是递归下降：每进入一层数组或对象就多一层函数调用。嵌套深度由输入决定，每层只要 2 个字节（`[` 和 `]`），所以几十 KiB 的输入就能要求几万层调用栈。RFC 8259 明确允许实现设定最大嵌套深度[[23]](https://www.rfc-editor.org/rfc/rfc8259#section-9)，各库的默认值差别很大。`python3 calc/12.py` 的 `nesting_payload()` 按每层 2 B 算出触顶所需的载荷：

![JSON 深度默认上限从 128 层到不设限](assets/12-regex-parsers-cpu-dos/fig-08.svg)

- **serde_json**：反序列化器初始化时 `remaining_depth: 128`，超限返回 `RecursionLimitExceeded`，触顶载荷 256 B。`disable_recursion_limit` 可以关掉这个上限，文档称它用于解析任意深度的 JSON 而不考虑栈溢出[[12]](https://github.com/serde-rs/json/blob/master/src/de.rs)[[24]](https://docs.rs/serde_json/latest/serde_json/de/struct.Deserializer.html)。
- **Jackson**：2.15 起 `StreamReadConstraints` 默认最大嵌套深度 `DEFAULT_MAX_DEPTH = 1000`，超限抛 `StreamConstraintsException`，触顶载荷 2,000 B[[25]](https://github.com/FasterXML/jackson-core/blob/2.19/src/main/java/com/fasterxml/jackson/core/StreamReadConstraints.java)。发布说明指出加这个上限的原因：没有它，解析深度嵌套的 JSON 可能遇到 StackoverflowError[[26]](https://github.com/FasterXML/jackson/wiki/Jackson-Release-2.15)。
- **Go `encoding/json`**：扫描器里 `maxNestingDepth = 10000`，注释写明用来防止栈溢出[[27]](https://github.com/golang/go/blob/master/src/encoding/json/scanner.go)。这是 Go 1.15 加入的内部上限[[28]](https://go.dev/doc/go1.15)。实测 10001 层返回 `exceeded max depth`，触顶载荷 20,000 B（19.5 KiB）。
- **CPython `json`**：实测 3.14.7 在 115,819 层正常，116,698 层抛 `RecursionError: Stack overflow (used 16352 kB)`，触顶载荷 233,396 B（227.9 KiB）。系统自带的 3.9.6 在 1000 层就抛 `RecursionError`。差别来自 3.12 的改动：递归上限只作用于 Python 代码，内置函数改由另一套机制防止递归把虚拟机搞崩[[29]](https://docs.python.org/3/whatsnew/3.12.html)。升级 Python 版本让可接受的深度变成原来的 100 多倍，依赖递归上限拒绝深嵌套的代码在升级后失去了这层保护（推断，依据是两个版本的实测）。
- **Node.js `JSON.parse`**：实测 26.7.0 解析 5000 万层（100,000,000 B）仍然成功，耗时 4.3 s；1000 万层用 738 ms。它没有深度上限，只能靠请求体大小上限备用保障。

深度超限时，有上限的库返回一个可处理的错误；没有上限的库遇到栈溢出，后果取决于运行时。Go 的 goroutine 栈按需增长，`runtime/debug.SetMaxStack` 文档写明默认上限在 64 位系统上是 1 GB、32 位是 250 MB，任何 goroutine 增长栈时超过上限，程序就崩溃[[30]](https://pkg.go.dev/runtime/debug)。这种崩溃无法用 `recover` 捕获，一个请求就能让整个进程退出（推断，依据是文档用的是「程序崩溃」而不是 panic）。JVM 上是 `StackOverflowError`，能被捕获，但只针对当前线程。所以对 Go 服务，栈耗尽不是一次慢请求，是一次进程重启；第 5.4 节的公告就是一批这类问题。

### 4.3 模板：小模板渲染出大输出

Jinja 的沙箱文档写明，可以构造一个相对小的模板，渲染出非常大的输出，对应很高的 CPU 或内存消耗，应当在运行应用时限制 CPU 和内存等资源[[31]](https://jinja.palletsprojects.com/en/stable/sandbox/)。沙箱源码里对 `range` 有一个上限：`MAX_RANGE = 100000`，超出抛 `OverflowError`[[32]](https://github.com/pallets/jinja/blob/main/src/jinja2/sandbox.py)。这个上限只针对单个 `range`，两层各 10 万次的嵌套循环每层都在上限内，合起来是 $`10^{10}`$ 次迭代（推断，依据是 `MAX_RANGE` 只检查单次 `range` 调用的长度）。

所以沙箱解决的是「模板不能执行任意代码」，不保证 CPU 有界。凡是让用户提交模板的功能（邮件模板、报表模板、低代码配置），渲染要放在有 CPU 时限的独立进程里，比如用 `resource.setrlimit(RLIMIT_CPU, ...)` 或 cgroup 配额限住单次渲染，超时就杀掉进程；只靠请求超时，会回到 2.1 节的问题。

### 4.4 GraphQL：深度与扇出的乘积

GraphQL 查询每嵌套一层连接，节点数乘以该层的分页大小。设每层取 k 条、共 d 层，总节点数是 $`N(d, k) = k + k^2 + \dots + k^d`$。GitHub 的 GraphQL API 要求每个连接都带 `first` 或 `last`，取值 1–100，单次调用最多请求 500,000 个节点。文档给的两个算例分别是 550 和 22,060 个节点[[33]](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api)。

`graphql_nodes()` 用这个模型算出：

![分页各取 100 条，第 3 层就超过 50 万节点](assets/12-regex-parsers-cpu-dos/fig-06.svg)

- k = 10：d = 1 到 6 依次是 10、110、1,110、11,110、111,110、1,111,110 个节点，第 6 层超过 500,000。
- k = 100：d = 1 是 100，d = 2 是 10,100，d = 3 是 1,010,100，第 3 层就超过 50 万。
- 别名让同一个字段在一个查询里出现多次：50 个别名各请求一棵 k = 100、d = 2 的子树，合计 $`50 \times 10{,}100 = 505{,}000`$，也超过 500,000。GitHub 文档没有写别名是否计入节点上限，这一点本篇没有核实。

节点数上限是在执行前就能算出来的静态检查，执行前拒绝，不消耗 CPU。GitHub 在此之外还有执行期限制：超过 10 s 的请求会被终止并返回超时消息；次级限流规定每 60 s 实际时间内 CPU 时间不超过 90 s，其中 GraphQL 不超过 60 s[[33]](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api)。OWASP 的 GraphQL 防护指南建议对深度和数量都设上限，因为两者默认不受限，可能导致 DoS。它还指出 GraphQL 本身不支持查询超时，批处理可以把多个操作塞进一个 HTTP 请求以绕过按请求数计的限流，限流应放在业务逻辑层并结合查询成本[[16]](https://cheatsheetseries.owasp.org/cheatsheets/GraphQL_Cheat_Sheet.html)。

在测试环境核验 Expat 版本、JSON 深嵌套边界，以及线上确认单线程 CPU 满载，可直接执行：

```bash
# Check local Expat parser version and probe JSON nesting depth limits in staging
python3 -c 'import pyexpat; print(pyexpat.EXPAT_VERSION)'
timeout 2s python3 -c 'import json; d=1001; json.loads("["*d + "]"*d)'
# Identify a single thread pinned near 100% CPU during regex or parser stalls
pidstat -t -p <pid> 1 5
```

## 第 5 章 · 典型故障与公开事故：首页正则拖垮整站、WAF 规则全球推送、单线程网站被一个请求卡住与 Go 解析器栈耗尽

四个案例分别对应前四章的机制：平方级正则加健康检查放大，超线性正则加全球推送，事件循环上的单请求阻塞，深嵌套导致的栈耗尽。Cloudflare 2019 年的事故在 SEC-17 第 2.1 节已有完整复盘，这里只讲与进程内正则相关的部分。

### 5.1 【公开事故】Stack Overflow 2016：一条帖子让全站停机 34 分钟

2016 年 7 月 20 日，Stack Overflow 从 14:44 UTC 起停机 34 分钟：定位原因用了 10 分钟，写修复代码用了 14 分钟，修复上线到站点恢复可用又用了 10 分钟[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)，相对 14:44 起算分别是 +10、+24、+34 分钟。

![一条帖子让全站停机 34 分钟](assets/12-regex-parsers-cpu-dos/fig-04.svg)

直接原因是一条格式异常的帖子让一个正则在 Web 服务器上消耗了大量 CPU。这条帖子出现在首页列表里，每次渲染首页都要执行这个高耗时正则，首页响应随之变慢。负载均衡用首页做健康检查，将服务器逐个移出轮转，导致整个站点不可用[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。复盘认为，如果不是健康检查，除首页外的页面都还能访问[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。

正则是 `^[\s\u200c]+|[\s\u200c]+$`，用来去掉行首和行尾的 Unicode 空白。帖子的一行注释里有约 20,000 个连续空白字符，后面不是行尾。复盘给出的检查次数是 199,990,000，并说明这不是经典的指数级灾难性回溯，增长阶是 $`O(n^2)`$，但已经足够造成停机[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。修复是把正则换成子串函数。后续动作有三项：审计所有正则和帖子校验流程；在负载均衡上增加可以关闭健康检查的控制；写一份停机时的检查清单，因为状态通知发得比预期晚[[3]](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)。

用本篇的数字看：同样的正则和输入在实测的 CPython 上用 1099.7 ms；Stack Overflow 的运行时与实测环境不同，绝对值不能直接套用，但量级说明每次首页渲染都要占一个核约 1 s 量级（推断，依据是 1.3 节的单价与平方律）。首页是全站请求最多的页面，按 2.2 节的算术，每秒的首页请求数一旦超过 worker 数，工作池就被占满。这起事故里放大最多的环节在正则之外：健康检查走的是代价最高的页面，一个页面的问题变成了所有服务器被摘除。

### 5.2 【公开事故】Cloudflare 2019：WAF 规则里的 `.*.*=.*`

2019 年 7 月 2 日 13:42 UTC，Cloudflare 防火墙团队通过自动流程部署了一条 XSS 检测规则的小改动。规则通过全球分发系统在几秒内推到所有边缘节点，CPU 耗尽，一位负责人报告流量损失了 80%。14:07 执行全局关闭 WAF，14:09 流量和 CPU 恢复正常[[14]](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)。规则中的 `.*.*=.*` 让匹配时间随输入超线性增长，1.3 节已经引用了它的步数[[14]](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)。

与本篇相关的是两条根因。第一，一个本可以防止正则过度消耗 CPU 的保护机制，在几周前的 WAF 重构里被误删[[14]](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)，也就是 3.2 节说的引擎内预算曾经存在、后来没了。第二，后续动作里列了改用 re2 或 Rust regex 引擎，两者都有运行时保证[[14]](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)，即 3.1 节的线性引擎。规则灰度、全局开关与边缘熔断的部分见 SEC-17 第 2.1 节。

### 5.3 【公开事件·审计报告】Staicu 与 Pradel 2018：2,846 个网站里 339 个能被单请求卡住

Staicu 与 Pradel 在 USENIX Security 2018 发表的研究里，先在流行的 npm 模块中找到 25 个此前未知的 ReDoS 漏洞，再对 2,846 个基于 Node.js 的热门网站做了测试，发现其中 339 个至少存在一个可被利用的 ReDoS 漏洞[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。

受影响最多的是 Express 依赖的两个模块：`fresh` 影响 241 个网站，`forwarded` 影响 99 个；其后是 `ua-parser-js` 41 个、`useragent` 16 个、`mobile-detect` 9 个、`platform` 8 个、`charset` 3 个[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。论文观察到多数网站接受小于 10,000 字符的请求头，只有少数接受 40,000 字符，而 10,000 字符已经足以造成危害。因此网站现有的请求头长度限制不足以防住 DoS[[13]](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)。

这份研究对应第 1 章和第 2 章的两个结论。增长阶决定了限长是否有效：`fresh`、`forwarded` 这类平方级漏洞需要上万字符，请求头限长能挡住一部分；`ua-parser-js` 这类指数级漏洞 38 到 42 个字符就够，任何合理的请求头限长都挡不住。单线程决定了影响面：一个请求就能让 Node.js 进程在匹配期间不响应任何请求。论文中的测试用的是能造成可测延迟、又不至于长时间阻塞网站的载荷尺寸，339 是在这个约束下确认的数字。

### 5.4 【厂商公告】Go 1.18.4 / 1.17.12：一次发布修了 7 个栈耗尽

2022 年 7 月，Go 团队发布 1.18.4 和 1.17.12，包含 9 个安全修复，其中 7 个是栈耗尽导致的 panic[[34]](https://groups.google.com/g/golang-announce/c/nqrv9fbR0zE)：

- `compress/gzip`：读取由大量拼接的 0 长度压缩文件组成的归档（CVE-2022-30631）。
- `encoding/xml`：`Unmarshal` 到带 `any` 字段标签的嵌套结构（CVE-2022-30633）；`Decoder.Skip` 解析深度嵌套的 XML 文档（CVE-2022-28131）。
- `encoding/gob`：解码包含深度嵌套结构的消息（CVE-2022-30635）。
- `path/filepath` 与 `io/fs`：`Glob` 处理含大量路径分隔符的路径（CVE-2022-30632、CVE-2022-30630）。
- `go/parser`：解析包含深度嵌套类型或声明的 Go 源码（CVE-2022-1962）。

7 个问题的共同点是递归深度由输入决定。结合 4.2 节 `SetMaxStack` 的说明，在 Go 里这类问题的后果是整个进程退出，一个请求就够。`encoding/json` 在 1.15 就加了 10000 层的上限，XML、gob 等包到 1.18.4 才补齐。对 Go 服务，运行时版本本身就是解析安全边界的一部分：低于这两个版本、又直接解析外部 XML 或 gob 数据的服务，升级前要在入口处先限深度或限大小（推断，依据是公告列出的触发条件都是深度嵌套或大量重复）。

## 第 6 章 · Runbook：正则、解析器与模板的 CPU 耗尽排查

适用范围：CPU 满载或进程崩溃，但 GC、I/O 和下游依赖都正常。先看栈顶落在哪类组件，再按增长阶选择防护手段。以下阈值均为示意阈值，按本服务的延迟预算调整。

![先看火焰图栈顶，再按增长阶选保护机制](assets/12-regex-parsers-cpu-dos/fig-09.svg)

- [ ] **确认是单线程 CPU 型**：执行 `pidstat -t -p <pid> 1` 或 `top -H -p <pid>`。若某个线程持续 100% 超过 1 s（示意阈值），且 GC 时间占比低于 10%（示意阈值），按本章往下查；GC 占比高转 RT-01 到 RT-03。
- [ ] **看栈顶**：Python 用 `py-spy dump --pid <pid>`，JVM 用 `jstack <pid>`，原生进程用 `perf record -g -p <pid> -- sleep 30`。栈顶在 `_sre`、`java.util.regex.Pattern`、V8 的 irregexp、`pcre2_match` 属于正则；在 `XML_Parse`、`json` 递归函数属于解析器；在模板渲染或 GraphQL 执行器属于查询扇出。持续剖析的部署见 OBS-14。
- [ ] **找出输入并判定增长阶**：从访问日志取出卡住时段的请求，记录长度最大的字段。用 `python3 calc/12.py` 同样的计时方法把重复段加长 5 个字符：耗时乘约 32 为指数级，长度翻倍耗时乘约 4 为平方级。指数级直接换引擎或改写，平方级进入下一项。
- [ ] **平方级正则限长**：用 `quadratic_trim()` 的单价倒推，CPython 上 10 ms 预算对应 1,904 个字符；入参长度上限不超过倒推值（示意阈值），并在正则之前用字符串函数截断或拒绝。
- [ ] **工作池占用**：把本服务的 worker 数、正常流量、慢请求速率与时长代入 `worker_pool_pinning()`。慢请求速率超过算出的临界值（示意服务为 0.467 req/s）时，在入口按请求成本弃载（CTL-06），并检查客户端重试是否把速率乘了 3 倍。
- [ ] **事件循环延迟**：Node.js 用 `perf_hooks.monitorEventLoopDelay()`。P99 超过 100 ms（示意阈值）且与某类请求同时出现时，把该正则移到线性引擎或子进程，事件循环上不跑对外部输入的回溯正则（RT-06）。
- [ ] **引擎内预算**：PHP 查 `ini_get('pcre.backtrack_limit')` 并确认代码检查了 `preg_last_error()`。.NET 查构造 `Regex` 时是否传了 `matchTimeout`，仍为 `InfiniteMatchTimeout` 的对外正则补上 100 ms（示意阈值）。Ruby 3.2 以上设置 `Regexp.timeout`。超限分支要有测试，不能落成「不匹配即放行」。
- [ ] **换线性引擎**：统计对外部输入执行的正则里有多少用了反向引用或环视；没用的迁到 RE2、Go `regexp` 或 Rust `regex`，迁移前后用同一批语料比对匹配结果，差异为 0 再切换。
- [ ] **健康检查路径**：执行 `curl -m 2 -s -o /dev/null -w '%{time_total}' http://<host>/<health-path>`。健康检查耗时超过 100 ms（示意阈值），或它经过正则、模板、数据库时，换成只检查进程存活与依赖连通的轻量端点，并保留能临时关闭健康检查的开关（第 5.1 节）。
- [ ] **XML 解析**：运行 `python3 -c "import pyexpat; print(pyexpat.EXPAT_VERSION)"`。低于 2.7.2 时升级运行时，或对不需要 DTD 的接口拒绝带 `<!DOCTYPE` 的文档。用 783 B 的 Billion Laughs 样本在测试环境验证，1 s 内（示意阈值）没有报错就说明防护没生效。
- [ ] **JSON 深度**：在测试环境发送 `'[' * d + ']' * d`，d 取 129、1001、10001。若 d = 1001 仍然成功，按业务需要设深度上限，例如 Jackson 使用 `StreamReadConstraints.builder().maxNestingDepth(...)`。Node.js 服务则确认请求体大小上限不超过业务所需（示意 1 MiB）。
- [ ] **Go 栈耗尽**：日志里搜 `goroutine stack exceeds` 与 `fatal error: stack overflow`。出现即确认 Go 版本不低于 1.18.4 或 1.17.12，并对所有递归解析外部输入的代码加深度上限。重启次数 10 分钟内超过 3 次（示意阈值）时，先在入口按载荷大小拦截。
- [ ] **模板与 GraphQL**：用户可提交的模板放在有 `RLIMIT_CPU` 或 cgroup CPU 配额的子进程里渲染，单次超过 1 s（示意阈值）直接杀掉。GraphQL 在执行前按 $`N(d, k)`$ 计算节点数并计入别名，超过上限（GitHub 用 500,000）直接拒绝，限流按查询成本而不按请求数。

## 延伸阅读

- 本书上一篇：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md)，同一条入口上的内存放大、Jackson 与 protobuf 的读取上限。
- 本书：[RT-05｜并发与过载｜线程池、工作窃取与进程内舱壁：队列无界、父子任务死锁与上下文切换崩塌](./05-thread-pools-bulkheads.md)，把慢正则隔离到独立线程池时的舱壁设计。
- 本书：[RT-06｜并发与过载｜事件循环、协程与 GIL 并发陷阱：Event Loop Lag、异步阻塞传染与 goroutine 泄漏](./06-event-loop-async-gil.md)，事件循环延迟的度量与同步代码阻塞。
- 本书：[RT-19｜韧性与诊断｜线上内存泄漏、句柄耗尽与死锁诊断：堆转储风险、连续火焰图与低开销在线真实取证](./19-online-leak-deadlock-profiling.md)，线上取栈与连续火焰图的低开销做法。
- [SEC-17｜云原生与供应链｜应用边界防护与规则安全变更：WAF 正则回溯（ReDoS）打满 CPU、令牌桶限流、机器人对抗与规则灰度熔断](https://zyaochen.github.io/sre-security/17-waf-bot-edge-guardrails/)：Cloudflare 2019 事故的完整复盘与规则灰度。
- [CTL-06｜过载与准入｜弃载：自适应 LIFO 与 CoDel、优先级与按成本弃载、弃载点选在哪一层](https://zyaochen.github.io/sre-control/06-load-shedding/)：按 CPU 成本弃载。
- [CTL-07｜过载与准入｜重试预算与截止时间传播：重试放大算术、客户端自适应限流与 deadline 透传](https://zyaochen.github.io/sre-control/07-retry-budget-deadline/)：重试放大的算术与预算。
- [OBS-14｜持续剖析与关联｜全集群持续性能剖析：PMU 硬件采样、Frame Pointer vs DWARF/ORC/eBPF 栈回溯、JIT 符号化与低开销证明](https://zyaochen.github.io/sre-observability/14-continuous-profiling-ebpf/)：在生产上持续拿到栈顶证据。
- [SYS-11｜容器运行时｜cgroups v2 与资源配额：CPU 节流真相、Memory 水线、I/O 权重与 PSI](https://zyaochen.github.io/sre-system/11-cgroups-v2-psi/)：给模板渲染子进程设 CPU 配额。
- [NET-16｜云原生｜南北网关与东西网格：Gateway API、Envoy、Sidecar 与 Ambient Mesh](https://zyaochen.github.io/sre-network/16-gateway-service-mesh/)：网关层的请求头与请求体大小限制。

## 参考文献

[1] OWASP. Regular expression Denial of Service - ReDoS (2026) [https://owasp.org/www-community/attacks/Regular_expression_Denial_of_Service_-_ReDoS](https://owasp.org/www-community/attacks/Regular_expression_Denial_of_Service_-_ReDoS)

[2] Russ Cox. Regular Expression Matching Can Be Simple And Fast (2007) [https://swtch.com/~rsc/regexp/regexp1.html](https://swtch.com/~rsc/regexp/regexp1.html)

[3] Stack Exchange. Outage Postmortem - July 20, 2016 (2016) [https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016](https://stackstatus.tumblr.com/post/147710624694/outage-postmortem-july-20-2016)

[4] Node.js. Don't Block the Event Loop (or the Worker Pool) (2026) [https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)

[5] Google. RE2 README (2026) [https://github.com/google/re2/blob/main/README.md](https://github.com/google/re2/blob/main/README.md)

[6] The Go Authors. Package regexp (2026) [https://pkg.go.dev/regexp](https://pkg.go.dev/regexp)

[7] Andrew Gallant. Crate regex documentation (2026) [https://docs.rs/regex/latest/regex/](https://docs.rs/regex/latest/regex/)

[8] Philip Hazel. PCRE2 native API (pcre2api) (2026) [https://www.pcre.org/current/doc/html/pcre2api.html](https://www.pcre.org/current/doc/html/pcre2api.html)

[9] PHP Documentation Group. PCRE Runtime Configuration (2026) [https://www.php.net/manual/en/pcre.configuration.php](https://www.php.net/manual/en/pcre.configuration.php)

[10] Microsoft. Best practices for regular expressions in .NET (2026) [https://learn.microsoft.com/en-us/dotnet/standard/base-types/best-practices-regex](https://learn.microsoft.com/en-us/dotnet/standard/base-types/best-practices-regex)

[11] libexpat. Expat API reference (2026) [https://libexpat.github.io/doc/api/latest/](https://libexpat.github.io/doc/api/latest/)

[12] serde-rs. serde_json de.rs (2026) [https://github.com/serde-rs/json/blob/master/src/de.rs](https://github.com/serde-rs/json/blob/master/src/de.rs)

[13] Cristian-Alexandru Staicu, Michael Pradel. Freezing the Web: A Study of ReDoS Vulnerabilities in JavaScript-based Web Servers, USENIX Security (2018) [https://www.usenix.org/conference/usenixsecurity18/presentation/staicu](https://www.usenix.org/conference/usenixsecurity18/presentation/staicu)

[14] John Graham-Cumming, Cloudflare. Details of the Cloudflare outage on July 2, 2019 (2019) [https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019/)

[15] James C. Davis, Christy A. Coghlan, Francisco Servant, Dongyoon Lee. The Impact of Regular Expression Denial of Service (ReDoS) in Practice: An Empirical Study at the Ecosystem Scale, ESEC/FSE (2018) [https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf](https://davisjam.github.io/files/publications/DavisCoghlanServantLee-EcosystemREDOS-ESECFSE18.pdf)

[16] OWASP. GraphQL Cheat Sheet (2026) [https://cheatsheetseries.owasp.org/cheatsheets/GraphQL_Cheat_Sheet.html](https://cheatsheetseries.owasp.org/cheatsheets/GraphQL_Cheat_Sheet.html)

[17] PHP Documentation Group. preg_last_error (2026) [https://www.php.net/manual/en/function.preg-last-error.php](https://www.php.net/manual/en/function.preg-last-error.php)

[18] Ruby. Ruby 3.2.0 Released (2022) [https://www.ruby-lang.org/en/news/2022/12/25/ruby-3-2-0-released/](https://www.ruby-lang.org/en/news/2022/12/25/ruby-3-2-0-released/)

[19] Martin Bidlingmaier, V8. An additional non-backtracking RegExp engine (2021) [https://v8.dev/blog/non-backtracking-regexp](https://v8.dev/blog/non-backtracking-regexp)

[20] Python Software Foundation. What's New In Python 3.11 (2022) [https://docs.python.org/3/whatsnew/3.11.html](https://docs.python.org/3/whatsnew/3.11.html)

[21] Oracle. Pattern, Java SE 21 API Specification (2023) [https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/regex/Pattern.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/regex/Pattern.html)

[22] Python Software Foundation. XML Processing Modules (2026) [https://docs.python.org/3/library/xml.html](https://docs.python.org/3/library/xml.html)

[23] Tim Bray. RFC 8259: The JavaScript Object Notation (JSON) Data Interchange Format (2017) [https://www.rfc-editor.org/rfc/rfc8259#section-9](https://www.rfc-editor.org/rfc/rfc8259#section-9)

[24] serde-rs. serde_json Deserializer::disable_recursion_limit (2026) [https://docs.rs/serde_json/latest/serde_json/de/struct.Deserializer.html](https://docs.rs/serde_json/latest/serde_json/de/struct.Deserializer.html)

[25] FasterXML. jackson-core StreamReadConstraints.java, branch 2.19 (2026) [https://github.com/FasterXML/jackson-core/blob/2.19/src/main/java/com/fasterxml/jackson/core/StreamReadConstraints.java](https://github.com/FasterXML/jackson-core/blob/2.19/src/main/java/com/fasterxml/jackson/core/StreamReadConstraints.java)

[26] FasterXML. Jackson Release 2.15 (2023) [https://github.com/FasterXML/jackson/wiki/Jackson-Release-2.15](https://github.com/FasterXML/jackson/wiki/Jackson-Release-2.15)

[27] The Go Authors. encoding/json scanner.go (2026) [https://github.com/golang/go/blob/master/src/encoding/json/scanner.go](https://github.com/golang/go/blob/master/src/encoding/json/scanner.go)

[28] The Go Authors. Go 1.15 Release Notes (2020) [https://go.dev/doc/go1.15](https://go.dev/doc/go1.15)

[29] Python Software Foundation. What's New In Python 3.12 (2023) [https://docs.python.org/3/whatsnew/3.12.html](https://docs.python.org/3/whatsnew/3.12.html)

[30] The Go Authors. Package runtime/debug (2026) [https://pkg.go.dev/runtime/debug](https://pkg.go.dev/runtime/debug)

[31] Pallets. Jinja Sandbox (2026) [https://jinja.palletsprojects.com/en/stable/sandbox/](https://jinja.palletsprojects.com/en/stable/sandbox/)

[32] Pallets. jinja2/sandbox.py (2026) [https://github.com/pallets/jinja/blob/main/src/jinja2/sandbox.py](https://github.com/pallets/jinja/blob/main/src/jinja2/sandbox.py)

[33] GitHub. Rate limits and query limits for the GraphQL API (2026) [https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api)

[34] The Go Team. [security] Go 1.18.4 and Go 1.17.12 are released (2022) [https://groups.google.com/g/golang-announce/c/nqrv9fbR0zE](https://groups.google.com/g/golang-announce/c/nqrv9fbR0zE)

---

上一篇：[RT-11｜客户端与协议｜序列化、压缩与载荷放大：JSON/Protobuf 编解码开销、解压炸弹与内存瞬时翻倍](./11-serialization-payload-amplification.md) · [目录](./README.md) · 下一篇：[RT-13｜异步与工作流｜消息消费端可靠性与反压：Rebalance 风暴、提交偏移量陷阱与毒丸消息隔离](./13-message-consumer-rebalance.md)
