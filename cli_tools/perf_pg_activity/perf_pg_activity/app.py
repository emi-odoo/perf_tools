from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, ScrollableContainer
from textual.widgets import Button, Checkbox, DataTable, Footer, Header, Input, Label, Static, TabbedContent, TabPane

from . import analysis, cli


class PerfPgActivityApp(App):
    TITLE = "pg_stat_activity sampler"
    CSS = """
    .form { height: auto; padding: 1 2 0 2; }
    .form Label { width: 14; padding-top: 1; }
    .form .inline { width: auto; padding: 1 1 0 2; }
    .form Button { margin-left: 2; }
    #host, #db, #session { width: 1fr; }
    #duration, #interval, #top { width: 12; }
    #sessions-title { padding: 1 2 0 2; }
    #sessions-table { height: 1fr; margin: 0 2; }
    #report-box, #stats-box { height: 1fr; margin: 1 2; }
    #report-text, #stats-text { width: auto; }
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("r", "refresh", "Refresh sessions"),
        ("s", "stop", "Stop session"),
        ("d", "delete", "Delete session"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent():
            with TabPane("Sessions", id="sessions"):
                with Horizontal(classes="form"):
                    yield Label("SSH host")
                    yield Input(placeholder="e.g. 12345678@my-project.odoo.com", id="host")
                    yield Label("or local DB", classes="inline")
                    yield Input(placeholder="e.g. mydb", id="db")
                with Horizontal(classes="form"):
                    yield Label("Duration (s)")
                    yield Input("600", type="integer", id="duration")
                    yield Label("Interval (s)", classes="inline")
                    yield Input("0.05", type="number", id="interval")
                    yield Button("Start", id="start", variant="primary")
                    yield Button("pg_stat_statements", id="stats")
                yield Label("Sessions (Enter: analyze, fetching it if needed)", id="sessions-title")
                yield DataTable(id="sessions-table", cursor_type="row", zebra_stripes=True)
            with TabPane("Analyze", id="analyze"):
                with Horizontal(classes="form"):
                    yield Label("Session")
                    yield Input(placeholder="session id or CSV path (default: the last session started)", id="session")
                    yield Label("Top", classes="inline")
                    yield Input("20", type="integer", id="top")
                    yield Button("Fetch again", id="fetch")
                    yield Button("HTML report", id="report")
                    yield Checkbox("Anonymized", id="anonymize", tooltip="leave the real queries, with their values, out of the report so it can be shared")
                with ScrollableContainer(id="report-box"):
                    yield Static(id="report-text")
            with TabPane("Stats", id="stats-tab"):
                with ScrollableContainer(id="stats-box"):
                    yield Static("Fill in the SSH host or local DB in the Sessions tab and press pg_stat_statements", id="stats-text")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Session", "Started", "Target", "Ends", "Status")
        self.action_refresh()

    def check_action(self, action: str, parameters: tuple) -> bool:
        # s / d act on the highlighted session: only where the table is shown
        return action not in ("stop", "delete") or self.query_one(TabbedContent).active == "sessions"

    def target(self) -> tuple[str | None, str | None] | None:
        host, db = (self.query_one(f"#{i}", Input).value.strip() or None for i in ("host", "db"))
        if bool(host) == bool(db):
            self.notify("Enter either an SSH host or a local database", severity="error")
            return None
        return host, db

    def selected(self) -> str | None:
        table = self.query_one(DataTable)
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value if table.row_count else None

    @work(thread=True, exclusive=True, group="refresh")
    def action_refresh(self) -> None:
        sessions = cli.load_sessions()
        # status asks the server about each session that should still run: done off the UI thread
        rows = [(session, s, cli.status(session, s)) for session, s in sorted(sessions.items(), reverse=True)]
        self.call_from_thread(self.show_sessions, rows)

    def show_sessions(self, rows: list) -> None:
        table = self.query_one(DataTable)
        selected = self.selected()
        table.clear()
        colors = {"running": "green", "stopped": "red", "done": ""}
        for session, s, status in rows:
            started = datetime.strptime(session + "+0000", "%Y%m%dT%H%M%S%z").astimezone()
            table.add_row(session, f"{started:%Y-%m-%d %H:%M:%S}", cli.target(s), f"{datetime.fromtimestamp(s['end']):%H:%M:%S}",
                          Text(status, style=colors[status]), key=session)
        if selected in table.rows:
            table.move_cursor(row=table.get_row_index(selected))

    @work(thread=True)
    def call(self, function, *args) -> None:
        """Run a blocking cli function, notify its message or failure, then refresh the sessions."""
        try:
            self.notify(function(*args))
        except cli.Failed as e:
            self.notify(str(e), severity="error")
        self.action_refresh()

    @on(Button.Pressed, "#start")
    @on(Input.Submitted, "#sessions Input")
    def start(self) -> None:
        try:
            duration, interval = (t(self.query_one(f"#{i}", Input).value) for t, i in ((int, "duration"), (float, "interval")))
        except ValueError:
            duration = interval = 0
        if duration <= 0 or interval <= 0:
            self.notify("Duration and interval must be positive numbers", severity="error")
        elif target := self.target():
            self.notify("Starting the sampler…")
            self.call(cli.start, *target, duration, interval)

    def action_stop(self) -> None:
        if session := self.selected():
            self.call(cli.stop, session)

    def action_delete(self) -> None:
        if session := self.selected():
            self.call(cli.clean, session)

    @on(Button.Pressed, "#stats")
    def start_stats(self) -> None:
        if target := self.target():
            self.query_one("#stats-text", Static).update("Reading pg_stat_statements…")
            self.query_one(TabbedContent).active = "stats-tab"
            self.stats(*target)

    @work(thread=True, exclusive=True, group="stats")
    def stats(self, host: str | None, db: str | None) -> None:
        try:
            text = analysis.statements_report(cli.stats(host, db), self.top())
        except cli.Failed as e:
            text = Text(str(e), style="red")
        self.call_from_thread(self.query_one("#stats-text", Static).update, text)

    @on(DataTable.RowSelected)
    def open_session(self, event: DataTable.RowSelected) -> None:
        session = self.query_one("#session", Input)
        session.value = event.row_key.value
        # otherwise the hidden tab's focus moves to its next widget, which switches back to that tab
        session.focus()
        self.query_one(TabbedContent).active = "analyze"
        self.analyze()

    def top(self) -> int:
        return int(self.query_one("#top", Input).value or 20)

    @on(Input.Submitted, "#analyze Input")
    def analyze(self) -> None:
        self.load(False)

    @on(Button.Pressed, "#fetch")
    def fetch_again(self) -> None:
        self.load(True)

    def load(self, fetch: bool) -> None:
        self.query_one("#report-box").loading = True
        self.load_worker(self.query_one("#session", Input).value.strip() or None, fetch, self.top())

    @work(thread=True, exclusive=True, group="load")
    def load_worker(self, name: str | None, fetch: bool, top: int) -> None:
        self.df = None
        try:
            self.file, notes = cli.fetch(name) if fetch else cli.session_file(name)
            for note in notes:
                self.notify(note, severity="warning" if "partial" in note or "error" in note else "information", timeout=10)
            self.df = analysis.load(self.file)
            text = analysis.report(self.df, top)
        except Exception as e:
            text = Text(str(e), style="red")
        self.call_from_thread(self.show_report, text)
        self.action_refresh()

    def show_report(self, text) -> None:
        self.query_one("#report-box").loading = False
        self.query_one("#report-text", Static).update(text)

    @on(Button.Pressed, "#report")
    def report(self) -> None:
        if getattr(self, "df", None) is None:
            self.notify("Analyze a session first", severity="error")
            return
        self.notify(f"Report saved to {cli.open_html(self.df, self.file, self.query_one(Checkbox).value)}")
