"""RT-04 worked examples: native allocator retention vs container memory limit.

Standard library only. Units: KiB = 1024 bytes, MiB = 1024 KiB, GiB = 1024 MiB.
"RSS" here means resident anonymous + file pages of one process; the container
limit is compared with cgroup v2 memory.current (anon + file + kernel ...).
Every parameter tagged "illustrative" is an assumption for the worked example,
not a measured value.
"""

PAGE_KIB = 4.0          # x86-64 base page
MIB_KIB = 1024.0


def arena_limit(cores, arena_max=0, word_bytes=8):
    """glibc arena cap.

    Formula: NARENAS_FROM_NCORES(n) = n * (sizeof(long) == 4 ? 2 : 8)
    (glibc malloc/malloc.c); arena_max (M_ARENA_MAX / MALLOC_ARENA_MAX) overrides it
    (glibc malloc/arena.c arena_get2). n comes from __get_nprocs(), i.e. online CPUs,
    not the cgroup CPU quota.
    """
    if arena_max:
        return arena_max
    return cores * (2 if word_bytes == 4 else 8)


def arena_rss_model(cores=32, threads=48, live_mib=768.0, burst_mib=32.0,
                    concurrent_bursts=8, trapped_ratio=0.75, arena_max=0):
    """Example 1: default arenas vs MALLOC_ARENA_MAX=2.

    Model (all parameters illustrative):
      arenas      = min(threads, arena_limit(cores, arena_max))
      default: each worker thread ends up with its own arena, and every arena keeps
               its own burst high-water mark (free space in arena i cannot serve thread j):
               high_water = live + arenas * burst
      capped:  bursts of different threads share the few arenas and reuse freed chunks,
               so the high-water mark follows concurrency, not thread count:
               high_water = live + concurrent_bursts * burst
      steady   = live + trapped_ratio * (high_water - live)
               (trapped_ratio = share of freed bytes that stays resident because of
               fragmentation / top-of-heap rule; glibc returns main-heap memory only from
               the top, mallopt(3)).
      vsz_reserve = (arenas - 1) * 64 MiB  (HEAP_MAX_SIZE = 2 * DEFAULT_MMAP_THRESHOLD_MAX
               = 2 * 32 MiB on 64-bit, glibc malloc/arena.c + malloc.c); virtual, not RSS.
    """
    limit = arena_limit(cores, arena_max)
    arenas = min(threads, limit)
    if arena_max:
        hw_extra = min(concurrent_bursts, threads) * burst_mib
    else:
        hw_extra = arenas * burst_mib
    high_water = live_mib + hw_extra
    steady = live_mib + trapped_ratio * hw_extra
    vsz_reserve = (arenas - 1) * 64.0
    return {"limit": limit, "arenas": arenas, "high_water": high_water,
            "steady": steady, "retained": steady - live_mib, "vsz_reserve": vsz_reserve}


def container_budget(native_high_water, native_steady, heap_mib=1024.0, jvm_nonheap_mib=256.0,
                     threads=48, stack_touched_mib=2.0, tmpfs_mib=512.0, limit_mib=4096.0):
    """Container budget used throughout the chapter.

    Formula:
      memory.current ~= Heap + NonHeap(JVM) + Native(high-water or steady)
                        + threads * touched stack + tmpfs/shmem
      OOM when the sum at the burst high-water exceeds limit (anon and tmpfs are not
      reclaimable without swap; clean page cache is reclaimable and left out).
    Sources: cgroup v2 memory.stat 'anon' covers brk/sbrk/mmap(MAP_ANONYMOUS),
    'file'/'shmem' include tmpfs (kernel cgroup-v2 docs); kubelet counts tmpfs emptyDir
    as container memory (Kubernetes docs). All sizes illustrative.
    """
    fixed = heap_mib + jvm_nonheap_mib + threads * stack_touched_mib + tmpfs_mib
    peak = fixed + native_high_water
    steady = fixed + native_steady
    return {"fixed": fixed, "peak": peak, "steady": steady, "limit": limit_mib,
            "peak_over": peak - limit_mib, "steady_pct": steady / limit_mib * 100,
            "peak_pct": peak / limit_mib * 100}


def top_lock_model(pairs=16384, big_kib=64.0, small_kib=0.5, header_kib=16 / 1024.0):
    """Example 2: big/small interleaving pins the top of the main heap.

    Sequence (illustrative): a batch allocates `pairs` times [big temp buffer, small
    long-lived object] from the brk heap (big < 128 KiB default M_MMAP_THRESHOLD, so it
    stays on the heap, mallopt(3)), then frees all big buffers and keeps the smalls.
      live      = pairs * small
      footprint = pairs * (big + small + 2*header)   (heap top is a live small chunk)
      systrim can only shrink from the top (malloc.c 'high end' comment) -> nothing returned
      malloc_trim (glibc >= 2.8) madvises whole free pages inside holes; each hole loses
      about one page to misalignment -> returned ~= pairs * (big - 1 page)
    """
    live = pairs * small_kib / MIB_KIB
    footprint = pairs * (big_kib + small_kib + 2 * header_kib) / MIB_KIB
    holes = pairs * big_kib / MIB_KIB
    returned_by_trim = pairs * (big_kib - PAGE_KIB) / MIB_KIB
    after_trim = footprint - returned_by_trim
    return {"live": live, "footprint": footprint, "holes": holes,
            "ratio": footprint / live, "trim_returned": returned_by_trim,
            "after_trim": after_trim}


def smootherstep(x):
    """jemalloc decay curve: smootherstep(x) = 6x^5 - 15x^4 + 10x^3 for 0 <= x <= 1
    (jemalloc include/jemalloc/internal/smoothstep.h, SMOOTHSTEP_VARIANT "smoother")."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    return 6 * x ** 5 - 15 * x ** 4 + 10 * x ** 3


def decay_tradeoff(burst_mib=512.0, period_s=10.0, fault_us=1.0, decays_ms=(0, 1000, 10000, 30000, -1),
                   steps=10000):
    """Example 3: jemalloc dirty_decay_ms vs resident dirty pages and page faults.

    Model (burst size, period and per-fault cost illustrative):
      every `period_s` a burst touches burst_mib then frees it; freed pages become dirty.
      remaining(t) = 1 - smootherstep(t / T)  (T = dirty_decay_ms; sigmoidal curve that
      starts and ends with zero purge rate, jemalloc(3)); T = 0 purges at once, T = -1 never.
      avg_extra_mib = burst * mean(remaining(t)) over one period
      purged_ratio  = 1 - remaining(period)  -> those pages fault again on next burst
      faults        = purged_ratio * burst / 4 KiB
      fault_cpu_ms_per_s = faults * fault_us / 1000 / period_s
    muzzy_decay_ms defaults to 0 (disabled), so purged pages go straight to clean.
    """
    rows = []
    for t_ms in decays_ms:
        if t_ms == 0:
            mean_rem, rem_end = 0.0, 0.0
        elif t_ms < 0:
            mean_rem, rem_end = 1.0, 1.0
        else:
            t = t_ms / 1000.0
            acc = 0.0
            for i in range(steps):
                ts = (i + 0.5) * period_s / steps
                acc += 1 - smootherstep(ts / t)
            mean_rem = acc / steps
            rem_end = 1 - smootherstep(period_s / t)
        purged = 1 - rem_end
        faults = purged * burst_mib * MIB_KIB / PAGE_KIB
        rows.append({"decay_ms": t_ms, "avg_extra": burst_mib * mean_rem,
                     "purged_pct": purged * 100, "faults": faults,
                     "fault_ms_per_burst": faults * fault_us / 1000.0,
                     "fault_cpu_ms_per_s": faults * fault_us / 1000.0 / period_s})
    return rows


def decay_curve(decays_ms=(1000, 10000, 30000), xs=(0, 5, 10, 15, 20, 25, 30)):
    """Remaining dirty share (%) at time x seconds after free, per decay time (figure 8)."""
    out = {}
    for t_ms in decays_ms:
        t = t_ms / 1000.0
        out[t_ms] = [round((1 - smootherstep(x / t)) * 100, 1) for x in xs]
    return xs, out


def case_numbers():
    """Ratios quoted from public sources (no illustrative parameters).

    Cloudflare 2021: ~15 GB at start, ~30 GB after days; heap ~3x smaller than RSS;
      ~25 threads, 60-80 arenas; 2.5x lower after TCMalloc.
    HADOOP-7154: 14 GB vmem vs 300 MB resident.
    Speedshop 2017: 300 MB -> almost 1 GB; ~512 MB with MALLOC_ARENA_MAX=2.
    """
    return {"cf_growth": 30 / 15.0, "cf_arena_per_thread_lo": 60 / 25.0,
            "cf_arena_per_thread_hi": 80 / 25.0, "cf_after_tcm_gb": 30 / 2.5,
            "hadoop_ratio": 14 * 1024 / 300.0}


if __name__ == "__main__":
    print("[1a] arena cap: 64-bit 32 cores -> %d; 2 cores -> %d; 32-bit 4 cores -> %d; MALLOC_ARENA_MAX=2 -> %d"
          % (arena_limit(32), arena_limit(2), arena_limit(4, word_bytes=4), arena_limit(32, 2)))
    d = arena_rss_model()
    c = arena_rss_model(arena_max=2)
    for name, r in (("default", d), ("MALLOC_ARENA_MAX=2", c)):
        print("[1b] %s: cap %d, arenas %d, high-water %.0f MiB, steady %.0f MiB, retained %.0f MiB, VSZ reserve %.0f MiB"
              % (name, r["limit"], r["arenas"], r["high_water"], r["steady"], r["retained"], r["vsz_reserve"]))
    print("[1b] steady ratio default/capped = %.1fx; high-water ratio = %.2fx"
          % (d["steady"] / c["steady"], d["high_water"] / c["high_water"]))
    for name, r in (("default", d), ("MALLOC_ARENA_MAX=2", c)):
        b = container_budget(r["high_water"], r["steady"])
        print("[1c] budget %s: fixed %.0f MiB, steady %.0f MiB (%.1f%%), peak %.0f MiB (%.1f%%), over limit %.0f MiB"
              % (name, b["fixed"], b["steady"], b["steady_pct"], b["peak"], b["peak_pct"], b["peak_over"]))
    bd = container_budget(d["high_water"], d["steady"])
    print("[1d] fixed + native live = %.0f MiB; tmpfs share of limit = %.1f%%; jemalloc default arenas on 32 cores = %d"
          % (bd["fixed"] + 768.0, 512.0 / 4096.0 * 100, 4 * 32))
    rss = bd["steady"] - 512.0
    print("[1e] case 5.4 steady: process RSS %.0f MiB (memory.current minus tmpfs), minus heap/non-heap/stacks = %.0f MiB, "
          "of which retained by allocator %.0f MiB" % (rss, rss - 1024.0 - 256.0 - 96.0, rss - 1024.0 - 256.0 - 96.0 - 768.0))
    t = top_lock_model()
    print("[2] live %.0f MiB, footprint %.2f MiB, holes %.0f MiB, footprint/live %.0fx, malloc_trim returns %.0f MiB, after trim %.2f MiB"
          % (t["live"], t["footprint"], t["holes"], t["ratio"], t["trim_returned"], t["after_trim"]))
    for r in decay_tradeoff():
        print("[3] dirty_decay_ms=%6d: avg extra %.1f MiB, purged %.1f%%, faults %.0f/burst, %.1f ms/burst, %.2f ms CPU per s"
              % (r["decay_ms"], r["avg_extra"], r["purged_pct"], r["faults"], r["fault_ms_per_burst"],
                 r["fault_cpu_ms_per_s"]))
    xs, cur = decay_curve()
    for k, v in cur.items():
        print("[3b] remaining %% for T=%d ms at t=%s s: %s" % (k, list(xs), v))
    k = case_numbers()
    print("[5] Cloudflare growth %.1fx, arenas per thread %.1f-%.1f, 30 GB / 2.5 = %.0f GB; HADOOP-7154 vmem/RSS %.0fx"
          % (k["cf_growth"], k["cf_arena_per_thread_lo"], k["cf_arena_per_thread_hi"], k["cf_after_tcm_gb"],
             k["hadoop_ratio"]))
