"""SD20x — asking the ORM the wrong way."""
from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Iterator

from ..astutils import const_str
from ..constants import SEARCHY
from ..model import Finding, ModuleCtx, Project
from ..registry import Checker, register

if TYPE_CHECKING:
    from ..runner import Config


def _truth_tested(tree: ast.Module) -> Iterator[ast.expr]:
    """Yield expressions whose value is used ONLY as a boolean.

    Deliberately conservative: `x or default` and `while (r := search())`
    also truth-test their operand but keep the value, so suggesting
    limit=1 there could change behavior — those shapes are not yielded."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.While, ast.IfExp)):
            yield node.test
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            yield node.operand
        elif isinstance(node, ast.Assert):
            yield node.test
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "bool" and node.args):
            yield node.args[0]
        elif isinstance(node, ast.comprehension):
            yield from node.ifs


@register
class OrmMisuseChecker(Checker):
    codes = {
        "SD201": ("unbounded-search-all", "warning",
                  "search([]) loads every record of the model"),
        "SD202": ("filtered-after-search", "warning",
                  ".filtered() on a search() result — filter in the domain"),
        "SD203": ("len-search", "warning",
                  "len(search(...)) — use search_count() / _read_group"),
        "SD204": ("sorted-after-search", "info",
                  ".sorted() on a search() result — sort in the query with "
                  "order="),
        "SD205": ("search-for-existence", "warning",
                  "search() used as a truth test without limit=1"),
        "SD206": ("sliced-search", "warning",
                  "search(...)[0] / [:N] — fetch everything, keep N; pass "
                  "limit= instead"),
        "SD207": ("python-agg-after-search", "warning",
                  "sum()/max()/min() over mapped() on a search() result — "
                  "_read_group does it in one query"),
        "SD208": ("cron-search-no-limit", "info",
                  "search() without limit= in a cron — all rows in one "
                  "transaction"),
        "SD209": ("filtered-join-in-loop", "info",
                  ".filtered() on the loop variable — quadratic; group once "
                  "with grouped()"),
        "SD210": ("write-after-create", "warning",
                  "write() on the record created just before"),
        "SD211": ("union-in-loop", "info",
                  "records |= record in a loop — copies the set each time"),
        "SD212": ("membership-in-loop", "info",
                  "`record in records` in a loop — scans the set each time"),
        "SD213": ("offset-paging", "info",
                  "search(offset=...) in a loop — PostgreSQL still reads the "
                  "skipped rows"),
        "SD214": ("cron-no-progress", "info",
                  "cron writing in a loop without _commit_progress()"),
        "SD215": ("cache-clear", "info",
                  "clear_cache() in a business method — every worker reloads"),
        "SD216": ("set-param", "info",
                  "set_param() outside of the settings — clears the cache of "
                  "every worker"),
        "SD217": ("ormcache-on-recordset", "warning",
                  "@ormcache keyed on a recordset or its ids"),
    }
    scores = {
        "SD201": (3, 3), "SD202": (2, 3), "SD203": (2, 5), "SD204": (1, 4),
        "SD205": (2, 5), "SD206": (2, 5), "SD207": (3, 4), "SD208": (4, 3),
        "SD209": (3, 4), "SD210": (2, 4), "SD211": (2, 4), "SD212": (2, 4),
        "SD213": (3, 3), "SD214": (3, 3), "SD215": (4, 3), "SD216": (4, 3),
        "SD217": (3, 3),
    }
    explain = {
        "SD201": "search([]) with no domain and no limit loads the whole "
                 "table into memory. Push the condition into the domain — "
                 "the DB is a librarian: ask for the shelf, don't carry the "
                 "library home. noqa it for known-tiny tables.",
        "SD202": "Fetching rows and then filtering in Python does the "
                 "database's job in the app server, with all rows loaded "
                 "for nothing. Move the predicate into the search domain.",
        "SD203": "len(search(...)) browses every matching record just to "
                 "count them. search_count() issues a single SELECT "
                 "count(*); _read_group when counting for many parents.",
        "SD204": "Sorting a search() result in Python loads every row and "
                 "sorts in the app server, while order= lets PostgreSQL "
                 "sort — often straight off an index, and combined with "
                 "limit= it never materializes the rest. Info-level "
                 "because a key= lambda may express what SQL cannot.",
        "SD205": "`if search(domain):` fetches EVERY matching row just to "
                 "ask 'is there at least one?'. With limit=1 the database "
                 "stops at the first hit. search_count(domain, limit=1) "
                 "works too and skips creating the recordset.",
        "SD206": "Slicing or indexing a search() result keeps N records "
                 "but the query already fetched ALL of them. limit= (with "
                 "order= when the first match must be a specific one) "
                 "makes PostgreSQL stop early — often straight off an "
                 "index. Only unlimited searches are flagged.",
        "SD207": "sum(records.mapped('amount')) loads every matching row "
                 "into the cache to reduce them to one number. "
                 "_read_group returns the aggregate straight "
                 "from SQL — one query, no rows materialized, and it "
                 "batches over many parents with groupby=.",
        "SD208": "A cron that searches everything there is to do loads the "
                 "whole backlog and handles it in one transaction: long "
                 "locks, and everything is lost if it hits the time limit. "
                 "Search with limit= and call _commit_progress() after "
                 "each batch. Info-level: a domain may already keep the "
                 "set small.",
        "SD209": "for order in orders: lines.filtered(lambda l: l.order_id "
                 "== order) reads every line for every order: 1000 orders "
                 "with 10 lines are 10 million comparisons. "
                 "lines.grouped('order_id') does it in one pass, then "
                 "by_order.get(order). No query is involved, so it only "
                 "matters on large sets.",
        "SD210": "create() then write() on the same record runs the "
                 "overrides, constraints and recomputes twice. Pass "
                 "everything to create().",
        "SD211": "Recordsets are immutable: each |= copies all the previous "
                 "records, so the loop is quadratic. Collect ids in a list "
                 "and browse() them once, or use union(*list). Only matters "
                 "on large sets.",
        "SD212": "`in` compares with the records one by one. Before the loop, "
                 "take `ids = set(records.ids)` and test `record.id in ids`, "
                 "or use the `&` and `-` operators. Only matters on large "
                 "sets.",
        "SD213": "OFFSET 100000 reads and drops 100000 rows, so each page is "
                 "slower than the previous one. Page on the id instead: "
                 "[('id', '>', last_id)] with order='id'. It is also safe "
                 "when the loop changes what the domain matches.",
        "SD214": "Everything runs in one transaction: row locks are kept "
                 "until the end, and a timeout loses all the work. Call "
                 "self.env['ir.cron']._commit_progress() after each batch.",
        "SD215": "Clearing the registry cache makes every worker compute its "
                 "content again. Expected in create/write/unlink of a "
                 "configuration model, not in something users run all day.",
        "SD216": "Any ir.config_parameter change clears the `stable` cache of "
                 "every worker, and all writers of one key wait for the same "
                 "row. Store counters and last-run dates on a normal model.",
        "SD217": "The cache only hits when the very same set of ids comes "
                 "back, and each new set takes a slot from a useful entry. "
                 "Key it on a single id, or on the fields the result depends "
                 "on.",
    }

    def _write_after_create(self, mod: ModuleCtx) -> Iterator[Finding]:
        events = {id(ev.node): ev for ev in mod.query_events
                  if ev.fname in ("create", "write")}
        for parent in ast.walk(mod.tree):
            for block in ("body", "orelse", "finalbody"):
                stmts = getattr(parent, block, None)
                if not isinstance(stmts, list):  # a lambda, an `x if y else z`
                    continue
                for first, second in zip(stmts, stmts[1:]):
                    if not (isinstance(first, ast.Assign)
                            and isinstance(first.targets[0], ast.Name)
                            and isinstance(second, ast.Expr)):
                        continue
                    created = events.get(id(first.value))
                    written = events.get(id(second.value))
                    if created and created.fname == "create" and written \
                            and written.fname == "write" \
                            and isinstance(written.node.func, ast.Attribute) \
                            and isinstance(written.node.func.value, ast.Name) \
                            and written.node.func.value.id \
                            == first.targets[0].id:
                        yield self.finding(
                            "SD210", mod, written.node,
                            "write() on the record created just before — "
                            "overrides, constraints and recomputes run twice; "
                            "pass these values to create()")

    def _cron_progress(self, mod: ModuleCtx) -> Iterator[Finding]:
        seen: set[int] = set()
        for ev in mod.query_events:
            method = ev.method
            if method and ev.klass and ev.kind == "write" and ev.in_loop \
                    and "cron" in method.name.split("_") \
                    and id(method) not in seen \
                    and not any(isinstance(n, ast.Attribute) and n.attr in (
                        "_commit_progress", "commit", "_notify_progress")
                        for n in ast.walk(method.node)):
                seen.add(id(method))
                yield self.finding(
                    "SD214", mod, ev.node,
                    f"{method.name}() writes in a loop in a single "
                    f"transaction — a timeout loses all the work; call "
                    f"_commit_progress() after each batch")

    def _cache_checks(self, mod: ModuleCtx) -> Iterator[Finding]:
        for ev in mod.query_events:
            if ev.fname in ("clear_cache", "clear_caches") \
                    and not ev.in_loop and ev.klass and ev.klass.is_model \
                    and ev.method and ev.method.name not in (
                        "create", "write", "unlink", "copy", "init",
                        "_register_hook"):
                yield self.finding(
                    "SD215", mod, ev.node,
                    f"{ev.fname}() in {ev.method.name}() — every worker "
                    f"computes the cached values again")
        for call in mod.calls:
            if call.name == "set_param" and call.klass \
                    and call.klass.model not in (
                        "res.config.settings", "ir.config_parameter") \
                    and call.method.name not in ("init", "_register_hook"):
                yield self.finding("SD216", mod, call.node)
        for klass in mod.models:
            for method in klass.methods.values():
                for dec in method.node.decorator_list:
                    if isinstance(dec, ast.Call) and ast.unparse(
                            dec.func).endswith("ormcache") and any(
                            const_str(a) in ("self", "self.ids", "self._ids")
                            for a in dec.args):
                        yield self.finding("SD217", mod, dec)

    def _check_cron(self, mod: ModuleCtx) -> Iterator[Finding]:
        for ev in mod.query_events:
            if ev.fname in SEARCHY and ev.method and ev.klass \
                    and "cron" in ev.method.name.split("_") \
                    and not ev.empty_domain \
                    and not any(kw.arg == "limit" for kw in ev.node.keywords):
                yield self.finding(
                    "SD208", mod, ev.node,
                    f"{ev.fname}() without limit= in {ev.method.name}() — "
                    f"the backlog is processed in one transaction, and lost "
                    f"on a timeout; work by batch and call "
                    f"_commit_progress() after each")

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        for ev in mod.query_events:
            if ev.empty_domain and cfg.enabled("SD201"):
                model = f" of {ev.model}" if ev.model else ""
                yield self.finding(
                    "SD201", mod, ev.node,
                    f"{ev.fname}([]) loads every record{model}; add a "
                    f"domain or limit= — noqa for known-small tables")
        yield from self._write_after_create(mod)
        yield from self._cron_progress(mod)
        yield from self._cache_checks(mod)
        for union in mod.union_in_loop:
            yield self.finding("SD211", mod, union)
        for test in mod.membership_in_loop:
            yield self.finding("SD212", mod, test)
        for ev in mod.query_events:
            if ev.in_loop and ev.fname in SEARCHY and any(
                    kw.arg == "offset" and not isinstance(
                        # an item of the loop: one search each, not pages
                        kw.value, (ast.Constant, ast.Subscript)) for kw in ev.node.keywords):
                yield self.finding("SD213", mod, ev.node)
        if cfg.enabled("SD202"):
            for node, klass, method in mod.filtered_after_search:
                yield self.finding(
                    "SD202", mod, node,
                    ".filtered() on a search() result — push the predicate "
                    "into the search domain so the DB does the filtering")
        if cfg.enabled("SD208"):
            yield from self._check_cron(mod)
        if cfg.enabled("SD209"):
            for node, klass, method in mod.filtered_join:
                yield self.finding(
                    "SD209", mod, node,
                    ".filtered() compares every record with the loop "
                    "variable, at every iteration — group the records once "
                    "before the loop with grouped() and look them up")
        if cfg.enabled("SD203"):
            for node, klass, method in mod.len_search:
                yield self.finding("SD203", mod, node)
        if cfg.enabled("SD204"):
            for node, klass, method in mod.sorted_after_search:
                yield self.finding(
                    "SD204", mod, node,
                    ".sorted() on a search() result — pass order= to "
                    "search() so PostgreSQL sorts (and can use an index)")
        if cfg.enabled("SD205"):
            yield from self._existence_tests(mod)
        if cfg.enabled("SD206"):
            for node, klass, method in mod.search_slice:
                yield self.finding("SD206", mod, node,
                                   self._slice_message(node))
        if cfg.enabled("SD207"):
            for node, klass, method in mod.agg_over_search:
                yield self.finding("SD207", mod, node,
                                   self._agg_message(node))

    @staticmethod
    def _slice_message(node: ast.expr) -> str:
        n = 1
        shape = "[0]"
        if isinstance(node, ast.Subscript) \
                and isinstance(node.slice, ast.Slice) \
                and isinstance(node.slice.upper, ast.Constant) \
                and isinstance(node.slice.upper.value, int):
            n = node.slice.upper.value
            shape = f"[:{n}]"
        return (f"{shape} on an unlimited search() — every matching row "
                f"was fetched to keep {n}; pass limit={n} (and order= if "
                f"which record matters) so the DB stops early")

    @staticmethod
    def _agg_message(node: ast.expr) -> str:
        agg, fname = "sum", None
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                agg = node.func.id
            arg = node.args[0]
            if isinstance(arg, ast.Call) and arg.args:
                fname = const_str(arg.args[0])
        field = f"'{fname}'" if fname else "a field"
        return (f"{agg}() over mapped({field}) on a search() result "
                f"fetches every row to compute one number — "
                f"_read_group with '{fname or '...'}:{agg}' "
                f"returns it in a single query")

    def _existence_tests(self, mod: ModuleCtx) -> Iterator[Finding]:
        unlimited = {
            id(ev.node): ev for ev in mod.query_events
            if ev.fname in SEARCHY
            and not any(kw.arg == "limit" for kw in ev.node.keywords)
        }
        for expr in _truth_tested(mod.tree):
            ev = unlimited.get(id(expr))
            if ev:
                yield self.finding(
                    "SD205", mod, ev.node,
                    f"{ev.fname}() result is only truth-tested — add "
                    f"limit=1 so the DB stops at the first match, or use "
                    f"search_count(..., limit=1)")
