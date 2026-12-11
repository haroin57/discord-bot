#!/usr/bin/env python3
"""Reject direct asyncio subprocess spawns outside the shared runner (#124).

Run-to-completion subprocesses must go through
``services.claude_api.subprocess_runner`` (``run_subprocess`` /
``spawn_process``): they start in a private session, and on timeout or
cancellation the whole process group is terminated and reaped. A bare
``asyncio.create_subprocess_exec`` / ``create_subprocess_shell`` call leaks
pipeline children and zombies when the awaiting task times out or is
cancelled.

Production code only; ``tests/`` may spawn processes directly.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]

SPAWN_NAMES = frozenset({"create_subprocess_exec", "create_subprocess_shell"})

EXCLUDED_DIRS = frozenset(
    {
        ".claude",
        ".git",
        ".mypy_cache",
        ".omc",
        ".pytest_cache",
        ".ruff_cache",
        ".state",
        ".venv",
        "__pycache__",
        "frontend",
        "node_modules",
        "tests",
        "venv",
    }
)

# (repo-relative path, enclosing function qualname). Keep this list short:
# every entry owns its process-group teardown itself.
ALLOWED_SPAWNS = frozenset(
    {
        # The shared runner itself.
        ("services/claude_api/subprocess_runner.py", "spawn_process"),
        # Bash tool: incremental drain so a timeout still returns partial
        # output; tears the group down via _cleanup_bash_process_group.
        ("services/claude_api/tools.py", "_tool_bash"),
        # Long-lived render daemon (not run-to-completion); its lifetime is
        # owned by BrowserDaemon.close().
        ("utils/browser_backend.py", "BrowserDaemon._ensure_process"),
    }
)


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    scope: str
    name: str


class _SpawnVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.scope: list[str] = []
        self.findings: list[Finding] = []

    def _record(self, node: ast.AST, name: str) -> None:
        self.findings.append(
            Finding(
                path=self.path,
                line=getattr(node, "lineno", 0),
                scope=".".join(self.scope) or "<module>",
                name=name,
            )
        )

    def _visit_scoped(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = _visit_scoped
    visit_FunctionDef = _visit_scoped
    visit_AsyncFunctionDef = _visit_scoped

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # Catches calls and aliasing (``spawn = asyncio.create_subprocess_exec``).
        if node.attr in SPAWN_NAMES:
            self._record(node, node.attr)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name in SPAWN_NAMES:
                self._record(node, f"from {node.module} import {alias.name}")
        self.generic_visit(node)


def _iter_python_files(root: Path):
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if any(part in EXCLUDED_DIRS for part in relative.parts[:-1]):
            continue
        yield path


def scan(root: Path = REPO_ROOT) -> list[Finding]:
    findings: list[Finding] = []
    for path in _iter_python_files(root):
        relative = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
        visitor = _SpawnVisitor(relative)
        visitor.visit(tree)
        findings.extend(visitor.findings)
    return findings


def main(root: Path = REPO_ROOT) -> int:
    findings = scan(root)
    violations = [f for f in findings if (f.path, f.scope) not in ALLOWED_SPAWNS]
    used = {(f.path, f.scope) for f in findings}
    stale = sorted(ALLOWED_SPAWNS - used)
    for f in violations:
        print(
            f"{f.path}:{f.line}: {f.name} in {f.scope}: use "
            "services.claude_api.subprocess_runner.run_subprocess "
            "(or spawn_process) so timeout/cancel reaps the process group",
            file=sys.stderr,
        )
    for path, scope in stale:
        print(
            f"stale ALLOWED_SPAWNS entry: {path} {scope} no longer spawns; "
            "remove it",
            file=sys.stderr,
        )
    return 1 if violations or stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
