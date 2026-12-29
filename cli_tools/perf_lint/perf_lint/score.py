"""`perf-lint score`: rank methods by the cost of everything they call.

A lint finding is local: a helper running one search() is clean, and so is
the loop calling it. The score follows the calls and multiplies by the loops
crossed on the way, so that pair surfaces as the N+1 it is."""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, field as dc_field
from typing import Any, Callable, NamedTuple, Sequence

from .constants import QUERY_METHODS
from .model import EASY, Finding, MethodInfo, ModelClass, ModuleCtx, Project
from .registry import has_noqa
from .scanner import scan_module

#: assumed iterations of a loop: its content costs this many times more
LOOP_FACTOR = 10
#: deeper nesting stops counting: the guess gets too rough
MAX_NESTING = 3
#: how far calls are followed from the scored method
MAX_HOPS = 5
#: cost of a query is 1; what a finding adds on top of it
SEVERITY_COST = {"info": 1, "warning": 3, "error": 10}

#: (model name, method name), or (file path, function name)
Key = tuple[str, str]


class Edge(NamedTuple):
    """A call, or something the ORM runs."""
    target: Key
    nesting: int | None  # loops around it; None: once for the whole batch
    self_nesting: int = 0  # those of them over self
    on: str = ""  # how many records it runs on, see FuncScanner.count
    path: str = ""
    line: int = 0


@dataclass
class Cost:
    base: int
    nesting: int
    label: str
    path: str
    line: int
    #: of its finding, 0 without one
    solvability: int = 0
    #: what a fix leaves of it, out of its loops
    left: int = 0
    #: how many of its loops are over self
    self_nesting: int = 0

    def at(self, nesting: int, single: bool = False) -> tuple[int, int]:
        """(loops, cost) once called from inside `nesting` loops, on a single
        record or not."""
        nesting += self.nesting - (self.self_nesting if single else 0)
        nesting = min(nesting, MAX_NESTING)
        return nesting, self.base * LOOP_FACTOR ** nesting

    def after(self, nesting: int, single: bool = False) -> int:
        """The cost at() gives, once its finding is fixed."""
        if not self.solvability:
            return self.at(nesting, single)[1]
        return self.left * LOOP_FACTOR ** min(nesting, MAX_NESTING)


@dataclass
class Reached:
    nesting: int
    caller: Key | None
    group: str  # why the ORM runs it, for `score model.method`
    single: bool = False  # on one record: its loops over self do not count
    call: Edge | None = None


@dataclass
class Unit:
    """A method as it runs: every override of it, merged."""
    sites: list[tuple[ModuleCtx, MethodInfo]] = dc_field(default_factory=list)
    costs: list[Cost] = dc_field(default_factory=list)
    calls: list[Edge] = dc_field(default_factory=list)

    @property
    def single(self) -> bool:
        return any(method.is_single for _mod, method in self.sites)


def summary(score: int, costs: list[tuple[int, int, int]],
            ) -> dict[str, int]:
    """What the easy fixes do to a score; costs: (cost, after, solvability)"""
    saved = [cost - after for cost, after, solvability in costs
             if solvability >= EASY]
    return {"score": score, "solvable": percent(sum(saved), score),
            "after": score - sum(saved), "easy_fixes": len(saved)}


def percent(saved: int, score: int) -> int:
    return 100 * saved // score if score else 0


def add_gains(costs: list[dict[str, Any]], score: int) -> None:
    """gain: the % of the score that fixing this cost alone removes."""
    for cost in costs:
        cost["gain"] = percent(cost["cost"] - cost["after"], score)


def _in_hook(mod: ModuleCtx, line: int) -> bool:
    return any(start <= line <= end for start, end in mod.hooks)


def _key(mod: ModuleCtx, klass: ModelClass | None,
         method: MethodInfo) -> Key:
    if klass is None:
        return mod.path, method.name
    return klass.owner(mod.path), method.name


class CallGraph:
    #: listed per method or group, None for all (--costs)
    max_costs: int | None = 3

    def __init__(self, project: Project, findings: list[Finding]) -> None:
        self.units: dict[Key, Unit] = defaultdict(Unit)
        self.linted = {m.path for m in project.modules if not m.is_context}
        self.parents = project.parents
        self.by_name: dict[str, set[Key]] = defaultdict(set)
        self.by_owner: dict[str, set[Key]] = defaultdict(set)
        for mod in project.modules:
            if mod.is_context and not mod.scanned:  # lint() doesn't do it
                scan_module(mod, project)
                mod.scanned = True
            for klass in mod.models + mod.other_classes:
                for method in klass.methods.values():
                    key = _key(mod, klass, method)
                    self.units[key].sites.append((mod, method))
                    self.by_name[method.name].add(key)
                    self.by_owner[key[0]].add(key)
            for func in mod.functions:
                self.units[_key(mod, None, func)].sites.append((mod, func))
        by_path = defaultdict(list)
        for f in findings:
            by_path[f.path].append(f)
        for mod in project.modules:
            self._add_costs(mod, by_path[mod.path])
            self._add_calls(mod)

    def _add_costs(self, mod: ModuleCtx, findings: list[Finding]) -> None:
        # a loop the linter accepts (chunking, noqa, --ignore) is not a loop
        # chained calls share a position: as hard as the hardest one
        solvability: dict[tuple[int, int], int] = {}
        for f in findings:
            if f.code.startswith("SD1"):
                pos = f.line, f.offset
                solvability[pos] = min(f.solvability, solvability.get(pos, 5))
        # the query of super().write() is that of the write() being overridden
        to_super = {id(call.node) for call in mod.calls if call.is_super}
        for ev in mod.query_events:
            if ev.method is None or id(ev.node) in to_super \
                    or _in_hook(mod, ev.node.lineno):
                continue
            pos = (ev.node.lineno, ev.node.col_offset)
            counts = not ev.batched and (mod.is_context or pos in solvability)
            self.units[_key(mod, ev.klass, ev.method)].costs.append(Cost(
                1, mod.loop_depth[pos] if counts else 0, f"{ev.fname}()",
                mod.path, ev.node.lineno,
                solvability.get(pos, 0), left=1,
                self_nesting=mod.self_depth[pos] if counts else 0))
        spans = [(m.node.lineno, m.node.end_lineno or 0, _key(mod, k, m))
                 for k in mod.models + mod.other_classes
                 for m in k.methods.values()]
        spans += [(m.node.lineno, m.node.end_lineno or 0, _key(mod, None, m))
                  for m in mod.functions]
        queries = {(ev.node.lineno, ev.node.col_offset)
                   for ev in mod.query_events}
        for f in findings:
            if f.code.startswith("SD1") and (f.line, f.offset) in queries:
                continue  # already counted, as a query inside a loop
            if _in_hook(mod, f.line):
                continue
            for start, end, key in spans:
                if start <= f.line <= end:
                    self.units[key].costs.append(Cost(
                        SEVERITY_COST[f.severity],
                        mod.loop_depth.get((f.line, f.offset), 0),
                        f"{f.code} {f.name}", f.path, f.line,
                        f.solvability, self_nesting=mod.self_depth.get(
                            (f.line, f.offset), 0)))

    def _add_calls(self, mod: ModuleCtx) -> None:
        batched = {id(ev.node) for ev in mod.query_events if ev.batched}
        for call in mod.calls:
            if _in_hook(mod, call.node.lineno):
                continue
            caller = self.units[_key(mod, call.klass, call.method)]
            pos = (call.node.lineno, call.node.col_offset)
            # no finding on a clean helper: its noqa is only read here
            accepted = id(call.node) in batched or (
                not mod.is_context and has_noqa(
                    "SD101", mod.lines, pos[0],
                    call.node.end_lineno or pos[0], bare=False))
            nesting, self_nesting = (0, 0) if accepted \
                else (mod.loop_depth[pos], mod.self_depth[pos])
            if call.is_function:
                targets = {(mod.path, call.name)} & self.units.keys()
            elif call.is_super:  # sibling overrides are in the same unit
                targets = {t for p in self.parents.get(call.model or "", ())
                           for t in self._lookup(p, call.name)}
            else:
                targets = self._lookup(call.model, call.name)
            caller.calls += [
                Edge(target, nesting, self_nesting, call.on, mod.path, pos[0])
                for target in sorted(targets) if not self._is_cached(target)]

    def _is_cached(self, key: Key) -> bool:
        return any("ormcache" in ast.unparse(decorator)
                   for _mod, method in self.units[key].sites
                   for decorator in method.node.decorator_list)

    def _lookup(self, model: str | None, name: str,
                seen: frozenset[str] = frozenset()) -> set[Key]:
        if model is None:  # unknown receiver: only an unambiguous name helps,
            # and a public one may well be dict.get() or str.format()
            keys = self.by_name.get(name, set())
            guess = name.startswith("_") and name not in QUERY_METHODS
            return keys if guess and len(keys) == 1 else set()
        if (model, name) in self.units:
            return {(model, name)}
        return {key for p in self.parents.get(model, ()) if p not in seen
                for key in self._lookup(p, name, seen | {model})}

    def reach(self, seeds: dict[Key, tuple[int, str]],
              edges: Callable[[Key], Sequence[Edge]],
              ) -> dict[Key, Reached]:
        """Everything the seeds call, {method: (loops, why)}, each method by
        its shortest call chain."""
        reached = {key: Reached(nesting, None, group, self.units[key].single)
                   for key, (nesting, group) in seeds.items()}
        frontier = list(seeds)
        for _hop in range(MAX_HOPS):
            found: dict[Key, Reached] = {}
            for caller in frontier:
                outer = reached[caller]
                for edge in edges(caller):
                    callee = edge.target
                    if callee in reached:
                        continue
                    total = 0 if edge.nesting is None else (
                        outer.nesting + edge.nesting
                        - (edge.self_nesting if outer.single else 0))
                    single = edge.on == "one" or self.units[callee].single \
                        or edge.on == "self" and outer.single
                    old = found.get(callee)
                    if not old or (total, not single) > (
                            old.nesting, not old.single):
                        found[callee] = Reached(
                            total, caller, outer.group, single, edge)
            reached.update(found)
            frontier = list(found)
        return reached

    def contributors(self, root: Key) -> tuple[
            dict[Key, Reached], list[tuple[int, int, Key, Cost]]]:
        """What the root calls, and [(cost, loops, method, Cost)]."""
        reached = self.reach({root: (0, "")},
                             lambda key: self.units[key].calls)
        found = []
        for key, where in reached.items():
            for cost in self.units[key].costs:
                nesting, value = cost.at(where.nesting, where.single)
                found.append((value, nesting, key, cost))
        return reached, found

    def score(self, root: Key) -> dict[str, Any]:
        reached, contributors = self.contributors(root)
        own = sum(value for value, _n, key, _c in contributors if key == root)
        score = sum(c[0] for c in contributors)
        easy = summary(score, [
            (value, cost.after(reached[key].nesting, reached[key].single),
             cost.solvability)
            for value, _nesting, key, cost in contributors])
        contributors.sort(key=lambda c: (-c[0], c[3].path, c[3].line))
        # several overrides: point at the first one in the linted code
        mod, method = next(s for s in self.units[root].sites
                           if not s[0].is_context)
        top = [self.contribution(reached, *c)
               for c in contributors[:self.max_costs]]
        add_gains(top, score)
        return {
            "method": display_name(root), "path": mod.path,
            "line": method.node.lineno,
            **easy, "own": own, "top": top,
        }

    def blame(self, reached: dict[Key, Reached], key: Key,
              cost: Cost) -> tuple[str, int] | None:
        """The linted line to change: the query itself, else the closest call
        leading to it, preferably one in a loop."""
        if cost.path in self.linted:
            return cost.path, cost.line
        closest = None
        where = reached[key]
        while where.call and where.caller:
            call, where = where.call, reached[where.caller]
            if call.path in self.linted:
                loops = (call.nesting or 0) - (
                    call.self_nesting if where.single else 0)
                if loops:
                    return call.path, call.line
                closest = closest or (call.path, call.line)
        return closest

    @staticmethod
    def contribution(reached: dict[Key, Reached], value: int, nesting: int,
                     key: Key, cost: Cost) -> dict[str, Any]:
        chain = []
        caller: Key | None = key
        while caller:
            chain.append(display_name(caller))
            caller = reached[caller].caller
        where = reached[key]
        return {"cost": value, "after": cost.after(where.nesting, where.single),
                "solvability": cost.solvability or None,
                "loops": nesting, "what": cost.label,
                "path": cost.path, "line": cost.line, "chain": chain[::-1]}


def display_name(key: Key) -> str:
    owner, name = key
    if owner.endswith(".py"):  # a plain function
        return name
    return f"{owner.rpartition(':')[2]}.{name}"  # drops a controller's path


def score_methods(graph: CallGraph) -> list[dict[str, Any]]:
    """Every linted method with a non-zero score, most expensive first."""
    scores = [graph.score(key) for key, unit in list(graph.units.items())
              if any(not mod.is_context for mod, _m in unit.sites)]
    return sorted((s for s in scores if s["score"]),
                  key=lambda s: (-s["score"], -s["own"], s["path"],
                                 s["line"]))


def score_lines(graph: CallGraph) -> list[dict[str, Any]]:
    """Every linted line behind these scores, by what it adds to all of them.

    One line is often behind many methods, and a query in a dependency is
    counted on the linted line leading to it."""
    lines: dict[tuple[str, int], dict[str, Any]] = {}
    for root, unit in list(graph.units.items()):
        if all(mod.is_context for mod, _m in unit.sites):
            continue
        reached, contributors = graph.contributors(root)
        costs: dict[tuple[str, int], int] = defaultdict(int)
        for value, _nesting, key, cost in contributors:
            where = graph.blame(reached, key, cost)
            if where is None:  # all of it is in the dependencies
                continue
            costs[where] += value
            row = lines.setdefault(where, {
                "path": where[0], "line": where[1], "total": 0, "methods": 0,
                "what": set(), "solvability": None, "worst": None})
            if cost.path in graph.linted:
                row["what"].add(cost.label)
                if cost.solvability:
                    row["solvability"] = min(
                        cost.solvability, row["solvability"] or 5)
            else:
                row["what"].add("calls into dependencies")
        for where, value in costs.items():
            row = lines[where]
            row["total"] += value
            row["methods"] += 1
            if not row["worst"] or value > row["worst"]["cost"]:
                row["worst"] = {"method": display_name(root), "cost": value}
    for row in lines.values():
        row["what"] = sorted(row["what"])
    return sorted(lines.values(), key=lambda r: (
        -r["total"], r["path"], r["line"]))
