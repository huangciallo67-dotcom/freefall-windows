<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-logo-light.png">
    <img src="assets/freefall-logo-light.png" alt="Freefall Windows Edition" width="320">
  </picture>
</h1>

<p align="center">
  <a href="https://github.com/huangciallo67-dotcom/freefall-windows/actions/workflows/ci.yml"><img src="https://github.com/huangciallo67-dotcom/freefall-windows/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Windows-10%2F11-0078D6?logo=windows" alt="Windows 10/11">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Offline%20ASR-SenseVoice-4cd495" alt="SenseVoice Offline ASR">
  <img src="https://img.shields.io/badge/Fast%20OCR-RapidOCR-f2c66d" alt="RapidOCR">
</p>

<p align="center">
  <b>一句话语音操控你的 Windows 桌面、游戏界面与多 AI 编程助手</b><br/>
  <sub>Open-source Windows voice & screen computer-use agent built on <a href="https://github.com/walidboulanouar/freefall">walidboulanouar/freefall</a> (MIT)</sub>
</p>

<p align="center">
  <img src="assets/freefall-windows-demo.gif" alt="Freefall Windows Edition live demo: hands-free Chinese voice control launching Arknights and clicking Start Game" width="760">
  <br/>
  <sub>实机演示：开启「🔁 连续听令」与管理员模式，全程免按热键、纯语音连续操控桌面与启动游戏</sub>
</p>

---

## 项目简介 / Overview

**Freefall Windows Edition** 是基于开源项目 [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) 深度改造的 **Windows 桌面语音控屏与多端 AI 调度伴侣**。

原版 Freefall 主要面向 macOS 打造；本项目在完整保留原版 **屏幕流 + 安全门禁 + 双按 `Esc` 急停** 架构的基础上，针对 Windows 桌面与中文日常/游戏场景做了全链路重构：

- 🎤 **本地离线中英语音（SenseVoiceSmall int8）**：彻底摆脱 Windows `Win+H` 在管理员窗口和游戏全屏下失灵的限制，单句识别约 `40–55ms`，按 **`F8`** 不抢游戏焦点。
- ⚡ **0.3s 级前台优先游戏 OCR（RapidOCR PP-OCRv4）**：专为彩色游戏按钮和中文界面优化，内置**宽字距同排拼接**（如 `作   战`、`开 始  唤 醒`）、**图标前缀裁剪**和**普通话拼音同音字容错**（语音听错同音字也能命中）。
- 🔁 **连续听令 + 一句话多步连发 + 非阻塞队列**：支持免按 `F8` 连续语音控制、串联多步动作（含 `等 N 秒` 和加载画面自动轮询等待），以及边执行边排队。
- 🛡️ **Windows UIPI 管理员权限自动识别**：自动检测目标游戏/启动器是否以管理员运行，防止系统静默吞点击，并提供一键管理员提权启动。
- 🤖 **三端 AI 悬浮中枢 + 双向 MCP**：同一悬浮胶囊无缝调度 **本地 Codex CLI**（视觉看屏/写代码）、**Antigravity（反重力）** 与 **DeepSeek API**，支持国内直连与系统代理自动协同。

---

## 工作原理 / Architecture

```mermaid
flowchart LR
    V["🎤 本地离线语音<br/>SenseVoiceSmall (int8)"] --> R{"指令极速路由"}
    R -->|"打开应用 / 滚屏 / 快捷键"| I["⚡ 毫秒快车道<br/>(< 50ms 本地执行)"]
    R -->|"点击中文/游戏按钮"| O["🔍 三层本地 OCR<br/>RapidOCR 前台裁剪 + 拼音容错"]
    R -->|"多步连发 (然后/等N秒)"| C["⛓️ 连发引擎<br/>自动轮询加载画面"]
    R -->|"复杂开放视觉任务"| B["👁️ Codex 视觉大脑<br/>(chatgpt: app-server)"]
    R -->|"写代码 / 深度推理 / 协调"| A["🤖 三端调度<br/>Codex · Antigravity · DeepSeek"]
    I --> G["🛡️ 安全门禁 + UIPI检测<br/>(双按 Esc / 急停按钮)"]
    O --> G
    C --> G
    B --> G
    G --> W["🖥️ Windows SendInput"]
```

---

## 核心功能亮点

| 模块 | 能力说明 |
| :--- | :--- |
| **本地离线语音** | `sherpa-onnx` + SenseVoiceSmall (`int8`)，自适应环境底噪、防首字截断、`0.45s` 停顿自动触发，支持实时音量条 |
| **连续不停顿控屏** | 勾选 **`🔁 连续听令(免按F8)`** 自动循环待命；支持「停止监听」语音退出与单字杂音过滤 |
| **一句话多步连发** | 例如：`打开明日方舟，等5秒，点击开始游戏，然后点开始唤醒`，后续步骤自动轮询等待界面加载（最多 12 秒） |
| **中文游戏按钮 OCR** | 前台活动窗口优先裁剪（`~0.3–0.9s`）→ 全屏快扫 → 对比度增强复扫 → WinRT OCR 兜底 |
| **UIPI 管理员支持** | 自动检测高权限游戏启动器并提示一键提权，配套 `Freefall-Windows-管理员.bat`（标准 UAC 确认） |
| **三端 AI 与 MCP** | 复用本地 `OpenAI.Codex` ChatGPT 登录态、直连 `api.deepseek.com`、支持 Antigravity API/窗口联动与 `freefall mcp` |

---

## 快速开始（Windows 10 / 11）

### 1. 环境准备（Python 3.11+）

```powershell
git clone https://github.com/huangciallo67-dotcom/freefall-windows.git
cd freefall-windows

python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev,win-voice]"
```

### 2. 下载离线中文语音模型（一次性，约 165 MB）

从 [`sherpa-onnx` ASR Releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) 下载 `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-*.tar.bz2`，将其中的 `model.int8.onnx` 和 `tokens.txt` 解压到：

```text
%USERPROFILE%\.freefall\models\sense-voice-int8\
```

> 若暂未下载 SenseVoice 模型，程序会自动兜底使用 Windows 内置离线中文语音识别（`System.Speech`）。

### 3. 启动桌面悬浮胶囊

- **普通桌面控制**：双击 [`Freefall-Windows.bat`](Freefall-Windows.bat)
- **控制管理员权限的游戏/启动器（推荐）**：双击 [`Freefall-Windows-管理员.bat`](Freefall-Windows-管理员.bat)，在系统 UAC 弹窗点 **「是」**
- **命令行自检**：
  ```powershell
  .\.venv\Scripts\freefall.exe doctor
  ```

更多高级命令、DeepSeek / Codex / Antigravity 配置与代理建议，请查看完整指南 👉 **[README-WINDOWS.md](README-WINDOWS.md)**。

---

## 常用语音指令示例

- **秒开应用与网页**：`打开微信`、`打开浏览器`、`打开设置`、`打开下载`、`打开明日方舟`
- **桌面/游戏内找字点击**：`开始游戏`、`双击开始游戏`、`开始唤醒`、`作战`、`基建`、`登录`、`点右下角确认`
- **一句话多步连发**：`打开明日方舟，等5秒，点击开始游戏，然后点开始唤醒`
- **页面与窗口控制**：`往下滚`、`往上滑一点`、`新建标签页`、`回到桌面`、`放大`、`静音`
- **退出连续监听**：`停止监听` / `休息一下`（任何时候均可双按 **`Esc`** 或点 **`🛑 急停`** 立即中断）

---

## 安全与隐私说明

- **默认安全机制**：所有桌面操作均配有全局 **`🛑 急停`** 与 **双按 `Esc` 急停**，随时释放键鼠并清空排队任务。
- **隐私友好**：语音识别（SenseVoice）与文字定位（RapidOCR）均 **100% 本地离线运行**；API Key 仅从环境变量或用户本地配置读取，不写入仓库。
- **网络建议**：若同时使用游戏与海外 AI 服务，建议在代理软件中使用 **「系统代理 + 规则模式（关闭 TUN）」**，兼顾国内游戏直连、DeepSeek 直连与 Codex 访问。

---

## 致谢与开源协议 / Credits & License

- 本项目基于 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) 开发，衷心感谢原作者的开源贡献！
- 离线语音与 OCR 能力得益于 [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（SenseVoiceSmall）与 [RapidOCR](https://github.com/RapidAI/RapidOCR)（PaddleOCR PP-OCRv4）。
- 遵循 [MIT License](LICENSE) 开源协议。
