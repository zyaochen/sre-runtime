#!/usr/bin/env python3
"""RT-17 复算脚本：优雅启动、预热与零中断停机。

单位约定：时间 s；速率 req/s（每秒请求数）；容量指单个 Pod 在给定时刻能完成的请求速率。
所有业务参数（每 Pod 速率、端点收敛时间、请求时长分位数、冷启动容量比例、预热时长）均为示意值，
平台默认值（terminationGracePeriodSeconds=30 s、探针 periodSeconds=10 s / failureThreshold=3、
Envoy MinWeightPercent=10%、Spring timeout-per-shutdown-phase=30 s）取自正文引用的官方文档。

用法：
    python3 calc/17.py            # 打印正文与配图用到的全部算例
    python3 calc/17.py --measure  # 额外跑 Node.js 冷启动实测（需要 PATH 中有 node）
"""

import json
import math
import shutil
import subprocess
import sys
import tempfile

GRACE_DEFAULT_S = 30          # Kubernetes Pod terminationGracePeriodSeconds 默认值
SPRING_PHASE_TIMEOUT_S = 30   # Spring Boot spring.lifecycle.timeout-per-shutdown-phase 默认值
PROBE_PERIOD_S = 10           # 探针 periodSeconds 默认值
PROBE_FAILURE_THRESHOLD = 3   # 探针 failureThreshold 默认值
ENVOY_MIN_WEIGHT = 0.10       # Envoy slow start MinWeightPercent 默认值


def pct(x):
    return f"{x * 100:.1f}%"


def naive_close_errors(rate_per_pod=200, t_converge_p99=10, pods=20):
    """收到 SIGTERM 立刻关监听时，单 Pod 与整次滚动发布的失败请求数（示意）。

    假设各代理 / Ingress 在 [0, T_converge] 内均匀地完成摘除，未收敛比例从 1 线性降到 0：
        失败数 ≈ λ_pod × ∫(1 - t/T)dt = λ_pod × T_converge / 2
    机制出处：Kubernetes Pod termination 文档，kubelet 停机与 EndpointSlice 摘除同时进行。
    """
    per_pod = rate_per_pod * t_converge_p99 / 2
    return {"per_pod": per_pod, "rollout": per_pod * pods}


def shutdown_budget(t_converge_p99, t_drain, t_flush, margin=0.2, prestop_factor=1.2):
    """停机预算：T_preStop ≥ T_converge,p99 × 1.2；T_grace ≥ (T_preStop + T_drain + T_flush) × (1 + m)。

    preStop 计入 terminationGracePeriodSeconds（Kubernetes Container Lifecycle Hooks 文档：
    倒计时在 PreStop 执行前开始），所以三段串联后要落在同一个 grace 内。
    返回 preStop 下界、三段之和、grace 下界（向上取整到 5 s）。
    """
    prestop = math.ceil(t_converge_p99 * prestop_factor)
    serial = prestop + t_drain + t_flush
    need = serial * (1 + margin)
    grace = int(math.ceil(need / 5.0) * 5)
    return {"prestop": prestop, "serial": serial, "need": need, "grace": grace,
            "slack_default": GRACE_DEFAULT_S - serial}


def spring_default_overrun(prestop, t_flush, grace=GRACE_DEFAULT_S, phase_timeout=SPRING_PHASE_TIMEOUT_S):
    """Spring 默认排空上限 30 s 叠加 preStop 后的最坏耗时，与 grace 比较。

    最坏情形 = preStop + 排空等满 timeout-per-shutdown-phase + flush；超出 grace 的部分由 SIGKILL 截断。
    实际可用排空窗口 = grace - preStop。
    """
    worst = prestop + phase_timeout + t_flush
    return {"worst": worst, "over": worst - grace, "drain_window": grace - prestop}


def capacity(t, mu, cold_frac, warm_s):
    """单 Pod 容量：t=0 时为 cold_frac × μ，在 warm_s 内线性升到 μ（示意的线性预热模型）。"""
    if warm_s <= 0:
        return mu
    return mu * (cold_frac + (1 - cold_frac) * min(t / warm_s, 1.0))


def envoy_weight(t, window, aggression=1.0, min_weight=ENVOY_MIN_WEIGHT):
    """Envoy slow start 权重系数（Envoy 文档公式）：
        NewWeight = Weight × max(MinWeightPercent, TimeFactor^(1/Aggression))
        TimeFactor = max(TimeSinceStart, 1) / SlowStartWindow
    窗口结束后系数为 1。
    """
    if window <= 0 or t >= window:
        return 1.0
    tf = max(t, 1.0) / window
    return max(min_weight, tf ** (1.0 / aggression))


def simulate_new_pod(lam=80.0, mu=100.0, cold_frac=0.3, warm_s=60.0, ramp_s=0.0,
                     timeout_s=1.0, horizon=180.0, dt=0.01):
    """新 Pod 接流的流体队列模型（示意）：
        到达率 λ(t) = λ × w(t)，w 为 Envoy 慢启动系数（ramp_s=0 表示瞬时 100%）
        服务率 c(t) = capacity(t)
        队列 Q 累积 (λ-c)dt；排队时间 Q/c 超过 timeout_s 的部分记为超时失败（队列上限 c×timeout）。
    返回失败请求数、到达请求数、最长排队时间、过载持续时间。
    """
    q = 0.0
    errors = 0.0
    arrived = 0.0
    peak_wait = 0.0
    overload = 0.0
    for i in range(int(round(horizon / dt))):
        t = i * dt
        a = lam * (envoy_weight(t, ramp_s) if ramp_s > 0 else 1.0)
        c = capacity(t, mu, cold_frac, warm_s)
        arrived += a * dt
        q = max(0.0, q + (a - c) * dt)
        cap = c * timeout_s
        if q > cap:
            errors += q - cap
            q = cap
        if a > c:
            overload += dt
        peak_wait = max(peak_wait, q / c)
    return {"errors": errors, "arrived": arrived, "err_rate": errors / arrived,
            "peak_wait": peak_wait, "overload_s": overload}


def slow_start_vs_instant():
    """算例 2：冷吞吐为稳态 30% 时，瞬时 100% 接流与 60 s 线性慢启动的对比（示意参数见 simulate_new_pod）。"""
    return {
        "instant_w60": simulate_new_pod(ramp_s=0, warm_s=60),
        "ramp60_w60": simulate_new_pod(ramp_s=60, warm_s=60),
        "instant_w120": simulate_new_pod(ramp_s=0, warm_s=120),
        "ramp60_w120": simulate_new_pod(ramp_s=60, warm_s=120),
        "ramp120_w120": simulate_new_pod(ramp_s=120, warm_s=120),
    }


def crossover_time(lam=80.0, mu=100.0, cold_frac=0.3, warm_s=60.0):
    """瞬时接流时，容量追上到达率所需时间：cold_frac + (1-cold_frac)·t/W = λ/μ。"""
    return warm_s * (lam / mu - cold_frac) / (1 - cold_frac)


def liveness_detect_time(period=PROBE_PERIOD_S, threshold=PROBE_FAILURE_THRESHOLD):
    """liveness 从开始失败到 kubelet 重启的大致时间 ≈ periodSeconds × failureThreshold（默认 10 × 3）。"""
    return period * threshold


def startup_probe_threshold(worst_start_s=90, period=PROBE_PERIOD_S, factor=1.5):
    """startupProbe：failureThreshold × periodSeconds 覆盖最坏启动时间（Kubernetes 文档），乘 1.5 余量。"""
    return math.ceil(worst_start_s * factor / period)


def liveness_storm(pods=20, mu=100.0, lam=1400.0, db_out=45.0, t_restart=25.0,
                   cold_frac=0.3, warm_s=60.0):
    """算例 3：liveness 依赖数据库时的级联重启容量曲线（示意）。

    A：liveness 查数据库。数据库在 [0, db_out) 不可用，liveness 在 t_kill = 10×3 = 30 s 判死，
       全部 Pod 同时重启，t_kill + t_restart 后以 30% 冷容量回到端点，再线性预热 warm_s。
    B：liveness 只查进程自身。Pod 不重启，数据库恢复后容量即为满容量。
    数据库不可用期间两种情形都无法服务依赖数据库的请求，因此丢失请求按 [0, db_out) 全丢计。
    """
    t_kill = liveness_detect_time()
    t_back = t_kill + t_restart
    full = pods * mu

    def cap_a(t):
        if t < t_kill:
            return full
        if t < t_back:
            return 0.0
        return pods * capacity(t - t_back, mu, cold_frac, warm_s)

    def served(t, cap_fn):
        if t < db_out:
            return 0.0
        return min(cap_fn(t), lam)

    dt = 0.01
    lost_a = lost_b = 0.0
    recover_a = None
    for i in range(30000):
        t = i * dt
        sa = served(t, cap_a)
        sb = served(t, lambda _t: full)
        lost_a += (lam - sa) * dt
        lost_b += (lam - sb) * dt
        if recover_a is None and t >= db_out and sa >= lam:
            recover_a = t
    xs = [0, 15, 30, 45, 55, 70, 90, 105, 120]
    curve_a = [round(cap_a(x)) for x in xs]
    curve_b = [round(full) for _ in xs]
    return {"t_kill": t_kill, "t_back": t_back, "full": full, "cold": pods * mu * cold_frac,
            "recover_a": recover_a, "lost_a": lost_a, "lost_b": lost_b,
            "ratio": lost_a / lost_b, "xs": xs, "curve_a": curve_a, "curve_b": curve_b}


NODE_WORKLOADS = {
    "handler": r"""
function parseQS(q){const m=new Map();for(const kv of q.split('&')){const j=kv.indexOf('=');m.set(kv.slice(0,j),kv.slice(j+1));}return m;}
function handle(i){const q='uid='+i+'&lang=zh&page='+(i%50)+'&sort=desc&filter=a'+(i%9);
 const m=parseQS(q); let h=0; const s=m.get('uid')+m.get('page')+m.get('filter');
 for(let k=0;k<s.length;k++){h=(h*31+s.charCodeAt(k))|0}
 const arr=[]; for(let k=0;k<40;k++){arr.push((h^k)&1023)} arr.sort((a,b)=>a-b);
 return arr[20]+m.size;}
""",
    "intloop": r"""
function handle(i){let x=i|0, s=0; for(let k=0;k<200;k++){x=(x*1103515245+12345)&0x7fffffff; s+=x%97;} return s;}
""",
}

NODE_DRIVER = r"""
const N=+process.argv[2], B=+process.argv[3];
const out=[]; let acc=0;
for(let b=0;b<N;b++){const s=process.hrtime.bigint(); for(let i=0;i<B;i++) acc+=handle(b*B+i); out.push(Number(process.hrtime.bigint()-s)/1e6);}
console.log(JSON.stringify({ms:out,acc}));
"""


def _run_node(path, flags, batches, batch):
    out = subprocess.run(["node", *flags, path, str(batches), str(batch)],
                         capture_output=True, text=True, check=True, timeout=120)
    return json.loads(out.stdout)["ms"]


def measure_node_warmup(runs=5, batches=60, batch=500):
    """实测：V8 冷启动第 1 批与解释执行（--jitless）的吞吐，占稳态吞吐的比例。

    稳态 = 最后 20 批耗时的中位数；冷第 1 批比例 = 稳态耗时 / 第 1 批耗时；
    解释执行比例 = 稳态耗时 / --jitless 下 10 批耗时的中位数。每种负载跑 runs 次取中位数。
    """
    if shutil.which("node") is None:
        print("node 不在 PATH 中，跳过实测")
        return None
    ver = subprocess.run(["node", "--version"], capture_output=True, text=True, check=True).stdout.strip()
    print(f"实测环境：node {ver}；每批 {batch} 次调用，{batches} 批，重复 {runs} 次取中位数")
    res = {}
    with tempfile.TemporaryDirectory() as d:
        for name, body in NODE_WORKLOADS.items():
            path = f"{d}/{name}.js"
            with open(path, "w", encoding="utf-8") as f:
                f.write(body + NODE_DRIVER)
            firsts, interps = [], []
            for _ in range(runs):
                ms = _run_node(path, [], batches, batch)
                steady = sorted(ms[-20:])[10]
                firsts.append(steady / ms[0])
                jl = _run_node(path, ["--jitless"], 10, batch)
                interps.append(steady / sorted(jl)[5])
            first = sorted(firsts)[runs // 2]
            interp = sorted(interps)[runs // 2]
            res[name] = (first, interp)
            print(f"  {name:8s} 冷第 1 批吞吐 = 稳态的 {first * 100:.0f}%；--jitless 吞吐 = 稳态的 {interp * 100:.0f}%")
    return res


def main():
    print("== 算例 1：停机预算 shutdown_budget() ==")
    nc = naive_close_errors()
    print(f"立即关监听：单 Pod 失败 ≈ 200 × 10 / 2 = {nc['per_pod']:.0f} 个请求；20 个 Pod 滚动一轮 ≈ {nc['rollout']:.0f}")
    a = shutdown_budget(t_converge_p99=10, t_drain=5, t_flush=3)
    print(f"A（API，P99.9 请求 5 s）：preStop ≥ 10 × 1.2 = {a['prestop']} s；串联 = {a['serial']} s；"
          f"×1.2 = {a['need']:.0f} s → grace 取 {a['grace']} s；默认 30 s 余 {a['slack_default']} s")
    b = shutdown_budget(t_converge_p99=10, t_drain=20, t_flush=3)
    print(f"B（上传，P99.9 请求 20 s）：串联 = {b['serial']} s；×1.2 = {b['need']:.0f} s → grace 取 {b['grace']} s")
    s = spring_default_overrun(prestop=a["prestop"], t_flush=3)
    print(f"Spring 默认 30 s 排空上限 + preStop {a['prestop']} s + flush 3 s：最坏 {s['worst']} s，超出 grace 30 s 共 {s['over']} s；"
          f"实际可用排空窗口 = 30 - {a['prestop']} = {s['drain_window']} s")

    print("\n== 算例 2：慢启动 vs 瞬时接流 slow_start_vs_instant() ==")
    print("参数（示意）：稳态 μ=100 req/s，新 Pod 份额 λ=80 req/s，冷容量 30%，排队超时 1 s")
    print(f"瞬时接流时容量追上到达率：W=60 s → {crossover_time(warm_s=60):.1f} s；W=120 s → {crossover_time(warm_s=120):.1f} s")
    r = slow_start_vs_instant()
    labels = {"instant_w60": "瞬时 100%，预热 60 s", "ramp60_w60": "慢启动 60 s，预热 60 s",
              "instant_w120": "瞬时 100%，预热 120 s", "ramp60_w120": "慢启动 60 s，预热 120 s",
              "ramp120_w120": "慢启动 120 s，预热 120 s"}
    for k, v in r.items():
        print(f"  {labels[k]}：失败 {v['errors']:.0f} 个 / 到达 {v['arrived']:.0f}（{pct(v['err_rate'])}），"
              f"最长排队 {v['peak_wait']:.2f} s，过载 {v['overload_s']:.1f} s")
    xs = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90]
    print("  曲线（预热 60 s）x =", xs)
    print("    冷容量 req/s:", [round(capacity(x, 100, 0.3, 60)) for x in xs])
    print("    瞬时到达 req/s:", [80 for _ in xs])
    print("    慢启动到达 req/s:", [round(80 * envoy_weight(x, 60)) for x in xs])
    print("  Envoy 权重系数（窗口 60 s）：t=0 →", envoy_weight(0, 60), "；t=30 aggression=1 →",
          round(envoy_weight(30, 60), 2), "；aggression=2 →", round(envoy_weight(30, 60, 2.0), 2))

    print("\n== 算例 3：探针时间与 liveness 级联重启 liveness_storm() ==")
    print(f"liveness 判死 ≈ 10 × 3 = {liveness_detect_time()} s；NRE Labs etcd：8 × 15 = {8 * 15} s")
    print(f"startupProbe：最坏启动 90 s × 1.5 / 10 → failureThreshold = {startup_probe_threshold()}")
    st = liveness_storm()
    print(f"20 Pod × 100 req/s = {st['full']:.0f} req/s，需求 1400 req/s；数据库中断 0–45 s")
    print(f"A：{st['t_kill']} s 全部判死，{st['t_back']:.0f} s 回到端点时冷容量 {st['cold']:.0f} req/s，"
          f"{st['recover_a']:.1f} s 才追上需求；丢失请求 {st['lost_a']:.0f}")
    print(f"B：45 s 恢复；丢失请求 {st['lost_b']:.0f}；A/B = {st['ratio']:.2f}")
    print("  曲线 x =", st["xs"])
    print("    A 容量:", st["curve_a"])
    print("    B 容量:", st["curve_b"])

    if "--measure" in sys.argv[1:]:
        print("\n== 实测：Node.js 冷启动吞吐 measure_node_warmup() ==")
        measure_node_warmup()


if __name__ == "__main__":
    main()
