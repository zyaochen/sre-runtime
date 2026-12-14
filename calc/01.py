"""RT-01 worked examples: JVM memory budget, GC frequency/CPU, pause vs P99 SLA.

Standard library only. Units: MiB = 1024*1024 bytes, GiB = 1024 MiB.
JVM size suffixes m/g are binary (java man page: -Xmx83886080 = -Xmx81920k = -Xmx80m).
Every parameter tagged "illustrative" is an assumption for the worked example, not a measured value.
"""

GIB = 1024.0  # MiB per GiB


def container_budget(limit_mib=4096.0, threads=250, xss_mib=1.0, metaspace_mib=256.0,
                     codecache_mib=240.0, direct_mib=512.0, other_native_mib=256.0,
                     gc_meta_ratio=0.03, margin_ratio=0.10):
    """Example 1: safe -Xmx in a 4 GiB container.

    Formula:
        limit >= Heap * (1 + gc_meta_ratio) + threads*Xss + Metaspace + CodeCache
                 + Direct + OtherNative + margin_ratio*limit
        => Heap_max = (limit*(1-margin_ratio) - fixed) / (1 + gc_meta_ratio)
    Sources: Xss default 1024 KB on Linux/x64, ReservedCodeCacheSize default max 240 MB,
    MaxMetaspaceSize unlimited by default, MaxDirectMemorySize default = Runtime.maxMemory()
    (java man page JDK 21; jdk.internal.misc.VM source). Metaspace / Direct / OtherNative /
    gc_meta_ratio / margin_ratio / thread count are illustrative.
    """
    fixed = threads * xss_mib + metaspace_mib + codecache_mib + direct_mib + other_native_mib
    margin = margin_ratio * limit_mib
    heap_max = (limit_mib - margin - fixed) / (1 + gc_meta_ratio)
    return {"fixed": fixed, "margin": margin, "heap_max": heap_max,
            "heap_max_pct": heap_max / limit_mib * 100}


def xmx90_overrun(limit_mib=4096.0, pct=90.0, threads=250, xss_mib=1.0, metaspace_mib=256.0,
                  codecache_mib=240.0, direct_mib=512.0, other_native_mib=256.0,
                  gc_meta_ratio=0.03):
    """Example 1b: -Xmx at 90% of limit, same non-heap budget, heap fully committed.

    total = Heap*(1+gc_meta_ratio) + non-heap fixed; overrun = total - limit.
    Also: if MaxDirectMemorySize is not set, direct buffer cap = max heap (VM.java),
    so Heap + Direct cap alone = 2 * Heap.
    """
    heap = limit_mib * pct / 100
    fixed = threads * xss_mib + metaspace_mib + codecache_mib + direct_mib + other_native_mib
    total = heap * (1 + gc_meta_ratio) + fixed
    return {"heap": heap, "gc_meta": heap * gc_meta_ratio, "total": total,
            "overrun": total - limit_mib, "heap_plus_default_direct": 2 * heap,
            "nonheap_room": limit_mib - heap}


def default_percentages(limit_mib=4096.0):
    """MaxRAMPercentage default 25%, InitialRAMPercentage default 1.5625% (java man page JDK 21)."""
    return {"max_heap_25": limit_mib * 0.25, "initial_heap": limit_mib * 0.015625,
            "pct50": limit_mib * 0.50}


def percent_table(limit_mib=4096.0, pcts=(25.0, 50.0, 80.0, 90.0), nonheap_mib=1514.0, gc_meta_ratio=0.03):
    """Example 1c: heap share options for the same 4 GiB limit and the same non-heap budget.

    heap = limit * pct; room = limit - heap; full_total = heap*(1+gc_meta_ratio) + nonheap.
    25% is the MaxRAMPercentage default (java man page); 50% / 90% are the compared settings.
    """
    rows = []
    for pct in pcts:
        heap = limit_mib * pct / 100
        total = heap * (1 + gc_meta_ratio) + nonheap_mib
        rows.append({"pct": pct, "heap": heap, "room": limit_mib - heap, "total": total,
                     "slack": limit_mib - total})
    return rows


def nmt_sample_ratio():
    """Oracle troubleshooting guide NMT sample: GC committed=52789KB, Java Heap committed=260096KB;
    Thread stack reserved=24576KB committed=1096KB for 24 threads."""
    return {"gc_over_heap_pct": 52789 / 260096 * 100,
            "stack_reserved_per_thread_kib": 24576 / 24,
            "stack_committed_per_thread_kib": 1096 / 24}


def units_and_sensitivity(limit_mib=4096.0):
    """Unit check and sensitivity of example 1.

    Kubernetes quantity 4G = 4e9 bytes, 4Gi = 4 * 2^30 bytes (assign-memory-resource doc suffixes).
    NMT sample (Oracle troubleshooting guide): Java Heap committed=260096KB, GC committed=52789KB.
    If gc_meta_ratio were the 20.3% of that sample instead of the illustrative 3%, heap_max shrinks.
    -Xmx 90% with default MaxDirectMemorySize: Heap + Direct cap = 2 * Heap, as a multiple of limit.
    """
    return {"4G_mib": 4e9 / 1048576, "4Gi_mib": 4 * 1024.0,
            "nmt_heap_mib": 260096 / 1024, "nmt_gc_mib": 52789 / 1024,
            "heap_max_gc203": container_budget(gc_meta_ratio=0.203)["heap_max"],
            "heap_direct_over_limit": 2 * limit_mib * 0.9 / limit_mib}


def misc_numbers(limit_mib=4096.0, host_gib=64.0):
    """Small derived numbers quoted in the text.

    4Gi - 4G in MiB; 250 thread stacks (1 MiB) + CodeCache default max 240 MiB vs the 409.6 MiB
    left at -Xmx 90%; default heap 25% of an illustrative 64 GiB host when container detection fails.
    """
    return {"gi_minus_g": 4096.0 - 4e9 / 1048576, "stack_plus_code": 250 * 1.0 + 240.0,
            "host_default_heap_gib": host_gib * 0.25}


def case_xmx90(limit_mib=4096.0, xmx_mib=3686.4, gc_meta_ratio=0.03,
               metaspace=256.0, codecache=240.0, other_native=256.0):
    """Example 5.4 (illustrative): -Xmx 90% gateway.

    normal: heap used 2048 MiB, 150 threads x 1 MiB, direct 200 MiB -> full-accounting total.
    peak: 250 threads, direct 512 MiB -> heap usage at which total reaches the limit:
        h = (limit - nonheap_peak) / (1 + gc_meta_ratio); share of -Xmx = h / xmx.
    Thread stacks counted at full Xss (upper bound).
    """
    normal = 2048.0 * (1 + gc_meta_ratio) + 150 + 200 + metaspace + codecache + other_native
    nonheap_peak = 250 + 512 + metaspace + codecache + other_native
    h = (limit_mib - nonheap_peak) / (1 + gc_meta_ratio)
    return {"normal_total": normal, "nonheap_peak": nonheap_peak, "heap_at_limit": h,
            "heap_share_pct": h / xmx_mib * 100}


def g1_region(heap_mib=2109.1, target=2048, lo=1, hi=32):
    """G1 region size: power of 2 between 1 MB and 32 MB, goal of about 2048 regions
    (java man page, G1HeapRegionSize). Rounding down to a power of 2 is an assumption here.
    Humongous threshold = half a region (G1 tuning guide)."""
    raw = heap_mib / target
    size = lo
    while size * 2 <= raw and size * 2 <= hi:
        size *= 2
    return {"raw": raw, "region_mib": size, "regions": heap_mib / size, "humongous_kib": size * 1024 / 2}


def g1_young(alloc_gib_s=1.2, survival=0.02, copy_gib_s=1.0, eden_gib=(0.5, 1.0, 2.0)):
    """Example 2a: G1 young GC frequency and STW share vs Eden size.

    interval = Eden / A; pause ~= survival*Eden / copy_rate; STW share = pause/interval
             = A*survival/copy_rate (independent of Eden).
    A = 1.2 GiB/s from the editor's brief; survival and copy_rate are illustrative.
    G1 young size bounds 5%-60% of heap (G1NewSizePercent / G1MaxNewSizePercent, man page).
    """
    rows = []
    for e in eden_gib:
        interval = e / alloc_gib_s
        pause_ms = survival * e / copy_gib_s * 1000
        rows.append({"eden": e, "interval_s": interval, "freq_hz": 1 / interval,
                     "pause_ms": pause_ms, "stw_pct": pause_ms / 1000 / interval * 100})
    return rows


def zgc_cycle(alloc_gib_s=1.2, live_gib=1.5, per_thread_gib_s=0.5, conc_threads=2, cores=4,
              heaps_gib=(3.0, 4.0, 6.0)):
    """Example 2b: concurrent collector headroom model (single-generation approximation).

    T_cycle = Live / (conc_threads * per_thread_rate)
    stall if (Heap - Live) / A < T_cycle; critical heap H* = Live + A * T_cycle
    cycles/s = A / (Heap - Live); GC CPU share = cycles/s * T_cycle * conc_threads / cores
    max sustainable alloc = (Heap - Live) / T_cycle.
    ZGC doc: headroom needed depends on allocation rate and live-set size.
    live_gib, per_thread_gib_s, conc_threads, cores are illustrative.
    """
    t_cycle = live_gib / (conc_threads * per_thread_gib_s)
    critical = live_gib + alloc_gib_s * t_cycle
    rows = []
    for h in heaps_gib:
        room = h - live_gib
        fill_s = room / alloc_gib_s
        stall = fill_s < t_cycle
        if stall:
            cpu = conc_threads / cores * 100
        else:
            cpu = alloc_gib_s / room * t_cycle * conc_threads / cores * 100
        rows.append({"heap": h, "room": room, "fill_s": fill_s, "stall": stall,
                     "cpu_pct": cpu, "max_alloc": room / t_cycle,
                     "cycles_hz": None if stall else alloc_gib_s / room})
    return {"t_cycle": t_cycle, "critical": critical, "rows": rows}


def pause_vs_p99(rate_hz=1.2, gc_ms=20.0, ttsp_ok_ms=0.5, ttsp_bad_ms=30.0, base_p99_ms=30.0,
                 sla_ms=50.0, fanout=10):
    """Example 3: TTSP + GC pause stacked on a 50 ms P99 SLA.

    p_hit = rate * P (fraction of arrivals landing inside a pause, P = TTSP + GC)
    residual delay ~ Uniform(0, P) for those arrivals, so the extra delay at the 99th percentile is
    x99 = P - 0.01/rate (if p_hit > 1%), else 0.
    P99_total ~= base_p99 + x99 (additive approximation).
    Fan-out to N instances in parallel: P(at least one hit) = 1 - (1 - p_hit)^N (Dean & Barroso).
    rate = G1 young GC frequency at Eden 1 GiB from example 2a; base_p99/ttsp/fanout illustrative.
    """
    out = {}
    for name, ttsp in (("ok", ttsp_ok_ms), ("bad", ttsp_bad_ms)):
        p = gc_ms + ttsp
        p_hit = rate_hz * p / 1000
        x99 = max(0.0, p - 0.01 / rate_hz * 1000)
        out[name] = {"pause_ms": p, "p_hit_pct": p_hit * 100, "x99_ms": x99,
                     "p99_ms": base_p99_ms + x99, "over_sla": base_p99_ms + x99 > sla_ms,
                     "fanout_pct": (1 - (1 - p_hit) ** fanout) * 100}
    for name in ("ok", "bad"):
        out[name]["mean_extra_ms"] = out[name]["p_hit_pct"] / 100 * out[name]["pause_ms"] / 2
    out["budget_ms"] = sla_ms - base_p99_ms
    out["max_pause_ms"] = sla_ms - base_p99_ms + 0.01 / rate_hz * 1000
    return out


def tail_at_scale():
    """Dean & Barroso (CACM 2013): 1% slow per server, fan-out 100 -> 63%;
    1 in 10,000 slow, fan-out 2,000 -> almost one in five."""
    return {"f100": (1 - 0.99 ** 100) * 100, "f2000": (1 - (1 - 1e-4) ** 2000) * 100}


def coordinated_omission():
    """HdrHistogram README: 100 s at 1 ms sampled every 10 ms, then a 100 s pause with one sample.
    raw share <= 1 ms = 10000/10001; corrected = 10000/(10000 + 100 s / 10 ms)."""
    raw = 10000 / 10001 * 100
    corrected = 10000 / (10000 + 100 / 0.010) * 100
    return {"raw_pct": raw, "corrected_pct": corrected}


def case_numbers():
    """Public case arithmetic: LinkedIn 0.12 s GC + 1.47 s write() = 1.59 s;
    Evan Jones real=0.77 s vs user+sys=0.36+0.01 s."""
    return {"li_total": 0.12 + 1.47, "ej_cpu": 0.36 + 0.01, "ej_ratio": 0.77 / (0.36 + 0.01)}


if __name__ == "__main__":
    b = container_budget()
    print("[1] non-heap fixed = %.0f MiB, margin = %.1f MiB, heap_max = %.1f MiB (%.1f%% of limit)"
          % (b["fixed"], b["margin"], b["heap_max"], b["heap_max_pct"]))
    print("[1] gc meta at heap_max = %.1f MiB" % (b["heap_max"] * 0.03))
    for r in percent_table():
        print("[1c] %.0f%%: heap %.1f MiB, room %.1f MiB, full total %.1f MiB, slack %.1f MiB"
              % (r["pct"], r["heap"], r["room"], r["total"], r["slack"]))
    o = xmx90_overrun()
    print("[1b] -Xmx 90%% = %.1f MiB, gc meta = %.1f MiB, total = %.1f MiB, overrun = %.1f MiB, "
          "non-heap room = %.1f MiB, heap + default direct cap = %.1f MiB"
          % (o["heap"], o["gc_meta"], o["total"], o["overrun"], o["nonheap_room"],
             o["heap_plus_default_direct"]))
    d = default_percentages()
    print("[1c] MaxRAMPercentage 25%% -> %.0f MiB; InitialRAMPercentage -> %.0f MiB; 50%% -> %.0f MiB"
          % (d["max_heap_25"], d["initial_heap"], d["pct50"]))
    n = nmt_sample_ratio()
    print("[1d] NMT sample: GC/Heap committed = %.1f%%; stack reserved %.0f KiB vs committed %.1f KiB per thread"
          % (n["gc_over_heap_pct"], n["stack_reserved_per_thread_kib"], n["stack_committed_per_thread_kib"]))
    u = units_and_sensitivity()
    print("[1e] 4G = %.1f MiB, 4Gi = %.0f MiB; NMT sample heap %.1f MiB, GC %.1f MiB; "
          "gc meta 20.3%% -> heap_max %.1f MiB; -Xmx90%% heap + direct cap = %.1fx limit"
          % (u["4G_mib"], u["4Gi_mib"], u["nmt_heap_mib"], u["nmt_gc_mib"], u["heap_max_gc203"],
             u["heap_direct_over_limit"]))
    m = misc_numbers()
    print("[1f] 4Gi - 4G = %.1f MiB; 250 stacks + CodeCache = %.0f MiB; host 64 GiB default heap = %.0f GiB"
          % (m["gi_minus_g"], m["stack_plus_code"], m["host_default_heap_gib"]))
    cx = case_xmx90()
    print("[5a] normal total %.1f MiB; peak non-heap %.0f MiB; heap at limit %.1f MiB = %.1f%% of -Xmx"
          % (cx["normal_total"], cx["nonheap_peak"], cx["heap_at_limit"], cx["heap_share_pct"]))
    g = g1_region()
    print("[2c] heap 2109.1 MiB / 2048 = %.2f MiB -> region %d MiB, %.0f regions, humongous >= %.0f KiB"
          % (g["raw"], g["region_mib"], g["regions"], g["humongous_kib"]))
    for r in g1_young():
        print("[2a] Eden %.1f GiB: interval %.2f s, %.1f GC/s, pause %.1f ms, STW %.1f%%"
              % (r["eden"], r["interval_s"], r["freq_hz"], r["pause_ms"], r["stw_pct"]))
    for threads in (2, 1):
        z = zgc_cycle(conc_threads=threads)
        print("[2b] conc_threads=%d: T_cycle %.1f s, critical heap %.1f GiB"
              % (threads, z["t_cycle"], z["critical"]))
        for r in z["rows"]:
            print("     heap %.0f GiB: room %.1f GiB, fill %.2f s, stall=%s, GC CPU %.0f%%, max alloc %.2f GiB/s, cycles %s"
                  % (r["heap"], r["room"], r["fill_s"], r["stall"], r["cpu_pct"], r["max_alloc"],
                     "-" if r["cycles_hz"] is None else "%.2f/s" % r["cycles_hz"]))
    p = pause_vs_p99()
    for k in ("ok", "bad"):
        r = p[k]
        print("[3] TTSP %s: pause %.1f ms, p_hit %.2f%%, x99 %.1f ms, P99 %.1f ms, over SLA=%s, fan-out 10 hit %.1f%%"
              % (k, r["pause_ms"], r["p_hit_pct"], r["x99_ms"], r["p99_ms"], r["over_sla"], r["fanout_pct"]))
    print("[3] mean extra delay: ok %.2f ms, bad %.2f ms" % (p["ok"]["mean_extra_ms"], p["bad"]["mean_extra_ms"]))
    print("[3] SLA budget left = %.0f ms; max single pause before P99 > SLA = %.1f ms"
          % (p["budget_ms"], p["max_pause_ms"]))
    t = tail_at_scale()
    print("[3b] Tail at Scale: fan-out 100 -> %.1f%%; fan-out 2000 @1e-4 -> %.1f%%" % (t["f100"], t["f2000"]))
    c = coordinated_omission()
    print("[3c] HdrHistogram: raw <=1ms %.2f%%, corrected %.1f%%" % (c["raw_pct"], c["corrected_pct"]))
    k = case_numbers()
    print("[5] LinkedIn %.2f s; Evan Jones user+sys %.2f s, real/cpu %.1fx" % (k["li_total"], k["ej_cpu"], k["ej_ratio"]))
