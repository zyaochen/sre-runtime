#!/usr/bin/env python3
"""RT-02 worked examples: Go GC pacing, GOMEMLIMIT headroom, GOMAXPROCS vs CFS quota.

Standard library only. Every number quoted in book/02-go-runtime-gc-scheduler.md
and in figures/02-go-runtime-gc-scheduler/*.json is printed by main().
All parameters marked "illustrative" are assumptions, not measurements.
"""

import math

MIB_PER_GIB = 1024


def gogc_tradeoff(live_mib=1024.0, roots_mib=64.0, alloc_mib_s=256.0,
                  scan_mib_per_cpu_s=2048.0, gogcs=(50, 100, 200)):
    """Example 1: GOGC memory/CPU trade-off (Pareto curve).

    Formula (A Guide to the Go Garbage Collector, "GOGC" section, Go 1.18+):
        target heap = L + (L + G) * GOGC / 100
    where L = live heap, G = GC roots (goroutine stacks + globals).
    Runway (new allocation between cycles) = (L + G) * GOGC / 100.
    Cycle period T = runway / R, R = allocation rate.
    Mark work per cycle = (L + G) / S, S = scan rate (CPU-seconds per MiB),
    following the guide's steady-state model with zero fixed cost.
    Average GC CPU (cores) = work per cycle / T.
    All inputs are illustrative.
    """
    rows = []
    work = (live_mib + roots_mib) / scan_mib_per_cpu_s
    for g in gogcs:
        runway = (live_mib + roots_mib) * g / 100.0
        period = runway / alloc_mib_s
        peak = live_mib + runway
        cores = work / period
        rows.append({"gogc": g, "runway_mib": runway, "period_s": period,
                     "peak_mib": peak, "gc_cpu_s_per_cycle": work,
                     "gc_cores": cores, "cycles_per_min": 60.0 / period})
    return rows


def memlimit_goal(limit_mib=4096.0, nonheap_mib=128.0, headroom_pct=3.0,
                  min_headroom_mib=1.0):
    """Heap goal imposed by GOMEMLIMIT (go1.27.5 src/runtime/mgcpacer.go,
    memoryLimitHeapGoal):
        goal = limit - nonHeap
        goal -= max(goal * 3 / 100, 1 MiB)
    memoryLimitHeapGoalHeadroomPercent = 3, memoryLimitMinHeapGoalHeadroom = 1 MiB.
    nonheap_mib (stacks, runtime metadata, fragmentation) is illustrative.
    """
    goal = limit_mib - nonheap_mib
    headroom = max(goal * headroom_pct / 100.0, min_headroom_mib)
    return goal - headroom


def memlimit_frequency(limit_mib=4096.0, nonheap_mib=128.0, roots_mib=64.0,
                       alloc_mib_s=256.0, scan_mib_per_cpu_s=2048.0,
                       gomaxprocs=4, fractions=(0.40, 0.50, 0.70, 0.80, 0.90, 0.92, 0.93, 0.95)):
    """Example 2: GC frequency when the live heap approaches GOMEMLIMIT.

    Effective goal = min(GOGC goal, memory-limit goal) (gc-guide, "Memory limit").
    GOGC=100 goal = L + (L + G).  Limit goal from memlimit_goal().
    Runway = goal - L; cycles/s = R / runway.
    Multiplier = cycles/s divided by cycles/s of an unconstrained GOGC=100 run
    with the same live heap (runway L + G).
    If the live heap already exceeds the limit goal, the goal falls to the
    marked heap and GC runs back to back (memoryLimitHeapGoal returns
    heapMarked); that row is reported as continuous.
    GC CPU demand (cores) = cycles/s * (L + G) / S.
    GC CPU limiter cap = 50% of GOMAXPROCS (go1.19 release notes; mgclimit.go).
    All inputs are illustrative.
    """
    lim_goal = memlimit_goal(limit_mib, nonheap_mib)
    rows = []
    for f in fractions:
        live = f * limit_mib
        gogc_runway = live + roots_mib
        runway = min(gogc_runway, lim_goal - live)
        if runway <= 0:
            rows.append({"fraction": f, "live_mib": live, "runway_mib": 0.0,
                         "continuous": True})
            continue
        cps = alloc_mib_s / runway
        base_cps = alloc_mib_s / gogc_runway
        demand = cps * (live + roots_mib) / scan_mib_per_cpu_s
        rows.append({"fraction": f, "live_mib": live, "runway_mib": runway,
                     "limit_binds": runway < gogc_runway, "cycles_per_s": cps,
                     "period_s": 1.0 / cps, "multiplier": cps / base_cps,
                     "gc_cores_demand": demand, "limiter_cap_cores": 0.5 * gomaxprocs,
                     "continuous": False})
    return lim_goal, rows


def cfs_throttle(quota_ms=200.0, period_ms=100.0, threads=(2, 4, 8, 16, 64)):
    """Example 3: run/stall split inside one CFS period.

    CFS bandwidth control (docs.kernel.org sched-bwc): a group may consume
    `quota` CPU time per `period` (default period 100 ms); once exhausted, its
    threads are throttled until the next period.
    If N threads are runnable in parallel on a host with >= N idle cores,
    quota is exhausted after quota / N ms of wall time, then the group stalls
    for period - quota / N ms. Upper-bound model; quota 2 cores = 200 ms / 100 ms.
    """
    rows = []
    for n in threads:
        run = min(period_ms, quota_ms / n)
        rows.append({"threads": n, "run_ms": run, "stall_ms": period_ms - run})
    return rows


def gc_workers(gomaxprocs=64, background_util=0.25):
    """Dedicated mark workers = GOMAXPROCS * gcBackgroundUtilization (0.25,
    go1.27.5 src/runtime/mgcpacer.go). Integer part is dedicated workers."""
    return int(gomaxprocs * background_util + 0.5)


def default_gomaxprocs_go125(quota_cores, logical_cpus=64):
    """Go 1.25+ default (pkg.go.dev/runtime, GOMAXPROCS section):
    min(logical CPUs, ceil(quota)), but never below 2 unless logical CPUs < 2."""
    v = min(logical_cpus, math.ceil(quota_cores))
    return max(v, min(2, logical_cpus))


def automaxprocs_default(quota_cores, logical_cpus=64):
    """go.uber.org/automaxprocs DefaultRoundFunc rounds down (floor), minimum 1
    (internal/runtime/runtime.go, maxprocs.go)."""
    return max(1, min(logical_cpus, math.floor(quota_cores)))


def cgo_threads(calls_per_s=2000.0, latencies_s=(0.05, 0.5, 5.0), cap=10000):
    """Example 4: threads pinned by blocking cgo/syscalls (Little's law L = lambda * W).

    runtime/debug.SetMaxThreads: initial setting 10,000 threads; exceeding it
    crashes the program. A new thread is created only when a runnable goroutine
    finds all existing threads blocked in syscalls/cgo or locked.
    Arrival rate and latencies are illustrative.
    """
    rows = []
    for w in latencies_s:
        blocked = calls_per_s * w
        rows.append({"latency_s": w, "blocked_threads": blocked,
                     "share_of_cap": blocked / cap})
    return rows


def issue58106_numbers():
    """Arithmetic on numbers quoted in golang/go#58106 (no new data).
    GOMEMLIMIT values in bytes; gctrace 'MB' = bytes >> 20 (MiB), mgc.go."""
    limits = [9563676416, 9463676416, 9363676416]
    step = limits[0] - limits[1]
    p99_degraded, p99_normal = 612.542139, 33.982008
    rps_degraded, rps_normal = 869.55, 996.16
    gaps = [958.364 - 956.854, 960.144 - 958.364]
    return {"limits_gib": [x / 2**30 for x in limits], "step_mib": step / 2**20,
            "p99_ratio": p99_degraded / p99_normal,
            "rps_drop_pct": (1 - rps_degraded / rps_normal) * 100,
            "gc_gaps_s": gaps}


def main():
    print("== Example 1: GOGC trade-off (L=1024 MiB, G=64 MiB, R=256 MiB/s, S=2048 MiB/CPU-s) ==")
    for r in gogc_tradeoff():
        print("GOGC={gogc:>3}  runway={runway_mib:.0f} MiB  period={period_s:.3f} s  "
              "cycles/min={cycles_per_min:.1f}  peak heap={peak_mib:.0f} MiB  "
              "GC work/cycle={gc_cpu_s_per_cycle:.5f} CPU-s  GC CPU={gc_cores:.4f} cores".format(**r))

    print("\n== Example 2: GOMEMLIMIT=4096 MiB, non-heap 128 MiB, GOGC=100, GOMAXPROCS=4 ==")
    lim_goal, rows = memlimit_frequency()
    print("limit heap goal = (4096-128)*0.97 = {:.2f} MiB".format(lim_goal))
    print("limit binds when L > (goal_lim - G)/2 = {:.1f} MiB = {:.1f}% of limit".format(
        (lim_goal - 64) / 2, (lim_goal - 64) / 2 / 4096 * 100))
    print("runway reaches 0 at L = {:.2f} MiB = {:.2f}% of limit".format(lim_goal, lim_goal / 4096 * 100))
    for r in rows:
        if r["continuous"]:
            print("live={fraction:.0%} ({live_mib:.2f} MiB)  above limit goal -> back-to-back GC, "
                  "limiter caps GC at 50% and heap overshoots the limit".format(**r))
            continue
        print("live={fraction:.0%} ({live_mib:.2f} MiB)  runway={runway_mib:.2f} MiB  "
              "binds={limit_binds}  GC/s={cycles_per_s:.3f}  period={period_s:.3f} s  "
              "x{multiplier:.1f} vs GOGC=100  GC demand={gc_cores_demand:.2f} cores  "
              "cap={limiter_cap_cores:.0f} cores".format(**r))

    print("\n== Example 3: CFS quota 2 cores (200 ms / 100 ms period) ==")
    for r in cfs_throttle():
        print("runnable threads={threads:>2}  run={run_ms:.3f} ms  stall={stall_ms:.3f} ms".format(**r))
    print("dedicated GC mark workers at GOMAXPROCS=64: {}".format(gc_workers(64)))
    print("idle mark workers allowed at GOMAXPROCS=64: {}".format(64 - gc_workers(64)))
    print("GOMAXPROCS=2: 25% x 2 = 0.5 worker -> fractional worker (GOMAXPROCS<=3 or 6)")
    for q in (0.5, 2, 2.5):
        print("quota={} cores -> Go1.25 default GOMAXPROCS={}, automaxprocs={}".format(
            q, default_gomaxprocs_go125(q), automaxprocs_default(q)))

    print("\n== Example 4: blocking cgo calls at 2000 calls/s (Little's law) ==")
    for r in cgo_threads():
        print("W={latency_s:g} s  blocked threads={blocked_threads:.0f}  "
              "share of 10,000 cap={share_of_cap:.0%}".format(**r))

    print("\n== golang/go#58106 arithmetic ==")
    d = issue58106_numbers()
    print("GOMEMLIMIT steps (GiB): " + ", ".join("{:.3f}".format(x) for x in d["limits_gib"]))
    print("step size = {:.2f} MiB".format(d["step_mib"]))
    print("1000 RPS P99 degraded/normal = {:.1f}x".format(d["p99_ratio"]))
    print("1000 RPS achieved throughput drop = {:.1f}%".format(d["rps_drop_pct"]))
    print("gc 107->108->109 start gaps = " + ", ".join("{:.2f} s".format(x) for x in d["gc_gaps_s"]))


if __name__ == "__main__":
    main()
