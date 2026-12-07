# perf-pg-activity

See what keeps an Odoo database busy right now. `perf-pg-activity` takes a snapshot of `pg_stat_activity` every 50 ms for 10 minutes, on a server over SSH or on a local database. It then ranks the SQL statements by the database time they used and by their longest run. It also lists what the active sessions were waiting on, which sessions blocked them on a lock, and the sessions that stayed *idle in transaction*.

For exact call counts, `stats` reads `pg_stat_statements` when that extension is available.

Use it while the slowness is happening. [perf-logs](../perf_logs) tells you which routes are slow; this tells you which queries, locks or open transactions are behind it.

## Install

```sh
pipx install -e ./cli_tools/perf_pg_activity   # from the repository root
```

Needs Python ≥ 3.10, plus `bash`, `nohup` and `psql` where the sampler runs. For a server, you also need `ssh` locally and key-based SSH access (SSH runs in batch mode; the host key of a host never seen before is accepted automatically, a changed one is refused). On the server, `psql` must connect to the instance's database with no arguments, as it does in an odoo.sh shell.

## Usage

```sh
perf-pg-activity                                      # open the TUI
perf-pg-activity start 12345678@my-project.odoo.com   # start a 10 min sampler on the server, print its session id, return
perf-pg-activity start --local mydb -d 120            # or sample the local database mydb for 2 min
perf-pg-activity stop                                 # stop the last session before its end
perf-pg-activity fetch                                # download the last session and analyze it
perf-pg-activity fetch 20261207T092656 -n 50          # a given session, list 50 statements
perf-pg-activity list                                 # sessions started, with host and running / stopped / unreachable / done
perf-pg-activity clean 20261207T092656                # delete a session's files and report, on your PC and on the server
perf-pg-activity clean --all                          # same for every finished session
perf-pg-activity analyze                              # analyze the last session again (fetches it if not done yet)
perf-pg-activity analyze --html                       # same, as an interactive HTML report in the browser
perf-pg-activity analyze --html --anonymize           # same, without the real queries: safe to share
perf-pg-activity analyze 20261207T092656              # a given session, or a CSV path
perf-pg-activity stats 12345678@my-project.odoo.com   # exact calls / times from pg_stat_statements (or --local mydb)
```

| Command | Option | Default | |
|---|---|---|---|
| `start`, `stats` | `HOST` or `--local DB` | | an SSH host, or a local database |
| `start` | `-d, --duration` | 600 | seconds to sample |
| `start` | `-i, --interval` | 0.05 | seconds between samples |
| `fetch` | `-o, --output` | `~/.perf-pg-activity` | local directory for the session's files |
| `fetch`, `analyze`, `stats` | `-n, --top` | 20 | statements to list |
| `fetch`, `analyze` | `--html` | | write `~/.perf-pg-activity/reports/<session>.html` and open it, instead of the text report |
| `fetch`, `analyze` | `--anonymize` | | with `--html`: write `<session>-anonymized.html`, which leaves the real queries out |

`start` first checks that `psql` connects. It then launches the sampler with `nohup` and returns, so you can close the terminal or the connection. The session id is the UTC start time. `stop` ends the sampling early. Fetching a session that is still running gives a partial result and says how long is left; `fetch` and `analyze` get it again until it is done. A session fetched once it was done is never downloaded again: both use the local copy. If `psql` reported errors while sampling (e.g. the connection was killed), `fetch` prints them, and `list` shows a sampler that died before its end as `stopped`, and one whose server SSH could not reach as `unreachable`.

### Sharing a report

Statements are grouped with their values masked (`WHERE id = ?`, `IN (?)`), but clicking one in the HTML report shows the real queries of its 5 longest runs, values included, so it can be EXPLAINed. Those values can be customer data. `--anonymize` (or *Anonymized* in the TUI) leaves the real queries out of the report: clicking a statement shows its masked text instead. The anonymized report is a separate file, so the full one stays available for your own EXPLAINs.

### TUI

`perf-pg-activity` with no command opens a terminal UI over the same sessions as the commands, so you can switch between both:

- **Sessions**: enter an SSH host or a local database, a duration and an interval, then *Start* (or Enter). The table lists the sessions with their status (running / stopped / unreachable / done). On the highlighted one: `s` stops it, `d` deletes it (like `clean`), Enter analyzes it. `r` refreshes the statuses. *pg_stat_statements* runs `stats` on the host or database entered and shows it in the **Stats** tab.
- **Analyze**: the text report of a session id or CSV path, fetched first if needed (Enter, again to get the rest of a session still sampling). *HTML report* opens the interactive report, without the real queries if *Anonymized* is ticked. *Top* sets how many statements are listed.

### Trying it locally

Start your Odoo on `mydb`, then run `perf-pg-activity start --local mydb -d 120`. Click around for two minutes (open big list views, run a report, post invoices) and run `perf-pg-activity fetch`.

To try `stats` locally, enable the extension once. This needs a Postgres restart:

```sh
sudo -u postgres psql -c "ALTER SYSTEM SET shared_preload_libraries = 'pg_stat_statements'" && sudo systemctl restart postgresql
psql mydb -c 'CREATE EXTENSION pg_stat_statements'
```

### Where the data goes

- **Where the sampler runs** (the server's `~`, or yours with `--local`): `~/perf-pg-activity/<session>.*`: the samples (`.csv`), psql errors (`.err`) and the sampler's process id (`.pid`).
- **Locally**: the same files, fetched (compressed) into `~/.perf-pg-activity/`, `reports/<session>.html` for HTML reports, and `sessions.json` (session → host or local database, end time), which is what `fetch`, `list` and `clean` read. A `.pid` file there means the session was fetched while still sampling.

**These files contain customer data.** The `query` column holds the real queries with their values (names, emails, amounts in `WHERE` clauses), and the HTML report embeds them. Treat them like a database extract and delete them when you are done with `clean`. It removes the session's files on the server, your local copies and the HTML report, then forgets the session. It doesn't touch a session that is still sampling (the sampler would keep writing to a deleted file) or files saved elsewhere with `fetch -o`. If the server can't be reached, your local files are still deleted and the session stays listed, so you can run `clean` again later.

One `psql` connection runs all the samples. Opening a connection per sample would take longer than the 50 ms interval. 10 minutes at 50 ms is 12,000 samples. A quiet database writes one short marker row per sample. A busy one writes a row per busy session, with up to 1 KB of query text each, so expect tens of MB.

## What you can and cannot infer

A sample is a snapshot of what is running at that instant. If a query takes `d` and you sample every `Δ`, the chance a given run is caught is about `d / Δ` when `d < Δ`:

| Question | From the samples | Why |
|---|---|---|
| Which statements use the most database time? | **Yes**: `db_time_s` | Each sample a statement appears in stands for one interval. Short frequent queries are caught in proportion to their time, so this has no systematic bias. |
| Which queries are the longest? | **Yes**: `max_s` | Every run longer than the interval is seen, and its duration is right to within one interval. |
| Locks, idle in transaction, concurrency | **Yes** | They are visible as they happen. |
| Which statements are called most often? | **No**: `runs_seen` is only a lower bound | A 2 ms query called 10,000 times and a 0.2 ms one called 100,000 times leave the same trace. Use `stats` (`pg_stat_statements`), Odoo's `--log-level=debug_sql` log on a staging build, or the per-route query counts of perf-logs. |

## Reading the output

### `fetch` / `analyze`

Each sample records the sessions of the database that are not `idle`: their state, wait event, the sessions blocking them on a lock, how long their transaction and statement have been running, how long they have been in their current state, and the statement text. Statements are grouped once their literals are masked, so `id = 7` and `id = 8` count as one: numbers and strings become `?`, and lists and multi-row `VALUES` become `(?)`.

- **Header**: time range, number of samples and their actual spacing, and the average and peak number of active sessions. An average close to the number of workers or CPUs means the database is the bottleneck.
- **Top statements by database time** and **by longest run seen** (sessions in state `active`):
  - `db_time_s`: number of samples the statement appeared in × spacing.
  - `runs_seen`: distinct runs seen, identified by `(pid, query_start)`. See above: this is not a call count.
  - `max_s`: longest run seen.
  - `lock_waits`: samples where it was waiting on a lock.
  - `share`: share of the total `db_time_s`.
- **Wait events**: what active sessions were waiting on. `CPU` means not waiting, i.e. running. `Lock` points to row or table contention (e.g. concurrent crons and users writing the same records). `IO` means reading from disk.
- **Lock waits, by blocking session**: time spent waiting on a lock, per waiting statement and the session that blocked it: its state and its current statement, or its last one if it was idle in transaction. That statement isn't always the one that took the lock: it may have been taken earlier in the transaction.
- **Idle in transaction**: sessions that opened a transaction and did nothing for a while. They hold locks and block vacuum. `idle_s` is the longest time a session stayed idle, `xact_s` how long its transaction had been open then. The last statement shown is the last one they ran.

Postgres truncates the statement text to `track_activity_query_size` (1024 characters by default), and the report cuts it to 160. The full text is in the `query` column of the CSV. A statement long enough to be truncated can be cut at a different point in each run (its literals differ in length), so it may show up as several rows.

### HTML report (`--html`)

This is a single offline file in the style of the perf-logs report. It embeds every sample, so the filters work without a server:

- **Time range** (From / To, *Whole session*) and **statement search** (e.g. `stock_quant`). The tiles, chart and tables follow the filters.
- **Tiles**: DB time, average and peak active sessions, and the share of time spent waiting on locks.
- **Timeline** of active sessions, to spot spikes such as a cron starting.
- **Statements table**: rank it by DB time, longest run, runs seen or lock waits by clicking a column header.
- **Top statements chart**: the top 5 / 10 / 20 statements as bars of the measure the table is ranked by, over the selected time range. Click a bar to select its statement.
- **Statement detail**: click a statement to see the **real queries of its 5 longest runs** (distinct texts) with their values. The tiles, chart, wait events, lock waits and idle in transaction sessions then cover that statement alone; the statements table stays whole. Each has a *Copy EXPLAIN* button that puts `EXPLAIN (ANALYZE, BUFFERS) <query>;` on the clipboard, ready to run on a copy of the database.
- **Wait events**, **idle in transaction** sessions and **lock waits by blocking session**, as in the text report.

Printing it (Ctrl+P) hides the filters and keeps a section on what the report can and can't tell and how the figures are computed, so it can be sent to a customer as is.

### `stats`

These are exact figures per statement (Postgres already masks the literals as `$1`), counted since `pg_stat_statements` was last reset, which can be months ago. The top statements are listed by total time, by calls and by mean time, with `calls`, `total_s`, `mean_ms`, `max_ms`, `rows` and `share`. If the command says the extension is missing, it isn't installed in that database. It needs `shared_preload_libraries` and `CREATE EXTENSION`, which only a superuser can set up.
