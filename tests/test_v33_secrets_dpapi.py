import ctypes
import sys
from unittest.mock import Mock

import pytest

from freefall import secrets
from freefall.config import Config
from freefall.redact import redact
from freefall.secrets import (
    MemorySecretStore, NullSecretStore, SecretStoreError, WindowsDPAPISecretStore,
    get_default_secret_store, mask_secret, set_default_secret_store,
)


def test_stores():
    assert mask_secret("sk-1234567") == "sk-****4567"
    assert mask_secret("12345678") == "12****5678"
    assert mask_secret("short") == "****"
    store = MemorySecretStore()
    store.set("x", "hidden")
    assert store.get("x") == "hidden" and store.list_keys() == ["x"]
    assert "hidden" not in repr(store)
    store.delete("x")
    assert store.get("x") is None
    empty = NullSecretStore()
    assert empty.get("x") is None and empty.list_keys() == []
    with pytest.raises(SecretStoreError):
        empty.set("x", "value")


def test_native_cleanup(monkeypatch, tmp_path):
    libs, kernel = Mock(), Mock()
    buffers = []

    def transform(src, desc, entropy, reserved, prompt, flags, dest):
        assert flags == 1
        data = ctypes.string_at(src._obj.pbData, src._obj.cbData)[::-1]
        buffers.append((ctypes.c_byte * len(data)).from_buffer_copy(data))
        dest._obj.pbData = buffers[-1]
        dest._obj.cbData = len(data)
        return True

    libs.CryptProtectData.side_effect = libs.CryptUnprotectData.side_effect = transform
    monkeypatch.setattr(secrets, "_libraries", lambda: (libs, kernel))
    path = tmp_path / "test.dpapi"
    store = WindowsDPAPISecretStore(path)
    store.set("key", "opaque-value")
    assert store.get("key") == "opaque-value"
    assert kernel.LocalFree.call_count == 2
    before = path.read_bytes()
    assert b"opaque-value" not in before
    with monkeypatch.context() as m:
        m.setattr(secrets.os, "replace", Mock(side_effect=OSError("opaque-value")))
        with pytest.raises(SecretStoreError) as exc:
            store.set("key", "replacement")
        assert "opaque-value" not in str(exc.value)
        assert path.read_bytes() == before and not list(tmp_path.glob("*.tmp"))
    assert kernel.LocalFree.call_count == 4

    def fail(*args):
        transform(*args)
        return False

    libs.CryptUnprotectData.side_effect = fail
    assert store.get("key") is None
    with pytest.raises(SecretStoreError):
        store.set("key", "new")
    with pytest.raises(SecretStoreError):
        store.delete("key")
    assert kernel.LocalFree.call_count == 7 and path.read_bytes() == before


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEFALL_LOCAL_DATA_DIR", str(tmp_path))
    store = get_default_secret_store()
    assert store is get_default_secret_store()
    store.set("API", "测试-opaque-value")
    assert WindowsDPAPISecretStore().get("API") == "测试-opaque-value"
    monkeypatch.setenv("FREEFALL_LOCAL_DATA_DIR", str(tmp_path / "other"))
    assert get_default_secret_store().get("API") is None
    store.delete("API")
    assert store.list_keys() == []


def test_priority(monkeypatch):
    key = "TEST_LOOKUP_API_KEY"
    store = MemorySecretStore()
    store.set(key, "unusual-credential-123")
    set_default_secret_store(store)
    try:
        monkeypatch.setenv(key, "process")
        assert Config._env_lookup(key) == ("process", key)
        monkeypatch.delenv(key)
        if sys.platform == "win32":
            import winreg
            monkeypatch.setattr(winreg, "QueryValueEx", lambda *_: ("registry", 1))
        assert Config._env_lookup(key) == ("unusual-credential-123", key + " (DPAPI)")
        assert redact("unusual-credential-123") == "[redacted]"
        store.delete(key)
        if sys.platform == "win32":
            assert Config._env_lookup(key) == ("registry", key)
    finally:
        set_default_secret_store(None)
