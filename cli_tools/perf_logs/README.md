# perf-logs

Find the routes that cost an Odoo instance the most server time. `perf-logs` pulls the werkzeug request lines out of the instance's logs over SSH, ranks every route by calls, total / SQL / other time, SQL queries or median / p75 / p90 time per call, and charts the top 5 per day. It can also write a self-contained HTML report to share.

## Install

```sh
pipx install -e ./cli_tools/perf_logs   # from the repository root
```

Needs Python ≥ 3.10 and `ssh` on your machine. The remote host needs key-based SSH access (SSH runs in batch mode, so a password prompt fails instead of hanging; the host key of a build never seen before is accepted automatically, a changed one is refused) and `zcat` + `awk`, which odoo.sh and standard Linux servers have.

## Usage

```sh
perf-logs                       # open the TUI on the Fetch tab
perf-logs some.log              # open a fetched log in the Analyze tab
perf-logs some.log --report --from 2026-11-01 --to 2026-11-15   # only write the HTML report and print its path
```

`--report` writes to `~/.perf-logs/reports/<log>_<from>_<to>.html` unless `-o/--output PATH` says otherwise. `--from` / `--to` / `--output` only apply with `--report`. In the TUI, set the range in the Analyze tab.

Everything is kept under `~/.perf-logs/`: fetched logs at the top, HTML reports in `reports/`.

### 1. Fetch

| Field | Meaning |
|---|---|
| SSH host | e.g. `12345678@my-project.odoo.com` (odoo.sh: the build's SSH address) |
| Remote logs | Shell glob of the log files on the host, gzipped or not. Default `~/logs/odoo.log*` takes the current log and every rotated one. |
| Save to | Optional. Default `~/.perf-logs/<host>_<today>.log` |

Press **Fetch** (or Enter in any field). A live counter shows how many requests have been fetched. When the fetch finishes, the app opens the Analyze tab on the new file. A failed or empty fetch shows the SSH error and leaves no file behind.

### 2. Analyze

- **Log file**: path of a fetched log. Tab-complete suggests the files already in `~/.perf-logs/`. Press Enter to load it.
- **Rank by**: Total time, Calls, SQL time, Other time (Python, rendering, network), SQL queries, Median / p75 / p90 per call.
- **From / To**: `YYYY-MM-DD`. Leave either empty for no bound. The table updates once a date is complete.

The table lists every route; the top 5 (in bold) are charted per day for the chosen metric. RPC calls are shown as `model/method` (`/web/dataset/call_kw/` and `call_button/` are stripped).

Keys: `r` writes the HTML report, `q` quits.

### 3. HTML report

`r` or the **HTML report** button writes `~/.perf-logs/reports/<log>_<from>_<to>.html` and opens it in the browser. It is a single offline file that embeds the whole log, so the From/To range only sets its initial filters. In the report you can:

- change dates or use the *Last 7 / 30 days* presets (counted back from the last day in the log);
- search routes (e.g. `account.move`), re-rank by clicking a column header, choose how many rows to show;
- click a route to chart only its daily server time; click it again to go back.

Printing it (Ctrl+P) hides the filters and keeps the summary tiles, chart and table.

## What is counted

- Only `GET` and `POST` werkzeug lines are kept, with the perf triple Odoo appends to them (query count, SQL time, remaining time):
  `2024-03-06 16:15:10,744 43 INFO db werkzeug: 1.2.3.4 - - [06/Mar/2024 16:15:10] "GET /web HTTP/1.0" 200 - 117 0.057 2.290`
- A fetched file has one `date time url query_count query_time remaining_time` line per request. Query strings are dropped from URLs.
- A route only counts on days when it was called **more than 10 times**, so one-off slow calls don't swamp the ranking.
- Dates are those of the log, i.e. the server's timezone (UTC on odoo.sh).
- *Median / p75 / p90 per call* are percentiles of the request time (SQL + other) for each day. Over several days the tool shows the median of those daily values, i.e. a typical day's p90, not the p90 of every request in the range.
