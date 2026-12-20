"""Pasteable client configurations. Never read local credentials."""
import json
import sys
from typing import Any

_CLIENTS = {
    "claude_desktop": ("Claude Desktop", r"%APPDATA%\Claude\claude_desktop_config.json"),
    "claude_code": ("Claude Code", r".mcp.json 或 %USERPROFILE%\.claude.json"),
    "cursor": ("Cursor", r".cursor\mcp.json 或 %USERPROFILE%\.cursor\mcp.json"),
    "windsurf": ("Windsurf", r"%USERPROFILE%\.codeium\windsurf\mcp_config.json"),
    "antigravity": ("Antigravity", r"%USERPROFILE%\.gemini\config\mcp_config.json"),
    "codex": ("Codex", r"%USERPROFILE%\.codex\config.toml"),
    "vscode": ("VS Code", r".vscode\mcp.json 或 %APPDATA%\Code\User\mcp.json"),
    "http": ("Cherry Studio / Streamable HTTP", "Streamable HTTP (Cherry Studio / 通用客户端，服务端需设 FREEFALL_MCP_TOKEN)"),
}
CLIENT_IDS = tuple(_CLIENTS)


def list_clients() -> list[tuple[str, str]]:
    return [(key, label) for key, (label, _) in _CLIENTS.items()]


def detect_mcp_command(*, frozen: bool | None = None, executable: str | None = None) -> tuple[str, list[str]]:
    if frozen is None:
        frozen = getattr(sys, "frozen", False)
    return executable or sys.executable, ["mcp"] if frozen else ["-m", "freefall", "mcp"]


def render_client_snippet(client_id: str, *, mode: str = "dry-run",
                          http_url: str = "http://127.0.0.1:8766/mcp",
                          frozen: bool | None = None, executable: str | None = None) -> dict[str, Any]:
    if client_id not in _CLIENTS or mode not in ("dry-run", "guide", "live"):
        raise ValueError("invalid client or mode")
    label, hint = _CLIENTS[client_id]
    command, args = detect_mcp_command(frozen=frozen, executable=executable)
    if client_id == "codex":
        content = (f"[mcp_servers.freefall]\ncommand = {json.dumps(command, ensure_ascii=False)}\n"
                   f"args = {json.dumps(args)}\n\n[mcp_servers.freefall.env]\n"
                   f"FREEFALL_MCP_MODE = {json.dumps(mode)}\n")
    else:
        entry = dict(command=command, args=args, env={"FREEFALL_MCP_MODE": mode})
        root = "mcpServers"
        if client_id == "vscode":
            root = "servers"
            entry["type"] = "stdio"
        elif client_id == "http":
            entry = dict(type="http", url=http_url, headers={
                "Authorization": "Bearer <SET_YOUR_32_CHAR_FREEFALL_MCP_TOKEN>"})
        content = json.dumps({root: {"freefall": entry}}, ensure_ascii=False, indent=2)
    return dict(client_id=client_id, label=label, config_path_hint=hint,
                format="toml" if client_id == "codex" else "json", content=content)
