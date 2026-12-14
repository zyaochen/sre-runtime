#!/usr/bin/env python3
"""RT-14 worked examples: job-queue leases, cron herds and idempotency storage.

Units and conventions (same as the article):
- Time in seconds (s); durations are per-job wall-clock execution time.
- Percentiles (P50 / P90 / P99) refer to the per-job execution-time
  distribution; "mean" is the arithmetic mean of that distribution.
- Storage: GB = 10**9 bytes, GiB = 2**30 bytes.
- Every parameter marked "illustrative" is an assumption for the worked
  example (示意), not a measured value. Defaults quoted from vendor docs
  carry the doc name in the docstring.

Run: python3 calc/14.py
"""

import hashlib
import math

# ---------------------------------------------------------------------------
# Example 1: visibility timeout (lease) shorter than the execution-time tail
# ---------------------------------------------------------------------------

MEDIAN_S = 20.0  # illustrative median execution time
SIGMA = 1.0  # illustrative log-normal shape (sigma of ln D)
ARRIVAL_PER_S = 50.0  # illustrative job arrival rate for Little's law
Z90 = 1.2815515655446004
Z99 = 2.3263478740408408


def phi(x):
    """Standard normal CDF."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def lognormal_summary(median=MEDIAN_S, sigma=SIGMA):
    """Percentiles and mean of a log-normal execution-time distribution.

    D = exp(mu + sigma * Z), mu = ln(median).
    P_q = median * exp(sigma * z_q); mean = median * exp(sigma**2 / 2).
    Parameters are illustrative (示意).
    """
    return {
        "p50": median,
        "p90": median * math.exp(sigma * Z90),
        "p99": median * math.exp(sigma * Z99),
        "mean": median * math.exp(sigma * sigma / 2.0),
    }


def survival(t, median=MEDIAN_S, sigma=SIGMA):
    """P(D > t) for the log-normal model."""
    return 1.0 - phi(math.log(t / median) / sigma)


def partial_mean_ratio(t, median=MEDIAN_S, sigma=SIGMA):
    """E[D; D > t] / E[D] for the log-normal model.

    Standard result: E[D 1{D>t}] = E[D] * Phi((mu + sigma^2 - ln t) / sigma).
    """
    mu = math.log(median)
    return phi((mu + sigma * sigma - math.log(t)) / sigma)


def redelivery_amplification(vt, median=MEDIAN_S, sigma=SIGMA, kmax=10000):
    """Duplicate executions when the lease (visibility timeout) is fixed at vt.

    Model (optimistic, no heartbeat): a job whose execution time is D is
    received again every vt seconds while the first copy is still running;
    each copy runs the same input, so each copy takes D; the first copy to
    finish deletes the message and stops further redelivery.
    Executions N = ceil(D / vt).
      E[N]            = sum_{k>=0} P(D > k * vt)
      work amplif.    = E[D * N] / E[D] = sum_{k>=0} E[D; D > k*vt] / E[D]
    Concurrency (Little's law, L = lambda * W) scales by the work amplification.
    Mechanism source: SQS visibility timeout guide ("doesn't guarantee that a
    message won't be delivered more than once within the visibility timeout").
    """
    p_dup = survival(vt, median, sigma)
    en = 1.0
    work = 1.0
    for k in range(1, kmax):
        s = survival(k * vt, median, sigma)
        if s < 1e-12:
            break
        en += s
        work += partial_mean_ratio(k * vt, median, sigma)
    return {"vt": vt, "p_redelivered": p_dup, "exec_per_job": en, "work_amplification": work}


def little_concurrency(work_amp, rate=ARRIVAL_PER_S, median=MEDIAN_S, sigma=SIGMA):
    """Busy workers L = lambda * E[D] * work_amplification (Little's law)."""
    mean = lognormal_summary(median, sigma)["mean"]
    return rate * mean * work_amp


def worst_case_receive_loop(max_receive_count=5):
    """Pessimistic bound: the first copy's delete uses a stale receipt handle.

    SQS DeleteMessage: "If you use an old ReceiptHandle, the request will
    succeed, but the message might not be deleted." If every copy outlives the
    lease, no copy holds the latest handle when it finishes, so the message can
    keep being received until the redrive policy's maxReceiveCount moves it to
    the DLQ. maxReceiveCount = 5 is illustrative.
    """
    return max_receive_count


# ---------------------------------------------------------------------------
# Lease renewal budget (heartbeat)
# ---------------------------------------------------------------------------


def lease_pause_budget(lease_s, renew_every_s):
    """Longest event-loop / GC / network stall a worker can survive.

    Worst case the stall starts right before a scheduled renewal: the lease was
    last refreshed renew_every_s ago and expires lease_s after that refresh,
    so the tolerable stall is lease_s - renew_every_s.
    BullMQ WorkerOptions: lockDuration default 30000 ms, lockRenewTime default
    half of lockDuration.
    """
    return lease_s - renew_every_s


def stalled_detection_worst(lease_s, check_interval_s):
    """Upper bound from last renewal to the job being moved back to wait.

    Lock expires lease_s after the last renewal; the stalled checker runs every
    check_interval_s (BullMQ stalledInterval default 30000 ms). Inference.
    """
    return lease_s + check_interval_s


# ---------------------------------------------------------------------------
# Example 2: cron thundering herd vs hash-spread window
# ---------------------------------------------------------------------------

TENANTS = 100_000
WINDOW_S = 300
JOB_S = 2.0  # illustrative execution time per tenant job


def cron_herd_peak(n=TENANTS, window_s=WINDOW_S, job_s=JOB_S):
    """Peak start rate and in-flight jobs, all-at-once vs uniform spread.

    Herd: n starts within 1 s -> n /s. Spread: n / window_s per second.
    In-flight jobs (no queueing): herd ~ n (all start in the same second and
    each lasts job_s >= 1 s); spread = rate * job_s (Little's law).
    """
    herd_rate = n / 1.0
    spread_rate = n / window_s
    return {
        "herd_rate": herd_rate,
        "spread_rate": spread_rate,
        "ratio": herd_rate / spread_rate,
        "herd_inflight": n,
        "spread_inflight": spread_rate * job_s,
    }


def hash_bucket_counts(n=TENANTS, window_s=WINDOW_S):
    """Deterministic jitter: offset = SHA-256(tenant_id) mod window_s.

    Same idea as Jenkins `H` (hash of the job name) and AWS's "consistent
    method that produces the same number every time on the same host".
    Tenant ids are synthetic: tenant-000000 .. tenant-099999.
    """
    buckets = [0] * window_s
    for i in range(n):
        h = hashlib.sha256(f"tenant-{i:06d}".encode()).digest()
        buckets[int.from_bytes(h[:8], "big") % window_s] += 1
    return {"max": max(buckets), "min": min(buckets), "mean": n / window_s}


# ---------------------------------------------------------------------------
# Example 3: idempotency-key table budget
# ---------------------------------------------------------------------------

TPS = 5_000
RETENTION_DAYS = 7
ROW_BYTES = 200
INDEX_ENTRY_BYTES = 40  # illustrative: 16 B key + tuple/pointer overhead


def idempotency_table_budget(tps=TPS, days=RETENTION_DAYS, row_b=ROW_BYTES, idx_b=INDEX_ENTRY_BYTES):
    """Rows, heap bytes and unique-index bytes for an idempotency table.

    rows = tps * 86400 * days; data = rows * row_b; index = rows * idx_b.
    Excludes replicas, page fill factor, WAL and bloat (illustrative).
    """
    rows = tps * 86400 * days
    data = rows * row_b
    index = rows * idx_b
    return {
        "rows": rows,
        "data_gb": data / 1e9,
        "data_gib": data / 2**30,
        "index_gb": index / 1e9,
        "index_gib": index / 2**30,
        "total_gb": (data + index) / 1e9,
        "total_gib": (data + index) / 2**30,
        "per_day_data_gb": tps * 86400 * row_b / 1e9,
    }


def sidekiq_retry_horizon(retries=25):
    """Expected time from first failure to the last Sidekiq retry.

    Sidekiq Error-Handling wiki: delay = (retry_count ** 4) + 15 +
    (rand(10) * (retry_count + 1)); 25 retries over approximately 20 days.
    E[rand(10)] = 4.5 (uniform 0..9). Sum over retry_count = 0..retries-1.
    """
    total = sum(c**4 + 15 + 4.5 * (c + 1) for c in range(retries))
    return total


def wikimedia_upper_bound(recipients=1000, retries=3):
    """Upper bound of copies from the 2012 Wikimedia incident report.

    Report: "every job is retried at most 3 times (meaning delivering 4 copies
    of the message in the worst case)"; one notification had about 1000
    recipients. Upper bound only; the report gives no actual message count.
    """
    copies = 1 + retries
    return copies, recipients * copies


def fmt_dhm(seconds):
    d, rem = divmod(int(round(seconds)), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return f"{d} d {h} h {m} min"


if __name__ == "__main__":
    s = lognormal_summary()
    print("== Example 1: lease shorter than the execution-time tail (illustrative log-normal)")
    print(f"median {s['p50']:.0f} s, sigma {SIGMA}: P90 {s['p90']:.1f} s, P99 {s['p99']:.1f} s, mean {s['mean']:.1f} s")
    rows = [
        ("VT = P50 (20 s)", s["p50"]),
        ("VT = 30 s (SQS default)", 30.0),
        ("VT = P90", s["p90"]),
        ("VT = P99", s["p99"]),
    ]
    base_l = little_concurrency(1.0)
    print(f"Little's law at {ARRIVAL_PER_S:.0f} jobs/s, no duplicates: {base_l:.0f} busy workers")
    for name, vt in rows:
        r = redelivery_amplification(vt)
        print(
            f"{name:26s} vt={vt:6.1f} s  redelivered {r['p_redelivered']*100:5.1f}%  "
            f"exec/job {r['exec_per_job']:.3f}  extra exec per 100 jobs {(r['exec_per_job']-1)*100:5.1f}  "
            f"work x{r['work_amplification']:.2f}  busy workers {little_concurrency(r['work_amplification']):.0f}"
        )
    r90 = redelivery_amplification(s["p90"])
    print(f"P(D > 2*P90) = {survival(2*s['p90'])*100:.1f}%, P(D > 3*P90) = {survival(3*s['p90'])*100:.2f}%")
    print(f"share of total work in jobs longer than P90: {partial_mean_ratio(s['p90'])*100:.1f}%")
    print(f"worst case (stale receipt handle) executions until DLQ: {worst_case_receive_loop()} (maxReceiveCount 5, illustrative)")

    print("\n== Lease renewal budget")
    print(f"BullMQ defaults lockDuration 30 s, lockRenewTime 15 s: tolerable stall {lease_pause_budget(30, 15):.0f} s")
    print(f"BullMQ stalledInterval 30 s: back to wait at most {stalled_detection_worst(30, 30):.0f} s after last renewal (inference)")
    print(f"SQS VT 30 s, heartbeat every 10 s (illustrative): tolerable stall {lease_pause_budget(30, 10):.0f} s")

    print("\n== Example 2: cron herd")
    c = cron_herd_peak()
    print(f"{TENANTS:,} jobs in 1 s: {c['herd_rate']:,.0f} starts/s; over {WINDOW_S} s: {c['spread_rate']:.1f} starts/s; ratio {c['ratio']:.0f}x")
    print(f"in-flight at job {JOB_S:.0f} s (illustrative): herd {c['herd_inflight']:,}, spread {c['spread_inflight']:.0f}")
    b = hash_bucket_counts()
    print(f"SHA-256 mod {WINDOW_S}: per-second bucket min {b['min']}, max {b['max']}, mean {b['mean']:.1f}; "
          f"max/mean {b['max']/b['mean']:.2f}; herd/max-bucket {TENANTS/b['max']:.0f}x")

    print("\n== Example 3: idempotency table")
    t = idempotency_table_budget()
    print(f"rows {t['rows']:,} ({t['rows']/1e9:.3f} billion)")
    print(f"data {t['data_gb']:.1f} GB = {t['data_gib']:.1f} GiB; index (40 B/entry, illustrative) {t['index_gb']:.1f} GB = {t['index_gib']:.1f} GiB")
    print(f"total {t['total_gb']:.1f} GB = {t['total_gib']:.1f} GiB; per-day partition data {t['per_day_data_gb']:.1f} GB")
    t1 = idempotency_table_budget(days=1)
    print(f"24 h retention: rows {t1['rows']:,}, data {t1['data_gb']:.1f} GB, total {t1['total_gb']:.1f} GB")
    print(f"TTL by DELETE at steady state: {TPS:,} deletes/s (equal to insert rate)")
    h = sidekiq_retry_horizon()
    print(f"Sidekiq 25 retries expected horizon: {h:,.0f} s = {h/86400:.1f} d ({fmt_dhm(h)})")
    print(f"days of retries beyond a 7-day key retention: {h/86400 - RETENTION_DAYS:.1f} d")

    print("\n== Case: Wikimedia 2012 upper bound")
    copies, msgs = wikimedia_upper_bound()
    print(f"max copies per notification {copies}; about 1000 recipients -> at most about {msgs:,} messages (upper bound)")
