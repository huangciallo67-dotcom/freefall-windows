"""Tests for Freefall Windows Edition: Codex Windows discovery, DeepSeek provider, and Tri-Agent controller."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.agents.controller import TriAgentController, classify_target
from freefall.cli import build_parser
from freefall.config import Config
from freefall.decide import get_decider
from freefall.providers import chatgpt, get_provider
from freefall.providers.base import Frame, Message
from freefall.providers.deepseek import DeepSeekProvider, _build_payload


def test_classify_target_routes_by_intent():
    assert classify_target("点击屏幕左上角关闭按钮") == "screen"
    assert classify_target("打开明日方舟。") == "screen"
    assert classify_target("帮我让反重力新建一个对话整理笔记") == "antigravity"
    assert classify_target("用 Codex 重构一下这个 Python 脚本") == "codex"
    assert classify_target("请 DeepSeek 深度推演一下这个方案的风险") == "deepseek"
    assert classify_target("帮我把这段英文摘要翻译成中文") == "deepseek"


def test_chinese_instant_commands_match_with_zero_model_delay():
    from freefall import instant

    assert instant.match("打开明日方舟。") == instant.Intent("open", text="明日方舟")
    assert instant.match("打开《明日子方舟》") == instant.Intent("open", text="明日子方舟")
    assert instant.match("帮我打开微信") == instant.Intent("open", text="微信")
    assert instant.match("启动 Steam！") == instant.Intent("open", text="Steam")
    assert instant.match("往下滚") == instant.Intent("scroll", dy=360)
    assert instant.match("往上滑一点") == instant.Intent("scroll", dy=-240)
    assert instant.match("回到桌面").kind == "press"
    assert instant.match("新建标签页").kind == "press"
    assert instant.match("下一页").kind == "press"
    assert instant.match("返回").kind == "press"
    assert instant.match("空格").kind == "press"
    assert instant.match("向右").kind == "press"
    assert instant.match("输入 你好世界") == instant.Intent("type", text="你好世界")
    # Multi-step phrases & screen-visual clicks must fall through to the vision planner model!
    assert instant.match("打开记事本并输入你好") is None
    assert instant.match("打开浏览器搜索今日新闻") is None
    assert instant.match("帮我点一下开始唤醒") == instant.Intent("click_text", text="开始唤醒")
    assert instant.match("点作战。") == instant.Intent("click_text", text="作战")
    assert instant.match("双击开始游戏") == instant.Intent("click_text", text="开始游戏", count=2)


def test_ocr_line_matcher_stitches_cjk_characters():
    from freefall.capture.ocr_win import match_ocr_lines

    lines = [
        {
            "text": "点击 开始唤醒 进入",
            "words": [
                {"t": "点", "x": 100, "y": 500, "w": 20, "h": 24},
                {"t": "击", "x": 122, "y": 500, "w": 20, "h": 24},
                {"t": "开", "x": 160, "y": 500, "w": 24, "h": 26},
                {"t": "始", "x": 186, "y": 500, "w": 24, "h": 26},
                {"t": "唤", "x": 212, "y": 500, "w": 24, "h": 26},
                {"t": "醒", "x": 238, "y": 500, "w": 24, "h": 26},
            ],
        },
        {
            "text": "作 战",
            "words": [
                {"t": "作", "x": 900, "y": 300, "w": 40, "h": 40},
                {"t": "战", "x": 950, "y": 300, "w": 40, "h": 40},
            ],
        },
    ]
    m1 = match_ocr_lines(lines, "开始唤醒")
    assert m1 is not None and m1.score == 1.0 and 205 <= m1.x <= 216 and 510 <= m1.y <= 516
    m2 = match_ocr_lines(lines, "作战")
    assert m2 is not None and m2.score == 1.0 and 940 <= m2.x <= 950


def test_deepseek_provider_strips_images_and_omits_reasoner_temperature():
    frame = Frame(b"\xff\xd8jpeg", 1280, 720, 0.0)
    msgs = [Message("system", "sys"), Message("user", "evaluate")]

    chat_payload = _build_payload("deepseek-chat", msgs, [frame], 400)
    assert chat_payload["temperature"] == 0.2
    assert isinstance(chat_payload["messages"][-1]["content"], str)
    assert "1280x720" in chat_payload["messages"][-1]["content"]

    reasoner_payload = _build_payload("deepseek-reasoner", msgs, [], 400)
    assert "temperature" not in reasoner_payload


def test_deepseek_provider_and_structured_decider_registration():
    cfg = Config()
    p = get_provider("deepseek:", cfg)
    assert isinstance(p, DeepSeekProvider)
    assert p.model == "deepseek-chat"
    assert p.supports_images is False

    decider = get_decider("structured:deepseek:deepseek-chat", cfg)
    assert decider.name == "structured:deepseek:deepseek-chat"


def test_cli_parses_win_and_dispatch_subcommands():
    parser = build_parser()
    win_args = parser.parse_args(["win", "--cwd", "C:/tmp"])
    assert win_args.cmd == "win" and win_args.cwd == "C:/tmp"

    disp_args = parser.parse_args(["dispatch", "deepseek", "hello", "--model", "deepseek-reasoner", "--json"])
    assert disp_args.cmd == "dispatch"
    assert disp_args.target == "deepseek"
    assert disp_args.model == "deepseek-reasoner"
    assert disp_args.as_json is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific Codex check")
def test_windows_chatgpt_ownership_and_env_keep():
    assert chatgpt.ownership_issue() is None
    env = chatgpt.child_env(
        r"C:\Program Files\WindowsApps\OpenAI.Codex\app\resources\codex.exe",
        env={"SYSTEMROOT": r"C:\Windows", "USERPROFILE": r"C:\Users\test", "OPENAI_API_KEY": "sk-secret"},
    )
    assert "SYSTEMROOT" in env
    assert "USERPROFILE" in env
    assert "OPENAI_API_KEY" not in env


def test_antigravity_api_channel_with_mock_server(monkeypatch):
    import http.server
    import threading

    received = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            received["path"] = self.path
            received["csrf"] = self.headers.get("x-antigravity-csrf-token")
            received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            resp = json.dumps({"conversation": {"id": "conv-test-123", "state": {"runState": "RUN_STATE_RUNNING"}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", f"127.0.0.1:{port}")
        monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "csrf-xyz")
        ctrl = TriAgentController(Config())
        res = ctrl.run_antigravity("整理今天的进展")
        assert res.ok is True
        assert res.channel == "antigravity-api"
        assert res.meta["conversation_id"] == "conv-test-123"
        assert received["path"] == "/product.v1.ConversationService/CreateConversation"
        assert received["csrf"] == "csrf-xyz"
        assert received["body"]["prompt"] == [{"text": "整理今天的进展"}]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def ocr_foreground(monkeypatch):
    # The click target's separate UIPI verdict comes from inspect_window_at.
    info = SimpleNamespace(hwnd=100, pid=os.getpid() + 1)
    monkeypatch.setattr("freefall._win32.inspect_foreground_window", lambda: info)
    monkeypatch.setattr("freefall._win32._check_pid_uipi_blocked", lambda pid: False)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows UIPI detection test")
def test_ocr_click_reports_uipi_instead_of_silent_success(monkeypatch, ocr_foreground):
    from PIL import Image

    from freefall.capture.ocr_win import OCRMatch
    from freefall.types import DisplayGeometry

    class FakeBackend:
        def grab(self, display, max_edge):
            return Image.new("RGB", (2560, 1600), "black")

    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda idx=0: DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer="mss": FakeBackend())
    monkeypatch.setattr(
        "freefall.capture.ocr_win.find_text_on_image",
        lambda img, q, **kw: OCRMatch(q, "开始游戏", 1.0, 1960.0, 1195.0, 120.0, 32.0),
    )
    monkeypatch.setattr("freefall._win32.get_active_target_window_rect", lambda: None)
    monkeypatch.setattr(
        "freefall._win32.inspect_window_at",
        lambda x, y: {"hwnd": 100, "pid": 43384, "title": "鹰角启动器", "target_elevated": True, "self_elevated": False, "uipi_blocked": True},
    )

    ctrl = TriAgentController(Config())
    res = asyncio.run(ctrl.run_screen_task("双击开始游戏", live=True))
    assert res.ok is False
    assert res.channel == "instant-ocr-uipi"
    assert res.meta["uipi_blocked"] is True
    assert "鹰角启动器" in (res.error or "")
    assert "管理员" in (res.error or "")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR click focus+timing test")
def test_ocr_click_focuses_and_double_clicks_when_not_uipi_blocked(monkeypatch, ocr_foreground):
    from PIL import Image

    from freefall.capture.ocr_win import OCRMatch
    from freefall.types import DisplayGeometry

    class FakeBackend:
        def grab(self, display, max_edge):
            return Image.new("RGB", (2560, 1600), "black")

    posted = []

    class FakeInput:
        def post(self, ev):
            posted.append((ev.kind, ev.button, ev.x, ev.y))

    focused = []
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda idx=0: DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer="mss": FakeBackend())
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live=True: FakeInput())
    monkeypatch.setattr(
        "freefall.capture.ocr_win.find_text_on_image",
        lambda img, q, **kw: OCRMatch(q, "开始游戏", 1.0, 1960.0, 1195.0, 120.0, 32.0),
    )
    monkeypatch.setattr("freefall._win32.get_active_target_window_rect", lambda: None)
    monkeypatch.setattr(
        "freefall._win32.inspect_window_at",
        lambda x, y: {"hwnd": 100, "pid": 43384, "title": "鹰角启动器", "target_elevated": True, "self_elevated": True, "uipi_blocked": False},
    )
    monkeypatch.setattr("freefall._win32.focus_window_at", lambda x, y: (focused.append((x, y)) or 100))

    ctrl = TriAgentController(Config())
    res = asyncio.run(ctrl.run_screen_task("双击开始游戏", live=True))
    assert res.ok is True
    assert res.channel == "instant-ocr"
    assert res.meta["clicks"] == 2
    assert focused == [(1960.0, 1195.0)]
    assert [p[0] for p in posted] == ["mouse_move", "mouse_down", "mouse_up", "mouse_down", "mouse_up"]
    assert {event[2:] for event in posted} == {(1960.0, 1195.0)}


def test_local_voice_transcript_cleaning():
    from freefall.voice_win import clean_transcript

    assert clean_transcript("<|zh|><|NEUTRAL|><|Speech|><|woitn|> 双击开始游戏 ") == "双击开始游戏"
    assert clean_transcript("  打开  明日方舟  ") == "打开 明日方舟"
    assert clean_transcript("") == ""


def test_rapidocr_box_matcher_and_natural_chinese_click():
    from freefall import instant
    from freefall.capture.ocr_win import match_rapidocr_boxes

    boxes = [
        ([[700, 110], [745, 110], [745, 134], [700, 134]], "品登录", 0.89),
        ([[740, 465], [822, 465], [822, 493], [740, 493]], "开始游戏", 0.999),
    ]
    m1 = match_rapidocr_boxes(boxes, "开始游戏")
    assert m1 is not None and m1.score == 1.0 and 779 <= m1.x <= 783 and 477 <= m1.y <= 481
    m2 = match_rapidocr_boxes(boxes, "登录")
    assert m2 is not None and m2.score >= 0.9 and m2.x > 722  # offset past leading icon char
    assert match_rapidocr_boxes(boxes, "开始游戏", exclude_rect=(730, 450, 830, 500)) is None

    assert instant.match("你帮我双击右下角蓝色的开始游戏吧") == instant.Intent("click_text", text="开始游戏", count=2)
    assert instant.match("点开始游戏") == instant.Intent("click_text", text="开始游戏")
    assert instant.match("点开始唤醒") == instant.Intent("click_text", text="开始唤醒")
    assert instant.match("点开设置") == instant.Intent("click_text", text="设置")
    assert instant.match("点一下登录按钮啊") == instant.Intent("click_text", text="登录")


def test_multistep_chinese_chain_parsing_and_voice_filters():
    from freefall import instant
    from freefall.voice_win import is_filler_noise, is_stop_voice_command

    assert instant.match("等3秒") == instant.Intent("wait", dx=3000)
    assert instant.match("等待五秒") == instant.Intent("wait", dx=5000)
    assert instant.split_chinese_chain("打开明日方舟，等5秒，点击开始游戏，然后点开始唤醒") == [
        "打开明日方舟",
        "等5秒",
        "点击开始游戏",
        "点开始唤醒",
    ]
    assert instant.split_chinese_chain("往下滚，再往下滚，点击确认") == ["往下滚", "往下滚", "点击确认"]
    # Complex open-ended tasks must NOT be split so Codex Vision handles them holistically
    assert instant.split_chinese_chain("打开浏览器然后帮我搜索今天的新闻") is None
    assert instant.split_chinese_chain("打开明日方舟") is None

    assert is_stop_voice_command("停止监听。") is True
    assert is_stop_voice_command("开始游戏") is False
    assert is_filler_noise("嗯。") is True
    assert is_filler_noise("作战") is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR chain execution test")
def test_windows_multistep_chain_execution(monkeypatch, ocr_foreground):
    from PIL import Image

    from freefall.capture.ocr_win import OCRMatch
    from freefall.types import DisplayGeometry

    # End-to-end 3-step chain execution (open -> wait -> click_text with delayed OCR appearance)
    opened = []
    clicked = []
    ocr_calls = {"n": 0}

    class FakeBackend:
        def grab(self, display, max_edge):
            return Image.new("RGB", (2560, 1600), "black")

    class FakeInput:
        def post(self, ev):
            if ev.kind == "mouse_down":
                clicked.append((ev.x, ev.y))

    def fake_ocr(img, q, **kw):
        ocr_calls["n"] += 1
        # Simulate button appearing on second poll after loading screen
        if q == "开始唤醒" and ocr_calls["n"] == 1:
            return None
        return OCRMatch(q, q, 1.0, 1280.0, 900.0, 140.0, 40.0)

    monkeypatch.setattr("freefall.agents.controller.open_windows_target", lambda name: (opened.append(name) or (True, f"Opened {name}")))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda idx=0: DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda prefer="mss": FakeBackend())
    monkeypatch.setattr("freefall.act.backend.make_input_backend", lambda live=True: FakeInput())
    monkeypatch.setattr("freefall.capture.ocr_win.find_text_on_image", fake_ocr)
    monkeypatch.setattr("freefall._win32.get_active_target_window_rect", lambda: None)
    monkeypatch.setattr(
        "freefall._win32.inspect_window_at",
        lambda x, y: {"hwnd": 100, "pid": 43384, "title": "明日方舟", "target_elevated": True, "self_elevated": True, "uipi_blocked": False},
    )
    monkeypatch.setattr("freefall._win32.focus_window_at", lambda x, y: 100)

    ctrl = TriAgentController(Config())
    res = asyncio.run(ctrl.run_screen_task("打开明日方舟，等0.2秒，点开始唤醒", live=True))
    assert res.ok is True
    assert res.channel == "instant-chain"
    assert res.meta["steps"] == 3
    assert opened == ["明日方舟"]
    assert clicked == [(1280.0, 900.0)]
    assert ocr_calls["n"] == 2


def test_rapidocr_row_stitching_and_pinyin_homophones():
    from freefall.capture.ocr_win import match_rapidocr_boxes

    # Widely spaced game UI letters ('作' + '战', '开 始' + '唤 醒')
    spaced = [
        ([[100, 200], [136, 200], [136, 240], [100, 240]], "作", 0.98),
        ([[165, 202], [202, 202], [202, 242], [165, 242]], "战", 0.98),
        ([[400, 500], [490, 500], [490, 540], [400, 540]], "开始", 0.99),
        ([[520, 500], [610, 500], [610, 540], [520, 540]], "唤醒", 0.99),
        ([[700, 300], [790, 300], [790, 340], [700, 340]], "基建", 0.99),
    ]
    m_zz = match_rapidocr_boxes(spaced, "作战")
    assert m_zz is not None and m_zz.score == 1.0 and 145 <= m_zz.x <= 156
    # Homophone voice-recognition typos require optional `pypinyin` (`pip install -e ".[win-voice]"`)
    if importlib.util.find_spec("pypinyin") is not None:
        m_homo1 = match_rapidocr_boxes(spaced, "做战")
        assert m_homo1 is not None and m_homo1.score >= 0.90 and 145 <= m_homo1.x <= 156
        m_homo2 = match_rapidocr_boxes(spaced, "开始换醒")
        assert m_homo2 is not None and m_homo2.score >= 0.90 and 500 <= m_homo2.x <= 512
        m_homo3 = match_rapidocr_boxes(spaced, "基件")
        assert m_homo3 is not None and m_homo3.score >= 0.90 and 740 <= m_homo3.x <= 750
