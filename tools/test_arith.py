"""Tests for arith.py against the worked examples in the book: python3 -m unittest discover -s tools"""

import contextlib
import io
import math
import unittest

import arith


class ArithTest(unittest.TestCase):
    def test_memory_and_gc(self):
        # RT-01: 4 GiB container, 250 threads -> about 2109 MiB of heap
        heap, fixed = arith.jvm_heap(4096, 250)
        self.assertEqual(fixed, 1514)
        self.assertAlmostEqual(heap, 2109.1, places=1)
        # RT-02: GOGC=100 doubles the runway over live + roots
        peak, period, _ = arith.gogc(1024, 64, 256, 100)
        self.assertAlmostEqual(peak, 2112)
        self.assertAlmostEqual(period, 4.25)
        self.assertAlmostEqual(arith.memlimit_goal(4096, 128), 3848.96, places=2)
        # RT-03: Node old space clamps at 256 MiB and 2048 MiB, 4096 MiB from 15 GiB up
        self.assertEqual(arith.v8_old_space(256), 256)
        self.assertEqual(arith.v8_old_space(2048), 1024)
        self.assertEqual(arith.v8_old_space(4096), 2048)
        self.assertEqual(arith.v8_old_space(16 * 1024), 4096)
        self.assertEqual(arith.cow(600, 150, 8)["ideal"], 1800)
        # RT-04: 8 arenas per CPU on 64-bit
        self.assertEqual(arith.arenas(32), 256)
        self.assertAlmostEqual(arith.smootherstep(0.5), 0.5)
        self.assertEqual(arith.smootherstep(2), 1)

    def test_concurrency(self):
        self.assertAlmostEqual(arith.little(800, 0.1), 80)
        self.assertAlmostEqual(arith.amdahl(0.05, 80), 16.16, places=2)
        growth, t_first, _ = arith.overflow(16, 0.02, 0.1, 16, 1)
        self.assertAlmostEqual(growth, 80)
        self.assertAlmostEqual(t_first, 9.8)
        # RT-06: 1% of tasks blocking 50 ms lift the mean wait from 0.5 ms to 25.48 ms
        rho, wq, base = arith.pk_mixed(500, 1, 0.01, 50)
        self.assertAlmostEqual(rho, 0.745)
        self.assertAlmostEqual(wq, 25.48, places=2)
        self.assertAlmostEqual(base, 0.5)
        with self.assertRaises(ValueError):
            arith.pk_mixed(2000, 1, 0, 1)
        # RT-07: USL peak
        self.assertAlmostEqual(arith.usl_peak(0.05, 0.001), 30.82, places=2)
        self.assertTrue(math.isinf(arith.usl_peak(0.05, 0)))
        self.assertAlmostEqual(arith.usl(1, 0.05, 0.001), 1)
        q, _fill, dropped, wait = arith.burst(2000, 0.05, 60, 1024)
        self.assertAlmostEqual(q, 6000)
        self.assertAlmostEqual(dropped, 4976)
        self.assertAlmostEqual(wait, 0.512)

    def test_clients(self):
        self.assertAlmostEqual(arith.bdp(1000, 40), 5_000_000)
        self.assertAlmostEqual(arith.window_cap(65535, 40), 13.107, places=3)
        # RT-10: external name with one dot under ndots:5 and 3 search domains
        self.assertEqual(arith.ndots(1), 8)
        self.assertEqual(arith.ndots(5), 2)
        decoded, n, nmax = arith.bomb(1, 1000, 4096, 512)
        self.assertEqual((decoded, n, nmax), (1000, 4, 896))
        self.assertEqual(arith.backtrack(4, 1)[0], 16)

    def test_async(self):
        batch, safe = arith.poll(500, 1.5, 300)
        self.assertEqual((batch, safe), (750, 100))
        lag, hours = arith.poison(200, 6, 1000)
        self.assertEqual(lag, 4_320_000)
        self.assertAlmostEqual(hours, 1.5)
        # RT-14: median 20 s, sigma 1, lease 30 s
        p, execs, work = arith.lease(20, 1, 30)
        self.assertAlmostEqual(p, 0.343, places=3)
        self.assertAlmostEqual(execs, 1.654, places=3)
        self.assertAlmostEqual(work, 3.49, places=2)
        self.assertEqual(arith.renew(30, 15), 15)
        self.assertAlmostEqual(arith.herd(100_000, 300, 2)[2], 666.67, places=2)
        rows, _data, idx = arith.idemtable(5000, 7, 200, 40)
        self.assertEqual(rows, 3_024_000_000)
        self.assertAlmostEqual(idx, 112.7, places=1)
        # RT-15: 5-minute poll crosses 51,200 events on day 16
        _, step, day = arith.history(5, 30)
        self.assertEqual(step, 4655)
        self.assertEqual(int(day), 16)
        # RT-16: cross-version share peaks at 50%, budget share of a 60-minute pause
        self.assertEqual(arith.skew(0.5), (0.5, 0.25))
        self.assertAlmostEqual(arith.skew_budget(2000, 60, 0.25)[1], 0.347, places=3)

    def test_cli(self):
        doc_lines = [
            ln.strip()
            for ln in arith.__doc__.splitlines()
            if ln.strip().startswith("python3")
        ]
        self.assertGreater(len(doc_lines), 20)
        for line in doc_lines:
            argv = line.split("#")[0].split()[1:]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(arith.main(argv), 0, line)
            self.assertTrue(out.getvalue().strip(), line)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(arith.main(["arith.py", "nope"]), 2)
            self.assertEqual(arith.main(["arith.py", "little", "1"]), 2)


class ResilienceTest(unittest.TestCase):
    def test_shutdown_and_probes(self):
        pre, ser, need = arith.shutdown_budget(10, 5, 3)
        self.assertEqual((pre, ser, need), (12, 20, 25))
        self.assertAlmostEqual(arith.envoy_weight(30, 60), 0.5)
        self.assertEqual(arith.envoy_weight(70, 60), 1.0)
        self.assertAlmostEqual(arith.naive_close(200, 10), 1000)
        self.assertEqual(arith.startup_probe(90, 10, 1.5), 14)

    def test_config_and_dep(self):
        total, split = arith.config_window(40, 2, 5)
        self.assertEqual((total, split), (85, 83))
        self.assertEqual(arith.dep_bump(200, 50), 10000)

    def test_dumps_and_fds(self):
        f_gib, stw, _stwz, _w_s = arith.dump_budget(16)
        self.assertAlmostEqual(f_gib, 16.448)
        self.assertAlmostEqual(stw, 8.64)
        *_, over = arith.dump_budget(16, limit_gib=20, nonheap_gib=2)
        self.assertAlmostEqual(over, 14.448)
        self.assertEqual(arith.fd_estimate(6, 2086, 15500), 28016)

    def test_watchdog_and_delays(self):
        mx, kept = arith.watchdog_brake(20, 0.25)
        self.assertEqual((mx, kept), (5, 15))
        self.assertAlmostEqual(arith.cruelty(3, 25), 75)
        self.assertEqual(arith.crash_delay(8), [0, 10, 20, 40, 80, 160, 300, 300])

    def test_native_cpp_rust(self):
        # RT-23: 16-core Tokio at 10,000 req/s (1 ms), k=5 blocked -> P99 wait 4.223 ms
        m_eff, rho, _pw, wq, p99 = arith.tokio_starvation(16, 10000, 1.0, 5)
        self.assertEqual(m_eff, 11)
        self.assertAlmostEqual(rho, 10.0 / 11.0, places=4)
        self.assertAlmostEqual(wq, 0.682, places=3)
        self.assertAlmostEqual(p99, 4.223, places=3)
        self.assertTrue(math.isinf(arith.tokio_starvation(16, 10000, 1.0, 6)[3]))
        with self.assertRaises(ValueError):
            arith.tokio_starvation(16, 10000, 1.0, 16)
        # RT-23: 64-core C++ unwind lock, 50% drop at 7.75%, 10% -> 279,476 req/s
        q, share, p50 = arith.cpp_unwind(64, 100, 20, 10, 0.1)
        self.assertAlmostEqual(q, 279476.0, places=1)
        self.assertAlmostEqual(share, 0.4367, places=4)
        self.assertAlmostEqual(p50, 100.0 / 1290.0, places=5)
        # RT-23: 64 GiB raw core at 800 MiB/s -> 81.92 s, fills 200 GiB disk at 3 crashes
        write_s, crashes = arith.coredump_budget(64, 800, 200)
        self.assertAlmostEqual(write_s, 81.92, places=2)
        self.assertEqual(crashes, 3)
        # RT-23: 2 fixed ASan pods (3x RAM) on 200-pod fleet -> +1% CPU, +3% RAM, +1.4% blended
        cpu_p, ram_p, cost_p = arith.sanitizer_cost(200, 8, 16, 2, 3.0)
        self.assertAlmostEqual(cpu_p, 0.01, places=4)
        self.assertAlmostEqual(ram_p, 0.03, places=4)
        self.assertAlmostEqual(cost_p, 0.014, places=4)


if __name__ == "__main__":
    unittest.main()
