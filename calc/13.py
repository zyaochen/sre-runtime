"""RT-13 worked examples: Kafka consumer-side reliability arithmetic.

1. poll_budget()        batch processing time against max.poll.interval.ms (rebalance loop),
                        safe batch size, and the per-partition serial throughput ceiling.
2. worker_concurrency() workers needed once processing moves off the poll thread.
3. autocommit_window()  records duplicated or lost around auto-commit / async hand-off.
4. commit_gap()         out-of-order completion: what a naive vs a safe commit costs on crash.
5. poison_lag()         lag growth while a poison pill blocks a partition, catch-up time,
                        and the same pill under bounded retries.
6. inmem_retry_buffer() memory held by an in-process retry/backoff buffer.
7. retry_topic_disk()   bytes written to tiered retry topics during a downstream outage.

Standard library only.
Units: time in s (ms where stated); rates in msg/s; lag in messages (records);
sizes in KiB / MiB / GiB (1 KiB = 1024 bytes, 1 MiB = 1024 KiB, 1 GiB = 1024 MiB).
Per-record processing times are per-record means unless a function says P99.
Every parameter marked "illustrative" (示意) is an assumption for the worked example.
Defaults marked "Kafka 4.4 default" come from the Apache Kafka 4.4 consumer configs page
(https://kafka.apache.org/44/configuration/consumer-configs/).

Run `python3 calc/13.py` to print every number used in the chapter and its figures.
"""

import math

KIB = 1024
MIB = 1024 * KIB
GIB = 1024 * MIB

MAX_POLL_RECORDS = 500          # Kafka 4.4 default max.poll.records
MAX_POLL_INTERVAL_S = 300.0     # Kafka 4.4 default max.poll.interval.ms = 300000
AUTO_COMMIT_INTERVAL_S = 5.0    # Kafka 4.4 default auto.commit.interval.ms = 5000


def poll_budget(records=MAX_POLL_RECORDS, t_ok=0.05, t_bad=1.5,
                interval=MAX_POLL_INTERVAL_S, headroom=0.5, arrival=10.0):
    """Serial batch time T = records * t against max.poll.interval.ms.

    Formula: T_batch = n * t_record; the member is considered failed when T_batch > interval
    (Kafka 4.4 consumer configs: "If poll() is not called before expiration of this timeout,
    then the consumer is considered failed and the group will rebalance").
    Records done before expiry = floor(interval / t). Safe batch n_safe = floor(interval *
    headroom / t_p99). Interval needed for the full batch = n * t / headroom.
    Serial per-partition ceiling = 1 / t msg/s; net lag growth = arrival - ceiling.
    t_ok = 50 ms, t_bad = 1.5 s, headroom 0.5 and arrival 10 msg/s are illustrative.
    """
    ok = records * t_ok
    bad = records * t_bad
    return {
        "batch_ok_s": ok,
        "batch_ok_pct": ok / interval * 100,
        "batch_bad_s": bad,
        "ratio": bad / interval,
        "overshoot_s": bad - interval,
        "done_before_expiry": math.floor(interval / t_bad),
        "left_after_expiry": records - math.floor(interval / t_bad),
        "n_safe_no_headroom": math.floor(interval / t_bad),
        "n_safe": math.floor(interval * headroom / t_bad),
        "n_safe_batch_s": math.floor(interval * headroom / t_bad) * t_bad,
        "interval_needed_s": records * t_bad / headroom,
        "interval_needed_min": records * t_bad / headroom / 60,
        "ceiling_ok": 1 / t_ok,
        "ceiling_bad": 1 / t_bad,
        "arrival": arrival,
        "lag_growth_bad": arrival - 1 / t_bad,
    }


def worker_concurrency(arrival=10.0, t=1.5, rho=0.7):
    """Workers c needed so that arrival * t / c <= rho (utilisation target, illustrative).

    Formula (Little's law, offered load in busy workers): c = ceil(arrival * t / rho).
    """
    busy = arrival * t
    return {"busy": busy, "c": math.ceil(busy / rho)}


def autocommit_window(rate=2000.0, interval=AUTO_COMMIT_INTERVAL_S, handoff_queue=5000):
    """Records at risk around auto-commit (illustrative rate and queue size).

    Synchronous loop: auto-commit commits at poll() time, so a crash replays at most the
    records consumed since the last commit, about rate * interval (KafkaConsumer javadoc:
    at-least-once if all data returned by poll is consumed before the next poll).
    Async hand-off: poll() keeps returning while records sit in an in-memory queue, so the
    committed offset can get ahead of the processed position; a crash loses up to the
    queue capacity ("the committed offset to get ahead of the consumed position, which
    results in missing records").
    """
    return {"dup_max": rate * interval, "loss_max": handoff_queue}


def commit_gap(first=1000, batch=MAX_POLL_RECORDS, stuck_index=3):
    """Out-of-order completion inside one partition batch (illustrative).

    Offsets first .. first+batch-1; every record finished except the one at stuck_index.
    Naive commit = highest finished + 1 = first + batch -> the stuck record is lost on crash.
    Safe commit = lowest unfinished offset (KafkaConsumer javadoc: "The committed offset
    should always be the offset of the next message that your application will read")
    -> a crash replays batch - stuck_index records, of which batch - stuck_index - 1 were
    already done.
    """
    stuck = first + stuck_index
    last = first + batch - 1
    replay = last - stuck + 1
    return {
        "first": first, "last": last, "stuck": stuck,
        "naive_commit": last + 1, "naive_lost": 1,
        "safe_commit": stuck, "replay": replay, "dup": replay - 1,
    }


def poison_lag(rate=200.0, hours=6, capacity=1000.0, attempts=3, backoffs=(1.0, 2.0)):
    """Lag while a poison pill blocks one partition (illustrative rates).

    Infinite retry: effective throughput 0, lag(t) = rate * t (linear).
    Catch-up after the pill is skipped: T = L / (capacity - rate).
    Bounded retry: the partition is blocked only for the sum of back-offs between
    `attempts` tries (processing time ignored); peak lag = rate * sum(backoffs).
    """
    per_hour = rate * 3600
    series = [rate * 3600 * h for h in range(hours + 1)]
    lag = series[-1]
    drain = lag / (capacity - rate)
    blocked = sum(backoffs)
    peak = rate * blocked
    return {
        "per_hour": per_hour,
        "series_wan": [x / 10000 for x in series],
        "lag": lag,
        "drain_s": drain,
        "drain_h": drain / 3600,
        "attempts": attempts,
        "blocked_s": blocked,
        "peak_bounded": peak,
        "drain_bounded_s": peak / (capacity - rate),
    }


def inmem_retry_buffer(rate=2000.0, size_kib=2, fail_frac=1.0, max_backoff_s=300.0,
                       normal_frac=0.05, normal_backoff_s=30.0):
    """Messages parked in an in-process retry buffer (illustrative).

    Little's law: N = rate * fail_frac * backoff; memory = N * size (payload only,
    object overhead ignored, so a lower bound).
    """
    n_out = rate * fail_frac * max_backoff_s
    n_norm = rate * normal_frac * normal_backoff_s
    return {
        "n_outage": n_out,
        "mib_outage": n_out * size_kib * KIB / MIB,
        "n_normal": n_norm,
        "mib_normal": n_norm * size_kib * KIB / MIB,
    }


def retry_topic_disk(rate=2000.0, outage_s=1800.0, delays_s=(60.0, 600.0, 3600.0),
                     size_kib=2, rf=3):
    """Bytes written to tiered retry topics while a downstream dependency is down.

    Every record that hits the main topic during [0, outage) fails. A record failing at t
    is retried from tier k at t + sum(delays[:k]); it fails again iff that time < outage.
    Records entering tier k = rate * max(0, outage - sum(delays[:k-1])).
    Disk = records * size * rf (replication factor), retention ignored.
    rate, outage, delays (1/10/60 min), 2 KiB and RF 3 are illustrative.
    """
    tiers = []
    elapsed = 0.0
    for d in delays_s:
        n = rate * max(0.0, outage_s - elapsed)
        tiers.append(n)
        elapsed += d
    dlq = rate * max(0.0, outage_s - elapsed)
    total = sum(tiers)
    gib = [n * size_kib * KIB / GIB for n in tiers]
    return {
        "main_failed": rate * outage_s,
        "tiers": tiers,
        "tiers_gib": gib,
        "dlq": dlq,
        "total": total,
        "total_gib": total * size_kib * KIB / GIB,
        "total_gib_rf": total * size_kib * KIB / GIB * rf,
    }


if __name__ == "__main__":
    p = poll_budget()
    print("== poll_budget()  max.poll.records=500, max.poll.interval.ms=300 s")
    print(f"50 ms/record : batch {p['batch_ok_s']:.0f} s = {p['batch_ok_pct']:.1f}% of 300 s")
    print(f"1.5 s/record : batch {p['batch_bad_s']:.0f} s = {p['ratio']:.1f}x of 300 s, "
          f"overshoot {p['overshoot_s']:.0f} s")
    print(f"records done before expiry {p['done_before_expiry']}, "
          f"left {p['left_after_expiry']}")
    print(f"safe batch without headroom {p['n_safe_no_headroom']}, "
          f"with 0.5 headroom {p['n_safe']} ({p['n_safe_batch_s']:.0f} s)")
    print(f"interval needed for 500 records at 0.5 headroom {p['interval_needed_s']:.0f} s "
          f"= {p['interval_needed_min']:.0f} min")
    print(f"serial ceiling {p['ceiling_ok']:.0f} msg/s at 50 ms, "
          f"{p['ceiling_bad']:.2f} msg/s at 1.5 s; arrival {p['arrival']:.0f} msg/s -> "
          f"lag +{p['lag_growth_bad']:.2f} msg/s")

    w = worker_concurrency()
    print("\n== worker_concurrency()  arrival 10 msg/s, t 1.5 s, rho 0.7")
    print(f"busy workers {w['busy']:.0f}, workers needed {w['c']}")

    a = autocommit_window()
    print("\n== autocommit_window()  2000 msg/s, auto.commit.interval.ms 5 s, queue 5000")
    print(f"sync loop crash: up to {a['dup_max']:,.0f} duplicates; "
          f"async hand-off crash: up to {a['loss_max']:,} lost")

    g = commit_gap()
    print("\n== commit_gap()  offsets 1000..1499, 1003 unfinished")
    print(f"naive commit {g['naive_commit']} -> {g['naive_lost']} lost; "
          f"safe commit {g['safe_commit']} -> replay {g['replay']}, duplicates {g['dup']}")

    z = poison_lag()
    print("\n== poison_lag()  200 msg/s into the partition, capacity 1000 msg/s")
    print(f"lag +{z['per_hour']:,.0f} per hour; hourly series (10k msgs): "
          + ", ".join(f"{x:g}" for x in z["series_wan"]))
    print(f"after 6 h lag {z['lag']:,.0f}; catch-up {z['drain_s']:,.0f} s = "
          f"{z['drain_h']:.1f} h")
    print(f"bounded {z['attempts']} attempts, back-off 1 s + 2 s = {z['blocked_s']:.0f} s "
          f"blocked; peak lag {z['peak_bounded']:,.0f}; catch-up {z['drain_bounded_s']:.2f} s")

    m = inmem_retry_buffer()
    print("\n== inmem_retry_buffer()  2000 msg/s, 2 KiB")
    print(f"outage, 100% fail, 300 s back-off: {m['n_outage']:,.0f} msgs = "
          f"{m['mib_outage']:.1f} MiB")
    print(f"normal, 5% fail, 30 s back-off: {m['n_normal']:,.0f} msgs = "
          f"{m['mib_normal']:.1f} MiB")

    r = retry_topic_disk()
    print("\n== retry_topic_disk()  2000 msg/s, outage 30 min, tiers 1/10/60 min, 2 KiB, RF 3")
    print(f"failed on main {r['main_failed']:,.0f}")
    for i, (n, gb) in enumerate(zip(r["tiers"], r["tiers_gib"]), 1):
        print(f"retry-{i}: {n:,.0f} msgs = {gb:.2f} GiB")
    print(f"DLQ {r['dlq']:,.0f}; total {r['total']:,.0f} msgs = {r['total_gib']:.2f} GiB, "
          f"x RF 3 = {r['total_gib_rf']:.1f} GiB")
