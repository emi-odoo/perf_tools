"""SD10x — the N+1 family: a query per iteration instead of one batch."""
from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Iterator

from ..astutils import const_str
from ..model import Finding, ModuleCtx, Project, QueryEvent
from ..registry import Checker, register

if TYPE_CHECKING:
    from ..runner import Config


def _query_solvability(ev: QueryEvent) -> int:
    """How easily a query leaves its loop."""
    if ev.fname == "next_by_code":
        return 1
    if ev.fname == "env.ref":
        return 5
    domain = ev.node.args[0] if ev.node.args else None
    if isinstance(domain, ast.List) and not all(
            isinstance(t, (ast.Tuple, ast.List)) and len(t.elts) == 3
            and const_str(t.elts[1]) in ("=", "in") for t in domain.elts):
        return 3  # ranges, child_of, '|': not a plain dict lookup
    return 4 if isinstance(domain, ast.List) or ev.fname == "exists" else 3


def _id_exclusion_domain(call: ast.Call) -> bool:
    """True if the call's literal domain contains ('id', '!='/'not in', ...)
    — the smell of a hand-rolled uniqueness check."""
    if not (call.args and isinstance(call.args[0], ast.List)):
        return False
    for term in call.args[0].elts:
        if isinstance(term, (ast.Tuple, ast.List)) and len(term.elts) == 3:
            if const_str(term.elts[0]) == "id" \
                    and const_str(term.elts[1]) in ("!=", "not in"):
                return True
    return False


@register
class LoopQueryChecker(Checker):
    codes = {
        "SD101": ("query-in-loop", "error",
                  "database query inside a loop (N+1)"),
        "SD102": ("write-in-loop", "error",
                  "record write inside a loop"),
        "SD103": ("query-in-compute", "error",
                  "per-record query in a compute method"),
        "SD104": ("query-in-create-write", "error",
                  "per-record work in a create()/write() override"),
        "SD105": ("query-in-constrains", "error",
                  "per-record query in an @api.constrains method"),
        "SD106": ("raw-sql-in-loop", "info",
                  "raw cr.execute() inside a loop"),
    }
    scores = {"SD101": (4, 4), "SD102": (4, 3), "SD103": (4, 4),
              "SD104": (4, 3), "SD105": (4, 4), "SD106": (2, 3)}
    explain = {
        "SD101": "A search/_read_group/next_by_code/exists/env.ref per loop "
                 "iteration turns "
                 "one operation into N round-trips. Hoist it out: one "
                 "_read_group/search over the whole set, then a dict lookup "
                 "per record.",
        "SD102": "write()/create()/unlink() per iteration (write() is only a "
                 "warning). The 19.0 ORM "
                 "batches the SQL via towrite, but you still pay Python "
                 "overhead per call and defeat no-op skipping when values "
                 "differ per record. Assign to the recordset once, "
                 "or build vals for a single batched call.",
        "SD103": "Compute methods receive the WHOLE recordset — the "
                 "framework already batched for you; one query per record "
                 "un-batches it. Opening a list view fires it per row; "
                 "one _read_group over the whole set does the same work "
                 "in a couple of queries.",
        "SD104": "create() is @model_create_multi and write() always gets "
                 "the full recordset. Per-record queries inside turn one "
                 "batched call into N+1.",
        "SD105": "@api.constrains fires on every create/write. A per-record "
                 "search_count is a full scan per saved record — and if it "
                 "guards uniqueness it is also WRONG under concurrency: "
                 "only the database can guarantee unique. Use "
                 "models.Constraint('UNIQUE (col)').",
        "SD106": "Raw SQL in a loop is flagged for review only: chunked "
                 "batch processing (migrations, _commit_progress crons) is "
                 "legitimate — silence with `# noqa: SD106` — but a "
                 "per-record statement is an N+1 like any other.",
    }

    def _classify(self, ev: QueryEvent) -> str:
        m = ev.method
        if m and m.constrains:
            return "SD105"
        if m and m.is_compute:
            return "SD103"
        if m and ev.klass and ev.klass.is_model \
                and m.name in ("create", "write"):
            return "SD104"
        return "SD101" if ev.kind == "read" else "SD102"

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        for ev in mod.query_events:
            if not ev.in_loop or ev.kind == "flush":
                continue
            if ev.fname == "create" and ev.batched:
                continue  # create([...]) in a loop = chunked batching
            where = ev.method.name if ev.method else "module level"
            if ev.fname == "execute":
                if cfg.enabled("SD106"):
                    yield self.finding(
                        "SD106", mod, ev.node,
                        f"raw cr.execute() inside a loop in "
                        f"{where}() — fine if it processes a batch "
                        f"per iteration, an N+1 if it runs per record")
                continue
            specific = self._classify(ev)
            generic = "SD101" if ev.kind == "read" else "SD102"
            code = next((c for c in (specific, generic) if cfg.enabled(c)),
                        None)
            if not code:
                continue
            msg = (f"{ev.fname}() runs once per iteration in {where}()"
                   f"{self._context(specific)}")
            if ev.fname == "env.ref":
                msg += ("; the id is cached but every env.ref() still "
                        "checks that the record exists, with a SELECT")
            elif ev.fname == "next_by_code":
                msg += ("; next_by_code() costs 2 queries per call and has "
                        "no batch API — consider assigning references from "
                        "id after create")
            elif specific == "SD105" and _id_exclusion_domain(ev.node):
                msg += ("; this looks like a hand-rolled uniqueness check — "
                        "it is slow AND race-unsafe; declare "
                        "models.Constraint('UNIQUE (...)') instead")
            if ev.kind == "read":
                yield self.finding(
                    code, mod, ev.node, msg,
                    gravity=3 if ev.fname in ("env.ref", "exists") else None,
                    solvability=_query_solvability(ev))
            else:  # the SQL of write() is grouped at flush
                grouped = ev.fname == "write"
                yield self.finding(
                    code, mod, ev.node, msg, solvability=3,
                    gravity=3 if grouped else None,
                    severity="warning" if grouped and code == "SD102"
                    else None)

    @staticmethod
    def _context(code: str) -> str:
        return {
            "SD103": " — computes are batched over the whole recordset; "
                     "batch with one _read_group instead",
            "SD104": " — create/write receive the full batch; one query "
                     "here means N+1 per call",
            "SD105": " — constraints fire on every save",
            "SD101": " — hoist one batched query out of the loop",
            "SD102": " — assign to the whole recordset / build one batch",
        }.get(code, "")


@register
class FlushInLoopChecker(Checker):
    codes = {
        "SD107": ("flush-in-loop", "warning",
                  "cache flush/invalidation inside a loop"),
    }
    scores = {"SD107": (3, 3)}
    explain = {
        "SD107": "flush_*() forces every pending write to SQL and "
                 "invalidate_*() empties the cache the prefetcher just "
                 "filled. Called once per iteration they turn the ORM's "
                 "batched towrite/prefetch machinery back into one "
                 "round-trip per record — the next field access after an "
                 "invalidate re-fetches everything. Hoist the call out of "
                 "the loop, or narrow it (flush_model/flush_recordset with "
                 "fnames) if an in-loop barrier is genuinely required.",
    }

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        if not cfg.enabled("SD107"):
            return
        for ev in mod.query_events:
            if ev.kind != "flush" or not ev.in_loop:
                continue
            where = ev.method.name if ev.method else "module level"
            yield self.finding(
                "SD107", mod, ev.node,
                f"{ev.fname}() runs once per iteration in {where}() — it "
                f"defeats write batching and prefetch; hoist it out of the "
                f"loop or narrow it to the records/fields that need it")


@register
class RecordByRecordChecker(Checker):
    codes = {
        "SD108": ("browse-in-loop", "warning",
                  "browse(id) in a loop, then its fields are read"),
        "SD109": ("message-in-loop", "info",
                  "message or email sent once per iteration"),
        "SD110": ("report-in-loop", "info",
                  "report rendered once per iteration"),
    }
    scores = {"SD108": (4, 4), "SD109": (3, 2), "SD110": (4, 2)}
    explain = {
        "SD108": "A record only prefetches the records it was browsed with. "
                 "Browsed one by one, each fetches its own fields: one query "
                 "per iteration. Browse all the ids once before the loop and "
                 "iterate over the result, or use "
                 "browse(id).with_prefetch(ids).",
        "SD109": "Each message computes its followers, access rights and "
                 "notifications: dozens of queries. Info-level because one "
                 "message per record is often the requirement. Otherwise use "
                 "_message_log_batch(), or one send_mail_batch() for the "
                 "whole list.",
        "SD110": "Each render starts wkhtmltopdf, which takes seconds. Pass "
                 "all the ids to one _render_qweb_pdf() when a single file is "
                 "enough, or render from a cron.",
    }
    MESSAGES = {"message_post", "message_post_with_source", "message_notify",
                "send_mail"}
    REPORTS = {"_render_qweb_pdf", "_render_qweb_html", "_render_qweb_text"}

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        for node, _klass, _method in mod.browse_in_loop:
            yield self.finding("SD108", mod, node,
                               "browse() one id at a time, then reads its "
                               "fields — nothing is prefetched, so one query "
                               "per iteration; browse all the ids before the "
                               "loop")
        for call in mod.calls:
            code = ("SD109" if call.name in self.MESSAGES else
                    "SD110" if call.name in self.REPORTS else None)
            if code and not call.is_function and mod.loop_depth[
                    call.node.lineno, call.node.col_offset]:
                yield self.finding(
                    code, mod, call.node,
                    f"{call.name}() runs once per iteration in "
                    f"{call.method.name}()")
