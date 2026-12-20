"""Read-only bundle resources and per-user writable data."""
import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", None) or Path(sys.executable).resolve().parent)
    return Path(__file__).resolve().parents[2]


def _override(name: str) -> Path | None:
    value = os.getenv(name, "").strip().strip("\"'")
    return Path(value).expanduser() if value else None


def local_app_data_dir() -> Path:
    override = _override("FREEFALL_LOCAL_DATA_DIR")
    if override:
        return override
    if sys.platform == "win32":
        base = _override("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        base = _override("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return base / "freefall-windows"


def models_root_dir() -> Path:
    return _override("FREEFALL_MODEL_DIR") or local_app_data_dir() / "models"


def sensevoice_model_dir() -> Path:
    return _override("FREEFALL_ASR_MODEL_DIR") or models_root_dir() / "sense-voice-int8"


def legacy_sensevoice_model_dir() -> Path:
    return Path.home() / ".freefall" / "models" / "sense-voice-int8"


def bundled_aliases_path() -> Path:
    return bundle_root() / "config" / "app_aliases.json"


def resolve_aliases_path() -> Path:
    return _override("FREEFALL_APP_ALIASES_PATH") or (
        local_app_data_dir() / "config" / "app_aliases.json" if is_frozen()
        else bundled_aliases_path()
    )


def secrets_dpapi_path() -> Path:
    return local_app_data_dir() / "secrets.dpapi"


def mcp_bridge_path() -> Path:
    return local_app_data_dir() / "mcp-bridge.json"


def mcp_audit_log_path() -> Path:
    return local_app_data_dir() / "mcp_audit.jsonl"
