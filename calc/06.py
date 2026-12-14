#!/usr/bin/env python3
"""RT-06 worked examples: blocking work on a single-threaded event loop (M/G/1),
a 1.3 s JSON parse stall, libuv threadpool queueing (M/M/c Erlang C and FIFO
saturation), GIL switch-interval convoy, CPU-bound threads under the GIL, and
goroutine leak time-to-OOM.

Standard library only. Every number quoted in book/06-event-loop-async-gil.md
and in figures/06-event-loop-async-gil/*.json is printed by main().
All parameters marked "illustrative" are assumptions, not measurements.
Units: ms = 1e-3 s; KiB = 1024 B, MiB = 2**20 B, GiB = 2**30 B. "MB" in quoted
sources is kept as written by the source. "Mean" and "P99" are stated per use.
"""

import math
import random

KIB = 1024
MIB = 1024 * KIB
GIB = 1024 * MIB


def pk_wait_ms(lam_per_s, es_ms, es2_ms2):
    """Pollaczek-Khinchine mean waiting time in queue for M/G/1 (FIFO).

        Wq = lambda * E[S^2] / (2 * (1 - rho)),  rho = lambda * E[S]
    Equivalent to Wikipedia's W' = (rho + lambda*mu*Var(S)) / (2*(mu - lambda)).
    Source: Pollaczek-Khinchine formula (Wikipedia).
    """
    lam = lam_per_s / 1000.0  # per ms
    rho = lam * es_ms
    if rho >= 1:
        return rho, math.inf
    return rho, lam * es2_ms2 / (2 * (1 - rho))


def pk_mixed_blocking(lam=500.0, s_normal_ms=1.0, p_block=0.01, t_block_ms=50.0):
    """Chapter 1 budget: one event loop, a fraction p of tasks run t_block ms of
    synchronous code on the loop thread; the rest take s_normal ms (illustrative,
    deterministic). Every task waits the same Wq under FIFO + Poisson arrivals.

        E[S]   = (1-p)*s + p*T
        E[S^2] = (1-p)*s^2 + p*T^2
        Wq     = lambda*E[S^2] / (2*(1-rho))
    Baseline: same lambda, all tasks s ms (M/D/1).
    The T^2 term is why a 1% tail dominates: p*T^2 = 25 ms^2 vs 0.99 ms^2.
    """
    es = (1 - p_block) * s_normal_ms + p_block * t_block_ms
    es2 = (1 - p_block) * s_normal_ms ** 2 + p_block * t_block_ms ** 2
    rho, wq = pk_wait_ms(lam, es, es2)
    rho0, wq0 = pk_wait_ms(lam, s_normal_ms, s_normal_ms ** 2)
    return {"es": es, "es2": es2, "rho": rho, "wq": wq, "rho0": rho0, "wq0": wq0,
            "ratio": wq / wq0, "tail_term": p_block * t_block_ms ** 2}


def lindley_p99(lam=500.0, s_normal_ms=1.0, p_block=0.01, t_block_ms=50.0,
                n=1_000_000, seed=6):
    """Seeded Monte Carlo of the same M/G/1 FIFO queue with the Lindley recursion
        W_{n+1} = max(0, W_n + S_n - A_{n+1})
    Source: Lindley equation (Wikipedia). Returns mean and P50/P99 of the response
    time (wait + own service) of the normal (1 ms) requests only. A real event loop
    is not strictly FIFO, so this is an approximation.
    """
    rng = random.Random(seed)
    lam_ms = lam / 1000.0
    w = 0.0
    resp = []
    for _ in range(n):
        blocked = rng.random() < p_block
        s = t_block_ms if blocked else s_normal_ms
        if not blocked:
            resp.append(w + s)
        a = rng.expovariate(lam_ms)
        w = max(0.0, w + s - a)
    resp.sort()
    k = len(resp)
    return {"mean": sum(resp) / k, "p50": resp[int(0.50 * k)], "p99": resp[int(0.99 * k)]}


def stall_backlog(stall_s=1.3, lam=500.0, s_normal_ms=1.0):
    """A single synchronous stall (Node docs: JSON.parse of a 50MB string took
    1.3 s) at lam req/s, service s_normal ms (illustrative).
        backlog = lam * stall
        drain   = backlog / (mu - lam),  mu = 1000 / s_normal
    Ignores arrivals' own randomness (deterministic fluid approximation).
    """
    mu = 1000.0 / s_normal_ms
    backlog = lam * stall_s
    drain = backlog / (mu - lam)
    window = stall_s + drain
    return {"backlog": backlog, "drain_s": drain, "window_s": window,
            "affected": lam * window, "max_wait_s": stall_s}


def erlang_c(c, a):
    """Erlang C probability of waiting for M/M/c with offered load a Erlang.
        C(c,a) = [a^c/c! * c/(c-a)] / [sum_{k<c} a^k/k! + a^c/c! * c/(c-a)]
        Wq = C / (c*mu - lambda)
    Source: Erlang (unit), Erlang C formula (Wikipedia).
    """
    if a >= c:
        return 1.0
    top = a ** c / math.factorial(c) * c / (c - a)
    bottom = sum(a ** k / math.factorial(k) for k in range(c)) + top
    return top / bottom


def uv_pool_mmc(c=4, fs_rate=1000.0, fs_ms=2.0, dns_rate=20.0, dns_ms=20.0):
    """libuv threadpool (default 4 threads, libuv docs) shared by fs ops and
    dns.lookup (getaddrinfo on the pool, Node dns docs). Rates and durations are
    illustrative. M/M/c approximation with the mixed mean service time:
        a   = fs_rate*fs_ms + dns_rate*dns_ms   (Erlang)
        E[S]= a / (fs_rate + dns_rate)
        Wq  = C(c,a) * E[S] / (c - a)
    Exponential service is an assumption; the mix is not exponential.
    """
    lam = fs_rate + dns_rate
    a = (fs_rate * fs_ms + dns_rate * dns_ms) / 1000.0
    es = a / lam * 1000.0
    if a >= c:
        return {"a": a, "rho": a / c, "pwait": 1.0, "wq": math.inf, "es": es}
    pw = erlang_c(c, a)
    wq = pw * es / (c - a)
    return {"a": a, "rho": a / c, "pwait": pw, "wq": wq, "es": es}


def uv_pool_saturation(c=4, fs_rate=1000.0, fs_ms=2.0, dns_rate=20.0, dns_hold_s=5.0):
    """Upstream DNS stops answering; each getaddrinfo holds a pool thread for at
    least the resolver timeout (resolv.conf: default timeout 5 s, attempts 2).
    FIFO pool, long-run throughput:
        E[S_mix]   = (fs_rate*fs_ms + dns_rate*dns_hold) / (fs_rate + dns_rate)
        capacity   = c / E[S_mix]
        queue grow = arrivals - capacity
        threads needed for stability = (fs_rate*fs_ms + dns_rate*dns_hold)
    Time until all c threads hold a DNS call: c / dns_rate.
    """
    lam = fs_rate + dns_rate
    work_s = fs_rate * fs_ms / 1000.0 + dns_rate * dns_hold_s
    es_mix_ms = work_s / lam * 1000.0
    cap = c / (es_mix_ms / 1000.0)
    return {"arrivals": lam, "es_mix_ms": es_mix_ms, "capacity": cap,
            "growth": lam - cap, "threads_needed": work_s,
            "t_fill_s": c / dns_rate, "fs_share": fs_rate / lam}


def gil_convoy(reacquires=2560, interval_ms=5.0, measured_s=12.340,
               msgs=640, msg_bytes=16384, recv_bytes=8192):
    """GIL convoy bound: an I/O thread that releases the GIL on every call and
    must wait up to one switch interval (default 5 ms, ceval_gil.c
    DEFAULT_INTERVAL 5000 us) to get it back while a CPU thread spins.
        extra <= k * interval
    Consistency check against bpo-7946 (inference): 640 x 16384 B echoed with
    recv(8192) -> ~1280 recv + ~1280 sendall = ~2560 reacquisitions.
    """
    total = msgs * msg_bytes
    recvs = total // recv_bytes
    k = 2 * recvs
    bound = k * interval_ms / 1000.0
    return {"total_bytes": total, "recvs": recvs, "k": k, "bound_s": bound,
            "measured_s": measured_s, "bps": total / measured_s,
            "per_req_10": 10 * interval_ms, "ratio_264": measured_s / 1.064}


def gil_cpu_threads(threads=4, cpu_s=1.0, ft_overhead=0.10):
    """CPU-bound threads: with the GIL they run one at a time,
        wall_gil ~= threads * cpu_s
    Free-threaded build, ideal upper bound with threads <= cores:
        wall_ft ~= cpu_s * (1 + overhead)
    Overhead: Python 3.14 What's New says single-threaded penalty is roughly
    5-10%; 10% is taken. Ignores contention on shared objects.
    """
    gil = threads * cpu_s
    ft = cpu_s * (1 + ft_overhead)
    return {"gil": gil, "ft": ft, "speedup": gil / ft}


def goroutine_leak_ttl(rate=1000.0, leak_kib=4.0, limit_gib=4.0, base_gib=1.0,
                       alarm=0.80):
    """Chapter 4: each request leaks one goroutine retaining leak_kib (stack plus
    whatever it references; 4 KiB illustrative, runtime stackMin is 2048 B).
        growth = rate * leak_kib            (KiB/s)
        t_full = limit / growth             (from zero)
        t_oom  = (limit - base) / growth    (base RSS illustrative)
        t_alarm= (alarm*limit - base) / growth
    """
    growth_mib = rate * leak_kib / 1024.0
    limit_mib = limit_gib * 1024.0
    base_mib = base_gib * 1024.0
    t_full = limit_mib / growth_mib
    t_oom = (limit_mib - base_mib) / growth_mib
    t_alarm = (alarm * limit_mib - base_mib) / growth_mib
    return {"growth_mib_s": growth_mib, "growth_b_s": rate * leak_kib * KIB,
            "t_full": t_full, "t_oom": t_oom, "t_alarm": t_alarm,
            "window": t_oom - t_alarm, "goroutines": rate * t_oom,
            "goroutines_full": rate * t_full, "alarm_mib": alarm * limit_mib}


def main():
    print("== 1. pk_mixed_blocking (500 req/s, 1% x 50 ms, others 1 ms) ==")
    r = pk_mixed_blocking()
    print(f"E[S]={r['es']:.2f} ms  E[S^2]={r['es2']:.2f} ms^2  rho={r['rho']:.3f}")
    print(f"Wq={r['wq']:.2f} ms  baseline rho={r['rho0']:.2f} Wq={r['wq0']:.2f} ms  "
          f"ratio={r['ratio']:.0f}x  tail term p*T^2={r['tail_term']:.0f} ms^2")
    print("-- sweep T (Wq mean, P99 by Monte Carlo, normal requests) --")
    base = lindley_p99(t_block_ms=1.0, p_block=0.0)
    print(f"T=none  mean={base['mean']:.2f}  P50={base['p50']:.2f}  P99={base['p99']:.2f} ms")
    for t in (10, 20, 50, 80):
        r = pk_mixed_blocking(t_block_ms=t)
        mc = lindley_p99(t_block_ms=t)
        print(f"T={t:>3} ms rho={r['rho']:.3f} Wq={r['wq']:.1f} ms  MC mean={mc['mean']:.1f}"
              f"  P50={mc['p50']:.1f}  P99={mc['p99']:.1f} ms  P99/base={mc['p99']/base['p99']:.0f}x")
    print("-- seed sensitivity of the Monte Carlo P99 (T=50 and T=80) --")
    for sd in (1, 2, 3, 6):
        a, b = lindley_p99(seed=sd), lindley_p99(t_block_ms=80.0, seed=sd)
        print(f"seed={sd} T=50 P99={a['p99']:.1f} ms  T=80 P99={b['p99']:.1f} ms")

    print("\n== 1b. stall_backlog (1.3 s JSON.parse at 500 req/s) ==")
    s = stall_backlog()
    print(f"backlog={s['backlog']:.0f} req  drain={s['drain_s']:.1f} s  "
          f"window={s['window_s']:.1f} s  affected~{s['affected']:.0f} req")
    s2 = stall_backlog(stall_s=1.0, lam=1000.0, s_normal_ms=0.5)
    print(f"1 s stall at 1000 req/s, 0.5 ms service: backlog={s2['backlog']:.0f}")

    print("\n== 2. uv_pool_mmc (fs 1000/s x 2 ms + dns.lookup 20/s) ==")
    for c in (4, 8, 16):
        for d in (20, 50, 80):
            m = uv_pool_mmc(c=c, dns_ms=d)
            print(f"c={c:>2} dns={d} ms a={m['a']:.1f} rho={m['rho']:.3f} "
                  f"E[S]={m['es']:.2f} ms P(wait)={m['pwait']:.3f} Wq={m['wq']:.2f} ms "
                  f"capacity={c / m['es'] * 1000:.0f}/s")

    print("\n== 2b. uv_pool_saturation (dns.lookup holds 5 s) ==")
    for c in (4, 16, 64):
        u = uv_pool_saturation(c=c)
        print(f"c={c:>2} arrivals={u['arrivals']:.0f}/s E[S_mix]={u['es_mix_ms']:.1f} ms "
              f"capacity={u['capacity']:.0f}/s growth={u['growth']:.0f}/s "
              f"threads_needed={u['threads_needed']:.0f} t_fill={u['t_fill_s']:.1f} s "
              f"fs_share={u['fs_share']:.1%}")
    u = uv_pool_saturation()
    print(f"queue after a 30 s DNS outage with 4 threads: {u['growth'] * 30:.0f} tasks")

    print("\n== 3. gil_convoy (bpo-7946 consistency, inference) ==")
    g = gil_convoy()
    print(f"total={g['total_bytes']} B recvs={g['recvs']} k={g['k']} bound={g['bound_s']:.1f} s "
          f"measured={g['measured_s']} s bytes/s={g['bps']:.0f} 10 reacq={g['per_req_10']:.0f} ms "
          f"3.2/2.6={g['ratio_264']:.1f}x")
    c = gil_cpu_threads()
    print(f"4 threads x 1 s CPU: GIL wall={c['gil']:.1f} s  free-threaded ideal={c['ft']:.1f} s "
          f"speedup={c['speedup']:.1f}x")

    print("\n== 4. goroutine_leak_ttl ==")
    g = goroutine_leak_ttl()
    print(f"growth={g['growth_b_s']:.0f} B/s = {g['growth_mib_s']:.5f} MiB/s")
    print(f"4 GiB from zero: {g['t_full']:.3f} s = {g['t_full']/60:.1f} min, "
          f"{g['goroutines_full']:.0f} goroutines")
    print(f"base 1 GiB: OOM at {g['t_oom']:.1f} s = {g['t_oom']/60:.1f} min, "
          f"{g['goroutines']:.0f} goroutines; 80% alarm ({g['alarm_mib']:.1f} MiB) at "
          f"{g['t_alarm']:.1f} s; window {g['window']:.1f} s")
    for kib in (4, 8, 64):
        g = goroutine_leak_ttl(leak_kib=kib)
        print(f"leak {kib:>2} KiB: growth={g['growth_mib_s']:.2f} MiB/s t_full={g['t_full']:.1f} s "
              f"t_oom(base 1 GiB)={g['t_oom']:.1f} s window={g['window']:.1f} s")
    g = goroutine_leak_ttl(rate=10.0)
    print(f"1% of requests leak (10/s): t_oom={g['t_oom']:.0f} s = {g['t_oom']/3600:.1f} h")


if __name__ == "__main__":
    main()
