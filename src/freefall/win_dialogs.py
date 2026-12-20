"""Windows GUI dialogs for multi-vendor Model Settings and MCP Center.

All Tk widget updates happen strictly on the Tk main thread.
API keys are never written to TOML; they are encrypted locally with Windows DPAPI.
"""
from __future__ import annotations

import asyncio
import queue
import threading
from dataclasses import replace
from typing import Any, Callable

from .agents.controller import set_windows_clipboard
from .config import Config, check_base_url, load_config, save_user_config, split_spec
from .mcp import snippets
from .providers import presets, structured
from .redact import redact
from .secrets import SecretStoreError, get_default_secret_store
from . import model_downloader, stt_engine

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

ROLE_META: tuple[tuple[str, str, str], ...] = (
    ("planner_provider", "控屏规划", "把指令拆成桌面操作"),
    ("vision_provider", "视觉回退", "找不到目标时，再看截图"),
    ("chat_provider", "通用对话", "回答问题，不操作桌面"),
)

MCP_MODE_META: tuple[tuple[str, str, str], ...] = (
    ("dry-run", "dry-run（推荐默认）", "只读演练，不点击、不输入"),
    ("guide", "guide（引导指路）", "只画金框，操作由你完成"),
    ("live", "live（允许实操）", "允许点击和输入，连按两次 Esc 急停"),
)


def format_ping_status(ok: bool, latency_ms: float, detail: str) -> tuple[str, str]:
    """Map ping_provider outcome to concise Chinese status copy and palette color."""
    if ok:
        return f"模型已响应，用时 {max(1, round(latency_ms))} 毫秒", OK
    low = (detail or "").lower()
    if "401" in low or "403" in low or "unauthorized" in low or "invalid api key" in low or "invalid_api_key" in low:
        return "密钥未通过，请检查后重试", ERR
    if "404" in low or "not found" in low or "model_not_found" in low:
        return "未找到接口或模型，请核对", ERR
    if "timeout" in low or "timed out" in low:
        return "等待超时，请检查服务后重试", WARN
    safe_detail = redact(detail or "未知错误").replace("\n", " ").strip()[:60]
    return f"连接失败：{safe_detail}", ERR


def key_status_hint(cfg: Config, vendor: str) -> tuple[str, str]:
    """Return non-sensitive credential source hint and color for a vendor."""
    preset = presets.resolve_preset(vendor)
    if preset is None:
        return "未知服务商", ERR
    if preset.id == "chatgpt":
        return "复用本机 Codex CLI 登录态（无需 API 密钥）", MUTED
    src = cfg.api_key_source(preset.id)
    if src:
        if "(DPAPI)" in src:
            return "已保存：密钥由 Windows 在本机加密保存（DPAPI）", OK
        return f"已检测到环境变量：{src}（优先级高于本机加密保存）", OK
    if not preset.requires_key:
        return "本地服务未设密钥时可留空", MUTED
    env_name = preset.env_var or f"{preset.id.upper()}_API_KEY"
    return f"未配置密钥（将通过 DPAPI 本机加密保存，或设置 ${env_name}）", WARN


def save_or_delete_vendor_key(
    vendor: str,
    raw_key: str = "",
    *,
    delete: bool = False,
    store=None,
) -> tuple[bool, str]:
    """Store or delete a vendor API key in the encrypted local secret store."""
    preset = presets.resolve_preset(vendor)
    if preset is None:
        return False, "未知服务商"
    if not preset.env_var:
        return False, "该服务商无需保存 API 密钥"
    secret_store = store or get_default_secret_store()
    if delete:
        try:
            secret_store.delete(preset.env_var)
            return True, "已清除本机加密密钥"
        except (SecretStoreError, OSError) as exc:
            return False, f"清除失败：{redact(str(exc))[:50]}"
    cleaned = raw_key.strip()
    if not cleaned:
        return False, "请先输入 API 密钥"
    if any(ch in cleaned for ch in ("\r", "\n")):
        return False, "密钥不能包含换行符"
    try:
        secret_store.set(preset.env_var, cleaned)
        return True, "密钥由 Windows 在本机加密保存"
    except (SecretStoreError, OSError) as exc:
        return False, f"保存失败：{redact(str(exc))[:50]}"


def build_role_update(
    role_specs: dict[str, str],
    base_urls: dict[str, str] | None = None,
    *,
    mcp_default_mode: str | None = None,
) -> dict[str, Any]:
    """Build a validated, secret-free TOML update dict for save_user_config()."""
    update: dict[str, Any] = {}
    for field in ("planner_provider", "vision_provider", "chat_provider"):
        if field not in role_specs:
            continue
        spec = (role_specs[field] or "").strip()
        if not spec:
            update[field] = ""
            continue
        vendor, model = split_spec(spec)
        preset = presets.resolve_preset(vendor)
        if preset is None:
            raise ValueError(f"未知服务商：{vendor}")
        if field == "vision_provider" and not preset.supports_images:
            raise ValueError(f"{preset.label} 暂不支持视觉输入")
        chosen_model = model.strip() or (
            (preset.vision_model or preset.default_model)
            if field == "vision_provider"
            else preset.default_model
        )
        update[field] = f"{preset.id}:{chosen_model}"

    if base_urls:
        clean_urls: dict[str, str] = {}
        for vendor, raw_url in base_urls.items():
            url = (raw_url or "").strip().rstrip("/")
            if not url:
                continue
            preset = presets.resolve_preset(vendor)
            if preset is None:
                raise ValueError(f"未知服务商：{vendor}")
            if preset.protocol == "chatgpt":
                continue
            check_base_url(preset.id, url)
            if url != preset.default_base_url.rstrip("/"):
                clean_urls[preset.id] = url
        if clean_urls:
            update["base_urls"] = clean_urls

    if mcp_default_mode is not None:
        if mcp_default_mode not in ("dry-run", "guide", "live"):
            raise ValueError(f"不支持的 MCP 模式：{mcp_default_mode}")
        update["mcp_default_mode"] = mcp_default_mode

    return update


ASR_LANGUAGES = {"zh": "中文优先（推荐）", "auto": "自动检测", "en": "英文"}
STT_ENGINES = {
    "local_fast": "本地极速 ｜ SenseVoiceSmall",
    "local_accurate": "本地精准 ｜ Paraformer int8",
    "cloud_openai": "云端高精度 ｜ OpenAI 兼容",
}
STT_PROVIDERS = {"groq": "Groq", "siliconflow": "SiliconFlow", "openai": "OpenAI", "custom": "自定义"}


def microphone_options(devices):
    return [("跟随系统默认", None)] + [
        (f"{d['name']} ({d['hostapi']} · #{d['id']})", d["id"]) for d in devices
    ]


def microphone_error(error: str) -> str:
    reason = error.lower()
    if any(s in reason for s in ("permission", "access denied", "access is denied", "0x80070005",
                                 "not permitted", "权限", "拒绝访问")):
        return "请在系统设置中允许麦克风访问"
    if any(s in reason for s in ("disconnected", "unplugged", "invalid device", "device unavailable",
                                 "no devices", "device invalidated", "-9985", "-9996", "断开", "拔出")):
        return "麦克风已断开，请重新连接"
    return error


class ModelSettingsDialog:
    """Multi-vendor model & DPAPI secret configuration dialog with async Ping."""

    def __init__(
        self,
        parent,
        cfg: Config,
        *,
        voice_engine,
        on_switch: Callable[[int | None], None],
        on_paraformer_ready: Callable[[], None] | None = None,
        on_saved: Callable[[Config], None] | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.parent = parent
        self.cfg = cfg
        self.on_saved = on_saved
        self.voice_engine = voice_engine
        self.on_switch = on_switch
        self.on_paraformer_ready = on_paraformer_ready
        self.audio_stop = threading.Event()
        self._audio_after_id = None
        self._closed = False
        self._ping_gen = 0

        self.presets_list = presets.list_presets(include_chatgpt=True)
        self._label_to_id = {f"{p.label} ({p.id})": p.id for p in self.presets_list}
        self._id_to_label = {p.id: f"{p.label} ({p.id})" for p in self.presets_list}
        self._vendor_labels = list(self._label_to_id.keys())

        # Per-role working state: role_key -> dict(enabled, vendor, model)
        # For vision_provider: enabled=False means vision fallback disabled (writes "").
        # For planner_provider/chat_provider: enabled=False means keep automatic routing (writes "").
        self._role_state: dict[str, dict[str, Any]] = {}
        self._base_urls: dict[str, str] = dict(cfg.base_urls)
        for role_key, _, _ in ROLE_META:
            raw_spec = getattr(cfg, role_key, "") or ""
            enabled = bool(raw_spec.strip())
            if role_key == "vision_provider":
                spec = raw_spec.strip() or "gemini:gemini-3.1-flash-lite"
            else:
                spec = raw_spec.strip() or "deepseek:deepseek-chat"
            vendor_raw, model_raw = split_spec(spec)
            preset = presets.resolve_preset(vendor_raw) or presets.resolve_preset("deepseek")
            assert preset is not None
            default_m = (preset.vision_model or preset.default_model) if role_key == "vision_provider" else preset.default_model
            self._role_state[role_key] = {
                "enabled": enabled,
                "vendor": preset.id,
                "model": model_raw.strip() or default_m,
            }

        self.active_role = "planner_provider"

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Freefall · 模型、API 与语音设置")
        win.configure(bg=BG)
        win.minsize(660, 590)
        win.transient(parent)
        win.protocol("WM_DELETE_WINDOW", self._close)
        win.bind("<Destroy>", self._on_destroy, add="+")

        self._build_ui()
        self._load_role_into_form(self.active_role)
        self._refresh_audio()

    def _build_ui(self) -> None:
        tk = self.tk
        ttk = self.ttk

        header = tk.Frame(self.win, bg=PANEL, padx=14, pady=10, highlightbackground=BORDER, highlightthickness=1)
        header.pack(fill="x")
        tk.Label(header, text="⚙️ 模型、API 与语音设置", bg=PANEL, fg=ACCENT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        tk.Label(header, text="密钥由 Windows 在本机加密保存，绝不写入配置文件",
                 bg=PANEL, fg=MUTED, font=("Microsoft YaHei UI", 8)).pack(side="right")

        tabs = ttk.Notebook(self.win)
        tabs.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        models = tk.Frame(tabs, bg=BG)
        speech = tk.Frame(tabs, bg=BG)
        tabs.add(models, text="模型与 API")
        tabs.add(speech, text="语音识别")

        # Role selector tabs
        tab_bar = tk.Frame(models, bg=BG, padx=14, pady=8)
        tab_bar.pack(fill="x")
        self._role_buttons: dict[str, Any] = {}
        for role_key, title, _ in ROLE_META:
            btn = tk.Button(
                tab_bar,
                text=title,
                command=lambda rk=role_key: self._switch_role(rk),
                bg=BTN_BG, fg=FG, relief="flat", padx=12, pady=5,
                font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 6))
            self._role_buttons[role_key] = btn

        self.role_desc_label = tk.Label(tab_bar, text="", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8))
        self.role_desc_label.pack(side="right")

        form = tk.Frame(models, bg=CARD, padx=16, pady=14, highlightbackground=BORDER, highlightthickness=1)
        form.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        form.columnconfigure(1, weight=1)

        # Per-role enable toggle (vision: off by default; planner/chat: unchecked keeps auto routing)
        self.role_enabled_var = tk.BooleanVar(value=False)
        self.role_enable_chk = tk.Checkbutton(
            form,
            text="",
            variable=self.role_enabled_var,
            command=self._on_role_enable_toggle,
            bg=CARD, fg=ACCENT, selectcolor=PANEL, activebackground=CARD, activeforeground=ACCENT,
            font=("Microsoft YaHei UI", 8, "bold"),
        )
        self.role_enable_chk.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        tk.Label(form, text="服务商：", bg=CARD, fg=FG, font=("Microsoft YaHei UI", 9)).grid(row=1, column=0, sticky="w", pady=6)
        self.vendor_var = tk.StringVar()
        self.vendor_combo = ttk.Combobox(form, textvariable=self.vendor_var, values=self._vendor_labels, state="readonly")
        self.vendor_combo.grid(row=1, column=1, sticky="ew", pady=6)
        self.vendor_combo.bind("<<ComboboxSelected>>", self._on_vendor_change)

        tk.Label(form, text="Base URL：", bg=CARD, fg=FG, font=("Microsoft YaHei UI", 9)).grid(row=2, column=0, sticky="w", pady=6)
        self.base_url_var = tk.StringVar()
        self.base_url_entry = tk.Entry(form, textvariable=self.base_url_var, bg=BG, fg=FG, insertbackground=ACCENT,
                                       relief="flat", font=("Consolas", 9), highlightbackground=BORDER, highlightthickness=1)
        self.base_url_entry.grid(row=2, column=1, sticky="ew", ipady=4, pady=6)

        tk.Label(form, text="模型 ID：", bg=CARD, fg=FG, font=("Microsoft YaHei UI", 9)).grid(row=3, column=0, sticky="w", pady=6)
        self.model_var = tk.StringVar()
        self.model_entry = tk.Entry(form, textvariable=self.model_var, bg=BG, fg=FG, insertbackground=ACCENT,
                                    relief="flat", font=("Consolas", 9), highlightbackground=BORDER, highlightthickness=1)
        self.model_entry.grid(row=3, column=1, sticky="ew", ipady=4, pady=6)

        tk.Label(form, text="API 密钥：", bg=CARD, fg=FG, font=("Microsoft YaHei UI", 9)).grid(row=4, column=0, sticky="w", pady=6)
        key_row = tk.Frame(form, bg=CARD)
        key_row.grid(row=4, column=1, sticky="ew", pady=6)
        self.key_var = tk.StringVar()
        self.key_entry = tk.Entry(key_row, textvariable=self.key_var, show="*", bg=BG, fg=FG, insertbackground=ACCENT,
                                  relief="flat", font=("Consolas", 9), highlightbackground=BORDER, highlightthickness=1)
        self.key_entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        tk.Button(key_row, text="💾 保存密钥", command=self._save_key, bg=BTN_BG, fg=OK,
                  relief="flat", padx=8, pady=3, font=("Microsoft YaHei UI", 8, "bold"), cursor="hand2").pack(side="left", padx=(0, 4))
        tk.Button(key_row, text="🗑️ 清除", command=self._delete_key, bg="#3b1d24", fg=ERR,
                  relief="flat", padx=8, pady=3, font=("Microsoft YaHei UI", 8), cursor="hand2").pack(side="left")

        self.key_hint_label = tk.Label(form, text="", bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="w")
        self.key_hint_label.grid(row=5, column=1, sticky="w", pady=(0, 10))

        # Async Ping test row
        ping_row = tk.Frame(form, bg=CARD)
        ping_row.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 4))
        self.ping_btn = tk.Button(
            ping_row, text="⚡ 测试连接 (Ping)", command=self._run_ping,
            bg="#1d4438", fg=OK, activebackground="#265949", activeforeground="#ffffff",
            relief="flat", padx=12, pady=5, font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2",
        )
        self.ping_btn.pack(side="left", padx=(0, 10))
        self.ping_label = tk.Label(ping_row, text="点击测试当前角色的模型连通性（耗时上限 8 秒）",
                                   bg=CARD, fg=MUTED, font=("Microsoft YaHei UI", 8), anchor="w")
        self.ping_label.pack(side="left", fill="x", expand=True)

        self._build_audio(speech)
        self._build_stt(speech)

        # Bottom action buttons
        foot = tk.Frame(self.win, bg=BG, padx=14, pady=10)
        foot.pack(fill="x")
        self.footer_msg = tk.Label(foot, text="", bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8))
        self.footer_msg.pack(side="left", fill="x", expand=True)
        tk.Button(foot, text="取消", command=self._close, bg=BTN_BG, fg=FG, relief="flat",
                  padx=12, pady=5, font=("Microsoft YaHei UI", 9), cursor="hand2").pack(side="right", padx=(6, 0))
        tk.Button(foot, text="✅ 保存并生效", command=self._save_all, bg=ACCENT, fg=ACCENT_DARK, relief="flat",
                  padx=14, pady=5, font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2").pack(side="right")

    def _build_audio(self, parent=None):
        tk, ttk = self.tk, self.ttk
        self._stt_results = queue.SimpleQueue()
        panel = tk.Frame(parent or self.win, bg=CARD, padx=16, pady=8)
        panel.pack(fill="x", padx=14)
        panel.columnconfigure(1, weight=1)
        for row, text in enumerate(("输入麦克风", "输入电平", "识别语种")):
            tk.Label(panel, text=text, bg=CARD, fg=FG).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)
        self.mic_combo = ttk.Combobox(panel, state="disabled", values=["跟随系统默认"])
        self.mic_combo.current(0)
        self.mic_combo.grid(row=0, column=1, columnspan=3, sticky="ew")
        self.mic_combo.bind("<<ComboboxSelected>>", self._select_mic)
        self.level_bar = ttk.Progressbar(panel, maximum=1.0, length=140)
        self.level_bar.grid(row=1, column=1, sticky="ew")
        self.vad_light = tk.Label(panel, bg=CARD)
        self.vad_light.grid(row=1, column=2, padx=12)
        self.vad_status = tk.Label(panel, bg=CARD, fg=MUTED)
        self.vad_status.grid(row=1, column=3)
        self.language_combo = ttk.Combobox(panel, state="readonly", values=list(ASR_LANGUAGES.values()))
        self.language_combo.set(ASR_LANGUAGES[self.cfg.asr_language])
        self.language_combo.grid(row=2, column=1, sticky="ew")
        self.language_combo.bind("<<ComboboxSelected>>", self._select_language)
        self.audio_msg = tk.Label(panel, bg=CARD, fg=MUTED, text="麦克风和语种即时生效", anchor="w",
                                  wraplength=520, justify="left")
        self.audio_msg.grid(row=3, column=1, columnspan=3, sticky="ew")

    def _build_stt(self, parent):
        tk, ttk = self.tk, self.ttk
        panel = tk.Frame(parent, bg=CARD, padx=16, pady=10)
        panel.pack(fill="x", padx=14, pady=8)
        panel.columnconfigure(1, weight=1)
        tk.Label(panel, text="识别引擎", bg=CARD, fg=FG).grid(row=0, column=0, padx=(0, 12))
        self.stt_combo = ttk.Combobox(panel, state="readonly", values=list(STT_ENGINES.values()))
        self.stt_combo.set(STT_ENGINES[self.cfg.stt_engine])
        self.stt_combo.grid(row=0, column=1, sticky="ew")
        self.stt_combo.bind("<<ComboboxSelected>>", self._select_stt)

        self.para_panel = tk.Frame(panel, bg=CARD)
        self.para_panel.grid(row=1, column=1, sticky="ew", pady=8)
        self.para_status = tk.Label(self.para_panel, bg=CARD, fg=MUTED)
        self.para_status.pack(side="left")
        self.download_btn = tk.Button(self.para_panel, text="按需下载", command=self._download_paraformer,
                                      bg=BTN_BG, fg=ACCENT, relief="flat")
        self.download_btn.pack(side="right")
        self._downloading = False

        cloud = self.cloud_panel = tk.Frame(panel, bg=CARD)
        cloud.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        cloud.columnconfigure(1, weight=1)
        tk.Label(cloud, text="云端服务", bg=CARD, fg=FG).grid(row=0, column=0, padx=(0, 12))
        self.provider_combo = ttk.Combobox(cloud, state="readonly", values=list(STT_PROVIDERS.values()))
        self.provider_combo.set(STT_PROVIDERS[self.cfg.stt_cloud_provider])
        self.provider_combo.grid(row=0, column=1, sticky="ew")
        self.provider_combo.bind("<<ComboboxSelected>>", self._select_stt_provider)
        custom = self.custom_panel = tk.Frame(cloud, bg=CARD)
        custom.grid(row=1, column=0, columnspan=2, sticky="ew")
        custom.columnconfigure(1, weight=1)
        self.stt_url = tk.StringVar(value=self.cfg.stt_cloud_base_url)
        self.stt_model = tk.StringVar(value=self.cfg.stt_cloud_model)
        for row, (title, var) in enumerate((("Base URL", self.stt_url), ("模型名", self.stt_model))):
            tk.Label(custom, text=title, bg=CARD, fg=FG).grid(row=row, column=0, sticky="w", padx=(0, 12))
            ttk.Entry(custom, textvariable=var).grid(row=row, column=1, sticky="ew", pady=(6, 0))
        self.stt_key = tk.StringVar()
        tk.Label(cloud, text="API Key", bg=CARD, fg=FG).grid(row=2, column=0, sticky="w")
        ttk.Entry(cloud, textvariable=self.stt_key, show="*").grid(row=2, column=1, sticky="ew", pady=(6, 0))
        self.stt_key_hint = tk.Label(cloud, bg=CARD, fg=MUTED)
        self.stt_key_hint.grid(row=3, column=1, sticky="w")
        tk.Label(cloud, text="音频仅内存直传，本机不落盘    ·    超 4 秒自动回退本地识别",
                 bg=CARD, fg=MUTED).grid(row=4, column=1, sticky="w")
        self.probe_btn = tk.Button(cloud, text="测试连接", command=self._test_stt,
                                   bg=BTN_BG, fg=ACCENT, relief="flat")
        self.probe_btn.grid(row=5, column=0, sticky="w", pady=6)
        self.probe_status = tk.Label(cloud, bg=CARD, fg=MUTED)
        self.probe_status.grid(row=5, column=1, sticky="w")
        self._probe_gen = 0
        for var in (self.stt_key, self.stt_url, self.stt_model):
            var.trace_add("write", self._invalidate_probe)
        self._select_stt_provider()
        self._select_stt()

    def _select_stt(self, _event=None):
        self._stt_name = list(STT_ENGINES)[self.stt_combo.current()]
        self.para_panel.grid_remove()
        self.cloud_panel.grid_remove()
        if self._stt_name == "local_accurate":
            self.para_panel.grid()
            if not self._downloading:
                try:
                    ready = model_downloader.find_paraformer_files() is not None
                except OSError:
                    ready = False
                self.para_status.configure(text="Paraformer 模型已就绪" if ready else
                                          "尚未下载 Paraformer 模型 · 下载后可离线使用", fg=OK if ready else MUTED)
                if ready:
                    self.download_btn.pack_forget()
                else:
                    self.download_btn.pack(side="right")
        elif self._stt_name == "cloud_openai":
            self.cloud_panel.grid()

    def _invalidate_probe(self, *_):
        self._probe_gen += 1
        self.probe_status.configure(text="")

    def _select_stt_provider(self, _event=None):
        self._provider = list(STT_PROVIDERS)[self.provider_combo.current()]
        self.stt_key.set("")  # Never forward a draft key to a different vendor.
        if self._provider == "custom":
            self.custom_panel.grid()
        else:
            self.custom_panel.grid_remove()
        hint = "已配置密钥，留空沿用" if self.cfg.api_key_source(self._provider) else "输入密钥后点击保存并生效"
        self.stt_key_hint.configure(text=hint)

    def _stt_update(self):
        update = {"stt_engine": self._stt_name}
        if self._stt_name == "cloud_openai":
            update["stt_cloud_provider"] = self._provider
            if self._provider == "custom":
                url, model = self.stt_url.get().strip().rstrip("/"), self.stt_model.get().strip()
                key = self.stt_key.get().strip()
                try:
                    check_base_url("stt", url)
                except ValueError:
                    raise ValueError("请检查云端服务 Base URL") from None
                if not model or "?" in url or "#" in url or (key and (key in url or key in model)):
                    raise ValueError("请检查云端服务地址与模型名")
                update.update(stt_cloud_base_url=url, stt_cloud_model=model)
        return update

    def _download_paraformer(self):
        if self._downloading:
            return
        self._downloading = True
        self.download_btn.configure(state="disabled", text="正在下载，请稍候")
        self.para_status.configure(text="下载后可离线使用", fg=MUTED)
        results = self._stt_results

        def worker():
            try:
                ok = stt_engine.ensure_paraformer_model()
            except Exception:
                ok = False
            results.put(("download", ok, "", None))

        threading.Thread(target=worker, name="freefall-paraformer", daemon=True).start()

    def _test_stt(self):
        try:
            cfg = replace(self.cfg, **self._stt_update())
        except ValueError as exc:
            self.probe_status.configure(text=str(exc), fg=ERR)
            return
        key = self.stt_key.get().strip() or None
        self.probe_btn.configure(state="disabled", text="正在测试连接")
        self.probe_status.configure(text="")
        results, gen = self._stt_results, self._probe_gen

        def worker():
            try:
                ok, msg = stt_engine.test_cloud_stt_connection(cfg, api_key=key)
            except Exception:
                ok, msg = False, "连接失败，请检查网络或服务配置"
            results.put(("probe", ok, msg, gen))

        threading.Thread(target=worker, name="freefall-stt-test", daemon=True).start()

    def _drain_stt_results(self):
        # Only the existing Tk meter timer consumes results. Workers never hold widgets.
        while not self._closed:
            try:
                kind, ok, msg, gen = self._stt_results.get_nowait()
            except queue.Empty:
                return
            if kind == "probe":
                self.probe_btn.configure(state="normal", text="测试连接")
                if gen == self._probe_gen:
                    self.probe_status.configure(text=msg, fg=OK if ok else ERR)
                continue
            self._downloading = False
            self.download_btn.configure(state="normal", text="按需下载")
            if not ok:
                self.para_status.configure(text="下载失败，请重试", fg=ERR)
            elif self._stt_name == "local_accurate":
                self.download_btn.pack_forget()
                self.para_status.configure(text="Paraformer 模型已就绪", fg=OK)
                if self.on_paraformer_ready:
                    try:
                        self.on_paraformer_ready()
                    except Exception:
                        self.para_status.configure(text="模型已就绪，请重新保存设置", fg=WARN)

    def set_devices(self, devices, switching=False):
        if self._closed:
            return
        self._mic_options = microphone_options(devices)
        self.mic_combo.configure(values=[label for label, _ in self._mic_options],
                                 state="readonly" if devices and not switching else "disabled")
        info = self.voice_engine.get_audio_telemetry()
        device = self.cfg.mic_device
        if info["last_switch_error"] or isinstance(device, str):
            device = info["active_device"]
        self._show_device(device)
        if not devices:
            self.mic_combo.set("未找到麦克风")

    def _show_device(self, device):
        selected = next((i for i, (_, key) in enumerate(self._mic_options) if key == device), 0)
        self.mic_combo.current(selected)

    def _select_mic(self, _event=None):
        index = self.mic_combo.current()
        if index >= 0:
            self.mic_combo.configure(state="disabled")
            self.audio_msg.configure(text="正在切换麦克风…", fg=MUTED)
            self.on_switch(self._mic_options[index][1])

    def finish_switch(self, device, message, color):
        if self._closed:
            return
        if hasattr(self, "_mic_options") and len(self._mic_options) > 1:
            self._show_device(device)
            self.mic_combo.configure(state="readonly")
        self.audio_msg.configure(text=message, fg=color)

    def _select_language(self, _event=None):
        language = list(ASR_LANGUAGES)[self.language_combo.current()]
        try:
            save_user_config({"asr_language": language})
        except Exception as exc:
            self.language_combo.set(ASR_LANGUAGES[self.cfg.asr_language])
            self.audio_msg.configure(text=f"保存失败：{redact(str(exc))}", fg=ERR)
            return
        self.cfg.asr_language = self.voice_engine.config.asr_language = language
        self.audio_msg.configure(text="识别语种已切换", fg=OK)

    def _refresh_audio(self):
        self._audio_after_id = None
        if self._closed:
            return
        self._drain_stt_results()
        info = self.voice_engine.get_audio_telemetry()
        self.level_bar.configure(value=min(1.0, max(0.0, info["rms"]) ** 0.5 * 2))
        speaking = info["vad_active"]
        self.vad_light.configure(text="● 检测到人声" if speaking else "● 等待人声", fg=OK if speaking else MUTED)
        self.vad_status.configure(text="Silero VAD 运行中" if info["vad_backend"] == "silero" else "能量 VAD 兜底中")
        self._audio_after_id = self.win.after(80, self._refresh_audio)

    def _current_vendor_id(self) -> str:
        return self._label_to_id.get(self.vendor_var.get(), "deepseek")

    def _capture_current_form(self) -> None:
        vendor = self._current_vendor_id()
        self._role_state[self.active_role] = {
            "enabled": bool(self.role_enabled_var.get()),
            "vendor": vendor,
            "model": self.model_var.get().strip(),
        }
        url = self.base_url_var.get().strip()
        if url:
            self._base_urls[vendor] = url

    def _switch_role(self, role_key: str) -> None:
        self._capture_current_form()
        self.active_role = role_key
        self._load_role_into_form(role_key)

    def _load_role_into_form(self, role_key: str) -> None:
        for rk, btn in self._role_buttons.items():
            if rk == role_key:
                btn.configure(bg=ACCENT, fg=ACCENT_DARK)
            else:
                btn.configure(bg=BTN_BG, fg=FG)
        desc = next((d for k, _, d in ROLE_META if k == role_key), "")
        self.role_desc_label.configure(text=desc)
        st = self._role_state[role_key]
        if role_key == "vision_provider":
            chk_text = "启用视觉回退（默认关闭，仅在本地 OCR 未命中时启用）"
        else:
            chk_text = "固定指定此角色模型（取消勾选则保持自动按已配密钥选择）"
        self.role_enable_chk.configure(text=chk_text)
        self.role_enabled_var.set(bool(st["enabled"]))
        vendor = st["vendor"]
        self.vendor_var.set(self._id_to_label.get(vendor, self._vendor_labels[0]))
        preset = presets.resolve_preset(vendor)
        url = self._base_urls.get(vendor) or (preset.default_base_url if preset else "")
        self.base_url_var.set(url)
        self.model_var.set(st["model"])
        self.key_var.set("")
        self._refresh_key_hint()
        self._on_role_enable_toggle()

    def _on_role_enable_toggle(self) -> None:
        disabled = not bool(self.role_enabled_var.get())
        state = "disabled" if disabled else "normal"
        self.vendor_combo.configure(state="disabled" if disabled else "readonly")
        self.base_url_entry.configure(state=state)
        self.model_entry.configure(state=state)
        self.key_entry.configure(state=state)
        self.ping_btn.configure(state=state)

    def _on_vendor_change(self, _event=None) -> None:
        vendor = self._current_vendor_id()
        preset = presets.resolve_preset(vendor)
        if preset:
            self.base_url_var.set(self._base_urls.get(vendor) or preset.default_base_url)
            model = (preset.vision_model or preset.default_model) if self.active_role == "vision_provider" else preset.default_model
            self.model_var.set(model)
        self.key_var.set("")
        self._refresh_key_hint()

    def _refresh_key_hint(self) -> None:
        hint, fg = key_status_hint(self.cfg, self._current_vendor_id())
        self.key_hint_label.configure(text=hint, fg=fg)

    def _save_key(self) -> None:
        vendor = self._current_vendor_id()
        ok, msg = save_or_delete_vendor_key(vendor, self.key_var.get(), delete=False)
        self.key_var.set("")
        self.key_hint_label.configure(text=msg, fg=OK if ok else ERR)

    def _delete_key(self) -> None:
        vendor = self._current_vendor_id()
        ok, msg = save_or_delete_vendor_key(vendor, delete=True)
        self.key_var.set("")
        self.key_hint_label.configure(text=msg, fg=WARN if ok else ERR)

    def _run_ping(self) -> None:
        vendor = self._current_vendor_id()
        model = self.model_var.get().strip()
        url = self.base_url_var.get().strip().rstrip("/")
        preset = presets.resolve_preset(vendor)
        if preset is None:
            self.ping_label.configure(text="未知服务商", fg=ERR)
            return
        if url and preset.protocol != "chatgpt":
            try:
                check_base_url(preset.id, url)
            except ValueError as exc:
                self.ping_label.configure(text=str(exc)[:60], fg=ERR)
                return
        spec = f"{preset.id}:{model or preset.default_model}"
        merged_urls = dict(self.cfg.base_urls)
        if url:
            merged_urls[preset.id] = url
        probe_cfg = replace(self.cfg, base_urls=merged_urls)
        self._ping_gen += 1
        gen = self._ping_gen
        self.ping_btn.configure(state="disabled")
        self.ping_label.configure(text="⏳ 正在测试连接...", fg=ACCENT)

        def _worker() -> None:
            try:
                ok, ms, detail = asyncio.run(structured.ping_provider(spec, probe_cfg, timeout_s=8.0))
            except Exception as exc:
                ok, ms, detail = False, 0.0, str(exc)

            def _apply() -> None:
                if self._closed or gen != self._ping_gen or not self.win.winfo_exists():
                    return
                self.ping_btn.configure(state="normal")
                text, color = format_ping_status(ok, ms, detail)
                self.ping_label.configure(text=text, fg=color)

            try:
                if not self._closed:
                    self.win.after(0, _apply)
            except (self.tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, name="freefall-model-ping", daemon=True).start()

    def _save_all(self) -> None:
        self._capture_current_form()
        role_specs: dict[str, str] = {}
        for role_key, _, _ in ROLE_META:
            st = self._role_state[role_key]
            if not st["enabled"]:
                role_specs[role_key] = ""
            else:
                role_specs[role_key] = f"{st['vendor']}:{st['model']}"
        try:
            update = build_role_update(role_specs, self._base_urls)
            update.update(self._stt_update())
            if self._stt_name == "cloud_openai" and self.stt_key.get().strip():
                ok, _ = save_or_delete_vendor_key(self._provider, self.stt_key.get())
                if not ok:
                    self.footer_msg.configure(text="云端语音密钥保存失败，请重试", fg=ERR)
                    return
                self.stt_key.set("")
            save_user_config(update)
            new_cfg = load_config()
        except Exception as exc:
            self.footer_msg.configure(text=f"保存失败：{redact(str(exc))[:56]}", fg=ERR)
            return
        self.cfg = new_cfg
        if self.on_saved:
            self.on_saved(new_cfg)
        self._close()

    def _on_destroy(self, event):
        if event.widget is self.win:
            self._stop_audio()

    def _stop_audio(self):
        self._closed = True
        self.audio_stop.set()
        if self._audio_after_id is not None:
            self.win.after_cancel(self._audio_after_id)
            self._audio_after_id = None

    def _close(self) -> None:
        if self._closed:
            return
        self._stop_audio()
        if self.win.winfo_exists():
            self.win.destroy()


class McpCenterDialog:
    """Universal MCP Center dialog: GUI bridge toggle, 3-tier mode, 8-client snippet copy."""

    def __init__(
        self,
        parent,
        *,
        bridge_enabled: bool,
        mcp_mode: str,
        on_bridge_toggle: Callable[[bool], bool] | None = None,
        on_mode_change: Callable[[str], None] | None = None,
        on_copied: Callable[[str, str], None] | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import scrolledtext, ttk

        self.tk = tk
        self.ttk = ttk
        self.scrolledtext = scrolledtext
        self.on_bridge_toggle = on_bridge_toggle
        self.on_mode_change = on_mode_change
        self.on_copied = on_copied

        self.clients = snippets.list_clients()
        self._label_to_id = {label: cid for cid, label in self.clients}

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Freefall · 通用 MCP 控屏中心")
        win.configure(bg=BG)
        win.geometry("700x540")
        win.minsize(640, 480)
        win.transient(parent)

        self.bridge_var = tk.BooleanVar(value=bridge_enabled)
        self.mode_var = tk.StringVar(value=mcp_mode if mcp_mode in ("dry-run", "guide", "live") else "dry-run")
        self.client_var = tk.StringVar(value=self.clients[0][1])

        self._build_ui()
        self._refresh_snippet()

    def _build_ui(self) -> None:
        tk = self.tk
        ttk = self.ttk

        header = tk.Frame(self.win, bg=PANEL, padx=14, pady=10, highlightbackground=BORDER, highlightthickness=1)
        header.pack(fill="x")
        tk.Label(header, text="🔌 通用 MCP 控屏中心（支持 8 大 AI 客户端）", bg=PANEL, fg=ACCENT,
                 font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")

        ctrl = tk.Frame(self.win, bg=CARD, padx=14, pady=10, highlightbackground=BORDER, highlightthickness=1)
        ctrl.pack(fill="x", padx=14, pady=(10, 8))

        tk.Checkbutton(
            ctrl,
            text="启用本地 GUI 协同桥（127.0.0.1 随机令牌，外部 MCP 共享金框与日志）",
            variable=self.bridge_var,
            command=self._toggle_bridge,
            bg=CARD, fg=OK, selectcolor=PANEL, activebackground=CARD, activeforeground=OK,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor="w", pady=(0, 8))

        tk.Label(ctrl, text="外部 MCP 权限档位（默认只读，实操必须由本机显式授权）：",
                 bg=CARD, fg=FG, font=("Microsoft YaHei UI", 8, "bold")).pack(anchor="w")

        mode_row = tk.Frame(ctrl, bg=CARD)
        mode_row.pack(fill="x", pady=(4, 0))
        for value, title, desc in MCP_MODE_META:
            fg = ERR if value == "live" else (ACCENT if value == "guide" else OK)
            tk.Radiobutton(
                mode_row,
                text=f"{title} — {desc}",
                variable=self.mode_var,
                value=value,
                command=self._change_mode,
                bg=CARD, fg=fg, selectcolor=PANEL, activebackground=CARD, activeforeground=fg,
                font=("Microsoft YaHei UI", 8),
            ).pack(anchor="w", pady=1)

        # Client selector + snippet preview
        snip = tk.Frame(self.win, bg=CARD, padx=14, pady=10, highlightbackground=BORDER, highlightthickness=1)
        snip.pack(fill="both", expand=True, padx=14, pady=(0, 8))

        sel_row = tk.Frame(snip, bg=CARD)
        sel_row.pack(fill="x", pady=(0, 6))
        tk.Label(sel_row, text="目标客户端：", bg=CARD, fg=FG, font=("Microsoft YaHei UI", 9)).pack(side="left")
        combo = ttk.Combobox(sel_row, textvariable=self.client_var, values=[lbl for _, lbl in self.clients],
                             state="readonly", width=30)
        combo.pack(side="left", padx=8)
        combo.bind("<<ComboboxSelected>>", lambda _e: self._refresh_snippet())

        tk.Button(sel_row, text="📋 一键复制配置", command=self._copy, bg=ACCENT, fg=ACCENT_DARK,
                  relief="flat", padx=12, pady=4, font=("Microsoft YaHei UI", 9, "bold"), cursor="hand2").pack(side="right")

        self.path_hint_label = tk.Label(snip, text="", bg=CARD, fg=MUTED, font=("Consolas", 8), anchor="w")
        self.path_hint_label.pack(fill="x", pady=(0, 6))

        self.preview_box = self.scrolledtext.ScrolledText(
            snip, bg="#091019", fg=FG, relief="flat", font=("Consolas", 9),
            wrap="none", padx=8, pady=6, state="disabled",
            highlightbackground=BORDER, highlightthickness=1,
        )
        self.preview_box.pack(fill="both", expand=True)

        foot = tk.Frame(self.win, bg=BG, padx=14, pady=8)
        foot.pack(fill="x")
        self.status_label = tk.Label(foot, text="提示：切换档位立即对本次会话生效；重启后按默认配置恢复（推荐保持 dry-run）。",
                                     bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 8))
        self.status_label.pack(side="left", fill="x", expand=True)
        tk.Button(foot, text="关闭", command=self.win.destroy, bg=BTN_BG, fg=FG,
                  relief="flat", padx=12, pady=4, font=("Microsoft YaHei UI", 9), cursor="hand2").pack(side="right", padx=(6, 0))
        tk.Button(foot, text="💾 保存为默认档", command=self._save_default_mode, bg=BTN_BG, fg=ACCENT,
                  relief="flat", padx=10, pady=4, font=("Microsoft YaHei UI", 8, "bold"), cursor="hand2").pack(side="right")

    def _toggle_bridge(self) -> None:
        want = bool(self.bridge_var.get())
        if self.on_bridge_toggle:
            actual = bool(self.on_bridge_toggle(want))
            self.bridge_var.set(actual)
            self.status_label.configure(
                text="✅ 本地 GUI 协同桥已启用 (127.0.0.1)" if actual else "已停用本地 GUI 协同桥",
                fg=OK if actual else MUTED,
            )

    def _change_mode(self) -> None:
        mode = self.mode_var.get()
        if self.on_mode_change:
            self.on_mode_change(mode)
        self._refresh_snippet()
        color = ERR if mode == "live" else (ACCENT if mode == "guide" else OK)
        self.status_label.configure(text=f"本次会话权限：{mode}（重启后恢复默认档；点「保存为默认档」可持久化）", fg=color)

    def _save_default_mode(self) -> None:
        mode = self.mode_var.get()
        try:
            update = build_role_update({}, mcp_default_mode=mode)
            save_user_config(update)
        except Exception as exc:
            self.status_label.configure(text=f"保存默认档失败：{redact(str(exc))[:50]}", fg=ERR)
            return
        color = WARN if mode == "live" else OK
        self.status_label.configure(text=f"✅ 已将 {mode} 保存为默认 MCP 权限档位", fg=color)

    def _current_snippet(self) -> dict[str, Any]:
        cid = self._label_to_id.get(self.client_var.get(), "claude_desktop")
        return snippets.render_client_snippet(cid, mode=self.mode_var.get())

    def _refresh_snippet(self) -> None:
        data = self._current_snippet()
        self.path_hint_label.configure(text=f"配置路径：{data['config_path_hint']}")
        self.preview_box.configure(state="normal")
        self.preview_box.delete("1.0", "end")
        self.preview_box.insert("1.0", data["content"])
        self.preview_box.configure(state="disabled")

    def _copy(self) -> None:
        data = self._current_snippet()
        set_windows_clipboard(data["content"])
        self.status_label.configure(text=f"📋 已复制 {data['label']} 配置到剪贴板", fg=OK)
        if self.on_copied:
            self.on_copied(data["label"], data["content"])
