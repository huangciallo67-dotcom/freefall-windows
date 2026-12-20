import asyncio
import sys
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

np = pytest.importorskip("numpy")

from freefall import instant, voice_win as voice


def tone(hz):
    t = np.arange(voice.CHUNK_SAMPLES) / voice.SAMPLE_RATE
    return (0.2 * np.sin(2 * np.pi * hz * t)).astype("float32")


def test_warm_mic_pre_roll_and_flush():
    mic = voice.WarmMicStream()
    for i in range(20):
        mic._callback(np.full((320, 1), i, dtype="float32"), 320, None, None)
    assert [frame[0] for frame in mic.get_pre_roll()] == list(range(5, 20))
    mic.flush()
    assert not mic.get_pre_roll()
    assert mic.read_chunk(timeout_s=0) is None


def listen(frames, text, *, floor=lambda: 0.002, **kwargs):
    chunks = iter(frames)
    mic = SimpleNamespace(is_running=lambda: True, get_pre_roll=list,
                          get_noise_floor=floor, read_chunk=lambda timeout_s: next(chunks))
    engine = voice.LocalVoiceEngine()
    engine._recognizer = object()
    engine.transcribe_samples = Mock(return_value=voice.VoiceResult(ok=True, text=text, engine="mock"))
    if callable(text):
        engine.transcribe_samples.side_effect = text
    result = engine.listen_once(warm_stream=mic, initial_silence_s=0.4, **kwargs)
    return result, engine.transcribe_samples


def test_speech_start_once_despite_short_pauses():
    start = Mock()
    quiet, speech = tone(0), tone(900)
    frames = [speech] * 2 + [quiet] * 3 + ([speech] * 6 + [quiet] * 4) * 3 + [quiet] * 30
    for count in (1, 2):
        result, _ = listen(frames, "确定", on_speech_start=start)
        assert result.ok and start.call_count == count


def test_vad_rejects_keyboard_impulse_and_low_freq_fan():
    quiet = tone(0)
    for noise in ([tone(900)] + [quiet] * 20, [tone(100)] * 21):
        result, decode = listen(noise, "下滑")
        assert not result.ok and "未检测到说话" in result.error
        decode.assert_not_called()
    result, decode = listen([tone(hz) for hz in (350, 500, 700, 900, 1200, 1900)]
                            + [quiet] * 20, "下滑", max_record_s=0.4)
    assert result.ok and result.metrics.speech_ms == 120
    decode.assert_called_once()


class InlinePool:
    def __init__(self, **kwargs):
        pass

    def submit(self, fn, audio):
        future = Future()
        future.set_result(fn(audio))
        return future

    def shutdown(self, **kwargs):
        pass


def test_speculative_early_stop_complete_vs_incomplete_prefix(monkeypatch):
    monkeypatch.setattr(voice, "ThreadPoolExecutor", InlinePool)
    for text in ("下滑", "点确定", "点击", "打开", "输入"):
        complete = text in ("下滑", "点确定")
        assert instant.is_complete_fast_command(text) is complete
        result, _ = listen([tone(700)] * 18 + [tone(0)] * 20, text,
                           early_stop_silence_s=0.16, end_silence_s=0.32,
                           pending_verb_end_silence_s=0.32,
                           fast_command_matcher=lambda _: True)
        assert result.ok and result.text == text
        assert result.metrics.early_stopped is complete
        assert result.metrics.tail_wait_ms == (160 if complete else 320)


def test_default_asr_threads_caps_at_12(monkeypatch):
    monkeypatch.delenv("FREEFALL_ASR_THREADS", raising=False)
    monkeypatch.setattr(voice.os, "cpu_count", lambda: 32)
    assert voice.get_default_asr_threads() == 12
    monkeypatch.setenv("FREEFALL_ASR_THREADS", "7")
    assert voice.get_default_asr_threads() == 7


def test_trim_trailing_silence_and_short_audio_guard(monkeypatch):
    audio = np.concatenate([tone(600)] * 6 + [tone(0)] * 20)
    trimmed = voice.trim_trailing_silence(audio, 0.01)
    np.testing.assert_array_equal(trimmed, audio[:3200])
    engine = voice.LocalVoiceEngine()
    get_rec = Mock(side_effect=AssertionError("unexpected ONNX load"))
    monkeypatch.setattr(engine, "_get_recognizer", get_rec)
    assert not engine.transcribe_samples(audio[:1279]).ok
    get_rec.assert_not_called()


def test_noise_floor_empty_levels_and_echo_mute_gate():
    mic = voice.WarmMicStream()
    # First frames are all voiced -> hangover appends None, levels is empty, must not raise IndexError!
    for _ in range(5):
        mic._callback(tone(700).reshape(-1, 1), voice.CHUNK_SAMPLES, None, None)
    floor = mic.get_noise_floor()
    assert 0.002 <= floor <= 0.035

    # Echo mute gate drops frames during acoustic decay window
    mic.flush(mute_ms=150)
    mic._callback(tone(700).reshape(-1, 1), voice.CHUNK_SAMPLES, None, None)
    assert not mic.get_pre_roll()
    assert mic.read_chunk(timeout_s=0) is None
    assert mic._begin_utterance(replay_pre_roll=False) == []


def open_with_pause(pause):
    def decode(audio):
        text = "打开明日方舟" if len(audio) > (18 + pause) * voice.CHUNK_SAMPLES else "打开"
        return voice.VoiceResult(ok=True, text=text, engine="mock")

    return listen([tone(700)] * 18 + [tone(0)] * pause + [tone(900)] * 20 + [tone(0)] * 50,
                  decode, fast_command_matcher=instant.is_complete_fast_command)[0]


def test_pause_after_open_035s_completes_full_command(monkeypatch):
    class DelayedPool(InlinePool):
        def submit(self, fn, audio):
            # Keep the final preview in flight so the pending prefix forces a full decode.
            if len(audio) >= (18 + 18 + 20) * voice.CHUNK_SAMPLES:
                return Future()
            return super().submit(fn, audio)

    monkeypatch.setattr(voice, "ThreadPoolExecutor", DelayedPool)
    result = open_with_pause(18)
    assert result.ok and result.text == "打开明日方舟"
    assert not result.metrics.early_stopped


def test_pause_after_open_050s_extends_to_750ms_and_resets(monkeypatch):
    monkeypatch.setattr(voice, "ThreadPoolExecutor", InlinePool)
    prefix, _ = listen([tone(700)] * 18 + [tone(0)] * 45, "打开",
                       fast_command_matcher=instant.is_complete_fast_command)
    assert prefix.ok and prefix.metrics.tail_wait_ms == 760
    result = open_with_pause(25)
    assert result.ok and result.text == "打开明日方舟"
    assert result.metrics.tail_wait_ms == (260 if result.metrics.early_stopped else 420)


PREFIXES = "打开 启动 运行 点击 点 输入 打字 搜索 查找 关闭 关掉 切换 切换到 点开 右击 按一下 开启 帮我 请 然后 右键点击 双击点击".split()
WHITELIST = "回车 返回 下滑 复制 粘贴 搜索框 打开微信".split()


# P0-1：独立盲点指令已完整，无需等待目标词。
@pytest.mark.parametrize("text", ["点一下", "双击", "右键", "帮我点一下吧"])
def test_complete_blind_click_commands(text):
    assert instant.is_pending_verb_prefix(text) is False
    assert instant.is_complete_fast_command(text) is True


@pytest.mark.parametrize("text", PREFIXES + ["请打开。", " 查找？ ", "打开一下", "点击这个",
                                           "帮我打开一下"] + WHITELIST)
def test_incomplete_prefixes_and_whitelist_matrix(text):
    if text in PREFIXES:
        assert text in instant.INCOMPLETE_PREFIXES
    assert instant.is_pending_verb_prefix(text) is (text not in WHITELIST)
    assert instant.is_complete_fast_command(text) is (text in WHITELIST)
    if text == "查找":
        mod = "control" if sys.platform == "win32" else "cmd"
        assert instant.match(text) == instant.Intent("press", keys=(mod, "f"))


def test_vad_hysteresis_and_weak_hangover_prevents_stickiness(monkeypatch):
    floor = Mock(side_effect=[0.002] * 3)
    weak = np.full(voice.CHUNK_SAMPLES, voice._threshold(0.002) * 0.9, dtype="float32")
    monkeypatch.setattr(voice, "speech_band_ratio", lambda frame: 0.40 if frame is weak else 0.50)
    result, _ = listen([tone(700)] * 18 + [weak] * 50, "下滑", floor=floor)
    assert result.ok and floor.call_count == 3
    assert result.metrics.speech_ms == 360 + 200
    assert result.metrics.tail_wait_ms == 420


def test_pause_flush_triggers_once_when_new_voice_zero(monkeypatch):
    submissions = []
    count = 0

    def level(*args):
        nonlocal count
        count += 1

    class RecordingPool(InlinePool):
        def submit(self, fn, audio):
            submissions.append(count)
            return super().submit(fn, audio)

    monkeypatch.setattr(voice, "ThreadPoolExecutor", RecordingPool)
    result, _ = listen([tone(700)] * 18 + [tone(0)] * 30, "下滑", on_level=level,
                       on_interim=lambda *args: None, end_silence_s=0.60)
    assert result.ok and submissions == [9, 18, 18 + 7]


@pytest.mark.parametrize("live", [False, True])
def test_win_app_uses_default_silence_and_controller_blocks_bare_open(monkeypatch, live):
    from freefall.agents.controller import TriAgentController
    from freefall.config import Config

    source = Path(voice.__file__).with_name("win_app.py").read_text(encoding="utf8")
    assert "end_silence_s=DEFAULT_END_SILENCE_S," in source
    assert "early_stop_silence_s=DEFAULT_EARLY_STOP_SILENCE_S," in source
    find = Mock()
    monkeypatch.setattr("freefall.capture.ocr_win.find_text_on_image", find)
    result = asyncio.run(TriAgentController(Config()).run_screen_task("打开", live=live))
    assert not result.ok and result.meta["incomplete"] is True
    find.assert_not_called()


@pytest.mark.parametrize("prefix", [
    "指给我看", "只给我看看", "点给我看", "给我看", "给我看看", "帮我看看", "给我指", "帮我指一下", "引导我看",
])
def test_pause_after_guide_prefix_extends_to_750ms_and_completes(monkeypatch, prefix):
    monkeypatch.setattr(voice, "ThreadPoolExecutor", InlinePool)
    bare, _ = listen([tone(700)] * 18 + [tone(0)] * 45, prefix,
                     fast_command_matcher=instant.is_complete_fast_command)
    assert bare.ok and bare.metrics.tail_wait_ms == 760

    def decode(audio):
        text = f"{prefix}此电脑" if len(audio) > (18 + 25) * voice.CHUNK_SAMPLES else prefix
        return voice.VoiceResult(ok=True, text=text, engine="mock")

    full, _ = listen([tone(700)] * 18 + [tone(0)] * 25 + [tone(900)] * 20 + [tone(0)] * 50,
                     decode, fast_command_matcher=instant.is_complete_fast_command)
    assert full.ok and full.text == f"{prefix}此电脑"
    assert instant.match(full.text) == instant.Intent("guide_target", text="此电脑")
