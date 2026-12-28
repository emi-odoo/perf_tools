"""SD60x — record rules and views, read from the data files."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Iterator

from ..model import DataFile, DataNode, Finding, Project
from ..registry import Checker, register
from .indexes import IndexChecker

if TYPE_CHECKING:
    from ..runner import Config

#: the dotted left-hand side of a domain term: ('a.b', '=', ...)
DOTTED_TERM_RE = re.compile(r"""[(\[]\s*(['"])(\w+(?:\.\w+)+)\1\s*,""")
MULTI_RECORD_VIEWS = {"list", "tree", "kanban"}


def _fields(record: DataNode) -> dict[str, DataNode]:
    return {f.attrs.get("name", ""): f for f in record.children
            if f.tag == "field"}


def _records(node: DataNode) -> Iterator[DataNode]:
    for child in node.children:
        if child.tag == "record":
            yield child
        else:
            yield from _records(child)


@register
class DataChecker(Checker):
    codes = {
        "SD601": ("rule-through-x2many", "warning",
                  "record rule domain traverses a x2many"),
        "SD602": ("slow-compute-in-list", "error",
                  "list or kanban shows an unstored compute that queries per "
                  "record"),
    }
    explain = {
        "SD601": "A record rule is added to every query on its model, for "
                 "every user it applies to. Through a One2many/Many2many it "
                 "adds a sub-select on the whole relation each time. Store "
                 "what the rule needs on the model itself, for example a "
                 "Many2many of the allowed users.",
        "SD602": "The list reads the field for every row, so a compute that "
                 "queries once per record runs one query per row, each time "
                 "the view opens, is sorted or is paged. Batch the compute "
                 "with one _read_group over self, or remove the column. "
                 "optional='hide' may still load the field.",
    }

    def check_project(self, project: Project,
                      cfg: Config) -> Iterator[Finding]:
        if not (cfg.enabled("SD601") or cfg.enabled("SD602")):
            return
        by_xmlid = {m.replace(".", "_"): m for m in project.registry}
        slow = self._slow_computes(project)
        for data in project.data_files:
            if data.path.endswith(".csv"):
                for row in data.root.children:
                    yield from self._check_rule(
                        project, data, row, row.attrs.get("model_id", ""),
                        row.attrs.get("domain", ""))
                continue
            for record in _records(data.root):
                fields = _fields(record)
                kind = record.attrs.get("model")
                if kind in ("ir.rule", "ir.access") and "model_id" in fields:
                    ref = fields["model_id"].attrs.get("ref", "")
                    domain = fields.get(
                        "domain_force" if kind == "ir.rule" else "domain")
                    if domain:
                        yield from self._check_rule(
                            project, data, domain, by_xmlid.get(
                                ref.rpartition(".")[2].removeprefix("model_"),
                                ""),
                            domain.text or domain.attrs.get("eval", ""))
                elif kind == "ir.ui.view" and {"model", "arch"} <= set(fields):
                    yield from self._check_view(
                        project, data, fields["arch"],
                        fields["model"].text.strip(), "", slow)

    def _check_rule(self, project: Project, data: DataFile, node: DataNode,
                    model: str, domain: str) -> Iterator[Finding]:
        for path in dict.fromkeys(
                m.group(2) for m in DOTTED_TERM_RE.finditer(domain)):
            hop = IndexChecker._x2many_hop(project, model or None, path)
            if hop:
                yield self.finding(
                    "SD601", data, node,
                    f"record rule on {model or 'an unknown model'} goes "
                    f"through x2many '{hop}' ('{path}') — a sub-select added "
                    f"to every query on the model; store what the rule needs "
                    f"on the model itself")

    @staticmethod
    def _slow_computes(project: Project) -> dict[tuple[str, str], int]:
        """(model, compute method) -> line of a query run once per record."""
        return {(ev.klass.model, ev.method.name): ev.node.lineno
                for mod in project.modules for ev in mod.query_events
                if ev.in_loop and ev.kind == "read" and ev.klass
                and ev.klass.model and ev.method and ev.method.is_compute}

    def _check_view(self, project: Project, data: DataFile, node: DataNode,
                    model: str | None, kind: str,
                    slow: dict[tuple[str, str], int]) -> Iterator[Finding]:
        for child in node.children:
            if child.tag != "field":
                yield from self._check_view(
                    project, data, child, model,
                    child.tag if child.tag in MULTI_RECORD_VIEWS else kind,
                    slow)
                continue
            name = child.attrs.get("name", "")
            fdecl = project.field(model, name)
            if fdecl is None or model is None:
                continue
            compute = fdecl.kw("compute")
            line = slow.get((model, compute)) if isinstance(
                compute, str) else None
            if kind and line and fdecl.kw("store") is not True:
                yield self.finding(
                    "SD602", data, child,
                    f"{kind} view shows '{name}', computed by {compute}() "
                    f"with a query per record (line {line} of its file) — "
                    f"one query per row each time the view opens")
            # the sub-views of a x2many show its comodel
            yield from self._check_view(
                project, data, child, fdecl.comodel, "", slow)
