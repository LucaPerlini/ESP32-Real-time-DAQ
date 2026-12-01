#!/usr/bin/env python3
"""
rate_sweep.py -- Find the usable real-time bandwidth of the acquisition chain.

Sweeps the sampling rate across a configurable range. At each rate it runs the
paced simulator piped straight into rt_receiver -- exactly the real-time path a
board would drive -- and measures, from the receiver's CSV, how well the host
keeps up:

  Arrival jitter     std / p99 / max of the host inter-block interval, from the
                     CLOCK_MONOTONIC arrival stamp rt_receiver writes per block.
  Real-time margin   mean(arrival interval) / nominal block period. 1.0 means
                     the host sustains the rate; >1.0 means the chain can no
                     longer keep real time -- the usable-bandwidth knee.
  Block loss         seq-gap loss + CRC failures.

A note on block loss: the simulator -> rt_receiver link is a Unix pipe, which is
lossless and applies backpressure (if the receiver stalls, the kernel buffer
fills and the simulator's write() blocks -- no block is dropped and seq stays
gapless). So the loss curve is a control that should read ~0; the real-time
ceiling is read from the arrival-timing curves, which diverge as the chain
saturates. The two are plotted together so the ceiling is visible against a
flat loss baseline.

Caveat: with a fixed --block, the pacing period at high --fs approaches Python's
sleep/GIL floor (~1 ms), so above a few hundred blocks/s the *producer* becomes
the limiter rather than the C receiver. Lower --block to stress the pipe at
rates the producer can still pace accurately. The whole producer+pipe+receiver
chain is the system under test.

Figures use the Agg backend so this runs headless and in CI.

Example
  python3 rate_sweep.py --fs-start 1000 --fs-stop 50000 --steps 12 --log \
      --duration 3 --repeats 2
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import tempfile

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SIM = os.path.join(HERE, "simulator.py")
DEFAULT_RECV = os.path.normpath(
    os.path.join(HERE, "..", "receiver", "build", "rt_receiver"))


def pct(a: np.ndarray, p: float) -> float:
    return float(np.percentile(a, p)) if a.size else float("nan")


def rates_from_args(args) -> list[int]:
    if args.rates:
        vals = [int(float(x)) for x in args.rates.split(",") if x.strip()]
    elif args.log:
        vals = np.logspace(np.log10(args.fs_start), np.log10(args.fs_stop),
                           args.steps)
    else:
        vals = np.linspace(args.fs_start, args.fs_stop, args.steps)
    out = sorted({int(round(v)) for v in vals})
    return out


def run_one(args, fs: int, seed: int, csv_path: str) -> None:
    """Run paced simulator | rt_receiver for one rate, writing csv_path."""
    freq = args.freq if args.freq > 0 else fs / 20.0
    sim_cmd = [
        args.python, args.simulator,
        "--fs", str(fs),
        "--channels", str(args.channels),
        "--block", str(args.block),
        "--freq", f"{freq:.4f}",
        "--duration", str(args.duration),
        "--loss", "0",
        "--seed", str(seed),
        "--paced",
    ]
    recv_cmd = [args.receiver, "--stdin", "--log", csv_path]
    if args.rt:
        recv_cmd.append("--rt")

    timeout = args.duration + 20.0
    sim = subprocess.Popen(sim_cmd, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL)
    recv = subprocess.Popen(recv_cmd, stdin=sim.stdout,
                            stderr=subprocess.DEVNULL)
    # Parent must drop its ref so the receiver sees EOF when the simulator exits.
    sim.stdout.close()
    try:
        recv.wait(timeout=timeout)
        sim.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        for p in (recv, sim):
            if p.poll() is None:
                p.kill()
        raise RuntimeError(f"fs={fs}: run exceeded {timeout:.0f}s and was killed")


def measure(csv_path: str, warmup: int) -> dict:
    """Extract timing/loss metrics from one rt_receiver CSV."""
    seq, t_arr, crc_ok = [], [], []
    fs = n_s = None
    with open(csv_path, newline="") as f:
        for row in csv.DictReader(f):
            seq.append(int(row["seq"]))
            t_arr.append(int(row["t_arrival_ns"]))
            crc_ok.append(int(row["crc_ok"]))
            if fs is None:
                fs = int(row["fs_hz"])
                n_s = int(row["n_samples"])

    n = len(seq)
    res = {"blocks": n, "fs_hz": fs, "nominal_us": float("nan"),
           "mean_us": float("nan"), "std_us": float("nan"),
           "p99_us": float("nan"), "max_us": float("nan"),
           "rt_margin": float("nan"), "loss_blocks": 0,
           "loss_pct": float("nan"), "crc_fail": 0}
    if n == 0:
        return res

    nominal_us = 1e6 * n_s / fs
    res["nominal_us"] = nominal_us

    # ---- integrity (expected ~0 over a lossless pipe) -----------------------
    s = np.array(seq, dtype=np.int64)
    gaps = np.diff(s)
    gaps = np.where(gaps < 0, gaps + 65536, gaps)       # 16-bit seq wrap
    lost = int(np.sum(gaps - 1)) if n > 1 else 0
    res["loss_blocks"] = lost
    res["loss_pct"] = 100.0 * lost / (lost + n)
    res["crc_fail"] = int(np.sum(np.array(crc_ok) == 0))

    # ---- host arrival timing ------------------------------------------------
    ta = np.array(t_arr, dtype=np.float64) / 1e3        # ns -> us
    dt = np.diff(ta)
    if warmup > 0:
        dt = dt[warmup:]                                # drop startup transient
    if dt.size:
        # Jitter is reported as spread (std) and worst-case lag beyond the
        # nominal period (p99/max of dt - nominal). Using lag rather than the
        # absolute interval keeps the curves period-independent, so a rising
        # curve across the sweep means real degradation, not a bigger period.
        excess = dt - nominal_us
        res["mean_us"] = float(np.mean(dt))
        res["std_us"] = float(np.std(dt))
        res["p99_us"] = pct(excess, 99)
        res["max_us"] = float(np.max(excess))
        res["rt_margin"] = float(np.mean(dt)) / nominal_us
    return res


def aggregate(runs: list[dict]) -> dict:
    """Mean each metric across repeats; blocks reported as a mean too."""
    keys = runs[0].keys()
    out = {}
    for k in keys:
        vals = np.array([r[k] for r in runs], dtype=np.float64)
        out[k] = float(np.nanmean(vals)) if vals.size else float("nan")
    out["fs_hz"] = runs[0]["fs_hz"]
    return out


def sweep(args) -> list[dict]:
    rates = rates_from_args(args)
    if not rates:
        raise SystemExit("no rates to sweep")
    print(f"sweeping {len(rates)} rates: "
          f"{rates[0]}..{rates[-1]} Hz, {args.repeats} repeat(s) each, "
          f"{args.channels}ch x {args.block} samp, {args.duration}s/run")
    rows = []
    with tempfile.TemporaryDirectory(prefix="rate_sweep_") as tmp:
        for fs in rates:
            runs = []
            for rep in range(args.repeats):
                csv_path = os.path.join(tmp, f"blocks_{fs}_{rep}.csv")
                run_one(args, fs, args.seed + rep, csv_path)
                runs.append(measure(csv_path, args.warmup_blocks))
            row = aggregate(runs)
            rows.append(row)
            print(f"  fs={fs:>7d} Hz  blocks={row['blocks']:>6.0f}  "
                  f"jitter std={row['std_us']:8.1f}  p99={row['p99_us']:9.1f}  "
                  f"max={row['max_us']:10.1f} us  "
                  f"rt_margin={row['rt_margin']:5.2f}  "
                  f"loss={row['loss_pct']:5.2f}%")
    return rows


def write_summary(rows: list[dict], path: str) -> None:
    fields = ["fs_hz", "blocks", "nominal_us", "mean_us", "std_us",
              "p99_us", "max_us", "rt_margin", "loss_blocks", "loss_pct",
              "crc_fail"]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(fields)
        for r in rows:
            w.writerow([f"{r[k]:.4f}" if isinstance(r[k], float) else r[k]
                        for k in fields])
    print(f"wrote {path}")


def plot(rows: list[dict], args) -> None:
    fs = np.array([r["fs_hz"] for r in rows], dtype=np.float64)
    std = np.array([r["std_us"] for r in rows])
    p99 = np.array([r["p99_us"] for r in rows])
    mx = np.array([r["max_us"] for r in rows])
    margin = np.array([r["rt_margin"] for r in rows])
    loss = np.array([r["loss_pct"] for r in rows])

    fig, ax = plt.subplots(1, 2, figsize=(12, 4.5))

    # --- panel 0: block loss (control) + real-time margin (the knee) ---------
    a0 = ax[0]
    l1 = a0.plot(fs, loss, "o-", color="#c23b22", lw=1.2, label="block loss")
    a0.set_xlabel("sample rate (Hz)")
    a0.set_ylabel("block loss (%)", color="#c23b22")
    a0.tick_params(axis="y", labelcolor="#c23b22")
    a0.set_ylim(bottom=-0.5)

    a0b = a0.twinx()
    l2 = a0b.plot(fs, margin, "s-", color="#3b6ea5", lw=1.2,
                  label="real-time margin")
    l3 = a0b.axhline(1.0, color="#555", ls="--", lw=1, label="real-time limit")
    a0b.set_ylabel("mean interval / nominal", color="#3b6ea5")
    a0b.tick_params(axis="y", labelcolor="#3b6ea5")
    a0.set_title("Block loss (control) & real-time margin")
    a0.legend(handles=[l1[0], l2[0], l3], loc="upper left", fontsize=8)

    # --- panel 1: arrival jitter ---------------------------------------------
    a1 = ax[1]
    a1.plot(fs, std, "o-", lw=1.2, label="std")
    a1.plot(fs, p99, "s-", lw=1.2, label="p99 lag")
    a1.plot(fs, mx, "^-", lw=1.2, label="max lag")
    a1.set_xlabel("sample rate (Hz)")
    a1.set_ylabel("arrival jitter (us): std, lag over nominal")
    a1.set_title("Host arrival-interval jitter")
    a1.set_yscale("log")
    a1.legend(fontsize=8)

    if args.log:
        a0.set_xscale("log")
        a0b.set_xscale("log")
        a1.set_xscale("log")

    fig.tight_layout()
    out = os.path.join(args.outdir, args.plot)
    fig.savefig(out, dpi=110)
    print(f"wrote {out}")


def main() -> int:
    ap = argparse.ArgumentParser(description="DAQ real-time bandwidth sweep")
    ap.add_argument("--fs-start", type=float, default=1000.0)
    ap.add_argument("--fs-stop", type=float, default=50000.0)
    ap.add_argument("--steps", type=int, default=10)
    ap.add_argument("--log", action="store_true",
                    help="log-spaced rates and log x-axis")
    ap.add_argument("--rates", default=None,
                    help="explicit comma list of rates (overrides start/stop)")
    ap.add_argument("--channels", type=int, default=2)
    ap.add_argument("--block", type=int, default=200,
                    help="samples/channel per block (load knob)")
    ap.add_argument("--freq", type=float, default=0.0,
                    help="tone Hz (0 = fs/20)")
    ap.add_argument("--duration", type=float, default=3.0,
                    help="seconds per paced run")
    ap.add_argument("--repeats", type=int, default=1,
                    help="runs per rate, metrics averaged")
    ap.add_argument("--warmup-blocks", type=int, default=2,
                    help="leading intervals dropped from jitter stats")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rt", action="store_true",
                    help="pass --rt to rt_receiver (needs sudo/CAP_SYS_NICE)")
    ap.add_argument("--simulator", default=DEFAULT_SIM)
    ap.add_argument("--receiver", default=DEFAULT_RECV)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--outdir", default=".")
    ap.add_argument("--plot", default="rate_sweep.png")
    ap.add_argument("--summary-csv", default="rate_sweep.csv")
    args = ap.parse_args()

    if not os.path.exists(args.simulator):
        print(f"error: simulator not found: {args.simulator}", file=sys.stderr)
        return 1
    if not (os.path.exists(args.receiver) and os.access(args.receiver, os.X_OK)):
        print(f"error: rt_receiver not found or not executable: {args.receiver}\n"
              f"       build it first (cmake --build host/receiver/build)",
              file=sys.stderr)
        return 1
    os.makedirs(args.outdir, exist_ok=True)

    rows = sweep(args)
    write_summary(rows, os.path.join(args.outdir, args.summary_csv))
    plot(rows, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
