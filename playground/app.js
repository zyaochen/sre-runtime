/* ==========================================================================
   SRE-Runtime 手绘交互游乐场 · Modules
   8 个模块：JVM 容器预算 / GOGC 对换 / glibc arena 碎片 / 事件环阻塞 /
   无界队列 OOM / Little 定律定池 / 连接池超时壇潄 / 运行时剧场。
   数字口径取自 calc/01,02,04,05,06,09 与正文。
   ========================================================================== */
(function () {
  "use strict";

  const PG = window.PG;
  const { appState, awardBadge } = PG;
  const {
    $, esc, f1, toneVar, mkRng, hashSeed,
    sketchLine, sketchArrow, sketchRect, sketchCircle, sketchZigzag, sketchSpeechBubble,
    svgText, measureApprox, formatTs, wrapSvg,
    renderStatusCard, renderExplainer,
    setCaption, setPlaybackUI, stopPlayback,
  } = PG;

  /* =========================================================================
     TAB 0: JVM 容器预算（calc/01 xmx90_overrun + percent_table）
     ========================================================================= */

  const tabJvm = {
    limitMib: 4096, pct: 90, threads: 250,
    heap() { return this.limitMib * this.pct / 100; },
    fixed() { return this.threads * 1.0 + 256 + 240 + 512 + 256; }, // xss+meta+codecache+direct+other
    total() { return this.heap() * 1.03 + this.fixed(); },
    overrun() { return this.total() - this.limitMib; },
    render() {
      const W = 780, H = 440;
      let svg = "";
      const heap = this.heap(), total = this.total(), lim = this.limitMib;
      const x0 = 96, x1 = W - 40, yB = 330;
      const yOf = (v) => yB - (v / (lim * 1.25)) * (yB - 70);

      // container limit bar (limit)
      const wBar = 110;
      const items = [
        { icon: "🎯", label: `容器 limit`, val: lim, tone: "blue", x: x0 + 10 },
        { icon: "🧱", label: `heap ${this.pct}%`, val: heap, tone: "purple", x: x0 + 170 },
        { icon: "🧩", label: "heap×GC+非堆", val: this.fixed() + heap * 0.03, tone: "amber", x: x0 + 330 },
        { icon: "📦", label: "驻留总账", val: total, tone: total > lim ? "red" : "green", x: x0 + 490 },
      ];
      items.forEach((it, i) => {
        svg += sketchRect(it.x + 24, yOf(it.val), wBar, yB - yOf(it.val), { seed: `jv-${i}`, fill: toneVar(it.tone, "fill"), stroke: toneVar(it.tone, "stroke"), width: 2, shadow: it.icon === "📦" });
        svg += svgText(it.x + 24 + wBar / 2, yOf(it.val) - 8, it.val >= 1024 ? `${(it.val / 1024).toFixed(2)} GiB` : `${it.val.toFixed(0)} MiB`, { size: 10, mono: true, weight: 700, fill: toneVar(it.tone, "text") });
        svg += svgText(it.x + 24 + wBar / 2, yB + 18, it.label, { size: 10, weight: 700, fill: "var(--ink)" });
        svg += svgText(it.x + 24 + wBar / 2, yB + 34, it.icon, { size: 14 });
      });

      const over = this.overrun();
      svg += sketchRect(70, 358, W - 140, 74, { seed: "jv-card", fill: over > 0 ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 384, `-Xmx=${this.pct}% of ${lim}MiB：真实驻留 = ${(heap).toFixed(0)}(heap) ×1.03 + ${this.fixed().toFixed(0)}(非堆) = ${(total).toFixed(0)} MiB`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 410, over > 0 ? `已超容器 limit ${over.toFixed(0)} MiB：heap 只是「最大可允许的堆」，GC 元数据/线程/Metaspace/CodeCache/Direct Memory 都要额外付钱——OOM kill 就是这样发生的` : `驻留未超 limit，heap 留出非堆空间——堆占比 ${this.pct}% 在此容器是安全的`, { anchor: "start", size: 11.5, weight: 700, fill: over > 0 ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        over > 0
          ? `把 -Xmx 设成容器 limit 的 ${this.pct}%：heap 自己就可能要两倍（默认 DirectMemory 跟着 heap），加 GC 元数据 + 线程栈 + Metaspace + CodeCache + Direct，真实驻留已超 limit ${(over).toFixed(0)} MiB——这就是容器里 OOMKilled 却总是堆外杀的。把 heap 占拖到 60% 以下看怎么安全。`
          : `-Xmx=${this.pct}% of limit：非但 heap 未超，还为线程 / Metaspace / CodeCache / Direct 留出非堆空间。heap×「上限百分占比」和「容器真实驻留」之间隔着一整套非堆预算。`,
        over > 0
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "JVM 容器预算：heap 不是全部";
      $("stage-subtitle").textContent = "-Xmx 是 heap 的上界，不是进程驻留；非堆总能把容器打爆";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${over > 0 ? "var(--red-stroke)" : "var(--green-stroke)"}">${over > 0 ? "超 " + over.toFixed(0) + "MiB" : "安全"}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        over > 0 ? "violated" : "ok",
        "JVM 容器预算",
        over > 0 ? "OOMKilled 风险" : "在 limit 内",
        [
          { label: "容器 limit", val: `${lim} MiB`, cls: "blue" },
          { label: "-Xmx", val: `${heap.toFixed(0)} MiB (${this.pct}%)`, cls: "purple" },
          { label: "非堆固定", val: `${this.fixed().toFixed(0)} MiB`, cls: "amber" },
          { label: "总驻留", val: `${total.toFixed(0)} MiB`, cls: over > 0 ? "red" : "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>JVM 堆配额</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>容器 limit = <strong>${lim}</strong> MiB</span></div>
          <input class="ctrl-slider" type="range" min="1024" max="8192" step="512" value="${lim}" data-jv="limitMib" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>-Xmx 占 limit = <strong>${this.pct}%</strong>（默认 25%）</span></div>
          <input class="ctrl-slider" type="range" min="25" max="95" step="5" value="${this.pct}" data-jv="pct" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>线程数 = <strong>${this.threads}</strong>（每线程 ~1 MiB 栈）</span></div>
          <input class="ctrl-slider" type="range" min="100" max="500" step="10" value="${this.threads}" data-jv="threads" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么容器里 heap 只占了 60% 还是 OOMA 了？",
        `<p>JVM 进程的「驻留内存」不止是 heap：heap 可 commit 不超 -Xmx，但还得加上 GC 元数据、每线程 1MB 默认栈、Metaspace、CodeCache（JIT 编译出的原生码）、以及默认跟 heap 一样大的 Direct Memory（VM.java，未设置 MaxDirectMemorySize 时）。这些加在一起常常 > container limit，内核就把容器 OOMKill 了，而堆 dump 看起来「正常」。</p>
         <ul>
           <li><strong>JDK 默认</strong>：MaxRAMPercentage=25%、InitialRAMPercentage=1.5625%——这就是为什么 JDK 8 之前容器里 JVM 吃满宿主机。</li>
           <li><strong>本案</strong>：-Xmx=90% × 4GiB：heap 3.6GiB × 1.03 + 1.27GiB 非堆 = 4.97GiB，超 limit 0.9GiB。</li>
           <li><strong>固定钩子</strong>： -XX:MaxRAMPercentage=60%、限制线程数、显式设 MaxDirectMemorySize，NMT 或 jemalloc 现场看非堆。</li>
         </ul>`,
        "../01-jvm-memory-gc-sre/",
        "RT-01 JVM 内存与 GC"
      );

      $("controls-panel").querySelectorAll("[data-jv]").forEach((el) => {
        el.oninput = () => { this[el.dataset.jv] = Number(el.value); this.render(); };
      });
      if (over > 512) awardBadge("jvm_oom");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.limitMib = 4096; this.pct = 90; this.threads = 250; this.render(); },
  };

  /* =========================================================================
     TAB 1: GOGC 对换空间与时间（calc/02 gogc_tradeoff）
     ========================================================================= */

  const tabGogc = {
    liveMib: 1024, rootsMib: 64, allocMibS: 256, gogc: 100,
    totalHeap() { return this.liveMib * (1 + this.gogc / 100); },
    gcCpu() {
      // GC CPU share ≈ (scan work) / (heap growth window)
      const windowS = (this.totalHeap() - this.liveMib) / this.allocMibS;
      const workS = (this.liveMib + this.rootsMib * (this.gogc / 100)) / 4000; // 4GiB/s scan
      return Math.min(1, workS / Math.max(0.01, windowS));
    },
    render() {
      const W = 780, H = 440;
      let svg = "";
      const x0 = 96, x1 = W - 40, yBot = 330, yTop = 80;
      const xOf = (g) => x0 + (g / 400) * (x1 - x0);
      svg += sketchLine(x0, yBot, x1, yBot, { seed: "gg-ax", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x1, yBot + 20, "GOGC（堆新增量占活堆 %）→", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });
      svg += sketchLine(x0, yBot, x0, yTop, { seed: "gg-ay", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x0 - 8, yTop - 4, "总 heap GiB / GC CPU 占比", { anchor: "end", size: 10, mono: true, fill: "var(--ink-muted)" });

      // memory curve
      let prev = null;
      for (let g = 20; g <= 400; g += 20) {
        const m = this.liveMib * (1 + g / 100);
        const py = yBot - (m / (this.liveMib * 5)) * (yBot - yTop);
        const px = xOf(g);
        if (prev) svg += sketchLine(prev[0], prev[1], px, py, { seed: `gg-m-${g}`, stroke: "var(--blue-stroke)", width: 3, single: true });
        prev = [px, py];
      }
      svg += svgText(xOf(380), yBot - ((this.liveMib * 4.8) / (this.liveMib * 5)) * (yBot - yTop), "heap 内存（GiB）", { size: 10.5, mono: true, fill: "var(--blue-stroke)" });

      // cpu curve
      prev = null;
      for (let g = 20; g <= 400; g += 20) {
        const windowS = (this.liveMib * (1 + g / 100) - this.liveMib) / this.allocMibS;
        const workS = (this.liveMib + this.rootsMib * (g / 100)) / 4000;
        const cpu = Math.min(1, workS / Math.max(0.01, windowS));
        const px = xOf(g), py = yBot - (cpu / 1) * (yBot - yTop) * 0.9;
        if (prev) svg += sketchLine(prev[0], prev[1], px, py, { seed: `gg-c-${g}`, stroke: "var(--amber-stroke)", width: 2.6, single: true });
        prev = [px, py];
      }
      svg += svgText(xOf(340), yBot - ((this.gcCpu()) / 1) * (yBot - yTop) * 0.9 - 16, "GC CPU 占比（增量摊星）", { size: 10.5, mono: true, fill: "var(--amber-stroke)" });

      const mx = xOf(this.gogc);
      const myM = yBot - (this.totalHeap() / (this.liveMib * 5)) * (yBot - yTop);
      svg += sketchLine(mx, yTop, mx, yBot, { seed: "gg-mk", stroke: "var(--red-stroke)", width: 2, dashed: "6 4", single: true });
      svg += sketchCircle(mx, yBot - (this.gcCpu() / 1) * (yBot - yTop) * 0.9, 8, { seed: "gg-cm", fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2.4 });
      svg += svgText(mx + 10, yTop + 22, `GOGC=${this.gogc}：heap ${(this.totalHeap() / 1024).toFixed(1)} GiB、GC CPU ${(this.gcCpu() * 100).toFixed(1)}%`, { anchor: "start", size: 10.5, mono: true, weight: 700, fill: "var(--red-stroke)" });

      svg += sketchRect(70, 358, W - 140, 72, { seed: "gg-card", fill: "var(--blue-fill)", stroke: "var(--blue-stroke)", width: 2, shadow: true });
      svg += svgText(94, 384, `GOGC=${this.gogc}：活堆 ${(this.liveMib / 1024).toFixed(0)}GiB → 总 heap ${(this.totalHeap() / 1024).toFixed(1)} KiB·GC CPU ${(this.gcCpu() * 100).toFixed(1)}%`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 410, `GOGC 升高 = 省 CPU 付内存；GOGC 下降 = 省内存付 CPU——不是调优参数，是资源对换杠杆`, { anchor: "start", size: 11, weight: 700, fill: "var(--blue-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `GOGC=${this.gogc}：活堆固定 ${(this.liveMib / 1024).toFixed(0)} GiB，分配速率 ${this.allocMibS} MiB/s 下 heap 总量 ${(this.totalHeap() / 1024).toFixed(1)} GiB、GC 打 CPU ${(this.gcCpu() * 100).toFixed(1)}%。拖 GOGC 看「省内存贵 CPU」或「省 CPU 贵内存」怎么换。`,
        false
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "GOGC：一边换内存一边换 CPU";
      $("stage-subtitle").textContent = "GC 触发点不是「多大堆才好」，而是「你愿意用多少 CPU 换省内存」";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:var(--blue-stroke)">${(this.gcCpu() * 100).toFixed(1)}% CPU</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        "ok", "资源对换",
        `GC CPU ${(this.gcCpu() * 100).toFixed(1)}%`,
        [
          { label: "活堆", val: `${this.liveMib} MiB`, cls: "blue" },
          { label: "GOGC", val: `${this.gogc}%`, cls: "blue" },
          { label: "总 heap", val: `${(this.totalHeap() / 1024).toFixed(1)} GiB`, cls: "amber" },
          { label: "GC CPU", val: `${(this.gcCpu() * 100).toFixed(1)}%`, cls: "amber" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>Go 运行时</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>活堆 = <strong>${this.liveMib}</strong> MiB</span></div>
          <input class="ctrl-slider" type="range" min="128" max="4096" step="128" value="${this.liveMib}" data-gg="liveMib" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>分配速率 = <strong>${this.allocMibS}</strong> MiB/s</span></div>
          <input class="ctrl-slider" type="range" min="32" max="1024" step="32" value="${this.allocMibS}" data-gg="allocMibS" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>GOGC = <strong>${this.gogc}</strong>%（默认 100）</span></div>
          <input class="ctrl-slider" type="range" min="20" max="400" step="10" value="${this.gogc}" data-gg="gogc" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么 Go 进程 RSS 比你估的 heap 高 2-3 倍？",
        `<p>Go GC 触发点是「活堆 + GOGC% 的新增量」：活堆 1 GiB、GOGC=100，等到堆到 2 GiB 才跑——RSS 会被抜到接近 2 GiB。GOGC 每加一倍，heap 总量多活堆一倍，GC 间隔变长、GC CPU 摊平。它不是「调优参数」，是「内存换 CPU 的对换杠杆」。</p>
         <ul>
           <li><strong>GOMEMLIMIT（go1.19+）</strong>：给堆一个硬上限，把 GOGC 设大、让 runtime 主动降频 GC 而不是 OOM；容器里更受推荐。</li>
           <li><strong>案</strong>：活堆 1 GiB、分配 256 MiB/s、GOGC=100 → 2 GiB heap、GC CPU 5%↔；GOGC=200 → 3 GiB heap、CPU 3%↔——省 2% CPU 付 1 GiB。</li>
           <li><strong>错</strong>：<code>runtime.GC()</code> 强制 GC 反劣化；而是应该把 GOGC/GOMEMLIMIT 配对，让 runtime 自动选节奏.</li>
         </ul>`,
        "../02-go-runtime-gc-scheduler/",
        "RT-02 Go 运行时、GC 与调度器"
      );

      $("controls-panel").querySelectorAll("[data-gg]").forEach((el) => {
        el.oninput = () => { this[el.dataset.gg] = Number(el.value); this.render(); };
      });
      if (this.gcCpu() > 0.3) awardBadge("gogc_swap");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.liveMib = 1024; this.rootsMib = 64; this.allocMibS = 256; this.gogc = 100; this.render(); },
  };

  /* =========================================================================
     TAB 2: glibc arena 碎片化（calc/04 arena_rss_model）
     ========================================================================= */

  const tabArena = {
    cores: 32, threads: 48, liveMib: 768, burstMib: 32, arenaMax: 0, // 0 = default
    limit() { return this.arenaMax ? this.arenaMax : Math.min(this.threads, this.cores * 8); },
    highWater() {
      const a = Math.min(this.threads, this.limit());
      const extra = this.arenaMax ? Math.min(8, this.threads) * this.burstMib : a * this.burstMib;
      return this.liveMib + extra;
    },
    steady() { return this.liveMib + 0.75 * (this.highWater() - this.liveMib); },
    render() {
      const W = 780, H = 440;
      const arenas = Math.min(this.threads, this.limit());
      const hw = this.highWater(), st = this.steady();
      let svg = "";

      const x0 = 96, x1 = W - 40, yB = 330;
      const wBar = 130;
      const bars = [
        { icon: "🌊", label: "活用量", val: this.liveMib, tone: "blue", x: x0 + 30 },
        { icon: "📈", label: `高峰水位(${arenas} arena)`, val: hw, tone: "purple", x: x0 + 260 },
        { icon: "🧷", label: "稳态驻留", val: st, tone: st > this.liveMib * 1.2 ? "red" : "green", x: x0 + 490 },
      ];
      const maxV = hw * 1.2;
      bars.forEach((b, i) => {
        const h = (b.val / maxV) * 140;
        svg += sketchRect(b.x + 36, yB - h, wBar, h, { seed: `ar-${i}`, fill: toneVar(b.tone, "fill"), stroke: toneVar(b.tone, "stroke"), width: 2, shadow: i === 2 });
        svg += svgText(b.x + 36 + wBar / 2, yB - h - 8, `${b.val.toFixed(0)} MiB`, { size: 11, mono: true, weight: 700, fill: toneVar(b.tone, "text") });
        svg += svgText(b.x + 36 + wBar / 2, yB + 18, b.label, { size: 10, weight: 700, fill: "var(--ink)" });
      });

      svg += sketchRect(70, 362, W - 140, 66, { seed: "ar-card", fill: st > this.liveMib * 1.2 ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 388, `默认 arena（=${arenas} = min(线程${this.threads}, 8×core${this.cores})）让高峰水位 ${hw.toFixed(0)} MiB；稳态留 ${st.toFixed(0)} MiB（保持 ${(75).toFixed(0)}% 碎片）`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 412, st > this.liveMib * 1.2 ? `每线程各自走自己的 arena、不能互借——碎片化并发推高 RSS；MALLOC_ARENA_MAX=2 后稳态会奇住「并发数」而不是「线程数」` : `MALLOC_ARENA_MAX 把 arena 拨给并发而不是线程——碎片按「同时并发」而不是「总线程」涨`, { anchor: "start", size: 11.5, weight: 700, fill: st > this.liveMib * 1.2 ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        st > this.liveMib * 1.2
          ? `OME：默认 glibc 给每线程起自己的 arena（Mac 8×core = ${arenas} 个），48 个线程都并发 burst 时，每个 arena 的 free 不能互借——总量被推到 ${hw.toFixed(0)} MiB 高峰，稳态留 ${st.toFixed(0)} MiB。把 arenaMax 拖到 2 看「并发数」代替「线程数」的瞬间。`
          : `MALLOC_ARENA_MAX=2：arena 只起 2 个，48 线程的 burst 中心脲在同一个池里互借——碎片按「同一时刻的并发数」涨，不按线程数。稳态留 ${st.toFixed(0)} MiB，比默认 arena 少一大半。`,
        false
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "glibc malloc：arena 按线程数，碎片按线程数";
      $("stage-subtitle").textContent = "并发突刺 free 回不到 top-of-heap——容器 RSS 被 arena 碎片叠加推高";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${st > this.liveMib * 1.2 ? "var(--red-stroke)" : "var(--green-stroke)"}">${st.toFixed(0)} MiB</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        st > this.liveMib * 1.2 ? "violated" : "ok",
        "分配器驻留",
        st > this.liveMib * 1.2 ? "碎片驻留" : "可控",
        [
          { label: "默认 arena 数", val: `${arenas}`, cls: "purple" },
          { label: "MALLOC_ARENA_MAX", val: this.arenaMax === 0 ? "默认" : `${this.arenaMax}`, cls: "blue" },
          { label: "并发 burst", val: "8 并发 × 32 MiB", cls: "amber" },
          { label: "稳态驻留", val: `${st.toFixed(0)} MiB`, cls: st > this.liveMib * 1.2 ? "red" : "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>分配器配置</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>线程 = <strong>${this.threads}</strong> · 每线程 burst = <strong>${this.burstMib}</strong> MiB</span></div>
          <input class="ctrl-slider" type="range" min="8" max="96" step="8" value="${this.threads}" data-arm="threads" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>MALLOC_ARENA_MAX = <strong>${this.arenaMax === 0 ? "默认" : this.arenaMax}</strong>（0=默认）</span></div>
          <input class="ctrl-slider" type="range" min="0" max="8" step="1" value="${this.arenaMax}" data-arm="arenaMax" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么 Go/C++/JVM native 区 RSS 看起来「漏」却只是 free？",
        `<p>glibc malloc 为减少多线程竞争，默认会给每个线程一个独立的「arena」（小堆），free 内存回到的是该线程 arena 的顶部，不能跨 arena 借用。48 个线程各自在其 arena 里经历 burst 后，高峰水位 = live + 48×burst 而不是 live + 8×burst——RSS 看起来很高、其实大部分是 arena 碎片。</p>
         <ul>
           <li><strong>触发</strong>：batch 线程池周期性分配/释放、epoll 连接静类应用；容器里 RSS 到 limit 就被 OOMKill，heap dump／jcmd 往往看不出问题。</li>
           <li><strong>解法</strong>：MALLOC_ARENA_MAX=2~4——arena 只给「并发」而不是「线程」；或换成 jemalloc/tcmalloc，它们的 thread cache 结束后会把 page span 返回中央堆。</li>
           <li><strong>名义</strong>：glibc 还占 vsz_reserve 每个 arena 64 MiB（HEAP_MAX_SIZE），只是虚拟不是 RSS，但 vsz 报警要会拆。</li>
         </ul>`,
        "../04-native-allocators-offheap/",
        "RT-04 原生分配器与 off-heap"
      );

      $("controls-panel").querySelectorAll("[data-arm]").forEach((el) => {
        el.oninput = () => { this[el.dataset.arm] = Number(el.value); this.render(); };
      });
      if (st > 900) awardBadge("arena_frag");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.cores = 32; this.threads = 48; this.liveMib = 768; this.burstMib = 32; this.arenaMax = 0; this.render(); },
  };

  /* =========================================================================
     TAB 3: 事件环阻塞一个包（calc/06 pk_mixed_blocking）
     ========================================================================= */

  const tabEventLoop = {
    lam: 500, pBlock: 1, tBlock: 50, sNormal: 1,
    es() { const p = this.pBlock / 100; return (1 - p) * this.sNormal + p * this.tBlock; },
    es2() { const p = this.pBlock / 100; return (1 - p) * this.sNormal ** 2 + p * this.tBlock ** 2; },
    rho() { return this.lam / 1000 * this.es() / 1000; },
    wq() { const lam = this.lam / 1000; const rho = this.lam / 1000 * this.es() / 1000; return (lam * this.es2() / 1000) / (2 * Math.max(0.01, 1 - rho)); },
    render() {
      const W = 780, H = 440;
      const es = this.es(), es2 = this.es2(), wq = this.wq();
      const baseline = 1; // no block wq
      const lam = this.lam / 1000, bRho = lam * this.sNormal / 1000, bWq = (lam * this.sNormal ** 2 / 1000) / (2 * (1 - bRho));
      const tailTerm = (this.pBlock / 100) * this.tBlock ** 2;
      let svg = "";

      // two queues side by side
      const lanes = [
        { label: "全部 1ms 健康任务", w: bWq, tone: "green", x: 130, note: `Wq=${bWq.toFixed(2)}ms` },
        { label: `1% 事件环阻塞 ${this.tBlock}ms`, w: wq, tone: "red", x: 480, note: `Wq=${wq.toFixed(2)}ms（×${(wq / Math.max(0.01, bWq)).toFixed(0)}）` },
      ];
      const maxW = Math.max(1, wq * 1.2);
      lanes.forEach((l, i) => {
        const h = (l.w / maxW) * 200;
        svg += sketchRect(l.x, 330 - h, 170, h, { seed: `ev-${i}`, fill: toneVar(l.tone, "fill"), stroke: toneVar(l.tone, "stroke"), width: 2, shadow: i === 1 });
        svg += svgText(l.x + 85, 330 - h - 12, l.note, { size: 11.5, mono: true, weight: 700, fill: toneVar(l.tone, "text") });
        svg += svgText(l.x + 85, 348, l.label, { size: 11, weight: 700, fill: "var(--ink)" });
      });
      svg += sketchRect(70, 370, W - 140, 62, { seed: "ev-card", fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2, shadow: true });
      svg += svgText(94, 396, `${this.lam} req/s · ${this.pBlock}% 任务同步 ${this.tBlock}ms / 其余 1ms：P99 等待 ${wq.toFixed(1)}ms（×${(wq / Math.max(0.01, bWq)).toFixed(0)}）`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 420, `PK 公式里 p·T² 起决定——1% × ${this.tBlock}²ms² = ${tailTerm.toFixed(0)}，主导 Wq 而不是占比`, { anchor: "start", size: 11.5, weight: 700, fill: "var(--red-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `1% 的同步任务在事件环里只占「任务比例」1%，但按 p·T² 在 P-K 公式里是平方加权，把 P99 从 ${bWq.toFixed(2)}ms 推到 ${wq.toFixed(1)}ms——这就是为什么 Node/EventLoop 里的 JSON.parse 50MB 会把全服务 P99 拖穿。把 tBlock 拖大看 T² 统治。`,
        wq / bWq > 10
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "事件环阻塞：1% 重任务拖穿所有 P99";
      $("stage-subtitle").textContent = "FIFO + 单线程事件环把每个任务都排进「同一队列」——慢的不是「那个任务」，是「所有任务」";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${wq > 5 ? "var(--red-stroke)" : "var(--green-stroke)"}">Wq ${wq.toFixed(1)}ms</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        wq > 5 ? "violated" : "ok",
        "事件环延迟",
        `Wq ${wq.toFixed(1)} ms`,
        [
          { label: "吞吐", val: `${this.lam} req/s`, cls: "blue" },
          { label: "阻塞占比", val: `${this.pBlock}%`, cls: "red" },
          { label: "阻塞时长", val: `${this.tBlock} ms`, cls: "red" },
          { label: "P99 等", val: `${wq.toFixed(1)} ms`, cls: "red" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>事件环负载</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>吞吐 = <strong>${this.lam}</strong> req/s</span></div>
          <input class="ctrl-slider" type="range" min="100" max="1000" step="50" value="${this.lam}" data-ev="lam" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>阻塞占比 = <strong>${this.pBlock}%</strong> · 每包阻 ${this.tBlock}ms</span></div>
          <input class="ctrl-slider" type="range" min="0.5" max="5" step="0.5" value="${this.pBlock}" data-ev="pBlock" />
          <input class="ctrl-slider" type="range" min="10" max="200" step="10" value="${this.tBlock}" data-ev="tBlock" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么「只会 1% 请求」能拖出全场 P99？",
        `<p>事件环（Node/Event Loop/单线程 asyncio）把所有任务排进<strong>同一</strong>队列下线。Pollaczek-Khinchine：Wq = λE[S²]/(2(1−ρ))，其中 E[S²] 按 T² 加权——一次 50 ms 的同步任务贡献比 100 个 1ms 任务还大。</p>
         <ul>
           <li><strong>本案</strong>：500 req/s、1% × 50ms：E[S²]= 0.99×1 + 0.01×2500 = 25.99 → Wq ${wq.toFixed(1)}ms，是全部 1ms 的 ${(wq / Math.max(0.01, bWq)).toFixed(0)}×。</li>
           <li><strong>现场</strong>：Node <code>JSON.parse(50MB)</code> 会停 1.3s——这段时间所有事件都冻结；watch <code>libuv</code> event loop lag。</li>
           <li><strong>解法</strong>：同步长任务.worker_threads／子进程；JSON 流式 parse；Redis send 批量、I/O 不计算并到事件环。</li>
         </ul>`,
        "../06-event-loop-async-gil/",
        "RT-06 事件环、异步与 GIL"
      );

      $("controls-panel").querySelectorAll("[data-ev]").forEach((el) => {
        el.oninput = () => { this[el.dataset.ev] = Number(el.value); this.render(); };
      });
      if (wq > 20) awardBadge("event_queue");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.lam = 500; this.pBlock = 1; this.tBlock = 50; this.sNormal = 1; this.render(); },
  };

  /* =========================================================================
     TAB 4: 线程池 + 无界队列 OOM（calc/05 unbounded_queue）
     ========================================================================= */

  const tabPool = {
    threads: 16, serviceS: 0.02, overload: 0.1, taskKib: 16, freeHeapMib: 2048,
    mu() { return this.threads / this.serviceS; },
    growth() { return this.lamRate() - this.mu(); },
    lamRate() { return (1 + this.overload) * this.mu(); },
    tStar() { return (1.0 - this.serviceS) / (this.growth() / this.mu()); },
    memRateMibS() { return this.growth() * this.taskKib / 1024; },
    tOomS() { return this.freeHeapMib / this.memRateMibS(); },
    render() {
      const W = 780, H = 440;
      const ts = this.tStar(), tOom = this.tOomS();
      const mins = Math.max(10, Math.min(ts, tOom) * 1.4);
      let svg = "";

      const x0 = 96, x1 = W - 40, yBot = 320, yTop = 60;
      const yOf = (q) => yBot - (q / (this.growth() * mins * 1.1)) * (yBot - yTop);
      const xOf = (t) => x0 + (t / mins) * (x1 - x0);
      svg += sketchLine(x0, yBot, x1, yBot, { seed: "pq-ax", stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x1, yBot + 20, "秒 →", { anchor: "end", size: 11, mono: true, fill: "var(--ink-muted)" });
      svg += sketchLine(x0, yBot, x0, yTop, { seed: "pq-ay", stroke: "var(--ink)", width: 2, single: true });

      // queue growth curve
      let prev = null;
      for (let t = 0; t <= mins; t += mins / 30) {
        const q = this.growth() * t;
        const px = xOf(t), py = yOf(q);
        if (prev) svg += sketchLine(prev[0], prev[1], px, py, { seed: `pq-${(t * 10) | 0}`, stroke: "var(--red-stroke)", width: 2.6, single: true });
        prev = [px, py];
      }
      // timeout pointer & OOM
      const tx = xOf(ts), tm = yOf(this.growth() * ts);
      svg += sketchCircle(tx, tm, 8, { seed: "pq-ts", fill: "var(--amber-fill)", stroke: "var(--amber-stroke)", width: 2.4 });
      svg += svgText(tx + 10, tm, `t=${ts.toFixed(0)}s：第一个客户端超时`, { anchor: "start", size: 10.5, mono: true, weight: 700, fill: "var(--amber-stroke)" });
      const tOX = xOf(tOom), tOY = yOf(this.growth() * tOom);
      svg += sketchCircle(tOX, tOY, 9, { seed: "pq-o", fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2.4 });
      svg += svgText(tOX + 12, tOY, `t=${tOom.toFixed(0)}s：到 OOM`, { anchor: "start", size: 10.5, mono: true, weight: 700, fill: "var(--red-stroke)" });

      svg += sketchRect(70, 352, W - 140, 82, { seed: "pq-card", fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2, shadow: true });
      svg += svgText(94, 380, `${this.threads} 线程 × ${(this.serviceS * 1000).toFixed(0)}ms = ${this.mu().toFixed(0)} 任务/s；超载10% → 每秒涨 ${this.growth().toFixed(1)} 任务 / ${this.memRateMibS().toFixed(1)} MiB·s`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 406, `LinkedBlockingQueue 默认容量 Integer.MAX_VALUE：不拒载、不报警，用 t=${ts.toFixed(0)}s 超客户端超时、t=${tOom.toFixed(0)}s 打 OOM`, { anchor: "start", size: 11, weight: 700, fill: "var(--red-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `JDK 默认线程池 LinkedBlockingQueue 近乎无界：超载 ${(this.overload * 100).toFixed(0)}% 下每秒补 ${this.growth().toFixed(1)} 个任务进 queue，${this.memRateMibS().toFixed(1)} MiB/s 堆增长——先是客户端超时（t=${ts.toFixed(0)}s）、再是 OOM（t=${tOom.toFixed(0)}s）。把线程数拖上去看「不可载量」怎么压短窗口。`,
        false
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "无界队列：默认配置 = 默认 OOM";
      $("stage-subtitle").textContent = "LinkedBlockingQueue 默认 capacity=Integer.MAX_VALUE，超载从「可能」变「必然」";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:var(--red-stroke)">t=${tOom.toFixed(0)}s OOM</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        "violated", "无界队列分析",
        `OOM in ${tOom.toFixed(0)}s`,
        [
          { label: "服务率 μ", val: `${this.mu().toFixed(0)} 任务/s`, cls: "blue" },
          { label: "到达率 λ", val: `${this.lamRate().toFixed(0)} 任务/s (超载${(this.overload * 100).toFixed(0)}%)`, cls: "red" },
          { label: "堆增长", val: `${this.memRateMibS().toFixed(1)} MiB/s`, cls: "red" },
          { label: "首个超时", val: `t=${ts.toFixed(0)}s`, cls: "amber" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>池配置</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>线程数 = <strong>${this.threads}</strong>·每任务 ${(this.serviceS * 1000).toFixed(0)}ms</span></div>
          <input class="ctrl-slider" type="range" min="4" max="64" step="4" value="${this.threads}" data-pq="threads" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>超载 = <strong>${(this.overload * 100).toFixed(0)}%</strong> · 每任务 ${this.taskKib}KiB</span></div>
          <input class="ctrl-slider" type="range" min="5" max="50" step="5" value="${this.overload * 100}" data-pq="ovPct" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么「其实只超 10%」也会挂？",
        `<p>JDK ThreadPoolExecutor 默认 LinkedBlockingQueue（capacity=Integer.MAX_VALUE）。当到达率刚好超过服务率一点点（如 10%），队列以「λ−μ」的固定速率增长，永远不会自己收敛；直到堆被堆增长打爆或每个客户端都超时。</p>
         <ul>
           <li><strong>本案</strong>：16 线程 × 20ms = 800任务/s、λ=880，每秒增 80 任务；每任务 16KiB → 1.25 MiB/s 堆增长，26 分钟吃掉 2 GiB。</li>
           <li><strong>现场</strong>：不拒载、不打爆——一点点超载不会被推上「拒绝」这面盾，只能被堆吃掉.</li>
           <li><strong>解法</strong>：有界队列（如 LinkedBlockingQueue(1000)）+ 拒绝策略（CallerRunsPolicy／Abort）+背压到调用者；或上网络博览槽办法（bulkhead）</li>
         </ul>`,
        "../05-thread-pools-bulkheads/",
        "RT-05 线程池与包墙"
      );

      $("controls-panel").querySelectorAll("[data-pq]").forEach((el) => {
        el.oninput = () => {
          if (el.dataset.pq === "ovPct") this.overload = Number(el.value) / 100;
          else this[el.dataset.pq] = Number(el.value);
          this.render();
        };
      });
      if (tOom < 120) awardBadge("pool_oom");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.threads = 16; this.serviceS = 0.02; this.overload = 0.1; this.taskKib = 16; this.freeHeapMib = 2048; this.render(); },
  };

  /* =========================================================================
     TAB 5: Little 定律定池大小（calc/05 little_pool_size）
     ========================================================================= */

  const tabLittle = {
    rate: 800, latencyMs: 100, cpuMs: 10, cores: 8,
    little() { return this.rate * (this.latencyMs / 1000); },
    cpuView() { return this.cores * (1 + (this.latencyMs - this.cpuMs) / this.cpuMs); },
    ceiling() { return this.cores / (this.cpuMs / 1000); },
    render() {
      const W = 780, H = 440;
      const l = this.little(), cv = this.cpuView(), ceil = this.ceiling();
      let svg = "";

      const lanes = [
        { icon: "📏", name: "Little 定律 L=λW", val: `${l.toFixed(0)} 个占用线程`, note: `${this.rate} req/s × ${this.latencyMs}ms`, tone: "blue" },
        { icon: "🧮", name: "CPU 视角 N=cores(1+W/C)", val: `${cv.toFixed(0)} 线程`, note: `${this.cores}核 × 1+W(${this.latencyMs - this.cpuMs}ms)/C(${this.cpuMs}ms)`, tone: "purple" },
        { icon: "🚀", name: "极限吞吐 cores/C", val: `${ceil.toFixed(0)} req/s`, note: `${this.cores}核 / ${this.cpuMs}ms`, tone: "green" },
      ];
      lanes.forEach((la, i) => {
        const y = 90 + i * 110;
        svg += sketchRect(70, y, W - 140, 88, { seed: `lt-${i}`, fill: toneVar(la.tone, "fill"), stroke: toneVar(la.tone, "stroke"), width: 2, shadow: true });
        svg += svgText(96, y + 38, la.icon, { size: 26 });
        svg += svgText(160, y + 30, la.name, { anchor: "start", size: 13, weight: 700, fill: "var(--ink)" });
        svg += svgText(160, y + 58, la.note, { anchor: "start", size: 10.5, mono: true, fill: "var(--ink-muted)" });
        svg += svgText(W - 96, y + 54, la.val, { anchor: "end", size: 16, mono: true, weight: 700, fill: toneVar(la.tone, "text") });
      });

      svg += sketchRect(70, 418, W - 140, 22, { seed: "lt-card", fill: "var(--green-fill)", stroke: "var(--green-stroke)", width: 2 });
      svg += svgText(W / 2, 433, `两种视角必须一致：Little(L=${l.toFixed(0)}) ≈ CPU 视角（${cv.toFixed(0)}）——定池子大小不是试，是算`, { size: 11.5, weight: 700, fill: "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        `定池大小：Little 定律 L=λW=${l.toFixed(0)}、CPU 视角 N=cores×(1+W/C)=${cv.toFixed(0)}，两者必须一致。CPU 吞吐极限 ${ceil.toFixed(0)} req/s 是天花板——I/O 不是推吞吐瓶颈，CPU 是。`,
        false
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "Little 定律定池：两种视角必须合上";
      $("stage-subtitle").textContent = "L=λW（观测）与 N=cores(1+W/C)（推导）是同一个 busyness 的两面——差即错配";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:var(--green-stroke)">${l.toFixed(0)} 线程</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        "ok", "池定容",
        `N ≈ ${l.toFixed(0)}`,
        [
          { label: "Little L", val: `${l.toFixed(0)} 线程`, cls: "blue" },
          { label: "CPU 视角 N", val: `${cv.toFixed(0)} 线程`, cls: "purple" },
          { label: "W/C", val: `${((this.latencyMs - this.cpuMs) / this.cpuMs).toFixed(0)}`, cls: "amber" },
          { label: "CPU 极限", val: `${ceil.toFixed(0)} req/s`, cls: "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>工作负载</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>吞吐 = <strong>${this.rate}</strong> req/s</span></div>
          <input class="ctrl-slider" type="range" min="100" max="4000" step="100" value="${this.rate}" data-lt="rate" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>延迟 = <strong>${this.latencyMs}</strong> ms · CPU = ${this.cpuMs}ms</span></div>
          <input class="ctrl-slider" type="range" min="10" max="500" step="10" value="${this.latencyMs}" data-lt="latencyMs" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>核数 = <strong>${this.cores}</strong></span></div>
          <input class="ctrl-slider" type="range" min="4" max="64" step="4" value="${this.cores}" data-lt="cores" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么「调高线程数」并不提高吞吐？",
        `<p>线程池大小不是「越大越好」，它有两种算式必须一致：</p>
         <ul>
           <li><strong>Little 定律</strong>（观测主人）L=λW：稳定系统中在飞的请求数=吞吐×响应时间；</li>
           <li><strong>CPU 视角</strong>（推导）N=cores×U×(1+W/C)：每核需要 wrap 「计算 + 等待」的线程数。</li>
         </ul>
         <p>吞吐不被线程个数决定，被 <strong>CPU</strong> 决定：cores/C。I/O 重的请求让 W/C 变大、所需要线程变多，但 CPU 吞吐极限不变——加线程只能带来调度开销。这就是为什么 HikariCP 默认开 10-20 而不是 500。</p>`,
        "../05-thread-pools-bulkheads/",
        "RT-05 线程池与包墙"
      );

      $("controls-panel").querySelectorAll("[data-lt]").forEach((el) => {
        el.oninput = () => { this[el.dataset.lt] = Number(el.value); this.render(); };
      });
      if (l > 200) awardBadge("little_pool");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.rate = 800; this.latencyMs = 100; this.cpuMs = 10; this.cores = 8; this.render(); },
  };

  /* =========================================================================
     TAB 6: 连接池超时重试风暴（calc/09 little_pool + time_wait_churn 简化）
     ========================================================================= */

  const tabTimeout = {
    rate: 2000, slowLatencyMs: 500, poolSize: 100, timeout: 200,
    inflight() { return this.rate * this.slowLatencyMs / 1000; },
    overPool() { return Math.max(0, this.inflight() - this.poolSize); },
    backpressureMs() { return this.overPool() * (this.slowLatencyMs / 1); },
    render() {
      const W = 780, H = 440;
      const infl = this.inflight(), over = this.overPool(), bp = this.backpressureMs();
      let svg = "";

      // pool visualize
      const cols = 10, rows = Math.ceil(this.poolSize / cols);
      const sq = 16, gap = 4, ox = 100, oy = 90;
      let idx = 0;
      for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
          if (idx >= this.poolSize) break;
          const x = ox + c * (sq + gap), y = oy + r * (sq + gap);
          const busy = idx < Math.min(this.poolSize, infl);
          svg += sketchRect(x, y, sq, sq, { seed: `pt-${idx}`, fill: busy ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink-muted)", width: 1.2 });
          idx++;
        }
      }
      svg += svgText(ox + cols * (sq + gap) + 16, oy + rows * (sq + gap) / 2, `${this.poolSize} 座位`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });

      svg += sketchRect(70, 250, W - 140, 118, { seed: "pt-card", fill: over > 0 ? "var(--red-fill)" : "var(--green-fill)", stroke: "var(--ink)", width: 2, shadow: true });
      svg += svgText(94, 278, `${this.rate} req/s × ${this.slowLatencyMs}ms（慢依赖）= ${infl.toFixed(0)} 在飞，pool ${this.poolSize} → ${over > 0 ? `缺 ${over.toFixed(0)}位，每请求额外等 ${bp.toFixed(0)}ms` : "仍有富余"}`, { anchor: "start", size: 12, mono: true, weight: 700, fill: "var(--ink)" });
      svg += svgText(94, 304, `客户端 timeout ${this.timeout}ms 比服务端 ${this.slowLatencyMs}ms 短 → 不等服务端返回就重试，把压力 ×N 场潄上游`, { anchor: "start", size: 11, fill: "var(--ink)" });
      svg += svgText(94, 334, over > 0 ? "✗ 重试风暴：下游慢 + 池满 + 短超时 = 自食加更之压" : "✓ 池未饱和：不再自食加压", { anchor: "start", size: 11.5, weight: 700, fill: over > 0 ? "var(--red-text)" : "var(--green-text)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(
        over > 0
          ? `${this.rate} req/s 请求下游 P99 ${this.slowLatencyMs}ms：在飞 ${infl.toFixed(0)}，连接池 ${this.poolSize} 不够，新请求排队 ${bp.toFixed(0)}ms。客户端 timeout ${this.timeout}ms 比 P99 短，它等不到结果就重试——重试本身又把负载推高，形成自食压。把池 size 拖大看怎么解除。`
          : `连接池 ${this.poolSize} 还够接，在飞 ${infl.toFixed(0)} 个。把下游延迟拖长或池 size 调小看线程饱和与重试风暴。`,
        over > 0
      );
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "连接池 + 超时：自食压力的送达";
      $("stage-subtitle").textContent = "downstream 慢 → 在飞超池 → 客户端超时重试 → 又抬高负载";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${over > 0 ? "var(--red-stroke)" : "var(--green-stroke)"}">${over > 0 ? "重试风暴" : "正常"}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        over > 0 ? "violated" : "ok",
        "连接池压力",
        over > 0 ? `缺 ${over.toFixed(0)}位` : "未饱和",
        [
          { label: "吞吐", val: `${this.rate} req/s`, cls: "blue" },
          { label: "下游 P99", val: `${this.slowLatencyMs} ms`, cls: "red" },
          { label: "在飞", val: `${infl.toFixed(0)}`, cls: "amber" },
          { label: "池 size", val: `${this.poolSize}`, cls: "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>调用及池</span></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>吞吐 = <strong>${this.rate}</strong> req/s</span></div>
          <input class="ctrl-slider" type="range" min="500" max="5000" step="100" value="${this.rate}" data-pt="rate" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>下游 P99 = <strong>${this.slowLatencyMs}</strong> ms</span></div>
          <input class="ctrl-slider" type="range" min="50" max="2000" step="50" value="${this.slowLatencyMs}" data-pt="slowLatencyMs" /></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>连接池 = <strong>${this.poolSize}</strong> · 客户端超时 ${this.timeout}ms</span></div>
          <input class="ctrl-slider" type="range" min="10" max="500" step="10" value="${this.poolSize}" data-pt="poolSize" /></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么下游一慢，连接池就「反向反馈」加重？",
        `<p>下游变慢 → 在飞连接占住更久（Little: λ×W）→ 连接池被占满 → 新请求排队 → 客户端超时（比服务端 P99 更短） → 重试 -> 加重负载。重试的善意在没有预算与背部压力的情况下变成了<strong>自食加更之压</strong>。</p>
         <ul>
           <li><strong>本案</strong>：2000 req/s × 500ms = 1000 在飞、池 100：缺 900 位；客户端 200ms 超时重试 → 每原请求多自推 ~5× 请求量（匹配下游）。</li>
           <li><strong>切断</strong>：客户端重试预算（≤10% 总请求）、指数后退 + jitter、下游 bulkhead 池限并发、下游用 deadline 传递.</li>
           <li><strong>监控</strong>：池 in-use %、queue wait、retry ratio、超时触发次数——这四个是一根绳上的不同环节.</li>
         </ul>`,
        "../09-http-grpc-client-pooling/",
        "RT-09 HTTP/gRPC 客户端与池化"
      );

      $("controls-panel").querySelectorAll("[data-pt]").forEach((el) => {
        el.oninput = () => { this[el.dataset.pt] = Number(el.value); this.render(); };
      });
      if (over > this.poolSize) awardBadge("retry_storm");
    },
    next() {}, prev() {}, seek() {},
    reset() { stopPlayback(); this.rate = 2000; this.slowLatencyMs = 500; this.poolSize = 100; this.timeout = 200; this.render(); },
  };

  /* =========================================================================
     TAB 7: 运行时时间剧场
     ========================================================================= */

  const tabTheater = {
    sel: 3,
    items: [
      { icon: "🧱", name: "JVM 内存预算", tab: 0, tone: "red", line: "heap 不是全部" },
      { icon: "⚖", name: "GOGC 对换", tab: 1, tone: "blue", line: "用 CPU 换内存" },
      { icon: "🧩", name: "malloc arena", tab: 2, tone: "purple", line: "线程数写进碎片" },
      { icon: "⏳", name: "事件环阻塞", tab: 3, tone: "amber", line: "1% 能拖全场" },
      { icon: "🚧", name: "线程池无界队列", tab: 4, tone: "green", line: "默认 = 默认 OOM" },
      { icon: "📏", name: "Little 定池", tab: 5, tone: "teal", line: "两种视角必须合上" },
      { icon: "🔁", name: "连接池超时", tab: 6, tone: "red", line: "重试自食加更" },
    ],
    render() {
      const W = 780, H = 460;
      let svg = "";
      const x0 = 80, x1 = W - 60, y = 130;
      svg += sketchLine(x0, y, x1, y, { seed: "rt-ax", stroke: "var(--ink)", width: 2.4, single: true });
      svg += sketchArrow(x1 - 20, y, x1, y, { seed: "rt-ax-a", stroke: "var(--ink)", width: 2, single: true });
      this.items.forEach((it, i) => {
        const x = x0 + (i / (this.items.length - 1)) * (x1 - x0);
        const up = i % 2 === 0;
        const yy = up ? y - 40 : y + 40;
        const active = i === this.sel;
        svg += sketchLine(x, y, x, yy + (up ? 10 : -10), { seed: `rt-t-${i}`, stroke: active ? toneVar(it.tone, "stroke") : "var(--paper-border)", width: active ? 2.6 : 1.6 });
        svg += sketchCircle(x, yy, active ? 17 : 12, { seed: `rt-c-${i}`, fill: active ? toneVar(it.tone, "fill") : "var(--paper-card)", stroke: toneVar(it.tone, "stroke"), width: active ? 2.6 : 2, shadow: active });
        svg += svgText(x, yy + 3, it.icon, { size: active ? 14 : 11 });
        svg += `<g class="svg-clickable" data-rt="${i}"><circle cx="${x}" cy="${yy}" r="22" fill="transparent"/></g>`;
        svg += svgText(x, yy + (up ? -24 : 24), it.name, { size: 10.5, weight: 700, fill: active ? toneVar(it.tone, "text") : "var(--ink-muted)" });
      });
      const m = this.items[this.sel];
      svg += sketchRect(80, 230, W - 160, 140, { seed: "rt-card", fill: toneVar(m.tone, "fill"), stroke: toneVar(m.tone, "stroke"), width: 2.4, shadow: true });
      svg += svgText(W / 2, 268, `${m.icon} ${m.name}`, { size: 20, hand: true, weight: 800, fill: toneVar(m.tone, "text") });
      svg += svgText(W / 2, 300, m.line, { size: 13, fill: "var(--ink)" });
      svg += svgText(W / 2, 332, "点上方里程碑切换，或下方按钮直达对应实验", { size: 11.5, mono: true, fill: toneVar(m.tone, "stroke") });
      svg += `<g><rect x="${W / 2 - 190}" y="${H - 42}" width="380" height="30" rx="8" fill="var(--paper-card)" stroke="${toneVar(m.tone, "stroke")}" stroke-width="2"/>`;
      svg += svgText(W / 2, H - 22, "七个运行时课题：heap、arena、事件环、池化", { size: 12, weight: 700, fill: "var(--ink)" });
      svg += `</g>`;

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(`选中「${m.name}」：${m.line}。`, "运行时问题不在「代码写错了」，而在「语言/container 的默认假设没校准」。");
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = "SRE-Runtime 时间剧场：默认假设的校准";
      $("stage-subtitle").textContent = "heap、GOGC、malloc arena、事件环、池化——每个实验揭开一个被默认假设藏起来的行为";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${toneVar(m.tone, "stroke")}">${m.name}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard("ok", "运行时主线", "7 个实验",
        [
          { label: "当前选中", val: m.name, cls: m.tone },
          { label: "主线", val: m.line, cls: "" },
          { label: "直达实验", val: `Tab ${m.tab + 1}`, cls: "blue" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>进入实验</span></div>
        <div class="ctrl-group"><div class="btn-row">
          <button class="action-btn" data-rt-go="${m.tab}" type="button">打开「${esc(m.name)}」实验 →</button>
        </div></div>
        <div class="ctrl-group"><div class="ctrl-label"><span>点上方任一里程碑圆点切换选中</span></div></div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "为什么按「语言/运行时默认」来排？",
        `<p>运行时/应用 SRE 的事故并不是「都是代码 bug」，而是「JVM heap、GOGC、glibc arena、事件环、线程池默认容量、连接池超时」这些语言或容器的默认假设与实际流量/容器户型不匹配。SRE-Runtime 这门课就是把这些默认摆到明面上、让它们可估、可调、可观测。</p>
         <ul>
           <li><strong>内存</strong>：JVM 容器预算 + glibc arena 碎片；</li>
           <li><strong>GC/事件环</strong>：GOGC 对换 + 事件环 PK 公式；</li>
           <li><strong>池化/限流</strong>：无界队列默认 OOM + Little 定池 + 连接池超时重试风暴。</li>
         </ul>`,
        "../README/",
        "SRE-Runtime 全书地图"
      );

      $("stage-host").querySelectorAll("[data-rt]").forEach((g) => { g.onclick = () => { this.sel = Number(g.dataset.rt); this.render(); }; });
      $("controls-panel").querySelectorAll("[data-rt-go]").forEach((b) => { b.onclick = () => { PG.switchTab(Number(b.dataset.rtGo)); }; });
      awardBadge("runtime_map");
    },
    next() { this.sel = (this.sel + 1) % this.items.length; this.render(); },
    prev() { this.sel = (this.sel - 1 + this.items.length) % this.items.length; this.render(); },
    seek(i) { this.sel = i % this.items.length; this.render(); },
    reset() { stopPlayback(); this.sel = 3; this.render(); },
  };

  /* -- Badges & boot ----------------------------------------------------------- */


  /* =========================================================================
     TAB 09: 前沿新章交互实验台（数字口径 100% 取自对应章节 calc/NN.py 实跑）
     ========================================================================= */
  const FRONTIER_SCENARIOS = [
  {
    "id": "rt23",
    "chapter": "RT-23",
    "href": "../23-cpp-rust-native-service-sre/",
    "name": "Tokio 16 核池被同步阻塞占据后的 P99 悬崖（calc/23.py）",
    "xLabel": "被同步阻塞占据的 Worker 数 k（共 16 核）",
    "yLabel": "异步任务排队 P99 (ms)",
    "xMin": 0,
    "xMax": 6,
    "xStep": 1,
    "xDefault": 5,
    "critX": 5,
    "critNote": "k=6 触发饱和发散",
    "riskName": "直接混跑阻塞任务 P99 (ms)",
    "safeName": "隔离至 spawn_blocking (ms)",
    "xs": [
      0,
      1,
      2,
      3,
      4,
      5,
      6
    ],
    "riskYs": [
      0.29,
      0.47,
      0.71,
      1.12,
      1.9,
      4.22,
      18.0
    ],
    "safeYs": [
      0.29,
      0.29,
      0.29,
      0.29,
      0.29,
      0.29,
      0.29
    ],
    "unit": "ms",
    "blurb": "M=16、λ=10,000 req/s：只要 5 个 Worker 被同步锁/JSON 阻塞，P99 即飙升 14.51 倍至 4.22ms；k≥6 直接饱和发散。"
  }
];

  function interpSeries(xs, ys, x) {
    if (x <= xs[0]) return ys[0];
    if (x >= xs[xs.length - 1]) return ys[ys.length - 1];
    for (let i = 0; i < xs.length - 1; i++) {
      if (x >= xs[i] && x <= xs[i + 1]) {
        const t = (x - xs[i]) / (xs[i + 1] - xs[i]);
        return ys[i] + t * (ys[i + 1] - ys[i]);
      }
    }
    return ys[ys.length - 1];
  }

  const tabFrontier = {
    scenIdx: 0,
    x: FRONTIER_SCENARIOS[0].xDefault,
    render() {
      const s = FRONTIER_SCENARIOS[this.scenIdx % FRONTIER_SCENARIOS.length];
      if (this.x < s.xMin || this.x > s.xMax) this.x = s.xDefault;
      const W = 780, H = 430;
      const x0 = 74, x1 = W - 46, y0 = 64, y1 = 286;
      const allYs = [...s.riskYs, ...s.safeYs];
      const minY = Math.min(0, ...allYs);
      const maxY = Math.max(...allYs) * 1.12 || 1;
      const px = (xv) => x0 + ((xv - s.xMin) / (s.xMax - s.xMin)) * (x1 - x0);
      const py = (yv) => y1 - ((yv - minY) / (maxY - minY)) * (y1 - y0);

      let svg = "";
      svg += svgText(W / 2, 24, `${s.chapter} · ${s.name}`, { size: 13.5, weight: 800, fill: "var(--ink)" });
      svg += sketchLine(x0, y1, x1, y1, { seed: `fr-ax-${s.id}`, stroke: "var(--ink)", width: 2, single: true });
      svg += sketchLine(x0, y1, x0, y0, { seed: `fr-ay-${s.id}`, stroke: "var(--ink)", width: 2, single: true });
      svg += svgText(x0 - 10, y0 - 6, s.yLabel, { size: 10, mono: true, fill: "var(--ink-muted)", anchor: "end" });
      svg += svgText((x0 + x1) / 2, y1 + 24, s.xLabel, { size: 10.5, mono: true, fill: "var(--ink-muted)" });

      // 临界参考虚线（不用 sketchZigzag，用标准虚线 + 圆点）
      const cx = px(s.critX);
      svg += sketchLine(cx, y1, cx, y0, { seed: `fr-cr-${s.id}`, stroke: "var(--amber-stroke)", width: 1.8, dashed: "6 4", single: true });
      svg += svgText(Math.min(x1 - 54, Math.max(x0 + 54, cx)), y0 + 10, s.critNote, { size: 10, mono: true, weight: 700, fill: "var(--amber-text)" });

      // 风险曲线（红）与稳态/治理曲线（绿）
      for (let i = 0; i < s.xs.length - 1; i++) {
        svg += sketchLine(px(s.xs[i]), py(s.riskYs[i]), px(s.xs[i + 1]), py(s.riskYs[i + 1]), { seed: `fr-r-${s.id}-${i}`, stroke: "var(--red-stroke)", width: 2.8 });
        svg += sketchLine(px(s.xs[i]), py(s.safeYs[i]), px(s.xs[i + 1]), py(s.safeYs[i + 1]), { seed: `fr-g-${s.id}-${i}`, stroke: "var(--green-stroke)", width: 2.4, dashed: "6 4" });
      }
      const curRisk = interpSeries(s.xs, s.riskYs, this.x);
      const curSafe = interpSeries(s.xs, s.safeYs, this.x);
      const curPx = px(this.x);
      svg += sketchLine(curPx, y1, curPx, y0, { seed: `fr-cur-${s.id}`, stroke: "var(--blue-stroke)", width: 2, dashed: "4 4", single: true });
      svg += sketchCircle(curPx, py(curRisk), 7, { seed: `fr-pr-${s.id}`, fill: "var(--red-fill)", stroke: "var(--red-stroke)", width: 2.4, shadow: true });
      svg += sketchCircle(curPx, py(curSafe), 6, { seed: `fr-pg-${s.id}`, fill: "var(--green-fill)", stroke: "var(--green-stroke)", width: 2.2 });

      // 图例 + 底栏判词
      svg += sketchLine(x0 + 10, y1 + 48, x0 + 38, y1 + 48, { seed: `fr-lr-${s.id}`, stroke: "var(--red-stroke)", width: 2.8, single: true });
      svg += svgText(x0 + 46, y1 + 52, `${s.riskName}: ${curRisk.toFixed(2)}${s.unit}`, { size: 10.5, mono: true, fill: "var(--red-text)", anchor: "start" });
      svg += sketchLine(W / 2 + 10, y1 + 48, W / 2 + 38, y1 + 48, { seed: `fr-lg-${s.id}`, stroke: "var(--green-stroke)", width: 2.4, dashed: "5 3", single: true });
      svg += svgText(W / 2 + 46, y1 + 52, `${s.safeName}: ${curSafe.toFixed(2)}${s.unit}`, { size: 10.5, mono: true, fill: "var(--green-text)", anchor: "start" });

      const crossed = this.x >= s.critX;
      svg += sketchRect(x0, y1 + 72, x1 - x0, 44, {
        seed: `fr-box-${s.id}`,
        fill: crossed ? "var(--red-fill)" : "var(--green-fill)",
        stroke: crossed ? "var(--red-stroke)" : "var(--green-stroke)",
        width: 1.8, shadow: true, rx: 8,
      });
      svg += svgText((x0 + x1) / 2, y1 + 98, crossed ? `⚠ 参数 ${this.x} 已跨过临界区（${s.critNote}）· 对比红/绿曲线落差` : `✓ 参数 ${this.x} 尚处安全区 · 继续向右拖动可触发临界拐点`, {
        size: 11.5, weight: 800, fill: crossed ? "var(--red-text)" : "var(--green-text)",
      });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(s.blurb, crossed);
      setPlaybackUI(0, 0, false);
      $("stage-title").textContent = `${s.chapter} · ${s.name}`;
      $("stage-subtitle").textContent = "前沿补篇可拖参数实验室 · 红线无治理 vs 绿线护栏口径（全部源自 calc/ 实算）";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${crossed ? "var(--red-stroke)" : "var(--green-stroke)"}">${s.chapter}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        crossed ? "violated" : "ok",
        crossed ? "已跨临界拐点" : "处于稳态安全区",
        `${s.chapter} · x=${this.x}`,
        [
          { label: s.riskName, val: `${curRisk.toFixed(2)}${s.unit}`, cls: "red" },
          { label: s.safeName, val: `${curSafe.toFixed(2)}${s.unit}`, cls: "green" },
          { label: "临界阈值", val: s.critNote, cls: "blue" },
        ]
      );
      if (crossed) awardBadge("frontier_lab");

      const scenButtons = FRONTIER_SCENARIOS.length > 1
        ? `<div class="ctrl-group"><div class="ctrl-label"><span>切换前沿新章场景</span></div><div class="seg-control">${FRONTIER_SCENARIOS.map((sc, i) => `<button class="seg-btn ${i === this.scenIdx ? "active" : ""}" data-fr-sc="${i}" type="button">${esc(sc.chapter)}</button>`).join("")}</div></div>`
        : "";
      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>前沿新章参数调节</span></div>
        ${scenButtons}
        <div class="ctrl-group">
          <div class="ctrl-label"><span>${esc(s.xLabel)} = <strong>${this.x}</strong></span></div>
          <input type="range" id="fr-slider" min="${s.xMin}" max="${s.xMax}" step="${s.xStep}" value="${this.x}" style="width:100%" />
        </div>
      `;
      $("controls-panel").querySelectorAll("[data-fr-sc]").forEach((b) => {
        b.onclick = () => {
          this.scenIdx = Number(b.dataset.frSc);
          this.x = FRONTIER_SCENARIOS[this.scenIdx].xDefault;
          this.render();
        };
      });
      const sl = $("fr-slider");
      if (sl) sl.oninput = () => { this.x = Number(sl.value); this.render(); };

      $("explainer-panel").innerHTML = renderExplainer(
        `${s.chapter} 为什么必须用定量曲线卡红线？`,
        `<p>${esc(s.blurb)}</p>`,
        s.href,
        `阅读 ${s.chapter} 完整正文章节`
      );
    },
    next() { stopPlayback(); },
    prev() { stopPlayback(); },
    seek() {},
    reset() {
      const s = FRONTIER_SCENARIOS[this.scenIdx % FRONTIER_SCENARIOS.length];
      this.x = s.xDefault;
      this.render();
    },
  };

  const BADGES = {
    jvm_oom: { icon: "🧱", name: "走出 heap 能 90%", desc: "让 -Xmx 90% 的容器 limit 被真实驻留打穿" },
    gogc_swap: { icon: "⚖", name: "GOGC 满摆", desc: "让 GC CPU 超 30% 看对换杠杆" },
    arena_frag: { icon: "🧩", name: "碎片驻留", desc: "默认 arena 上线程 burst 留超 900 MiB 碎片" },
    event_queue: { icon: "⏳", name: "1% 拖 20ms", desc: "让 P99 等待超 20ms" },
    pool_oom: { icon: "🚧", name: "默认 OOM", desc: "无界队列两分钟内堆爆" },
    little_pool: { icon: "📏", name: "批 200 线程", desc: "Little 定律推出超 200 在飞线程" },
    retry_storm: { icon: "🔁", name: "推一倍负载", desc: "连接池缺位超过池本身" },
    runtime_map: { icon: "🗺", name: "运行时地图", desc: "打开运行时时间剧场看全书结构" },
    frontier_lab: { icon: "🦀", name: "原生运行时通关", desc: "在 RT-23 实验台把 Tokio Worker 推至阻塞饱和拐点" },
  };

  const TABS = [tabJvm, tabGogc, tabArena, tabEventLoop, tabPool, tabLittle, tabTimeout, tabTheater, tabFrontier];

  const TAB_STATE_FIELDS = {
    0: ["limitMib", "pct", "threads"],
    1: ["liveMib", "rootsMib", "allocMibS", "gogc"],
    2: ["cores", "threads", "liveMib", "burstMib", "arenaMax"],
    3: ["lam", "pBlock", "tBlock", "sNormal"],
    4: ["threads", "serviceS", "overload", "taskKib", "freeHeapMib"],
    5: ["rate", "latencyMs", "cpuMs", "cores"],
    6: ["rate", "slowLatencyMs", "poolSize", "timeout"],
    7: ["sel"],
    8: ["scenIdx", "x"],
  };

  PG.boot({
    book: { slug: "sre-runtime", title: "SRE-Runtime", siteTitle: "SRE-Runtime", home: "../" },
    tabs: TABS,
    badges: BADGES,
    stateFields: TAB_STATE_FIELDS,
  });
})();
