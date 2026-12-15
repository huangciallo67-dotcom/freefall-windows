"""Tri-agent Windows controller: orchestrates local Codex CLI, Antigravity, and DeepSeek API."""
from __future__ import annotations

from .controller import (
    AgentResult,
    TriAgentController,
    focus_window_by_title,
    open_windows_target,
    trigger_windows_voice_typing,
)

__all__ = [
    "AgentResult",
    "TriAgentController",
    "focus_window_by_title",
    "open_windows_target",
    "trigger_windows_voice_typing",
]
