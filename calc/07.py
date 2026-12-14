#!/usr/bin/env python3
"""RT-07 worked examples: lock contention, USL retrograde, RWLock starvation, false sharing.

Units: time in ms unless the name says ns / cycles; throughput in ops/s;
memory in bytes, KiB (1024 B) and MiB (1024 KiB). Parameters marked
"illustrative" are made up for the worked example; everything else is
copied from the cited public source. Standard library only.
"""
import math
import random

# ---------------------------------------------------------------- USL


def usl(n, alpha, beta):
    """Relative capacity C(N) = N / (1 + alpha(N-1) + beta N(N-1)).

    Source: N. J. Gunther, "A General Theory of Computational Scalability
    Based on Rational Functions", arXiv:0808.1431 (2008); Perf Dynamics USL page.
    alpha = contention (queueing for shared resources),
    beta  = coherency (delay for data to become consistent).
    """
    return n / (1 + alpha * (n - 1) + beta * n * (n - 1))


def usl_peak(alpha, beta):
    """N* = sqrt((1 - alpha) / beta); beta = 0 reduces to Amdahl with ceiling 1/alpha."""
    if beta == 0:
        return math.inf
    return math.sqrt((1 - alpha) / beta)


USL_ALPHA = 0.05                      # illustrative
USL_BETAS = [0.0, 0.0002, 0.001]      # illustrative
USL_NS = [1, 8, 16, 32, 48, 64]


def usl_table():
    """C(N) for the three illustrative beta values; peak N*, C(N*), and C(64)/C(N*)."""
    out = []
    for b in USL_BETAS:
        row = {"beta": b, "C": [round(usl(n, USL_ALPHA, b), 2) for n in USL_NS]}
        if b == 0:
            row["ceiling"] = round(1 / USL_ALPHA, 1)
        else:
            ns = usl_peak(USL_ALPHA, b)
            n_int = max(range(1, 200), key=lambda k: usl(k, USL_ALPHA, b))
            row["n_star"] = round(ns, 1)
            row["n_int"] = n_int
            row["c_peak"] = round(usl(n_int, USL_ALPHA, b), 2)
            row["c64_over_peak"] = round(usl(64, USL_ALPHA, b) / usl(n_int, USL_ALPHA, b), 3)
        out.append(row)
    return out


# illustrative load-test points: (threads, throughput req/s); X(1) = 1000
USL_FIT_POINTS = [(1, 1000), (2, 1940), (4, 3610), (8, 6020), (16, 7900), (24, 8050), (32, 7600)]


def usl_fit(points=USL_FIT_POINTS):
    """Least squares (no intercept) on y = N/C - 1 = alpha (N-1) + beta N(N-1), C = X(N)/X(1).

    Linearisation as in Gunther, Guerrilla Capacity Planning (USL regression);
    solved with 2x2 normal equations.
    """
    x1 = points[0][1]
    s11 = s12 = s22 = t1 = t2 = 0.0
    for n, x in points[1:]:
        c = x / x1
        y = n / c - 1
        a, b = n - 1, n * (n - 1)
        s11 += a * a
        s12 += a * b
        s22 += b * b
        t1 += a * y
        t2 += b * y
    det = s11 * s22 - s12 * s12
    alpha = (t1 * s22 - t2 * s12) / det
    beta = (s11 * t2 - s12 * t1) / det
    ns = usl_peak(alpha, beta)
    return {
        "alpha": round(alpha, 4),
        "beta": round(beta, 5),
        "n_star": round(ns, 1),
        "x_peak": round(x1 * usl(round(ns), alpha, beta)),
        "x_48": round(x1 * usl(48, alpha, beta)),
    }


# ---------------------------------------------------------------- one mutex


def lock_ceiling(s_ms=2.0, n_threads=32, z_ms=8.0):
    """Upper bound X <= min(N/(S+Z), 1/S) for a closed system with one lock.

    S = hold time per request, Z = work outside the lock (illustrative 8 ms).
    Operational laws (interactive response-time law R = N/X - Z).
    With N above N* = (S+Z)/S, X = 1/S and every request waits (N-1)S - Z
    under FIFO handoff; worst single wait with all others queued is (N-1)S.
    """
    x_max = 1000.0 / s_ms
    n_star = (s_ms + z_ms) / s_ms
    cycle = n_threads / x_max * 1000.0          # ms per loop of one thread
    in_lock = cycle - z_ms                       # wait + hold
    wait = in_lock - s_ms
    worst = (n_threads - 1) * s_ms
    cores_busy = x_max * (s_ms + z_ms) / 1000.0  # utilisation law: X * demand
    return {"x_max": x_max, "n_star": n_star, "cycle_ms": cycle,
            "in_lock_ms": in_lock, "wait_ms": wait, "worst_fifo_ms": worst,
            "cores_busy": cores_busy}


def _lindley(lam_per_s, service, n=400_000, seed=7):
    """Lindley recursion W_{k+1} = max(0, W_k + S_k - A_{k+1}); Poisson arrivals.

    service() returns one hold time in ms. Returns (mean, P99) wait in ms.
    """
    rnd = random.Random(seed)
    lam = lam_per_s / 1000.0
    w, ws = 0.0, []
    for _ in range(n):
        ws.append(w)
        w = max(0.0, w + service(rnd) - rnd.expovariate(lam))
    ws.sort()
    return sum(ws) / n, ws[int(0.99 * n)]


def md1(lams=(300, 400, 450, 480), s_ms=2.0):
    """M/D/1 mean wait Wq = rho S / (2(1 - rho)) (Pollaczek-Khinchine), plus seeded P99."""
    out = []
    for lam in lams:
        rho = lam * s_ms / 1000.0
        wq = rho * s_ms / (2 * (1 - rho))
        _, p99 = _lindley(lam, lambda r: s_ms)
        out.append({"lam": lam, "rho": round(rho, 2), "wq": round(wq, 1), "p99": round(p99, 1)})
    return out


def io_under_lock(lam=300, s_ms=2.0, p_io=0.01, io_ms=50.0):
    """1% of critical sections also do a 50 ms synchronous I/O (illustrative).

    E[S] = S + p*IO, E[S^2] = (1-p)S^2 + p(S+IO)^2; M/G/1 P-K Wq = lam E[S^2] / (2(1-rho)).
    """
    es = s_ms + p_io * io_ms
    es2 = (1 - p_io) * s_ms ** 2 + p_io * (s_ms + io_ms) ** 2
    lam_ms = lam / 1000.0
    rho = lam_ms * es
    wq = lam_ms * es2 / (2 * (1 - rho))
    rho0 = lam_ms * s_ms
    wq0 = rho0 * s_ms / (2 * (1 - rho0))
    _, p99 = _lindley(lam, lambda r: s_ms + (io_ms if r.random() < p_io else 0.0))
    _, p99_0 = _lindley(lam, lambda r: s_ms)
    return {"es": es, "es2": round(es2, 2), "ceiling": round(1000 / es), "rho": round(rho, 2),
            "wq": round(wq, 1), "wq0": round(wq0, 1), "ratio": round(wq / wq0, 1),
            "p99": round(p99, 1), "p99_0": round(p99_0, 1), "rho_450": round(0.45 * es, 3)}


def convoy_handoff(inter_arrival=2000, hold=1000, c_switch=4000):
    """Joe Duffy (2006) example: arrival every 2,000 cycles, 1,000-cycle hold,
    context switch C = 4,000 cycles. Fair handoff makes effective hold = hold + C.
    """
    rho_unfair = hold / inter_arrival
    rho_fair = (hold + c_switch) / inter_arrival
    return {"rho_unfair": rho_unfair, "rho_fair": rho_fair,
            "eff_hold": hold + c_switch, "arrivals_during_c": c_switch / inter_arrival}


# ---------------------------------------------------------------- RWLock


def rw_writer_wait(lams=(5000, 10000, 20000, 30000), s_ms=0.5):
    """Reader-preferring RWLock: a writer needs a moment with zero readers.

    Readers: Poisson rate lam, hold S each -> M/G/inf; one continuous busy
    period lasts E[B] = (e^rho - 1)/lam, rho = lam S (standard M/G/inf result).
    Illustrative parameters.
    """
    out = []
    for lam in lams:
        rho = lam * s_ms / 1000.0
        eb_s = (math.exp(rho) - 1) / lam
        out.append({"lam": lam, "rho": rho, "eb_ms": round(eb_s * 1000, 2), "eb_s": round(eb_s, 2),
                    "p_busy": round(1 - math.exp(-rho), 4)})
    return out


def rw_writer_wait_mc(lam=5000, s_ms=0.5, horizon_s=60, seed=11, writers=20000):
    """Monte Carlo check: a writer arriving at a random time waits until reader count is 0.

    Builds idle gaps [busy_end, next_arrival) of the reader process, then for each
    random writer time finds the next idle instant with bisect.
    """
    import bisect
    rnd = random.Random(seed)
    lam_ms = lam / 1000.0
    horizon = horizon_s * 1000.0
    t, busy_end = 0.0, 0.0
    gap_start, gap_end = [], []
    while t < horizon:
        t += rnd.expovariate(lam_ms)
        if t > busy_end:
            gap_start.append(busy_end)
            gap_end.append(t)
        busy_end = max(busy_end, t + s_ms)
    waits = []
    for _ in range(writers):
        w = rnd.uniform(1000.0, horizon - 1000.0)
        j = bisect.bisect_right(gap_end, w)
        waits.append(0.0 if gap_start[j] <= w else gap_start[j] - w)
    waits.sort()
    n = len(waits)
    return {"lam": lam, "mean_ms": round(sum(waits) / n, 2), "p99_ms": round(waits[int(0.99 * n)], 2),
            "p_wait": round(sum(1 for x in waits if x > 0) / n, 3)}


def writer_pref_block(reader_ms=200, writer_at=10, writer_hold=1, read_rate=5000):
    """Writer-preferring RWLock (Go RWMutex): once a writer waits, new readers block.

    One slow reader holds 0-200 ms, writer arrives at 10 ms, holds 1 ms (illustrative).
    New readers arriving in [10, 201] ms block; count = rate x window.
    """
    window = reader_ms + writer_hold - writer_at
    return {"window_ms": window, "blocked": round(read_rate * window / 1000), "max_block_ms": window}


# ---------------------------------------------------------------- atomics, false sharing


DISRUPTOR_MS = [  # LMAX Disruptor paper (2011) Table 1, 500 million increments
    ("单线程", 300),
    ("单线程 + 锁", 10_000),
    ("双线程 + 锁", 224_000),
    ("单线程 + CAS", 5_700),
    ("双线程 + CAS", 30_000),
    ("单线程 + volatile 写", 4_700),
]


def disruptor_per_op():
    """ns per increment = ms * 1e6 / 5e8 (Thompson et al., LMAX Disruptor, 2011)."""
    per = {k: round(v * 1e6 / 5e8, 1) for k, v in DISRUPTOR_MS}
    d = dict(DISRUPTOR_MS)
    return {"per_op_ns": per,
            "two_lock_vs_single": round(d["双线程 + 锁"] / d["单线程"], 1),
            "two_lock_vs_one_lock": round(d["双线程 + 锁"] / d["单线程 + 锁"], 1),
            "two_cas_vs_one_cas": round(d["双线程 + CAS"] / d["单线程 + CAS"], 2)}


def go_rwmutex_17973(base=72.6, worst=602.0):
    """golang/go#17973: RLock/RUnlock ns/op at 1 goroutine vs 256 goroutines (-cpu 64)."""
    return round(worst / base, 1)


def netflix_cacheline(line=64, ptr=8):
    """Two adjacent 8 B fields split across lines with probability ptr/line (Netflix 2022)."""
    return {"p_split": ptr / line, "pct": round(100 * ptr / line, 1)}


def netflix_rps(final=350, gain=3.5):
    """Initial m5.12xl RPS implied by '~350 RPS ... 3.5x improvement' (derived, not stated)."""
    return round(final / gain)


def haproxy_ratios():
    """HAProxy 'The State of SSL Stacks' (2025) numbers -> ratios used in text."""
    return {"relink": round(140_000 / 400), "lock_atomic_pct": 27 + 26,
            "light_locks_gain": round(36_000 / 21_000, 2), "v111_vs_v30": round(48_000 / 21_000, 2)}


def padding_cost(cores=64, line=64, counters=10_000, word=8):
    """Per-core padded counters: cores x line bytes each (illustrative)."""
    per = cores * line
    total = per * counters
    plain = word * counters
    return {"per_counter_kib": per / 1024, "total_mib": round(total / 1024 / 1024, 1),
            "plain_kib": round(plain / 1024, 1), "ratio": total // plain}


if __name__ == "__main__":
    print("== USL alpha =", USL_ALPHA, "N =", USL_NS)
    for r in usl_table():
        print(r)
    print("usl_fit:", usl_fit())
    print("== lock_ceiling:", lock_ceiling())
    print("== md1 (S=2 ms):")
    for r in md1():
        print("  ", r)
    print("== io_under_lock:", io_under_lock())
    print("== convoy_handoff:", convoy_handoff())
    print("== rw_writer_wait:")
    for r in rw_writer_wait():
        print("  ", r)
    print("   MC:", rw_writer_wait_mc())
    print("   MC:", rw_writer_wait_mc(lam=10000, horizon_s=200))
    print("== writer_pref_block:", writer_pref_block())
    print("== disruptor_per_op:", disruptor_per_op())
    print("== go#17973 ratio:", go_rwmutex_17973())
    print("== netflix_cacheline:", netflix_cacheline(), "initial RPS (derived):", netflix_rps())
    print("== haproxy_ratios:", haproxy_ratios())
    print("== padding_cost:", padding_cost())
