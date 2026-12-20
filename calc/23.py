#!/usr/bin/env python3
"""Reproducible arithmetic for RT-23: C++/Rust Native Service SRE.

Models included (pure Python standard library):
  1. tokio_starvation_model()     -- M=16 Tokio work-stealing async workers at
                                     10,000 req/s (s_async=1.0 ms) as k=0..8 workers
                                     are pinned by synchronous blocking calls (exact
                                     Erlang-C mean & P99 queueing wait), plus
                                     spawn_blocking pool RSS expansion (default 512
                                     vs capped 64 threads in a 4 GiB container).
  2. cpp_unwind_contention_model()-- 64-core C++ service under _Unwind_RaiseException
                                     / dl_iterate_phdr global mutex contention as
                                     exception rate p rises from 0% to 100%, with
                                     exact 50% throughput inflection p_50 and
                                     comparison against std::expected error returns.
  3. coredump_storm_model()       -- 64 GiB anonymous RSS process across raw full
                                     core, zstd-compressed core, coredump_filter
                                     trimmed core, and 16 MiB minidump: D-state
                                     write stall, crashes to fill a 200 GiB local
                                     disk, and 100-node poison-pill disk exhaustion.
  4. sanitizer_shadow_cost_model()-- ASan / TSan / MSan memory (2x-6x) and CPU
                                     (2x-8x) overhead across fleet-wide ASan,
                                     naive 2% shadow scaling, and a fixed 5-pod
                                     shadow canary pool (+4.0% blended fleet cost).

All parameters marked illustrative are assumptions, not production measurements.
Units: us = 1e-6 s, ms = 1e-3 s, KiB = 1024 B, MiB = 2**20 B, GiB = 2**30 B.
"""

import argparse
import json
import math
import sys

KIB = 1024
MIB = 1024 * KIB
GIB = 1024 * MIB


def erlang_c(c, a):
    """Exact Erlang-C waiting probability C(c, a) for an M/M/c queue (a < c)."""
    if a >= c:
        return 1.0
    term = 1.0
    prefix_sum = 1.0
    for k in range(1, c):
        term *= a / k
        prefix_sum += term
    top = term * (a / c) * (c / (c - a))
    return top / (prefix_sum + top)


def tokio_starvation_model():
    """Model 1: Tokio M-core work-stealing starvation + spawn_blocking RSS blowup."""
    m_workers = 16
    lam_rps = 10_000.0
    s_async_ms = 1.0
    mu_1 = 1000.0 / s_async_ms  # 1,000 req/s per worker
    offered_a = lam_rps / mu_1  # 10.0 Erlangs
    base_cap_rps = m_workers * mu_1  # 16,000 req/s
    base_rho = offered_a / m_workers  # 0.625

    sweep = []
    p99_base = None
    for k_blocked in (0, 1, 2, 3, 4, 5, 6, 8):
        m_eff = m_workers - k_blocked
        cap_rps = m_eff * mu_1
        rho = offered_a / m_eff
        if m_eff > offered_a:
            p_wait = erlang_c(m_eff, offered_a)
            wq_mean_ms = p_wait * s_async_ms / (m_eff - offered_a)
            rate_ms = (m_eff - offered_a) / s_async_ms
            wq_p99_ms = math.log(p_wait / 0.01) / rate_ms if p_wait > 0.01 else 0.0
            if k_blocked == 0:
                p99_base = wq_p99_ms
            p99_ratio = (wq_p99_ms / p99_base) if p99_base else 1.0
            sweep.append(
                {
                    "k_blocked": k_blocked,
                    "m_eff": m_eff,
                    "cap_rps": round(cap_rps, 1),
                    "rho": round(rho, 4),
                    "stable": True,
                    "p_wait": round(p_wait, 4),
                    "wq_mean_ms": round(wq_mean_ms, 3),
                    "wq_p99_ms": round(wq_p99_ms, 3),
                    "p99_ratio_vs_k0": round(p99_ratio, 2),
                    "backlog_growth_rps": 0.0,
                    "backlog_10s_tasks": 0,
                }
            )
        else:
            growth = max(0.0, lam_rps - cap_rps)
            sweep.append(
                {
                    "k_blocked": k_blocked,
                    "m_eff": m_eff,
                    "cap_rps": round(cap_rps, 1),
                    "rho": round(rho, 4),
                    "stable": False,
                    "p_wait": 1.0,
                    "wq_mean_ms": None,
                    "wq_p99_ms": None,
                    "p99_ratio_vs_k0": None,
                    "backlog_growth_rps": round(growth, 1),
                    "backlog_10s_tasks": round(growth * 10.0),
                }
            )

    # Part B: spawn_blocking pool expansion in a 4 GiB container (illustrative)
    container_limit_mib = 4096.0
    base_rss_mib = 2200.0
    rust_stack_vsz_mib = 2.0  # Rust std::thread / Tokio default Linux stack
    touched_stack_mib = 0.25  # 256 KiB dirty stack pages
    per_thread_scratch_mib = 4.0  # TLS + allocator thread cache / buffers
    per_thread_rss_mib = touched_stack_mib + per_thread_scratch_mib  # 4.25 MiB

    blocking_configs = []
    for label, max_threads in (
        ("默认 max_blocking_threads=512", 512),
        ("收紧至 max_blocking_threads=128", 128),
        ("收紧至 max_blocking_threads=64", 64),
    ):
        vsz_mib = max_threads * rust_stack_vsz_mib
        extra_rss_mib = max_threads * per_thread_rss_mib
        total_rss_mib = base_rss_mib + extra_rss_mib
        pct_limit = (total_rss_mib / container_limit_mib) * 100.0
        oom_overshoot_mib = total_rss_mib - container_limit_mib
        blocking_configs.append(
            {
                "label": label,
                "max_threads": max_threads,
                "stack_vsz_mib": round(vsz_mib, 1),
                "extra_rss_mib": round(extra_rss_mib, 1),
                "total_rss_mib": round(total_rss_mib, 1),
                "pct_of_limit": round(pct_limit, 1),
                "oom_overshoot_mib": round(oom_overshoot_mib, 1),
                "oom": total_rss_mib > container_limit_mib,
            }
        )

    return {
        "m_workers": m_workers,
        "lam_rps": lam_rps,
        "s_async_ms": s_async_ms,
        "offered_erlang": offered_a,
        "base_cap_rps": base_cap_rps,
        "base_rho": base_rho,
        "coop_budget_default": 128,
        "local_queue_slots": 256,
        "saturation_k": m_workers - int(offered_a),
        "sweep": sweep,
        "blocking_pool": {
            "container_limit_mib": container_limit_mib,
            "base_rss_mib": base_rss_mib,
            "rust_stack_vsz_mib": rust_stack_vsz_mib,
            "per_thread_rss_mib": per_thread_rss_mib,
            "configs": blocking_configs,
        },
    }


def cpp_unwind_contention_model():
    """Model 2: C++ exception unwinding (_Unwind_RaiseException / dl_iterate_phdr lock)."""
    n_cores = 64
    t_ok_us = 100.0  # 0.10 ms parallel business CPU per request
    t_lock_us = 20.0  # global mutex hold in _Unwind_Find_FDE / dl_iterate_phdr
    t_exc_par_us = 10.0  # parallel unwind / cleanup CPU per thrown exception
    t_err_us = 0.5  # std::expected / error-code return overhead (lock-free)

    qps_base = (n_cores * 1e6) / t_ok_us  # 640,000 req/s
    p_50 = t_ok_us / (t_exc_par_us + n_cores * t_lock_us)
    p_90_drop = (9.0 * t_ok_us) / (t_exc_par_us + n_cores * t_lock_us)

    sweep = []
    for p_exc in (0.0, 0.001, 0.01, 0.05, p_50, 0.10, 0.25, 0.50, 1.0):
        par_us = (t_ok_us + p_exc * t_exc_par_us) / n_cores
        ser_us = p_exc * t_lock_us
        wall_us = par_us + ser_us
        qps_unwind = 1e6 / wall_us
        qps_expected = (n_cores * 1e6) / (t_ok_us + p_exc * t_err_us)
        lock_util_pct = (ser_us / wall_us) * 100.0
        pct_base = (qps_unwind / qps_base) * 100.0
        collapse_x = qps_base / qps_unwind
        sweep.append(
            {
                "p_exc": round(p_exc, 6),
                "p_exc_pct": round(p_exc * 100.0, 2),
                "qps_unwind": round(qps_unwind, 1),
                "qps_unwind_k": round(qps_unwind / 1000.0, 1),
                "pct_of_baseline": round(pct_base, 1),
                "collapse_x": round(collapse_x, 2),
                "lock_util_pct": round(lock_util_pct, 1),
                "qps_expected": round(qps_expected, 1),
                "qps_expected_k": round(qps_expected / 1000.0, 1),
                "expected_pct_of_baseline": round((qps_expected / qps_base) * 100.0, 2),
            }
        )

    return {
        "n_cores": n_cores,
        "t_ok_us": t_ok_us,
        "t_lock_us": t_lock_us,
        "t_exc_par_us": t_exc_par_us,
        "t_err_us": t_err_us,
        "qps_baseline": round(qps_base, 1),
        "p_50_pct": round(p_50 * 100.0, 2),
        "p_90_drop_pct": round(p_90_drop * 100.0, 2),
        "sweep": sweep,
    }


def coredump_storm_model():
    """Model 3: 64 GiB RSS core dump I/O stall and fleet local-disk exhaustion."""
    rss_gib = 64.0
    free_disk_gib = 200.0
    disk_bw_mib_s = 800.0
    compress_ratio = 3.0
    zstd_in_mib_s = 250.0
    trimmed_rss_gib = 16.0  # excluding 48 GiB shared-anon (bit 1) / MADV_DONTDUMP cache
    minidump_mib = 16.0

    fleet_nodes = 100
    affected_nodes = 30
    crashes_per_node = 4

    raw_full_mib = rss_gib * 1024.0
    raw_trim_mib = trimmed_rss_gib * 1024.0

    modes_spec = [
        (
            "原始完整 Core (0x33, 未压缩)",
            raw_full_mib,
            raw_full_mib / disk_bw_mib_s,
        ),
        (
            "压缩完整 Core (systemd zstd 3:1)",
            raw_full_mib / compress_ratio,
            raw_full_mib / zstd_in_mib_s,
        ),
        (
            "filter/DONTDUMP 裁剪未压缩 (16 GiB)",
            raw_trim_mib,
            raw_trim_mib / disk_bw_mib_s,
        ),
        (
            "filter/DONTDUMP 裁剪 + zstd (16 GiB)",
            raw_trim_mib / compress_ratio,
            raw_trim_mib / zstd_in_mib_s,
        ),
        (
            "Minidump (栈+寄存器+Build-ID)",
            minidump_mib,
            minidump_mib / disk_bw_mib_s,
        ),
    ]

    strategies = []
    for label, file_mib, write_s in modes_spec:
        file_gib = file_mib / 1024.0
        crashes_to_fill = math.floor((free_disk_gib * 1024.0) / file_mib)
        storm_disk_gib = (file_mib * crashes_per_node) / 1024.0
        disk_pct = (storm_disk_gib / free_disk_gib) * 100.0
        disk_full = storm_disk_gib > free_disk_gib
        full_nodes = affected_nodes if disk_full else 0
        storm_freeze_s = write_s * crashes_per_node
        strategies.append(
            {
                "label": label,
                "file_mib": round(file_mib, 2),
                "file_gib": round(file_gib, 4),
                "write_s": round(write_s, 3),
                "crashes_to_fill_disk": crashes_to_fill,
                "storm_4crash_disk_gib": round(storm_disk_gib, 4),
                "storm_disk_pct": round(disk_pct, 2),
                "storm_freeze_s": round(storm_freeze_s, 2),
                "nodes_disk_exhausted": full_nodes,
            }
        )

    size_ratio_raw_vs_mini = raw_full_mib / minidump_mib
    time_ratio_raw_vs_mini = strategies[0]["write_s"] / strategies[-1]["write_s"]

    return {
        "rss_gib": rss_gib,
        "free_disk_gib": free_disk_gib,
        "disk_bw_mib_s": disk_bw_mib_s,
        "compress_ratio": compress_ratio,
        "zstd_in_mib_s": zstd_in_mib_s,
        "trimmed_rss_gib": trimmed_rss_gib,
        "minidump_mib": minidump_mib,
        "fleet_nodes": fleet_nodes,
        "affected_nodes": affected_nodes,
        "crashes_per_node": crashes_per_node,
        "size_ratio_raw_vs_minidump": round(size_ratio_raw_vs_mini, 1),
        "time_ratio_raw_vs_minidump": round(time_ratio_raw_vs_mini, 1),
        "strategies": strategies,
    }


def sanitizer_shadow_cost_model():
    """Model 4: ASan/TSan/MSan shadow canary overhead & fleet cost ratio."""
    prod_pods = 200
    pod_vcpu = 8.0
    pod_ram_gib = 16.0
    fleet_vcpu = prod_pods * pod_vcpu  # 1,600 vCPU
    fleet_ram_gib = prod_pods * pod_ram_gib  # 3,200 GiB
    fleet_qps = 10_000.0  # illustrative cluster traffic

    # Illustrative unit rates (used strictly for dimensionless blended cost ratio)
    usd_per_vcpu_h = 0.04
    usd_per_gib_h = 0.005
    base_cost_h = fleet_vcpu * usd_per_vcpu_h + fleet_ram_gib * usd_per_gib_h  # $80/h

    # Illustrative point multipliers within published USENIX/LLVM/CGO paper ranges
    profiles = {
        "ASan": {"cpu_x": 2.0, "ram_x": 3.0},
        "TSan": {"cpu_x": 8.0, "ram_x": 6.0},
        "MSan": {"cpu_x": 2.5, "ram_x": 2.0},
    }

    def eval_plan(label, extra_vcpu, extra_ram_gib, sampled_qps):
        extra_cost_h = extra_vcpu * usd_per_vcpu_h + extra_ram_gib * usd_per_gib_h
        return {
            "label": label,
            "extra_vcpu": round(extra_vcpu, 1),
            "extra_ram_gib": round(extra_ram_gib, 1),
            "cpu_overhead_pct": round((extra_vcpu / fleet_vcpu) * 100.0, 2),
            "ram_overhead_pct": round((extra_ram_gib / fleet_ram_gib) * 100.0, 2),
            "extra_cost_usd_h": round(extra_cost_h, 2),
            "blended_cost_pct": round((extra_cost_h / base_cost_h) * 100.0, 2),
            "sampled_qps": round(sampled_qps, 1),
            "sampled_req_per_day": round(sampled_qps * 86_400),
        }

    # 1. Fleet-wide ASan (replacing all 200 pods with 2x CPU, 3x RAM -> delta is +1x CPU, +2x RAM)
    fleet_asan = eval_plan(
        "全集群开 ASan (200 节点)",
        fleet_vcpu * (profiles["ASan"]["cpu_x"] - 1.0),
        fleet_ram_gib * (profiles["ASan"]["ram_x"] - 1.0),
        fleet_qps,
    )

    # 2. Naive 2% shadow traffic straight-scaled ASan (4 base-equiv * 2.0 = 8 pods, each 3x RAM = 48 GiB)
    asan_2pct_pods = math.ceil(prod_pods * 0.02 * profiles["ASan"]["cpu_x"])  # 8
    shadow_asan_2pct = eval_plan(
        "2% 影子流量直跑 ASan (8 节点)",
        asan_2pct_pods * pod_vcpu,
        asan_2pct_pods * pod_ram_gib * profiles["ASan"]["ram_x"],
        fleet_qps * 0.02,
    )

    # 3. Naive 2% shadow traffic straight-scaled TSan (4 base-equiv * 8.0 = 32 pods, each 6x RAM = 96 GiB)
    tsan_2pct_pods = math.ceil(prod_pods * 0.02 * profiles["TSan"]["cpu_x"])  # 32
    shadow_tsan_2pct = eval_plan(
        "2% 影子流量直跑 TSan (32 节点)",
        tsan_2pct_pods * pod_vcpu,
        tsan_2pct_pods * pod_ram_gib * profiles["TSan"]["ram_x"],
        fleet_qps * 0.02,
    )

    # 4. Fixed 2-pod ASan canary (0.5% traffic = 50 req/s)
    fixed_asan_2 = eval_plan(
        "固定 2 节点 ASan 影子池 (0.5% 流量)",
        2 * pod_vcpu,
        2 * pod_ram_gib * profiles["ASan"]["ram_x"],
        fleet_qps * 0.005,
    )

    # 5. Recommended fixed 5-pod combined shadow pool:
    #    2 ASan (0.5% = 50 QPS) + 2 TSan (0.125% = 12.5 QPS) + 1 MSan (0.2% = 20 QPS)
    #    Wait: let's check pod capacity! 1 prod pod handles 10,000/200 = 50 QPS.
    #    - 1 ASan pod (2x CPU) handles 50 / 2.0 = 25 QPS -> 2 ASan pods handle 50 QPS (0.50%).
    #    - 1 TSan pod (8x CPU) handles 50 / 8.0 = 6.25 QPS -> 2 TSan pods handle 12.5 QPS (0.125%).
    #    - 1 MSan pod (2.5x CPU) handles 50 / 2.5 = 20 QPS -> 1 MSan pod handles 20 QPS (0.20%).
    comb_vcpu = (2 + 2 + 1) * pod_vcpu  # 40 vCPU
    comb_ram = (
        2 * pod_ram_gib * profiles["ASan"]["ram_x"]
        + 2 * pod_ram_gib * profiles["TSan"]["ram_x"]
        + 1 * pod_ram_gib * profiles["MSan"]["ram_x"]
    )  # 96 + 192 + 32 = 320 GiB
    comb_qps = 50.0 + 12.5 + 20.0  # 82.5 QPS (0.825% of cluster traffic)
    fixed_combo_5 = eval_plan(
        "固定 5 节点混合影子池 (2 ASan + 2 TSan + 1 MSan)",
        comb_vcpu,
        comb_ram,
        comb_qps,
    )

    return {
        "prod_pods": prod_pods,
        "pod_vcpu": pod_vcpu,
        "pod_ram_gib": pod_ram_gib,
        "fleet_vcpu": fleet_vcpu,
        "fleet_ram_gib": fleet_ram_gib,
        "fleet_qps": fleet_qps,
        "base_cost_usd_h": round(base_cost_h, 2),
        "profiles": profiles,
        "plans": [
            fleet_asan,
            shadow_asan_2pct,
            shadow_tsan_2pct,
            fixed_asan_2,
            fixed_combo_5,
        ],
    }


def run_all():
    return {
        "model1_tokio_starvation": tokio_starvation_model(),
        "model2_cpp_unwind_contention": cpp_unwind_contention_model(),
        "model3_coredump_storm": coredump_storm_model(),
        "model4_sanitizer_shadow_cost": sanitizer_shadow_cost_model(),
    }


def selftest():
    data = run_all()

    m1 = data["model1_tokio_starvation"]
    assert m1["saturation_k"] == 6
    s0 = m1["sweep"][0]
    s5 = m1["sweep"][5]
    s6 = m1["sweep"][6]
    assert s0["k_blocked"] == 0 and s0["stable"]
    assert s5["k_blocked"] == 5 and s5["stable"] and s5["p99_ratio_vs_k0"] > 14.0
    assert s6["k_blocked"] == 6 and not s6["stable"]
    bp = m1["blocking_pool"]["configs"]
    assert bp[0]["oom"] is True and bp[0]["oom_overshoot_mib"] == 280.0
    assert bp[2]["oom"] is False and bp[2]["total_rss_mib"] == 2472.0

    m2 = data["model2_cpp_unwind_contention"]
    assert m2["qps_baseline"] == 640_000.0
    assert abs(m2["p_50_pct"] - 7.75) < 0.01
    p100 = m2["sweep"][-1]
    assert p100["p_exc"] == 1.0 and p100["collapse_x"] > 13.5
    assert p100["expected_pct_of_baseline"] > 99.0

    m3 = data["model3_coredump_storm"]
    raw_full, zstd_full, _raw_trim, _zstd_trim, mini = m3["strategies"]
    assert raw_full["crashes_to_fill_disk"] == 3
    assert raw_full["nodes_disk_exhausted"] == 30
    assert zstd_full["write_s"] > 260.0
    assert mini["write_s"] == 0.02
    assert mini["nodes_disk_exhausted"] == 0
    assert m3["size_ratio_raw_vs_minidump"] == 4096.0

    m4 = data["model4_sanitizer_shadow_cost"]
    fleet_asan, _asan2, tsan2, asan_fix, combo5 = m4["plans"]
    assert fleet_asan["blended_cost_pct"] == 120.0
    assert tsan2["ram_overhead_pct"] == 96.0
    assert asan_fix["blended_cost_pct"] == 1.4
    assert combo5["blended_cost_pct"] == 4.0

    print("calc/23.py selftest: ALL PASS")


def print_text_report(data):
    m1 = data["model1_tokio_starvation"]
    print("=== MODEL 1: TOKIO WORK-STEALING STARVATION & SPAWN_BLOCKING RSS ===")
    print(
        f"M={m1['m_workers']} workers, lam={m1['lam_rps']:.0f} req/s, "
        f"s_async={m1['s_async_ms']:.1f} ms (a={m1['offered_erlang']:.1f} Erlang, "
        f"base_cap={m1['base_cap_rps']:.0f} req/s, saturation at k={m1['saturation_k']})"
    )
    for r in m1["sweep"]:
        if r["stable"]:
            print(
                f"  k={r['k_blocked']} (M_eff={r['m_eff']:2d}, cap={r['cap_rps']:7.0f}/s, "
                f"rho={r['rho']:.3f}): P(wait)={r['p_wait']:.4f}, "
                f"Wq_mean={r['wq_mean_ms']:.3f} ms, Wq_P99={r['wq_p99_ms']:.3f} ms "
                f"(x{r['p99_ratio_vs_k0']:.2f})"
            )
        else:
            print(
                f"  k={r['k_blocked']} (M_eff={r['m_eff']:2d}, cap={r['cap_rps']:7.0f}/s, "
                f"rho={r['rho']:.3f}): UNSTABLE, backlog +{r['backlog_growth_rps']:.0f}/s "
                f"(10s -> {r['backlog_10s_tasks']:,} tasks)"
            )
    bp = m1["blocking_pool"]
    print(
        f"spawn_blocking RSS (container={bp['container_limit_mib']:.0f} MiB, "
        f"base={bp['base_rss_mib']:.0f} MiB, per_thread={bp['per_thread_rss_mib']:.2f} MiB):"
    )
    for c in bp["configs"]:
        tag = f"OOM +{c['oom_overshoot_mib']:.0f} MiB" if c["oom"] else "OK"
        print(
            f"  {c['label']}: stack_VSZ={c['stack_vsz_mib']:.0f} MiB, "
            f"+RSS={c['extra_rss_mib']:.0f} MiB -> total={c['total_rss_mib']:.0f} MiB "
            f"({c['pct_of_limit']:.1f}%) [{tag}]"
        )

    m2 = data["model2_cpp_unwind_contention"]
    print("\n=== MODEL 2: C++ EXCEPTION UNWINDING (dl_iterate_phdr LOCK) ===")
    print(
        f"N={m2['n_cores']} cores, t_ok={m2['t_ok_us']:.0f} us, t_lock={m2['t_lock_us']:.0f} us, "
        f"t_exc_par={m2['t_exc_par_us']:.0f} us -> Q0={m2['qps_baseline']:,.0f} req/s, "
        f"50% drop at p={m2['p_50_pct']:.2f}%, 90% drop at p={m2['p_90_drop_pct']:.2f}%"
    )
    for r in m2["sweep"]:
        print(
            f"  p={r['p_exc_pct']:6.2f}%: unwind={r['qps_unwind']:9,.1f} req/s "
            f"({r['pct_of_baseline']:5.1f}%, /{r['collapse_x']:.2f}x, lock_util={r['lock_util_pct']:5.1f}%) "
            f"| std::expected={r['qps_expected']:9,.1f} req/s ({r['expected_pct_of_baseline']:.2f}%)"
        )

    m3 = data["model3_coredump_storm"]
    print("\n=== MODEL 3: 64 GiB RSS CORE DUMP STORM & DISK EXHAUSTION ===")
    print(
        f"RSS={m3['rss_gib']:.0f} GiB, free_disk={m3['free_disk_gib']:.0f} GiB, "
        f"disk_bw={m3['disk_bw_mib_s']:.0f} MiB/s, fleet={m3['fleet_nodes']} nodes "
        f"({m3['affected_nodes']} hit x {m3['crashes_per_node']} crashes)"
    )
    for s in m3["strategies"]:
        print(
            f"  {s['label']}: size={s['file_gib']:.4f} GiB ({s['file_mib']:.1f} MiB), "
            f"write={s['write_s']:.3f} s, fill_at={s['crashes_to_fill_disk']} crashes, "
            f"4-crash={s['storm_4crash_disk_gib']:.2f} GiB ({s['storm_disk_pct']:.1f}%), "
            f"freeze={s['storm_freeze_s']:.1f} s, full_nodes={s['nodes_disk_exhausted']}"
        )

    m4 = data["model4_sanitizer_shadow_cost"]
    print("\n=== MODEL 4: ASAN/TSAN/MSAN SHADOW CANARY COST ===")
    print(
        f"Prod fleet: {m4['prod_pods']} pods x ({m4['pod_vcpu']:.0f} vCPU, {m4['pod_ram_gib']:.0f} GiB) = "
        f"{m4['fleet_vcpu']:.0f} vCPU, {m4['fleet_ram_gib']:.0f} GiB (${m4['base_cost_usd_h']:.2f}/h)"
    )
    for p in m4["plans"]:
        print(
            f"  {p['label']}: +{p['extra_vcpu']:.0f} vCPU (+{p['cpu_overhead_pct']:.2f}%), "
            f"+{p['extra_ram_gib']:.0f} GiB (+{p['ram_overhead_pct']:.2f}%), "
            f"blended +{p['blended_cost_pct']:.2f}%, {p['sampled_qps']:.1f} QPS "
            f"({p['sampled_req_per_day']:,} req/d)"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description="RT-23 quantitative models.")
    parser.add_argument(
        "--selftest", action="store_true", help="Run invariant self-tests."
    )
    parser.add_argument(
        "--json", action="store_true", help="Output all model results as JSON."
    )
    args = parser.parse_args(argv)

    if args.selftest:
        selftest()
        return 0
    data = run_all()
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print_text_report(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
