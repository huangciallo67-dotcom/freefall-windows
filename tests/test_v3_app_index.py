import asyncio
import json
import os
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from freefall.app_index import AppIndex, lazy_pinyin
from freefall.agents import controller as ctrl
from freefall.config import Config


@pytest.fixture
def index(tmp_path):
    for item in ("Limbus Company.url", "明日方舟.lnk", "Steam.lnk", "Visual Studio Code.lnk"):
        (tmp_path / item).touch()
    return AppIndex(tmp_path / "config/app_aliases.json", [tmp_path])


def test_defaults_and_bad_json(index, caplog):
    assert len(index.get_shortcuts()) == 4
    assert set(json.loads(index.aliases_path.read_text("utf8"))) == {"明日方舟", "Limbus Company"}
    index.aliases_path.write_text("{", encoding="utf8")
    index.refresh()
    assert index.resolve("林巴斯").canonical_name == "Limbus Company"
    assert "WARNING" in caplog.text


@pytest.mark.parametrize("query", [
    "Lemon Bus Company",
    "边狱巴士",
    pytest.param("边语巴士", marks=pytest.mark.skipif(lazy_pinyin is None, reason="pypinyin not installed")),
    pytest.param("监狱巴士", marks=pytest.mark.skipif(lazy_pinyin is None, reason="pypinyin not installed")),
    "每日放舟",
])
def test_alias(index, query):
    result = index.resolve(query)
    assert Path(result.path).name == ("明日方舟.lnk" if query == "每日放舟" else "Limbus Company.url")


def test_reload_and_fuzzy(index):
    index.refresh()
    stamp = index.aliases_path.stat().st_mtime_ns + 1000000000
    index.aliases_path.write_text("{}", encoding="utf8")
    os.utime(index.aliases_path, ns=(stamp, stamp))
    cases = [("Lemon Bus Company", "fuzzy_latin", 0.85, "Limbus Company")]
    if lazy_pinyin is not None:
        cases.append(("每日放舟", "fuzzy_pinyin", 0.78, "明日方舟"))
    for term, kind, minimum, name in cases:
        match = index.resolve(term)
        assert match.match_type == kind and match.score >= minimum
        assert match.canonical_name == name


def test_unrelated(index):
    for word in ("完全不存在的软件", "番茄钟", "西红柿", "随机词", "St", "VSC"):
        assert index.resolve(word) is None


def test_alias_only(tmp_path):
    index = AppIndex(tmp_path / "aliases.json", [])
    match = index.resolve("lemon bus company")
    assert match.path is None and match.second_score == 0
    assert {"Limbus Company", "边狱巴士"} <= set(match.ocr_candidates)


def test_priority_and_margin(tmp_path):
    for folder in ("first", "second"):
        directory = tmp_path / folder
        directory.mkdir()
        for item in ("MyApp.LNK", "Uninstall App.url", "卸载应用.lnk"):
            (directory / item).touch()
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps({"myapp": ["apple", "apple!"], "Other": ["apple"]}))
    index = AppIndex(path, [tmp_path / "first", tmp_path / "second"])
    assert index.get_shortcuts() == {"MyApp": str(tmp_path / "first/MyApp.LNK")}
    assert index.resolve("apple") is None


def test_latency(index):
    index.refresh()
    queries = ["边语巴士", "每日放舟", "Lemon Bus Company", "随机词"] * 50
    start = time.perf_counter()
    for query in queries:
        index.resolve(query)
    avg = (time.perf_counter() - start) / len(queries)
    print(f"resolve {avg * 1000:.3f} ms")
    assert avg < 0.005


@pytest.mark.parametrize("verb", ["打开", "进入"])
def test_index_before_ocr(index, monkeypatch, verb):
    launch = Mock()
    monkeypatch.setattr(ctrl.os, "startfile", launch)
    monkeypatch.setattr(ctrl, "resolve_app_target", index.resolve)
    monkeypatch.setattr(ctrl, "focus_window_by_title", Mock(side_effect=AssertionError))
    res = asyncio.run(ctrl.TriAgentController(Config()).run_screen_task(verb + "边语巴士", live=True))
    assert res.ok
    launch.assert_called_once_with(index.get_shortcuts()["Limbus Company"])
