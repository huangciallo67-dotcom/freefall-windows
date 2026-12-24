"""v3.7 UX fixes: energy-fallback tail protection + LAN auto-detect.

Offline only: synthetic energy sequences and mocked adapter lists.
"""
import numpy as np
import pytest

from freefall.remote import network
from freefall.voice_win import (
    FALLBACK_EARLY_STOP_MIN_S,
    FALLBACK_WEAK_HANGOVER_MS,
    FALLBACK_WEAK_QUIET_MS,
    VAD_WEAK_HANGOVER_MS,
    classify_energy_frame,
    early_stop_ready,
    trim_trailing_silence,
)

ONSET, SUSTAIN = 0.020, 0.016  # sustain = onset * 0.8


def _frame(rms, band=0.6, budget=0.0, hangover=FALLBACK_WEAK_HANGOVER_MS):
    return classify_energy_frame(rms, band, onset_rms=ONSET, sustain_rms=SUSTAIN,
                                 weak_budget_ms=budget, frame_ms=20,
                                 hangover_ms=hangover)


# --- Fix 1: weak final syllable must survive Early stop -------------------

def test_weak_tail_is_reported_even_after_budget_spent():
    # Light 器: below onset, inside weak band, budget already exhausted.
    strong, weak_raw, voiced, _ = _frame(0.017, budget=0)
    assert not strong and weak_raw and not voiced


def test_weak_hangover_keeps_voiced_alive_longer_in_fallback():
    budget = float(FALLBACK_WEAK_HANGOVER_MS)
    voiced_frames = 0
    while budget > 0:
        _, _, voiced, budget = _frame(0.017, budget=budget)
        voiced_frames += voiced
    assert voiced_frames * 20 == FALLBACK_WEAK_HANGOVER_MS
    assert FALLBACK_WEAK_HANGOVER_MS > VAD_WEAK_HANGOVER_MS


def test_strong_frame_refills_budget_and_is_not_weak_only():
    strong, _, voiced, budget = _frame(0.05, budget=0)
    assert strong and voiced and budget == FALLBACK_WEAK_HANGOVER_MS


def test_noise_below_sustain_is_not_weak():
    assert _frame(0.010, budget=400)[1] is False
    assert _frame(0.017, band=0.2, budget=400)[1] is False  # wrong band


def test_early_stop_silero_rule_unchanged():
    assert early_stop_ready("silero", tail_ms=260, weak_quiet_ms=0,
                            early_stop_silence_s=0.26)
    assert not early_stop_ready("silero", tail_ms=259, weak_quiet_ms=999,
                                early_stop_silence_s=0.26)


def test_early_stop_fallback_blocked_while_weak_tail_active():
    # Old rule fired at 260 ms tail even mid-器; fallback must not.
    assert not early_stop_ready("energy_fallback", tail_ms=300, weak_quiet_ms=0,
                                early_stop_silence_s=0.26)
    assert not early_stop_ready(
        "energy_fallback", tail_ms=FALLBACK_EARLY_STOP_MIN_S * 1000,
        weak_quiet_ms=FALLBACK_WEAK_QUIET_MS - 20, early_stop_silence_s=0.26)
    assert early_stop_ready(
        "energy_fallback", tail_ms=FALLBACK_EARLY_STOP_MIN_S * 1000,
        weak_quiet_ms=FALLBACK_WEAK_QUIET_MS, early_stop_silence_s=0.26)


def test_synthetic_utterance_weak_tail_delays_early_stop():
    """打开计算 (strong) + 器 (weak 200 ms) + silence: gate opens only
    after the weak band has been quiet long enough."""
    budget, tail_ms, weak_quiet_ms = 0.0, 0.0, float(FALLBACK_WEAK_QUIET_MS)
    fired_at = None
    sequence = [(0.05, 0.6)] * 25 + [(0.017, 0.6)] * 10 + [(0.001, 0.1)] * 40
    for i, (rms, band) in enumerate(sequence):
        strong, weak_raw, voiced, budget = _frame(rms, band, budget=budget)
        tail_ms = 0.0 if strong else tail_ms + 20
        weak_quiet_ms = 0.0 if weak_raw else weak_quiet_ms + 20
        if i >= 25 and early_stop_ready("energy_fallback", tail_ms=tail_ms,
                                        weak_quiet_ms=weak_quiet_ms,
                                        early_stop_silence_s=0.26):
            fired_at = i
            break
    # Weak tail ends at frame 34; gate must stay shut through it and for
    # FALLBACK_WEAK_QUIET_MS of quiet afterwards.
    assert fired_at is not None and fired_at >= 34 + FALLBACK_WEAK_QUIET_MS // 20


def test_fallback_trim_keeps_quiet_tail():
    sr = 16000
    strong = np.full(sr // 2, 0.05, dtype=np.float32)
    weak_tail = np.full(sr // 5, 0.017, dtype=np.float32)  # 200 ms 器
    silence = np.zeros(sr // 2, dtype=np.float32)
    audio = np.concatenate([strong, weak_tail, silence])
    onset_trim = trim_trailing_silence(audio, ONSET)
    sustain_trim = trim_trailing_silence(audio, ONSET * 0.8, keep_tail_ms=160)
    assert onset_trim.size < strong.size + weak_tail.size  # old: 器 cut
    assert sustain_trim.size >= strong.size + weak_tail.size  # new: kept


# --- Fix 2: LAN auto-detect filters proxy/virtual adapters ----------------

@pytest.fixture(autouse=True)
def _all_bindable(monkeypatch):
    monkeypatch.setattr(network, "_local_ipv4", lambda ip: True)


def test_detect_prefers_real_lan_over_proxy_tun():
    result = network.detect_lan_ipv4(
        ["198.18.0.1", "169.254.10.2", "127.0.0.1", "192.168.1.23"],
        route_ip="198.18.0.1")
    assert result.ipv4 == "192.168.1.23"


def test_detect_excludes_cgnat_and_link_local():
    result = network.detect_lan_ipv4(["100.64.0.2", "169.254.1.1"], route_ip="")
    assert result.ipv4 == "" and "手动填写" in result.message


def test_detect_virtual_subnet_last_resort():
    result = network.detect_lan_ipv4(
        ["192.168.56.1", "172.17.0.1", "10.0.0.8"], route_ip="")
    assert result.ipv4 == "10.0.0.8"
    only_virtual = network.detect_lan_ipv4(["192.168.56.1"], route_ip="")
    assert only_virtual.ipv4 == "192.168.56.1"


def test_detect_route_ip_wins_among_lans():
    result = network.detect_lan_ipv4(
        ["192.168.1.23", "10.20.30.40"], route_ip="10.20.30.40")
    assert result.ipv4 == "10.20.30.40"


def test_detect_ignores_garbage_and_public():
    result = network.detect_lan_ipv4(
        ["not-an-ip", "8.8.8.8", "::1", "192.168.0.9"], route_ip="")
    assert result.ipv4 == "192.168.0.9"


def test_detect_skips_unbindable(monkeypatch):
    monkeypatch.setattr(network, "_local_ipv4",
                        lambda ip: ip != "192.168.1.23")
    result = network.detect_lan_ipv4(["192.168.1.23", "10.0.0.8"], route_ip="")
    assert result.ipv4 == "10.0.0.8"


def test_resolve_explicit_host_unchanged():
    assert network.resolve_lan_host(" 192.168.1.5 ") == ("192.168.1.5", "")
    assert network.resolve_lan_host("127.0.0.1") == ("127.0.0.1", "")


def test_resolve_empty_never_silent_loopback(monkeypatch):
    monkeypatch.setattr(network, "detect_lan_ipv4",
                        lambda: network.LanDetectResult("", "未探测到，请手动填写"))
    with pytest.raises(ValueError, match="手动填写"):
        network.resolve_lan_host("")
    monkeypatch.setattr(
        network, "detect_lan_ipv4",
        lambda: network.LanDetectResult("192.168.1.23", "已自动探测"))
    host, note = network.resolve_lan_host("  ")
    assert host == "192.168.1.23" and note
