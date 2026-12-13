"""RT-20 worked examples: process self-protection, watchdogs, dump-then-restart and
anti-synchronized restarts.

Standard library only. Units: memory in MiB / GiB (binary, 2^20 / 2^30 bytes), time in
s / min, disk and network throughput in MiB/s. "P99" is the 99th percentile of
per-request latency inside one observation window; "share" is a fraction of requests.
Every parameter tagged "illustrative" is an assumption for the worked example, not a
measured value. No benchmark is run by this script; all numbers are arithmetic or a
seeded simulation, so the output is identical on every machine.

Run `python3 calc/20.py` to print every number used in the article and figures.
"""

import random


# ---------------------------------------------------------------------------
# Example 1: zombie replicas and global P99 (chapter 1)
# ---------------------------------------------------------------------------

def zombie_p99(n=20, zombies=2, timeout_s=5.0, healthy_p99_ms=80.0, fanouts=(1, 10)):
    """Share of requests that wait for the client timeout when some replicas hang.

    Round-robin / equal-weight balancing sends a share z = zombies / n of requests to
    hung replicas; each of those waits the full client timeout T.
        share_over_T = z
        P99 = T  whenever z > 1%   (the 99th percentile falls inside the timed-out tail)
        smallest n for which one zombie stays below 1%: n > 100
    Fan-out k (one user request touches k independent backends of the same group):
        P(user request hits at least one zombie) = 1 - (1 - z)^k
    n = 20, 2 zombies (10%), T = 5 s, healthy P99 = 80 ms: illustrative.
    Source: definition of a percentile; independence across backends is an assumption.
    """
    z = zombies / n
    one = 1 / n
    p99_s = timeout_s if z > 0.01 else healthy_p99_ms / 1000
    fan = {k: 1 - (1 - z) ** k for k in fanouts}
    fan_one = {k: 1 - (1 - one) ** k for k in fanouts}
    return {"z_pct": z * 100, "one_pct": one * 100, "p99_s": p99_s, "n_limit": 100,
            "fan_pct": {k: v * 100 for k, v in fan.items()},
            "fan_one_pct": {k: v * 100 for k, v in fan_one.items()}}


def detection_share(z=0.10, window_s=300.0, delays_s=(3.0, 30.0, 90.0, 300.0)):
    """Share of requests over the timeout in one window, as a function of detection delay.

    A zombie appears at the start of a window of length W and is removed from traffic
    after D seconds (D <= W):
        share = z * D / W
    The window P99 stays below the timeout while share < 1%.
    Kubernetes readiness defaults: periodSeconds 10, failureThreshold 3, so D ~ 10 * 3
    = 30 s (upper-bound approximation; ignores the 1 s probe timeout and endpoint
    propagation). Source: Kubernetes docs, Liveness, Readiness, and Startup Probes.
    D = 3 s (in-process watchdog that exits; connections then fail fast) and
    D = 300 s (manual handling) are illustrative; W = 5 min is illustrative.
    """
    rows = []
    for d in delays_s:
        share = z * min(d, window_s) / window_s
        rows.append({"d": d, "share_pct": share * 100, "p99_hit": share > 0.01 + 1e-12})
    return {"rows": rows, "probe_d": 10 * 3}


# ---------------------------------------------------------------------------
# Example 2: watchdog brake and in-process degradation (chapter 2)
# ---------------------------------------------------------------------------

def watchdog_brake(n=20, brake_frac=0.25):
    """Upper bound on self-terminations per window when a group-level brake exists.

    If more than brake_frac of the group has already self-terminated in the window,
    later watchdog trips only flip readiness and alert instead of exiting.
        max_exits = floor(n * brake_frac);  kept = n - max_exits
    Without the brake a common-mode fault (bad dependency, bad config) trips every
    replica: kept = 0. n = 20, brake 25%: illustrative. Design pattern after the
    Windows Azure 2012 "HI threshold" that disabled automatic service healing.
    """
    mx = int(n * brake_frac)
    return {"max_exits": mx, "kept": n - mx, "kept_pct": (n - mx) / n * 100}


def degrade_capacity(core_ms=6.0, rich_ms=4.0):
    """Per-core capacity gain from switching off non-core rich fields.

        capacity = 1000 / cpu_ms_per_request   (req/s per core, CPU-bound)
        gain     = full_ms / core_ms - 1
    core path 6 ms CPU, rich fields 4 ms CPU per request: illustrative.
    """
    full = core_ms + rich_ms
    c_full = 1000 / full
    c_core = 1000 / core_ms
    return {"full": c_full, "core": c_core, "gain_pct": (c_core / c_full - 1) * 100}


# ---------------------------------------------------------------------------
# Example 3: dump-then-restart budget (chapter 3)
# ---------------------------------------------------------------------------

def dump_budget(heaps_gib=(4, 16), disk_mib_s=200.0, period_s=10, failure_threshold=3,
                grace_s=30, eph_limit_gib=10, upload_mib_s=100.0):
    """Can an OOM heap dump finish before the kubelet kills the container?

    During a HotSpot heap dump the Java threads are stopped, so an HTTP liveness probe
    served by the JVM stops answering (inference). From the first failed probe:
        kill_budget = periodSeconds * failureThreshold + terminationGracePeriodSeconds
                    = 10 * 3 + 30 = 60 s     (Kubernetes defaults, probes and pod
                                              lifecycle docs)
        dump_time   = heap_MiB / disk_MiB_s  (assumes the .hprof is about the size of
                                              the used heap: an approximation)
        upload_time = heap_MiB / upload_MiB_s
        dumps that fit in ephemeral-storage = floor(limit / heap)
    disk 200 MiB/s, upload 100 MiB/s, ephemeral-storage limit 10 GiB: illustrative.
    """
    budget = period_s * failure_threshold + grace_s
    rows = []
    for h in heaps_gib:
        mib = h * 1024
        t = mib / disk_mib_s
        rows.append({"heap": h, "dump_s": t, "fits": t <= budget,
                     "upload_s": mib / upload_mib_s, "n_fit": int(eph_limit_gib // h)})
    return {"budget": budget, "rows": rows}


# ---------------------------------------------------------------------------
# Example 4: synchronized OOM vs lifetime jitter + restart tokens (chapter 4)
# ---------------------------------------------------------------------------

N = 20
LIMIT_MIB = 2048.0
BASE_MIB = 1024.0
LEAK_MIB_MIN = 2.0
RECOVER_MIN = 1.5      # 90 s from exit to ready again (illustrative)
L_FRAC = 0.75          # planned lifetime = 75% of time-to-OOM (illustrative)
JITTER = 0.20          # +-20% (editor's example)
TOKENS = 2             # at most 2 replicas restarting at once (PDB maxUnavailable: 2)
HORIZON_MIN = 1440.0   # 24 h
STEP_MIN = 0.05        # 3 s simulation step
BUCKET_MIN = 90.0      # 16 buckets over 24 h for the figure


def t_oom():
    """Time from start to the memory limit at a constant leak rate.

        T_oom = (limit - base) / leak = (2048 - 1024) / 2 = 512 min
    limit 2,048 MiB, base 1,024 MiB after warm-up, leak 2 MiB/min: illustrative.
    """
    return (LIMIT_MIB - BASE_MIB) / LEAK_MIB_MIN


def lifetime_window():
    """Planned lifetime window with +-20% uniform jitter.

        L0 = 0.75 * T_oom;  L in [L0 * 0.8, L0 * 1.2]
        margin = T_oom - L_max   (time a rotation may wait for a token before OOM)
        even spacing for N replicas = L0 / N
    Precedents for random lifetime jitter: Heroku dyno cycling (24 h + up to 216 random
    minutes) and Gunicorn max_requests_jitter.
    """
    tt = t_oom()
    l0 = L_FRAC * tt
    lo, hi = l0 * (1 - JITTER), l0 * (1 + JITTER)
    return {"l0": l0, "lo": lo, "hi": hi, "margin": tt - hi, "spacing": l0 / N}


def simulate(jitter=True, tokens=None, seed=20, horizon=HORIZON_MIN):
    """Seeded time-step simulation of N replicas started together at t = 0.

    Each replica leaks LEAK_MIB_MIN; at the limit it OOMs (involuntary, no token
    needed) and is unavailable for RECOVER_MIN. With jitter, each replica also has a
    planned lifetime L ~ U[lo, hi]; at L it asks for a token (if tokens is set) and
    restarts gracefully, also unavailable for RECOVER_MIN. Without jitter and without
    rotation the group is phase-locked: all replicas OOM at the same step.
    Returns minimum available replicas overall, per 90-min bucket, OOM count and the
    longest token wait.
    """
    rnd = random.Random(seed)
    win = lifetime_window()
    start = [0.0] * N
    down_until = [-1.0] * N
    due = [rnd.uniform(win["lo"], win["hi"]) if jitter else None for _ in range(N)]
    waiting_since = [None] * N
    steps = int(round(horizon / STEP_MIN))
    n_buckets = int(round(horizon / BUCKET_MIN))
    bucket_min = [N] * n_buckets
    overall_min = N
    ooms = 0
    max_wait = 0.0
    for k in range(steps + 1):
        t = k * STEP_MIN
        for i in range(N):
            if down_until[i] >= 0 and t >= down_until[i] - 1e-9:
                down_until[i] = -1.0
                start[i] = t
                if jitter:
                    due[i] = t + rnd.uniform(win["lo"], win["hi"])
        busy = sum(1 for i in range(N) if down_until[i] >= 0)
        for i in range(N):
            if down_until[i] >= 0:
                continue
            rss = BASE_MIB + LEAK_MIB_MIN * (t - start[i])
            if rss >= LIMIT_MIB - 1e-9:
                ooms += 1
                down_until[i] = t + RECOVER_MIN
                waiting_since[i] = None
                busy += 1
                continue
            if jitter and t >= due[i] - 1e-9:
                if tokens is None or busy < tokens:
                    if waiting_since[i] is not None:
                        max_wait = max(max_wait, t - waiting_since[i])
                    waiting_since[i] = None
                    down_until[i] = t + RECOVER_MIN
                    busy += 1
                elif waiting_since[i] is None:
                    waiting_since[i] = t
        up = N - sum(1 for i in range(N) if down_until[i] >= 0)
        overall_min = min(overall_min, up)
        b = min(int(t // BUCKET_MIN), n_buckets - 1)
        bucket_min[b] = min(bucket_min[b], up)
    return {"min": overall_min, "buckets": bucket_min, "ooms": ooms, "max_wait": max_wait}


def first_wave_overlap(trials=10000, seed=7):
    """Monte Carlo: jitter only, no tokens. In the first rotation wave, N restarts start
    at independent U[lo, hi] times and each lasts RECOVER_MIN. Probability that the
    largest number of simultaneous restarts is >= 2 and >= 3.
    """
    rnd = random.Random(seed)
    win = lifetime_window()
    ge2 = ge3 = 0
    for _ in range(trials):
        s = sorted(rnd.uniform(win["lo"], win["hi"]) for _ in range(N))
        best = 1
        j = 0
        for i in range(N):
            while s[i] - s[j] >= RECOVER_MIN:
                j += 1
            best = max(best, i - j + 1)
        ge2 += best >= 2
        ge3 += best >= 3
    return {"p_ge2": ge2 / trials * 100, "p_ge3": ge3 / trials * 100}


# ---------------------------------------------------------------------------
# Example 5: restart interval vs CrashLoopBackOff (chapter 4)
# ---------------------------------------------------------------------------

def backoff_sequence(n=8, first=10, cap=300):
    """Kubelet restart delays as documented: the first restart is immediate, later ones
    start at 10 s and double, capped at 300 s; a container that ran 10 min without
    problems has its backoff reset. Source: Kubernetes docs, Pod Lifecycle.
    Returns the delay before restart #1..#n and the first restart index that is capped.
    """
    delays = [0]
    d = first
    while len(delays) < n:
        delays.append(min(d, cap))
        d *= 2
    capped_at = next(i + 1 for i, x in enumerate(delays) if x == cap)
    return {"delays": delays, "capped_at": capped_at, "before_cap": sum(delays[:capped_at - 1])}


def crashloop_availability(uptimes_min=(2, 5, 8, 9.9, 10, 20, 60), startup_s=60, cap=300,
                           reset_min=10):
    """Steady-state serving fraction of one replica that crashes every U of run time.

        U >= 10 min:  backoff reset each time, delay 0  -> A = (U - S) / U
        U <  10 min:  delay reaches the 300 s cap        -> A = (U - S) / (U + 300)
    S = 60 s from container start to Ready: illustrative.
    Also: Heroku's longest cool-off 320 min vs kubelet 300 s cap (ratio).
    """
    rows = []
    s = startup_s / 60
    for u in uptimes_min:
        if u >= reset_min:
            a = (u - s) / u
        else:
            a = (u - s) / (u + cap / 60)
        rows.append({"u": u, "a_pct": a * 100})
    return {"rows": rows, "heroku_ratio": 320 * 60 / cap}


# ---------------------------------------------------------------------------
# Example 6: Windows Azure 2012 leap-day timeline (chapter 5), arithmetic on the
# times stated in the post-mortem (PST).
# ---------------------------------------------------------------------------

def azure_2012():
    """Minutes between the times given in the Windows Azure 2012-02-29 post-mortem.

    Trigger 16:00 PST Feb 28; HI threshold 17:15 (= 3 * 25 min); bug identified 18:38;
    service management disabled 18:55; fix ready 23:20; tested 01:50; one production
    cluster done 02:11; majority restored 05:23.
    """
    def m(h, mi, day=0):
        return day * 1440 + h * 60 + mi
    trig = m(16, 0)
    pts = {"hi": m(17, 15), "identified": m(18, 38), "disabled": m(18, 55),
           "fix": m(23, 20), "tested": m(1, 50, 1), "one": m(2, 11, 1),
           "majority": m(5, 23, 1)}
    return {k: v - trig for k, v in pts.items()} | {"three_timeouts": 3 * 25}


def fmt_hm(minutes):
    return "%d h %02d min" % (minutes // 60, minutes % 60)


def main():
    zp = zombie_p99()
    print("== Example 1: zombie replicas (n=20, 2 zombies, timeout 5 s, healthy P99 80 ms)")
    print("[1a] zombie share %.0f%%; one zombie of 20 = %.0f%%; window P99 = %.0f s; "
          "one zombie stays under 1%% only when n > %d"
          % (zp["z_pct"], zp["one_pct"], zp["p99_s"], zp["n_limit"]))
    print("[1b] fan-out 10: P(hit a zombie) %.1f%% at 10%% zombies, %.1f%% at one zombie of 20"
          % (zp["fan_pct"][10], zp["fan_one_pct"][10]))
    ds = detection_share()
    print("[1c] readiness default detection = 10 s x 3 = %d s" % ds["probe_d"])
    for r in ds["rows"]:
        print("[1c] D=%3.0f s: share over timeout in 5 min = %.1f%%  (P99 at timeout: %s)"
              % (r["d"], r["share_pct"], r["p99_hit"]))

    wb = watchdog_brake()
    print("== Example 2: watchdog brake and degradation")
    print("[2a] brake 25%% of 20: at most %d self-exits per window, %d replicas (%.0f%%) kept"
          % (wb["max_exits"], wb["kept"], wb["kept_pct"]))
    dc = degrade_capacity()
    print("[2b] 10 ms -> 6 ms CPU per request: %.0f -> %.1f req/s per core (+%.1f%%)"
          % (dc["full"], dc["core"], dc["gain_pct"]))

    db = dump_budget()
    print("== Example 3: dump budget (disk 200 MiB/s, upload 100 MiB/s, eph limit 10 GiB)")
    print("[3a] kill budget after first failed liveness probe = 10 x 3 + 30 = %d s" % db["budget"])
    for r in db["rows"]:
        print("[3b] heap %2d GiB: dump %.2f s (fits: %s), upload %.2f s, dumps that fit in 10 GiB: %d"
              % (r["heap"], r["dump_s"], r["fits"], r["upload_s"], r["n_fit"]))

    lw = lifetime_window()
    print("== Example 4: 20 replicas, limit 2,048 MiB, base 1,024 MiB, leak 2 MiB/min, recover 90 s")
    print("[4a] T_oom = %.0f min (%s)" % (t_oom(), fmt_hm(t_oom())))
    print("[4b] L0 = %.0f min, window [%.1f, %.1f] min, margin before OOM %.1f min, "
          "even spacing L0/20 = %.1f min" % (lw["l0"], lw["lo"], lw["hi"], lw["margin"], lw["spacing"]))
    a = simulate(jitter=False)
    b = simulate(jitter=True, tokens=None)
    c = simulate(jitter=True, tokens=TOKENS)
    print("[4c] no jitter: min %d/20, OOMs in 24 h %d; buckets %s" % (a["min"], a["ooms"], a["buckets"]))
    print("[4d] jitter only: min %d/20, OOMs %d; buckets %s" % (b["min"], b["ooms"], b["buckets"]))
    print("[4e] jitter + 2 tokens: min %d/20, OOMs %d, longest token wait %.2f min; buckets %s"
          % (c["min"], c["ooms"], c["max_wait"], c["buckets"]))
    fw = first_wave_overlap()
    print("[4f] jitter only, first wave, 10,000 trials: P(>=2 at once) %.1f%%, P(>=3 at once) %.1f%%"
          % (fw["p_ge2"], fw["p_ge3"]))
    print("[4g] crash times without jitter: %.1f, %.1f min" % (t_oom(), 2 * t_oom() + RECOVER_MIN))

    bs = backoff_sequence()
    print("== Example 5: CrashLoopBackOff (immediate, then 10 s doubling, cap 300 s, reset after 10 min)")
    print("[5a] delays before restart #1..#8: %s s; first capped restart #%d; "
          "total delay before it %d s" % (bs["delays"], bs["capped_at"], bs["before_cap"]))
    ca = crashloop_availability()
    for r in ca["rows"]:
        print("[5b] crash every %4.1f min of run time, startup 60 s: serving %.1f%%" % (r["u"], r["a_pct"]))
    two = ca["rows"][0]["a_pct"] / 100 * 20
    print("[5c] 20 replicas crashing every 2 min = %.2f replicas of capacity" % two)
    print("[5d] Heroku 320 min cool-off / kubelet 300 s cap = %.0fx" % ca["heroku_ratio"])

    az = azure_2012()
    print("== Example 6: Windows Azure 2012-02-29 (minutes after 16:00 PST trigger)")
    print("[6a] 3 x 25 min = %d min; HI threshold +%d" % (az["three_timeouts"], az["hi"]))
    for k in ("identified", "disabled", "fix", "tested", "one", "majority"):
        print("[6b] %-10s +%d min (%s)" % (k, az[k], fmt_hm(az[k])))


if __name__ == "__main__":
    main()
