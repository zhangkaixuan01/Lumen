"""Local architecture checks. No application startup, network or database required."""

from __future__ import annotations

import ast
import sys
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Review changes to these limits together with the modules they protect.
# Existing large files retain a ceiling. Newly extracted files get the default.
DEFAULT_LIMIT = 3000
LIMITS = {
    "backend/app/agents/ops/batch_executor.py": 650,
    "backend/app/orchestration/direct_runner.py": 6020,
    "backend/app/orchestration/session_runner.py": 4380,
    "backend/app/agents/perception.py": 4950,
    "backend/app/agents/context.py": 3750,
    "backend/app/agents/tools/generation_tools.py": 3650,
    "backend/app/agents/ops/changeset.py": 3500,
    "backend/app/services/timeline_spec.py": 3450,
    "backend/app/agents/ops/serializers.py": 3400,
    "backend/app/agents/ops/library_handlers.py": 3300,
    "frontend/src/store/useCanvasStore.ts": 1650,
    "frontend/src/store/useRuntimeStore.ts": 1200,
    "frontend/src/components/settings/SettingsModal.tsx": 400,
    "frontend/src/components/canvas/nodes/AudioMediaNode.tsx": 4350,
    "frontend/src/components/canvas/nodes/VideoMediaNode.tsx": 4050,
    "frontend/src/components/canvas/nodes/ImageMediaNode.tsx": 1900,
    "frontend/src/components/evals/AdminEvalsPage.tsx": 4200,
    "frontend/src/components/canvas/BottomTaskComposer.tsx": 4100,
    "frontend/src/components/chat/ApprovalCards.tsx": 3850,
    "frontend/src/components/workspace/WorkspacePage.tsx": 3700,
    "frontend/src/config/models.ts": 3450,
    "frontend/src/components/canvas/InfiniteCanvas.tsx": 3400,
    "frontend/src/components/chat/MainChatDrawer.tsx": 3350,
    "frontend/src/components/overlays/AssetLibraryDrawer.tsx": 3200,
    "frontend/src/components/canvas/studios/ImageStudioModal.tsx": 3000,
}
OPS = "app.agents.ops"
ORCHESTRATION = "app.orchestration"
ENTRY_CLIENTS = {
    f"{OPS}.batch_executor": {f"{OPS}.__init__"},
    f"{ORCHESTRATION}.direct_runner": {f"{ORCHESTRATION}.task_executor"},
    f"{ORCHESTRATION}.session_runner": {f"{ORCHESTRATION}.agent_runner"},
}


def imports(node: ast.AST, package: str) -> set[str]:
    if isinstance(node, ast.Import):
        return {item.name for item in node.names}
    if isinstance(node, ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), package)
        return {base, *(f"{base}.{item.name}" for item in node.names)}
    return set()


def check_boundaries(sources: dict[str, str]) -> list[str]:
    errors = []
    graph = {}
    for module, source in sources.items():
        package = module.rpartition(".")[0]
        tree = ast.parse(source, filename=module)
        # Only module initialization creates import cycles. Entry imports inside
        # handlers are also forbidden, even if delayed until a request arrives.
        graph[module] = set().union(*(imports(n, package) for n in tree.body)).intersection(sources)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in imports(node, package) & ENTRY_CLIENTS.keys():
                    if module not in ENTRY_CLIENTS[target]:
                        errors.append(f"{module}:{node.lineno} must not import {target}")
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not (module.startswith(OPS + ".") and node.name.startswith("dispatch_")):
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                method = getattr(call.func, "attr", None) or getattr(call.func, "id", None)
                if method in {"commit", "rollback", "_safe_publish", "publish_canvas_event"}:
                    errors.append(f"{module}:{call.lineno} {method} belongs to batch_executor")
    try:
        tuple(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        errors.append("Import cycle: " + " -> ".join(exc.args[1]))
    return errors


def check(root: Path) -> list[str]:
    sources = {}
    errors = []
    for folder, suffixes in (("backend/app", {".py"}), ("frontend/src", {".ts", ".tsx"})):
        for path in sorted((root / folder).rglob("*")):
            if path.suffix not in suffixes or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            source = path.read_text(encoding="utf-8")
            length = len(source.splitlines())
            limit = LIMITS.get(rel, DEFAULT_LIMIT)
            if length > limit:
                errors.append(f"{rel}: {length} lines (limit {limit}). Extract a responsibility.")
            if path.suffix == ".py":
                module = ".".join(path.relative_to(root / "backend").with_suffix("").parts)
                if module.startswith((OPS + ".", ORCHESTRATION + ".")):
                    sources[module] = source
    return errors + check_boundaries(sources)


if __name__ == "__main__":
    violations = check(ROOT)
    if violations:
        print(*violations, sep="\n", file=sys.stderr)
        sys.exit(1)
    print("Architecture checks passed.")
