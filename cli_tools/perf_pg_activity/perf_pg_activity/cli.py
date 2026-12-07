import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import analysis

DATA_DIR = Path.home() / ".perf-pg-activity"
SESSIONS = DATA_DIR / "sessions.json"
REMOTE_DIR = "perf-pg-activity"

# nohup + all streams redirected: the sampler outlives the SSH session, which returns at once
START_SCRIPT = """set -e
psql -XAtqc 'SELECT 1' > /dev/null
mkdir -p ~/{dir} && cd ~/{dir}
echo {header} > {session}.csv
export SQL="{sql}"
nohup bash -c 'end=$((SECONDS + {duration})); while ((SECONDS < end)); do psql -XAtqc "COPY ($SQL) TO STDOUT WITH CSV"; sleep {interval}; done' \\
    >> {session}.csv 2>> errors.log < /dev/null &
"""


def load_sessions() -> dict:
    return json.loads(SESSIONS.read_text()) if SESSIONS.exists() else {}


def ssh(host: str, script: str, **kwargs) -> subprocess.CompletedProcess:
    # BatchMode: fail instead of hanging on a password prompt nobody can answer
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host, "bash -s"], input=script.encode(), **kwargs)


def start(host: str, duration: int, interval: float) -> None:
    now = datetime.now(timezone.utc)
    session = f"{now:%Y%m%dT%H%M%S}"
    script = START_SCRIPT.format(dir=REMOTE_DIR, header=",".join(analysis.COLUMNS), session=session, sql=analysis.SQL, duration=duration, interval=interval)
    if ssh(host, script).returncode:
        sys.exit("Could not start the sampler")
    sessions = load_sessions()
    sessions[session] = {"host": host, "end": (now.timestamp() + duration)}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS.write_text(json.dumps(sessions, indent=2))
    print(f"Session {session} sampling {host} for {duration} s into ~/{REMOTE_DIR}/{session}.csv\nGet it with: perf-pg-activity fetch")


def fetch(session: str | None, out: Path | None) -> Path:
    sessions = load_sessions()
    if not sessions:
        sys.exit("No session started yet")
    session = session or max(sessions)
    if session not in sessions:
        sys.exit(f"Unknown session {session}, known: {', '.join(sorted(sessions))}")
    host = sessions[session]["host"]
    out = out or DATA_DIR / f"{session}.csv"
    with out.open("wb") as f:
        if ssh(host, f"cat ~/{REMOTE_DIR}/{session}.csv", stdout=f).returncode:
            out.unlink()
            sys.exit(f"Could not fetch session {session} from {host}")
    left = sessions[session]["end"] - datetime.now(timezone.utc).timestamp()
    if left > 0:
        print(f"Session {session} is still sampling for {left:.0f} s: this is a partial result, fetch again later for the rest.\n", file=sys.stderr)
    print(f"Session {session} of {host} saved to {out}\n", file=sys.stderr)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Sample pg_stat_activity of an Odoo instance over SSH and rank the statements that keep the database busy.")
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser("start", help="start sampling the database of HOST in the background and return")
    start_parser.add_argument("host", help="SSH host, e.g. 12345678@my-project.odoo.com")
    start_parser.add_argument("-d", "--duration", type=int, default=600, help="seconds to sample (default: 600)")
    start_parser.add_argument("-i", "--interval", type=float, default=1, help="seconds between samples (default: 1)")
    fetch_parser = commands.add_parser("fetch", help="download a session and analyze it")
    fetch_parser.add_argument("session", nargs="?", help="session id (default: the last one started)")
    fetch_parser.add_argument("-o", "--output", type=Path, help=f"local CSV (default: {DATA_DIR}/<session>.csv)")
    analyze_parser = commands.add_parser("analyze", help="analyze a fetched CSV again")
    analyze_parser.add_argument("file", type=Path)
    commands.add_parser("list", help="list the sessions started")
    for p in (fetch_parser, analyze_parser):
        p.add_argument("-n", "--top", type=int, default=20, help="statements to list (default: 20)")
    args = parser.parse_args()
    if args.command == "start":
        return start(args.host, args.duration, args.interval)
    if args.command == "list":
        sessions = load_sessions()
        now = datetime.now(timezone.utc).timestamp()
        for session, s in sorted(sessions.items()):
            print(session, s["host"], "running" if s["end"] > now else "done")
        return
    file = fetch(args.session, args.output) if args.command == "fetch" else args.file
    print(analysis.report(analysis.load(file), args.top))
