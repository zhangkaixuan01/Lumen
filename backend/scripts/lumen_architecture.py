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
    "backend/app/orchestration/direct_runner.py": 1250,
    "backend/app/orchestration/session_runner.py": 3350,
    "backend/app/agents/perception.py": 4950,
    "backend/app/agents/context.py": 3750,
    "backend/app/agents/tools/generation_tools.py": 3650,
    "backend/app/agents/ops/changeset.py": 1950,
    "backend/app/agents/ops/media_planning.py": 120,
    "backend/app/services/timeline_spec.py": 3450,
    "backend/app/agents/ops/serializers.py": 400,
    "backend/app/api/deps.py": 240,
    "backend/app/services/canvas_access.py": 350,
    "backend/app/services/access_metadata.py": 260,
    "backend/app/agents/model_policy.py": 1100,
    "backend/app/agents/model_selection.py": 1170,
    "backend/app/agents/ops/library_handlers.py": 3300,
    "frontend/src/store/useCanvasStore.ts": 1650,
    "frontend/src/store/useRuntimeStore.ts": 1200,
    "frontend/src/components/settings/SettingsModal.tsx": 400,
    "frontend/src/hooks/useCanvasStream.ts": 2150,
    "frontend/src/components/canvas/nodes/AudioMediaNode.tsx": 3980,
    "frontend/src/components/canvas/nodes/VideoMediaNode.tsx": 3500,
    "frontend/src/components/canvas/nodes/ImageMediaNode.tsx": 1900,
    "frontend/src/components/evals/AdminEvalsPage.tsx": 4200,
    "frontend/src/components/canvas/BottomTaskComposer.tsx": 4100,
    "frontend/src/components/chat/ApprovalCards.tsx": 3850,
    "frontend/src/components/workspace/WorkspacePage.tsx": 3700,
    "frontend/src/config/models.ts": 80,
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


APPLICATION_LAYERS = ("app.services.", "app.agents.", "app.orchestration.", "app.storage.", "app.workers.")
ACCESS_SERVICES = {
    "app.services.canvas_access",
    "app.services.access_metadata",
    "app.services.permission_cleanup",
    "app.services.run_cancellation",
    "app.services.post_commit",
}


def imports(node: ast.AST, package: str, modules: set[str]) -> set[str]:
    if isinstance(node, ast.Import):
        return {item.name for item in node.names}
    if isinstance(node, ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), package)
        # A name imported from a package can itself be a module.
        return {
            child if (child := f"{base}.{item.name}") in modules or base == "app.api.v1" else base
            for item in node.names
        }
    if isinstance(node, ast.Call):
        method = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if method not in ("import_module", "__import__"):
            return set()
        keywords = {kw.arg: kw.value for kw in node.keywords}
        name = node.args[0] if node.args else keywords.get("name")
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            if name.value.startswith(".") and method == "import_module":
                target = node.args[1] if len(node.args) > 1 else keywords.get("package")
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    return {resolve_name(name.value, target.value)}
                if isinstance(target, ast.Name) and target.id == "__package__":
                    return {resolve_name(name.value, package)}
            return {name.value}
    return set()


def runtime_nodes(node: ast.AST, *, deferred: bool = False):
    yield node, deferred
    if isinstance(node, ast.If) and (
        getattr(node.test, "id", None) == "TYPE_CHECKING" or getattr(node.test, "attr", None) == "TYPE_CHECKING"
    ):
        children = node.orelse
    else:
        children = ast.iter_child_nodes(node)
    for child in children:
        # Conditional imports, decorators and default expressions at module
        # level still run at initialization. Only the function body is delayed.
        in_body = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and isinstance(child, ast.stmt)
        yield from runtime_nodes(child, deferred=deferred or in_body)


def check_boundaries(sources: dict[str, str]) -> list[str]:
    errors = []
    graph = {}
    modules = {name.removesuffix(".__init__") for name in sources}
    known = modules | ENTRY_CLIENTS.keys() | {"app.api", "app.api.v1", "app.api.deps"}
    for module, source in sources.items():
        package = module.rpartition(".")[0]
        tree = ast.parse(source, filename=module)
        key = module.removesuffix(".__init__")
        # Only static top-level links participate in cycle detection. Direction
        # rules also apply to imports deferred to a function or request.
        graph[key] = set()
        transaction_owner = None
        if module.startswith(f"{OPS}.revert_"):
            transaction_owner = "changeset"
        if module.startswith(f"{OPS}.media_") and (
            module.endswith("_plan") or module.endswith((".media_graph", ".media_planning", ".media_rendering"))
        ):
            transaction_owner = "batch_executor"
        if module in {
            f"{ORCHESTRATION}.session_policy",
            f"{ORCHESTRATION}.session_usage",
            f"{ORCHESTRATION}.session_progress",
            f"{ORCHESTRATION}.session_meter",
        }:
            transaction_owner = "session_runner"
        direct_stage = module.startswith(f"{ORCHESTRATION}.direct_") and module != f"{ORCHESTRATION}.direct_runner"
        if direct_stage:
            transaction_owner = "direct_runner"
        if module in ACCESS_SERVICES:
            transaction_owner = "caller"
        for node, deferred in runtime_nodes(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call)):
                for target in imports(node, package, known):
                    if not deferred and target in modules and target != key:
                        graph[key].add(target)
                    forbidden = False
                    if module.startswith((OPS + ".", ORCHESTRATION + ".")) and target in ENTRY_CLIENTS:
                        forbidden = module not in ENTRY_CLIENTS[target]
                    if module in {f"{OPS}.edge_rules", "app.core.model_catalog", "app.agents.model_hints"}:
                        if target.partition(".")[0] not in sys.stdlib_module_names:
                            forbidden = True
                    if module.startswith(APPLICATION_LAYERS) and (target == "app.api" or target.startswith("app.api.")):
                        forbidden = True
                    if module in ACCESS_SERVICES and (
                        target.partition(".")[0] == "fastapi"
                        or target.endswith((".agent_runner", ".direct_runner", ".session_runner"))
                    ):
                        forbidden = True
                    if (
                        module in {"app.agents.model_policy", "app.agents.model_selection", f"{OPS}.event_snapshots"}
                        and target == f"{OPS}.serializers"
                    ):
                        forbidden = True
                    if module == f"{ORCHESTRATION}.direct_inputs" and target.startswith(("app.models", "sqlalchemy")):
                        forbidden = True
                    if module in {f"{ORCHESTRATION}.session_policy", f"{ORCHESTRATION}.session_usage"}:
                        if target.partition(".")[0] not in sys.stdlib_module_names and target not in (
                            "app.core.pricing",
                            "pydantic_ai.messages",
                        ):
                            forbidden = True
                    if (
                        module
                        in (
                            f"{OPS}.media_graph",
                            f"{OPS}.media_canvas_plan",
                            f"{OPS}.media_clip_plan",
                            f"{OPS}.media_timeline_plan",
                        )
                        and target == f"{OPS}.media_rendering"
                    ):
                        forbidden = True
                    if forbidden:
                        errors.append(f"{module}:{node.lineno} must not import {target}")
            if transaction_owner and isinstance(node, ast.Call):
                method = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if method in {
                    "commit",
                    "rollback",
                    "_safe_publish",
                    "publish_canvas_event",
                    "reserve_sync",
                    "acknowledge_sync",
                }:
                    errors.append(f"{module}:{node.lineno} {method} belongs to {transaction_owner}")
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
                sources[module] = source
    return errors + check_boundaries(sources)


if __name__ == "__main__":
    violations = check(ROOT)
    if violations:
        print(*violations, sep="\n", file=sys.stderr)
        sys.exit(1)
    print("Architecture checks passed.")
