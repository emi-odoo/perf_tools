import argparse
import io
import json
import os
import subprocess
import sys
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
nohup bash -c 'end=$((SECONDS + {duration})); while ((SECONDS < end)) && [ ! -e {session}.stop ]; do echo "COPY ($SQL) TO STDOUT WITH CSV;"; sleep {interval}; done | psql -XAtq' \\
    >> {session}.csv 2> {session}.err < /dev/null &
echo $! > {session}.pid
"""
# succeeds only while the session's sampler runs
ALIVE = "kill -0 $(cat {session}.pid 2>/dev/null) 2>/dev/null"


def load_sessions() -> dict:
    return json.loads(SESSIONS.read_text()) if SESSIONS.exists() else {}


def pick(session: str | None) -> tuple[str, dict]:
    sessions = load_sessions()
    if not sessions:
        sys.exit("No session started yet")
    session = session or max(sessions)
    if session not in sessions:
        sys.exit(f"Unknown session {session}, known: {', '.join(sorted(sessions))}")
    return session, sessions[session]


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


def stop(session: str | None) -> None:
    session, s = pick(session)
    if run(s["host"], s.get("db"), f"cd ~/{REMOTE_DIR} && {ALIVE.format(session=session)} && touch {session}.stop").returncode:
        sys.exit(f"Session {session} is not sampling")
    sessions = load_sessions()
    sessions[session]["end"] = datetime.now(timezone.utc).timestamp()
    SESSIONS.write_text(json.dumps(sessions, indent=2))
    print(f"Session {session} stops after its current sample. Get it with: perf-pg-activity fetch")


def fetch(session: str | None, out: Path | None) -> Path:
    session, s = pick(session)
    host, db = s["host"], s.get("db")
    out = out or DATA_DIR
    out.mkdir(parents=True, exist_ok=True)
    # the .pid file comes along only while the sampler runs: it marks the CSV as partial
    script = f"cd ~/{REMOTE_DIR} && {{ {ALIVE.format(session=session)} || rm -f {session}.pid; }} && tar cz {session}.*"
    result = run(host, db, script, stdout=subprocess.PIPE)
    if result.returncode:
        sys.exit(f"Could not fetch session {session} from {host or 'local'}")
    file = out / f"{session}.csv"
    file.with_suffix(".pid").unlink(missing_ok=True)
    subprocess.run(["tar", "xz", "-C", out], input=result.stdout, check=True)
    if errors := file.with_suffix(".err").read_text():
        print(f"psql reported errors while sampling:\n{errors}", file=sys.stderr)
    left = s["end"] - datetime.now(timezone.utc).timestamp()
    if file.with_suffix(".pid").exists():
        print(f"Session {session} is still sampling for {max(left, 0):.0f} s: this is a partial result, fetch again later for the rest.\n", file=sys.stderr)
    elif left > 0:
        print(f"Session {session} stopped {left:.0f} s before its end: see the errors above.\n", file=sys.stderr)
    print(f"Session {session} of {host or f'local database {db}'} saved to {file}\n", file=sys.stderr)
    return file


def stats(host: str | None, db: str | None) -> pd.DataFrame:
    sql = f"COPY ({analysis.STATEMENTS_SQL}) TO STDOUT WITH CSV HEADER"
    result = run(host, db, f'psql -XAtqc "{sql}"', stdout=subprocess.PIPE)
    if result.returncode:
        sys.exit("Could not read pg_stat_statements: is the extension installed in this database (psql -c '\\dx')?")
    return pd.read_csv(io.BytesIO(result.stdout))


def clean(targets: list[str], everything: bool) -> None:
    sessions = load_sessions()
    for session in sorted(sessions) if everything else targets:
        if session not in sessions:
            print(f"Unknown session {session}", file=sys.stderr)
            continue
        host, db = sessions[session]["host"], sessions[session].get("db")
        # a running sampler would keep writing to the deleted file
        code = run(host, db, f"cd ~/{REMOTE_DIR} 2>/dev/null || exit 0; {ALIVE.format(session=session)} && exit 3; rm -f {session}.*").returncode
        if code == 3:
            print(f"Session {session} is still sampling: stop it or clean it once it is done", file=sys.stderr)
            continue
        for path in [*DATA_DIR.glob(f"{session}.*"), DATA_DIR / "reports" / f"{session}.html"]:
            path.unlink(missing_ok=True)
        if code:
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
    stop_parser = commands.add_parser("stop", help="stop a session's sampler before its end")
    stop_parser.add_argument("session", nargs="?", help="session id (default: the last one started)")
    fetch_parser = commands.add_parser("fetch", help="download a session and analyze it")
    fetch_parser.add_argument("session", nargs="?", help="session id (default: the last one started)")
    fetch_parser.add_argument("-o", "--output", type=Path, help=f"directory to save the session's files in (default: {DATA_DIR})")
    analyze_parser = commands.add_parser("analyze", help="analyze a session or CSV, fetching the session first if needed")
    analyze_parser.add_argument("target", nargs="?", help="session id or CSV file (default: the last session started)")
    commands.add_parser("list", help="list the sessions started")
    clean_parser = commands.add_parser("clean", help="delete sessions' files and report, locally and where they were sampled")
    clean_target = clean_parser.add_mutually_exclusive_group(required=True)
    clean_target.add_argument("sessions", nargs="*", default=[], help="session ids")
    clean_target.add_argument("--all", action="store_true", help="every session not sampling")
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
    if args.command == "stop":
        return stop(args.session)
    if args.command == "list":
        now = datetime.now(timezone.utc).timestamp()
        for session, s in sorted(load_sessions().items()):
            # only sessions that should still run are checked: a sampler that died is told apart from a running one
            status = "done" if s["end"] <= now else "running" if not run(s["host"], s.get("db"), f"cd ~/{REMOTE_DIR} && {ALIVE.format(session=session)}").returncode else "stopped"
            print(session, s["host"] or f"local:{s['db']}", status)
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
            # a .pid file: fetched while still sampling, so there is more now
            if not file.exists() or file.with_suffix(".pid").exists():
                file = fetch(args.target, None)
    df = analysis.load(file)
    if not args.html:
        return print(analysis.report(df, args.top))
    path = DATA_DIR / "reports" / f"{file.stem}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(analysis.html(df, file.name))
    print(f"Report saved to {path}")
    # The browser would inherit our terminal and print its own log lines on it.
    subprocess.Popen([sys.executable, "-m", "webbrowser", path.as_uri()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
