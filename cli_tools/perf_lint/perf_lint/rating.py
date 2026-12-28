"""Gravity in context: the same finding costs more in a hot path, and less in
code that rarely runs."""
from __future__ import annotations

import os

from .model import Finding, MethodInfo, ModelClass, ModuleCtx, Project

#: overridden methods the web client or the ORM call all the time
HOT_METHODS = {"create", "write", "name_search", "_compute_display_name",
               "_search_display_name"}
ONE_OFF_DIRS = {"tests", "migrations", "upgrades"}


def _enclosing(mod: ModuleCtx, line: int,
               ) -> tuple[ModelClass | None, MethodInfo | None]:
    def around(item: ModelClass | MethodInfo) -> bool:
        return item.node.lineno <= line <= (item.node.end_lineno or 0)

    klass = next(filter(around, mod.models + mod.other_classes), None)
    methods = klass.methods.values() if klass else mod.functions
    return klass, next(filter(around, methods), None)


def adjust(finding: Finding, mod: ModuleCtx, project: Project) -> None:
    klass, method = _enclosing(mod, finding.line)
    gravity = finding.gravity
    if mod.loop_depth.get((finding.line, finding.offset), 0) > 1:
        gravity += 1
    if klass and klass.is_model and method and (
            method.constrains or method.name in HOT_METHODS):
        gravity += 1
    if klass and klass.model in project.transient:  # few rows, few users
        gravity -= 2
    if ONE_OFF_DIRS.intersection(finding.path.split(os.sep)) or (
            method and method.name.endswith("_hook")):
        gravity -= 2
    finding.gravity = max(1, min(5, gravity))
