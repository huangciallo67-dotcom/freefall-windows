import queue
import threading
from collections import deque
from unittest.mock import Mock

import pytest

from freefall import instant, win_app


@pytest.fixture
def app():
    a = win_app.FreefallWindowsApp.__new__(win_app.FreefallWindowsApp)
    a.running = a._closing = a._voice_listening = a.expanded = False
    a._guide_generation = a._voice_generation = 0
    a.killswitch = a._last_voice_metrics = None
    a.task_queue = deque()
    a.ui_queue = queue.Queue()
    a.voice_engine = Mock(warm_stream=None, _stop_event=threading.Event())
    a.controller = Mock()
    a.controller.dispatch.return_value = win_app.AgentResult(target="screen", ok=True, output="ok")
    for name in ("_ensure_voice_monitor", "_clear_guide", "_cancel_rearm", "_set_toast",
                 "_append_log", "send_btn", "prompt_entry", "_format_metrics_badge"):
        setattr(a, name, Mock())
    for key in ("guide_mode", "screen_live", "codex_cwd", "codex_sandbox", "ds_model",
                "agy_autosend", "continuous_voice", "target"):
        var = Mock()
        var.get.return_value = {"target": "auto", "codex_cwd": "."}.get(key, False)
        setattr(a, key + "_var", var)
    return a


def start(app, text):
    assert app.submit_command(text) == (True, "ok")
    kind, payload = app.ui_queue.get_nowait()
    assert kind == "remote_command"
    app._run_remote_command(*payload)


def finish(app):
    kind, result = app.ui_queue.get(timeout=2)
    if kind == "voice_escape":
        kind, result = app.ui_queue.get(timeout=2)
    assert kind == "done"
    app._on_done(result)
    assert not app.running and not app._busy
    return result


@pytest.mark.parametrize("sep", ["然后", "接着", "再", "之后", "并且", "，", ",", "；", ";", "，然后"])
def test_separators(sep):
    assert instant.split_local_steps(f" 打开设置 {sep} 点击声音 ") == ["打开设置", "点击声音"]


@pytest.mark.parametrize("text", ["打开包含逗号的文件,谢谢", " 你好，然后打开设置 ", "打开设置,,点击声音",
                                  "打开设置,谢谢,点击声音", "open file, typing", "输入你好，世界"])
def test_literal(app, text):
    assert instant.split_local_steps(text) == [text]
    assert instant.split_chinese_chain(text) is None
    app.target_var.get.return_value = "screen"
    start(app, text)
    assert app._step_cancel is None
    assert finish(app).ok
    assert [c.args[1] for c in app.controller.dispatch.call_args_list] == [text.strip()]


def test_limit(app):
    text = "再".join(["点击设置"] * 6)
    assert app.submit_command(text) == (False, "invalid_command")
    app.prompt_entry.get.return_value = text
    app._submit()
    assert "invalid_command" in app._set_toast.call_args.args[0]
    assert not app._busy and app.ui_queue.empty()
    app.controller.dispatch.assert_not_called()


@pytest.mark.parametrize("remote", [True, False])
def test_serial(app, remote):
    waits = []
    steps = ["打开设置", "点击声音", "向下滚动", "输入你好", "按下回车"]

    def dispatch(target, step, **kwargs):
        assert app._busy and app.running and target == "screen"
        assert app.submit_command("刷新") == (False, "busy")
        assert kwargs["killswitch"] is app.killswitch
        app._step_cancel.wait = waits.append
        return app.controller.dispatch.return_value

    app.controller.dispatch.side_effect = dispatch
    text = "然后".join(steps)
    if remote:
        start(app, text)
    else:
        app.prompt_entry.get.return_value = text
        app._submit()
    assert finish(app).ok
    assert [c.args[1] for c in app.controller.dispatch.call_args_list] == steps
    assert waits == [0.05] * 28


def test_failure_stops_chain(app):
    app.controller.dispatch.return_value = win_app.AgentResult(target="screen", ok=False, error="failed")
    start(app, "打开设置然后点击声音")
    assert not finish(app).ok
    assert app._last_command == "failed"
    app.controller.dispatch.assert_called_once()


@pytest.mark.parametrize("source", ["remote_ws_stop", "escape", "generation", "killswitch"])
def test_interrupt_gap(app, source):
    waiting = threading.Event()

    def dispatch(*args, **kwargs):
        wait = app._step_cancel.wait

        def gap(timeout):
            waiting.set()
            return wait(timeout)

        app._step_cancel.wait = gap
        return app.controller.dispatch.return_value

    app.controller.dispatch.side_effect = dispatch
    start(app, "打开设置然后点击声音再输入你好")
    assert waiting.wait(2)
    if source == "escape":
        app._on_voice_escape()
    elif source == "generation":
        app._voice_generation += 1
    elif source == "killswitch":
        app.killswitch.trigger("stop")
    else:
        app.trigger_estop(source)
    if source in {"remote_ws_stop", "escape"}:
        assert not app._busy
    assert finish(app).meta["cancelled"]
    assert app._last_command == "cancelled"
    app.controller.dispatch.assert_called_once()
