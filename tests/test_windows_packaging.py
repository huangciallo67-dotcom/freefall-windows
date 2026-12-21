"""Offline contracts for the Windows installer and first-run download."""
import ast
import hashlib
import io
import json
import re
import runpy
import sys
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from freefall import _win32, paths, voice_win
from freefall import model_downloader as dl
from freefall.app_index import AppIndex

ROOT = Path(__file__).resolve().parents[1]
FILES = {"model.int8.onnx": b"x" * 170000, "tokens.txt": b"one\ntwo"}
HASHES = {key: hashlib.sha256(data).hexdigest() for key, data in FILES.items()}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in ("MODEL_SOURCE_URL", "MODEL_MIRROR_URL", "MODEL_DIR", "LOCAL_DATA_DIR",
                "NO_MODEL_DOWNLOAD", "ALLOW_CLEARTEXT_MODEL_URL", "ASR_MODEL_DIR",
                "APP_ALIASES_PATH"):
        monkeypatch.delenv("FREEFALL_" + key, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(dl.urllib.request, "build_opener", lambda *a: pytest.fail("network"))


def test_bundle_and_seed(monkeypatch, tmp_path):
    assert paths.bundle_root() == ROOT
    assert paths.resolve_aliases_path() == ROOT / "config/app_aliases.json"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert paths.bundle_root() == Path(sys.executable).resolve().parent
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "_internal"), raising=False)
    monkeypatch.setenv("FREEFALL_LOCAL_DATA_DIR", str(tmp_path / "user"))
    seed = paths.bundled_aliases_path()
    assert seed == tmp_path / "_internal/config/app_aliases.json"
    seed.parent.mkdir(parents=True)
    data = '{"程序":["别名"]}'
    seed.write_text(data, encoding="utf-8")
    stamp = seed.stat().st_mtime_ns
    index = AppIndex(scan_dirs=[])
    index._load()
    assert index.aliases_path == tmp_path / "user/config/app_aliases.json"
    assert index.aliases_path.read_text(encoding="utf-8") == data
    index.aliases_path.write_text("{}", encoding="utf-8")
    index._load()
    assert index.aliases_path.read_text(encoding="utf-8") == "{}"
    assert seed.stat().st_mtime_ns == stamp and list(seed.parent.iterdir()) == [seed]
    monkeypatch.setenv("FREEFALL_APP_ALIASES_PATH", str(tmp_path / "custom"))
    assert paths.resolve_aliases_path() == tmp_path / "custom"


def test_data_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert paths.local_app_data_dir() == tmp_path / "freefall-windows"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert paths.local_app_data_dir() == tmp_path / "AppData/Local/freefall-windows"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert paths.models_root_dir() == tmp_path / "freefall-windows/models"
    monkeypatch.setenv("FREEFALL_MODEL_DIR", str(tmp_path))
    assert paths.sensevoice_model_dir() == tmp_path / "sense-voice-int8"
    monkeypatch.setenv("FREEFALL_ASR_MODEL_DIR", str(tmp_path))
    assert voice_win.default_model_dir() == tmp_path


def test_frozen_elevation(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    shell = Mock()
    shell.ShellExecuteW.return_value = 42
    monkeypatch.setattr(_win32.ctypes, "WinDLL", Mock(return_value=shell), raising=False)
    assert _win32.relaunch_as_admin('"my dir"')
    assert shell.ShellExecuteW.call_args.args[2:4] == (sys.executable, '--cwd "my dir"')


def test_sensevoice_hashes():
    assert dl.SENSEVOICE_FILES == {
        "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
        "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
    }


@pytest.mark.parametrize("filename", [None, "model.int8.onnx", "tokens.txt"])
def test_default_source_urls(filename):
    repo = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
    suffix = f"/{filename}" if filename else ""
    assert dl.resolve_model_sources(filename) == [
        dl.ModelSource("modelscope", f"https://www.modelscope.cn/models/Soyo1314/freefall-sensevoice-int8/resolve/master{suffix}"),
        dl.ModelSource("hf-mirror", f"https://hf-mirror.com/csukuangfj/{repo}/resolve/main{suffix}"),
        dl.ModelSource("huggingface", f"https://huggingface.co/csukuangfj/{repo}/resolve/main{suffix}"),
        dl.ModelSource("github-release",
                       f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{repo}.tar.bz2",
                       is_archive=True),
    ]


def test_sources(monkeypatch):
    monkeypatch.setenv("FREEFALL_MODEL_MIRROR_URL",
                       "http://bad.test,https://custom/,http://127.0.0.1/a.zip,ftp://bad")
    sources = dl.resolve_model_sources("tokens.txt")
    assert sources[0].url == "https://custom/tokens.txt"
    assert sources[1].is_archive and sources[1].url == "http://127.0.0.1/a.zip"
    assert [s.name for s in sources[2:]] == ["modelscope", "hf-mirror", "huggingface", "github-release"]
    assert sources[-1].is_archive and sources[-1].url.endswith(".tar.bz2")
    monkeypatch.setenv("FREEFALL_ALLOW_CLEARTEXT_MODEL_URL", "1")
    assert dl.resolve_model_sources()[0].url == "http://bad.test"


def response(data, status=200):
    stream = io.BytesIO(data)
    stream.status = status
    stream.headers = {"Content-Length": str(len(data))}
    return stream


def ensure(root, handler, **kwargs):
    opener = Mock()
    opener.open.side_effect = lambda request, timeout: handler(request.full_url, timeout)
    result = dl.ensure_sensevoice_model(root, opener=opener, expected_hashes=HASHES, **kwargs)
    assert not list(root.glob("*.part*"))
    return result


@pytest.mark.parametrize("problem", ["503", "timeout", "hash"])
def test_retry(tmp_path, problem):
    events = []

    def handler(url, timeout):
        if "modelscope" in url:
            raise TimeoutError
        if "hf-mirror" in url:
            if problem == "503":
                raise HTTPError(url, 503, "busy", {}, None)
            if problem == "timeout":
                raise TimeoutError
            return response(b"z" * len(FILES["model.int8.onnx"]))
        if url.endswith("/model.int8.onnx"):
            assert not list(tmp_path.iterdir())
        assert not list(tmp_path.glob("*.onnx"))
        return response(FILES[url.split("/")[-1]])

    result = ensure(tmp_path, handler, on_progress=events.append)
    assert result.ok and result.downloaded and result.source == "huggingface"
    assert result.attempts == ("modelscope", "hf-mirror", "huggingface")
    assert dl.verify_model_dir(tmp_path, expected_hashes=HASHES, check_hashes=True)
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["sha256"] == HASHES
    values = [e.percent for e in events if e.source == "huggingface" and
              e.stage == "downloading" and e.filename.endswith(".onnx")]
    assert len(values) >= 3 and values == sorted(values)
    assert events[-1].stage == "done" and events[-1].percent == 100


@pytest.mark.parametrize("problem", ["timeout", "wrong", "cancel"])
def test_failed_clean(tmp_path, problem):
    events = []

    def handler(url, timeout):
        if problem == "timeout":
            raise TimeoutError("slow")
        return response(FILES.get(url.split("/")[-1], b"invalid") if not url.endswith("tokens.txt")
                        else b"wrong")

    result = ensure(tmp_path, handler, on_progress=events.append,
                    cancelled=lambda: problem == "cancel" and bool(events))
    assert not result.ok and result.error and not list(tmp_path.iterdir())
    assert len(result.attempts) == (1 if problem == "cancel" else 4)
    if problem == "wrong":
        assert "SHA256" in result.error


@pytest.mark.parametrize("status", [206, 200, 416])
def test_resume_and_install(tmp_path, monkeypatch, status):
    name = "model.int8.onnx"
    data = FILES[name]
    part = tmp_path / (name + ".part")
    part.write_bytes(data[:123] if status == 206 else b"z" * 123)
    calls = []

    def handler(request, timeout):
        calls.append(request.get_header("Range"))
        assert request.get_header("User-agent") and timeout == 5
        assert not (tmp_path / name).exists()
        if request.full_url.endswith("tokens.txt"):
            assert part.read_bytes() == data
            return response(FILES["tokens.txt"])
        if len(calls) == 1:
            if status == 416:
                raise HTTPError(request.full_url, 416, "range", {}, None)
            if status == 206:
                return response(data[123:], 206)
        else:
            assert not part.exists()
        return response(data)

    replace = Mock(wraps=dl.os.replace)
    monkeypatch.setattr(dl.os, "replace", replace)
    result = dl.ensure_sensevoice_model(tmp_path, opener=Mock(open=handler),
                                       expected_hashes=HASHES, timeout_s=5)
    assert result.ok and result.attempts == ("modelscope",)
    assert calls == ["bytes=123-"] + [None] * (2 if status == 416 else 1)
    replace.assert_any_call(part, tmp_path / name)
    assert result.model_path.read_bytes() == data and not part.exists()


def test_repeated_416_falls_back(tmp_path):
    (tmp_path / "model.int8.onnx.part").write_bytes(b"old")
    ranges = []

    def handler(request, timeout):
        if request.host == "www.modelscope.cn":
            ranges.append(request.get_header("Range"))
            if len(ranges) > 2:
                pytest.fail("unbounded 416 retry")
            raise HTTPError(request.full_url, 416, "range", {}, None)
        return response(FILES[request.full_url.split("/")[-1]])

    result = dl.ensure_sensevoice_model(tmp_path, opener=Mock(open=handler), expected_hashes=HASHES)
    assert result.ok and result.source == "hf-mirror"
    assert ranges == ["bytes=3-", None]


def test_resume_redirect_headers():
    request = dl.urllib.request.Request(dl.resolve_model_sources("model.int8.onnx")[0].url,
                                       headers={"Range": "bytes=42-", "User-Agent": "Freefall"})
    redirected = dl._Redirect().redirect_request(request, None, 302, "", {}, "https://cdn.test/model")
    assert redirected.get_header("Range") == "bytes=42-"
    assert redirected.get_header("User-agent") == "Freefall"


def test_read_timeout_resumes_on_next_source(tmp_path):
    data = FILES["model.int8.onnx"]
    calls = []

    def handler(request, timeout):
        calls.append((request.host, request.get_header("Range")))
        if len(calls) == 1:
            stream = response(data)
            stream.read = Mock(side_effect=[data[:42], TimeoutError()])
            return stream
        if request.full_url.endswith("tokens.txt"):
            return response(FILES["tokens.txt"])
        return response(data[42:], 206)

    result = dl.ensure_sensevoice_model(tmp_path, opener=Mock(open=handler), expected_hashes=HASHES)
    assert result.ok and result.source == "hf-mirror"
    assert calls == [("www.modelscope.cn", None), ("hf-mirror.com", "bytes=42-"),
                     ("hf-mirror.com", None)]


def archive_bytes(issue):
    buf = io.BytesIO()
    if issue == "zip":
        with zipfile.ZipFile(buf, "w") as package:
            for name, data in FILES.items():
                package.writestr("model/" + name, data)
    else:
        with tarfile.open(fileobj=buf, mode="w:bz2") as package:
            for name, data in FILES.items():
                item = tarfile.TarInfo("model/" + name)
                item.size = len(data)
                package.addfile(item, io.BytesIO(data))
            if issue:
                item = tarfile.TarInfo(issue)
                if issue in ("symlink", "hardlink"):
                    item.type = tarfile.SYMTYPE if issue == "symlink" else tarfile.LNKTYPE
                    item.linkname = "../evil.txt"
                package.addfile(item)
    return buf.getvalue()


@pytest.mark.parametrize("issue", ["", "../evil.txt", "/evil.txt", "symlink", "hardlink", "zip"])
def test_archive(tmp_path, issue, monkeypatch):
    if issue == "zip":
        monkeypatch.setenv("FREEFALL_MODEL_SOURCE_URL", "https://custom/model.zip")

    def handler(url, timeout):
        if url.endswith((".tar.bz2", ".zip")):
            return response(archive_bytes(issue))
        raise TimeoutError

    root = tmp_path / "data"
    result = ensure(root, handler)
    if issue in ("", "zip"):
        assert result.ok and result.downloaded
        assert result.model_path.read_bytes() == FILES["model.int8.onnx"]
        if not issue:
            assert result.source == "github-release"
    else:
        assert not result.ok and not list(root.iterdir())
    assert not (tmp_path / "evil.txt").exists()


def test_no_network(monkeypatch, tmp_path):
    assert not dl.ensure_sensevoice_model(tmp_path, auto_download=False).ok
    monkeypatch.setenv("FREEFALL_NO_MODEL_DOWNLOAD", "1")
    assert not dl.ensure_sensevoice_model(tmp_path).ok
    monkeypatch.delenv("FREEFALL_NO_MODEL_DOWNLOAD")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    legacy = paths.legacy_sensevoice_model_dir()
    legacy.mkdir(parents=True)
    for name, data in FILES.items():
        (legacy / name).write_bytes(data)
    assert voice_win.default_model_dir() == legacy
    assert voice_win.find_sensevoice_files()[0].parent == legacy
    for root in (None, legacy):
        result = dl.ensure_sensevoice_model(root)
        assert result.ok and not result.downloaded and result.model_dir == legacy


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_packaging_contracts():
    spec = read("packaging/freefall.spec")
    ast.parse(spec)
    assert 'root / "packaging" / "vendor" / "silero_vad.onnx"' in spec
    assert 'datas.append((str(silero_vad), "models"))' in spec
    for key in ("COLLECT(", "app_aliases.json", "sherpa_onnx", "winrt", "model.int8.onnx",
                "sense-voice", "a.datas", "a.binaries", "console=False"):
        assert key in spec
    iss = read("packaging/installer.iss")
    for key in ("PrivilegesRequired=lowest", r"{localappdata}\FreefallWindows", "MyAppVersion",
                "[Languages]", "chinesesimplified", "english", "[UninstallDelete]"):
        assert key in iss
    lang = read("packaging/ChineseSimplified.isl")
    assert lang.startswith("\ufeff") and "LanguageName=简体中文" in lang
    assert "LanguageID=$0804" in lang and "[Messages]" in lang and "[CustomMessages]" in lang


def test_entrypoint(monkeypatch):
    import freefall

    ast.parse(read("packaging/entrypoint.py"))
    main = runpy.run_path(str(ROOT / "packaging/entrypoint.py"))["main"]
    gui, cli = Mock(), Mock()
    monkeypatch.setattr(freefall, "win_app", gui, raising=False)
    monkeypatch.setattr(freefall, "cli", cli, raising=False)
    monkeypatch.setattr(_win32, "ensure_dpi_aware", Mock())
    main([])
    gui.main.assert_called_once_with(workspace=None, guide=False)
    main(["--guide", "--cwd", "abc"])
    gui.main.assert_called_with(workspace="abc", guide=True)
    main(["doctor"])
    cli.main.assert_called_once_with(["doctor"])


def test_workflow():
    workflow = read(".github/workflows/release-windows.yml")
    assert "else { '3.4.1' }" in workflow
    before_build, after_build = workflow.split("pyinstaller --noconfirm")
    assert dl.SILERO_VAD_URL in before_build and dl.SILERO_VAD_SHA256 in before_build
    assert "packaging/vendor/silero_vad.onnx" in before_build
    assert "Get-FileHash -Algorithm SHA256 -Path $model" in before_build
    assert "-ne $expected" in before_build and "exit 1" in before_build
    bundled = "dist/FreefallWindows/_internal/models/silero_vad.onnx"
    assert bundled in after_build
    reject = re.search(r"FullName -match '([^']+)'", after_build).group(1)
    assert not re.search(reject, bundled, re.IGNORECASE)
    assert re.search(reject, "models/model.int8.onnx", re.IGNORECASE)
    for key in ("workflow_dispatch", "v*", "pytest", "pyinstaller", "iscc", "sha256",
                "upload-artifact", "gh release", "windows-latest"):
        assert key in workflow.lower()
    try:
        import yaml
    except ImportError:
        return
    data = yaml.safe_load(workflow)
    assert data["on"]["push"]["tags"] == ["v*"]
    assert data["jobs"]["build-windows-installer"]["timeout-minutes"] == 30
