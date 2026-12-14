"""RT-10 worked examples: client DNS caching, TLS reuse and connection lifetime.

Standard library only. Units: time in s or ms (named in every key), rates in
req/s, lookups/s (one application-level name resolution) and queries/s or
packets/s (one DNS question on the wire; A and AAAA count as two). CPU in
cores. Probabilities are means of the stated model. Every parameter tagged
"illustrative" is an assumption for the worked example, not a measured value.
"""

import math


def follow_window(coredns_cache_s=30.0, scenarios=None):
    """Example 0 (chapter 1): how long traffic can keep hitting a removed IP.

    Budget formula of the chapter:
      T_follow = T_server_cache + T_app_cache + T_conn
    T_server_cache: staleness added by the cluster DNS cache. The default
      Kubernetes Corefile has `cache 30` and kubernetes `ttl 30`
      (kubernetes.io, Customizing DNS Service), so an answer is at most 30 s old.
    T_app_cache: in-process cache. JDK 21 default without a security manager is
      DEFAULT_POSITIVE = 30 s (InetAddressCachePolicy.java); AWS SDK guide
      recommends 5 s; the pure Go resolver keeps no result cache (reading of
      net/dnsclient_unix.go, inference).
    T_conn: lifetime of a busy pooled connection. Idle timeouts never fire on a
      busy connection, so without a max-age the window is unbounded.
    Max-age values (300 s, 60 s) are illustrative.
    """
    if scenarios is None:
        scenarios = [
            ("JVM 30 s, no max-age", 30.0, None),
            ("JVM 30 s, max-age 300 s", 30.0, 300.0),
            ("JVM 5 s, max-age 300 s", 5.0, 300.0),
            ("Go pure, max-age 300 s", 0.0, 300.0),
            ("JVM 5 s, max-age 60 s", 5.0, 60.0),
        ]
    out = []
    for name, app_s, conn_s in scenarios:
        dns_s = coredns_cache_s + app_s
        total = None if conn_s is None else dns_s + conn_s
        out.append({"name": name, "dns_s": dns_s, "conn_s": conn_s, "total_s": total})
    return out


def ndots_queries(dots, ndots=5, n_search=3, families=2, hit="bare"):
    """Queries on the wire for one lookup under resolv.conf search rules.

    Order (glibc resolv.conf(5); Go nameList in net/dnsclient_unix.go):
      dots >= ndots -> bare name first, then search suffixes
      dots <  ndots -> every search suffix first, then the bare name
    Lookup stops at the first name that answers. A and AAAA are sent for every
    name tried (families = 2). hit = "bare" (external name, every suffixed
    candidate returns NXDOMAIN) or an int k (k-th search suffix answers).
    A trailing dot (rooted name) is modelled as dots = None: bare name only.
    """
    if dots is None:
        names = 1
    elif dots >= ndots:
        names = 1 if hit == "bare" else 1 + hit
    else:
        names = n_search + 1 if hit == "bare" else hit
    return names * families


def ndots_amplification(pods=200, lookups_per_pod=10.0, keepalive_off_rps=10000.0):
    """Example 1 (chapter 2): ndots:5 amplification and CoreDNS load.

    Kubernetes Pod resolv.conf: search <ns>.svc.cluster.local svc.cluster.local
    cluster.local, options ndots:5 (kubernetes.io, DNS for Services and Pods).
    Cloud-provider example search list with 5 entries: kubernetes.io,
    Debugging DNS Resolution.
    factor = queries(ndots 5) / queries(rooted name) = n_search + 1 for an
    external name with fewer than 5 dots.
    CoreDNS load (illustrative): 200 Pods x 10 uncached external lookups/s.
    Keep-Alive off with the pure Go resolver: one lookup per new connection
    (inference: no result cache in the Go resolver).
    """
    base = ndots_queries(None)
    cases = {
        "ext_2dots_s3": ndots_queries(2, n_search=3),
        "ext_2dots_s4": ndots_queries(2, n_search=4),
        "ext_2dots_s5": ndots_queries(2, n_search=5),
        "ext_rooted": base,
        "ext_ndots2": ndots_queries(2, ndots=2),
        "svc_short": ndots_queries(0, hit=1),
        "svc_otherns": ndots_queries(1, hit=2),
        "svc_fqdn_no_dot": ndots_queries(4, n_search=3),
    }
    factors = {k: v / base for k, v in cases.items()}
    lookups = pods * lookups_per_pod
    q5 = lookups * cases["ext_2dots_s3"]
    q_root = lookups * base
    nx_share = (cases["ext_2dots_s3"] - base) / cases["ext_2dots_s3"]
    go_off_q = keepalive_off_rps * cases["ext_2dots_s3"]
    return {"base": base, "cases": cases, "factors": factors, "lookups": lookups,
            "q_ndots5": q5, "q_rooted": q_root, "nx_share": nx_share,
            "go_keepalive_off_q": go_off_q}


def stripe_vpc_resolver(sent=257430, answered=61385, window_s=60.0, limit_pps=1024):
    """Case 5.1: Stripe 2019 'The secret life of DNS packets'.

    Figures from the post: in one 60 s capture the DNS server sent 257,430
    packets to the VPC resolver and got 61,385 back (post: averages 1,023/s);
    limit 1,024 packets/s per network interface.
    sent_pps = sent / 60; answered_pps = answered / 60;
    unanswered share = 1 - answered / sent; overload = sent_pps / limit.
    """
    sent_pps = sent / window_s
    ans_pps = answered / window_s
    return {"sent_pps": sent_pps, "answered_pps": ans_pps,
            "unanswered": 1 - answered / sent, "overload": sent_pps / limit_pps}


def handshake_storm(rps=10000.0, hs_1_1_1=48000.0, hs_3_0=21000.0, cores=64,
                    pool_conns=200, max_age_s=300.0, rtts_ms=(0.5, 2.0, 30.0)):
    """Example 2 (chapter 3): Keep-Alive disabled at 10,000 req/s.

    Keep-Alive off: every request is a new TCP + TLS connection, so full
    handshakes/s = rps (Go net/http DisableKeepAlives: one request per conn).
    Server CPU reference: HAProxy 'The State of SSL Stacks' (2025), full TLS
    handshake, RSA, r8g.16xlarge 64 Graviton4 cores: OpenSSL 1.1.1 ~48000
    conn/s, OpenSSL 3.0.x ~21000 conn/s (plateau around 32 threads).
      per_core = 48000 / 64 (inference: assumes linear scaling)
      cores_needed = rps / per_core
      share_of_box_3_0 = rps / 21000
    Keep-Alive on (illustrative): 200 pooled connections, max-age 300 s ->
      new handshakes/s = 200 / 300.
    Extra latency before the request can be sent (RFC 8446 1-RTT full
    handshake; TLS 1.2 full handshake 2 RTT; TCP 1 RTT):
      TLS 1.3 full = 2 RTT, TLS 1.2 full = 3 RTT, TLS 1.3 PSK without early
      data = 2 RTT, TLS 1.3 0-RTT = 1 RTT, reused connection = 0.
    RTT values are illustrative (same zone, cross zone, cross region).
    """
    per_core = hs_1_1_1 / cores
    on_hs = pool_conns / max_age_s
    lat = []
    for r in rtts_ms:
        lat.append({"rtt_ms": r, "tls13_ms": 2 * r, "tls12_ms": 3 * r,
                    "zero_rtt_ms": 1 * r})
    return {"per_core": per_core, "cores_1_1_1": rps / per_core,
            "share_3_0": rps / hs_3_0, "on_hs": on_hs, "ratio": rps / on_hs,
            "lat": lat}


def idle_blackhole(fw_idle_s=300.0, pool_idle_s=600.0,
                   mean_gaps_s=(60.0, 200.0, 1000.0, 3600.0),
                   user_timeout_s=30.0, safe_ratio=0.8):
    """Example 3 (chapter 4): firewall idle 300 s vs pool idle 600 s.

    Model: gaps between two uses of one pooled connection are exponential with
    mean g (illustrative, Poisson reuse). A middlebox that silently drops state
    after fw_idle and a pool that closes after pool_idle give:
      P(dead on reuse) = P(fw_idle < gap < pool_idle)
                       = exp(-fw/g) - exp(-pool/g)
    Peak over g: d/dg = 0 -> g* = (pool - fw) / ln(pool / fw); for 300/600,
    g* = 300 / ln 2 and P = 0.25.
    Uses per hour = 3600 / g; dead hits per hour = uses * P.
    Cost of one hit with no read timeout: Linux tcp_retries2 = 15 gives a
    hypothetical 924.6 s lower bound (ip-sysctl docs); Cloudflare's capture
    reached ETIMEDOUT at 15:39.500 = 939.5 s.
    Default keepalive detection: tcp_keepalive_time 7200 + 9 probes x 75 s.
    Fix (illustrative): pool idle = 0.8 x fw idle -> P = 0.
    """
    rows = []
    for g in mean_gaps_s:
        p = math.exp(-fw_idle_s / g) - math.exp(-pool_idle_s / g)
        uses = 3600.0 / g
        rows.append({"gap_s": g, "p": p, "uses_h": uses, "hits_h": uses * p})
    g_star = (pool_idle_s - fw_idle_s) / math.log(pool_idle_s / fw_idle_s)
    p_star = math.exp(-fw_idle_s / g_star) - math.exp(-pool_idle_s / g_star)
    ka_detect = 7200 + 9 * 75
    cf_s = 15 * 60 + 39.5
    return {"rows": rows, "g_star": g_star, "p_star": p_star,
            "retries2_s": 924.6, "cf_s": cf_s, "ka_detect_s": ka_detect,
            "user_timeout_s": user_timeout_s,
            "safe_pool_idle_s": safe_ratio * fw_idle_s}


def main():
    for r in follow_window():
        tot = "unbounded" if r["total_s"] is None else "%.0f s" % r["total_s"]
        print("[ex0] %-26s DNS part %.0f s, conn %s -> T_follow %s"
              % (r["name"], r["dns_s"], r["conn_s"], tot))

    a = ndots_amplification()
    for k, v in a["cases"].items():
        print("[ex1] %-16s queries %2d  factor %.0fx" % (k, v, a["factors"][k]))
    print("[ex1] %.0f lookups/s -> ndots:5 %.0f q/s vs rooted %.0f q/s; NXDOMAIN share %.0f%%"
          % (a["lookups"], a["q_ndots5"], a["q_rooted"], a["nx_share"] * 100))
    print("[ex1] keep-alive off Go client 10000 req/s -> %.0f DNS q/s" % a["go_keepalive_off_q"])

    s = stripe_vpc_resolver()
    print("[5.1] sent %.1f pps, answered %.1f pps, unanswered %.1f%%, %.1fx the limit"
          % (s["sent_pps"], s["answered_pps"], s["unanswered"] * 100, s["overload"]))

    h = handshake_storm()
    print("[ex2] per core %.0f hs/s (OpenSSL 1.1.1), 10000 hs/s -> %.1f cores; "
          "%.1f%% of the OpenSSL 3.0 box ceiling"
          % (h["per_core"], h["cores_1_1_1"], h["share_3_0"] * 100))
    print("[ex2] keep-alive on: %.2f hs/s, keep-alive off is %.0fx more" % (h["on_hs"], h["ratio"]))
    for l in h["lat"]:
        print("[ex2] RTT %.1f ms: TLS1.3 full +%.1f ms, TLS1.2 full +%.1f ms, 0-RTT +%.1f ms"
              % (l["rtt_ms"], l["tls13_ms"], l["tls12_ms"], l["zero_rtt_ms"]))

    b = idle_blackhole()
    for r in b["rows"]:
        print("[ex3] mean gap %5.0f s: P %.1f%%, %.0f uses/h, %.1f dead hits/h"
              % (r["gap_s"], r["p"] * 100, r["uses_h"], r["hits_h"]))
    print("[ex3] peak at mean gap %.1f s, P %.1f%%" % (b["g_star"], b["p_star"] * 100))
    print("[ex3] hang w/o timeout >= %.1f s (Cloudflare %.1f s); keepalive default detect %d s; "
          "TCP_USER_TIMEOUT %.0f s; safe pool idle %.0f s"
          % (b["retries2_s"], b["cf_s"], b["ka_detect_s"], b["user_timeout_s"], b["safe_pool_idle_s"]))


if __name__ == "__main__":
    main()
