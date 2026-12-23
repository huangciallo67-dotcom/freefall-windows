"""Verified, on-demand model downloads. Never extract archive paths to disk."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

from .paths import legacy_sensevoice_model_dir, models_root_dir, sensevoice_model_dir

SENSEVOICE_MODEL_DIRNAME = "sense-voice-int8"
SENSEVOICE_FILES = {
    "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
}
_REPO = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
_CHUNK = 65536

PARAFORMER_INT8_DIRNAME = "paraformer_int8"
PARAFORMER_INT8_FILES = ("model.int8.onnx", "tokens.txt")

SILERO_VAD_FILENAME = "silero_vad.onnx"
SILERO_VAD_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
SILERO_VAD_SIZE = 643854
SILERO_VAD_SHA256 = "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"


def resolve_silero_vad_path(model_dir: Path | None = None) -> Path:
    """Prefer a user override, then frozen resources. Never initiate a download."""
    user_path = (model_dir or models_root_dir()) / SILERO_VAD_FILENAME
    if user_path.is_file() or not getattr(sys, "frozen", False):
        return user_path
    bundle = getattr(sys, "_MEIPASS", None)
    app = Path(sys.executable).resolve().parent
    for root in (bundle, app / "_internal", app):
        if root:
            candidate = Path(root) / "models" / SILERO_VAD_FILENAME
            if candidate.is_file():
                return candidate
    return user_path


def find_paraformer_files(model_dir: Path | None = None) -> tuple[Path, Path] | None:
    """Look up an optional, separately installed model without initiating a download."""
    root = model_dir or models_root_dir() / PARAFORMER_INT8_DIRNAME
    model, tokens = (root / name for name in PARAFORMER_INT8_FILES)
    if model.is_file() and tokens.is_file() and model.stat().st_size and tokens.stat().st_size:
        return model, tokens
    return None


@dataclass(frozen=True)
class ModelSource:
    name: str
    url: str
    is_archive: bool = False


@dataclass(frozen=True)
class DownloadProgress:
    filename: str
    downloaded_bytes: int
    total_bytes: int
    percent: float
    source: str
    stage: str


@dataclass(frozen=True)
class ModelEnsureResult:
    ok: bool
    model_dir: Path
    model_path: Path | None = None
    tokens_path: Path | None = None
    downloaded: bool = False
    source: str = ""
    error: str | None = None
    attempts: tuple[str, ...] = ()


def _allowed(url):
    parts = urlsplit(url)
    host = parts.hostname
    if not host or parts.username is not None:
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    if os.getenv("FREEFALL_ALLOW_CLEARTEXT_MODEL_URL") == "1" or host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            raise ValueError("Unsafe model redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve_model_sources(filename: str | None = None) -> list[ModelSource]:
    sources = []
    suffix = "/" + filename if filename else ""
    overrides = os.getenv("FREEFALL_MODEL_SOURCE_URL") or os.getenv("FREEFALL_MODEL_MIRROR_URL", "")
    for i, url in enumerate(overrides.split(",")):
        url = url.strip().rstrip("/")
        try:
            if not _allowed(url):
                continue
        except ValueError:
            continue
        archive = urlsplit(url).path.lower().endswith((".tar.bz2", ".tar.gz", ".tar.xz", ".zip"))
        sources.append(ModelSource(f"env-{i+1}", url if archive else url + suffix, archive))
    return sources + [
        ModelSource("modelscope", f"https://www.modelscope.cn/models/Soyo1314/freefall-sensevoice-int8/resolve/master{suffix}"),
        ModelSource("hf-mirror", f"https://hf-mirror.com/csukuangfj/{_REPO}/resolve/main{suffix}"),
        ModelSource("huggingface", f"https://huggingface.co/csukuangfj/{_REPO}/resolve/main{suffix}"),
        ModelSource("github-release", f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{_REPO}.tar.bz2", True),
    ]


def compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(_CHUNK):
            digest.update(block)
    return digest.hexdigest()


_SILERO_ALLOWED_HOSTS = frozenset({
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
})


def _check_silero_url(url: str) -> None:
    parts = urlsplit(url)
    if not _allowed(url) or parts.scheme != "https" or parts.netloc not in _SILERO_ALLOWED_HOSTS:
        raise ValueError("Unsafe Silero VAD URL")


class _SileroRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_silero_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def ensure_silero_vad_model(*, target_dir=None, opener=None) -> Path:
    """Install the verified model on explicit request. Leave existing files intact on failure."""
    root = Path(target_dir) if target_dir is not None else models_root_dir()
    path = root / SILERO_VAD_FILENAME
    if path.is_file() and compute_file_sha256(path) == SILERO_VAD_SHA256:
        return path
    if os.getenv("FREEFALL_NO_MODEL_DOWNLOAD") == "1":
        raise RuntimeError("Model download disabled")

    _check_silero_url(SILERO_VAD_URL)
    opener = opener or urllib.request.build_opener(_SileroRedirect())
    root.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=root, prefix=path.name + ".part.", delete=False)
    staged = Path(temp.name)
    try:
        with temp, opener.open(SILERO_VAD_URL, timeout=30) as response:
            while block := response.read(_CHUNK):
                if temp.tell() + len(block) > SILERO_VAD_SIZE:
                    raise ValueError("Oversized Silero VAD model")
                temp.write(block)
        if compute_file_sha256(staged) != SILERO_VAD_SHA256:
            raise ValueError(f"SHA256 mismatch: {path.name}")
        os.replace(staged, path)
        return path
    finally:
        staged.unlink(missing_ok=True)


def verify_model_dir(model_dir: Path, *, expected_hashes=SENSEVOICE_FILES, check_hashes: bool = False) -> bool:
    try:
        for name, digest in expected_hashes.items():
            path = model_dir / name
            if not path.is_file() or not path.stat().st_size:
                return False
            if check_hashes and compute_file_sha256(path) != digest:
                return False
        return True
    except OSError:
        return False


class _Cancelled(Exception):
    pass


def _extract(archive, parts, copy, check):
    seen = set()
    zipped = zipfile.is_zipfile(archive)
    with (zipfile.ZipFile(archive) if zipped else tarfile.open(archive, "r|*")) as package:
        for item in (package.infolist() if zipped else package):
            check()
            path = PureWindowsPath(item.filename if zipped else item.name)
            if path.anchor or ".." in path.parts:
                raise ValueError("Unsafe archive path")
            if zipped:
                if stat.S_ISLNK(item.external_attr >> 16):
                    raise ValueError("Archive link")
                if item.is_dir():
                    continue
            elif item.isdir():
                continue
            elif not item.isfile():
                raise ValueError("Archive link or special file")
            if path.name not in parts:
                continue
            if path.name in seen:
                raise ValueError("Duplicate archive member")
            seen.add(path.name)
            with (package.open(item) if zipped else package.extractfile(item)) as stream:
                copy(stream, path.name, item.file_size if zipped else item.size, "extracting")
    if seen != set(parts):
        raise ValueError("Incomplete model archive")


def ensure_sensevoice_model(model_dir=None, *, on_progress=None, cancelled=None, opener=None,
                            auto_download=True, verify_existing=False, expected_hashes=SENSEVOICE_FILES,
                            timeout_s=10.0) -> ModelEnsureResult:
    root = Path(model_dir) if model_dir is not None else sensevoice_model_dir()
    candidates = [root] if model_dir is not None else [root, legacy_sensevoice_model_dir()]
    for candidate in candidates:
        if verify_model_dir(candidate, expected_hashes=expected_hashes, check_hashes=verify_existing):
            return ModelEnsureResult(True, candidate, candidate / "model.int8.onnx", candidate / "tokens.txt")
    if not auto_download or os.getenv("FREEFALL_NO_MODEL_DOWNLOAD") == "1":
        return ModelEnsureResult(False, root, error="Model download disabled")

    def check():
        if cancelled and cancelled():
            raise _Cancelled

    def report(stage, name="", count=0, total=0):
        if on_progress:
            percent = 100.0 if stage == "done" else min(100.0, count * 100 / total) if total else 0.0
            on_progress(DownloadProgress(name, count, total, percent, source.name, stage))

    def copy(stream, name, total, stage, offset=0):
        path = archive if name == "archive" else parts[name]
        digest = hashlib.sha256() if not offset and name != "archive" else None
        count = offset
        last = -1
        with path.open("ab" if offset else "xb") as out:
            while True:
                check()
                block = stream.read(_CHUNK)
                if not block:
                    break
                count += len(block)
                if digest is not None:
                    digest.update(block)
                out.write(block)
                tick = count * 100 // total if total else count // (1024 * 1024)
                if tick != last:
                    report(stage, name, count, total)
                    last = tick
        check()
        if total and count != total:
            raise ValueError(f"Truncated {name}")
        if name != "archive":
            report("verifying", name, count, total)
            actual = digest.hexdigest() if digest is not None else compute_file_sha256(path)
            if actual != expected_hashes[name]:
                path.unlink(missing_ok=True)
                raise ValueError(f"SHA256 mismatch: {name}")

    def fetch(url, name):
        path = archive if name == "archive" else parts[name]
        offset = 0
        if path.exists():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Unsafe model partial file")
            offset = info.st_size
        # A .part left by a crash after the final byte is already the whole
        # verified file; asking for bytes=<size>- only earns a 416 (CDN) or an
        # empty 200 (ModelScope tokens.txt), both of which used to discard it.
        if offset and name != "archive" and compute_file_sha256(path) == expected_hashes[name]:
            report("verifying", name, offset, offset)
            return
        while True:
            check()
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Freefall/3.6"})
            if offset:
                request.add_header("Range", f"bytes={offset}-")
            try:
                # urllib applies this socket timeout to connection and subsequent reads.
                response = opener.open(request, timeout=timeout_s)
            except urllib.error.HTTPError as exc:
                if exc.code != 416:
                    raise
                response = exc
            with response:
                status = getattr(response, "status", 200)
                if status == 416 and offset:
                    path.unlink(missing_ok=True)
                    offset = 0
                    continue
                length = int(response.headers.get("Content-Length") or 0)
                # Some mirrors (ModelScope direct files) answer a Range request
                # with 200 yet still send only the requested tail, labelled by
                # Content-Range. Trust the label, not the status: appending is
                # correct only when the range starts exactly at our offset.
                match = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+|\*)",
                    (response.headers.get("Content-Range") or "").strip(),
                )
                range_start = int(match.group(1)) if match else None
                if status == 200 and offset and range_start == offset:
                    pass  # Truncated-body resume; keep offset and append.
                elif status == 200 and offset and not length and range_start is None:
                    # Empty 200 for bytes=<offset>- means offset is at/past EOF
                    # (oversized stale .part). Restart from scratch, like 416.
                    path.unlink(missing_ok=True)
                    offset = 0
                    continue
                elif status == 200 and range_start in (None, 0):
                    offset = 0
                    path.unlink(missing_ok=True)
                elif status == 206 and offset and range_start in (None, offset):
                    pass
                else:
                    raise ValueError(f"Unexpected HTTP status {status}")
                copy(response, name, offset + length if length else 0, "downloading", offset)
                return

    attempts = []
    errors = []
    suffix = f".part.{os.getpid()}.{threading.get_ident()}"
    partials = {name: root / (name + ".part") for name in expected_hashes}
    extracted = {name: root / (name + suffix) for name in expected_hashes}
    verified = set()
    archive = root / ("archive" + suffix)
    manifest = root / ("manifest.json" + suffix)
    opener = opener or urllib.request.build_opener(_Redirect())
    for source in resolve_model_sources():
        parts = extracted if source.is_archive else partials
        attempts.append(source.name)
        try:
            check()
            root.mkdir(parents=True, exist_ok=True)
            if source.is_archive:
                fetch(source.url, "archive")
                _extract(archive, parts, copy, check)
            else:
                for name in parts:
                    if name not in verified:
                        fetch(f"{source.url}/{name}", name)
                        verified.add(name)
            manifest.write_text(json.dumps({"source": source.name, "sha256": expected_hashes},
                                           indent=2), encoding="utf-8")
            check()
            installed: list[Path] = []
            try:
                for name, path in parts.items():
                    dest = root / name
                    os.replace(path, dest)
                    installed.append(dest)
                if not verify_model_dir(root, expected_hashes=expected_hashes, check_hashes=True):
                    raise ValueError("Installed SHA256 mismatch")
                os.replace(manifest, root / "manifest.json")
            except Exception:
                for dest in installed:
                    if not source.is_archive:
                        verified.discard(dest.name)
                    dest.unlink(missing_ok=True)
                (root / "manifest.json").unlink(missing_ok=True)
                raise
            for path in partials.values():
                path.unlink(missing_ok=True)
            report("done")
            return ModelEnsureResult(True, root, root / "model.int8.onnx", root / "tokens.txt",
                                     True, source.name, attempts=tuple(attempts))
        except _Cancelled:
            for path in partials.values():
                path.unlink(missing_ok=True)
            errors.append("cancelled")
            break
        except Exception as exc:
            errors.append(f"{source.name}: {exc}")
            report("error")
        finally:
            for path in (*extracted.values(), archive, manifest):
                path.unlink(missing_ok=True)
    for name in verified:
        partials[name].unlink(missing_ok=True)
    return ModelEnsureResult(False, root, error="; ".join(errors), attempts=tuple(attempts))
