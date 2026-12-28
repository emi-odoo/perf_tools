"""Rendering: text/json reports, --list-checks, --explain."""
from __future__ import annotations

import itertools
import json
import os
import shutil
import sys
import textwrap
from typing import TYPE_CHECKING, Any

from .constants import SEVERITIES
from .model import Finding
from .registry import ALL_CODES, EXPLAIN, SCORES

if TYPE_CHECKING:
    from .runner import Config

COLORS = {"error": "\033[31m", "warning": "\033[33m", "info": "\033[36m"}
#: the groups of `perf-lint score model.method`
WHY = {
    "own code": "the method, its overrides and all they call",
    "computes read": "computes of the unstored fields read",
    "recompute": "stored fields that depend on what is written",
    "record lookup": "searches to find the records to recompute",
    "constraints": "@api.constrains on the fields written",
    "inverse": "inverse methods of the fields written",
    "defaults": "default values of the fields not given",
    "ondelete checks": "@api.ondelete methods",
}
SCORE_LEGEND = ("Score: 1 per query, x10 for each loop around it. It ranks "
                "code, it does not count real queries.\n"
                "Solvable: the share of it that the easy fixes (S4-5) would "
                "remove, and what is left.\n"
                "Fix: the share that fixing this line alone would remove, and "
                "how easy it is (S5: easiest).")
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


def _rest(score: int, costs: list[dict[str, Any]], indent: str) -> None:
    rest = score - sum(t["cost"] for t in costs)
    if rest:
        print(f"{indent}{rest:>6}  the rest, in smaller parts")


def _solvable(result: dict[str, Any]) -> str:
    if not result["easy_fixes"]:
        return "no easy fix found"
    percent = _percent(result["solvable"], result["score"], result["after"])
    return f"{percent} solvable (-> {result['after']})"


def _percent(percent: int, before: int, after: int) -> str:
    return "<1%" if not percent and after < before else f"{percent}%"


def render_scores(scores: list[dict[str, Any]], total: int,
                  color: bool) -> None:
    for s in scores:
        print(f"{_c(BOLD, s['method'], color)}  score {s['score']}, "
              f"own code {s['own']}, {_solvable(s)}  "
              f"{_display(s['path'])}:{s['line']}")
        _render_costs(s["top"], s["method"], "", color)
        _rest(s["score"], s["top"], "")
        print()
    print(f"{len(scores)} of {total} method(s) with a cost")
    print(SCORE_LEGEND)


def render_lines(lines: list[dict[str, Any]], total: int) -> None:
    print(f"{'TOTAL':>8} {'METHODS':>7}  S  LINE")
    for row in lines:
        print(f"{row['total']:>8} {row['methods']:>7}  "
              f"{row['solvability'] or '-'}  {_display(row['path'])}:"
              f"{row['line']}  {', '.join(row['what'])}\n{'':>21}worst: "
              f"{row['worst']['cost']} in {row['worst']['method']}")
    print(f"\n{len(lines)} of {total} line(s) with a cost\n"
          "Total: what the line adds to the scores of all the methods that "
          "reach it.\nS: solvability, 5 is the easiest, - without a finding.")


def _c(code: str, text: str, color: bool) -> str:
    return f"{code}{text}{RESET}" if color else text


def _short_chain(chain: list[str]) -> str:
    """a.b.run > a.b.stop > c.go becomes a.b.run > .stop > c.go"""
    steps, owner = [], ""
    for step in chain:
        model, dot, name = step.rpartition(".")
        steps.append(f".{name}" if dot and model == owner else step)
        owner = model
    return " > ".join(steps)


def _render_costs(costs: list[dict[str, Any]], root: str, indent: str,
                  color: bool) -> None:
    """The costs, those reached by the same calls together."""
    for chain, group in itertools.groupby(costs, key=lambda t: t["chain"]):
        for t in group:
            loops = {0: "", 1: " in a loop"}.get(
                t["loops"], f" in {t['loops']} nested loops")
            where = (f"  {_display(t['path'])}:{t['line']}" if t["path"]
                     else "  (the ORM itself)")
            fix = (f"  fix: -{_percent(t['gain'], t['cost'], t['after'])}, "
                   f"S{t['solvability']}" if t["solvability"] else "")
            print(f"{indent}{t['cost']:>6}  "
                  f"{_c(BOLD, t['what'] + loops, color)}{where}{fix}")
        steps = chain[1:] if chain[:1] == [root] else chain
        if steps:
            margin = f"{indent}{'':>8}"
            print(_c(DIM, textwrap.fill(
                "via " + _short_chain(steps), max(
                    60, shutil.get_terminal_size((100, 24)).columns),
                initial_indent=margin, subsequent_indent=margin + "    ",
                break_long_words=False, break_on_hyphens=False), color))


def render_targets(results: dict[str, Any], top: int | None,
                   color: bool) -> None:
    """{model.method: a flow, or the ranking of its fields}"""
    if len(results) > 1:
        print(f"{'SCORE':>8} {'SOLVABLE':>8}  METHOD")
        for target, result in results.items():
            if isinstance(result, dict):
                print(f"{result['score']:>8} {result['solvable']:>7}%  "
                      f"{target}")
            elif result:
                print(f"{'<=' + str(result[0]['score']):>8} "
                      f"{result[0]['solvable']:>7}%  {target}, "
                      f"depending on the field written")
            else:
                print(f"{'-':>8} {'-':>8}  {target}: no writable field")
        print()
    for target, result in results.items():
        if isinstance(result, dict):
            _render_flow(result, color)
        else:
            _render_field_ranking(target, result, top, color)
        print()
    print(SCORE_LEGEND)


def _render_flow(flow: dict[str, Any], color: bool) -> None:
    fields = f" ({', '.join(flow['fields'])})" if flow["fields"] else ""
    print(f"{_c(BOLD, flow['method'] + fields, color)}  "
          f"score {flow['score']}, {_solvable(flow)}")
    for group in flow["groups"]:
        if not group["score"]:
            continue
        why = WHY.get(group["why"], "")
        note = f" [{group['note']}]" if group["note"] else ""
        share = group["score"] / flow["score"]
        percent = f"{share:.0%}" if share >= 0.01 else "<1%"
        print(f"\n{group['score']:>6}  {_c(BOLD, group['why'], color)}"
              f" ({percent}): {why}{note}")
        _render_costs(group["top"], flow["method"], "    ", color)
        _rest(group["score"], group["top"], "    ")
    unresolved = flow["unresolved"]
    if unresolved["writes"] or unresolved["depends"]:
        print("\nNot counted, so the real cost may be higher:")
    if unresolved["writes"]:
        print(f"  {unresolved['writes']} write()/create() call(s) whose "
              f"fields are only known at run time")
    if unresolved["depends"]:
        print(f"  {len(unresolved['depends'])} depends path(s) on unknown "
              f"fields, e.g. {unresolved['depends'][0]}")


def _render_field_ranking(method: str, rows: list[dict[str, Any]],
                          top: int | None, color: bool) -> None:
    print(f"{_c(BOLD, method, color)}  cost by written field "
          f"(details: --fields NAME)")
    if not rows:
        return
    base = rows[-1]["score"]  # sorted: what the cheapest field pays too
    print(f"Writing any field costs at least {base}; ADDS is what the field "
          f"itself is responsible for.\n")
    print(f"{'SCORE':>8} {'SOLVABLE':>8} {'ADDS':>6}  "
          f"{'FIELD':<32} BESIDES OWN CODE")
    for row in rows[:top]:
        parts = ", ".join(f"{g['why']} {g['score']}" for g in row["groups"]
                          if g["why"] != "own code" and g["score"])
        print(f"{row['score']:>8} {row['solvable']:>7}% "
              f"{'+' + str(row['score'] - base):>6}  "
              f"{row['field']:<32} {parts or '-'}")
    print(f"\n{len(rows[:top])} of {len(rows)} writable field(s)")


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
