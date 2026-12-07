from pathlib import Path

import pandas as pd

COLUMNS = ["ts", "pid", "application_name", "state", "wait_event_type", "wait_event", "xact_seconds", "query_seconds", "query_start", "query"]
SQL = """SELECT now(), pid, application_name, state, wait_event_type, wait_event,
extract(epoch FROM now() - xact_start), extract(epoch FROM now() - query_start), query_start, query
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid() AND state <> 'idle'"""
# literals differ between executions of the same statement, so they are masked to group them
NORMALIZE = [
    (r"'(?:[^']|'')*'", "?"),
    (r"\b\d+(?:\.\d+)?\b", "?"),
    (r"[(\[]\s*\?(?:\s*,\s*\?)*\s*[)\]]", "(?)"),
    (r"\s+", " "),
]


def load(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, parse_dates=["ts", "query_start"])
    statement = df["query"].fillna("")
    for pattern, repl in NORMALIZE:
        statement = statement.str.replace(pattern, repl, regex=True)
    return df.assign(statement=statement.str.strip())


def report(df: pd.DataFrame, top: int) -> str:
    if df.empty:
        return "No busy session was seen: the database was idle at every sample."
    ts = df["ts"].drop_duplicates().sort_values()
    # a sample without busy session writes no row: the smallest gap is the real spacing, and the span gives the sample count
    seconds = ts.diff().min().total_seconds() if len(ts) > 1 else 0
    samples = round((ts.iloc[-1] - ts.iloc[0]).total_seconds() / seconds) + 1 if seconds else len(ts)
    active = df[df["state"] == "active"]
    executions = active.groupby(["pid", "query_start"]).agg(statement=("statement", "first"), seconds=("query_seconds", "max"))
    by_statement = pd.DataFrame({
        # each sample a statement shows up in stands for one interval of database time
        "db_time_s": active.groupby("statement").size() * seconds,
        "executions": executions.groupby("statement").size(),
        "max_s": executions.groupby("statement")["seconds"].max(),
        "lock_waits": active[active["wait_event_type"] == "Lock"].groupby("statement").size(),
    }).fillna(0).sort_values("db_time_s", ascending=False)
    by_statement["share"] = (by_statement["db_time_s"] / by_statement["db_time_s"].sum()).map("{:.1%}".format)
    by_statement.index = by_statement.index.str.slice(0, 160)
    concurrency = active.groupby("ts").size()
    waits = active.fillna({"wait_event_type": "CPU", "wait_event": "-"}).groupby(["wait_event_type", "wait_event"]).size().nlargest(10)
    idle_xact = df[df["state"].str.startswith("idle in transaction", na=False)].groupby("pid").agg(
        seconds=("xact_seconds", "max"), last_statement=("statement", "last")).nlargest(10, "seconds")
    return "\n\n".join([
        f"{df['ts'].min()} → {df['ts'].max()} · {samples} samples every ~{seconds:g} s · "
        f"active sessions: {len(active) / max(samples, 1):.1f} on average, {concurrency.max() if len(concurrency) else 0} at peak",
        f"Top {top} statements by database time (samples × interval):",
        by_statement.head(top).astype({c: int for c in ("executions", "lock_waits")}).to_string(float_format="{:.1f}".format),
        "Wait events of active sessions (CPU = not waiting):",
        waits.to_string(),
        "Longest idle in transaction sessions:",
        idle_xact.to_string(float_format="{:.1f}".format) if len(idle_xact) else "none",
    ])
