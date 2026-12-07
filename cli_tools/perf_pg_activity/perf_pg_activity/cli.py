import argparse
import io
import json
import os
import subprocess
import sys
import threading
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


SSH_HELP = ("ssh could not connect to {host}. Check that `ssh {host}` works without any prompt: use the build's "
            "SSH address (odoo.sh: Connect > SSH), and load a passphrase key in ssh-agent.")


# the TUI kills these on quit: its worker threads would otherwise keep the process waiting on them
RUNNING: set[subprocess.Popen] = set()
QUITTING = threading.Event()


class Failed(Exception):
    """A command could not do its job; the message says why. The CLI exits with it, the TUI shows it."""


def load_sessions() -> dict:
    return json.loads(SESSIONS.read_text()) if SESSIONS.exists() else {}


def save_sessions(sessions: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS.write_text(json.dumps(sessions, indent=2))


def pick(session: str | None) -> tuple[str, dict]:
    sessions = load_sessions()
    if not sessions:
        raise Failed("No session started yet")
    session = session or max(sessions)
    if session not in sessions:
        raise Failed(f"Unknown session {session}, known: {', '.join(sorted(sessions))}")
    return session, sessions[session]


def run(host: str | None, db: str | None, script: str) -> subprocess.CompletedProcess:
    """Run script on host over SSH, or locally against database db. Output is captured: the TUI owns the terminal."""
    if db:
        cmd, env = ["bash", "-s"], {**os.environ, "PGDATABASE": db}
    else:
        # BatchMode / ConnectTimeout: fail instead of hanging on a password prompt or a host that doesn't answer;
        # accept-new: every odoo.sh build has a new hostname, so trust unseen host keys (changed ones are still refused)
        cmd, env = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=accept-new", host, "bash -s"], None
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as proc:
        RUNNING.add(proc)
        if QUITTING.is_set():
            proc.kill()
        try:
            stdout, stderr = proc.communicate(script.encode())
        finally:
            RUNNING.discard(proc)
    result = subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr.decode().strip())
    if result.returncode == 255 and not db:
        result.stderr = f"{result.stderr}\n{SSH_HELP.format(host=host)}".strip()
    return result


def check(result: subprocess.CompletedProcess, message: str) -> None:
    if result.returncode:
        raise Failed(f"{message}\n{result.stderr}".strip())


def start(host: str | None, db: str | None, duration: int, interval: float) -> str:
    now = datetime.now(timezone.utc)
    session = f"{now:%Y%m%dT%H%M%S}"
    script = START_SCRIPT.format(dir=REMOTE_DIR, header=",".join(analysis.COLUMNS), session=session, sql=analysis.SQL, duration=duration, interval=interval)
    check(run(host, db, script), "Could not start the sampler")
    sessions = load_sessions()
    sessions[session] = {"host": host, "db": db, "end": now.timestamp() + duration}
    save_sessions(sessions)
    return f"Session {session} sampling {target(sessions[session])} for {duration} s into ~/{REMOTE_DIR}/{session}.csv"


def stop(session: str | None) -> str:
    session, s = pick(session)
    result = run(s["host"], s.get("db"), f"cd ~/{REMOTE_DIR} && {ALIVE.format(session=session)} && touch {session}.stop")
    if result.returncode:
        # 255: ssh itself failed, so whether the sampler runs is unknown
        raise Failed(result.stderr if result.returncode == 255 and not s.get("db") else f"Session {session} is not sampling")
    sessions = load_sessions()
    sessions[session]["end"] = datetime.now(timezone.utc).timestamp()
    save_sessions(sessions)
    return f"Session {session} stops after its current sample"


def target(s: dict) -> str:
    return s["host"] or f"local database {s['db']}"


def status(session: str, s: dict) -> str:
    # only sessions that should still run are checked: a sampler that died is told apart from a running one
    if s["end"] <= datetime.now(timezone.utc).timestamp():
        return "done"
    code = run(s["host"], s.get("db"), f"cd ~/{REMOTE_DIR} && {ALIVE.format(session=session)}").returncode
    # 255: ssh itself failed, so whether the sampler runs is unknown
    return "unreachable" if code == 255 and not s.get("db") else "stopped" if code else "running"


def fetch(session: str | None, out: Path | None = None) -> tuple[Path, list[str]]:
    """Download a session, unless it is complete locally; returns its CSV and notes worth showing (psql errors, partial result)."""
    session, s = pick(session)
    out = out or DATA_DIR
    file = out / f"{session}.csv"
    # no .pid file: the sampler had ended when it was fetched, so there is nothing more to get
    if file.exists() and not file.with_suffix(".pid").exists():
        return file, [f"Session {session} already fetched to {file}"]
    out.mkdir(parents=True, exist_ok=True)
    # the .pid file comes along only while the sampler runs: it marks the CSV as partial
    script = f"cd ~/{REMOTE_DIR} && {{ {ALIVE.format(session=session)} || rm -f {session}.pid; }} && tar cz {session}.*"
    result = run(s["host"], s.get("db"), script)
    check(result, f"Could not fetch session {session} from {s['host'] or 'local'}")
    file.with_suffix(".pid").unlink(missing_ok=True)
    subprocess.run(["tar", "xz", "-C", out], input=result.stdout, check=True)
    notes = []
    if errors := file.with_suffix(".err").read_text():
        notes.append(f"psql reported errors while sampling:\n{errors}")
    left = s["end"] - datetime.now(timezone.utc).timestamp()
    if file.with_suffix(".pid").exists():
        notes.append(f"Session {session} is still sampling for {max(left, 0):.0f} s: this is a partial result, fetch again later for the rest.")
    elif left > 0:
        notes.append(f"Session {session} stopped {left:.0f} s before its end: see the errors above.")
    notes.append(f"Session {session} of {target(s)} saved to {file}")
    return file, notes


def session_file(name: str | None) -> tuple[Path, list[str]]:
    """The CSV of a session or a CSV path, fetching the session if it was not, or only partly."""
    file = Path(name).expanduser() if name else None
    return (file, []) if file and file.is_file() else fetch(name)


def open_html(df: pd.DataFrame, file: Path, anonymize: bool = False) -> Path:
    path = DATA_DIR / "reports" / f"{file.stem}{'-anonymized' if anonymize else ''}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(analysis.html(df, file.name, anonymize))
    # The browser would inherit our terminal and print its own log lines on it.
    subprocess.Popen([sys.executable, "-m", "webbrowser", path.as_uri()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def stats(host: str | None, db: str | None) -> pd.DataFrame:
    sql = f"COPY ({analysis.STATEMENTS_SQL}) TO STDOUT WITH CSV HEADER"
    result = run(host, db, f'psql -XAtqc "{sql}"')
    check(result, "Could not read pg_stat_statements: is the extension installed in this database (psql -c '\\dx')?")
    return pd.read_csv(io.BytesIO(result.stdout))


def clean(session: str) -> str:
    sessions = load_sessions()
    if session not in sessions:
        raise Failed(f"Unknown session {session}")
    s = sessions[session]
    # a running sampler would keep writing to the deleted file
    code = run(s["host"], s.get("db"), f"cd ~/{REMOTE_DIR} 2>/dev/null || exit 0; {ALIVE.format(session=session)} && exit 3; rm -f {session}.*").returncode
    if code == 3:
        raise Failed(f"Session {session} is still sampling: stop it or clean it once it is done")
    for path in [*DATA_DIR.glob(f"{session}.*"), *(DATA_DIR / "reports").glob(f"{session}*.html")]:
        path.unlink(missing_ok=True)
    if code:
        raise Failed(f"Session {session}: local files deleted, but not the copy on {s['host'] or 'local'}; run clean again later")
    del sessions[session]
    save_sessions(sessions)
    return f"Session {session} deleted locally and on {target(s)}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Sample pg_stat_activity of an Odoo instance over SSH and rank the statements that keep the database busy. "
                                                 "Without a command, opens the TUI.")
    commands = parser.add_subparsers(dest="command")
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
        group = p.add_mutually_exclusive_group(required=True)
        group.add_argument("host", nargs="?", help="SSH host, e.g. 12345678@my-project.odoo.com")
        group.add_argument("--local", metavar="DB", help="use the local database DB instead of an SSH host")
    for p in (fetch_parser, analyze_parser, stats_parser):
        p.add_argument("-n", "--top", type=int, default=20, help="statements to list (default: 20)")
    for p in (fetch_parser, analyze_parser):
        p.add_argument("--html", action="store_true", help=f"write an interactive HTML report to {DATA_DIR}/reports/ and open it")
        p.add_argument("--anonymize", action="store_true", help="with --html: leave the real queries, with their values, out of the report so it can be shared")
    args = parser.parse_args()
    if getattr(args, "anonymize", False) and not args.html:
        parser.error("--anonymize only applies to the HTML report: add --html")
    if not args.command:
        from .app import PerfPgActivityApp  # Textual is slow to import: only when the TUI is wanted
        return PerfPgActivityApp().run()
    try:
        if args.command == "start":
            return print(f"{start(args.host, args.local, args.duration, args.interval)}\nGet it with: perf-pg-activity fetch")
        if args.command == "stop":
            return print(f"{stop(args.session)}. Get it with: perf-pg-activity fetch")
        if args.command == "list":
            for session, s in sorted(load_sessions().items()):
                print(session, s["host"] or f"local:{s['db']}", status(session, s))
            return
        if args.command == "clean":
            for session in sorted(load_sessions()) if args.all else args.sessions:
                try:
                    print(clean(session))
                except Failed as e:
                    print(e, file=sys.stderr)
            return
        if args.command == "stats":
            return print(analysis.statements_report(stats(args.host, args.local), args.top))
        file, notes = fetch(args.session, args.output) if args.command == "fetch" else session_file(args.target)
    except Failed as e:
        sys.exit(str(e))
    for note in notes:
        print(note + "\n", file=sys.stderr)
    df = analysis.load(file)
    if args.html:
        return print(f"Report saved to {open_html(df, file, args.anonymize)}")
    print(analysis.report(df, args.top))
