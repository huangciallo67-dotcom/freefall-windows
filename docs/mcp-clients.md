# Windows 客户端接入 Freefall MCP 指南（v3.3.0）

先选连接方式：
- **单个本机客户端**：优先用 `stdio`，无需端口和令牌。
- **多个本机客户端共用服务**：使用 **Streamable HTTP**（仅监听 `127.0.0.1` + 至少 32 位随机 Bearer 令牌）。
- 两种方式二选一，**不要**把 `--http` 写进 `stdio` 的 `args`。

---

## 安全与权限契约

- 默认模式为 **`dry-run`**（只读演练，不点击、不输入）。
- `FREEFALL_MCP_MODE=guide`：只画金框指路，操作由你完成。
- 只有在本机显式指定 `--mode live`、`FREEFALL_MCP_MODE=live`，或在 Freefall GUI 的 **MCP 中心** 中明确切换为 `live` 时，才允许实操点击与输入。
- 远程 MCP 客户端调用 `freefall_set_mode("live")` 在未获本机授权时会被无条件拒绝。
- **双按 `Esc` 急停**、UIPI 管理员隔离、终端窗口拦截、任务栏保护在所有通道均不可绕过。
- 注意：**只读不等于零外发**——若将 `freefall_observe` 返回的截图交给云端模型，图像数据仍会发往所选模型服务商；仅看文字请优先使用 `freefall_observe_ocr` 与 `freefall_list_desktop_icons`。

---

## A. `stdio` 通用启动模板

以下路径为示例，请替换为本机实际路径（可直接在 Freefall GUI 顶部点 **🔌 MCP** 一键生成并复制）。已有配置时只合并 `freefall` 条目，勿覆盖其他 MCP 服务。

### 打包版（`FreefallWindows.exe`）

```json
{
  "mcpServers": {
    "freefall": {
      "command": "C:\\Users\\<你的用户名>\\AppData\\Local\\FreefallWindows\\FreefallWindows.exe",
      "args": ["mcp"],
      "env": {
        "FREEFALL_MCP_MODE": "dry-run"
      }
    }
  }
}
```

### 源码版（`.venv` 虚拟环境解释器）

```json
{
  "mcpServers": {
    "freefall": {
      "command": "D:\\src\\freefall\\.venv\\Scripts\\python.exe",
      "args": ["-m", "freefall", "mcp"],
      "env": {
        "FREEFALL_MCP_MODE": "dry-run"
      }
    }
  }
}
```

---

## B. Streamable HTTP（仅本机 `127.0.0.1`）

在 Windows PowerShell 中交互式设置至少 32 个无空格可打印 ASCII 字符的随机令牌（不留命令历史，勿复用大模型 API Key，勿暴露公网）：

```powershell
$secret = Read-Host 'Freefall MCP 令牌 (至少32位随机ASCII)' -AsSecureString
$env:FREEFALL_MCP_TOKEN = [pscredential]::new('freefall', $secret).GetNetworkCredential().Password
$env:FREEFALL_MCP_MODE = 'dry-run'

# 二选一启动并保持终端运行：
& "$env:LOCALAPPDATA\FreefallWindows\FreefallWindows.exe" mcp --http 127.0.0.1:8766
# & 'D:\src\freefall\.venv\Scripts\python.exe' -m freefall mcp --http 127.0.0.1:8766
```

连接端点为 `http://127.0.0.1:8766/mcp`，请求头携带 `Authorization: Bearer <令牌>`。

---

## C. 八大主流客户端配置速查

| 客户端 | Windows 配置文件路径 | 格式要点 |
| :--- | :--- | :--- |
| **1. Claude Desktop** | `%APPDATA%\Claude\claude_desktop_config.json` | 顶层 `mcpServers`，优先 `stdio` |
| **2. Claude Code** | `.mcp.json` 或 `%USERPROFILE%\.claude.json` | `mcpServers`；HTTP 支持 `${FREEFALL_MCP_TOKEN}` |
| **3. Cursor** | `.cursor\mcp.json` 或 `%USERPROFILE%\.cursor\mcp.json` | `mcpServers`；HTTP 支持 `${env:FREEFALL_MCP_TOKEN}` |
| **4. Windsurf** | `%USERPROFILE%\.codeium\windsurf\mcp_config.json` | `mcpServers`；HTTP 字段使用 `serverUrl` |
| **5. Google Antigravity** | `%USERPROFILE%\.gemini\config\mcp_config.json` 或 `.agents\mcp_config.json` | `mcpServers`；HTTP 字段使用 `serverUrl` + `headers` |
| **6. Codex CLI** | `%USERPROFILE%\.codex\config.toml` | **TOML** `[mcp_servers.freefall]`；HTTP 用 `bearer_token_env_var` |
| **7. VS Code / Copilot** | `.vscode\mcp.json` 或 `%APPDATA%\Code\User\mcp.json` | 编辑器顶层用 **`servers`** + `"type": "stdio"`/`"http"` |
| **8. Cherry Studio / 通用 HTTP** | 设置 → MCP 服务 → 添加 | 类型选 Streamable HTTP，填 URL 与 `Authorization` 头 |

### 1. Claude Desktop (`stdio`)
使用上方 **A 节** JSON 模板，写入 `%APPDATA%\Claude\claude_desktop_config.json` 并重启 Claude Desktop。

### 2. Claude Code (`http`)

```json
{
  "mcpServers": {
    "freefall": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer ${FREEFALL_MCP_TOKEN}"
      }
    }
  }
}
```

### 3. Cursor (`http`)

```json
{
  "mcpServers": {
    "freefall": {
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer ${env:FREEFALL_MCP_TOKEN}"
      }
    }
  }
}
```

### 4. Windsurf (`http`)

```json
{
  "mcpServers": {
    "freefall": {
      "serverUrl": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer ${env:FREEFALL_MCP_TOKEN}"
      }
    }
  }
}
```

### 5. Google Antigravity (`http`)

```json
{
  "mcpServers": {
    "freefall": {
      "serverUrl": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer <SET_YOUR_32_CHAR_FREEFALL_MCP_TOKEN>"
      }
    }
  }
}
```

### 6. Codex CLI (`%USERPROFILE%\.codex\config.toml`)

`stdio` 方式：

```toml
[mcp_servers.freefall]
command = "C:\\Users\\<你的用户名>\\AppData\\Local\\FreefallWindows\\FreefallWindows.exe"
args = ["mcp"]

[mcp_servers.freefall.env]
FREEFALL_MCP_MODE = "dry-run"
```

`HTTP` 方式（`bearer_token_env_var` 填环境变量名，而非令牌明文）：

```toml
[mcp_servers.freefall]
url = "http://127.0.0.1:8766/mcp"
bearer_token_env_var = "FREEFALL_MCP_TOKEN"
```

### 7. VS Code (`.vscode\mcp.json`)

`stdio` 方式：

```json
{
  "servers": {
    "freefall": {
      "type": "stdio",
      "command": "C:\\Users\\<你的用户名>\\AppData\\Local\\FreefallWindows\\FreefallWindows.exe",
      "args": ["mcp"],
      "env": {
        "FREEFALL_MCP_MODE": "dry-run"
      }
    }
  }
}
```

`HTTP` 方式（交互输入令牌，不写入工作区）：

```json
{
  "inputs": [
    {
      "id": "freefallToken",
      "type": "promptString",
      "description": "Freefall MCP 令牌",
      "password": true
    }
  ],
  "servers": {
    "freefall": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer ${input:freefallToken}"
      }
    }
  }
}
```

### 8. Cherry Studio / 通用 Streamable HTTP 客户端

```json
{
  "mcpServers": {
    "freefall": {
      "type": "http",
      "url": "http://127.0.0.1:8766/mcp",
      "headers": {
        "Authorization": "Bearer <SET_YOUR_32_CHAR_FREEFALL_MCP_TOKEN>"
      }
    }
  }
}
```

---

## D. 验收与排错

1. **首次连接**：先确认客户端完成 `initialize` 与 `tools/list`（Windows 版共 16 个工具），并在 `dry-run` 下调用 `freefall_observe_ocr` 或 `freefall_list_desktop_icons` 验证。
2. **工具列表为空 / 立即退出**：核对顶层键名（VS Code 为 `servers`，其余 JSON 客户端为 `mcpServers`，Codex 为 TOML）；确认可执行文件绝对路径正确且 `stdio` 未混入 `--http`。
3. **HTTP 401 / 404 / 连接被拒**：
   - `401`：核对服务端与客户端令牌一致且为 `Bearer <token>`（中间单个空格）。
   - `404`：确认路径以 `/mcp` 结尾。
   - 连不上：确认本地服务已运行且端口为 `127.0.0.1:8766`；容器/WSL 内的 `127.0.0.1` 不等于宿主机 Windows。
4. **能列出工具但不执行点击**：`dry-run` 与 `guide` 设计上均不触发物理输入；若目标窗口以管理员权限运行（UIPI 拦截），请以管理员身份重启 Freefall。
