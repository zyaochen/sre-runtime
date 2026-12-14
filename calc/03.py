#!/usr/bin/env python3
"""RT-03 worked examples: CPython refcount/COW, pymalloc retention, V8 heap limits,
Mark-Compact spiral near the old-space limit, off-heap growth and OOM ETA.

Standard library only. Every number quoted in book/03-python-node-memory-gc.md
and in figures/03-python-node-memory-gc/*.json is printed by main().
All parameters marked "illustrative" are assumptions, not measurements.
Units: MiB = 2**20 bytes, GiB = 2**30 bytes; "MB"/"GB" in quoted sources are
kept as written by the source.
"""

import math

MIB = 1024 * 1024
GIB_MIB = 1024


def node_default_old_space(physical_mib):
    """Default V8 old-generation limit that Node.js derives from memory.

    Node.js src/api/environment.cc SetIsolateCreateParamsForNode:
        total = min(uv_get_total_memory(), uv_get_constrained_memory())
        constraints.ConfigureDefaults(total, 0)
    V8 14.6 (Node v26.x deps/v8/src/heap/heap.cc,
    OldGenerationSizeFromPhysicalMemory, default path with
    --new-old-generation-heap-size=false), 64-bit, non-Android:
        old = physical / kPhysicalMemoryToOldGenerationRatio(4)
              * HeapLimitMultiplier (= kSystemPointerSize / 4 = 2)
        old = clamp(old, DefaultMinHeapSize = 128 * 2 MiB,
                    DefaultMaxHeapSize = 1024 * 2 MiB, doubled when
                    physical / GB >= 15)
    Node v24.x (V8 13.6) uses the same ratio, multiplier and cap.
    """
    old = physical_mib / 4.0 * 2
    cap = 1024 * 2
    if physical_mib // GIB_MIB >= 15:
        cap *= 2
    floor = 128 * 2
    return min(max(old, floor), cap)


def container_budget(limit_mib=2048.0, headroom=0.10, young_mib=48.0,
                     external_mib=300.0, native_mib=150.0,
                     old_settings=(1024.0, 1536.0, 2048.0, 4096.0)):
    """Chapter 1 budget for one Node.js process in a container.

        limit * (1 - h) >= H_old + H_young + E + X
    H_young upper bound: Node CLI docs (--max-semi-space-size) say the young
    generation is three semi-spaces and, for memory limits up to 2 GiB, the
    default semi-space is below 16 MiB on 64-bit -> H_young < 48 MiB.
    E (external/ArrayBuffer), X (code, stacks, libuv, malloc) and h are
    illustrative.
    Returns usable budget, max safe H_old and total demand for several
    old-space settings (1024 = default at 2 GiB; 1536 = docs example for a
    2 GiB machine; 2048 = limit copied into the flag; 4096 = host-derived
    default when the runtime cannot see the cgroup v2 limit, an inference).
    """
    usable = limit_mib * (1 - headroom)
    h_old_max = usable - young_mib - external_mib - native_mib
    rows = []
    for old in old_settings:
        demand = old + young_mib + external_mib + native_mib
        rows.append({"old": old, "demand": demand,
                     "over_limit": demand - limit_mib,
                     "kernel_kill_at_old": limit_mib - young_mib - external_mib - native_mib})
    return usable, h_old_max, rows


def pymalloc_retention(obj_bytes=64, pool_kib=16, arena_kib=1024,
                       survivors=(0.0001, 0.001, 0.01, 0.10),
                       arenas=2048):
    """Why RSS does not drop after freeing many small objects.

    pymalloc (CPython 3.13 Include/internal/pycore_obmalloc.h): 64-bit builds
    use 1 MiB arenas (ARENA_BITS 20) and 16 KiB pools (POOL_BITS 14, with
    the radix tree); requests <= 512 bytes. Objects/obmalloc.c: an arena is
    returned to the system only when all of its pools are free.
    Model (illustrative): survivors are spread uniformly at random, ignore
    pool headers. Objects per pool n_p = pool / obj; per arena n_a = arena / obj.
        P(pool empty)  = (1 - s) ** n_p
        P(arena empty) = (1 - s) ** n_a
    Expected arenas still mapped = arenas * (1 - P(arena empty)).
    """
    n_pool = pool_kib * 1024 // obj_bytes
    n_arena = arena_kib * 1024 // obj_bytes
    rows = []
    for s in survivors:
        p_pool = (1 - s) ** n_pool
        p_arena = (1 - s) ** n_arena
        kept = arenas * (1 - p_arena)
        rows.append({"s": s, "p_pool_empty": p_pool, "p_arena_empty": p_arena,
                     "arenas_kept": kept, "kept_mib": kept * arena_kib / 1024,
                     "live_mib": arenas * arena_kib / 1024 * s})
    return n_pool, n_arena, rows


def page_dirty_prob(p, objs_per_page):
    """Probability that a 4 KiB page holding k objects gets written when each
    object is touched independently with probability p: 1 - (1 - p) ** k."""
    return 1 - (1 - p) ** objs_per_page


def cow_budget(shared_mib=600.0, private_mib=150.0, workers=8,
               obj_frac=0.70, obj_bytes=64, page_bytes=4096,
               touch=(0.001, 0.005, 0.01, 0.05), limit_mib=4096.0,
               headroom=0.10):
    """Example 1: Gunicorn 8 workers with preload_app, copy-on-write inflation.

    Gunicorn docs: preload_app loads application code before forking to
    save RAM. CPython writes ob_refcnt on every Py_INCREF/DECREF and the
    cyclic GC writes the GC header of every tracked object it scans
    (gh-75739). Writing one byte copies the whole page in the child.
        no preload      = N * (S + w)
        ideal preload   = S + N * w
        with dirtying   = S + N * (w + d),  d = obj_frac * S * P(page dirty)
        GC full pass    = d = obj_frac * S (every object page written)
    Sum of RSS over-counts shared pages: sum RSS = (N + 1) * S + N * w,
    sum PSS ~= S + N * w (PSS = USS + shared / sharers).
    S, w, obj_frac, touch fractions, limit and headroom are illustrative.
    """
    k = page_bytes // obj_bytes
    no_preload = workers * (shared_mib + private_mib)
    ideal = shared_mib + workers * private_mib
    sum_rss_ideal = (workers + 1) * shared_mib + workers * private_mib
    rows = []
    for p in touch:
        pd = page_dirty_prob(p, k)
        d = obj_frac * shared_mib * pd
        rows.append({"p": p, "page_dirty": pd, "dirty_per_worker": d,
                     "total": shared_mib + workers * (private_mib + d)})
    d_gc = obj_frac * shared_mib
    gc_full = shared_mib + workers * (private_mib + d_gc)
    usable = limit_mib * (1 - headroom)
    return {"k": k, "no_preload": no_preload, "ideal": ideal,
            "sum_rss_ideal": sum_rss_ideal, "rows": rows, "d_gc": d_gc,
            "gc_full": gc_full, "usable": usable}


def v8_mark_compact_spiral(limit_mib=1024.0, ms_per_mib=1.0,
                           promote_rates=(20.0, 100.0),
                           ratios=(0.5, 0.7, 0.8, 0.9, 0.95, 0.98)):
    """Example 2: repeated Mark-Compact as live old space approaches the limit.

    Steady-state model (illustrative): live old-space L, limit H, promotion
    rate R (MiB/s), main-thread Mark-Compact cost c (ms per MiB of live data).
        pause P = c * L
        interval T = (H - L) / R
        GC time fraction g = P / (P + T),  mutator utilization MU = 1 - g
    V8 (Node v24.x deps/v8/src/heap/heap.cc IsIneffectiveMarkCompact):
    a Mark-Compact is "ineffective" when old size >= 0.8 * limit and
    MU < 0.4; 4 consecutive ones -> FatalProcessOutOfMemory("Ineffective
    mark-compacts near heap limit"). Node v26.x (V8 14.6): size threshold is
    --ineffective-gc-size-threshold = 0.95, MU threshold 0.4.
    MU < 0.4 <=> T < (2/3) * P  <=>  L/H > 1 / (1 + (2/3) * c * R / 1000).
    """
    out = {}
    for r in promote_rates:
        rows = []
        for x in ratios:
            live = limit_mib * x
            pause_ms = ms_per_mib * live
            interval_ms = (limit_mib - live) / r * 1000
            g = pause_ms / (pause_ms + interval_ms)
            rows.append({"ratio": x, "live": live, "pause_ms": pause_ms,
                         "interval_s": interval_ms / 1000, "gc_frac": g,
                         "mu": 1 - g})
        cross = 1 / (1 + (2.0 / 3.0) * ms_per_mib * r / 1000)
        out[r] = {"rows": rows, "mu04_ratio": cross}
    return out


def offheap_oom_eta(limit_mib=2048.0, rss0_mib=900.0, req_s=500.0,
                    leak_frac=0.01, leak_kib=256.0, alert_frac=0.8,
                    ticks_s=(0, 300, 600)):
    """Example 3a: off-heap leak growth and time to OOMKilled.

        leak rate r = req/s * fraction of requests leaking * bytes per leak
        t_oom   = (limit - RSS0) / r
        t_alert = (alert_frac * limit - RSS0) / r, lead = t_oom - t_alert
    All inputs are illustrative (e.g. a native buffer kept per failed request).
    """
    rate = req_s * leak_frac * leak_kib / 1024.0
    t_oom = (limit_mib - rss0_mib) / rate
    alert_at = alert_frac * limit_mib
    t_alert = (alert_at - rss0_mib) / rate
    points = [(t, rss0_mib + rate * t) for t in ticks_s]
    return {"rate": rate, "t_oom": t_oom, "alert_at": alert_at,
            "t_alert": t_alert, "lead": t_oom - t_alert, "points": points}


def inflight_peak(limit_mib=2048.0, headroom=0.10, rss0_mib=900.0,
                  body_mib=10.0, amplification=3.0, inflight=(31, 40)):
    """Example 3b: transient peak from concurrent large JSON/Buffer bodies.

        peak = RSS0 + inflight * body * amplification
        max inflight = floor((limit * (1 - h) - RSS0) / (body * amplification))
    amplification (raw Buffer + decoded string + parsed objects) is
    illustrative; RT-11 covers payload amplification in depth.
    """
    per_req = body_mib * amplification
    usable = limit_mib * (1 - headroom)
    max_n = math.floor((usable - rss0_mib) / per_req)
    peaks = [(n, rss0_mib + n * per_req) for n in inflight]
    return per_req, usable, max_n, peaks


def zlib_backlog(instances=30000, kb_per_instance=87.0):
    """nodejs/node#8871: ~87 KB per zlib instance (comment by puzpuzpuz,
    2020-06-24) times 30,000 concurrent deflate calls in the reproducer.
    KB taken as 1000 bytes (source does not say); also converts RSS values
    printed in the issue (bytes) to MiB."""
    total_b = instances * kb_per_instance * 1000
    rss_glibc = 700317696 / MIB
    rss_jemalloc = 49631232 / MIB
    heap_used_glibc = 101497112 / MIB
    return total_b / 1e9, total_b / MIB, rss_glibc, rss_jemalloc, heap_used_glibc


def netflix_latency(start_ms=1.0, ms_per_hour=10.0, peak_ms=60.0):
    """Netflix 'Node.js in Flames' (2014): latency rose 10 ms per hour from
    1 ms and peaked around 60 ms before reboots; 10 duplicate handlers per
    hour, ~1 ms each. Hours to peak = (peak - start) / slope (inference)."""
    return (peak_ms - start_ms) / ms_per_hour


def ppwwyyxx_ratio(pss_before_gb=10.0, pss_after_gb=1.6):
    """Yuxin Wu (2022): total PSS 10G -> 1.6G after serializing the list."""
    return pss_before_gb / pss_after_gb


def main():
    print("== node_default_old_space() (MiB) ==")
    for c in (512, 1024, 2048, 4096, 8192, 16384, 65536):
        old = node_default_old_space(c)
        print(f"  container {c:>6} MiB -> old space {old:7.0f} MiB ({old / c:.1%} of limit)")

    print("== container_budget() ==")
    usable, hmax, rows = container_budget()
    print(f"  usable = 2048 * 0.9 = {usable:.1f} MiB; H_old max = {hmax:.1f} MiB")
    for r in rows:
        print(f"  old {r['old']:.0f}: demand {r['demand']:.0f} MiB, over limit {r['over_limit']:+.0f} MiB,"
              f" kernel kills when old reaches {r['kernel_kill_at_old']:.0f} MiB")
    print(f"  docs example 1536 leaves {2048 - rows[1]['demand']:.0f} MiB headroom")

    print("== pymalloc_retention() ==")
    n_pool, n_arena, rows = pymalloc_retention()
    print(f"  objects per 16 KiB pool = {n_pool}, per 1 MiB arena = {n_arena}")
    for r in rows:
        print(f"  survive {r['s']:.2%}: P(pool empty) {r['p_pool_empty']:.4f},"
              f" P(arena empty) {r['p_arena_empty']:.3g}, arenas kept {r['arenas_kept']:.0f}/2048"
              f" = {r['kept_mib']:.0f} MiB, live data {r['live_mib']:.1f} MiB")

    print("== cow_budget() (MiB) ==")
    c = cow_budget()
    print(f"  objects per 4 KiB page k = {c['k']}")
    print(f"  no preload 8*(600+150) = {c['no_preload']:.0f}; ideal preload 600+8*150 = {c['ideal']:.0f};"
          f" sum RSS under ideal preload = {c['sum_rss_ideal']:.0f}")
    for r in c["rows"]:
        print(f"  touch {r['p']:.1%}: page dirty {r['page_dirty']:.1%}, d = {r['dirty_per_worker']:.1f},"
              f" total = {r['total']:.0f}")
    print(f"  GC full pass: d = {c['d_gc']:.0f}, total = {c['gc_full']:.0f}; usable in 4096 MiB = {c['usable']:.1f}")

    print("== v8_mark_compact_spiral() (H = 1024 MiB, c = 1 ms/MiB) ==")
    sp = v8_mark_compact_spiral()
    for r_rate, d in sp.items():
        print(f"  R = {r_rate:.0f} MiB/s, MU < 0.4 beyond L/H = {d['mu04_ratio']:.2%}")
        for r in d["rows"]:
            print(f"    L/H {r['ratio']:.0%}: L {r['live']:.1f} MiB, pause {r['pause_ms']:.0f} ms,"
                  f" interval {r['interval_s']:.3f} s, GC {r['gc_frac']:.1%}, MU {r['mu']:.3f}")

    print("== offheap_oom_eta() ==")
    e = offheap_oom_eta()
    print(f"  leak rate = 500*1%*256 KiB = {e['rate']:.2f} MiB/s")
    print(f"  t_oom = (2048-900)/{e['rate']:.2f} = {e['t_oom']:.1f} s = {e['t_oom'] / 60:.1f} min")
    print(f"  alert at {e['alert_at']:.1f} MiB after {e['t_alert']:.1f} s = {e['t_alert'] / 60:.1f} min;"
          f" lead {e['lead']:.1f} s = {e['lead'] / 60:.1f} min")
    for t, v in e["points"]:
        print(f"  t = {t} s -> RSS {v:.0f} MiB")

    print("== inflight_peak() ==")
    per, usable, max_n, peaks = inflight_peak()
    print(f"  per request 10*3 = {per:.0f} MiB; usable {usable:.1f}; max in-flight = {max_n}")
    for n, v in peaks:
        print(f"  {n} in flight -> peak {v:.0f} MiB")

    print("== zlib_backlog() ==")
    gb, mib, rg, rj, hu = zlib_backlog()
    print(f"  30000 * 87 KB = {gb:.2f} GB = {mib:.0f} MiB")
    print(f"  v14.7.0 glibc RSS {rg:.1f} MiB (heapUsed {hu:.1f} MiB); jemalloc RSS {rj:.1f} MiB")

    print("== netflix_latency() ==")
    print(f"  hours from 1 ms to 60 ms at 10 ms/h = {netflix_latency():.1f}")

    print("== ppwwyyxx_ratio() ==")
    print(f"  10G / 1.6G = {ppwwyyxx_ratio():.2f}x")


if __name__ == "__main__":
    main()
