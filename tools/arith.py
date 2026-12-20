#!/usr/bin/env python3
"""Recompute the runtime-reliability arithmetic used in the book (RT-22 lists every formula).

  python3 tools/arith.py jvmheap 4096 250             # 4 GiB container, 250 threads -> largest safe -Xmx
  python3 tools/arith.py gogc 1024 64 256 100         # live MiB, roots MiB, alloc MiB/s, GOGC
  python3 tools/arith.py memlimit 4096 128            # GOMEMLIMIT MiB, non-heap MiB -> heap goal
  python3 tools/arith.py v8old 4096                   # physical / cgroup MiB -> Node default old space
  python3 tools/arith.py cow 600 150 8                # shared MiB, private MiB, workers (preload_app)
  python3 tools/arith.py arenas 32                    # glibc default arena cap on 32 CPUs
  python3 tools/arith.py decay 0.5                    # jemalloc smootherstep at half the decay time
  python3 tools/arith.py little 800 0.1               # 800 req/s at 100 ms -> threads busy
  python3 tools/arith.py amdahl 0.05 80               # serial 5%, 80 workers
  python3 tools/arith.py overflow 16 0.02 0.1 16 1    # threads, service s, overload, KiB/task, timeout s
  python3 tools/arith.py pk 500 1 0.01 50             # rate/s, normal ms, blocking share, blocking ms
  python3 tools/arith.py usl 64 0.05 0.001            # N, alpha, beta -> C(N), N*, C(N*)
  python3 tools/arith.py burst 2000 0.05 60 1024      # mu/s, overload, burst s, bounded capacity
  python3 tools/arith.py bdp 1000 40                  # 1 Gbit/s x 40 ms -> BDP bytes
  python3 tools/arith.py window 65535 40              # window bytes, RTT ms -> per-stream Mbit/s cap
  python3 tools/arith.py ndots 1 5 3                  # dots in name, ndots, search domains -> queries
  python3 tools/arith.py bomb 1 1000 4096 512         # wire MiB, ratio, limit MiB, base MiB
  python3 tools/arith.py backtrack 30 10              # ^(a+)+$ on 30 a's, 10 ns per path
  python3 tools/arith.py poll 500 1.5 300             # records/poll, s/record, max.poll.interval s
  python3 tools/arith.py poison 200 6 1000            # msg/s, hours blocked, catch-up capacity msg/s
  python3 tools/arith.py lease 20 1 30                # median s, log-normal sigma, lease s
  python3 tools/arith.py renew 30 15                  # lease s, renew every s -> tolerable stall
  python3 tools/arith.py herd 100000 300 2            # tenants, spread window s, job s
  python3 tools/arith.py idemtable 5000 7 200 40      # TPS, retention days, row B, index entry B
  python3 tools/arith.py history 5 30                 # poll every 5 min for 30 days -> history events
  python3 tools/arith.py skew 0.5                     # v2 share 50% during a rolling deploy
  python3 tools/arith.py skewbudget 2000 60 0.25      # req/s, minutes, failing share
  python3 tools/arith.py shutdown 10 5 3              # converge p99 s, drain s, flush s -> preStop/grace
  python3 tools/arith.py envoy 30 60                  # t since new pod joined, slow-start window s
  python3 tools/arith.py naiveclose 200 10            # req/s per pod, endpoints convergence p99 s
  python3 tools/arith.py startprobe 90 10 1.5         # worst start s, period s, factor -> failureThreshold
  python3 tools/arith.py configwindow 40 2 5          # replicas, batch s, propagation s -> split window
  python3 tools/arith.py depbump 200 50               # services rebuilt, deps per service -> broken builds
  python3 tools/arith.py dumpbudget 16                # heap GiB -> file GiB / STW s (plain, gz) / write s
  python3 tools/arith.py tmpfsdump 16 20 2            # heap GiB, cgroup limit GiB, non-heap GiB
  python3 tools/arith.py fdestimate 6 2086 15500      # FD per topic, new topics, baseline FD
  python3 tools/arith.py watchdog 20 0.25             # replicas, brake share -> max exits, kept
  python3 tools/arith.py cruelty 3 25                 # timeouts before "hardware" verdict, each min
  python3 tools/arith.py crashdelay 8                 # nth restart -> kubelet back-off s before #1..n
  python3 tools/arith.py tokiostarv 16 10000 1.0 5    # M workers, lam/s, s_async ms, k blocked -> P99 wait
  python3 tools/arith.py cppunwind 64 100 20 10 0.1   # N cores, t_ok/t_lock/t_exc_par us, p_exc -> QPS
  python3 tools/arith.py coredump 64 800 200          # RSS GiB, disk MiB/s, free disk GiB -> stall s, crashes
  python3 tools/arith.py sanitizercost 200 8 16 2 3.0 # fleet pods, vCPU, GiB, shadow pods, RAM x -> cost%

Standard library only.
"""

import math
import sys
from statistics import NormalDist

N01 = NormalDist()


# --- memory and garbage collection (RT-01..04) ---


def jvm_heap(
    limit,
    threads,
    xss=1.0,
    metaspace=256.0,
    codecache=240.0,
    direct=512.0,
    other=256.0,
    gc_meta=0.03,
    margin=0.10,
):
    """Largest -Xmx (MiB): (limit*(1-margin) - threads*Xss - Metaspace - CodeCache - Direct - other) / (1+gc_meta)."""
    fixed = threads * xss + metaspace + codecache + direct + other
    return (limit * (1 - margin) - fixed) / (1 + gc_meta), fixed


def gogc(live, roots, alloc, g, scan=2048.0):
    """Go pacer: peak = L + (L+G)*GOGC/100; period = runway / alloc; GC cores = ((L+G)/scan) / period."""
    runway = (live + roots) * g / 100.0
    period = runway / alloc
    return live + runway, period, (live + roots) / scan / period


def memlimit_goal(limit, nonheap):
    """GOMEMLIMIT heap goal: (limit - nonheap) minus max(3%, 1 MiB) (runtime/mgcpacer.go)."""
    goal = limit - nonheap
    return goal - max(goal * 0.03, 1.0)


def v8_old_space(physical):
    """Node default old space (64-bit): physical/4*2, clamped to [256, 2048] MiB; cap doubles at >= 15 GiB."""
    cap = 2048.0 * (2 if physical // 1024 >= 15 else 1)
    return min(max(physical / 4.0 * 2, 256.0), cap)


def cow(shared, private, workers):
    """Pre-fork RSS: without preload N(S+w), ideal S+Nw, sum of RSS (N+1)S+Nw, full GC pass S+N(w+0.7S)."""
    return {
        "no_preload": workers * (shared + private),
        "ideal": shared + workers * private,
        "sum_rss": (workers + 1) * shared + workers * private,
        "gc_full": shared + workers * (private + 0.7 * shared),
    }


def arenas(cores, word_bytes=8):
    """glibc NARENAS_FROM_NCORES: 8 arenas per online CPU on 64-bit, 2 on 32-bit."""
    return cores * (2 if word_bytes == 4 else 8)


def smootherstep(x):
    """jemalloc decay curve 6x^5 - 15x^4 + 10x^3 (share of dirty pages already purged)."""
    x = min(max(x, 0.0), 1.0)
    return x**3 * (x * (6 * x - 15) + 10)


# --- concurrency and overload (RT-05..08) ---


def little(lam, w):
    """Little's law L = lambda * W."""
    return lam * w


def amdahl(s, n):
    """Speed-up 1 / (s + (1-s)/n); limit 1/s."""
    return 1.0 / (s + (1 - s) / n)


def overflow(threads, service, over, task_kib, timeout):
    """Unbounded FIFO fed (1+over)*mu: growth/s, first timeout at (timeout-service)/over, MiB/s."""
    mu = threads / service
    growth = over * mu
    return growth, (timeout - service) / over, growth * task_kib / 1024.0


def pk_mixed(lam, s, p, t):
    """M/G/1 Wq = lambda*E[S^2]/(2(1-rho)) with share p of tasks taking t ms (ms in, ms out)."""
    lam_ms = lam / 1000.0
    es = (1 - p) * s + p * t
    es2 = (1 - p) * s * s + p * t * t
    rho = lam_ms * es
    if rho >= 1:
        raise ValueError("utilization must be below 1")
    base = lam_ms * s * s / (2 * (1 - lam_ms * s))
    return rho, lam_ms * es2 / (2 * (1 - rho)), base


def usl(n, alpha, beta):
    """Universal Scalability Law C(N) = N / (1 + alpha(N-1) + beta N(N-1))."""
    return n / (1 + alpha * (n - 1) + beta * n * (n - 1))


def usl_peak(alpha, beta):
    """N* = sqrt((1-alpha)/beta); beta = 0 is Amdahl with ceiling 1/alpha."""
    return math.inf if beta == 0 else math.sqrt((1 - alpha) / beta)


def burst(mu, over, seconds, cap):
    """Fluid burst: unbounded peak (l-mu)T; bounded fills at C/(l-mu), then drops (l-mu)(T-fill)."""
    g = over * mu
    fill = cap / g
    return g * seconds, fill, max(0.0, g * (seconds - fill)), cap / mu


# --- clients and protocols (RT-09..12) ---


def bdp(mbps, rtt_ms):
    """Bandwidth-delay product in bytes = bit/s * RTT / 8."""
    return mbps * 1e6 * rtt_ms / 1000.0 / 8


def window_cap(window, rtt_ms):
    """Per-stream throughput ceiling window / RTT, in Mbit/s (RFC 9113 flow control)."""
    return window * 8 / (rtt_ms / 1000.0) / 1e6


def ndots(dots, ndots_opt=5, search=3, families=2):
    """Queries on the wire for an external name: (search + 1) names if dots < ndots, else 1; times A/AAAA."""
    names = 1 if dots >= ndots_opt else search + 1
    return names * families


def bomb(wire, ratio, limit, base, cap=4.0):
    """Decompressed MiB per request, requests to fill limit-base, and the limit with a cap C on output."""
    decoded = wire * ratio
    return decoded, math.ceil((limit - base) / decoded), int((limit - base) // cap)


def backtrack(n, ns_per_path):
    """^(a+)+$ against n a's plus a mismatch: 2^n paths; seconds = paths * ns."""
    paths = 2**n
    return paths, paths * ns_per_path / 1e9


# --- async work and workflows (RT-13..16) ---


def poll(records, per_record, interval, headroom=0.5):
    """Serial batch records*t vs max.poll.interval; safe batch floor(interval*headroom/t)."""
    return records * per_record, math.floor(interval * headroom / per_record)


def poison(rate, hours, capacity):
    """Lag while one partition is blocked: rate*t; catch-up time lag/(capacity-rate) in hours."""
    lag = rate * 3600 * hours
    return lag, lag / (capacity - rate) / 3600


def lease(median, sigma, vt, kmax=10000):
    """Log-normal job time vs fixed lease vt: P(D > vt), E[executions], work amplification."""
    mu = math.log(median)

    def surv(t):
        return 1.0 - N01.cdf(math.log(t / median) / sigma)

    def partial(t):
        return N01.cdf((mu + sigma * sigma - math.log(t)) / sigma)

    execs = work = 1.0
    for k in range(1, kmax):
        s = surv(k * vt)
        if s < 1e-12:
            break
        execs += s
        work += partial(k * vt)
    return surv(vt), execs, work


def renew(lease_s, every_s):
    """Longest stall a worker survives: lease - renewal interval."""
    return lease_s - every_s


def herd(n, window, job_s):
    """All tenants in one second vs spread over window: start rate ratio and in-flight jobs."""
    spread = n / window
    return n / 1.0, spread, spread * job_s


def idemtable(tps, days, row_b, idx_b):
    """Idempotency table: rows = TPS*86400*days, data and unique index in GiB."""
    rows = tps * 86400 * days
    return rows, rows * row_b / 2**30, rows * idx_b / 2**30


def history(interval_min, days, per_step=11, fixed=5, limit=51200):
    """Polling workflow history: events = per_step * steps + fixed; day the event-count limit is crossed."""
    steps = days * 1440 / interval_min
    cross = math.ceil((limit - fixed) / per_step)
    return per_step * steps + fixed, cross, cross * interval_min / 1440


def skew(p):
    """Rolling mix with v2 share p: cross-version share 2p(1-p); v1-reads-v2 failure share p(1-p)."""
    return 2 * p * (1 - p), p * (1 - p)


def skew_budget(rps, minutes, f, slo=0.999, days=30):
    """Errors rps*60*minutes*f against the monthly budget (1-SLO)*rps*days*86400."""
    errors = rps * 60 * minutes * f
    return errors, errors / ((1 - slo) * rps * days * 86400)


# --- resilience and diagnosis (RT-17..20) ---


def shutdown_budget(t_converge, t_drain, t_flush, margin=0.2, prestop_factor=1.2):
    """preStop >= converge p99 x 1.2; grace >= (preStop + drain + flush) x (1+margin), rounded up to 5 s."""
    prestop = math.ceil(t_converge * prestop_factor)
    serial = prestop + t_drain + t_flush
    return prestop, serial, int(math.ceil(serial * (1 + margin) / 5.0) * 5)


def envoy_weight(t, window, aggression=1.0, min_weight=0.10):
    """Envoy slow-start coefficient: max(min_weight, (t/window)^(1/aggression)); 1 after the window."""
    if window <= 0 or t >= window:
        return 1.0
    return max(min_weight, (max(t, 1.0) / window) ** (1.0 / aggression))


def naive_close(rate_per_pod, t_converge):
    """Requests lost if the listener closes at SIGTERM while endpoints converge (triangle)."""
    return rate_per_pod * t_converge / 2


def startup_probe(worst_start_s, period=10, factor=1.5):
    """failureThreshold x periodSeconds >= worst start x factor."""
    return math.ceil(worst_start_s * factor / period)


def config_window(workers, period_s, propag_s):
    """Fleet split state after a push: total rollout span and the overlap window."""
    rollout = workers * period_s + propag_s
    return rollout, propag_s + max(workers - 1, 0) * period_s


def dep_bump(rebuilds, deps_per_service):
    """New builds broken by one unbounded transitive dep bump: worst case rebuilds x deps."""
    return rebuilds * deps_per_service


def dump_budget(
    heap_gib,
    file_ratio=1.028,
    stw_plain=0.54,
    stw_gz=3.29,
    write_mib_s=250.0,
    nonheap_gib=2.0,
    limit_gib=None,
):
    """Heap-dump budget: file GiB, STW s (plain / -gz=1), write s, and whether a tmpfs copy fits."""
    file_gib = heap_gib * file_ratio
    res = [
        file_gib,
        heap_gib * stw_plain,
        heap_gib * stw_gz,
        file_gib * 1024.0 / write_mib_s,
    ]
    if limit_gib is not None:
        before = heap_gib + nonheap_gib
        res.append((before + file_gib) - limit_gib)
    return tuple(res)


def fd_estimate(fd_per_topic, topics, baseline):
    """FD after N new topics x partitions/files vs baseline (RT-19 Wikimedia Kafka incident)."""
    return baseline + fd_per_topic * topics


def watchdog_brake(n, brake_frac):
    """Group brake: at most floor(n*frac) self-terminations, the rest only lose readiness."""
    mx = int(n * brake_frac)
    return mx, n - mx


def cruelty(n_timeouts, timeout_min):
    """Minutes until n consecutive GA timeouts trigger the HI verdict (RT-20 Azure 2012)."""
    return n_timeouts * timeout_min


def crash_delay(n, base=10, cap=300):
    """Kubelet restart delays: immediate first, then 10, 20, 40 ... capped at cap s."""
    return [0] + [min(cap, base * 2**i) for i in range(max(n - 1, 0))]


# --- native compiled runtimes: C++ / Rust (RT-23) ---


def _erlang_c(c, a):
    if a >= c:
        return 1.0
    term = 1.0
    prefix = 1.0
    for k in range(1, c):
        term *= a / k
        prefix += term
    top = term * (a / c) * (c / (c - a))
    return top / (prefix + top)


def tokio_starvation(workers, lam, s_async_ms, k_blocked):
    """M-core Tokio pool with k blocked workers: M_eff, rho, P(wait), Wq_mean ms, Wq_P99 ms."""
    m_eff = workers - k_blocked
    if m_eff <= 0:
        raise ValueError("blocked workers must be fewer than total workers")
    mu_1 = 1000.0 / s_async_ms
    a = lam / mu_1
    rho = a / m_eff
    if m_eff <= a:
        return m_eff, rho, 1.0, math.inf, math.inf
    p_wait = _erlang_c(m_eff, a)
    wq_mean = p_wait * s_async_ms / (m_eff - a)
    wq_p99 = (
        math.log(p_wait / 0.01) / ((m_eff - a) / s_async_ms) if p_wait > 0.01 else 0.0
    )
    return m_eff, rho, p_wait, wq_mean, wq_p99


def cpp_unwind(cores, t_ok_us, t_lock_us, t_exc_par_us, p_exc):
    """C++ exception unwinding under global dl_iterate_phdr lock: QPS, share of baseline, 50% drop p_50."""
    q0 = cores * 1e6 / t_ok_us
    wall_us = (t_ok_us + p_exc * t_exc_par_us) / cores + p_exc * t_lock_us
    q = 1e6 / wall_us
    p50 = t_ok_us / (t_exc_par_us + cores * t_lock_us)
    return q, q / q0, p50


def coredump_budget(rss_gib, disk_mib_s, free_disk_gib):
    """Raw core dump stall (s) and crashes before exhausting free_disk_gib."""
    write_s = rss_gib * 1024.0 / disk_mib_s
    crashes = math.floor(free_disk_gib / rss_gib)
    return write_s, crashes


def sanitizer_cost(
    fleet_pods,
    pod_vcpu,
    pod_ram_gib,
    shadow_pods,
    ram_mult,
    usd_vcpu=0.04,
    usd_gib=0.005,
):
    """Shadow sanitizer pod pool overhead: extra CPU%, extra RAM%, blended cost%."""
    fleet_vcpu = fleet_pods * pod_vcpu
    fleet_ram = fleet_pods * pod_ram_gib
    extra_vcpu = shadow_pods * pod_vcpu
    extra_ram = shadow_pods * pod_ram_gib * ram_mult
    base_cost = fleet_vcpu * usd_vcpu + fleet_ram * usd_gib
    extra_cost = extra_vcpu * usd_vcpu + extra_ram * usd_gib
    return extra_vcpu / fleet_vcpu, extra_ram / fleet_ram, extra_cost / base_cost


def _f(args, i, default=None):
    if len(args) > i:
        return float(args[i])
    if default is None:
        raise IndexError("missing argument")
    return default


def run(cmd, a):
    """Dispatch one subcommand; returns the printed line."""
    if cmd == "jvmheap":
        heap, fixed = jvm_heap(_f(a, 0), _f(a, 1))
        return f"non-heap fixed {fixed:.0f} MiB, largest -Xmx {heap:.0f} MiB ({heap / _f(a, 0):.1%} of limit)"
    if cmd == "gogc":
        peak, period, cores = gogc(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3))
        return f"peak heap {peak:.0f} MiB, one cycle every {period:.2f} s, GC {cores:.3f} cores"
    if cmd == "memlimit":
        return f"heap goal {memlimit_goal(_f(a, 0), _f(a, 1)):.1f} MiB"
    if cmd == "v8old":
        return f"default old space {v8_old_space(_f(a, 0)):.0f} MiB"
    if cmd == "cow":
        r = cow(_f(a, 0), _f(a, 1), int(_f(a, 2)))
        return ", ".join(f"{k} {v:.0f} MiB" for k, v in r.items())
    if cmd == "arenas":
        return f"arena cap {arenas(int(_f(a, 0)))}"
    if cmd == "decay":
        return f"purged {smootherstep(_f(a, 0)):.1%}"
    if cmd == "little":
        return f"in flight {little(_f(a, 0), _f(a, 1)):.2f}"
    if cmd == "amdahl":
        return f"speed-up x{amdahl(_f(a, 0), _f(a, 1)):.2f} (limit x{1 / _f(a, 0):.1f})"
    if cmd == "overflow":
        g, t, mib = overflow(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3), _f(a, 4))
        return f"queue grows {g:.0f}/s, first timeout after {t:.1f} s, memory +{mib:.2f} MiB/s"
    if cmd == "pk":
        rho, wq, base = pk_mixed(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3))
        return f"rho {rho:.3f}, mean wait {wq:.2f} ms (no blocking {base:.3f} ms, x{wq / base:.1f})"
    if cmd == "usl":
        n, al, be = _f(a, 0), _f(a, 1), _f(a, 2)
        peak = usl_peak(al, be)
        tail = (
            "no peak"
            if math.isinf(peak)
            else f"N* {peak:.1f}, C(N*) {usl(peak, al, be):.2f}"
        )
        return f"C({n:g}) {usl(n, al, be):.2f}, {tail}"
    if cmd == "burst":
        q, fill, dropped, wait = burst(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3))
        return f"unbounded peak {q:.0f}, bounded fills at {fill:.1f} s, drops {dropped:.0f}, max wait {wait:.3f} s"
    if cmd == "bdp":
        b = bdp(_f(a, 0), _f(a, 1))
        return f"BDP {b:,.0f} B ({b / 2**20:.2f} MiB)"
    if cmd == "window":
        return f"per-stream cap {window_cap(_f(a, 0), _f(a, 1)):.2f} Mbit/s"
    if cmd == "ndots":
        return f"{ndots(_f(a, 0), _f(a, 1, 5), int(_f(a, 2, 3)))} queries for one external lookup"
    if cmd == "bomb":
        d, n, nmax = bomb(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3))
        return f"decoded {d:.0f} MiB per request, {n} requests fill the headroom, {nmax} with a 4 MiB cap"
    if cmd == "backtrack":
        p, s = backtrack(int(_f(a, 0)), _f(a, 1))
        return f"{p:,} paths, {s:.2f} s"
    if cmd == "poll":
        t, safe = poll(_f(a, 0), _f(a, 1), _f(a, 2))
        return (
            f"batch {t:.0f} s vs interval {_f(a, 2):.0f} s, safe batch {safe} records"
        )
    if cmd == "poison":
        lag, h = poison(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"lag {lag:,.0f}, catch-up {h:.2f} h"
    if cmd == "lease":
        p, n, w = lease(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"P(redelivered) {p:.1%}, executions per job {n:.3f}, work x{w:.3f}"
    if cmd == "renew":
        return f"tolerable stall {renew(_f(a, 0), _f(a, 1)):.0f} s"
    if cmd == "herd":
        peak, spread, inflight = herd(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"herd {peak:,.0f}/s vs spread {spread:,.0f}/s (x{peak / spread:.0f}), {inflight:,.0f} in flight"
    if cmd == "idemtable":
        rows, data, idx = idemtable(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3))
        return f"{rows:,.0f} rows, data {data:.1f} GiB, unique index {idx:.1f} GiB"
    if cmd == "history":
        events, step, day = history(_f(a, 0), _f(a, 1))
        return f"{events:,.0f} events, count limit crossed at step {step:,} (day {day:.1f})"
    if cmd == "skew":
        cross, fail = skew(_f(a, 0))
        return f"cross-version {cross:.1%}, v1-reads-v2 failures {fail:.1%}"
    if cmd == "skewbudget":
        errors, share = skew_budget(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"{errors:,.0f} errors = {share:.1%} of a 30-day 99.9% budget"
    if cmd == "shutdown":
        pre, ser, need = shutdown_budget(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"preStop {pre} s, serial {ser} s, grace {need} s"
    if cmd == "envoy":
        w = envoy_weight(_f(a, 0), _f(a, 1))
        return f"slow-start coefficient {w:.2f} (arrival lambda scaled by it)"
    if cmd == "naiveclose":
        lost = naive_close(_f(a, 0), _f(a, 1))
        return f"~{lost:.0f} requests lost per pod closed at SIGTERM"
    if cmd == "startprobe":
        th = startup_probe(_f(a, 0), _f(a, 1, 10), _f(a, 2, 1.5))
        return f"failureThreshold {th} (period {_f(a, 1, 10):.0f} s)"
    if cmd == "configwindow":
        total, split = config_window(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"rollout {total:.0f} s, split-config window {split:.0f} s"
    if cmd == "depbump":
        br = dep_bump(_f(a, 0), _f(a, 1))
        return f"worst case {br:,.0f} broken builds from one unbounded dep"
    if cmd == "dumpbudget":
        f_gib, stw, stwz, w_s = dump_budget(_f(a, 0))
        return (
            f"file {f_gib:.1f} GiB, STW {stw:.1f} s plain / {stwz:.0f} s -gz=1, "
            f"write {w_s:.0f} s at 250 MiB/s"
        )
    if cmd == "tmpfsdump":
        f_gib, stw, stwz, w_s, overshoot = dump_budget(
            _f(a, 0), limit_gib=_f(a, 1), nonheap_gib=_f(a, 2)
        )
        return (
            f"file {f_gib:.1f} GiB counted in-container; peak overshoots limit by {overshoot:.1f} GiB "
            f"(STW {stw:.1f} s plain)"
        )
    if cmd == "fdestimate":
        fd = fd_estimate(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"{fd:,.0f} FDs open"
    if cmd == "watchdog":
        mx, kept = watchdog_brake(int(_f(a, 0)), _f(a, 1))
        return f"brake allows {mx} exits, keeps {kept} replicas"
    if cmd == "cruelty":
        m = cruelty(_f(a, 0), _f(a, 1))
        return f"{m:.0f} min to the HARDWARE fault verdict"
    if cmd == "crashdelay":
        ds = crash_delay(int(_f(a, 0)))
        return f"restart delays {ds} s"
    if cmd == "tokiostarv":
        m_eff, rho, p_wait, wq, p99 = tokio_starvation(
            int(_f(a, 0)), _f(a, 1), _f(a, 2), int(_f(a, 3))
        )
        if math.isinf(wq):
            return f"M_eff {m_eff}, rho {rho:.3f}, UNSTABLE (queue diverges)"
        return (
            f"M_eff {m_eff}, rho {rho:.3f}, P(wait) {p_wait:.4f}, "
            f"Wq {wq:.3f} ms, P99 wait {p99:.3f} ms"
        )
    if cmd == "cppunwind":
        q, share, p50 = cpp_unwind(_f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3), _f(a, 4))
        return f"QPS {q:,.1f} ({share:.1%} of baseline), 50% drop at p={p50:.2%}"
    if cmd == "coredump":
        write_s, crashes = coredump_budget(_f(a, 0), _f(a, 1), _f(a, 2))
        return f"write stall {write_s:.2f} s, fills disk after {crashes} crashes"
    if cmd == "sanitizercost":
        cpu_p, ram_p, cost_p = sanitizer_cost(
            _f(a, 0), _f(a, 1), _f(a, 2), _f(a, 3), _f(a, 4)
        )
        return f"extra CPU +{cpu_p:.2%}, RAM +{ram_p:.2%}, blended cost +{cost_p:.2%}"
    raise KeyError(cmd)


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 0
    try:
        print(run(argv[1], argv[2:]))
    except KeyError:
        print(f"unknown subcommand {argv[1]!r}\n{__doc__}", file=sys.stderr)
        return 2
    except (IndexError, ValueError) as exc:
        print(f"{argv[1]}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
