"""Rendering: text/json reports, --list-checks, --explain."""
from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING, Any

from .constants import SEVERITIES
from .model import Finding
from .registry import ALL_CODES, EXPLAIN, SCORES

if TYPE_CHECKING:
    from .runner import Config

COLORS = {"error": "\033[31m", "warning": "\033[33m", "info": "\033[36m"}
PRIORITIES = ("fix now", "plan", "quick win", "low")
RESET, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"


def _display(path: str) -> str:
    rel = os.path.relpath(path)
    return path if rel.startswith("..") else rel


def render_text(findings: list[Finding], n_suppressed: int,
                color: bool) -> None:
    def c(code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if color else text

    for f in sorted(findings, key=lambda f: (
            -f.gravity, -f.solvability, f.sort_key())):
        # path:line:col must stay one uninterrupted token (no ANSI codes
        # inside it) so terminals recognize it as a clickable file link
        loc = c(BOLD, f"{_display(f.path)}:{f.line}:{f.col}")
        sev = c(COLORS[f.severity], f.severity)
        print(f"{loc} {c(BOLD, f.code)} {c(DIM, f.name)} {sev} "
              f"G{f.gravity} S{f.solvability} {f.message}")
    if findings:
        print()
    counts = {s: sum(1 for f in findings if f.severity == s)
              for s in SEVERITIES}
    parts = [f"{n} {s}" for s, n in counts.items() if n]
    summary = f"{len(findings)} finding(s)" + (
        f" ({', '.join(parts)})" if parts else "")
    if n_suppressed:
        summary += f", {n_suppressed} suppressed by noqa"
    print(summary)
    if findings:
        print(", ".join(
            f"{n} {p}" for p in PRIORITIES
            if (n := sum(f.priority == p for f in findings))))


def render_json(findings: list[Finding], n_suppressed: int) -> None:
    print(json.dumps({
        "findings": [{**{k: v for k, v in vars(f).items() if k != "offset"},
                      "priority": f.priority} for f in findings],
        "suppressed": n_suppressed,
    }, indent=2))


def render_scores(scores: list[dict[str, Any]], total: int,
                  color: bool) -> None:
    def c(code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if color else text

    print(f"{'SCORE':>7} {'OWN':>6}  METHOD")
    for s in scores:
        print(f"{s['score']:>7} {s['own']:>6}  {c(BOLD, s['method'])}  "
              f"{_display(s['path'])}:{s['line']}")
        _render_costs(s["top"], 1, color)
    print(f"\n{len(scores)} of {total} method(s) with a cost")


def _render_costs(costs: list[dict[str, Any]], skip: int, color: bool) -> None:
    for t in costs:
        loops = f" in {t['loops']} loop(s)" if t["loops"] else ""
        via = " > ".join(t["chain"][skip:] + [t["what"]])
        where = f"  {_display(t['path'])}:{t['line']}" if t["path"] else ""
        line = f"{t['cost']:>14}  {via}{loops}{where}"
        print(f"{DIM}{line}{RESET}" if color else line)


def render_flow(flow: dict[str, Any], color: bool) -> None:
    fields = f" ({', '.join(flow['fields'])})" if flow["fields"] else ""
    print(f"{flow['method']}{fields}  score {flow['score']}")
    for group in flow["groups"]:
        note = f"  {group['note']}" if group["note"] else ""
        print(f"{group['score']:>7}  {group['why']}{note}")
        _render_costs(group["top"], 0, color)
    unresolved = flow["unresolved"]
    if unresolved["writes"]:
        print(f"not followed: {unresolved['writes']} write()/create() call(s) "
              f"whose fields are not literal")
    if unresolved["depends"]:
        print(f"not resolved: {len(unresolved['depends'])} depends path(s), "
              f"e.g. {unresolved['depends'][0]}")


def render_field_ranking(method: str, rows: list[dict[str, Any]],
                         total: int) -> None:
    print(f"{method}: cost by written field (details: --fields NAME)\n")
    print(f"{'SCORE':>7}  {'FIELD':<32} MOST EXPENSIVE PART")
    for row in rows:
        why = row["groups"][0]
        print(f"{row['score']:>7}  {row['field']:<32} {why['why']}: "
              f"{why['score']}" + (f"  {why['note']}" if why["note"] else ""))
    print(f"\n{len(rows)} of {total} writable field(s)")


def list_checks(cfg: Config) -> None:
    print(f"{'CODE':<7} {'ON':<4} {'SEVERITY':<9} G S {'NAME':<32} SUMMARY")
    for code in sorted(ALL_CODES):
        name, sev, summary = ALL_CODES[code]
        on = "on" if cfg.enabled(code) else "off"
        gravity, solvability = SCORES[code]
        print(f"{code:<7} {on:<4} {sev:<9} {gravity} {solvability} "
              f"{name:<32} {summary}")


def explain(code: str) -> int:
    code = code.upper()
    if code not in ALL_CODES:
        print(f"unknown check: {code}", file=sys.stderr)
        return 2
    name, sev, summary = ALL_CODES[code]
    gravity, solvability = SCORES[code]
    print(f"{code} ({name}, {sev}, gravity {gravity}/5, "
          f"solvability {solvability}/5)\n\n{summary}\n")
    if code in EXPLAIN:
        print(EXPLAIN[code])
    return 0
