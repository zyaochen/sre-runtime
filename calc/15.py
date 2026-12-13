"""RT-15 worked examples: event-history growth of a long polling workflow against the
Temporal history limits, replay cost by history length, Continue-As-New sizing,
sticky-cache misses and worker CPU / memory, the blast radius of a non-determinism
error, and stateless retry vs durable checkpoint under hourly node restarts.

Standard library only.
Units: history size in bytes / MiB (1 MiB = 1024 * 1024 bytes; the Temporal docs write
"50 MB", the server source is 50 * 1024 * 1024). Event counts are HistoryEvent records
as returned by DescribeWorkflowExecution (history length). "Heap" is Go
runtime.MemStats.HeapAlloc after two GCs, "stack" is MemStats.StackInuse; neither is
process RSS. "Allocated" is cumulative TotalAlloc, not a resident peak. All timings are
the minimum of 5 runs (replay) or a single run (wall / CPU), not percentiles.

Parameters tagged "measured" come from `python3 calc/15.py --measure` (Apple M4 Pro,
macOS 15 / Darwin 24.6.0, Go 1.26.1, Temporal Go SDK v1.53.0, Temporal CLI 1.10.2 with
its embedded dev server 1.32.3, SQLite in memory, one worker process). Parameters
tagged "illustrative" are assumptions for the worked example. Limits and defaults are
quoted from the Temporal server / SDK source and docs named in each docstring.

Run `python3 calc/15.py` to print every number used in the chapter and figures.
Run `python3 calc/15.py --measure` to rebuild the Go harness under /tmp/rt-15/measure and
repeat the measurements against a local `temporal server start-dev` (needs go and the
temporal CLI; results will differ by machine).
"""

import math
import os
import random
import shutil
import socket
import subprocess
import sys

MIB = 1024 * 1024

# --- Temporal server defaults (temporalio/temporal common/dynamicconfig/constants.go;
# docs.temporal.io/self-hosted-guide/defaults and /workflow-execution/event).
HIST_COUNT_SUGGEST_CAN = 4 * 1024     # limit.historyCount.suggestContinueAsNew
HIST_COUNT_WARN = 10 * 1024           # limit.historyCount.warn  (10,240)
HIST_COUNT_ERROR = 50 * 1024          # limit.historyCount.error (51,200)
HIST_SIZE_SUGGEST_CAN = 4 * MIB       # limit.historySize.suggestContinueAsNew
HIST_SIZE_WARN = 10 * MIB             # limit.historySize.warn
HIST_SIZE_ERROR = 50 * MIB            # limit.historySize.error
STEP_FUNCTIONS_EVENTS = 25_000        # AWS Step Functions Standard, service quotas page

# --- Temporal Go SDK v1.53.0 defaults.
STICKY_CACHE_DEFAULT = 10_000         # internal_task_handlers.go defaultStickyCacheSize
MAX_CONCURRENT_WFT_DEFAULT = 1_000    # internal_worker.go defaultMaxConcurrentTaskExecutionSize

# --- Measured: events per loop iteration (PollLoop workflow, 64-byte activity result).
EVENTS_PER_STEP_TIMER = 11    # activity 3 + timer 2 + two workflow tasks x 3
EVENTS_PER_STEP_ACT = 6       # activity 3 + one workflow task x 3
EVENTS_FIXED = 5              # started, first WFT x 3, completed
TIMER_RUN = (100, 1105, 112_768)          # (iterations, events, history bytes)

# --- Measured: activity-only loop, replay through worker.WorkflowReplayer.
# (iterations, events, history bytes, decoded heap bytes, replay ms, allocated bytes)
REPLAY = [
    (1000, 6005, 706_389, 4_757_840, 14.7, 35_877_360),
    (4000, 24005, 2_857_789, 18_979_504, 82.9, 442_586_952),
    (8000, 48005, 5_762_955, 38_016_392, 236.7, 1_645_844_872),
]
FIRST_SUGGEST_CAN_EVENT = 4101   # first WorkflowTaskStarted with suggest_continue_as_new

# --- Measured: run 9,000 iterations without Continue-As-New.
LIMIT_RUN = {"events": 51201, "bytes": 6_148_930, "activities": 8533,
             "reason": "Workflow history count exceeds limit."}
# Same 9,000 iterations with Continue-As-New every 1,000: last run of the chain.
CAN_RUN = {"events_last": 6005, "bytes_last": 712_732, "runs": 9}

# --- Measured: 1,000-iteration activity-only loop, worker process CPU (user + sys).
CPU_CACHED = (50.03, 1.88)     # (wall s, CPU s), sticky cache 20,000
CPU_NOCACHE = (63.03, 25.10)   # sticky cache size 1: every workflow task replays

# --- Measured: per cached workflow, 100 workflows parked on a signal after k steps.
# (k, events, heap bytes per workflow, stack bytes per workflow)
CACHE = [
    (10, 64, 15_439, 14_090),
    (100, 604, 25_718, 22_609),
    (500, 3004, 9_704, 23_265),
]

# --- Measured: Go map iteration in workflow code, 200 replays of one history.
NDE = {"replays": 200, "failed_unsorted": 176, "failed_sorted": 0, "keys": 5}


def poll_history(interval_min=5, days=30, per_step=EVENTS_PER_STEP_TIMER,
                 fixed=EVENTS_FIXED):
    """Example 1: a workflow that polls every `interval_min` for `days`.

    steps = days * 1440 / interval_min; events(n) = per_step * n + fixed (per_step and
    fixed measured, TIMER_RUN). The step at which a threshold L is crossed is
    ceil((L - fixed) / per_step); day = step * interval_min / 1440. Thresholds are the
    Temporal server defaults (constants.go). Bytes per step from TIMER_RUN (64-byte
    payload); the payload size at which the 50 MiB size limit binds before the 51,200
    count limit is HIST_SIZE_ERROR / steps_to_count_limit.
    """
    steps = days * 1440 // interval_min
    events = per_step * steps + fixed

    def cross(limit):
        s = math.ceil((limit - fixed) / per_step)
        return s, s * interval_min / 1440

    bytes_per_step = TIMER_RUN[2] / TIMER_RUN[0]
    s_err, d_err = cross(HIST_COUNT_ERROR)
    return {
        "per_day": 1440 // interval_min, "steps": steps, "events": events,
        "x_limit": events / HIST_COUNT_ERROR,
        "suggest": cross(HIST_COUNT_SUGGEST_CAN), "warn": cross(HIST_COUNT_WARN),
        "error": (s_err, d_err),
        "bytes_per_step": bytes_per_step,
        "bytes_at_error_mib": s_err * bytes_per_step / MIB,
        "size_bound_payload_kib": HIST_SIZE_ERROR / (s_err - 1) / 1024,
        "sfn_step": math.ceil((STEP_FUNCTIONS_EVENTS - fixed) / per_step),
    }


def can_plan(steps=8640, every=1000, per_step=EVENTS_PER_STEP_TIMER, fixed=EVENTS_FIXED):
    """Example 1b: Continue-As-New every `every` steps.

    runs = ceil(steps / every); events per full run = per_step * every + fixed (the
    ContinueAsNew event replaces the Completed event, same count). The largest `every`
    that keeps a run under the suggest-CAN threshold is floor((4096 - fixed) / per_step).
    """
    runs = math.ceil(steps / every)
    per_run = per_step * every + fixed
    return {"runs": runs, "per_run": per_run,
            "over_warn": per_run > HIST_COUNT_WARN,
            "over_suggest": per_run > HIST_COUNT_SUGGEST_CAN,
            "max_every_suggest": (HIST_COUNT_SUGGEST_CAN - fixed) // per_step,
            "max_every_warn": (HIST_COUNT_WARN - fixed) // per_step}


def replay_table():
    """Measured replay cost by length (REPLAY): us per event, bytes per event on the wire
    (history size / events) and decoded in heap, decoded / wire ratio. The CAN comparison
    is 8,000 steps in one run (48,005 events) vs runs of 1,000 steps (6,005 events)."""
    rows = []
    for n, ev, wire, dec, ms, alloc in REPLAY:
        rows.append({"n": n, "events": ev, "wire_mib": wire / MIB, "dec_mib": dec / MIB,
                     "ms": ms, "us_per_event": ms * 1000 / ev,
                     "alloc_mib": alloc / MIB, "wire_b_ev": wire / ev, "dec_b_ev": dec / ev,
                     "dec_over_wire": dec / wire})
    big, small = rows[2], rows[0]
    return {"rows": rows, "speedup": big["ms"] / small["ms"],
            "mem_ratio": big["dec_mib"] / small["dec_mib"],
            "alloc_ratio": big["alloc_mib"] / small["alloc_mib"],
            "events_ratio": big["events"] / small["events"]}


def nocache_cpu(n=1000, per_step=EVENTS_PER_STEP_ACT, fixed=EVENTS_FIXED):
    """Example 2a: worker CPU with and without the sticky cache (measured CPU_*).

    Without the cache each workflow task replays the history so far. Workflow task i
    (i = 1..n+1) sees about per_step * (i - 1) + 3 events, so the events replayed in
    total are sum_i (per_step * (i - 1) + 3) = per_step * n(n+1)/2 + 3(n+1). Extra CPU per
    replayed event = (CPU_nocache - CPU_cached) / that sum (includes fetch and decode).
    """
    replayed = per_step * n * (n + 1) // 2 + 3 * (n + 1)
    extra = CPU_NOCACHE[1] - CPU_CACHED[1]
    return {"ratio": CPU_NOCACHE[1] / CPU_CACHED[1], "replayed": replayed,
            "us_per_event": extra / replayed * 1e6, "extra_s": extra,
            "wall_ratio": CPU_NOCACHE[0] / CPU_CACHED[0]}


def worker_memory(cache=STICKY_CACHE_DEFAULT, conc_replays=20, events=HIST_COUNT_ERROR,
                  wft_rate=500, hist_events=10_000):
    """Example 2b: worker memory and CPU from cache size, hit rate and history length.

    Resident part: M_cache = cache * (heap + stack per cached workflow), measured CACHE.
    It depends on workflow-local state, not on history length.
    Transient part: M_replay = concurrent full replays * events * decoded bytes per
    event (measured REPLAY, about 792 B/event in the Go heap).
    CPU: cores = wft_rate * miss * hist_events * c_miss, with c_miss the measured extra
    CPU per replayed event without cache (nocache_cpu). wft_rate, conc_replays and
    hist_events are illustrative.
    """
    dec_b_ev = REPLAY[2][3] / REPLAY[2][1]
    per_wf = {k: (h + s) for k, ev, h, s in CACHE if h is not None}
    c_miss = nocache_cpu()["us_per_event"] / 1e6
    rows = []
    for miss in (0.01, 0.05, 0.5, 1.0):
        rows.append((miss, wft_rate * miss * hist_events * c_miss))
    return {
        "per_wf_kib": {k: v / 1024 for k, v in per_wf.items()},
        "cache_mib": {k: cache * v / MIB for k, v in per_wf.items()},
        "replay_one_mib": events * dec_b_ev / MIB,
        "replay_conc_mib": conc_replays * events * dec_b_ev / MIB,
        "dec_b_ev": dec_b_ev, "cores": rows, "wft_rate": wft_rate,
        "hist_events": hist_events, "conc": conc_replays,
    }


def nde_blast(inflight=20_000, steps=10, change_after=3):
    """Example: blast radius of a non-determinism error (illustrative numbers).

    A deploy changes the command emitted after step `change_after` of a `steps`-step
    workflow. With progress uniform over steps, the in-flight executions whose history
    already contains that command are fraction (steps - change_after) / steps; each of
    them fails its next workflow task on replay and, under the Go SDK default
    BlockWorkflow policy, keeps retrying until fixed or timed out (sdk-go source).
    Measured map NDE: failed / replays of one 5-key history.
    """
    frac = (steps - change_after) / steps
    return {"blocked": int(inflight * frac), "frac": frac,
            "map_fail_pct": 100 * NDE["failed_unsorted"] / NDE["replays"]}


def inflight(rate_per_s=1.0, duration_h=1.0):
    """Little's law L = lambda * W: flows in flight when each takes `duration_h`
    (illustrative). An in-memory orchestrator loses all L on a restart."""
    return rate_per_s * duration_h * 3600


def retry_vs_checkpoint(steps=10, step_min=6.0, mtbf_h=1.0, sims=200_000, seed=15):
    """Example 3: completion time under Poisson restarts with rate lam = 1 / mtbf.

    Restart from scratch, job length T: E = (exp(lam*T) - 1) / lam (derived in the
    chapter: E = T e^{-lam T} + int_0^T (t + E) lam e^{-lam t} dt). Durable checkpoint
    after every step of length s: E = steps * (exp(lam*s) - 1) / lam. Restart downtime
    and replay time are taken as 0 (replay is milliseconds, see replay_table).
    P(no restart during the whole job) = exp(-lam*T). A seeded Monte Carlo checks both.
    """
    lam = 1.0 / (mtbf_h * 60.0)
    T = steps * step_min
    e_stateless = (math.exp(lam * T) - 1) / lam
    e_durable = steps * (math.exp(lam * step_min) - 1) / lam
    rng = random.Random(seed)

    def sim(seg_len, segs):
        t = 0.0
        for _ in range(segs):
            while True:
                f = rng.expovariate(lam)
                if f >= seg_len:
                    t += seg_len
                    break
                t += f
        return t

    mc_s = sum(sim(T, 1) for _ in range(sims // 10)) / (sims // 10)
    mc_d = sum(sim(step_min, steps) for _ in range(sims // 10)) / (sims // 10)
    return {"T": T, "stateless": e_stateless, "durable": e_durable,
            "p_clean": math.exp(-lam * T), "mc_stateless": mc_s, "mc_durable": mc_d,
            "waste_pct": 100 * (e_stateless - T) / T, "durable_over_pct": 100 * (e_durable - T) / T}


# ---------------------------------------------------------------------------
# Measurement (optional): rebuild the Go harness and rerun it.
# ---------------------------------------------------------------------------

GO_HARNESS = r'''// RT-15 measurement harness: event history growth, replay cost, non-determinism and
// sticky-cache memory against a local `temporal server start-dev`.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"runtime"
	"sort"
	"strings"
	"syscall"
	"time"

	enumspb "go.temporal.io/api/enums/v1"
	historypb "go.temporal.io/api/history/v1"
	"go.temporal.io/sdk/activity"
	"go.temporal.io/sdk/client"
	"go.temporal.io/sdk/temporal"
	tlog "go.temporal.io/sdk/log"
	"go.temporal.io/sdk/worker"
	"go.temporal.io/sdk/workflow"
	"google.golang.org/protobuf/proto"
)

var tq = "rt15"

var withTimer = true

func Poll(ctx context.Context, size int) (string, error) { return strings.Repeat("x", size), nil }
func A(ctx context.Context, size int) (string, error)    { return Poll(ctx, size) }
func B(ctx context.Context, size int) (string, error)    { return Poll(ctx, size) }
func C(ctx context.Context, size int) (string, error)    { return Poll(ctx, size) }
func D(ctx context.Context, size int) (string, error)    { return Poll(ctx, size) }
func E(ctx context.Context, size int) (string, error)    { return Poll(ctx, size) }

var named = map[string]func(context.Context, int) (string, error){"a": A, "b": B, "c": C, "d": D, "e": E}

// PollLoop: n iterations of (activity, 1 ms timer); optional Continue-As-New every canEvery.
func PollLoop(ctx workflow.Context, n, size, canEvery int) error {
	ao := workflow.ActivityOptions{StartToCloseTimeout: 10 * time.Second}
	ctx = workflow.WithActivityOptions(ctx, ao)
	for i := 0; i < n; i++ {
		var out string
		if err := workflow.ExecuteActivity(ctx, "Poll", size).Get(ctx, &out); err != nil {
			return err
		}
		if withTimer {
			if err := workflow.Sleep(ctx, time.Millisecond); err != nil {
				return err
			}
		}
		if canEvery > 0 && i+1 == canEvery && n > canEvery {
			return workflow.NewContinueAsNewError(ctx, "PollLoop", n-canEvery, size, canEvery)
		}
	}
	return nil
}

// MapFanout iterates a Go map and schedules one activity type per key.
func MapFanout(ctx workflow.Context) error {
	ao := workflow.ActivityOptions{StartToCloseTimeout: 10 * time.Second}
	ctx = workflow.WithActivityOptions(ctx, ao)
	steps := map[string]int{"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}
	for name, size := range steps {
		if err := workflow.ExecuteActivity(ctx, name, size).Get(ctx, nil); err != nil {
			return err
		}
	}
	return nil
}

// MapFanoutSorted is the deterministic version (sorted keys).
func MapFanoutSorted(ctx workflow.Context) error {
	ao := workflow.ActivityOptions{StartToCloseTimeout: 10 * time.Second}
	ctx = workflow.WithActivityOptions(ctx, ao)
	steps := map[string]int{"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}
	keys := make([]string, 0, len(steps))
	for k := range steps {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, name := range keys {
		if err := workflow.ExecuteActivity(ctx, name, steps[name]).Get(ctx, nil); err != nil {
			return err
		}
	}
	return nil
}

// Blocker runs k iterations then waits for a signal, staying in the sticky cache.
func Blocker(ctx workflow.Context, k, size int) error {
	if err := PollLoop(ctx, k, size, 0); err != nil {
		return err
	}
	workflow.GetSignalChannel(ctx, "go").Receive(ctx, nil)
	return nil
}

func nopLogger() tlog.Logger {
	return tlog.NewStructuredLogger(slog.New(slog.NewTextHandler(io.Discard, nil)))
}

func must(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func startWorker(c client.Client) worker.Worker {
	w := worker.New(c, tq, worker.Options{})
	w.RegisterWorkflowWithOptions(PollLoop, workflow.RegisterOptions{Name: "PollLoop"})
	w.RegisterWorkflowWithOptions(MapFanout, workflow.RegisterOptions{Name: "MapFanout"})
	w.RegisterWorkflowWithOptions(Blocker, workflow.RegisterOptions{Name: "Blocker"})
	w.RegisterActivityWithOptions(Poll, activity.RegisterOptions{Name: "Poll"})
	for n, f := range named {
		w.RegisterActivityWithOptions(f, activity.RegisterOptions{Name: n})
	}
	must(w.Start())
	return w
}

func fetch(c client.Client, id, run string) *historypb.History {
	it := c.GetWorkflowHistory(context.Background(), id, run, false, enumspb.HISTORY_EVENT_FILTER_TYPE_ALL_EVENT)
	h := &historypb.History{}
	for it.HasNext() {
		e, err := it.Next()
		must(err)
		h.Events = append(h.Events, e)
	}
	return h
}

func inuse() (uint64, uint64) {
	runtime.GC()
	runtime.GC()
	var m runtime.MemStats
	runtime.ReadMemStats(&m)
	return m.HeapAlloc, m.StackInuse
}

func heap() uint64 {
	runtime.GC()
	runtime.GC()
	var m runtime.MemStats
	runtime.ReadMemStats(&m)
	return m.HeapAlloc
}

func replayCost(h *historypb.History, reps int) (best time.Duration, alloc uint64, err error) {
	best = time.Hour
	for r := 0; r < reps; r++ {
		rp := worker.NewWorkflowReplayer()
		rp.RegisterWorkflowWithOptions(PollLoop, workflow.RegisterOptions{Name: "PollLoop"})
		var m0, m1 runtime.MemStats
		runtime.GC()
		runtime.ReadMemStats(&m0)
		t0 := time.Now()
		err = rp.ReplayWorkflowHistory(nopLogger(), h)
		d := time.Since(t0)
		runtime.ReadMemStats(&m1)
		if d < best {
			best = d
			alloc = m1.TotalAlloc - m0.TotalAlloc
		}
	}
	return
}

func runPoll(c client.Client, id string, n, size, canEvery int) (client.WorkflowRun, time.Duration, error) {
	t0 := time.Now()
	run, err := c.ExecuteWorkflow(context.Background(), client.StartWorkflowOptions{ID: id, TaskQueue: tq}, "PollLoop", n, size, canEvery)
	must(err)
	err = run.Get(context.Background(), nil)
	return run, time.Since(t0), err
}

func modeHistory(c client.Client, ns []int) {
	// Per-iteration event count and bytes, replay cost by length.
	for _, n := range ns {
		id := fmt.Sprintf("rt15-len-%d-%d", n, time.Now().UnixNano())
		run, wall, err := runPoll(c, id, n, 64, 0)
		must(err)
		d, err := c.DescribeWorkflowExecution(context.Background(), id, run.GetRunID())
		must(err)
		h := fetch(c, id, run.GetRunID())
		h0 := heap()
		hcopy := proto.Clone(h).(*historypb.History)
		h1 := heap()
		best, alloc, rerr := replayCost(h, 5)
		sugg := int64(-1)
		for _, e := range h.Events {
			if a := e.GetWorkflowTaskStartedEventAttributes(); a != nil && a.GetSuggestContinueAsNew() {
				sugg = e.GetEventId()
				break
			}
		}
		fmt.Printf("len n=%d events=%d historySizeBytes=%d protoBytes=%d decodedHeapBytes=%d wall=%.2fs replayBest=%.1fms replayAllocBytes=%d replayErr=%v firstSuggestCANEvent=%d\n",
			n, d.WorkflowExecutionInfo.GetHistoryLength(), d.WorkflowExecutionInfo.GetHistorySizeBytes(), proto.Size(h), int64(h1)-int64(h0),
			wall.Seconds(), float64(best.Microseconds())/1000, alloc, rerr, sugg)
		runtime.KeepAlive(hcopy)
	}
}

func modeLimit(c client.Client, limitN int) {
	id := fmt.Sprintf("rt15-limit-%d", time.Now().UnixNano())
	run, wall, err := runPoll(c, id, limitN, 64, 0)
	var te *temporal.TerminatedError
	fmt.Printf("limit run err=%v terminated=%v wall=%.1fs\n", err, errors.As(err, &te), wall.Seconds())
	d, derr := c.DescribeWorkflowExecution(context.Background(), id, run.GetRunID())
	must(derr)
	fmt.Printf("limit status=%s events=%d historySizeBytes=%d\n", d.WorkflowExecutionInfo.GetStatus(), d.WorkflowExecutionInfo.GetHistoryLength(), d.WorkflowExecutionInfo.GetHistorySizeBytes())
	h := fetch(c, id, run.GetRunID())
	last := h.Events[len(h.Events)-1]
	fmt.Printf("limit lastEvent id=%d type=%s attrs=%v\n", last.GetEventId(), last.GetEventType(), last.GetWorkflowExecutionTerminatedEventAttributes())
	timers := 0
	acts := 0
	for _, e := range h.Events {
		switch e.GetEventType() {
		case enumspb.EVENT_TYPE_TIMER_FIRED:
			timers++
		case enumspb.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
			acts++
		}
	}
	fmt.Printf("limit completedActivities=%d timersFired=%d\n", acts, timers)

	// Same work with Continue-As-New every 1000 iterations.
	id2 := fmt.Sprintf("rt15-can-%d", time.Now().UnixNano())
	_, wall2, err2 := runPoll(c, id2, limitN, 64, 1000)
	fmt.Printf("can run err=%v wall=%.1fs\n", err2, wall2.Seconds())
	d2, derr := c.DescribeWorkflowExecution(context.Background(), id2, "")
	must(derr)
	fmt.Printf("can lastRun events=%d historySizeBytes=%d status=%s\n", d2.WorkflowExecutionInfo.GetHistoryLength(), d2.WorkflowExecutionInfo.GetHistorySizeBytes(), d2.WorkflowExecutionInfo.GetStatus())
}

func modeNDE(c client.Client) {
	id := fmt.Sprintf("rt15-map-%d", time.Now().UnixNano())
	run, err := c.ExecuteWorkflow(context.Background(), client.StartWorkflowOptions{ID: id, TaskQueue: tq}, "MapFanout")
	must(err)
	must(run.Get(context.Background(), nil))
	h := fetch(c, id, run.GetRunID())
	order := []string{}
	for _, e := range h.Events {
		if a := e.GetActivityTaskScheduledEventAttributes(); a != nil {
			order = append(order, a.GetActivityType().GetName())
		}
	}
	fmt.Printf("nde recordedOrder=%v\n", order)
	fails, firstErr := 0, ""
	const reps = 200
	for r := 0; r < reps; r++ {
		rp := worker.NewWorkflowReplayer()
		rp.RegisterWorkflowWithOptions(MapFanout, workflow.RegisterOptions{Name: "MapFanout"})
		if err := rp.ReplayWorkflowHistory(nopLogger(), h); err != nil {
			fails++
			if firstErr == "" {
				firstErr = err.Error()
			}
		}
	}
	fmt.Printf("nde unsorted replays=%d failed=%d\n", reps, fails)
	fmt.Printf("nde firstError=%s\n", firstErr)
	// The sorted version replayed against a history recorded by itself never fails.
	id2 := fmt.Sprintf("rt15-maps-%d", time.Now().UnixNano())
	w2 := worker.New(c, tq+"s", worker.Options{})
	w2.RegisterWorkflowWithOptions(MapFanoutSorted, workflow.RegisterOptions{Name: "MapFanout"})
	for n, f := range named {
		w2.RegisterActivityWithOptions(f, activity.RegisterOptions{Name: n})
	}
	must(w2.Start())
	defer w2.Stop()
	run2, err := c.ExecuteWorkflow(context.Background(), client.StartWorkflowOptions{ID: id2, TaskQueue: tq + "s"}, "MapFanout")
	must(err)
	must(run2.Get(context.Background(), nil))
	h2 := fetch(c, id2, run2.GetRunID())
	fails2 := 0
	for r := 0; r < reps; r++ {
		rp := worker.NewWorkflowReplayer()
		rp.RegisterWorkflowWithOptions(MapFanoutSorted, workflow.RegisterOptions{Name: "MapFanout"})
		if err := rp.ReplayWorkflowHistory(nopLogger(), h2); err != nil {
			fails2++
		}
	}
	fmt.Printf("nde sorted replays=%d failed=%d\n", reps, fails2)
}

func modeCache(c client.Client, n, k int) {
	baseH, baseS := inuse()
	ids := make([]string, n)
	for i := 0; i < n; i++ {
		ids[i] = fmt.Sprintf("rt15-blk-%d-%d-%d", k, i, time.Now().UnixNano())
		_, err := c.ExecuteWorkflow(context.Background(), client.StartWorkflowOptions{ID: ids[i], TaskQueue: tq}, "Blocker", k, 64)
		must(err)
	}
	// wait until each workflow has k completed activities
	per := 6
	if withTimer {
		per = 11
	}
	deadline := time.Now().Add(15 * time.Minute)
	for {
		done := 0
		for _, id := range ids {
			d, err := c.DescribeWorkflowExecution(context.Background(), id, "")
			must(err)
			if len(d.PendingActivities) == 0 && d.WorkflowExecutionInfo.GetHistoryLength() >= int64(k*per) {
				done++
			}
		}
		if done == n || time.Now().After(deadline) {
			break
		}
		time.Sleep(500 * time.Millisecond)
	}
	time.Sleep(2 * time.Second)
	afterH, afterS := inuse()
	d, _ := c.DescribeWorkflowExecution(context.Background(), ids[0], "")
	fmt.Printf("cache n=%d k=%d eventsEach=%d perWorkflowHeap=%d perWorkflowStack=%d goroutines=%d\n",
		n, k, d.WorkflowExecutionInfo.GetHistoryLength(), (int64(afterH)-int64(baseH))/int64(n), (int64(afterS)-int64(baseS))/int64(n), runtime.NumGoroutine())
	for _, id := range ids {
		_ = c.SignalWorkflow(context.Background(), id, "", "go", nil)
	}
}

func main() {
	mode := flag.String("mode", "history", "history|limit|nde|cache")
	n := flag.Int("n", 200, "cache: number of workflows")
	k := flag.Int("k", 10, "cache: iterations before blocking")
	ns := flag.String("ns", "100", "history: comma-separated iteration counts")
	timer := flag.Bool("timer", true, "add a 1 ms timer after each activity")
	limitN := flag.Int("limitn", 9000, "limit: iterations")
	cacheSize := flag.Int("cache", 20000, "sticky workflow cache size (0 disables sticky execution)")
	tqFlag := flag.String("tq", "rt15", "task queue")
	flag.Parse()
	withTimer = *timer
	tq = *tqFlag
	var nlist []int
	for _, f := range strings.Split(*ns, ",") {
		var v int
		fmt.Sscan(f, &v)
		nlist = append(nlist, v)
	}
	worker.SetStickyWorkflowCacheSize(*cacheSize)
	c, err := client.Dial(client.Options{HostPort: "localhost:7233", Logger: nopLogger()})
	must(err)
	defer c.Close()
	w := startWorker(c)
	defer w.Stop()
	switch *mode {
	case "history":
		modeHistory(c, nlist)
	case "limit":
		modeLimit(c, *limitN)
	case "nde":
		modeNDE(c)
	case "cache":
		modeCache(c, *n, *k)
	case "cpu":
		modeCPU(c, nlist, *cacheSize)
	}
}

func cpuSeconds() float64 {
	var ru syscall.Rusage
	_ = syscall.Getrusage(syscall.RUSAGE_SELF, &ru)
	return float64(ru.Utime.Sec+ru.Stime.Sec) + float64(ru.Utime.Usec+ru.Stime.Usec)/1e6
}

// modeCPU runs PollLoop for each n and reports worker-process CPU time; with -cache 0
// every workflow task replays the whole history fetched from the server.
func modeCPU(c client.Client, ns []int, cacheSize int) {
	for _, n := range ns {
		id := fmt.Sprintf("rt15-cpu-%d-%d-%d", cacheSize, n, time.Now().UnixNano())
		c0 := cpuSeconds()
		_, wall, err := runPoll(c, id, n, 64, 0)
		must(err)
		fmt.Printf("cpu cache=%d n=%d wall=%.2fs workerCPU=%.2fs\n", cacheSize, n, wall.Seconds(), cpuSeconds()-c0)
	}
}
'''


def measure():
    """Write the Go harness to /tmp/rt-15/measure and run its modes against
    localhost:7233 (start `temporal server start-dev --headless` first)."""
    for tool in ("go", "temporal"):
        if shutil.which(tool) is None:
            sys.exit(f"--measure needs `{tool}` on PATH")
    try:
        socket.create_connection(("127.0.0.1", 7233), timeout=2).close()
    except OSError:
        sys.exit("start a dev server first: temporal server start-dev --headless --port 7233")
    d = "/tmp/rt-15/measure"
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "main.go"), "w") as f:
        f.write(GO_HARNESS)
    if not os.path.exists(os.path.join(d, "go.mod")):
        subprocess.run(["go", "mod", "init", "rt15bench"], cwd=d, check=True)
    subprocess.run(["go", "get", "go.temporal.io/sdk@v1.53.0"], cwd=d, check=True)
    subprocess.run(["go", "mod", "tidy"], cwd=d, check=True)
    subprocess.run(["go", "build", "-o", "b", "."], cwd=d, check=True)
    runs = [
        ["-mode", "nde"],
        ["-mode", "history", "-ns", "100", "-timer=true"],
        ["-mode", "history", "-ns", "1000,4000,8000", "-timer=false"],
        ["-mode", "cpu", "-ns", "1000", "-timer=false", "-cache", "20000", "-tq", "rt15cpu1"],
        ["-mode", "cpu", "-ns", "1000", "-timer=false", "-cache", "1", "-tq", "rt15cpu2"],
        ["-mode", "cache", "-n", "100", "-k", "10", "-timer=false", "-tq", "rt15c1"],
        ["-mode", "cache", "-n", "100", "-k", "100", "-timer=false", "-tq", "rt15c2"],
        ["-mode", "cache", "-n", "100", "-k", "500", "-timer=false", "-tq", "rt15c3"],
        ["-mode", "limit", "-limitn", "9000", "-timer=false", "-tq", "rt15lim"],
    ]
    for args in runs:
        print("$ ./b " + " ".join(args), flush=True)
        subprocess.run([os.path.join(d, "b")] + args, cwd=d, check=False)


# ---------------------------------------------------------------------------

def main():
    print("== Limits (Temporal server defaults, constants.go)")
    print(f"  count suggest-CAN {HIST_COUNT_SUGGEST_CAN:,}  warn {HIST_COUNT_WARN:,}  "
          f"error {HIST_COUNT_ERROR:,}; size suggest {HIST_SIZE_SUGGEST_CAN // MIB} MiB  "
          f"warn {HIST_SIZE_WARN // MIB} MiB  error {HIST_SIZE_ERROR // MIB} MiB; "
          f"Step Functions {STEP_FUNCTIONS_EVENTS:,} events")

    print("== Example 1: poll every 5 min for 30 days (11 events/step measured)")
    p = poll_history()
    print(f"  {p['per_day']} polls/day, {p['steps']:,} steps, {p['events']:,} events "
          f"= {p['x_limit']:.2f}x the {HIST_COUNT_ERROR:,} limit")
    for name in ("suggest", "warn", "error"):
        s, dd = p[name]
        print(f"  crosses {name}: step {s:,}, day {dd:.2f} ({dd * 24:.1f} h)")
    print(f"  bytes/step {p['bytes_per_step']:.1f} B (64 B payload); at the error step "
          f"{p['bytes_at_error_mib']:.2f} MiB; size limit binds first above "
          f"{p['size_bound_payload_kib']:.1f} KiB per step")
    print(f"  Step Functions 25,000 events reached at step {p['sfn_step']:,} "
          f"(if it recorded the same 11 events/step)")
    for every in (1000, 300):
        c = can_plan(every=every)
        print(f"  CAN every {every}: {c['runs']} runs, {c['per_run']:,} events/run, "
              f"over warn={c['over_warn']}, over suggest={c['over_suggest']}")
    c = can_plan()
    print(f"  max steps/run under suggest = {c['max_every_suggest']}, under warn = "
          f"{c['max_every_warn']}")
    c6 = can_plan(every=1000, per_step=EVENTS_PER_STEP_ACT)
    print(f"  activity-only loop, CAN every 1000: {c6['per_run']:,} events/run")

    print("== Example 1c: measured run past the limit (activity-only, 9,000 steps)")
    print(f"  terminated at {LIMIT_RUN['events']:,} events, {LIMIT_RUN['bytes'] / MIB:.2f} MiB, "
          f"after {LIMIT_RUN['activities']:,} activities: '{LIMIT_RUN['reason']}'")
    print(f"  model: (51,200 - 5) / 6 = {(HIST_COUNT_ERROR - EVENTS_FIXED) / EVENTS_PER_STEP_ACT:.1f}")
    if CAN_RUN["events_last"]:
        print(f"  with CAN every 1,000: {CAN_RUN['runs']} runs, last run "
              f"{CAN_RUN['events_last']:,} events, {CAN_RUN['bytes_last'] / MIB:.2f} MiB")
    print(f"  first suggest_continue_as_new at event {FIRST_SUGGEST_CAN_EVENT:,}")

    print("== Replay cost by history length (measured, WorkflowReplayer, min of 5)")
    r = replay_table()
    for x in r["rows"]:
        print(f"  {x['n']:5d} steps {x['events']:6,} events: wire {x['wire_mib']:.2f} MiB "
              f"({x['wire_b_ev']:.0f} B/ev), heap {x['dec_mib']:.1f} MiB ({x['dec_b_ev']:.0f} B/ev, "
              f"{x['dec_over_wire']:.1f}x), replay {x['ms']:.1f} ms ({x['us_per_event']:.2f} us/ev), "
              f"allocated {x['alloc_mib']:,.0f} MiB")
    print(f"  48,005 vs 6,005 events: {r['events_ratio']:.1f}x events, {r['speedup']:.1f}x time, "
          f"{r['mem_ratio']:.1f}x heap, {r['alloc_ratio']:.1f}x allocated")
    t = TIMER_RUN
    print(f"  timer loop: {t[0]} steps -> {t[1]:,} events, {t[2]:,} B ({t[2] / t[1]:.1f} B/ev)")

    print("== Example 2a: sticky cache off vs on, 1,000 steps (measured)")
    n = nocache_cpu()
    print(f"  CPU {CPU_CACHED[1]:.2f} s -> {CPU_NOCACHE[1]:.2f} s ({n['ratio']:.1f}x), wall "
          f"{CPU_CACHED[0]:.2f} s -> {CPU_NOCACHE[0]:.2f} s; events replayed {n['replayed']:,}; "
          f"{n['us_per_event']:.1f} us CPU per replayed event")

    print("== Example 2b: worker memory and CPU model")
    w = worker_memory()
    for k, v in w["per_wf_kib"].items():
        print(f"  cached workflow after {k} steps: {v:.1f} KiB (heap+stack); x "
              f"{STICKY_CACHE_DEFAULT:,} = {w['cache_mib'][k]:.0f} MiB")
    print(f"  one full replay of {HIST_COUNT_ERROR:,} events: {w['replay_one_mib']:.1f} MiB "
          f"({w['dec_b_ev']:.0f} B/ev); {w['conc']} concurrent: {w['replay_conc_mib']:,.0f} MiB")
    for miss, cores in w["cores"]:
        print(f"  {w['wft_rate']} WFT/s x miss {miss:.0%} x {w['hist_events']:,} events -> "
              f"{cores:.2f} cores")

    print("== Non-determinism")
    b = nde_blast()
    print(f"  map range: {NDE['failed_unsorted']}/{NDE['replays']} replays failed "
          f"({b['map_fail_pct']:.0f}%), sorted keys {NDE['failed_sorted']}/{NDE['replays']}")
    print(f"  20,000 in flight, change after step 3 of 10: {b['frac']:.0%} -> "
          f"{b['blocked']:,} executions blocked")
    print(f"  in flight (1 flow/s, 1 h each): {inflight():,.0f}")

    print("== Example 3: 10 steps x 6 min, one restart per hour (Poisson)")
    for steps, sm in ((10, 6.0), (10, 18.0)):
        x = retry_vs_checkpoint(steps=steps, step_min=sm)
        print(f"  T={x['T']:.0f} min: stateless {x['stateless']:.1f} min (+{x['waste_pct']:.0f}%, "
              f"MC {x['mc_stateless']:.1f}), durable {x['durable']:.1f} min "
              f"(+{x['durable_over_pct']:.1f}%, MC {x['mc_durable']:.1f}); "
              f"P(no restart) {x['p_clean']:.1%}")


if __name__ == "__main__":
    if "--measure" in sys.argv:
        measure()
    else:
        main()
