"""Current-user Windows DPAPI storage. Only ciphertext reaches disk."""
import ctypes
import json
import logging
import os
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Protocol

from . import paths
from .redact import remember_secret


class SecretStoreError(RuntimeError):
    pass


class SecretStore(Protocol):
    def get(self, name: str) -> str | None: ...
    def set(self, name: str, value: str) -> None: ...
    def delete(self, name: str) -> None: ...
    def list_keys(self) -> list[str]: ...


def mask_secret(value: str) -> str:
    if len(value) < 8:
        return "****"
    prefix = 3 if len(value) >= 10 and value.startswith("sk-") else 2
    return value[:prefix] + "****" + value[-4:]


class MemorySecretStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        with self._lock:
            return self._values.get(name)

    def set(self, name: str, value: str) -> None:
        with self._lock:
            self._values[name] = value

    def delete(self, name: str) -> None:
        with self._lock:
            self._values.pop(name, None)

    def list_keys(self) -> list[str]:
        with self._lock:
            return sorted(self._values)


class NullSecretStore:
    def get(self, name: str) -> None:
        return None

    def list_keys(self) -> list[str]:
        return []

    def set(self, name: str, value: str) -> None:
        raise SecretStoreError("secret storage unavailable")

    def delete(self, name: str) -> None:
        raise SecretStoreError("secret storage unavailable")


CRYPTPROTECT_UI_FORBIDDEN = 1


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _libraries():
    return ctypes.WinDLL("crypt32.dll"), ctypes.WinDLL("kernel32.dll")


def _crypt(data: bytes, *, protect: bool) -> bytes:
    crypt32, kernel32 = _libraries()
    blob = ctypes.POINTER(DATA_BLOB)
    if protect:
        func = crypt32.CryptProtectData
        func.argtypes = [blob, wintypes.LPCWSTR, blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob]
    else:
        func = crypt32.CryptUnprotectData
        func.argtypes = [blob, ctypes.POINTER(wintypes.LPWSTR), blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob]
    func.restype = wintypes.BOOL
    free = kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    buf = (ctypes.c_byte * len(data)).from_buffer_copy(data)
    source = DATA_BLOB(len(data), buf if len(data) else None)
    output = DATA_BLOB()
    try:
        if not func(ctypes.byref(source), None, None, None, None,
                    CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(output)) or not output.pbData:
            raise SecretStoreError("DPAPI operation failed")
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        if len(data):
            ctypes.memset(buf, 0, len(data))
        if output.pbData:
            free(output.pbData)


class WindowsDPAPISecretStore:
    # Serialize read-modify-write even across instances pointing at the same file.
    _lock = threading.RLock()

    def __init__(self, path: Path | None = None):
        self.path = path or paths.secrets_dpapi_path()
        self.last_error: str | None = None

    def _load(self) -> dict[str, str]:
        try:
            try:
                ciphertext = self.path.read_bytes()
            except FileNotFoundError:
                return {}
            values = json.loads(_crypt(ciphertext, protect=False).decode("utf-8"))
            if isinstance(values, dict) and all(isinstance(v, str) for v in values.values()):
                for value in values.values():
                    remember_secret(value)
                return values
        except Exception:
            pass
        raise SecretStoreError("cannot read encrypted secret store")

    def _read(self) -> dict[str, str]:
        with self._lock:
            try:
                values = self._load()
                self.last_error = None
                return values
            except SecretStoreError as exc:
                self.last_error = str(exc)
                logging.getLogger(__name__).warning("Cannot read encrypted secret store")
                return {}

    def get(self, name: str) -> str | None:
        return self._read().get(name)

    def list_keys(self) -> list[str]:
        return sorted(self._read())

    def _save(self, values: dict[str, str]) -> None:
        path = self.path
        try:
            encrypted = _crypt(json.dumps(values, ensure_ascii=False).encode("utf-8"), protect=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encrypted)
                    stream.flush()
                    os.fsync(stream.fileno())
                for attempt in range(3):
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:
                        if attempt == 2:
                            raise
                        time.sleep(0.03 * (attempt + 1))
            finally:
                Path(tmp).unlink(missing_ok=True)
        except Exception:
            raise SecretStoreError("cannot write encrypted secret store") from None

    def set(self, name: str, value: str) -> None:
        with self._lock:
            values = self._load()
            values[name] = value
            self._save(values)
            remember_secret(value)

    def delete(self, name: str) -> None:
        with self._lock:
            values = self._load()
            if name in values:
                del values[name]
                self._save(values)


_lock = threading.RLock()
_override: SecretStore | None = None
_stores: dict[Path, SecretStore] = {}


def get_default_secret_store() -> SecretStore:
    with _lock:
        if _override is not None:
            return _override
        path = paths.secrets_dpapi_path().resolve()
        if path not in _stores:
            _stores[path] = WindowsDPAPISecretStore(path) if os.name == "nt" else NullSecretStore()
        return _stores[path]


def set_default_secret_store(store: SecretStore | None) -> None:
    global _override
    with _lock:
        _override = store
        if store is None:
            _stores.clear()
