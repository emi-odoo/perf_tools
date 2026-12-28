"""What `perf-lint score` keeps between runs, in ~/.cache/perf-lint.

- The graph of the calls, for the same code: any method is scored from it.
- The dependencies, parsed and scanned, for when only the linted code changed.

Keys cover the content of the files, perf_lint's own included, so nothing is
ever out of date. Contents, not dates: a CI checkout has new ones."""
from __future__ import annotations

import ast
import glob
import hashlib
import os
import pickle
import sys
import tempfile
import zlib
from typing import Any, Iterable

from .flow import FlowGraph
from .model import ModuleCtx, Project
from .runner import Config, analyze, iter_files, iter_py_files

#: about 1 MB each, for an addon like sale
MAX_FILES = 400


def graph(paths: list[str], excludes: list[str], cfg: Config,
          context_dirs: list[str], plugins: list[str]) -> FlowGraph:
    linted = list(iter_py_files(paths, excludes))
    seen = set(linted)
    context = [p for p in iter_py_files(context_dirs, excludes)
               if p not in seen]
    data = iter_files(paths, excludes, (".xml", ".csv"))
    key = _digest([*linted, *context, *data, *plugins],
                  paths, cfg.select, cfg.ignore)
    result: FlowGraph | None = _load(key)
    if result:
        return result
    context_key = _digest(context)
    project, findings, _n = analyze(
        paths, excludes, cfg, context_dirs=context_dirs,
        # a plugin may look at the code of the dependencies, not kept
        saved_context=None if plugins else _load(context_key))
    modules = [m for m in project.modules if m.is_context]
    reused = all(m.scanned for m in modules)
    result = FlowGraph(project, findings)
    _prune(project)
    # a file that cannot be parsed must be reported by the next run too
    keep = not project.errors and not project.context_errors
    if keep and not reused:
        _save(context_key, (project.signature(), modules))
    for mod in project.modules:  # the graph has what it needs from them
        mod.models, mod.other_classes, mod.functions = [], [], []
        mod.calls, mod.accesses, mod.query_events = [], [], []
        mod.loop_depth = {}
    project.modules, project.data_files = [], []
    if keep:
        _save(key, result)
    return result


def _prune(project: Project) -> None:
    """Drop the code itself, 90% of the size, once it is scanned."""
    def strip(node: ast.AST, keep: str = "") -> None:
        for name in node._fields:
            if name != keep:
                setattr(node, name, None)

    for mod in project.modules:
        for klass in mod.models + mod.other_classes:
            strip(klass.node)
            klass.order_node = None
            for fdecl in klass.fields.values():
                strip(fdecl.node)  # its arguments are in kwargs
        for method in [*mod.functions, *(
                m for k in mod.models + mod.other_classes
                for m in k.methods.values())]:
            strip(method.node, keep="decorator_list")
        nodes = [call.node for call in mod.calls] \
            + [event.node for event in mod.query_events]
        depth = {pos: mod.loop_depth[pos] for node in nodes
                 if (pos := (node.lineno, node.col_offset)) in mod.loop_depth}
        for node in nodes:
            strip(node)
        mod.tree, mod.lines, mod.loop_depth = ast.Module([], []), [], depth
        for name in ("domain_terms", "len_search", "filtered_after_search",
                     "sorted_after_search", "search_slice", "agg_over_search",
                     "filtered_join", "browse_in_loop", "union_in_loop",
                     "membership_in_loop", "http_requests"):
            setattr(mod, name, [])


def _digest(files: Iterable[str], *options: Any) -> str:
    total = hashlib.sha256(repr((sys.version_info[:2], options)).encode())
    own = glob.glob(os.path.join(os.path.dirname(__file__), "**", "*.py"),
                    recursive=True)
    for path in [*sorted(own), *files]:
        try:
            with open(path, "rb") as fh:
                content = hashlib.sha256(fh.read()).digest()
        except OSError:  # a broken link: skipped by the analysis too
            content = b""
        total.update(os.fsencode(path) + b"\0" + content)
    return total.hexdigest()


def _path(key: str) -> str:
    root = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(root, "perf-lint", key)


def _load(key: str) -> Any:
    try:
        with open(_path(key), "rb") as fh:
            result = pickle.loads(zlib.decompress(fh.read()))
        os.utime(_path(key))  # the least recently used are deleted
        return result
    except Exception:  # missing or damaged, in many ways: compute it again
        return None


def _save(key: str, value: Any) -> None:
    folder = os.path.dirname(_path(key))
    try:
        data = zlib.compress(
            pickle.dumps(value, pickle.HIGHEST_PROTOCOL), level=1)
        # private: loading a pickle written by someone else runs their code
        os.makedirs(folder, mode=0o700, exist_ok=True)
        # renamed once complete: another run may be reading it
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as fh:
            fh.write(data)
        os.replace(fh.name, _path(key))
        entries = sorted(os.scandir(folder), key=lambda e: -e.stat().st_mtime)
        for entry in entries[MAX_FILES:]:
            os.unlink(entry)
    except (OSError, RecursionError):
        pass  # read-only home, full disk, huge expression: only slower
