import argparse
import asyncio
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

from rich.bar import Bar
from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal
from textual.suggester import SuggestFromList
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, ListItem, ListView, Select, Static, TabbedContent, TabPane
from textual_plotext import PlotextPlot

from . import analysis

DATA_DIR = Path.home() / ".perf-logs"

# keeps date, time, url, query count, query time and remaining time of werkzeug request lines:
# 2024-03-06 16:15:10,744 43 INFO db werkzeug: 1.2.3.4 - - [06/Mar/2024 16:15:10] "GET /web HTTP/1.0" 200 - 117 0.057 2.290
REMOTE_SCRIPT = r"""zcat -cf {logs} | awk '($12 == "\"POST" || $12 == "\"GET") {{print $1, $2, $13, $17, $18, $19}}'"""

METRICS = {
    "total_time": "Total time",
    "count": "Calls",
    "query_time": "SQL time",
    "remaining_time": "Other time",
    "query_count": "SQL queries",
    "median_time": "Median / call",
    "p75_time": "p75 / call",
    "p90_time": "p90 / call",
}


def fmt(metric: str, value: float) -> str:
    return f"{value:,.0f}" if metric in ("count", "query_count") else analysis.duration(value)
CHART_URLS = 5


def lower(label: str) -> str:
    """Lowercases a label's first word, but not an acronym: "Total time" → "total time", "SQL time" stays."""
    return label[0].lower() + label[1:] if label[1:2].islower() else label


class PerfLogsApp(App):
    TITLE = "Log Analyzer"
    CSS = """
    .form { height: auto; padding: 1 2 0 2; }
    .form Label { width: 14; padding-top: 1; }
    .form Input, .form Select { width: 1fr; }
    .form .inline { width: auto; padding: 1 1 0 2; }
    #analyze Select { width: 24; }
    #from, #to { width: 16; }
    #report { margin-left: 2; }
    #fetch-btn { margin: 1 2; }
    #fetch-status { padding: 0 2; }
    #info { padding: 0 2; color: $text-muted; }
    #fetched-title { padding: 1 2 0 2; }
    #fetched { height: 1fr; margin: 0 2; }
    DataTable, PlotextPlot, #top { height: 1fr; }
    #top { padding: 1 2; }
    """
    BINDINGS = [("q", "quit", "Quit"), ("r", "report", "HTML report"), ("c", "toggle_chart", "Chart: per day / top routes")]
    totals = False

    def __init__(self, file: Path | None = None):
        super().__init__()
        self.file = file

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="analyze" if self.file else "fetch"):
            with TabPane("Fetch", id="fetch"):
                with Horizontal(classes="form"):
                    yield Label("SSH host")
                    yield Input(placeholder="e.g. 12345678@my-project.odoo.com", id="host")
                with Horizontal(classes="form"):
                    yield Label("Remote logs")
                    yield Input("~/logs/odoo.log*", id="logs")
                with Horizontal(classes="form"):
                    yield Label("Save to")
                    yield Input(placeholder=f"{DATA_DIR}/<host>_<today>.log", id="out")
                yield Button("Fetch", id="fetch-btn", variant="primary")
                yield Static(id="fetch-status")
                yield Label("Already fetched (Enter or click to analyze)", id="fetched-title")
                yield ListView(id="fetched")
            with TabPane("Analyze", id="analyze"):
                with Horizontal(classes="form"):
                    yield Label("Log file")
                    yield Input(
                        str(self.file or ""),
                        placeholder="request log fetched from the Fetch tab",
                        suggester=SuggestFromList(map(str, DATA_DIR.glob("*.log"))),
                        id="file",
                    )
                    yield Label("Rank by", classes="inline")
                    yield Select([(label, col) for col, label in METRICS.items()], value="total_time", allow_blank=False)
                with Horizontal(classes="form"):
                    yield Label("From")
                    yield Input(placeholder="YYYY-MM-DD", restrict=r"[0-9-]*", max_length=10, id="from", classes="date")
                    yield Label("To", classes="inline")
                    yield Input(placeholder="YYYY-MM-DD", restrict=r"[0-9-]*", max_length=10, id="to", classes="date")
                    yield Button("HTML report", id="report")
                yield Static(id="info")
                yield DataTable(zebra_stripes=True, cursor_type="row")
                yield PlotextPlot()
                yield Static(id="top")
        yield Footer()

    async def on_mount(self) -> None:
        await self.list_fetched()
        self.query_one(DataTable).add_columns("Route", "Calls", "Total time", "% of time", "SQL time", "Other time", "SQL queries", "Median / call", "p75 / call", "p90 / call")
        if self.file:
            self.load(self.file)

    @on(Button.Pressed, "#fetch-btn")
    @on(Input.Submitted, "#fetch Input")
    def start_fetch(self) -> None:
        host = self.query_one("#host", Input).value.strip()
        if not host:
            self.notify("Enter the SSH host to fetch the logs from", severity="error")
            return
        out = self.query_one("#out", Input).value.strip()
        self.fetch(host, self.query_one("#logs", Input).value.strip(), Path(out).expanduser() if out else DATA_DIR / f"{host}_{date.today()}.log")

    @work(exclusive=True, group="fetch")
    async def fetch(self, host: str, logs: str, out: Path) -> None:
        status = self.query_one("#fetch-status", Static)
        button = self.query_one("#fetch-btn", Button)
        button.disabled = True
        status.update(f"Connecting to {host}…")
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(out.name + ".part")
        # BatchMode: fail instead of hanging on a password prompt nobody can answer;
        # accept-new: every odoo.sh build has a new hostname, so trust unseen host keys (changed ones are still refused)
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", host, "bash -s",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        proc.stdin.write(REMOTE_SCRIPT.format(logs=logs).encode())
        proc.stdin.close()
        stderr = asyncio.create_task(proc.stderr.read())
        lines = 0
        with part.open("wb") as f:
            while chunk := await proc.stdout.read(1 << 16):
                f.write(chunk)
                lines += chunk.count(b"\n")
                status.update(f"Fetching {logs} from {host}… {lines:,} requests")
        errors = (await stderr).decode().strip()
        button.disabled = False
        if await proc.wait() or not lines:
            part.unlink()
            status.update(Text(errors or "No request found in the remote logs", style="red"))
            return
        part.replace(out)
        status.update(f"Saved {lines:,} requests to {out}" + (f"\n{errors}" if errors else ""))
        await self.list_fetched()
        self.open_log(out)

    async def list_fetched(self) -> None:
        fetched = self.query_one("#fetched", ListView)
        await fetched.clear()
        logs = sorted(DATA_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        await fetched.extend(
            ListItem(Label(f"{p.name}  ({datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d %H:%M})"), name=str(p)) for p in logs
        )
        fetched.index = 0

    @on(ListView.Selected, "#fetched")
    def open_fetched(self, event: ListView.Selected) -> None:
        self.open_log(Path(event.item.name))

    def open_log(self, path: Path) -> None:
        file = self.query_one("#file", Input)
        file.value = str(path)
        # otherwise the hidden Fetch tab's focus moves to its next widget, which switches back to that tab
        file.focus()
        self.query_one(TabbedContent).active = "analyze"
        self.load(path)

    @on(Input.Submitted, "#file")
    def load_input(self, event: Input.Submitted) -> None:
        self.load(Path(event.value.strip()).expanduser())

    def load(self, path: Path) -> None:
        self.query_one(DataTable).loading = True
        self.load_worker(path)

    @work(thread=True, exclusive=True, group="load")
    def load_worker(self, path: Path) -> None:
        try:
            daily = analysis.load(path)
        except Exception as e:
            self.call_from_thread(self.notify, f"Cannot analyze {path}: {e}", severity="error")
            daily = None
        self.call_from_thread(self.show, daily)

    def show(self, daily) -> None:
        self.query_one(DataTable).loading = False
        if daily is not None:
            self.daily = daily
            self.rank()

    def date_range(self) -> tuple[str, str] | None:
        """From / To as YYYY-MM-DD ("" for no bound), or None while one is not a full date yet. YYYYMMDD is accepted."""
        try:
            return tuple(str(date.fromisoformat(i.value)) if i.value else "" for i in self.query(".date").results(Input))
        except ValueError:
            return None

    @on(Select.Changed)
    @on(Input.Changed, "#from, #to")
    def rank(self) -> None:
        dates = self.date_range()
        if not hasattr(self, "daily") or dates is None:
            return
        # shows 20261120 as 2026-11-20; setting the value fires Changed again, which ranks
        for field, value in zip(self.query(".date").results(Input), dates):
            if field.value != value:
                field.value = value
                return
        start, end = dates
        metric = self.query_one(Select).value
        daily = analysis.between(self.daily, start, end)
        ranked = analysis.summary(daily).sort_values(metric, ascending=False)
        grand_total = ranked["total_time"].sum()
        self.query_one("#info", Static).update(
            f"{daily['date'].min()} → {daily['date'].max()} · {ranked['count'].sum():,} requests · "
            f"{analysis.duration(grand_total)} of server time · {len(ranked)} routes called more than "
            f"{analysis.MIN_DAILY_CALLS} times on a day"
        )
        table = self.query_one(DataTable)
        table.clear()
        table.add_rows(
            [
                Text(analysis.route(url), style="bold" if i < CHART_URLS else ""),
                *(Text(fmt(col, row[col]), justify="right") for col in ("count", "total_time")),
                Text(f"{row['total_time'] / grand_total:.1%}", justify="right"),
                *(Text(fmt(col, row[col]), justify="right") for col in ("query_time", "remaining_time", "query_count", *analysis.PERCENTILES)),
            ]
            for i, (url, row) in enumerate(ranked.iterrows())
        )
        plot = self.query_one(PlotextPlot)
        plt = plot.plt
        plt.clear_data()
        plt.date_form("Y-m-d")
        plt.title(f"Top {CHART_URLS} routes by {lower(METRICS[metric])}, per day")
        for url in ranked.index[:CHART_URLS]:
            rows = daily[daily["url"] == url].sort_values("date")
            plt.plot(rows["date"].tolist(), rows[metric].tolist(), label=analysis.route(url))
        top = daily.loc[daily["url"].isin(ranked.index[:CHART_URLS]), metric].max()
        if top > 0:
            ticks = [top * i / 4 for i in range(5)]
            plt.yticks(ticks, [fmt(metric, t) for t in ticks])
        plot.refresh()
        # plotext's horizontal bars are uneven at terminal resolution; Rich's are exact to half a character
        bars = Table.grid(padding=(0, 1), expand=True)
        bars.add_column(no_wrap=True, overflow="ellipsis", max_width=60)
        bars.add_column(ratio=1)
        bars.add_column(justify="right")
        top_routes = ranked[metric].head(CHART_URLS)
        for i, (url, value) in enumerate(top_routes.items()):
            if i:
                bars.add_row()  # a grid ignores leading: blank rows space the bars
            bars.add_row(analysis.route(url), Bar(top_routes.max() or 1, 0, value, color="#338ced"), fmt(metric, value))
        title = Text(f"Top {CHART_URLS} routes by {lower(METRICS[metric])}, {daily['date'].min()} → {daily['date'].max()}\n", justify="center")
        self.query_one("#top", Static).update(Group(title, bars))
        plot.display, self.query_one("#top").display = not self.totals, self.totals

    def action_toggle_chart(self) -> None:
        self.totals = not self.totals
        self.rank()

    @on(Button.Pressed, "#report")
    def action_report(self) -> None:
        if not hasattr(self, "daily"):
            self.notify("Load a log file first", severity="error")
            return
        if (dates := self.date_range()) is None:
            self.notify("From / To: use YYYY-MM-DD or YYYYMMDD", severity="error")
            return
        path = write_report(self.daily, Path(self.query_one("#file", Input).value), *dates)
        # The browser would inherit the terminal and print its own log lines over the TUI.
        subprocess.Popen([sys.executable, "-m", "webbrowser", path.as_uri()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.notify(f"Report saved to {path}")


def write_report(daily, log: Path, start: str | None, end: str | None, path: Path | None = None) -> Path:
    path = path or DATA_DIR / "reports" / f"{log.stem}_{start or 'start'}_{end or 'end'}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(analysis.report(daily, log.name, start or None, end or None))
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Odoo request logs over SSH and analyze them.")
    parser.add_argument("file", nargs="?", type=Path, help="request log to open directly in the analyzer")
    parser.add_argument("--report", action="store_true", help="only write the HTML report of FILE and print its path")
    parser.add_argument("--from", dest="start", type=date.fromisoformat, help="first day of the report (YYYY-MM-DD or YYYYMMDD)")
    parser.add_argument("-o", "--output", type=Path, help="where to write the report (default: %s/reports/<log>_<from>_<to>.html)" % DATA_DIR)
    parser.add_argument("--to", dest="end", type=date.fromisoformat, help="last day of the report (YYYY-MM-DD or YYYYMMDD)")
    args = parser.parse_args()
    if not args.report:
        PerfLogsApp(args.file).run()
    elif not args.file:
        parser.error("--report needs a log FILE")
    else:
        start, end = (str(d) if d else None for d in (args.start, args.end))
        print(write_report(analysis.load(args.file), args.file, start, end, args.output))
