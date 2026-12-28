"""Command line interface."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

from . import cache
from .context import (
    context_addon_dirs, declared_addons_paths, index_addons,
    target_addon_dirs,
)
from .constants import SEVERITIES, SEV_RANK
from .flow import WRITES, FlowGraph, UnknownTarget
from .output import (
    explain, list_checks, render_json, render_lines, render_scores,
    render_targets, render_text,
)
from .runner import Config, analyze, load_plugin
from .score import score_lines, score_methods


#: a `model.method` argument of `score`
TARGET_RE = re.compile(r"[a-z_]\w*(\.\w+)+")
#: what `score` skips unless --exclude is given
SCORE_EXCLUDES = ["*/tests/*", "*/migrations/*"]


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("paths", nargs="*", default=["."],
                        help="files or directories to lint (default: .)")
    parser.add_argument("--select", default="",
                        help="comma-separated code prefixes to enable "
                             "exclusively")
    parser.add_argument("--ignore", default="",
                        help="comma-separated code prefixes to disable")
    parser.add_argument("--exclude", action="append", default=[],
                        metavar="GLOB", help="path patterns to skip "
                        "(substring or glob, repeatable)")
    parser.add_argument("--addons-path", action="append", default=[],
                        metavar="PATHS",
                        help="comma-separated directories parsed for model/"
                             "field context (never reported on); repeatable")
    parser.add_argument("--plugin", action="append", default=[],
                        metavar="FILE", help="python file with extra "
                        "@register'ed checkers (repeatable)")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--no-color", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="perf_lint",
        description="Static analysis for Odoo ORM performance anti-patterns ",
        epilog="Codes support prefix matching: --ignore SD3 disables all "
               "SD3xx checks. Inline: `# noqa: SD201`. "
               "`perf_lint score` ranks methods by compounded cost.",
    )
    _add_common(parser)
    parser.add_argument("--severity", default="",
                        help="comma-separated severities to report "
                             "(info,warning,error); default: all")
    parser.add_argument("--fail-on", choices=SEVERITIES + ("never",),
                        default="warning",
                        help="minimum severity that causes exit code 1 "
                             "(default: warning)")
    parser.add_argument("--list-checks", action="store_true")
    parser.add_argument("--explain", metavar="CODE",
                        help="describe a check and its fix, then exit")
    return parser


def _config(args: argparse.Namespace) -> Config:
    for p in args.plugin:
        load_plugin(p)
    return Config(
        [s.strip().upper() for s in args.select.split(",") if s.strip()],
        [s.strip().upper() for s in args.ignore.split(",") if s.strip()],
    )


def _context(args: argparse.Namespace) -> list[str]:
    # the shell only tilde-expands the first entry of "~/a,~/b" (a ~ after
    # the comma is mid-word), so expand here
    return [os.path.expanduser(p.strip()) for chunk in args.addons_path
            for p in chunk.split(",") if p.strip()]


def _score_targets(targets: list[str], fields: list[str] | None,
                   graph: FlowGraph) -> dict[str, Any]:
    """{model.method: a flow, or the ranking of its fields}"""
    split = {t: t.rpartition(".")[::2] for t in targets}
    for model, method in split.values():
        graph.check_target(model, method, fields)
    return {target: graph.rank_fields(model, method)
            if method in WRITES and method != "create" and not fields
            else graph.explain(model, method, fields)
            for target, (model, method) in split.items()}


def _pop_targets(paths: list[str]) -> list[str]:
    """Take the leading a.b.method[,c.d.method] arguments out of `paths`."""
    targets: dict[str, None] = {}
    while paths and not os.path.exists(paths[0]):
        names = [n.strip() for n in paths[0].split(",") if n.strip()]
        if not names or not all(map(TARGET_RE.fullmatch, names)):
            break
        targets.update(dict.fromkeys(names))
        del paths[0]
    return list(targets)


def _named_addons(paths: list[str], context: list[str],
                  parser: argparse.ArgumentParser) -> list[str]:
    """The paths, with addon names replaced by their directory."""
    if all(map(os.path.exists, paths)):
        return paths
    index = index_addons([".", *context])
    unknown = [p for p in paths if not os.path.exists(p) and p not in index]
    if unknown:
        parser.error(f"no such path or addon: {', '.join(unknown)}")
    return [p if os.path.exists(p) else index[p] for p in paths]


def score_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="perf_lint score",
        description="Rank methods by their own cost plus that of the methods "
                    "they call, multiplied by 10 per loop crossed. With a "
                    "model.method (or several, comma-separated) before "
                    "the paths, explain those, ORM side effects included. "
                    "Skips */tests/* and */migrations/* unless --exclude "
                    "is given.")
    _add_common(parser)
    parser.add_argument("--top", type=int, metavar="N",
                        help="methods to show, 0 for all (default: 20, or "
                             "all with --json)")
    parser.add_argument("--costs", type=int, default=3, metavar="N",
                        help="costs to list per method, or per group with a "
                             "model.method, 0 for all (default: 3)")
    parser.add_argument("--by-line", action="store_true",
                        help="rank the lines to fix instead of the methods, "
                             "each counted once for all the methods it slows "
                             "down")
    parser.add_argument("--json", dest="format", action="store_const",
                        const="scores", help="only the scores, as "
                        '{"model.method": {"score": integer, '
                        '"solvable": percent}}')
    parser.add_argument("--fields", metavar="NAMES",
                        help="with model.method: comma-separated fields read "
                             "or written")
    args = parser.parse_intermixed_args(argv)
    targets = _pop_targets(args.paths)
    args.paths = args.paths or ["."]
    if args.fields and not targets:
        parser.error("--fields needs a model.method")
    if args.by_line and (targets or args.format == "scores"):
        parser.error("--by-line ranks all the lines: no model.method, "
                     "no --json (use --format json)")
    context = _context(args) or declared_addons_paths([*args.paths, "."])
    if not context:
        print("perf_lint: no addons path found (--addons-path, or addons_path "
              "in an odoo.conf or .odoorc here or above): dependencies are "
              "not counted", file=sys.stderr)
    args.paths = _named_addons(args.paths, context, parser)
    if targets:  # from my_addon/models, the rest of my_addon counts too
        args.paths = sorted(target_addon_dirs(args.paths)) or args.paths
    fields = [f.strip() for f in (args.fields or "").split(",")
              if f.strip()] or None
    excludes = args.exclude or SCORE_EXCLUDES
    cfg = _config(args)
    context_dirs = context_addon_dirs(args.paths, context, auto_install=True) \
        if context else []
    graph = cache.graph(args.paths, excludes, cfg, context_dirs, args.plugin)
    graph.max_costs = args.costs or None
    if args.by_line:
        lines = score_lines(graph)
        top = 20 if args.top is None else args.top or None
        if args.format == "json":
            print(json.dumps(lines[:top], indent=2))
        else:
            render_lines(lines[:top], len(lines))
        return 0
    try:
        results = _score_targets(targets, fields, graph) \
            if targets else {"": score_methods(graph)}
    except UnknownTarget as exc:
        print(f"perf_lint: {exc}", file=sys.stderr)
        return 2
    _print_scores(results, args)
    return 0


def _print_scores(results: dict[str, Any], args: argparse.Namespace) -> None:
    top = 20 if args.top is None else args.top or None
    color = sys.stdout.isatty() and not args.no_color
    ranking = results.get("")  # no method given
    if args.format == "scores":
        nothing = {"score": 0, "solvable": 0}
        # write() without --fields: its most expensive field
        shown = {s["method"]: s for s in ranking[:args.top or None]} \
            if ranking is not None else {
                target: (result or [nothing])[0]
                if isinstance(result, list) else result
                for target, result in results.items()}
        print(json.dumps({target: {key: result[key] for key in nothing}
                          for target, result in shown.items()}, indent=2))
    elif args.format == "json":
        shown = {target: result[:top] if isinstance(result, list) else result
                 for target, result in results.items()}
        # a single result: alone
        print(json.dumps(shown if len(shown) > 1 else [*shown.values()][0],
                         indent=2))
    elif ranking is not None:
        render_scores(ranking[:top], len(ranking), color)
    else:
        render_targets(results, top, color)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["score"]:
        return score_main(argv[1:])
    args = build_parser().parse_args(argv)
    cfg = _config(args)

    if args.explain:
        return explain(args.explain)
    if args.list_checks:
        list_checks(cfg)
        return 0

    severities = {s.strip().lower() for s in args.severity.split(",")
                  if s.strip()}
    unknown = severities - set(SEVERITIES)
    if unknown:
        print(f"perf_lint: unknown severity: {', '.join(sorted(unknown))} "
              f"(choose from {', '.join(SEVERITIES)})", file=sys.stderr)
        return 2

    project, findings, n_suppressed = analyze(
        args.paths, args.exclude, cfg, _context(args))
    if severities:
        findings = [f for f in findings if f.severity in severities]

    if args.format == "json":
        render_json(findings, n_suppressed)
    else:
        color = sys.stdout.isatty() and not args.no_color
        render_text(findings, n_suppressed, color)

    if project.errors:
        return 2  # already on stderr: a typo in CI must not pass
    if args.fail_on == "never":
        return 0
    threshold = SEV_RANK[args.fail_on]
    return 1 if any(SEV_RANK[f.severity] >= threshold for f in findings) \
        else 0
