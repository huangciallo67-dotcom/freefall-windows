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
  <img src="https://img.shields.io/badge/Fast%20OCR-WinRT%20%2B%20RapidOCR-f2c66d" alt="WinRT OCR + RapidOCR">
</p>

<p align="center">
  <b>Windows 桌面端毫秒级离线语音交互 · 常驻热麦 · 流式斜体预览 · 极速本地路由 · 安全护栏</b><br/>
  <sub>Open-source Windows voice & screen computer-use agent built on <a href="https://github.com/walidboulanouar/freefall">walidboulanouar/freefall</a> (MIT)</sub>
</p>

<p align="center">
  <img src="assets/freefall-windows-demo.gif" alt="Freefall Windows Edition live demo: hands-free Chinese voice control launching Arknights and clicking Start Game" width="760">
  <br/>
  <sub>实机演示：开启「连续听令」与管理员模式，全程免按热键、纯语音连续操控桌面与启动游戏</sub>
</p>

![Freefall Windows：开口说话，电脑自己动](docs/assets/readme_banner.png)

---

> 📖 **[使用说明 / User Guide](docs/使用说明.md)** · ⬇️ **[下载 v3.6.2 安装包 / Download](https://github.com/huangciallo67-dotcom/freefall-windows/releases/tag/v3.6.2)**

> **Windows SmartScreen 提示**：本项目为个人免费开源软件，安装包暂未购买商业代码签名证书，首次运行 `FreefallWindows-Setup-*.exe` 可能触发 Windows SmartScreen 蓝框拦截。建议先在 PowerShell 中校验哈希，并与随 Release 附带的 `.sha256` 文件核对一致：
>
> ```powershell
> Get-FileHash .\FreefallWindows-Setup-3.6.2.exe -Algorithm SHA256
> ```
>
> 核对一致后，点击「更多信息 → 仍要运行」继续安装。

## 项目简介

**Freefall Windows Edition** 是基于 [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) 深度改造的 **Windows 桌面端毫秒级语音控屏与多端 AI 调度工具**。

在完整保留原版 **屏幕流 + 安全门禁 + 双按 `Esc` 急停** 架构的基础上，项目历经三轮核心重构（V1 极速响应与语音识别增强、V2 悬空动词防抢跑与 VAD 滞回、V3 盘符直达/智能双击/快捷方式拼音纠偏/系统级窗口控制），围绕以下定位打造低延迟本地闭环：

- **常驻热麦 + 流式斜体预览**：`WarmMicStream` 常驻 WASAPI 麦克风消除冷启动，配合 `sherpa-onnx` **SenseVoiceSmall (`int8`)** 本地离线中英识别（不抢游戏焦点、管理员窗口可用），胶囊内实时显示斜体预览与毫秒分解徽章。
- **极速本地三级路由**：**盘符系统直达 → 本地快捷方式索引 + 别名/拼音模糊纠偏 → WinRT OCR Tier 1 + RapidOCR 兜底（含帧哈希缓存与智能双击）**，绝大多数高频动作无需等待云端视觉模型。
- **系统级窗口控制与安全护栏**：内置窗口最小化/最大化/关闭标签页/关闭窗口快指令与桌面/任务栏/自身进程防误关保护；全程支持 `Esc×2` 切片打断急停、`mouse_down` 必释、UIPI 管理员权限提示与 `CREATE_NO_WINDOW` 无黑框运行。
- **蓝牙音频热恢复与手机遥控（v3.5 / v3.6）**：v3.5 支持蓝牙重连与音频设备热插拔后无感恢复，手机遥控默认关闭，按需开启后可通过局域网或 Tailscale 扫码配对、随时急停。配对成功后，桌面弹窗自动收起，不遮挡视野，也不影响 OCR 识别。v3.6 支持用手机键盘听写或打字发送指令，断线自动重连，多步口令由本地队列依次执行。
- **三端 AI 悬浮中枢 + 双向 MCP**：同一悬浮胶囊还可将复杂开放任务调度至本地 **Codex CLI**（视觉看屏/写代码）、**Antigravity** 与 **DeepSeek API**，并提供 `freefall mcp` 服务。

---

## 实测性能对比

> 测试环境：**Windows 11 / 32 逻辑核 / 2560×1600 分辨率**（V1–V3 宿主机实测结果）

| 性能指标 | 优化前基线 | 优化后实测 | 提升幅度 / 说明 |
| :--- | :--- | :--- | :--- |
| **麦克风启动延迟** | `~250–400 ms` | **`0.17 ms`** | 常驻 WASAPI 热麦消除冷启动与校准阻塞 |
| **SenseVoice 1s 语音推理** | `46.8 ms`（8 线程） | **`32.2 ms`**（12 线程） | **-31%**（默认 `min(12, max(4, cpu_count))`） |
| **2560×1600 整屏截屏（`mss`）** | `96.7 ms` | **`46.8 ms`** | **-52%**（线程本地句柄复用） |
| **2560×1600 首次整屏找字** | `4,979–8,673 ms` | **`292.2 ms`** | **快 17–29 倍**（WinRT OCR 提权为 Tier 1） |
| **同屏二次找字（缓存命中）** | `4,979–8,673 ms` | **`16.32 ms`** | **快 300–530 倍**（`OCRFrameCache` 命中） |
| **单次点击内置等待** | `160 ms` | **`48 ms`** | **-70%**（移动/按压/后置 `15+18+15 ms`，可调） |
| **UI 队列轮询延迟** | `80 ms` | **`16 ms`** | **-80%**（单 tick 最多批量处理 20 条并合并重绘） |
| **连续听令两句间空窗** | `~700 ms` | **`~90 ms`** | **-87%**（含 `80 ms` 声学回声静音门） |

> 补充基准（V3 本地索引）：在 **148 个快捷方式** 的真实桌面/开始菜单集合上连测 100 次 `resolve()`，平均单次耗时 **`1.111 ms`**（目标 `< 5 ms`）。

---

## 核心技术架构

```mermaid
flowchart LR
    MIC["WASAPI 常驻热麦 WarmMicStream"] --> VAD["频带门控 VAD + 滞回状态机"]
    VAD --> ASR["SenseVoiceSmall int8 (12线程)"]
    ASR --> GUARD{"防抢跑闸门 instant.py"}
    GUARD -->|"悬空动词前缀"| EXT["动态延长尾静音至 0.75s"]
    GUARD -->|"裸悬空词"| SKIP["直接拦截 零触发 OCR"]
    GUARD -->|"完整指令"| ROUTE{"三级极速路由"}
    ROUTE -->|"盘符/窗口/快捷键"| FAST["Tier 1: os.startfile / Win32 / SendInput"]
    ROUTE -->|"应用名/别名/拼音"| IDX["Tier 2: AppIndex 快捷方式索引 (<5ms)"]
    IDX -->|"无本地快捷方式"| OCR["Tier 3: WinRT OCR + RapidOCR + 智能双击"]
    ROUTE -->|"按钮/文字"| OCR
    OCR -->|"未命中/复杂任务"| VISION["Codex 视觉大脑 (chatgpt:)"]
    FAST --> SAFE["安全护栏: 前台名单 / Esc×2 / UIPI"]
    OCR --> SAFE
    VISION --> SAFE
```

### 1. 极速语音引擎与防抢跑机制（`voice_win.py` · `instant.py` · `win_app.py`）

- **WASAPI 常驻热麦（`WarmMicStream`）**：20 ms 分块、300 ms 预滚动缓冲；PortAudio 回调内使用 CPython 原子无锁 `deque.append()` 与 `threading.Event`，避免互斥锁竞争。连续听令模式下，每轮任务结束执行 `flush_warm_mic(mute_ms=80)` 声学回声静音门与 `replay_pre_roll=False` 防止自激回声。
- **多特征抗误触 VAD**：
  - **起音确认**：300–3400 Hz 语音频带能量比 `>= 0.50`（`VAD_ONSET_BAND_RATIO`）且连续 60 ms 起音确认，过滤低频风扇噪声与瞬态敲击。
  - **SPEAKING 态冻结底噪与滞回维持**：进入说话态后冻结底噪更新，维持门限放宽至 `max(locked_noise_floor * 1.60, locked_onset_rms * 0.80)` 且频带比 `>= 0.40`，配合 `200 ms` 弱帧滞回预算（`VAD_WEAK_HANGOVER_MS`），防止中间气音误断句与持续背景噪声粘死。
  - **尾静音裁剪**。常规保留末个有效能量块后最多 `80 ms`。能量模式遇到延续的低能量尾音时，从实际尾音末端最多保留 `160 ms`。录音不足 `80 ms` 时不调用识别器。
- **流式斜体预览**。每积累 `180 ms` 强语音或出现 `140 ms` 停顿，触发单槽异步预览。末尾弱音更新录音覆盖位置，连续弱帧合并至安静 `40 ms` 后补提。预览按录音编号、麦克风代次、提交序号和音频覆盖范围校验，失效结果不能用于显示或早停。
- **悬空动词防抢跑**：
  - `instant.INCOMPLETE_PREFIXES` 共收录 **27 项**（完整覆盖 `打开`、`启动`、`运行`、`点击`、`点`、`点一下`、`双击`、`右键`、`输入`、`打字`、`搜索`、`查找`、`关闭`、`关掉`、`切换`、`切换到` 这 16 个核心悬空动词，并兼容 `进入`、`退出`、`开启`、`点开`、`右击`、`按一下`、`双击点击`、`右键点击`、`帮我`、`请`、`然后` 等前缀及“动词 + 一下/这个/那个”占位宾语）。
  - **动态尾静音**。默认普通结束 `420 ms`，完整短口令和 Silero 早停 `260 ms`，悬空前缀等候续说 `750 ms`。无弱尾或仅一帧自然衰减时沿用配置。能量模式识别到持续弱音、弱续音或明显的辅音后，早停还要求距最后强帧至少 `400 ms`、距最后有效弱帧至少 `240 ms`。普通和悬空结束点为正在延续的弱尾最多多留 `400 ms`，仍受最长录音限制。常规结束时可为当前版本的在途预览再等最多 `120 ms`。
  - **耗时口径**。`strong_tail_ms` 始终从最后强帧计时。`tail_wait_ms` 在早停和悬空结算时从最后强帧计时，在普通结束时从最后一个 VAD 语音帧计时，后者包含最多 `200 ms` 的弱帧滞回。实际结算对齐输入帧。
  - **双轨解耦与零 OCR 护栏**：`"查找"` 与 `"退出"` 在流式阶段禁止早停以等待潜在宾语（如“查找配置文件”），完整提交后仍保留 `match("查找") -> Ctrl+F` 与 `match("退出") -> Esc`；若最终仍为裸悬空词，进入 `controller.py` 时在 OCR 之前直接拦截并返回 `meta={"incomplete": True, "ocr": False}`，避免误触发全屏找字卡顿。

### 2. 三级极速指令路由（`instant.py` · `app_index.py` · `capture/ocr_win.py` · `_win32.py`）

对于“打开 / 启动 / 进入 X”口令，严格按以下顺序路由：

1. **Tier 1 — 盘符系统直达**：`extract_drive_letter()` 归一化解析 `打开C盘`、`打开D盘`、`打开新加卷D`、`打开本地磁盘E`、`打开系统盘` 等表达；确认盘符存在后直接调用 `os.startfile(f"{drive}:\\")`，不走 OCR（盘符不存在时明确报错且不回退 OCR）。
2. **Tier 2 — 本地快捷方式索引 + 别名/拼音模糊纠偏**：`resolve_app_target()` 在缓存索引与别名表中执行 `< 5 ms` 匹配，命中本地 `.lnk`/`.url` 文件直接 `os.startfile` 启动；若别名命中但本地未找到快捷方式，则将 `ocr_candidates` 传递给下一级 OCR 作为备选目标词。
3. **Tier 3 — WinRT OCR Tier 1 + RapidOCR 兜底（含智能双击）**：
   - **分层扫描顺序**：`winrt_roi`（前台活动窗口，限幅 `1600 px`）→ `winrt_full`（全屏 `1600 px`）→ `rapid_fast`（`det_limit_side_len=736`、`rec_batch_num=6`）→ `rapid_high`（自动对比度 + 锐化增强，`det_limit_side_len=1152`）。
   - **常驻 WinRT Worker 与帧哈希缓存**：PowerShell `_WORKER` 通过 `File.ReadAllBytes -> MemoryStream` 读取临时 BMP 避免句柄锁；`OCRFrameCache` 按 `160×90 RGB blake2b` 哈希缓存结果（TTL **`2.5s`**、LRU **`8`**），点击/打开/按键/滚动后立即调用 `clear_ocr_cache()`，多步等待重试时启用 `bypass_cache=True`。
   - **宽字距拼接、子词中心与拼音匹配**：`stitch_wide_kerning_lines()` 以保守间距 `max(1.6 * char_width, 1.3 * height)` 拼接宽字距文本（如 `作   战`、`开 始 唤 醒`）并保留 `sub_spans` 实现子词精确点击中心，避免误拼相邻独立按钮；内置 `pypinyin` 精确/平翘舌/前后鼻音模糊匹配。
   - **Win32 `WindowFromPoint` 智能双击**：在进程 Per-Monitor DPI 物理坐标一致前提下，`点击/点/选中 X` 保持单击，`双击 X` 保持双击；`打开/进入 X` 兜底 OCR 命中后，仅在 **桌面图标区**（根窗口 `Progman`/`WorkerW` 且含 `SysListView32`/`SHELLDLL_DefView`）或 **资源管理器列表区**（根窗口 `CabinetWClass`/`ExploreWClass` 且目标为 `DirectUIHWND`/`SysListView32`，显式排除左侧导航树 `SysTreeView32`/`NamespaceTreeControl`、顶部工具/地址/XAML 栏以及 `root_top + 110 * dpi_scale` 顶部禁区）自动升级为双击。双击期间设置 `OSEvent.reposition=False` 锁死坐标防漂移，两击间隔按 `GetDoubleClickTime()` 钳制在 `40–60 ms`（系统阈值 `< 150 ms` 时自动降为 `25–60 ms`）。
   - **视觉兜底**：若三级本地路由均未命中，则交由本地 Codex 视觉大脑（`chatgpt:`）接管。

### 3. 系统级窗口控制与安全护栏（`instant.py` · `_win32.py` · `agents/controller.py` · `safety/killswitch.py`）

- **窗口控制快指令**：通过 `_WINDOW_ACTIONS` 支持 `close_window`（`Alt+F4`）、`close_tab`（`Ctrl+W`）、`minimize`（`ShowWindow(..., SW_MINIMIZE)`）与 `maximize`（`ShowWindow(..., SW_MAXIMIZE)`），同时补全 `classify_target()` 的 `_SCREEN_PATTERNS` 并辅以 `instant.match` 兜底，避免“关闭这个窗口”被误路由至文本 AI。
- **前台窗口保护名单**：执行关闭/最小化/最大化前，由 `inspect_foreground_window()` 双重检查目标 `hwnd` 与顶层 `GA_ROOT` 类名及 PID；命中 `hwnd == 0`、系统壳层 `PROTECTED_SHELL_CLASSES`（`Progman`、`WorkerW`、`Shell_TrayWnd`、`Shell_SecondaryTrayWnd`）或 `freefall` 自身进程窗口时直接拦截，防止在桌面触发关机弹窗或误关自身。
- **UIPI 权限识别与提示**：`ShowWindow` 前清空 `LastError` 并检查 `ERROR_ACCESS_DENIED (5)`（不将返回值 `0` 误判为失败）；检测到高权限目标窗口阻止点击或窗口控制时，返回明确中文提示并支持顶栏一键 UAC 提权重启。
- **全局急停与键鼠必释**：保留全局 **双按 `Esc`** 与 **`🛑 急停`** 按钮；所有延迟改为 `<= 20 ms` 切片的可中断休眠（`_interruptible_sleep` / `_async_interruptible_sleep`），慢 OCR 期间按 `15 ms` 切片竞争 `ks_ocr.stopped` 随时打断；`mouse_down` 通过 `pressed` 状态标志纳入 `try/finally`，确保任何异常或急停都释放 `mouse_up`。后台子进程均使用 `CREATE_NO_WINDOW` 避免弹黑框。

### 4. 中英别名与错听容错（`app_index.py` · `config/app_aliases.json`）

- **自动扫描与热重载**：启动时通过 `warm_up_app_index_async()` 异步扫描用户桌面（兼容注册表 `User Shell Folders\Desktop` 重定向与 `~/Desktop`）、公共桌面、用户与公共开始菜单 `Programs` 下的 `.lnk` 和 `.url`（含 Steam 游戏），自动忽略 `uninstall`/`卸载` 项并使用 `os.walk(..., onerror=...)` 做单目录容错；`config/app_aliases.json` 缺失时自动原子写入（`.tmp` + `os.replace`）默认配置，并按 `mtime_ns` 热重载。
- **拼音 + 模糊双通道防误开**：索引刷新期预计算归一化串与 `pypinyin` 无声调拼音，查询期结合 `difflib.SequenceMatcher` 与首尾/子串加权评分；按 `canonical_name` 聚合最高分后执行最低分 `MIN_SCORE = 0.72`、领先差距 `MIN_MARGIN = 0.06` 及短词/长度比护栏（如无关词返回 `None`，不会误开其他软件）。
- **关于 ASR 热词**：已核实 `sherpa_onnx.OfflineRecognizer.from_sense_voice` 原生无 `hotwords_file` 参数，当前中英混读与同音错听完全由后处理别名表与拼音/模糊匹配承接。

`config/app_aliases.json` 示例（可按需增删，支持热重载）：

```json
{
  "Limbus Company": [
    "边狱巴士",
    "林巴斯",
    "lemon bus",
    "lemon bus company"
  ],
  "明日方舟": [
    "方舟",
    "每日方舟",
    "每日放舟"
  ]
}
```

---

## 快速开始（Windows 10 / 11）

### 1. 安装依赖（Python 3.11+）

```powershell
git clone https://github.com/huangciallo67-dotcom/freefall-windows.git
cd freefall-windows

python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev,win-voice]"
```

`win-voice` 可选依赖包含：`sounddevice`、`numpy`、`sherpa-onnx`、`rapidocr-onnxruntime`、`pypinyin`、`pywin32`（Windows）。

### 2. 下载离线中文语音模型（一次性，约 165 MB）

从 [`sherpa-onnx` ASR Releases](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models) 下载 `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-*.tar.bz2`，将 `model.int8.onnx` 与 `tokens.txt` 解压至：

```text
%USERPROFILE%\.freefall\models\sense-voice-int8\
```

> 也可通过环境变量 `FREEFALL_ASR_MODEL_DIR` 指定自定义模型目录；未放置模型时自动回退至 Windows 内置离线 `System.Speech`。

### 3. 启动与环境自检

- **普通模式启动悬浮胶囊**：双击 [`Freefall-Windows.bat`](Freefall-Windows.bat)
- **管理员模式（控制高权限游戏/启动器推荐）**：双击 [`Freefall-Windows-管理员.bat`](Freefall-Windows-管理员.bat)（走标准 Windows UAC 确认）
- **命令行启动与自检**：

```powershell
# 启动悬浮胶囊（也可使用 python -m freefall.win_app 或 freefall win）


.\.venv\Scripts\python.exe -m freefall.cli win

# 环境与依赖自检（屏幕、麦克风、Codex、DeepSeek、Antigravity）
.\.venv\Scripts\python.exe -m freefall.cli doctor
```

---

## 本地快轨零额度 & 多模型 API 接入

**本地快轨，0 Token 消耗**。SenseVoiceSmall 语音识别、WinRT/RapidOCR 找字点击、应用启动与窗口控制全部在本机离线执行。「打开明日方舟，等 5 秒，点击开始游戏」也能由本地队列按顺序执行。只有需要模型理解画面或规划步骤的复杂多步任务，才按需调用云端慢轨。

[内置预设](src/freefall/providers/presets.py) 包含 **18 个 API 与本机服务预设**，另提供可选的 `chatgpt` 入口：

| 接入方式 | 服务与 CLI 标识 |
| :--- | :--- |
| 国内直连（默认免代理） | DeepSeek（`deepseek`）、阿里云百炼 DashScope（`dashscope`）、智谱 GLM（`zhipu`）、Moonshot Kimi（`moonshot`）、火山方舟豆包（`volcengine`）、MiniMax（`minimax`）、硅基流动 SiliconFlow（`siliconflow`） |
| 海外 | OpenAI（`openai`）、Anthropic（`anthropic`）、Google Gemini（`gemini`）、OpenRouter（`openrouter`）、Groq（`groq`）、xAI（`xai`）、Mistral（`mistral`） |
| 本机（默认免 Key） | Ollama（`ollama`）、LM Studio（`lmstudio`）、vLLM（`vllm`） |
| 通用 OpenAI 兼容接口 | `custom` |
| 可选 CLI | ChatGPT（`chatgpt`，先安装 Codex CLI 并执行 `codex login`） |

用 `--provider 厂商:模型名` 覆盖默认模型。只要服务商接口兼容，模型换代时直接替换模型名，无需等待 Freefall 更新。API Key 通过对应的环境变量注入，屏幕任务可另用 `--vision-provider` 指定视觉模型。

```powershell
# 在当前 PowerShell 会话中设置所选服务的 API Key
$env:DEEPSEEK_API_KEY = "<你的 DeepSeek API Key>"
freefall dispatch llm "把安装流程整理成检查清单" --provider deepseek:deepseek-chat

# 使用硅基流动视觉模型兜底，只指路、不点击
$env:SILICONFLOW_API_KEY = "<你的 SiliconFlow API Key>"
freefall dispatch screen "网页上哪个图标可以导出报表？" --vision-provider siliconflow:Qwen/Qwen3-VL-8B-Instruct --guide

# 本机已启动 Ollama 并下载 qwen3:4b 时，无需 API Key
freefall dispatch llm "列出整理下载目录的步骤" --provider ollama:qwen3:4b
```

---

## 手机遥控（Windows v3.6，默认关闭）

默认不监听遥控端口。在桌面点击「手机遥控」，选择 LAN 并填写电脑的私网 IPv4，或选择 Tailscale 自动检测地址，再点击「开启」。手机扫描只含 Origin（协议、地址和端口）的二维码，输入桌面显示的 6 位一次性配对码（120 秒内有效）。二维码不含口令或 Token。刷新会废弃旧码，停止服务会断开连接并撤销授权。

手机可查看状态、急停、暂停和恢复监听。暂停不会中断正在执行的任务。急停后只能在桌面点击「解除急停锁存」，需要时再手动开启连续听令。配对后可用手机键盘听写或打字，确认文字后发送指令。连接中断时，手机端会自动尝试重连。

```powershell
freefall win --remote lan --remote-bind 192.168.1.20 --remote-cert cert.pem --remote-key key.pem
freefall win --remote tailscale --remote-cert cert.pem --remote-key key.pem
```

- 将示例地址换成本机地址，使用手机信任且匹配地址的 TLS 证书。LAN 留空会重新探测可绑定的物理网卡私网 IPv4。多候选时桌面显示备选并要求确认，命令行须用 `--remote-bind IP` 明确指定。没有可信地址或只有疑似虚拟网段时，请核对后手填。只允许本机访问时显式填 `127.0.0.1`。用户配置只保存模式偏好 `remote_mode`（`off`、`lan`、`tailscale`），仍需显式开启。
- **1B 免证例外：未加密 HTTP/WS，严禁用于公共 Wi-Fi。** 配对码和令牌可能被窃听。仅允许可信 RFC1918 私网或核验过的 Tailscale 地址，需在桌面二次确认或本次启动显式传入 `--remote-allow-insecure-lan`，授权不保存。禁止绑定通配地址或公网地址。
- 异地使用时请在两端[安装 Tailscale](https://tailscale.com/download)，登录同一网络。连接可能经 DERP 中继，桌面提示仅供参考。隧道加密不等于应用层 TLS。扫码打不开时检查网络、Windows 防火墙及证书，可用 `freefall doctor` 只读查看模式和 Tailscale 运行状态。

## 常用语音口令速查表

| 类别 | 示例口令 | 实际行为 |
| :--- | :--- | :--- |
| **盲点快指令** | `单击` / `点一下` / `双击` / `右键` / 裸 `点击`（超时后） | 跳过 OCR，直接点击前台窗口客户区中央（无效前台时回退主屏中央） |
| **盘符直达** | `打开C盘` / `打开D盘` / `打开新加卷D` / `打开系统盘` | `os.startfile` 秒开对应根目录（跳过 OCR） |
| **应用与别名启动** | `打开明日方舟` / `打开边狱巴士` / `打开 Limbus Company` / `打开设置` | 命中本地 `.lnk`/`.url` 或错听纠偏别名后直接启动 |
| **找字点击与智能双击** | `开始游戏` / `点击确认` / `双击某图标` / `打开某文件夹` | WinRT/RapidOCR 定位；桌面/资源管理器列表区在 `打开/进入` 下自动双击 |
| **系统级窗口控制** | `关闭这个窗口` / `关闭标签页` / `最小化窗口` / `最大化窗口` | 经前台安全护栏校验后发送 `Alt+F4` / `Ctrl+W` 或调用 `ShowWindow` |
| **滚屏、编辑与导航** | `往下滚` / `向上滑一点` / `新建标签页` / `刷新` / `回到桌面` / `复制` / `粘贴` / `查找` / `静音` | 毫秒级本地快捷键或滚轮动作 |
| **一句话多步连发** | `打开明日方舟，等5秒，点击开始游戏，然后点开始唤醒` | 拆分为顺序步骤，后续 OCR 自动轮询等待画面出现 |
| **连续听令与急停** | `停止监听` / `休息一下` / **双按 `Esc`** / 点 **`🛑 急停`** | 退出连续模式或立即中止任务并释放键鼠 |

---

## 环境变量调优项（均可选）

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `FREEFALL_ASR_THREADS` | `min(12, max(4, cpu_count))` | SenseVoice ONNX 推理线程数 |
| `FREEFALL_ASR_MODEL_DIR` | `~/.freefall/models/sense-voice-int8` | 离线 SenseVoice 模型目录 |
| `FREEFALL_APP_ALIASES_PATH` | `config/app_aliases.json` | 自定义应用别名 JSON 路径 |
| `FREEFALL_CLICK_MOVE_MS` | `15` | 鼠标移动到位后等待（ms） |
| `FREEFALL_CLICK_HOLD_MS` | `18` | 鼠标按键按住时长（ms） |
| `FREEFALL_CLICK_POST_MS` | `15` | 点击释放后短暂等待（ms） |
| `FREEFALL_MULTI_STEP_GAP_MS` | `120` | 多步连发步间间隔（ms） |
| `FREEFALL_WAIT_POLL_MS` | `120` | 多步加载画面 OCR 轮询间隔（ms） |
| `FREEFALL_DEEPSEEK_USE_PROXY` | 空（官方接口直连） | 设为 `1`/`true`/`yes` 允许 DeepSeek 走系统代理 |
| `FREEFALL_CODEX_BIN` | 自动探测 | 显式指定本地 Codex CLI 可执行文件绝对路径 |

更多三端（Codex / Antigravity / DeepSeek）进阶配置与网络代理建议，见 **[README-WINDOWS.md](README-WINDOWS.md)**。

---

## 仓库目录结构（核心部分）

```text
freefall/
├── assets/                          # Logo、演示 GIF 与文档素材
├── config/
│   └── app_aliases.json             # 中英别名与常见 ASR 错听词配置（支持热重载）
├── src/freefall/
│   ├── win_app.py                   # Windows 悬浮胶囊 UI、F8 热键、流式预览、16ms 队列
│   ├── voice_win.py                 # WarmMicStream 热麦、VAD 滞回、SenseVoice 推理
│   ├── instant.py                   # 快指令文法、27 项悬空前缀拦截、盘符与窗口动作
│   ├── app_index.py                 # 快捷方式扫描索引、原子别名配置与拼音/模糊匹配
│   ├── _win32.py                    # DPI、智能双击判定、前台窗口保护与 UIPI 检测
│   ├── agents/controller.py         # 三级极速路由、可中断休眠、三端 AI 统一调度
│   ├── capture/
│   │   ├── ocr_win.py               # 常驻 WinRT Worker、RapidOCR 兜底、帧哈希缓存
│   │   ├── backends.py              # MSSBackend 线程句柄复用与 ROI 截屏
│   │   └── displays.py              # 显示器枚举与 GetCursorPos 容错
│   ├── act/                         # SendInput 事件抽象与执行器（reposition 防漂移）
│   ├── safety/                      # 安全门禁与 KillSwitch 急停
│   ├── providers/                   # Codex (chatgpt:)、DeepSeek 等模型适配
│   ├── mcp/                         # freefall mcp 服务端
│   └── cli.py                       # CLI 入口（win / doctor / run / dispatch / mcp）
├── tests/
│   ├── test_v3_*.py                 # V3 / v3.0-p0 专项单测（128 项：盘符/双击/索引/窗口控制/盲点/补帧/ROI）
│   ├── test_windows_*.py            # Windows 专项单测（135 项：语音/OCR/控制器/策略等）
│   └── test_*.py                    # 跨平台核心测试（238 项纳入 Windows CI 集合）
├── CHANGELOG.md                     # 版本更新日志（v3.0.0-p0 / v2.0.0 / v0.1.0-win）
├── Freefall-Windows.bat             # 普通模式启动脚本
├── Freefall-Windows-管理员.bat       # 管理员 UAC 启动脚本
└── pyproject.toml                   # 锁定依赖与可选 extras（dev / win-voice）
```

---

## 测试验证

在 Windows PowerShell 中执行（与 CI 核心列表 + V3 专项一致）：

```powershell
$v3 = @((Get-Item 'tests\test_v3_*.py').FullName)
$win = @((Get-Item 'tests\test_windows_*.py').FullName)
$core = @(
  'tests\test_providers.py','tests\test_provider_sse.py','tests\test_privacy.py',
  'tests\test_config_validation.py','tests\test_commands.py','tests\test_protocol_spec.py',
  'tests\test_openai_adapters.py','tests\test_redact.py','tests\test_brain.py',
  'tests\test_decide_malformed.py','tests\test_gemini_providers.py','tests\test_http_client_loops.py',
  'tests\test_doctor_local_servers.py','tests\test_live.py','tests\test_mouse_hold.py',
  'tests\test_pointer.py','tests\test_server.py','tests\test_replay.py'
)
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider ($v3 + $win + $core) -q
```

当前实测结果：**`501 passed`**（`test_v3_*.py` 128 项 + `test_windows_*.py` 135 项 + 跨平台核心 238 项，退出码 `0`）；`python -m freefall.cli doctor` 输出 **`All good.`**。完整版本变更见 **[CHANGELOG.md](CHANGELOG.md)**。

---

## 已知边界与后续路线图

1. **流式 ASR（Streaming Zipformer / Paraformer）**：SenseVoiceSmall 为离线非流式模型，自由长句仍需 `~0.42s`（悬空动词 `0.75s`）尾静音判停；后续可探索 `sherpa-onnx` 流式模型实现真正边说边断句。
2. **原生 WinRT 零拷贝 OCR**：当前经由常驻 PowerShell `_WORKER` + BMP 临时文件已压至 `~292 ms`；迁移至原生 `winrt-Windows.Media.Ocr` 零拷贝 `SoftwareBitmap` 有望进一步降低首次整屏找字耗时。
3. **声学回声消除（AEC）**：已内置 `Silero VAD ONNX`，缺失模型时自动回退至频带能量比 VAD。后续可针对机械键盘高频连击优化误触发过滤，并引入 AEC 抑制扬声器外放回声。
4. **图形图标定位**：活动窗口 ROI 优先、单字确认白名单（`是/否/好`）、裸盲点路由、闪烁文字 Early-Exit 补帧以及免 Python 独立安装包均已落地。后续可补齐裸盲点同音词纠偏（如 `单击/单机`），并用轻量模板匹配定位游戏弹窗中的 `✓` / `×` 图标。
5. **移动端遥控与外挂慢轨（v3.6+）**：v3.5.0 已支持局域网/Tailscale 扫码急停与蓝牙音频热恢复，v3.6 补齐手机键盘听写与文字遥控、配对后自动隐藏弹窗、断线自动重连和本地多步连发。后续按需探索扩展可选云端 ASR 插槽，以及向外部浏览器 Agent 转发任务的轻量接口，保持本体轻量。

---

## 安全与隐私说明

- **默认纯本地运行**：默认使用本地离线语音识别与本地 VAD（`sherpa-onnx` + `Silero VAD`），文字定位（WinRT OCR / RapidOCR）与快捷方式索引也在本机完成，音频全程在本机处理，不上传任何服务器。
- **云端 STT 默认关闭（按需可选）**：仅在用户主动开启云端识别并填入个人 API Key 后，录音片段才会发送至用户选定的第三方服务商接口；关闭后立即恢复纯本地模式。
- **凭据隔离**：API Key 仅从环境变量或用户本地配置读取，不写入仓库；运行日志（`runs/`）、`.env` 与缓存均已加入 `.gitignore`。
- **网络建议**：若同时游玩国内游戏并使用海外 AI 服务，建议在代理软件中使用 **「系统代理 + 规则模式（关闭 TUN）」**，兼顾游戏直连、DeepSeek 直连与 Codex 访问。

---

## 致谢与开源协议

- 基于 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) 开发，衷心感谢原作者的开源贡献。
- 离线语音与 OCR 能力得益于 [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（SenseVoiceSmall）与 [RapidOCR](https://github.com/RapidAI/RapidOCR)（PaddleOCR PP-OCRv4）。
- 遵循 [MIT License](LICENSE) 开源协议。

| 项目 | 用途 | 协议 | 官方仓库 |
| :--- | :--- | :--- | :--- |
| `sherpa-onnx` | 本地离线语音识别推理框架 | Apache-2.0 | https://github.com/k2-fsa/sherpa-onnx |
| `Silero VAD` | 内置本地语音活动检测模型 | MIT | https://github.com/snakers4/silero-vad |
| `SenseVoice` | 本地多语种语音识别模型 | 源码 MIT；模型权重遵循 [FunASR Model Open Source License](https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE) | https://github.com/FunAudioLLM/SenseVoice |
| `Paraformer` | 本地中文语音识别模型 | 工具链源码 MIT；模型权重遵循 [FunASR Model Open Source License](https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE) | https://github.com/modelscope/FunASR |

第三方模型权重的具体使用与分发条款均以各项目官方模型卡及协议文件为准。
