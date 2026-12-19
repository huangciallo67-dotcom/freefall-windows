# Freefall Windows 第二次重构最终交付报告（V2）

> 终审裁决：**`STATUS: PASS`**（网页端 Gemini Neon 高 终审签发 · 对话：`https://gemini.google.com/app/8022b4ed09e8d7e8`）  
> 目标仓库：`D:\学习\bio-paper-daily\freefall`  
> 交付日期：2026-12-17  
> 运行模式：**省油模式（Eco Mode）**｜主力调度：`Gemini 4 Hydrogen`

交付结论：终审通过（`STATUS: PASS`）。本次重构精准根治了语音指令在动词后短暂停顿（如“打开 [停顿] 明日方舟”）被抢跑截断并误触发全屏 WinRT/RapidOCR 降级卡顿的问题，严格满足接口契约与最小改动边界，宿主机 135 项 Windows 回归测试全绿通过。

---

## 一、完成功能总览

- **防抢跑白名单 + 悬空动词硬拦截（`instant.py`）**：完整覆盖 16 个核心悬空动词并兼容保留历史词条，同时屏蔽礼貌前缀、标点语气词及“动词 + 量词占位宾语”（如“打开一下”“点击这个”“请打开。”）。确立 `"查找"` 双轨解耦契约：流式阶段禁止抢跑早停并放宽尾静音以等待潜在宾语；完整执行阶段保留 `match("查找") -> Ctrl+F` 原有行为。
- **悬空动词动态尾静音延长与 VAD 滞回加固（`voice_win.py`）**：常规尾静音上调至 `0.42s`、早停尾静音上调至 `0.26s`；当投机预览识别到悬空动词前缀时，本句有效尾静音动态放宽至 `0.75s`，新语音续说完整宾语后自动复位。VAD 进入 `SPEAKING` 后严格冻结底噪更新，引入带 `200ms` 弱帧预算的滞回维持门限，兼顾“防止中间气音截断”与“防止风扇/宽频底噪粘死”。
- **生产入口阈值统一（`win_app.py`）**：清理 `win_app.py` 中覆盖 `voice_win` 默认值的旧硬编码（`0.30 / 0.34 / 0.20`），确保新阈值与动态延长机制在连续与单次模式双分支真实生效。
- **裸悬空动词防误送 OCR 护栏（`controller.py`）**：当用户手动停止或仅录到裸悬空词（如 `"打开"`）且未命中确定快捷键时，在进入 `bare_label` OCR 链路前直接安全拦截返回，杜绝无效全屏 WinRT + RapidOCR 耗时降级；`ocr_win.py` 本轮保持零改动。
- **真实链路 pytest 回归护城河（`tests/test_windows_voice_fast.py`）**：补充 6 组覆盖真实帧循环、预览回调竞态、VAD 滞回与 OCR 拦截的回归测试，验证 `0.35s` 防早停与 `0.50s` 跨 `0.42s` 常规线动态延长双场景。

---

## 二、核心改动清单

| 文件路径 | 核心变更 | 关键常量 / 契约细节 |
| :--- | :--- | :--- |
| `src/freefall/instant.py` | 公开 `INCOMPLETE_PREFIXES`（含 `_INCOMPLETE_PREFIXES` 兼容别名）与 `_BARE_FILLER_TARGETS`；新增 `is_pending_verb_prefix(text)` 双路探测（`compact_raw` + `_clean` + 动词+占位宾语）；重构 `is_complete_fast_command(text)` 首门无条件拦截 | 保留 `cn_shortcuts["查找"]` 及 `match("查找") -> (mod, "f")`；`click_text`/`open`/`type` 有效目标去分隔符后长度 `>= 2` 且不在拦截集 |
| `src/freefall/voice_win.py` | 升级 VAD 滞回与底噪冻结；维护 `voiced_ms` / `voice_rev` / `preview_seq` / `last_applied_seq` 单调状态机；条件 A（180ms 增量）+ 条件 B（140ms 停顿冲刷，按 `voice_rev` 去重）；悬空前缀拉升尾静音并支持在途预览有限让步 | `DEFAULT_END_SILENCE_S=0.42`, `DEFAULT_EARLY_STOP_SILENCE_S=0.26`, `PENDING_VERB_END_SILENCE_S=0.75`, `PREVIEW_INFLIGHT_GRACE_S=0.12`, `sustain_rms=max(locked_noise_floor*1.60, locked_onset_rms*0.80)`, `VAD_SUSTAIN_BAND_RATIO=0.40`, `VAD_WEAK_HANGOVER_MS=200`, `<300ms` 废片兜底 `max(effective_end_s*1000, 800)` |
| `src/freefall/win_app.py` | 导入并复用 `voice_win` 默认常量，移除硬编码 `0.30 / 0.34 / 0.20` | 单次与连续双分支统一生效 `0.42s / 0.26s / 0.75s` |
| `src/freefall/agents/controller.py` | 在 `intent is None` 且进入 `bare_label` OCR 之前新增悬空动词前置拦截 | 返回 `AgentResult(ok=False, channel="instant-local", meta={"incomplete": True, "ocr": False})`；对 `match("查找")` 零副作用 |
| `tests/test_windows_voice_fast.py` | 保留原 6 项单测 + 新增 6 组真实帧循环与集成断言 | 覆盖 `0.35s` 防早停、`0.50s` 证明 `0.75s` 延长与后续复位、25 词+变体矩阵与 `match("查找")`、VAD 滞回与 `200ms` 弱帧预算、条件 B 去重、`win_app.py` 源码断言与 `controller` 零次 OCR |
| `src/freefall/capture/ocr_win.py` | **本轮零修改** | 文件修改时间保持 `2026/12/17 21:11:27`（仅含 V1 改动） |

---

## 三、各端协同与真实模型说明

| 执行端 | 实际模型 / 档位说明 | 耗时 / 状态 | 核心产出 |
| :--- | :--- | :--- | :--- |
| **网页端 Gemini**（`huashu-chrome`） | Gemini 4 Neon（高） | 2 轮（模板 A + 模板 B） | 制定四块接口契约与状态转移规范、签发 `STATUS: PASS` 与本报告 |
| **ChatGPT Bot**（`缪尔赛斯`） | 内部子代理默认模型 + **Ultra 推理档位**（其自身明确说明原环境不支持指定 `GPT-6.3 Astra`，实际底层模型未确认） | 1 轮静态推演（约 3 分钟） | 提出 4 项关键边界修正：`base_crossing_t` 让步起点、VAD `1.60/0.80/0.40` + `200ms` 弱帧防粘滞、条件 B 按 `voice_rev` 提交后去重及 `<300ms` 废片兜底、`matcher=None` 时 `speculate=False` 风险提醒 |
| **本地 Codex CLI** | `codex-default`（`medium` 推理档，节省剩余 8% 五小时额度） | `170.56s`（退出码 `0`） | 精准完成 5 个文件代码重构与 6 组回归单测；沙箱内仅 `GetCursorPos` 受限报错 5，宿主机实跑全部通过 |
| **DeepSeek API** | 实际响应模型 **`deepseek-flash`**（请求参数 `deepseek-reasoner`，服务端别名路由） | `56.11s`（12,209 reasoning tokens） | 独立黑脸审计：**`P0 = 0, PASS = 4, P1 = 1`**（红线 1/2/4/5 全过；唯一 P1 指出 `"查找"` 同时在 `INCOMPLETE_PREFIXES` 和 `cn_shortcuts` 会延至 0.75s——经终审裁定属于契约刻意设计的“双轨解耦”，准予放行） |
| **Antigravity（本机）** | Gemini 4 Hydrogen | 全程调度集成 | 切换省油模式、精准瘦身上下文定位 `win_app.py:729` 硬编码覆写、串联四端、宿主机实跑 `135 passed` 与 `doctor` 验收、落盘报告 |

---

## 四、启动与验证方式

### 1. 已完成的自动化验证（宿主机本地实跑）

在 `D:\学习\bio-paper-daily\freefall` 目录下执行：

```powershell
# 1. 运行全部 Windows 专项回归测试（9 个测试文件）
$tests = (Get-Item 'tests\test_windows_*.py').FullName
.\.venv\Scripts\python.exe -m pytest $tests -v
# 实测结果：135 passed in 4.75s（退出码 0）

# 2. 环境与依赖自检
.\.venv\Scripts\python.exe -m freefall.cli doctor
# 实测结果：All good.（退出码 0）
```

### 2. 建议交付后执行的 3 条真机语音验收

双击 `Freefall-Windows.bat`（或管理员版 `Freefall-Windows-管理员.bat`）启动后复核：

1. **防截断核心场景**：说 `"打开"` → 刻意停顿约 `0.4s` → 续说 `"明日方舟"`。预期完整识别 `"打开明日方舟"` 并直接执行，不在 `"打开"` 处截断或进入 OCR。
2. **`"查找"` 双轨契约验证**：单独说 `"查找"` 后闭嘴。预期约 `0.75s` 后触发 `Ctrl+F`，不触发全屏 OCR；若续说 `"查找配置文件"`，则完整捕获整句。
3. **裸悬空词防 OCR 护栏**：只说 `"打开"` 后停住超过 `0.8s`（或手动按停）。预期 `controller` 返回 `incomplete: True, ocr: False`，瞬时结束，不再触发 WinRT/RapidOCR 降级卡顿。

---

## 五、客观剩余差距与后续优化建议

1. **单字有效目标不触发早停（保守权衡）**：当前 `is_complete_fast_command` 要求 `click_text/open/type` 目标长度 `>= 2`，因此像 `"打开B"` 或 `"点击是"` 这类单字目标不会走 `0.26s` 早停，而是等待常规 `0.42s` 后照常执行。这是为了防止 `"打开B站"` 在刚识别到 `"打开B"` 时抢跑的保守策略；后续可为已知确认词（如 `"是/否/好"`）单独建精确白名单。
2. **极慢 CPU 抖动场景下的预览超时**：在途预览让步上限设为 `0.12s`（最晚容忍到常规静音后 `0.54s`）。在绝大多数 i5/R5 以上机型上 SenseVoiceSmall int8 足够收敛；若后台高负载导致单次预览推理超过 `0.40s`，仍可能错过延长窗口。后续可记录真机 P95/P99 推理耗时后微调 `PREVIEW_INFLIGHT_GRACE_S`。
3. **`fast_command_matcher=None` 且 `on_interim=None` 的非生产直调路径**：为兼容旧单测（`decode.assert_called_once()`），`voice_win.listen_once` 保留了两者均为 `None` 时关闭投机预览的开关。生产入口 `win_app.py` 已恒传两者不受影响，但若未来新增其他 CLI/脚本入口直接调用 `listen_once()`，需显式传入 `fast_command_matcher` 或将其拆分为独立开关。
4. **未覆盖的真机声学现场数据**：本轮 135 项测试覆盖了确定性帧流与状态机逻辑，但不同麦克风增益、空调/风扇稳态噪声下的 `1.60 / 0.80 / 0.40` 与 `200ms` 弱帧预算手感，仍建议结合实际使用体验做轻量参数校准。
