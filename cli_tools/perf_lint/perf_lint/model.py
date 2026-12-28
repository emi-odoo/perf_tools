"""Data model: findings, parsed Odoo classes, scan events, the project."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field as dc_field
from typing import Any

#: a pre-collected AST shape: (node, enclosing class, enclosing method)
ShapeHit = tuple[ast.expr, "ModelClass | None", "MethodInfo | None"]


@dataclass
class Finding:
    path: str
    line: int
    col: int
    code: str
    name: str
    severity: str
    message: str
    end_line: int = 0  # last physical line of the flagged node (for noqa)

    def sort_key(self) -> tuple[str, int, int, str]:
        return (self.path, self.line, self.col, self.code)


@dataclass
class FieldDecl:
    name: str
    ftype: str
    node: ast.Call
    kwargs: dict[str, ast.expr]
    comodel: str | None = None

    def kw(self, name: str, default: Any = None) -> Any:
        """Constant value of a kwarg; `default` if absent; ... if dynamic."""
        v = self.kwargs.get(name)
        if v is None:
            return default
        if isinstance(v, ast.Constant):
            return v.value
        return Ellipsis

    def extended_by(self, new: FieldDecl) -> FieldDecl:
        """This field once redefined as `new`: Odoo merges the attributes."""
        return FieldDecl(new.name, new.ftype, new.node,
                         {**self.kwargs, **new.kwargs},
                         new.comodel or self.comodel)


@dataclass
class MethodInfo:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    name: str
    depends: list[str] = dc_field(default_factory=list)
    constrains: list[str] = dc_field(default_factory=list)
    is_compute: bool = False
    is_ondelete: bool = False


@dataclass
class ModelClass:
    node: ast.ClassDef
    class_name: str
    model: str | None  # _name, falling back to _inherit
    fields: dict[str, FieldDecl]
    methods: dict[str, MethodInfo]
    unique_cols: set[str]  # covered by models.Constraint UNIQUE / UniqueIndex
    order: str | None = None  # literal _order, when declared
    order_node: ast.stmt | None = None  # the _order assignment, for line info
    inherits: list[str] = dc_field(default_factory=list)  # all of _inherit
    #: _inherits: parent model -> many2one field
    delegates: dict[str, str] = dc_field(default_factory=dict)
    is_abstract: bool = False
    is_transient: bool = False
    is_model: bool = True  # False: a controller, or any other class

    def owner(self, path: str) -> str:
        """What its methods belong to: the model, or this very class."""
        return self.model or f"{path}:{self.class_name}"


@dataclass
class QueryEvent:
    node: ast.Call
    fname: str
    kind: str  # "read" | "write" | "flush"
    model: str | None  # model name of the receiver, when resolvable
    in_loop: bool
    batched: bool  # create() called with a list/listcomp (batched)
    empty_domain: bool  # search([]) without limit=
    klass: ModelClass | None
    method: MethodInfo | None


@dataclass
class DomainTerm:
    model: str | None
    fname: str  # field name (first segment if dotted)
    dotted: bool
    op: str
    value: ast.expr
    node: ast.Tuple | ast.List  # the term tuple, for line info
    klass: ModelClass | None
    method: MethodInfo | None


@dataclass
class CallSite:
    node: ast.Call
    name: str
    model: str | None  # model name of the receiver, when resolvable
    is_function: bool  # name(), not receiver.name()
    is_super: bool  # super().name() from an override of `name`
    klass: ModelClass | None
    method: MethodInfo
    #: field names of a literal write()/create() argument, None if unknown
    fields: list[str] | None = None


@dataclass
class FieldAccess:
    model: str
    name: str
    is_write: bool  # record.name = ...
    nesting: int
    klass: ModelClass | None
    method: MethodInfo


@dataclass
class ModuleCtx:
    path: str
    tree: ast.Module
    lines: list[str]
    #: registry-only module from --addons-path: feeds field/model resolution
    #: but is never scanned and never anchors a finding
    is_context: bool = False
    models: list[ModelClass] = dc_field(default_factory=list)
    #: controllers and other top-level classes: only their methods are parsed
    other_classes: list[ModelClass] = dc_field(default_factory=list)
    #: module-level functions
    functions: list[MethodInfo] = dc_field(default_factory=list)
    #: calls on recordsets and to plain functions, for `perf-lint score`
    calls: list[CallSite] = dc_field(default_factory=list)
    #: fields read or assigned on recordsets, for `perf-lint score`
    accesses: list[FieldAccess] = dc_field(default_factory=list)
    #: (line, column) of an expression -> number of loops around it
    loop_depth: dict[tuple[int, int], int] = dc_field(default_factory=dict)
    query_events: list[QueryEvent] = dc_field(default_factory=list)
    domain_terms: list[DomainTerm] = dc_field(default_factory=list)
    len_search: list[ShapeHit] = dc_field(default_factory=list)
    filtered_after_search: list[ShapeHit] = dc_field(default_factory=list)
    sorted_after_search: list[ShapeHit] = dc_field(default_factory=list)
    search_slice: list[ShapeHit] = dc_field(default_factory=list)
    agg_over_search: list[ShapeHit] = dc_field(default_factory=list)
    #: .filtered(lambda r: r.x == loop_variable) inside that loop
    filtered_join: list[ShapeHit] = dc_field(default_factory=list)
    #: requests.get() and the like
    http_requests: list[ast.Call] = dc_field(default_factory=list)


@dataclass
class DataNode:
    """An XML element, or a CSV row; positioned like an ast node."""
    tag: str
    attrs: dict[str, str]
    lineno: int
    col_offset: int
    end_lineno: int
    children: list[DataNode] = dc_field(default_factory=list)
    text: str = ""


@dataclass
class DataFile:
    path: str
    lines: list[str]
    root: DataNode


class Project:
    """All analyzed modules plus a cross-file field registry."""

    def __init__(self) -> None:
        self.modules: list[ModuleCtx] = []
        #: XML files and ir.access.csv of the linted addons
        self.data_files: list[DataFile] = []
        #: model name -> {field name -> FieldDecl}, mixins not included
        self.registry: dict[str, dict[str, FieldDecl]] = {}
        #: model name -> set of column names
        self.unique_cols: dict[str, set[str]] = {}
        #: model name -> the other models it inherits from
        self.parents: dict[str, list[str]] = {}
        #: model name -> {_inherits parent -> many2one field}
        self.delegates: dict[str, dict[str, str]] = {}
        self.abstract: set[str] = set()
        self.transient: set[str] = set()
        self._fields: dict[str, dict[str, FieldDecl]] = {}

    def add(self, mod: ModuleCtx) -> None:
        """Add addons dependencies first: later declarations win."""
        self.modules.append(mod)
        self._fields.clear()
        for klass in mod.models:
            if not klass.model:
                continue
            fields = self.registry.setdefault(klass.model, {})
            for name, fdecl in klass.fields.items():
                old = fields.get(name)
                fields[name] = old.extended_by(fdecl) if old else fdecl
            self.unique_cols.setdefault(klass.model, set()).update(
                klass.unique_cols)
            parents = self.parents.setdefault(klass.model, [])
            parents += [p for p in klass.inherits
                        if p != klass.model and p not in parents]
            self.delegates.setdefault(klass.model, {}).update(klass.delegates)
            if klass.is_abstract:
                self.abstract.add(klass.model)
            if klass.is_transient:
                self.transient.add(klass.model)

    def fields_of(self, model: str) -> dict[str, FieldDecl]:
        """The fields of a model, those of its mixins included."""
        if model not in self._fields:
            self._fields[model] = {}  # stops a circular _inherit
            merged: dict[str, FieldDecl] = {}
            for parent in self.parents.get(model, ()):
                merged.update(self.fields_of(parent))
            for name, fdecl in self.registry.get(model, {}).items():
                old = merged.get(name)
                merged[name] = old.extended_by(fdecl) if old else fdecl
            self._fields[model] = merged
        return self._fields[model]

    def field(self, model: str | None, name: str) -> FieldDecl | None:
        return self.fields_of(model).get(name) if model else None
