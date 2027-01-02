"""Hermes 模块下线与 MCP 打板工具替换回归断言。"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REMOVED_FILES = (
    "app/routers/agent.py",
    "app/services/hermes_runtime.py",
    "app/services/hermes_memory.py",
)

FORBIDDEN_TOKENS = (
    "hermes_runtime",
    "hermes_memory",
    "hermes_scheduler_loop",
    "monitor_loop",
    "hermes_task",
    "monitor_task",
)

EXCLUDED_FILES = {
    ROOT / "app" / "services" / "pg_migrations.py",
    ROOT / "app" / "services" / "notice_llm.py",
}


def test_hermes_source_files_removed() -> None:
    for rel in REMOVED_FILES:
        assert not (ROOT / rel).exists(), f"{rel} 应当已被删除"


def test_no_agent_routes_mounted_in_app() -> None:
    import app.main as main

    agent_paths = [
        route.path
        for route in main.app.routes
        if getattr(route, "path", "").startswith("/api/agent")
    ]
    assert agent_paths == [], f"不应再挂载 /api/agent 路由: {agent_paths}"


def test_mcp_server_replaced_agent_tools_with_daban_tools() -> None:
    mcp_path = ROOT / "app" / "mcp_server.py"
    source = mcp_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mcp_path))

    tool_names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            is_tool = any(
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "tool"
                for dec in node.decorator_list
            )
            if is_tool:
                tool_names.append(node.name)

    assert "get_daban_realtime_feed" in tool_names
    assert "get_stock_orderbook" in tool_names
    assert "get_agent_status" not in tool_names
    assert "list_agent_tasks" not in tool_names
    assert len(tool_names) == 20
    assert "hermes" not in source.lower()


def test_app_has_zero_legacy_hermes_runtime_references() -> None:
    static_dir = ROOT / "app" / "static"
    hits: list[str] = []

    for path in sorted((ROOT / "app").rglob("*.py")):
        if static_dir in path.parents or path in EXCLUDED_FILES:
            continue
        content = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_TOKENS:
            if token in content:
                hits.append(f"{path.relative_to(ROOT)}:{token}")

    assert hits == [], f"app/ 仍存在旧 Hermes 引用: {hits}"
