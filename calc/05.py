"""RT-05 worked examples: thread pools, starvation deadlock and in-process bulkheads.

Standard library only. Units: time in s / ms / us, rates in req/s, memory in
KiB = 1024 bytes, MiB = 1024 KiB, GiB = 1024 MiB. Latencies are means unless a
percentile is named. Every parameter tagged "illustrative" is an assumption for
the worked example, not a measured value.
"""

import math


def little_pool_size(rate_rps=800.0, latency_s=0.1, cores=8, cpu_s=0.01, util=1.0):
    """Pool sizing, two views that must agree.

    Little's law: L = lambda * W (Little 2011). Busy threads = rate * hold time.
    CPU view (derivation in RT-05 1.1, not attributed to any book):
      N = cores * U * (1 + W/C), wait W = latency - cpu, compute C = cpu.
    CPU-bound throughput ceiling = cores * U / C.
    Illustrative: 8 cores, 10 ms CPU + 90 ms wait per request, 800 req/s.
    """
    little = rate_rps * latency_s
    wait_s = latency_s - cpu_s
    cpu_view = cores * util * (1 + wait_s / cpu_s)
    ceiling = cores * util / cpu_s
    return {"little": little, "wc_ratio": wait_s / cpu_s, "cpu_view": cpu_view,
            "cpu_ceiling_rps": ceiling}


def amdahl(serial=0.05, ns=(8, 80)):
    """Amdahl: S(n) = 1 / (s + (1 - s) / n); limit 1/s. s = 5 % is illustrative."""
    out = {n: 1.0 / (serial + (1 - serial) / n) for n in ns}
    out["limit"] = 1.0 / serial
    return out


def unbounded_queue(threads=16, service_s=0.02, overload=0.10, task_kib=16.0,
                    timeout_s=1.0, free_heap_mib=2048.0, horizon_s=3600.0):
    """Example 3: unbounded FIFO queue with arrival rate 10 % above service rate.

    mu = threads / service_s; lambda = (1 + overload) * mu.
    Fluid model (deterministic, ignores variance, so real queues start earlier):
      Q(t)    = (lambda - mu) * t
      wait(t) = Q(t) / mu                 (FIFO, all threads busy)
      first client timeout when wait + service >= timeout:
              t* = (timeout - service) / ((lambda - mu) / mu) = (timeout - service) / overload
      memory  = Q(t) * task_kib           (task_kib: request + captured payload, illustrative)
      time to exhaust free heap = free_heap / growth rate.
    LinkedBlockingQueue default capacity is Integer.MAX_VALUE (JDK 21 javadoc).
    """
    mu = threads / service_s
    lam = (1 + overload) * mu
    growth = lam - mu
    t_star = (timeout_s - service_s) / (growth / mu)
    mem_rate_mib_s = growth * task_kib / 1024.0
    q_hour = growth * horizon_s
    mem_hour_gib = q_hour * task_kib / 1024.0 / 1024.0
    t_oom_s = free_heap_mib / mem_rate_mib_s
    curve = [(t, growth * t / mu) for t in (0, 10, 20, 30, 40, 50, 60)]
    return {"mu": mu, "lambda": lam, "growth": growth, "t_first_timeout": t_star,
            "q_at_timeout": growth * t_star, "mem_rate_mib_s": mem_rate_mib_s,
            "q_hour": q_hour, "mem_hour_gib": mem_hour_gib, "t_oom_min": t_oom_s / 60.0,
            "int_max": 2**31 - 1, "wait_curve": curve}


def poisson_tail(mean, k):
    """P(X >= k) for X ~ Poisson(mean)."""
    term = math.exp(-mean)
    cdf = 0.0
    for i in range(k):
        if i > 0:
            term *= mean / i
        cdf += term
    return 1.0 - cdf


def starvation_threshold(pool=16, parent_rps=100.0, child_s=(0.05, 0.1, 0.15, 0.2),
                         py_cpus=(4, 48), xorq_pool=32):
    """Example 1: parent tasks block on children submitted to the same pool.

    Single level: FIFO pool of N threads. If N parents run at once, every thread
    waits on a child that sits in the queue behind them -> permanent hang
    (JCIP Listing 8.1 is the N = 1 case). Deadlock condition: concurrent parents >= N.
    Concurrent parents, unconstrained M/G/inf approximation: Poisson with
    mean L = parent_rps * parent_hold, parent_hold ~= child latency (children in
    parallel). P(L_inst >= N) is the share of instants at which the pool would be
    full of parents; once reached the state is absorbing.
    Nested (xorq issue 2243): depth d needs 3d - 1 slots, hangs iff P <= 3d - 2,
    so smallest hanging depth = ceil((P + 2) / 3).
    Python default max_workers = min(32, cpu + 4) (3.8-3.12 docs; 3.13 uses
    process_cpu_count()).
    """
    rows = []
    for c in child_s:
        mean = parent_rps * c
        rows.append((c, mean, poisson_tail(mean, pool)))
    py = {n: min(32, n + 4) for n in py_cpus}
    hang_depth = {n: math.ceil((w + 2) / 3) for n, w in py.items()}
    xorq = {"pool": xorq_pool, "hang_depth": math.ceil((xorq_pool + 2) / 3),
            "slots_d11": 3 * 11 - 1, "slots_d12": 3 * 12 - 1}
    return {"pool": pool, "rows": rows, "py_workers": py, "py_hang_depth": hang_depth,
            "xorq": xorq}


def bulkhead_vs_shared(shared_threads=200, healthy_rps=800.0, healthy_s=0.01,
                       slow_rps=200.0, slow_before_s=0.01, slow_after_s=2.0,
                       client_timeout_s=1.0, bulk_slow=10, bulk_healthy=40):
    """Example 2: one shared pool vs per-dependency bulkheads, slow dependency 10 ms -> 2 s.

    Thread demand (Little): D = sum(rate_i * hold_i).
    Shared pool, bounded queue + reject, FIFO admission proportional to arrivals:
      admitted share f = min(1, threads / D); healthy availability = f.
    Shared pool, unbounded queue: throughput = threads / mean_hold,
      mean_hold = D / total_rate; queue grows at total_rate - throughput;
      wait reaches client timeout at t = timeout * throughput / growth (fluid model).
    Bulkhead: slow dependency gets its own pool of bulk_slow threads,
      slow throughput cap = bulk_slow / slow_after_s; healthy pool demand
      = healthy_rps * healthy_s, availability 100 % while demand < bulk_healthy.
    Sizing rule for bulk_slow (Hystrix wiki Configuration): peak rps * P99 latency
      + breathing room; 200 * 0.01 = 2 -> 10 with room (illustrative).
    """
    d_before = healthy_rps * healthy_s + slow_rps * slow_before_s
    d_after = healthy_rps * healthy_s + slow_rps * slow_after_s
    f = min(1.0, shared_threads / d_after)
    total = healthy_rps + slow_rps
    mean_hold = d_after / total
    thru = shared_threads / mean_hold
    growth = total - thru
    t_timeout = client_timeout_s * thru / growth
    slow_cap = bulk_slow / slow_after_s
    hystrix_base = slow_rps * slow_before_s
    return {"d_before": d_before, "d_after": d_after, "shared_avail": f,
            "mean_hold": mean_hold, "thru": thru, "growth": growth,
            "t_timeout": t_timeout, "slow_cap": slow_cap,
            "slow_avail": slow_cap / slow_rps, "healthy_demand": healthy_rps * healthy_s,
            "bulk_total": bulk_slow + bulk_healthy, "hystrix_base": hystrix_base}


def context_switch_overhead(cs_per_s=50000.0, direct_us=3.8, total_us=100.0, cores=8):
    """Context-switch CPU cost = switches/s * cost per switch.

    direct_us = 3.8 us measured by Li, Ding, Shen 2007 (Xeon 2.0 GHz, Linux 2.6.17);
    total cost there ranges from several us to > 1000 us depending on working set.
    total_us = 100 us is an illustrative value inside that range; 50,000 switches/s
    is illustrative.
    """
    direct_cores = cs_per_s * direct_us / 1e6
    total_cores = cs_per_s * total_us / 1e6
    return {"direct_cores": direct_cores, "total_cores": total_cores,
            "total_share": total_cores / cores}


def vt_carriers(cpus=4, pinned=4):
    """Virtual-thread scheduler parallelism = available processors (JEP 444).
    Free carriers = cpus - pinned; 0 means no virtual thread can be mounted.
    Netflix 2024: 4 vCPUs, 4 VTs pinned in synchronized waiting for one lock."""
    return {"carriers": cpus, "free": cpus - pinned}


def fjp_common(cpus=(2, 4, 8)):
    """ForkJoinPool.commonPool parallelism = max(1, availableProcessors - 1)
    (jdk21u ForkJoinPool.java). CompletableFuture async without executor uses a new
    thread per task when parallelism < 2 (CompletableFuture javadoc)."""
    return {n: max(1, n - 1) for n in cpus}


def main():
    p = little_pool_size()
    print("[1.1] Little busy threads = %.0f; W/C = %.0f; cpu view N = %.0f; CPU ceiling = %.0f req/s"
          % (p["little"], p["wc_ratio"], p["cpu_view"], p["cpu_ceiling_rps"]))
    a = amdahl()
    print("[1.1] Amdahl s=5%%: S(8) = %.2f, S(80) = %.2f, limit = %.0f" % (a[8], a[80], a["limit"]))

    u = unbounded_queue()
    print("[ex3] mu = %.0f req/s, lambda = %.0f req/s, queue growth = %.0f tasks/s"
          % (u["mu"], u["lambda"], u["growth"]))
    print("[ex3] first client timeout (1 s) at t = %.1f s, queue = %.0f tasks"
          % (u["t_first_timeout"], u["q_at_timeout"]))
    print("[ex3] memory growth = %.2f MiB/s; after 1 h queue = %d tasks, %.2f GiB; 2 GiB free heap gone in %.1f min"
          % (u["mem_rate_mib_s"], u["q_hour"], u["mem_hour_gib"], u["t_oom_min"]))
    print("[ex3] LinkedBlockingQueue default capacity = %d" % u["int_max"])
    print("[ex3] wait curve (t s, wait s): " + ", ".join("(%d, %.1f)" % c for c in u["wait_curve"]))

    s = starvation_threshold()
    print("[ex1] pool N = %d, parents 100 req/s" % s["pool"])
    for c, mean, tail in s["rows"]:
        pct = tail * 100
        fmt = "%.4f" if pct < 0.1 else "%.2f"
        print(("[ex1] child %3.0f ms -> mean concurrent parents %.0f, P(>= N) = " + fmt + "%%")
              % (c * 1000, mean, pct))
    for n in s["py_workers"]:
        print("[ex1] python max_workers on %d CPU = %d, nested 3-slot hang depth = %d"
              % (n, s["py_workers"][n], s["py_hang_depth"][n]))
    x = s["xorq"]
    print("[ex1] xorq pool %d: smallest hanging depth = %d; d=11 needs %d slots, d=12 needs %d"
          % (x["pool"], x["hang_depth"], x["slots_d11"], x["slots_d12"]))

    b = bulkhead_vs_shared()
    print("[ex2] thread demand before = %.0f, after = %.0f (shared pool 200)" % (b["d_before"], b["d_after"]))
    print("[ex2] shared + reject: healthy availability = %.1f%%" % (b["shared_avail"] * 100))
    print("[ex2] shared + unbounded queue: mean hold = %.3f s, throughput = %.0f req/s, queue growth = %.0f req/s, wait hits 1 s at t = %.2f s"
          % (b["mean_hold"], b["thru"], b["growth"], b["t_timeout"]))
    print("[ex2] bulkhead: slow pool 10 -> cap %.0f req/s (%.1f%% of slow calls), healthy demand %.0f threads of 40 -> 100%%, total threads %d"
          % (b["slow_cap"], b["slow_avail"] * 100, b["healthy_demand"], b["bulk_total"]))
    print("[ex2] Hystrix sizing base for slow dep = %.0f threads (+ room -> 10)" % b["hystrix_base"])

    c = context_switch_overhead()
    print("[3.4] 50k switches/s: direct %.2f cores, at 100 us total %.1f cores (%.1f%% of 8 cores)"
          % (c["direct_cores"], c["total_cores"], c["total_share"] * 100))

    v = vt_carriers()
    print("[4.x] VT carriers = %d, free after 4 pinned = %d" % (v["carriers"], v["free"]))
    print("[2.x] commonPool parallelism by CPU: " + ", ".join("%d CPU -> %d" % kv for kv in fjp_common().items()))


if __name__ == "__main__":
    main()
