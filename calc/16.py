#!/usr/bin/env python3
"""RT-16 worked examples: mixed-version window, error budget, expand-and-contract schedule.

Run: python3 calc/16.py

Units: time in minutes unless a name ends in _s (seconds) or _h (hours); traffic in requests
per second (req/s); shares are fractions printed as percentages with one decimal. All service
parameters (100 instances, 2000 req/s, 60 min cache TTL, soak times) are illustrative (示意).
Defaults quoted from documentation: Kubernetes Deployment maxSurge / maxUnavailable 25%,
Kafka log.retention.hours 168, GitLab production issue 2442 node durations 54 / 21 / 8 min.
"""

import math


def pct(x):
    return f"{x * 100:.1f}%"


def cross_share(p):
    """Share of interactions whose writer and reader run different versions.

    Writer and reader are picked independently, each is v2 with probability p:
    P(cross) = p(1-p) + (1-p)p = 2p(1-p). Maximum 0.5 at p = 0.5.
    """
    return 2 * p * (1 - p)


def rolling_mix(n=100, batch_frac=0.10, batch_min=2):
    """Example 1: 100 instances, 10% per batch, 2 min per batch (示意).

    Batch k (k = 1..10) finishes replacing at the start of the k-th 2-minute slot, so the v2
    share during slot k is k/10. The rollout spans 10 slots = 20 min; slot 10 is pure v2.
    Window average of 2p(1-p) over the 10 slots, compared with the continuous model
    p(t) = t/T whose average is the integral of 2p(1-p) over [0, 1] = 1/3.
    """
    batches = round(1 / batch_frac)
    window = batches * batch_min
    ps = [k / batches for k in range(1, batches + 1)]
    shares = [cross_share(p) for p in ps]
    avg = sum(shares) / batches
    mixed_minutes = sum(batch_min for p in ps if 0 < p < 1)
    return {
        "instances": n,
        "batch_size": int(n * batch_frac),
        "batches": batches,
        "window_min": window,
        "mixed_min": mixed_minutes,
        "p": ps,
        "cross": shares,
        "peak": max(shares),
        "avg_discrete": avg,
        "avg_continuous": 1 / 3,
    }


def k8s_default_waves(replicas=100, surge=0.25, unavailable=0.25):
    """Kubernetes Deployment defaults: maxSurge 25% (rounded up), maxUnavailable 25% (rounded down).

    Cross-version share at the 25% / 50% / 75% points of a default rollout.
    """
    s = math.ceil(replicas * surge)
    u = math.floor(replicas * unavailable)
    return {
        "max_surge": s,
        "max_unavailable": u,
        "max_pods": replicas + s,
        "min_available": replicas - u,
        "cross_25": cross_share(0.25),
        "cross_50": cross_share(0.50),
        "cross_75": cross_share(0.75),
    }


def gitlab_skew(api=54, sidekiq=21, k8s=8):
    """GitLab production issue 2442 (2020-07-21): node groups started together, finished at
    API 54 / Sidekiq 21 / K8S 8 min. New Sidekiq writes, old API reads: window = API - Sidekiq
    (33 min) up to API - K8S (46 min), as stated in GitLab's multi-version compatibility doc.
    """
    return {"short": api - sidekiq, "long": api - k8s}


def cache_error_budget(rps=2000, window_min=20, slo=0.999, days=30, pause_min=60, ttl_min=60):
    """Example 2: v1 fails 100% when it reads a v2-format cache entry (示意 2000 req/s).

    Assumption (示意): hot keys are rewritten fast, so the share of v2-format entries tracks the
    v2 traffic share p. A request fails when a v1 instance (1-p) reads a v2 entry (p):
    f(p) = p(1-p), peak 0.25, which is half of the cross share since v2 reads v1 fine.
    Monthly budget = (1 - SLO) * rps * days * 86400 requests.
    Scenarios:
      A. the 20-minute rollout itself (slot model of rolling_mix);
      B. pausing at 50% for pause_min to watch metrics: f = 0.25 for the whole pause;
      C. full rollback after 100% v2: all readers are v1, v2 entries expire linearly over the
         cache TTL, average v2 share 0.5, failures not treated as a miss so nothing rewrites;
      D. same rollout as A, but v1 treats an undecodable entry as a miss: 0 errors, the same
         count turns into extra origin reads.
    """
    ps = [k / 10 for k in range(1, 11)]
    f = [p * (1 - p) for p in ps]
    f_avg = sum(f) / len(f)
    window_s = window_min * 60
    total_month = rps * days * 86400
    budget = (1 - slo) * total_month
    a = rps * window_s * f_avg
    b = rps * pause_min * 60 * 0.25
    c = rps * ttl_min * 60 * 0.5
    return {
        "f_peak": max(f),
        "f_avg": f_avg,
        "requests_window": rps * window_s,
        "budget": budget,
        "A_errors": a,
        "A_share": a / budget,
        "B_errors": b,
        "B_share": b / budget,
        "C_errors": c,
        "C_share": c / budget,
        "C_over_A": c / a,
        "D_errors": 0,
        "D_extra_reads": a,
        "D_extra_rps_avg": a / window_s,
        "D_extra_rps_peak": rps * max(f),
        "sre_workbook_example": 0.001 * 1_000_000,
    }


def canary_attribution(p=0.05):
    """Who sees the errors during a canary (示意 5% v2): v1 readers fail on v2 entries.

    v1 instances: error rate = share of v2-format entries = p (same assumption as
    cache_error_budget). v2 instances read both formats: error rate 0. Site-wide f = p(1-p).
    A canary analysis that compares canary (v2) against baseline (v1) sees the baseline worse.
    """
    return {"v1_rate": p, "v2_rate": 0.0, "site": p * (1 - p)}


def int32_truncation(value=5_000_000_000):
    """Proto3 guide: a 64-bit number read as int32 is truncated to 32 bits (two's complement)."""
    low = value & 0xFFFFFFFF
    return low - (1 << 32) if low >= (1 << 31) else low


def expand_contract_matrix(rollout=20, soak_h=24, ramp_steps=4, ramp_step_min=30,
                           retention_h=168, ttl_min=60):
    """Example 3: expand / migrate / contract calendar and rollback windows (示意 soak times).

    expand  : ship readers that accept old and new format, still write old. Rollout + soak.
    migrate : flip a flag to write the new format in ramp_steps steps; afterwards old-format
              data can still sit in the MQ for log.retention.hours (Kafka default 168 h) and
              in the cache for one TTL, so contract waits max(retention, TTL).
    contract: ship code without the old read/write path. Rollout only.
    """
    expand = rollout + soak_h * 60
    migrate = ramp_steps * ramp_step_min
    wait = max(retention_h * 60, ttl_min)
    contract = rollout
    total = expand + migrate + wait + contract
    return {
        "expand_min": expand,
        "migrate_min": migrate,
        "wait_min": wait,
        "contract_min": contract,
        "total_min": total,
        "total_h": total / 60,
        "total_d": total / 1440,
        "binary_rollback_v0_until": "migrate starts (first new-format write)",
        "flag_rollback_until": "contract ships",
        "old_data_horizon_h": wait / 60,
    }


if __name__ == "__main__":
    r = rolling_mix()
    print("== Example 1: rolling mix (100 instances, 10%/batch, 2 min/batch, 示意)")
    print(f"batch size {r['batch_size']}, batches {r['batches']}, window {r['window_min']} min,"
          f" mixed {r['mixed_min']} min")
    for p, s in zip(r["p"], r["cross"]):
        print(f"  v2 share {pct(p):>6}  cross-version {pct(s):>6}  v1-reads-v2 failure {pct(p * (1 - p))}")
    print(f"peak {pct(r['peak'])}, window average {pct(r['avg_discrete'])} (discrete),"
          f" {pct(r['avg_continuous'])} (continuous)")
    k = k8s_default_waves()
    print(f"k8s defaults on 100 replicas: maxSurge {k['max_surge']}, maxUnavailable"
          f" {k['max_unavailable']}, up to {k['max_pods']} pods, at least {k['min_available']}"
          f" available; cross share at 25/50/75%: {pct(k['cross_25'])} / {pct(k['cross_50'])}"
          f" / {pct(k['cross_75'])}")
    g = gitlab_skew()
    print(f"GitLab 2442 window: {g['short']}-{g['long']} min")

    c = cache_error_budget()
    print("\n== Example 2: cache error budget (2000 req/s, 99.9%, 30 days, 示意)")
    print(f"failure share peak {pct(c['f_peak'])}, window average {pct(c['f_avg'])}")
    print(f"requests in 20 min {c['requests_window']:,.0f}; monthly budget {c['budget']:,.0f}")
    print(f"A rollout 20 min: {c['A_errors']:,.0f} errors = {pct(c['A_share'])} of budget")
    print(f"B pause at 50% for 60 min: {c['B_errors']:,.0f} = {pct(c['B_share'])}")
    print(f"C rollback, 60 min TTL: {c['C_errors']:,.0f} = {pct(c['C_share'])}"
          f" ({c['C_over_A']:.1f}x A)")
    print(f"D miss fallback: {c['D_errors']} errors, {c['D_extra_reads']:,.0f} extra origin reads,"
          f" avg {c['D_extra_rps_avg']:.0f}/s, peak {c['D_extra_rps_peak']:.0f}/s")
    ca = canary_attribution()
    print(f"canary 5% v2: v1 error rate {pct(ca['v1_rate'])}, v2 {pct(ca['v2_rate'])},"
          f" site-wide {ca['site'] * 100:.2f}%")
    print(f"SRE workbook example: 1,000,000 req x 0.1% = {c['sre_workbook_example']:,.0f} errors")
    print(f"int64 5,000,000,000 read as int32 -> {int32_truncation():,}")

    m = expand_contract_matrix()
    print("\n== Example 3: expand / migrate / contract (示意)")
    print(f"expand {m['expand_min']} min, migrate {m['migrate_min']} min, wait {m['wait_min']} min,"
          f" contract {m['contract_min']} min")
    print(f"total {m['total_min']} min = {m['total_h']:.1f} h = {m['total_d']:.1f} d")
    print(f"binary rollback to v0 possible until: {m['binary_rollback_v0_until']}")
    print(f"flag rollback possible until: {m['flag_rollback_until']}")
