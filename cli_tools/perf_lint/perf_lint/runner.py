"""Orchestration: config/toggles, file discovery, noqa, plugins, lint()."""
from __future__ import annotations

import fnmatch
import importlib.util
import os
import re
import sys
from typing import Iterable, Iterator

from .context import (
    context_addon_dirs, dependency_order, target_addon_dirs,
)
from .datafiles import load_data_file
from .model import Finding, ModuleCtx, Project
from .parsing import analyze_file
from .registry import CHECKERS
from .scanner import scan_module


#: checks reading XML/CSV files, which are only parsed for them
DATA_CODES = ("SD601", "SD602")


class Config:
    """Which checks are enabled. Codes match by prefix (flake8-style):
    --ignore SD3 disables all SD3xx checks."""

    def __init__(self, select: list[str] | None = None,
                 ignore: list[str] | None = None) -> None:
        self.select = select or []
        self.ignore = ignore or []

    def enabled(self, code: str) -> bool:
        if self.select and not any(code.startswith(p) for p in self.select):
            return False
        return not any(code.startswith(p) for p in self.ignore)


NOQA_RE = re.compile(r"#\s*noqa(?::\s*(?P<codes>[A-Z0-9, ]+))?", re.I)


def suppressed(finding: Finding, lines: list[str]) -> bool:
    """A noqa on ANY physical line of the flagged node suppresses it."""
    last = max(finding.end_line, finding.line)
    for lineno in range(finding.line, min(last, len(lines)) + 1):
        m = NOQA_RE.search(lines[lineno - 1])
        if not m:
            continue
        codes = m.group("codes")
        if not codes:
            return True  # bare noqa
        if finding.code in {c.strip().upper() for c in codes.split(",")}:
            return True
    return False


def iter_py_files(paths: Iterable[str],
                  excludes: list[str]) -> Iterator[str]:
    return iter_files(paths, excludes, (".py",))


def iter_files(paths: Iterable[str], excludes: list[str],
               suffixes: tuple[str, ...]) -> Iterator[str]:
    skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv"}
    if ".py" not in suffixes:
        skip_dirs.add("static")  # client-side templates, not data
    for path in paths:
        if os.path.isfile(path):
            if path.endswith(".py") == (".py" in suffixes):
                yield path
            continue
        if not os.path.isdir(path):
            if ".py" not in suffixes:
                continue  # reported once is enough
            print(f"perf_lint: no such file or directory: {path}",
                  file=sys.stderr)
            continue
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for fn in sorted(files):
                if not fn.endswith(suffixes):
                    continue
                full = os.path.join(root, fn)
                if any(fnmatch.fnmatch(full, pat) or pat in full
                       for pat in excludes):
                    continue
                yield full


def load_plugin(path: str) -> None:
    """Execute a plugin file; its @register calls enrol extra checkers."""
    spec = importlib.util.spec_from_file_location(
        f"perf_lint_plugin_{os.path.basename(path).removesuffix('.py')}",
        path)
    assert spec and spec.loader, f"cannot load plugin: {path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)


def _addon_rank(path: str, rank: dict[str, int]) -> int:
    probe = os.path.dirname(os.path.abspath(path))
    while probe not in rank:
        parent = os.path.dirname(probe)
        if parent == probe:
            return -1
        probe = parent
    return rank[probe]


def lint(paths: list[str], excludes: list[str], cfg: Config,
         context_paths: list[str] | None = None) -> tuple[list[Finding], int]:
    """Returns (findings, n_suppressed); see analyze()."""
    return analyze(paths, excludes, cfg, context_paths)[1:]


def analyze(
        paths: list[str], excludes: list[str], cfg: Config,
        context_paths: list[str] | None = None, auto_install: bool = False,
) -> tuple[Project, list[Finding], int]:
    """Analyze paths and run every registered checker.

    `context_paths` (--addons-path) feed the cross-file registry so
    comodels/indexes/x2many segments resolve, but are never scanned and
    never reported on. Only the addons the targets transitively depend on
    (per __manifest__.py) are parsed; without a target manifest the whole
    context tree is. Returns (project, findings, n_suppressed)."""
    project = Project()
    modules: list[ModuleCtx] = []
    for path in iter_py_files(paths, excludes):
        mod = analyze_file(path)
        if mod:
            modules.append(mod)
    seen = {m.path for m in modules}
    context: list[ModuleCtx] = []
    targets = target_addon_dirs(paths)
    load_order = targets
    if context_paths:
        context_dirs = context_addon_dirs(paths, context_paths, auto_install)
        if targets:  # else these are not addons but whole trees
            load_order = targets.union(context_dirs)
        for path in iter_py_files(context_dirs, excludes):
            if path in seen:  # lint target, or overlapping context dirs
                continue
            seen.add(path)
            ctx = analyze_file(path)
            if ctx:
                ctx.is_context = True
                context.append(ctx)
    # dependencies first: the last declaration of a field wins
    rank = {d: i for i, d in enumerate(dependency_order(load_order))}
    for mod in sorted(context + modules,
                      key=lambda m: _addon_rank(m.path, rank)):
        project.add(mod)
    for mod in modules:  # after project.add: scanning uses the full registry
        scan_module(mod, project)

    if any(cfg.enabled(code) for code in DATA_CODES):
        for path in iter_files(paths, excludes, (".xml", ".csv")):
            data = load_data_file(path)
            if data:
                project.data_files.append(data)

    findings: list[Finding] = []
    n_suppressed = 0
    lines_by_path = {m.path: m.lines for m in modules}
    lines_by_path.update((d.path, d.lines) for d in project.data_files)
    for checker in CHECKERS:
        produced: list[Finding] = []
        for mod in modules:
            produced.extend(checker.check_module(mod, project, cfg))
        produced.extend(checker.check_project(project, cfg))
        for f in produced:
            if f.path not in lines_by_path:
                continue  # anchored in a context (registry-only) file
            if not cfg.enabled(f.code):
                continue
            if suppressed(f, lines_by_path[f.path]):
                n_suppressed += 1
                continue
            findings.append(f)

    findings.sort(key=lambda f: f.sort_key())
    return project, findings, n_suppressed
