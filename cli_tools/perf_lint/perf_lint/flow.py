"""`perf-lint score model.method`: one entry point, ORM side effects included.

On top of the visible calls, follows what the ORM runs on its own: computes
of the fields read, and for a write the recomputes, inverses, constraints and
the searches needed to find the records to recompute."""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable

from .astutils import const_str
from .model import FieldAccess, FieldDecl, Finding, Project
from .score import (CallGraph, Cost, Key, _in_hook, add_gains,
                    display_name, summary)

#: (model name, field name)
FieldKey = tuple[str, str]

READS = {"read": ("read",), "web_read": ("web_read", "read"),
         "search_read": ("search_read", "search_fetch", "_search", "read"),
         "web_search_read": ("web_search_read", "search_fetch", "_search",
                             "web_read", "read")}
WRITES = ("write", "create", "web_save", "web_save_multi")
ENTRY_POINTS = {*READS, *WRITES, "unlink"}
#: provided by the ORM: never declared, nothing to follow
MAGIC_FIELDS = {"id", "display_name", "create_uid", "create_date",
                "write_uid", "write_date"}
#: a search on a many2one without index, same cost as the SD302 warning
NO_INDEX_COST = 3


@dataclass(frozen=True)
class Dependent:
    """A computed field, and the relations leading from it to the trigger."""
    model: str
    name: str
    hops: tuple[FieldKey, ...]


@dataclass
class Changes:
    recomputed: list[FieldKey]  # stored fields to compute again
    lookups: list[FieldKey]  # relations with no inverse to walk back
    wide: set[FieldKey]  # recomputed on all the children of a many2one


class UnknownTarget(Exception):
    pass


class FlowGraph(CallGraph):
    def __init__(self, project: Project, findings: list[Finding]) -> None:
        super().__init__(project, findings)
        self.project = project
        self.accesses: dict[Key, list[FieldAccess]] = defaultdict(list)
        self.writes: dict[Key, list[tuple[str, str, list[str] | None, int]]]
        self.writes = defaultdict(list)
        for mod in project.modules:
            for access in mod.accesses:
                owner = (access.klass.owner(mod.path) if access.klass
                         else mod.path)
                self.accesses[owner, access.method.name].append(access)
            for call in mod.calls:
                if call.model and not call.is_super \
                        and not _in_hook(mod, call.node.lineno) \
                        and call.name in ("write", "create"):
                    owner = (call.klass.owner(mod.path) if call.klass
                             else mod.path)
                    pos = (call.node.lineno, call.node.col_offset)
                    self.writes[owner, call.method.name].append((
                        call.model, call.name, call.fields,
                        mod.loop_depth[pos]))
        self.dependents: dict[FieldKey, list[Dependent]] = defaultdict(list)
        self.unresolved: dict[str, list[str]] = defaultdict(list)
        #: many2one fields the ORM can walk back through a one2many
        self.inversed: set[tuple[str | None, str | None]] = set()
        for model in project.registry:
            if model not in project.abstract:
                self._add_dependents(model)
        self._edge_cache: dict[Key, list[tuple[Key, int | None]]] = {}
        self._effects_cache: dict[Any, tuple[set[Key], set[Key]]] = {}

    # -- fields -------------------------------------------------------------
    def _methods(self, model: str, expr: ast.expr | None) -> set[Key]:
        """Methods behind compute=, inverse= or default=: a name, a function
        or a lambda calling some."""
        if expr is None:
            return set()
        name = const_str(expr)
        names = [name] if name else [
            n.attr if isinstance(n, ast.Attribute) else n.id
            for n in ast.walk(expr) if isinstance(n, (ast.Attribute, ast.Name))]
        return {key for n in names for key in self._lookup(model, n)}

    def _all_methods(self, model: str) -> set[Key]:
        """Own and inherited methods, overridden mixins included."""
        keys: set[Key] = set()
        todo, seen = [model], set()
        while todo:
            owner = todo.pop()
            if owner not in seen:
                seen.add(owner)
                keys |= self.by_owner[owner]
                todo += self.parents.get(owner, ())
        return keys

    def _depends(self, model: str, fdecl: FieldDecl) -> set[str]:
        related = fdecl.kw("related")
        if isinstance(related, str):
            return {related}
        explicit = fdecl.kwargs.get("depends")
        if isinstance(explicit, (ast.List, ast.Tuple)):
            return {s for s in map(const_str, explicit.elts) if s}
        names = {name for _o, name in self._methods(
            model, fdecl.kwargs.get("compute"))}
        return {path for key in self._all_methods(model) if key[1] in names
                for _mod, method in self.units[key].sites
                for path in method.depends} if names else set()

    def _add_dependents(self, model: str) -> None:
        for name, fdecl in self.project.fields_of(model).items():
            if fdecl.ftype == "One2many" and not fdecl.kw("domain"):
                self.inversed.add((fdecl.comodel, fdecl.kw("inverse_name")))
            for path in sorted(self._depends(model, fdecl)):
                hops: tuple[FieldKey, ...] = ()
                for key in self._walk(model, path):
                    if key is None:
                        self.unresolved[model].append(f"{model}.{name}: {path}")
                        break
                    self.dependents[key].append(Dependent(model, name, hops))
                    hops += (key,)

    def _walk(self, model: str | None,
              path: str) -> Iterable[FieldKey | None]:
        """The fields crossed by a path, then None if it cannot be resolved.
        A field of an _inherits parent also crosses the link to it."""
        for name in path.split("."):
            if name in MAGIC_FIELDS:
                return
            for key in self._locate(model, name):
                yield key
                fdecl = self.project.field(*key) if key else None
                if fdecl is None:
                    return
                model = fdecl.comodel

    def _locate(self, model: str | None,
                name: str) -> list[FieldKey] | list[None]:
        if model and name in self.project.fields_of(model):
            return [(model, name)]
        for parent, link in self.project.delegates.get(model or "", {}).items():
            found = self._locate(parent, name)
            if found[0]:
                return [(model or "", link), *found]  # type: ignore[list-item]
        return [None]

    def _is_stored(self, key: FieldKey) -> bool:
        fdecl = self.project.field(*key)
        return bool(fdecl) and (  # type: ignore[union-attr]
            fdecl.kw("store") is True
            or not (fdecl.kw("compute") or fdecl.kw("related")))

    def computes(self, key: FieldKey,
                 seen: frozenset[FieldKey] = frozenset()) -> dict[Key, bool]:
        """Methods run by reading an unstored field -> one record at a time?"""
        fdecl = self.project.field(*key)
        if fdecl is None or self._is_stored(key) or key in seen:
            return {}
        related = fdecl.kw("related")
        if isinstance(related, str):
            return {method: alone for hop in self._walk(key[0], related) if hop
                    for method, alone in self.computes(
                        hop, seen | {key}).items()}
        alone = fdecl.kw("recursive") is True
        return dict.fromkeys(
            self._methods(key[0], fdecl.kwargs.get("compute")), alone)

    # -- writes -------------------------------------------------------------
    def changes(self, keys: Iterable[FieldKey], created: bool = False,
                deleted: bool = False) -> Changes:
        """What the ORM recomputes once these fields are modified."""
        result = Changes([], [], set())
        first = set(keys)
        seen = set(first)
        # (field, still on the created records?)
        todo = [(key, created) for key in sorted(first)]
        while todo:
            key, new = todo.pop(0)
            for dep in self.dependents.get(key, ()):
                if deleted and key in first and not dep.hops:
                    continue  # the record itself is gone
                last = self.project.field(*dep.hops[-1]) if dep.hops else None
                if new and last and last.ftype == "Many2one":
                    continue  # nothing refers to a new record yet
                target = (dep.model, dep.name)
                hops = [(hop, self.project.field(*hop)) for hop in dep.hops]
                for hop, fdecl in hops:
                    if fdecl and self._is_stored(hop) \
                            and hop not in result.lookups \
                            and fdecl.ftype in ("Many2one", "Many2many") \
                            and hop not in self.inversed:
                        result.lookups.append(hop)
                if target in seen:
                    continue
                seen.add(target)
                todo.append((target, new and not dep.hops))
                if self._is_stored(target):
                    result.recomputed.append(target)
                    if any(f and f.ftype == "Many2one" for _h, f in hops):
                        result.wide.add(target)
        return result

    def _compute_methods(self, keys: Iterable[FieldKey]) -> set[Key]:
        return {method for model, name in keys
                if (fdecl := self.project.field(model, name))
                for method in self._methods(model, fdecl.kwargs.get("compute"))}

    def _constraints(self, keys: Iterable[FieldKey]) -> set[Key]:
        names: dict[str, set[str]] = defaultdict(set)
        for model, name in keys:
            names[model].add(name)
        return {key for model, changed in names.items()
                for key in self._all_methods(model)
                for _mod, method in self.units[key].sites
                if changed.intersection(method.constrains)}

    def _inverses(self, keys: Iterable[FieldKey]) -> set[Key]:
        return {method for model, name in keys
                if (fdecl := self.project.field(model, name))
                for method in self._methods(model, fdecl.kwargs.get("inverse"))}

    # -- implicit edges, inside method bodies ---------------------------------
    def _effects(self, model: str, names: list[str],
                 created: bool) -> tuple[set[Key], set[Key]]:
        """(methods run by each such write, methods run once at flush)."""
        cache_key = (model, frozenset(names), created)
        if cache_key not in self._effects_cache:
            keys = [(model, n) for n in names
                    if n in self.project.fields_of(model)]
            changed = self.changes(keys, created)
            self._effects_cache[cache_key] = (
                self._inverses(keys) | self._constraints(keys),
                self._compute_methods(changed.recomputed)
                | self._constraints(changed.recomputed))
        return self._effects_cache[cache_key]

    def _edges(self, key: Key) -> list[tuple[Key, int | None]]:
        if key not in self._edge_cache:
            edges: list[tuple[Key, int | None]] = [*self.units[key].calls]
            for access in self.accesses.get(key, ()):
                located = self._locate(access.model, access.name)[-1]
                if located is None:
                    continue
                if not access.is_write:
                    edges += [(method, access.nesting if alone else None)
                              for method, alone in
                              self.computes(located).items()]
                    continue
                if key in self._compute_methods([located]):
                    continue  # a compute filling its own field
                edges += [(method, access.nesting)
                          for method in self._lookup(access.model, "write")]
                self._add_effects(edges, access.model, [access.name], False,
                                  access.nesting)
            for model, name, fields, nesting in self.writes.get(key, ()):
                if fields is not None:
                    self._add_effects(edges, model, fields, name == "create",
                                      nesting)
            self._edge_cache[key] = [e for e in edges if e[0] != key
                                     and not self._is_cached(e[0])]
        return self._edge_cache[key]

    def _add_effects(self, edges: list[tuple[Key, int | None]], model: str,
                     names: list[str], created: bool, nesting: int) -> None:
        each, once = self._effects(model, names, created)
        edges += [(method, nesting) for method in sorted(each)]
        edges += [(method, None) for method in sorted(once)]

    # -- entry points ---------------------------------------------------------
    def explain(self, model: str, method: str,
                fields: list[str] | None = None) -> dict[str, Any]:
        """The cost of calling model.method, grouped by why the code runs."""
        flow = _Flow(self, model)
        if method in READS:
            flow.read(READS[method], fields, search="search" in method)
        elif method in WRITES:
            if method == "create":
                flow.create(model, fields)
            else:
                # one write() per record in web_save_multi
                flow.write(fields or [], int(method == "web_save_multi"))
            if method.startswith("web_save"):
                flow.call(method, 0)
                flow.read(("web_read", "read"), fields, search=False)
        elif method == "unlink":
            flow.unlink()
        else:
            flow.call(method, 0)
        return flow.result(method, fields)

    def check_target(self, model: str, method: str,
                     fields: list[str] | None) -> None:
        if model not in self.project.registry:
            raise UnknownTarget(f"unknown model: {model}")
        if method not in ENTRY_POINTS and not self._lookup(model, method):
            raise UnknownTarget(f"unknown method: {model}.{method}")
        if fields and method not in ENTRY_POINTS - {"unlink"}:
            raise UnknownTarget("--fields only applies to "
                                + ", ".join(sorted(ENTRY_POINTS - {"unlink"})))
        for name in fields or ():
            if name not in MAGIC_FIELDS and not self._locate(model, name)[0]:
                raise UnknownTarget(f"unknown field: {model}.{name}")

    def rank_fields(self, model: str, method: str) -> list[dict[str, Any]]:
        """The cost of writing each writable field, most expensive first."""
        rows = []
        for name, fdecl in self.project.fields_of(model).items():
            computed = fdecl.kw("compute") or fdecl.kw("related")
            if computed and not fdecl.kw("inverse") \
                    and fdecl.kw("readonly", True) is not False:
                continue
            flow = self.explain(model, method, [name])
            rows.append({"field": name, **flow})
        return sorted(rows, key=lambda r: (-r["score"], r["field"]))


class _Flow:
    """Collects the methods and queries behind one entry point."""

    def __init__(self, graph: FlowGraph, model: str) -> None:
        self.graph = graph
        self.model = model
        self.seeds: dict[Key, tuple[int, str]] = {}
        self.extra: list[tuple[str, Cost]] = []  # queries of the ORM itself
        self.notes: dict[str, str] = {}
        self.models = {model}

    def add(self, methods: Iterable[Key], group: str, nesting: int = 0) -> None:
        for key in sorted(methods):
            if not self.graph._is_cached(key):
                self.seeds.setdefault(key, (nesting, group))

    def query(self, group: str, label: str, nesting: int = 0,
              base: int = 1) -> None:
        self.extra.append((group, Cost(base, nesting, label, "", 0)))

    def call(self, method: str, nesting: int, model: str | None = None) -> None:
        self.add(self.graph._lookup(model or self.model, method), "own code",
                 nesting)

    def read(self, methods: Iterable[str], fields: list[str] | None,
             search: bool) -> None:
        for method in methods:
            self.call(method, 0)
        if search:
            self.query("own code", "search()")
            self.query("own code", "search_count() when the page is full")
        self.query("own code", f"fetch {self.model}")
        project = self.graph.project
        names = fields if fields is not None else list(
            project.fields_of(self.model))
        count = 0
        for name in names:
            located = self.graph._locate(self.model, name)[-1]
            methods_of = self.graph.computes(located) if located else {}
            count += bool(methods_of)
            for key, alone in methods_of.items():
                self.add([key], "computes read", int(alone))
        self.notes["computes read"] = f"{count} unstored field(s)" + (
            ", upper bound: use --fields" if fields is None else "")

    def _changed(self, changes: Changes) -> None:
        graph = self.graph
        self.add(graph._compute_methods(changes.recomputed), "recompute")
        self.add(graph._constraints(changes.recomputed), "constraints")
        models = {model for model, _name in changes.recomputed}
        self.models |= models
        if changes.recomputed:
            note = (f"{len(changes.recomputed)} stored field(s) on "
                    f"{len(models)} model(s)")
            if changes.wide:
                note += f", {len(changes.wide)} on many records"
            self.notes["recompute"] = note
        for model, name in changes.lookups:
            fdecl = graph.project.field(model, name)
            slow = bool(fdecl and fdecl.ftype == "Many2one"
                        and not fdecl.kw("index", False))
            self.query("record lookup",
                       f"search {model} by {name}"
                       + (", no index" if slow else ""),
                       base=1 + NO_INDEX_COST * slow)

    def write(self, fields: list[str], nesting: int) -> None:
        graph = self.graph
        self.call("write", nesting)
        self.query("own code", f"UPDATE {self.model}")
        keys = []
        for name in fields:
            for located in graph._locate(self.model, name)[-1:]:
                if located:
                    keys.append(located)
                    if located[0] != self.model:  # _inherits
                        self.call("write", nesting, located[0])
        self.add(graph._inverses(keys), "inverse", nesting)
        self.add(graph._constraints(keys), "constraints", nesting)
        self._changed(graph.changes(keys))

    def create(self, model: str, fields: list[str] | None) -> None:
        graph = self.graph
        for parent in graph.project.delegates.get(model, {}):
            self.create(parent, None)
        declared = graph.project.fields_of(model)
        given = {(model, n) for n in fields or () if n in declared}
        self.call("create", 0, model)
        self.call("default_get", 0, model)
        self.query("own code", f"INSERT {model}")
        for name, fdecl in declared.items():
            if (model, name) not in given:
                self.add(graph._methods(model, fdecl.kwargs.get("default")),
                         "defaults")
        self.add(graph._inverses(given), "inverse")
        everything = [(model, name) for name in declared]
        changes = graph.changes(everything, created=True)
        # a stored compute runs even when it depends on nothing
        changes.recomputed = [key for key in dict.fromkeys(
            [k for k in everything if graph._is_stored(k)
             and declared[k[1]].kw("compute")] + changes.recomputed)
            if key not in given]
        self.add(graph._constraints(given if fields is not None
                                    else everything), "constraints")
        self._changed(changes)

    def unlink(self) -> None:
        graph = self.graph
        self.call("unlink", 0)
        self.query("own code", f"DELETE {self.model}")
        self.add({key for key in graph._all_methods(self.model)
                  if any(method.is_ondelete
                         for _mod, method in graph.units[key].sites)},
                 "ondelete checks")
        self._changed(graph.changes(
            [(self.model, name)
             for name in graph.project.fields_of(self.model)], deleted=True))

    def result(self, method: str, fields: list[str] | None) -> dict[str, Any]:
        graph = self.graph
        reached = graph.reach(self.seeds, graph._edges)
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for key, where in reached.items():
            for cost in graph.units[key].costs:
                nesting, value = cost.at(where.nesting)
                groups[where.group].append(
                    graph.contribution(reached, value, nesting, key, cost))
        for group, cost in self.extra:
            nesting, value = cost.at(0)
            groups[group].append({
                "cost": value, "after": value, "solvability": None,
                "loops": nesting, "what": cost.label,
                "path": "", "line": 0, "chain": []})
        unknown = sum(fields_ is None for key in reached
                      for _m, _n, fields_, _l in graph.writes.get(key, ()))
        every = [c for costs in groups.values() for c in costs]
        score = sum(c["cost"] for c in every)
        add_gains(every, score)
        return {
            "method": display_name((self.model, method)),
            "fields": fields,
            **summary(score, [(c["cost"], c["after"], c["solvability"] or 0)
                              for c in every]),
            "groups": sorted(({
                "why": why, "note": self.notes.get(why, ""),
                "score": sum(c["cost"] for c in costs),
                "top": sorted(costs, key=lambda c: (
                    -c["cost"], c["path"], c["line"]))[:graph.max_costs],
            } for why, costs in groups.items()), key=lambda g: -g["score"]),
            "unresolved": {
                "depends": sorted(path for model in self.models
                                  for path in graph.unresolved.get(model, ())),
                "writes": unknown,
            },
        }
