"""Freefall Windows — Skydive-style Floating Voice Capsule & Tri-Agent Hub.

Starts as a sleek, always-on-top compact floating capsule at the bottom-center of
your Windows desktop (never blocks your screen!):
- Press global hotkey F8 anywhere -> pops focus + opens Windows native Win+H voice dictation
- Pause 1.5s after speaking -> auto-dispatches immediately!
- Chinese/English instant commands ("打开明日方舟", "打开微信", "往下滚", "回到桌面") run in <50ms locally!
- Screen navigation uses local commands first, then a bounded text-only OCR planner.
- Switch cleanly between Screen Control, Codex Coding, Antigravity (反重力), DeepSeek, or Auto routing
- Click `📋 展开` only when you want the full log & settings drawer.
"""
from __future__ import annotations

import collections
import ctypes
import logging
import math
import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ._win32 import ensure_dpi_aware, is_process_elevated, relaunch_as_admin
from .agents.controller import (
    AgentResult,
    TriAgentController,
    set_windows_clipboard,
)
from .config import Config, load_config, save_user_config
from .guide_overlay import GuideAnnotation, GuideOverlay
from .capture.ocr_win import cancel_prefetch, prefetch_active_window_ocr
from .instant import TooManySteps, is_complete_fast_command, is_session_cancel, match, split_local_steps
from .mcp import snippets as mcp_snippets
from .mcp.windows_backend import GuiBridgeServer, WindowsMcpBackend
from .redact import redact
from .safety.killswitch import KillSwitch
from .voice_win import (
    DEFAULT_EARLY_STOP_SILENCE_S, DEFAULT_END_SILENCE_S,
    VoiceMetrics,
    VoiceResult,
    beep_cue,
    get_voice_engine,
    is_filler_noise,
    is_stop_voice_command,
)

_LOG = logging.getLogger(__name__)


class _TaskResult(AgentResult):
    def __init__(self, result: AgentResult, owner: tuple[KillSwitch | None, threading.Event | None]):
        super().__init__(**vars(result))
        self.owner = owner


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
    ("screen", "⚡ 控屏"),
    ("auto", "✨ 自动"),
    ("llm", "🧠 对话"),
    ("codex", "💻 Codex"),
    ("antigravity", "🚀 Antigravity"),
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


class _VoiceTray:
    """Tk dispatches native window messages on its own UI thread."""

    def __init__(self, root, popup):
        import win32con
        import win32gui as gui

        self.gui = gui
        self.root = root
        self.popup = popup
        self.message = win32con.WM_APP + 1
        wc = gui.WNDCLASS()
        wc.hInstance = gui.GetModuleHandle(None)
        wc.lpszClassName = f"FreefallVoice{id(self)}"
        wc.lpfnWndProc = {self.message: self._event}
        self.wc = wc
        atom = gui.RegisterClass(wc)
        self.hwnd = gui.CreateWindow(atom, "", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
        self.icon = gui.LoadIcon(0, win32con.IDI_APPLICATION)
        try:
            self.update("正在加载语音模型", add=True)
        except Exception:
            self.close()
            raise

    def _event(self, hwnd, message, wparam, lparam):
        import win32con

        if lparam == win32con.WM_RBUTTONUP:
            self.root.after_idle(self.popup, *self.gui.GetCursorPos())
        return 0

    def update(self, status, hint="", *, add=False):
        gui = self.gui
        flags = gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP
        extra = ()
        if hint:
            flags |= gui.NIF_INFO
            extra = (hint, 10000, "Freefall · 备用语音精度较低", gui.NIIF_WARNING)
        data = (self.hwnd, 1, flags, self.message, self.icon, "Freefall · " + status[:50], *extra)
        try:
            gui.Shell_NotifyIcon(gui.NIM_ADD if add else gui.NIM_MODIFY, data)
        except gui.error:
            if add:
                raise  # Explorer may be unavailable. Capsule controls remain usable.

    def close(self):
        gui = self.gui
        try:
            gui.Shell_NotifyIcon(gui.NIM_DELETE, (self.hwnd, 1))
        except gui.error:
            pass
        gui.DestroyWindow(self.hwnd)
        gui.UnregisterClass(self.wc.lpszClassName, self.wc.hInstance)


class FreefallWindowsApp:
    _estop_latched = False
    _paused = False
    _busy = False
    _step_cancel = None
    _remote_switch = None
    _last_command = ""
    _command_lock = threading.Lock()
    remote_server = None
    _remote_panel = None
    CAPSULE_W = 1040
    CAPSULE_H = 166
    EXPANDED_W = 1040
    EXPANDED_H = 600

    def __init__(
        self,
        workspace: str | None = None,
        *,
        enable_hotkey: bool = True,
        guide: bool = False,
        enable_mcp_bridge: bool = True,
        remote: str | None = None,
        remote_bind: str = "",
        remote_cert: str = "",
        remote_key: str = "",
        remote_allow_insecure_lan: bool = False,
    ) -> None:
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
        self._voice_generation = 0
        self._voice_final_generation = None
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
        self.guide_mode_var = tk.BooleanVar(value=bool(guide or self.cfg.mode == "guide"))
        self.guide_overlay = GuideOverlay(self.root, default_duration_s=self.cfg.guide_duration_s)
        self._guide_generation = 0
        self.root.bind("<Escape>", self._clear_guide)
        self.screen_live_var = tk.BooleanVar(value=self.cfg.mode != "dry-run")
        self.voice_autosend_var = tk.BooleanVar(value=True)
        self.continuous_voice_var = tk.BooleanVar(value=False)
        self.codex_sandbox_var = tk.StringVar(value="read-only")
        self.codex_cwd_var = tk.StringVar(value=self.workspace)
        self.ds_model_var = tk.StringVar(value="deepseek-chat")
        self.agy_autosend_var = tk.BooleanVar(value=False)

        self._voice_listening = False
        self._voice_last_level_t = 0.0
        self._interim_active = False
        self._last_voice_metrics: VoiceMetrics | None = None
        self._toast_until = 0.0
        self._last_toast_state: tuple[str, str] = ("", "")
        self._continuous_rearm_id: str | None = None
        self.task_queue: collections.deque[tuple[str, str, bool]] = collections.deque()
        self.voice_engine = get_voice_engine()
        self._settings = None
        self._mic_switching = False
        self._stt_switch_lock = threading.Lock()
        self._mcp_mode: str = self.cfg.mcp_default_mode if self.cfg.mcp_default_mode in ("dry-run", "guide", "live") else "dry-run"
        self._mcp_bridge: GuiBridgeServer | None = None
        self._bridge_killswitch: KillSwitch | None = None
        self._bridge_lock = threading.Lock()

        self._remote_mode = remote if remote is not None else self.cfg.remote_mode
        self._remote_bind = remote_bind
        self._remote_tls = (remote_cert, remote_key)
        self._build_ui()
        self._select_target("screen")
        self._refresh_status_async()
        # Pre-warm local Windows zh-CN OCR (WinRT first) + SenseVoice ASR + WarmMicStream in background
        from .capture.ocr_win import warm_up_ocr

        threading.Thread(target=warm_up_ocr, name="freefall-ocr-warmup", daemon=True).start()

        try:
            from .app_index import warm_up_app_index_async

            warm_up_app_index_async()
        except Exception:
            pass

        self._closing = False
        self._poll_error_streak = 0

        self._model_lock = threading.Lock()
        self._model_warning = None
        self._fallback_notified = False
        self._tray = None
        self.root.bind("<Button-3>", lambda e: self._model_menu(e.x_root, e.y_root), add="+")
        if sys.platform == "win32":
            try:
                self._tray = _VoiceTray(self.root, self._model_menu)
            except Exception as exc:
                self._append_log(f"托盘不可用：{exc}\n", "warn")
        self._prepare_model(startup=True)

        self.hotkey = _GlobalHotkeyListener(lambda: self.ui_queue.put(("hotkey_voice", None)))
        self._voice_monitor = None
        if enable_hotkey:
            self.hotkey.start()
            if not self.hotkey.active:
                self._set_toast(
                    "⚠ F8 热键被旧窗口占用：请先关掉旧 Freefall 窗口，或点左侧【🎤 F8 开说】",
                    WARN,
                )
        if enable_mcp_bridge and sys.platform == "win32":
            self._start_gui_bridge()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_id = self.root.after(16, self._poll_queue)

        if remote in ("lan", "tailscale"):
            self.root.after_idle(lambda: self._open_remote(auto=True, allow_insecure=remote_allow_insecure_lan))

    def _model_menu(self, x, y):
        if getattr(self, "_voice_menu", None):
            self._voice_menu.destroy()
        menu = self._voice_menu = self.tk.Menu(self.root, tearoff=False)
        busy = self._model_lock.locked()
        if self._model_warning:
            menu.add_command(label=f"备用语音精度较低 · {self._model_warning[:64]}", state="disabled")
        menu.add_command(label="正在下载本地模型…" if busy else "重试下载本地语音模型",
                         state="disabled" if busy else "normal", command=self._prepare_model)
        menu.add_command(label="打开模型目录", command=self._open_model_dir)
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _open_model_dir(self):
        from .model_downloader import sensevoice_model_dir

        try:
            directory = sensevoice_model_dir()
            directory.mkdir(parents=True, exist_ok=True)
            os.startfile(str(directory))
        except OSError as exc:
            self._set_toast(f"打开模型目录失败：{exc}", WARN)

    def _prepare_model(self, *, startup=False):
        if self._closing or not self._model_lock.acquire(blocking=False):
            return
        if not startup:
            self.ui_queue.put(("model_retry", None))
        threading.Thread(target=self._load_model, args=(startup,),
                         name="freefall-voice-warmup", daemon=True).start()

    def _load_model(self, startup):
        from .model_downloader import ensure_sensevoice_model
        from .voice_win import find_sensevoice_files

        engine = self.voice_engine
        try:
            # Retain support for custom model.onnx installations on startup.
            files = find_sensevoice_files() if startup else None
            if files and files[0].name == "model.onnx":
                directory = files[0].parent
            else:
                result = ensure_sensevoice_model(
                    verify_existing=True,
                    on_progress=lambda p: self.ui_queue.put(("model_progress", p)),
                    cancelled=lambda: self._closing,
                )
                if not result.ok:
                    engine.model_failed(result.error)
                    return
                directory = result.model_dir
            if not self._closing:
                engine.activate_model(directory)
        except Exception as exc:
            engine.model_failed(str(exc) or type(exc).__name__)
        finally:
            self.ui_queue.put(("voice_ready", startup))
        # Drivers can block indefinitely. Publish model state before opening audio.
        if not self._closing and engine.backend_name() == "sensevoice-local":
            try:
                engine.ensure_warm_mic(cancelled=lambda: self._closing)
            except Exception:
                pass

    def _model_status(self, startup):
        reason = self.voice_engine.fallback_reason
        self._model_warning = reason
        if reason:
            warning = "本地模型未就绪 · 备用语音精度较低"
            self.brand.configure(text="⚠ 低精度备用", fg=WARN)
            hint = "右键重试下载或打开模型目录，手动放入 model.int8.onnx 和 tokens.txt"
            self._append_log(f"{warning}（windows-sapi）：{reason}。{hint}\n", "warn")
            self._set_toast(f"{warning} · 右键重试或手动放入模型 · {reason}", WARN)
            if self._tray:
                self._tray.update(f"{warning} · {reason}", "" if self._fallback_notified else hint)
            self._fallback_notified = True
        else:
            self.brand.configure(text="✦ Freefall", fg=ACCENT)
            if self._tray:
                self._tray.update("SenseVoice")
            if not startup:
                self._toast_until = 0
                self._set_toast("本地语音模型已就绪", OK)
            elif not self._voice_listening and not self.running:
                self._set_toast("就绪 · 本地语音已就绪 · 按 F8 说话", OK)

    def get_snapshot(self):
        from .remote import RemoteStateSnapshot

        # Never call Tk or take the audio telemetry locks from the WS thread.
        mic = getattr(self.voice_engine, "warm_stream", None)
        policy = getattr(self.remote_server, "policy", None)
        latched = self._estop_latched
        state = "estop" if latched else "paused" if self._paused else (
            "running" if self.running else "listening" if self._voice_listening else "idle")
        return RemoteStateSnapshot(
            state, self._paused, latched, getattr(mic, "_state", "stopped"),
            getattr(mic, "_reason", None) or "", getattr(policy, "tls_enabled", False),
            getattr(policy, "transport_mode", "off"), int(time.time() * 1000),
            self._last_command,
        )

    def submit_command(self, text: str, source: str = "remote_ws") -> tuple[bool, str]:
        from .remote.protocol import valid_command

        with self._command_lock:
            if self._closing or self._estop_latched:
                return False, "estop_latched"
            if self._paused:
                return False, "paused"
            if self._busy or self.running or self.killswitch is not None:
                return False, "busy"
            if not valid_command(text):
                return False, "invalid_command"
            try:
                split_local_steps(text)
            except TooManySteps:
                return False, "invalid_command"
            self._busy = True
            self._remote_switch = KillSwitch()
            self._last_command = "queued"
            self.ui_queue.put(("remote_command", (text.strip(), self._remote_switch)))
        return True, "ok"

    def _remote_blocker(self, switch):
        # Called under _command_lock, before and after potentially slow preparation.
        if switch.stopped or self._closing or self._estop_latched:
            return "cancelled"
        if self._paused:
            return "paused"
        if self.running or self.killswitch is not None:
            return "busy"
        return None

    def _run_remote_command(self, prompt, switch):
        try:
            with self._command_lock:
                if switch is not self._remote_switch:
                    return
                blocked = self._remote_blocker(switch)
            if not blocked and is_session_cancel(prompt):
                self._emergency_stop()
                blocked = "cancelled"
            elif not blocked:
                self._ensure_voice_monitor()
                chosen = self.target_var.get()
                if chosen == "auto":
                    chosen = "screen" if len(split_local_steps(prompt)) > 1 else self.controller.classify_target(prompt)
            with self._command_lock:
                blocked = blocked or self._remote_blocker(switch)
                if blocked:
                    self._last_command = blocked
                    self._remote_switch = None
                    self._busy = False
                    return
            self._start_task(chosen, prompt, remote_switch=switch)
        except Exception:
            with self._command_lock:
                self._last_command = "failed"
                if self.killswitch is switch:
                    self.running = False
                    self.killswitch = None
                self._remote_switch = None
                self._busy = False

    def request_pause(self, source: str) -> tuple[bool, str]:
        with self._command_lock:
            if self._closing:
                return False, "unauthorized"
            if self._estop_latched:
                return False, "estop_latched"
            if not self._paused:
                self._paused = True
                self._voice_generation += 1
                self.voice_engine._stop_event.set()
                self.ui_queue.put(("pause_listening", None))
            return True, "ok"

    def request_resume(self, source: str) -> tuple[bool, str]:
        with self._command_lock:
            if self._closing:
                return False, "unauthorized"
            if self._estop_latched:
                return False, "estop_latched"
            if self._paused:
                self._paused = False
                self.ui_queue.put(("resume_listening", None))
            return True, "ok"

    def _signal_stop(self, source: str) -> None:
        with FreefallWindowsApp._command_lock:
            self._estop_latched = True
            self._busy = False
            if getattr(self, "_step_cancel", None) is not None:
                self._step_cancel.set()
            self._paused = False
            self._voice_generation += 1
            remote = getattr(self, "_remote_switch", None)
            if remote is not None:
                remote.trigger(source)
                self._last_command = "cancelled"
        for switch in (self.killswitch, getattr(self, "_bridge_killswitch", None)):
            if switch is not None:
                switch.trigger(source)
        # stop_listening() may synchronously close STT. Only signal here.
        stop_event = getattr(self.voice_engine, "_stop_event", None)
        if isinstance(stop_event, threading.Event):
            stop_event.set()
        else:
            # Older voice engines expose only the synchronous stop API.
            cancel_prefetch()
            self.voice_engine.stop_listening()
        self.controller.cancel_session()

    def trigger_estop(self, source: str):
        self._signal_stop(source)
        self.ui_queue.put(("voice_escape", None))
        return self.get_snapshot()

    def _reset_estop(self) -> None:
        self.reset_btn.pack_forget()
        with self._command_lock:
            self._paused = False
            self._estop_latched = False
        self._set_toast("已解除急停锁存，连续听令保持关闭", OK)

    def _stop_remote(self) -> None:
        server = self.remote_server
        if server is not None:
            server.stop(timeout_s=1.5)
            self.remote_server = None

    def _open_remote(self, *, auto=False, allow_insecure=False) -> None:
        if self._remote_panel is not None:
            self._remote_panel.deiconify()
            self._remote_panel.lift()
            return
        tk = self.tk
        panel = self._remote_panel = tk.Toplevel(self.root)
        panel.title("手机遥控")
        panel.transient(self.root)
        mode = tk.StringVar(value=self._remote_mode if self._remote_mode != "off" else "lan")
        address = tk.StringVar(value=self._remote_bind)
        selector = tk.OptionMenu(panel, mode, "lan", "tailscale")
        selector.pack()
        tk.Label(panel, text="绑定 IP（留空自动探测 LAN 或 Tailscale，仅本机请填 127.0.0.1）").pack()
        entry = tk.Entry(panel, textvariable=address, width=32)
        entry.pack()
        status = tk.Label(panel, text="已关闭", wraplength=390)
        status.pack(padx=12, pady=6)
        qr_area = tk.Frame(panel)
        qr = tk.Label(qr_area)
        qr.pack()
        pairing = tk.Label(qr_area, font=("Microsoft YaHei UI", 13, "bold"))
        pairing.pack()
        actions = tk.Frame(panel)
        actions.pack(padx=10, pady=8)
        timer = None

        def refresh():
            nonlocal timer
            if timer is not None:
                panel.after_cancel(timer)
                timer = None
            auth = self.remote_server.auth
            try:
                code, expires = auth.issue_pairing_code()
            except RuntimeError:
                pairing.configure(text="尝试过多，请稍后刷新")
                return

            def tick():
                nonlocal timer
                timer = None
                remaining = int(expires - time.monotonic() + .999)
                with auth._lock:
                    active = auth._code == code
                if remaining <= 0 or not active:
                    pairing.configure(text="配对码已使用或失效")
                    return
                pairing.configure(text=f"一次性配对码  {code}  ·  {remaining} 秒")
                timer = panel.after(500, tick)

            tick()

        def hide_qr():
            qr_area.pack_forget()
            qr_toggle.configure(text="显示二维码", command=show_qr)
            renew.configure(state="disabled")

        def show_qr():
            qr_area.pack(before=qr_toggle)
            qr_toggle.configure(text="隐藏", command=hide_qr)
            renew.configure(state="normal")
            refresh()

        panel.hide_qr = hide_qr

        def stop():
            nonlocal timer
            self._stop_remote()
            qr_area.pack_forget()
            qr_toggle.pack_forget()
            if timer is not None:
                panel.after_cancel(timer)
                timer = None
            qr.configure(image="")
            qr.image = None
            pairing.configure(text="")
            status.configure(text="已关闭", fg="black")
            selector.configure(state="normal")
            entry.configure(state="normal")
            toggle.configure(text="开启", command=start)
            renew.configure(state="disabled")
            kick.configure(state="disabled")
            self.remote_btn.configure(text="手机遥控", fg=FG)

        def start(*, cli=False, authorized=False):
            if self._closing or self.remote_server is not None:
                return
            from .remote import RemoteConfig, RemoteServer
            from .remote.network import classify_bind_host, probe_tailscale, resolve_lan_host
            from .remote.qr_pure import render_qr_pil
            from PIL import ImageTk

            host = address.get().strip()
            detect_note = ""
            if mode.get() == "tailscale":
                probe = probe_tailscale()
                if not probe.available or (host and host != probe.ipv4):
                    status.configure(fg="red", text="请在两端安装并登录同一 Tailscale 网络，清空 IP 后重试。"
                                     "https://tailscale.com/download  可能经 DERP 中继，不能替代 TLS。")
                    return
                host = probe.ipv4
            else:
                def confirm_interface(note):
                    return self.messagebox.askyesno(
                        "选择局域网地址", f"{note}。\n使用首选地址？选否后可手动填写其他 IP。",
                        parent=panel, default="no")

                # Keep the entry reserved for explicit user input. Cancelling
                # or stopping must cause a fresh inventory on the next start.
                try:
                    host, detect_note = resolve_lan_host(
                        host, confirm=None if cli else confirm_interface)
                except ValueError as exc:
                    status.configure(fg="red", text=str(exc))
                    return
                if detect_note:
                    status.configure(fg="black", text=detect_note)
                if classify_bind_host(host) not in {"loopback", "rfc1918"}:
                    status.configure(fg="red", text="LAN 仅支持回环或 RFC1918 私网 IP")
                    return
            cert, key = self._remote_tls
            if bool(cert) != bool(key):
                status.configure(fg="red", text="TLS 证书和密钥必须成对提供")
                return
            warning = "未加密 HTTP/WS，严禁用于公共 Wi-Fi"
            if not ((cert and key) or authorized) and classify_bind_host(host) != "loopback":
                if cli:
                    status.configure(fg="red", text="未启动，请提供 TLS 证书和密钥，或点击开启确认风险")
                    return
                if not self.messagebox.askyesno("仅本次允许免证遥控？",
                        f"{host} · {warning}。配对码和令牌可能被窃听。确认使用可信私网？",
                        parent=panel, default="no"):
                    return
                authorized = True
            if self._closing:
                return
            class DesktopBridge(SimpleNamespace):
                def submit_command(bridge, text: str, source: str = "remote_ws") -> tuple[bool, str]:
                    return self.submit_command(text, source)

            bridge = DesktopBridge(
                get_snapshot=self.get_snapshot, request_pause=self.request_pause,
                request_resume=self.request_resume, trigger_estop=self.trigger_estop,
            )
            config = RemoteConfig(host=host, cert_path=cert, key_path=key,
                                  allow_insecure_lan=authorized)
            server = RemoteServer(config, bridge, ui_queue=self.ui_queue)
            try:
                origin = server.start()
                image = ImageTk.PhotoImage(render_qr_pil(origin, box_size=6), master=panel)
            except Exception:
                server.stop(timeout_s=1.5)
                status.configure(fg="red", text="启动失败，请检查本机 IP、8765 端口、TLS 证书和密钥")
                return
            self.remote_server = server
            self._ensure_voice_monitor()
            qr.image = image
            qr.configure(image=image)
            policy = server.policy
            info = "HTTPS / WSS" if policy.tls_enabled else warning
            if detect_note:
                info += "\n" + detect_note
            if mode.get() == "tailscale":
                info += " · 可能经 DERP 中继" if policy.is_derp_relayed else " · DERP 路径未确认"
            status.configure(text=origin + "\n" + info, fg="green" if policy.tls_enabled else "red")
            self.remote_btn.configure(text="遥控 TLS" if policy.tls_enabled else "⚠ 未加密",
                                      fg=OK if policy.tls_enabled else ERR)
            selector.configure(state="disabled")
            entry.configure(state="disabled")
            toggle.configure(text="停止", command=stop)
            kick.configure(state="normal")
            qr_toggle.pack(before=actions)
            show_qr()

        def close():
            if self.remote_server is not None:
                panel.withdraw()
                return
            stop()
            panel.destroy()
            self._remote_panel = None

        toggle = tk.Button(actions, text="开启", command=start)
        renew = tk.Button(actions, text="刷新配对码", command=refresh, state="disabled")
        kick = tk.Button(actions, text="踢出所有连接并停止", command=stop, state="disabled")
        qr_toggle = tk.Button(panel, text="隐藏", command=hide_qr)
        for button in (toggle, renew, kick):
            button.pack(side="left", padx=3)
        panel.protocol("WM_DELETE_WINDOW", close)
        if auto:
            start(cli=True, authorized=allow_insecure)

    def _build_ui(self) -> None:
        tk = self.tk

        # ---- Top Slim Capsule Header ----
        top = tk.Frame(self.root, bg=PANEL, padx=10, pady=6, highlightbackground=BORDER, highlightthickness=1)
        top.pack(fill="x")

        self.brand = tk.Label(top, text="✦ Freefall", bg=PANEL, fg=ACCENT, font=("Microsoft YaHei UI", 10, "bold"))
        self.brand.pack(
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
        self.reset_btn = tk.Button(top, text="解除急停锁存", command=self._reset_estop, bg=BTN_BG, fg=WARN)
        self.remote_btn = tk.Button(top, text="手机遥控", command=self._open_remote, bg=BTN_BG, fg=FG)
        self.remote_btn.pack(side="right", padx=4)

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

        self.mcp_btn = tk.Button(
            top,
            text="🔌 MCP",
            command=self._open_mcp_center,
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
        self.mcp_btn.pack(side="right", padx=(0, 4))

        self.model_btn = tk.Button(
            top,
            text="⚙️ 模型",
            command=self._open_model_settings,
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
        self.model_btn.pack(side="right", padx=(0, 4))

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
        self.live_chk.configure(state="disabled" if self.guide_mode_var.get() else "normal")
        tk.Checkbutton(strip, text="🧭 引导模式(只指路)", variable=self.guide_mode_var,
                       command=self._on_toggle_guide, bg=BG, fg=ACCENT, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG,
                       font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 8))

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
        for key, label in (("planner", "规划"), ("chat", "对话"), ("codex", "Codex"), ("antigravity", "反重力")):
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
            ("🔌 MCP 中心", self._open_mcp_center),
            ("⚙️ 模型设置", self._open_model_settings),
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

        self._append_log("Freefall Windows 悬浮胶囊已就绪：按 F8 全局一键语音，本地快车道 <50ms 秒执行，支持全平台模型 API 与通用 MCP 控屏。\n", "accent")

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
            planner_spec = self.cfg.planner_provider or "自动"
            vision_spec = self.cfg.vision_provider or "关闭"
            tk.Label(
                self.opt_frame,
                text=f"离线快车道优先（盘符/快捷方式/UIA/WinRT）；当前规划：{planner_spec} · 视觉回退：{vision_spec} · MCP：{self._mcp_mode}",
                bg=CARD,
                fg=MUTED,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left")
        elif t == "llm":
            chat_spec = self.cfg.chat_provider or self.cfg.planner_provider or "deepseek:deepseek-chat"
            tk.Label(
                self.opt_frame,
                text=f"通用对话（回答问题，不操作桌面）· 当前模型：{chat_spec}",
                bg=CARD,
                fg=FG,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left")
            tk.Button(
                self.opt_frame, text="切换模型", command=self._open_model_settings,
                bg=BTN_BG, fg=ACCENT, relief="flat", padx=8, font=("Microsoft YaHei UI", 8, "bold"),
                cursor="hand2",
            ).pack(side="right")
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

    def _set_toast(self, text: str, fg: str) -> None:
        now = time.monotonic()
        if fg in (ERR, WARN):
            self._toast_until = now + 2.2
        elif now < getattr(self, "_toast_until", 0):
            return
        state = (text, fg)
        if state == self._last_toast_state:
            return
        self._last_toast_state = state
        self.toast_label.configure(text=text, fg=fg)

    def _set_interim_preview(self, text: str, is_final: bool) -> None:
        clean = (text or "").strip()
        if is_final:
            self._interim_active = False
            self.prompt_entry.configure(fg=FG, font=("Microsoft YaHei UI", 11))
            if clean:
                self.prompt_entry.delete(0, "end")
                self.prompt_entry.insert(0, clean)
            return
        if not self._voice_listening or not clean:
            return
        display = f"…{clean[-18:]}" if len(clean) > 18 else clean
        self._interim_active = True
        self.prompt_entry.configure(fg=MUTED, font=("Microsoft YaHei UI", 11, "italic"))
        self.prompt_entry.delete(0, "end")
        self.prompt_entry.insert(0, display)
        self._set_toast(f"🎤 实时识别：{display}", OK)

    def _clear_interim_preview(self) -> None:
        if self._interim_active:
            self._interim_active = False
            self.prompt_entry.delete(0, "end")
        self.prompt_entry.configure(fg=FG, font=("Microsoft YaHei UI", 11))

    @staticmethod
    def _format_metrics_badge(
        voice_metrics: VoiceMetrics | None,
        res: AgentResult,
    ) -> str:
        parts: list[str] = []
        exec_ms = res.duration_sec * 1000.0
        asr_ms = voice_metrics.asr_ms if voice_metrics is not None else 0.0
        if asr_ms > 0:
            parts.append(f"ASR {asr_ms:.0f}")
        ocr_ms = float(res.meta.get("ocr_ms") or 0.0)
        if ocr_ms > 0 or res.meta.get("ocr"):
            tier_raw = str(res.meta.get("tier") or "")
            if res.meta.get("cache_hit"):
                parts.append(f"OCR {ocr_ms:.0f}·Cache")
            elif tier_raw.startswith("winrt"):
                parts.append(f"OCR {ocr_ms:.0f}·WinRT")
            elif tier_raw.startswith("rapid"):
                parts.append(f"OCR {ocr_ms:.0f}·Rapid")
            else:
                parts.append(f"OCR {ocr_ms:.0f}")
        elif res.meta.get("instant"):
            parts.append("快车道")
        click_ms = float(res.meta.get("click_ms") or 0.0)
        if click_ms > 0:
            parts.append(f"点 {click_ms:.0f}")
        if voice_metrics is not None and voice_metrics.early_stopped:
            parts.append("Early")
        total_ms = exec_ms + asr_ms
        if not parts:
            return f"{res.duration_sec:.2f}s"
        return f"⚡ {total_ms:.0f}ms ({' · '.join(parts)})"

    def _restart_as_admin(self) -> None:
        self._set_toast("🛡️ 正在请求 Windows 管理员权限（请在 UAC 弹窗点「是」）...", ACCENT)
        self.hotkey.stop()
        self.voice_engine.stop_warm_mic()
        if relaunch_as_admin(self.workspace):
            self._on_close()
        else:
            if not self.hotkey.active:
                self.hotkey.start()
            self._set_toast("已取消管理员授权 · 控制游戏启动器需要管理员模式", WARN)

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

    def _schedule_continuous_rearm(self, delay_ms: int = 90) -> None:
        self._cancel_rearm()
        if not self.continuous_voice_var.get():
            return

        def _fire() -> None:
            self._continuous_rearm_id = None
            if self.continuous_voice_var.get() and not self._voice_listening and not self.running:
                self.voice_engine.flush_warm_mic(mute_ms=60)
                self._start_voice_listen(continuous=True, silent_cue=True)

        self._continuous_rearm_id = self.root.after(delay_ms, _fire)

    def _on_toggle_continuous(self) -> None:
        self._cancel_rearm()
        if self.continuous_voice_var.get():
            self.voice_autosend_var.set(True)
            self._append_log("[语音] 已开启「连续听令」模式（常驻热麦 + 90ms 零聋窗）：说完一句自动执行并立刻听下一句；说「停止监听」退出。\n", "accent")
            self._set_toast("🔁 连续听令已开启 · 热麦待命，直接说话即可连跑（说「停止监听」退出）", OK)
            if not self._voice_listening and not self.running:
                self._start_voice_listen(continuous=True, silent_cue=False)
        else:
            if self._voice_listening:
                self.voice_engine.stop_listening()
            self._clear_interim_preview()
            self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
            self._set_toast("已退出连续听令 · 按 F8 单次语音", MUTED)

    def _voice_input(self) -> None:
        if self._paused:
            self.request_resume("desktop")
            return
        # Toggle: pressing F8 while already listening finishes current utterance immediately and transcribes!
        if self._voice_listening:
            self.voice_engine.stop_listening()
            self._set_toast("⏳ 正在本地识别语音...", ACCENT)
            return
        self._cancel_rearm()
        self._start_voice_listen(continuous=self.continuous_voice_var.get(), silent_cue=False)

    def _clear_guide(self, event=None) -> None:
        self._guide_generation += 1
        self.guide_overlay.clear()

    def _on_toggle_guide(self) -> None:
        enabled = self.guide_mode_var.get()
        self._clear_guide()
        if enabled and self.killswitch is not None:
            self.killswitch.trigger("引导模式已开启")
        if not enabled and self.cfg.mode == "guide":
            self.cfg.mode = "act"  # session override only
        self.live_chk.configure(state="disabled" if enabled else "normal")
        self._set_toast("🧭 引导模式，只指路" if enabled else "已关闭引导模式", ACCENT)

    def _on_voice_escape(self) -> None:
        # Hook thread: signal immediately, leave Tk operations to the UI queue.
        FreefallWindowsApp._signal_stop(self, "Esc pressed twice")
        self.ui_queue.put(("voice_escape", None))

    def _start_voice_listen(self, *, continuous: bool = False, silent_cue: bool = False) -> None:
        if self._voice_listening:
            return
        if self._paused or self._estop_latched:
            self._set_toast("请先解除急停锁存" if self._estop_latched else "监听已暂停", WARN)
            return
        # Direct in-app microphone capture (WarmMicStream + SenseVoice local ONNX / offline SAPI fallback):
        # works in Administrator mode and never steals focus from games!
        self._voice_generation += 1
        generation = self._voice_generation
        cancel_prefetch()
        self._voice_listening = True
        self._voice_last_level_t = 0.0
        self._last_voice_metrics = None
        if continuous:
            self.mic_btn.configure(text="🔁 连续聆听中", bg="#7a2c1c", fg="#ffe5b4", activebackground="#993824")
            self._set_toast("🔁 连续听令中 · 直接说话（支持实时预览与短口令早停）", OK)
        else:
            self.mic_btn.configure(text="🔴 聆听中(再按F8)", bg="#6c2230", fg="#ffffff", activebackground="#8a2b3d")
            self._set_toast(
                "🎤 请说话...（可边执行边排队，说完自动执行）" if self.running else "🎤 请说话...（热麦秒开·不抢游戏焦点）",
                OK,
            )
        if not silent_cue:
            beep_cue(True)

        def _on_level(level: float, speaking: bool) -> None:
            now = time.monotonic()
            if now - self._voice_last_level_t >= 0.08:
                self._voice_last_level_t = now
                self.ui_queue.put(("voice_level", (level, speaking)))

        def _on_interim(text: str, is_final: bool, elapsed_ms: float) -> None:
            if generation == self._voice_generation:
                self.ui_queue.put(("interim", (text, is_final, elapsed_ms), generation))

        self._ensure_voice_monitor()

        def _listen_worker() -> None:
            try:
                warm = self.voice_engine.ensure_warm_mic(cancelled=lambda: self._closing)
                if generation != self._voice_generation:
                    return
                vres = self.voice_engine.listen_once(
                    initial_silence_s=45.0 if continuous else 6.5,
                    end_silence_s=DEFAULT_END_SILENCE_S,
                    early_stop_silence_s=DEFAULT_EARLY_STOP_SILENCE_S,
                    max_record_s=16.0,
                    on_level=_on_level,
                    on_speech_start=lambda: not self.guide_overlay.visible and prefetch_active_window_ocr(
                        cancelled=lambda: generation != self._voice_generation),
                    on_interim=_on_interim,
                    fast_command_matcher=is_complete_fast_command,
                    warm_stream=warm,
                    replay_pre_roll=(not continuous),
                )
            except Exception as exc:
                vres = VoiceResult(ok=False, engine="error", error=f"语音识别异常：{exc}")
            if not continuous:
                beep_cue(False)
            self.ui_queue.put(("voice_done", vres, generation))

        threading.Thread(target=_listen_worker, name="freefall-voice-listen", daemon=True).start()

    def _ensure_voice_monitor(self):
        if self._voice_monitor is not None or sys.platform != "win32":
            return
        from .act.interrupt import UserInputMonitor
        monitor = UserInputMonitor(KillSwitch(), on_kill=self._on_voice_escape)
        self._voice_monitor = monitor

        def start_monitor():
            monitor.start()
            if self._voice_monitor is not monitor:
                monitor.stop()
            elif monitor.error:
                self.ui_queue.put(("log", (f"Esc×2 监听不可用：{monitor.error}\n", "warn")))

        threading.Thread(target=start_monitor, name="voice-escape", daemon=True).start()

    def _on_voice_done(self, vres: VoiceResult) -> None:
        self._voice_listening = False
        self._clear_interim_preview()
        in_cont = self.continuous_voice_var.get()
        if (not vres.ok or not vres.text or is_stop_voice_command(vres.text)
                or (in_cont and is_filler_noise(vres.text))):
            cancel_prefetch()
        if in_cont:
            self.mic_btn.configure(text="🔁 连续待命", bg="#3d3518", fg=ACCENT, activebackground="#524720")
        else:
            self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")

        if vres.ok and vres.text:
            if is_session_cancel(vres.text):
                self._emergency_stop()
                return
            if is_stop_voice_command(vres.text):
                self.controller.cancel_session()
                self.continuous_voice_var.set(False)
                self._cancel_rearm()
                self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
                self._set_toast(f"🛑 收到「{vres.text}」，已关闭连续听令", WARN)
                self._append_log(f"[语音] 收到停止口令「{vres.text}」，已退出连续听令模式。\n", "warn")
                beep_cue(False)
                return
            if in_cont and is_filler_noise(vres.text):
                self._schedule_continuous_rearm(90)
                return
            self._last_voice_metrics = vres.metrics
            self.prompt_entry.delete(0, "end")
            self.prompt_entry.insert(0, vres.text)
            m = vres.metrics
            early_tag = " · Early早停" if (m and m.early_stopped) else ""
            cold_tag = f" · 冷启{m.cold_start_ms:.0f}ms" if (m and m.cold_start_ms > 0) else ""
            self._append_log(
                f"[语音 | {vres.engine} | 录音{vres.audio_sec:.1f}s · ASR {vres.infer_sec * 1000:.0f}ms{early_tag}{cold_tag}] {vres.text}\n",
                "ok",
            )
            if self.voice_autosend_var.get() or in_cont:
                self._submit(voice_input=True)
            else:
                self._set_toast(f"🎤 识别到：{vres.text[:28]}（按回车执行）", OK)
        else:
            err = vres.error or "未识别到语音"
            if in_cont:
                if "麦克风录音失败" in err or "异常" in err:
                    self.continuous_voice_var.set(False)
                    self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
                    self._set_toast(f"🎤 {err[:46]}", ERR)
                    self._append_log(f"[语音错误] {err}\n", "err")
                else:
                    # Normal silence timeout in continuous loop -> quietly stay armed
                    self._schedule_continuous_rearm(90)
            else:
                self._set_toast(f"🎤 {err[:46]}", WARN)
                self._append_log(f"[语音] {err}\n", "warn")

    def _emergency_stop(self) -> None:
        self._signal_stop("急停")
        threading.Thread(target=self.voice_engine.stop_listening, daemon=True).start()
        self.controller.memory.clear()
        cancel_prefetch()
        self.reset_btn.pack(side="right", before=self.remote_btn)
        self._clear_guide()
        self._cancel_rearm()
        self.continuous_voice_var.set(False)
        dropped = len(self.task_queue)
        self.task_queue.clear()
        self._voice_listening = False
        self._clear_interim_preview()
        self.mic_btn.configure(text="🎤 F8 开说", bg="#1d4438", fg=OK, activebackground="#265949")
        if self.killswitch is not None:
            extra = f"（已清空 {dropped} 条排队任务）" if dropped else ""
            self._set_toast(f"🛑 已急停，正在释放键鼠...{extra}", ERR)
            self._append_log(f"[急停] 已触发安全急停{extra}。\n", "err")
        else:
            self._set_toast("🛑 已停止语音监听并清空队列", MUTED)

    def _submit(self, *, voice_input: bool = False) -> None:
        if self._estop_latched or (voice_input and self._paused):
            self._set_toast("请先解除急停锁存" if self._estop_latched else "监听已暂停", WARN)
            return
        self._clear_guide()
        prompt = self.prompt_entry.get().strip()
        if not prompt:
            return
        self.prompt_entry.delete(0, "end")

        if is_session_cancel(prompt):
            self._emergency_stop()
            return
        raw_target = self.target_var.get()
        try:
            steps = split_local_steps(prompt)
        except TooManySteps:
            self._set_toast("invalid_command · 连发最多 5 步", WARN)
            return
        chosen = raw_target
        if chosen == "auto":
            chosen = "screen" if len(steps) > 1 else self.controller.classify_target(prompt)

        # Non-blocking FIFO queue: accept follow-up voice/text commands while current task is running!
        if self.running:
            self.task_queue.append((chosen, prompt, voice_input))
            qlen = len(self.task_queue)
            self.send_btn.configure(text=f"执行中(队列+{qlen})")
            self.toast_label.configure(text=f"📋 已排队(待执行 {qlen} 条)：{prompt[:24]}", fg=ACCENT)
            stamp = time.strftime("%H:%M:%S")
            self._append_log(f"[{stamp}] [排队 #{qlen}] [{chosen}] {prompt}\n", "meta")
            return

        self._start_task(chosen, prompt, voice_input)

    def _start_task(self, chosen: str, prompt: str, voice_input: bool = False, *,
                    remote_switch: KillSwitch | None = None) -> None:
        self._clear_guide()
        self._cancel_rearm()
        guide = self.guide_mode_var.get()
        steps = split_local_steps(prompt) if chosen == "screen" or guide else [prompt]
        cancel = threading.Event() if len(steps) > 1 else None
        if cancel is not None:
            if remote_switch is None:
                self._ensure_voice_monitor()
            # A guide request must keep every step non-acting.
            guide = guide or any(
                (intent := match(step)) and intent.kind in {"guide_mode", "guide_target"}
                for step in steps
            )
        ks = remote_switch or (KillSwitch() if chosen == "screen" or guide else None)
        with self._command_lock:
            if remote_switch is not None:
                # Recheck after UI preparation, before claiming the task slot.
                if remote_switch is not self._remote_switch:
                    return
                blocked = self._remote_blocker(remote_switch)
                if blocked:
                    self._last_command = blocked
                    self._busy = False
                    self._remote_switch = None
                    return
                self._last_command = "running"
            elif self._estop_latched or (voice_input and self._paused):
                return
            elif self._busy:
                self._set_toast("已有任务排队", WARN)
                return
            # A fresh tuple also distinguishes tasks with two None handles.
            self._active_task = owner = (ks, cancel)
            self._step_cancel = cancel
            self._busy = remote_switch is not None or cancel is not None
            generation = self._voice_generation
            self.running = True
            self.killswitch = ks
        q_suffix = f"(队列+{len(self.task_queue)})" if self.task_queue else ""
        self.send_btn.configure(state="disabled", text=f"执行中{q_suffix}")
        self._toast_until = 0.0
        self._set_toast(f"⚡ 执行中 [{chosen}]：{prompt[:26]}", ACCENT)
        stamp = time.strftime("%H:%M:%S")
        self._append_log(f"[{stamp}] >>> [{chosen}] {prompt}\n", "accent")

        guide_generation = self._guide_generation
        live = self.screen_live_var.get() and not guide
        try:
            rx = float(self.root.winfo_rootx())
            ry = float(self.root.winfo_rooty())
            rw = float(self.root.winfo_width())
            rh = float(self.root.winfo_height())
            exclude_rect: tuple[float, float, float, float] | None = (rx - 10, ry - 40, rx + rw + 10, ry + rh + 10)
        except Exception:
            exclude_rect = None

        cwd = self.codex_cwd_var.get().strip() or self.workspace
        sandbox = self.codex_sandbox_var.get()
        model = self.ds_model_var.get()
        auto_send = self.agy_autosend_var.get()

        def _dispatch(step, index):
            return self.controller.dispatch(
                chosen,
                step,
                ocr_wait_s=12.0 if index else 0.0,
                cwd=cwd, sandbox=sandbox, deepseek_model=model,
                live=live, guide=guide, voice_input=voice_input,
                on_guide=lambda ann: self.ui_queue.put(("guide_show", ann, guide_generation)),
                auto_send_agy_ui=auto_send,
                on_log=lambda line: self.ui_queue.put(("log", (f"  | {line}\n", "meta"))),
                killswitch=ks,
                voice_cancelled=lambda: generation != self._voice_generation,
                exclude_rect=exclude_rect,
            )

        def _run_steps() -> AgentResult:
            if cancel is None:
                if remote_switch is not None and remote_switch.stopped:
                    raise InterruptedError("remote command cancelled")
                return _dispatch(prompt, 0)

            def cancelled():
                return cancel.is_set() or ks.stopped or generation != self._voice_generation

            for index, step in enumerate(steps):
                # Stop wakes the event immediately. Poll other cancellation sources every 50 ms.
                for _ in range(0, 350 if index else 0, 50):
                    if cancelled() or cancel.wait(0.05):
                        break
                if cancelled():
                    ks.trigger("连发已取消")
                    return AgentResult(target=chosen, ok=False, channel="instant-chain",
                                       error="连发已取消", meta={"cancelled": True})
                result = _dispatch(step, index)
                if not result.ok:
                    return result
            return result

        def _worker() -> None:
            try:
                res = _run_steps()
            except Exception as exc:
                res = AgentResult(
                    target=chosen,
                    ok=False,
                    channel="worker-error",
                    error=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()[-400:]}",
                )
            self.ui_queue.put(("done", _TaskResult(res, owner)))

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
        """Poll once, but never let one bad event kill the polling chain.

        A handler exception used to escape before ``after`` was rescheduled,
        leaving the window alive but permanently deaf (P0-2). The offending
        event is already dequeued, so dropping it and rescheduling in
        ``finally`` keeps hotkeys/voice/remote events flowing; remaining
        queued events are picked up on the next 16ms tick.
        """
        self._poll_id = None
        if getattr(self, "_closing", False):
            return
        try:
            self._poll_queue_once()
            self._poll_error_streak = 0
        except Exception:
            streak = getattr(self, "_poll_error_streak", 0) + 1
            self._poll_error_streak = streak
            # Log the first failure (and every 50th) so a producer flooding
            # bad events cannot flood the log either.
            if streak == 1 or streak % 50 == 0:
                _LOG.exception("UI queue handler failed (streak=%d); event dropped", streak)
        finally:
            if not getattr(self, "_closing", False):
                try:
                    self._poll_id = self.root.after(16, self._poll_queue)
                except Exception:
                    # Root already destroyed (shutdown race): nothing left
                    # to poll for, and raising here would only crash Tk's
                    # callback machinery.
                    _LOG.debug("UI poll reschedule skipped; root gone", exc_info=True)

    def _poll_queue_once(self) -> None:
        # During model preparation, voice_ready publishes the result once.
        if (getattr(self, "_model_lock", None) and not self._model_lock.locked()
                and self.voice_engine.fallback_reason
                and self.voice_engine.fallback_reason != self._model_warning):
            self._model_status(startup=True)
        latest_level: tuple[float, bool] | None = None
        latest_interim: tuple[str, bool, int] | None = None
        processed = 0
        try:
            while processed < 20:
                item = self.ui_queue.get_nowait()
                processed += 1
                kind = item[0]
                if kind == "voice_level":
                    latest_level = item[1]
                    continue
                if kind == "interim":
                    # A previous recording can finish while the next one is
                    # starting. Validate queued callbacks again at display time.
                    if (len(item) == 3 and item[2] == self._voice_generation
                            and self._voice_listening
                            and item[2] != getattr(self, "_voice_final_generation", None)):
                        text, final, _ = item[1]
                        if final:
                            self._voice_final_generation = item[2]
                        latest_interim = (text, final, item[2])
                    continue
                payload = item[1] if len(item) >= 2 else None
                if kind == "remote_authenticated":
                    if payload is self.remote_server and self._remote_panel is not None:
                        self._remote_panel.hide_qr()
                        self._remote_panel.withdraw()
                elif kind == "remote_command":
                    self._run_remote_command(*payload)
                elif kind == "guide_show":
                    if len(item) == 2 or item[2] == self._guide_generation:
                        try:
                            self.guide_overlay.show(payload)
                        except (OSError, ValueError, self.tk.TclError) as exc:
                            self._append_log(f"引导框显示失败：{exc}\n", "err")
                elif kind == "guide_clear":
                    self._clear_guide()
                elif kind == "hotkey_voice":
                    self._voice_input()
                elif kind == "mic_devices":
                    dialog, devices = payload
                    dialog.set_devices(devices, self._mic_switching)
                elif kind == "mic_switched":
                    self._finish_mic_switch(*payload)
                elif kind == "model_progress":
                    stage = {"downloading": "⬇️ 正在下载本地语音模型", "extracting": "正在解压模型",
                             "verifying": "正在校验模型", "done": "正在加载语音模型",
                             "error": "模型源失败，尝试备用源"}.get(
                                 payload.stage, "正在准备本地语音模型")
                    status = f"{stage} {payload.percent:.0f}% ({payload.source})"
                    if not self._voice_listening and not self.running:
                        self._set_toast(status, ACCENT)
                    if payload.stage != "downloading" or int(payload.percent) % 10 == 0:
                        self._append_log(status + "\n", "info")
                elif kind == "model_retry":
                    self._toast_until = 0
                    self._set_toast("正在下载本地模型…", ACCENT)
                    if self._tray:
                        prefix = "低精度备用 · " if self._model_warning else ""
                        self._tray.update(prefix + "正在下载本地模型…")
                elif kind == "voice_ready":
                    # Duplicate delivery must not raise "release unlocked
                    # lock" and take the polling chain down with it.
                    if self._model_lock.locked():
                        self._model_lock.release()
                    self._model_status(payload)
                elif kind == "pause_listening":
                    self._cancel_rearm()
                    self._voice_listening = False
                    self._clear_interim_preview()
                    self.mic_btn.configure(text="F8 恢复监听")
                    self._set_toast("监听已暂停", WARN)
                elif kind == "resume_listening":
                    if not self._paused and not self._estop_latched:
                        self.mic_btn.configure(text="🎤 F8 开说")
                        self._set_toast("已恢复监听", OK)
                        self._schedule_continuous_rearm()
                elif kind == "voice_escape":
                    self._emergency_stop()
                elif kind == "voice_done":
                    if item[2] != self._voice_generation:
                        continue
                    self._voice_final_generation = item[2]
                    latest_level = None
                    latest_interim = None
                    self._on_voice_done(payload)
                elif kind == "metrics":
                    if isinstance(payload, dict) and not self._voice_listening:
                        tot = float(payload.get("total_ms") or 0.0)
                        asr = float(payload.get("asr_ms") or 0.0)
                        ocr = float(payload.get("ocr_ms") or 0.0)
                        tier = str(payload.get("tier") or "")
                        early = " · Early" if payload.get("early_stopped") else ""
                        self._set_toast(f"⚡ {tot:.0f}ms (ASR {asr:.0f} · OCR {ocr:.0f} {tier}{early})", OK)
                elif kind == "log":
                    text, tag = payload
                    self._append_log(text, tag)
                    clean = text.strip().lstrip("| ").strip()
                    if clean:
                        self._set_toast(clean[:48], MUTED)
                elif kind == "status":
                    self._apply_status(payload)
                elif kind == "done":
                    self._on_done(payload)
        except queue.Empty:
            pass

        # Read key state without consuming Esc or replacing the double-Esc hook.
        if self.guide_overlay.visible and sys.platform == "win32" and ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:
            self._clear_guide()
        if (self._voice_monitor is not None and self.remote_server is None and not self._voice_listening
                and not self.running and not self.continuous_voice_var.get()
                and not self.controller.memory.snapshot()):
            monitor, self._voice_monitor = self._voice_monitor, None
            threading.Thread(target=monitor.stop, daemon=True).start()

        if (latest_interim is not None and latest_interim[2] == self._voice_generation
                and self._voice_listening):
            self._set_interim_preview(latest_interim[0], latest_interim[1])
        elif latest_level is not None and self._voice_listening and not self._interim_active:
            level, speaking = latest_level
            bars = max(1, min(6, int(round(level * 6))))
            meter = "█" * bars + "░" * (6 - bars)
            prefix = "🎤 已听到声音(说完自动执行)" if speaking else "🎤 等待说话(热麦秒响应)"
            self._set_toast(f"{prefix}  {meter}", OK if speaking else ACCENT)

    def _apply_status(self, st: dict[str, Any]) -> None:
        p = st.get("planner") or {}
        if "planner" in self.status_labels:
            pspec = p.get("spec") or "未配置"
            p_ok = bool(p.get("ready"))
            self.status_labels["planner"].configure(
                text=f"● 规划: {pspec.split(':')[0]}{'✓' if p_ok else '(未配Key)'}",
                fg=OK if p_ok else WARN,
            )
        ch = st.get("chat") or {}
        if "chat" in self.status_labels:
            cspec = ch.get("spec") or "未配置"
            c_ok = bool(ch.get("ready"))
            self.status_labels["chat"].configure(
                text=f"● 对话: {cspec.split(':')[0]}{'✓' if c_ok else '(未配Key)'}",
                fg=OK if c_ok else WARN,
            )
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
        if "deepseek" in self.status_labels and "deepseek" in st:
            d = st["deepseek"]
            self.status_labels["deepseek"].configure(
                text="● DeepSeek: 就绪" if d["ready"] else "● DeepSeek: 未配Key",
                fg=OK if d["ready"] else ERR,
            )

    def _on_done(self, res: _TaskResult) -> None:
        ks, cancel = res.owner
        with self._command_lock:
            if self._active_task is not res.owner:
                return
            if not (self.killswitch is ks or self._step_cancel is cancel):
                return
            if self._remote_switch is not None and self._remote_switch is not ks:
                return
            self._active_task = None
            was_stopped = bool(self.killswitch is not None and self.killswitch.stopped)
            if self.killswitch is not None and self.killswitch is self._remote_switch:
                self._last_command = "cancelled" if was_stopped else "completed" if res.ok else "failed"
            self._remote_switch = None
            self._busy = False
            self._step_cancel = None
            self.running = False
            self.killswitch = None
        if self.controller.memory.snapshot():
            self._ensure_voice_monitor()
        self.send_btn.configure(state="normal", text="▶ 执行")
        voice_metrics = self._last_voice_metrics
        self._last_voice_metrics = None
        badge = self._format_metrics_badge(voice_metrics, res)
        brief = (res.output or res.error or "").splitlines()[0][:34]
        prefix = "✅" if res.ok else "❌"
        self._set_toast(
            f"{prefix} {badge} · {brief}",
            OK if res.ok else ERR,
        )
        header = f"[{'成功' if res.ok else '失败'} | {res.target} | {res.model or res.channel} | {badge}]\n"
        mode = res.meta.get("guide_mode")
        if mode in {"on", "off"} and not was_stopped:
            self.guide_mode_var.set(mode == "on")
            self._on_toggle_guide()
        self._append_log(header, "ok" if res.ok else "err")
        if res.output:
            self._append_log(res.output.rstrip() + "\n", "")
        if res.error:
            self._append_log(f"错误: {res.error}\n", "err")
        self._append_log("-" * 52 + "\n", "meta")
        # Auto-expand drawer for long non-instant answers (e.g. Codex coding / LLM chat)
        if not self.expanded and res.target in ("codex", "deepseek", "llm") and len(res.output or "") > 60:
            self._toggle_expand()
        # One-click UAC elevation prompt when Windows UIPI blocked clicking an elevated game/app
        if not res.ok and not res.meta.get("guide") and res.meta.get("uipi_blocked") and not self.is_admin:
            self.task_queue.clear()
            self.continuous_voice_var.set(False)
            win_title = res.meta.get("target_window") or "目标游戏窗口"
            self._set_toast(
                f"🛡️ 「{win_title}」需要管理员权限，请点右上角【管理员重启】",
                WARN,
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
        if self._estop_latched:
            return
        if not was_stopped and self.task_queue:
            self._start_task(*self.task_queue.popleft())
            return
        # Flush any click/beep echo frames (with 80ms acoustic mute gate) and re-arm continuous loop quickly
        if not was_stopped and self.continuous_voice_var.get() and not self._voice_listening:
            self.voice_engine.flush_warm_mic(mute_ms=80)
            self._schedule_continuous_rearm(90)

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

    def _open_model_settings(self) -> None:
        from .win_dialogs import ModelSettingsDialog

        if self._settings and not self._settings.audio_stop.is_set():
            self._settings.win.lift()
            return
        dialog = self._settings = ModelSettingsDialog(
            self.root, self.cfg, voice_engine=self.voice_engine, on_switch=self._switch_mic,
            on_paraformer_ready=self._activate_paraformer,
            on_saved=self._on_model_config_saved,
        )

        def _monitor():
            devices = self.voice_engine.list_input_devices()
            stop = dialog.audio_stop
            if stop.is_set():
                return
            self.ui_queue.put(("mic_devices", (dialog, devices)))
            if devices:
                self.voice_engine.monitor_input(stop)

        threading.Thread(target=_monitor, name="freefall-mic-meter", daemon=True).start()

    def _switch_mic(self, device):
        if self._mic_switching or self._closing:
            return
        self._mic_switching = True

        def _worker():
            try:
                ok = self.voice_engine.switch_input_device(device)
                info = self.voice_engine.get_audio_telemetry()
                result = (ok, device, info["active_device"], info["last_switch_error"])
            except Exception as exc:
                result = (False, device, None, str(exc))
            if self._closing:
                self.voice_engine.stop_warm_mic()
            else:
                self.ui_queue.put(("mic_switched", result))

        threading.Thread(target=_worker, name="freefall-mic-switch", daemon=True).start()

    def _finish_mic_switch(self, ok, device, active, error):
        from .win_dialogs import microphone_error

        self._mic_switching = False
        if ok:
            self.cfg.mic_device = device
            message, color = "麦克风已切换", OK
            try:
                save_user_config({"mic_device": device})
            except Exception as exc:
                message, color = f"麦克风已切换，保存失败：{redact(str(exc))}", WARN
        else:
            device = active
            reason = microphone_error(error or "无法打开麦克风")
            if active is not None:
                message, color = f"已回退默认：{reason}", WARN
            else:
                message, color = f"切换失败：{reason}", ERR
        if self._settings:
            self._settings.finish_switch(device, message, color)
        self._set_toast(message, color)

    def _activate_paraformer(self) -> None:
        save_user_config({"stt_engine": "local_accurate"})
        self.cfg.stt_engine = "local_accurate"
        self._switch_stt_async()

    def _switch_stt_async(self) -> None:
        cfg = self.cfg

        def worker():
            # Never wait for in-flight inference on Tk. Skip superseded saves.
            with self._stt_switch_lock:
                if not self._closing and cfg is self.cfg:
                    self.voice_engine.switch_stt_engine(cfg)

        threading.Thread(target=worker, name="freefall-stt-switch", daemon=True).start()

    def _on_model_config_saved(self, new_cfg: Config) -> None:
        self.cfg = new_cfg
        self._switch_stt_async()
        self.controller.config = new_cfg
        self.controller.kernel.config = new_cfg
        self._refresh_options_bar()
        self._refresh_status_async()
        self._set_toast("✅ 模型配置已保存并生效", OK)
        self._append_log(
            f"[设置] 模型已更新：规划={new_cfg.planner_provider or '自动'} · "
            f"视觉={new_cfg.vision_provider or '关闭'} · 对话={new_cfg.chat_provider or '自动'}\n",
            "ok",
        )

    def _open_mcp_center(self) -> None:
        from .win_dialogs import McpCenterDialog

        McpCenterDialog(
            self.root,
            bridge_enabled=self._mcp_bridge is not None,
            mcp_mode=self._mcp_mode,
            on_bridge_toggle=self._set_gui_bridge_enabled,
            on_mode_change=self._set_mcp_mode,
            on_copied=lambda label, content: (
                self._set_toast(f"🔌 {label} MCP 配置已复制", OK),
                self._append_log(f"[MCP 配置已复制 | {label}]\n{content}\n", "ok"),
            ),
        )

    def _set_mcp_mode(self, mode: str) -> None:
        if mode not in ("dry-run", "guide", "live"):
            return
        self._mcp_mode = mode
        self._refresh_options_bar()
        self._append_log(f"[MCP] 本地协同桥权限已切换为：{mode}\n", "warn" if mode == "live" else "accent")

    def _set_gui_bridge_enabled(self, enabled: bool) -> bool:
        if enabled:
            return self._start_gui_bridge()
        self._stop_gui_bridge()
        return False

    def _start_gui_bridge(self, path: Path | None = None) -> bool:
        if self._mcp_bridge is not None:
            return True
        try:
            server = GuiBridgeServer(self._handle_bridge_request, path=path).start()
        except Exception as exc:
            self._append_log(f"[MCP] 本地协同桥启动失败：{redact(str(exc))}\n", "warn")
            return False
        self._mcp_bridge = server
        self._append_log(f"[MCP] 本地 GUI 协同桥已就绪 (127.0.0.1:{server.port} · 模式={self._mcp_mode})\n", "ok")
        return True

    def _stop_gui_bridge(self) -> None:
        server, self._mcp_bridge = self._mcp_bridge, None
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass

    def _handle_bridge_request(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        """Thread-safe GUI bridge request handler (runs off the Tk main thread).

        NEVER accesses Tk widgets or Tk variables directly; all UI updates go via `self.ui_queue`.
        """
        import asyncio

        if op == "stop":
            ks = getattr(self, "_bridge_killswitch", None)
            if ks is not None:
                ks.trigger("mcp_stop")
            if getattr(self, "killswitch", None) is not None:
                self.killswitch.trigger("mcp_stop")
            self.controller.cancel_session()
            self.ui_queue.put(("voice_escape", None))
            return {"ok": True, "stopped": True}

        if op == "guide_highlight":
            try:
                raw_x, raw_y, raw_w, raw_h = args["x"], args["y"], args["w"], args["h"]
                if any(isinstance(v, bool) for v in (raw_x, raw_y, raw_w, raw_h)):
                    raise ValueError("bool_coord")
                x, y, w, h = int(raw_x), int(raw_y), int(raw_w), int(raw_h)
                duration_s = float(args.get("duration_s", 4.0))
                label = redact(str(args.get("label", "")))[:120]
            except (KeyError, TypeError, ValueError):
                return {"ok": False, "error": "invalid_highlight_args"}
            if w <= 0 or h <= 0 or not math.isfinite(duration_s) or not (0.0 < duration_s <= 60.0):
                return {"ok": False, "error": "invalid_highlight_bounds"}
            ann = GuideAnnotation(bbox=(x, y, x + w, y + h), hint=label, duration_s=duration_s)
            gen = getattr(self, "_guide_generation", 0)
            self.ui_queue.put(("guide_show", ann, gen))
            self.ui_queue.put(("log", (f"[MCP] 引导高亮：{label or '目标'} ({x},{y},{w}x{h})\n", "accent")))
            return {"ok": True, "acted": False, "shown_via_gui": True}

        if op == "observe_ocr":
            try:
                return WindowsMcpBackend._ocr(
                    hwnd=args.get("hwnd"),
                    use_prefetch=bool(args.get("use_prefetch", False)),
                    rapid_fallback=bool(args.get("rapid_fallback", False)),
                )
            except Exception as exc:
                return {"ok": False, "error": redact(str(exc))[:160]}

        if op == "list_desktop_icons":
            try:
                return WindowsMcpBackend._icons(
                    query=args.get("query"),
                    use_cache=bool(args.get("use_cache", True)),
                )
            except Exception as exc:
                return {"ok": False, "error": redact(str(exc))[:160]}

        if op in ("click_text", "open_target", "window_action", "click_anywhere"):
            mode = self._mcp_mode
            self.ui_queue.put(("log", (f"[MCP | {mode}] 收到请求：{op}\n", "meta")))
            with self._bridge_lock:
                if self._estop_latched:
                    return {"ok": False, "error": "estop_latched"}
                backend = WindowsMcpBackend(
                    self.cfg,
                    mode=mode,
                    allow_live=(mode == "live"),
                    controller=self.controller,
                )
                self._bridge_killswitch = backend.killswitch

                async def _inline_gui(gui_op: str, gui_args: dict[str, Any]):
                    if gui_op == "guide_highlight":
                        return self._handle_bridge_request(gui_op, gui_args)
                    return None

                backend._gui = _inline_gui
                try:
                    return asyncio.run(backend.call(op, **args))
                except Exception as exc:
                    return {"ok": False, "acted": False, "blocked": True, "error": redact(str(exc))[:160]}
                finally:
                    self._bridge_killswitch = None

        return {"ok": False, "error": "unsupported_bridge_op"}

    def _copy_mcp_snippet(self, client_id: str = "codex") -> None:
        data = mcp_snippets.render_client_snippet(client_id, mode=self._mcp_mode)
        set_windows_clipboard(data["content"])
        self.toast_label.configure(text=f"🔌 {data['label']} MCP 配置已复制", fg=OK)
        self._append_log(f"[MCP 配置已复制 | {data['label']}]\n{data['content']}\n", "ok")

    def _on_close(self) -> None:
        self._closing = True
        if getattr(self, "_tray", None):
            self._tray.close()
        self._stop_remote()
        if self._settings:
            self._settings._close()
        if self._poll_id is not None:
            self.root.after_cancel(self._poll_id)
            self._poll_id = None
        self._stop_gui_bridge()
        self.guide_overlay.destroy()
        self._voice_generation += 1
        self.controller.cancel_session()
        monitor, self._voice_monitor = self._voice_monitor, None
        if monitor is not None:
            monitor.stop()
        self._cancel_rearm()
        self.continuous_voice_var.set(False)
        self.task_queue.clear()

        def stop_audio():
            self.voice_engine.stop_listening()
            self.voice_engine.stop_warm_mic()

        audio = threading.Thread(target=stop_audio, daemon=True, name="freefall-stop-audio")
        audio.start()
        audio.join(timeout=0.15)
        self.hotkey.stop()
        if self.killswitch is not None:
            self.killswitch.trigger("window closed")
        self.root.destroy()

    def run(self) -> int:
        self.root.mainloop()
        return 0


def main(workspace: str | None = None, *, guide: bool = False, **remote_options) -> int:
    if sys.platform != "win32":
        print("freefall win is designed for Windows.", file=sys.stderr)
        return 2
    app = FreefallWindowsApp(workspace=workspace, guide=guide, **remote_options)
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
