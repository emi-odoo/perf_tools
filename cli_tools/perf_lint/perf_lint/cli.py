"""Command line interface."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

from .context import declared_addons_paths, index_addons, target_addon_dirs
from .constants import SEVERITIES, SEV_RANK
from .flow import WRITES, FlowGraph, UnknownTarget
from .output import (
    explain, list_checks, render_field_ranking, render_flow,
    render_json, render_scores, render_text,
)
from .runner import Config, analyze, load_plugin
from .score import score_methods


#: a `model.method` argument of `score`
TARGET_RE = re.compile(r"[a-z_]\w*(\.\w+)+")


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


def _score_target(target: str, args: argparse.Namespace,
                  graph: FlowGraph) -> int:
    model, _dot, method = target.rpartition(".")
    fields = [f.strip() for f in (args.fields or "").split(",")
              if f.strip()] or None
    try:
        graph.check_target(model, method, fields)
    except UnknownTarget as exc:
        print(f"perf_lint: {exc}", file=sys.stderr)
        return 2
    if method in WRITES and method != "create" and not fields:
        rows = graph.rank_fields(model, method)
        shown = rows[:args.top or None]
        if args.format == "json":
            print(json.dumps(shown, indent=2))
        else:
            render_field_ranking(target, shown, len(rows))
        return 0
    flow = graph.explain(model, method, fields)
    if args.format == "json":
        print(json.dumps(flow, indent=2))
    else:
        render_flow(flow, sys.stdout.isatty() and not args.no_color)
    return 0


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
                    "model.method before the paths, explain that one, ORM "
                    "side effects included.")
    _add_common(parser)
    parser.add_argument("--top", type=int, default=20, metavar="N",
                        help="methods to show, 0 for all (default: 20)")
    parser.add_argument("--fields", metavar="NAMES",
                        help="with model.method: comma-separated fields read "
                             "or written")
    args = parser.parse_intermixed_args(argv)
    target = None
    if TARGET_RE.fullmatch(args.paths[0]) and not os.path.exists(args.paths[0]):
        target = args.paths.pop(0)
        args.paths = args.paths or ["."]
    elif args.fields:
        parser.error("--fields needs a model.method")
    context = _context(args) or declared_addons_paths([*args.paths, "."])
    if not context:
        print("perf_lint: no addons path found (--addons-path, or addons_path "
              "in an odoo.conf or .odoorc here or above): dependencies are "
              "not counted", file=sys.stderr)
    args.paths = _named_addons(args.paths, context, parser)
    if target:  # from my_addon/models, the rest of my_addon counts too
        args.paths = sorted(target_addon_dirs(args.paths)) or args.paths
    project, findings, _n = analyze(
        args.paths, args.exclude, _config(args), context, auto_install=True)
    if target:
        return _score_target(target, args, FlowGraph(project, findings))
    scores = score_methods(project, findings)
    shown = scores[:args.top or None]
    if args.format == "json":
        print(json.dumps(shown, indent=2))
    else:
        render_scores(shown, len(scores),
                      sys.stdout.isatty() and not args.no_color)
    return 0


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
