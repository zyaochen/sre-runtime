"""RT-11 worked examples: JSON decode heap amplification against a container limit,
compression break-even bandwidth (gzip/zlib level 1 vs 6 vs zstd level 1), the
small-payload threshold below which compressing is slower, decompression-bomb
memory arithmetic, and per-stream compression context memory.

Standard library only.
Units: memory in MiB / GiB (1 MiB = 1024 * 1024 bytes). Codec and link throughput
in MB/s = 10^6 bytes/s (decimal, the unit used by lzbench and the zstd README);
1 Gbit/s = 125 MB/s. Small payloads in bytes, times in microseconds (us) or ms.
"Heap" means the language runtime heap (Python tracemalloc, Go runtime.MemStats,
V8 heapUsed), not process RSS. All timings are minimums of repeated runs, not
percentiles. Every parameter tagged "illustrative" is an assumption for the worked
example; parameters tagged "measured locally" come from `python3 calc/11.py
--measure` and the Go / Node snippets in the chapter (Apple M4 Pro, macOS).

Run `python3 calc/11.py` to print every number used in the chapter and figures.
Run `python3 calc/11.py --measure` to regenerate the synthetic JSON and repeat the
Python-side measurements on your own machine (results will differ).
"""

import json
import sys

KIB = 1024
MIB = 1024 * 1024
MB = 1_000_000

# Measured locally on a synthetic 10.00 MiB JSON array of 86,792 small records
# (int, two strings, float, bool, list of 1-3 short strings). k = extra heap per
# byte of input, the raw request body itself excluded.
MEASURED_K = [
    # (label, k, kind)
    ("Python 3.9.6 json.loads", 7.2, "peak"),      # tracemalloc peak 71.7 MiB
    ("Go 1.26.1 Unmarshal any", 4.9, "live"),      # live after GC 48.9 MiB (alloc 5.6x)
    ("Go 1.26.1 Unmarshal struct", 1.4, "live"),   # live after GC 13.9 MiB (alloc 4.1x)
    ("Node 26.7.0 JSON.parse", 1.9, "live"),       # heapUsed delta 19.2 MiB
]

# lzbench 2.4 README, silesia.tar, AMD EPYC 9555P single thread.
# (codec, compress MB/s, decompress MB/s, compressed size as % of original)
LZBENCH = [
    ("zlib 1.3.2 -1", 89.0, 297.0, 36.45),
    ("zlib 1.3.2 -6", 26.8, 314.0, 32.19),
    ("zstd 1.5.7 -1", 411.0, 1351.0, 34.53),
]

# Measured locally: gzip framing (zlib wbits=31) level 1 on slices of the synthetic
# JSON, Python 3.9.6 + zlib 1.2.12, min of 7 x 2000 runs.
# (input bytes, gzip bytes, compress us, decompress us)
SMALL = [
    (107, 108, 3.8, 1.2),
    (348, 165, 4.5, 1.4),
    (574, 199, 5.1, 1.5),
    (1048, 267, 5.5, 1.6),
    (2107, 392, 6.4, 1.9),
    (4109, 623, 7.9, 2.4),
    (16420, 2095, 16.8, 6.3),
    (65545, 7966, 71.5, 18.4),
]


# ---------------------------------------------------------------------------
# Chapter 1: the per-request heap budget
# ---------------------------------------------------------------------------

def json_heap_budget(size_mib=10.0, concurrency=50, limit_mib=4096.0, base_mib=512.0,
                     gogc=100):
    """Example 1: N concurrent S-MiB JSON bodies decoded into object trees.

    Budget formula used throughout the chapter:
        F      = S * (1 + k)                      per-request heap (body + tree)
        M_peak = g * (M_base + N * F)  <=  L
        N_max  = floor((L / g - M_base) / F)
    k is measured locally (MEASURED_K). g = 1 for the Python tracemalloc peak and for
    Node (no pacing factor modelled); for Go g = 1 + GOGC/100 because the heap target is
    Live + (Live + GC roots) * GOGC / 100 (Go GC guide; GC roots ignored here).
    S, N, L = 4096 MiB (4 GiB) and M_base = 512 MiB are illustrative.
    """
    rows = []
    for label, k, kind in MEASURED_K:
        g = 1 + gogc / 100 if label.startswith("Go") else 1.0
        per_req = size_mib * (1 + k)
        need = g * (base_mib + concurrency * per_req)
        n_max = int((limit_mib / g - base_mib) // per_req)
        rows.append({"label": label, "k": k, "kind": kind, "g": g, "per_req": per_req,
                     "inflight": concurrency * per_req, "need": need,
                     "over": need - limit_mib, "n_max": n_max})
    return rows


def k8s_streaming_list(lists=10, gb_each=1.0, mem_before=(70.0, 80.0), mem_after=3.0):
    """Example 1b: Kubernetes v1.33 streaming LIST benchmark, as a k-style multiple.

    Source: Kubernetes blog 2025-05-09: 10 concurrent LIST requests each returning 1GB,
    memory 70-80GB before, 3GB after ("20x improvement"). Multiple = memory / data.
    """
    data = lists * gb_each
    return {"data": data, "lo": mem_before[0] / data, "hi": mem_before[1] / data,
            "after": mem_after / data}


# ---------------------------------------------------------------------------
# Chapter 3: compression break-even
# ---------------------------------------------------------------------------

def compress_crossover(payload_mb=10.0, link_gbps=(1.0, 10.0)):
    """Example 2: serial compress -> send -> decompress against sending raw.

        r      = 100 / ratio_percent                (lzbench column = compressed %)
        T_raw  = S / B
        T_comp = S / C_c + S / (r * B) + S / C_d
        compression pays iff (1 - 1/r) / B > 1/C_c + 1/C_d
        B*     = (1 - 1/r) / (1/C_c + 1/C_d)        break-even link rate
    C_c, C_d, ratio: lzbench 2.4 README (silesia.tar, EPYC 9555P, one thread).
    payload size S is illustrative. Serial model: no overlap of the three stages and
    one core each side; overlapping stages lowers T_comp to about max(...) of the terms.
    """
    out = {"rows": [], "raw_ms": {}}
    for gbps in link_gbps:
        b = gbps * 1000 / 8  # MB/s
        out["raw_ms"][gbps] = payload_mb / b * 1000
    for codec, cc, cd, pct in LZBENCH:
        r = 100 / pct
        bstar = (1 - 1 / r) / (1 / cc + 1 / cd)
        row = {"codec": codec, "r": r, "cc": cc, "cd": cd, "bstar_mbs": bstar,
               "bstar_mbit": bstar * 8, "t": {}}
        for gbps in link_gbps:
            b = gbps * 1000 / 8
            tc = payload_mb / cc * 1000
            tx = payload_mb / (r * b) * 1000
            td = payload_mb / cd * 1000
            row["t"][gbps] = {"c": tc, "x": tx, "d": td, "total": tc + tx + td,
                              "overlap": max(tc, tx, td)}
        out["rows"].append(row)
    return out


def small_payload_threshold(link_gbps=(1.0, 10.0)):
    """Example 2b: when does gzip level 1 save more wire time than it costs in CPU?

        saving_us = (S - S_gz) / B_bytes_per_us     B = 125 bytes/us at 1 Gbit/s
        cost_us   = t_compress + t_decompress
        net_us    = saving_us - cost_us              > 0 means compression pays
    Local break-even rate from the largest row (per-byte model, fixed cost ignored):
        B*_local = (1 - S_gz/S) / ((t_c + t_d) / S)
    Sizes, gzip sizes and timings are measured locally (SMALL). The gzip header and
    trailer are 10 + 8 = 18 bytes (RFC 1952).
    """
    rows = []
    for s, gz, tc, td in SMALL:
        row = {"s": s, "gz": gz, "ratio": s / gz, "cost": tc + td, "net": {}}
        for gbps in link_gbps:
            bpus = gbps * 1000 / 8  # bytes per microsecond
            row["net"][gbps] = (s - gz) / bpus - (tc + td)
        rows.append(row)
    s, gz, tc, td = SMALL[-1]
    per_byte_ns = (tc + td) * 1000 / s
    bstar = (1 - gz / s) / (per_byte_ns * 1e-9) / MB  # MB/s
    return {"rows": rows, "per_byte_ns": per_byte_ns, "bstar_mbs": bstar,
            "bstar_mbit": bstar * 8, "framing": 10 + 8}


def deflate_context_memory(window_bits=15, mem_level=8, streams=10_000):
    """Example 2c: per-stream deflate state if every connection keeps a compressor.

        deflate bytes = (1 << (windowBits + 2)) + (1 << (memLevel + 9))   (zconf.h)
        inflate window = 1 << windowBits (32K at the default windowBits=15)
    The stream count is illustrative ("plus a few kilobytes" of small objects ignored).
    """
    per = (1 << (window_bits + 2)) + (1 << (mem_level + 9))
    return {"per_kib": per / KIB, "inflate_kib": (1 << window_bits) / KIB,
            "streams": streams, "total_mib": per * streams / MIB}


# ---------------------------------------------------------------------------
# Chapter 4: decompression bombs
# ---------------------------------------------------------------------------

def bomb_budget(wire_mib=1.0, ratio=1000.0, limit_mib=4096.0, base_mib=512.0,
                cap_mib=4.0, zeros_gib=1, gzip9_bytes=1_043_656, zstd19_bytes=33_006):
    """Example 3: a body capped at 1 MiB on the wire, decompressed with no output cap.

        decoded = wire * ratio
        requests to fill the headroom = ceil((L - M_base) / decoded)
        with a post-decompression cap C: decoded <= C, so N_max = floor((L - M_base) / C)
    DEFLATE cannot exceed 1032:1 (Fifield, WOOT 2019); measured locally, 1 GiB of zeros
    -> gzip -9 1,043,656 bytes and zstd -19 33,006 bytes. wire size, ratio, L, M_base
    are illustrative; cap C = 4 MiB is the gRPC default receive limit.
    """
    decoded = wire_mib * ratio
    headroom = limit_mib - base_mib
    n_fill = -(-headroom // decoded)
    zeros = zeros_gib * 1024 ** 3
    r_gz = zeros / gzip9_bytes
    r_zst = zeros / zstd19_bytes
    return {"decoded_mib": decoded, "decoded_gib": decoded / 1024, "headroom": headroom,
            "n_fill": int(n_fill), "cap_nmax": int(headroom // cap_mib),
            "r_gzip9": r_gz, "r_zstd19": r_zst,
            "zstd_1mib_gib": wire_mib * r_zst / 1024,
            "gzip_1mib_mib": wire_mib * r_gz}


def isize_wrap(true_gib=5):
    """RFC 1952: ISIZE holds the uncompressed size modulo 2^32 -> 5 GiB reads as 1 GiB."""
    true = true_gib * 1024 ** 3
    return {"isize_gib": (true % 2 ** 32) / 1024 ** 3}


# ---------------------------------------------------------------------------
# Local measurement (optional)
# ---------------------------------------------------------------------------

def synthetic_json(target):
    """Synthetic JSON array of small records, about `target` bytes."""
    items, size, i = [], 2, 0
    while size < target:
        o = {"id": 100000 + i, "name": f"user-{i:06d}", "email": f"user{i}@example.com",
             "score": round((i * 37 % 1000) / 7, 3), "active": i % 3 == 0,
             "tags": ["alpha", "beta", "gamma"][: 1 + i % 3]}
        s = json.dumps(o, separators=(",", ":"))
        items.append(s)
        size += len(s) + 1
        i += 1
    return "[" + ",".join(items) + "]"


def measure():
    """Repeat the Python-side measurements (heap multiple, small-payload gzip)."""
    import timeit
    import tracemalloc
    import zlib

    raw = synthetic_json(10 * MIB).encode()
    tracemalloc.start()
    obj = json.loads(raw)
    cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(f"python {sys.version.split()[0]} json.loads: input {len(raw) / MIB:.2f} MiB, "
          f"records {len(obj)}, retained {cur / len(raw):.1f}x, peak {peak / len(raw):.1f}x")
    for n in (100, 256, 512, 1024, 2048, 4096, 16384, 65536):
        d = synthetic_json(n).encode()
        c = zlib.compressobj(1, zlib.DEFLATED, 31)
        gz = c.compress(d) + c.flush()

        def comp():
            o = zlib.compressobj(1, zlib.DEFLATED, 31)
            o.compress(d)
            o.flush()

        tc = min(timeit.repeat(comp, number=2000, repeat=7)) / 2000
        td = min(timeit.repeat(lambda: zlib.decompress(gz, 31), number=2000, repeat=7)) / 2000
        print(f"{len(d):6d} B -> gzip {len(gz):5d} B  compress {tc * 1e6:5.1f} us  "
              f"decompress {td * 1e6:5.1f} us")


# ---------------------------------------------------------------------------

def main():
    print("== Example 1: JSON heap budget (S=10 MiB, N=50, L=4096 MiB, M_base=512 MiB)")
    for r in json_heap_budget():
        print(f"  {r['label']:28s} k={r['k']:.1f} ({r['kind']}) g={r['g']:.0f} "
              f"F={r['per_req']:.0f} MiB  N*F={r['inflight']:.0f} MiB  "
              f"need={r['need']:.0f} MiB  over={r['over']:+.0f} MiB  N_max={r['n_max']}")
    k = k8s_streaming_list()
    print(f"  k8s LIST: {k['data']:.0f} GB data, memory {k['lo']:.0f}-{k['hi']:.0f}x data "
          f"before, {k['after']:.1f}x after")

    print("== Example 2: compression break-even, 10 MB payload, serial model")
    cc = compress_crossover()
    for g, t in cc["raw_ms"].items():
        print(f"  raw @ {g:.0f} Gbit/s: {t:.1f} ms")
    for r in cc["rows"]:
        t1 = r["t"][1.0]
        t10 = r["t"][10.0]
        print(f"  {r['codec']:14s} r={r['r']:.2f} B*={r['bstar_mbs']:.1f} MB/s "
              f"= {r['bstar_mbit']:.0f} Mbit/s | 1G: c={t1['c']:.1f} x={t1['x']:.1f} "
              f"d={t1['d']:.1f} total={t1['total']:.1f} overlap={t1['overlap']:.1f} ms"
              f" | 10G total={t10['total']:.1f} ms")

    print("== Example 2b: small payloads, gzip level 1 (measured locally)")
    sp = small_payload_threshold()
    for r in sp["rows"]:
        print(f"  {r['s']:6d} B -> {r['gz']:5d} B ratio {r['ratio']:.2f} cost {r['cost']:.1f} us"
              f"  net@1G {r['net'][1.0]:+.1f} us  net@10G {r['net'][10.0]:+.1f} us")
    print(f"  per-byte cost {sp['per_byte_ns']:.2f} ns/B, local B* = {sp['bstar_mbs']:.0f} MB/s"
          f" = {sp['bstar_mbit']:.0f} Mbit/s; gzip framing {sp['framing']} B")
    dc = deflate_context_memory()
    print(f"  deflate state {dc['per_kib']:.0f} KiB/stream, inflate window "
          f"{dc['inflate_kib']:.0f} KiB; {dc['streams']} streams = {dc['total_mib']:.0f} MiB")

    print("== Example 3: decompression bomb (1 MiB on the wire, 1000:1)")
    b = bomb_budget()
    print(f"  decoded {b['decoded_mib']:.0f} MiB = {b['decoded_gib']:.2f} GiB; headroom "
          f"{b['headroom']:.0f} MiB filled by {b['n_fill']} requests; with 4 MiB cap N_max "
          f"= {b['cap_nmax']}")
    print(f"  1 GiB zeros: gzip -9 ratio {b['r_gzip9']:.1f}:1, zstd -19 ratio "
          f"{b['r_zstd19']:.0f}:1; 1 MiB zstd bomb -> {b['zstd_1mib_gib']:.1f} GiB, "
          f"1 MiB gzip bomb -> {b['gzip_1mib_mib']:.0f} MiB")
    print(f"  ISIZE of a 5 GiB stream reads as {isize_wrap()['isize_gib']:.0f} GiB")


if __name__ == "__main__":
    if "--measure" in sys.argv:
        measure()
    else:
        main()
