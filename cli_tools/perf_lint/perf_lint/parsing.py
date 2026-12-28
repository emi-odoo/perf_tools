"""First pass: parse Odoo model classes, fields and method decorators."""
from __future__ import annotations

import ast
import importlib.util
import re
import sys

from .astutils import const_str, is_model_base
from .constants import RELATIONAL
from .model import FieldDecl, MethodInfo, ModelClass, ModuleCtx


def parse_field(name: str, call: ast.Call) -> FieldDecl | None:
    func = call.func
    if not (isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "fields"):
        return None
    ftype = func.attr
    kwargs = {kw.arg: kw.value for kw in call.keywords if kw.arg}
    comodel = None
    if ftype in RELATIONAL:
        if call.args:
            comodel = const_str(call.args[0])
        comodel = comodel or const_str(kwargs.get("comodel_name"))
        if ftype == "One2many" and len(call.args) > 1:
            kwargs.setdefault("inverse_name", call.args[1])
    return FieldDecl(name, ftype, call, kwargs, comodel)


def _index_columns(sql: str) -> set[tuple[str, ...]]:
    """{(a, b)} for `UNIQUE (a, b)`, up to the first expression."""
    columns: list[str] = []
    for part in sql.lower().partition("(")[2].split(","):
        m = re.fullmatch(r"\s*([a-z_]\w*)(?:\s+(?:asc|desc))?\s*(\).*)?",
                         part, re.S)
        if not m:
            break
        columns.append(m.group(1))
        if m.group(2):
            break
    return {tuple(columns)} if columns else set()


def parse_index(call: ast.Call) -> set[tuple[str, ...]]:
    """Columns of models.Constraint('UNIQUE (...)'), UniqueIndex or Index."""
    func = call.func
    if not (isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "models"
            and func.attr in ("Constraint", "UniqueIndex", "Index")):
        return set()
    sql = const_str(call.args[0]) if call.args else None
    if not sql or func.attr == "Constraint" and "unique" not in sql.lower():
        return set()
    return _index_columns(sql)


def parse_sql_constraints(value: ast.expr) -> set[tuple[str, ...]]:
    """Same, for _sql_constraints = [(name, 'unique(...)', message)]."""
    return {columns for item in getattr(value, "elts", ())
            if isinstance(item, ast.Tuple) and len(item.elts) > 1
            and (sql := const_str(item.elts[1])) and "unique" in sql.lower()
            for columns in _index_columns(sql)}


def parse_method(node: ast.FunctionDef | ast.AsyncFunctionDef) -> MethodInfo:
    info = MethodInfo(node, node.name)
    for dec in node.decorator_list:
        if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "api"):
            args = [s for s in (const_str(a) for a in dec.args) if s]
            if dec.func.attr == "depends":
                info.depends.extend(args)
            elif dec.func.attr == "constrains":
                info.constrains.extend(args)
            elif dec.func.attr == "ondelete":
                info.is_ondelete = True
    info.is_single = any(
        isinstance(stmt, ast.Expr)
        and ast.unparse(stmt) == "self.ensure_one()" for stmt in node.body)
    return info


def parse_class(node: ast.ClassDef) -> ModelClass:
    bases = {ast.unparse(b).rpartition(".")[2]
             for b in node.bases if is_model_base(b)}
    name: str | None = None
    inherit: str | None = None
    inherits: list[str] = []
    delegates: dict[str, str] = {}
    order: str | None = None
    order_node: ast.stmt | None = None
    fields: dict[str, FieldDecl] = {}
    methods: dict[str, MethodInfo] = {}
    indexes: set[tuple[str, ...]] = set()
    parent_store = is_view = False
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                and isinstance(stmt.targets[0], ast.Name):
            tname = stmt.targets[0].id
            if tname == "_name":
                name = const_str(stmt.value)
            elif tname == "_parent_store":
                parent_store = isinstance(stmt.value, ast.Constant) \
                    and stmt.value.value is True
            elif tname == "_auto":
                is_view = isinstance(stmt.value, ast.Constant) \
                    and stmt.value.value is False
            elif tname == "_sql_constraints":
                indexes |= parse_sql_constraints(stmt.value)
            elif tname == "_order":
                order = const_str(stmt.value)
                order_node = stmt
            elif tname == "_inherit":
                inherit = const_str(stmt.value)
                if inherit is None and isinstance(stmt.value, ast.List) \
                        and stmt.value.elts:
                    inherit = const_str(stmt.value.elts[0])
                elts = (stmt.value.elts if isinstance(
                    stmt.value, (ast.List, ast.Tuple)) else [stmt.value])
                inherits = [s for s in map(const_str, elts) if s]
            elif tname == "_inherits" and isinstance(stmt.value, ast.Dict):
                delegates = {
                    parent: fname for parent, fname in zip(
                        map(const_str, stmt.value.keys),
                        map(const_str, stmt.value.values)) if parent and fname}
            elif isinstance(stmt.value, ast.Call):
                indexes |= parse_index(stmt.value)
                f = parse_field(tname, stmt.value)
                if f:
                    fields[tname] = f
        elif isinstance(stmt, ast.AnnAssign) \
                and isinstance(stmt.target, ast.Name) \
                and isinstance(stmt.value, ast.Call):
            f = parse_field(stmt.target.id, stmt.value)
            if f:
                fields[f.name] = f
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            m = parse_method(stmt)
            methods[m.name] = m
    is_model = bool(bases or name or inherit)
    compute_names = {f.kw("compute") for f in fields.values()
                     if isinstance(f.kw("compute"), str)}
    for m in methods.values():
        m.is_compute = (m.name.startswith("_compute_")
                        or m.name in compute_names or bool(m.depends))
    return ModelClass(node, node.name, name or inherit, fields, methods,
                      {columns[0] for columns in indexes}, order, order_node, inherits, delegates,
                      "AbstractModel" in bases, "TransientModel" in bases,
                      is_model, name is not None, parent_store, indexes,
                      is_view)


def analyze_file(path: str, errors: list[str]) -> ModuleCtx | None:
    try:
        with open(path, "rb") as fh:  # may have a BOM or a coding cookie
            source = importlib.util.decode_source(fh.read())
        tree = ast.parse(source, filename=path)
    # ValueError: undecodable, or a null byte before Python 3.12
    except (SyntaxError, ValueError, OSError) as exc:
        print(f"perf_lint: cannot parse {path}: {exc}", file=sys.stderr)
        errors.append(path)
        return None
    lines = source.splitlines()
    if any("perf-lint: skip-file" in ln for ln in lines[:5]):
        return None
    mod = ModuleCtx(path, tree, lines)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            klass = parse_class(node)
            (mod.models if klass.is_model else mod.other_classes).append(klass)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            mod.functions.append(MethodInfo(node, node.name))
    return mod
