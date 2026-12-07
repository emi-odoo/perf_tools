import argparse
import io
import json
import os
import subprocess
import sys
import webbrowser
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import analysis

DATA_DIR = Path.home() / ".perf-pg-activity"
SESSIONS = DATA_DIR / "sessions.json"
REMOTE_DIR = "perf-pg-activity"

# nohup + all streams redirected: the sampler outlives the SSH session, which returns at once.
# One psql reads all the samples: a connection per sample would cost more than a 50 ms interval.
START_SCRIPT = """set -e
psql -XAtqc 'SELECT 1' > /dev/null
mkdir -p ~/{dir} && cd ~/{dir}
echo {header} > {session}.csv
export SQL="{sql}"
nohup bash -c 'end=$((SECONDS + {duration})); while ((SECONDS < end)); do echo "COPY ($SQL) TO STDOUT WITH CSV;"; sleep {interval}; done | psql -XAtq' \\
    >> {session}.csv 2>> errors.log < /dev/null &
"""


def load_sessions() -> dict:
    return json.loads(SESSIONS.read_text()) if SESSIONS.exists() else {}


def run(host: str | None, db: str | None, script: str, **kwargs) -> subprocess.CompletedProcess:
    """Run script on host over SSH, or locally against database db."""
    if db:
        return subprocess.run(["bash", "-s"], input=script.encode(), env={**os.environ, "PGDATABASE": db}, **kwargs)
    # BatchMode: fail instead of hanging on a password prompt nobody can answer;
    # accept-new: every odoo.sh build has a new hostname, so trust unseen host keys (changed ones are still refused)
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", host, "bash -s"], input=script.encode(), **kwargs)
    if result.returncode == 255:
        print(f"ssh could not connect to {host}. Check that `ssh {host}` works without any prompt: use the build's "
              "SSH address (odoo.sh: Connect > SSH), and load a passphrase key in ssh-agent.", file=sys.stderr)
    return result


def start(host: str | None, db: str | None, duration: int, interval: float) -> None:
    now = datetime.now(timezone.utc)
    session = f"{now:%Y%m%dT%H%M%S}"
    script = START_SCRIPT.format(dir=REMOTE_DIR, header=",".join(analysis.COLUMNS), session=session, sql=analysis.SQL, duration=duration, interval=interval)
    if run(host, db, script).returncode:
        sys.exit("Could not start the sampler")
    sessions = load_sessions()
    sessions[session] = {"host": host, "db": db, "end": now.timestamp() + duration}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS.write_text(json.dumps(sessions, indent=2))
    print(f"Session {session} sampling {host or f'local database {db}'} for {duration} s into ~/{REMOTE_DIR}/{session}.csv\nGet it with: perf-pg-activity fetch")


def fetch(session: str | None, out: Path | None) -> Path:
    sessions = load_sessions()
    if not sessions:
        sys.exit("No session started yet")
    session = session or max(sessions)
    if session not in sessions:
        sys.exit(f"Unknown session {session}, known: {', '.join(sorted(sessions))}")
    host, db = sessions[session]["host"], sessions[session].get("db")
    out = out or DATA_DIR / f"{session}.csv"
    with out.open("wb") as f:
        if run(host, db, f"cat ~/{REMOTE_DIR}/{session}.csv", stdout=f).returncode:
            out.unlink()
            sys.exit(f"Could not fetch session {session} from {host or 'local'}")
    left = sessions[session]["end"] - datetime.now(timezone.utc).timestamp()
    if left > 0:
        print(f"Session {session} is still sampling for {left:.0f} s: this is a partial result, fetch again later for the rest.\n", file=sys.stderr)
    print(f"Session {session} of {host or f'local database {db}'} saved to {out}\n", file=sys.stderr)
    return out


def stats(host: str | None, db: str | None) -> pd.DataFrame:
    sql = f"COPY ({analysis.STATEMENTS_SQL}) TO STDOUT WITH CSV HEADER"
    result = run(host, db, f'psql -XAtqc "{sql}"', stdout=subprocess.PIPE)
    if result.returncode:
        sys.exit("Could not read pg_stat_statements: is the extension installed in this database (psql -c '\\dx')?")
    return pd.read_csv(io.BytesIO(result.stdout))


def clean(targets: list[str], everything: bool) -> None:
    sessions = load_sessions()
    now = datetime.now(timezone.utc).timestamp()
    for session in sorted(sessions) if everything else targets:
        if session not in sessions:
            print(f"Unknown session {session}", file=sys.stderr)
            continue
        host, db, end = sessions[session]["host"], sessions[session].get("db"), sessions[session]["end"]
        # a running sampler would keep writing to the deleted file
        if end > now:
            print(f"Session {session} is still sampling for {end - now:.0f} s: clean it once it is done", file=sys.stderr)
            continue
        for path in (DATA_DIR / f"{session}.csv", DATA_DIR / "reports" / f"{session}.html"):
            path.unlink(missing_ok=True)
        if run(host, db, f"rm -f ~/{REMOTE_DIR}/{session}.csv").returncode:
            print(f"Session {session}: local files deleted, but not the copy on {host or 'local'}; run clean again later", file=sys.stderr)
            continue
        del sessions[session]
        print(f"Session {session} deleted locally and on {host or f'local database {db}'}")
    SESSIONS.write_text(json.dumps(sessions, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Sample pg_stat_activity of an Odoo instance over SSH and rank the statements that keep the database busy.")
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser("start", help="start sampling the database of HOST in the background and return")
    start_parser.add_argument("-d", "--duration", type=int, default=600, help="seconds to sample (default: 600)")
    start_parser.add_argument("-i", "--interval", type=float, default=0.05, help="seconds between samples (default: 0.05)")
    fetch_parser = commands.add_parser("fetch", help="download a session and analyze it")
    fetch_parser.add_argument("session", nargs="?", help="session id (default: the last one started)")
    fetch_parser.add_argument("-o", "--output", type=Path, help=f"local CSV (default: {DATA_DIR}/<session>.csv)")
    analyze_parser = commands.add_parser("analyze", help="analyze a session or CSV, fetching the session first if needed")
    analyze_parser.add_argument("target", nargs="?", help="session id or CSV file (default: the last session started)")
    commands.add_parser("list", help="list the sessions started")
    clean_parser = commands.add_parser("clean", help="delete sessions' CSV and report, locally and where they were sampled")
    clean_target = clean_parser.add_mutually_exclusive_group(required=True)
    clean_target.add_argument("sessions", nargs="*", default=[], help="session ids")
    clean_target.add_argument("--all", action="store_true", help="every finished session")
    stats_parser = commands.add_parser("stats", help="exact calls and times per statement from pg_stat_statements of HOST")
    for p in (start_parser, stats_parser):
        target = p.add_mutually_exclusive_group(required=True)
        target.add_argument("host", nargs="?", help="SSH host, e.g. 12345678@my-project.odoo.com")
        target.add_argument("--local", metavar="DB", help="use the local database DB instead of an SSH host")
    for p in (fetch_parser, analyze_parser, stats_parser):
        p.add_argument("-n", "--top", type=int, default=20, help="statements to list (default: 20)")
    for p in (fetch_parser, analyze_parser):
        p.add_argument("--html", action="store_true", help=f"write an interactive HTML report to {DATA_DIR}/reports/ and open it")
    args = parser.parse_args()
    if args.command == "start":
        return start(args.host, args.local, args.duration, args.interval)
    if args.command == "list":
        sessions = load_sessions()
        now = datetime.now(timezone.utc).timestamp()
        for session, s in sorted(sessions.items()):
            print(session, s["host"] or f"local:{s['db']}", "running" if s["end"] > now else "done")
        return
    if args.command == "clean":
        return clean(args.sessions, args.all)
    if args.command == "stats":
        return print(analysis.statements_report(stats(args.host, args.local), args.top))
    if args.command == "fetch":
        file = fetch(args.session, args.output)
    else:
        file = Path(args.target).expanduser() if args.target else None
        if not (file and file.is_file()):
            file = DATA_DIR / f"{args.target or max(load_sessions(), default='')}.csv"
            if not file.exists():
                file = fetch(args.target, None)
    df = analysis.load(file)
    if not args.html:
        return print(analysis.report(df, args.top))
    path = DATA_DIR / "reports" / f"{file.stem}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(analysis.html(df, file.name))
    print(f"Report saved to {path}", flush=True)
    # The browser inherits our stdout/stderr and dumps its own log lines on the terminal.
    saved = os.dup(1), os.dup(2)
    with open(os.devnull, "w") as devnull:
        os.dup2(devnull.fileno(), 1)
        os.dup2(devnull.fileno(), 2)
        try:
            webbrowser.open(path.as_uri())
        finally:
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])
