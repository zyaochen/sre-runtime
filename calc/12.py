"""RT-12 worked examples: exponential backtracking of `(a+)+$`, the quadratic
`\\s+$` trim from the Stack Overflow 2016 postmortem, worker-pool pinning by slow
regex requests (Little's law), GraphQL node expansion by depth and fan-out, XML
entity expansion (Billion Laughs and quadratic blowup), and the byte size of
deeply nested JSON at each library's default depth limit.

Standard library only.
Units: time in ns (10^-9 s), us (10^-6 s), ms, s, min, h, days. Memory in bytes,
KiB / MiB / GiB (1 MiB = 1024 * 1024 bytes); "GB" is 10^9 bytes. Request rates in
req/s; "workers" are request-processing threads or processes, each running one
regex match on one core at a time. All timings are minimums of repeated runs,
not percentiles.

Constants tagged "measured locally" come from runs on an Apple M4 Pro (macOS)
with CPython 3.14.7, Node.js 26.7.0 and Go 1.26.1; rerun them with
`python3 calc/12.py --measure` (Python side only; results will differ by
machine). Constants tagged "illustrative" are assumptions for the worked example.

Run `python3 calc/12.py` to print every number used in the chapter and figures.
"""

import math
import re
import sys
import time

KIB = 1024
MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

# Measured locally: ^(a+)+$ against 'a'*n + '!' (n = 20 and 24), time / 2^n.
NS_PER_PATH = {
    "CPython 3.14.7 re": 24.05,   # n=20 25.3 ms, n=24 403.6 ms
    "Node.js 26.7.0 RegExp": 4.7,  # 4.5-4.9 ns/path, n=26 324 ms
}
# Measured locally: Go 1.26.1 regexp, same pattern (linear engine).
GO_REGEXP = {40: "about 2 us", 100_000: "2.17 ms"}

# Measured locally: \s+$ against ' '*20000 + 'x'.
TRIM_N = 20_000
TRIM_MS = {
    "CPython 3.14.7 re": 1102.9,
    "Node.js 26.7.0 RegExp": 175.9,
    "Go 1.26.1 regexp": 0.53,
}
# Measured locally: the 783-byte Billion Laughs document through pyexpat with a
# CharacterDataHandler (no tree built).
EXPAT_OLD = ("CPython 3.9.6 / Expat 2.2.8", 111.6, 8_962_048)  # s CPU, max RSS bytes
EXPAT_NEW = ("CPython 3.14.7 / Expat 2.7.1", 140.2, 2_903_469)  # ms to error, chars out
TRIM_SO_PATTERN_PY_MS = 1099.7  # ^[\s‌]+|[\s‌]+$ on the same input


def fmt_dur(seconds):
    """Human-readable duration with the rounding used in the chapter."""
    if seconds < 1e-3:
        return f"{seconds * 1e6:.1f} us"
    if seconds < 1:
        return f"{seconds * 1e3:.1f} ms"
    if seconds < 120:
        return f"{seconds:.1f} s"
    if seconds < 2 * 3600:
        return f"{seconds / 60:.1f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.0f} days"


def count_backtrack_steps(n):
    """Count attempts a naive backtracking matcher makes for ^(a+)+$ on 'a'*n+'!'.

    Formula checked: every way of cutting the a's into runs (including stopping
    early) is tried once before the match fails at '!', so the end-anchor test
    runs 2^n - 1 times. OWASP's ReDoS page counts the same input class as 2^n
    paths ("aaaaX" has 16 paths).
    """
    s = "a" * n + "!"
    tests = 0

    def outer(i):
        nonlocal tests
        j = i
        while j < len(s) and s[j] == "a":
            j += 1
        # inner a+ is greedy: try the longest run first, then give back one by one
        for end in range(j, i, -1):
            tests += 1  # try "$" after this iteration
            if end == len(s):
                return True
            if outer(end):  # try one more iteration of the outer group
                return True
        return False

    outer(0)
    return tests


def backtrack_paths():
    """Exponential backtracking of ^(a+)+$: paths = 2^n, time = paths * ns/path.

    Source: OWASP "Regular expression Denial of Service - ReDoS" (2^n paths,
    doubling per extra 'a'); Russ Cox 2007 (backtracking engines are exponential
    on such patterns). ns/path is measured locally (see NS_PER_PATH).
    """
    rows = []
    for n in (10, 20, 25, 30, 35, 40, 50):
        paths = 2 ** n
        rows.append((n, paths, {k: paths * v * 1e-9 for k, v in NS_PER_PATH.items()}))
    sim = [(n, count_backtrack_steps(n), 2 ** n - 1) for n in (4, 8, 12, 16)]
    return rows, sim


def quadratic_trim():
    """Stack Overflow 2016: \\s+$ over n spaces followed by a non-space.

    Each start position i scans n-i spaces before failing: total checks
    n + (n-1) + ... + 1 = n(n+1)/2. The postmortem printed 199,990,000, which is
    n(n-1)/2 (start positions that already fail on the first char excluded).
    Source: Stack Exchange status blog, "Outage Postmortem - July 20, 2016".
    """
    n = TRIM_N
    full = n * (n + 1) // 2
    so = n * (n - 1) // 2
    ns_per_check = {k: v * 1e6 / full for k, v in TRIM_MS.items()}
    py = ns_per_check["CPython 3.14.7 re"] * 1e-9
    # input length whose quadratic trim costs 10 ms / 100 ms / 1 s on CPython
    budget_n = {t: math.sqrt(2 * t / py) for t in (0.01, 0.1, 1.0)}
    # 81,750 chars = Express default max header size measured by Staicu & Pradel 2018
    express_hdr = 81_750
    express_s = express_hdr * (express_hdr + 1) / 2 * py
    return full, so, ns_per_check, budget_n, express_hdr, express_s


def worker_pool_pinning(workers=16, normal_rps=100.0, normal_s=0.020,
                        bad_rps=0.5, bad_s=30.0, timeout_s=0.1):
    """Little's law L = lambda * W for a fixed worker pool (all values illustrative).

    Busy workers: normal = 100 * 0.020 = 2; bad = 0.5 * 30 = 15 in steady state.
    Bad requests arrive every 1/bad_rps seconds and each holds one worker for
    bad_s, so before the first one finishes the k-th bad request (k = 1..) arrives
    at t = (k-1)/bad_rps. Normal traffic starts queueing when fewer than 2
    workers remain. A gateway/client timeout does not stop the regex already
    running in the worker; an in-engine match timeout does.
    Source: Little's law; Node.js "Don't Block the Event Loop" for the
    single-thread case (workers = 1).
    """
    normal_busy = normal_rps * normal_s
    bad_busy = bad_rps * bad_s
    rho = (normal_busy + bad_busy) / workers
    # bad requests in flight that leave fewer than normal_busy workers free
    k_starve = workers - math.ceil(normal_busy) + 1
    t_starve = (k_starve - 1) / bad_rps
    left = workers - bad_busy  # workers left for normal traffic in steady state
    normal_capacity = left / normal_s
    backlog_rate = normal_rps - normal_capacity
    crit_starve = (workers - normal_busy) / bad_s
    crit_full = workers / bad_s

    def t_full(rate):
        return (workers - 1) / rate

    full_times = {r: t_full(r) for r in (1.0, 1.5, 5.0)}
    capped_busy = bad_rps * timeout_s
    capped_busy_50 = 50.0 * timeout_s
    retries = 3
    retry_rps = bad_rps * retries
    node_blocked = normal_rps * bad_s  # one 30 s match on a single event loop
    # bad requests in flight at t = 0, 4, ..., 40 s (first bad request at t = 0)
    timeline = []
    for t in range(0, 41, 4):
        arrived = int(t * bad_rps) + 1
        finished = max(0, int((t - bad_s) * bad_rps) + 1) if t >= bad_s else 0
        bad = min(workers, arrived - finished)
        timeline.append((t, bad, workers - bad))
    return dict(normal_busy=normal_busy, bad_busy=bad_busy, rho=rho,
                k_starve=k_starve, t_starve=t_starve, left=left,
                normal_capacity=normal_capacity, backlog_rate=backlog_rate,
                crit_starve=crit_starve, crit_full=crit_full,
                full_times=full_times, capped_busy=capped_busy,
                capped_busy_50=capped_busy_50, retry_rps=retry_rps,
                retry_full=t_full(retry_rps), node_blocked=node_blocked,
                timeline=timeline)


def graphql_nodes():
    """GraphQL connection nodes: N(d, k) = sum_{i=1..d} k^i for a uniform tree.

    GitHub's documented examples: 50 + 50*10 = 550, and
    50 + 50*20 + 50*20*10 + 50*20 + 50*20*10 + 10 = 22,060; limit 500,000 nodes
    per call, first/last within 1-100.
    Source: GitHub Docs, "Rate limits and query limits for the GraphQL API".
    """
    gh1 = 50 + 50 * 10
    gh2 = 50 + 50 * 20 + 50 * 20 * 10 + 50 * 20 + 50 * 20 * 10 + 10

    def n(d, k):
        return sum(k ** i for i in range(1, d + 1))

    table = {(d, k): n(d, k) for k in (10, 100) for d in range(1, 7)}
    aliases = 50
    alias_total = aliases * n(2, 100)
    return gh1, gh2, table, aliases, alias_total


def billion_laughs():
    """XML entity expansion.

    Billion Laughs: lol0 = "lol" (3 bytes), lol_i = 10 x lol_(i-1), 9 levels:
    expansion = 3 * 10^9 bytes. Expat >= 2.4.0 aborts when the amplification
    (direct + indirect) / direct exceeds 100.0 once output passes the 8 MiB
    activation threshold. Quadratic blowup: one entity of E bytes referenced r
    times, input ~ E + 3r, output E * r (illustrative E, r).
    Sources: Python docs "XML Processing Modules"; libexpat API reference.
    """
    lines = ['<?xml version="1.0"?>', "<!DOCTYPE lolz [", ' <!ENTITY lol "lol">']
    prev = "lol"
    for i in range(1, 10):
        name = f"lol{i}"
        lines.append(f' <!ENTITY {name} "' + f"&{prev};" * 10 + '">')
        prev = name
    lines.append("]>")
    lines.append("<lolz>&lol9;</lolz>")
    doc = "\n".join(lines)
    payload = len(doc.encode())
    expanded = 3 * 10 ** 9
    ratio = expanded / payload
    expat_stop = 8 * MIB
    e_bytes, refs = 50_000, 50_000
    q_in = e_bytes + 3 * refs
    q_out = e_bytes * refs
    return payload, expanded, ratio, expat_stop, (e_bytes, refs, q_in, q_out)


def nesting_payload():
    """Bytes needed to reach a nesting depth with '[' * d + ']' * d: 2 bytes/level.

    Default limits: Jackson StreamReadConstraints DEFAULT_MAX_DEPTH = 1000;
    serde_json remaining_depth = 128; Go encoding/json maxNestingDepth = 10000.
    Local measurements: CPython 3.14.7 json.loads raised RecursionError (stack
    overflow guard) at 116,698 levels; Node.js 26.7.0 JSON.parse accepted 50,000,000.
    Sources: jackson-core StreamReadConstraints.java; serde_json de.rs;
    Go src/encoding/json/scanner.go.
    """
    limits = {
        "serde_json": 128,
        "Jackson 2.15+": 1000,
        "Go encoding/json": 10_000,
        "CPython 3.14.7 (measured)": 116_698,
        "Node.js 26.7.0 (measured, accepted)": 50_000_000,
    }
    return {k: (d, 2 * d) for k, d in limits.items()}


def measure():
    """Repeat the Python-side timings on this machine."""
    print(sys.version.split()[0])
    p = re.compile(r"^(a+)+$")
    for n in (18, 20, 22):
        s = "a" * n + "!"
        best = min(_timeit(p, s) for _ in range(3))
        print(f"^(a+)+$ n={n}: {best * 1e3:.1f} ms, {best / 2 ** n * 1e9:.2f} ns/path")
    q = re.compile(r"\s+$")
    s = " " * TRIM_N + "x"
    best = min(_timeit(q, s, search=True) for _ in range(3))
    print(rf"\s+$ n={TRIM_N}: {best * 1e3:.1f} ms")


def _timeit(p, s, search=False):
    t = time.perf_counter()
    (p.search if search else p.match)(s)
    return time.perf_counter() - t


def main():
    rows, sim = backtrack_paths()
    print("== backtrack_paths: ^(a+)+$ on 'a'*n+'!' ==")
    for n, paths, t in rows:
        cols = ", ".join(f"{k} {fmt_dur(v)}" for k, v in t.items())
        print(f"n={n}: 2^n = {paths:,} paths; {cols}")
    for n, steps, comp in sim:
        print(f"simulator n={n}: end-anchor tests {steps:,} = 2^n - 1 = {comp:,}")
    print(f"Go regexp: {GO_REGEXP}")

    full, so, nspc, budget_n, hdr, hdr_s = quadratic_trim()
    print("== quadratic_trim: \\s+$ on 20,000 spaces ==")
    print(f"n(n+1)/2 = {full:,}; postmortem n(n-1)/2 = {so:,}")
    for k, v in nspc.items():
        per = f" -> {v:.2f} ns/check" if v > 0.1 else " (linear engine)"
        print(f"{k}: {TRIM_MS[k]} ms{per}")
    print(f"SO original pattern on CPython: {TRIM_SO_PATTERN_PY_MS} ms")
    for t, n in budget_n.items():
        print(f"CPython length for {t * 1e3:.0f} ms: {n:,.0f} chars")
    print(f"{hdr:,} whitespace chars on CPython: {hdr_s:.1f} s")

    w = worker_pool_pinning()
    print("== worker_pool_pinning (16 workers, illustrative) ==")
    print(f"normal busy {w['normal_busy']:.0f}, bad busy {w['bad_busy']:.0f}, "
          f"rho {w['rho']:.4f}")
    print(f"normal starts queueing when bad #{w['k_starve']} arrives at t={w['t_starve']:.0f} s")
    print(f"steady state: {w['left']:.0f} worker left -> {w['normal_capacity']:.0f} req/s, "
          f"backlog grows {w['backlog_rate']:.0f} req/s")
    for secs in (1, 10, 60):
        q = w["backlog_rate"] * secs
        print(f"after {secs} s of overload: {q:,.0f} queued, new normal request waits "
              f"{q / w['normal_capacity']:.0f} s")
    print(f"critical bad rate: starve normal {w['crit_starve']:.3f} req/s, "
          f"pin all 16 {w['crit_full']:.3f} req/s")
    for r, t in w["full_times"].items():
        print(f"bad {r} req/s -> all 16 pinned at t={t:.0f} s")
    print(f"retries x3 -> {w['retry_rps']} req/s, all pinned at t={w['retry_full']:.0f} s")
    print(f"100 ms in-engine timeout: {w['capped_busy']:.2f} workers at 0.5 req/s, "
          f"{w['capped_busy_50']:.0f} workers at 50 req/s")
    print(f"single event loop, one 30 s match: {w['node_blocked']:,.0f} requests wait")
    print("t(s) / bad in flight / workers left: "
          + "; ".join(f"{t}/{b}/{f}" for t, b, f in w["timeline"]))

    gh1, gh2, table, aliases, alias_total = graphql_nodes()
    print("== graphql_nodes ==")
    print(f"GitHub examples: {gh1:,} and {gh2:,}; limit 500,000")
    for (d, k), v in sorted(table.items(), key=lambda x: (x[0][1], x[0][0])):
        flag = " > 500,000" if v > 500_000 else ""
        print(f"k={k} d={d}: {v:,}{flag}")
    print(f"{aliases} aliases x N(2,100) = {alias_total:,}")

    payload, expanded, ratio, stop, q = billion_laughs()
    print("== billion_laughs ==")
    print(f"payload {payload} bytes -> {expanded:,} bytes = {expanded / GIB:.2f} GiB, "
          f"ratio {ratio:,.0f}x")
    print(f"Expat activation threshold {stop // MIB} MiB, max amplification 100.0")
    print(f"{EXPAT_OLD[0]}: full expansion, {EXPAT_OLD[1]} s CPU, "
          f"max RSS {EXPAT_OLD[2] / MIB:.1f} MiB")
    print(f"{EXPAT_NEW[0]}: error after {EXPAT_NEW[1]} ms, {EXPAT_NEW[2]:,} chars delivered; "
          f"{EXPAT_OLD[1] * 1000 / EXPAT_NEW[1]:,.0f}x less CPU")
    e, r, qi, qo = q
    print(f"quadratic: E={e:,} B, r={r:,} -> input {qi:,} B ({qi / KIB:.0f} KiB), "
          f"output {qo:,} B ({qo / GIB:.2f} GiB), ratio {qo / qi:,.0f}x")

    print("== nesting_payload ('['*d + ']'*d) ==")
    for k, (d, b) in nesting_payload().items():
        print(f"{k}: depth {d:,} -> {b:,} bytes ({b / KIB:.1f} KiB)")


if __name__ == "__main__":
    if "--measure" in sys.argv:
        measure()
    else:
        main()
