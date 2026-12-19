# Freefall Windows Edition「极速响应与语音识别增强」最终交付报告

> 终审裁决：**`STATUS: PASS`**（网页端 Gemini Neon 高 终审签发）  
> 目标仓库：`D:\学习\bio-paper-daily\freefall`  
> 交付日期：2026-12-17

---

## 一、四端协同分工明细

| 执行端 | 模型 / 版本 | 承担角色 | 核心产出 |
| :--- | :--- | :--- | :--- |
| **网页端 Gemini**（`huashu-chrome`） | Gemini 4 Neon（高） | 总架构师 + 终审交付官 | 制定 `INTERFACE_CONTRACT` 与三端任务书、设定 5 项 Blocker 红线、签发最终 `STATUS: PASS` |
| **本地 Codex CLI** | `codex-cli 0.178.0-alpha.5`（ChatGPT 登录） | 核心引擎主力编码 + 单测 | 重构 `voice_win.py` / `instant.py` / `ocr_win.py` / `backends.py` / `controller.py`，编写 3 套新单测（共 2 轮，耗时 `300s + 219s`） |
| **DeepSeek API** | `deepseek-reasoner`（41,610 推理 Token） | 独立异构黑脸质检员 | 逐行并发/安全审计，精准检出 8 项 P0 阻断缺陷与 8 项 P1 优化建议（耗时 `199.2s`） |
| **Antigravity（本机）** | Gemini 4 Neon（Extra High） | 总控集成 + 基准实测 + P0 自愈 + 胶囊 UI | 发现 RapidOCR `8.67s` vs WinRT `244ms` 瓶颈、改造 `win_app.py` 实时预览与 16ms 队列、闭环修复全部 8 项 P0 + 4 项 P1 并跑通 329 项全量回归 |

---

## 二、核心代码改动清单（6 源码文件 + 3 新增测试文件）

| 模块路径 | 核心改动摘要 |
| :--- | :--- |
| `src/freefall/voice_win.py` | 新增 `WarmMicStream` 常驻热麦（20ms 分块、300ms 预滚动、无锁 CPython `deque` 音频回调 + `threading.Event` 唤醒、滚动 20th-percentile + EMA 底噪且防空 `levels` 崩溃、`flush(mute_ms=...)` 回声静音门、`_begin_utterance(replay_pre_roll=...)`、`atexit` 释放）；新增 300–3400Hz 频谱人声比 + 60ms/3 帧起音确认 VAD；SenseVoice 升级为 12 线程（`get_default_asr_threads()`）+ `_infer_lock` 串行推理 + 80ms 尾静音裁剪 + `<80ms` 短路；支持单槽异步投机预览（`on_interim`）与 200ms 短口令早停（`VoiceMetrics`）。 |
| `src/freefall/instant.py` | 新增纯函数 `is_complete_fast_command(text)`，对完整确定指令放行早停，严格拦截半截动词前缀与裸点击词（`点击/双击/右键/打开/输入/搜索` 等），防止长句被提前截断。 |
| `src/freefall/capture/ocr_win.py` | **WinRT OCR 提权为 Tier 1**（PowerShell 改用 `File.ReadAllBytes -> MemoryStream` 彻底消除 BMP 文件句柄锁，后台优先预热 `_WORKER`，按 `max(w, h) <= 1600` 缩放并精确逆映射坐标）；RapidOCR 退居 Tier 2/3 并调优 `rec_batch_num=6` + 12 线程；新增 `OCRFrameCache`（160×90 RGB `blake2b` 哈希、TTL 2.5s、LRU 8、`RLock` 保护）与 `clear_ocr_cache()`；统一 `stitch_wide_kerning_lines`（保守间距阈值 `max(1.6*char_w, 1.3*h)` 防相邻按钮误拼）与 `match_ocr_boxes`（`sub_spans` 精确子词中心 + `pypinyin` 精确/平翘舌/前后鼻音模糊匹配）。 |
| `src/freefall/capture/backends.py` | `MSSBackend` 通过 `threading.local()` 复用 `mss.MSS` 句柄（附带工厂身份校验隔离测试 monkeypatch，提供 `close_current_thread_handle()` 清理与 `grab_region` ROI 截屏）。 |
| `src/freefall/agents/controller.py` | 新增 `_interruptible_sleep` / `_async_interruptible_sleep`（`<=20ms` 切片）；快点击延迟压至 `15 / 18 / 15ms`（支持环境变量覆盖）、多步连发步间 `120ms`、轮询 `120ms`；慢 OCR 期间以 15ms 切片竞争 `ks_ocr.stopped` 急停；`mouse_down` 纳入 `try/finally` 保证 `mouse_up` 必释；点击/打开/按键/滚动后立即 `clear_ocr_cache()`，轮询重试 `bypass_cache=True`；100% 保留 UIPI 管理员检测与 `CREATE_NO_WINDOW`。 |
| `src/freefall/win_app.py` | `ui_queue` 轮询从 `80ms` 降至 `16ms` 并批量消费（单 tick 最多 20 条，合并重复音量/中间转写帧，状态未变跳过重绘）；接管 `WarmMicStream` 预热与退出清理；连续听令空窗从 `350ms` 降至 `90ms` + `flush_warm_mic(mute_ms=80)` + `replay_pre_roll=False`；胶囊新增实时斜体流式预览与紧凑毫秒分解徽章（如 `⚡ 268ms (ASR 36 · OCR 212·WinRT · Early)`）。 |
| `tests/test_windows_voice_fast.py`<br>`tests/test_windows_ocr_fast.py`<br>`tests/test_windows_controller_fast.py` | 新增 3 套共 18 项离线可跑单测，覆盖热麦预滚动与回声门、空 `levels` 边界、键盘脉冲/低频风扇过滤、投机早停 vs 半截前缀、WinRT 优先与 RapidOCR `rb=6` 回退、宽字距拼接/不误拼相邻按钮/子词定位、拼音容错、帧缓存 TTL、急停 `<30ms` 与慢 OCR 中途急停零点击、ROI+DPI 坐标精度、UIPI 与 `CREATE_NO_WINDOW` 回归、UI 徽章格式化。 |

---

## 三、本机实测性能对比（Windows 11 · 32 逻辑核 · 2560×1600 屏）

| 关键性能指标 | 优化前基线 | 优化后实测 | 提升幅度 |
| :--- | :--- | :--- | :--- |
| **麦克风冷启动 + 校准延迟** | `~250–400 ms`（冷开 WASAPI + `150ms` 校准） | **`0.17 ms`**（`WarmMicStream` 真麦热启） | **消除冷启动阻塞** |
| **SenseVoice 1s 语音推理** | `46.8 ms`（8 线程） | **`32.2 ms`**（12 线程） | **-31%** |
| **2560×1600 截屏（`mss`）** | `96.7 ms` | **`46.8 ms`**（线程句柄复用） | **-52%** |
| **2560×1600 首次整屏找字** | `4,979–8,673 ms`（旧 RapidOCR `rb=16`） | **`292.2 ms`**（WinRT Tier 1） | **快 17–29 倍** |
| **同屏二次找字（缓存命中）** | `4,979–8,673 ms` | **`16.32 ms`**（`OCRFrameCache`） | **快 300–530 倍** |
| **单次点击内置等待** | `160 ms`（60+45+55） | **`48 ms`**（15+18+15，环境变量可调） | **-70%** |
| **UI 队列轮询延迟** | `80 ms` | **`16 ms`**（批量合并重绘） | **-80%** |
| **连续听令两句间聋窗** | `~700 ms`（350ms+冷开+校准） | **`~90 ms`**（含 80ms 回声门） | **-87%** |

---

## 四、DeepSeek 异构审查（8 P0 + 4 关键 P1）闭环记录

1. **P0-1（PortAudio 回调 Condition 锁）**：改为 CPython 原子无锁 `deque.append()` + `threading.Event.set()`，彻底移除回调线程互斥锁竞争。
2. **P0-2（`get_noise_floor` 首帧空 `levels` 崩溃）**：增加 `if not levels: continue` 保护并新增专门回归单测。
3. **P0-3（多步链步间休眠忽略急停返回值）**：捕获 `_async_interruptible_sleep` 返回值，急停时立刻终止后续步骤并返回中止结果。
4. **P0-4（`mouse_down` 在 `try` 外）**：改为 `pressed` 状态标志并将 `mouse_down` 纳入 `try/finally`，确保任何异常或急停都无条件触发 `mouse_up`。
5. **P0-5（同步 OCR 期间无法急停）**：在 `controller.py` 中用 15ms 循环竞争 `ocr_task` 与 `ks_ocr.stopped`，实测单测中慢 OCR 被急停打断 `<80ms` 且零点击。
6. **P0-6（宽字距拼接阈值过宽）**：收紧为 `max(1.6 * char_width, 1.3 * height)` 并加零高保护，确保不把相邻独立按钮误拼。
7. **P0-7（帧哈希粒度 & 非点击动作清缓存）**：升级为 `160×90 RGB blake2b` 哈希；在点击、打开、按键、滚动后均调用 `clear_ocr_cache()`，重试轮询启用 `bypass_cache=True`。
8. **P0-8（90ms 连续听令自激回声）**：新增 `flush(mute_ms=80)` 声学静音门 + 连续模式 `replay_pre_roll=False` 原子清旧帧。
9. **同步修复的 P1 项**：`is_complete_fast_command` 拦截裸点击动词（P1-5）；WinRT 按 `max(w, h)` 限幅防竖长图漏缩放（P1-6）；临时 BMP 清理吞并 `OSError`（P1-7）；`MSSBackend` 校验工厂身份隔离 monkeypatch（P1-8）。

---

## 五、全量回归验证与启动方式

### 已验证通过的回归测试
- **Windows 全量 CI 套件**（9 个 `tests/test_windows_*.py` + 18 个跨平台核心测试文件）：**`329 passed, 0 failed, 0 warnings`**（21s，在最终修复后执行）。

### 启动与体验命令
```powershell
cd D:\学习\bio-paper-daily\freefall

# 普通模式启动悬浮胶囊
.\Freefall-Windows.bat

# 控制管理员权限游戏/启动器（推荐）
.\Freefall-Windows-管理员.bat

# 或命令行启动并自定义调参（可选）
# $env:FREEFALL_ASR_THREADS = "12"
# $env:FREEFALL_CLICK_HOLD_MS = "18"
.\.venv\Scripts\python.exe -m freefall.win_app
```

---

## 六、客观剩余差距与下一阶段演进方向（对标 OpenAI 原生实时语音）

1. **端到端语义断句 vs 离线静音判停下界**：SenseVoiceSmall 本质上是离线非流式模型，哪怕已有 `32ms` 推理 + 投机预览 + `200ms` 快车道早停，自由长句仍需 `~300ms` 尾静音判停；OpenAI Realtime 具备端到端 Semantic VAD 与全双工打断（Barge-in）。下一步若要进一步逼近原生体验，可探索 `sherpa-onnx` **流式模型（Streaming Zipformer / Paraformer）** 实现真正边说边出字。
2. **WinRT OCR 进程通信开销**：当前经常驻 PowerShell `_WORKER` + BMP 编码已压至 `~292ms`；后续若迁移至 Python 原生 `winrt-Windows.Media.Ocr` 零拷贝 `SoftwareBitmap`，有望进一步把首次整屏找字压至 **`100–160ms`**。
3. **重度噪声与外放回声场景**：当前频带能量比 VAD 胜在零依赖极低延迟，但在高频机械键盘连击或扬声器外放对话场景下仍弱于神经 VAD；后续可在非回调消费线程接入 `sherpa-onnx` 内置的 **Silero VAD ONNX**（`~1ms/帧`）。
