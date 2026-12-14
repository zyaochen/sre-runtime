"""RT-18 worked examples: in-process blast radius of hot config reload, SDK upgrades
and side components (logging) on the request path.

Standard library only. Units: ms / us / s for time, req/s for request rate, lines/s
for log lines. "MB" here is decimal (10^6 bytes, as Docker's max-buffer-size "1m"),
"KiB" is binary (pipe capacity 65,536 bytes = 64 KiB). Averages are means unless the
name says p99. Every parameter tagged "illustrative" is an assumption for the worked
example, not a measured value.

Run `python3 calc/18.py` to print every number used in the article and figures.
Run `python3 calc/18.py --measure` to repeat the measurements on your own machine
(the article's numbers come from one run on Apple M4 Pro, CPython 3.9.6; results vary).
"""

import platform
import random
import sys
import threading
import time


# ---------------------------------------------------------------------------
# Example 1: synchronous logging under a shared lock (chapter 1)
# ---------------------------------------------------------------------------

def lock_capacity(s0_us=20.0, stall_ms=50.0, probs=(0.0, 0.001, 0.01, 0.1), offered=5000.0):
    """Capacity of a lock held for every log write, when a fraction p of writes stall.

    Hold time per write: S = s0 with prob (1-p), D with prob p.
        E[S]     = (1-p)*s0 + p*D
        capacity = 1 / E[S]            (a single server cannot exceed 1/E[S], utilisation law)
        rho      = offered * E[S]
        p_sat    = (1/offered - s0) / (D - s0)   (p at which rho = 1)
    Sources: utilisation law rho = lambda*E[S] (standard queueing result, e.g. the
    Pollaczek-Khinchine article, rho = lambda/mu). Logback OutputStreamAppender.writeBytes
    holds streamWriteLock while writing and optionally flushing (logback source).
    s0 = 20 us, D = 50 ms, offered = 5,000 req/s, one log line per request: illustrative.
    """
    s0 = s0_us / 1e6
    d = stall_ms / 1e3
    rows = []
    for p in probs:
        es = (1 - p) * s0 + p * d
        rows.append({"p": p, "es_us": es * 1e6, "cap": 1.0 / es, "rho": offered * es})
    p_sat = (1.0 / offered - s0) / (d - s0)
    return {"rows": rows, "p_sat_pct": p_sat * 100}


def pk_wait(s0_us=20.0, stall_ms=50.0, p=0.001, offered=5000.0):
    """Mean wait for the log lock, M/G/1 Pollaczek-Khinchine.

        E[S^2] = (1-p)*s0^2 + p*D^2
        W_q    = lambda * E[S^2] / (2 * (1 - rho)),  rho = lambda * E[S] < 1
    Source: Pollaczek-Khinchine mean value formula for the M/G/1 queue (Poisson arrivals).
    This is a mean, not a percentile. Parameters illustrative (same as lock_capacity).
    """
    s0 = s0_us / 1e6
    d = stall_ms / 1e3
    es = (1 - p) * s0 + p * d
    es2 = (1 - p) * s0 ** 2 + p * d ** 2
    rho = offered * es
    if rho >= 1:
        return {"rho": rho, "wq_ms": float("inf")}
    wq = offered * es2 / (2 * (1 - rho))
    return {"rho": rho, "wq_ms": wq * 1e3, "wq_us": wq * 1e6}


def stall_window(offered=5000.0, stall_ms=50.0, budget_ms=20.0, pool=200):
    """One stall of D while the lock is held: who is hurt.

    arrivals during stall   = lambda * D
    pool exhausted at       = pool / lambda
    over budget (wait > B)  = lambda * (D - B)   (arrival at t waits D - t)
    queued beyond the pool  = arrivals - pool
    Parameters illustrative: 5,000 req/s, D = 50 ms, budget 20 ms, 200 worker threads.
    """
    d = stall_ms / 1e3
    arrivals = offered * d
    return {"arrivals": arrivals,
            "pool_exhausted_ms": pool / offered * 1e3,
            "over_budget": offered * max(0.0, d - budget_ms / 1e3),
            "queued_beyond_pool": max(0.0, arrivals - pool)}


# ---------------------------------------------------------------------------
# Example 2: hot reload, in-place rebuild window (chapter 2)
# ---------------------------------------------------------------------------

def torn_window(read_rate=50000.0, rebuild_ms=2.0, reload_every_s=10.0):
    """Reads that observe a half-built config when the reload rebuilds in place.

        affected per reload = read_rate * rebuild_window
        reloads per day     = 86400 / reload_every_s
        affected per day    = affected per reload * reloads per day
        share               = affected per day / (read_rate * 86400)
    Source: Go sync/atomic Value "Example (Config)" reloads every 10 s; in-place rebuild
    duration 2 ms and 50,000 reads/s are illustrative.
    """
    per_reload = read_rate * rebuild_ms / 1e3
    per_day_reloads = 86400.0 / reload_every_s
    per_day = per_reload * per_day_reloads
    share = per_day / (read_rate * 86400.0)
    return {"per_reload": per_reload, "reloads_day": per_day_reloads,
            "per_day": per_day, "share_pct": share * 100}


# ---------------------------------------------------------------------------
# Example 3: shared SDK defect across services in series (chapter 3)
# ---------------------------------------------------------------------------

def sdk_blast_radius(n=20, avail=0.9995, defect_err=0.02, window_min=30.0,
                     slo=0.999, month_days=30.0, points=(1, 5, 10, 15, 20)):
    """Path availability when one request crosses n services, each with the same SDK.

        baseline path availability = avail ** n
        path error with k services hit = 1 - (1 - defect_err) ** k
        full-outage-equivalent minutes = error * window
        monthly path budget = (1 - slo) * month_days * 1440 minutes
    Source: series availability = product of component availabilities (independent
    failures). n = 20, 99.95%, 2% defect error, 30 min detection window, path SLO 99.9%,
    30-day month: illustrative.
    """
    base = avail ** n
    curve = [(k, (1 - (1 - defect_err) ** k) * 100) for k in points]
    full = 1 - (1 - defect_err) ** n
    one = defect_err
    budget_min = (1 - slo) * month_days * 1440.0
    full_min = full * window_min
    one_min = one * window_min
    return {"base_pct": base * 100, "curve": curve, "full_pct": full * 100,
            "one_pct": one * 100, "full_min": full_min, "one_min": one_min,
            "ratio": full_min / one_min, "budget_min": budget_min,
            "full_budget_pct": full_min / budget_min * 100,
            "one_budget_pct": one_min / budget_min * 100,
            "svc_budget_min": (1 - avail) * month_days * 1440.0}


# ---------------------------------------------------------------------------
# Example 4: async log queue full, Block vs Drop (chapter 4)
# ---------------------------------------------------------------------------

def async_block_vs_drop(offered=5000.0, lines_per_req=4, stall_s=2.0,
                        queues=(256, 256 * 1024)):
    """Consumer of the async log queue stalls for D seconds (disk or pipe blocked).

        lambda_log = offered * lines_per_req
        fill time  = Q / lambda_log
        Block: requests delayed = offered * max(0, D - fill), each up to D - fill
        Drop:  lines lost       = lambda_log * max(0, D - fill), requests unaffected
    Sources: Logback AsyncAppender queueSize default 256, neverBlock default false;
    Log4j 2 ring buffer default 256 x 1024 slots, AsyncQueueFullPolicy Default blocks,
    Discard drops <= INFO. 5,000 req/s, 4 lines per request, 2 s stall: illustrative.
    """
    lam = offered * lines_per_req
    rows = []
    for q in queues:
        fill = q / lam
        over = max(0.0, stall_s - fill)
        rows.append({"q": q, "fill_ms": fill * 1e3, "fill_s": fill,
                     "block_reqs": offered * over, "block_max_s": over,
                     "drop_lines": lam * over,
                     "drop_share_window_pct": lam * over / (lam * stall_s) * 100})
    hour_share = rows[0]["drop_lines"] / (lam * 3600) * 100
    return {"lam": lam, "rows": rows, "drop_hour_pct": hour_share}


def discarding_threshold_surge(q=256, lam=20000.0, keep_frac=0.2, warn_rate=1000.0):
    """Logback default discardingThreshold during a stall with an error-log surge.

        t1 = q*(1-keep_frac) / lam          queue reaches 80% (all levels accepted)
        t2 = q*keep_frac / warn_rate        WARN/ERROR alone fill the last 20%
        block starts at t1 + t2 (neverBlock=false)
    Source: Logback AsyncAppender: "when the blocking queue has 20% capacity remaining,
    it will drop events of level TRACE, DEBUG and INFO". WARN/ERROR rate 1,000 lines/s
    during the incident is illustrative.
    """
    t1 = q * (1 - keep_frac) / lam
    t2 = q * keep_frac / warn_rate
    return {"t1_ms": t1 * 1e3, "t2_ms": t2 * 1e3, "total_ms": (t1 + t2) * 1e3,
            "no_threshold_ms": q / lam * 1e3}


def byte_buffers(lam=20000.0, line_bytes=200, pipe_bytes=65536, docker_buf=1000000):
    """How long byte buffers between the process and the log driver last.

        bytes/s   = lambda_log * line_bytes
        pipe fill = 65,536 B / bytes/s      (pipe(7): 16 pages = 65,536 B)
        docker    = 1,000,000 B / bytes/s   (max-buffer-size default "1m" = 1 MB)
    Line size 200 B and 20,000 lines/s illustrative.
    """
    bps = lam * line_bytes
    return {"mbps": bps / 1e6, "pipe_ms": pipe_bytes / bps * 1e3,
            "docker_ms": docker_buf / bps * 1e3}


def configmap_delay(sync_s=60.0):
    """Upper bound of ConfigMap volume propagation: kubelet syncFrequency default 1m
    plus cache propagation delay (Watch strategy: close to 0). Source: kubelet config
    v1beta1, Kubernetes ConfigMap docs."""
    return {"sync_s": sync_s}


# ---------------------------------------------------------------------------
# Optional measurements
# ---------------------------------------------------------------------------

class _Cfg(object):
    __slots__ = ("a", "b")

    def __init__(self, a, b):
        self.a = a
        self.b = b


def _measure_torn(seconds=2.0):
    """Two-field config: writer updates fields one by one vs. swaps a whole object."""
    shared = _Cfg(0, 0)
    holder = [shared]
    stop = threading.Event()
    out = {}

    def writer_inplace():
        v = 0
        while not stop.is_set():
            v += 1
            shared.a = v
            shared.b = v

    def writer_swap():
        v = 0
        while not stop.is_set():
            v += 1
            holder[0] = _Cfg(v, v)

    def reader(kind):
        reads = torn = 0
        end = time.time() + seconds
        while time.time() < end:
            for _ in range(1000):
                if kind == "inplace":
                    a = shared.a
                    b = shared.b
                else:
                    c = holder[0]
                    a = c.a
                    b = c.b
                reads += 1
                if a != b:
                    torn += 1
        out[kind] = (reads, torn)

    for kind, w in (("inplace", writer_inplace), ("swap", writer_swap)):
        stop.clear()
        t = threading.Thread(target=w)
        t.start()
        reader(kind)
        stop.set()
        t.join()
    return out


def _measure_lock(p=0.01, stall_s=0.05, threads=64, seconds=3.0):
    """Throughput of a lock where a fraction p of holders sleep stall_s inside it."""
    lock = threading.Lock()
    count = [0]
    stop = threading.Event()

    def worker(seed):
        rnd = random.Random(seed)
        while not stop.is_set():
            with lock:
                if p > 0 and rnd.random() < p:
                    time.sleep(stall_s)
                count[0] += 1

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    t0 = time.time()
    for t in ts:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in ts:
        t.join()
    elapsed = time.time() - t0
    return count[0] / elapsed


def measure():
    """Repeat the measurements (torn reads; lock throughput with stalls)."""
    print("== measure: %s, CPython %s, %s" % (platform.machine(), platform.python_version(),
                                             platform.platform()))
    print("   switchinterval %.3f ms" % (sys.getswitchinterval() * 1e3))
    r = _measure_torn()
    for k in ("inplace", "swap"):
        reads, torn = r[k]
        print("[M1] %-7s reads %d, torn %d (%.4f%%)" % (k, reads, torn, torn / float(reads) * 100))
    base = _measure_lock(p=0.0)
    stalled = _measure_lock(p=0.01)
    s0 = 1.0 / base
    theory = 1.0 / ((1 - 0.01) * s0 + 0.01 * 0.05)
    print("[M2] lock p=0: %.0f ops/s (s0 = %.2f us)" % (base, s0 * 1e6))
    print("[M2] lock p=1%%, D=50 ms: %.0f ops/s, formula 1/E[S] = %.0f ops/s" % (stalled, theory))


# ---------------------------------------------------------------------------

def main():
    lc = lock_capacity()
    print("== Example 1: sync logging under one lock (s0=20 us, D=50 ms, 5,000 req/s)")
    for r in lc["rows"]:
        print("[1a] p=%.1f%%: E[S]=%.2f us, capacity %.0f req/s, rho at 5,000 req/s = %.2f"
              % (r["p"] * 100, r["es_us"], r["cap"], r["rho"]))
    print("[1a] lock saturates (rho=1) at p = %.2f%%" % lc["p_sat_pct"])
    k0 = pk_wait(p=0.0)
    k1 = pk_wait(p=0.001)
    print("[1b] P-K mean wait: p=0 -> %.1f us (rho %.2f); p=0.1%% -> %.1f ms (rho %.2f)"
          % (k0["wq_us"], k0["rho"], k1["wq_ms"], k1["rho"]))
    sw = stall_window()
    print("[1c] one 50 ms stall: %.0f arrivals, pool of 200 exhausted at %.0f ms, "
          "%.0f over 20 ms budget, %.0f queued beyond the pool"
          % (sw["arrivals"], sw["pool_exhausted_ms"], sw["over_budget"], sw["queued_beyond_pool"]))

    tw = torn_window()
    print("== Example 2: in-place rebuild 2 ms, 50,000 reads/s, reload every 10 s")
    print("[2a] %.0f reads per reload; %.0f reloads/day; %.0f reads/day; share %.3f%%"
          % (tw["per_reload"], tw["reloads_day"], tw["per_day"], tw["share_pct"]))
    print("[2b] ConfigMap volume: up to kubelet syncFrequency %.0f s + cache delay"
          % configmap_delay()["sync_s"])

    sb = sdk_blast_radius()
    print("== Example 3: 20 services in series, SDK defect +2% errors each")
    print("[3a] baseline path availability 0.9995^20 = %.3f%%" % sb["base_pct"])
    print("[3b] path error by services hit: " +
          ", ".join("%d -> %.1f%%" % (k, v) for k, v in sb["curve"]))
    print("[3c] full rollout %.1f%% vs one service %.1f%%; 30 min window: %.2f vs %.2f "
          "full-outage minutes (%.1fx)" % (sb["full_pct"], sb["one_pct"], sb["full_min"],
                                           sb["one_min"], sb["ratio"]))
    print("[3d] path SLO 99.9%% monthly budget %.1f min; full uses %.0f%%, one uses %.1f%%; "
          "per-service 99.95%% budget %.1f min"
          % (sb["budget_min"], sb["full_budget_pct"], sb["one_budget_pct"], sb["svc_budget_min"]))

    bd = async_block_vs_drop()
    print("== Example 4: async log queue, 20,000 lines/s, consumer stalls 2 s")
    for r in bd["rows"]:
        print("[4a] Q=%d: fill %.1f ms (%.1f s); Block delays %.0f requests up to %.4f s; "
              "Drop loses %.0f lines (%.2f%% of the window)"
              % (r["q"], r["fill_ms"], r["fill_s"], r["block_reqs"], r["block_max_s"],
                 r["drop_lines"], r["drop_share_window_pct"]))
    print("[4a] Q=256 Drop loss as share of one hour of logs: %.4f%%" % bd["drop_hour_pct"])
    dt = discarding_threshold_surge()
    print("[4b] discardingThreshold: 80%% at %.2f ms, last 20%% by WARN/ERROR in %.1f ms, "
          "block at %.2f ms (vs %.1f ms with threshold 0)"
          % (dt["t1_ms"], dt["t2_ms"], dt["total_ms"], dt["no_threshold_ms"]))
    bb = byte_buffers()
    print("[4c] 200 B/line -> %.0f MB/s; pipe 65,536 B lasts %.1f ms; docker 1 MB lasts %.0f ms"
          % (bb["mbps"], bb["pipe_ms"], bb["docker_ms"]))

    if "--measure" in sys.argv:
        measure()


if __name__ == "__main__":
    main()
