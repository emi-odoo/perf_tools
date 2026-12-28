"""SD40x — storage and recompute amplification."""
from __future__ import annotations

from typing import TYPE_CHECKING, Iterator

from ..constants import X2MANY
from ..model import Finding, ModelClass, ModuleCtx, Project
from ..registry import Checker, register

if TYPE_CHECKING:
    from ..runner import Config


@register
class StorageChecker(Checker):
    codes = {
        "SD401": ("binary-in-table", "warning",
                  "fields.Binary(attachment=False) bloats the table"),
        "SD402": ("stored-compute-x2many-depends", "error",
                  "stored compute depends on its own siblings — recompute "
                  "grenade"),
        "SD403": ("stored-related-x2many", "error",
                  "stored related= path goes through its own siblings — "
                  "recompute grenade"),
        "SD404": ("stored-many2many-depends", "info",
                  "stored field depends through a Many2many"),
        "SD405": ("image-full-size", "info",
                  "fields.Image without max_width/max_height"),
    }
    scores = {"SD401": (2, 1), "SD402": (5, 2), "SD403": (5, 3),
              "SD404": (3, 2), "SD405": (2, 4)}
    explain = {
        "SD401": "attachment=False stores binaries in the table/TOAST: "
                 "backups balloon and every seq scan walks the bloat. The "
                 "default attachment=True uses the filestore. Flipping it "
                 "back needs a data migration or existing values silently "
                 "vanish.",
        "SD402": "store=True + @api.depends through a Many2one and then a "
                 "x2many back to the same model (ticket: "
                 "partner_id.ticket_ids) means one change on ANY "
                 "record marks its whole family for recompute: creating 1 "
                 "ticket for a partner with 1093 tickets rewrites 1094 "
                 "rows. In a create loop that is O(N²) row rewrites. Don't "
                 "store it, or aggregate on the other model. A plain "
                 "One2many path (line_ids.amount) is fine: one line "
                 "recomputes one parent.",
        "SD403": "related='...' with store=True is a compute the framework "
                 "writes for you — same recompute semantics as SD402. Drop "
                 "store=True (related fields default to unstored) or "
                 "aggregate on the other model.",
        "SD404": "One change on the far side of a Many2many recomputes every "
                 "record linked to it. Harmless with a few links, a "
                 "recompute grenade when one record is linked to "
                 "thousands (a tag on every ticket). Info-level because "
                 "only the data can tell.",
        "SD405": "The image is stored and served at the size it was uploaded, "
                 "often several MB. Set max_width and max_height, or inherit "
                 "image.mixin, which also stores smaller versions.",
    }

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        for klass in mod.models:
            for f in klass.fields.values():
                if f.ftype == "Image":
                    # the kwargs may be on the field being extended; a
                    # compute only counts when users can upload over it
                    full = project.field(klass.model, f.name) or f
                    if not (full.kwargs.keys() & {
                            "max_width", "max_height", "related"}
                            or full.kw("compute")
                            and full.kw("readonly") is not False):
                        yield self.finding(
                            "SD405", mod, f.node,
                            f"{klass.model or klass.class_name}.{f.name}: "
                            f"stored at the size it was uploaded; set "
                            f"max_width and max_height")
                if f.ftype == "Binary" and f.kw("attachment", True) is False:
                    yield self.finding(
                        "SD401", mod, f.node,
                        f"{klass.model or klass.class_name}.{f.name}: "
                        f"Binary(attachment=False) stores blobs in the "
                        f"table — TOAST bloat, fat backups, slow seq scans; "
                        f"use the default attachment=True (+ migration for "
                        f"existing rows)")

    def check_project(self, project: Project,
                      cfg: Config) -> Iterator[Finding]:
        for mod in project.modules:
            if mod.is_context:
                continue
            for klass in mod.models:
                yield from self._check_class(mod, klass, project)

    def _check_class(self, mod: ModuleCtx, klass: ModelClass,
                     project: Project) -> Iterator[Finding]:
        for f in klass.fields.values():
            if f.kw("store", False) is not True:
                continue
            related, compute = f.kw("related"), f.kw("compute")
            if isinstance(related, str):
                code, kind, paths = "SD403", "related", [related]
            elif isinstance(compute, str) and compute in klass.methods:
                code, kind = "SD402", "compute"
                paths = klass.methods[compute].depends
            else:
                continue
            hits = [(*hit, path) for path in paths
                    if (hit := self._fan_out(project, klass.model, path))]
            if not hits:
                continue
            siblings, seg, path = max(hits, key=lambda hit: hit[0])
            if siblings:
                yield self.finding(
                    code, mod, f.node,
                    f"stored {kind} '{f.name}' depends on '{path}' — "
                    f"'{seg}' leads back to the siblings, so one change on "
                    f"any of them marks them all for recompute (write "
                    f"amplification, O(N²) under record-by-record "
                    f"imports); don't store it or move the "
                    f"aggregate to the other model")
            else:
                yield self.finding(
                    "SD404", mod, f.node,
                    f"stored {kind} '{f.name}' depends on '{path}' — one "
                    f"change behind Many2many '{seg}' recomputes every "
                    f"record linked to it")

    @staticmethod
    def _fan_out(project: Project, model: str | None,
                 path: str) -> tuple[bool, str] | None:
        """(reaches siblings, segment) when one change recomputes many rows.

        Recompute walks the path backwards: a One2many leads to one parent,
        a Many2one to all its children."""
        cur = model
        many2one = False
        many2many: str | None = None
        for seg in path.split("."):
            fdecl = project.field(cur, seg)
            if fdecl:
                ftype, cur = fdecl.ftype, fdecl.comodel
                siblings = cur == model
            else:  # unresolvable: name heuristic
                ftype = ("One2many" if seg.endswith("_ids") else
                         "Many2one" if seg.endswith("_id") else "")
                siblings = cur not in project.registry
                cur = None
            if many2one and ftype in X2MANY and siblings:
                return True, seg
            many2one = many2one or ftype == "Many2one"
            if ftype == "Many2many":
                many2many = many2many or seg
        return (False, many2many) if many2many else None
