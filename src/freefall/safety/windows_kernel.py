"""Shared Windows action checks. Inspect again immediately before sending input."""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from typing import Any

from .. import _win32
from ..commands import GUIDE_VERBS, Command
from ..config import Config
from . import KillSwitch, SafetyGate

_NATIVE_INSPECT_AT = _win32.inspect_window_at
CONSOLE_WINDOW_CLASSES: frozenset[str] = frozenset({"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty"})
DESKTOP_CLASSES: frozenset[str] = frozenset({"Progman", "WorkerW"})
TASKBAR_CLASSES: frozenset[str] = frozenset({"Shell_TrayWnd", "Shell_SecondaryTrayWnd"})


@dataclass(frozen=True)
class SafetyCheckResult:
    allowed: bool
    reason: str = ""
    blocked: bool = False
    uipi_blocked: bool = False
    info: Any = None


def _get(info, name, default=None):
    return info.get(name, default) if isinstance(info, dict) else getattr(info, name, default)


def _classes(info):
    return {_get(info, "class_name"), _get(info, "root_class_name")}


def _deny(reason, info=None):
    return SafetyCheckResult(False, reason, True, reason == "uipi_blocked", info)


class WindowsActionKernel:
    def __init__(self, config: Config | None = None, *, killswitch: KillSwitch | None = None,
                 gate: SafetyGate | None = None):
        self.config = config
        self.killswitch = killswitch or KillSwitch()
        self.gate = gate or SafetyGate()

    @staticmethod
    def is_console_window(info_or_class) -> bool:
        if isinstance(info_or_class, str):
            return info_or_class in CONSOLE_WINDOW_CLASSES
        return bool(_classes(info_or_class) & CONSOLE_WINDOW_CLASSES)

    @staticmethod
    def is_self_window(info_or_dict) -> bool:
        return bool(_get(info_or_dict, "blocked_reason") == "self_process"
                    or _get(info_or_dict, "self_window") or _get(info_or_dict, "pid") == os.getpid())

    def check_killswitch(self, switch: KillSwitch | None = None) -> SafetyCheckResult:
        if (switch or self.killswitch).stopped:
            return _deny("emergency_stop")
        return SafetyCheckResult(True)

    def _window(self, info, allow_desktop, allow_console, *, require_hwnd: bool = True):
        reason = _get(info, "blocked_reason")
        classes = _classes(info) - {None, ""}
        if _get(info, "uipi_blocked") or reason == "uipi_blocked":
            return _deny("uipi_blocked", info)
        if self.is_self_window(info):
            return _deny("self_process", info)
        if _get(info, "overlay"):
            return _deny("overlay", info)
        if not allow_console and self.is_console_window(info):
            return _deny("console_window", info)
        if classes & TASKBAR_CLASSES:
            return _deny("protected_shell", info)
        if reason and reason != "protected_shell":
            return _deny(reason, info)
        is_desktop = bool(classes & DESKTOP_CLASSES)
        if reason == "protected_shell" or (classes & _win32.PROTECTED_SHELL_CLASSES):
            if not (allow_desktop and is_desktop):
                return _deny("protected_shell", info)
        elif not _get(info, "safe", True):
            return _deny("unsafe_window", info)
        if require_hwnd and not _get(info, "hwnd"):
            return _deny("no_foreground_window", info)
        return SafetyCheckResult(True, info=info)

    def check_foreground(self, *, allow_desktop: bool = False, allow_console: bool = False,
                         inspect_fg=None, inspect_ocr=None) -> SafetyCheckResult:
        info = (inspect_fg or _win32.inspect_foreground_window)()
        result = self._window(info, allow_desktop, allow_console)
        if allow_desktop and result.reason == "self_process":
            target = (inspect_ocr or _win32.inspect_ocr_target)()
            if not target:
                return SafetyCheckResult(True)  # Desktop, never the HUD itself.
            info = target[0] if isinstance(target, tuple) else target
            result = self._window(info, allow_desktop, allow_console)
            if result.reason == "self_process":
                return SafetyCheckResult(True)
        return result

    def check_point(self, x: float, y: float, *, expected_hwnd: int = 0, allow_desktop: bool = False,
                    allow_console: bool = False, inspect_at=None) -> SafetyCheckResult:
        inspect = inspect_at or _win32.inspect_window_at
        info = inspect(x, y)
        hwnd = _get(info, "hwnd")
        if inspect is _NATIVE_INSPECT_AT and hwnd and sys.platform == "win32" and not any(_classes(info)):
            name = _win32._class_name(_win32._window_api(), hwnd)
            if not name and not _get(info, "uipi_blocked"):
                return _deny("unsafe_window", info)
            info = dict(info, root_class_name=name)
        require_hwnd = not (isinstance(info, dict) and "hwnd" not in info and not expected_hwnd)
        result = self._window(info, allow_desktop, allow_console, require_hwnd=require_hwnd)
        if result.allowed and expected_hwnd and hwnd != expected_hwnd:
            return _deny("window_changed", info)
        return result

    def check_command(self, cmd: Command, *, guide: bool = False,
                      switch: KillSwitch | None = None) -> SafetyCheckResult:
        if guide and cmd.verb not in GUIDE_VERBS:
            return _deny("guide_mode")
        verdict = self.gate.rule_check(cmd)
        if verdict and verdict.action in ("deny", "confirm"):
            return _deny("safety_gate_" + verdict.action)
        return self.check_killswitch(switch)

    def start_live_monitor(self, switch: KillSwitch, *, on_kill=None) -> tuple[Any, str | None]:
        from ..act.interrupt import UserInputMonitor

        monitor = UserInputMonitor(switch, on_kill=on_kill)
        monitor.start()
        error = monitor.error
        if error:
            monitor.stop()
            return None, error
        return monitor, None

    @staticmethod
    def validate_open_target_safe(target: str) -> SafetyCheckResult:
        stripped = target.strip() if isinstance(target, str) else ""
        if (not stripped or not target.isprintable()
                or re.search(r"[&|;`$><]", target)
                or re.match(r"(?i)(?:javascript|vbscript|file|ms-msdt|search-ms|mhtml):", stripped)
                or re.search(
                    r'(?i)(?:^|[\\/\s"\'])(?:cmd|powershell|pwsh|wscript|cscript|mshta|rundll32|regsvr32|hh|wt|certutil|bitsadmin)(?:\.exe)?(?=$|[\s"\'/])',
                    stripped,
                )):
            return _deny("unsafe_open_target")
        return SafetyCheckResult(True)
