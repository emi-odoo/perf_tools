# perf-pg-activity

See what keeps an Odoo database busy right now. `perf-pg-activity` connects to the instance over SSH, takes a snapshot of `pg_stat_activity` every second for 10 minutes, then ranks the SQL statements by the database time they used. It also lists what the active sessions were waiting on and the sessions that stayed *idle in transaction*.

Use it while the slowness is happening. [perf-logs](../perf_logs) tells you which routes are slow; this tells you which queries, locks or open transactions are behind it.

## Install

```sh
pipx install -e ~/Desktop/projects/perf_tools/perf_tools/cli_tools/perf_pg_activity
```

Needs Python ≥ 3.10 and `ssh` locally. The host needs key-based SSH access (SSH runs in batch mode), and `psql` must connect to the instance's database with no arguments, as it does in an odoo.sh shell. It also needs `bash` and `nohup`.

## Usage

```sh
perf-pg-activity start 12345678@my-project.odoo.com   # start a 10 min sampler on the server, print its session id, return
perf-pg-activity fetch                                # download the last session and analyze it
perf-pg-activity fetch 20261207T092656 -n 50          # a given session, list 50 statements
perf-pg-activity list                                 # sessions started, with host and running / done
perf-pg-activity analyze ~/.perf-pg-activity/20261207T092656.csv   # analyze a fetched CSV again
```

| Command | Option | Default | |
|---|---|---|---|
| `start` | `-d, --duration` | 600 | seconds to sample |
| `start` | `-i, --interval` | 1 | seconds between samples |
| `fetch` | `-o, --output` | `~/.perf-pg-activity/<session>.csv` | local CSV |
| `fetch`, `analyze` | `-n, --top` | 20 | statements to list |

`start` first checks that `psql` connects, then launches the sampler with `nohup` and returns, so you can close the terminal or the connection. The session id is the UTC start time. Fetching a session that is still running gives a partial result and says how long is left; fetch again later for the rest.

### Where the data goes

- **On the server**: `~/perf-pg-activity/<session>.csv`, plus `errors.log` for psql errors.
- **Locally**: `~/.perf-pg-activity/<session>.csv` for fetched CSVs, and `sessions.json` (session → host, end time), which is what `fetch` and `list` read.

## Reading the output

Each sample records the sessions of the instance's database that are not `idle`. It keeps their state, wait event, how long their transaction and statement have been running, and the statement text. Statements are grouped once their literals are masked, so `id = 7` and `id = 8` count as one: numbers and strings become `?`, and lists become `(?)`.

- **Header**: time range, sample spacing, average and peak number of active sessions. An average close to the number of workers or CPUs means the database is the bottleneck.
- **Top statements** (sessions in state `active`):
  - `db_time_s`: number of samples the statement appeared in × spacing, an estimate of the database time it used. A query that runs for less than the spacing is only caught now and then, but over many samples it is counted in proportion to its time.
  - `executions`: distinct runs seen, identified by `(pid, query_start)`. Queries shorter than the spacing are mostly missed, so this undercounts them.
  - `max_s`: longest run seen, a lower bound of its real duration.
  - `lock_waits`: samples where it was waiting on a lock.
  - `share`: share of the total `db_time_s`.
- **Wait events**: what active sessions were waiting on. `CPU` means not waiting, i.e. running. `Lock` points to row or table contention (e.g. concurrent crons and users writing the same records). `IO` means reading from disk.
- **Idle in transaction**: sessions that opened a transaction and did nothing for a while. They hold locks and block vacuum. The last statement shown is the last one they ran.

Postgres truncates the statement text to `track_activity_query_size` (1024 characters by default), and the report cuts it to 160. The full text is in the `query` column of the CSV.
