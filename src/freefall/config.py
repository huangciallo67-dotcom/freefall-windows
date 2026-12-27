"""Typed configuration from TOML + environment + CLI overrides.

Lookup order (later wins): defaults, ~/.config/freefall/config.toml,
./freefall.toml, environment (FREEFALL_*), CLI flags. The
working-directory file may not set keys, endpoints or safety settings
(CWD_CONFIG_UNTRUSTED).

API keys are never stored in config. Config only names the environment
variable that holds each key, so `secret-run exec --use NAME` style injection
works without the key touching disk.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import tempfile
import sys
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .providers.presets import PRESETS, canonical_vendor, resolve_preset
from .redact import remember_secret
from .secrets import get_default_secret_store

# vendor -> env var names tried in order
DEFAULT_KEY_ENVS: dict[str, list[str]] = {
    "openai": ["OPENAI_API_KEY"],
    "anthropic": ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"],
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "openrouter": ["OPENROUTER_API_KEY"],
    "deepseek": ["DEEPSEEK_API_KEY"],
    "zhipu": ["ZHIPUAI_API_KEY", "ZHIPU_API_KEY"],
    "custom": ["OPENAI_COMPATIBLE_API_KEY", "FREEFALL_CUSTOM_API_KEY"],
    "openai-compatible": ["OPENAI_COMPATIBLE_API_KEY", "FREEFALL_CUSTOM_API_KEY"],
    "deepgram": ["DEEPGRAM_API_KEY"],
    "typesafe": ["TYPESAFE_API_KEY"],
    "dashscope": ["DASHSCOPE_API_KEY"],
    # Bearer key of a dexter-server started with DEXTER_SERVER_KEY (optional).
    "dexter": ["FREEFALL_DEXTER_KEY"],
}

DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "ollama": "http://localhost:11434/v1",
    "lmstudio": "http://localhost:1234/v1",
    "vllm": "http://localhost:8000/v1",
    "openai-compatible": "http://localhost:8000/v1",
}

for _preset in PRESETS:
    if _preset.env_var:
        DEFAULT_KEY_ENVS.setdefault(_preset.id, [_preset.env_var])
    if _preset.default_base_url:
        DEFAULT_BASE_URLS.setdefault(_preset.id, _preset.default_base_url)


def _vendors(vendor: str) -> tuple[str, ...]:
    name = vendor.lower()
    canonical = canonical_vendor(name)
    legacy = ("openai-compatible",) if canonical == "custom" else ()
    return tuple(dict.fromkeys((name, canonical, *legacy)))


FREEFALL_ENVS = {
    "FREEFALL_UIA_TIER0": "uia_tier0_enabled",
    "FREEFALL_POINTER": "pointer",
    "FREEFALL_DEXTER_URL": "dexter_url",
    "FREEFALL_POINTER_GUARD_BOX": "pointer_guard_box",
    "FREEFALL_DEXTER_ALLOW_CLEARTEXT": "dexter_allow_cleartext",
}

CWD_CONFIG = Path("freefall.toml")
CONFIG_PATHS = [
    Path.home() / ".config" / "freefall" / "config.toml",
    CWD_CONFIG,
]
# A config file in the working directory can ride along with a cloned repo.
# It may not reroute API traffic or screen frames, pick which env vars are
# read as keys, weaken the safety check, or choose a program to run (codex_bin).
# The user config and an explicit --config path keep full trust; environment
# variables still apply.
CWD_CONFIG_UNTRUSTED = frozenset({
    "remote_mode", "uia_tier0_enabled", "uia_tier0_budget_ms", "uia_tier0_negative_cache_s",
    "base_urls", "keys", "key_envs", "decider", "risk_check", "risk_threshold", "risk_timeout_s",
    "confirmations", "planner_provider", "vision_provider", "chat_provider", "mcp_default_mode",
    "pointer", "dexter_url", "dexter_allow_cleartext", "codex_bin",
    "stt_engine", "stt_cloud_provider", "stt_cloud_base_url", "stt_cloud_model", "stt_cloud_timeout_sec",
})


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # any other name may resolve off this Mac


def check_base_url(vendor: str, url: str) -> None:
    """Raise ValueError for a provider URL that would leak keys or screenshots.

    Keys and frames go to this URL. Credentials in the URL end up in logs, and
    cleartext http to another host sends both over the network unencrypted.
    The error never echoes the URL, which may hold a credential.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises on a malformed port
    except ValueError:
        raise ValueError(f"base URL for {vendor!r} is not a valid URL") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(f"base URL for {vendor!r} must not contain credentials")
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"base URL for {vendor!r} must be an http:// or https:// URL")
    if parts.scheme == "http" and not _is_loopback(host) and os.environ.get("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") != "1":
        raise ValueError(
            f"base URL for {vendor!r} uses cleartext http:// to {host!r}, which would send keys and screenshots "
            "unencrypted; use https://, an SSH tunnel to a local port, or set FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1"
        )


@dataclass
class Config:
    provider: str = "openrouter:google/gemini-3.1-flash-lite"
    decider: str = "openai:gpt-6-luna"
    dry_run: bool = True

    # capture
    max_edge: int = 1280
    fps: float = 4.0
    jpeg_quality: int = 70
    change_threshold: float = 1.5  # mean abs diff (0..255) on a small gray thumbnail
    heartbeat_s: float = 2.0  # keep a frame at least this often even if unchanged
    ring_size: int = 8
    display: int = 0  # 0 = display under the cursor, else CGDirectDisplayID index (1-based)
    exclude_bundle_ids: list[str] = field(default_factory=list)

    # brain
    max_turns: int = 6
    max_seconds: float = 120.0
    max_tokens: int = 600
    frames_per_turn: int = 1
    app_response_timeout_s: float = 1.5
    coordinate_space: str = "auto"  # how the planner writes X Y: auto (per provider) | pixels | norm1000

    # safety
    risk_threshold: float = 0.6  # normalized 0..1; at or above needs confirmation
    risk_timeout_s: float = 2.5
    risk_check: str = "mutating"  # "mutating" | "off"
    # Ask before irreversible, high-risk actions (send, delete, pay,
    # credentials). False: never ask; deny rules still apply. A client can
    # turn it off per session (session.create `confirmations: false`).
    confirmations: bool = True

    # pointer lane: the planner writes `point "Click the Apply button"` and a
    # pointer model does the mouse work. Off unless set. FREEFALL_POINTER and
    # FREEFALL_DEXTER_URL set these from the environment.
    pointer: str = ""  # "" | "dexter" | "dexter:ws://host:port/ws"
    dexter_url: str = ""
    pointer_max_seconds: float = 20.0
    # When the screen does not show the effect, Dexter presses again. Cap it.
    pointer_max_presses: int = 2
    # "x0,y0,x1,y1" in frame pixels (with a target app the frame is the app
    # crop, so these are crop-relative): refuse any frame lit outside this box
    # (privacy.check). For benches and tests against one fixture app.
    pointer_guard_box: str = ""
    # ws:// to a host that is not this Mac is refused unless this is set.
    dexter_allow_cleartext: bool = False

    # voice
    stt: str = "openai:gpt-4o-mini-transcribe"
    partial_every_s: float = 1.0

    # live mode (README: Live mode)
    live_provider: str = "gemini-live:gemini-4-live"
    grounder: str = "gemini-computer-use:gemini-3.5-flash-lite"  # "" = AX only
    live_silence_ms: int = 300  # end-of-speech silence before the live model answers

    # ChatGPT plan (provider "chatgpt:"): runs the user's own Codex CLI. Off
    # unless that provider is picked. "" = find a trusted `codex` in the usual
    # install folders, then absolute PATH folders; else an absolute path. Never
    # installed or downloaded by Freefall, and never set by ./freefall.toml.
    codex_bin: str = ""
    codex_effort: str = "low"  # reasoning effort per planner turn; "" = the model's default

    # storage
    runs_dir: str = "runs"
    log_sessions: bool = False  # serve: write one JSONL timing log per app session to runs_dir
    data_dir: str = str(Path.home() / ".freefall")

    key_envs: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_KEY_ENVS.items()})
    base_urls: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_BASE_URLS))

    mode: str = "act"
    guide_duration_s: float = 4.0

    planner_provider: str = ""
    vision_provider: str = ""
    chat_provider: str = ""
    mcp_default_mode: str = "dry-run"
    asr_language: Literal["zh", "auto", "en"] = "zh"
    mic_device: str | int | None = None
    stt_engine: Literal["local_fast", "local_accurate", "cloud_openai"] = "local_fast"
    stt_cloud_provider: Literal["groq", "siliconflow", "openai", "custom"] = "groq"
    stt_cloud_base_url: str = ""
    stt_cloud_model: str = ""
    stt_cloud_timeout_sec: float = 4.0

    remote_mode: str = "off"
    uia_tier0_enabled: bool = True
    uia_tier0_budget_ms: int = 400
    uia_tier0_negative_cache_s: float = 20.0

    def __post_init__(self) -> None:
        self.remote_mode = _checked("remote_mode", None, self.remote_mode)
        self.uia_tier0_enabled = _checked("uia_tier0_enabled", None, self.uia_tier0_enabled)
        self.uia_tier0_budget_ms = _checked("uia_tier0_budget_ms", None, self.uia_tier0_budget_ms)
        self.uia_tier0_negative_cache_s = _checked(
            "uia_tier0_negative_cache_s", None, self.uia_tier0_negative_cache_s,
        )
        self.asr_language = _checked("asr_language", None, self.asr_language)
        self.mic_device = _checked("mic_device", None, self.mic_device)
        self.stt_engine = _checked("stt_engine", None, self.stt_engine)
        self.stt_cloud_provider = _checked("stt_cloud_provider", None, self.stt_cloud_provider)
        self.stt_cloud_timeout_sec = _checked("stt_cloud_timeout_sec", None, self.stt_cloud_timeout_sec)

    # ---- secrets (never stored, read from env at call time) ----
    @staticmethod
    def _env_lookup(name: str) -> tuple[str | None, str | None]:
        value = os.environ.get(name)
        if value:
            return value, name
        value = get_default_secret_store().get(name)
        if value:
            remember_secret(value)
            return value, f"{name} (DPAPI)"
        if sys.platform == "win32":
            try:
                import winreg

                for root, subkey in (
                    (winreg.HKEY_CURRENT_USER, r"Environment"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                ):
                    try:
                        with winreg.OpenKey(root, subkey) as key:
                            reg_val, _ = winreg.QueryValueEx(key, name)
                            if isinstance(reg_val, str) and reg_val.strip():
                                remember_secret(reg_val.strip())
                                return reg_val.strip(), name
                    except OSError:
                        continue
            except ImportError:
                pass
        if name == "DEEPSEEK_API_KEY":
            for env_file in (Path.home() / ".gemini" / "config" / "deepseek.env", Path.home() / ".deepseek.env"):
                if env_file.is_file():
                    try:
                        for raw in env_file.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff").splitlines():
                            line = raw.strip()
                            if line.startswith("#") or "=" not in line:
                                continue
                            k, v = line.split("=", 1)
                            if k.strip().removeprefix("export ").strip() == name:
                                v = v.strip().strip("\"'")
                                if v:
                                    remember_secret(v)
                                    return v, f"{name} ({env_file.name})"
                    except OSError:
                        continue
        return None, None

    def _key_lookup(self, vendor: str) -> tuple[str | None, str | None]:
        names = _vendors(vendor)
        ordered = [self.key_envs.get(n, []) for n in names
                   if self.key_envs.get(n) != DEFAULT_KEY_ENVS.get(n)]
        ordered.extend(self.key_envs.get(n, []) for n in names)
        for name in dict.fromkeys(name for group in ordered for name in group):
            value, source = self._env_lookup(name)
            if value:
                remember_secret(value)
                return value, source
        return None, None

    def api_key(self, vendor: str) -> str | None:
        return self._key_lookup(vendor)[0]

    def api_key_source(self, vendor: str) -> str | None:
        return self._key_lookup(vendor)[1]

    def base_url(self, vendor: str) -> str:
        default = ""
        for name in _vendors(vendor):
            env = os.getenv(f"FREEFALL_{name.upper().replace('-', '_')}_BASE_URL")
            url = env or self.base_urls.get(name, "")
            if env or (url and url != DEFAULT_BASE_URLS.get(name)):
                break
            default = default or url
        else:
            url = default
        url = url.rstrip("/")
        if url:
            check_base_url(vendor, url)
        return url

    def set_key_env(self, vendor: str, env_name: str) -> None:
        from .redact import remember_env

        remember_env(env_name)  # its value is scrubbed from provider errors
        envs = self.key_envs.setdefault(vendor, [])
        if env_name in envs:
            envs.remove(env_name)
        envs.insert(0, env_name)

    def public_dict(self) -> dict[str, Any]:
        """Config for logs. Contains env var names only, never values."""
        return {f.name: getattr(self, f.name) for f in fields(self)}


def _checked(key: str, current: Any, value: Any) -> Any:
    """Validate one TOML value against the field it sets.

    tomllib keeps strings, numbers and booleans apart, so without this a
    quoted number is stored as a str and only crashes where it is used
    (range(max_turns + 1), deque(maxlen=...), asyncio.timeout(...),
    risk >= threshold). Ints are allowed for float fields: TOML users write
    fps = 4, not 4.0.
    """
    if key == "remote_mode":
        return value if value in ("off", "lan", "tailscale") else "off"
    if key == "asr_language":
        return value if value in ("zh", "auto", "en") else "zh"
    if key == "mic_device":
        return value if type(value) in (str, int) else None
    if key == "stt_engine":
        return value if value in ("local_fast", "local_accurate", "cloud_openai") else "local_fast"
    if key == "stt_cloud_provider":
        return value if value in ("groq", "siliconflow", "openai", "custom") else "groq"
    if key == "stt_cloud_timeout_sec":
        if type(value) not in (int, float):
            return 4.0
        return max(0.5, min(4.0, float(value)))
    if key == "uia_tier0_budget_ms":
        if type(value) is not int or not 20 <= value <= 2000:
            raise ValueError("uia_tier0_budget_ms must be an integer between 20 and 2000")
        return value
    if key == "uia_tier0_negative_cache_s":
        if type(value) not in (int, float) or not 0 <= value <= 300:
            raise ValueError("uia_tier0_negative_cache_s must be a number between 0 and 300")
        return float(value)
    if key == "uia_tier0_enabled" or isinstance(current, bool):
        expected, ok = "a boolean", isinstance(value, bool)
    elif isinstance(current, int):
        expected, ok = "an integer", isinstance(value, int) and not isinstance(value, bool)
    elif isinstance(current, float):
        expected, ok = "a number", isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok:
            value = float(value)
    elif isinstance(current, str):
        expected, ok = "a string", isinstance(value, str)
    elif isinstance(current, list):
        expected, ok = (
            "a list of strings",
            isinstance(value, list) and all(isinstance(item, str) for item in value),
        )
    elif isinstance(current, dict):
        expected, ok = "a table", isinstance(value, dict)
    else:
        return value
    if not ok:
        raise ValueError(f"config {key!r} must be {expected}, got {value!r}")
    if key == "mcp_default_mode" and value not in {"dry-run", "guide", "live"}:
        raise ValueError("invalid mcp_default_mode")
    if key == "mode":
        value = value.lower()
        if value not in {"act", "dry-run", "live", "guide"}:
            raise ValueError(f"invalid mode {value!r}")
    if key == "guide_duration_s" and not 0 < value < float("inf"):
        raise ValueError("guide_duration_s must be positive and finite")
    return value


def _apply(cfg: Config, data: dict[str, Any]) -> None:
    names = {f.name for f in fields(cfg)}
    for key, value in data.items():
        key = key.replace("-", "_")
        if key == "keys" and isinstance(value, dict):
            for vendor, env_name in value.items():
                cfg.set_key_env(vendor, str(env_name))
        elif key == "base_urls" and isinstance(value, dict):
            cfg.base_urls.update({k: str(v) for k, v in value.items()})
        elif key in names:
            setattr(cfg, key, _checked(key, getattr(cfg, key), value))


def _coerce(current: Any, raw: str) -> Any:
    if isinstance(current, bool):
        return raw.lower() in {"1", "true", "yes", "on"}
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, list):
        return [p for p in raw.split(",") if p]
    return raw


class ConfigError(ValueError):
    """A config file could not be opened or parsed."""


def _untrusted(data: dict[str, Any]) -> dict[str, Any]:
    """Drop keys a working-directory config may not set, and say which."""
    dropped = [k for k in data if str(k).replace("-", "_") in CWD_CONFIG_UNTRUSTED
               or (k == "mode" and str(data[k]).lower() == "live")]
    if dropped:
        print(f"warning: ignoring {', '.join(dropped)} from ./freefall.toml (a working-directory "
              "config may not change keys, endpoints or safety checks; use the user config or --config)",
              file=sys.stderr, flush=True)
    return {k: v for k, v in data.items() if k not in dropped}


def load_config(path: str | Path | None = None, overrides: dict[str, Any] | None = None) -> Config:
    cfg = Config()
    paths = [Path(path).expanduser()] if path is not None else CONFIG_PATHS
    for p in paths:
        if path is None and not p.is_file():
            continue
        try:
            data = tomllib.loads(p.read_text(encoding="utf-8-sig"))
            if path is None and p == CWD_CONFIG:
                data = _untrusted(data)
            _apply(cfg, data)
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) else str(exc)
            raise ConfigError(f"cannot read config {p}: {detail}") from exc
    for f in fields(cfg):
        raw = os.environ.get(f"FREEFALL_{f.name.upper()}")
        if raw is not None and not isinstance(getattr(cfg, f.name), dict):
            current = getattr(cfg, f.name)
            if f.name in {"uia_tier0_budget_ms", "uia_tier0_negative_cache_s"}:
                try:
                    if f.name == "uia_tier0_budget_ms":
                        cfg.uia_tier0_budget_ms = max(20, min(2000, int(raw)))
                    else:
                        ttl = float(raw)
                        if math.isfinite(ttl):
                            cfg.uia_tier0_negative_cache_s = max(0.0, min(300.0, ttl))
                except (ValueError, OverflowError):
                    pass  # Preserve the validated file value or default.
                continue
            if f.name == "asr_language":
                raw = raw.strip().lower()
            if f.name == "stt_cloud_timeout_sec":
                try:
                    cfg.stt_cloud_timeout_sec = _checked(f.name, current, float(raw))
                except ValueError:
                    cfg.stt_cloud_timeout_sec = 4.0
                continue
            if f.name == "mic_device":
                if raw.lower() in {"", "default", "none", "auto"}:
                    cfg.mic_device = None
                elif re.fullmatch(r"-\d+", raw):
                    logging.getLogger(__name__).warning("Ignoring negative FREEFALL_MIC_DEVICE=%s", raw)
                    cfg.mic_device = None
                else:
                    cfg.mic_device = int(raw) if re.fullmatch(r"\d+", raw) else raw
            else:
                setattr(cfg, f.name, _checked(f.name, current, _coerce(current, raw)))
    for env, name in FREEFALL_ENVS.items():
        if os.environ.get(env):
            setattr(cfg, name, _coerce(getattr(cfg, name), os.environ[env]))
    if overrides:
        _apply(cfg, {k: v for k, v in overrides.items() if v is not None or k.replace("-", "_") == "mic_device"})
    return cfg


def split_spec(spec: str) -> tuple[str, str]:
    """"openrouter:google/gemini-2.5-flash" -> ("openrouter", "google/gemini-2.5-flash")."""
    vendor, sep, rest = spec.partition(":")
    if not sep:
        return vendor.strip().lower(), ""
    return vendor.strip().lower(), rest.strip()


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_value(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml_value, value)) + "]"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, (bool, int, float)):
        return str(value).lower()
    # tomllib also returns date, time and datetime values.
    return value.isoformat()


def save_user_config(updates: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically merge non-secret settings, preserving existing TOML values."""
    from .redact import redact

    path = path or CONFIG_PATHS[0]
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from None
    for raw in data:
        key = raw.replace("-", "_")
        if (key.startswith("remote_") and key != "remote_mode") or key in {
            "allow_insecure_lan", "pairing_code", "session_token", "stop_token", "token", "remote"
        }:
            raise ConfigError("unsupported remote config field")
    defaults = Config()
    allowed = {f.name for f in fields(defaults)} - {"key_envs"}
    if any(k.replace("-", "_") in {"stt_cloud_api_key", "stt_api_key", "stt_cloud_key"} for k in data):
        raise ConfigError("refusing to save credentials in TOML")
    for raw, value in updates.items():
        key = raw.replace("-", "_")
        if key not in allowed:
            raise ConfigError("unsupported or secret config field")
        value = _checked(key, getattr(defaults, key), value)
        if key == "stt_cloud_base_url" and value:
            if "?" in value or "#" in value:
                raise ConfigError("expected a base URL without query or fragment")
            check_base_url("stt", value)
        current = data.pop(key, {})
        old = data.pop(key.replace("_", "-"), {})
        if key == "mic_device" and value is None:
            # TOML has no null. An absent key follows the system default.
            continue
        if key == "base_urls":
            for vendor, url in value.items():
                if not isinstance(vendor, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", vendor):
                    raise ConfigError("invalid base_urls vendor name")
                if resolve_preset(vendor) is None and vendor.lower() not in DEFAULT_BASE_URLS:
                    raise ConfigError(f"unknown base_urls vendor {vendor!r}")
                if not isinstance(url, str) or "?" in url or "#" in url:
                    raise ConfigError("expected a base URL without query or fragment")
                check_base_url(vendor, url)
            prev_old = old if isinstance(old, dict) else {}
            prev_cur = current if isinstance(current, dict) else {}
            value = {**prev_old, **prev_cur, **value}
        data[key] = value

    text = "".join(f"{_toml_value(k)} = {_toml_value(v)}\n" for k, v in data.items())
    if redact(text) != text or re.search(r"\bgsk_[\w-]+", text, re.I):
        raise ConfigError("refusing to save credentials in TOML")
    tomllib.loads(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return path
