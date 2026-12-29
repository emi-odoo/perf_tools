"""Checker base class and the registration machinery.

Built-in checks live in perf_lint.checks; external ones are loaded with
--plugin and use exactly the same API:

    from perf_lint import Checker, register

    @register
    class MyCheck(Checker):
        codes = {"X901": ("my-check", "warning", "one-line summary")}

        def check_module(self, mod, project, cfg):
            yield self.finding("X901", mod, some_ast_node)
"""
from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, Iterable

from .model import DataFile, DataNode, Finding, ModuleCtx, Project

if TYPE_CHECKING:
    from .runner import Config

#: code -> (kebab-name, severity, one-line summary)
CodeInfo = tuple[str, str, str]

CHECKERS: list[Checker] = []
ALL_CODES: dict[str, CodeInfo] = {}
EXPLAIN: dict[str, str] = {}  # code -> long what/why/fix text
#: code -> (gravity, solvability), before the adjustments of rating.py
SCORES: dict[str, tuple[int, int]] = {}
#: for the codes that declare none
DEFAULT_SCORES = {"error": (4, 3), "warning": (3, 3), "info": (2, 3)}

NOQA_RE = re.compile(r"#\s*noqa(?::\s*(?P<codes>[A-Z0-9, ]+))?", re.I)


def suppressed(finding: Finding, lines: list[str], bare: bool) -> bool:
    return has_noqa(finding.code, lines, finding.line, finding.end_line, bare)


def has_noqa(code: str, lines: list[str], first: int, last: int,
             bare: bool) -> bool:
    """A noqa on ANY physical line of the flagged node suppresses it.

    `bare`: also one without codes, which may be meant for another linter."""
    for lineno in range(first, min(max(first, last), len(lines)) + 1):
        m = NOQA_RE.search(lines[lineno - 1])
        if not m:
            continue
        codes = m.group("codes")
        if not codes:
            if bare:
                return True
            continue
        # the codes may be followed by an explanation
        if code in re.findall(r"[A-Z]+[0-9]+", codes.upper()):
            return True
    return False


def register(cls: type[Checker]) -> type[Checker]:
    """Class decorator: instantiate and enrol a Checker subclass."""
    inst = cls()
    CHECKERS.append(inst)
    ALL_CODES.update(cls.codes)
    EXPLAIN.update(getattr(cls, "explain", {}))
    for code, (_name, severity, _summary) in cls.codes.items():
        SCORES[code] = cls.scores.get(code, DEFAULT_SCORES[severity])
    return cls


class Checker:
    #: code -> (kebab-name, severity, one-line summary)
    codes: dict[str, CodeInfo] = {}
    #: optional: code -> long explanation shown by --explain
    explain: dict[str, str] = {}
    #: optional: code -> (gravity, solvability), each 1-5
    scores: dict[str, tuple[int, int]] = {}

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterable[Finding]:
        """Yield Findings for one analyzed file."""
        return ()

    def check_project(self, project: Project,
                      cfg: Config) -> Iterable[Finding]:
        """Yield Findings needing the cross-file registry (runs once)."""
        return ()

    def finding(self, code: str, mod: ModuleCtx | DataFile,
                node: ast.stmt | ast.expr | DataNode,
                message: str | None = None, *, severity: str | None = None,
                gravity: int | None = None,
                solvability: int | None = None) -> Finding:
        """The keyword arguments replace the defaults of the code."""
        name, sev, summary = ALL_CODES[code]
        col = node.col_offset
        if isinstance(node, ast.AST):  # counted in UTF-8 bytes
            line = mod.lines[node.lineno - 1].encode()
            col = len(line[:col].decode(errors="ignore"))
        return Finding(mod.path, node.lineno, col + 1,
                       code, name, severity or sev, message or summary,
                       node.end_lineno or node.lineno,
                       gravity or SCORES[code][0],
                       solvability or SCORES[code][1], node.col_offset)
