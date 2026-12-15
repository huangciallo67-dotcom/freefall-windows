# Freefall Windows Edition（本地离线语音控屏 + 游戏 UI 点击 + Codex / Antigravity / DeepSeek 三端控制中心）

基于开源项目 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)（MIT License）深度适配与扩展的 **Windows 桌面版**：保留原版屏幕流、安全门禁与双按 `Esc` 急停机制，新增**本地离线中英语音识别（SenseVoice）**、**游戏/桌面级高速中文 OCR（RapidOCR + 拼音同音字容错 + 宽字距拼接）**、**连续听令 + 一句话多步连发 + 任务队列**、**Windows 管理员 UIPI 提权支持**，以及 **Codex / Antigravity（反重力）/ DeepSeek** 三端统一控制悬浮胶囊。

> **致谢与协议**：本项目基于 [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) 二次开发，遵循原项目 [MIT License](LICENSE)。

<p align="center">
  <img src="assets/freefall-windows-demo.gif" alt="Freefall Windows Edition live demo" width="760">
</p>

---

## 核心特性

1. **毫秒级本地离线语音（不依赖 `Win+H`，管理员模式 & 游戏全屏可用）**
   - 内置 `sherpa-onnx` + 阿里开源 **SenseVoiceSmall (`int8` ONNX)** 中英混合语音识别，单句本地推理约 `40–55ms`，自带自适应环境底噪检测（VAD）、`0.45s` 尾停顿自动提交、实时音量条反馈；按 `F8` **不抢游戏窗口焦点**。
   - 勾选底栏 **`🔁 连续听令(免按F8)`** 即可免唤醒连续对话（自动过滤「嗯/啊/哦」等单字杂音，说「停止监听」退出）。
2. **三层极速找字点击（专为彩色游戏按钮 & 中文桌面优化）**
   - **第一层（约 `0.3–0.9s`）**：优先裁剪前台活动窗口，使用本地 **PaddleOCR PP-OCRv4（`rapidocr-onnxruntime`）** 多线程找字；支持**同排宽字距拼接**（如 `作   战`、`开 始 唤 醒`）、**图标前缀裁剪**（如 `品登录` 精准点击「登录」文字中心）和**普通话拼音同音字容错**（如语音听成「做战 / 开始换醒 / 基件」仍能精准命中）。
   - **第二层**：全屏快速扫描 + 高对比度增强复扫 + Windows 内置 WinRT OCR 兜底。
   - **第三层**：复杂多步开放视觉任务自动交由本地 **Codex CLI（`chatgpt:` 视觉大脑）** 执行，所有后台子进程均以 `CREATE_NO_WINDOW` 静默运行不弹黑框。
3. **一句话多步连发 + 非阻塞任务队列**
   - 支持用「然后 / 接着 / 再 / 逗号」串联多步动作和 `等 N 秒`，例如：
     - `打开明日方舟，等5秒，点击开始游戏，然后点开始唤醒`
     - `往下滚，再往下滚，点击确认`
   - 后续步骤如遇加载画面会自动轮询等待按钮出现（最多 12 秒，随时可急停）；上一条执行期间仍可随时按 `F8` 追加排队任务。
4. **Windows UIPI 管理员权限自动检测与一键提权**
   - 自动检测目标游戏/启动器是否以管理员权限运行；若因 Windows UIPI 拦截点击，会明确提示并提供顶栏 **`🛡️ 管理员重启`** 及 **`Freefall-Windows-管理员.bat`** 一键以管理员身份启动（走标准 Windows UAC 确认框）。
5. **Codex / Antigravity / DeepSeek 三端联动 + 双向 MCP**
   - **Codex CLI**：自动发现 WindowsApps 版 `OpenAI.Codex`（复用 ChatGPT 登录态）并透传系统代理。
   - **DeepSeek API**：自动读取环境变量 / 注册表 `DEEPSEEK_API_KEY`，官方接口自动直连（不与系统代理冲突），支持 `deepseek-chat` / `deepseek-reasoner`。
   - **Antigravity（反重力）**：支持官方本地 `ConversationService` API 及桌面窗口聚焦协同。
   - **双向 MCP**：桌面端一键复制 MCP 配置片段，让 Codex / Antigravity 反过来调用 `freefall mcp`。

---

## 安装与启动（Windows 10 / 11，Python 3.11+）

```powershell
# 1. 创建虚拟环境并安装核心依赖 + Windows 语音/OCR 扩展
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev,win-voice]"

# 2. 下载本地离线中英语音模型 SenseVoiceSmall (int8, ~165MB) 到 ~/.freefall/models/sense-voice-int8/
#    模型来源：https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models
#    将 model.int8.onnx 与 tokens.txt 放到 %USERPROFILE%\.freefall\models\sense-voice-int8\

# 3. 环境自检
.\.venv\Scripts\freefall.exe doctor
```

### 启动桌面悬浮胶囊
- **普通桌面控制**：双击 [Freefall-Windows.bat](Freefall-Windows.bat)
- **控制管理员权限的游戏/启动器（推荐）**：双击 [Freefall-Windows-管理员.bat](Freefall-Windows-管理员.bat)（在 Windows UAC 提示点「是」）

### 命令行快捷调度示例
```powershell
# 查看环境状态（屏幕、麦克风、Codex、DeepSeek、Antigravity）
.\.venv\Scripts\freefall.exe doctor

# 演练模式看屏（不注入键鼠；加 --live 进入实战，双按 Esc 急停）
.\.venv\Scripts\freefall.exe run --provider chatgpt: --text "打开下载文件夹"

# 派发任务给三端（auto / screen / codex / antigravity / deepseek）
.\.venv\Scripts\freefall.exe dispatch codex "检查当前目录结构" --cwd "C:\path\to\your-project"
.\.venv\Scripts\freefall.exe dispatch deepseek "用三句话总结这个方案的优缺点" --model deepseek-chat
.\.venv\Scripts\freefall.exe dispatch antigravity "帮我整理今天的开发笔记"
```

---

## 安全说明
- 默认内置 **`🛑 急停` 按钮** 与 **双按 `Esc` 全局急停**，随时释放键鼠并清空任务队列。
- API Key 仅从环境变量 / 用户级凭据读取，永不写入仓库或日志。
- 网络代理建议：在 Clash 等工具中使用 **「系统代理 + 规则模式（关闭 TUN）」**，可同时兼顾国内游戏直连、DeepSeek 直连与 Codex 海外访问。
