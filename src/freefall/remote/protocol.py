import json
import re
import unicodedata
from dataclasses import dataclass

PROTOCOL_VERSION = "1"
MAX_WS_FRAME_BYTES = 4096
MAX_STOP_FRAME_BYTES = 1024
ALLOWED_OPS = frozenset({"pair", "auth", "ping", "status", "pause", "resume", "stop", "command"})
ERROR_CODES = frozenset({"ok", "unsupported", "unauthorized", "invalid_code", "rate_limited",
                         "estop_latched", "bad_frame", "origin_denied", "auth_timeout",
                         "invalid_command", "paused", "busy"})


def valid_command(text: object) -> bool:
    return (isinstance(text, str)
            and not any(unicodedata.category(c) in {"Cc", "Cs"} for c in text)
            and 1 <= len(text.strip()) <= 120)


@dataclass(frozen=True)
class RemoteStateSnapshot:
    state: str
    paused: bool
    estop_latched: bool
    mic_status: str
    recovery_reason: str
    tls_enabled: bool
    transport_mode: str
    ts_ms: int
    last_command: str = ""


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_):
    raise ValueError


def parse_client_frame(raw: str | bytes, *, max_bytes: int) -> dict:
    try:
        if not isinstance(raw, (str, bytes)) or len(raw) > max_bytes:
            raise ValueError
        encoded = raw.encode() if isinstance(raw, str) else raw
        if len(encoded) > max_bytes:
            raise ValueError
        frame = json.loads(encoded.decode(), object_pairs_hook=_unique_fields,
                           parse_constant=_invalid_constant)
        if not isinstance(frame, dict) or not isinstance(frame.get("op"), str):
            raise ValueError
        if not frame["op"]:
            raise ValueError
        for key in ("op", "req_id"):
            if key in frame:
                if not isinstance(frame[key], str):
                    raise ValueError
                frame[key].encode()
        return frame
    except (ValueError, RecursionError):
        raise ValueError("bad_frame") from None


def make_ack(op: str, ok: bool, *, req_id: str | None = None, code: str = "ok",
             message: str = "", data: dict | None = None) -> dict:
    ack = {"type": "ack", "op": op, "ok": ok, "code": code}
    if req_id is not None:
        ack["req_id"] = req_id
    if message:
        ack["message"] = message
    if data is not None:
        ack["data"] = data
    return ack


def make_event(event: str, data: dict) -> dict:
    return {"type": "event", "event": event, "data": data}


def redact_secret(text: str) -> str:
    text = re.sub(r"""(?i)((?:\w*token|\w*code)["']?\s*[:=]\s*["']?|bearer\s+)[^\s"',&}]+""",
                  r"\1[REDACTED]", text)
    return re.sub(r"[A-Za-z0-9_-]{43,}|(?<!\d)\d{6}(?!\d)", "[REDACTED]", text)
