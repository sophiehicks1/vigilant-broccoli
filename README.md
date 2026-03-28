# Hardware Needs Tracker

A lightweight background monitor that records RAM, CPU, and process stats over
time, so you can make a data-informed decision about what hardware specs you
actually need.

The monitor runs silently in the background, sampling every 30 seconds
(configurable) and writing to a local SQLite database. After collecting data for
a few weeks, the report script summarises your real usage patterns with
percentiles, histograms, and hardware recommendations.

---

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

---

## Monitoring

### Start

**With nohup** (simplest — survives terminal close):

```bash
nohup .venv/bin/python monitor.py > monitor.log 2>&1 &
echo "PID: $!"
```

**With tmux** (easier to check on):

```bash
tmux new-session -d -s hwmon '.venv/bin/python monitor.py'
tmux attach -t hwmon   # to check on it and 'Ctrl-B D' to detach without stopping it
```

### Stop

```bash
kill $(pgrep -f "monitor.py") # for sessions started with nohup

tmux kill-session -t hwmon # for tmux sessions
```

Both trigger a graceful shutdown — the current sample is finished before the process exits.

### Options

 | Flag                 | Default                                       | Description                                                  |
 | ------               | ---------                                     | -------------                                                |
 | `--interval SECONDS` | `30`                                          | How often to sample                                          |
 | `--top-procs N`      | `10`                                          | Top N processes captured per metric (RAM and CPU) per sample |
 | `--db PATH`          | `~/.local/share/hardware-monitor/hardware.db` | Database location                                            |

Example:

```bash
.venv/bin/python monitor.py --interval 60 --top-procs 20
```

### What is collected each sample

- **System RAM**: total, used, available, % used
- **Swap**: used MB, % used
- **CPU**: system-wide average %, and a per-core % array
- **Zombie processes**: count of zombie processes at sample time (useful for detecting process leaks)
- **Top processes**: up to `2 × top-procs` processes — the union of the top-N by
  RAM and top-N by CPU — with name, command line snippet, RSS RAM, and CPU %

---

## Report

```bash
.venv/bin/python report.py
```

### Options

 | Flag            | Default         | Description                              |
 | ------          | ---------       | -------------                            |
 | `--since HOURS` | all data        | Only analyse the last N hours            |
 | `--top N`       | `15`            | How many processes to show in each table |
 | `--db PATH`     | same as monitor | Database location                        |

Examples:

```bash
.venv/bin/python report.py # Full report across all collected data

.venv/bin/python report.py --since 48 # Last 48 hours only

.venv/bin/python report.py | less # Pipe through less for long output
```

### Report sections

1. **Header** — collection period, sample count, coverage % (flags gaps where the monitor wasn't running)
2. **RAM usage** — percentiles (median, p75, p90, p95, p99, max), swap activity, and a recommendation for what RAM tier to buy based on your p95 + 20% headroom
3. **Zombie processes** — median/max count and a trend line; a rising trend indicates a process leak
4. **CPU usage** — system-wide percentiles, plus two more targeted stats:
   - *Single-core saturation*: p95 of the highest single-core load per sample — tells you whether your workload is single-threaded
   - *Parallel width histogram*: how many cores are >50% active per sample — tells you whether more cores would actually help
5. **Top processes by average RAM** — what's consuming RAM on a typical day
6. **Top processes by peak RAM** — what occasionally spikes (often the thing that makes you feel like you need more RAM)
7. **Top processes by average CPU**
8. **Daily averages** — per-day summary so you can spot outlier days and decide if they're representative

---

## Database

The database is a standard SQLite file at `~/.local/share/hardware-monitor/hardware.db` (or wherever you set `--db`). You can query it directly with any SQLite-compatible tool for custom analysis.

### Schema

#### `system_samples`

One row per sampling interval.

 | Column         | Type    | Description                                                 |
 | --------       | ------  | -------------                                               |
 | `id`           | INTEGER | Primary key                                                 |
 | `ts`           | INTEGER | Unix timestamp (seconds)                                    |
 | `ram_total_mb` | REAL    | Total physical RAM in MB                                    |
 | `ram_used_mb`  | REAL    | Used RAM in MB (excludes page cache)                        |
 | `ram_avail_mb` | REAL    | Available RAM in MB                                         |
 | `ram_pct`      | REAL    | RAM used % (0–100)                                          |
 | `cpu_pct`      | REAL    | System-wide CPU % averaged across all cores                 |
 | `cpu_per_core` | TEXT    | JSON array of per-core CPU %, e.g. `[12.5, 98.0, 4.1, 6.3]` |
 | `swap_used_mb` | REAL    | Swap used in MB                                             |
 | `swap_pct`     | REAL    | Swap used %                                                 |
 | `zombie_count` | INTEGER | Number of zombie processes at sample time                   |

#### `process_samples`

One row per process captured per sample. Each sample contributes up to `2 × top-procs` rows.

 | Column      | Type    | Description                                         |
 | --------    | ------  | -------------                                       |
 | `id`        | INTEGER | Primary key                                         |
 | `sample_id` | INTEGER | Foreign key to `system_samples.id`                  |
 | `ts`        | INTEGER | Unix timestamp (denormalised for query convenience) |
 | `pid`       | INTEGER | Process ID                                          |
 | `name`      | TEXT    | Process name                                        |
 | `cmdline`   | TEXT    | First 200 chars of full command line                |
 | `ram_mb`    | REAL    | RSS (resident set size) in MB                       |
 | `ram_pct`   | REAL    | RSS as % of total RAM                               |
 | `cpu_pct`   | REAL    | CPU % at sample time                                |

#### `config`

Stores monitor configuration written at startup.

 | Key                | Description                          |
 | -----              | -------------                        |
 | `interval_seconds` | Sampling interval used               |
 | `top_procs`        | Top-N processes setting used         |
 | `started_at`       | Unix timestamp of last monitor start |

### Connecting directly

**SQLite CLI:**

```bash
sqlite3 ~/.local/share/hardware-monitor/hardware.db
```

**Python:**

```python
import sqlite3
db = sqlite3.connect("~/.local/share/hardware-monitor/hardware.db")
db.row_factory = sqlite3.Row
```

**pandas:**

```python
import sqlite3
import pandas as pd

db = sqlite3.connect("/home/you/.local/share/hardware-monitor/hardware.db")
df = pd.read_sql("SELECT * FROM system_samples ORDER BY ts", db, parse_dates={"ts": "s"})
df.set_index("ts", inplace=True)
```

### Example queries

**RAM usage over time (for plotting):**

```sql
SELECT datetime(ts, 'unixepoch', 'localtime') AS time,
       ram_used_mb,
       ram_pct
FROM system_samples
ORDER BY ts;
```

**History of a specific process:**

```sql
SELECT datetime(ts, 'unixepoch', 'localtime') AS time,
       name, ram_mb, cpu_pct
FROM process_samples
WHERE name = 'firefox'
ORDER BY ts;
```

**Worst RAM moments (top 10 peaks):**

```sql
SELECT datetime(ts, 'unixepoch', 'localtime') AS time,
       ram_used_mb, swap_used_mb
FROM system_samples
ORDER BY ram_used_mb DESC
LIMIT 10;
```

**Per-core CPU — unpack the JSON array:**

```sql
-- Requires SQLite 3.38+ for json_each
SELECT s.ts,
       j.key   AS core,
       j.value AS cpu_pct
FROM system_samples s,
     json_each(s.cpu_per_core) j
ORDER BY s.ts, CAST(j.key AS INTEGER);
```

**Zombie trend by hour:**

```sql
SELECT strftime('%Y-%m-%d %H:00', ts, 'unixepoch', 'localtime') AS hour,
       AVG(zombie_count) AS avg_zombies,
       MAX(zombie_count) AS max_zombies
FROM system_samples
GROUP BY hour
ORDER BY hour;
```
