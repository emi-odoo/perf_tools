"""SD60x — record rules and views, read from the data files."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Iterator

from ..constants import X2MANY
from ..model import DataFile, DataNode, Finding, Project
from ..registry import Checker, register
from .indexes import IndexChecker

if TYPE_CHECKING:
    from ..runner import Config

#: the dotted left-hand side of a domain term: ('a.b', '=', ...)
DOTTED_TERM_RE = re.compile(r"""[(\[]\s*(['"])(\w+(?:\.\w+)+)\1\s*,""")
#: a query in a QWeb expression
QUERY_RE = re.compile(
    r"\.(search|search_count|search_read|search_fetch|_?read_group)\(")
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
        "SD603": ("query-in-template-loop", "warning",
                  "query inside a t-foreach"),
        "SD604": ("x2many-in-list", "info",
                  "list view showing a x2many"),
        "SD605": ("gapless-sequence", "info",
                  "ir.sequence with implementation no_gap"),
    }
    scores = {"SD601": (4, 2), "SD602": (5, 3), "SD603": (4, 3),
              "SD604": (3, 4), "SD605": (4, 1)}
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
        "SD603": "The template runs one query per iteration. Compute the data "
                 "once in the controller or the report's "
                 "_get_report_values() and pass a dict to the template.",
        "SD604": "The list reads the linked records of every row, and their "
                 "display_name. Fine for a few tags; for long relations show "
                 "a stored count instead.",
        "SD605": "A no_gap sequence locks its row until the transaction ends, "
                 "so records using it are created one at a time. Keep it for "
                 "documents that legally need gapless numbers.",
    }

    def check_project(self, project: Project,
                      cfg: Config) -> Iterator[Finding]:
        by_xmlid = {m.replace(".", "_"): m for m in project.registry}
        slow = self._slow_computes(project)
        for data in project.data_files:
            if data.path.endswith(".csv"):
                for row in data.root.children:
                    yield from self._check_rule(
                        project, data, row, row.attrs.get("model_id", ""),
                        row.attrs.get("domain", ""))
                continue
            yield from self._check_template(data, data.root, False)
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
                elif kind == "ir.sequence" and "implementation" in fields \
                        and fields["implementation"].text.strip() == "no_gap":
                    yield self.finding("SD605", data, record)
                elif kind == "ir.ui.view" and {"model", "arch"} <= set(fields):
                    yield from self._check_view(
                        project, data, fields["arch"],
                        fields["model"].text.strip(), "", slow)

    def _check_template(self, data: DataFile, node: DataNode,
                        in_loop: bool) -> Iterator[Finding]:
        if in_loop and any(name.startswith("t-") and QUERY_RE.search(value)
                           for name, value in node.attrs.items()):
            yield self.finding("SD603", data, node)
        for child in node.children:
            yield from self._check_template(
                data, child, in_loop or "t-foreach" in node.attrs)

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
                for mod in project.modules if not mod.is_context
                for ev in mod.query_events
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
            if kind in ("list", "tree") and fdecl.ftype in X2MANY \
                    and child.attrs.get("column_invisible") not in (
                        "1", "True"):
                yield self.finding(
                    "SD604", data, child,
                    f"list view shows x2many '{name}' — loads the linked "
                    f"records of every row",
                    # tags are few, and read in one batch
                    gravity=1 if child.attrs.get("widget", "").startswith(
                        "many2many") else None)
            # the sub-views of a x2many show its comodel
            yield from self._check_view(
                project, data, child, fdecl.comodel, "", slow)
