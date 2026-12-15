"""Freefall Windows — Skydive-style Floating Voice Capsule & Tri-Agent Hub.

Starts as a sleek, always-on-top compact floating capsule at the bottom-center of
your Windows desktop (never blocks your screen!):
- Press global hotkey F8 anywhere -> pops focus + opens Windows native Win+H voice dictation
- Pause 1.5s after speaking -> auto-dispatches immediately!
- Chinese/English instant commands ("打开明日方舟", "打开微信", "往下滚", "回到桌面") run in <50ms locally!
- Complex visual tasks stream live to local Codex vision (`chatgpt:`) with Win32 SendInput + Esc x2 killswitch
- Switch cleanly between Screen Control, Codex Coding, Antigravity (反重力), DeepSeek, or Auto routing
- Click `📋 展开` only when you want the full log & settings drawer.
"""
from __future__ import annotations

import collections
import ctypes
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from ._win32 import ensure_dpi_aware, is_process_elevated, relaunch_as_admin
from .agents.controller import (
    AgentResult,
    TriAgentController,
    classify_target,
    set_windows_clipboard,
)
from .config import load_config
from .safety.killswitch import KillSwitch
from .voice_win import (
    VoiceResult,
    beep_cue,
    get_voice_engine,
    is_filler_noise,
    is_stop_voice_command,
    warm_up_voice,
)

BG = "#0e1622"
PANEL = "#152233"
CARD = "#1b2b40"
BORDER = "#2e4665"
FG = "#eef4fb"
MUTED = "#90a7c2"
ACCENT = "#f2c66d"
ACCENT_DARK = "#2c1d07"
OK = "#4cd495"
WARN = "#f4b95a"
ERR = "#f16f7a"
BTN_BG = "#21344d"
BTN_ACTIVE = "#2f4a6d"

TARGET_OPTIONS = [
    ("screen", "⚡ 语音控屏(Codex)"),
    ("auto", "✨ 智能路由"),
    ("codex", "💻 Codex写代码"),
    ("antigravity", "🚀 反重力"),
    ("deepseek", "🧠 DeepSeek"),
]


class _GlobalHotkeyListener:
    """Registers Win32 global hotkey F8 (works from any app on Windows)."""

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    VK_F8 = 0x77
    HOTKEY_ID = 0xFF08

    def __init__(self, on_trigger) -> None:
        self.on_trigger = on_trigger
        self._tid: int | None = None
        self._thread: threading.Thread | None = None
        self.active = False

    def start(self) -> None:
        if sys.platform != "win32":
            return
        ready = threading.Event()

        def _loop() -> None:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._tid = int(kernel32.GetCurrentThreadId())
            # Register F8 (no modifiers) as instant push-to-talk trigger
            ok = bool(user32.RegisterHotKey(None, self.HOTKEY_ID, 0x4000, self.VK_F8))  # MOD_NOREPEAT
            self.active = ok
            ready.set()
            if not ok:
                return
            msg = wintypes.MSG()
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                        try:
                            self.on_trigger()
                        except Exception:
                            pass
            finally:
                user32.UnregisterHotKey(None, self.HOTKEY_ID)

        self._thread = threading.Thread(target=_loop, name="freefall-hotkey-f8", daemon=True)
        self._thread.start()
        ready.wait(1.0)

    def stop(self) -> None:
        if self._tid and sys.platform == "win32":
            try:
                ctypes.WinDLL("user32").PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
            except Exception:
                pass
            self._tid = None


class FreefallWindowsApp:
    CAPSULE_W = 1040
    CAPSULE_H = 166
    EXPANDED_W = 1040
    EXPANDED_H = 600

    def __init__(self, workspace: str | None = None, *, enable_hotkey: bool = True) -> None:
        ensure_dpi_aware()
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext

        self.tk = tk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.scrolledtext = scrolledtext
        self.is_admin = is_process_elevated()

        self.cfg = load_config()
        clean_ws = (workspace or os.getcwd()).strip().strip('"').strip("'")
        self.workspace = str(Path(clean_ws).resolve())
        self.controller = TriAgentController(self.cfg, workspace=self.workspace)

        self.ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.running = False
        self.killswitch: KillSwitch | None = None
        self.expanded = False
        self.topmost = True

        self.root = tk.Tk()
        self.root.title("Freefall Windows [管理员] · 按 F8 语音控屏" if self.is_admin else "Freefall Windows · 按 F8 语音控屏")
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", True)
        self.root.resizable(True, True)

        # Adapt capsule width cleanly to high-DPI displays (e.g. 2560x1600) so all controls stay visible
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        self.capsule_w = min(max(self.CAPSULE_W, int(sw * 0.48)), sw - 60)
        self.capsule_h = max(self.CAPSULE_H, int(sh * 0.115))
        self.expanded_w = min(max(self.EXPANDED_W, int(sw * 0.48)), sw - 60)
        self.expanded_h = min(max(self.EXPANDED_H, int(sh * 0.42)), sh - 120)
        x = max(20, (sw - self.capsule_w) // 2)
        y = max(40, sh - self.capsule_h - 86)
        self.root.geometry(f"{self.capsule_w}x{self.capsule_h}+{x}+{y}")
        self.root.minsize(720, 148)

        # Default to Live desktop control so "打开明日方舟" works on the first voice command!
        self.target_var = tk.StringVar(value="screen")
        self.screen_live_var = tk.BooleanVar(value=True)
        self.voice_autosend_var = tk.BooleanVar(value=True)
        self.continuous_voice_var = tk.BooleanVar(value=False)
        self.codex_sandbox_var = tk.StringVar(value="read-only")
        self.codex_cwd_var = tk.StringVar(value=self.workspace)
        self.ds_model_var = tk.StringVar(value="deepseek-chat")
        self.agy_autosend_var = tk.BooleanVar(value=False)

        self._voice_listening = False
        self._voice_last_level_t = 0.0
        self._continuous_rearm_id: str | None = None
        self.task_queue: collections.deque[tuple[str, str]] = collections.deque()
        self.voice_engine = get_voice_engine()

        self._build_ui()
        self._select_target("screen")
        self._refresh_status_async()
        # Pre-warm local Windows zh-CN OCR + SenseVoice ASR workers in background for instant response
        from .capture.ocr_win import warm_up_ocr

        threading.Thread(target=warm_up_ocr, name="freefall-ocr-warmup", daemon=True).start()

        def _warm_voice() -> None:
            ok = warm_up_voice()
            self.ui_queue.put(("voice_ready", (ok, self.voice_engine.backend_name())))

        threading.Thread(target=_warm_voice, name="freefall-voice-warmup", daemon=True).start()

        self.hotkey = _GlobalHotkeyListener(lambda: self.ui_queue.put(("hotkey_voice", None)))
        if enable_hotkey:
            self.hotkey.start()
            if not self.hotkey.active:
                self.toast_label.configure(
                    text="⚠ F8 热键被旧窗口占用：请先关掉旧 Freefall 窗口，或点左侧【🎤 F8 开说】",
                    fg=WARN,
                )
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(80, self._poll_queue)

    def _build_ui(self) -> None:
        tk = self.tk

        # ---- Top Slim Capsule Header ----
        top = tk.Frame(self.root, bg=PANEL, padx=10, pady=6, highlightbackground=BORDER, highlightthickness=1)
        top.pack(fill="x")

        tk.Label(top, text="✦ Freefall", bg=PANEL, fg=ACCENT, font=("Microsoft YaHei UI", 10, "bold")).pack(
            side="left", padx=(0, 8)
        )

        self.target_buttons: dict[str, Any] = {}
        for key, label in TARGET_OPTIONS:
            btn = tk.Button(
                top,
                text=label,
                command=lambda k=key: self._select_target(k),
                bg=BTN_BG,
                fg=FG,
                activebackground=BTN_ACTIVE,
                activeforeground=FG,
                relief="flat",
                padx=7,
                pady=2,
                font=("Microsoft YaHei UI", 8, "bold"),
                cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 4))
            self.target_buttons[key] = btn

        # Right mini controls
        self.stop_btn = tk.Button(
            top,
            text="🛑 急停",
            command=self._emergency_stop,
            bg="#4a1d26",
            fg="#ffd6da",
            activebackground="#6c2937",
            activeforeground="#ffffff",
            relief="flat",
            padx=7,
            pady=2,
            font=("Microsoft YaHei UI", 8, "bold"),
            cursor="hand2",
        )
        self.stop_btn.pack(side="right")

        self.expand_btn = tk.Button(
            top,
            text="📋 展开",
            command=self._toggle_expand,
            bg=BTN_BG,
            fg=FG,
            activebackground=BTN_ACTIVE,
            activeforeground=FG,
            relief="flat",
            padx=7,
            pady=2,
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
        )
        self.expand_btn.pack(side="right", padx=(0, 4))

        self.pin_btn = tk.Button(
            top,
            text="📌",
            command=self._toggle_topmost,
            bg=BTN_ACTIVE,
            fg=ACCENT,
            activebackground=BTN_ACTIVE,
            activeforeground=ACCENT,
            relief="flat",
            padx=5,
            pady=2,
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
        )
        self.pin_btn.pack(side="right", padx=(0, 4))

        if self.is_admin:
            tk.Label(
                top,
                text="🛡️ 管理员",
                bg="#193b2f",
                fg=OK,
                padx=7,
                pady=2,
                font=("Microsoft YaHei UI", 8, "bold"),
            ).pack(side="right", padx=(0, 4))
        else:
            self.admin_btn = tk.Button(
                top,
                text="🛡️ 管理员重启",
                command=self._restart_as_admin,
                bg="#4a3418",
                fg=ACCENT,
                activebackground="#664821",
                activeforeground="#ffffff",
                relief="flat",
                padx=7,
                pady=2,
                font=("Microsoft YaHei UI", 8, "bold"),
                cursor="hand2",
            )
            self.admin_btn.pack(side="right", padx=(0, 4))

        # ---- Single-line Skydive Command Bar ----
        bar = tk.Frame(self.root, bg=BG, padx=10, pady=8)
        bar.pack(fill="x")

        self.mic_btn = tk.Button(
            bar,
            text="🎤 F8 开说",
            command=self._voice_input,
            bg="#1d4438",
            fg=OK,
            activebackground="#265949",
            activeforeground="#ffffff",
            relief="flat",
            padx=11,
            pady=7,
            font=("Microsoft YaHei UI", 9, "bold"),
            cursor="hand2",
        )
        self.mic_btn.pack(side="left", padx=(0, 8))

        self.prompt_entry = tk.Entry(
            bar,
            bg=CARD,
            fg=FG,
            insertbackground=ACCENT,
            relief="flat",
            font=("Microsoft YaHei UI", 11),
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        self.prompt_entry.pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        self.prompt_entry.bind("<Return>", lambda _e: self._submit())

        self.send_btn = tk.Button(
            bar,
            text="▶ 执行",
            command=self._submit,
            bg=ACCENT,
            fg=ACCENT_DARK,
            activebackground="#ffe09e",
            activeforeground=ACCENT_DARK,
            relief="flat",
            padx=14,
            pady=7,
            font=("Microsoft YaHei UI", 9, "bold"),
            cursor="hand2",
        )
        self.send_btn.pack(side="right")

        # ---- Live Status & Quick Safety Strip ----
        strip = tk.Frame(self.root, bg=BG, padx=12, pady=2)
        strip.pack(fill="x")

        self.live_chk = tk.Checkbutton(
            strip,
            text="实战(真控桌面·双按Esc急停)",
            variable=self.screen_live_var,
            bg=BG,
            fg=OK,
            selectcolor=PANEL,
            activebackground=BG,
            activeforeground=OK,
            font=("Microsoft YaHei UI", 8),
        )
        self.live_chk.pack(side="left", padx=(0, 8))

        tk.Checkbutton(
            strip,
            text="说完自动执行",
            variable=self.voice_autosend_var,
            bg=BG,
            fg=MUTED,
            selectcolor=PANEL,
            activebackground=BG,
            activeforeground=FG,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=(0, 8))

        self.cont_chk = tk.Checkbutton(
            strip,
            text="🔁 连续听令(免按F8)",
            variable=self.continuous_voice_var,
            command=self._on_toggle_continuous,
            bg=BG,
            fg=ACCENT,
            selectcolor=PANEL,
            activebackground=BG,
            activeforeground=ACCENT,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self.cont_chk.pack(side="left", padx=(0, 10))

        self.toast_label = tk.Label(
            strip,
            text="就绪 · 正在预热本地中文语音(SenseVoice)，按 F8 直接说「开始游戏 / 开始唤醒 / 作战」",
            bg=BG,
            fg=ACCENT,
            font=("Microsoft YaHei UI", 8),
            anchor="e",
        )
        self.toast_label.pack(side="right", fill="x", expand=True)

        # ---- Expandable Drawer (hidden by default for clean Skydive capsule look) ----
        self.drawer = tk.Frame(self.root, bg=BG, padx=10, pady=6)

        # Health pills inside drawer
        pill_row = tk.Frame(self.drawer, bg=PANEL, padx=10, pady=6, highlightbackground=BORDER, highlightthickness=1)
        pill_row.pack(fill="x", pady=(0, 6))

        self.status_labels: dict[str, Any] = {}
        for key, label in (("codex", "Codex"), ("antigravity", "反重力"), ("deepseek", "DeepSeek")):
            lbl = tk.Label(pill_row, text=f"● {label}: 检测中", bg=CARD, fg=MUTED, padx=8, pady=2, font=("Microsoft YaHei UI", 8))
            lbl.pack(side="left", padx=(0, 6))
            self.status_labels[key] = lbl

        tk.Button(
            pill_row,
            text="↻ 刷新",
            command=self._refresh_status_async,
            bg=BTN_BG,
            fg=MUTED,
            relief="flat",
            padx=7,
            font=("Microsoft YaHei UI", 8),
            cursor="hand2",
        ).pack(side="right")

        self.opt_frame = tk.Frame(self.drawer, bg=CARD, padx=10, pady=6, highlightbackground=BORDER, highlightthickness=1)
        self.opt_frame.pack(fill="x", pady=(0, 6))

        self.log_box = self.scrolledtext.ScrolledText(
            self.drawer,
            bg="#091019",
            fg=FG,
            insertbackground=ACCENT,
            relief="flat",
            font=("Consolas", 9),
            wrap="word",
            padx=8,
            pady=6,
            state="disabled",
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        self.log_box.pack(fill="both", expand=True)
        self.log_box.tag_config("meta", foreground=MUTED)
        self.log_box.tag_config("ok", foreground=OK)
        self.log_box.tag_config("warn", foreground=WARN)
        self.log_box.tag_config("err", foreground=ERR)
        self.log_box.tag_config("accent", foreground=ACCENT)

        foot = tk.Frame(self.drawer, bg=BG)
        foot.pack(fill="x", pady=(6, 0))
        for text, cmd in (
            ("🔌 复制 MCP 配置", self._copy_mcp_snippet),
            ("📋 复制日志", self._copy_log),
            ("🧹 清空", self._clear_log),
        ):
            tk.Button(
                foot,
                text=text,
                command=cmd,
                bg=BTN_BG,
                fg=FG,
                relief="flat",
                padx=8,
                pady=2,
                font=("Microsoft YaHei UI", 8),
                cursor="hand2",
            ).pack(side="right", padx=(6, 0))

        self._append_log("Freefall Windows 悬浮胶囊已就绪：按 F8 全局一键语音，中文常见指令 <50ms 秒执行，复杂操作自动调用本地 Codex 看屏。\n", "accent")

    def _select_target(self, key: str) -> None:
        self.target_var.set(key)
        for k, btn in self.target_buttons.items():
            if k == key:
                btn.configure(bg=ACCENT, fg=ACCENT_DARK, activebackground=ACCENT, activeforeground=ACCENT_DARK)
            else:
                btn.configure(bg=BTN_BG, fg=FG, activebackground=BTN_ACTIVE, activeforeground=FG)
        self._refresh_options_bar()

    def _refresh_options_bar(self) -> None:
        tk = self.tk
        for child in self.opt_frame.winfo_children():
            child.destroy()
        t = self.target_var.get()
        if t in ("screen", "auto"):
            tk.Label(
                self.opt_frame,
                text="快车道：说「打开明日方舟/微信/浏览器/设置/往下滚/回到桌面」0.05s 秒开；复杂看屏自动走本地 Codex。",
                bg=CARD,
                fg=MUTED,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left")
        elif t == "codex":
            tk.Label(self.opt_frame, text="目录:", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left")
            tk.Entry(self.opt_frame, textvariable=self.codex_cwd_var, bg=BG, fg=FG, relief="flat", width=34, font=("Consolas", 9)).pack(
                side="left", padx=6
            )
            tk.Button(self.opt_frame, text="浏览", command=self._pick_cwd, bg=BTN_BG, fg=FG, relief="flat", padx=6, font=("Microsoft YaHei UI", 8)).pack(
                side="left", padx=(0, 10)
            )
            for val, lbl in (("read-only", "只读"), ("workspace-write", "可写")):
                tk.Radiobutton(
                    self.opt_frame, text=lbl, variable=self.codex_sandbox_var, value=val, bg=CARD, fg=FG, selectcolor=BG, font=("Microsoft YaHei UI", 8)
                ).pack(side="left", padx=(0, 6))
        elif t == "antigravity":
            tk.Checkbutton(
                self.opt_frame,
                text="桌面模式聚焦反重力后自动粘贴并回车发送",
                variable=self.agy_autosend_var,
                bg=CARD,
                fg=FG,
                selectcolor=BG,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left")
        elif t == "deepseek":
            for val, lbl in (("deepseek-chat", "deepseek-chat（快答）"), ("deepseek-reasoner", "deepseek-reasoner（深度思考）")):
                tk.Radiobutton(
                    self.opt_frame, text=lbl, variable=self.ds_model_var, value=val, bg=CARD, fg=FG, selectcolor=BG, font=("Microsoft YaHei UI", 8)
                ).pack(side="left", padx=(0, 10))

    def _pick_cwd(self) -> None:
        chosen = self.filedialog.askdirectory(initialdir=self.codex_cwd_var.get() or self.workspace)
        if chosen:
            self.codex_cwd_var.set(chosen)

    def _toggle_topmost(self) -> None:
        self.topmost = not self.topmost
        self.root.attributes("-topmost", self.topmost)
        self.pin_btn.configure(bg=BTN_ACTIVE if self.topmost else BTN_BG, fg=ACCENT if self.topmost else MUTED)

    def _restart_as_admin(self) -> None:
        self.toast_label.configure(text="🛡️ 正在请求 Windows 管理员权限（请在 UAC 弹窗点「是」）...", fg=ACCENT)
        self.hotkey.stop()
        if relaunch_as_admin(self.workspace):
            self._on_close()
        else:
            if not self.hotkey.active:
                self.hotkey.start()
            self.toast_label.configure(text="已取消管理员授权 · 控制游戏启动器需要管理员模式", fg=WARN)

    def _toggle_expand(self) -> None:
        self.expanded = not self.expanded
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        if self.expanded:
            self.drawer.pack(fill="both", expand=True)
            x = max(20, (sw - self.expanded_w) // 2)
            y = max(30, sh - self.expanded_h - 80)
            self.root.geometry(f"{self.expanded_w}x{self.expanded_h}+{x}+{y}")
            self.expand_btn.configure(text="▼ 收起", bg=BTN_ACTIVE, fg=ACCENT)
        else:
            self.drawer.pack_forget()
            x = max(20, (sw - self.capsule_w) // 2)
            y = max(40, sh - self.capsule_h - 86)
            self.root.geometry(f"{self.capsule_w}x{self.capsule_h}+{x}+{y}")
            self.expand_btn.configure(text="📋 展开", bg=BTN_BG, fg=FG)

    def _cancel_rearm(self) -> None:
        if self._continuous_rearm_id is not None:
            try:
                self.root.after_cancel(self._continuous_rearm_id)
            except Exception:
                pass
            self._continuous_rearm_id = None

    def _schedule_continuous_rearm(self, delay_ms: int = 350) -> None:
        self._cancel_rearm()
        if not self.continuous_voice_var.get():
            return

        def _fire() -> None:
            self._continuous_rearm_id = None
            if self.continuous_voice_var.get() and not self._voice_listening and not self.running:
                self._start_voice_listen(continuous=True, silent_cue=True)

        self._continuous_rearm_id = self.root.after(delay_ms, _fire)

    def _on_toggle_continuous(self) -> None:
        self._cancel_rearm()
        if self.continuous_voice_var.get():
            self.voice_autosend_var.set(True)
            self._append_log("[语音] 已开启「连续听令」模式：无需再按 F8，说完一句自动执行并继续听下一句；说「停止监听」可退出。\n", "accent")
            self.toast_label.configure(text="🔁 连续听令已开启 · 直接说话即可连跑（说「停止监听」退出）", fg=OK)
            if not self._voice_listening and not self.running:
                self._start_voice_listen(continuous=True, silent_cue=False)
        else:
            if self._voice_listening:
                self.voice_engine.stop_listening()
            self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
            self.toast_label.configure(text="已退出连续听令 · 按 F8 单次语音", fg=MUTED)

    def _voice_input(self) -> None:
        # Toggle: pressing F8 while already listening finishes current utterance immediately and transcribes!
        if self._voice_listening:
            self.voice_engine.stop_listening()
            self.toast_label.configure(text="⏳ 正在本地识别语音...", fg=ACCENT)
            return
        self._cancel_rearm()
        self._start_voice_listen(continuous=self.continuous_voice_var.get(), silent_cue=False)

    def _start_voice_listen(self, *, continuous: bool = False, silent_cue: bool = False) -> None:
        if self._voice_listening:
            return
        # Direct in-app microphone capture (SenseVoice local ONNX / offline SAPI fallback):
        # works in Administrator mode and never steals focus from games!
        self._voice_listening = True
        self._voice_last_level_t = 0.0
        if continuous:
            self.mic_btn.configure(text="🔁 连续聆听中", bg="#7a2c1c", fg="#ffe5b4", activebackground="#993824")
            self.toast_label.configure(text="🔁 连续听令中 · 直接说话（支持多步连发，说「停止监听」退出）", fg=OK)
        else:
            self.mic_btn.configure(text="🔴 聆听中(再按F8)", bg="#6c2230", fg="#ffffff", activebackground="#8a2b3d")
            self.toast_label.configure(
                text="🎤 请说话...（可边执行边排队，说完停顿自动执行）" if self.running else "🎤 请说话...（不抢游戏焦点，说完停顿自动执行）",
                fg=OK,
            )
        if not silent_cue:
            beep_cue(True)

        def _on_level(level: float, speaking: bool) -> None:
            now = time.monotonic()
            if now - self._voice_last_level_t >= 0.12:
                self._voice_last_level_t = now
                self.ui_queue.put(("voice_level", (level, speaking)))

        def _listen_worker() -> None:
            try:
                vres = self.voice_engine.listen_once(
                    initial_silence_s=45.0 if continuous else 6.5,
                    end_silence_s=0.45 if continuous else 0.50,
                    max_record_s=16.0,
                    on_level=_on_level,
                )
            except Exception as exc:
                vres = VoiceResult(ok=False, engine="error", error=f"语音识别异常：{exc}")
            if not continuous:
                beep_cue(False)
            self.ui_queue.put(("voice_done", vres))

        threading.Thread(target=_listen_worker, name="freefall-voice-listen", daemon=True).start()

    def _on_voice_done(self, vres: VoiceResult) -> None:
        self._voice_listening = False
        in_cont = self.continuous_voice_var.get()
        if in_cont:
            self.mic_btn.configure(text="🔁 连续待命", bg="#3d3518", fg=ACCENT, activebackground="#524720")
        else:
            self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")

        if vres.ok and vres.text:
            if is_stop_voice_command(vres.text):
                self.continuous_voice_var.set(False)
                self._cancel_rearm()
                self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
                self.toast_label.configure(text=f"🛑 收到「{vres.text}」，已关闭连续听令", fg=WARN)
                self._append_log(f"[语音] 收到停止口令「{vres.text}」，已退出连续听令模式。\n", "warn")
                beep_cue(False)
                return
            if in_cont and is_filler_noise(vres.text):
                self._schedule_continuous_rearm(200)
                return
            self.prompt_entry.delete(0, "end")
            self.prompt_entry.insert(0, vres.text)
            self._append_log(
                f"[语音 | {vres.engine} | 录音{vres.audio_sec:.1f}s · 识别{vres.infer_sec:.2f}s] {vres.text}\n",
                "ok",
            )
            if self.voice_autosend_var.get() or in_cont:
                self._submit()
            else:
                self.toast_label.configure(text=f"🎤 识别到：{vres.text[:28]}（按回车执行）", fg=OK)
        else:
            err = vres.error or "未识别到语音"
            if in_cont:
                if "麦克风录音失败" in err or "异常" in err:
                    self.continuous_voice_var.set(False)
                    self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
                    self.toast_label.configure(text=f"🎤 {err[:46]}", fg=ERR)
                    self._append_log(f"[语音错误] {err}\n", "err")
                else:
                    # Normal silence timeout in continuous loop -> quietly stay armed
                    self._schedule_continuous_rearm(150)
            else:
                self.toast_label.configure(text=f"🎤 {err[:46]}", fg=WARN)
                self._append_log(f"[语音] {err}\n", "warn")

    def _emergency_stop(self) -> None:
        self._cancel_rearm()
        self.continuous_voice_var.set(False)
        dropped = len(self.task_queue)
        self.task_queue.clear()
        if self._voice_listening:
            self.voice_engine.stop_listening()
        self._voice_listening = False
        self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
        if self.killswitch is not None:
            self.killswitch.trigger("点击急停按钮")
            extra = f"（已清空 {dropped} 条排队任务）" if dropped else ""
            self.toast_label.configure(text=f"🛑 已急停，正在释放键鼠...{extra}", fg=ERR)
            self._append_log(f"[急停] 已触发安全急停{extra}。\n", "err")
        else:
            self.toast_label.configure(text="🛑 已停止语音监听并清空队列", fg=MUTED)

    def _submit(self) -> None:
        prompt = self.prompt_entry.get().strip()
        if not prompt:
            return
        self.prompt_entry.delete(0, "end")

        raw_target = self.target_var.get()
        chosen = classify_target(prompt) if raw_target == "auto" else raw_target

        # Non-blocking FIFO queue: accept follow-up voice/text commands while current task is running!
        if self.running:
            self.task_queue.append((chosen, prompt))
            qlen = len(self.task_queue)
            self.send_btn.configure(text=f"执行中(队列+{qlen})")
            self.toast_label.configure(text=f"📋 已排队(待执行 {qlen} 条)：{prompt[:24]}", fg=ACCENT)
            stamp = time.strftime("%H:%M:%S")
            self._append_log(f"[{stamp}] [排队 #{qlen}] [{chosen}] {prompt}\n", "meta")
            return

        self._start_task(chosen, prompt)

    def _start_task(self, chosen: str, prompt: str) -> None:
        self._cancel_rearm()
        self.running = True
        q_suffix = f"(队列+{len(self.task_queue)})" if self.task_queue else ""
        self.send_btn.configure(state="disabled", text=f"执行中{q_suffix}")
        self.toast_label.configure(text=f"⚡ 执行中 [{chosen}]：{prompt[:26]}", fg=ACCENT)
        stamp = time.strftime("%H:%M:%S")
        self._append_log(f"[{stamp}] >>> [{chosen}] {prompt}\n", "accent")

        ks = KillSwitch() if chosen == "screen" else None
        self.killswitch = ks
        try:
            rx = float(self.root.winfo_rootx())
            ry = float(self.root.winfo_rooty())
            rw = float(self.root.winfo_width())
            rh = float(self.root.winfo_height())
            exclude_rect: tuple[float, float, float, float] | None = (rx - 10, ry - 40, rx + rw + 10, ry + rh + 10)
        except Exception:
            exclude_rect = None

        def _worker() -> None:
            try:
                res = self.controller.dispatch(
                    chosen,
                    prompt,
                    cwd=self.codex_cwd_var.get().strip() or self.workspace,
                    sandbox=self.codex_sandbox_var.get(),
                    deepseek_model=self.ds_model_var.get(),
                    live=self.screen_live_var.get(),
                    auto_send_agy_ui=self.agy_autosend_var.get(),
                    on_log=lambda line: self.ui_queue.put(("log", (f"  | {line}\n", "meta"))),
                    killswitch=ks,
                    exclude_rect=exclude_rect,
                )
            except Exception as exc:
                res = AgentResult(
                    target=chosen,
                    ok=False,
                    channel="worker-error",
                    error=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-400:]}",
                )
            self.ui_queue.put(("done", res))

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_status_async(self) -> None:
        def _worker() -> None:
            try:
                st = self.controller.status()
                self.ui_queue.put(("status", st))
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "hotkey_voice":
                    self._voice_input()
                elif kind == "voice_ready":
                    ok, backend = payload
                    if not self._voice_listening and not self.running:
                        if ok and backend == "sensevoice-local":
                            self.toast_label.configure(
                                text="就绪 · 本地语音(SenseVoice)已就绪 · 按 F8 直接说「开始游戏 / 开始唤醒 / 作战」",
                                fg=OK,
                            )
                        else:
                            self.toast_label.configure(
                                text=f"就绪 · 语音引擎({backend}) · 按 F8 直接开说",
                                fg=ACCENT,
                            )
                elif kind == "voice_level":
                    if self._voice_listening:
                        level, speaking = payload
                        bars = max(1, min(6, int(round(level * 6))))
                        meter = "█" * bars + "░" * (6 - bars)
                        prefix = "🎤 已听到声音(说完自动执行)" if speaking else "🎤 等待说话(不抢游戏焦点)"
                        self.toast_label.configure(text=f"{prefix}  {meter}", fg=OK if speaking else ACCENT)
                elif kind == "voice_done":
                    self._on_voice_done(payload)
                elif kind == "log":
                    text, tag = payload
                    self._append_log(text, tag)
                    clean = text.strip().lstrip("| ").strip()
                    if clean:
                        self.toast_label.configure(text=clean[:48], fg=MUTED)
                elif kind == "status":
                    self._apply_status(payload)
                elif kind == "done":
                    self._on_done(payload)
        except queue.Empty:
            pass
        self.root.after(80, self._poll_queue)

    def _apply_status(self, st: dict[str, Any]) -> None:
        c = st["codex"]
        self.status_labels["codex"].configure(
            text=f"● Codex: {'就绪' if c['ready'] else c['login_status']}",
            fg=OK if c["ready"] else WARN,
        )
        a = st["antigravity"]
        agy_ok = bool(a["api_connected"] or a["desktop_windows"])
        self.status_labels["antigravity"].configure(
            text="● 反重力: API直连" if a["api_connected"] else ("● 反重力: 窗口就绪" if a["desktop_windows"] else "● 反重力: 未运行"),
            fg=OK if agy_ok else WARN,
        )
        d = st["deepseek"]
        self.status_labels["deepseek"].configure(
            text="● DeepSeek: 就绪" if d["ready"] else "● DeepSeek: 未配Key",
            fg=OK if d["ready"] else ERR,
        )

    def _on_done(self, res: AgentResult) -> None:
        was_stopped = bool(self.killswitch is not None and self.killswitch.stopped)
        self.running = False
        self.killswitch = None
        self.send_btn.configure(state="normal", text="▶ 执行")
        brief = (res.output or res.error or "").splitlines()[0][:44]
        prefix = "✅" if res.ok else "❌"
        self.toast_label.configure(
            text=f"{prefix} {res.duration_sec:.2f}s · {brief}",
            fg=OK if res.ok else ERR,
        )
        header = f"[{'成功' if res.ok else '失败'} | {res.target} | {res.model or res.channel} | {res.duration_sec:.2f}s]\n"
        self._append_log(header, "ok" if res.ok else "err")
        if res.output:
            self._append_log(res.output.rstrip() + "\n", "")
        if res.error:
            self._append_log(f"错误: {res.error}\n", "err")
        self._append_log("-" * 52 + "\n", "meta")
        # Auto-expand drawer for long non-instant answers (e.g. Codex coding / DeepSeek reasoning)
        if not self.expanded and res.target in ("codex", "deepseek") and len(res.output or "") > 60:
            self._toggle_expand()
        # One-click UAC elevation prompt when Windows UIPI blocked clicking an elevated game/app
        if not res.ok and res.meta.get("uipi_blocked") and not self.is_admin:
            self.task_queue.clear()
            self.continuous_voice_var.set(False)
            win_title = res.meta.get("target_window") or "目标游戏窗口"
            self.toast_label.configure(
                text=f"🛡️ 「{win_title}」需要管理员权限，请点右上角【管理员重启】",
                fg=WARN,
            )
            if self.messagebox.askyesno(
                "需要管理员权限才能点击游戏窗口",
                f"已精准识别到目标按钮，但「{win_title}」正在以管理员权限运行。\n"
                "Windows 安全隔离（UIPI）会拦截普通权限程序发出的鼠标点击。\n\n"
                "是否立即以管理员权限重启 Freefall？（弹出 UAC 提示点「是」即可正常点击游戏）",
                parent=self.root,
            ):
                self._restart_as_admin()
            return
        # Drain next queued task immediately without pause!
        if not was_stopped and self.task_queue:
            next_target, next_prompt = self.task_queue.popleft()
            self._start_task(next_target, next_prompt)
            return
        # Re-arm continuous hands-free voice loop once idle
        if not was_stopped and self.continuous_voice_var.get() and not self._voice_listening:
            self._schedule_continuous_rearm(350)

    def _append_log(self, text: str, tag: str = "") -> None:
        self.log_box.configure(state="normal")
        if tag:
            self.log_box.insert("end", text, tag)
        else:
            self.log_box.insert("end", text)
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _copy_log(self) -> None:
        if set_windows_clipboard(self.log_box.get("1.0", "end").strip()):
            self.toast_label.configure(text="📋 日志已复制到剪贴板", fg=OK)

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _copy_mcp_snippet(self) -> None:
        exe = str(Path(sys.executable).with_name("freefall.exe"))
        snippet = (
            "[mcp_servers.freefall]\n"
            f'command = "{exe.replace(chr(92), chr(92) * 2)}"\n'
            'args = ["mcp"]\n'
        )
        set_windows_clipboard(snippet)
        self.toast_label.configure(text="🔌 Codex MCP 配置已复制", fg=OK)
        self._append_log("[MCP 配置已复制]\n" + snippet + "\n", "ok")

    def _on_close(self) -> None:
        self._cancel_rearm()
        self.continuous_voice_var.set(False)
        self.task_queue.clear()
        self.voice_engine.stop_listening()
        self.hotkey.stop()
        if self.killswitch is not None:
            self.killswitch.trigger("window closed")
        self.root.destroy()

    def run(self) -> int:
        self.root.mainloop()
        return 0


def main(workspace: str | None = None) -> int:
    if sys.platform != "win32":
        print("freefall win is designed for Windows.", file=sys.stderr)
        return 2
    app = FreefallWindowsApp(workspace=workspace)
    return app.run()
