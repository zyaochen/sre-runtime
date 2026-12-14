"""RT-09 worked examples: HTTP/1.1 pool sizing, L4 imbalance with HTTP/2 long-lived
connections, HTTP/2 flow-control throughput caps, TCP head-of-line stalls, and the
gRPC keepalive ping-strike / GOAWAY oscillation model.

Standard library only.
Units: KiB = 1024 bytes, MiB = 1024 KiB; network rates in Mbit/s = 10^6 bit/s
(decimal, as link speeds are quoted); time in ms / s / min; load in req/s;
connection counts are plain integers. All averages are means unless a percentile
is named. Every parameter tagged "illustrative" is an assumption for the worked
example, not a measured value.
"""

import math

KIB = 1024
MIB = 1024 * 1024


# ---------------------------------------------------------------------------
# Chapter 1: HTTP/1.1 pool sizing (Little's law) and TIME_WAIT churn
# ---------------------------------------------------------------------------

def little_pool(rate=2000.0, latency_ms=50.0, slow_latency_ms=500.0):
    """Example 1a: connections an HTTP/1.1 client needs to one host.

    Formula (Little's law): in-flight requests L = lambda * W. HTTP/1.1 carries one
    request at a time per connection (RFC 9113 sec. 1 notes HTTP/1.1 clients use
    multiple connections for concurrency), so busy connections = L.
    rate / latency are illustrative.
    """
    normal = rate * latency_ms / 1000.0
    slow = rate * slow_latency_ms / 1000.0
    return {"normal": normal, "slow": slow, "ratio": slow / normal}


def time_wait_churn(rate=2000.0, concurrency=100.0, idle_cap=2,
                    port_lo=32768, port_hi=60999, tw_s=60.0):
    """Example 1b: Go net/http with the default MaxIdleConnsPerHost = 2.

    Upper-bound model (inference): when concurrency C >> idle cap K, a connection
    returned to a full idle pool is closed by the client, so roughly a fraction
    (1 - K/C) of requests dial a new connection.
        new_conn_rate ~= rate * (1 - K/C)
        TIME_WAIT sockets ~= new_conn_rate * TCP_TIMEWAIT_LEN (60 s)
        max new conns/s to one (dst ip, dst port) = ephemeral ports / 60 s
    Sources: DefaultMaxIdleConnsPerHost = 2 (pkg.go.dev/net/http);
    TCP_TIMEWAIT_LEN = 60*HZ (include/net/tcp.h); ip_local_port_range default
    32768..60999 (Linux ip-sysctl docs). rate / concurrency are illustrative.
    """
    ports = port_hi - port_lo + 1
    new_rate = rate * (1 - idle_cap / concurrency)
    tw = new_rate * tw_s
    max_rate = ports / tw_s
    return {"ports": ports, "new_rate": new_rate, "time_wait": tw,
            "max_rate": max_rate, "over": tw / ports}


def server_fd_fanin(client_pods=200, per_pod_normal=100.0, per_pod_slow=1000.0, backends=10):
    """Example 1c: pool too large on the client side becomes fd pressure on the server.

    conns_per_backend = client_pods * per_pod_conns / backends.
    per_pod values come from little_pool() (100 busy conns normally, 1000 when the
    upstream slows to 500 ms and the pool has no MaxConnsPerHost cap). Pod and
    backend counts are illustrative.
    """
    normal = client_pods * per_pod_normal / backends
    slow = client_pods * per_pod_slow / backends
    return {"normal": normal, "slow": slow}


# ---------------------------------------------------------------------------
# Chapter 2: L4 load balancing with HTTP/2 long-lived connections
# ---------------------------------------------------------------------------

def _reconnected_fraction(t_min, age_min, jitter=0.10, steps=2000):
    """E[min(t/A, 1)] with A ~ Uniform[age*(1-j), age*(1+j)].

    At the scale-out moment each connection's remaining life is uniform on [0, A]
    (connections were opened at spread-out times and all live A minutes), so the
    fraction that has hit MAX_CONNECTION_AGE and reconnected by time t is min(t/A, 1).
    Jitter +/-10% per gRFC A9 and grpc-go http2_server.go getJitter.
    """
    lo, hi = age_min * (1 - jitter), age_min * (1 + jitter)
    acc = 0.0
    for i in range(steps):
        a = lo + (hi - lo) * (i + 0.5) / steps
        acc += min(t_min / a, 1.0)
    return acc / steps


def l4_rebalance(old=10, new=10, rate_before=20000.0, growth=0.20, cap=2500.0,
                 age_min=5.0, minutes=(0, 1, 2, 3, 4, 5, 6)):
    """Example 2a: scale 10 -> 20 instances behind an L4 LB, HTTP/2 long-lived conns.

    All connections sit on the 10 old instances at t = 0. Traffic grows 20 % and is
    carried by the existing connections. A reconnect lands on an old instance with
    probability old/(old+new) = 1/2 (random or round-robin L4 pick).
        no max_connection_age: old per-instance = rate/old, new = 0 (until clients restart)
        with age A: f(t) = E[min(t/A,1)]; old share = 1 - f*new/(old+new)
            per-old = rate*old_share/old ; per-new = rate*(1-old_share)/new
    Sources: L4 LBs balance connections not RPCs (gRFC A9); MAX_CONNECTION_AGE jitter
    +/-10% (gRFC A9). rate / growth / cap / age are illustrative.
    """
    rate = rate_before * (1 + growth)
    rows = []
    for t in minutes:
        f = _reconnected_fraction(t, age_min)
        old_share = 1 - f * new / (old + new)
        per_old = rate * old_share / old
        per_new = rate * (1 - old_share) / new
        rows.append({"t": t, "f": f, "per_old": per_old, "per_new": per_new,
                     "util_old": per_old / cap * 100, "util_new": per_new / cap * 100})
    return {"rate": rate, "before_per": rate_before / old, "before_util": rate_before / old / cap * 100,
            "no_age_old": rate / old, "no_age_util": rate / old / cap * 100, "rows": rows}


def binom_spread(conns, backends=20):
    """Example 2b: even with reconnects, few connections cannot spread evenly.

    Connections per backend X ~ Binomial(conns, 1/backends).
        CV = sqrt((1-p)/(n p)) ; P(max <= k) ~= P(X <= k)^backends (independence approx.)
        E[max] = sum_k P(max > k).
    """
    p = 1.0 / backends
    mean = conns * p
    cv = math.sqrt((1 - p) / (conns * p))
    pmf = [math.comb(conns, k) * p ** k * (1 - p) ** (conns - k) for k in range(conns + 1)]
    cdf, s = [], 0.0
    for v in pmf:
        s += v
        cdf.append(min(s, 1.0))
    e_max = sum(1 - cdf[k] ** backends for k in range(conns + 1))
    return {"conns": conns, "mean": mean, "cv_pct": cv * 100, "e_max": e_max,
            "max_over_mean": e_max / mean}


def goaway_chance(p=0.001, rpc_per_conn=20.0):
    """Example 2c: kube-apiserver --goaway-chance.

    Each request closes the connection with probability p (doc: .001 recommended start,
    max .02). Mean requests per connection = 1/p; mean life = 1/(p * rate).
    rpc_per_conn is illustrative.
    """
    return {"reqs": 1 / p, "life_s": 1 / (p * rpc_per_conn),
            "life_s_max": 1 / (0.02 * rpc_per_conn)}


def reconnect_cost(conns=1000, age_s=300.0):
    """Example 2d: handshake rate added by MAX_CONNECTION_AGE = conns / age."""
    return {"per_s": conns / age_s}


# ---------------------------------------------------------------------------
# Chapter 3: HTTP/2 flow control and TCP head-of-line blocking
# ---------------------------------------------------------------------------

def window_cap(window=65535, rtts_ms=(1, 10, 40, 100, 200)):
    """Example 3a: one stream can have at most `window` bytes unacknowledged per RTT.

    throughput <= window / RTT  (RFC 9113 sec. 5.2.3: receive throughput limited by
    flow control when window < BDP). Default SETTINGS_INITIAL_WINDOW_SIZE = 65,535
    octets (RFC 9113 sec. 6.5.2). Output in Mbit/s (10^6 bit/s).
    """
    return [{"rtt": r, "mbps": window * 8 / (r / 1000.0) / 1e6} for r in rtts_ms]


def bdp(bw_mbps, rtt_ms):
    """BDP bytes = bandwidth (bit/s) * RTT (s) / 8."""
    return bw_mbps * 1e6 * rtt_ms / 1000.0 / 8


def bdp_examples():
    """Example 3b: BDP vs window.

    - 1 Gbit/s x 40 ms and 10 Gbit/s x 100 ms (illustrative links).
    - Cloudflare 2020 test link: 200 Mbit/s, 40 ms RTT, 128 KB request body buffer
      (blog.cloudflare.com/delivering-http-2-upload-speed-improvements).
    - grpc-go BDP estimator caps the window at bdpLimit = (1<<20)*16 = 16 MiB
      (internal/transport/bdp_estimator.go): cap throughput = 16 MiB / RTT.
    """
    b1 = bdp(1000, 40)
    b2 = bdp(10000, 100)
    cf = bdp(200, 40)
    cap16 = 16 * MIB * 8 / 0.1 / 1e6
    win_need_1g = b1 / 65535
    return {"b1_mb": b1 / 1e6, "b1_mib": b1 / MIB, "x_default": win_need_1g,
            "b2_mib": b2 / MIB, "cf_bytes": cf, "cf_kib": cf / KIB, "cf_ratio": cf / (128 * KIB),
            "cap16_mbps_100ms": cap16}


def conn_window_share(conn_window=65535, streams=10, rtt_ms=10.0):
    """Example 3c: grpc-go static window -> connection window also 64 KB, shared.

    WithStaticStreamWindowSize: "falling back to a default static connection-level
    window of 64KB" (grpc-go dialoptions.go). All streams together <= conn_window/RTT.
    """
    total = conn_window * 8 / (rtt_ms / 1000.0) / 1e6
    return {"total_mbps": total, "per_stream_mbps": total / streams}


def hol_stall(p=0.01, streams=100, pkts=10):
    """Example 3d: probability that a stream sees at least one loss-induced stall.

    Own packets only (one stream per connection, or QUIC per RFC 9000 sec. 2.2 where
    only streams with data in the lost packet wait):  1 - (1-p)^k
    One TCP connection shared by N fully interleaved concurrent streams (inference:
    a lost segment holds back all bytes behind it, RFC 9113 sec. 1 says TCP HoL is not
    addressed): 1 - (1-p)^(N*k); expected losses during the stream = N*k*p.
    p / N / k are illustrative.
    """
    own = 1 - (1 - p) ** pkts
    shared = 1 - (1 - p) ** (streams * pkts)
    return {"own_pct": own * 100, "shared_pct": shared * 100,
            "own_events": pkts * p, "shared_events": streams * pkts * p}


# ---------------------------------------------------------------------------
# Chapter 4: gRPC keepalive enforcement -> GOAWAY(ENHANCE_YOUR_CALM) oscillation
# ---------------------------------------------------------------------------

def strike_sim(ping_every_s, server_write_every_s=None, min_time_s=300.0,
               max_strikes=2, horizon_s=7200.0):
    """Simulate grpc-go server ping enforcement for one connection.

    Rules (grpc-go internal/transport/http2_server.go handlePing, defaults.go):
      - server data/header write sets resetPingStrikes; the next ping then resets
        strikes to 0 and is not checked;
      - otherwise a ping arriving < MinTime after the previous ping adds a strike
        (MinTime default 5 min; with no active stream and PermitWithoutStream=false
        the bar is 2 h, so any ping interval < 2 h strikes);
      - strikes > maxPingStrikes (2) -> GOAWAY ENHANCE_YOUR_CALM "too_many_pings"
        and close the connection.
    Client (grpc-go http2_client.go keepalive): pings after `Time` with no reads;
    a server write or a ping ACK counts as a read, so with a silent server the client
    pings every Time. RTT ignored. Server writes happen every W seconds (None = silent).
    Returns time of GOAWAY in seconds since the last server write, or None.
    """
    t, last_read, last_ping = 0.0, 0.0, None
    reset_flag, strikes = True, 0  # t=0 is a server write
    next_write = server_write_every_s
    while t < horizon_s:
        next_ping = last_read + ping_every_s
        if next_write is not None and next_write <= next_ping:
            t = next_write
            last_read, reset_flag = t, True
            next_write += server_write_every_s
            continue
        t = next_ping
        if reset_flag:
            reset_flag, strikes = False, 0
        elif last_ping is not None and last_ping + min_time_s > t:
            strikes += 1
        last_ping, last_read = t, t
        if strikes > max_strikes:
            since_write = t if server_write_every_s is None else t % server_write_every_s
            return since_write
    return None


def keepalive_oscillation(t_cfg=10.0, clients=1000):
    """Example 4: misconfigured client keepalive vs server enforcement.

    grpc-go: client Time below 10 s is raised to 10 s (A8, dialoptions.go). After a
    too_many_pings GOAWAY the channel uses 2 x the *configured* Time for new
    connections (clientconn.go adjustParams: v := 2 * dopts...Time), i.e. one
    doubling, not compounding. Silent server -> GOAWAY every 4 x Time.
    clients is illustrative.
    """
    first = strike_sim(t_cfg)
    doubled = strike_sim(2 * t_cfg)
    per_hour = 3600.0 / doubled
    fleet = clients * per_hour / 3600.0
    return {"first": first, "doubled": doubled, "per_hour": per_hour, "fleet_per_s": fleet,
            "t60": strike_sim(60.0), "t60_w": strike_sim(60.0, server_write_every_s=600.0),
            "w60_t10": strike_sim(10.0, server_write_every_s=60.0),
            "w60_t20": strike_sim(20.0, server_write_every_s=60.0),
            "t300": strike_sim(300.0)}


def a8_phone_example(phones=1_000_000, every_s=10.0):
    """gRFC A8: 1 million phones pinging every 10 s = 100 thousand QPS for no work."""
    return {"qps": phones / every_s}


if __name__ == "__main__":
    lp = little_pool()
    print("[1a] Little: 2000 req/s x 50 ms -> %.0f conns; x 500 ms -> %.0f conns (%.0fx)"
          % (lp["normal"], lp["slow"], lp["ratio"]))
    tw = time_wait_churn()
    print("[1b] ports %d; new conns %.0f/s; TIME_WAIT %.0f (%.2fx ports); max %.1f new conns/s per dst"
          % (tw["ports"], tw["new_rate"], tw["time_wait"], tw["over"], tw["max_rate"]))
    fd = server_fd_fanin()
    print("[1c] 200 pods -> per backend %.0f conns normal, %.0f slow" % (fd["normal"], fd["slow"]))

    lb = l4_rebalance()
    print("[2a] rate %.0f req/s; before %.0f req/s per inst (%.0f%%); no age: old %.0f (%.0f%%), new 0"
          % (lb["rate"], lb["before_per"], lb["before_util"], lb["no_age_old"], lb["no_age_util"]))
    for r in lb["rows"]:
        print("     t=%d min: reconnected %.1f%%, old %.0f req/s (%.1f%%), new %.0f req/s (%.1f%%)"
              % (r["t"], r["f"] * 100, r["per_old"], r["util_old"], r["per_new"], r["util_new"]))
    for n in (1000, 100, 40):
        b = binom_spread(n)
        print("[2b] %d conns / 20: mean %.0f, CV %.1f%%, E[max] %.1f (%.2fx mean)"
              % (n, b["mean"], b["cv_pct"], b["e_max"], b["max_over_mean"]))
    g = goaway_chance()
    print("[2c] goaway-chance .001: %.0f reqs/conn, life %.0f s at 20 rpc/s; at .02 life %.1f s"
          % (g["reqs"], g["life_s"], g["life_s_max"]))
    print("[2d] 1000 conns / 300 s = %.2f handshakes/s" % reconnect_cost()["per_s"])

    for r in window_cap():
        print("[3a] window 65535 B, RTT %d ms -> %.1f Mbit/s" % (r["rtt"], r["mbps"]))
    b = bdp_examples()
    print("[3b] 1 Gbit/s x 40 ms BDP %.1f MB = %.2f MiB (%.0fx 65535); 10 Gbit/s x 100 ms %.1f MiB"
          % (b["b1_mb"], b["b1_mib"], b["x_default"], b["b2_mib"]))
    print("[3b] Cloudflare 200 Mbit/s x 40 ms = %.0f B = %.1f KiB = %.1fx 128 KiB; 16 MiB @100 ms -> %.1f Mbit/s"
          % (b["cf_bytes"], b["cf_kib"], b["cf_ratio"], b["cap16_mbps_100ms"]))
    c = conn_window_share()
    print("[3c] conn window 64 KB @10 ms: total %.1f Mbit/s, 10 streams -> %.2f Mbit/s each"
          % (c["total_mbps"], c["per_stream_mbps"]))
    h = hol_stall()
    print("[3d] p=1%%, 10 pkts: own %.2f%% (%.1f events); shared 100 streams %.3f%% (%.0f events)"
          % (h["own_pct"], h["own_events"], h["shared_pct"], h["shared_events"]))

    k = keepalive_oscillation()
    print("[4] T=10 s silent server: GOAWAY at %.0f s; doubled T=20 s: every %.0f s -> %.0f/h; 1000 clients %.1f conns/s"
          % (k["first"], k["doubled"], k["per_hour"], k["fleet_per_s"]))
    print("[4] T=60 s silent: GOAWAY at %.0f s; T=60 s with write every 600 s: at %s s after write"
          % (k["t60"], k["t60_w"]))
    print("[4] W=60 s: T=10 s -> %s; T=20 s -> %s; T=300 s silent -> %s"
          % (k["w60_t10"], k["w60_t20"], k["t300"]))
    print("[4] A8: 1e6 phones / 10 s = %.0f QPS" % a8_phone_example()["qps"])
