"""SD50x — waiting for another server inside a transaction."""
from __future__ import annotations

import ast
from typing import TYPE_CHECKING, Iterator

from ..model import Finding, ModuleCtx, Project
from ..registry import Checker, register

if TYPE_CHECKING:
    from ..runner import Config


@register
class NetworkChecker(Checker):
    codes = {
        "SD501": ("http-request-in-loop", "error",
                  "HTTP request inside a loop"),
        "SD502": ("http-request-no-timeout", "warning",
                  "HTTP request without timeout="),
        "SD503": ("http-request-after-write", "info",
                  "HTTP request after a write in the same method"),
        "SD504": ("sleep-in-model", "info",
                  "time.sleep() in model code"),
    }
    scores = {"SD501": (5, 2), "SD502": (4, 5), "SD503": (4, 2),
              "SD504": (4, 2)}
    explain = {
        "SD501": "One network round trip per iteration, each 100 to 1000 "
                 "times slower than a query, while the transaction stays "
                 "open and keeps its row locks. Use a bulk endpoint of the "
                 "remote service, or queue the records and send them from a "
                 "cron that commits after each one. Paging through a remote "
                 "API is a legitimate loop: silence it with noqa.",
        "SD502": "requests has no default timeout. If the remote server "
                 "accepts the connection and never answers, the worker waits "
                 "until Odoo kills it, with its transaction and locks. Pass "
                 "timeout=(connect, read).",
        "SD503": "Once flushed, a write locks its rows until the transaction "
                 "ends, so other users wait for the remote server too. Send "
                 "the request first, or from cr.postcommit. Info-level: the "
                 "write may not be flushed yet, or concern new records only.",
        "SD504": "The worker, its transaction and its locks do nothing while "
                 "it sleeps, and there are only a few workers. Retry from a "
                 "cron instead. A short retry loop is legitimate.",
    }

    def _after_write(self, mod: ModuleCtx) -> Iterator[Finding]:
        for node in mod.http_requests:
            for ev in mod.query_events:
                if ev.kind == "write" and ev.method \
                        and ev.node.lineno < node.lineno \
                        <= (ev.method.node.end_lineno or 0):
                    yield self.finding(
                        "SD503", mod, node,
                        f"HTTP request after {ev.fname}() (line "
                        f"{ev.node.lineno}) — rows may stay locked while the "
                        f"remote server answers")
                    break

    def _sleeps(self, mod: ModuleCtx) -> Iterator[Finding]:
        for klass in mod.models:
            for method in klass.methods.values():
                for node in ast.walk(method.node):
                    if isinstance(node, ast.Call) and ast.unparse(
                            node.func) in ("time.sleep", "sleep"):
                        yield self.finding("SD504", mod, node)

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
        yield from self._after_write(mod)
        yield from self._sleeps(mod)
        for node in mod.http_requests:
            name = f"requests.{node.func.attr}()"  # type: ignore[attr-defined]
            if mod.loop_depth[node.lineno, node.col_offset]:
                yield self.finding(
                    "SD501", mod, node,
                    f"{name} once per iteration — the transaction and its "
                    f"locks stay open for all the round trips; use a bulk "
                    f"endpoint or a cron that commits after each record")
            # **kwargs may hold it
            if not any(kw.arg in ("timeout", None) for kw in node.keywords):
                yield self.finding(
                    "SD502", mod, node,
                    f"{name} without timeout= — a silent server blocks the "
                    f"worker and its transaction")
