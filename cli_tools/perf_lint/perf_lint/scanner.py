"""Second pass: per-function walk collecting query events and domain terms.

Runs after the whole project is parsed so recordset resolution can use the
cross-file field registry (e.g. partner_id -> res.partner)."""
from __future__ import annotations

import ast
import re

from .astutils import const_str, is_cursor, is_env
from .constants import (
    CHAIN_METHODS, DOMAIN_METHODS, FLUSH_METHODS, HTTP_VERBS,
    PER_RECORD_LAMBDA,
    PY_AGGREGATES, QUERY_METHODS, RELATIONAL, SAME_RECORDS, SEARCHY,
    WRITE_METHODS,
)
from .model import (
    CallSite, DomainTerm, FieldAccess, FieldInfo, MethodInfo, ModelClass,
    ModuleCtx, Project, QueryEvent,
)

#: what a name/expression holds:
#: ("model" | "record" | "search_result", model name when resolvable)
Resolved = tuple[str, "str | None"]

#: cr.postcommit.add(function), also used as a decorator
HOOK_RE = re.compile(r"\b(pre|post)(commit|rollback)\.add$")


def searchy_call(e: ast.AST, depth: int = 0) -> ast.Call | None:
    """The search()/search_fetch() call at the root of a chain, or None.

    Follows chain methods so `self.search(d).sudo()` yields the search."""
    if depth > 8 or not isinstance(e, ast.Call) \
            or not isinstance(e.func, ast.Attribute):
        return None
    if e.func.attr in SEARCHY:
        return e
    if e.func.attr in CHAIN_METHODS:
        return searchy_call(e.func.value, depth + 1)
    return None


def _has_limit(call: ast.Call) -> bool:
    return any(kw.arg == "limit" for kw in call.keywords)


def _needs_python(call: ast.Call) -> bool:
    """filtered(lambda r: clean(r.ref) == ref) or filtered(lambda r: r._ok()):
    no domain does that. With `and`, the other parts can still move to it."""
    fn = call.args[0] if call.args else None
    if not isinstance(fn, ast.Lambda) or not fn.args.args \
            or not isinstance(call.func, ast.Attribute) \
            or call.func.attr != "filtered":
        return False
    param = fn.args.args[0].arg
    tests = fn.body.values if isinstance(fn.body, ast.BoolOp) \
        and isinstance(fn.body.op, ast.And) else [fn.body]
    return all(any(isinstance(n, ast.Call) and (
        any(param in _names(arg) for arg in n.args)
        or isinstance(n.func, ast.Attribute)
        and n.func.attr not in SAME_RECORDS  # r.sudo().state
        and _record_name(n.func.value) == param)
        for n in ast.walk(test)) for test in tests)


def _record_name(e: ast.AST) -> str | None:
    """r for r, r.sudo(), r.sudo().with_company(c)..."""
    while isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) \
            and e.func.attr in SAME_RECORDS:
        e = e.func.value
    return e.id if isinstance(e, ast.Name) else None


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _written_fields(call: ast.Call) -> list[str] | None:
    """Field names in write({...}) / create({...}) / create([{...}])."""
    arg = call.args[0] if call.args else None
    vals = ([arg.elt] if isinstance(arg, ast.ListComp)
            else arg.elts if isinstance(arg, ast.List) else [arg])
    names: list[str] = []
    for val in vals:
        if not isinstance(val, ast.Dict):
            return None
        for key in val.keys:
            name = const_str(key)
            if name is None:
                return None
            names.append(name)
    return names


class FuncScanner(ast.NodeVisitor):
    """Walks one function, tracking which names hold recordsets, which
    statements execute inside a loop, and every ORM query/write call."""

    def __init__(self, mod: ModuleCtx, project: Project,
                 klass: ModelClass | None, method: MethodInfo) -> None:
        self.mod = mod
        self.project = project
        self.klass = klass
        self.method = method
        self.symbols: dict[str, Resolved] = {}
        if klass and klass.is_model:
            self.symbols["self"] = ("model", klass.model)
        #: name -> how many records it holds, see count()
        self.counts = {"self": "self"}
        self.loops: list[ast.AST] = []
        #: how many of `loops` are over self
        self.self_loops = 0
        #: in a try inside a loop: a raise may not end that loop
        self.caught = False
        #: per-record lambda -> the recordset it runs over
        self.lambda_loops: dict[ast.Lambda, ast.expr] = {}
        self.in_hook = False
        self.hook_lambdas: set[ast.AST] = set()
        #: name -> the browse(loop variable) call it was assigned from
        self.browsed: dict[str, ast.Call] = {}
        #: name -> the search() call it was assigned from (for limit= checks)
        self.search_origin: dict[str, ast.Call] = {}

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.expr):
            self.mod.loop_depth.setdefault(
                (node.lineno, node.col_offset), len(self.loops))
            self.mod.self_depth.setdefault(
                (node.lineno, node.col_offset), self.self_loops)
        super().visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        """Not scanned: it ends the loops, so it never runs once per record,
        unless it is caught inside one."""
        if self.caught:
            self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        before = self.caught
        self.caught = before or bool(self.loops and node.handlers)
        for stmt in node.body:
            self.visit(stmt)
        self.caught = before
        for part in [*node.handlers, *node.orelse, *node.finalbody]:
            self.visit(part)

    def _field(self, model: str | None, name: str) -> FieldInfo:
        info = self.project.field_info(model, name)
        self.mod.looked_up[model, name] = info
        return info

    # -- recordset resolution ---------------------------------------------
    def resolve(self, e: ast.AST, depth: int = 0) -> Resolved | None:
        if depth > 8:
            return None
        if isinstance(e, ast.Name):
            return self.symbols.get(e.id)
        if isinstance(e, ast.Attribute):
            if e.attr in ("env", "ids", "id"):
                return None
            base = self.resolve(e.value, depth + 1)
            if not base:
                return None
            ftype, comodel, _delegates = self._field(base[1], e.attr)
            if ftype:  # known field: recordset only if relational
                if ftype in RELATIONAL:
                    return ("record", comodel)
                # a Reference points to a record of any model
                return ("record", None) if ftype == "Reference" else None
            if e.attr == "_origin":
                return base
            if e.attr.startswith("_"):  # _context, _ids, _fields...
                return None
            # unknown attribute on a recordset: assume it may be one too
            return ("record", None)
        if isinstance(e, ast.Subscript):
            if is_env(e.value):
                return ("model", const_str(e.slice))
            base = self.resolve(e.value, depth + 1)
            return base  # slicing a recordset keeps its nature
        if isinstance(e, ast.Call):
            f = e.func
            if isinstance(f, ast.Name) and f.id == "super":
                return self.symbols.get("self")
            if isinstance(f, ast.Attribute):
                if isinstance(f.value, ast.Call) \
                        and isinstance(f.value.func, ast.Name) \
                        and f.value.func.id == "super":
                    base = self.symbols.get("self")
                else:
                    base = self.resolve(f.value, depth + 1)
                if base and f.attr in CHAIN_METHODS:
                    if f.attr in SEARCHY:
                        return ("search_result", base[1])
                    if f.attr in ("browse", "create", "copy"):
                        return ("record", base[1])
                    return base
        return None

    def count(self, e: ast.AST | None) -> str:
        """How many records an expression holds: "one", "self" (as many as
        self, or fewer) or "" when unknown."""
        if isinstance(e, ast.Name):
            return self.counts.get(e.id, "")
        if isinstance(e, ast.Attribute):
            if e.attr == "_origin":
                return self.count(e.value)
            base = self.resolve(e.value)
            if base and self._field(base[1], e.attr)[0] == "Many2one":
                return self.count(e.value)
        if isinstance(e, ast.Subscript) and self.resolve(e.value) \
                and isinstance(e.slice, ast.Constant) \
                and type(e.slice.value) is int:
            return "one"
        if isinstance(e, ast.Call):
            f = e.func
            if isinstance(f, ast.Name) and f.id == "super":
                return self.count(e.args[1]) if len(e.args) > 1 else "self"
            if isinstance(f, ast.Attribute):
                if f.attr in SAME_RECORDS:
                    return self.count(f.value)
                if f.attr in SEARCHY and any(
                        kw.arg == "limit" and isinstance(kw.value, ast.Constant)
                        and kw.value.value == 1 for kw in e.keywords):
                    return "one"
                if f.attr == "create" and e.args \
                        and isinstance(e.args[0], ast.Dict):
                    return "one"
        return ""

    # -- loops --------------------------------------------------------------
    def _enter(self, loop: ast.AST, over: ast.AST | None) -> int:
        """Returns what self_loops was, to set it back after the loop."""
        before = self.self_loops
        self.loops.append(loop)
        self.self_loops += self.count(over) == "self"
        return before

    def _leave(self, before: int) -> None:
        self.loops.pop()
        self.self_loops = before

    def _set_target(self, target: ast.AST, over: ast.AST) -> None:
        kind = self.resolve(over)
        if isinstance(target, ast.Name):
            if kind:
                self.symbols[target.id] = ("record", kind[1])
            self.counts[target.id] = "one" if kind else ""

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)  # evaluated once, outside the loop
        before = self._enter(node, node.iter)
        self._set_target(node.target, node.iter)
        for stmt in node.body:
            self.visit(stmt)
        self._leave(before)
        for stmt in node.orelse:  # runs once, after the loop
            self.visit(stmt)

    def visit_While(self, node: ast.While) -> None:
        self.loops.append(node)  # test + body both run per iteration
        self.visit(node.test)
        for stmt in node.body:
            self.visit(stmt)
        self.loops.pop()
        for stmt in node.orelse:
            self.visit(stmt)

    def _visit_comp(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp
                    | ast.DictComp, elts: list[ast.expr]) -> None:
        before, counts = self.self_loops, dict(self.counts)
        for i, gen in enumerate(node.generators):
            self.visit(gen.iter)
            if i == 0:  # the next iterables run once per item of this one
                self._enter(node, gen.iter)
            self._set_target(gen.target, gen.iter)
        for gen in node.generators:
            for cond in gen.ifs:
                self.visit(cond)
        for e in elts:
            self.visit(e)
        self._leave(before)
        self.counts = counts

    def visit_ListComp(
            self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp,
    ) -> None:
        self._visit_comp(node, [node.elt])

    visit_SetComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node, [node.key, node.value])

    def visit_Lambda(self, node: ast.Lambda) -> None:
        if node in self.lambda_loops:  # runs once per record
            outer, counts = self.symbols, self.counts
            records = self.lambda_loops[node]
            over = self.resolve(records)
            before = self._enter(node, records)
            if over and node.args.args:
                name = node.args.args[0].arg
                self.symbols = {**outer, name: ("record", over[1])}
                self.counts = {**counts, name: "one"}
            self.visit(node.body)
            self._leave(before)
            self.symbols, self.counts = outer, counts
        elif node in self.hook_lambdas:
            self._visit_hook(node)
        else:
            self.generic_visit(node)

    # -- transaction hooks ----------------------------------------------------
    def _visit_hook(self, node: ast.FunctionDef | ast.Lambda) -> None:
        self.mod.hooks.append((node.lineno, node.end_lineno or 0))
        outer, self.in_hook = self.in_hook, True
        self.generic_visit(node)
        self.in_hook = outer

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if any(HOOK_RE.search(ast.unparse(d)) for d in node.decorator_list) \
                or any(isinstance(arg, ast.Name) and arg.id == node.name
                       for call in ast.walk(self.method.node)
                       if isinstance(call, ast.Call)
                       and HOOK_RE.search(ast.unparse(call.func))
                       for arg in call.args):
            self._visit_hook(node)
        else:
            self.generic_visit(node)

    # -- assignments ----------------------------------------------------------
    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        kind, count = self.resolve(node.value), self.count(node.value)
        origin = (searchy_call(node.value)
                  if kind and kind[0] == "search_result" else None)
        for t in node.targets:
            if isinstance(t, ast.Name):
                self.counts[t.id] = count
                if kind:
                    self.symbols[t.id] = kind
                else:
                    self.symbols.pop(t.id, None)
                if origin:
                    self.search_origin[t.id] = origin
                else:
                    self.search_origin.pop(t.id, None)
                self.browsed.pop(t.id, None)
                if browse := self._browse_in_loop(node.value):
                    self.browsed[t.id] = browse
            else:
                self.visit(t)

    # -- loops over records ---------------------------------------------------
    def _loop_targets(self) -> set[str]:
        return {n.id for loop in self.loops for t in (
            [loop.target] if isinstance(loop, ast.For)
            else [g.target for g in getattr(loop, "generators", ())])
            for n in ast.walk(t) if isinstance(n, ast.Name)} | {
            arg.arg for loop in self.loops if isinstance(loop, ast.Lambda)
            for arg in loop.args.args}

    def _browse_in_loop(self, e: ast.AST) -> ast.Call | None:
        """The browse(id) at the root of a chain, when `id` is a single one
        that comes from the loop."""
        while isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute):
            if e.func.attr == "with_prefetch":
                return None
            if e.func.attr == "browse":
                arg = e.args[0] if e.args else None
                if arg is None or isinstance(arg, (
                        ast.List, ast.ListComp, ast.Tuple, ast.GeneratorExp)):
                    return None
                name = arg.slice if isinstance(arg, ast.Subscript) else arg
                label = const_str(name) or getattr(name, "attr", None) \
                    or getattr(name, "id", None)
                # an unnamed value, a slice or `ids` may hold many
                single = label and not label.endswith("s")
                return e if single and self._loop_targets() & _names(arg) \
                    else None
            if e.func.attr not in CHAIN_METHODS:
                return None
            e = e.func.value
        return None

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if self.loops and isinstance(node.op, (ast.BitOr, ast.Add)) \
                and isinstance(node.target, ast.Name) \
                and self.resolve(node.target) and self.resolve(node.value):
            self.mod.union_in_loop.append(node)
        self.generic_visit(node)
        if isinstance(node.target, ast.Name):
            self.counts[node.target.id] = ""

    def visit_Compare(self, node: ast.Compare) -> None:
        if self.loops and len(node.ops) == 1 \
                and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            records, targets = node.comparators[0], self._loop_targets()
            many = self.resolve(records)
            if many and many[1] and self.resolve(node.left) \
                    and targets & _names(node.left) \
                    and not targets & _names(records):
                self.mod.membership_in_loop.append(node)
        self.generic_visit(node)

    # -- fields ---------------------------------------------------------------
    def visit_Attribute(self, node: ast.Attribute) -> None:
        owner = self.resolve(node.value)
        if owner:
            browse = (self.browsed.get(node.value.id)
                      if isinstance(node.value, ast.Name)
                      else self._browse_in_loop(node.value))
            if browse and self.loops and isinstance(node.ctx, ast.Load) \
                    and node.attr != "id" \
                    and self._field(owner[1], node.attr)[0] \
                    and all(browse is not hit[0]
                            for hit in self.mod.browse_in_loop):
                self.mod.browse_in_loop.append(
                    (browse, self.klass, self.method))
            self._add_access(owner[1], node.attr,
                             isinstance(node.ctx, ast.Store))
        self.generic_visit(node)

    def _add_path(self, model: str | None, path: str) -> None:
        """The fields read by mapped('partner_id.name')."""
        for name in path.split("."):
            self._add_access(model, name, False)
            model = self._field(model, name)[1]

    def _add_access(self, model: str | None, name: str,
                    is_write: bool) -> None:
        ftype, _comodel, delegates = self._field(model, name)
        if model and (ftype or delegates) and not self.in_hook:
            self.mod.accesses.append(FieldAccess(
                model, name, is_write, len(self.loops), self.klass,
                self.method))

    # -- subscripts -----------------------------------------------------------
    def visit_Subscript(self, node: ast.Subscript) -> None:
        self._check_search_slice(node)
        self.generic_visit(node)

    def _check_search_slice(self, node: ast.Subscript) -> None:
        """Collect search(...)[0] / search(...)[:N] over an unlimited
        search — the rows were all fetched just to keep the first few."""
        if isinstance(node.value, ast.Subscript):
            return  # search()[:1][0]: the inner subscript already hit
        idx = node.slice
        first_index = (isinstance(idx, ast.Constant)
                       and type(idx.value) is int and idx.value == 0)
        head_slice = (isinstance(idx, ast.Slice)
                      and idx.lower is None and idx.step is None
                      and isinstance(idx.upper, ast.Constant)
                      and type(idx.upper.value) is int)
        if not (first_index or head_slice):
            return
        recv = self.resolve(node.value)
        if not recv or recv[0] != "search_result":
            return
        call = searchy_call(node.value)
        if call is None and isinstance(node.value, ast.Name):
            call = self.search_origin.get(node.value.id)
        if call is None or _has_limit(call):
            return  # unknown origin or already limited: stay quiet
        self.mod.search_slice.append((node, self.klass, self.method))

    # -- calls ------------------------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in PER_RECORD_LAMBDA:
            for a in list(node.args) + [kw.value for kw in node.keywords]:
                if isinstance(a, ast.Lambda):
                    self.lambda_loops[a] = func.value

        if isinstance(func, ast.Attribute) and func.attr == "add" \
                and HOOK_RE.search(ast.unparse(func)):
            self.hook_lambdas.update(
                a for a in node.args if isinstance(a, ast.Lambda))

        if isinstance(func, ast.Name) and func.id == "len" and node.args:
            a = node.args[0]
            if (isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute)
                    and a.func.attr in SEARCHY
                    and self.resolve(a.func.value)):
                self.mod.len_search.append((node, self.klass, self.method))

        if isinstance(func, ast.Name) and func.id in PY_AGGREGATES \
                and node.args:
            a = node.args[0]
            if (isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute)
                    and a.func.attr == "mapped" and a.args
                    and const_str(a.args[0])):
                recv = self.resolve(a.func.value)
                if recv and recv[0] == "search_result":
                    self.mod.agg_over_search.append(
                        (node, self.klass, self.method))

        if isinstance(func, ast.Name):
            self.mod.calls.append(CallSite(
                node, func.id, None, True, False, self.klass, self.method))
        elif isinstance(func, ast.Attribute) and self.klass \
                and not self.klass.is_model \
                and isinstance(func.value, ast.Name) \
                and func.value.id == "self":
            self.mod.calls.append(CallSite(
                node, func.attr, self.klass.owner(self.mod.path), False,
                False, self.klass, self.method))
        elif isinstance(func, ast.Attribute) \
                and (called_on := self.resolve(func.value)):
            is_super = (isinstance(func.value, ast.Call)
                        and isinstance(func.value.func, ast.Name)
                        and func.value.func.id == "super"
                        and func.attr == self.method.name)
            self.mod.calls.append(CallSite(
                node, func.attr, called_on[1], False, is_super,
                self.klass, self.method,
                _written_fields(node) if func.attr in WRITE_METHODS
                else None, self.count(func.value)))
            path = const_str(node.args[0]) if node.args else None
            if func.attr in PER_RECORD_LAMBDA and path:
                self._add_path(called_on[1], path)

        if isinstance(func, ast.Attribute):
            fname = func.attr
            if fname in HTTP_VERBS and isinstance(func.value, ast.Name) \
                    and func.value.id == "requests":
                self.mod.http_requests.append(node)
            elif fname == "ref" and is_env(func.value):
                self._add_event(node, "env.ref", "read", None)
            elif fname == "execute":
                if is_cursor(func.value):
                    self._add_event(node, fname, "read", None)
            elif fname in ("filtered", "sorted"):
                recv = self.resolve(func.value)
                if recv and self._joins_the_loop(node):
                    self.mod.filtered_join.append(
                        (node, self.klass, self.method))
                if recv and recv[0] == "search_result" \
                        and not _needs_python(node):
                    lst = (self.mod.filtered_after_search
                           if fname == "filtered"
                           else self.mod.sorted_after_search)
                    lst.append((node, self.klass, self.method))
            elif fname in FLUSH_METHODS:
                v = func.value
                if is_env(v) or self.resolve(v) or (
                        isinstance(v, ast.Attribute)
                        and v.attr == "registry"):
                    self._add_event(node, fname, "flush", None)
            elif fname in QUERY_METHODS or fname in WRITE_METHODS:
                recv = self.resolve(func.value)
                if recv:
                    kind = "write" if fname in WRITE_METHODS else "read"
                    self._add_event(node, fname, kind, recv[1])
        self.generic_visit(node)

    def _joins_the_loop(self, call: ast.Call) -> bool:
        """rows.filtered(lambda r: r.x == item...) in `for item in items`,
        where `rows` is the same set at every iteration."""
        fn = call.args[0] if call.args else None
        if not (isinstance(fn, ast.Lambda) and fn.args.args
                and isinstance(call.func, ast.Attribute)):
            return False
        targets = self._loop_targets()
        # names set in the loop body change with the iteration as well
        changing = targets | {
            n.id for loop in self.loops for n in ast.walk(loop)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        if changing & _names(call.func.value):
            return False
        param = fn.args.args[0].arg
        tests = fn.body.values if isinstance(fn.body, ast.BoolOp) \
            and isinstance(fn.body.op, ast.And) else [fn.body]
        return any(
            isinstance(t, ast.Compare) and len(t.ops) == 1
            and isinstance(t.ops[0], ast.Eq)
            and any(param in _names(a) and param not in _names(b)
                    and targets & _names(b)
                    for a, b in ((t.left, t.comparators[0]),
                                 (t.comparators[0], t.left)))
            for t in tests)

    def _add_event(self, node: ast.Call, fname: str, kind: str,
                   model: str | None) -> None:
        batched = bool(fname == "create" and node.args and isinstance(
            node.args[0], (ast.List, ast.ListComp, ast.GeneratorExp,
                           ast.Tuple)))
        empty = bool(fname in SEARCHY | {"search_read"}
                     and node.args and isinstance(node.args[0], ast.List)
                     and not node.args[0].elts
                     and not any(kw.arg == "limit" for kw in node.keywords))
        self.mod.query_events.append(QueryEvent(
            node, fname, kind, model, bool(self.loops), batched, empty,
            self.klass, self.method))
        if fname in DOMAIN_METHODS and node.args \
                and isinstance(node.args[0], ast.List):
            self._extract_domain(node.args[0], model)

    def _extract_domain(self, domain: ast.List, model: str | None) -> None:
        searched = frozenset(
            name for term in domain.elts
            if isinstance(term, (ast.Tuple, ast.List)) and term.elts
            and (name := const_str(term.elts[0])))
        for term in domain.elts:
            if isinstance(term, (ast.Tuple, ast.List)) \
                    and len(term.elts) == 3:
                fname = const_str(term.elts[0])
                op = const_str(term.elts[1])
                if fname and op:
                    self.mod.domain_terms.append(DomainTerm(
                        model, fname.split(".")[0], "." in fname, op,
                        term.elts[2], term, self.klass, self.method, searched))


def scan_module(mod: ModuleCtx, project: Project) -> None:
    """Scan every method of every class, controllers included, plus
    module-level functions (migration scripts, hooks)."""
    for klass in mod.models + mod.other_classes:
        for m in klass.methods.values():
            scanner = FuncScanner(mod, project, klass, m)
            for stmt in m.node.body:
                scanner.visit(stmt)
    for m in mod.functions:
        scanner = FuncScanner(mod, project, None, m)
        for stmt in m.node.body:
            scanner.visit(stmt)
