import json
import tomllib

import pytest

from freefall.mcp.snippets import CLIENT_IDS, list_clients, render_client_snippet


@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize("client", CLIENT_IDS)
def test_client(client, frozen, monkeypatch):
    assert len(CLIENT_IDS) == 8
    assert tuple(dict(list_clients())) == CLIENT_IDS
    token = "never-print-me" * 5
    monkeypatch.setenv("FREEFALL_MCP_TOKEN", token)
    exe = r"C:\用户\O'Brien\Some App\app.exe"
    snippet = render_client_snippet(client, executable=exe, frozen=frozen, mode="guide")
    content = snippet["content"]
    assert snippet["config_path_hint"] and token not in content
    if client == "codex":
        assert snippet["format"] == "toml"
        entry = tomllib.loads(content)["mcp_servers"]["freefall"]
    else:
        assert snippet["format"] == "json"
        entry = json.loads(content)["servers" if client == "vscode" else "mcpServers"]["freefall"]
    if client == "http":
        assert entry == {"type": "http", "url": "http://127.0.0.1:8766/mcp",
                         "headers": {"Authorization": "Bearer <SET_YOUR_32_CHAR_FREEFALL_MCP_TOKEN>"}}
        return
    if client == "vscode":
        assert entry["type"] == "stdio"
    assert entry["command"] == exe
    assert entry["args"] == (["mcp"] if frozen else ["-m", "freefall", "mcp"])
    assert entry["env"] == {"FREEFALL_MCP_MODE": "guide"}
