"""`perf-lint score`: rank methods by the cost of everything they call.

A lint finding is local: a helper running one search() is clean, and so is
the loop calling it. The score follows the calls and multiplies by the loops
crossed on the way, so that pair surfaces as the N+1 it is."""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, field as dc_field
from typing import Any, Callable, Sequence

from .constants import QUERY_METHODS
from .model import EASY, Finding, MethodInfo, ModelClass, ModuleCtx, Project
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
    #: in the linted code, not in a dependency
    local: bool = True

    def at(self, nesting: int) -> tuple[int, int]:
        """(loops, cost) once called from inside `nesting` loops."""
        nesting = min(nesting + self.nesting, MAX_NESTING)
        return nesting, self.base * LOOP_FACTOR ** nesting

    def after(self, nesting: int) -> int:
        """The cost at() gives, once its finding is fixed."""
        if not self.solvability:
            return self.at(nesting)[1]
        return self.left * LOOP_FACTOR ** min(nesting, MAX_NESTING)


@dataclass
class Reached:
    nesting: int
    caller: Key | None
    group: str  # why the ORM runs it, for `score model.method`


@dataclass
class Unit:
    """A method as it runs: every override of it, merged."""
    sites: list[tuple[ModuleCtx, MethodInfo]] = dc_field(default_factory=list)
    costs: list[Cost] = dc_field(default_factory=list)
    calls: list[tuple[Key, int]] = dc_field(default_factory=list)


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
    #: rank by the costs in the linted code, and list no other (--local)
    local_only = False

    def __init__(self, project: Project, findings: list[Finding]) -> None:
        self.units: dict[Key, Unit] = defaultdict(Unit)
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
                solvability.get(pos, 0), left=1, local=not mod.is_context))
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
                        f.solvability))

    def _add_calls(self, mod: ModuleCtx) -> None:
        batched = {id(ev.node) for ev in mod.query_events if ev.batched}
        for call in mod.calls:
            if _in_hook(mod, call.node.lineno):
                continue
            caller = self.units[_key(mod, call.klass, call.method)]
            pos = (call.node.lineno, call.node.col_offset)
            nesting = 0 if id(call.node) in batched else mod.loop_depth[pos]
            if call.is_function:
                targets = {(mod.path, call.name)} & self.units.keys()
            elif call.is_super:  # sibling overrides are in the same unit
                targets = {t for p in self.parents.get(call.model or "", ())
                           for t in self._lookup(p, call.name)}
            else:
                targets = self._lookup(call.model, call.name)
            caller.calls += [(target, nesting) for target in sorted(targets)
                             if not self._is_cached(target)]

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
              edges: Callable[[Key], Sequence[tuple[Key, int | None]]],
              ) -> dict[Key, Reached]:
        """Everything the seeds call, {method: (loops, why)}, each method by
        its shortest call chain.

        edges: (method, loops around the call); None: runs once for the whole
        batch, whatever the loops."""
        reached = {key: Reached(nesting, None, group)
                   for key, (nesting, group) in seeds.items()}
        frontier = list(seeds)
        for _hop in range(MAX_HOPS):
            found: dict[Key, Reached] = {}
            for caller in frontier:
                outer = reached[caller]
                for callee, nesting in edges(caller):
                    total = 0 if nesting is None else outer.nesting + nesting
                    if callee not in reached and (
                            callee not in found
                            or total > found[callee].nesting):
                        found[callee] = Reached(total, caller, outer.group)
            reached.update(found)
            frontier = list(found)
        return reached

    def score(self, root: Key) -> dict[str, Any]:
        reached = self.reach({root: (0, "")},
                             lambda key: self.units[key].calls)
        contributors = []
        own = 0
        for key, where in reached.items():
            for cost in self.units[key].costs:
                nesting, value = cost.at(where.nesting)
                if key == root:
                    own += value
                contributors.append((value, nesting, key, cost))
        score = sum(c[0] for c in contributors)
        easy = summary(score, [
            (value, cost.after(reached[key].nesting), cost.solvability)
            for value, _nesting, key, cost in contributors])
        contributors.sort(key=lambda c: (-c[0], c[3].path, c[3].line))
        local = sum(c[0] for c in contributors if c[3].local)
        if self.local_only:
            contributors = [c for c in contributors if c[3].local]
        # several overrides: point at the first one in the linted code
        mod, method = next(s for s in self.units[root].sites
                           if not s[0].is_context)
        top = [self.contribution(reached, *c)
               for c in contributors[:self.max_costs]]
        add_gains(top, score)
        return {
            "method": display_name(root), "path": mod.path,
            "line": method.node.lineno,
            **easy, "own": own, "local": local, "top": top,
        }

    @staticmethod
    def contribution(reached: dict[Key, Reached], value: int, nesting: int,
                     key: Key, cost: Cost) -> dict[str, Any]:
        chain = []
        caller: Key | None = key
        while caller:
            chain.append(display_name(caller))
            caller = reached[caller].caller
        return {"cost": value, "after": cost.after(reached[key].nesting),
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
    rank = "local" if graph.local_only else "score"
    return sorted((s for s in scores if s[rank]),
                  key=lambda s: (-s[rank], -s["own"], s["path"],
                                 s["line"]))
