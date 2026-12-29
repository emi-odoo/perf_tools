"""SD30x — indexing and domain shapes the planner can't serve."""
from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Iterator

from ..astutils import const_str
from ..constants import INDEXABLE_OPS, LOW_CARDINALITY, X2MANY
from ..model import FieldDecl, Finding, ModuleCtx, Project
from ..registry import Checker, register, suppressed

if TYPE_CHECKING:
    from ..runner import Config


@register
class IndexChecker(Checker):
    codes = {
        "SD302": ("unindexed-searched-field", "warning",
                  "field searched in a domain but declared without index"),
        "SD303": ("ilike-domain", "info",
                  "like/ilike in a domain — btree cannot serve it"),
        "SD304": ("dotted-domain-x2many", "info",
                  "dotted domain traverses a x2many — nested sub-select "
                  "over the whole relation"),
        "SD305": ("order-unindexed-field", "warning",
                  "_order sorts on a field declared without index=True"),
        "SD306": ("child-of-no-parent-store", "warning",
                  "child_of/parent_of on a model without _parent_store"),
    }
    scores = {"SD302": (3, 4), "SD303": (1, 4), "SD304": (2, 2),
              "SD305": (2, 4), "SD306": (3, 3)}
    explain = {
        "SD302": "Heuristic, same-codebase only: the field appears in a "
                 "search domain with an indexable operator but its "
                 "declaration has no index=True. Many2one fields count too: "
                 "Odoo creates no index on them unless asked. At 40k rows "
                 "that is a seq scan per lookup, growing linearly forever.",
        "SD303": "('name', 'ilike', x) becomes ILIKE '%x%' — a leading "
                 "wildcard no btree can serve. =ilike adds none, but "
                 "a case-insensitive match cannot use one either. If fuzzy "
                 "search is a real feature: index='trigram' on the field "
                 "(pg_trgm GIN index, declarable in Odoo 19). "
                 "Info-level because one scan is cheap; the multipliers (name_search per keystroke) are "
                 "not.",
        "SD304": "Each dot in a domain becomes `id IN (SELECT ...)`; "
                 "through a One2many/Many2many that inner SELECT scans the "
                 "child table (or the m2m bridge) for the WHOLE relation "
                 "before the outer filter applies. Cheap through a "
                 "Many2one, expensive through a x2many on big tables. "
                 "Consider searching the child model directly and mapping "
                 "back, or a stored aggregate on the parent. Info-level: "
                 "on small relations it is fine.",
        "SD305": "_order is the default ORDER BY of every list view, "
                 "every name_search dropdown and every search() without "
                 "an explicit order — the single most executed sort in "
                 "the model's life. Without an index PostgreSQL sorts the "
                 "matching rows on every query; with a btree it streams "
                 "them already sorted, and with limit= it reads only the "
                 "first page. Same-codebase heuristic like SD302: only "
                 "fields declared in the linted source are checked.",
        "SD306": "Without _parent_store the ORM walks the tree with one query "
                 "per level. Set _parent_store = True and declare "
                 "parent_path = fields.Char(index=True): one prefix search "
                 "finds all the descendants. Moving a record then rewrites "
                 "the path of its descendants, so it suits trees that rarely "
                 "change.",
    }

    def check_project(self, project: Project,
                      cfg: Config) -> Iterator[Finding]:
        if cfg.enabled("SD305"):
            yield from self._order_fields(project)
        seen: set[tuple[str | None, str]] = set()
        seen_dotted: set[tuple[str | None, str]] = set()
        for mod in project.modules:
            for t in mod.domain_terms:
                if t.op in ("child_of", "parent_of") and not t.dotted:
                    tree = (t.model if t.fname == "id" else getattr(
                        project.field(t.model, t.fname), "comodel", None))
                    if tree in project.declared - project.parent_store:
                        yield self.finding(
                            "SD306", mod, t.node,
                            f"'{t.op}' on {tree}, which has no "
                            f"_parent_store — one query per tree level")
                if t.dotted and cfg.enabled("SD304"):
                    path = const_str(t.node.elts[0]) or ""
                    hop = self._x2many_hop(project, t.model, path)
                    if hop and (t.model, path) not in seen_dotted:
                        found = self.finding(
                            "SD304", mod, t.node,
                            f"('{path}', ...) traverses x2many '{hop}' — "
                            f"this becomes a nested sub-select over the "
                            f"whole relation; search the child model "
                            f"directly or store an aggregate")
                        yield found
                        # a noqa here does not cover the next use
                        if not suppressed(found, mod.lines, cfg.bare_noqa):
                            seen_dotted.add((t.model, path))
                # =like adds no wildcard: only a literal leading % defeats btree
                if "like" in t.op and cfg.enabled("SD303") and (
                        not t.op.endswith("=like")
                        or (const_str(t.value) or "").startswith("%")):
                    f = project.field(t.model, t.fname)
                    if f and f.kw("index") == "trigram":
                        continue
                    why = ("case-insensitive match" if t.op.endswith("=ilike")
                           else "leading wildcard")
                    yield self.finding(
                        "SD303", mod, t.node,
                        f"('{t.fname}', '{t.op}', ...) — {why} "
                        f"defeats btree; declare index='trigram' if fuzzy "
                        f"search is intended")
                if not cfg.enabled("SD302"):
                    continue
                owner = project.owner(t.model, t.fname)  # through _inherits
                if t.dotted or t.op not in INDEXABLE_OPS \
                        or t.fname == "id" or (owner, t.fname) in seen \
                        or owner in project.views:
                    continue
                f = project.field(t.model, t.fname)
                if f is None or f.ftype in LOW_CARDINALITY \
                        or f.ftype in X2MANY:
                    continue
                if f.kw("compute") and f.kw("store", False) is not True:
                    continue  # not a real column
                if f.kw("related") and f.kw("store", False) is not True:
                    continue
                if f.kw("index", False):  # True / 'btree_not_null' / ...
                    continue
                if f.kw("company_dependent"):
                    continue  # the ORM indexes these by default
                if project.has_index(owner, t.fname, t.searched):
                    continue  # models.Index, or a unique constraint
                use = self.finding("SD302", mod, t.node)
                if suppressed(use, mod.lines, cfg.bare_noqa):
                    yield use  # accepts this search only, not the next ones
                    continue
                seen.add((owner, t.fname))
                where = f"{mod.path}:{t.node.lineno}"
                fmod, fnode = self._decl_site(project, owner, f)
                yield self.finding(
                    "SD302", fmod or mod, fnode or t.node,
                    f"{owner}.{t.fname} is searched (e.g. '{t.op}' at "
                    f"{where}) but declared without index=True — every "
                    f"lookup seq-scans the table")

    def _order_fields(self, project: Project) -> Iterator[Finding]:
        seen: set[tuple[str | None, str]] = set()
        for mod in project.modules:
            if mod.is_context:
                continue
            for klass in mod.models:
                if not klass.order or klass.order_node is None \
                        or klass.model in project.views:
                    continue
                for rank, part in enumerate(klass.order.split(",")):
                    tokens = part.split()
                    fname = tokens[0] if tokens else ""
                    key = (klass.model, fname)
                    if not fname or fname == "id" or "." in fname \
                            or key in seen:
                        continue
                    f = project.field(klass.model, fname)
                    if f is None or f.ftype in LOW_CARDINALITY \
                            or f.ftype in X2MANY or f.ftype == "Many2one":
                        continue  # unknown/base field, or index won't help
                    if f.kw("compute") and f.kw("store", False) is not True:
                        continue  # not a real column
                    if f.kw("related") and f.kw("store", False) is not True:
                        continue
                    if f.kw("index", False):
                        continue
                    if project.has_index(klass.model, fname):
                        continue
                    seen.add(key)
                    yield self.finding(
                        "SD305", mod, klass.order_node,
                        f"{klass.model or klass.class_name}._order sorts "
                        f"on '{fname}' which is declared without "
                        f"index=True — every default list view and "
                        f"order-less search() pays a full sort",
                        # small tables, or an index that would not be used
                        gravity=1 if rank or fname == "sequence" else None)

    @staticmethod
    def _x2many_hop(project: Project, model: str | None,
                    path: str) -> str | None:
        """First x2many segment of a dotted domain path, or None."""
        cur = model
        for seg in path.split("."):
            fdecl = project.field(cur, seg)
            if fdecl:
                if fdecl.ftype in X2MANY:
                    return seg
                cur = fdecl.comodel if fdecl.ftype == "Many2one" else None
            else:
                if seg.endswith("_ids"):  # unresolvable: name heuristic
                    return seg
                cur = None
        return None

    @staticmethod
    def _decl_site(
            project: Project, model: str | None, fdecl: FieldDecl,
    ) -> tuple[ModuleCtx | None, ast.Call | None]:
        for mod in project.modules:
            if mod.is_context:
                continue  # fall back to the search site in linted code
            for klass in mod.models:
                own = klass.fields.get(fdecl.name)
                if klass.model == model and own and own.node is fdecl.node:
                    return mod, fdecl.node
        return None, None
