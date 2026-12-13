#!/usr/bin/env python3
"""RT-19 线上内存泄漏、句柄耗尽与死锁诊断：可复算算例。

用法：
    python3 calc/19.py            # 打印正文与配图用到的全部算例数字
    python3 calc/19.py --measure  # 重跑实测：JDK 堆转储、V8 堆快照、Go CPU 剖析开销

只用标准库。--measure 需要 PATH 里有 java/javac/jcmd（JDK 21+，-parallel 需 JDK 22+）、
node 与 go；缺哪个就跳过哪一项。正文实测环境：Apple M4 Pro（14 核，48 GiB），
OpenJDK 26.0.2（G1），Node.js v26.7.0，Go 1.26.1，Python 3.9.6；单次运行有波动，
正文取 3 次的中位数。

单位：MiB = 2^20 字节，GiB = 2^30 字节；STW 指 safepoint 内停顿（HeapDumper 一次
VM 操作的 "At safepoint" 时长），不含触发前的 Full GC；RSS 为进程常驻集。
"""

import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

# ---------------------------------------------------------------------------
# 实测常数（来自 --measure，JDK 26.0.2 / G1；存活数据为 1 KiB 随机字节数组 + HashMap）
# ---------------------------------------------------------------------------
LIVE_MIB = 2048            # 实测存活数据量
FILE_MIB_PLAIN = 2106      # 不压缩 hprof 文件大小（3 次中位数）
FILE_MIB_GZ1 = 2002        # -gz=1 文件大小：随机字节几乎压不动
STW_MS_PLAIN = 1086        # 不压缩，HeapDumper safepoint 时长中位数（另一轮 3 次中位数为 752 ms）
STW_MS_GZ1 = 6584          # -gz=1，随机字节几乎不可压缩，属压缩最坏情况
STW_MS_PAR4 = 992          # -parallel=4，不压缩
STW_MS_GZ1_PAR4 = 8371     # -gz=1 -parallel=4
FULLGC_MS_RANGE = (58, 79)  # 2 GiB 档转储前 "Heap Dump Initiated GC" 的 Full GC 时长（各组中位数范围）
# 1 GiB 档（同一轮）：不压缩 / -gz=1 / -parallel=4 / -gz=1 -parallel=4
STW_MS_1G = (520, 3208, 249, 4013)
# 进程 RSS：转储前 -> 转储期间峰值（MiB），不压缩
RSS_1G = (1361, 1419)
RSS_2G = (2212, 2326)

# 磁盘写入带宽：示意，代表一块普通云盘；实测机器为本地 NVMe，写入被页缓存吸收
DISK_MIB_S = 250

# Node.js v26.7.0 v8.writeHeapSnapshot 实测（小对象堆，3 档）
NODE_SNAP = [
    # heapUsed MiB, 快照前 RSS MiB, 峰值 RSS MiB, 阻塞 s, 文件 MiB
    (170, 250, 2766, 4.26, 289),
    (362, 485, 4820, 8.95, 630),
    (748, 851, 8740, 18.59, 1319),
]


def dump_budget(heap_gib, live_frac=1.0):
    """算例 1：全量 HPROF 堆转储的磁盘、停顿与容器内存代价。

    file  = heap_gib * live_frac * (FILE_MIB_PLAIN / LIVE_MIB)
            文件/存活比取实测 2106/2048；默认 live_frac=1（泄漏把堆填满的最坏情况，示意）。
    stw_plain = file_gib * (STW_MS_PLAIN / 2048 MiB)  按实测速率线性外推（推断：停顿随存活
            对象量近似线性，依据是 1 GiB 与 2 GiB 两档的实测）。
    stw_gz1   = 同上，用 -gz=1 的实测速率；随机内容是压缩最坏情况。
    t_disk    = file_mib / DISK_MIB_S  页缓存吸收不了时的写盘下限（示意带宽）。
    tmpfs     = 写到 medium: Memory 的 emptyDir 时，文件全额计入容器内存
            （Kubernetes 文档：kubelet 把 tmpfs emptyDir 记为容器内存使用）。
    来源：JDK 26 HeapDumper 两阶段（源码注释 Phase 1 在 safepoint 内）；本文 --measure 实测。
    """
    live_mib = heap_gib * 1024 * live_frac
    file_mib = live_mib * FILE_MIB_PLAIN / LIVE_MIB
    rate_plain = STW_MS_PLAIN / 1000 / (LIVE_MIB / 1024)   # s per GiB of live data
    rate_gz = STW_MS_GZ1 / 1000 / (LIVE_MIB / 1024)
    return {
        "heap_gib": heap_gib,
        "file_gib": file_mib / 1024,
        "stw_plain_s": live_mib / 1024 * rate_plain,
        "stw_gz1_s": live_mib / 1024 * rate_gz,
        "t_disk_s": file_mib / DISK_MIB_S,
        "tmpfs_extra_gib": file_mib / 1024,
        "rate_plain": rate_plain,
        "rate_gz": rate_gz,
    }


def tmpfs_oom(heap_gib=16, limit_gib=20, nonheap_gib=2):
    """示意案例：堆转储写进内存盘时容器内存峰值。

    peak = heap + nonheap + file(heap)；file 按实测 2106/2048 比例。超过 limit 即 OOMKilled。
    参数均为示意。
    """
    file_gib = heap_gib * FILE_MIB_PLAIN / LIVE_MIB
    peak = heap_gib + nonheap_gib + file_gib
    return {"file_gib": file_gib, "peak_gib": peak, "over_gib": peak - limit_gib,
            "before_gib": heap_gib + nonheap_gib, "limit_gib": limit_gib}


def node_snapshot_ratio():
    """V8 堆快照峰值内存与 heapUsed 之比（实测），对照 Node 文档 "about twice the size of the heap"。

    ratio_peak = 峰值 RSS / heapUsed；ratio_extra = (峰值 RSS - 快照前 RSS) / heapUsed。
    """
    out = []
    for used, before, peak, blk, fmib in NODE_SNAP:
        out.append({"used": used, "before": before, "peak": peak, "block_s": blk, "file": fmib,
                    "ratio_peak": peak / used, "ratio_extra": (peak - before) / used,
                    "s_per_gib": blk / (used / 1024)})
    return out


def fd_countdown(limit=65535, baseline=1500, leak_per_min=20, alert_frac=0.8):
    """算例 2：FD 线性泄漏的耗尽倒计时与告警提前量。

    t_exhaust = (limit - baseline) / leak_per_min
    t_alert   = (alert_frac*limit - baseline) / leak_per_min
    lead      = t_exhaust - t_alert = (1 - alert_frac) * limit / leak_per_min
    baseline 1500 为示意；limit 是 RLIMIT_NOFILE 软限制（getrlimit(2)：超过即 EMFILE）。
    """
    alert_at = alert_frac * limit
    t_ex = (limit - baseline) / leak_per_min
    t_al = (alert_at - baseline) / leak_per_min
    return {"limit": limit, "baseline": baseline, "rate": leak_per_min,
            "alert_at": alert_at, "t_exhaust_min": t_ex, "t_alert_min": t_al,
            "lead_min": t_ex - t_al}


def fd_slope_alert(window_min=60, leak_per_min=20):
    """斜率告警：窗口内 FD 净增量。window_min 分钟内净增 = rate * window。"""
    return leak_per_min * window_min


def kafka_fd_estimate():
    """Wikimedia 2018-07-11 复盘里的 FD 估算，逐项复算。

    文件：基线 ~15500 + 新增 ~12500 => 复盘写 28k+；
    Socket：10000 : 460 = x : 2086 => x = 45348（复盘取 45300）；
    合计 28000 + 45300 = 73300，超过 systemd 单元里的 65k 上限。
    注意：复盘文字是「2086 个 topic × 3 分区 × 至少 3 个文件」，按字面是 2086*9 = 18774，
    与复盘写的 ~12500 不一致；12500 更接近 2086*6 = 12516。按 18774 计合计更高，结论不变。
    """
    x = 10000 * 2086 / 460
    files_total = 15500 + 12500
    return {"files_total": files_total, "x_sockets": x, "doc_total": 28000 + 45300,
            "topics_x6": 2086 * 6, "topics_x9": 2086 * 9,
            "total_x9": 15500 + 2086 * 9 + round(x)}


def sampling_overhead_miss(window_s=6, period_s=600, on_overhead=0.01,
                           event_s=60, replicas=20, hz=100, share=0.01, cores=1):
    """算例 3：1% 占空比的定时剖析——CPU 开销与漏检概率。

    duty      = window/period = 6/600 = 1%（示意：每 10 分钟剖 6 秒）
    cpu_avg   = duty * on_overhead；on_overhead 取 JEP 328 的上限 1%（SPECjbb2015）。
    p_hit     = min(1, (window + event) / period)：一次时长 event 的瞬态与任一窗口重叠的概率
                （窗口相位均匀随机，几何概率）。
    p_miss_N  = (1 - p_hit) ** N：N 个副本相位独立、事件同时出现在所有副本时，全部错过的概率。
    lam       = share * hz * window * cores：窗口内某函数占 CPU 份额 share 时的期望样本数；
    p_zero    = exp(-lam)（泊松近似）。Go CPU profiler 固定 100 Hz（runtime/pprof 源码 const hz = 100）。
    """
    duty = window_s / period_s
    p_hit = min(1.0, (window_s + event_s) / period_s)
    lam = share * hz * window_s * cores
    return {"duty": duty, "cpu_avg": duty * on_overhead, "p_hit": p_hit,
            "p_miss_1": 1 - p_hit, "p_miss_N": (1 - p_hit) ** replicas,
            "lam": lam, "p_zero": math.exp(-lam)}


def heap_sample_miss(alloc_bytes, rate=512 * 1024):
    """分配采样漏检：某分配点累计分配 alloc_bytes 时一次都没被采到的概率。

    Go MemProfileRate 默认 512*1024（runtime 文档）；Node --heap-prof-interval 默认 512*1024 字节
    （Node CLI 文档）。按平均每 rate 字节采一次的泊松近似：p = exp(-alloc/rate)（推断）。
    """
    return math.exp(-alloc_bytes / rate)


def windows_needed(share=0.001, hz=100, window_s=6, target=0.05):
    """要让 share 份额的热点至少出现一个样本的概率 >= 1-target，需要合并多少个窗口。"""
    lam1 = share * hz * window_s
    return math.ceil(-math.log(target) / lam1)


def main():
    print("== 算例 1：堆转储代价（dump_budget） ==")
    b = dump_budget(1)
    print(f"实测文件/存活比 {FILE_MIB_PLAIN}/{LIVE_MIB} = {FILE_MIB_PLAIN / LIVE_MIB:.3f}")
    print(f"实测 2 GiB 存活：不压缩 STW {STW_MS_PLAIN} ms，-gz=1 {STW_MS_GZ1} ms，"
          f"-parallel=4 {STW_MS_PAR4} ms，-gz=1 -parallel=4 {STW_MS_GZ1_PAR4} ms；"
          f"Full GC {FULLGC_MS_RANGE[0]}–{FULLGC_MS_RANGE[1]} ms")
    print(f"实测 1 GiB 存活：不压缩 / -gz=1 / -parallel=4 / -gz=1 -parallel=4 STW = "
          f"{' / '.join(str(x) for x in STW_MS_1G)} ms")
    for tag, (r0, r1) in (("1 GiB", RSS_1G), ("2 GiB", RSS_2G)):
        print(f"实测 {tag} 不压缩：RSS {r0} -> 峰值 {r1} MiB，增量 {r1 - r0} MiB")
    print(f"-gz=1 文件 {FILE_MIB_GZ1} MiB，只比不压缩小 {(1 - FILE_MIB_GZ1 / FILE_MIB_PLAIN) * 100:.0f}%")
    print(f"外推速率：不压缩 {b['rate_plain']:.2f} s/GiB，-gz=1 {b['rate_gz']:.2f} s/GiB，"
          f"gz/plain = {STW_MS_GZ1 / STW_MS_PLAIN:.1f} 倍；写盘示意 {DISK_MIB_S} MiB/s")
    for h in (4, 16, 64):
        r = dump_budget(h)
        print(f"  堆 {h:>2} GiB：文件 {r['file_gib']:.1f} GiB，STW 不压缩 {r['stw_plain_s']:.1f} s，"
              f"-gz=1 {r['stw_gz1_s']:.0f} s，按 {DISK_MIB_S} MiB/s 写盘 {r['t_disk_s']:.0f} s，"
              f"写内存盘额外占用 {r['tmpfs_extra_gib']:.1f} GiB")
    t = tmpfs_oom()
    print(f"示意：16 GiB 堆 + 2 GiB 非堆，limit {t['limit_gib']} GiB；转储前 {t['before_gib']} GiB，"
          f"文件 {t['file_gib']:.1f} GiB，峰值 {t['peak_gib']:.1f} GiB，超出 {t['over_gib']:.1f} GiB")
    print("Node v8.writeHeapSnapshot 实测：")
    for r in node_snapshot_ratio():
        print(f"  heapUsed {r['used']} MiB：RSS {r['before']} -> 峰值 {r['peak']} MiB "
              f"(峰值/heapUsed {r['ratio_peak']:.1f} 倍，增量/heapUsed {r['ratio_extra']:.1f} 倍)，"
              f"阻塞 {r['block_s']} s（{r['s_per_gib']:.0f} s/GiB），文件 {r['file']} MiB")

    print("\n== 算例 2：FD 耗尽倒计时（fd_countdown） ==")
    for rate in (20, 2000):
        f = fd_countdown(leak_per_min=rate)
        print(f"  limit {f['limit']}，基线 {f['baseline']}（示意），泄漏 {rate}/min：告警线 "
              f"{f['alert_at']:.0f}（80%），{f['t_alert_min']:.0f} min = {f['t_alert_min'] / 60:.1f} h 触发，"
              f"{f['t_exhaust_min']:.0f} min = {f['t_exhaust_min'] / 60:.1f} h 耗尽，"
              f"提前量 {f['lead_min']:.1f} min = {f['lead_min'] / 60:.1f} h")
    f1024 = fd_countdown(limit=1024, baseline=200)
    print(f"  软限制 1024、基线 200（示意）、20/min：{f1024['t_exhaust_min']:.1f} min 耗尽，"
          f"80% 告警提前量 {f1024['lead_min']:.2f} min")
    print(f"  斜率告警：60 min 净增 {fd_slope_alert()} 个；6 h 净增 {fd_slope_alert(360)} 个")
    k = kafka_fd_estimate()
    print(f"Kafka 2018-07-11 复算：文件 15500+12500={k['files_total']}，"
          f"socket 10000*2086/460={k['x_sockets']:.0f}（复盘取 45300），合计 {k['doc_total']}；"
          f"2086*6={k['topics_x6']}；按字面 2086*3*3={k['topics_x9']}，"
          f"合计 15500+{k['topics_x9']}+{k['x_sockets']:.0f}={k['total_x9']}")

    print("\n== 算例 3：1% 占空比剖析的开销与漏检（sampling_overhead_miss） ==")
    s = sampling_overhead_miss()
    print(f"  占空比 {s['duty'] * 100:.0f}%，开启时开销上限 1% -> 平均 CPU {s['cpu_avg'] * 100:.2f}%")
    for ev in (60, 300, 600):
        s = sampling_overhead_miss(event_s=ev)
        print(f"  瞬态 {ev} s：单副本命中 {s['p_hit'] * 100:.0f}%，漏检 {s['p_miss_1'] * 100:.0f}%；"
              f"20 副本同时出现时全部漏检 {s['p_miss_N'] * 100:.1f}%")
    for share in (0.01, 0.001):
        s = sampling_overhead_miss(share=share)
        print(f"  热点占 CPU {share * 100:g}%：6 s 窗口期望样本 {s['lam']:.1f}，零样本概率 {s['p_zero'] * 100:.2f}%")
    print(f"  0.1% 热点要零样本概率 <5% 需合并 {windows_needed()} 个窗口")
    for mib in (0.5, 1, 4):
        print(f"  分配采样 512 KiB：某分配点累计 {mib} MiB 未被采到的概率 "
              f"{heap_sample_miss(mib * 1048576) * 100:.1f}%")


# ---------------------------------------------------------------------------
# --measure
# ---------------------------------------------------------------------------
LIVE_JAVA = r"""
import java.util.*;
public class Live {
  static final List<Object> roots = new ArrayList<>();
  public static void main(String[] a) throws Exception {
    long mib = Long.parseLong(a[0]);
    long target = mib << 20, used = 0; int i = 0;
    Random r = new Random(42);
    HashMap<Integer, String> m = new HashMap<>();
    roots.add(m);
    while (used < target) {
      if (i % 4 == 0) { m.put(i, "value-" + i); used += 120; }
      else { byte[] b = new byte[1024]; r.nextBytes(b); roots.add(b); used += 1040; }
      i++;
    }
    System.out.println("READY " + mib); System.out.flush();
    Thread.sleep(3600_000);
  }
}
"""

SNAP_JS = r"""
const v8 = require('v8');
const mib = Number(process.argv[2] || 128);
globalThis.roots = []; const roots = globalThis.roots;
let used = 0, i = 0;
while (used < mib * 1048576) { roots.push({ id: i, s: 'value-' + i, a: [i, i + 1] }); used += 120; i++; }
global.gc();
const before = process.memoryUsage();
console.log('READY ' + JSON.stringify({heapUsed: before.heapUsed, rss: before.rss}));
setTimeout(() => {
  const t0 = process.hrtime.bigint();
  const f = v8.writeHeapSnapshot(process.argv[3]);
  const t1 = process.hrtime.bigint();
  console.log('DONE ' + JSON.stringify({block_s: Number(t1 - t0) / 1e9, n: roots.length}));
}, 500);
"""

GO_OVERHEAD = r"""
package main

import (
	"crypto/sha256"
	"fmt"
	"io"
	"runtime/pprof"
	"sort"
	"time"
)

func work(n int) {
	b := make([]byte, 4096)
	for i := 0; i < n; i++ {
		s := sha256.Sum256(b)
		b[i%4096] = s[0]
	}
}

func run(prof bool) float64 {
	if prof {
		pprof.StartCPUProfile(io.Discard)
		defer pprof.StopCPUProfile()
	}
	t := time.Now()
	work(600000)
	return time.Since(t).Seconds()
}

func main() {
	var off, on []float64
	for r := 0; r < 9; r++ {
		off = append(off, run(false))
		on = append(on, run(true))
	}
	sort.Float64s(off)
	sort.Float64s(on)
	fmt.Printf("median_off_s=%.4f median_on_s=%.4f overhead_pct=%.2f\n", off[4], on[4], (on[4]/off[4]-1)*100)
}
"""


class PeakRss(threading.Thread):
    """每 20 ms 用 ps 读一次目标进程 RSS（KiB），记录峰值。"""

    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid, self.peak, self.stop = pid, 0, threading.Event()

    def run(self):
        while not self.stop.is_set():
            out = subprocess.run(["ps", "-o", "rss=", "-p", str(self.pid)],
                                 capture_output=True, text=True).stdout.strip()
            if out.isdigit():
                self.peak = max(self.peak, int(out))
            time.sleep(0.02)


def _wait_ready(proc, timeout=300):
    t0 = time.time()
    while time.time() - t0 < timeout:
        line = proc.stdout.readline()
        if line.startswith("READY"):
            return line
    raise TimeoutError("target did not become ready")


def _rss_kib(pid):
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    return int(out.stdout.strip() or 0)


def measure_java(work, sizes=(1024, 2048), reps=3):
    if not all(shutil.which(x) for x in ("java", "javac", "jcmd")):
        print("skip java: java/javac/jcmd not on PATH")
        return
    with open(os.path.join(work, "Live.java"), "w") as fh:
        fh.write(LIVE_JAVA)
    subprocess.run(["javac", "Live.java"], cwd=work, check=True)
    ver = subprocess.run(["java", "-version"], capture_output=True, text=True).stderr.splitlines()[0]
    print(f"JDK: {ver}")
    for mib in sizes:
        for opts in ([], ["-gz=1"], ["-parallel=4"], ["-gz=1", "-parallel=4"]):
            rows = []
            for _ in range(reps):
                log = os.path.join(work, "sp.log")
                dump = os.path.join(work, "d.hprof")
                for p in (log, dump):
                    if os.path.exists(p):
                        os.remove(p)
                heap = f"{mib * 3}m"
                proc = subprocess.Popen(
                    ["java", f"-Xms{heap}", f"-Xmx{heap}", "-XX:+UseG1GC",
                     f"-Xlog:safepoint,gc:file={log}", "-cp", work, "Live", str(mib)],
                    stdout=subprocess.PIPE, text=True)
                try:
                    _wait_ready(proc)
                    time.sleep(1)
                    rss0 = _rss_kib(proc.pid)
                    mon = PeakRss(proc.pid)
                    mon.start()
                    out = subprocess.run(["jcmd", str(proc.pid), "GC.heap_dump", *opts, dump],
                                         capture_output=True, text=True).stdout
                    mon.stop.set()
                    mon.join()
                finally:
                    proc.kill()
                    proc.wait()
                m = re.search(r"\[(\d+) bytes in ([0-9.]+) secs\]", out)
                text = open(log).read()
                sp = re.findall(r'Safepoint "HeapDumper".*?At safepoint: (\d+) ns', text)
                gc = re.findall(r"Heap Dump Initiated GC\).*?([0-9.]+)ms", text)
                if not (m and sp):
                    print(f"  parse failed: {out.strip()[:200]}")
                    continue
                rows.append((int(m.group(1)) / 1048576, float(m.group(2)), int(sp[-1]) / 1e6,
                             float(gc[-1]) if gc else float("nan"), rss0 / 1024, mon.peak / 1024))
            if rows:
                med = [statistics.median(c) for c in zip(*rows)]
                print(f"  live {mib} MiB {' '.join(opts) or 'plain':<18} file {med[0]:.0f} MiB, "
                      f"dump {med[1]:.2f} s, STW {med[2]:.0f} ms, FullGC {med[3]:.0f} ms, "
                      f"RSS {med[4]:.0f} -> peak {med[5]:.0f} MiB  (median of {len(rows)})")


def measure_node(work, sizes=(128, 256, 512)):
    if not shutil.which("node"):
        print("skip node: node not on PATH")
        return
    js = os.path.join(work, "snap.js")
    with open(js, "w") as fh:
        fh.write(SNAP_JS)
    ver = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip()
    print(f"Node.js: {ver}")
    for mib in sizes:
        snap = os.path.join(work, "h.heapsnapshot")
        proc = subprocess.Popen(["node", "--expose-gc", "--max-old-space-size=16384", js, str(mib), snap],
                                stdout=subprocess.PIPE, text=True)
        import json
        ready = json.loads(_wait_ready(proc).split(" ", 1)[1])
        mon = PeakRss(proc.pid)
        mon.start()
        done = proc.stdout.readline()
        mon.stop.set()
        mon.join()
        proc.wait()
        d = json.loads(done.split(" ", 1)[1])
        size = os.path.getsize(snap) / 1048576
        os.remove(snap)
        used = ready["heapUsed"] / 1048576
        print(f"  heapUsed {used:.0f} MiB: RSS {ready['rss'] / 1048576:.0f} -> peak {mon.peak / 1024:.0f} MiB "
              f"({mon.peak / 1024 / used:.1f}x heapUsed), blocked {d['block_s']:.2f} s, file {size:.0f} MiB")


def measure_go(work):
    if not shutil.which("go"):
        print("skip go: go not on PATH")
        return
    d = os.path.join(work, "gooverhead")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "main.go"), "w") as fh:
        fh.write(GO_OVERHEAD)
    with open(os.path.join(d, "go.mod"), "w") as fh:
        fh.write("module ov\n\ngo 1.21\n")
    ver = subprocess.run(["go", "version"], capture_output=True, text=True).stdout.strip()
    print(f"Go: {ver} (CPU-bound sha256 loop, 9 runs each, 100 Hz CPU profile on vs off)")
    for _ in range(2):
        out = subprocess.run(["go", "run", "."], cwd=d, capture_output=True, text=True)
        print("  " + (out.stdout.strip() or out.stderr.strip()[:200]))


def measure():
    work = tempfile.mkdtemp(prefix="rt19-")
    try:
        measure_java(work)
        measure_node(work)
        measure_go(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    if "--measure" in sys.argv:
        measure()
    else:
        main()
