# Freefall Windows 第三次体验重构（V3）最终交付报告

> 终审裁决：**`STATUS: PASS`**（网页端 Gemini Neon 高 终审签发 · 对话：`https://gemini.google.com/app/996578e037a40ea2`）  
> 目标仓库：`D:\学习\bio-paper-daily\freefall`  
> 交付日期：2026-12-17  
> 运行模式：**省油模式（Eco Mode）**｜外脑状态：已静默（默认未启用）

---

## 一、完成功能与架构落地

本次重构围绕三大高频实测痛点，在不引入重型 UIA 全树遍历与任何新增第三方依赖的前提下，统一确立了 **盘符直达 → 本地快捷方式索引与别名匹配 → 屏幕 OCR 智能双击** 的低延迟路由优先级：

1. **盘符直达与桌面/资源管理器智能双击**
   - `instant.py` 新增 `extract_drive_letter()`，在 `_CN_OPEN` / `进入` 后缀剥离前优先识别中英文盘符及 `新加卷`/`本地磁盘`/`系统盘` 等前缀，生成 `Intent("open_drive", text=drive)`；确认盘符存在后直接 `os.startfile(f"{drive}:\\")`，跳过 OCR（盘符不存在时明确报错且不回退 OCR）。
   - `_win32.py` 新增 `ClickDecision`、`get_double_click_interval_ms()` 与 `decide_click_count_at(x, y, ...)`：确保 `ensure_dpi_aware()` 物理坐标一致，精准区分桌面图标区（`Progman`/`WorkerW` + `SysListView32`/`SHELLDLL_DefView`）与资源管理器列表区（`CabinetWClass`/`ExploreWClass` + `DirectUIHWND`/`SysListView32`），显式排除左侧导航树（`SysTreeView32`/`NamespaceTreeControl`）、顶部控件类（含 Win11 XAML Island 类）及 `root_top + 110 * dpi_scale` 顶部禁区。
   - 保持 `点击/点/选中 X` 恒单击、`双击 X` 恒双击；通过 `OSEvent.reposition=False` 锁死双击坐标防漂移，两击间隔按 `GetDoubleClickTime()` 钳制在 `40~60ms` 安全区间（系统阈值 `< 150ms` 时自动降为 `25~60ms`）。

2. **本地快捷方式索引、别名配置与 `< 5ms` 拼音/模糊纠偏**
   - 新建 `src/freefall/app_index.py`，启动时经 `win_app.py` 后台调用 `warm_up_app_index_async()` 异步预热；扫描用户桌面（兼容注册表 `User Shell Folders\Desktop` OneDrive 重定向与 `~/Desktop`）、公共桌面及用户/公共开始菜单 Programs 下的 `.lnk`/`.url`，自动跳过 `uninstall`/`卸载` 项并具备 `os.walk(..., onerror=...)` 单目录容错能力。
   - 自动原子生成（`.tmp` + `os.replace`）并支持 `mtime_ns` 热重载 `config/app_aliases.json`（内置 `Limbus Company` 与 `明日方舟` 示例）。
   - 刷新期预计算归一化串与 `pypinyin` 无声调拼音，查询期按 `canonical_name` 聚合最高分后执行 `score >= 0.72`、`margin >= 0.06` 及短词/长度比防误开护栏；无本地快捷方式但别名高置信命中时，提供 `ocr_candidates` 供 OCR 兜底。
   - **ASR 热词检查**：已核实 `sherpa_onnx.OfflineRecognizer.from_sense_voice` 无 `hotwords_file` 参数，按方案跳过并由后处理纠偏承接。

3. **系统级窗口控制快指令与前台安全护栏**
   - `instant.py` 新增 `_WINDOW_ACTIONS` 接管 `close_window`、`close_tab`、`minimize`、`maximize`，移除 `cn_shortcuts` 中旧版 `Win+Up/Down` 及重复 `close_tab` 映射；保留 `"退出": ("escape",)` 与 `INCOMPLETE_PREFIXES` 悬空拦截的双轨解耦，裸词 `"关闭"`/`"关掉"`/`"退出"` 均不误触发早停。
   - `agents/controller.py` 补齐 `_SCREEN_PATTERNS`（含 `关闭|关掉|退出当前窗口|最小化|最大化|缩小窗口|放大窗口|进入|选中`）并在 `classify_target` 中以 `instant.match` 双重兜底，根治 `"关闭这个窗口"` 误路由至 DeepSeek 的问题。
   - `_win32.py` 实现 `inspect_foreground_window()` 与 `execute_window_action()`：双查 `hwnd` 与 `GA_ROOT` 类名及 PID，100% 拦截 `hwnd == 0`、`Progman`/`WorkerW`/`Shell_TrayWnd`/`Shell_SecondaryTrayWnd` 及 `freefall` 自身进程窗口；`ShowWindow` 前清空 `LastError` 并检查 `ERROR_ACCESS_DENIED (5)`（不把返回值 `0` 当失败），UIPI 权限不足时返回明确提示而非静默吞错。

---

## 二、改动文件与依赖核验

| 类型 | 文件路径 | 核心变更说明 |
| :--- | :--- | :--- |
| 新增模块 | `src/freefall/app_index.py` | 本地快捷方式索引、原子配置生成、预计算拼音/模糊评分、`os.walk` 单目录容错与热重载 |
| 自动生成配置 | `config/app_aliases.json` | 默认包含 `Limbus Company` 与 `明日方舟` 两组中文/错听词别名映射 |
| 核心改造 | `src/freefall/_win32.py` | 智能双击判定、`GetDoubleClickTime()` 安全间隔、前台安全护栏、`ShowWindow`/热键执行与 UIPI 提示 |
| 核心改造 | `src/freefall/instant.py` | `Intent.smart_double`（默认 `False` 保兼容）、`extract_drive_letter`、`_WINDOW_ACTIONS`、`kind="open"` 兼容断言保留、`"退出" -> Escape` 双轨解耦 |
| 核心改造 | `src/freefall/agents/controller.py` | `_SCREEN_PATTERNS` 补全、盘符→索引→OCR 智能双击统一路由、窗口动作分支、`mouse_down` `pressed` 守卫与 `mouse_up` 异常隔离 |
| 交互与底层 | `src/freefall/act/events.py`、`src/freefall/act/windows.py` | 新增 `OSEvent.reposition=False`，双击两击原地无漂移 |
| 环境与预热 | `src/freefall/capture/displays.py`、`src/freefall/win_app.py` | `GetCursorPos` 错误 5 回退 `displays[0]`；后台启动 `warm_up_app_index_async()` |
| 新增单测 | `tests/test_v3_drive_and_smart_double.py` | 33 项盘符直达、智能双击与双击间隔单测 |
| 新增单测 | `tests/test_v3_app_index.py` | 13 项自动配置、模糊/拼音纠偏、防误开与延迟单测 |
| 新增单测 | `tests/test_v3_window_control.py` | 18 项窗口口令、悬空拦截、路由与安全护栏/UIPI 单测 |
| 零改动确认 | `src/freefall/capture/ocr_win.py`、`src/freefall/voice_win.py` | 本轮零修改，保留既有 V1/V2 改动与原有测试兼容 |

- **依赖状态**：零新增第三方依赖，复用标准库 `difflib` 与已安装 `pypinyin`（未引入 `rapidfuzz` 或重型 UIA）。

---

## 三、各端协同与审校闭环明细

| 执行端 | 实际模型 / 档位 | 耗时 / 规模 | 职责与交付成果 |
| :--- | :--- | :--- | :--- |
| **网页端 Gemini**（`huashu-chrome`） | Gemini 4 Neon（高） | 2 轮（对话 `996578e037a40ea2`） | 输出 `INTERFACE_CONTRACT` 与三端任务书；复核后签发 **`STATUS: PASS`** |
| **本地 Codex CLI** | `codex-default`（`medium` 档） | `396.42s`（退出码 `0`） | 完成 `app_index.py`、四大核心改造与 3 套共 64 项新单测，保留 `test_windows_tri_agent.py:34-37` 断言不变 |
| **DeepSeek API** | 实际返回 **`deepseek-flash`**（请求 `deepseek-reasoner`） | `64.98s`（14,044 reasoning tokens） | 独立黑脸审查；核实裸词「关闭/关掉」及 `PROTECTED_SHELL_CLASSES` 已合规，另检出 4 项高价值 P1 |
| **Antigravity（本机）** | Gemini 4 Hydrogen | 全程调度 + P1 自愈 | 精简上下文发现 `classify_target` 漏路由与 `test_windows_tri_agent.py` 兼容断言；完成 4 项 P1 修复（`pressed` 守卫、`os.walk` 容错、原子写 JSON、恢复 `"退出" -> Escape`）；实跑全量回归、148 快捷方式性能基准与 `doctor` 并落盘报告 |

> 低风险观察项备忘：`_pid_elevated(pid, self_elevated)` 在成功分支返回 `bool(elev.value)`，因外层 `_check_pid_uipi_blocked` 已短路 `not is_process_elevated()` 且 `inspect_window_at` 已校验 `and not info["self_elevated"]`，运行期无误阻断，后续迭代可顺手收敛函数命名与参数语义。

---

## 四、测试与性能实测数据（全部为最终修复后宿主机实跑）

- **全量回归与新增单测**：`pytest tests/test_v3_*.py tests/test_windows_*.py -v` → **`199 passed in 5.04s`**（退出码 `0`）。
- **双轨解耦校验**：`instant.match('退出') == Intent('press', keys=('escape',))` 且 `is_complete_fast_command('退出'/'关闭'/'关掉') == False`。
- **健康自检**：`python -m freefall.cli doctor` → **`All good.`**（退出码 `0`）。
- **本机真实索引延迟与纠偏实测**（**148 个快捷方式**，100 次 `resolve()`）：
  - 平均单次耗时：**`1.111ms`**（目标 `< 5ms`）
  - `Lemon Bus Company` → `C:\Users\asus\Desktop\Limbus Company.url`（`0.99`, `exact_alias`）
  - `边语巴士` → `C:\Users\asus\Desktop\Limbus Company.url`（`0.962`, `fuzzy_pinyin`）
  - `监狱巴士` → `C:\Users\asus\Desktop\Limbus Company.url`（`0.892`, `fuzzy_pinyin`）
  - `每日放舟` → `C:\Users\Public\Desktop\明日方舟.lnk`（`0.99`, `exact_alias`）
  - `不存在的程序` → `None`（防误开通过）

---

## 五、待真机实测清单（上线前人工抽检）

建议启动 `Freefall-Windows.bat`（或管理员版 `Freefall-Windows-管理员.bat`）后抽检以下 5 组口令：

1. **盘符直达**：说 `"打开新加卷D"`、`"打开C盘"` → 确认秒开对应根目录且不触发屏幕 OCR。
2. **智能双击边界**：桌面说 `"打开某某文件夹"` → 双击直接打开；资源管理器内说 `"打开某子文件夹"`（文件区双击打开）vs `"点击 某文件夹"`（仅单击选中）vs 左侧导航树项（单击，不误双击）；浏览器内说 `"打开设置"` / `"进入某某"` → 保持单击。
3. **英文游戏与 ASR 纠偏**：自然口语说 `"打开边狱巴士"`、`"打开 Limbus Company"`、`"打开明日方舟"` → 均直接拉起对应 `.url` / `.lnk`。
4. **窗口控制与安全护栏**：聚焦记事本/浏览器说 `"最小化窗口"` → `"最大化窗口"` → `"关闭标签页"` → `"关闭这个窗口"`；点桌面空白或任务栏后说 `"关闭这个窗口"` → 确认被护栏拦截并提示，不弹出关机弹窗、不误关 Freefall。
5. **UIPI 提权提示**：聚焦管理员窗口，在非提权状态下说 `"最小化窗口"` / `"关闭这个窗口"` → 确认日志与提示明确反馈权限受限而非静默无响应。
