import json
from importlib.resources import files
from pathlib import Path

import pandas as pd

COLUMNS = ["ts", "pid", "application_name", "state", "wait_event_type", "wait_event", "xact_seconds", "query_seconds",
           "state_seconds", "query_start", "blocked_by", "query"]
# now() is the same for all rows of a sample, but it predates queries started during it: durations use clock_timestamp().
# pg_blocking_pids() is slow, so it only runs for sessions waiting on a lock.
SQL = """SELECT now(), pid, application_name, state, wait_event_type, wait_event,
extract(epoch FROM clock_timestamp() - xact_start), extract(epoch FROM clock_timestamp() - query_start),
extract(epoch FROM clock_timestamp() - state_change), query_start,
CASE WHEN wait_event_type = 'Lock' THEN array_to_string(pg_blocking_pids(pid), ' ') END, query
FROM (VALUES (1)) AS sample(marker)
LEFT JOIN pg_stat_activity ON datname = current_database() AND pid <> pg_backend_pid() AND state <> 'idle'"""
# exact per statement counters, cumulated since the extension was last reset; total_time & co are their PG < 13 names
STATEMENTS_SQL = """SELECT s.* FROM pg_stat_statements s JOIN pg_database d ON d.oid = s.dbid WHERE d.datname = current_database()"""
# literals differ between executions of the same statement, so they are masked to group them
NORMALIZE = [
    # or unclosed: Postgres cuts queries at 1024 characters, possibly inside a string
    (r"'(?:[^']|'')*(?:'|$)", "?"),
    (r"\b\d+(?:\.\d+)?\b", "?"),
    (r"[(\[]\s*\?(?:\s*,\s*\?)*\s*[)\]]", "(?)"),
    # multi-row VALUES: Odoo batches inserts in varying sizes
    (r"\(\?\)(?:\s*,\s*\(\?\))+", "(?)"),
    (r"\s+", " "),
]


def load(path: Path) -> pd.DataFrame:
    # explicit: a text column that is empty in every row would otherwise be read as float
    text = {c: "string" for c in ("application_name", "state", "wait_event_type", "wait_event", "blocked_by", "query")}
    # ISO8601: Postgres drops a zero fractional second, so the timestamps don't all have the same format
    df = pd.read_csv(path, parse_dates=["ts", "query_start"], date_format="ISO8601", dtype=text)
    statement = df["query"].fillna("")
    for pattern, repl in NORMALIZE:
        statement = statement.str.replace(pattern, repl, regex=True)
    return df.assign(statement=statement.str.strip())


def report(df: pd.DataFrame, top: int) -> str:
    # every sample writes a row, a marker without pid when no session is busy, so the sample count and spacing are exact
    ts = df["ts"].drop_duplicates().sort_values()
    samples = len(ts)
    seconds = ts.diff().median().total_seconds() if samples > 1 else 0
    df = df.dropna(subset=["pid"]).astype({"pid": int})
    if df.empty:
        return f"No busy session was seen in {samples} samples: the database was idle at every one."
    active = df[df["state"] == "active"]
    executions = active.groupby(["pid", "query_start"]).agg(statement=("statement", "first"), seconds=("query_seconds", "max"))
    by_statement = pd.DataFrame({
        # each sample a statement shows up in stands for one interval of database time
        "db_time_s": active.groupby("statement").size() * seconds,
        "runs_seen": executions.groupby("statement").size(),
        "max_s": executions.groupby("statement")["seconds"].max(),
        "lock_waits": active[active["wait_event_type"] == "Lock"].groupby("statement").size(),
    }).fillna(0).sort_values("db_time_s", ascending=False)
    by_statement["share"] = (by_statement["db_time_s"] / by_statement["db_time_s"].sum()).map("{:.1%}".format)
    by_statement = by_statement.astype({"runs_seen": int, "lock_waits": int})
    by_statement.index = by_statement.index.str.slice(0, 160)
    concurrency = active.groupby("ts").size()
    waits = active.fillna({"wait_event_type": "CPU", "wait_event": "-"}).groupby(["wait_event_type", "wait_event"]).size().nlargest(10)
    # a lock waiter's blockers are in the same sample: they hold a transaction, so they are not idle
    blockers = df.assign(blocker=df["pid"].astype(str))[["ts", "blocker", "state", "statement"]]
    waits_on = (active.assign(blocker=active["blocked_by"].str.split()).explode("blocker").dropna(subset=["blocker"])
                .merge(blockers, on=["ts", "blocker"], how="left", suffixes=("", "_blocker")))
    blocking = waits_on.groupby([
        waits_on["statement"].str.slice(0, 80).rename("waiting"),
        waits_on["state_blocker"].fillna("?").rename("blocker_state"),
        waits_on["statement_blocker"].fillna("?").str.slice(0, 80).rename("blocking"),
    ]).size().mul(seconds).rename("wait_s").nlargest(10)
    idle = df[df["state"].str.startswith("idle in transaction", na=False)]
    idle = idle.loc[idle.groupby("pid")["state_seconds"].idxmax()].nlargest(10, "state_seconds")
    idle = pd.DataFrame({"idle_s": idle["state_seconds"], "xact_s": idle["xact_seconds"],
                         "last_statement": idle["statement"].str.slice(0, 120)}).set_axis(idle["pid"])
    return "\n\n".join([
        f"{ts.iloc[0]} → {ts.iloc[-1]} · {samples} samples every ~{seconds * 1000:.0f} ms · "
        f"active sessions: {len(active) / max(samples, 1):.1f} on average, {concurrency.max() if len(concurrency) else 0} at peak",
        f"Top {top} statements by database time (samples × interval):",
        by_statement.head(top).to_string(float_format="{:.1f}".format),
        f"Top {top} statements by longest run seen (exact to one interval):",
        by_statement.nlargest(top, "max_s").to_string(float_format="{:.1f}".format),
        f"runs_seen counts every run longer than ~{seconds * 1000:.0f} ms, but only a fraction (duration / interval) of the shorter ones:"
        " it is not a call count. For exact calls, use: perf-pg-activity stats HOST",
        "Wait events of active sessions (CPU = not waiting):",
        waits.to_string(),
        "Lock waits, by blocking session (its current statement, or its last one if idle in transaction):",
        blocking.to_string(float_format="{:.1f}".format) if len(blocking) else "none",
        "Longest idle in transaction sessions (idle_s: idle for, xact_s: transaction open for):",
        idle.to_string(float_format="{:.1f}".format) if len(idle) else "none",
    ])


def statements_report(df: pd.DataFrame, top: int) -> str:
    df = df.rename(columns={"total_time": "total_exec_time", "mean_time": "mean_exec_time", "max_time": "max_exec_time"})
    df = pd.DataFrame({
        "calls": df["calls"],
        "total_s": df["total_exec_time"] / 1000,
        "mean_ms": df["mean_exec_time"],
        "max_ms": df["max_exec_time"],
        "rows": df["rows"],
    }).set_axis(df["query"].str.replace(r"\s+", " ", regex=True).str.slice(0, 160)).rename_axis("statement")
    df["share"] = (df["total_s"] / df["total_s"].sum()).map("{:.1%}".format)
    table = lambda column: df.nlargest(top, column).to_string(float_format="{:.1f}".format)
    return "\n\n".join([
        f"{len(df)} statements, {df['calls'].sum():,} calls since pg_stat_statements was last reset",
        f"Top {top} by total time:", table("total_s"),
        f"Top {top} by calls:", table("calls"),
        f"Top {top} by mean time:", table("mean_ms"),
    ])


def html(df: pd.DataFrame, source: str, anonymize: bool = False) -> str:
    """Self-contained HTML report: the page aggregates the sampled rows itself so it can be filtered.
    anonymize leaves out the real queries, the only place values appear, so the page can be shared."""
    # not astype("int64"): its unit depends on the parsed resolution (ns, us...)
    ms = lambda s: ((pd.to_datetime(s, utc=True) - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)).tolist()
    nulls = lambda s: s.astype(object).where(s.notna(), None).tolist()
    busy = df.dropna(subset=["pid"]).fillna({"query_seconds": 0, "xact_seconds": 0, "state_seconds": 0})
    statement, statements = pd.factorize(busy["statement"])
    wait, waits = pd.factorize((busy["wait_event_type"] + ": " + busy["wait_event"]).fillna("CPU"))
    state, states = pd.factorize(busy["state"].fillna("?"))
    active = busy[busy["state"] == "active"]
    # real queries of each statement's longest active runs, values included, so they can be EXPLAINed as is;
    # a run is sampled many times with the same text, hence the dedup on it
    top = active.sort_values("query_seconds", ascending=False).drop_duplicates("query").groupby("statement").head(5)
    examples = top.groupby("statement")[["query", "query_seconds"]].apply(lambda g: g.values.tolist())
    samples = df["ts"].drop_duplicates().sort_values()
    data = {
        "source": source,
        "spacing": samples.diff().median().total_seconds() if len(samples) > 1 else 0,
        "samples": ms(samples),
        "statements": statements.tolist(),
        "examples": [] if anonymize else [examples.get(s, []) for s in statements],
        "anonymized": anonymize,
        "waits": waits.tolist(),
        "states": states.tolist(),
        "rows": list(zip(ms(busy["ts"]), statement.tolist(), busy["pid"].astype(int).tolist(), ms(busy["query_start"].fillna(busy["ts"])),
                         busy["query_seconds"].round(3).tolist(), wait.tolist(), state.tolist(), busy["xact_seconds"].round(3).tolist(),
                         busy["state_seconds"].round(3).tolist(), nulls(busy["blocked_by"]))),
    }
    # "<" escaped so no logged query can close or confuse the <script> tag
    payload = json.dumps(data).replace("<", "\\u003c")
    return files(__package__).joinpath("report.html").read_text().replace("__DATA__", payload)
