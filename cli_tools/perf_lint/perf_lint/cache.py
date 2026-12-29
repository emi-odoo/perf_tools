"""What `perf-lint score` keeps between runs, in ~/.cache/perf-lint.

- The graph of the calls, for the same code: any method is scored from it.
- Each dependency, parsed and scanned, for any project that has it, wherever
  it is on the disk. What its code means depends on the fields of the other
  addons: ModuleCtx.looked_up has those it used, compared by analyze().

Keys cover the content of the files, perf_lint's own included, so nothing is
ever out of date. Contents, not dates: a CI checkout has new ones.

A new graph replaces the one of the same addon before it was edited, and all
that another version of perf_lint or Python left."""
from __future__ import annotations

import ast
import functools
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
from .runner import DATA_CODES, Config, analyze, iter_files, iter_py_files


def graph(paths: list[str], excludes: list[str], cfg: Config,
          context_dirs: list[str], plugins: list[str]) -> FlowGraph:
    # plugin checks may use the XML and CSV files, no score does
    cfg = Config(cfg.select, [*cfg.ignore, *(() if plugins else DATA_CODES)],
                 bare_noqa=False)
    linted = list(iter_py_files(paths, excludes))
    seen = set(linted)
    addons: dict[str, list[str]] = {}
    for path in iter_py_files(context_dirs, excludes):
        if path not in seen:
            addons.setdefault(next(
                (d for d in context_dirs
                 if path.startswith(os.path.join(d, ""))), path),
                []).append(path)
    keys = {addon: _hash(files, addon) for addon, files in addons.items()}
    data = iter_files(paths, excludes, (".xml", ".csv")) if plugins else ()
    options = cfg.select, cfg.ignore, excludes, plugins
    same_addon = _hash([], "", [os.path.abspath(p) for p in paths], options)
    key = same_addon + "-" + _hash([*linted, *data, *plugins], "",
                                   paths, options, keys)
    result: FlowGraph | None = _load(key)
    if result:
        return result
    saved: dict[str, ModuleCtx] = {}
    if not plugins:  # one may look at the code itself, which is not kept
        for addon in addons:
            for mod in _load(keys[addon]) or ():
                _move(mod, addon + mod.path)
                saved[mod.path] = mod
    project, findings, _n = analyze(
        paths, excludes, cfg, context_dirs=context_dirs, saved=saved)
    result = FlowGraph(project, findings)
    _prune(project)
    # a file that cannot be parsed must be reported by the next run too
    broken = {*project.errors, *project.context_errors}
    context = {m.path: m for m in project.modules if m.is_context}
    for addon, files in addons.items():
        modules = [context[path] for path in files if path in context]
        if broken.isdisjoint(files) \
                and any(m is not saved.get(m.path) for m in modules):
            for mod in modules:
                _move(mod, mod.path[len(addon):])
            _save(keys[addon], modules)
            for mod in modules:
                _move(mod, addon + mod.path)
    for mod in project.modules:  # the graph has what it needs from them
        mod.models, mod.other_classes, mod.functions = [], [], []
        mod.calls, mod.accesses, mod.query_events = [], [], []
        mod.loop_depth, mod.self_depth, mod.looked_up = {}, {}, {}
    project.modules, project.data_files = [], []
    if not broken:
        _save(key, result)
        _clean(same_addon, key)
    return result


def _move(mod: ModuleCtx, path: str) -> None:
    for call in mod.calls:  # self.method() in a controller: "path:Class"
        if call.model and call.klass and not call.klass.is_model \
                and call.model == call.klass.owner(mod.path):
            call.model = call.klass.owner(path)
    mod.path = path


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
        used = {(node.lineno, node.col_offset) for node in nodes}
        for depths in mod.loop_depth, mod.self_depth:
            for pos in depths.keys() - used:
                del depths[pos]
        for node in nodes:
            strip(node)
        mod.tree, mod.lines = ast.Module([], []), []
        for name in ("domain_terms", "len_search", "filtered_after_search",
                     "sorted_after_search", "search_slice", "agg_over_search",
                     "filtered_join", "browse_in_loop", "union_in_loop",
                     "membership_in_loop", "http_requests"):
            setattr(mod, name, [])


@functools.cache
def _version() -> str:
    folder = os.path.dirname(__file__)
    return _hash(sorted(glob.glob(os.path.join(folder, "**", "*.py"),
                                  recursive=True)), folder,
                 sys.version_info[:2])


def _hash(files: Iterable[str], folder: str, *options: Any) -> str:
    """`folder` is left out of the paths: it may be anywhere."""
    total = hashlib.sha256(repr(options).encode())
    for path in files:
        try:
            with open(path, "rb") as fh:
                content = hashlib.sha256(fh.read()).digest()
        except OSError:  # a broken link: skipped by the analysis too
            content = b""
        total.update(os.fsencode(path[len(folder):]) + b"\0" + content)
    return total.hexdigest()[:32]


def _path(key: str) -> str:
    root = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(root, "perf-lint", f"{_version()}-{key}")


def _load(key: str) -> Any:
    try:
        with open(_path(key), "rb") as fh:
            return pickle.loads(zlib.decompress(fh.read()))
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
        with tempfile.NamedTemporaryFile(
                dir=folder, prefix=_version(), delete=False) as fh:
            fh.write(data)
        os.replace(fh.name, _path(key))
    except (OSError, RecursionError):
        pass  # read-only home, full disk, huge expression: only slower


def _clean(same_addon: str, key: str) -> None:
    folder, current = os.path.split(_path(key))
    replaced = os.path.basename(_path(same_addon))
    try:
        for name in os.listdir(folder):
            if not name.startswith(_version()) \
                    or name.startswith(replaced) and name != current:
                os.unlink(os.path.join(folder, name))
    except OSError:
        pass  # another run is cleaning too: the next one does the rest
