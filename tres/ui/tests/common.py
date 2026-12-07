"""Small shared pieces for the checks: a result collector and a free-port helper."""
from __future__ import annotations

import atexit
import os
import shutil
import socket
import sys
import tempfile

# local test servers are reached directly, never through a proxy the user may have configured
os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1,localhost"

# the pools the checks make announce themselves in a throwaway registry, never ~/.tres/pools
# (tres.core.pool.registry_dir; the runners the checks start inherit it)
_REGISTRY = tempfile.mkdtemp(prefix="tres-registry-")
os.environ["TRES_POOL_REGISTRY"] = _REGISTRY
atexit.register(shutil.rmtree, _REGISTRY, True)

# no check ever links a hub to a remote machine (plans/frontend.md: only tres-lcrc touches Improv)
os.environ["TRES_HUB_NO_REMOTE"] = "1"

# no check reaches the web (tres/ui/web.py): one that needs it uses the stand-in fake_web.py
os.environ["TRES_WEB_API"] = "http://127.0.0.1:9"
os.environ.pop("TRES_WEB_KEY", None)

# the databases of finished solves go to a throwaway folder (tres/core/index.py), never ~/.tres/index
_INDEX = tempfile.mkdtemp(prefix="tres-index-")
os.environ["TRES_INDEX_DIR"] = _INDEX
atexit.register(shutil.rmtree, _INDEX, True)

# Build's saved selections go to a throwaway folder, never ~/.tres/selections
_SELECTIONS = tempfile.mkdtemp(prefix="tres-selections-")
os.environ["TRES_SELECTIONS_DIR"] = _SELECTIONS
atexit.register(shutil.rmtree, _SELECTIONS, True)


class Checks:
    """Collects (name, ok, detail) results for one group of checks."""

    def __init__(self, group: str):
        self.group = group
        self.results: list[tuple[str, bool, str]] = []
        self.skipped: str | None = None

    def __call__(self, name: str, ok, detail="") -> bool:
        self.results.append((name, bool(ok), str(detail)[:600]))
        return bool(ok)

    def skip(self, reason: str) -> "Checks":
        self.skipped = reason
        return self

    @property
    def failed(self) -> int:
        return sum(not ok for _, ok, _ in self.results)

    def report(self) -> str:
        if self.skipped:
            return f"[skip] {self.group}: {self.skipped}"
        lines = [f"[{'FAIL' if self.failed else ' ok '}] {self.group}: "
                 f"{len(self.results) - self.failed}/{len(self.results)} passed"]
        for name, ok, detail in self.results:
            if not ok:
                lines.append(f"       ✗ {name}" + (f": {detail}" if detail else ""))
        return "\n".join(lines)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main_for(run) -> None:
    """Run one check module on its own: python -m tres.ui.tests.check_x"""
    checks = run({})
    print(checks.report())
    sys.exit(1 if checks.failed else 0)
