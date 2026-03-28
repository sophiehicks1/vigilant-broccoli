#!/usr/bin/env python3
"""
Hardware usage monitor — collects RAM, CPU, and process stats to SQLite.
"""

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path

import psutil

DEFAULT_DB = Path.home() / ".local" / "share" / "hardware-monitor" / "hardware.db"
DEFAULT_INTERVAL = 30
DEFAULT_TOP_PROCS = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS system_samples (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,
    ram_total_mb  REAL NOT NULL,
    ram_used_mb   REAL NOT NULL,
    ram_avail_mb  REAL NOT NULL,
    ram_pct       REAL NOT NULL,
    cpu_pct       REAL NOT NULL,
    cpu_per_core  TEXT NOT NULL,
    swap_used_mb  REAL NOT NULL,
    swap_pct      REAL NOT NULL,
    zombie_count  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_system_samples_ts ON system_samples(ts);

CREATE TABLE IF NOT EXISTS process_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_id  INTEGER NOT NULL,
    ts         INTEGER NOT NULL,
    pid        INTEGER NOT NULL,
    name       TEXT NOT NULL,
    cmdline    TEXT NOT NULL,
    ram_mb     REAL NOT NULL,
    ram_pct    REAL NOT NULL,
    cpu_pct    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proc_samples_sample_id ON process_samples(sample_id);
CREATE INDEX IF NOT EXISTS idx_proc_samples_name ON process_samples(name);

CREATE TABLE IF NOT EXISTS config (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
"""


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10)
    db.executescript(SCHEMA)
    return db


def write_config(db: sqlite3.Connection, interval: int, top_procs: int) -> None:
    db.executemany(
        "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
        [
            ("interval_seconds", str(interval)),
            ("top_procs", str(top_procs)),
            ("started_at", str(int(time.time()))),
        ],
    )
    db.commit()


def collect_sample(top_procs: int) -> dict:
    # CPU — blocks 1s for accuracy; percpu=True gives per-core list
    per_core = psutil.cpu_percent(interval=1, percpu=True)
    cpu_pct = sum(per_core) / len(per_core)

    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    ts = int(time.time())

    # Per-process stats
    zombie_count = 0
    procs = []
    for proc in psutil.process_iter(
        ["pid", "name", "cmdline", "status", "memory_info", "memory_percent", "cpu_percent"]
    ):
        try:
            if proc.info["status"] == psutil.STATUS_ZOMBIE:
                zombie_count += 1
                continue
            mem = proc.info["memory_info"]
            if mem is None:
                continue
            ram_mb = mem.rss / 1024 / 1024
            cpu = proc.info["cpu_percent"] or 0.0
            ram_pct = proc.info["memory_percent"] or 0.0
            cmdline = " ".join(proc.info["cmdline"] or [])[:200]
            procs.append(
                {
                    "pid": proc.pid,
                    "name": proc.info["name"] or "",
                    "cmdline": cmdline,
                    "ram_mb": ram_mb,
                    "ram_pct": ram_pct,
                    "cpu_pct": cpu,
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    top_by_ram = sorted(procs, key=lambda p: p["ram_mb"], reverse=True)[:top_procs]
    top_by_cpu = sorted(procs, key=lambda p: p["cpu_pct"], reverse=True)[:top_procs]
    seen = set()
    top = []
    for p in top_by_ram + top_by_cpu:
        if p["pid"] not in seen:
            seen.add(p["pid"])
            top.append(p)

    return {
        "ts": ts,
        "ram_total_mb": vm.total / 1024 / 1024,
        "ram_used_mb": vm.used / 1024 / 1024,
        "ram_avail_mb": vm.available / 1024 / 1024,
        "ram_pct": vm.percent,
        "cpu_pct": cpu_pct,
        "cpu_per_core": json.dumps(per_core),
        "swap_used_mb": sw.used / 1024 / 1024,
        "swap_pct": sw.percent,
        "zombie_count": zombie_count,
        "processes": top,
    }


def write_sample(db: sqlite3.Connection, sample: dict) -> None:
    with db:
        cur = db.execute(
            """INSERT INTO system_samples
               (ts, ram_total_mb, ram_used_mb, ram_avail_mb, ram_pct,
                cpu_pct, cpu_per_core, swap_used_mb, swap_pct, zombie_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                sample["ts"],
                sample["ram_total_mb"],
                sample["ram_used_mb"],
                sample["ram_avail_mb"],
                sample["ram_pct"],
                sample["cpu_pct"],
                sample["cpu_per_core"],
                sample["swap_used_mb"],
                sample["swap_pct"],
                sample["zombie_count"],
            ),
        )
        sample_id = cur.lastrowid
        db.executemany(
            """INSERT INTO process_samples
               (sample_id, ts, pid, name, cmdline, ram_mb, ram_pct, cpu_pct)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    sample_id,
                    sample["ts"],
                    p["pid"],
                    p["name"],
                    p["cmdline"],
                    p["ram_mb"],
                    p["ram_pct"],
                    p["cpu_pct"],
                )
                for p in sample["processes"]
            ],
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Hardware usage monitor")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite DB path")
    parser.add_argument(
        "--interval", type=int, default=DEFAULT_INTERVAL, help="Sampling interval in seconds (default: 30)"
    )
    parser.add_argument(
        "--top-procs", type=int, default=DEFAULT_TOP_PROCS, help="Top N processes to capture per metric (default: 10)"
    )
    args = parser.parse_args()

    db = open_db(args.db)
    write_config(db, args.interval, args.top_procs)

    shutdown_event = threading.Event()

    def handle_signal(signum, frame):
        print(f"\n[monitor] Signal {signum} received, shutting down...", flush=True)
        shutdown_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    print(
        f"""
Hardware monitor started.
  DB:       {args.db}
  Interval: {args.interval}s  |  Top processes: {args.top_procs} per metric (up to {args.top_procs * 2}/sample)
  PID:      {os.getpid()}

Stop with: kill {os.getpid()}
       or: Ctrl-C (if in foreground/tmux)

Run report:  python report.py --db {args.db}
""",
        flush=True,
    )

    while not shutdown_event.is_set():
        t_start = time.monotonic()
        try:
            sample = collect_sample(args.top_procs)
            write_sample(db, sample)
        except Exception as e:
            print(f"[monitor] {time.strftime('%Y-%m-%d %H:%M:%S')} ERROR: {e}", flush=True)

        elapsed = time.monotonic() - t_start
        shutdown_event.wait(timeout=max(0.0, args.interval - elapsed))

    db.close()
    print("[monitor] Stopped.", flush=True)


if __name__ == "__main__":
    main()
