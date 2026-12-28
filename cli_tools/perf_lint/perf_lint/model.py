"""Data model: findings, parsed Odoo classes, scan events, the project."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field as dc_field
from typing import Any

#: a pre-collected AST shape: (node, enclosing class, enclosing method)
ShapeHit = tuple[ast.expr, "ModelClass | None", "MethodInfo | None"]
#: (type of a field or None, its comodel, has its model _inherits parents?)
FieldInfo = tuple["str | None", "str | None", bool]


#: solvability from which a fix is a known recipe
EASY = 4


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
    gravity: int = 3  # 1-5: what it costs if left alone
    solvability: int = 3  # 1-5: how safely it can be fixed, 5 is easiest
    offset: int = 0  # ast col_offset: `col` in bytes, from 0

    @property
    def easy(self) -> bool:
        return self.solvability >= EASY

    @property
    def priority(self) -> str:
        if self.gravity >= 4:
            return "fix now" if self.easy else "plan"
        return "quick win" if self.gravity >= 2 and self.easy else "low"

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
    is_single: bool = False  # calls self.ensure_one()


@dataclass
class ModelClass:
    node: ast.ClassDef
    class_name: str
    model: str | None  # _name, falling back to _inherit
    fields: dict[str, FieldDecl]
    methods: dict[str, MethodInfo]
    unique_cols: set[str]  # leading columns of `indexes`
    order: str | None = None  # literal _order, when declared
    order_node: ast.stmt | None = None  # the _order assignment, for line info
    inherits: list[str] = dc_field(default_factory=list)  # all of _inherit
    #: _inherits: parent model -> many2one field
    delegates: dict[str, str] = dc_field(default_factory=dict)
    is_abstract: bool = False
    is_transient: bool = False
    is_model: bool = True  # False: a controller, or any other class
    is_declaration: bool = False  # has a _name, not only an _inherit
    parent_store: bool = False
    #: columns of models.Index, UniqueIndex and unique constraints
    indexes: set[tuple[str, ...]] = dc_field(default_factory=set)
    is_view: bool = False  # _auto = False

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
    #: all the fields searched by the same domain
    searched: frozenset[str] = frozenset()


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
    #: how many records it is called on, see FuncScanner.count
    on: str = ""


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
    scanned: bool = False
    #: all that scanning it took from the other files, see cache.py
    looked_up: dict[tuple[str | None, str], FieldInfo] = dc_field(
        default_factory=dict)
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
    #: same, only the loops over `self`: they run once when it is one record
    self_depth: dict[tuple[int, int], int] = dc_field(default_factory=dict)
    query_events: list[QueryEvent] = dc_field(default_factory=list)
    #: (first, last line) of the functions given to precommit.add() and the
    #: like: linted, but not part of the score of the method around them
    hooks: list[tuple[int, int]] = dc_field(default_factory=list)
    domain_terms: list[DomainTerm] = dc_field(default_factory=list)
    len_search: list[ShapeHit] = dc_field(default_factory=list)
    filtered_after_search: list[ShapeHit] = dc_field(default_factory=list)
    sorted_after_search: list[ShapeHit] = dc_field(default_factory=list)
    search_slice: list[ShapeHit] = dc_field(default_factory=list)
    agg_over_search: list[ShapeHit] = dc_field(default_factory=list)
    #: .filtered(lambda r: r.x == loop_variable) inside that loop
    filtered_join: list[ShapeHit] = dc_field(default_factory=list)
    #: record = model.browse(loop variable), then a field read on it
    browse_in_loop: list[ShapeHit] = dc_field(default_factory=list)
    #: records |= record in a loop
    union_in_loop: list[ast.AugAssign] = dc_field(default_factory=list)
    #: `record in records` in a loop over something else
    membership_in_loop: list[ast.Compare] = dc_field(default_factory=list)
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
        self.indexes: dict[str, set[tuple[str, ...]]] = {}
        #: model name -> the other models it inherits from
        self.parents: dict[str, list[str]] = {}
        #: model name -> {_inherits parent -> many2one field}
        self.delegates: dict[str, dict[str, str]] = {}
        self.abstract: set[str] = set()
        self.transient: set[str] = set()
        #: models whose _name class was parsed, so whose options are known
        self.declared: set[str] = set()
        self.parent_store: set[str] = set()
        #: models with _auto = False: SQL views, that cannot be indexed
        self.views: set[str] = set()
        #: linted paths that are missing or cannot be parsed
        self.errors: list[str] = []
        #: same, among the dependencies
        self.context_errors: list[str] = []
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
            self.indexes.setdefault(klass.model, set()).update(klass.indexes)
            parents = self.parents.setdefault(klass.model, [])
            parents += [p for p in klass.inherits
                        if p != klass.model and p not in parents]
            self.delegates.setdefault(klass.model, {}).update(klass.delegates)
            if klass.is_abstract:
                self.abstract.add(klass.model)
            if klass.is_transient:
                self.transient.add(klass.model)
            if klass.is_declaration:
                self.declared.add(klass.model)
            if klass.parent_store:
                self.parent_store.add(klass.model)
            if klass.is_view:
                self.views.add(klass.model)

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

    def owner(self, model: str | None, name: str) -> str | None:
        """The model whose table has the field: this one, or the _inherits
        parent it comes from."""
        if model is None or name in self.fields_of(model):
            return model
        return next((owner for parent in self.delegates.get(model, ())
                     if (owner := self.owner(parent, name))
                     and name in self.fields_of(owner)), model)

    def has_index(self, model: str | None, name: str,
                  searched: frozenset[str] = frozenset()) -> bool:
        """Does an index serve `name`? One on (a, name) does when `a` is
        searched too."""
        return any(name in columns
                   and searched.issuperset(columns[:columns.index(name)])
                   for columns in self.indexes.get(model or "", ()))

    def field(self, model: str | None, name: str) -> FieldDecl | None:
        owner = self.owner(model, name)
        return self.fields_of(owner).get(name) if owner else None

    def field_info(self, model: str | None, name: str) -> FieldInfo:
        fdecl = self.field(model, name)
        return (fdecl.ftype if fdecl else None,
                fdecl.comodel if fdecl else None,
                bool(self.delegates.get(model or "")))
