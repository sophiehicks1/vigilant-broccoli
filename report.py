#!/usr/bin/env python3
"""
Hardware usage report — reads from the monitor's SQLite DB and summarises usage.
"""

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median, quantiles, mean

DEFAULT_DB = Path.home() / ".local" / "share" / "hardware-monitor" / "hardware.db"
DEFAULT_TOP = 15

RAM_TIERS_GB = [8, 16, 24, 32, 48, 64, 96, 128]

W = 72  # output width


# ── formatting helpers ────────────────────────────────────────────────────────

def hr(char="─"):
    return char * W


def section(title):
    print()
    print(hr("═"))
    print(f"  {title}")
    print(hr("═"))


def subsection(title):
    print()
    print(f"  {title}")
    print("  " + hr())


def fmt_mb(mb):
    if mb >= 1024:
        return f"{mb / 1024:,.1f} GB"
    return f"{mb:,.0f} MB"


def fmt_pct(p):
    return f"{p:.1f}%"


def pX(sorted_data, p):
    """Return the p-th percentile (0–100) from a pre-sorted list."""
    if not sorted_data:
        return 0.0
    if len(sorted_data) == 1:
        return sorted_data[0]
    qs = quantiles(sorted_data, n=100)
    idx = max(0, min(p - 1, len(qs) - 1))
    return qs[idx]


def ascii_bar(value, max_value, width=30):
    if max_value == 0:
        return " " * width
    filled = int(round(value / max_value * width))
    return "█" * filled + " " * (width - filled)


def trend_slope(xs, ys):
    """Simple linear regression slope (least squares)."""
    n = len(xs)
    if n < 2:
        return 0.0
    mx = mean(xs)
    my = mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    return num / den if den != 0 else 0.0


# ── DB helpers ────────────────────────────────────────────────────────────────

def open_db(path: Path) -> sqlite3.Connection:
    if not path.exists():
        print(f"Error: DB not found at {path}")
        print("Start the monitor first:  python monitor.py")
        sys.exit(1)
    db = sqlite3.connect(str(path), timeout=10)
    db.row_factory = sqlite3.Row
    return db


def read_config(db):
    rows = db.execute("SELECT key, value FROM config").fetchall()
    return {r["key"]: r["value"] for r in rows}


def get_time_range(db, since_ts):
    row = db.execute(
        "SELECT MIN(ts) as t0, MAX(ts) as t1, COUNT(*) as n FROM system_samples WHERE ts >= ?",
        (since_ts,),
    ).fetchone()
    return row["t0"], row["t1"], row["n"]


# ── report sections ───────────────────────────────────────────────────────────

def print_header(db, since_ts, config):
    t0, t1, n = get_time_range(db, since_ts)
    if not t0 or n == 0:
        print("\nNo data in the requested period.")
        print("The monitor may not have run yet, or --since is too short.")
        sys.exit(0)

    interval = int(config.get("interval_seconds", 30))
    span_secs = t1 - t0
    span_days = span_secs / 86400
    expected = max(1, span_secs // interval)
    coverage = n / expected * 100

    ram_total = db.execute(
        "SELECT ram_total_mb FROM system_samples WHERE ts >= ? ORDER BY ts LIMIT 1", (since_ts,)
    ).fetchone()["ram_total_mb"]

    started = datetime.fromtimestamp(t0).strftime("%Y-%m-%d %H:%M")
    ended = datetime.fromtimestamp(t1).strftime("%Y-%m-%d %H:%M")

    section("HARDWARE USAGE REPORT")
    print(f"  Period  : {started}  to  {ended}  ({span_days:.1f} days)")
    print(f"  Samples : {n:,}  (expected {expected:,} at {interval}s interval — {coverage:.1f}% coverage)")
    print(f"  Machine : {fmt_mb(ram_total)} RAM")
    if coverage < 90:
        print(f"  ⚠  Coverage below 90% — monitor may have been stopped/restarted")


def print_ram_section(db, since_ts):
    rows = db.execute(
        "SELECT ram_used_mb, ram_pct, swap_used_mb, swap_pct, zombie_count, ts FROM system_samples WHERE ts >= ? ORDER BY ts",
        (since_ts,),
    ).fetchall()

    used = sorted(r["ram_used_mb"] for r in rows)
    swap = [r["swap_used_mb"] for r in rows]
    swap_nonzero = sum(1 for s in swap if s > 0)
    swap_pct_time = swap_nonzero / len(swap) * 100 if swap else 0

    subsection("RAM USAGE")
    print(f"  {'Median':<10}: {fmt_mb(median(used)):>10}  ({fmt_pct(pX(sorted([r['ram_pct'] for r in rows]), 50))})")
    for p in [75, 90, 95, 99]:
        val = pX(used, p)
        pct_val = pX(sorted(r["ram_pct"] for r in rows), p)
        print(f"  {'p' + str(p):<10}: {fmt_mb(val):>10}  ({fmt_pct(pct_val)})")
    print(f"  {'Max':<10}: {fmt_mb(max(used)):>10}  ({fmt_pct(max(r['ram_pct'] for r in rows))})")

    print()
    print(f"  Swap: median {fmt_mb(median(swap))}  |  max {fmt_mb(max(swap))}  |  p95 {fmt_mb(pX(sorted(swap), 95))}")
    if swap_pct_time > 1:
        print(f"  *** SWAP ALERT: swap was active for {swap_pct_time:.1f}% of samples — you may need more RAM ***")

    # Recommendation
    p95_used = pX(used, 95)
    needed_gb = p95_used / 1024 * 1.20
    tier = next((t for t in RAM_TIERS_GB if t >= needed_gb), RAM_TIERS_GB[-1])
    print()
    print(f"  RECOMMENDATION: p95 usage {fmt_mb(p95_used)} × 1.20 headroom = {needed_gb:.1f} GB")
    print(f"  Suggested spec: {tier} GB RAM")

    # Histogram
    subsection("RAM USAGE DISTRIBUTION")
    ram_total_mb = db.execute(
        "SELECT ram_total_mb FROM system_samples WHERE ts >= ? LIMIT 1", (since_ts,)
    ).fetchone()["ram_total_mb"]
    bucket_gb = 2
    bucket_mb = bucket_gb * 1024
    n_buckets = max(1, int(ram_total_mb / bucket_mb) + 1)
    counts = [0] * n_buckets
    for v in used:
        b = min(int(v / bucket_mb), n_buckets - 1)
        counts[b] += 1
    max_count = max(counts) if counts else 1
    total = len(used)
    print(f"  {'Bucket':<14}  {'%':>6}  {'Bar'}")
    print(f"  {'──────':<14}  {'──────':>6}  {'───'}")
    for i, c in enumerate(counts):
        lo = i * bucket_gb
        hi = lo + bucket_gb
        pct = c / total * 100
        bar = ascii_bar(c, max_count, width=24)
        print(f"  {lo:>3}–{hi:<3} GB      {pct:>5.1f}%  {bar}")

    # Zombie section
    subsection("ZOMBIE PROCESSES")
    zombies = [r["zombie_count"] for r in rows]  # not sorted — need order for trend
    ts_vals = [r["ts"] for r in rows]
    z_sorted = sorted(zombies)
    z_median = median(zombies)
    z_max = max(zombies)
    slope = trend_slope(ts_vals, zombies)
    slope_per_hour = slope * 3600

    print(f"  Median: {z_median:.0f}  |  Max: {z_max}")
    print(f"  Trend:  {slope_per_hour:+.2f} zombies/hour", end="")
    if slope_per_hour > 0.5 and z_max > 5:
        print("  *** LEAK ALERT: zombie count is rising — possible process leak ***")
    elif slope_per_hour > 0.1:
        print("  (slight upward trend — worth monitoring)")
    else:
        print("  (stable)")

    if z_max > 20:
        print(f"  *** WARNING: zombie count peaked at {z_max} — investigate parent processes ***")


def print_cpu_section(db, since_ts):
    rows = db.execute(
        "SELECT cpu_pct, cpu_per_core FROM system_samples WHERE ts >= ? ORDER BY ts",
        (since_ts,),
    ).fetchall()

    avg_cpu = sorted(r["cpu_pct"] for r in rows)
    per_core_lists = [json.loads(r["cpu_per_core"]) for r in rows]
    num_cores = len(per_core_lists[0]) if per_core_lists else 1

    # Single-core saturation: max core usage per sample
    max_core_per_sample = sorted(max(cores) for cores in per_core_lists)
    # Parallel width: how many cores >50% per sample
    cores_active_per_sample = [sum(1 for c in cores if c > 50) for cores in per_core_lists]

    subsection(f"CPU USAGE  ({num_cores} logical cores)")
    print(f"  System average (all cores):")
    print(f"  {'Median':<10}: {fmt_pct(median(avg_cpu))}")
    for p in [75, 90, 95, 99]:
        print(f"  {'p' + str(p):<10}: {fmt_pct(pX(avg_cpu, p))}")
    print(f"  {'Max':<10}: {fmt_pct(max(avg_cpu))}")

    print()
    print(f"  Single-core saturation (max of any one core per sample):")
    print(f"  {'Median':<10}: {fmt_pct(median(max_core_per_sample))}")
    print(f"  {'p95':<10}: {fmt_pct(pX(max_core_per_sample, 95))}")
    print(f"  {'Max':<10}: {fmt_pct(max(max_core_per_sample))}")

    # Cores-in-use histogram
    subsection("PARALLEL WIDTH  (cores >50% usage per sample)")
    counts = [0] * (num_cores + 1)
    for n in cores_active_per_sample:
        counts[min(n, num_cores)] += 1
    total = len(cores_active_per_sample)
    max_count = max(counts) if counts else 1
    print(f"  {'Cores active':>14}  {'%':>6}  Bar")
    print(f"  {'────────────':>14}  {'──────':>6}  ───")
    for i, c in enumerate(counts):
        pct = c / total * 100
        bar = ascii_bar(c, max_count, width=24)
        print(f"  {i:>14}  {pct:>6.1f}%  {bar}")

    # Recommendation
    p95_single = pX(max_core_per_sample, 95)
    p95_width = pX(sorted(cores_active_per_sample), 95)
    print()
    print(f"  RECOMMENDATION:")
    print(f"    p95 single-core peak: {fmt_pct(p95_single)}   p95 cores active: {p95_width:.0f} of {num_cores}")
    if p95_single > 80 and p95_width <= 2:
        print(f"    → Workload is mostly single-threaded. Prioritise single-core speed;")
        print(f"      core count matters less than clock speed/IPC.")
    elif p95_width > num_cores * 0.5:
        print(f"    → Workload makes genuine use of {p95_width:.0f}+ cores at p95.")
        print(f"      Core count matters — don't downgrade significantly.")
    else:
        print(f"    → Mixed workload. Some parallelism but not fully saturating all cores.")
        print(f"      Modest core-count reduction is likely fine if single-core speed is strong.")


def print_process_tables(db, since_ts, top_n):
    def query_procs(order_col):
        return db.execute(
            f"""
            SELECT
                name,
                CASE
                    WHEN INSTR(cmdline, ' ') > 0
                    THEN SUBSTR(cmdline, INSTR(cmdline, ' ') + 1, 20)
                    ELSE ''
                END AS first_arg,
                AVG(ram_mb)  AS avg_ram,
                MAX(ram_mb)  AS peak_ram,
                AVG(cpu_pct) AS avg_cpu,
                MAX(cpu_pct) AS peak_cpu,
                COUNT(*)     AS samples
            FROM process_samples
            WHERE ts >= ?
            GROUP BY name, first_arg
            ORDER BY {order_col} DESC
            LIMIT ?
            """,
            (since_ts, top_n),
        ).fetchall()

    def proc_label(row):
        name = row["name"]
        arg = (row["first_arg"] or "").strip()
        if arg and arg != name:
            return f"{name} ({arg})"[:28]
        return name[:28]

    def print_proc_table(rows, sort_label):
        subsection(f"TOP {top_n} PROCESSES BY {sort_label}")
        print(f"  {'Process':<30}  {'Avg RAM':>9}  {'Peak RAM':>9}  {'Avg CPU':>8}  {'Peak CPU':>9}  {'Samples':>8}")
        print(f"  {'───────':<30}  {'───────':>9}  {'────────':>9}  {'───────':>8}  {'────────':>9}  {'───────':>8}")
        for row in rows:
            print(
                f"  {proc_label(row):<30}  {fmt_mb(row['avg_ram']):>9}  {fmt_mb(row['peak_ram']):>9}"
                f"  {fmt_pct(row['avg_cpu']):>8}  {fmt_pct(row['peak_cpu']):>9}  {row['samples']:>8,}"
            )

    print_proc_table(query_procs("avg_ram"), "AVERAGE RAM")
    print_proc_table(query_procs("peak_ram"), "PEAK RAM")

    # CPU table (slightly different columns)
    subsection(f"TOP {top_n} PROCESSES BY AVERAGE CPU")
    rows = db.execute(
        """
        SELECT
            name,
            CASE
                WHEN INSTR(cmdline, ' ') > 0
                THEN SUBSTR(cmdline, INSTR(cmdline, ' ') + 1, 20)
                ELSE ''
            END AS first_arg,
            AVG(cpu_pct) AS avg_cpu,
            MAX(cpu_pct) AS peak_cpu,
            COUNT(*)     AS samples
        FROM process_samples
        WHERE ts >= ?
        GROUP BY name, first_arg
        ORDER BY avg_cpu DESC
        LIMIT ?
        """,
        (since_ts, top_n),
    ).fetchall()
    print(f"  {'Process':<30}  {'Avg CPU':>8}  {'Peak CPU':>9}  {'Samples':>8}")
    print(f"  {'───────':<30}  {'───────':>8}  {'────────':>9}  {'───────':>8}")
    for row in rows:
        print(
            f"  {proc_label(row):<30}  {fmt_pct(row['avg_cpu']):>8}  {fmt_pct(row['peak_cpu']):>9}  {row['samples']:>8,}"
        )


def print_daily_table(db, since_ts):
    rows = db.execute(
        """
        SELECT
            DATE(ts, 'unixepoch', 'localtime') AS day,
            AVG(ram_used_mb) AS avg_ram,
            MAX(ram_used_mb) AS max_ram,
            AVG(cpu_pct)     AS avg_cpu,
            MAX(cpu_pct)     AS max_cpu,
            AVG(zombie_count) AS avg_zombies,
            MAX(zombie_count) AS max_zombies,
            COUNT(*)          AS samples
        FROM system_samples
        WHERE ts >= ?
        GROUP BY day
        ORDER BY day
        """,
        (since_ts,),
    ).fetchall()

    subsection("DAILY AVERAGES")
    print(f"  {'Date':<12}  {'Avg RAM':>9}  {'Max RAM':>9}  {'Avg CPU':>8}  {'Max CPU':>8}  {'Zombies (max)':>14}")
    print(f"  {'────':<12}  {'───────':>9}  {'───────':>9}  {'───────':>8}  {'───────':>8}  {'─────────────':>14}")
    for row in rows:
        print(
            f"  {row['day']:<12}  {fmt_mb(row['avg_ram']):>9}  {fmt_mb(row['max_ram']):>9}"
            f"  {fmt_pct(row['avg_cpu']):>8}  {fmt_pct(row['max_cpu']):>8}  {row['max_zombies']:>14}"
        )


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Hardware usage report")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite DB path")
    parser.add_argument("--since", type=float, default=None, metavar="HOURS", help="Only analyse the last N hours")
    parser.add_argument("--top", type=int, default=DEFAULT_TOP, help="Top N processes to show (default: 15)")
    args = parser.parse_args()

    db = open_db(args.db)
    config = read_config(db)

    if args.since is not None:
        since_ts = int(time.time() - args.since * 3600)
    else:
        since_ts = 0

    print_header(db, since_ts, config)
    print_ram_section(db, since_ts)
    print_cpu_section(db, since_ts)
    print_process_tables(db, since_ts, args.top)
    print_daily_table(db, since_ts)

    print()
    print(hr())
    print()


if __name__ == "__main__":
    main()
