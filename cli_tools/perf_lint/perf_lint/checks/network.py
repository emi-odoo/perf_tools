"""SD50x — waiting for another server inside a transaction."""
from __future__ import annotations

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
    }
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
    }

    def check_module(self, mod: ModuleCtx, project: Project,
                     cfg: Config) -> Iterator[Finding]:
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
