"""RT-08 worked examples: in-process queues, buffers, backpressure and object pools.

Standard library only. Units: time in s / ms, rates in msg/s or req/s, memory in
KiB = 1024 bytes, MiB = 1024 KiB, GiB = 1024 MiB. Item sizes are the bytes a
queued item keeps reachable (payload plus what it captures), illustrative. All
quantities are means of a deterministic fluid model unless a peak is named.
Every parameter tagged "illustrative" is an assumption for the worked example,
not a measured value.
"""

def burst_queue(mu=2000.0, over=0.05, burst_s=60.0, item_kib=32.0, cap=1024,
                after_ratio=0.9, headroom_mib=1024.0, horizon_s=3600.0):
    """Example 1: producer 5 % faster than consumer for a 60 s burst.

    Fluid model: Q(t) = (lambda - mu) * t while lambda > mu (no variance, so a
    real queue starts growing earlier). lambda = (1 + over) * mu.
      unbounded: peak Q = (lambda - mu) * T, memory = Q * item, wait = Q / mu
      bounded (capacity C): fills at t_f = C / (lambda - mu); afterwards
        drop-new / drop-oldest discard (lambda - mu) * (T - t_f) items,
        block-producer throttles the producer to mu, i.e. slows it by
        1 - mu / lambda; the worst queueing wait is C / mu in all three.
      after the burst the producer drops to after_ratio * mu, net drain rate
        mu * (1 - after_ratio).
      burst that never ends: growth = (lambda - mu) * item; time to use the
        memory headroom = headroom / growth.
    Illustrative: mu 2000 msg/s, 32 KiB per item, C = 1024, headroom 1 GiB.
    Bounded queue semantics: ArrayBlockingQueue javadoc (block),
    ThreadPoolExecutor.DiscardOldestPolicy javadoc (drop oldest).
    """
    lam = (1 + over) * mu
    g = lam - mu
    q_unb = g * burst_s
    fill_s = cap / g
    dropped = g * (burst_s - fill_s)
    produced = lam * burst_s
    drain = mu * (1 - after_ratio)
    curve_t = list(range(0, 100, 10))

    def unb(t):
        if t <= burst_s:
            return g * t
        return max(0.0, q_unb - drain * (t - burst_s))

    def bnd(t):
        if t <= burst_s:
            return min(cap, g * t)
        return max(0.0, cap - drain * (t - burst_s))

    grow_mib_s = g * item_kib / 1024.0
    return {
        "lambda": lam, "growth": g,
        "q_unb": q_unb, "mem_unb_mib": q_unb * item_kib / 1024.0, "wait_unb_s": q_unb / mu,
        "fill_s": fill_s, "dropped": dropped, "produced": produced,
        "drop_rate": dropped / produced, "mem_bnd_mib": cap * item_kib / 1024.0,
        "wait_bnd_s": cap / mu, "block_slowdown": 1 - mu / lam,
        "drain_rate": drain, "drain_unb_s": q_unb / drain, "drain_bnd_s": cap / drain,
        "curve_t": curve_t,
        "curve_unb_mib": [unb(t) * item_kib / 1024.0 for t in curve_t],
        "curve_bnd_mib": [bnd(t) * item_kib / 1024.0 for t in curve_t],
        "grow_mib_s": grow_mib_s,
        "hour_gib": grow_mib_s * horizon_s / 1024.0,
        "oom_s": headroom_mib / grow_mib_s,
    }


def pool_retention(rate=2000.0, hold_s=0.032, p_big=0.001, big_mib=16.0,
                   small_kib=8.0, cap_kib=64.0, big_hold_s=0.2,
                   ts=(0, 30, 60, 120, 180, 300)):
    """Example 2: 0.1 % of requests need a 16 MiB buffer from a shared pool.

    Pool population N = rate * hold (Little's law: buffers in use at once).
    Each buffer is reused rate / N times per second; a reused buffer keeps the
    largest capacity it ever grew to (bytes.Buffer / append semantics), and a
    buffer that circulates every GC cycle is never dropped by sync.Pool's
    two-cycle (primary + victim) cleanup (Go 1.13 release notes, sync/pool.go).
      P(buffer already grown after t) = 1 - (1 - p)^(uses per s * t)
      uncapped resident = N * [f * big + (1 - f) * small]
      capped return (fmt / log drop buffers above 64 KiB, golang/go#23199):
        pool keeps N small buffers; big buffers live only while in use,
        mean concurrent big = rate * p * big_hold (Little's law)
      extra allocation when capped = rate * p * big (MiB/s), the price of the cap.
    Illustrative: 2000 req/s, 32 ms hold, 8 KiB normal, 200 ms for a big request.
    """
    n = rate * hold_s
    uses = rate / n
    tau = 1.0 / (uses * p_big)
    frac = [1 - (1 - p_big) ** (uses * t) for t in ts]
    small_mib = small_kib / 1024.0
    res = [n * (f * big_mib + (1 - f) * small_mib) for f in frac]
    big_conc = rate * p_big * big_hold_s
    capped = n * small_mib + big_conc * big_mib
    return {
        "n": n, "uses_per_s": uses, "tau_s": tau, "ts": list(ts), "frac": frac,
        "resident_mib": res, "steady_uncapped_mib": n * big_mib,
        "normal_mib": n * small_mib, "big_conc": big_conc, "capped_mib": capped,
        "capped_curve_mib": [capped for _ in ts], "big_per_s": rate * p_big,
        "extra_alloc_mib_s": rate * p_big * big_mib, "cap_kib": cap_kib,
    }


def netty_arena_floor(cores_list=(8, 32), max_direct_mib=2048, chunks=(16, 4)):
    """Netty PooledByteBufAllocator default arena count and chunk floor.

    PooledByteBufAllocator.java (4.1):
      arenas = min(2 * cores, maxDirectMemory / chunkSize / 2 / 3)  (integer division)
      chunk = pageSize << maxOrder = 8192 << 9 = 4 MiB (4.1.75+), 8192 << 11 = 16 MiB before
      (4.1.75.Final release notes, PR #12108).
    Every arena that is used allocates at least one chunk, so the floor is
    arenas * chunk; the source comment assumes 3 chunks per arena.
    Illustrative: 2 GiB max direct memory.
    """
    out = {}
    for c in cores_list:
        for ch in chunks:
            a = min(2 * c, max_direct_mib // ch // 2 // 3)
            out[(c, ch)] = {"arenas": a, "floor_mib": a * ch, "three_mib": a * ch * 3,
                            "three_share": a * ch * 3 / max_direct_mib}
    return out


def buffer_chain(lam=5000.0, item_kib=2.0, upload_s=0.02, q_wait_s=0.2, q_cap=10000,
                 batch=500, slow_ratio=0.5, slow_s=60.0):
    """Example 3: Nginx -> in-process queue -> batch writer -> database.

    In-flight items per stage by Little's law L = lambda * W:
      nginx (request body buffered until upstream answers) = lambda * upload
      app queue = lambda * queue wait (normal) or its capacity (degraded)
      batch buffer: mean half a batch while filling, plus one batch in flight
    Crash-loss window = items already acknowledged to the client but not yet
    durable. With ack-at-enqueue that is app queue + batch buffer + in-flight
    batch; nginx-held items were never acknowledged (client gets an error and
    may retry). Window in seconds = items / lambda.
    Unbounded variant: database at slow_ratio throughput for slow_s seconds,
    backlog grows by lambda * (1 - slow_ratio) * slow_s.
    Illustrative: 5000 msg/s, 2 KiB, 20 ms upload, 200 ms queue wait, C = 10000,
    batch 500.
    """
    kib = item_kib / 1024.0
    ngx = lam * upload_s
    q_norm = lam * q_wait_s
    fill_s = batch / lam
    b_buf = batch / 2.0
    b_fly = float(batch)
    loss_norm = q_norm + b_buf + b_fly
    loss_deg = q_cap + b_fly + b_fly
    backlog = lam * (1 - slow_ratio) * slow_s
    loss_unb = q_norm + backlog + b_fly + b_fly
    total_norm = ngx + loss_norm

    def pack(n):
        return {"items": n, "mib": n * kib, "window_s": n / lam}

    return {
        "ngx": pack(ngx), "q_norm": pack(q_norm), "fill_s": fill_s,
        "b_buf": pack(b_buf), "b_fly": pack(b_fly), "total_norm": pack(total_norm),
        "loss_norm": pack(loss_norm), "loss_deg": pack(loss_deg),
        "backlog": backlog, "loss_unb": pack(loss_unb),
        "ack_persist_extra_s": fill_s / 2.0,
    }


def main():
    b = burst_queue()
    print("[ex1] lambda = %.0f msg/s, excess = %.0f msg/s" % (b["lambda"], b["growth"]))
    print("[ex1] unbounded after 60 s: %.0f items, %.1f MiB, wait %.1f s, drain %.0f s at %.0f msg/s"
          % (b["q_unb"], b["mem_unb_mib"], b["wait_unb_s"], b["drain_unb_s"], b["drain_rate"]))
    print("[ex1] bounded 1024: full at %.2f s, peak %.0f MiB, max wait %.3f s, drain %.2f s"
          % (b["fill_s"], b["mem_bnd_mib"], b["wait_bnd_s"], b["drain_bnd_s"]))
    print("[ex1] drop-new/oldest: dropped %.0f of %.0f = %.2f%%; block: producer slowed %.2f%%"
          % (b["dropped"], b["produced"], b["drop_rate"] * 100, b["block_slowdown"] * 100))
    print("[ex1] curve t      = %s" % b["curve_t"])
    print("[ex1] curve unb MiB = %s" % ["%.2f" % v for v in b["curve_unb_mib"]])
    print("[ex1] curve bnd MiB = %s" % ["%.2f" % v for v in b["curve_bnd_mib"]])
    print("[ex1] endless burst: %.3f MiB/s, %.2f GiB per hour, 1 GiB headroom gone in %.1f s (%.2f min)"
          % (b["grow_mib_s"], b["hour_gib"], b["oom_s"], b["oom_s"] / 60))

    p = pool_retention()
    print("[ex2] pool N = %.0f buffers, %.2f uses/s each, tau = %.0f s"
          % (p["n"], p["uses_per_s"], p["tau_s"]))
    for t, f, r in zip(p["ts"], p["frac"], p["resident_mib"]):
        print("[ex2] t = %3d s: grown %.1f%%, resident %.1f MiB" % (t, f * 100, r))
    print("[ex2] steady uncapped %.0f MiB vs normal %.1f MiB" % (p["steady_uncapped_mib"], p["normal_mib"]))
    print("[ex2] capped (> %.0f KiB dropped): %.1f concurrent big, resident %.1f MiB; big req %.0f/s, extra alloc %.0f MiB/s"
          % (p["cap_kib"], p["big_conc"], p["capped_mib"], p["big_per_s"], p["extra_alloc_mib_s"]))

    for (c, ch), v in netty_arena_floor().items():
        print("[3.4] %2d cores, chunk %2d MiB: arenas %d, floor %d MiB, 3 chunks/arena %d MiB (%.1f%% of 2 GiB)"
              % (c, ch, v["arenas"], v["floor_mib"], v["three_mib"], v["three_share"] * 100))

    c = buffer_chain()
    for k in ("ngx", "q_norm", "b_buf", "b_fly", "total_norm", "loss_norm", "loss_deg", "loss_unb"):
        v = c[k]
        print("[ex3] %-10s items %6.0f  %6.2f MiB  window %.2f s" % (k, v["items"], v["mib"], v["window_s"]))
    print("[ex3] batch fills in %.2f s; unbounded backlog after 60 s at 50%% = %.0f items; ack-after-persist adds %.2f s mean"
          % (c["fill_s"], c["backlog"], c["ack_persist_extra_s"]))


if __name__ == "__main__":
    main()
