"""Raw SQL: shapes PostgreSQL cannot run fast, and locks others wait for."""
from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, Iterator

from ..model import Finding, ModuleCtx, Project
from ..registry import Checker, register

if TYPE_CHECKING:
    from ..runner import Config

#: all upper or all lower case: "Select a partner" is a sentence
SQL_RE = re.compile(r"\s*(SELECT|WITH|UPDATE|DELETE|INSERT|LOCK"
                    r"|select|with|update|delete|insert|lock)\s")
SELECT_STAR_RE = re.compile(
    r"(?P<exists>\bEXISTS\s*\(\s*)?\bSELECT\s+\*.*?\bFROM\s+"
    r"(?P<table>[^\s,;)]+)", re.I | re.S)
CTE_RE = re.compile(r"(\w+)\s+AS\s+(?:(?:NOT\s+)?MATERIALIZED\s+)?\(", re.I)
NOT_IN_RE = re.compile(r"\bNOT\s+IN\s*\(\s*SELECT\b", re.I)
FUNCTION_RE = re.compile(
    r"\b(?:WHERE|AND|OR)\s+(?P<expr>"
    r"(?:lower|upper|date|date_trunc|to_char|coalesce)\s*\([^()]*[a-z_][^()]*\)"
    r"|[\w.]+::date)\s*(?:=|<|>|IN\b|LIKE\b|BETWEEN\b)", re.I)
#: what the AND of a function condition belongs to: a filter, or a CASE
CLAUSE_RE = re.compile(r"\b(WHERE|ON|WHEN|SELECT|HAVING)\b", re.I)
LOCK_TABLE_RE = re.compile(r"\bLOCK\s+TABLE\b", re.I)
FOR_UPDATE_RE = re.compile(
    r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b(?!.*\b(?:NOWAIT|SKIP\s+LOCKED)\b)",
    re.I | re.S)


def _sql_strings(tree: ast.Module) -> Iterator[tuple[ast.expr, str]]:
    """String literals that look like a statement, {} for f-string values."""
    skip: set[int] = set()
    for node in ast.walk(tree):  # parents first
        if id(node) in skip:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skip.add(id(node.value))  # a docstring
        elif isinstance(node, ast.JoinedStr):
            skip.update(map(id, node.values))
            text = "".join(str(v.value) if isinstance(v, ast.Constant)
                           else "{}" for v in node.values)
            if SQL_RE.match(text):
                yield node, text
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and SQL_RE.match(node.value):
            yield node, node.value


@register
class SqlChecker(Checker):
    codes = {
        "SD701": ("sql-select-star", "info", "SELECT * from a table"),
        "SD702": ("sql-not-in-subquery", "warning",
                  "NOT IN (SELECT ...) — use NOT EXISTS"),
        "SD703": ("sql-function-on-column", "info",
                  "SQL condition on a function of a column — a plain index is "
                  "not used"),
        "SD704": ("sql-lock-table", "warning",
                  "LOCK TABLE — everyone using the table waits"),
        "SD705": ("sql-for-update-waits", "info",
                  "FOR UPDATE without NOWAIT or SKIP LOCKED"),
    }
    scores = {"SD701": (2, 4), "SD702": (3, 4), "SD703": (3, 3),
              "SD704": (4, 2), "SD705": (3, 4)}
    explain = {
        "SD701": "SELECT * also reads the columns nobody uses, including "
                 "large texts and JSON stored out of the row. List the "
                 "columns.",
        "SD702": "PostgreSQL cannot turn NOT IN into an anti-join, because of "
                 "NULLs: at best it hashes the sub-query, at worst it scans "
                 "its result for each row. It also returns nothing as soon as "
                 "the sub-query yields one NULL. Use NOT EXISTS.",
        "SD703": "An index on `name` does not serve `lower(name) = ...`. "
                 "Create an index on the same expression, or rewrite the "
                 "condition on the bare column: `date(x) = d` becomes "
                 "`x >= d AND x < d + 1`.",
        "SD704": "The lock is held until the transaction ends. Lock the rows "
                 "you need with FOR UPDATE, or use an advisory lock.",
        "SD705": "The query waits as long as another transaction holds the "
                 "rows, with a worker blocked. NOWAIT fails at once so you "
                 "can tell the user, SKIP LOCKED takes the free rows (for "
                 "queues). Info-level: waiting is sometimes what you want.",
    }

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        for node, sql in _sql_strings(mod.tree):
            local = {name.lower() for name in CTE_RE.findall(sql)}
            for m in SELECT_STAR_RE.finditer(sql):
                table = m["table"]
                if not m["exists"] and not table.startswith("(") \
                        and table.lower() not in local:
                    yield self.finding("SD701", mod, node,
                                       f"SELECT * FROM {table} — list the "
                                       f"columns you need")
                    break
            if NOT_IN_RE.search(sql):
                yield self.finding("SD702", mod, node)
            for m in FUNCTION_RE.finditer(sql):
                clause = CLAUSE_RE.findall(sql[:m.start("expr")])
                if not clause or clause[-1].upper() not in ("WHERE", "ON"):
                    continue
                yield self.finding(
                    "SD703", mod, node,
                    f"condition on {' '.join(m['expr'].split())} — a plain "
                    f"index on the column is not used")
                break
            if LOCK_TABLE_RE.search(sql):
                yield self.finding("SD704", mod, node)
            if FOR_UPDATE_RE.search(sql):
                yield self.finding("SD705", mod, node)
